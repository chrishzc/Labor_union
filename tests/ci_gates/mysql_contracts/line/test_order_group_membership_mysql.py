"""Real MySQL verifies append-only membership, projection and version fencing."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql

from domains.line.identities import LineUserId
from infrastructure.mysql.line_media_order_group_repository import MySqlLineOrderGroupBindingRepository
from shared_kernel.identities import ExpectedVersion, IdempotencyKey

_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]


def test_group_member_membership_projection_is_scoped_to_binding_and_chronological(disposable_database):
    with closing(pymysql.connect(**disposable_database)) as conn:
        case, group = "GROUP-MEMBER-001", "C-synthetic-group"
        customer, staff = "U-synthetic-customer", "U-synthetic-staff"
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO clients (name,phone,case_no,line_user_id) VALUES (%s,%s,%s,%s)",
                ("Synthetic customer", "0900-000-000", case, customer),
            )
            customer_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff (name,status,line_user_id) VALUES (%s,'active',%s)",
                           ("Synthetic caregiver", staff))
            staff_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders (case_no,client_id,staff_id,status) VALUES (%s,%s,%s,'訂單成立')",
                (case, customer_id, staff_id),
            )
            for role, user, identity in (("customer", customer, customer_id), ("staff", staff, staff_id)):
                cursor.execute("INSERT INTO line_platform_users(line_user_id,friend_status) VALUES (%s,'active')",
                               (user,))
                cursor.execute(
                    "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,binding_status,subject_reference)"
                    " VALUES (%s,%s,'bound',%s)", (user, role, str(identity)),
                )
            cursor.execute(
                "INSERT INTO line_order_group_bindings(case_no,group_id,binding_status,aggregate_version) "
                "VALUES (%s,%s,'bound',1)", (case, group),
            )
            cursor.execute(
                "INSERT INTO line_order_group_binding_events(case_no,action,resulting_group_id,expected_version,"
                "resulting_version,actor_id,binding_fingerprint,idempotency_key,correlation_id) "
                "VALUES (%s,'bound',%s,0,1,'synthetic',%s,%s,%s)",
                (case, group, "0"*64, uuid4().hex, uuid4().hex),
            )
        conn.commit()
        repository = MySqlLineOrderGroupBindingRepository(conn)
        targets = repository.membership_targets(case)
        assert tuple(target.line_user_id.value for target in targets) == (customer, staff)
        repository.sync_membership_targets(case, targets)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)

        def transition(user, kind, at=now, version=1, key=None, **options):
            return repository.record_membership_event(
                group_id=group, line_user_id=LineUserId(user), event_type=kind,
                idempotency_key=IdempotencyKey(key or uuid4().hex), occurred_at=at,
                expected_version=ExpectedVersion(version), only_if_changed=True, known_only=True, **options,
            )

        assert transition(customer, "member_joined")
        assert repository.workspace_get(case).status.value == "bound"
        assert not transition(staff, "member_left", require_joined=True)
        assert transition(staff, "member_joined", key="first-staff-member-check")
        assert not transition(staff, "member_joined", key="first-staff-member-check")
        assert repository.workspace_get(case).status.value == "active"
        # No duplicate transition event, but a newer present observation
        # advances the projection's evidence watermark on real MySQL.
        assert not transition(staff, "member_joined", at=now+timedelta(seconds=4))
        assert not transition(staff, "member_joined", at=now+timedelta(seconds=2))
        assert not transition(staff, "member_left", at=now+timedelta(seconds=3), require_joined=True)
        assert repository.workspace_get(case).status.value == "active"
        assert transition(staff, "member_left", at=now+timedelta(seconds=5), require_joined=True)
        assert repository.workspace_get(case).status.value == "attention"
        assert not transition(staff, "member_joined", at=now+timedelta(seconds=1))
        assert not transition(staff, "member_joined", at=now+timedelta(seconds=6), version=2)
        assert transition(staff, "member_joined", at=now+timedelta(seconds=6))
        assert repository.workspace_get(case).status.value == "active"
        assert not transition("U-unrelated", "member_joined", at=now+timedelta(seconds=5))
        conn.commit()
        with conn.cursor() as cursor:
            cursor.execute("SELECT event_type FROM line_order_group_runtime_events WHERE case_no=%s ORDER BY id", (case,))
            assert [row["event_type"] for row in cursor.fetchall()] == [
                "member_joined", "member_joined", "member_left", "member_joined",
            ]
