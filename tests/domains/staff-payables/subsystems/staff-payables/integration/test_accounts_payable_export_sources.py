from dataclasses import replace
from datetime import date
from domains.staff_payables.subsidy_handoff import SubsidyPayableHandoff

import pytest

from infrastructure.mysql.accounts_payable_export_sources import (
    _CLIENT_REFUNDS_SQL,
    _STAFF_PAYABLES_SQL,
    MySqlStaffPayableExportSource,
    _formal_case_audit_item,
    _missing_case_audit_item,
    _refund_fact,
    _staff_fact,
)
from domains.staff_payables.reconciliation import StaffPayableStatus


def _row(*, amount_due=6000, net_refunded=0, obligation_type="subsidy_return", scheduled=None,
         status="open", marker=False):
    return {
        "obligation_identity": "subsidy:C-1",
        "case_no": "C-1",
        "obligation_type": obligation_type,
        "recipient_name": "客戶",
        "amount_due_ntd": amount_due,
        "scheduled_amount_ntd": amount_due if scheduled is None else scheduled,
        "obligation_status": status,
        "has_accounting_marker": marker,
        "due_date": date(2026, 3, 15),
        "refund_bank_code": "004",
        "refund_account_no": "1234567890",
        "net_refunded_ntd": net_refunded,
    }


def test_subsidy_return_is_a_payable_633_fact_when_no_ledger_payout_exists():
    fact = _refund_fact(_row())

    assert fact.refund_type == "subsidy_return"
    assert fact.payable is True
    assert fact.anomaly is False


@pytest.mark.parametrize('scheme,portion,bank,payable', [
    ('split', 'subsidy', '633', True), ('split', 'client', '31', True),
    ('split', None, '31', False), ('unknown', 'subsidy', '31', False),
    ('waiting', 'subsidy', '31', False), ('advance', 'subsidy', '31', True),
    ('direct', None, '31', True),
])
def test_formal_scheme_is_required_before_a_funding_portion_routes_to_taishin(scheme, portion, bank, payable):
    from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route
    case = SubsidyPayableHandoff(scheme, False, True, 12000, False)
    row = {**_partially_paid_staff_row(), 'installment_funding': portion, 'union_no': '0007'}
    fact = _staff_fact(_staff_payment_route(row, case))
    assert fact.outgoing_bank == bank
    assert fact.staff_union_no == '0007'
    assert (fact.status is StaffPayableStatus.PARTIALLY_PAID) is payable


def test_full_subsidy_routes_existing_staff_balance_without_creating_a_second_entitlement():
    from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route
    case = SubsidyPayableHandoff('split', False, True, 12000, True)
    fact = _staff_fact(_staff_payment_route(_partially_paid_staff_row(), case))
    assert fact.outgoing_bank == '633' and fact.amount.amount == 1500


def test_reopened_refund_is_payable_again_after_a_refund_return_reversal():
    fact = _refund_fact(_row(obligation_type="refund", amount_due=300, net_refunded=0))

    assert fact.refund_type == "customer_refund"
    assert fact.payable is True


def test_sql_nets_every_canonical_client_refund_reversal_type():
    for entry_type in (
        "reversal",
        "refund_reversal",
        "subsidy_return_reversal",
        "subsidy_advance_reversal",
    ):
        assert "'" + entry_type + "'" in _CLIENT_REFUNDS_SQL
    assert "obligations.obligation_type" in _CLIENT_REFUNDS_SQL


def test_staff_and_refund_exports_cover_the_whole_selected_month_regardless_of_settlement():
    assert "obligations.due_date BETWEEN %s AND %s" in _STAFF_PAYABLES_SQL
    assert "obligations.due_date = %s" not in _STAFF_PAYABLES_SQL
    assert "obligations.due_date BETWEEN %s AND %s" in _CLIENT_REFUNDS_SQL
    assert "due_date <= %s" not in _CLIENT_REFUNDS_SQL
    assert "obligations.status IN ('open', 'settled')" in _CLIENT_REFUNDS_SQL
    assert "obligations.status = 'open'" not in _CLIENT_REFUNDS_SQL
    assert "event.after_amount_ntd > 0" in _CLIENT_REFUNDS_SQL
    assert "event.after_amount_ntd AS scheduled_amount_ntd" in _CLIENT_REFUNDS_SQL


def test_staff_month_export_sql_has_no_settlement_or_balance_filters():
    from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_balance

    assert "IN ('payable', 'partially_paid')" not in _STAFF_PAYABLES_SQL
    assert effective_staff_obligation_balance() not in _STAFF_PAYABLES_SQL
    assert "projection.net_paid_ntd" not in _STAFF_PAYABLES_SQL
    assert "historical_confirmation.obligation_identity IS NULL" not in _STAFF_PAYABLES_SQL
    assert "finance_case_accounting_markers" in _STAFF_PAYABLES_SQL
    assert "obligations.status <> 'cancelled'" in _STAFF_PAYABLES_SQL
    assert "obligations.obligation_identity NOT LIKE 'staff-handover:%%'" in _STAFF_PAYABLES_SQL
    assert "finance_case_accounting_markers" in _CLIENT_REFUNDS_SQL
    assert "root_settled" not in _CLIENT_REFUNDS_SQL


def test_historical_confirmation_is_exposed_but_never_excludes_the_month_row():
    assert "historical_confirmation.amount_snapshot_ntd = obligations.amount_due_ntd" in _STAFF_PAYABLES_SQL
    assert "historical_confirmation.obligation_payroll_version = obligations.payroll_version" in _STAFF_PAYABLES_SQL
    assert "historical_confirmation.confirmation_kind AS historical_confirmation_kind" in _STAFF_PAYABLES_SQL
    assert "historical_confirmation.obligation_identity IS NULL" not in _STAFF_PAYABLES_SQL


