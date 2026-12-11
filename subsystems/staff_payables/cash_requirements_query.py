"""Read-only cash planning from current payable and arranged-service facts."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, Protocol

from domains.client_finance.subsidy_advance import subsidy_advance_due_date
from domains.staff_payables.subsidy_handoff import subsidy_refund_amount_reason
from subsystems.staff_payables.accounts_payable_export import CaseStaffPayableAuditItem

PaymentKind = Literal["staff_payable", "client_refund", "client_subsidy_return"]
PaymentStatus = Literal["pending", "partially_paid", "paid", "settled"]


@dataclass(frozen=True, slots=True)
class CashRefundFact:
    identity: str
    kind: PaymentKind
    amount_ntd: int
    payment_date: date | None
    recipient_name: str
    recipient_ready: bool
    payment_status: PaymentStatus = "pending"
    settled_amount_ntd: int = 0


@dataclass(frozen=True, slots=True)
class CashRequirementCase:
    case_no: str
    client_name: str
    order_status: str
    has_arrangement: bool
    planned_end_date: date | None
    identity_status: str
    service_hours: Decimal | None
    floor_fee: Decimal | None
    client_hourly_rate_ntd: int | None
    service_fees_collected: bool | None
    has_subsidy_return: bool
    staff_items: tuple[CaseStaffPayableAuditItem, ...]
    refunds: tuple[CashRefundFact, ...]
    confirmed_scheme: str = "unknown"
    subsidy_ntd: int | None = None
    scheme_conflict: bool = False
    subsidy_refund_reason: str | None = None
    confirmed_subsidy_plan: bool = False
    confirmation_required: bool = False
    service_completed: bool = False


@dataclass(frozen=True, slots=True)
class CashRequirementRow:
    row_id: str
    case_no: str
    recipient_name: str | None
    payment_type: PaymentKind
    certainty: Literal["estimated", "confirmed"]
    source: Literal["staff_obligation", "historical_payroll", "missing_payroll", "client_refund", "subsidy_estimate"]
    source_amount_ntd: int | None
    unpaid_amount_ntd: int | None
    payment_date: date | None
    date_is_estimate: bool
    pending_reasons: tuple[str, ...]
    staff_id: int | None = None
    payment_status: PaymentStatus = "pending"


@dataclass(frozen=True, slots=True)
class CashRequirementPage:
    rows: tuple[CashRequirementRow, ...]
    next_cursor: str | None


class CashRequirementsRepository(Protocol):
    def query_cases(self, after_case_no: str | None, limit: int) -> tuple[CashRequirementCase, ...]: ...


def query_cash_requirements(repository: CashRequirementsRepository, *, page_size: int = 100,
                            after_case_no: str | None = None) -> CashRequirementPage:
    if isinstance(page_size, bool) or not 1 <= page_size <= 200:
        raise ValueError("cash_requirements_page_size_invalid")
    facts = repository.query_cases(after_case_no, page_size + 1)
    rows = tuple(row for case in facts[:page_size] for row in _case_rows(case))
    return CashRequirementPage(rows, facts[page_size - 1].case_no if len(facts) > page_size else None)


def _case_rows(case: CashRequirementCase) -> tuple[CashRequirementRow, ...]:
    rows = []
    for item in case.staff_items:
        if not case.has_arrangement and item.source == "order_facts":
            continue
        reasons = []
        if item.amount_due is None:
            reasons.append("月嫂應付金額缺少計算依據，待確認")
        if item.effective_due_date is None and item.payment_status not in {"paid", "settled"}:
            reasons.append("月嫂付款日尚未確定")
        if item.balance is not None and item.balance.amount < 0:
            reasons.append("已有超付款，請至人員帳務處理追償")
        elif item.disposition == "blocked":
            reasons.append("月嫂付款狀態或受款資料待確認")
            if item.reason and item.reason not in reasons:
                reasons.append(item.reason)
        source = {"formal_obligation": "staff_obligation", "historical_projection": "historical_payroll", "order_facts": "missing_payroll"}[item.source]
        rows.append(CashRequirementRow(
            (item.obligation_identity or f"{case.case_no}:staff:{item.staff_id or 'unknown'}")
            + (f":funding:{item.funding_kind}:due:{item.effective_due_date.isoformat() if item.effective_due_date else 'unknown'}"
               if item.funding_kind is not None else f":due:{item.effective_due_date.isoformat()}"
               if sum(other.obligation_identity == item.obligation_identity for other in case.staff_items) > 1 and item.effective_due_date else ""),
            case.case_no, item.recipient_name,
            "staff_payable", "confirmed" if item.source == "formal_obligation" else "estimated", source,
            None if item.amount_due is None else item.amount_due.amount,
            None if item.balance is None else max(0, item.balance.amount), item.effective_due_date, False, tuple(reasons), item.staff_id,
            item.payment_status,
        ))
    for refund in case.refunds:
        if refund.amount_ntd <= 0 and refund.payment_status not in {"paid", "settled"}:
            continue
        reasons = []
        if refund.payment_date is None and refund.payment_status not in {"paid", "settled"}:
            reasons.append("退款付款日尚未確定")
        if not refund.recipient_ready and refund.payment_status not in {"paid", "settled"}:
            reasons.append("退款收款資料待確認")
        if refund.kind == 'client_subsidy_return' and refund.payment_status not in {'paid', 'settled'}:
            amount_reason = (subsidy_refund_amount_reason(case.subsidy_ntd, refund.amount_ntd, refund.settled_amount_ntd)
                             if case.confirmed_subsidy_plan else None)
            if case.subsidy_refund_reason or amount_reason:
                reasons.append(case.subsidy_refund_reason or amount_reason)
            elif case.scheme_conflict or case.confirmed_scheme in {'split', 'direct'}:
                reasons.append('補助退款與本案正式方案或款項來源衝突，請核對原始依據')
            elif case.confirmed_scheme != 'advance':
                reasons.append('補助退款方案與對象待核對；既有款項保留')
        rows.append(CashRequirementRow(refund.identity, case.case_no, refund.recipient_name,
            refund.kind, "confirmed", "client_refund", refund.amount_ntd + refund.settled_amount_ntd, refund.amount_ntd,
            refund.payment_date, False, tuple(reasons), payment_status=refund.payment_status))
    if case.has_subsidy_return or not case.has_arrangement or case.order_status == '訂單取消':
        return tuple(rows)
    if case.confirmation_required:
        if case.subsidy_ntd == 0:
            return tuple(rows)
        if not case.confirmed_subsidy_plan:
            # Ongoing cases may be planned, but they still do not authorize a refund.
            planned_due = (
                subsidy_advance_due_date(case.planned_end_date)
                if not case.service_completed and case.planned_end_date is not None else None
            )
            rows.append(CashRequirementRow(f"{case.case_no}:subsidy:pending", case.case_no, None,
                'client_subsidy_return', 'estimated', 'subsidy_estimate', None, None, planned_due, planned_due is not None,
                (case.subsidy_refund_reason or '補助方案尚未正式確認，請由人工或銀行明細確認補助歸屬。',)))
            return tuple(rows)
        if case.confirmed_scheme != 'advance':
            if case.subsidy_refund_reason and case.confirmed_scheme == 'direct' and case.subsidy_refund_reason.startswith('政府直付'):
                rows.append(CashRequirementRow(f"{case.case_no}:subsidy:pending", case.case_no, None,
                    'client_subsidy_return', 'estimated', 'subsidy_estimate', None, None, None, False,
                    (case.subsidy_refund_reason,)))
            return tuple(rows)
    elif case.confirmed_scheme != 'advance' or case.scheme_conflict:
        return tuple(rows)
    if case.subsidy_ntd == 0:
        return tuple(rows)
    reasons = ["補助退款計算資料待確認"]
    if case.confirmed_subsidy_plan:
        reasons.append('尚未建立正式補助退款應付，請由原帳務流程處理')
        if case.subsidy_refund_reason:
            reasons.append(case.subsidy_refund_reason)
    if case.subsidy_ntd is None:
        reasons.append("正式補助金額來源待確認")
    due_date = subsidy_advance_due_date(case.planned_end_date) if case.planned_end_date else None
    if due_date is None:
        reasons.append("預計服務結束日尚未確定")
    rows.append(CashRequirementRow(f"{case.case_no}:subsidy:estimate", case.case_no, case.client_name,
        "client_subsidy_return", "estimated", "subsidy_estimate", case.subsidy_ntd,
        case.subsidy_ntd, due_date, due_date is not None, tuple(reasons)))
    return tuple(rows)
