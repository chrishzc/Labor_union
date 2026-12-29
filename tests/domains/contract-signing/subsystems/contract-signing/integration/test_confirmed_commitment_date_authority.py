"""Exercise actual signing SQL paths against anonymous, disposable facts."""

from contextlib import contextmanager
from datetime import date
import sqlite3
from types import SimpleNamespace

import pytest

from infrastructure.db.external_staff_completion_port import MySqlExternalStaffCompletionPort
from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
from infrastructure.mysql.order_contract_completion_repository import _select_order
from shared_kernel.identities import ActorContext
from subsystems.contract_signing.client_contract_application import _client_template_facts
from subsystems.contract_signing.staff_contract_application import (
    _create_commitment_if_ready,
    _staff_template_facts,
)


class _Connection:
    def __init__(self, raw):
        self.raw = raw
        self.statements = []

    @contextmanager
    def cursor(self):
        cursor = _Cursor(self)
        try:
            yield cursor
        finally:
            cursor.raw.close()


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.raw = connection.raw.cursor()

    def execute(self, statement, parameters=()):
        self.connection.statements.append(statement)
        self.raw.execute(
            statement.replace(" FOR UPDATE", "").replace("%s", "?"),
            tuple(value.isoformat() if isinstance(value, date) else value for value in parameters),
        )

    @staticmethod
    def _read(row):
        if row is None:
            return None
        result = dict(row)
        for key in ("start_date", "end_date", "assigned_start_date", "assigned_end_date", "service_date", "holiday_date"):
            if result.get(key) is not None:
                result[key] = date.fromisoformat(result[key])
        return result

    def fetchone(self):
        return self._read(self.raw.fetchone())

    def fetchall(self):
        return [self._read(row) for row in self.raw.fetchall()]

    @property
    def lastrowid(self):
        return self.raw.lastrowid


@pytest.fixture
def signing_db():
    with sqlite3.connect(":memory:") as raw:
        raw.row_factory = sqlite3.Row
        raw.create_function("JSON_UNQUOTE", 1, lambda value: value)
        raw.executescript(
            """
            CREATE TABLE clients (
                id INTEGER PRIMARY KEY, case_no TEXT, name TEXT, phone TEXT, address TEXT,
                city TEXT, service_time TEXT, service_type TEXT, baby_info TEXT, notes TEXT,
                identity_status TEXT, due_month TEXT, delivery_type TEXT, residence_type TEXT
            );
            CREATE TABLE orders (
                case_no TEXT PRIMARY KEY, client_id INTEGER, start_date TEXT, end_date TEXT,
                service_days INTEGER, service_hours_per_day INTEGER, floor_fee INTEGER,
                status TEXT, contract_identity TEXT, lifecycle_version INTEGER,
                service_start_time TEXT, service_end_time TEXT, service_end_day_offset INTEGER,
                actual_start_date TEXT, actual_end_date TEXT, contract_signing_date TEXT,
                pricing_policy_id INTEGER, pricing_override_event_id INTEGER, pricing_revision INTEGER,
                custom_rest_dates TEXT
            );
            CREATE TABLE staff (id INTEGER PRIMARY KEY, name TEXT, phone TEXT);
            CREATE TABLE beclass_records (
                bound_case_no TEXT, query_no TEXT, birth_date TEXT, survey_details TEXT, admin_notes TEXT
            );
            CREATE TABLE caregiver_matching_plans (id INTEGER PRIMARY KEY, case_no TEXT);
            CREATE TABLE caregiver_matching_plan_segments (
                id INTEGER PRIMARY KEY, plan_id INTEGER, segment_order INTEGER, staff_id INTEGER,
                assigned_start_date TEXT, assigned_end_date TEXT
            );
            CREATE TABLE contract_signing_events (
                case_no TEXT, matching_segment_id INTEGER, event_type TEXT
            );
            CREATE TABLE confirmed_service_date_versions (
                id INTEGER PRIMARY KEY, case_no TEXT, version INTEGER,
                service_day_count INTEGER, is_current INTEGER
            );
            CREATE TABLE confirmed_service_date_days (
                confirmed_version_id INTEGER, ordinal INTEGER, service_date TEXT
            );
            CREATE TABLE holidays (holiday_date TEXT);
            CREATE TABLE precontract_service_commitments (
                id INTEGER PRIMARY KEY, case_no TEXT, matching_plan_id INTEGER UNIQUE,
                commitment_key TEXT UNIQUE, plan_snapshot_sha256 TEXT, created_by TEXT
            );
            CREATE TABLE precontract_service_commitment_days (
                commitment_id INTEGER, matching_segment_id INTEGER, staff_id INTEGER, service_date TEXT
            );
            INSERT INTO clients(id,case_no,name,service_type,identity_status)
                VALUES(1,'OLD-CASE','Synthetic actual customer','連續服務','一般市民');
            INSERT INTO clients(id,case_no,name,service_type,identity_status)
                VALUES(2,'NEW-CASE','Synthetic unrelated case-number row','週休2日','非市民');
            INSERT INTO orders(case_no,client_id,start_date,end_date,service_days,
                service_hours_per_day,floor_fee,status,lifecycle_version,pricing_revision)
                VALUES('NEW-CASE',1,'2027-06-08','2027-06-10',2,8,0,'洽談中',1,0);
            INSERT INTO staff VALUES (10,'Synthetic caregiver A',''),(20,'Synthetic caregiver B','');
            INSERT INTO caregiver_matching_plans VALUES (1,'NEW-CASE');
            INSERT INTO caregiver_matching_plan_segments VALUES
                (11,1,1,10,'2027-06-08','2027-06-08'),
                (12,1,2,20,'2027-06-09','2027-06-10');
            INSERT INTO contract_signing_events VALUES
                ('NEW-CASE',11,'signed_received'),('NEW-CASE',12,'signed_received');
            """
        )
        yield _Connection(raw)