def test_case_audit_keeps_exact_historical_settlement_visible_without_relisting_it():
    item = _formal_case_audit_item(
        {
            "obligation_identity": "service:C-1:assignment:7",
            "case_no": "C-1",
            "staff_id": 7,
            "recipient_name": "月嫂甲",
            "amount_due_ntd": 42_000,
            "export_amount_ntd": 42_000,
            "due_date": date(2026, 10, 15),
            "order_due_date": date(2026, 10, 15),
            "payout_status": "payable",
            "historical_confirmation_kind": "settled",
            "primary_account_count": 0,
            "bank_code": None,
            "account_no": None,
        },
        date(2026, 10, 15),
    )

    assert item.disposition == "paid_or_settled"
    assert item.balance.amount == 0
    assert item.payment_status == "settled"
    assert item.effective_due_date == date(2026, 10, 15)


def test_case_audit_reports_unknown_amount_and_unformed_date_instead_of_zero():
    item = _missing_case_audit_item(
        {
            "case_no": "C-MISSING",
            "staff_payment_due_date": None,
            "staff_id": None,
            "recipient_name": None,
        }
    )

    assert item.amount_due is None
    assert item.balance is None
    assert item.disposition == "date_not_formed"


class _CanonicalCursor:
    def __init__(self, formal_rows=(), order_status="訂單完成"):
        self.formal_rows = formal_rows
        self.order_status = order_status
        self.rows = ()
        self.statements = []
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, statement, parameters):
        self.statements.append((statement, parameters))
        if "historical_confirmation.confirmation_kind AS" in statement:
            self.rows = self.formal_rows
        elif "SELECT orders.case_no,orders.staff_payment_due_date" in statement:
            self.rows = ({"case_no": "C-1", "staff_payment_due_date": date(2026, 3, 15), "status": self.order_status},)
        elif "FROM scheduling_aggregates" in statement:
            self.rows = ()
        elif "FROM case_staff_assignments assignment" in statement:
            self.rows = ({"id": 91, "staff_id": 1}, {"id": 92, "staff_id": 2})
        elif "SELECT id,name FROM staff" in statement:
            self.rows = ({"id": 1, "name": "月嫂甲"}, {"id": 2, "name": "月嫂乙"})
        else:
            self.rows = ()
    def fetchall(self): return self.rows
    def fetchone(self): return self.rows[0] if self.rows else None


class _CanonicalConnection:
    def __init__(self, formal_rows=(), order_status="訂單完成"):
        self.cursor_instance = _CanonicalCursor(formal_rows, order_status)
    def cursor(self): return self.cursor_instance


def test_missing_obligation_is_not_recalculated_by_export_query():
    connection = _CanonicalConnection()
    source = MySqlStaffPayableExportSource(connection)
    assert source.load(date(2026, 3, 15)) == ()
    assert len(connection.cursor_instance.statements) == 1
    items = source.load_case("C-1", date(2026, 3, 15))
    assert [item.staff_id for item in items] == [1, 2]
    assert all(item.source == "order_facts" for item in items)
    assert all(item.amount_due is None and item.balance is None for item in items)
    assert all("尚未建立月嫂應付帳務" in item.reason for item in items)


@pytest.mark.parametrize(("outcome", "reason"), [
    ({"action": "skipped", "reason": "historical_payroll_attribution_pending", "detail": "待核對原付款證據。"},
     "待核對原付款證據。"),
    ({"action": "created", "due_date": "2026-03-15", "amount_ntd": 12000},
     "已查到同步所需資料，可同步月嫂應付。本次查核尚未入帳。"),
    ({"action": "created", "due_date": None, "amount_ntd": 48000,
      "detail": "月嫂付款來源與補助流向尚未確認。"},
     "已查到同步所需資料，可同步月嫂應付。本次查核尚未入帳。月嫂付款來源與補助流向尚未確認。"),
])
def test_historical_case_audit_uses_current_payroll_preview_without_reporting_payment_as_created(
    monkeypatch, outcome, reason
):
    paid = _partially_paid_staff_row(payout_status="completed", export_amount_ntd=0)
    connection = _CanonicalConnection((paid,), order_status="歷史訂單－服務完成")

    def preview(conn, case_no, *, dry_run):
        assert (conn, case_no, dry_run) == (connection, "C-1", True)
        return outcome

    monkeypatch.setattr("subsystems.payroll.historical_baseline_obligation_sync.synchronize_historical_payroll", preview)
    item_paid, item_missing = MySqlStaffPayableExportSource(connection).load_case("C-1", date(2026, 3, 15))

    assert item_paid.disposition == "paid_or_settled"
    assert item_missing.reason == reason
    assert item_missing.source == "order_facts"
    assert item_missing.amount_due is None and item_missing.effective_due_date is None


@pytest.mark.parametrize(("order_status", "payroll_reason", "reason", "preview_count"), [
    ("歷史訂單－服務完成", "historical_payroll_attribution_pending", "待核對原付款證據。", 1),
    ("歷史訂單－服務完成", "historical_payroll_funding_conflict", "列入所選付款月份。", 1),
    ("訂單完成", "historical_payroll_attribution_pending", "列入所選付款月份。", 0),
])
def test_case_audit_surfaces_pending_historical_attribution_without_changing_formal_payables(
    monkeypatch, order_status, payroll_reason, reason, preview_count,
):
    due_date = date(2026, 3, 15)
    unpaid = _partially_paid_staff_row()
    settled = _partially_paid_staff_row(staff_id=2, obligation_identity="staff:2", historical_confirmation_kind="settled")
    connection = _CanonicalConnection((unpaid, settled), order_status=order_status)
    calls = []

    def preview(conn, case_no, *, dry_run):
        calls.append((conn, case_no, dry_run))
        return {"action": "skipped", "reason": payroll_reason, "detail": "待核對原付款證據。"}

    monkeypatch.setattr("subsystems.payroll.historical_baseline_obligation_sync.synchronize_historical_payroll", preview)
    item_unpaid, item_settled = MySqlStaffPayableExportSource(connection).load_case("C-1", due_date)

    assert calls == [(connection, "C-1", True)] * preview_count
    assert item_unpaid == replace(_formal_case_audit_item(unpaid, due_date), reason=reason)
    assert item_settled == _formal_case_audit_item(settled, due_date)


