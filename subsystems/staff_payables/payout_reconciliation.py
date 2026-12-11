"""Typed Preview and atomic Apply for Staff Payout Reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Callable, Literal, Protocol, TypeAlias

from domains.client_finance.obligation_planning import ClientSubsidyReturnPlan

from domains.staff_payables.reconciliation import (
    OutgoingBankFact,
    StaffPayableFacts,
    StaffPayableStatus,
    StaffPayoutCandidate,
    StaffPayoutDifferenceMode,
    StaffPayoutEventType,
    StaffPayoutReopenCandidate,
    StaffPayoutReopenFact,
    StaffPrimaryBankAccount,
    build_staff_payout_candidate,
    build_staff_payout_difference_candidate,
    build_staff_payout_reopen_candidate,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import require_canonical_text, require_nonnegative_integer
from domains.payroll.installments import PayrollInstallment

_IDENTITY_MAXIMUM_LENGTH = 191
_REASON_MAXIMUM_LENGTH = 500
StaffPayoutFormalCandidate: TypeAlias = StaffPayoutCandidate | StaffPayoutReopenCandidate


@dataclass(frozen=True, slots=True)
class StaffPayoutSelection:
    event_type: StaffPayoutEventType
    bank_fact_identities: tuple[str, ...]
    obligation_identities: tuple[str, ...]
    reopen_fact_identity: str | None = None
    difference_mode: StaffPayoutDifferenceMode | None = None
    confirm_subsidy_split: bool = False
    confirm_subsidy_scheme: Literal['advance', 'direct'] | None = None
    confirm_taishin_combined: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, StaffPayoutEventType):
            raise TypeError("staff payout event type is invalid")
        _validate_identity_tuple(self.obligation_identities, "staff obligations", required=True)
        _validate_selection_intent(self)
        if not isinstance(self.confirm_subsidy_split, bool) or (self.confirm_subsidy_split and (
                self.event_type is not StaffPayoutEventType.PAYOUT or self.difference_mode is not None)):
            raise ValueError('staff_subsidy_split_selection_invalid')
        if self.confirm_subsidy_scheme is not None and (
            self.confirm_subsidy_scheme not in ('advance', 'direct') or self.confirm_subsidy_split
            or self.event_type is not StaffPayoutEventType.PAYOUT or self.difference_mode is not None
            or len(self.bank_fact_identities) != 1 or len(self.obligation_identities) != 1
        ):
            raise ValueError('staff_payout_subsidy_scheme_selection_invalid')
        if not isinstance(self.confirm_taishin_combined, bool) or (self.confirm_taishin_combined and (
            self.event_type is not StaffPayoutEventType.PAYOUT or self.difference_mode is not None
            or len(self.bank_fact_identities) != 1 or len(self.obligation_identities) < 2
            or self.confirm_subsidy_split or self.confirm_subsidy_scheme is not None
        )):
            raise ValueError('staff_subsidy_split_selection_invalid')


@dataclass(frozen=True, slots=True)
class StaffSubsidySplit:
    case_no: str
    obligation_identity: str
    plan_version: int
    plan_already_split: bool
    total_ntd: int
    subsidy_ntd: int
    client_remaining_ntd: int
    subsidy_remaining_ntd: int
    establish_installments: bool
    installments: tuple[PayrollInstallment, ...]
    confirm_plan: bool = False


@dataclass(frozen=True, slots=True)
class StaffSubsidyConfirmation:
    case_no: str
    scheme: Literal['advance', 'direct']
    plan_version: int
    plan_fingerprint: PreviewFingerprint
    subsidy_ntd: int | None
    confirmation_only: bool
    already_confirmed: bool
    refund_plan: ClientSubsidyReturnPlan | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class StaffPayoutReconciliationFacts:
    staff_payables_version: int
    bank_facts_version: int
    bank_facts: tuple[OutgoingBankFact, ...]
    bank_accounts: tuple[StaffPrimaryBankAccount, ...]
    obligations: tuple[StaffPayableFacts, ...]
    reopen_fact: StaffPayoutReopenFact | None = None
    blocking_anomalies: tuple[str, ...] = ()
    subsidy_splits: tuple[StaffSubsidySplit, ...] = ()
    subsidy_confirmation: StaffSubsidyConfirmation | None = None

    def __post_init__(self) -> None:
        require_nonnegative_integer(self.staff_payables_version, "staff payables version")
        require_nonnegative_integer(self.bank_facts_version, "bank facts version")
        _require_tuple(self.bank_facts, "bank facts")
        _require_tuple(self.bank_accounts, "bank accounts")
        _require_tuple(self.obligations, "staff obligations")
        _validate_identity_tuple(self.blocking_anomalies, "blocking anomalies", required=False)


@dataclass(frozen=True, slots=True)
class StaffPayoutReconciliationPreview:
    candidate: StaffPayoutFormalCandidate
    staff_payables_version: int
    bank_facts_version: int
    fingerprint: PreviewFingerprint
    subsidy_splits: tuple[StaffSubsidySplit, ...] = ()
    subsidy_confirmation: StaffSubsidyConfirmation | None = None

    @property
    def subsidy_split(self) -> StaffSubsidySplit | None:
        return self.subsidy_splits[0] if len(self.subsidy_splits) == 1 else None


@dataclass(frozen=True, slots=True)
class StaffPayoutApplyRequest:
    selection: StaffPayoutSelection
    expected_staff_payables_version: ExpectedVersion
    expected_bank_facts_version: ExpectedVersion
    preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey
    actor: ActorContext
    reason: str
    correlation_id: CorrelationId

    def __post_init__(self) -> None:
        require_canonical_text(self.reason, "reason", _REASON_MAXIMUM_LENGTH, allow_empty=True)


@dataclass(frozen=True, slots=True)
class StaffPayoutReceipt:
    event_type: StaffPayoutEventType
    staff_id: int
    staff_payables_version: int
    bank_facts_version: int
    resulting_status: StaffPayableStatus
    event_count: int
    obligation_link_count: int
    preview_fingerprint: PreviewFingerprint
    difference_mode: StaffPayoutDifferenceMode | None = None
    recovery_identity: str | None = None
    recovery_amount_ntd: int = 0


@dataclass(frozen=True, slots=True)
class StoredStaffPayoutReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: StaffPayoutReceipt


class StaffPayoutReconciliationRepository(Protocol):
    def load(self, selection: StaffPayoutSelection, *, for_update: bool) -> StaffPayoutReconciliationFacts: ...
    def find_receipt(self, key: IdempotencyKey) -> StoredStaffPayoutReceipt | None: ...
    def append_events(self, candidate: StaffPayoutFormalCandidate) -> None: ...
    def append_obligation_links(self, candidate: StaffPayoutFormalCandidate) -> None: ...
    def append_overpayment_recovery(self, candidate: StaffPayoutFormalCandidate) -> None: ...
    def update_payable_projection(self, selection: StaffPayoutSelection, resulting_version: int, resulting_status: StaffPayableStatus) -> None: ...
    def append_outbox(self, candidate: StaffPayoutFormalCandidate) -> None: ...
    def save_receipt(self, key: IdempotencyKey, stored_receipt: StoredStaffPayoutReceipt) -> None: ...
    def save_subsidy_split(self, split: StaffSubsidySplit) -> None: ...
    def save_subsidy_confirmation(self, confirmation: StaffSubsidyConfirmation) -> None: ...


class StaffPayoutRepositoryUnavailable(RuntimeError):
    """Signals a transient storage failure that permits exact command retry."""


class StaffPayoutReconciliationError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.code)
        self.error = error


class StaffSubsidySplitAmountConflict(ValueError):
    """Keep the public code while carrying a specific verified blocker."""

    def __init__(self, reason: str) -> None:
        super().__init__("staff_subsidy_split_amount_conflict")
        self.reason = reason


class StaffPayoutReconciliationWorkflow:
    def __init__(self, repository: StaffPayoutReconciliationRepository, unit_of_work_factory: Callable[[], UnitOfWork]) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory

    def preview(
        self, selection: StaffPayoutSelection, correlation_id: CorrelationId, *, for_update: bool = False,
    ) -> StaffPayoutReconciliationPreview:
        try:
            facts = self._repository.load(selection, for_update=for_update)
        except ValueError as error:
            raise _domain_error(correlation_id, str(error), reason=(
                error.reason if isinstance(error, StaffSubsidySplitAmountConflict) else None
            )) from error
        return _build_typed_preview(selection, facts, correlation_id)

    def apply(self, request: StaffPayoutApplyRequest) -> StaffPayoutReceipt:
        try:
            return self._apply_in_unit_of_work(request)
        except StaffPayoutReconciliationError:
            raise
        except StaffPayoutRepositoryUnavailable as error:
            raise _transaction_error(request, error, retryable=True) from error
        except Exception as error:
            raise _transaction_error(request, error, retryable=False) from error

    def _apply_in_unit_of_work(self, request: StaffPayoutApplyRequest) -> StaffPayoutReceipt:
        command_fingerprint = _command_fingerprint(request)
        with self._unit_of_work_factory() as unit_of_work:
            replay = self._find_replay(request, command_fingerprint)
            if replay is not None:
                return replay
            preview = self._fresh_preview(request)
            receipt = _build_receipt(request, preview)
            self._persist(request, preview, command_fingerprint, receipt)
            unit_of_work.commit()
            return receipt

    def _find_replay(self, request: StaffPayoutApplyRequest, command_fingerprint: PreviewFingerprint) -> StaffPayoutReceipt | None:
        stored = self._repository.find_receipt(request.idempotency_key)
        if stored is None:
            return None
        if stored.command_fingerprint == command_fingerprint:
            return stored.receipt
        raise _workflow_error(request.correlation_id, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_conflict", "Idempotency key was used by another Staff Payables command.")

    def _fresh_preview(self, request: StaffPayoutApplyRequest) -> StaffPayoutReconciliationPreview:
        try:
            facts = self._repository.load(request.selection, for_update=True)
        except ValueError as error:
            if request.selection.confirm_subsidy_split or request.selection.confirm_subsidy_scheme:
                raise _stale_error(request, 'Subsidy plan facts changed after Preview.') from error
            raise _domain_error(request.correlation_id, str(error)) from error
        _validate_expected_versions(request, facts)
        try:
            preview = _build_typed_preview(request.selection, facts, request.correlation_id)
        except StaffPayoutReconciliationError as error:
            if request.selection.confirm_subsidy_split or request.selection.confirm_subsidy_scheme:
                raise _stale_error(request, 'Subsidy plan facts no longer match Preview.') from error
            raise
        if preview.fingerprint != request.preview_fingerprint:
            raise _stale_error(request, "Staff payout facts changed after Preview.")
        return preview

    def _persist(self, request, preview, command_fingerprint, receipt) -> None:
        candidate = preview.candidate
        for split in preview.subsidy_splits:
            self._repository.save_subsidy_split(split)
        self._repository.append_events(candidate)
        self._repository.append_obligation_links(candidate)
        if isinstance(candidate, StaffPayoutCandidate) and candidate.recovery is not None:
            self._repository.append_overpayment_recovery(candidate)
        self._repository.update_payable_projection(request.selection, receipt.staff_payables_version, receipt.resulting_status)
        if preview.subsidy_confirmation is not None:
            self._repository.save_subsidy_confirmation(preview.subsidy_confirmation)
        self._repository.append_outbox(candidate)
        self._repository.save_receipt(request.idempotency_key, StoredStaffPayoutReceipt(command_fingerprint, receipt))


def _build_typed_preview(selection, facts, correlation_id):
    try:
        return _build_preview(selection, facts)
    except ValueError as error:
        raise _domain_error(correlation_id, str(error)) from error


def _build_preview(selection, facts):
    _validate_loaded_facts(selection, facts)
    candidate = _build_candidate(selection, facts)
    if selection.confirm_subsidy_scheme is not None:
        if facts.subsidy_confirmation is None or facts.subsidy_confirmation.scheme != selection.confirm_subsidy_scheme:
            raise ValueError('staff_payout_subsidy_scheme_selection_invalid')
        if candidate.resulting_status is not StaffPayableStatus.COMPLETED:
            raise ValueError('staff_payout_subsidy_scheme_full_settlement_required')
    fingerprint = fingerprint_payload({
        "selection": _selection_payload(selection),
        "staff_payables_version": facts.staff_payables_version,
        "bank_facts_version": facts.bank_facts_version,
        "root_facts": _root_facts_payload(facts),
        "candidate_fingerprint": candidate.fingerprint.value,
    })
    return StaffPayoutReconciliationPreview(
        candidate, facts.staff_payables_version, facts.bank_facts_version, fingerprint,
        facts.subsidy_splits, facts.subsidy_confirmation,
    )


def _build_candidate(selection, facts):
    if selection.event_type is StaffPayoutEventType.PAYOUT:
        if selection.difference_mode is not None:
            return build_staff_payout_difference_candidate(
                facts.bank_facts, facts.obligations, selection.difference_mode,
                bank_accounts=facts.bank_accounts,
                blocking_anomalies=facts.blocking_anomalies,
                require_primary_account_owner=True,
            )
        return build_staff_payout_candidate(facts.bank_facts, facts.obligations, bank_accounts=facts.bank_accounts, blocking_anomalies=facts.blocking_anomalies, require_primary_account_owner=True)
    if facts.reopen_fact is None:
        raise ValueError("staff_payout_reversal_invalid")
    return build_staff_payout_reopen_candidate(facts.reopen_fact, facts.obligations)


def _validate_loaded_facts(selection, facts) -> None:
    bank_identities = tuple(sorted(item.identity for item in facts.bank_facts))
    obligation_identities = tuple(sorted(item.obligation_identity for item in facts.obligations))
    if bank_identities != selection.bank_fact_identities:
        raise ValueError("outgoing_bank_fact_not_eligible")
    if obligation_identities != selection.obligation_identities:
        raise ValueError("staff_payable_not_found")
    _validate_loaded_reopen_fact(selection, facts.reopen_fact)


def _validate_loaded_reopen_fact(selection, reopen_fact) -> None:
    if selection.event_type is StaffPayoutEventType.PAYOUT:
        if reopen_fact is not None:
            raise ValueError("invalid_staff_payout_intent")
        return
    if reopen_fact is None or reopen_fact.identity != selection.reopen_fact_identity or reopen_fact.event_type is not selection.event_type:
        raise ValueError("staff_payout_reversal_invalid")


def _validate_expected_versions(request, facts) -> None:
    expected = (request.expected_staff_payables_version.value, request.expected_bank_facts_version.value)
    current = (facts.staff_payables_version, facts.bank_facts_version)
    if expected != current:
        raise _stale_error(request, "Staff payout aggregate version changed.")


def _build_receipt(request, preview) -> StaffPayoutReceipt:
    candidate = preview.candidate
    recovery = candidate.recovery if isinstance(candidate, StaffPayoutCandidate) else None
    return StaffPayoutReceipt(
        request.selection.event_type, candidate.staff_id,
        preview.staff_payables_version + 1, preview.bank_facts_version,
        candidate.resulting_status, len(_candidate_events(candidate)),
        len(candidate.obligation_links), preview.fingerprint,
        request.selection.difference_mode,
        None if recovery is None else recovery.identity,
        0 if recovery is None else recovery.original_amount.amount,
    )


def _candidate_events(candidate):
    return candidate.events if isinstance(candidate, StaffPayoutCandidate) else (candidate.event,)


def _command_fingerprint(request) -> PreviewFingerprint:
    return fingerprint_payload({
        "selection": _selection_payload(request.selection),
        "staff_payables_version": request.expected_staff_payables_version.value,
        "bank_facts_version": request.expected_bank_facts_version.value,
        "preview_fingerprint": request.preview_fingerprint.value,
        "actor_id": request.actor.actor_id,
        "reason": request.reason,
    })


def _selection_payload(selection):
    payload = {"event_type": selection.event_type.value, "bank_fact_identities": selection.bank_fact_identities, "obligation_identities": selection.obligation_identities, "reopen_fact_identity": selection.reopen_fact_identity, "difference_mode": None if selection.difference_mode is None else selection.difference_mode.value}
    if selection.confirm_subsidy_split:
        payload['confirm_subsidy_split'] = True
    if selection.confirm_subsidy_scheme is not None:
        payload['confirm_subsidy_scheme'] = selection.confirm_subsidy_scheme
    if selection.confirm_taishin_combined:
        payload['confirm_taishin_combined'] = True
    return payload


def _root_facts_payload(facts):
    payload = {"bank_facts": _sorted_bank_fact_payloads(facts.bank_facts), "bank_accounts": _sorted_bank_account_payloads(facts.bank_accounts), "obligations": _sorted_obligation_payloads(facts.obligations), "reopen_fact": _reopen_fact_payload(facts.reopen_fact), "blocking_anomalies": facts.blocking_anomalies}
    if facts.subsidy_splits:
        splits = []
        for prepared in facts.subsidy_splits:
            split = asdict(prepared)
            if not prepared.confirm_plan:
                del split['confirm_plan']
            split['installments'] = [{**p, 'due_date': None if p['due_date'] is None else p['due_date'].isoformat()} for p in split['installments']]
            splits.append(split)
        if len(splits) == 1:
            payload['subsidy_split'] = splits[0]
        else:
            payload['subsidy_splits'] = splits
    if facts.subsidy_confirmation is not None:
        confirmation = facts.subsidy_confirmation
        refund = confirmation.refund_plan
        payload['subsidy_confirmation'] = {
            "case_no": confirmation.case_no, "scheme": confirmation.scheme,
            "plan_version": confirmation.plan_version, "plan_fingerprint": confirmation.plan_fingerprint.value,
            "already_confirmed": confirmation.already_confirmed, "reason": confirmation.reason,
            "confirmation_only": confirmation.confirmation_only, "subsidy_ntd": confirmation.subsidy_ntd,
            "refund": None if refund is None else (refund.obligation_identity, refund.amount.amount, refund.due_date.isoformat()),
        }
    return payload


def _sorted_bank_fact_payloads(bank_facts):
    return tuple(_bank_fact_payload(item) for item in sorted(bank_facts, key=lambda item: item.identity))


def _sorted_bank_account_payloads(bank_accounts):
    return tuple(_bank_account_payload(item) for item in sorted(bank_accounts, key=lambda item: item.identity))


def _sorted_obligation_payloads(obligations):
    return tuple(_obligation_payload(item) for item in sorted(obligations, key=lambda item: item.obligation_identity))


def _bank_fact_payload(bank_fact):
    payload = {"identity": bank_fact.identity, "staff_id": bank_fact.staff_id, "amount_ntd": bank_fact.amount.amount, "bank_account_identity": bank_fact.bank_account_identity, "direction": bank_fact.direction.value, "raw_fact_identity": bank_fact.canonical_raw_fact_identity, "eligible": bank_fact.eligible, "blocking_anomalies": bank_fact.blocking_anomalies}
    if bank_fact.taishin_memo_staff_id is not None:
        payload["taishin_memo_staff_id"] = bank_fact.taishin_memo_staff_id
    if bank_fact.is_sinopac_payout:
        payload["is_sinopac_payout"] = True
    return payload


def _bank_account_payload(bank_account):
    return {"identity": bank_account.identity, "owner_staff_id": bank_account.owner_staff_id, "active": bank_account.active, "primary": bank_account.primary}


def _obligation_payload(obligation):
    payload = {"identity": obligation.obligation_identity, "staff_id": obligation.staff_id, "amount_due_ntd": obligation.amount_due.amount, "events": tuple(_existing_event_payload(item) for item in sorted(obligation.events, key=lambda item: item.identity))}
    if obligation.installment_limit is not None:
        payload["installment_limit_ntd"] = obligation.installment_limit.amount
    return payload


def _existing_event_payload(event):
    return {"identity": event.identity, "event_type": event.event_type.value, "amount_ntd": event.amount.amount, "reversal_of_event_identity": event.reversal_of_event_identity, "status": event.status.value}


def _reopen_fact_payload(reopen_fact):
    if reopen_fact is None:
        return None
    return {"identity": reopen_fact.identity, "event_type": reopen_fact.event_type.value, "staff_id": reopen_fact.staff_id, "amount_ntd": reopen_fact.amount.amount, "source_payout_event_identity": reopen_fact.source_payout_event_identity, "succeeded": reopen_fact.succeeded, "blocking_anomalies": reopen_fact.blocking_anomalies}


def _domain_error(correlation_id, code, *, reason: str | None = None):
    category = _domain_error_category(code)
    blockers = (reason or code,) if category is ErrorCategory.DOMAIN_BLOCKED else ()
    message = _SUBSIDY_PAYOUT_BLOCKER_MESSAGES.get(
        reason or code, "Staff payout facts do not permit a formal ledger event.",
    )
    return StaffPayoutReconciliationError(
        TypedError(category, code, message, correlation_id, domain_blockers=blockers)
    )


_SUBSIDY_PAYOUT_BLOCKER_MESSAGES = {
    "staff_subsidy_split_total_mismatch": "本案月嫂總應付與所選義務的金額不一致，請核對正式應付。",
    "staff_subsidy_split_subsidy_out_of_range": "正式補助與本次銀行的可核銷範圍不符；免自備案件請核對台新補助款。",
    "staff_subsidy_split_scheme_evidence_conflict": "既有補助方案與收付款證據互相衝突，請核對本案方案。",
    "staff_subsidy_split_customer_self_pay_exceeded": "客戶實收超過方案一的自備款，請核對已收款與一般退款。",
    "staff_subsidy_split_prior_allocation_mismatch": "原已核銷金額不符合自備款或補助款分期，請核對原出款。",

    "staff_payout_subsidy_scheme_conflict": "案件已確認其他補助方案，不能在核銷時改選。",
    "staff_payout_subsidy_scheme_selection_invalid": "請選擇一筆永豐出款與一筆月嫂應付，且只能同時確認一種補助方案。",
    "staff_payout_subsidy_scheme_bank_source_unconfirmed": "只有永豐出款才能在月嫂核銷時同時確認補助方案。",
    "staff_payout_subsidy_scheme_full_settlement_required": "請選擇能足額結清本筆月嫂應付的出款。",
    "full_subsidy_advance_not_allowed": "全額免自備案件沒有可先墊的款項，不能設定先墊後退。",
    "full_subsidy_scheme_source_conflict": "本案已有與補助方案衝突的收付款紀錄，請先核對帳務。",
    "full_subsidy_direct_not_ready": "全額免自備案件由政府直接出款，不可使用工會永豐款核銷。",
    "direct_arrangement_subsidy_cash_conflict": "本案已有與政府直接發放衝突的補助金流，請先核對帳務。",
    "subsidy_direct_arrangement_active": "本案已確認政府直接發放，不能在核銷時改選先墊後退。",
    "subsidy_service_end_missing": "缺少正式服務結束日期，無法安排補助退款。",
    "subsidy_return_lineage_ambiguous": "無法辨識現有補助退款對應的帳務，請先核對。",
}


def _domain_error_category(code):
    if code == "staff_payable_not_found":
        return ErrorCategory.NOT_FOUND
    if code == "invalid_staff_payout_intent":
        return ErrorCategory.VALIDATION
    return ErrorCategory.DOMAIN_BLOCKED


def _stale_error(request, message):
    return StaffPayoutReconciliationError(TypedError(ErrorCategory.CONFLICT, "staff_payable_candidate_stale", message, request.correlation_id, current_version=request.expected_staff_payables_version))


def _transaction_error(request, error, *, retryable):
    del error
    category = ErrorCategory.UNAVAILABLE if retryable else ErrorCategory.INTERNAL
    message = "Staff payout storage is temporarily unavailable." if retryable else "Staff payout transaction failed and was rolled back."
    return StaffPayoutReconciliationError(TypedError(category, "transaction_failed", message, request.correlation_id, retryable=retryable))


def _workflow_error(correlation_id, category, code, message):
    return StaffPayoutReconciliationError(TypedError(category, code, message, correlation_id))


def _validate_selection_intent(selection) -> None:
    if selection.event_type is StaffPayoutEventType.PAYOUT:
        _validate_payout_selection(selection)
        return
    _validate_reopen_selection(selection)


def _validate_payout_selection(selection) -> None:
    _validate_identity_tuple(selection.bank_fact_identities, "outgoing bank facts", required=True)
    if selection.reopen_fact_identity is not None:
        raise ValueError("invalid_staff_payout_intent")
    if selection.difference_mode is not None and not isinstance(selection.difference_mode, StaffPayoutDifferenceMode):
        raise TypeError("staff payout difference mode is invalid")


def _validate_reopen_selection(selection) -> None:
    _validate_identity_tuple(selection.bank_fact_identities, "outgoing bank facts", required=False)
    if selection.bank_fact_identities:
        raise ValueError("invalid_staff_payout_intent")
    if selection.reopen_fact_identity is None:
        raise ValueError("staff_payout_reversal_invalid")
    require_canonical_text(selection.reopen_fact_identity, "payout reopen fact", _IDENTITY_MAXIMUM_LENGTH)
    if selection.difference_mode is not None:
        raise ValueError("invalid_staff_payout_intent")


def _validate_identity_tuple(values, field_name, *, required) -> None:
    if not isinstance(values, tuple):
        raise TypeError(f"{field_name} must be a tuple")
    if required and not values:
        raise ValueError(f"{field_name} must be nonempty")
    for value in values:
        require_canonical_text(value, field_name, _IDENTITY_MAXIMUM_LENGTH)
    if values != tuple(sorted(set(values))):
        raise ValueError(f"{field_name} must be sorted and unique")


def _require_tuple(value, field_name) -> None:
    if not isinstance(value, tuple):
        raise TypeError(f"{field_name} must be a tuple")


__all__ = [
    "StaffPayoutApplyRequest", "StaffPayoutReceipt", "StaffPayoutReconciliationError",
    "StaffPayoutReconciliationFacts", "StaffPayoutReconciliationPreview",
    "StaffPayoutReconciliationRepository", "StaffPayoutReconciliationWorkflow",
    "StaffPayoutRepositoryUnavailable", "StaffPayoutSelection", "StoredStaffPayoutReceipt",
]
