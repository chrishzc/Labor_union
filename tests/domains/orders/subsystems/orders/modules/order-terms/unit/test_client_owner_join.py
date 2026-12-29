"""Execute the affected owner queries against real SQL with a misleading legacy case key.

The deployed MySQL schema has independent FKs for orders.case_no and
orders.client_id.  A legacy row may satisfy the former even when the order's
actual client is a different row (whose case_no may also be NULL).
"""
from contextlib import closing
from datetime import date
import sqlite3
from types import SimpleNamespace

import pytest

from domains.bootstrap.case_architecture import BootstrapDomainError, BootstrapIssue
from infrastructure.mysql import case_architecture_bootstrap_repository as bootstrap
from infrastructure.mysql import order_terms_read_model as terms
from infrastructure.mysql.precontract_matching_plan_sync import query_precontract_matching_plan
from subsystems.bootstrap.case_architecture_status import CaseArchitectureBootstrapStatusService


START = date(2027, 1, 8)  # Friday
END = date(2027, 1, 11)   # Monday, following the actual client's weekend rest
IDENTITY = "社福"
LEGACY_IDENTITY = "一般市民"
MODE = "週休2日"
_READERS = ("matching", "calendar", "order", "payment", "bootstrap-status", "bootstrap-order")


class _Cursor:
    """Translate only driver placeholder/locking syntax, never JOIN logic."""

    def __init__(self, db):
        self.cursor = db.cursor()

    def execute(self, sql, args=()):
        self.cursor.execute(sql.removesuffix(" FOR UPDATE").replace("%s", "?").replace("%%", "%"), args)

    @property
    def lastrowid(self):
        return self.cursor.lastrowid

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cursor.close()


class _Connection:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _Cursor(self.db)


def seed_owner_join(cursor, case, owner_case, *, missing_owner=False):
    # Real MySQL's legacy case_no FK needs this row even if it is not the order owner.
    if owner_case != case:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status,service_type,created_at) "
            "VALUES(%s,'Synthetic legacy case marker',%s,'連續服務','2026-12-01 00:00:00')",
            (case, LEGACY_IDENTITY),
        )
    cursor.execute(
        "INSERT INTO clients(case_no,name,identity_status,service_type,created_at) "
        "VALUES(%s,'Synthetic canonical owner',%s,%s,'2026-12-15 00:00:00')",
        (owner_case, IDENTITY, MODE),
    )
    owner_id = cursor.lastrowid
    if owner_case is not None and owner_case != case:
        cursor.execute(
            "INSERT INTO beclass_records(client_id,bound_case_no,query_no,survey_details) "
            "VALUES(%s,%s,%s,%s)",
            (owner_id, owner_case, owner_case, '{"特殊計費:胎數":"雙胞胎"}'),
        )
    cursor.execute(
        "INSERT INTO beclass_records(client_id,bound_case_no,query_no,survey_details) "
        "VALUES(%s,%s,%s,%s)",
        (owner_id, case, case, '{"特殊計費:胎數":"單胞胎"}'),
    )
    cursor.execute(
        "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
        "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,"
        "service_end_time,service_end_day_offset) VALUES(%s,%s,'洽談中',0,%s,%s,2,8,0,0,"
        "'09:00:00','17:00:00',0)",
        (case, 999999 if missing_owner else owner_id, START, END),
    )
    cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic matching caregiver','active')")
    staff_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
        "VALUES(%s,1,'proposed',1,%s,%s,'synthetic')",
        (case, START, END),
    )
    cursor.execute(
        "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,"
        "assigned_start_date,assigned_end_date) VALUES(%s,1,%s,%s,%s)",
        (cursor.lastrowid, staff_id, START, END),
    )
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,0)", (case,))
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
        "source_event_identity,idempotency_key,actor,reason) "
        "VALUES(%s,'synthetic',350,0,%s,%s,0,%s,%s,'synthetic','synthetic fixture')",
        (case, START, START, case + ":terms", case + ":terms"),
    )
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
        "VALUES(%s,'synthetic',350,0,%s,%s,%s)",
        (case, START, START, cursor.lastrowid),
    )


