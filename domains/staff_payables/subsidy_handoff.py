"""HANDOFF-01..06: subsidy purpose never creates or rewrites a financial obligation."""
from dataclasses import dataclass

from domains.client_finance.subsidy_coverage import FullSubsidyClientCash


@dataclass(frozen=True, slots=True)
class SubsidyHandoffFacts:
    manual_scheme: str | None
    historical_scheme: str
    historical_conflict: bool
    order_status: str
    total_ntd: int | None
    subsidy_ntd: int | None
    customer_amount_ntd: int | None
    customer_paid_ntd: int | None
    staff_paid_ntd: int | None
    staff_subsidy_paid_ntd: int | None
    customer_subsidy_paid_ntd: int | None
    government_received_ntd: int | None
    has_customer_subsidy_payable: bool
    full_subsidy_order: bool | None = None
    funding_conflict: bool = False
    confirmation_source: str | None = None
    bank_candidate: bool = False
    direct_arrangement_active: bool = False
    saved_advance: bool = False
    open_subsidy_return_count: int = 0
    open_subsidy_return_total_ntd: int | None = None
    open_subsidy_return_remaining_ntd: int | None = None
    open_subsidy_return_paid_ntd: int | None = None
    correction_refund_ntd: int | None = None
    customer_evidence_ambiguous: bool = False
    corrected_split_self_pay_ntd: int | None = None
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    unallocated_service_funding: bool = False
    proven_general_refund_ntd: int | None = None
    untouched_advance_subsidy_liability: bool = False


@dataclass(frozen=True, slots=True)
class SubsidyPayableHandoff:
    scheme: str
    manual: bool
    service_completed: bool
    subsidy_ntd: int | None
    full_subsidy: bool
    confirmation_required: bool = False
    staff_subsidy_reason: str | None = None
    client_subsidy_reason: str | None = None
    confirmed: bool = False


