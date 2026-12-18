"""Compose typed owner queries; display warnings never change accounting facts."""
from __future__ import annotations
from dataclasses import dataclass, replace
from typing import Callable, Protocol, cast
from domains.client_finance.obligation_balance_projection import CustomerCollectionAmount
from domains.client_finance.obligation_planning import ClientSubsidyReturnPlan
from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
from domains.payroll.installments import ObsoleteSubsidyPortion, PayrollInstallment
from shared_kernel.fingerprints import PreviewFingerprint

from domains.finance_import.statement_archive import (
    accounting_warning, ReconciledSubsidyEvidence,
    ArrangementEvent, CaseArrangement,
    CaseSubsidyPlan,
)
from domains.finance_import.statement_archive import CollectionProgress
from subsystems.finance_import.case_list_accounting import (
    apply_case_review_blockers,
    historical_obligations_mismatch,
    resolve_case_collection,
)
from subsystems.client_finance.case_accounting_query import (
    ClientAccountingItem, ClientAccountingTransaction, ClientCancellationAccounting, ClientCaseFunding, ClientCasePaymentTerms,
)
from subsystems.staff_payables.case_accounting_query import StaffAccountingAvailability, StaffAccountingItem, StaffAccountingTransaction


@dataclass(frozen=True)
class SubsidyPlanApplyResult:
    case_no: str
    applied_version: int
    plan: CaseSubsidyPlan
    manual_adjustment_reminder: str | None = None


@dataclass(frozen=True)
class StoredSubsidyPlanCommand:
    intent: tuple[str, int, str, str]
    manual_adjustment_reminder: str | None = None


@dataclass(frozen=True)
class SubsidyPlanPayable:
    identity: str
    recipient: str
    amount_ntd: int
    due_date: str | None


@dataclass(frozen=True)
class SubsidyPlanStaffInstallments:
    identity: str
    portions: tuple[PayrollInstallment, ...]
    replace_unpaid_client_only: bool = False


@dataclass(frozen=True)
class SubsidyPlanPreview:
    case_no: str
    scheme: str
    plan_version: int
    subsidy_ntd: int | None
    total_ntd: int | None
    confirmation_only: bool
    payables: tuple[SubsidyPlanPayable, ...]
    blocker: str | None
    fingerprint: PreviewFingerprint
    refund_plan: ClientSubsidyReturnPlan | None = None
    installments: tuple[SubsidyPlanStaffInstallments, ...] = ()
    manual_adjustment_reminder: str | None = None
    refund_adjustment_event_id: int | None = None
    original_unpaid_refund_ntd: int | None = None
    isolated_refund: bool = False
    obsolete_staff_subsidy_portions: tuple[ObsoleteSubsidyPortion, ...] = ()


def has_pending_subsidy_return(case: CaseAccounting) -> bool:
    return any(
        item.obligation_type == "subsidy_return" and item.remaining_ntd > 0
        for item in case.client_items
    )


class AccountingConflict(ValueError):
    pass


class ArrangementNotReady(ValueError):
    pass


@dataclass(frozen=True)
class ArrangementApplyResult:
    case_no: str
    applied_version: int
    arrangement: CaseArrangement


@dataclass(frozen=True)
class AccountingWarning:
    item_identity: str
    kind: str
    expected_ntd: int
    actual_ntd: int
    difference_ntd: int
    source_version: str
    dismissed: bool = False
    dismissed_by: str | None = None
    dismissed_at: str | None = None


@dataclass(frozen=True)
class AccountingBankFact:
    identity: str
    occurred_on: str
    direction: str
    amount_ntd: int
    cases: tuple[str, ...]
    bank: str | None = None
    cash_flow: str | None = None


@dataclass(frozen=True)
class CaseBankMemo:
    identity: str
    occurred_on: str | None
    memo: str


@dataclass(frozen=True)
class SubsidyPayment:
    recipient: str
    party: str
    amount_ntd: int
    due_date: str | None
    source: str
    staff_id: int | None = None
    staff_union_no: str | None = None


