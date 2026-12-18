from datetime import date, datetime, timezone
from io import BytesIO

from openpyxl import load_workbook
import pytest

from domains.staff_payables.reconciliation import StaffPayableStatus
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.accounts_payable_export import AccountsPayableExportWorkflow, ArchivedWorkbook, CaseStaffPayableAuditItem, ClientRefundExportFact, StaffPayableExportFact, aggregate_accounts_payable_rows, build_accounts_payable_workbook


class _Snapshot:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _Source:
    def __init__(self, facts):
        self.facts = facts

    def load(self, target_date):
        assert target_date == date(2026, 8, 31)
        return self.facts


class _CaseSource(_Source):
    def __init__(self, facts):
        super().__init__(facts)
        self.case_calls = []

    def load_case(self, case_no, target_date):
        self.case_calls.append((case_no, target_date))
        return self.facts


class _ObservedSnapshot(_Snapshot):
    entered = 0
    exited = 0

    def __enter__(self):
        type(self).entered += 1
        return self

    def __exit__(self, *_):
        type(self).exited += 1
        return False


class _Archive:
    def __init__(self, digest=None):
        self.digest = digest
        self.calls = []

    def save(self, year, filename, content, digest):
        self.calls.append((year, filename, content, digest))
        return ArchivedWorkbook("C:/archive/" + filename, self.digest or digest)

    def list(self, year):
        assert year == 2026
        return ()


def _staff(identity, case, amount, *, status=StaffPayableStatus.PAYABLE, account="001"):
    return StaffPayableExportFact(identity, case, 7, "王月嫂", "812", account, MoneyNTD(amount), date(2026, 8, 31), status)


def _refund(identity, amount, *, payable=True, anomaly=False, refund_type="customer_refund"):
    return ClientRefundExportFact(identity, "CASE-R", "林客戶", "004", "998", MoneyNTD(amount), date(2026, 8, 31), payable, anomaly, refund_type)




def test_aggregate_merges_same_staff_day_and_excludes_non_payable_or_anomalous_rows():
    rows = aggregate_accounts_payable_rows(
        (
            _staff("obligation:2", "CASE-2", 200),
            _staff("obligation:1", "CASE-1", 300),
            _staff("obligation:partial", "CASE-P", 1500, status=StaffPayableStatus.PARTIALLY_PAID),
            _staff("obligation:3", "CASE-3", 99, status=StaffPayableStatus.COMPLETED),
            _staff("obligation:anomaly", "CASE-A", 100, status=StaffPayableStatus.ANOMALY),
            _staff("obligation:recovery", "CASE-O", 100, status=StaffPayableStatus.RECOVERY_REQUIRED),
        ),
        (_refund("refund:1", 120), _refund("refund:2", 88, anomaly=True), _refund("refund:3", 77, payable=False)),
    )

    assert [(item.payment_type, item.amount.amount, item.obligation_identities) for item in rows] == [
        ("client_refund", 120, ("refund:1",)),
        ("staff_payable", 2099, ("obligation:1", "obligation:2", "obligation:3", "obligation:partial")),
    ]


def test_aggregate_rejects_inconsistent_staff_bank_identity():
    from dataclasses import replace
    with pytest.raises(ValueError, match="accounts_payable_export_has_anomaly"):
        aggregate_accounts_payable_rows((_staff("obligation:1", "CASE-1", 100),
            replace(_staff("obligation:2", "CASE-2", 100), recipient_name="另一人")), ())


def test_export_preserves_staff_number_and_keeps_banks_and_recipient_accounts_separate():
    from dataclasses import replace
    first = replace(_staff("one", "CASE-1", 100), staff_union_no="00123")
    staff = (first, replace(first, obligation_identity="two", case_no="CASE-2", amount=MoneyNTD(200)),
             replace(first, obligation_identity="subsidy", outgoing_bank="633", amount=MoneyNTD(500)),
             replace(first, obligation_identity="other-account", bank_account="002", amount=MoneyNTD(50)))
    rows = aggregate_accounts_payable_rows(staff, (_refund("normal", 120), _refund("subsidy:1", 80, refund_type="subsidy_return")))
    sheet = load_workbook(BytesIO(build_accounts_payable_workbook(rows))).active
    values = list(sheet.values)[2:]
    assert [(row[0], row[1], row[5]) for row in values] == [
        ("8-31-1", "永豐銀行", 120),
        ("8-31-2", "永豐銀行", 300),
        ("8-31-3", "永豐銀行", 50),
        ("8-633-1", "台新銀行", 80),
        ("8-633-2", "台新銀行", 500),
    ]
    staff_values = [row for row in values if row[2] == "00123 王月嫂"]
    assert sorted((row[1], row[3], row[5]) for row in staff_values) == [
        ("台新銀行", "001", 500), ("永豐銀行", "001", 300), ("永豐銀行", "002", 50)]
    assert all(sheet.cell(index, 3).data_type == "s" for index in range(3, sheet.max_row + 1))
    assert [(row[1], row[5]) for row in values if row[2] == "林客戶"] == [("永豐銀行", 120), ("台新銀行", 80)]
    assert all(item.recipient_name == "王月嫂" for item in rows if item.payment_type == "staff_payable")


