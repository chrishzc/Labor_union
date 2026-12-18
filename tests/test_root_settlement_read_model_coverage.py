"""Regression tests for Root non-cash settlement read-model coverage."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from types import SimpleNamespace

from infrastructure.mysql.client_payment_reminder_query_repository import (
    _FROM as _REMINDER_FROM,
    MySqlClientPaymentReminderQueryRepository,
)
from infrastructure.mysql.deposit_payment_query_repository import (
    MySqlDepositPaymentQueryRepository,
)
from infrastructure.mysql.first_payment_query_repository import (
    MySqlFirstPaymentQueryRepository,
)
from infrastructure.mysql.orders_card_projection_repository import (
    _ORDERS_CARD_PROJECTION_SQL,
)
from infrastructure.mysql.orders_stage_projection_repository import _PAGE_SQL
from infrastructure.mysql.overdue_payment_query_repository import (
    _FROM as _OVERDUE_FROM,
    MySqlOverduePaymentQueryRepository,
)
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from infrastructure.mysql.second_payment_query_repository import (
    MySqlSecondPaymentQueryRepository,
)
from infrastructure.mysql.staff_payout_self_service_query_repository import (
    MySqlStaffPayoutSelfServiceRepository,
)
from infrastructure.mysql.subsidy_return_query_repository import (
    _SELECT as _SUBSIDY_RETURN_SELECT,
)
from subsystems.finance_import import query as finance_import_query


PROJECT_ROOT = Path(__file__).resolve().parents[1]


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
    sql = sql.replace(
        "root_line.line_identity", "json_extract(root_line.value, '$.identity')"
    )
    return sql.replace(
        "root_line.settled_ntd",
        "COALESCE(CAST(json_extract(root_line.value, '$.root_settled_ntd') AS INTEGER), 0)",
    )


_STAFF_PAYOUT_SCHEMA = """
    CREATE TABLE staff_obligations (
        assignment_id INTEGER,
        case_no TEXT,
        staff_id INTEGER,
        due_date TEXT,
        obligation_identity TEXT,
        amount_due_ntd INTEGER,
        direction TEXT,
        status TEXT,
        source_obligation_identity TEXT,
        payroll_version INTEGER DEFAULT 0
    );
    CREATE TABLE staff_payable_projections (
        obligation_identity TEXT,
        obligation_amount_ntd INTEGER,
        net_paid_ntd INTEGER,
        balance_ntd INTEGER,
        status TEXT
    );
    CREATE TABLE payroll_amount_controls (
        obligation_identity TEXT,
        effective_ntd INTEGER,
        settlement_base_ntd INTEGER
    );
    CREATE TABLE staff_obligation_installments (
        obligation_identity TEXT,
        funding_kind TEXT,
        amount_ntd INTEGER,
        due_date TEXT
    );
    CREATE TABLE finance_import_rows (id INTEGER, format_id TEXT);
    CREATE TABLE staff_payout_events (
        id INTEGER,
        event_type TEXT,
        occurred_on TEXT,
        finance_import_row_id INTEGER,
        reversal_of_event_id INTEGER
    );
    CREATE TABLE staff_payout_obligation_links (
        obligation_identity TEXT,
        payout_event_id INTEGER,
        allocated_amount_ntd INTEGER
    );
    CREATE TABLE finance_case_accounting_markers (
        case_no TEXT,
        accounting_snapshot TEXT
    );
    CREATE TABLE historical_staff_payout_projections (
        obligation_identity TEXT,
        amount_snapshot_ntd INTEGER,
        obligation_payroll_version INTEGER
    );
