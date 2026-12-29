"""Spec 02 §3.2: direct SQL cannot orphan active availability holds or days."""
from contextlib import closing
from pathlib import Path
import re
import runpy
from uuid import uuid4

import pymysql
import pytest

from scripts import migrate_preserved_database_additive_schema as migration
from scripts.matching_lifecycle_audit import read_matching_lifecycle_violations
from scripts.sql_statements import split_sql

ROOT = Path(__file__).resolve().parents[4]
_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting/test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]
ARTIFACT = "1096_matching_lifecycle_guards.sql"
ACTOR = "synthetic-lifecycle-guard"


def _seed(cursor, *, status="accepted", active=1, with_lock=True, with_day=True):
    case = "GUARD-" + uuid4().hex[:20]
    cursor.execute(
        "INSERT INTO clients(case_no,name,identity_status,city,address,service_time,service_type) "
        "VALUES (%s,'Synthetic matching guard','一般市民','新竹市','東區','09:00-17:00','連續服務')",
        (case,),
    )
    client_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO orders(case_no,client_id,status,start_date,end_date,service_days,service_hours_per_day,"
        "requires_cooking,floor_fee,service_start_time,service_end_time,service_end_day_offset) "
        "VALUES (%s,%s,'洽談中','2027-06-28','2027-07-02',5,8,0,0,'09:00:00','17:00:00',0)",
        (case, client_id),
    )
    cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic matching caregiver','active')")
    staff = cursor.lastrowid
    cursor.execute(
        "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
        "VALUES (%s,1,%s,%s,'2027-06-28','2027-07-02',%s)", (case, status, active, ACTOR),
    )
    plan = cursor.lastrowid
    cursor.execute(
        "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
        "VALUES (%s,1,%s,'2027-06-28','2027-07-02')", (plan, staff),
    )
    segment = cursor.lastrowid
    lock = None
    if with_lock:
        lock = _insert_lock(cursor, plan)
        if with_day:
            _insert_day(cursor, lock, segment, staff, "2027-06-28")
    return case, plan, segment, staff, lock


def _insert_lock(cursor, plan):
    cursor.execute(
        "INSERT INTO caregiver_availability_locks(plan_id,status,is_active,created_by) "
        "VALUES (%s,'active',1,%s)", (plan, ACTOR),
    )
    return cursor.lastrowid


def _insert_day(cursor, lock, segment, staff, day):
    cursor.execute(
        "INSERT INTO caregiver_availability_lock_days(lock_id,segment_id,staff_id,lock_date,active_marker) "
        "VALUES (%s,%s,%s,%s,1)", (lock, segment, staff, day),
    )
    return cursor.lastrowid


def _release_days(cursor, lock):
    cursor.execute(
        "UPDATE caregiver_availability_lock_days SET active_marker=NULL,released_at=UTC_TIMESTAMP(),released_by=%s "
        "WHERE lock_id=%s AND active_marker=1", (ACTOR, lock),
    )


def _release_lock(cursor, lock):
    cursor.execute(
        "UPDATE caregiver_availability_locks SET status='released',is_active=NULL,released_at=UTC_TIMESTAMP(),released_by=%s "
        "WHERE id=%s", (ACTOR, lock),
    )


def _supersede(cursor, plan):
    cursor.execute(
        "UPDATE caregiver_matching_plans SET status='superseded',is_active=NULL WHERE id=%s", (plan,),
    )


def _expect_signal(action, message):
    with pytest.raises(pymysql.err.OperationalError, match=message) as error:
        action()
    assert error.value.args[0] == 1644


def test_direct_guards_and_release_then_supersede(disposable_database):
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        # A proposed lock is legitimate only during the acceptance transaction.
        case, plan, segment, staff, lock = _seed(cursor, status="proposed")
        cursor.execute("UPDATE caregiver_matching_plans SET status='accepted' WHERE id=%s", (plan,))
        _expect_signal(lambda: _supersede(cursor, plan), "cannot supersede matching plan with active availability lock")
        _expect_signal(
            lambda: cursor.execute("UPDATE caregiver_matching_plans SET status='cancelled' WHERE id=%s", (plan,)),
            "cannot supersede matching plan with active availability lock",
        )
        _expect_signal(lambda: _release_lock(cursor, lock), "cannot deactivate availability lock with active lock days")
        _release_days(cursor, lock)
        _release_lock(cursor, lock)
        _expect_signal(
            lambda: _insert_day(cursor, lock, segment, staff, "2027-06-29"),
            "cannot activate availability lock day for inactive lock",
        )
        _expect_signal(
            lambda: cursor.execute(
                "UPDATE caregiver_availability_lock_days SET active_marker=1,released_at=NULL,released_by=NULL WHERE lock_id=%s",
                (lock,),
            ), "cannot activate availability lock day for inactive lock",
        )
        _supersede(cursor, plan)
        _expect_signal(lambda: _insert_lock(cursor, plan), "cannot create active availability lock for inactive matching plan")
        _expect_signal(
            lambda: cursor.execute(
                "UPDATE caregiver_availability_locks SET status='active',is_active=1,released_at=NULL,released_by=NULL WHERE id=%s",
                (lock,),
            ), "cannot create active availability lock for inactive matching plan",
        )
        cursor.execute(
            "SELECT p.status AS plan_status,l.status AS lock_status,d.active_marker "
            "FROM caregiver_matching_plans p JOIN caregiver_availability_locks l ON l.plan_id=p.id "
            "JOIN caregiver_availability_lock_days d ON d.lock_id=l.id WHERE p.id=%s", (plan,),
        )
        assert cursor.fetchone() == {"plan_status": "superseded", "lock_status": "released", "active_marker": None}
        connection.rollback()