def test_missing_staff_number_does_not_remove_an_otherwise_payable_row():
    rows = aggregate_accounts_payable_rows((_staff("one", "CASE-1", 100),), ())
    sheet = load_workbook(BytesIO(build_accounts_payable_workbook(rows))).active
    assert sheet['C3'].value == '未設定 王月嫂'




def test_export_uses_snapshot_writes_hash_verified_archive_and_returns_workbook():
    archive = _Archive()
    workflow = AccountsPayableExportWorkflow(_Source((_staff("obligation:1", "CASE-1", 500),)), _Source((_refund("refund:1", 120),)), archive, _Snapshot, lambda: datetime(2026, 8, 31, 9, tzinfo=timezone.utc))

    receipt = workflow.export(date(2026, 8, 31))

    assert receipt.row_count == 2
    assert receipt.sha256 == archive.calls[0][3]
    assert receipt.filename.endswith(".xlsx")
    assert receipt.workbook_bytes.startswith(b"PK")


def test_export_rejects_archive_hash_mismatch():
    archive = _Archive("wrong")
    workflow = AccountsPayableExportWorkflow(_Source((_staff("obligation:1", "CASE-1", 500),)), _Source(()), archive, _Snapshot, lambda: datetime(2026, 8, 31, 9, tzinfo=timezone.utc))

    with pytest.raises(RuntimeError, match="accounts_payable_archive_failed"):
        workflow.export(date(2026, 8, 31))


def test_case_audit_uses_one_read_only_snapshot_and_does_not_load_other_payable_sources():
    _ObservedSnapshot.entered = 0
    _ObservedSnapshot.exited = 0
    item = CaseStaffPayableAuditItem(
        case_no="CASE-1",
        staff_id=None,
        recipient_name=None,
        obligation_identity=None,
        amount_due=None,
        balance=None,
        order_due_date=None,
        effective_due_date=None,
        source="order_facts",
        disposition="date_not_formed",
        reason="尚未形成月嫂應付款日期。",
    )
    staff_source = _CaseSource((item,))
    workflow = AccountsPayableExportWorkflow(
        staff_source,
        _Source(()),
        _Archive(),
        _ObservedSnapshot,
        lambda: datetime(2026, 8, 31, 9, tzinfo=timezone.utc),
    )

    result = workflow.query_case("CASE-1", date(2026, 8, 31))

    assert result == (item,)
    assert staff_source.case_calls == [("CASE-1", date(2026, 8, 31))]
    assert (_ObservedSnapshot.entered, _ObservedSnapshot.exited) == (1, 1)


def test_export_keeps_the_main_fixed_transfer_columns_for_client_subsidy_return():
    rows = aggregate_accounts_payable_rows((), (_refund("subsidy:1", 120, refund_type="subsidy_return"),))
    workbook = load_workbook(BytesIO(build_accounts_payable_workbook(rows)))
    values = list(workbook.active.values)

    assert workbook.active.title == "應付帳款表(每個月給會計)"
    assert values[0] == (None,) * 10
    assert values[1] == (
        "月份-銀行代碼-流水號", "銀行名稱", "客戶or服務人員姓名", "銀行帳號", "銀行代號(7碼)", "金額", "身分證字號(匯款到永豐才要填)", None, "案件編號", "匯款日期",
    )
    assert values[2][:-1] == ("8-633-1", "台新銀行", "林客戶", "998", "004", 120, None, None, "CASE-R")
    assert values[2][-1].date() == date(2026, 8, 31)
    assert workbook.active['E3'].data_type == 's'
    assert workbook.active['F3'].data_type == 'n'
