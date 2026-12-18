"""Verify cancelled order original stage receivables are excluded from monthly accounting."""

from __future__ import annotations

from datetime import date
import json
import sqlite3

import pytest

from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
from subsystems.client_finance.case_accounting_query import ClientAccountingItem
from subsystems.finance_import.accounting_workspace import CaseAccounting
from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem


class _SqliteMysqlCursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._rows: list[dict[str, object]] = []

    def __enter__(self) -> _SqliteMysqlCursor:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        adapted_sql = sql.replace("%s", "?")
        adapted_params = tuple(
            value.isoformat() if isinstance(value, date) else value for value in params
        )
        cur = self._conn.execute(adapted_sql, adapted_params)
        self._rows = [dict(row) for row in cur.fetchall()]

    def fetchall(self) -> list[dict[str, object]]:
        return self._rows


class _SqliteMysqlConnection:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def cursor(self) -> _SqliteMysqlCursor:
        return _SqliteMysqlCursor(self._conn)


def _setup_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.create_function("JSON_QUOTE", 1, lambda val: json.dumps(val))
    conn.create_function(
        "JSON_CONTAINS",
        2,
        lambda arr_json, item_json: int(
            json.loads(item_json) in (json.loads(arr_json) or [])
        )
        if arr_json
        else 0,
    )
    conn.executescript(
        """
        CREATE TABLE orders (
            case_no TEXT PRIMARY KEY,
            client_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            actual_end_date TEXT,
            end_date TEXT
        );
        CREATE TABLE staff_schedule (
            case_no TEXT,
            work_date TEXT,
            effective_marker INTEGER,
            is_work_day INTEGER
        );
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE client_obligations (
            obligation_identity TEXT PRIMARY KEY,
            case_no TEXT NOT NULL,
            direction TEXT NOT NULL,
            obligation_type TEXT NOT NULL,
            status TEXT NOT NULL,
            due_date TEXT
        );
        CREATE TABLE staff_obligations (
            obligation_identity TEXT PRIMARY KEY,
            case_no TEXT NOT NULL,
            status TEXT NOT NULL,
            due_date TEXT
        );
        CREATE TABLE staff_obligation_installments (
            obligation_identity TEXT NOT NULL,
            amount_ntd INTEGER NOT NULL,
            due_date TEXT
        );
        CREATE TABLE client_over_refund_recoveries (
            case_no TEXT NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE staff_overpayment_recoveries (
            recovery_identity TEXT PRIMARY KEY,
            source_obligation_identities TEXT
        );
        CREATE TABLE finance_case_accounting_markers (
            case_no TEXT PRIMARY KEY
        );
        """
    )
    return conn


def _stage_client_items(case_no: str, *, prior_due: str = "2026-11-15", current_due: str = "2026-12-15") -> tuple[ClientAccountingItem, ...]:
    return (
        ClientAccountingItem(
            f"{case_no}:deposit", "receivable", "訂金", "客戶", 12000, 0, False, "1", prior_due,
            payment_stage="deposit", obligation_type="deposit",
        ),
        ClientAccountingItem(
            f"{case_no}:first", "receivable", "第一期款", "客戶", 24000, 0, False, "1", current_due,
            payment_stage="first", obligation_type="first",
        ),
        ClientAccountingItem(
            f"{case_no}:second", "receivable", "第二期款", "客戶", 24000, 0, False, "1", current_due,
            payment_stage="second", obligation_type="second",
        ),
    )


def _case_accounting(
    case_no: str,
    client_items: tuple[ClientAccountingItem, ...],
    staff_items: tuple[StaffAccountingItem, ...] = (),
) -> CaseAccounting:
    return CaseAccounting(
        case_no=case_no,
        client_name=f"客戶-{case_no}",
        receivable_ntd=sum(i.expected_ntd for i in client_items if i.direction == "receivable"),
        received_ntd=0,
        payable_ntd=sum(i.expected_ntd for i in staff_items),
        paid_ntd=0,
        pending_warning_count=0,
        client_items=client_items,
        staff_items=staff_items,
        transactions=(),
        warnings=(),
    )


def _wire_source_methods(source: MySqlMonthlyAccountingSource, conn: sqlite3.Connection, cases: dict[str, str]) -> MySqlMonthlyAccountingSource:
    source.case_categories = lambda: {case_no: "all" for case_no in cases}
    source.historical_markers = lambda: ()
    source.bank_facts = lambda start, end: ()
    source.recognitions = lambda start, end: ()
    return source