def test_current_assignment_and_paid_obligation_are_composed_once_without_relisting_paid_staff():
    row = _partially_paid_staff_row(payout_status="completed", export_amount_ntd=0)
    connection = _CanonicalConnection((row,))
    items = MySqlStaffPayableExportSource(connection).load_case("C-1", date(2026, 3, 15))
    assert [(item.staff_id, item.payment_status) for item in items] == [(1, "paid"), (2, "pending")]
    assert items[0].balance.amount == 0
    assert items[1].amount_due is None and items[1].source == "order_facts"
    assert sum("FROM case_staff_assignments assignment" in sql for sql, _ in connection.cursor_instance.statements) == 1


def _partially_paid_staff_row(**overrides):
    return {
            "obligation_identity": "staff:1",
            "case_no": "C-1",
            "staff_id": 1,
            "recipient_name": "月嫂",
            "identity_card": "A123456789",
            "amount_due_ntd": 20000,
            "export_amount_ntd": 1500,
            "due_date": date(2026, 3, 15),
            "payout_status": "partially_paid",
            "primary_account_count": 1,
            "bank_code": "012",
            "account_no": "1234567890",
            **overrides,
        }


def test_partially_paid_staff_fact_keeps_the_amount_it_was_given():
    fact = _staff_fact(_partially_paid_staff_row())

    assert fact.status is StaffPayableStatus.PARTIALLY_PAID
    assert fact.amount.amount == 1500


def test_partially_paid_case_audit_preserves_original_amount_and_current_balance():
    row = _partially_paid_staff_row(order_due_date=date(2026, 3, 15))
    item = _formal_case_audit_item(row, date(2026, 3, 15))
    assert item.disposition == "selected_month"
    assert item.amount_due.amount == 20_000
    assert item.balance.amount == 1500
    assert item.payment_status == "partially_paid"

    other_month = _formal_case_audit_item(row, date(2026, 4, 15))
    assert other_month.disposition == "other_month"

    undated = _formal_case_audit_item({**row, "due_date": None}, date(2026, 3, 15))
    assert undated.disposition == "date_not_formed"


@pytest.mark.parametrize("overrides", [
    {"primary_account_count": 0},
    {"primary_account_count": 2},
    {"recipient_name": ""},
    {"bank_code": ""},
    {"account_no": ""},
    {"payout_status": "anomaly"},
    {"payout_status": "recovery_required"},
])
def test_partial_payment_does_not_bypass_other_payment_blockers(overrides):
    row = _partially_paid_staff_row(**overrides)
    fact = _staff_fact(row)
    assert fact.status not in {StaffPayableStatus.PAYABLE, StaffPayableStatus.PARTIALLY_PAID}
    assert _formal_case_audit_item(row, date(2026, 3, 15)).disposition == "blocked"


class _RecipientSnapshotCursor:
    def __init__(self, sources, existing=False):
        self.sources, self.existing = sources, existing
        self.rows = ()
        self.inserts = []
        self.rowcount = 0

    def execute(self, sql, params):
        if sql.startswith('SELECT refund_obligation_identity'):
            self.rows = ({'refund_obligation_identity': params[0]},) if self.existing else ()
        elif sql.startswith('SELECT br.refund_bank_code,br.refund_account_no,cs.effective_values_json '):
            self.rows = self.sources
        elif sql.startswith('INSERT INTO client_refund_recipient_snapshots'):
            self.inserts.append(params)
            self.existing = True
            self.rowcount = 1
        else:
            raise AssertionError('unexpected statement')

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


def test_customer_refund_snapshot_uses_unique_bound_source_and_never_overwrites_on_replay():
    from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
    # Synthetic numeric account satisfies the existing normalization contract.
    cursor = _RecipientSnapshotCursor(({'refund_bank_code':'0040000','refund_account_no':'000001'},))
    assert _insert_refund_recipient_snapshot(cursor,'refund:1','CASE-1','subsidy_return') is True
    cursor.sources = ({'refund_bank_code':'9999999','refund_account_no':'different-account'},)
    assert _insert_refund_recipient_snapshot(cursor,'refund:1','CASE-1','subsidy_return') is False
    assert len(cursor.inserts) == 1
    assert cursor.inserts[0] == ('refund:1','CASE-1','0040000','000001','subsidy_return')


@pytest.mark.parametrize('sources', [(), ({'refund_bank_code':'0040000','refund_account_no':None},),
    ({'refund_bank_code':'0040000','refund_account_no':'one'}, {'refund_bank_code':'0040000','refund_account_no':'two'})])
def test_missing_or_ambiguous_customer_account_stays_pending_without_inventing_a_snapshot(sources):
    from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
    cursor = _RecipientSnapshotCursor(sources)
    assert _insert_refund_recipient_snapshot(cursor,'refund:1','CASE-1','subsidy_return',require_complete=False) is False
    assert cursor.inserts == []
    with pytest.raises(ValueError,match='client_refund_recipient_snapshot_missing'):
        _insert_refund_recipient_snapshot(cursor,'refund:1','CASE-1','receipt_overage')
    assert cursor.inserts == []