def _subsidy_payments(scheme, subsidy, service_end, client_name, client_items, staff_items):
    from domains.client_finance.subsidy_advance import subsidy_advance_due_date

    formal = (
        *(SubsidyPayment("staff", item.party, portion.amount_ntd,
                         portion.due_date.isoformat() if portion.due_date else None, "formal",
                         item.staff_id, item.staff_union_no)
          for item in staff_items for portion in item.funding_portions if portion.funding_kind == "subsidy"),
        *(SubsidyPayment("client", item.party, item.expected_ntd, item.due_date, "formal")
          for item in client_items if item.obligation_type == "subsidy_return" and item.direction == "payable"),
    )
    if formal:
        return formal
    if scheme not in {"split", "advance"} or subsidy is None or subsidy <= 0:
        return ()
    date = subsidy_advance_due_date(service_end).isoformat() if service_end else None
    if scheme == "advance":
        return (SubsidyPayment("client", client_name, subsidy, date, "estimate"),)
    staff = {(item.staff_id, item.party): item.staff_union_no for item in staff_items if item.party}
    if len(staff) == 1:
        (staff_id, party), union_no = next(iter(staff.items()))
        return (SubsidyPayment("staff", party, subsidy, date, "estimate", staff_id, union_no),)
    return (SubsidyPayment("staff", "、".join(
        f"{union_no or '未設定'} {party}" if staff_id is not None else party
        for (staff_id, party), union_no in staff.items()
    ), subsidy, date, "estimate"),)


@dataclass(frozen=True)
class CaseAccountingActionHints:
    subsidy_refund_pending: bool
    subsidy_installments_pending: bool
    subsidy_installments_missing: bool
    subsidy_confirmation_evidence_changed: bool
    subsidy_reconfirmation_required: bool
    unpaid_subsidy_refund_ntd: int | None
    payroll_review_required: bool


def case_accounting_action_hints(
    client_items: tuple[ClientAccountingItem, ...], staff_items: tuple[StaffAccountingItem, ...],
    staff_availability: tuple[StaffAccountingAvailability, ...], *,
    order_status: str | None, historical: bool, saved_scheme: str | None, subsidy_ntd: int | None,
    conflict: bool, scheme_reason: str | None, no_subsidy_required: bool, reasons: tuple[str, ...],
) -> CaseAccountingActionHints:
    """Read-only advisories; the owning preview still checks whether Apply is allowed."""
    completed = order_status in {"訂單完成", "歷史訂單－服務完成", "歷史訂單－帳務完成"}
    refunds = tuple(item for item in client_items if item.direction == "payable" and item.obligation_type == "subsidy_return")
    refund_pending = not no_subsidy_required and saved_scheme == "advance" and not refunds
    allocated = sum(portion.amount_ntd for item in staff_items for portion in item.funding_portions
                    if portion.funding_kind == "subsidy")
    installments_pending = bool(saved_scheme == "split" and completed and subsidy_ntd and allocated < subsidy_ntd)
    evidence_changed = saved_scheme is not None and bool(conflict or scheme_reason)
    refund = refunds[0] if len(refunds) == 1 else None
    unpaid_refund = (
        refund.expected_ntd if saved_scheme == "advance" and completed and not historical and refund is not None
        and subsidy_ntd is not None and refund.actual_ntd == 0 and not refund.settled
        and refund.remaining_ntd == refund.expected_ntd and refund.expected_ntd != subsidy_ntd else None
    )
    payroll_review = order_status != "成立後未服務" and (
        any(item.status != "formal" for item in staff_availability)
        or any(reason in {"staff_payroll_missing", "staff_payroll_unverified"} for reason in reasons)
    )
    return CaseAccountingActionHints(
        refund_pending, installments_pending, saved_scheme == "split" and subsidy_ntd != 0 and allocated == 0,
        evidence_changed,
        evidence_changed or refund_pending or installments_pending or unpaid_refund is not None,
        unpaid_refund, payroll_review,
    )