def _confirmed(connection, days, *, count=2, current=1):
    connection.raw.execute(
        "INSERT INTO confirmed_service_date_versions VALUES (5,'NEW-CASE',2,?,?)",
        (count, current),
    )
    # Insert reverse order so the production query's ordinal ordering matters.
    for ordinal, day in reversed(list(enumerate(days, 1))):
        connection.raw.execute("INSERT INTO confirmed_service_date_days VALUES (5,?,?)", (ordinal, day))


def _ensure(connection, entry):
    if entry == "manual":
        return _create_commitment_if_ready(connection, "NEW-CASE", 1, "synthetic")
    command = SimpleNamespace(case_no="NEW-CASE", matching_plan_id=1, actor=ActorContext("synthetic"))
    return MySqlExternalStaffCompletionPort(connection)._ensure_commitment(command)


def _days(connection, commitment):
    return [
        tuple(row)
        for row in connection.raw.execute(
            "SELECT matching_segment_id,staff_id,service_date "
            "FROM precontract_service_commitment_days WHERE commitment_id=? ORDER BY service_date",
            (commitment,),
        )
    ]


@pytest.mark.parametrize("entry", ["manual", "external"])
@pytest.mark.parametrize("days,holiday", [
    (("2027-06-08", "2027-06-09"), "2027-06-09"),  # national holiday worked
    (("2027-06-08", "2027-06-10"), None),           # manual rest on June 9
])
def test_confirmed_dates_write_exact_commitment_days_and_replay(signing_db, entry, days, holiday):
    signing_db.raw.execute(
        "INSERT INTO confirmed_service_date_versions VALUES (4,'NEW-CASE',1,2,NULL)"
    )
    signing_db.raw.executemany(
        "INSERT INTO confirmed_service_date_days VALUES (4,?,?)",
        [(1, "2027-05-01"), (2, "2027-05-02")],
    )
    _confirmed(signing_db, days)
    if holiday is not None:
        signing_db.raw.execute("INSERT INTO holidays VALUES (?)", (holiday,))
    commitment = _ensure(signing_db, entry)
    assert _ensure(signing_db, entry) == commitment
    assert _days(signing_db, commitment) == [(11, 10, days[0]), (12, 20, days[1])]
    assert signing_db.raw.execute("SELECT COUNT(*) FROM precontract_service_commitments").fetchone()[0] == 1
    assert any("confirmed_service_date_versions" in sql and "is_current=1" in sql and sql.endswith("FOR UPDATE")
               for sql in signing_db.statements)
    assert any("confirmed_service_date_days" in sql and "ORDER BY ordinal" in sql and sql.endswith("FOR UPDATE")
               for sql in signing_db.statements)
    assert not any("FROM holidays" in sql for sql in signing_db.statements)


