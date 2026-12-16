"""Canonical collection and confirmed subsidy decisions shared by list and drawer."""
from __future__ import annotations

from dataclasses import dataclass, replace

from domains.client_finance.obligation_balance_projection import (
    CustomerCollectionAmount, CustomerCollectionStage, project_customer_subsidy_collection,
)
from domains.client_finance.subsidy_coverage import FullSubsidyClientCash, is_full_subsidy_case
from domains.finance_import.statement_archive import (
    CaseArrangement, CaseSubsidyPlan, CollectionProgress, CollectionStageSource,
    ReconciledSubsidyEvidence, case_accounting_scheme, current_collection_progress,
    direct_arrangement_ready, proves_historical_full_customer_advance,
)
from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
from subsystems.finance_import.staff_case_settlement import (
    StaffSettlementFacts,
    staff_settlement_blockers,
)


@dataclass(frozen=True)
class CaseCollectionAccounting:
    customer_amount: int | None
    customer_paid: int | None
    fully_received: bool | None
    staff_total: int | None
    subsidy: int | None
    eligibility: bool | None
    full_subsidy: bool
    service_difference: int | None
    scheme_total: int | None
    scheme: str
    scheme_reason: str | None
    scheme_sources: tuple[str, ...]
    conflict: bool
    direct_ready: bool
    pending_reasons: tuple[str, ...]
    collection_progress: CollectionProgress
    ongoing_completed: bool
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    client_net_payable_ntd: int | None = None
    customer_collection: tuple[CustomerCollectionAmount, ...] = ()
    ongoing_blocking_reasons: tuple[str, ...] = ()
    customer_collection_and_plan_complete: bool = False
    historical_split_review: bool = False
    historical_split_client_verified: bool = False