def test_preflight_separates_report_only_refunds_from_anomalies():
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from io import BytesIO
    from openpyxl import load_workbook

    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource
    from infrastructure.mysql.payroll_installments import installment_export_sql
    from subsystems.staff_payables.accounts_payable_export import AccountsPayableExportWorkflow, ArchivedWorkbook

    class Connection:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, _params):
            if sql == installment_export_sql(_STAFF_PAYABLES_SQL):
                self.rows = (
                    _partially_paid_staff_row(case_no="STAFF-NO-ACCOUNT", primary_account_count=0),
                    _partially_paid_staff_row(case_no="STAFF-LOOKUP", obligation_identity="staff:2"),
                )
            elif sql == _CLIENT_REFUNDS_SQL:
                self.rows = (
                    {**_row(obligation_type="refund"), "case_no": "REFUND-NO-ACCOUNT", "refund_account_no": None},
                    {**_row(), "case_no": "REFUND-LOOKUP"},
                    {**_row(obligation_type="refund"), "case_no": "HEALTHY"},
                )
            else:
                raise AssertionError(f"unexpected statement {sql}")

        def fetchall(self):
            return self.rows

    class Archive:
        def save(self, _year, filename, _payload, digest):
            return ArchivedWorkbook(f"/test/{filename}", digest)

    def lookup(case_no):
        if case_no.endswith("LOOKUP"):
            raise LookupError("diagnostic-not-for-export")
        return SubsidyPayableHandoff("direct", True, True, 0, False)

    connection = Connection()
    workflow = AccountsPayableExportWorkflow(
        MySqlStaffPayableExportSource(connection, case_query=lookup),
        MySqlClientRefundExportSource(connection, case_query=lookup),
        Archive(), nullcontext, lambda: datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    target = date(2026, 3, 15)
    eligible, preflight = workflow.preview(target)
    reasons = {row.case_no: row.reason for row in preflight.blocked_settlement_cases}
    assert set(reasons) == {"STAFF-NO-ACCOUNT", "STAFF-LOOKUP", "REFUND-NO-ACCOUNT", "REFUND-LOOKUP"}
    assert "主帳戶" in reasons["STAFF-NO-ACCOUNT"]
    assert "帳戶" in reasons["REFUND-NO-ACCOUNT"]
    assert all("diagnostic-not-for-export" not in reason for reason in reasons.values())
    assert {row.case_numbers for row in eligible} == {("HEALTHY",), ("REFUND-NO-ACCOUNT",)}
    receipt = workflow.export(target)
    assert receipt.row_count == 2
    book = load_workbook(BytesIO(receipt.workbook_bytes), read_only=True)
    try:
        cells = [value for page in book for row in page.values for value in row]
        assert "HEALTHY" in cells
        assert "REFUND-NO-ACCOUNT" in cells
        assert not (set(reasons) - {"REFUND-NO-ACCOUNT"}).intersection(cells)
    finally:
        book.close()


def test_preflight_only_offers_recompute_for_missing_splits_the_apply_path_can_create(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
    from infrastructure.mysql import subsidy_confirmation_repository

    target = date(2026, 3, 15)
    cases = ("ELIGIBLE", "INELIGIBLE", "CONFIRM-CASH", "FROZEN", "NO-PORTION", "BAD-SCHEDULE")
    candidate = {"order_status": "訂單完成", "projection_status": "payable", "net_paid_ntd": 0,
        "effective_total": 1500, "has_payment": False, "funding_not_held": True,
        "end_date": None, "staff_payment_due_date": target, "obligation_due": target,
        "scheme": "split", "scheme_version": 7, "obligation_amount_ntd": 1500}

    class Connection:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, _params):
            if "WITH candidates AS" in sql:
                self.rows = [
                    {**candidate, "case_no": case, "obligation_identity": f"obligation-{case}",
                     "frozen_obligation": case == "FROZEN",
                     **({"formal_schedule_published": 1, "work_hours": None,
                         "staff_payment_due_date": None, "obligation_due": None}
                        if case == "BAD-SCHEDULE" else {})} for case in cases
                ]
            elif (
                "FROM staff_obligation_installments" in sql
                or "FROM staff_obligations s" in sql
                or "FROM client_obligations" in sql
            ):
                self.rows = []
            else:
                raise AssertionError(f"unexpected statement {sql}")

        def fetchall(self):
            return self.rows

    calls = []

    def preview(_connection, case, scheme, version, *, require_effective_scheme):
        calls.append((case, scheme, version, require_effective_scheme))
        return SimpleNamespace(
            blocker="blocked" if case == "INELIGIBLE" else None,
            confirmation_only=case == "CONFIRM-CASH",
            installments=() if case == "NO-PORTION" else (
                SimpleNamespace(identity=f"obligation-{case}", replace_unpaid_client_only=False,
                                portions=(object(),)),
            ),
        )

    monkeypatch.setattr(subsidy_confirmation_repository, "preview_manual_subsidy_plan", preview)
    result = load_export_preflight(Connection(), target)
    assert result.needs_refresh_count == 1
    assert "待確認分期 1 筆" in result.refresh_breakdown
    assert {item.case_no for item in result.blocked_settlement_cases} == set(cases[1:])
    assert calls == [(case, "split", 7, True) for case in cases if case not in {"FROZEN", "BAD-SCHEDULE"}]
    assert any(item.case_no == "BAD-SCHEDULE" and "正式排班資料不完整" in item.reason
               for item in result.blocked_settlement_cases)


def test_staff_payables_sql_selects_branch_code_for_seven_digit_bank_code():
    assert "MAX(bank_accounts.branch_code) AS branch_code" in _STAFF_PAYABLES_SQL


@pytest.mark.parametrize(
    "bank_code,branch_code,expected",
    [
        ("807", "0123", "8070123"),
        ("005", "0041", "0050041"),
        ("7000021", None, "7000021"),
        ("7000021", "0021", "7000021"),
        ("807", "8070123", "8070123"),
        ("812", "", "812"),
    ],
)
def test_staff_fact_combines_bank_code_and_branch_code_into_seven_digit_export_code(
    bank_code, branch_code, expected
):
    row = {
        **_partially_paid_staff_row(),
        "bank_code": bank_code,
        "branch_code": branch_code,
    }
    fact = _staff_fact(row)
    assert fact.bank_code == expected


def test_accounts_payable_workbook_preserves_seven_digit_staff_bank_code_as_text():
    from io import BytesIO
    from openpyxl import load_workbook
    from subsystems.staff_payables.accounts_payable_export import (
        aggregate_accounts_payable_rows,
        build_accounts_payable_workbook,
    )

    fact = _staff_fact({**_partially_paid_staff_row(), "bank_code": "005", "branch_code": "0123"})
    rows = aggregate_accounts_payable_rows((fact,), ())
    workbook = load_workbook(BytesIO(build_accounts_payable_workbook(rows)))
    cell = workbook.active["E3"]
    assert cell.value == "0050123"
    assert cell.data_type == "s"


@pytest.mark.parametrize("bank_code,branch_code", [
    ("005", "8070123"),
    ("005", "ABCD"),
    ("0050123", "9999"),
    ("００５", "0123"),
])
def test_invalid_staff_bank_branch_is_excluded_from_transfer_workbook(bank_code, branch_code):
    from io import BytesIO
    from openpyxl import load_workbook
    from subsystems.staff_payables.accounts_payable_export import (
        aggregate_accounts_payable_rows,
        build_accounts_payable_workbook,
    )

    row = {**_partially_paid_staff_row(), "bank_code": bank_code, "branch_code": branch_code}
    fact = _staff_fact(row)
    assert fact.status is StaffPayableStatus.ANOMALY
    assert fact.block_reason
    audit = _formal_case_audit_item({**row, "amount_due_ntd": 100, "order_due_date": row["due_date"]}, row["due_date"])
    assert audit.disposition == "blocked"
    rows = aggregate_accounts_payable_rows((fact,), ())
    assert rows == ()
    workbook = load_workbook(BytesIO(build_accounts_payable_workbook(rows)))
    assert workbook.active["E3"].value is None


def test_completed_and_partially_paid_staff_payables_export_full_scheduled_amount():
    from subsystems.staff_payables.accounts_payable_export import aggregate_accounts_payable_rows

    completed = _staff_fact(
        _partially_paid_staff_row(
            obligation_identity="staff:completed",
            case_no="C-COMP",
            amount_due_ntd=20_000,
            export_amount_ntd=20_000,
            payout_status="completed",
        )
    )
    partial = _staff_fact(
        _partially_paid_staff_row(
            obligation_identity="staff:partial",
            case_no="C-PART",
            amount_due_ntd=18_000,
            export_amount_ntd=18_000,
            payout_status="partially_paid",
        )
    )
    assert completed.status is StaffPayableStatus.COMPLETED
    assert partial.status is StaffPayableStatus.PARTIALLY_PAID
    rows = aggregate_accounts_payable_rows((completed, partial), ())
    assert len(rows) == 1
    assert rows[0].amount.amount == 38_000
    assert rows[0].obligation_identities == ("staff:completed", "staff:partial")


def test_split_installment_uses_full_amount_only_for_monthly_load_and_keeps_balance_in_load_case(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from infrastructure.mysql import staff_payout_repository
    from infrastructure.mysql.cash_requirements_repository import MySqlCashRequirementsRepository
    from infrastructure.mysql.payroll_installments import installment_export_sql
    from infrastructure.mysql.accounts_payable_export_sources import (
        _STAFF_PAYABLE_CASE_AUDIT_SQL,
        _STAFF_PAYABLE_CASE_ORDER_FACTS_SQL,
    )

    portions = (
        SimpleNamespace(funding_kind="client", amount_ntd=18_000, remaining_ntd=0),
        SimpleNamespace(funding_kind="subsidy", amount_ntd=12_000, remaining_ntd=12_000),
    )
    monkeypatch.setattr(staff_payout_repository, "query_staff_funding_portions", lambda *a, **kw: portions)

    class Connection:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, params):
            if sql == installment_export_sql(_STAFF_PAYABLES_SQL):
                assert params == (date(2026, 12, 1), date(2026, 12, 31))
                self.rows = (
                    {
                        **_partially_paid_staff_row(
                            case_no="CASE-SPLIT",
                            amount_due_ntd=18_000,
                            export_amount_ntd=18_000,
                            due_date=date(2026, 12, 15),
                            payout_status="payable",
                        ),
                        "installment_funding": "client",
                        "funding_root_total": 30_000,
                        "funding_settled_total": 18_000,
                        "has_accounting_marker": 0,
                        "historical_confirmation_kind": None,
                    },
                )
            elif sql == installment_export_sql(_STAFF_PAYABLE_CASE_AUDIT_SQL):
                self.rows = (
                    {
                        **_partially_paid_staff_row(
                            case_no="CASE-SPLIT",
                            obligation_identity="staff:1",
                            amount_due_ntd=18_000,
                            export_amount_ntd=18_000,
                            due_date=date(2026, 12, 15),
                            order_due_date=date(2026, 12, 15),
                            payout_status="payable",
                        ),
                        "installment_funding": "client",
                        "funding_root_total": 30_000,
                        "funding_settled_total": 18_000,
                        "historical_confirmation_kind": None,
                    },
                    {
                        **_partially_paid_staff_row(
                            case_no="CASE-SPLIT",
                            obligation_identity="staff:1",
                            amount_due_ntd=12_000,
                            export_amount_ntd=12_000,
                            due_date=date(2027, 1, 15),
                            order_due_date=date(2026, 12, 15),
                            payout_status="payable",
                        ),
                        "installment_funding": "subsidy",
                        "funding_root_total": 30_000,
                        "funding_settled_total": 18_000,
                        "historical_confirmation_kind": None,
                    },
                )
            elif sql == _STAFF_PAYABLE_CASE_ORDER_FACTS_SQL:
                self.rows = ()
            elif "FROM client_obligations b" in sql:
                self.rows = ()
            else:
                raise AssertionError(f"unexpected SQL: {sql}")

        def fetchall(self):
            return self.rows

    handoff = SubsidyPayableHandoff("split", True, True, 12_000, False)
    connection = Connection()
    source = MySqlStaffPayableExportSource(connection, case_query=lambda _: handoff)

    monthly_facts = source.load(date(2026, 12, 15))
    assert len(monthly_facts) == 1
    assert monthly_facts[0].amount.amount == 18_000
    assert monthly_facts[0].status is StaffPayableStatus.COMPLETED
    assert monthly_facts[0].outgoing_bank == "31"

    audit_items = source.load_case("CASE-SPLIT", date(2026, 12, 15))
    assert [(item.funding_kind, item.balance.amount, item.payment_status) for item in audit_items] == [
        ("client", 0, "paid"),
        ("subsidy", 12_000, "pending"),
    ]

    cash_repo = MySqlCashRequirementsRepository(connection, case_query=lambda _: handoff)
    cash_case = cash_repo._case(
        {
            "case_no": "CASE-SPLIT",
            "client_name": "王客戶",
            "order_status": "訂單完成",
            "has_arrangement": 1,
            "planned_end_date": date(2026, 12, 5),
            "identity_status": "一般市民",
            "formal_schedule_published": 1,
            "formal_work_hours": 160,
            "floor_fee": 0,
            "client_hourly_rate_ntd": 300,
            "receivable_count": 1,
            "open_receivable_count": 0,
            "return_count": 0,
        }
    )
    assert [(item.funding_kind, item.balance.amount) for item in cash_case.staff_items] == [
        ("client", 0),
        ("subsidy", 12_000),
    ]


@pytest.mark.parametrize(
    "flags",
    [
        {"has_accounting_marker": 1, "historical_confirmation_kind": None, "payout_status": "payable"},
        {"has_accounting_marker": 0, "historical_confirmation_kind": "settled", "payout_status": "payable"},
        {"has_accounting_marker": 0, "historical_confirmation_kind": None, "payout_status": "completed"},
    ],
)
def test_settled_historical_or_marked_staff_routes_31_and_633_without_blocking_on_missing_subsidy_confirmation(flags):
    from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route

    unconfirmed_split = SubsidyPayableHandoff(
        "split", True, True, 12_000, False,
        confirmation_required=True,
        staff_subsidy_reason="補助流向尚未確認。",
    )
    subsidy_row = {
        **_partially_paid_staff_row(export_amount_ntd=12_000, **flags),
        "installment_funding": "subsidy",
    }
    subsidy_fact = _staff_fact(_staff_payment_route(subsidy_row, unconfirmed_split))
    assert subsidy_fact.outgoing_bank == "633"
    assert subsidy_fact.status is not StaffPayableStatus.ANOMALY
    assert subsidy_fact.block_reason is None

    self_pay_row = {
        **_partially_paid_staff_row(export_amount_ntd=18_000, **flags),
        "installment_funding": "client",
    }
    self_pay_fact = _staff_fact(_staff_payment_route(self_pay_row, unconfirmed_split))
    assert self_pay_fact.outgoing_bank == "31"
    assert self_pay_fact.status is not StaffPayableStatus.ANOMALY

    # Unmarked open row still blocks on missing subsidy confirmation.
    open_unmarked = {
        **_partially_paid_staff_row(export_amount_ntd=12_000, has_accounting_marker=0, historical_confirmation_kind=None, payout_status="payable"),
        "installment_funding": "subsidy",
    }
    blocked_fact = _staff_fact(_staff_payment_route(open_unmarked, unconfirmed_split))
    assert blocked_fact.status is StaffPayableStatus.ANOMALY
    assert blocked_fact.block_reason == "補助流向尚未確認。"

    # Missing primary bank account still blocks even when marked or completed.
    missing_bank_row = {**subsidy_row, "primary_account_count": 0, "bank_code": "", "account_no": ""}
    missing_bank_fact = _staff_fact(_staff_payment_route(missing_bank_row, unconfirmed_split))
    assert missing_bank_fact.status is StaffPayableStatus.ANOMALY
    assert "主帳戶" in (missing_bank_fact.block_reason or "")


def test_settled_and_marked_refunds_export_scheduled_amount_within_month_without_false_preflight_blocks():
    from contextlib import nullcontext
    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource

    class Connection:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, params):
            assert sql == _CLIENT_REFUNDS_SQL
            assert params == (date(2026, 12, 1), date(2026, 12, 31))
            self.rows = (
                {
                    **_row(
                        obligation_type="subsidy_return",
                        amount_due=0,
                        scheduled=12_000,
                        net_refunded=12_000,
                        status="settled",
                        marker=0,
                    ),
                    "case_no": "C-SETTLED",
                    "obligation_identity": "subsidy:C-SETTLED",
                },
                {
                    **_row(
                        obligation_type="subsidy_return",
                        amount_due=12_000,
                        scheduled=12_000,
                        net_refunded=0,
                        status="open",
                        marker=1,
                    ),
                    "case_no": "C-MARKED",
                    "obligation_identity": "subsidy:C-MARKED",
                },
                {
                    **_row(
                        obligation_type="subsidy_return",
                        amount_due=12_000,
                        scheduled=12_000,
                        net_refunded=0,
                        status="open",
                        marker=0,
                    ),
                    "case_no": "C-OPEN-MISSING-CONFIRM",
                    "obligation_identity": "subsidy:C-OPEN",
                },
                {
                    **_row(
                        obligation_type="subsidy_return",
                        amount_due=0,
                        scheduled=12_000,
                        net_refunded=12_000,
                        status="settled",
                        marker=1,
                    ),
                    "case_no": "C-NO-BANK",
                    "obligation_identity": "subsidy:C-NO-BANK",
                    "refund_account_no": "",
                },
            )

        def fetchall(self):
            return self.rows

    handoff = SubsidyPayableHandoff(
        "advance", True, True, 12_000, False,
        confirmed=True,
        client_subsidy_reason="待確認補助流向。",
    )
    facts = MySqlClientRefundExportSource(Connection(), case_query=lambda _: handoff).load(date(2026, 12, 15))
    by_case = {fact.case_no: fact for fact in facts}

    assert by_case["C-SETTLED"].payable is True
    assert by_case["C-SETTLED"].anomaly is False
    assert by_case["C-SETTLED"].amount.amount == 12_000

    assert by_case["C-MARKED"].payable is True
    assert by_case["C-MARKED"].anomaly is False
    assert by_case["C-MARKED"].amount.amount == 12_000

    assert by_case["C-OPEN-MISSING-CONFIRM"].payable is False
    assert by_case["C-OPEN-MISSING-CONFIRM"].anomaly is True
    assert by_case["C-OPEN-MISSING-CONFIRM"].block_reason == "待確認補助流向。"

    assert by_case["C-NO-BANK"].payable is False
    assert by_case["C-NO-BANK"].recipient_incomplete
    assert by_case["C-NO-BANK"].anomaly is False
    assert "帳戶" in (by_case["C-NO-BANK"].block_reason or "")