def test_migration_predecessor_audit_and_successor_readback(disposable_database):
    # Within this anonymous owned schema only, recreate the real predecessor
    # trigger definitions, demonstrate why the same legacy SQL was unsafe,
    # then apply the actual release and verify exact metadata.
    config = migration.DatabaseConfig(*(disposable_database[k] for k in ("host", "port", "user", "password")))
    database = disposable_database["database"]
    descriptor = migration._canonical_artifact_descriptor(ARTIFACT)
    old, new = migration._contract_signback_trigger_contracts(ARTIFACT)
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        for name in new:
            cursor.execute(f"DROP TRIGGER IF EXISTS `{name}`")
        for source in ("98_caregiver_matching_plans.sql", "99a_caregiver_availability_locks.sql"):
            for statement in split_sql((ROOT / "db/schema_parts" / source).read_text()):
                if match := re.match(r"CREATE TRIGGER (\w+)\b", statement):
                    if match.group(1) in old:
                        cursor.execute(statement)
        snap = migration._schema_snapshot(config, database)
        assert migration.local_additive_descriptor_state(snap, descriptor, ARTIFACT) == "absent"
        case1, plan1, _, _, lock1 = _seed(cursor)
        _supersede(cursor, plan1)  # legacy orphan lock
        case2, plan2, _, _, lock2 = _seed(cursor)
        _release_lock(cursor, lock2)  # legacy ghost day
        cursor.execute(
            "INSERT INTO matching_line_interactions(token_hash,plan_id,action_scope,recipient_line_user_id,expires_at_utc) "
            "VALUES (%s,%s,'customer_decision','synthetic-line','2030-01-01')",
            (uuid4().hex * 2, plan1),
        )
        interaction = cursor.lastrowid
        connection.commit()

        rows = read_matching_lifecycle_violations(config, database)
        assert [(row["violation"], row["case_no"], row["plan_id"], row["lock_id"], row["interaction_id"]) for row in rows] == [
            ("ghost_availability_lock_day", case2, plan2, lock2, None),
            ("orphan_availability_lock", case1, plan1, lock1, None),
            ("superseded_matching_interaction", case1, plan1, None, interaction),
        ]
        # Inspect without writing; clean this synthetic fixture only before
        # executing DDL, exactly as production requires prior remediation.
        assert migration._matching_lifecycle_migration_violations(config, database, snap) == rows
        _release_days(cursor, lock2)
        _release_days(cursor, lock1)
        _release_lock(cursor, lock1)
        cursor.execute("UPDATE matching_line_interactions SET interaction_status='revoked' WHERE id=%s", (interaction,))
        connection.commit()
        assert read_matching_lifecycle_violations(config, database) == []
        cursor.execute("SELECT COUNT(*) AS n FROM caregiver_availability_locks")
        before = cursor.fetchone()["n"]
        for statement in split_sql((ROOT / "db/schema_parts" / ARTIFACT).read_text()):
            cursor.execute(statement)
        cursor.execute("SELECT COUNT(*) AS n FROM caregiver_availability_locks")
        assert cursor.fetchone()["n"] == before
        assert migration.local_additive_descriptor_state(
            migration._schema_snapshot(config, database), descriptor, ARTIFACT,
        ) == "exact"
        assert read_matching_lifecycle_violations(config, database) == []


def test_locking_reads_do_not_use_stale_repeatable_read_snapshot(disposable_database):
    with closing(pymysql.connect(**disposable_database)) as a, closing(pymysql.connect(**disposable_database)) as b:
        with a.cursor() as ca, b.cursor() as cb:
            # Lock acquisition cannot use a stale snapshot of a previously
            # effective parent; the locking read must observe committed state.
            _, plan, _, _, _ = _seed(cb, with_lock=False)
            b.commit()
            ca.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            ca.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            _supersede(cb, plan)
            b.commit()
            _expect_signal(lambda: _insert_lock(ca, plan),
                           "cannot create active availability lock for inactive matching plan")
            a.rollback()

            # Likewise plan retirement cannot ignore a child added after
            # the retiring transaction's consistent read snapshot.
            _, plan, segment, staff, _ = _seed(cb, with_lock=False)
            b.commit()
            ca.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            lock = _insert_lock(cb, plan)
            b.commit()
            _expect_signal(lambda: _supersede(ca, plan),
                           "cannot supersede matching plan with active availability lock")
            a.rollback()

            ca.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            _insert_day(cb, lock, segment, staff, "2027-06-28")
            b.commit()
            _expect_signal(lambda: _release_lock(ca, lock),
                           "cannot deactivate availability lock with active lock days")
            a.rollback()

            # An active day cannot appear after its header is terminal,
            # even if the writer began while that header was still active.
            ca.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            _release_days(cb, lock)
            _release_lock(cb, lock)
            b.commit()
            _expect_signal(lambda: _insert_day(ca, lock, segment, staff, "2027-06-29"),
                           "cannot activate availability lock day for inactive lock")
            a.rollback()
            _supersede(cb, plan)
            b.commit()
