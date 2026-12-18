"""Contract tests for the canonical Staff Payables self-service query."""

from datetime import date
from contextlib import closing, contextmanager
from decimal import Decimal
import re
import sqlite3
from types import SimpleNamespace

import pytest

from infrastructure.mysql.staff_payout_self_service_query_repository import (
    MySqlStaffPayoutSelfServiceRepository,
)


def test_mysql_query_reads_canonical_obligations_and_ledger() -> None:
    obligation = {
        "assignment_id": 17,
        "case_no": "CASE-7",
        "staff_id": 3,
        "obligation_identity": "obligation:17",
        "due_date": date(2026, 8, 15),
        "total_payable_ntd": 3000,
        "net_paid_ntd": 3000,
        "balance_ntd": 0,
        "projection_status": "completed",
        "effective_total_ntd": 3000,
        "has_installments": 0,
    }
    transaction = {
        "obligation_identity": "obligation:17",
        "assignment_id": 17,
        "case_no": "CASE-7",
        "due_date": date(2026, 8, 15),
        "event_type": "payout",
        "occurred_on": date(2026, 8, 14),
        "format_id": "sinopac",
        "allocated_amount_ntd": 3000,
    }

    class Cursor:
        def __init__(self):
            self.results = iter(([obligation], [transaction]))
            self.executed = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            self.executed.append((sql, params))

        def fetchall(self):
            return next(self.results)

    cursor = Cursor()
    connection = SimpleNamespace(cursor=lambda: cursor)

    items = MySqlStaffPayoutSelfServiceRepository(
        connection
    ).query_by_staff_and_payment_month(3, 2026, 8)

    assert items[0].paid_at == date(2026, 8, 14)
    assert items[0].amount_remaining == Decimal("0")
    assert items[0].transactions[0].amount == Decimal("3000")
    assert "FROM staff_obligations obligations" in cursor.executed[0][0]
    assert "staff_payable_projections" in cursor.executed[0][0]
    assert "staff_payout_events" in cursor.executed[1][0]
    assert cursor.executed[0][1] == (3,)


_SCHEMA = """
    CREATE TABLE staff_obligations (
        assignment_id INTEGER, case_no TEXT, staff_id INTEGER, due_date TEXT,
        obligation_identity TEXT, amount_due_ntd INTEGER, direction TEXT, status TEXT,
        source_obligation_identity TEXT, payroll_version INTEGER DEFAULT 0
    );
    CREATE TABLE staff_payable_projections (
        obligation_identity TEXT, obligation_amount_ntd INTEGER,
        net_paid_ntd INTEGER, balance_ntd INTEGER, status TEXT
    );
    CREATE TABLE payroll_amount_controls (
        obligation_identity TEXT, effective_ntd INTEGER, settlement_base_ntd INTEGER
    );
    CREATE TABLE staff_obligation_installments (
        obligation_identity TEXT, funding_kind TEXT, amount_ntd INTEGER, due_date TEXT
    );
    CREATE TABLE finance_import_rows (id INTEGER, format_id TEXT);
    CREATE TABLE staff_payout_events (
        id INTEGER, event_type TEXT, occurred_on TEXT,
        finance_import_row_id INTEGER, reversal_of_event_id INTEGER
    );
    CREATE TABLE staff_payout_obligation_links (
        obligation_identity TEXT, payout_event_id INTEGER, allocated_amount_ntd INTEGER
    );
    CREATE TABLE finance_case_accounting_markers (
        case_no TEXT, accounting_snapshot TEXT
    );
    CREATE TABLE historical_staff_payout_projections (
        obligation_identity TEXT, amount_snapshot_ntd INTEGER, obligation_payroll_version INTEGER
    );
"""