"""


def _staff_repo(database: sqlite3.Connection) -> MySqlStaffPayoutSelfServiceRepository:
    database.create_function(
        "GREATEST", -1, lambda *xs: None if any(x is None for x in xs) else max(xs)
    )

    @contextmanager
    def cursor():
        with closing(database.cursor()) as current:
            yield SimpleNamespace(
                execute=lambda sql, params: current.execute(
                    _mysql_root_sql_to_sqlite(sql), params
                ),
                fetchall=lambda: [dict(row) for row in current.fetchall()],
            )

    return MySqlStaffPayoutSelfServiceRepository(SimpleNamespace(cursor=cursor))


def test_staff_payout_self_service_honors_root_and_historical_settlements() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(_STAFF_PAYOUT_SCHEMA)
        # 1. Line-level Root settlement without bank payout events (and sibling open on same case)
        db.execute(
            "INSERT INTO staff_obligations VALUES "
            "(101, '115000069', 9, '2026-08-15', 'staff:101', 18000, 'payable_to_staff', 'open', NULL, 1),"
            "(102, '115000069', 9, '2026-08-15', 'staff:102', 12000, 'payable_to_staff', 'open', NULL, 1),"
            # 2. Legacy marker (no line_settlement_recorded)
            "(103, '115000070', 9, '2026-08-15', 'staff:103', 15000, 'payable_to_staff', 'open', NULL, 1),"
            # 3. Partial bank payout + Root settlement (capped at total payable)
            "(104, '115000071', 9, '2026-08-15', 'staff:104', 20000, 'payable_to_staff', 'open', NULL, 1),"
            # 4. Historical confirmation match
            "(105, '115000072', 9, '2026-08-15', 'staff:105', 22000, 'payable_to_staff', 'open', NULL, 2),"
            # 5. Historical version mismatch remains open
            "(106, '115000073', 9, '2026-08-15', 'staff:106', 9000, 'payable_to_staff', 'open', NULL, 3),"
            # 6. Unscheduled (due_date IS NULL) Root-settled obligation
            "(107, '115000074', 9, NULL, 'staff:107', 11000, 'payable_to_staff', 'open', NULL, 1)"
        )
        db.execute(
            "INSERT INTO staff_payable_projections VALUES "
            "('staff:104', 20000, 10000, 10000, 'partially_paid')"
        )
        db.execute(
            "INSERT INTO staff_payout_events VALUES (1, 'payout', '2026-08-10', NULL, NULL)"
        )
        db.execute(
            "INSERT INTO staff_payout_obligation_links VALUES ('staff:104', 1, 10000)"
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "115000069",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [
                            {"identity": "staff:101", "root_settled_ntd": 18000},
                            {"identity": "staff:102", "root_settled_ntd": 0},
                        ],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            ("115000070", json.dumps({"note": "legacy noncash settlement"})),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "115000071",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [
                            {"identity": "staff:104", "root_settled_ntd": 15000}
                        ],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "115000074",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [
                            {"identity": "staff:107", "root_settled_ntd": 11000}
                        ],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO historical_staff_payout_projections VALUES "
            "('staff:105', 22000, 2), ('staff:106', 9000, 1)"
        )

        repo = _staff_repo(db)
        monthly = {
            (item.case_no, item.assignment_id): item
            for item in repo.query_by_staff_and_payment_month(9, 2026, 8)
        }
        unscheduled = repo.query_unscheduled_by_staff(9)

    # Line-level settled without bank payout
    settled = monthly[("115000069", 101)]
    assert settled.total_payable == Decimal("18000")
    assert settled.amount_paid == Decimal("18000")
    assert settled.amount_remaining == Decimal("0")
    assert settled.payment_status == "completed"
    assert settled.paid_at is None
    assert settled.transactions == ()

    # Same case unsettled sibling stays payable
    sibling = monthly[("115000069", 102)]
    assert sibling.payment_status == "payable"
    assert sibling.amount_paid == Decimal("0")
    assert sibling.amount_remaining == Decimal("12000")

    # Legacy marker
    legacy = monthly[("115000070", 103)]
    assert legacy.payment_status == "completed"
    assert legacy.amount_paid == Decimal("15000")
    assert legacy.amount_remaining == Decimal("0")

    # Partial bank payout + Root settlement preserves transactions and caps paid at total
    partial_plus_root = monthly[("115000071", 104)]
    assert partial_plus_root.payment_status == "completed"
    assert partial_plus_root.amount_paid == Decimal("20000")
    assert partial_plus_root.amount_remaining == Decimal("0")
    assert [tx.amount for tx in partial_plus_root.transactions] == [Decimal("10000")]
    assert partial_plus_root.paid_at == date(2026, 8, 10)

    # Historical confirmation match vs version mismatch
    assert monthly[("115000072", 105)].payment_status == "completed"
    assert monthly[("115000072", 105)].amount_remaining == Decimal("0")
    assert monthly[("115000073", 106)].payment_status == "payable"
    assert monthly[("115000073", 106)].amount_remaining == Decimal("9000")

    # Unscheduled obligation with Root settlement must be completed, not payable
    assert len(unscheduled) == 1
    assert unscheduled[0].case_no == "115000074"
    assert unscheduled[0].due_date is None
    assert unscheduled[0].payment_status == "completed"
    assert unscheduled[0].amount_paid == Decimal("11000")
    assert unscheduled[0].amount_remaining == Decimal("0")


def test_staff_payout_html_displays_union_settlement_when_completed_without_paid_at() -> None:
    html = (PROJECT_ROOT / "line/static/staff_payout.html").read_text(encoding="utf-8")
    script_match = re.search(r"<script>(.*?)</script>\s*</body>", html, flags=re.DOTALL)
    assert script_match is not None
    script_body = script_match.group(1)

    harness = """