@dataclass(frozen=True)
class CaseAccounting:
    case_no: str
    client_name: str
    receivable_ntd: int | None
    received_ntd: int | None
    payable_ntd: int | None
    paid_ntd: int | None
    pending_warning_count: int
    client_items: tuple[ClientAccountingItem, ...]
    staff_items: tuple[StaffAccountingItem, ...]
    transactions: tuple[ClientAccountingTransaction | StaffAccountingTransaction, ...]
    warnings: tuple[AccountingWarning, ...]
    bank_facts: tuple[AccountingBankFact, ...] = ()
    historical_marker: HistoricalAccountingMarker | None = None
    remaining_in_ntd: int | None = None
    remaining_out_ntd: int | None = None
    staff_receivable_ntd: int | None = None
    customer_amount_ntd: int | None = None
    customer_fully_received: bool | None = None
    subsidy_ntd: int | None = None
    scheme: str = "unknown"
    cash_by_flow: dict[str, int] | None = None
    cash_net_ntd: int | None = None
    customer_burden_ntd: int | None = None
    arrangement: CaseArrangement | None = None
    scheme_conflict: bool = False
    can_confirm_direct: bool = False
    collection_progress: CollectionProgress | None = None
    subsidy_plan: CaseSubsidyPlan | None = None
    ongoing_completed: bool = False
    customer_paid_ntd: int | None = None
    funding: ClientCaseFunding | None = None
    cancellation_settlement: ClientCancellationAccounting | None = None
    bank_memos: tuple[CaseBankMemo, ...] = ()
    subsidy_payments: tuple[SubsidyPayment, ...] = ()
    estimated_subsidy_payment_date: str | None = None
    zero_stages: tuple[str, ...] = ()
    full_subsidy: bool = False
    unallocated_service_difference_ntd: int | None = None
    stale_payment_evidence_identities: tuple[str, ...] = ()
    pending_bank_row_identities: tuple[str, ...] = ()
    historical_stages: bool = False
    accounting_close_eligible: bool = False
    full_subsidy_eligibility: bool | None = None
    scheme_pending_reason: str | None = None
    scheme_evidence_identities: tuple[str, ...] = ()
    reconciled_subsidy_evidence: ReconciledSubsidyEvidence | None = None
    scheme_case_total_ntd: int | None = None
    accounting_pending_reasons: tuple[str, ...] = ()
    ongoing_blocking_reasons: tuple[str, ...] = ()
    customer_collection_and_plan_complete: bool = False
    subsidy_pending_reason: str | None = None
    staff_accounting_availability: tuple[StaffAccountingAvailability, ...] = ()
    net_customer_amount_ntd: int | None = None
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    client_net_payable_ntd: int | None = None
    customer_collection: tuple[CustomerCollectionAmount, ...] = ()
    accounting_action_hints: CaseAccountingActionHints | None = None


@dataclass(frozen=True)
class HistoricalAccountingAmount:
    identity: str
    direction: str
    expected_ntd: int
    actual_ntd: int
    remaining_ntd: int
    root_settled_ntd: int = 0


@dataclass(frozen=True)
class HistoricalAccountingMarker:
    case_no: str
    reason: str
    actor: str
    created_at: str
    amounts: tuple[HistoricalAccountingAmount, ...] = ()
    line_settlement_recorded: bool = False

    def line_settlements(self) -> dict[str, int]:
        return {item.identity: item.root_settled_ntd for item in self.amounts if item.root_settled_ntd}