def test_refund_accounting_download_keeps_distinct_missing_recipients_without_making_them_payable():
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from io import BytesIO
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openpyxl import load_workbook

    from api.dependencies.accounts_payable_export import (
        get_accounts_payable_export_application, get_cash_requirements_application,
    )
    from api.routes.finance_reports import require_admin, router
    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource
    from subsystems.staff_payables.accounts_payable_export import AccountsPayableExportWorkflow, ArchivedWorkbook
    from subsystems.staff_payables.cash_requirements_query import (
        CashRefundFact, CashRequirementCase, query_cash_requirements,
    )

    target = date(2026, 3, 15)

    def source(case_no, **changes):
        return {**_row(obligation_type="refund"), "case_no": case_no,
                "obligation_identity": f"refund:{case_no}", **changes}

    missing = {"recipient_name": None, "refund_bank_code": None, "refund_account_no": None}
    source_rows = (
        source("R-A", **missing, amount_due_ntd=1500, scheduled_amount_ntd=2000, net_refunded_ntd=500),
        source("R-B", **missing, amount_due_ntd=2000, scheduled_amount_ntd=2000),
        source("R-NAMED", refund_account_no=None),
        source("R-VALID", refund_bank_code="0040000"),
        source("R-BANK", refund_bank_code="INVALID", refund_account_no=None),
        source("R-ACCOUNT", refund_account_no="INVALID"),
        source("R-REVERSAL", net_refunded_ntd=-100, refund_account_no=None),
        source("R-MISMATCH", refund_account_no=None, scheduled_amount_ntd=7000),
        source("R-CLOSED", refund_account_no=None, obligation_status="settled"),
        source("R-UNPROVEN", refund_account_no=None, obligation_type="subsidy_return"),
        source("R-SUBSIDY", refund_account_no=None, obligation_type="subsidy_return"),
    )

    class Cursor:
        def execute(self, sql, _params):
            assert sql == _CLIENT_REFUNDS_SQL

        def fetchall(self):
            return source_rows

    class Archive:
        payloads = []

        def save(self, _year, filename, data, digest):
            self.payloads.append(data)
            return ArchivedWorkbook(f"/test/{filename}", digest)

    archive = Archive()
    refund_source = MySqlClientRefundExportSource(
        SimpleNamespace(cursor=lambda: nullcontext(Cursor())),
        case_query=lambda case_no: (
            SubsidyPayableHandoff("advance", True, True, 6000, False, confirmed=True) if case_no == "R-SUBSIDY"
            else SubsidyPayableHandoff("unknown", False, False, None, True)
        ),
    )
    workflow = AccountsPayableExportWorkflow(
        SimpleNamespace(load=lambda _: ()), refund_source, archive, nullcontext,
        lambda: datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    facts = {fact.case_no: fact for fact in refund_source.load(target)}
    assert facts["R-A"].recipient_incomplete and not facts["R-A"].payable
    assert facts["R-VALID"].payable and not facts["R-VALID"].recipient_incomplete
    assert facts["R-BANK"].anomaly and "銀行代號格式" in facts["R-BANK"].block_reason
    assert facts["R-ACCOUNT"].anomaly and "銀行帳號格式" in facts["R-ACCOUNT"].block_reason
    assert facts["R-REVERSAL"].anomaly and "入帳與沖正" in facts["R-REVERSAL"].block_reason
    refund = CashRefundFact("refund:R-NAMED", "client_refund", 6000, target, "客戶", False)
    cash_case = CashRequirementCase(
        "R-NAMED", "客戶", "訂單完成", False, target, "一般市民", None, None, None,
        False, False, (), (refund,),
    )
    cash_repository = SimpleNamespace(query_cases=lambda *_: (cash_case,))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_accounts_payable_export_application] = lambda: workflow
    app.dependency_overrides[get_cash_requirements_application] = lambda: SimpleNamespace(
        query=lambda **kwargs: query_cash_requirements(cash_repository, **kwargs),
    )
    with TestClient(app) as client:
        base = "/api/v1/finance-reports/accounts-payable"
        params = {"target_month": "2026-03"}
        cash = client.get(f"{base}/cash-requirements")
        assert cash.status_code == 200
        (liability,) = cash.json()["data"]["rows"]
        assert (liability["case_no"], liability["certainty"], liability["unpaid_amount_ntd"]) == ("R-NAMED", "confirmed", 6000)
        assert "退款收款資料待確認" in liability["pending_reasons"]
        preview = client.get(base, params=params)
        assert preview.status_code == 200
        preview_data = preview.json()["data"]
        assert preview_data["row_count"] == 6
        assert {"R-A", "R-B", "R-NAMED", "R-BANK"} <= {
            item["case_no"] for item in preview_data["preflight"]["blocked_settlement_cases"]
        }
        downloaded = client.get(f"{base}/export", params=params)
        assert downloaded.status_code == 200
    assert archive.payloads == [downloaded.content]
    book = load_workbook(BytesIO(downloaded.content))
    try:
        sheet = book.active
        assert sheet.max_column == 10
        rows = {line[8].value: line for line in sheet.iter_rows(min_row=3)}
        assert set(rows) == {"R-A", "R-B", "R-CLOSED", "R-NAMED", "R-VALID", "R-SUBSIDY"}
        assert rows["R-SUBSIDY"][0].value == "3-633-1" and rows["R-SUBSIDY"][5].value == 6000
        assert rows["R-VALID"][4].value == "0040000"
        assert rows["R-NAMED"][2].value == "客戶" and rows["R-NAMED"][3].value in (None, "")
        for case_no, amount, serial in (("R-A", 1500, "3-31-1"), ("R-B", 2000, "3-31-2")):
            line = rows[case_no]
            assert line[0].value == serial
            assert all(line[index].value in (None, "") for index in (2, 3, 4))
            assert all("不可出款" in line[index].comment.text for index in (2, 3, 4))
            assert line[5].value == amount
    finally:
        book.close()