def resolve_case_collection(
    client_items: tuple[ClientAccountingItem, ...], terms: ClientCasePaymentTerms,
    *, has_client_cash: bool, staff_total: int | None, subsidy: int | None,
    gross_total: int | None, evidence: ReconciledSubsidyEvidence,
    arrangement: CaseArrangement | None, plan: CaseSubsidyPlan | None,
    case_total_available: bool = True, subsidy_amount_manual: bool = False,
    has_staff_subsidy_installments: bool = False, staff_settlement: StaffSettlementFacts | None = None,
) -> CaseCollectionAccounting:
    receivables = [item for item in client_items if item.direction == "receivable"]
    stages = [item for item in receivables if item.payment_stage in {"deposit", "first", "second"}]
    customer_items = receivables if terms.historical_stages else stages
    recorded_stages = {item.payment_stage for item in stages}
    collection_sources = (
        *(CollectionStageSource(item.payment_stage, item.expected_ntd, item.actual_ntd, item.due_date,
                                item.subsidy_covered_ntd, item.remaining_ntd)
          for item in stages if item.payment_stage is not None),
        *(CollectionStageSource(stage.value, 0, 0, None) for stage in terms.zero_stages if stage not in recorded_stages),
    )
    complete_terms = bool(customer_items) if terms.historical_stages else (
        len(collection_sources) == 3 and {item.stage for item in collection_sources} == {"deposit", "first", "second"})
    # Placeholders affect source completeness only, never the financial totals.
    customer_amount = sum(item.expected_ntd for item in customer_items) if complete_terms else None
    customer_paid = sum(item.actual_ntd for item in customer_items) if complete_terms else None
    fully_received = all(item.remaining_ntd == 0 for item in customer_items) if complete_terms else None
    funding = terms.funding
    eligibility = terms.full_subsidy_eligibility
    contract_total = gross_total if gross_total is not None else funding.total_ntd if funding else None
    # Neither a manual subsidy adjustment nor an unallocated holiday premium
    # is evidence of a new customer charge.
    holiday_funding_difference = bool(
        funding is not None and funding.floor_fee_ntd in (None, 0) and not terms.historical_stages
        and gross_total is not None and subsidy is not None and gross_total > subsidy
        and subsidy == funding.total_ntd and not funding.has_subsidy_return
        and not any(item.expected_ntd or item.actual_ntd or item.noncash_ntd for item in stages)
    )
    self_pay = (contract_total - subsidy if not subsidy_amount_manual and not holiday_funding_difference
                and contract_total is not None and subsidy is not None and subsidy > 0 else None)
    if funding is not None and eligibility is None:
        eligibility = is_full_subsidy_case(
            funding.identity_status, funding.service_hours, funding.subsidy_limit,
            floor_fee=funding.floor_fee_ntd, customer_self_pay_ntd=self_pay,
        )
    if eligibility is True and (
        (funding is not None and funding.floor_fee_ntd not in (None, 0))
        or (self_pay is not None and self_pay > 0)
        or (
            terms.historical_stages and plan is not None and plan.selected_scheme == "advance"
            and proves_historical_full_customer_advance(contract_total, subsidy, customer_amount, evidence)
        )
    ):
        eligibility = False
    full_subsidy = eligibility is True and funding is not None
    pending_reasons = [
        reason for reason in terms.pending_reasons
        if eligibility is not False or reason != "historical_client_cash_requires_review"
    ]
    funding_conflict = False
    cash = None
    service_difference = None
    if full_subsidy and gross_total is not None and subsidy is not None:
        service_difference = max(0, gross_total - (customer_amount or 0) - subsidy)
    if full_subsidy and funding is not None:
        general_refunds = tuple(item for item in client_items
                                if item.direction == 'payable' and item.obligation_type == 'refund')
        cash = terms.full_subsidy_client_cash or FullSubsidyClientCash(
            unpaid_receivable_ntd=sum(item.remaining_ntd for item in receivables),
            net_received_ntd=evidence.customer_received or sum(item.actual_ntd for item in receivables),
            open_general_refund_ntd=sum(item.remaining_ntd for item in general_refunds),
            net_general_refunded_ntd=sum(item.actual_ntd for item in general_refunds),
            has_subsidy_return_conflict=funding.has_subsidy_return or bool(evidence.customer_refunds)
                or any(item.obligation_type == 'subsidy_return' for item in client_items),
            unsupported_history=has_client_cash and not evidence.receipts and not general_refunds,
        )
        unproven_original_amount = any(
            item.noncash_ntd or item.subsidy_covered_ntd or item.payment_evidence
            or (item.expected_ntd and (not cash.reconciled or item.expected_ntd != item.actual_ntd))
            for item in receivables
        )
        cash_conflict = not cash.reconciled or funding.has_subsidy_return or bool(evidence.customer_refunds)
        funding_conflict = (
            any(reason.endswith('requires_review') or reason == 'historical_client_payment_evidence_stale'
                for reason in pending_reasons)
            or evidence.ambiguous or cash_conflict or unproven_original_amount
            or (staff_total is not None and staff_total != funding.total_ntd and not holiday_funding_difference)
            or (subsidy is not None and subsidy != funding.total_ntd)
        )
        if unproven_original_amount:
            pending_reasons.append('historical_original_client_amount_requires_review' if terms.historical_stages else 'original_client_amount_requires_review')
        if evidence.ambiguous:
            pending_reasons.append('subsidy_evidence_ambiguous')
        if evidence.customer_refunds:
            pending_reasons.append('subsidy_payout_conflict')
        if cash_conflict:
            pending_reasons.append('historical_client_cash_requires_review' if terms.historical_stages else 'client_cash_requires_review')
        if subsidy is not None and subsidy != funding.total_ntd:
            pending_reasons.append('subsidy_amount_conflict')
        if staff_total is not None and staff_total != funding.total_ntd and not holiday_funding_difference:
            pending_reasons.append('staff_total_amount_conflict')
        if not funding_conflict and not pending_reasons:
            if not terms.historical_stages and not holiday_funding_difference:
                staff_total = funding.total_ntd
            customer_amount, subsidy, fully_received = 0, funding.total_ntd, True
            customer_paid = cash.net_received_ntd
    full_subsidy = full_subsidy and not pending_reasons
    direct = bool(arrangement and arrangement.direct_confirmed)
    scheme_total = gross_total
    if funding and (not case_total_available or (full_subsidy and scheme_total is None)):
        scheme_total = funding.total_ntd
    decision = case_accounting_scheme(scheme_total, subsidy, evidence)
    full_direct_ready = (
        full_subsidy and scheme_total is not None and subsidy is not None
        and 0 < subsidy <= scheme_total
        and not evidence.ambiguous and cash is not None and cash.reconciled
        and not evidence.government_received and not evidence.staff_payouts and not evidence.customer_refunds
    )
    direct_ready = full_direct_ready if eligibility is True else (
        not funding_conflict and direct_arrangement_ready(scheme_total, subsidy, evidence)
    )
    saved_scheme = plan.selected_scheme if plan is not None else None
    saved_source = plan.confirmation_source if plan is not None else None
    event = plan.events[-1] if plan and plan.events else None
    conflict = (
        funding_conflict
        or (direct and (not direct_ready or saved_scheme not in (None, "direct")))
        or (full_subsidy and saved_scheme == "direct" and not full_direct_ready)
        or (saved_scheme == "direct" and bool(
            evidence.ambiguous or evidence.government_received or evidence.staff_payouts or evidence.customer_refunds
        ))
    )
    zero_subsidy_conflict = subsidy == 0 and (
        has_staff_subsidy_installments
        or evidence.ambiguous or evidence.government_received or evidence.staff_payouts or evidence.customer_refunds
        or (funding is not None and funding.has_subsidy_return)
        or any(item.obligation_type == "subsidy_return" or item.subsidy_covered_ntd > 0 for item in client_items)
    )
    # A legacy bank/receipt plan with missing proof is a conflict, not clean zero subsidy.
    stale_evidence_plan = event is not None and saved_source != "manual" and (
        decision.scheme != saved_scheme or event.evidence_identity not in decision.evidence_identities
    )
    no_subsidy_required = subsidy == 0 and eligibility is not True and not (
        conflict or zero_subsidy_conflict or stale_evidence_plan
    )
    scheme, scheme_reason, scheme_sources = "unknown", None, ()
    if zero_subsidy_conflict:
        conflict = True
        scheme_reason = "zero_subsidy_funding_conflict"
    elif conflict:
        scheme_reason = "subsidy_confirmation_evidence_changed"
    elif direct:
        scheme, scheme_reason = "direct", None
    elif eligibility is True:
        if full_subsidy and saved_scheme in {"split", "direct"}:
            scheme, scheme_reason = saved_scheme, None
        else:
            scheme_reason = "full_subsidy_scheme_required" if full_subsidy else (
                pending_reasons[0] if pending_reasons else "historical_total_amount_missing"
            )
    elif no_subsidy_required:
        pass  # An old manual selection is not a subsidy money fact.
    elif terms.historical_stages and saved_scheme == "split":
        # Historical confirmation is a saved decision, not a new inference
        # from the original subsidy payout rail. Actual conflicts still apply.
        scheme, scheme_reason = "split", None
    elif saved_source == "manual" and saved_scheme is not None:
        scheme, scheme_reason = saved_scheme, None
    elif event is not None:
        if decision.scheme == saved_scheme and event.evidence_identity in decision.evidence_identities:
            scheme, scheme_reason, scheme_sources = decision.scheme, None, decision.evidence_identities
        else:
            scheme_reason = "subsidy_confirmation_evidence_changed"
            conflict = True
    net_payable = (
        scheme_total - subsidy
        if scheme_total is not None and subsidy is not None and 0 <= subsidy <= scheme_total
        else None
    )
    # Only the effective saved scheme may change collection. In particular, a
    # guessed split from customer cash alone never excuses an unpaid stage.
    projection: tuple[CustomerCollectionAmount, ...] = ()
    # A verified gross stage schedule can consist of a single obligation.
    # For incomplete schedules without that gross proof, do not assume that a
    # missing customer stage has no balance.
    stages_prove_total = scheme_total is not None and sum(item.expected_ntd for item in stages) == scheme_total
    if (scheme in {"split", "direct"} and (saved_scheme == scheme or direct)
            and (complete_terms or stages_prove_total)
            and scheme_total is not None and subsidy is not None and not evidence.ambiguous):
        projection = project_customer_subsidy_collection(
            tuple(CustomerCollectionStage(
                item.identity, item.payment_stage, item.expected_ntd, item.remaining_ntd, item.subsidy_covered_ntd,
            ) for item in stages if item.direction == "receivable" and item.payment_stage is not None),
            case_total_ntd=scheme_total, subsidy_ntd=subsidy,
            cap_at_current_net_payable=(scheme == "direct" and case_total_available and gross_total is not None),
        )
    projected_sources = collection_sources
    if projection:
        by_identity = {row.identity: row for row in projection}
        by_stage = {item.payment_stage: by_identity[item.identity] for item in stages if item.identity in by_identity}
        projected_sources = tuple(
            replace(source, expected_ntd=amount.expected_ntd, collection_remaining_ntd=amount.remaining_ntd)
            if (amount := by_stage.get(source.stage)) is not None else source for source in collection_sources
        )
        fully_received = all(
            by_identity[item.identity].remaining_ntd == 0 if item.identity in by_identity else item.remaining_ntd == 0
            for item in customer_items
        )
    # The net bill can appear paid before the original gross obligations have
    # received formal coverage. Only the owner's receipts or a proven net bill
    # together with the exact staff subsidy payout count as settlement.
    historical_split = terms.historical_stages and saved_scheme == "split" and scheme == "split"
    historical_evidence_blockers = (
        *(("subsidy_evidence_ambiguous",) if evidence.ambiguous else ()),
        *(("subsidy_payout_conflict",) if evidence.customer_refunds else ()),
    ) if historical_split else ()
    staff_blockers = (
        staff_settlement_blockers(staff_settlement) if staff_settlement is not None
        else ("staff_payroll_unverified",) if historical_split else ()
    )
    historical_split_cash_blocked = (
        terms.historical_stages and saved_scheme == "split" and not historical_split
        and eligibility is True and cash is not None and cash.unpaid_receivable_ntd > 0
    )
    historical_self_pay_clear = historical_split and _historical_split_self_pay_is_clear(
        customer_items, client_items, scheme_total, subsidy, fully_received, cash if full_subsidy else None,
    )
    historical_client_verified = (
        historical_self_pay_clear and not historical_evidence_blockers
        and not any(item.remaining_ntd != 0 for item in client_items if item.direction == "payable")
    )
    ongoing_customer_clear = (
        historical_client_verified and not staff_blockers if historical_split else
        _split_is_settled(customer_items, evidence, scheme_total, subsidy, cash if full_subsidy else None)
        if scheme == "split" else fully_received is True
    )
    progress = (
        CollectionProgress("scheme", True) if full_subsidy and not funding_conflict
        else current_collection_progress(
            projected_sources, historical=terms.historical_stages or (bool(projection) and stages_prove_total),
        )
    )
    if no_subsidy_required:
        progress = replace(progress, no_subsidy_required=True)
        if progress.stage == "scheme" and progress.sources_complete and fully_received is True:
            progress = replace(progress, stage="settled", remaining_ntd=0)
    if (projection or (full_subsidy and scheme in {"split", "direct"})) and progress.stage == "scheme" and progress.sources_complete:
        progress = replace(progress, remaining_ntd=0, customer_subsidy_cleared=True)
    if not progress.sources_complete and not pending_reasons:
        if terms.historical_stages and not customer_items:
            pending_reasons.append("historical_client_period_evidence_missing")
        elif terms.historical_stages or stages or terms.zero_stages:
            pending_reasons.append("client_payment_stages_incomplete")
    scheme_resolved = (
        (no_subsidy_required and progress.stage == "settled")
        or (direct and scheme == "direct") or (saved_scheme is not None and scheme == saved_scheme)
    )
    blockers = resolve_ongoing_blockers(
        client_items, scheme=scheme, subsidy=subsidy, scheme_resolved=scheme_resolved,
        customer_clear=ongoing_customer_clear, scheme_reason=scheme_reason,
        historical_split_self_pay_clear=historical_self_pay_clear if historical_split or historical_split_cash_blocked else None,
    ) + historical_evidence_blockers + staff_blockers
    return CaseCollectionAccounting(
        customer_amount, customer_paid, fully_received, staff_total, subsidy,
        eligibility, full_subsidy, service_difference,
        scheme_total, scheme, scheme_reason, scheme_sources, conflict, direct_ready,
        tuple(pending_reasons), progress, not blockers,
        cash, net_payable, projection, blockers,
        customer_collection_and_plan_complete=ongoing_customer_clear and scheme_resolved,
        historical_split_review=historical_split,
        historical_split_client_verified=historical_client_verified,
    )