class AccountingStatePort(Protocol):
    def case_client(self, case_no: str) -> str: ...
    def arrangement(self, case_no: str) -> CaseArrangement: ...
    def subsidy_plan(self, case_no: str) -> CaseSubsidyPlan: ...
    def subsidy_plan_command(self, key: str) -> StoredSubsidyPlanCommand | None: ...
    def append_subsidy_plan(self, case_no: str, version: int, scheme: str, actor: str, key: str, *,
                            preview: SubsidyPlanPreview | None = None) -> None: ...
    def lock_arrangement_case(self, case_no: str) -> None: ...
    def arrangement_command(self, key: str) -> tuple[str, int, str, str, str] | None: ...
    def append_arrangement(self, case_no: str, version: int, action: str, reason: str, actor: str, key: str) -> None: ...
    def dismissed(self, case_no: str, *, for_update: bool = False) -> dict[tuple[str, str, int], tuple[str, str]]: ...
    def dismiss(self, case_no: str, warning: AccountingWarning, actor: str) -> None: ...
    def begin(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def payment_cases(self) -> tuple[str, ...]: ...
    def marker(self, case_no: str) -> HistoricalAccountingMarker | None: ...
    def marker_command(self, key: str) -> tuple[str, str | None, str, dict[str, str]] | None: ...
    def mark(self, case_no: str, reason: str, actor: str, versions: dict[str, str], key: str, amounts: tuple[HistoricalAccountingAmount, ...]) -> None: ...


class ClientAccountingPort(Protocol):
    def __call__(self, case_no: str, *, for_update=False) -> tuple[tuple[ClientAccountingItem, ...], tuple[ClientAccountingTransaction, ...]]: ...


class StaffAccountingPort(Protocol):
    def __call__(self, case_no: str, *, for_update=False) -> tuple[tuple[StaffAccountingItem, ...], tuple[StaffAccountingTransaction, ...]]: ...


class AccountingWorkspace:
    def __init__(self, state: AccountingStatePort, client: ClientAccountingPort, staff: StaffAccountingPort,
                 bank: Callable[[str], tuple[AccountingBankFact, ...]] | None = None,
                 subsidy=None, payment_terms=None, plan=None, cancellation=None, bank_memos=None,
                 subsidy_plan_preview: Callable[..., SubsidyPlanPreview] | None = None,
                 subsidy_plan_apply=None, subsidy_detail=None, staff_availability=None,
                 case_total: Callable[..., int | None] | None = None,
                 subsidy_evidence: Callable[..., ReconciledSubsidyEvidence] | None = None,
                 subsidy_coverage_pending_reason: Callable[[str], str | None] | None = None,
                 order_status_allows_accounting_close: Callable[..., bool] | None = None,
                 staff_settlement=None,
                 proven_correction_refund: Callable[[str], int | None] | None = None):
        self.state, self.client, self.staff = state, client, staff
        self.bank = bank
        self.subsidy = subsidy
        self.payment_terms = payment_terms
        self.plan = plan
        self.cancellation = cancellation
        self.bank_memos = bank_memos
        self.subsidy_plan_preview = subsidy_plan_preview
        self.subsidy_plan_apply = subsidy_plan_apply
        self.case_total = case_total
        self.subsidy_evidence = subsidy_evidence
        self.subsidy_coverage_pending_reason = subsidy_coverage_pending_reason
        self.subsidy_detail = subsidy_detail
        self.staff_availability = staff_availability
        self.staff_settlement = staff_settlement
        self.order_status_allows_accounting_close = order_status_allows_accounting_close
        self.proven_correction_refund = proven_correction_refund

    def _accounting_close_eligible(self, case_no: str, terms: ClientCasePaymentTerms, *, for_update=False) -> bool:
        return terms.historical_stages or (
            self.order_status_allows_accounting_close is not None
            and self.order_status_allows_accounting_close(case_no, for_update=for_update)
        )

    def subsidy_plan_history(self, case_no: str):
        self.state.case_client(case_no)
        return self.state.subsidy_plan(case_no)

    def preview_subsidy_plan(self, case_no: str, scheme: str, expected_version: int):
        self.state.case_client(case_no)
        if scheme not in {'split','advance','direct'} or expected_version < 0:
            raise ValueError('subsidy_plan_command_invalid')
        if self.state.subsidy_plan(case_no).version != expected_version:
            raise AccountingConflict('subsidy_plan_version_changed')
        if self.subsidy_plan_preview is None:
            raise ArrangementNotReady('subsidy_plan_preview_unavailable')
        return self.subsidy_plan_preview(case_no, scheme, expected_version, for_update=False)

    def save_subsidy_plan(self, case_no: str, scheme: str, expected_version: int, key: str, actor: str,
                          preview_fingerprint: str | None = None):
        if scheme not in {"split", "advance", "direct"} or expected_version < 0 or not key.strip() or not actor.strip() or key.startswith(("bank-subsidy:", "receipt-subsidy:")):
            raise ValueError("subsidy_plan_command_invalid")
        command = (case_no, expected_version, scheme, actor)
        self.state.begin()
        try:
            self.state.lock_arrangement_case(case_no)
            previous = self.state.subsidy_plan_command(key)
            if previous is not None:
                if previous.intent != command:
                    raise AccountingConflict("subsidy_plan_command_changed")
                result = SubsidyPlanApplyResult(
                    case_no, expected_version + 1, self.state.subsidy_plan(case_no),
                    manual_adjustment_reminder=previous.manual_adjustment_reminder,
                )
            else:
                active_direct = self.bank is not None and self.state.arrangement(case_no).direct_confirmed
                if active_direct and scheme == "split":
                    raise ArrangementNotReady("subsidy_direct_arrangement_active")
                current = self.state.subsidy_plan(case_no)
                if current.version != expected_version:
                    raise AccountingConflict("subsidy_plan_version_changed")
                preview = self.subsidy_plan_preview(case_no, scheme, expected_version, for_update=True) if self.subsidy_plan_preview else None
                if preview is not None:
                    if preview.blocker in {
                        "full_subsidy_advance_not_allowed", "full_subsidy_scheme_source_conflict",
                        "full_subsidy_direct_not_ready", "direct_arrangement_confirmation_required",
                        "direct_arrangement_subsidy_cash_conflict", "direct_arrangement_pending_subsidy_return",
                        "subsidy_plan_not_required", "zero_subsidy_funding_conflict",
                    }:
                        raise ArrangementNotReady(preview.blocker)
                    if ((preview.payables or preview.blocker or preview.obsolete_staff_subsidy_portions or preview_fingerprint is not None)
                            and preview_fingerprint != preview.fingerprint.value):
                        raise AccountingConflict('subsidy_plan_preview_changed')
                if active_direct and scheme != "direct":
                    raise ArrangementNotReady("subsidy_direct_arrangement_active")
                self.state.append_subsidy_plan(case_no, expected_version + 1, scheme, actor, key, preview=preview)
                if preview is not None and self.subsidy_plan_apply is not None:
                    self.subsidy_plan_apply(preview, actor, key)
                result = SubsidyPlanApplyResult(
                    case_no,
                    expected_version + 1,
                    self.state.subsidy_plan(case_no),
                    manual_adjustment_reminder=preview.manual_adjustment_reminder if preview is not None else None,
                )
            self.state.commit()
            return result
        except Exception:
            self.state.rollback()
            raise

    def arrangement_history(self, case_no: str):
        self.state.case_client(case_no)
        return self.state.arrangement(case_no)

    def confirm_arrangement(self, case_no: str, action: str, reason: str, expected_version: int, key: str, actor: str):
        reason = reason.strip()
        if action not in {"confirm_direct", "withdraw_direct"} or len(reason) > 500 or not key.strip() or expected_version < 0:
            raise ArrangementNotReady("arrangement_command_invalid")
        command = (case_no, expected_version, action, reason, actor)
        self.state.begin()
        try:
            self.state.lock_arrangement_case(case_no)
            previous = self.state.arrangement_command(key)
            if previous:
                if previous != command:
                    raise AccountingConflict("arrangement_command_changed")
                history = self.state.arrangement(case_no)
                self.state.commit()
                return ArrangementApplyResult(case_no, expected_version + 1, history)
            current = self.state.arrangement(case_no)
            if current.version != expected_version:
                raise AccountingConflict("arrangement_version_changed")
            if action == "confirm_direct":
                fresh = self.query(case_no, for_update=True)
                if has_pending_subsidy_return(fresh):
                    raise ArrangementNotReady("direct_arrangement_pending_subsidy_return")
                if fresh.full_subsidy_eligibility is True or not fresh.can_confirm_direct:
                    raise ArrangementNotReady("direct_arrangement_not_ready")
            elif not current.direct_confirmed:
                raise ArrangementNotReady("direct_arrangement_not_confirmed")
            self.state.append_arrangement(case_no, expected_version + 1, action, reason, actor, key)
            history = self.state.arrangement(case_no)
            self.state.commit()
            return ArrangementApplyResult(case_no, expected_version + 1, history)
        except Exception:
            self.state.rollback()
            raise

    def mark_historical(
        self, case_no: str, reason: str, versions: dict[str, str], key: str, actor: str, *,
        allow_existing_bank_evidence: bool = False,
    ):
        reason = reason.strip()
        if not key.strip():
            raise ValueError("historical_accounting_idempotency_key_required")
        self.state.begin()
        try:
            previous = self.state.marker_command(key)
            if previous:
                if previous != (case_no, reason, actor, versions):
                    raise AccountingConflict("historical_accounting_command_changed")
                self.state.commit()
                return self.state.marker(case_no)
            terms = self.payment_terms(case_no) if self.payment_terms is not None else ClientCasePaymentTerms()
            if not self._accounting_close_eligible(case_no, terms, for_update=True):
                raise ValueError("historical_accounting_ineligible_order_status")
            current = self.query(case_no, for_update=True, include_sources=False)
            if not allow_existing_bank_evidence and (
                current.transactions or (self.bank is not None and self.bank(case_no))
            ):
                raise AccountingConflict("historical_accounting_has_bank_transactions")
            if self.state.marker(case_no):
                if self.state.marker_command(key) == (case_no, reason, actor, versions):
                    self.state.commit()
                    return self.state.marker(case_no)
                raise AccountingConflict("historical_accounting_already_marked")
            fresh = {item.identity: item.version for item in (*current.client_items, *current.staff_items)}
            if fresh != versions:
                raise AccountingConflict("historical_accounting_source_changed")
            amounts = tuple(
                HistoricalAccountingAmount(
                    item.identity, item.direction, item.expected_ntd, item.actual_ntd,
                    item.remaining_ntd, item.remaining_ntd,
                )
                for item in (*current.client_items, *current.staff_items)
            )
            self.state.mark(case_no, reason, actor, versions, key, amounts)
            self.state.commit()
            return self.state.marker(case_no)
        except Exception:
            self.state.rollback()
            raise

    def warnings(self):
        cases, seen = [], set()
        for case_no in self.state.payment_cases():
            case = self.query(case_no)
            warnings = []
            for warning in case.warnings:
                key = (warning.item_identity, warning.kind, warning.difference_ntd)
                if key not in seen:
                    seen.add(key)
                    warnings.append(warning)
            if warnings:
                cases.append(replace(case, warnings=tuple(warnings), pending_warning_count=sum(not row.dismissed for row in warnings)))
        return tuple(cases)

    def _root_settled_lines(
        self, marker: HistoricalAccountingMarker | None,
        client_items: tuple[ClientAccountingItem, ...], staff_items: tuple[StaffAccountingItem, ...],
    ) -> tuple[tuple[ClientAccountingItem, ...], tuple[StaffAccountingItem, ...]]:
        settlements = marker.line_settlements() if marker is not None else {}
        if not settlements:
            return client_items, staff_items
        return (
            tuple(replace(item, root_settled_ntd=settlements.get(item.identity, 0)) for item in client_items),
            tuple(replace(item, root_settled_ntd=settlements.get(item.identity, 0)) for item in staff_items),
        )

    def root_close_balances_cleared(self, marker: HistoricalAccountingMarker) -> bool:
        if not marker.line_settlement_recorded:
            return True  # Keep legacy explicit exclusions without inventing past line settlements.
        client_items, _ = self.client(marker.case_no)
        staff_items, _ = self.staff(marker.case_no)
        client_items, staff_items = self._root_settled_lines(marker, client_items, staff_items)
        return not any(item.remaining_ntd for item in (*client_items, *staff_items))

    def query(self, case_no, *, for_update=False, include_sources=True, include_collection_scheme=False):
        client_name = self.state.case_client(case_no)
        client_items, client_transactions = self.client(case_no, for_update=for_update)
        staff_items, staff_transactions = self.staff(case_no, for_update=for_update)
        marker = self.state.marker(case_no) if self.bank is not None else None
        client_items, staff_items = self._root_settled_lines(marker, client_items, staff_items)
        dismissals = self.state.dismissed(case_no, for_update=for_update)
        warnings = []
        items = (*client_items, *staff_items)
        for item in items:
            if (item.settled or (item.root_settled_ntd > 0 and item.remaining_ntd == 0)) and item.actual_ntd <= item.expected_ntd:
                continue
            kind = accounting_warning(item.direction, item.expected_ntd, item.actual_ntd, item.has_payment)
            if kind is None:
                continue
            warning = AccountingWarning(item.identity, kind, item.expected_ntd, item.actual_ntd,
                                        item.expected_ntd - item.actual_ntd, item.version)
            previous = dismissals.get((item.identity, kind, warning.difference_ntd))
            if previous:
                warning = replace(warning, dismissed=True, dismissed_by=previous[0], dismissed_at=previous[1])
            warnings.append(warning)
        incoming = [item for item in items if item.direction == "receivable" and getattr(item, "summary_included", True)]
        outgoing = [item for item in items if item.direction == "payable" and getattr(item, "summary_included", True)]
        unallocated = sum(item.unallocated_surplus_ntd for item in staff_items)
        load_collection = include_sources or include_collection_scheme
        banks = self.bank(case_no) if include_sources and self.bank is not None else ()
        terms = self.payment_terms(case_no) if load_collection and self.payment_terms is not None else ClientCasePaymentTerms()
        stages = [item for item in client_items if item.payment_stage in {"deposit", "first", "second"}]
        recorded_stages = {item.payment_stage for item in stages}
        staff_due = [item for item in staff_items if item.direction == "payable" and item.summary_included]
        subsidy_detail = None
        if load_collection and self.subsidy_detail is not None:
            subsidy_detail = self.subsidy_detail(case_no, lock=True) if for_update else self.subsidy_detail(case_no)
        subsidy = (subsidy_detail.amount_ntd if subsidy_detail is not None else
                   self.subsidy(case_no) if load_collection and self.subsidy is not None else None)
        gross_total = None
        if load_collection and self.case_total is not None and (not terms.historical_stages or self.subsidy_evidence is not None):
            gross_total = self.case_total(case_no, for_update=True) if for_update else self.case_total(case_no)
        arrangement = self.state.arrangement(case_no) if load_collection and self.bank is not None else None
        plan = self.plan(case_no) if load_collection and self.plan is not None else None
        evidence = (self.subsidy_evidence(case_no, for_update=for_update)
                    if load_collection and self.subsidy_evidence is not None else ReconciledSubsidyEvidence())
        staff_settlement = self.staff_settlement(case_no) if load_collection and self.staff_settlement else None
        staff_availability = (self.staff_availability(case_no)
                              if include_sources and self.staff_availability is not None else ())
        collection = resolve_case_collection(
            client_items, terms, has_client_cash=any(row.amount_ntd for row in client_transactions),
            staff_total=sum(item.expected_ntd for item in staff_due) if staff_due else None,
            subsidy=subsidy, gross_total=gross_total, evidence=evidence,
            arrangement=arrangement, plan=plan, case_total_available=self.case_total is not None,
            subsidy_amount_manual=bool(subsidy_detail and getattr(subsidy_detail, "manually_controlled", False)),
            staff_settlement=staff_settlement,
            has_staff_subsidy_installments=any(
                portion.funding_kind == "subsidy" and portion.amount_ntd > 0
                for item in staff_items for portion in item.funding_portions
            ),
        )
        subsidy = collection.subsidy
        funding = terms.funding
        pending_reasons = list(collection.pending_reasons)
        full_subsidy, conflict, scheme = collection.full_subsidy, collection.conflict, collection.scheme
        saved_scheme = plan.selected_scheme if plan is not None else None
        cash_flows = None
        if include_sources and self.bank is not None and all(bank.cash_flow in {"C", "G", "PS", "PT", "RS", "RT"} and bank.cases == (case_no,) for bank in banks):
            cash_flows = {flow: sum(bank.amount_ntd for bank in banks if bank.cash_flow == flow) for flow in ("C", "G", "PS", "PT", "RS", "RT")}
        cash_net = None if cash_flows is None else cash_flows["C"] + cash_flows["G"] - sum(cash_flows[flow] for flow in ("PS", "PT", "RS", "RT"))
        cancellation_settlement = (
            self.cancellation(case_no) if include_sources and self.cancellation else None
        )
        settlement_review = []
        if (terms.historical_stages and cancellation_settlement is None
                and historical_obligations_mismatch(client_items, collection, gross_total)):
            settlement_review.append("historical_client_obligations_total_mismatch")
        if (include_sources and saved_scheme == "split" and not collection.historical_split_review
                and self.subsidy_coverage_pending_reason is not None):
            coverage_reason = self.subsidy_coverage_pending_reason(case_no)
            if coverage_reason is not None:
                settlement_review.append(coverage_reason)
        root_closed = marker is not None and (
            not marker.line_settlement_recorded or not any(item.remaining_ntd for item in items)
        )
        collection = apply_case_review_blockers(collection, tuple(settlement_review), root_closed=root_closed)
        pending_reasons.extend(settlement_review)
        from domains.client_finance.subsidy_advance import subsidy_advance_due_date
        estimated_subsidy_payment_date = (
            subsidy_advance_due_date(terms.service_end_date).isoformat()
            if include_sources and subsidy and subsidy > 0 and terms.service_end_date else None
        )
        projected_collection = {row.identity: row for row in collection.customer_collection}
        net_customer_amount: int | None = None
        if (include_sources and self.proven_correction_refund is not None
                and collection.customer_amount is not None and gross_total is not None
                and 0 <= gross_total < collection.customer_amount):
            difference = collection.customer_amount - gross_total
            if self.proven_correction_refund(case_no) == difference:
                net_customer_amount = gross_total
        return CaseAccounting(
            case_no, client_name,
            sum(item.expected_ntd for item in incoming) if incoming else None,
            sum(item.actual_ntd for item in incoming) if incoming else None,
            sum(item.expected_ntd for item in outgoing) if outgoing else None,
            sum(item.actual_ntd for item in outgoing) + unallocated if outgoing else None,
            sum(not warning.dismissed for warning in warnings), client_items, staff_items,
            (*client_transactions, *staff_transactions), tuple(warnings),
            banks,
            marker if include_sources else None,
            sum(projected_collection[item.identity].remaining_ntd if item.identity in projected_collection
                else item.remaining_ntd for item in incoming) if incoming else None,
            sum(item.remaining_ntd for item in outgoing) if outgoing else None,
            collection.staff_total, collection.customer_amount, collection.fully_received, collection.subsidy, scheme, cash_flows, cash_net,
            0 if full_subsidy and not conflict else (
                collection.staff_total - collection.subsidy if collection.staff_total is not None and collection.subsidy is not None else None),
            arrangement, conflict, collection.direct_ready and (full_subsidy or saved_scheme in (None, "direct")),
            collection.collection_progress, plan, collection.ongoing_completed,
            ongoing_blocking_reasons=collection.ongoing_blocking_reasons,
            customer_collection_and_plan_complete=collection.customer_collection_and_plan_complete,
            scheme_pending_reason=collection.scheme_reason, scheme_evidence_identities=collection.scheme_sources,
            reconciled_subsidy_evidence=evidence if include_sources else None,
            scheme_case_total_ntd=collection.scheme_total,
            client_net_payable_ntd=collection.client_net_payable_ntd,
            customer_collection=collection.customer_collection,
            full_subsidy_client_cash=collection.full_subsidy_client_cash,
            customer_paid_ntd=collection.customer_paid, funding=funding,
            cancellation_settlement=cancellation_settlement,
            bank_memos=self.bank_memos(case_no) if include_sources and self.bank_memos else (),
            subsidy_payments=_subsidy_payments(
                scheme, subsidy, terms.service_end_date, client_name, client_items, staff_due,
            ) if include_sources else (),
            estimated_subsidy_payment_date=estimated_subsidy_payment_date,
            zero_stages=tuple(stage.value for stage in terms.zero_stages if stage.value not in recorded_stages) if not conflict else (),
            full_subsidy=full_subsidy and not conflict,
            unallocated_service_difference_ntd=collection.service_difference,
            stale_payment_evidence_identities=terms.stale_payment_evidence_identities,
            pending_bank_row_identities=terms.pending_bank_row_identities,
            historical_stages=terms.historical_stages,
            accounting_close_eligible=include_sources and self._accounting_close_eligible(case_no, terms),
            full_subsidy_eligibility=collection.eligibility,
            net_customer_amount_ntd=net_customer_amount,
            accounting_pending_reasons=tuple(dict.fromkeys(pending_reasons)),
            subsidy_pending_reason=subsidy_detail.unavailable_reason if subsidy_detail is not None else None,
            staff_accounting_availability=staff_availability,
            accounting_action_hints=case_accounting_action_hints(
                client_items, staff_items, staff_availability,
                order_status=staff_settlement.order_status if staff_settlement else None,
                historical=terms.historical_stages, saved_scheme=saved_scheme, subsidy_ntd=subsidy,
                conflict=conflict, scheme_reason=collection.scheme_reason,
                no_subsidy_required=collection.collection_progress.no_subsidy_required,
                reasons=collection.ongoing_blocking_reasons,
            ) if include_sources else None,
        )

    def dismiss(self, case_no, target: AccountingWarning, actor):
        self.state.begin()
        try:
            fresh = self.query(case_no, for_update=True)
            current = next((row for row in fresh.warnings if row.item_identity == target.item_identity and row.kind == target.kind), None)
            if current is None or (
                current.source_version, current.expected_ntd, current.actual_ntd, current.difference_ntd
            ) != (target.source_version, target.expected_ntd, target.actual_ntd, target.difference_ntd):
                raise AccountingConflict("accounting_warning_changed")
            if not current.dismissed:
                self.state.dismiss(case_no, current, actor)
            self.state.commit()
            return self.query(case_no)
        except Exception:
            self.state.rollback()
            raise