@pytest.mark.parametrize("kind", ["refund", "subsidy_return"])
@pytest.mark.parametrize("status,marker,unpaid,net", [("settled", False, 0, 3200), ("open", True, 2000, 1200)])
def test_closed_missing_refund_renders_nominal_report_only(kind, status, marker, unpaid, net):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from io import BytesIO
    from types import SimpleNamespace

    from openpyxl import load_workbook

    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource
    from subsystems.staff_payables.accounts_payable_export import AccountsPayableExportWorkflow, ArchivedWorkbook

    target = date(2026, 3, 15)
    row = {
        **_row(obligation_type=kind, amount_due=unpaid, scheduled=3200, net_refunded=net, status=status, marker=marker),
        "case_no": "HIST-SYN-01", "obligation_identity": "hist:synthetic:one",
        "recipient_name": None, "refund_bank_code": None, "refund_account_no": None,
    }
    complete = {**row, "case_no": "HIST-SYN-02", "obligation_identity": "hist:synthetic:two",
                "recipient_name": "測試受款人", "refund_bank_code": "004", "refund_account_no": "0007"}
    state = [complete]
    cursor = SimpleNamespace(
        execute=lambda sql, params: (sql == _CLIENT_REFUNDS_SQL and params == (date(2026, 3, 1), date(2026, 3, 31))) or pytest.fail("month changed"),
        fetchall=lambda: tuple(state),
    )
    handoff = SubsidyPayableHandoff("unknown", False, False, 3200, True, confirmed=False)
    source = MySqlClientRefundExportSource(SimpleNamespace(cursor=lambda: nullcontext(cursor)), case_query=lambda _: handoff)
    archive = SimpleNamespace(save=lambda _, filename, data, digest: ArchivedWorkbook(f"/test/{filename}", digest))
    workflow = AccountsPayableExportWorkflow(SimpleNamespace(load=lambda _: ()), source, archive, nullcontext,
                                             lambda: datetime(2026, 3, 1, tzinfo=timezone.utc))

    def workbook():
        return load_workbook(BytesIO(workflow.export(target).workbook_bytes))

    with_complete = workbook()
    try:
        sheet = with_complete.active
        baseline = tuple(cell.value for cell in sheet[3])
        headers = tuple(cell.value for cell in sheet[2])
        assert baseline[2:6] == ("測試受款人", "0007", "004", 3200)
    finally:
        with_complete.close()

    state.append(row)
    fact = next(f for f in source.load(target) if f.case_no == row["case_no"])
    assert fact.recipient_incomplete and not fact.payable and not fact.anomaly
    assert fact.amount.amount == 3200
    _, preview = workflow.preview(target)
    assert [(x.case_no, x.reason) for x in preview.blocked_settlement_cases] == [
        ("HIST-SYN-01", "客戶退款缺少有效受款資料或帳戶。"),
    ]
    actual = workbook()
    try:
        sheet = actual.active
        assert sheet.max_column == 10 and tuple(cell.value for cell in sheet[2]) == headers
        by_case = {line[8].value: line for line in sheet.iter_rows(min_row=3)}
        assert set(by_case) == {"HIST-SYN-01", "HIST-SYN-02"}
        assert tuple(cell.value for cell in by_case["HIST-SYN-02"])[1:] == baseline[1:]
        report = by_case["HIST-SYN-01"]
        assert report[5].value == 3200
        for idx in (2, 3, 4):
            assert report[idx].value is None
            assert report[idx].fill.fgColor.rgb.endswith("FFF2CC")
            assert report[idx].comment.text == "受款資料待確認：僅供應付核對，不可出款。"
    finally:
        actual.close()