def test_cancelled_order_excludes_unsettled_original_stage_receivables() -> None:
    conn = _setup_db()
    conn.execute("INSERT INTO clients VALUES (1, '測試客戶')")
    conn.execute("INSERT INTO orders (case_no, client_id, status) VALUES ('115000124', 1, '訂單取消')")
    conn.executemany(
        "INSERT INTO client_obligations VALUES (?, '115000124', 'receivable_from_client', ?, 'open', ?)",
        [
            ("115000124:deposit", "deposit", "2026-11-15"),
            ("115000124:first", "first", "2026-12-10"),
            ("115000124:second", "second", "2026-12-20"),
        ],
    )

    source = _wire_source_methods(
        MySqlMonthlyAccountingSource(_SqliteMysqlConnection(conn)),
        conn,
        {"115000124": "訂單取消"},
    )
    assert source.cancelled_cases() == frozenset({"115000124"})
    assert source.reporting_cases(date(2026, 12, 1), date(2026, 12, 31)) == ()
    assert source.prior_receivable_cases(date(2026, 12, 1)) == ()

    case_map = {"115000124": _case_accounting("115000124", _stage_client_items("115000124"))}
    query = MonthlyAccountingQuery(source, lambda case_no: case_map[case_no])

    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 18))
    assert report.rows[0].items == ()
    assert report.rows[0].expected_in_ntd == 0
    assert report.rows[0].remaining_in_ntd == 0
    assert report.prior_overdue_receivable_count == 0
    assert report.prior_overdue_receivable_ntd == 0

    receivable_list = query.receivables("2026-12", "all")
    assert receivable_list.items == ()
    assert receivable_list.undated_count == 0


@pytest.mark.parametrize("cancelled_status", ["訂單取消", "成立後未服務", "歷史訂單－已取消"])
def test_all_cancelled_order_statuses_exclude_original_stage_receivables(cancelled_status: str) -> None:
    conn = _setup_db()
    conn.execute("INSERT INTO clients VALUES (1, '測試客戶')")
    conn.execute("INSERT INTO orders (case_no, client_id, status) VALUES ('115000200', 1, ?)", (cancelled_status,))
    conn.executemany(
        "INSERT INTO client_obligations VALUES (?, '115000200', 'receivable_from_client', ?, 'open', ?)",
        [
            ("115000200:deposit", "deposit", "2026-11-10"),
            ("115000200:first", "first", "2026-12-12"),
            ("115000200:second", "second", None),
        ],
    )

    source = _wire_source_methods(
        MySqlMonthlyAccountingSource(_SqliteMysqlConnection(conn)),
        conn,
        {"115000200": cancelled_status},
    )
    assert "115000200" in source.cancelled_cases()
    assert source.reporting_cases(date(2026, 12, 1), date(2026, 12, 31)) == ()
    assert source.prior_receivable_cases(date(2026, 12, 1)) == ()

    case_map = {"115000200": _case_accounting("115000200", _stage_client_items("115000200"))}
    query = MonthlyAccountingQuery(source, lambda case_no: case_map[case_no])
    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 18))
    assert report.rows[0].items == ()
    assert report.prior_overdue_receivable_count == 0
    assert query.receivables("2026-12", "all").items == ()
    assert query.receivables(None, "all", undated_only=True).items == ()