function makeEl(tag) {
  return {
    tagName: tag,
    className: "",
    textContent: "",
    hidden: false,
    style: {},
    children: [],
    append(...nodes) { this.children.push(...nodes); },
    prepend(...nodes) { this.children.unshift(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener() {},
  };
}
const document = {
  createElement: makeEl,
  getElementById: () => makeEl("div"),
  addEventListener: () => {},
};
const window = { addEventListener: () => {}, location: { origin: "https://example.test" } };
const location = window.location;
""" + script_body.split('document.addEventListener("DOMContentLoaded"', 1)[0] + """
function collectText(node) {
  if (!node) return [];
  const own = node.textContent ? [node.textContent] : [];
  return own.concat((node.children || []).flatMap(collectText));
}
const rootSettledTexts = collectText(renderPaymentCard({
  case_no: "115000069",
  total_payable: "18000",
  amount_paid: "18000",
  amount_remaining: "0",
  due_date: "2026-08-15",
  paid_at: null,
  payment_status: "completed",
  transactions: [],
}));
const unpaidTexts = collectText(renderPaymentCard({
  case_no: "115000070",
  total_payable: "18000",
  amount_paid: "0",
  amount_remaining: "18000",
  due_date: "2026-08-15",
  paid_at: null,
  payment_status: "payable",
  transactions: [],
}));
const bankPaidTexts = collectText(renderPaymentCard({
  case_no: "115000071",
  total_payable: "18000",
  amount_paid: "18000",
  amount_remaining: "0",
  due_date: "2026-08-15",
  paid_at: "2026-08-14",
  payment_status: "completed",
  transactions: [],
}));
console.log(JSON.stringify({ rootSettledTexts, unpaidTexts, bankPaidTexts }));
"""
    completed = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    rendered = json.loads(completed.stdout)
    assert "已由工會核銷結清" in rendered["rootSettledTexts"]
    assert "尚未付款" not in rendered["rootSettledTexts"]
    assert "尚未付款" in rendered["unpaidTexts"]
    assert "2026-08-14" in rendered["bankPaidTexts"]
    assert "已由工會核銷結清" not in rendered["bankPaidTexts"]


def test_client_payment_queries_embed_line_level_and_legacy_root_predicate() -> None:
    expected_o = root_obligation_is_open_sql(
        "o.case_no", "o.obligation_identity", include_legacy=True
    )
    expected_d = root_obligation_is_open_sql(
        "d.case_no", "d.obligation_identity", include_legacy=True
    )
    assert expected_o in _REMINDER_FROM
    assert expected_o in _OVERDUE_FROM

    class RecordingCursor:
        def __init__(self, *rows):
            self.rows = list(rows)
            self.sqls = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            self.sqls.append(sql)

        def fetchone(self):
            return self.rows.pop(0) if self.rows else None

        def fetchall(self):
            return []

    def make_conn(*rows):
        cur = RecordingCursor(*rows)
        return cur, SimpleNamespace(cursor=lambda: cur)

    cur, conn = make_conn(None)
    MySqlClientPaymentReminderQueryRepository(conn).candidates(date(2026, 8, 1))
    assert any(expected_o in s for s in cur.sqls)

    cur, conn = make_conn(None, {"n": 0})
    MySqlOverduePaymentQueryRepository(conn).list(date(2026, 8, 1), 1, 20)
    assert any(expected_o in s for s in cur.sqls)

    cur, conn = make_conn({"case_no": "115000001"})
    MySqlDepositPaymentQueryRepository(conn).get("115000001")
    assert any(expected_d in s for s in cur.sqls)

    cur, conn = make_conn({"aggregate_version": 1, "first_payment_due_date": date(2026, 8, 1)})
    MySqlFirstPaymentQueryRepository(conn).get("115000001")
    assert any(expected_o in s for s in cur.sqls)

    cur, conn = make_conn({"aggregate_version": 1, "second_payment_due_date": date(2026, 9, 1)})
    MySqlSecondPaymentQueryRepository(conn).get("115000001")
    assert any(expected_o in s for s in cur.sqls)

    # Execute actual predicate in SQLite to prove line-level isolation within one case
    predicate = _mysql_root_sql_to_sqlite(expected_o)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(
            """
            CREATE TABLE client_obligations (
                case_no TEXT,
                obligation_identity TEXT,
                status TEXT
            );
            CREATE TABLE finance_case_accounting_markers (
                case_no TEXT,
                accounting_snapshot TEXT
            );
            INSERT INTO client_obligations VALUES
                ('CASE-LINE', 'first:CASE-LINE', 'open'),
                ('CASE-LINE', 'second:CASE-LINE', 'open'),
                ('CASE-LEGACY', 'first:CASE-LEGACY', 'open'),
                ('CASE-ZERO', 'first:CASE-ZERO', 'open');
            """
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CASE-LINE",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [
                            {"identity": "first:CASE-LINE", "root_settled_ntd": 12000},
                            {"identity": "second:CASE-LINE", "root_settled_ntd": 0},
                        ],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            ("CASE-LEGACY", json.dumps({"note": "legacy"})),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CASE-ZERO",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "first:CASE-ZERO", "root_settled_ntd": 0}],
                    }
                ),
            ),
        )
        open_identities = [
            row[0]
            for row in db.execute(
                f"SELECT o.obligation_identity FROM client_obligations o "
                f"WHERE o.status = 'open' AND {predicate} ORDER BY o.obligation_identity"
            ).fetchall()
        ]
    assert open_identities == ["first:CASE-ZERO", "second:CASE-LINE"]


def test_orders_stage_and_card_subqueries_exclude_root_and_historical_settled() -> None:
    deposit_sql = _mysql_root_sql_to_sqlite(
        "SELECT co.case_no,"
        + _PAGE_SQL.split("LEFT JOIN (\n       SELECT co.case_no,", 1)[1].split(
            "\n  ) deposit_fact ON deposit_fact.case_no = o.case_no", 1
        )[0]
    )
    client_sql = _mysql_root_sql_to_sqlite(
        _PAGE_SQL.split("completion_fact.case_no = o.case_no\n  LEFT JOIN (\n", 1)[1].split(
            "\n  ) client_fact ON client_fact.case_no = o.case_no", 1
        )[0]
    )
    staff_sql = _mysql_root_sql_to_sqlite(
        _PAGE_SQL.split(
            "client_recovery.case_no = o.case_no AND o.status = '成立後未服務'\n  LEFT JOIN (\n",
            1,
        )[1].split("\n  ) staff_fact ON staff_fact.case_no = o.case_no", 1)[0]
    )

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE client_obligations (
                case_no TEXT,
                obligation_identity TEXT,
                obligation_type TEXT,
                direction TEXT,
                status TEXT,
                updated_at TEXT
            );
            CREATE TABLE staff_obligations (
                case_no TEXT,
                staff_id INTEGER,
                obligation_identity TEXT,
                amount_due_ntd INTEGER,
                payroll_version INTEGER,
                direction TEXT,
                status TEXT,
                updated_at TEXT
            );
            CREATE TABLE staff_payable_projections (
                obligation_identity TEXT,
                status TEXT,
                updated_at TEXT
            );
            CREATE TABLE historical_staff_payout_projections (
                obligation_identity TEXT,
                amount_snapshot_ntd INTEGER,
                obligation_payroll_version INTEGER
            );
            CREATE TABLE staff_payable_accounts (
                staff_id INTEGER,
                aggregate_version INTEGER
            );
            CREATE TABLE finance_case_accounting_markers (
                case_no TEXT,
                accounting_snapshot TEXT
            );
            INSERT INTO client_obligations VALUES
                ('CASE-DEP-ROOT', 'dep:1', 'deposit', 'receivable_from_client', 'open', '2026-08-01'),
                ('CASE-CLIENT-PARTIAL', 'first:1', 'first', 'receivable_from_client', 'open', '2026-08-01'),
                ('CASE-CLIENT-PARTIAL', 'second:1', 'second', 'receivable_from_client', 'open', '2026-08-02'),
                ('CASE-CLIENT-PARTIAL', 'refund:1', 'refund', 'payable_to_client', 'open', '2026-08-03'),
                ('CASE-LEGACY', 'first:legacy', 'first', 'receivable_from_client', 'open', '2026-08-01');
            INSERT INTO staff_obligations VALUES
                ('CASE-STAFF-ROOT', 1, 'staff:root', 12000, 1, 'payable_to_staff', 'open', '2026-08-01'),
                ('CASE-STAFF-ROOT', 2, 'staff:open', 6000, 1, 'payable_to_staff', 'open', '2026-08-02'),
                ('CASE-STAFF-HIST', 1, 'staff:hist', 14000, 2, 'payable_to_staff', 'open', '2026-08-01'),
                ('CASE-STAFF-LEG', 1, 'staff:leg', 9000, 1, 'payable_to_staff', 'open', '2026-08-01');
            INSERT INTO historical_staff_payout_projections VALUES ('staff:hist', 14000, 2);
            """
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CASE-DEP-ROOT",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "dep:1", "root_settled_ntd": 12000}],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CASE-CLIENT-PARTIAL",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [
                            {"identity": "first:1", "root_settled_ntd": 10000},
                            {"identity": "refund:1", "root_settled_ntd": 500},
                        ],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            ("CASE-LEGACY", json.dumps({"note": "legacy"})),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CASE-STAFF-ROOT",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "staff:root", "root_settled_ntd": 12000}],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            ("CASE-STAFF-LEG", json.dumps({"note": "legacy"})),
        )

        deposit_rows = {r["case_no"]: dict(r) for r in db.execute(deposit_sql).fetchall()}
        client_rows = {r["case_no"]: dict(r) for r in db.execute(client_sql).fetchall()}
        staff_rows = {r["case_no"]: dict(r) for r in db.execute(staff_sql).fetchall()}

    assert deposit_rows["CASE-DEP-ROOT"]["deposit_obligation_count"] == 1
    assert deposit_rows["CASE-DEP-ROOT"]["deposit_open_count"] == 0
    assert client_rows["CASE-CLIENT-PARTIAL"]["client_open_count"] == 1  # only second:1 remains
    assert client_rows["CASE-CLIENT-PARTIAL"]["client_open_refund_count"] == 0
    assert client_rows["CASE-LEGACY"]["client_open_count"] == 0
    assert staff_rows["CASE-STAFF-ROOT"]["staff_open_count"] == 1  # only staff:open remains
    assert staff_rows["CASE-STAFF-HIST"]["staff_open_count"] == 0
    assert staff_rows["CASE-STAFF-LEG"]["staff_open_count"] == 0

    # Orders card projection excludes Root-settled deposit
    card_sql = _mysql_root_sql_to_sqlite(_ORDERS_CARD_PROJECTION_SQL)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE orders (case_no TEXT, client_id INT, lifecycle_version INT,
                requires_cooking INT, floor_fee INT, actual_start_date TEXT, actual_end_date TEXT, status TEXT);
            CREATE TABLE clients (id INT, db_updated_at TEXT, phone TEXT, address TEXT);
            CREATE TABLE historical_order_adoption_receipts (id INT, case_no TEXT, outcome TEXT);
            CREATE TABLE historical_order_pairing_evidence (receipt_id INT,
                source_start_date TEXT, source_end_date TEXT, caregiver_ordinal INT, staff_id INT, resolution TEXT);
            CREATE TABLE staff (id INT, name TEXT, updated_at TEXT);
            CREATE TABLE client_obligations (case_no TEXT, obligation_identity TEXT,
                amount_due_ntd INT, status TEXT, projection_version INT, obligation_type TEXT, direction TEXT);
            CREATE TABLE finance_case_accounting_markers (case_no TEXT, accounting_snapshot TEXT);
            CREATE TABLE client_deposit_settlement_projection (case_no TEXT,
                contracted_amount_ntd INT, settlement_state TEXT, allocated_net_amount_ntd INT,
                projection_version INT, latest_ledger_entry_id INT);
            CREATE TABLE client_ledger_entries (id INT, case_no TEXT, occurred_on TEXT);
            CREATE TABLE scheduling_aggregates (case_no TEXT, aggregate_version INT, effective_generation_id INT);
            CREATE TABLE case_staff_assignments (case_no TEXT, generation_id INT, status TEXT,
                id INT, staff_id INT, assignment_sequence INT, assigned_start_date TEXT, assigned_end_date TEXT);
            INSERT INTO orders VALUES ('C-ROOT', 1, 1, 1, 0, NULL, NULL, '訂單成立');
            INSERT INTO orders VALUES ('C-OPEN', 2, 1, 1, 0, NULL, NULL, '訂單成立');
            INSERT INTO clients VALUES (1, '2026-08-01', '09', 'A'), (2, '2026-08-01', '09', 'B');
            INSERT INTO client_obligations VALUES
                ('C-ROOT', 'deposit:C-ROOT', 12000, 'open', 1, 'deposit', 'receivable_from_client'),
                ('C-OPEN', 'deposit:C-OPEN', 12000, 'open', 1, 'deposit', 'receivable_from_client');
            """
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "C-ROOT",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "deposit:C-ROOT", "root_settled_ntd": 12000}],
                    }
                ),
            ),
        )
        root_card = dict(db.execute(card_sql, ("C-ROOT", 33)).fetchone())
        open_card = dict(db.execute(card_sql, ("C-OPEN", 33)).fetchone())
    assert root_card["deposit_obligation_count"] == 0
    assert root_card["deposit_amount_ntd"] is None
    assert open_card["deposit_obligation_count"] == 1
    assert open_card["deposit_amount_ntd"] == 12000


def test_subsidy_return_and_client_registry_and_finance_import_coverage() -> None:
    payable_sql = _mysql_root_sql_to_sqlite(
        _SUBSIDY_RETURN_SELECT.split("LEFT JOIN (\n", 2)[-1].split(
            "\n) payable ON payable.case_no=o.case_no", 1
        )[0]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE client_obligations (
                case_no TEXT,
                obligation_identity TEXT,
                obligation_type TEXT,
                direction TEXT,
                status TEXT,
                amount_due_ntd INTEGER,
                due_date TEXT
            );
            CREATE TABLE finance_case_accounting_markers (
                case_no TEXT,
                accounting_snapshot TEXT
            );
            INSERT INTO client_obligations VALUES
                ('SR-ROOT', 'sr:1', 'subsidy_return', 'payable_to_client', 'open', 12000, '2026-09-15'),
                ('SR-OPEN', 'sr:2', 'subsidy_return', 'payable_to_client', 'open', 12000, '2026-09-15');
            """
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "SR-ROOT",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "sr:1", "root_settled_ntd": 12000}],
                    }
                ),
            ),
        )
        rows = {r["case_no"]: dict(r) for r in db.execute(payable_sql).fetchall()}

    assert rows["SR-ROOT"]["return_count"] == 1
    assert rows["SR-ROOT"]["open_return_count"] == 0
    assert rows["SR-ROOT"]["settled_return_count"] == 1
    assert rows["SR-ROOT"]["formal_amount_ntd"] == 0
    assert rows["SR-OPEN"]["open_return_count"] == 1
    assert rows["SR-OPEN"]["settled_return_count"] == 0
    assert rows["SR-OPEN"]["formal_amount_ntd"] == 12000

    # Client registry query SQLite verification (both subsidy_rows status and current_rows root_settled)
    registry_src = (
        PROJECT_ROOT / "infrastructure/mysql/client_registry_query_repository.py"
    ).read_text(encoding="utf-8")
    assert "root_obligation_is_open_sql" in registry_src
    assert (
        'NOT ({root_obligation_is_open_sql(\'o.case_no\', \'o.obligation_identity\', include_legacy=True)}) AS root_settled'
        in registry_src
    )
    registry_sql_check = _mysql_root_sql_to_sqlite(
        f"""
        SELECT o.obligation_identity,
               NOT ({root_obligation_is_open_sql('o.case_no', 'o.obligation_identity', include_legacy=True)}) AS root_settled,
               CASE WHEN o.status='open' AND NOT ({root_obligation_is_open_sql('o.case_no', 'o.obligation_identity', include_legacy=True)})
                    THEN 'settled' ELSE o.status END AS mapped_status
          FROM client_obligations o
         WHERE o.case_no = ?
         ORDER BY o.obligation_identity
        """
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE client_obligations (case_no TEXT, obligation_identity TEXT, status TEXT);
            CREATE TABLE finance_case_accounting_markers (case_no TEXT, accounting_snapshot TEXT);
            INSERT INTO client_obligations VALUES
                ('CR-1', 'first:CR-1', 'open'),
                ('CR-1', 'second:CR-1', 'open');
            """
        )
        db.execute(
            "INSERT INTO finance_case_accounting_markers VALUES (?, ?)",
            (
                "CR-1",
                json.dumps(
                    {
                        "line_settlement_recorded": True,
                        "amounts": [{"identity": "first:CR-1", "root_settled_ntd": 18000}],
                    }
                ),
            ),
        )
        cr_rows = {
            r["obligation_identity"]: dict(r)
            for r in db.execute(registry_sql_check, ("CR-1",)).fetchall()
        }
    assert cr_rows["first:CR-1"]["root_settled"] == 1
    assert cr_rows["first:CR-1"]["mapped_status"] == "settled"
    assert cr_rows["second:CR-1"]["root_settled"] == 0
    assert cr_rows["second:CR-1"]["mapped_status"] == "open"

    # Finance import query includes line-level + legacy Root checks and historical_staff_payout_projections
    finance_import_src = Path(finance_import_query.__file__).read_text(encoding="utf-8")
    assert finance_import_src.count("root_obligation_is_open_sql(") >= 6
    assert finance_import_src.count("include_legacy=True") >= 6
    assert "historical_staff_payout_projections" in finance_import_src