def assert_owner_reader(connection, case, reader, *, lock):
    with connection.cursor() as cursor:
        if reader == "matching":
            result = query_precontract_matching_plan(cursor, case, lock=lock)
            assert result.status == "unchanged"
            assert result.expected_service_dates == (START.isoformat(), END.isoformat())
        elif reader == "calendar":
            assert terms._load_preassignment_finance_service_dates(
                cursor, case, SimpleNamespace(planned_start_date=START, service_days=2), lock=lock,
            ) == (START, END)
        elif reader == "order":
            for include_mode in (False, True):
                row = terms.select_order(cursor, case, lock=lock, include_service_mode=include_mode)
                assert row["client_identity_status"] == IDENTITY
                if include_mode:
                    assert row["service_mode"] == MODE
        elif reader == "payment":
            row = terms._select_client_payment_terms(cursor, case, lock)
            assert row["identity_status"] == IDENTITY
            assert row["client_hourly_rate_ntd"] == 350
            assert row["deposit_service_days"] == 0
        elif reader == "bootstrap-status":
            status = CaseArchitectureBootstrapStatusService(connection)
            assert status._load_case_state(case)["identity_status"] == IDENTITY
            # A standalone terms account is still partial, not an invented ready case.
            result = status.query(case)
            assert not result.ready
            assert result.domain_blockers == ("case_architecture_bootstrap_partial",)
        elif reader == "bootstrap-order":
            row = bootstrap._select_order(cursor, case, lock)
            facts = bootstrap._order_facts(row)
            assert facts.source_identity_status == IDENTITY
            # A previous case of this same client has its own survey facts.
            assert facts.multi_birth_count == "單胞胎"
        else:
            raise AssertionError(reader)


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE clients(id INTEGER PRIMARY KEY, case_no TEXT UNIQUE, name TEXT, identity_status TEXT,
                service_type TEXT, created_at TIMESTAMP);
            CREATE TABLE orders(case_no TEXT PRIMARY KEY, client_id INTEGER, status TEXT, lifecycle_version INTEGER,
                start_date DATE, end_date DATE, actual_start_date DATE, actual_end_date DATE, contract_signing_date DATE,
                custom_rest_dates TEXT, service_days INTEGER, service_hours_per_day INTEGER, requires_cooking INTEGER,
                floor_fee INTEGER, service_start_time TEXT, service_end_time TEXT, service_end_day_offset INTEGER,
                staff_payment_due_date DATE, pricing_policy_id INTEGER, pricing_override_event_id INTEGER,
                pricing_revision INTEGER DEFAULT 0);
            CREATE TABLE staff(id INTEGER PRIMARY KEY, name TEXT,status TEXT);
            CREATE TABLE case_staff_assignments(id INTEGER PRIMARY KEY, case_no TEXT);
            CREATE TABLE caregiver_matching_plans(id INTEGER PRIMARY KEY, case_no TEXT, version INTEGER, status TEXT,
                is_active INTEGER, start_date DATE, end_date DATE, created_by TEXT, communication_version INTEGER DEFAULT 0);
            CREATE TABLE caregiver_matching_plan_segments(id INTEGER PRIMARY KEY, plan_id INTEGER, segment_order INTEGER,
                staff_id INTEGER, assigned_start_date DATE, assigned_end_date DATE);
            CREATE TABLE confirmed_service_date_versions(id INTEGER, case_no TEXT, is_current INTEGER,
                version INTEGER, confirmed_at_utc TIMESTAMP, invalidated_at_utc TIMESTAMP);
            CREATE TABLE confirmed_service_date_days(confirmed_version_id INTEGER, ordinal INTEGER, service_date DATE);
            CREATE TABLE precontract_service_commitments(id INTEGER,case_no TEXT);
            CREATE TABLE contract_external_signing_sessions(id INTEGER,case_no TEXT,session_state TEXT);
            CREATE TABLE contract_signing_events(id INTEGER,case_no TEXT,event_type TEXT);
            CREATE TABLE staff_schedule(case_no TEXT, work_date DATE, effective_marker INTEGER,is_work_day INTEGER);
            CREATE TABLE order_service_data_locks(case_no TEXT);
            CREATE TABLE client_finance_accounts(case_no TEXT, aggregate_version INTEGER);
            CREATE TABLE client_payment_terms_events(id INTEGER PRIMARY KEY,case_no TEXT,policy_version TEXT,
                client_hourly_rate_ntd INTEGER,deposit_service_days INTEGER,deposit_due_date DATE,
                first_payment_due_date DATE,expected_account_version INTEGER,source_event_identity TEXT,
                idempotency_key TEXT,actor TEXT,reason TEXT);
            CREATE TABLE client_payment_terms(case_no TEXT,policy_version TEXT,client_hourly_rate_ntd INTEGER,
                deposit_service_days INTEGER,deposit_due_date DATE,first_payment_due_date DATE,
                second_payment_due_date DATE,current_event_id INTEGER);
            CREATE TABLE client_obligations(case_no TEXT,obligation_identity TEXT,source_obligation_identity TEXT,
                obligation_type TEXT,direction TEXT,status TEXT,current_event_id INTEGER);
            CREATE TABLE client_obligation_events(id INTEGER,case_no TEXT,obligation_identity TEXT,after_amount_ntd INTEGER);
            CREATE TABLE client_receipt_overage_dispositions(refund_obligation_identity TEXT);
            CREATE TABLE payroll_case_accounts(case_no TEXT);
            CREATE TABLE case_payroll_rate_policy_snapshots(case_no TEXT);
            CREATE TABLE case_architecture_bootstrap_events(case_no TEXT);
            CREATE TABLE scheduling_aggregates(case_no TEXT,aggregate_version INTEGER,generation_counter INTEGER);
            CREATE TABLE beclass_records(id INTEGER PRIMARY KEY, client_id INTEGER, bound_case_no TEXT,
                query_no TEXT,survey_details TEXT);
            CREATE TABLE beclass_record_correction_states(beclass_record_id INTEGER,effective_values_json TEXT);
        """)
        yield conn


@pytest.mark.parametrize("reader", _READERS)
@pytest.mark.parametrize("owner_case", ("SYNTH-OTHER-CASE", None, "SYNTH-CASE"))
@pytest.mark.parametrize("lock", (False, True))
def test_case_readers_use_canonical_client_id_not_legacy_case_no(db, reader, owner_case, lock):
    connection = _Connection(db)
    with connection.cursor() as cursor:
        seed_owner_join(cursor, "SYNTH-CASE", owner_case)
    before = db.total_changes
    assert_owner_reader(connection, "SYNTH-CASE", reader, lock=lock)
    assert db.total_changes == before


@pytest.mark.parametrize("reader", _READERS)
def test_missing_owner_cannot_fall_back_to_a_different_client(db, reader):
    # Missing IDs cannot be created under the real MySQL FK constraints, but this
    # deliberately corrupt SQL fixture verifies the reader fails closed.
    connection = _Connection(db)
    with connection.cursor() as cursor:
        seed_owner_join(cursor, "SYNTH-CASE", None, missing_owner=True)
        before = db.total_changes
        if reader == "matching":
            with pytest.raises(ValueError, match="^order_not_found$"):
                query_precontract_matching_plan(cursor, "SYNTH-CASE", lock=True)
        elif reader == "calendar":
            with pytest.raises(ValueError, match="^order_not_found$"):
                terms._load_preassignment_finance_service_dates(
                    cursor, "SYNTH-CASE", SimpleNamespace(planned_start_date=START, service_days=2), lock=True,
                )
        elif reader == "order":
            with pytest.raises(ValueError, match="^order_not_found$"):
                terms.select_order(cursor, "SYNTH-CASE", lock=True)
        elif reader == "payment":
            with pytest.raises(ValueError, match="^client_finance_bootstrap_required$"):
                terms._select_client_payment_terms(cursor, "SYNTH-CASE", True)
        elif reader == "bootstrap-status":
            with pytest.raises(ValueError, match="^case_not_found$"):
                CaseArchitectureBootstrapStatusService(connection).query("SYNTH-CASE")
        elif reader == "bootstrap-order":
            with pytest.raises(BootstrapDomainError) as exc:
                bootstrap._select_order(cursor, "SYNTH-CASE", True)
            assert exc.value.issue is BootstrapIssue.CASE_NOT_FOUND
        assert db.total_changes == before


def test_matching_canonical_dates_still_cannot_rewrite_signed_plan(db):
    connection = _Connection(db)
    with connection.cursor() as cursor:
        seed_owner_join(cursor, "SYNTH-CASE", None)
        cursor.execute(
            "UPDATE caregiver_matching_plan_segments SET assigned_end_date=%s", (START,),
        )
        cursor.execute(
            "INSERT INTO contract_signing_events (case_no,id,event_type) VALUES(%s,1,'signed_received')",
            ("SYNTH-CASE",),
        )
        before = db.total_changes
        result = query_precontract_matching_plan(cursor, "SYNTH-CASE", lock=True)
        assert result.status == "manual_required"
        assert result.reason_code == "signing_or_commitment_locked"
        assert result.expected_service_dates == (START.isoformat(), END.isoformat())
        assert not result.can_align
        assert db.total_changes == before