def _mysql_root_sql_to_sqlite(sql: str) -> str:
    sql = sql.replace("%s", "?").replace("AS BINARY)", "AS TEXT)")
    sql = re.sub(
        r"JSON_TABLE\(\s*m\.accounting_snapshot,\s*'\$\.amounts\[\*\]'\s*COLUMNS\s*\(\s*"
        r"line_identity\s+VARCHAR\(255\)\s+PATH\s+'\$\.identity',\s*"
        r"settled_ntd\s+BIGINT\s+PATH\s+'\$\.root_settled_ntd'\s+DEFAULT\s+'0'\s+ON\s+EMPTY\s*\)\s*\)\s*root_line",
        "json_each(m.accounting_snapshot, '$.amounts') root_line",
        sql,
        flags=re.DOTALL,
    )
    sql = sql.replace("root_line.line_identity", "json_extract(root_line.value, '$.identity')")
    return sql.replace(
        "root_line.settled_ntd",
        "COALESCE(CAST(json_extract(root_line.value, '$.root_settled_ntd') AS INTEGER), 0)",
    )


def _repository(database):
    database.create_function(
        "GREATEST", -1, lambda *xs: None if any(x is None for x in xs) else max(xs)
    )

    @contextmanager
    def cursor():
        with closing(database.cursor()) as current:
            yield SimpleNamespace(
                execute=lambda sql, params: current.execute(_mysql_root_sql_to_sqlite(sql), params),
                fetchall=lambda: [dict(row) for row in current.fetchall()],
            )

    return MySqlStaffPayoutSelfServiceRepository(SimpleNamespace(cursor=cursor))


@pytest.mark.parametrize(
    ("payouts", "reopened", "projection_status", "expected_status", "remaining"),
    [
        ((), 0, None, "payable", 3000),
        ((1200,), 0, "partially_paid", "partially_paid", 1800),
        ((1200, 1800), 0, "completed", "completed", 0),
        ((1200, 1800), 500, "partially_paid", "partially_paid", 500),
        ((1200,), 1200, "payable", "payable", 3000),
        ((1200,), 0, "anomaly", "anomaly", 1800),
    ],
    ids=["unpaid", "partial", "paid-by-top-up", "partial-after-return", "unpaid-after-return", "anomaly"],
)
def test_query_preserves_payment_status_and_canonical_remaining(
    payouts, reopened, projection_status, expected_status, remaining
) -> None:
    # Execute the production aggregate SQL so a collapsed partial-payment CASE fails.
    with closing(sqlite3.connect(":memory:")) as database:
        database.row_factory = sqlite3.Row
        database.executescript(_SCHEMA + """
            INSERT INTO staff_obligations (
                assignment_id, case_no, staff_id, due_date, obligation_identity,
                amount_due_ntd, direction, status, source_obligation_identity
            ) VALUES
                (17, 'CASE-7', 3, '2026-08-15', 'obligation:17', 3000, 'payable_to_staff', 'open', NULL),
                (18, 'OTHER-STAFF', 4, '2026-08-15', 'obligation:18', 9000, 'payable_to_staff', 'open', NULL),
                (19, 'OTHER-MONTH', 3, '2026-09-15', 'obligation:19', 9000, 'payable_to_staff', 'open', NULL);
        """)
        if projection_status is not None:
            database.execute(
                "INSERT INTO staff_payable_projections VALUES (?, ?, ?, ?, ?)",
                ("obligation:17", 3000, sum(payouts) - reopened, remaining, projection_status),
            )
        events = [("payout", amount) for amount in payouts]
        if reopened:
            events.append(("return", reopened))
        for event_id, (event_type, amount) in enumerate(events, 1):
            database.execute(
                "INSERT INTO staff_payout_events (id, event_type, occurred_on) VALUES (?, ?, ?)",
                (event_id, event_type, "2026-08-14"),
            )
            database.execute(
                "INSERT INTO staff_payout_obligation_links VALUES (?, ?, ?)",
                ("obligation:17", event_id, amount),
            )

        changes_before = database.total_changes
        items = _repository(database).query_by_staff_and_payment_month(3, 2026, 8)

        assert len(items) == 1
        assert items[0].case_no == "CASE-7"
        assert items[0].payment_status == expected_status
        assert items[0].total_payable == Decimal("3000")
        assert items[0].amount_paid == Decimal(sum(payouts) - reopened)
        assert items[0].amount_remaining == Decimal(remaining)
        assert sum((event.amount for event in items[0].transactions), Decimal(0)) == items[0].amount_paid
        assert database.total_changes == changes_before