def resolve_ongoing_blockers(
    items: tuple[ClientAccountingItem, ...], *, scheme: str, subsidy: int | None,
    scheme_resolved: bool, customer_clear: bool, scheme_reason: str | None,
    historical_split_self_pay_clear: bool | None = None,
) -> tuple[str, ...]:
    """Explain why collection or an independent client refund is still open."""
    reasons = []
    if historical_split_self_pay_clear is False:
        reasons.append("client_collection_pending")
    elif historical_split_self_pay_clear is None and not customer_clear:
        reasons.append("subsidy_coverage_pending" if scheme == "split" else "client_collection_pending")
    if not scheme_resolved:
        reasons.append(scheme_reason or "subsidy_scheme_pending")
    refunds = tuple(item for item in items if item.direction == "payable")
    if any(item.remaining_ntd > 0 for item in refunds):
        reasons.append("client_refund_pending")
    if scheme == "advance" and subsidy and not any(item.obligation_type == "subsidy_return" for item in refunds):
        reasons.append("subsidy_refund_not_established")
    return tuple(reasons)


def apply_case_review_blockers(
    collection: CaseCollectionAccounting, reasons: tuple[str, ...], *, root_closed: bool = False,
) -> CaseCollectionAccounting:
    """Both read surfaces display the same explicit Root closure or open blockers."""
    blockers = () if root_closed else tuple(dict.fromkeys((*collection.ongoing_blocking_reasons, *reasons)))
    return replace(collection, ongoing_completed=not blockers, ongoing_blocking_reasons=blockers)