@pytest.mark.parametrize("change", [
    {"refund_account_no": "invalid", "refund_bank_code": None},
    {"refund_bank_code": "invalid"},
    {"net_refunded_ntd": -1},
    {"net_refunded_ntd": 100},
    {"amount_due_ntd": -1, "net_refunded_ntd": 3201},
    {"amount_due_ntd": 3300, "net_refunded_ntd": 0},
    {"obligation_status": "cancelled"},
])
def test_historical_recipient_report_still_rejects_anomalies(change):
    row = {**_row(obligation_type="refund", amount_due=0, scheduled=3200, net_refunded=3200,
                  status="settled", marker=True), "refund_account_no": None}
    fact = _refund_fact({**row, **change})
    assert not fact.payable and not fact.recipient_incomplete and fact.anomaly


@pytest.mark.parametrize("cap,allowed", [(3200, True), (3199, False), (None, False)])
def test_historical_subsidy_missing_recipient_retains_existing_amount_and_handoff_validation(cap, allowed):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource

    row = {**_row(amount_due=0, scheduled=3200, net_refunded=3200, status="settled"),
           "refund_account_no": None}
    cursor = SimpleNamespace(execute=lambda *_: None, fetchall=lambda: (row,))
    handoff = SubsidyPayableHandoff("advance", True, True, cap, False, confirmed=True) if cap is not None else None
    source = MySqlClientRefundExportSource(SimpleNamespace(cursor=lambda: nullcontext(cursor)), case_query=lambda _: handoff)
    fact, = source.load(date(2026, 3, 15))
    assert not fact.payable
    assert fact.recipient_incomplete is allowed
    assert fact.anomaly is not allowed
    if cap == 3199:
        assert "超出本案補助" in fact.block_reason
    if cap is None:
        assert "案件帳務暫無法核對" in fact.block_reason