def test_handover_difference_links_do_not_inflate_original_paid_transactions() -> None:
    with closing(sqlite3.connect(":memory:")) as database:
        database.row_factory = sqlite3.Row
        database.executescript(_SCHEMA + """
            INSERT INTO staff_obligations (
                assignment_id, case_no, staff_id, due_date, obligation_identity,
                amount_due_ntd, direction, status, source_obligation_identity
            ) VALUES
                (17, 'CASE-7', 3, '2026-08-15', 'obligation:17', 3000, 'payable_to_staff', 'open', NULL),
                (17, 'CASE-7', 3, '2026-08-15', 'staff-handover:17', 600, 'payable_to_staff', 'open', 'obligation:17');
            INSERT INTO staff_payable_projections VALUES ('obligation:17', 3000, 2700, 300, 'partially_paid');
            INSERT INTO staff_payout_events VALUES
                (1, 'payout', '2026-08-14', NULL, NULL),
                (2, 'return', '2026-08-15', NULL, 1);
            INSERT INTO staff_payout_obligation_links VALUES
                ('obligation:17', 1, 3000), ('obligation:17', 2, 300), ('staff-handover:17', 1, 600);
        """)
        item, = _repository(database).query_by_staff_and_payment_month(3, 2026, 8)
        assert item.total_payable == Decimal("3600")
        assert item.amount_paid == Decimal("2700")
        assert item.amount_remaining == Decimal("900")
        assert [transaction.amount for transaction in item.transactions] == [Decimal("3000"), Decimal("-300")]


def test_unscheduled_obligations_stay_out_of_month_list_and_query_separately() -> None:
    with closing(sqlite3.connect(":memory:")) as database:
        database.row_factory = sqlite3.Row
        database.executescript(_SCHEMA + """
            INSERT INTO staff_obligations (
                assignment_id, case_no, staff_id, due_date, obligation_identity,
                amount_due_ntd, direction, status, source_obligation_identity
            ) VALUES
                (17, 'CASE-SCHEDULED', 3, '2026-08-15', 'obligation:17', 3000, 'payable_to_staff', 'open', NULL),
                (18, 'CASE-UNDATED', 3, NULL, 'obligation:18', 24000, 'payable_to_staff', 'open', NULL),
                (19, 'CASE-OTHER-STAFF', 4, NULL, 'obligation:19', 9000, 'payable_to_staff', 'open', NULL);
        """)

        repo = _repository(database)
        monthly = repo.query_by_staff_and_payment_month(3, 2026, 8)
        unscheduled = repo.query_unscheduled_by_staff(3)

        assert [item.case_no for item in monthly] == ["CASE-SCHEDULED"]
        assert len(unscheduled) == 1
        assert unscheduled[0].case_no == "CASE-UNDATED"
        assert unscheduled[0].due_date is None
        assert unscheduled[0].total_payable == Decimal("24000")
        assert unscheduled[0].payment_status == "payable"