@pytest.mark.parametrize("days,count,current,segment_change", [
    (("2027-06-08",), 2, 1, None),              # incomplete detail
    (("2027-06-08", "2027-06-09"), 3, 1, None), # stale header
    (("2027-06-08", "2027-06-08"), 2, 1, None), # duplicate detail
    (("2027-06-08", "2027-06-09"), 2, None, None), # invalidated prior confirmation
    (("2027-06-08", "2027-06-11"), 2, 1, None), # uncovered date
    (("2027-06-08", "2027-06-09"), 2, 1, "overlap"),
])
def test_inconsistent_confirmation_cannot_fall_back_or_create_commitment(signing_db, days, count, current, segment_change):
    _confirmed(signing_db, days, count=count, current=current)
    if segment_change == "overlap":
        signing_db.raw.execute("UPDATE caregiver_matching_plan_segments SET assigned_end_date='2027-06-09' WHERE id=11")
    with pytest.raises(ValueError, match="precontract_service_days_mismatch"):
        _ensure(signing_db, "external")
    assert signing_db.raw.execute("SELECT COUNT(*) FROM precontract_service_commitments").fetchone()[0] == 0
    assert signing_db.raw.execute("SELECT COUNT(*) FROM precontract_service_commitment_days").fetchone()[0] == 0


def test_never_confirmed_legacy_case_keeps_holiday_rule(signing_db):
    signing_db.raw.execute("INSERT INTO holidays VALUES ('2027-06-09')")
    commitment = _ensure(signing_db, "external")
    assert _days(signing_db, commitment) == [(11, 10, "2027-06-08"), (12, 20, "2027-06-10")]


@pytest.mark.parametrize("client_case", ["OLD-CASE", None])
def test_contract_facts_resolve_order_owner_not_a_different_clients_case_number(signing_db, client_case):
    signing_db.raw.execute("UPDATE clients SET case_no=? WHERE id=1", (client_case,))
    commitment = _ensure(signing_db, "external")
    client_facts = _client_template_facts(signing_db, "NEW-CASE", {"commitment_id": commitment})
    staff_facts = _staff_template_facts(signing_db, "NEW-CASE", {
        "staff_id": 10, "assigned_start_date": date(2027, 6, 8), "assigned_end_date": date(2027, 6, 8)
    })
    case_facts = MySqlContractContextRepository(signing_db).load_case_facts("NEW-CASE")
    with signing_db.cursor() as cursor:
        completion_order = _select_order(cursor, "NEW-CASE", lock=True)
    assert client_facts["client_name"] == staff_facts["client_name"] == case_facts["client_name"] == "Synthetic actual customer"
    assert case_facts["client_id"] == 1
    assert completion_order["client_identity_status"] == "一般市民"

def test_missing_canonical_owner_never_falls_back_to_case_number(signing_db):
    commitment = _ensure(signing_db, "external")
    signing_db.raw.execute("UPDATE orders SET client_id=99 WHERE case_no='NEW-CASE'")
    with pytest.raises(ValueError, match="contract_signing_case_facts_not_found"):
        _client_template_facts(signing_db, "NEW-CASE", {"commitment_id": commitment})
    with pytest.raises(ValueError, match="contract_signing_case_facts_not_found"):
        _staff_template_facts(signing_db, "NEW-CASE", {
            "staff_id": 10, "assigned_start_date": date(2027, 6, 8), "assigned_end_date": date(2027, 6, 8)
        })
    assert MySqlContractContextRepository(signing_db).load_case_facts("NEW-CASE") is None
    with signing_db.cursor() as cursor, pytest.raises(ValueError, match="order_not_found"):
        _select_order(cursor, "NEW-CASE", lock=True)
