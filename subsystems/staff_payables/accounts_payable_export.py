"""Canonical monthly Accounts Payable workbook export."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from io import BytesIO
from typing import Literal, Protocol

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill

from domains.staff_payables.reconciliation import StaffPayableStatus
from shared_kernel.money import MoneyNTD
from shared_kernel.validation import require_canonical_text, require_positive_integer
from subsystems.staff_payables.accounts_payable_preflight import (
    AccountsPayablePreflight, BlockedSettlementCase,
)

_TEXT_MAXIMUM_LENGTH = 191
_HEADERS = (
    "月份-銀行代碼-流水號",
    "銀行名稱",
    "客戶or服務人員姓名",
    "銀行帳號",
    "銀行代號(7碼)",
    "金額",
    "身分證字號(匯款到永豐才要填)",
    None,
    "案件編號",
    "匯款日期",
)
_OUTGOING_BANKS = {"31": "永豐銀行", "633": "台新銀行"}


@dataclass(frozen=True, slots=True)
class StaffPayableExportFact:
    obligation_identity: str
    case_no: str
    staff_id: int
    recipient_name: str
    bank_code: str
    bank_account: str
    amount: MoneyNTD
    payment_date: date
    status: StaffPayableStatus
    recipient_identity_card: str = ""
    outgoing_bank: Literal["31", "633"] = "31"
    staff_union_no: str = ""
    block_reason: str | None = None

    def __post_init__(self) -> None:
        _validate_export_identity(self)
        require_positive_integer(self.staff_id, "staff id")
        _require_positive_money(self.amount)
        if self.outgoing_bank not in _OUTGOING_BANKS:
            raise ValueError("staff payable outgoing bank is invalid")


CaseStaffPayableSource = Literal["formal_obligation", "historical_projection", "order_facts"]
CaseStaffPayableDisposition = Literal[
    "selected_month",
    "other_month",
    "date_not_formed",
    "missing_calculation_basis",
    "paid_or_settled",
    "blocked",
]


@dataclass(frozen=True, slots=True)
class CaseStaffPayableAuditItem:
    case_no: str
    staff_id: int | None
    recipient_name: str | None
    obligation_identity: str | None
    amount_due: MoneyNTD | None
    balance: MoneyNTD | None
    order_due_date: date | None
    effective_due_date: date | None
    source: CaseStaffPayableSource
    disposition: CaseStaffPayableDisposition
    reason: str
    payment_status: Literal["pending", "partially_paid", "paid", "settled"] = "pending"
    funding_kind: Literal["client", "subsidy"] | None = None
    current_event_id: int | None = None


@dataclass(frozen=True, slots=True)
class ClientRefundExportFact:
    obligation_identity: str
    case_no: str
    recipient_name: str
    bank_code: str
    bank_account: str
    amount: MoneyNTD
    payment_date: date
    payable: bool
    anomaly: bool
    refund_type: str = "customer_refund"
    block_reason: str | None = None
    recipient_incomplete: bool = False

    def __post_init__(self) -> None:
        for value, field_name in (
            (self.obligation_identity, "obligation identity"),
            (self.case_no, "case number"),
        ):
            require_canonical_text(value, field_name, _TEXT_MAXIMUM_LENGTH)
        for value, field_name in (
            (self.recipient_name, "recipient name"),
            (self.bank_code, "bank code"),
            (self.bank_account, "bank account"),
        ):
            if not (self.anomaly or self.recipient_incomplete) or value != "":
                require_canonical_text(value, field_name, _TEXT_MAXIMUM_LENGTH)
        _require_positive_money(self.amount)
        if not all(isinstance(flag, bool) for flag in (self.payable, self.anomaly, self.recipient_incomplete)):
            raise TypeError("refund workflow flags must be bool")
        if self.recipient_incomplete and (
            self.payable or self.anomaly or not self.block_reason
            or all((self.recipient_name, self.bank_code, self.bank_account))
        ):
            raise ValueError("report-only refund must be incomplete and not transfer-ready")
        if self.refund_type not in {"customer_refund", "subsidy_return"}:
            raise ValueError("client refund type is invalid")




@dataclass(frozen=True, slots=True)
class AccountsPayableRow:
    payment_date: date
    payment_type: str
    recipient_name: str
    bank_code: str
    bank_account: str
    amount: MoneyNTD
    obligation_identities: tuple[str, ...]
    case_numbers: tuple[str, ...]
    recipient_identity_card: str = ""
    outgoing_bank: Literal["31", "633"] = "31"
    staff_union_no: str = ""
    recipient_incomplete: bool = False


@dataclass(frozen=True, slots=True)
class ArchivedWorkbook:
    absolute_path: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ArchivedWorkbookRecord:
    filename: str
    absolute_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class AccountsPayableExportReceipt:
    filename: str
    workbook_bytes: bytes
    sha256: str
    archived_path: str
    row_count: int


class StaffPayableExportSource(Protocol):
    def load(self, target_payment_date: date) -> tuple[StaffPayableExportFact, ...]: ...
    def load_case(
        self, case_no: str, target_payment_date: date
    ) -> tuple[CaseStaffPayableAuditItem, ...]: ...
    def find_historical_cases(
        self, keyword: str, target_payment_date: date
    ) -> tuple[CaseStaffPayableAuditItem, ...]: ...


class ClientRefundExportSource(Protocol):
    def load(self, target_payment_date: date) -> tuple[ClientRefundExportFact, ...]: ...




class WorkbookArchivePort(Protocol):
    def save(self, year: int, filename: str, workbook_bytes: bytes, sha256: str) -> ArchivedWorkbook: ...
    def list(self, year: int) -> tuple[ArchivedWorkbookRecord, ...]: ...


class ReadSnapshot(Protocol):
    def __enter__(self): ...
    def __exit__(self, *_): ...


class AccountsPayableExportWorkflow:
    def __init__(self, staff_source: StaffPayableExportSource, refund_source: ClientRefundExportSource, archive: WorkbookArchivePort, read_snapshot_factory: Callable[[], ReadSnapshot], clock: Callable[[], datetime],
                 preflight_source: Callable[[date], AccountsPayablePreflight] | None = None) -> None:
        self._staff_source = staff_source
        self._refund_source = refund_source
        self._archive = archive
        self._read_snapshot_factory = read_snapshot_factory
        self._clock = clock
        self._preflight_source = preflight_source

    def export(self, target_payment_date: date) -> AccountsPayableExportReceipt:
        rows = self._load_rows(target_payment_date)
        workbook_bytes = build_accounts_payable_workbook(rows)
        digest = hashlib.sha256(workbook_bytes).hexdigest()
        filename = _workbook_filename(target_payment_date, self._clock(), digest)
        archived = self._archive.save(target_payment_date.year, filename, workbook_bytes, digest)
        if archived.sha256 != digest:
            raise RuntimeError("accounts_payable_archive_failed")
        return AccountsPayableExportReceipt(filename, workbook_bytes, digest, archived.absolute_path, len(rows))

    def query(self, target_payment_date: date) -> tuple[AccountsPayableRow, ...]:
        return self._load_rows(target_payment_date)

    def preview(self, target_payment_date: date) -> tuple[tuple[AccountsPayableRow, ...], AccountsPayablePreflight]:
        with self._read_snapshot_factory():
            staff = self._staff_source.load(target_payment_date)
            refunds = self._refund_source.load(target_payment_date)
            preflight = self._preflight_source(target_payment_date) if self._preflight_source else AccountsPayablePreflight()
        return aggregate_accounts_payable_rows(staff, refunds), _with_export_exclusions(preflight, staff, refunds)

    def query_case(
        self, case_no: str, target_payment_date: date
    ) -> tuple[CaseStaffPayableAuditItem, ...]:
        require_canonical_text(case_no, "case number", 50)
        with self._read_snapshot_factory():
            return self._staff_source.load_case(case_no, target_payment_date)

    def query_historical_cases(self, keyword: str, target_payment_date: date):
        require_canonical_text(keyword, "historical payable lookup", 50)
        with self._read_snapshot_factory():
            return self._staff_source.find_historical_cases(keyword, target_payment_date)

    def query_archive(self, year: int) -> tuple[ArchivedWorkbookRecord, ...]:
        return self._archive.list(year)

    def _load_rows(self, target_payment_date: date) -> tuple[AccountsPayableRow, ...]:
        with self._read_snapshot_factory():
            staff = self._staff_source.load(target_payment_date)
            refunds = self._refund_source.load(target_payment_date)
        return aggregate_accounts_payable_rows(staff, refunds)


def subsidy_return_preflight_blocker(
    *,
    scheme: str | None,
    scheme_conflict: bool,
    full_subsidy: bool,
    subsidy_ntd: int | None,
    obligation_amount_ntd: int,
    nominal_amount_ntd: int,
    paid_ntd: int,
    recovered_ntd: int,
    noncash_ntd: int,
    amount_mode: str | None,
    lineage_count: int,
) -> tuple[str | None, bool]:
    """Return (blocker_reason, needs_amount_refresh) for a target-month open subsidy_return row."""
    if lineage_count > 1:
        return "補助退款明細存在多筆紀錄，請先人工核對案件帳務。", False
    if amount_mode == "manual":
        return None, False
    if scheme_conflict:
        return "補助方案存在衝突且有未結補助退款，請先核對案件帳務。", False
    if scheme != "advance" or full_subsidy:
        return "非方案二案件存在未結補助退款，請先人工核對案件帳務。", False
    if subsidy_ntd is None or subsidy_ntd < 0:
        return "正式補助金額待確認，無法核對補助退款金額。", False
    has_settlement = paid_ntd != 0 or recovered_ntd != 0 or noncash_ntd != 0
    mismatched = nominal_amount_ntd != subsidy_ntd or (
        not has_settlement and obligation_amount_ntd != subsidy_ntd
    )
    if not mismatched:
        return None, False
    if has_settlement:
        return (
            f"補助退款金額（NT$ {nominal_amount_ntd:,}）與最新補助額（NT$ {subsidy_ntd:,}）不符，"
            "且已有出款或核銷紀錄，請先人工核對案件帳務。",
            False,
        )
    return None, True


def split_self_pay_preflight_blocker(
    *,
    order_status: str | None,
    scheme: str | None,
    scheme_conflict: bool,
    full_subsidy: bool,
    scheme_case_total_ntd: int | None,
    subsidy_ntd: int | None,
    open_client_receivable_ntd: int,
    nominal_client_receivable_ntd: int,
    customer_paid_ntd: int,
) -> str | None:
    """Guard split cases where open client receivables exceed expected self-pay."""
    if (
        order_status == "訂單取消"
        or scheme != "split"
        or scheme_conflict
        or full_subsidy
        or scheme_case_total_ntd is None
        or subsidy_ntd is None
    ):
        return None
    if open_client_receivable_ntd <= 0:
        return None
    expected_self_pay = scheme_case_total_ntd - subsidy_ntd
    if nominal_client_receivable_ntd > expected_self_pay or customer_paid_ntd >= expected_self_pay:
        return "方案一（split）客戶自付額已與應收不符，尚有未結清尾款，請先核對案件帳務。"
    return None


def staff_total_drift_preflight_blocker(
    *,
    order_status: str | None,
    scheme_conflict: bool,
    scheme_case_total_ntd: int | None,
    staff_obligations_total_ntd: int | None,
    expected_staff_total_ntd: int | None = None,
) -> str | None:
    """Guard staff obligations against staff pricing, falling back only when unknown."""
    expected_total = (
        expected_staff_total_ntd if expected_staff_total_ntd is not None else scheme_case_total_ntd
    )
    if (
        order_status == "訂單取消"
        or scheme_conflict
        or expected_total is None
        or staff_obligations_total_ntd is None
    ):
        return None
    if staff_obligations_total_ntd != expected_total:
        return (
            f"月嫂應付總額（NT$ {staff_obligations_total_ntd:,}）與計價應付總額（NT$ {expected_total:,}）不符，"
            "請先核對案件帳務。"
        )
    return None


def _with_export_exclusions(
    preflight: AccountsPayablePreflight,
    staff_facts: tuple[StaffPayableExportFact, ...],
    refund_facts: tuple[ClientRefundExportFact, ...],
) -> AccountsPayablePreflight:
    reasons: dict[str, list[str]] = {}
    for item in preflight.blocked_settlement_cases:
        reasons.setdefault(item.case_no, []).append(item.reason)
    for item in (*staff_facts, *refund_facts):
        if item.block_reason is not None:
            case_reasons = reasons.setdefault(item.case_no, [])
            if item.block_reason not in case_reasons:
                case_reasons.append(item.block_reason)
    return replace(
        preflight,
        blocked_settlement_cases=tuple(
            BlockedSettlementCase(case_no, "；".join(case_reasons))
            for case_no, case_reasons in sorted(reasons.items())
        ),
    )


def aggregate_accounts_payable_rows(staff_facts: tuple[StaffPayableExportFact, ...], refund_facts: tuple[ClientRefundExportFact, ...]) -> tuple[AccountsPayableRow, ...]:
    staff_rows = _aggregate_staff_rows(
        tuple(
            item for item in staff_facts
            if item.status in {
                StaffPayableStatus.PAYABLE,
                StaffPayableStatus.PARTIALLY_PAID,
                StaffPayableStatus.COMPLETED,
            }
        )
    )
    refund_rows = tuple(
        _refund_row(item) for item in refund_facts
        if not item.anomaly and (item.payable or item.recipient_incomplete)
    )
    return _sort_rows((*staff_rows, *refund_rows))


def _sort_rows(rows):
    return tuple(sorted(rows, key=lambda item: (item.payment_date, item.payment_type, item.recipient_name)))


def _aggregate_staff_rows(facts):
    groups = {}
    for item in facts:
        groups.setdefault((item.staff_id, item.payment_date, item.outgoing_bank, item.bank_code, item.bank_account), []).append(item)
    return tuple(_staff_row(items) for _, items in sorted(groups.items(), key=lambda item: item[0]))


def _staff_row(items):
    _validate_staff_bank_identity(items)
    first = items[0]
    return AccountsPayableRow(
        payment_date=first.payment_date,
        payment_type="staff_payable",
        recipient_name=first.recipient_name,
        bank_code=first.bank_code,
        bank_account=first.bank_account,
        amount=MoneyNTD(sum(item.amount.amount for item in items)),
        obligation_identities=tuple(sorted({item.obligation_identity for item in items})),
        case_numbers=tuple(sorted({item.case_no for item in items})),
        recipient_identity_card=first.recipient_identity_card,
        outgoing_bank=first.outgoing_bank,
        staff_union_no=first.staff_union_no,
    )


def _validate_staff_bank_identity(items) -> None:
    identities = {(item.recipient_name, item.staff_union_no, item.bank_code, item.bank_account) for item in items}
    if len(identities) != 1:
        raise ValueError("accounts_payable_export_has_anomaly")


def _refund_row(item):
    return AccountsPayableRow(
        payment_date=item.payment_date,
        payment_type=(
            "client_subsidy_return"
            if item.refund_type == "subsidy_return"
            else "client_refund"
        ),
        recipient_name=item.recipient_name,
        bank_code=item.bank_code,
        bank_account=item.bank_account,
        amount=item.amount,
        obligation_identities=(item.obligation_identity,),
        case_numbers=(item.case_no,),
        outgoing_bank="633" if item.refund_type == "subsidy_return" else "31",
        recipient_incomplete=item.recipient_incomplete,
    )




def build_accounts_payable_workbook(rows: tuple[AccountsPayableRow, ...]) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "應付帳款表(每個月給會計)"
    worksheet.append((None,))
    worksheet.append(_HEADERS)
    _style_headers(worksheet)
    for row, recipient_incomplete in _transfer_rows(rows):
        worksheet.append(row)
        if recipient_incomplete:
            for column in (3, 4, 5):
                cell = worksheet.cell(worksheet.max_row, column)
                if not cell.value:
                    cell.fill = PatternFill(fill_type="solid", fgColor="FFF2CC")
                    cell.comment = Comment("受款資料待確認：僅供應付核對，不可出款。", "帳務清冊")
    worksheet.freeze_panes = "A3"
    for cells in worksheet.iter_rows(min_row=3):
        for index in (0, 2, 3, 4, 6, 8):
            cells[index].data_type = "s"
            cells[index].number_format = "@"
        cells[5].number_format = "#,##0"
        cells[9].number_format = "yyyy/mm/dd"
    _set_column_widths(worksheet)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _transfer_rows(rows):
    serials = {bank_code: 0 for bank_code in _OUTGOING_BANKS}
    # Group by outgoing bank with a stable sort so each bank keeps its serial order.
    for row in sorted(rows, key=lambda item: _outgoing_bank(item) != "31"):
        outgoing_bank = _outgoing_bank(row)
        serials[outgoing_bank] += 1
        yield ((
            f"{row.payment_date.month}-{outgoing_bank}-{serials[outgoing_bank]}",
            _OUTGOING_BANKS[outgoing_bank],
            f"{row.staff_union_no or '未設定'} {row.recipient_name}" if row.payment_type == "staff_payable" else row.recipient_name,
            row.bank_account,
            row.bank_code,
            row.amount.amount,
            row.recipient_identity_card if outgoing_bank == "31" else "",
            None,
            ",".join(row.case_numbers),
            row.payment_date,
        ), row.recipient_incomplete)


def _outgoing_bank(row):
    return row.outgoing_bank


def _style_headers(worksheet) -> None:
    for cell in worksheet[2]:
        if cell.value is None:
            continue
        cell.fill = PatternFill(fill_type="solid", fgColor="FFFF00")
        cell.font = Font(bold=True)


def _set_column_widths(worksheet) -> None:
    for column, width in {
        "A": 22.5, "B": 31.25, "C": 22, "D": 22, "E": 14.75,
        "F": 11.125, "G": 29.875, "H": 3, "I": 18, "J": 19.125,
    }.items():
        worksheet.column_dimensions[column].width = width


def _workbook_filename(target_date: date, generated_at: datetime, digest: str) -> str:
    if generated_at.tzinfo is None:
        raise ValueError("export clock must be timezone-aware")
    timestamp = generated_at.strftime("%Y%m%dT%H%M%S%f")
    return f"accounts-payable-{target_date.isoformat()}-{timestamp}-{digest[:12]}.xlsx"


def _validate_export_identity(item: StaffPayableExportFact) -> None:
    for value, field_name in ((item.obligation_identity, "obligation identity"), (item.case_no, "case number"), (item.recipient_name, "recipient name")):
        require_canonical_text(value, field_name, _TEXT_MAXIMUM_LENGTH)
    if item.status is not StaffPayableStatus.ANOMALY:
        require_canonical_text(item.bank_code, "bank code", _TEXT_MAXIMUM_LENGTH)
        require_canonical_text(item.bank_account, "bank account", _TEXT_MAXIMUM_LENGTH)


def _require_positive_money(value: MoneyNTD) -> None:
    if not isinstance(value, MoneyNTD):
        raise TypeError("export amount must be MoneyNTD")
    require_positive_integer(value.amount, "export amount")


__all__ = ['AccountsPayableExportReceipt', 'AccountsPayableExportWorkflow', 'AccountsPayableRow', 'ArchivedWorkbook', 'ArchivedWorkbookRecord', 'ClientRefundExportFact', 'ClientRefundExportSource', 'ReadSnapshot', 'StaffPayableExportFact', 'StaffPayableExportSource', 'WorkbookArchivePort', 'aggregate_accounts_payable_rows', 'build_accounts_payable_workbook', 'subsidy_return_preflight_blocker', 'split_self_pay_preflight_blocker', 'staff_total_drift_preflight_blocker']
