"""Apply the one canonical Orders service-completion transition."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import logging
from typing import Any, Callable, Literal, Mapping, Protocol

from domains.orders.auto_completion import (
    AutoCompletionCandidate,
    build_auto_completion_candidate,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.durable_job_queue import DurableJobCommand
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import require_canonical_text
from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.orders.auto_completion_job_dispatch import (
    DueOrderAutoCompletion,
    build_auto_completion_job_command,
)
from subsystems.orders.lifecycle_authoritative_facts import (
    validate_order_lifecycle_facts,
)


class AutoCompletionClaimState(StrEnum):
    CREATED = "created"
    MATCHED = "matched"
    MISMATCH = "mismatch"


@dataclass(frozen=True, slots=True)
class AutoCompletionApplyRequest:
    case_no: str
    expected_order_version: ExpectedVersion
    evaluation_at: datetime
    idempotency_key: IdempotencyKey
    actor: ActorContext
    reason: str
    correlation_id: CorrelationId
    preview_fingerprint: PreviewFingerprint | None = None

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        require_canonical_text(self.reason, "auto completion reason", 500, allow_empty=True)
        if self.evaluation_at.tzinfo is None or self.evaluation_at.utcoffset() is None:
            raise ValueError("evaluation_at must be timezone-aware")
        object.__setattr__(
            self,
            "evaluation_at",
            self.evaluation_at.astimezone(TAIPEI_TIME_ZONE),
        )


@dataclass(frozen=True, slots=True)
class AutoCompletionPreviewRequest:
    case_no: str
    evaluation_at: datetime
    correlation_id: CorrelationId

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        if self.evaluation_at.tzinfo is None or self.evaluation_at.utcoffset() is None:
            raise ValueError("evaluation_at must be timezone-aware")
        object.__setattr__(
            self,
            "evaluation_at",
            self.evaluation_at.astimezone(TAIPEI_TIME_ZONE),
        )


@dataclass(frozen=True, slots=True)
class AutoCompletionPreview:
    case_no: str
    expected_order_version: int
    resulting_order_version: int
    current_status: str
    completion_instant: datetime
    evaluation_at: datetime
    official_service_dates: tuple[str, ...]
    fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class AutoCompletionStatus:
    case_no: str
    current_status: str
    completion_instant: datetime | None
    state: Literal['awaiting_schedule', 'awaiting_service', 'waiting', 'due', 'blocked', 'completed', 'cancelled']
    blockers: tuple[str, ...]
    completion_date_sync_available: bool = False
    current_actual_end_date: str | None = None
    formal_last_service_date: str | None = None
    expected_order_version: int = 0
    completion_date_sync_fingerprint: str | None = None
    background_job_failed: bool = False


@dataclass(frozen=True, slots=True)
class CompletionDateSyncRequest:
    case_no: str
    expected_order_version: ExpectedVersion
    preview_fingerprint: PreviewFingerprint
    actor: ActorContext
    correlation_id: CorrelationId


@dataclass(frozen=True, slots=True)
class CompletionDateSyncReceipt:
    case_no: str
    order_version: int
    previous_actual_end_date: str | None
    actual_end_date: str
    changed: bool


@dataclass(frozen=True, slots=True)
class AutoCompletionReceipt:
    case_no: str
    idempotency_key: IdempotencyKey
    order_version: int
    lifecycle_event_id: int
    completion_instant: datetime
    evaluation_at: datetime
    command_fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class StoredAutoCompletionReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: AutoCompletionReceipt


class AutoCompletionWorkflowRepository(Protocol):
    def claim_command(self, request: AutoCompletionApplyRequest, fingerprint: PreviewFingerprint) -> AutoCompletionClaimState: ...
    def find_receipt(self, key: IdempotencyKey) -> StoredAutoCompletionReceipt | None: ...
    def load_locked_facts(self, request: AutoCompletionApplyRequest) -> Mapping[str, Any]: ...
    def load_preview_facts(self, request: AutoCompletionPreviewRequest) -> Mapping[str, Any]: ...
    def append_lifecycle_event(self, request: AutoCompletionApplyRequest, candidate: AutoCompletionCandidate, facts: Mapping[str, Any]) -> int: ...
    def update_order(self, candidate: AutoCompletionCandidate) -> None: ...
    def append_outbox(self, request: AutoCompletionApplyRequest, candidate: AutoCompletionCandidate, lifecycle_event_id: int) -> None: ...
    def save_receipt(self, receipt: AutoCompletionReceipt) -> None: ...
    def update_actual_end_date(self, case_no: str, expected_order_version: int, actual_end_date: str) -> None: ...
    def enqueue_auto_completion(self, command: DurableJobCommand) -> None: ...
    def has_failed_auto_completion_job(self, case_no: str, lifecycle_version: int, completion_instant: datetime, completion_kind: Literal['normal', 'historical']) -> bool: ...


class AutoCompletionWorkflowError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.message)
        self.error = error


class AutoCompletionRepositoryNotFoundError(Exception):
    """The requested Orders aggregate does not exist."""


class AutoCompletionRepositoryConflictError(Exception):
    """A concurrent Orders change invalidated the command."""


class AutoCompletionRepositoryIntegrityError(Exception):
    """Locked root facts could not support a safe completion decision."""


class AutoCompleteOrderService:
    def __init__(self, repository: AutoCompletionWorkflowRepository, unit_of_work_factory: Callable[[], UnitOfWork]) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory

    def query(self, request: AutoCompletionPreviewRequest) -> AutoCompletionStatus:
        """Project owner facts without applying completion or fabricating eligibility."""
        try:
            envelope = self._repository.load_preview_facts(request)
            status = str(envelope['locked_order']['status'])
            facts = validate_order_lifecycle_facts(status, 'evaluation_time_reached', envelope['authoritative_facts']).validated_facts
            blockers = facts.transition_blockers['auto_complete']
            completion_instant = facts.completion_instant
            if status == '訂單成立' and facts.effective_scheduling_generation_id is None:
                completion_instant = None
            if status in {'訂單完成', '歷史訂單－服務完成'}:
                state = 'completed'
            elif status in {'訂單取消', '成立後未服務'}:
                state = 'cancelled'
            elif completion_instant is None:
                state = 'awaiting_schedule'
            elif blockers:
                state = 'blocked'
            elif status not in {'服務中', '歷史訂單－服務中'}:
                state = 'awaiting_service'
            elif request.evaluation_at < completion_instant:
                state = 'waiting'
            else:
                state = 'due'
            sync = _completion_date_sync_projection(request.case_no, envelope)
            background_job_failed = False
            if state == 'due' and completion_instant is not None:
                completion_kind: Literal['normal', 'historical'] = 'historical' if status == '歷史訂單－服務中' else 'normal'
                background_job_failed = self._repository.has_failed_auto_completion_job(
                    request.case_no, int(envelope['locked_order']['lifecycle_version']), completion_instant, completion_kind,
                )
            return AutoCompletionStatus(request.case_no, status, completion_instant, state, blockers, background_job_failed=background_job_failed, **sync)
        except AutoCompletionRepositoryNotFoundError as error:
            raise _error(request, ErrorCategory.NOT_FOUND, 'order_not_found', '找不到此訂單。') from error
        except AutoCompletionRepositoryConflictError as error:
            raise _error(request, ErrorCategory.CONFLICT, 'order_version_conflict', '訂單資料已更新，請重新查詢。') from error
        except (AutoCompletionRepositoryIntegrityError, ValueError, TypeError) as error:
            logging.getLogger(__name__).warning(
                "auto_completion_authoritative_facts_invalid for case %s: %s",
                request.case_no,
                error,
            )
            raise _error(request, ErrorCategory.DOMAIN_BLOCKED, 'auto_completion_authoritative_facts_invalid', '服務完成資料尚未齊備或不一致。', ('auto_complete.authoritative_facts_invalid',)) from error

    def sync_completion_date(self, request: CompletionDateSyncRequest) -> CompletionDateSyncReceipt:
        """Sync the formal last service date and queue completion when due."""
        preview_request = AutoCompletionPreviewRequest(
            request.case_no, datetime.now(TAIPEI_TIME_ZONE), request.correlation_id,
        )
        try:
            with self._unit_of_work_factory() as unit_of_work:
                envelope = self._repository.load_preview_facts(preview_request)
                sync = _completion_date_sync_projection(request.case_no, envelope)
                version = int(envelope['locked_order']['lifecycle_version'])
                if sync['formal_last_service_date'] is not None and sync['current_actual_end_date'] == sync['formal_last_service_date']:
                    return CompletionDateSyncReceipt(request.case_no, version, sync['current_actual_end_date'], sync['formal_last_service_date'], False)
                if not sync['completion_date_sync_available']:
                    raise _error(request, ErrorCategory.DOMAIN_BLOCKED, 'completion_date_sync_unavailable', '目前不適用同步完工日期。', ('auto_complete.completion_date_sync_unavailable',))
                if version != request.expected_order_version.value or sync['completion_date_sync_fingerprint'] != request.preview_fingerprint.value:
                    raise _error(request, ErrorCategory.CONFLICT, 'order_version_conflict', '訂單資料已更新，請重新預覽。')
                self._repository.update_actual_end_date(request.case_no, version, sync['formal_last_service_date'])
                updated = self._repository.load_preview_facts(preview_request)
                order = updated['locked_order']
                updated_version = int(order['lifecycle_version'])
                facts = validate_order_lifecycle_facts(
                    order['status'], 'evaluation_time_reached', updated['authoritative_facts'],
                ).validated_facts
                completion_instant = facts.completion_instant
                if (
                    order['status'] == '服務中'
                    and facts.completion_facts_consistent
                    and not facts.cancellation
                    and not facts.transition_blockers['auto_complete']
                    and completion_instant is not None
                    and preview_request.evaluation_at >= completion_instant
                ):
                    self._repository.enqueue_auto_completion(build_auto_completion_job_command(
                        DueOrderAutoCompletion(request.case_no, updated_version, completion_instant),
                    ))
                unit_of_work.commit()
                return CompletionDateSyncReceipt(request.case_no, updated_version, sync['current_actual_end_date'], sync['formal_last_service_date'], True)
        except AutoCompletionWorkflowError:
            raise
        except AutoCompletionRepositoryNotFoundError as error:
            raise _error(request, ErrorCategory.NOT_FOUND, 'order_not_found', '找不到此訂單。') from error
        except AutoCompletionRepositoryConflictError as error:
            raise _error(request, ErrorCategory.CONFLICT, 'order_version_conflict', '訂單資料已更新，請重新預覽。') from error
        except (AutoCompletionRepositoryIntegrityError, ValueError, TypeError) as error:
            raise _error(request, ErrorCategory.DOMAIN_BLOCKED, 'auto_completion_authoritative_facts_invalid', '服務完成資料尚未齊備或不一致。', ('auto_complete.authoritative_facts_invalid',)) from error

    def apply(self, request: AutoCompletionApplyRequest) -> AutoCompletionReceipt:
        try:
            return self._apply_in_transaction(request)
        except AutoCompletionWorkflowError:
            raise
        except AutoCompletionRepositoryNotFoundError as error:
            raise _error(request, ErrorCategory.NOT_FOUND, "order_not_found", "The requested Orders aggregate does not exist.") from error
        except AutoCompletionRepositoryConflictError as error:
            raise _error(request, ErrorCategory.CONFLICT, "order_version_conflict", "The Orders lifecycle version changed before Apply.") from error
        except AutoCompletionRepositoryIntegrityError as error:
            raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_authoritative_facts_invalid", "Order service completion is blocked because its authoritative facts are inconsistent.", ("auto_complete.authoritative_facts_invalid",)) from error

    def preview(self, request: AutoCompletionPreviewRequest) -> AutoCompletionPreview:
        try:
            facts = self._repository.load_preview_facts(request)
            expected_version = int(facts["locked_order"]["lifecycle_version"])
            candidate = _candidate_or_block(request, facts, expected_version)
            return _preview_from_facts(request, facts, candidate)
        except AutoCompletionWorkflowError:
            raise
        except AutoCompletionRepositoryNotFoundError as error:
            raise _error(request, ErrorCategory.NOT_FOUND, "order_not_found", "The requested Orders aggregate does not exist.") from error
        except AutoCompletionRepositoryConflictError as error:
            raise _error(request, ErrorCategory.CONFLICT, "order_version_conflict", "The Orders lifecycle version changed during Preview.") from error
        except AutoCompletionRepositoryIntegrityError as error:
            raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_authoritative_facts_invalid", "Order service completion is blocked because its authoritative facts are inconsistent.", ("auto_complete.authoritative_facts_invalid",)) from error

    def _apply_in_transaction(self, request: AutoCompletionApplyRequest) -> AutoCompletionReceipt:
        fingerprint = _command_fingerprint(request)
        with self._unit_of_work_factory() as unit_of_work:
            replay = self._claim_or_replay(request, fingerprint)
            if replay is not None:
                return replay
            facts = self._locked_facts(request)
            if int(facts["locked_order"]["lifecycle_version"]) != request.expected_order_version.value:
                raise _error(
                    request,
                    ErrorCategory.CONFLICT,
                    "order_version_conflict",
                    "The Orders lifecycle version changed before Apply.",
                )
            candidate = _candidate_or_block(
                request,
                facts,
                request.expected_order_version.value,
            )
            _validate_preview_binding(request, facts, candidate)
            lifecycle_event_id = self._repository.append_lifecycle_event(request, candidate, facts)
            self._repository.update_order(candidate)
            self._repository.append_outbox(request, candidate, lifecycle_event_id)
            receipt = AutoCompletionReceipt(request.case_no, request.idempotency_key, candidate.resulting_order_version, lifecycle_event_id, candidate.completion_instant, candidate.evaluation_at, fingerprint)
            self._repository.save_receipt(receipt)
            unit_of_work.commit()
            return receipt

    def _claim_or_replay(self, request, fingerprint):
        state = self._repository.claim_command(request, fingerprint)
        if state is AutoCompletionClaimState.MISMATCH:
            raise _error(request, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_mismatch", "Idempotency key was used with a different command.")
        stored = self._repository.find_receipt(request.idempotency_key)
        if stored is None:
            if state is AutoCompletionClaimState.MATCHED:
                raise _error(request, ErrorCategory.INTERNAL, "idempotency_evidence_incomplete", "The command claim exists without its receipt.")
            return None
        if stored.command_fingerprint != fingerprint:
            raise _error(request, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_mismatch", "Idempotency key was used with a different command.")
        return stored.receipt

    def _locked_facts(self, request):
        return self._repository.load_locked_facts(request)


def _completion_date_sync_projection(case_no, envelope):
    order = envelope['locked_order']
    authoritative = envelope['authoritative_facts']
    dates = tuple(authoritative.get('official_service_dates') or ())
    formal_last = max(dates) if dates else None
    current_end = authoritative.get('actual_end_date')
    version = int(order['lifecycle_version'])
    available = (
        str(order['status']) == '服務中'
        and formal_last is not None
        and current_end is not None
        and current_end != formal_last
    )
    fingerprint = fingerprint_payload({
        'case_no': case_no,
        'expected_order_version': version,
        'current_actual_end_date': current_end,
        'formal_last_service_date': formal_last,
        'official_service_dates': dates,
    }).value if available else None
    return {
        'completion_date_sync_available': available,
        'current_actual_end_date': current_end,
        'formal_last_service_date': formal_last,
        'expected_order_version': version,
        'completion_date_sync_fingerprint': fingerprint,
    }


def _candidate_or_block(request, facts, expected_order_version):
    order = facts["locked_order"]
    authoritative = facts["authoritative_facts"]
    _validate_authoritative_facts(request, order, authoritative)
    blockers = tuple(authoritative["transition_blockers"]["auto_complete"])
    if order["status"] != "服務中":
        blockers = tuple(sorted(set((*blockers, "auto_complete.order_not_in_service"))))
    if authoritative["cancellation"]:
        blockers = tuple(sorted(set((*blockers, "auto_complete.order_cancelled"))))
    if blockers or not authoritative["completion_facts_consistent"]:
        raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_blocked", "Order service completion is blocked by authoritative facts.", blockers)
    completion = authoritative["completion_instant"]
    if completion is None:
        raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_blocked", "Order service completion has no complete service-time facts.", ("auto_complete.service_time_terms_incomplete",))
    try:
        return build_auto_completion_candidate(case_no=request.case_no, expected_order_version=expected_order_version, completion_instant=datetime.fromisoformat(completion), evaluation_at=request.evaluation_at)
    except ValueError as error:
        if str(error) == "auto_completion_time_not_reached":
            raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_time_not_reached", "Order service completion instant has not been reached.", ("auto_complete.completion_instant_not_reached",)) from error
        raise _error(request, ErrorCategory.DOMAIN_BLOCKED, "auto_completion_candidate_invalid", "Order service completion candidate is invalid.", ("auto_complete.candidate_invalid",)) from error


def _validate_authoritative_facts(request, order, authoritative) -> None:
    try:
        validate_order_lifecycle_facts(
            order["status"],
            "evaluation_time_reached",
            authoritative,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise _error(
            request,
            ErrorCategory.DOMAIN_BLOCKED,
            "auto_completion_authoritative_facts_invalid",
            "Order service completion is blocked because its authoritative facts are invalid.",
            ("auto_complete.authoritative_facts_invalid",),
        ) from error


def _preview_from_facts(request, facts, candidate):
    order = facts["locked_order"]
    authoritative = facts["authoritative_facts"]
    fingerprint = fingerprint_payload(
        {
            "case_no": request.case_no,
            "expected_order_version": candidate.expected_order_version,
            "resulting_order_version": candidate.resulting_order_version,
            "current_status": order["status"],
            "completion_instant": candidate.completion_instant.isoformat(),
            "evaluation_at": candidate.evaluation_at.isoformat(),
            "official_service_dates": authoritative["official_service_dates"],
        }
    )
    return AutoCompletionPreview(
        request.case_no,
        candidate.expected_order_version,
        candidate.resulting_order_version,
        str(order["status"]),
        candidate.completion_instant,
        candidate.evaluation_at,
        tuple(authoritative["official_service_dates"]),
        fingerprint,
    )


def _validate_preview_binding(request, facts, candidate):
    if request.preview_fingerprint is None:
        return
    preview = _preview_from_facts(request, facts, candidate)
    if preview.fingerprint != request.preview_fingerprint:
        raise _error(
            request,
            ErrorCategory.CONFLICT,
            "stale_preview",
            "The business facts changed after service-completion Preview.",
        )


def _command_fingerprint(request):
    return fingerprint_payload({"case_no": request.case_no, "expected_order_version": request.expected_order_version.value, "evaluation_at": request.evaluation_at.isoformat(), "actor": request.actor.actor_id, "reason": request.reason, "preview_fingerprint": request.preview_fingerprint.value if request.preview_fingerprint is not None else None})


def _error(request, category, code, message, blockers=()):
    return AutoCompletionWorkflowError(TypedError(category, code, message, request.correlation_id, domain_blockers=tuple(sorted(set(blockers)))))


__all__ = ["AutoCompleteOrderService", "AutoCompletionApplyRequest", "AutoCompletionClaimState", "AutoCompletionPreview", "AutoCompletionPreviewRequest", "AutoCompletionReceipt", "AutoCompletionRepositoryConflictError", "AutoCompletionRepositoryIntegrityError", "AutoCompletionRepositoryNotFoundError", "AutoCompletionWorkflowError", "StoredAutoCompletionReceipt"]