def test_cancelled_order_retains_cancellation_adjustment_refund_and_staff_payables() -> None:
    conn = _setup_db()
    conn.execute("INSERT INTO clients VALUES (1, '測試客戶')")
    conn.execute("INSERT INTO orders (case_no, client_id, status) VALUES ('115000201', 1, '訂單取消')")
    conn.executemany(
        "INSERT INTO client_obligations VALUES (?, '115000201', ?, ?, 'open', ?)",
        [
            ("115000201:deposit", "receivable_from_client", "deposit", "2026-11-10"),
            ("115000201:first", "receivable_from_client", "first", "2026-12-10"),
            ("115000201:second", "receivable_from_client", "second", "2026-12-20"),
            ("115000201:adj", "receivable_from_client", "adjustment", "2026-11-25"),
            ("115000201:refund", "payable_to_client", "refund", "2026-12-18"),
        ],
    )
    conn.execute(
        "INSERT INTO staff_obligations VALUES ('staff:1', '115000201', 'open', '2026-12-25')"
    )

    source = _wire_source_methods(
        MySqlMonthlyAccountingSource(_SqliteMysqlConnection(conn)),
        conn,
        {"115000201": "訂單取消"},
    )
    # reporting_cases & prior_receivable_cases retain the case because of adjustment / refund / staff_obligations.
    assert source.reporting_cases(date(2026, 12, 1), date(2026, 12, 31)) == ("115000201",)
    assert source.prior_receivable_cases(date(2026, 12, 1)) == ("115000201",)

    client_items = (
        *_stage_client_items("115000201", prior_due="2026-11-10", current_due="2026-12-20"),
        ClientAccountingItem(
            "115000201:adj", "receivable", "取消費調整", "客戶", 3500, 0, False, "1", "2026-12-15",
            obligation_type="adjustment",
        ),
        ClientAccountingItem(
            "115000201:refund", "payable", "退還客戶溢收", "客戶", 5000, 0, False, "1", "2026-12-18",
            obligation_type="refund",
        ),
    )
    staff_items = (
        StaffAccountingItem(
            "staff:1", "payable", "已服務薪資", "月嫂甲", 9000, 0, False, "1", "2026-12-25",
            staff_id=10, staff_union_no="E010",
        ),
    )
    case_map = {"115000201": _case_accounting("115000201", client_items, staff_items)}
    query = MonthlyAccountingQuery(source, lambda case_no: case_map[case_no])

    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 20))
    row = report.rows[0]
    identities = {item.identity for item in row.items}
    assert identities == {"115000201:adj", "115000201:refund", "staff:1"}
    assert row.expected_in_ntd == 3500
    assert row.remaining_in_ntd == 3500
    assert row.expected_out_ntd == 14000
    assert row.remaining_out_ntd == 14000
    # Original prior-month deposit must not leak into prior overdue stats even though prior_receivable_cases matched adjustment.
    assert report.prior_overdue_receivable_count == 0
    assert report.prior_overdue_receivable_ntd == 0

    receivable_ids = {item.identity for item in query.receivables("2026-12", "all").items}
    assert receivable_ids == {"115000201:adj"}


@pytest.mark.parametrize("normal_status", ["洽談中", "訂單成立", "服務中", "訂單完成"])
def test_normal_orders_preserve_open_stage_receivables(normal_status: str) -> None:
    conn = _setup_db()
    conn.execute("INSERT INTO clients VALUES (1, '測試客戶')")
    conn.execute("INSERT INTO orders (case_no, client_id, status) VALUES ('115000300', 1, ?)", (normal_status,))
    conn.executemany(
        "INSERT INTO client_obligations VALUES (?, '115000300', 'receivable_from_client', ?, 'open', ?)",
        [
            ("115000300:deposit", "deposit", "2026-11-15"),
            ("115000300:first", "first", "2026-12-15"),
            ("115000300:second", "second", "2026-12-20"),
        ],
    )

    source = _wire_source_methods(
        MySqlMonthlyAccountingSource(_SqliteMysqlConnection(conn)),
        conn,
        {"115000300": normal_status},
    )
    assert source.cancelled_cases() == frozenset()
    assert source.reporting_cases(date(2026, 12, 1), date(2026, 12, 31)) == ("115000300",)
    assert source.prior_receivable_cases(date(2026, 12, 1)) == ("115000300",)

    case_map = {"115000300": _case_accounting("115000300", _stage_client_items("115000300"))}
    query = MonthlyAccountingQuery(source, lambda case_no: case_map[case_no])

    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 18))
    row = report.rows[0]
    assert {item.identity for item in row.items} == {"115000300:first", "115000300:second"}
    assert row.expected_in_ntd == 48000
    assert row.remaining_in_ntd == 48000
    assert report.prior_overdue_receivable_count == 1
    assert report.prior_overdue_receivable_ntd == 12000
    assert {item.identity for item in query.receivables("2026-12", "all").items} == {
        "115000300:first",
        "115000300:second",
    }


def test_monthly_accounting_query_keeps_compatibility_with_stubs_missing_cancelled_cases() -> None:
    class LegacyStubSource:
        def case_categories(self) -> dict[str, str]:
            return {"115000400": "all"}

        def bank_facts(self, start: date, end: date) -> tuple[()]:
            return ()

        def historical_markers(self) -> tuple[str, ...]:
            return ()

        def reporting_cases(self, start: date, end: date) -> tuple[str, ...]:
            return ("115000400",)

        def prior_receivable_cases(self, before: date) -> tuple[str, ...]:
            return ()

        def recognitions(self, start: date, end: date) -> tuple[()]:
            return ()

    case_map = {"115000400": _case_accounting("115000400", _stage_client_items("115000400"))}
    query = MonthlyAccountingQuery(LegacyStubSource(), lambda case_no: case_map[case_no])
    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 18))
    assert len(report.rows[0].items) == 2