def decide_subsidy_handoff(facts: SubsidyHandoffFacts) -> SubsidyPayableHandoff:
    manual_scheme = facts.manual_scheme
    confirmed = manual_scheme in {'split', 'advance', 'direct'}
    manual = confirmed and facts.confirmation_source not in {'bank', 'receipt'}
    historical = facts.order_status.startswith('歷史')
    completed = facts.order_status in {'訂單完成', '訂單取消', '成立後未服務', '歷史訂單－服務完成', '歷史訂單－帳務完成'}
    scheme = manual_scheme if confirmed and manual_scheme is not None else (
        facts.historical_scheme if historical else 'unknown'
    )
    full = facts.full_subsidy_order if facts.full_subsidy_order is not None else (
        facts.customer_amount_ntd == 0 and facts.total_ntd is not None and facts.total_ntd == facts.subsidy_ntd
    )
    cash = facts.full_subsidy_client_cash
    paid = facts.customer_paid_ntd or 0
    cash_reconciled = cash.reconciled if cash is not None else paid == 0
    staff_reason = client_reason = None
    if full and scheme == 'advance':
        staff_reason = client_reason = '免自備正式款項與人工補助歸屬矛盾，保留原金額並待確認。'
    elif full and scheme == 'direct':
        staff_reason = '本案補助由政府直撥月嫂，請核對政府給付紀錄。'
        if any((amount or 0) > 0 for amount in (
            facts.government_received_ntd, facts.staff_subsidy_paid_ntd, facts.customer_subsidy_paid_ntd)):
            client_reason = '政府直付安排與工會已經手的補助金流矛盾，請核對原始依據。'
    elif facts.full_subsidy_order and not confirmed:
        staff_reason = client_reason = '待確認補助撥款方式：方案 1 或方案 3。'
    elif facts.direct_arrangement_active and scheme != 'direct':
        staff_reason = client_reason = '本案有政府直付安排，請沿原入口核對。'
    elif not confirmed:
        if not historical:
            staff_reason = client_reason = '補助方案尚未正式確認，請由人工或銀行明細確認補助歸屬。'
        elif facts.historical_conflict:
            staff_reason = client_reason = '歷史補助方案或金額來源互相衝突，請由原帳務流程核對。'
    elif facts.full_subsidy_order and facts.historical_conflict:
        staff_reason = client_reason = '全額免自備的補助方案或金額來源衝突，請核對原帳。'
    elif not completed:
        staff_reason = client_reason = '服務尚未正式結束，補助款尚未交接應付流程。'
    elif facts.total_ntd is None or facts.subsidy_ntd is None or (facts.full_subsidy_order and facts.total_ntd <= 0):
        staff_reason = client_reason = '案件總額或正式補助金額來源待確認。'
    elif not 0 <= facts.subsidy_ntd <= facts.total_ntd:
        staff_reason = client_reason = '正式補助金額與案件總額矛盾，請由原帳務流程核對。'
    elif facts.funding_conflict:
        staff_reason = client_reason = '正式客戶計價與月嫂應收來源互相矛盾，請由原帳務流程核對。'
    elif facts.unallocated_service_funding and cash_reconciled:
        staff_reason = client_reason = '服務差額尚未分配，正式補助金額不變；請核對是否為國定假日加給。'
    elif facts.full_subsidy_order and (facts.customer_amount_ntd != 0 or not cash_reconciled or facts.subsidy_ntd != facts.total_ntd):
        staff_reason = client_reason = '免自備正式來源與既有客戶款項矛盾，保留原證據並待確認。'
    elif scheme == 'split':
        self_pay = facts.total_ntd - facts.subsidy_ntd
        self_pay_cash = 0 if full and cash_reconciled else paid
        if (facts.staff_subsidy_paid_ntd or 0) > facts.subsidy_ntd:
            staff_reason = '已轉交月嫂的補助超出本案正式補助，請由原帳務流程核對。'
        elif facts.has_customer_subsidy_payable or (facts.customer_subsidy_paid_ntd or 0) > 0:
            staff_reason = '補助轉交月嫂與既有客戶補助退款矛盾，保留原款項並待確認。'
        elif (facts.bank_candidate and self_pay_cash > facts.total_ntd) or (
            not facts.bank_candidate and (
                self_pay_cash > self_pay
                or (
                    facts.customer_amount_ntd not in (self_pay, facts.total_ntd)
                    and facts.corrected_split_self_pay_ntd != self_pay
                )
            )
        ):
            staff_reason = '客戶期款或實收款金額與分別入款安排不符，請由原帳務流程核對。'
        elif facts.staff_paid_ntd is not None and facts.staff_paid_ntd >= facts.total_ntd:
            staff_reason = '月嫂已收足案件總額，不再另付補助款；請核對原應付餘額。'
    elif scheme == 'advance':
        # An already-established Taishin obligation stays reconcilable after
        # a formal correction only when the saved advance scheme, the unique
        # open subsidy return, the corrected billing, and the matching
        # general refund together explain the excess cash. Receipt reversals
        # already reduce customer_paid_ntd, so they break the equality.
        correction_explained = (
            facts.bank_candidate and facts.saved_advance
            and not facts.customer_evidence_ambiguous
            and facts.open_subsidy_return_count == 1
            and facts.open_subsidy_return_total_ntd == facts.subsidy_ntd
            and facts.open_subsidy_return_remaining_ntd == facts.subsidy_ntd
            and facts.open_subsidy_return_paid_ntd == 0
            and facts.customer_paid_ntd is not None and facts.customer_paid_ntd > facts.total_ntd
            # Stage presentation may omit the three-stage total after correction;
            # only the proven original liability and linked cash difference may substitute.
            and facts.customer_amount_ntd in (None, facts.total_ntd)
            and facts.correction_refund_ntd == facts.customer_paid_ntd - facts.total_ntd
        )
        advance_excess_explained = (
            not full
            and (not facts.bank_candidate or (
                facts.saved_advance and facts.has_customer_subsidy_payable
                and facts.untouched_advance_subsidy_liability
            ))
            and facts.order_status == '訂單完成'
            and not facts.customer_evidence_ambiguous
            and facts.total_ntd is not None
            and facts.customer_paid_ntd is not None
            and facts.customer_paid_ntd > facts.total_ntd
            and facts.customer_amount_ntd == facts.total_ntd
            and facts.proven_general_refund_ntd == facts.customer_paid_ntd - facts.total_ntd
        )
        if full or facts.customer_evidence_ambiguous or (facts.customer_paid_ntd != facts.total_ntd and not (
            facts.bank_candidate and facts.has_customer_subsidy_payable
            and facts.customer_paid_ntd is not None and 0 <= facts.customer_paid_ntd < facts.total_ntd
        ) and not correction_explained and not advance_excess_explained):
            client_reason = '客戶實際墊款依據不足，保留既有款項並待確認。'
        elif (facts.staff_subsidy_paid_ntd or 0) > 0:
            client_reason = '補助已有轉交月嫂紀錄，與退客戶安排矛盾；請由原帳務流程核對。'
    elif scheme == 'direct' and any((amount or 0) > 0 for amount in (
        facts.government_received_ntd, facts.staff_subsidy_paid_ntd, facts.customer_subsidy_paid_ntd)):
        client_reason = '政府直付安排與工會已經手的補助金流矛盾，請核對原始依據。'
    if scheme in {'split', 'direct'}:
        client_reason = client_reason or '既有客戶補助退款與案件方案的受款對象不符，請由原帳務流程更正。'
    elif scheme not in {'advance'} and not (historical and not confirmed and not facts.historical_conflict):
        client_reason = client_reason or '補助退款方案與對象待核對；既有款項保留。'
    return SubsidyPayableHandoff(scheme, manual, completed, facts.subsidy_ntd, full,
        confirmed or not historical or facts.full_subsidy_order is True, staff_reason, client_reason, confirmed)


def subsidy_refund_amount_reason(subsidy_ntd: int | None, remaining_ntd: int, refunded_ntd: int) -> str | None:
    if subsidy_ntd is not None and remaining_ntd > 0 and remaining_ntd + refunded_ntd > subsidy_ntd:
        return '正式客戶補助退款金額超出本案補助，請由原帳務流程核對。'
    return None