def _historical_split_self_pay_is_clear(
    receivables: list[ClientAccountingItem], items: tuple[ClientAccountingItem, ...],
    total: int | None, subsidy: int | None, fully_received: bool | None,
    full_subsidy_cash: FullSubsidyClientCash | None,
) -> bool:
    """Read-side settlement only. This is not proof for posting a coverage receipt."""
    if total is None or subsidy is None or not 0 < subsidy <= total:
        return False
    if full_subsidy_cash is not None:
        return (full_subsidy_cash.reconciled and full_subsidy_cash.unpaid_receivable_ntd == 0
                and full_subsidy_cash.open_general_refund_ntd == 0
                and all(item.remaining_ntd == 0 for item in receivables))
    if fully_received is not True:
        return False
    paid_or_recognized = sum(item.actual_ntd + item.recognized_ntd for item in receivables)
    ordinary_refunds = sum(item.actual_ntd + item.recognized_ntd for item in items
                           if item.direction == "payable" and item.obligation_type == "refund")
    return paid_or_recognized - ordinary_refunds >= total - subsidy


def _split_is_settled(
    receivables: list[ClientAccountingItem], evidence: ReconciledSubsidyEvidence,
    total: int | None, subsidy: int | None, full_subsidy_cash: FullSubsidyClientCash | None,
) -> bool:
    if (total is None or subsidy is None or not 0 < subsidy <= total
            or evidence.ambiguous or evidence.customer_refunds):
        return False
    net = total - subsidy
    if full_subsidy_cash is not None:
        return (
            full_subsidy_cash.reconciled
            and full_subsidy_cash.open_general_refund_ntd == 0
            and evidence.staff_subsidy_paid_ntd == subsidy
        )
    if not receivables or any(item.remaining_ntd for item in receivables):
        return False
    billed = sum(item.expected_ntd for item in receivables)
    covered = sum(item.subsidy_covered_ntd for item in receivables)
    if billed == total and 0 < covered <= subsidy:
        # The coverage receipt already proves the exact allocation. With an
        # ordinary refund, its credited part plus original cash still equals T.
        return evidence.customer_received + covered == total
    return (
        billed == net and net > 0 and covered == 0
        and evidence.customer_received == net
        and all(item.actual_ntd >= item.expected_ntd for item in receivables)
        and evidence.staff_subsidy_paid_ntd == subsidy
    )

def historical_obligations_mismatch(
    client_items: tuple[ClientAccountingItem, ...], collection: CaseCollectionAccounting,
    gross_total: int | None,
) -> bool:
    if collection.full_subsidy or gross_total is None or collection.customer_amount is None:
        return False
    net_client_billed = collection.customer_amount - sum(
        item.expected_ntd for item in client_items
        if item.direction == "payable" and item.obligation_type == "refund"
    )
    scheme, subsidy = collection.scheme, collection.subsidy
    if (collection.historical_split_client_verified
            and subsidy is not None and collection.customer_amount in (gross_total, gross_total - subsidy)):
        # A closed refund can put the net nominal balance between the historical
        # gross and self-pay bases. The projection already verified the net cash.
        return False
    if net_client_billed > gross_total:
        return True
    if subsidy == 0 or (subsidy is not None and subsidy > 0 and scheme == "advance"):
        return net_client_billed != gross_total
    if subsidy is not None and subsidy > 0 and scheme in {"split", "direct"}:
        return net_client_billed not in (gross_total, max(0, gross_total - subsidy))
    return False