def _cross_month_database(subsidy_due="2026-12-15"):
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    database.executescript(_SCHEMA + f"""
        INSERT INTO staff_obligations (
            assignment_id, case_no, staff_id, due_date, obligation_identity,
            amount_due_ntd, direction, status, source_obligation_identity
        ) VALUES
            (17, 'CASE-492', 3, '2026-11-15', 'obligation:17', 48000, 'payable_to_staff', 'open', NULL),
            (18, 'CASE-OTHER-STAFF', 4, '2026-12-15', 'obligation:18', 9000, 'payable_to_staff', 'open', NULL);
        INSERT INTO staff_payable_projections VALUES
            ('obligation:17', 48000, 36000, 12000, 'partially_paid');
        INSERT INTO staff_obligation_installments VALUES
            ('obligation:17', 'client', 36000, '2026-11-15'),
            ('obligation:17', 'subsidy', 12000, {subsidy_due!r});
        INSERT INTO finance_import_rows VALUES (1, 'sinopac');
        INSERT INTO staff_payout_events VALUES (1, 'payout', '2026-11-14', 1, NULL);
        INSERT INTO staff_payout_obligation_links VALUES ('obligation:17', 1, 36000);
    """)
    return database


def test_cross_month_installments_attribute_each_portion_to_its_own_month() -> None:
    with closing(_cross_month_database()) as database:
        repo = _repository(database)

        november = repo.query_by_staff_and_payment_month(3, 2026, 11)
        december = repo.query_by_staff_and_payment_month(3, 2026, 12)

        assert len(november) == 1
        assert november[0].total_payable == Decimal("36000")
        assert november[0].amount_paid == Decimal("36000")
        assert november[0].amount_remaining == Decimal("0")
        assert november[0].payment_status == "completed"
        assert november[0].paid_at == date(2026, 11, 14)
        assert sum((event.amount for event in november[0].transactions), Decimal(0)) == Decimal("36000")

        assert len(december) == 1
        assert december[0].case_no == "CASE-492"
        assert december[0].total_payable == Decimal("12000")
        assert december[0].amount_paid == Decimal("0")
        assert december[0].amount_remaining == Decimal("12000")
        assert december[0].payment_status == "payable"
        assert december[0].transactions == ()


def test_same_month_installments_sum_once_without_adding_the_root_total() -> None:
    with closing(_cross_month_database(subsidy_due="2026-11-15")) as database:
        items = _repository(database).query_by_staff_and_payment_month(3, 2026, 11)

        assert len(items) == 1
        assert items[0].total_payable == Decimal("48000")
        assert items[0].amount_paid == Decimal("36000")
        assert items[0].amount_remaining == Decimal("12000")
        assert items[0].payment_status == "partially_paid"


def test_unconfirmed_installment_split_keeps_one_main_payable_without_guessing_months() -> None:
    with closing(_cross_month_database()) as database:
        database.execute(
            "UPDATE staff_obligation_installments SET amount_ntd=11000 "
            "WHERE obligation_identity='obligation:17' AND funding_kind='subsidy'"
        )
        repo = _repository(database)

        november = repo.query_by_staff_and_payment_month(3, 2026, 11)
        december = repo.query_by_staff_and_payment_month(3, 2026, 12)

        assert len(november) == 1
        assert november[0].total_payable == Decimal("48000")
        assert november[0].amount_paid == Decimal("36000")
        assert november[0].amount_remaining == Decimal("12000")
        assert november[0].due_date == date(2026, 11, 15)
        assert sum((event.amount for event in november[0].transactions), Decimal(0)) == Decimal("36000")
        assert december == ()


def test_undated_installment_portion_appears_only_in_unscheduled_query() -> None:
    with closing(_cross_month_database()) as database:
        database.execute(
            "UPDATE staff_obligation_installments SET due_date=NULL "
            "WHERE obligation_identity='obligation:17' AND funding_kind='subsidy'"
        )
        repo = _repository(database)

        november = repo.query_by_staff_and_payment_month(3, 2026, 11)
        december = repo.query_by_staff_and_payment_month(3, 2026, 12)
        unscheduled = repo.query_unscheduled_by_staff(3)

        assert [item.total_payable for item in november] == [Decimal("36000")]
        assert december == ()
        assert len(unscheduled) == 1
        assert unscheduled[0].total_payable == Decimal("12000")
        assert unscheduled[0].amount_remaining == Decimal("12000")
        assert unscheduled[0].due_date is None
