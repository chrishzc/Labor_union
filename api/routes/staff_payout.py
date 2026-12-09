"""
File: staff_payout.py
Description: 提供 Staff Payables typed Query／Preview，並以 Durable Job Bridge 接受付款命令。
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
import uuid
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Path, status
from pymysql.err import OperationalError

from api.dependencies.admin_auth import require_admin, require_capability, require_system_admin
from api.dependencies.staff_payout import (
    StaffPayoutApplication,
    get_historical_staff_payout_workflow,
    get_staff_overpayment_recovery_application,
    get_staff_overpayment_recovery_matching_application,
    get_staff_overpayment_recovery_query_application,
    get_staff_payout_application,
)
from api.schemas.base import BaseResponse
from api.schemas.jobs import JobAcceptedResponse
from api.dependencies.jobs import (
    durable_job_conflict_http_error,
    get_durable_job_application,
    immutable_admin_job_actor,
)
from shared_kernel.durable_job_queue import DurableJobCommand
from subsystems.jobs.command_application import DurableJobCommandApplication
from subsystems.jobs.contracts import DurableJobCommandConflict
from api.schemas.staff_payout import (
    PayoutApplyBody,
    PayoutDifferenceApplyBody,
    PayoutDifferencePreviewBody,
    PayoutPreviewBody,
    ReturnApplyBody,
    ReturnPreviewBody,
    ReversalApplyBody,
    ReversalPreviewBody,
    StaffPayablesQueryView,
    StaffPayoutPreviewView,
    StaffPayoutDifferenceSourceView,
    StaffPayoutReceiptView,
    StaffOverpaymentRecoveryApplyBody,
    StaffOverpaymentRecoveryMatchedApplyBody,
    StaffOverpaymentRecoveryMatchedPreviewBody,
    StaffOverpaymentRecoveryMatchingApplyBody,
    StaffOverpaymentRecoveryMatchingPreviewBody,
    StaffOverpaymentRecoveryMatchingPreviewView,
    StaffOverpaymentRecoveryMatchingReceiptView,
    StaffOverpaymentRecoveryAdjustmentApplyBody,
    StaffOverpaymentRecoveryAdjustmentPreviewBody,
    StaffOverpaymentRecoveryAdjustmentPreviewView,
    StaffOverpaymentRecoveryPreviewBody,
    StaffOverpaymentRecoveryPreviewView,
    StaffOverpaymentRecoveryReceiptView,
    StaffOverpaymentRecoveryQueryView,
    HistoricalStaffObligationView,
    HistoricalStaffPayoutApplyBody,
    HistoricalStaffPayoutIntentBody,
    HistoricalStaffPayoutPreviewView,
    HistoricalStaffPayoutProjectionView,
    HistoricalStaffPayoutQueryView,
    HistoricalStaffPayoutReadbackView,
    HistoricalStaffPayoutReceiptView,
)
from domains.staff_payables.historical_payout import (
    HistoricalStaffConfirmationKind,
    HistoricalStaffPayoutIntent,
    HistoricalStaffSourceAvailability,
)
from domains.staff_payables.reconciliation import StaffPayoutDifferenceMode, StaffPayoutEventType
from infrastructure.mysql.staff_payout_repository import (
    build_return_reopen_identity,
    build_reversal_reopen_identity,
)
from subsystems.access.authentication_session import AdminPrincipal
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.money import MoneyNTD
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.staff_payables.payout_reconciliation import (
    StaffPayoutApplyRequest,
    StaffPayoutReconciliationError,
    StaffPayoutSelection,
    StaffSubsidySplit,
)
from subsystems.staff_payables.overpayment_recovery import (
    StaffOverpaymentRecoveryAction,
    StaffOverpaymentRecoveryApplyRequest,
    StaffOverpaymentRecoveryError,
    StaffOverpaymentRecoverySelection,
    StaffOverpaymentRecoveryWorkflow,
)
from subsystems.staff_payables.overpayment_recovery_matching import (
    StaffOverpaymentRecoveryMatchingApplyRequest,
    StaffOverpaymentRecoveryMatchingError,
    StaffOverpaymentRecoveryMatchingSelection,
    StaffOverpaymentRecoveryMatchingWorkflow,
)
from subsystems.staff_payables.overpayment_recovery_query import StaffOverpaymentRecoveryQueryService
from subsystems.staff_payables.historical_payment_settlement import (
    ApplyHistoricalStaffPayout,
    HistoricalStaffPayoutError,
    HistoricalStaffPayoutWorkflow,
)

router = APIRouter(prefix="/api/v1/staff-payables", tags=["Staff Payables"])
_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})
_CorrelationHeader = Annotated[
    str,
    Header(alias="X-Correlation-ID", min_length=1, max_length=191),
]
_IdempotencyHeader = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=191),
]


@router.post(
    "/payout/preview",
    response_model=BaseResponse[StaffPayoutPreviewView],
)
def preview_payout(
    body: PayoutPreviewBody,
    correlation_id: _CorrelationHeader = "staff-payout-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _preview_response(
        application,
        lambda: _payout_selection(body),
        CorrelationId(correlation_id),
    )


@router.post(
    "/payout/apply",
    response_model=BaseResponse[JobAcceptedResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
def apply_payout(
    body: PayoutApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    job_application: DurableJobCommandApplication = Depends(get_durable_job_application),
):
    try:
        selection = _payout_selection(body)
    except ValueError as error:
        _raise_value_error(error, CorrelationId(correlation_id))
    return _apply_response(
        lambda: _apply_request(
            selection,
            body,
            idempotency_key,
            correlation_id,
            principal,
        ),
        job_application,
    )


@router.post(
    "/payout-difference/preview",
    response_model=BaseResponse[StaffPayoutPreviewView],
)
def preview_payout_difference(
    body: PayoutDifferencePreviewBody,
    correlation_id: _CorrelationHeader = "staff-payout-difference-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _preview_response(
        application,
        lambda: _payout_difference_selection(body),
        CorrelationId(correlation_id),
    )


@router.post(
    "/payout-difference/apply",
    response_model=BaseResponse[JobAcceptedResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
def apply_payout_difference(
    body: PayoutDifferenceApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    job_application: DurableJobCommandApplication = Depends(get_durable_job_application),
):
    return _apply_response(
        lambda: _apply_request(
            _payout_difference_selection(body), body, idempotency_key,
            correlation_id, principal,
        ),
        job_application,
    )


@router.post(
    "/return/preview",
    response_model=BaseResponse[StaffPayoutPreviewView],
)
def preview_return(
    body: ReturnPreviewBody,
    correlation_id: _CorrelationHeader = "staff-return-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _preview_response(
        application,
        lambda: _return_selection(body),
        CorrelationId(correlation_id),
    )


@router.post(
    "/return/apply",
    response_model=BaseResponse[JobAcceptedResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
def apply_return(
    body: ReturnApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    job_application: DurableJobCommandApplication = Depends(get_durable_job_application),
):
    return _apply_response(
        lambda: _apply_request(
            _return_selection(body),
            body,
            idempotency_key,
            correlation_id,
            principal,
        ),
        job_application,
    )


@router.post(
    "/reversal/preview",
    response_model=BaseResponse[StaffPayoutPreviewView],
)
def preview_reversal(
    body: ReversalPreviewBody,
    correlation_id: _CorrelationHeader = "staff-reversal-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _preview_response(
        application,
        lambda: _reversal_selection(body),
        CorrelationId(correlation_id),
    )


@router.post(
    "/reversal/apply",
    response_model=BaseResponse[JobAcceptedResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
def apply_reversal(
    body: ReversalApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    job_application: DurableJobCommandApplication = Depends(get_durable_job_application),
):
    return _apply_response(
        lambda: _apply_request(
            _reversal_selection(body),
            body,
            idempotency_key,
            correlation_id,
            principal,
        ),
        job_application,
    )


@router.get(
    "/overpayment-recoveries/{staff_id}/{recovery_identity}",
    response_model=BaseResponse[StaffOverpaymentRecoveryQueryView],
)
def query_staff_overpayment_recovery(
    staff_id: int = Path(..., gt=0),
    recovery_identity: str = Path(..., min_length=1, max_length=191),
    principal: AdminPrincipal = Depends(require_admin),
    query: StaffOverpaymentRecoveryQueryService = Depends(
        get_staff_overpayment_recovery_query_application
    ),
):
    del principal
    correlation = CorrelationId(f"staff-overpayment-recovery-query:{staff_id}:{recovery_identity}")
    return _call_recovery_query_endpoint(
        lambda: query.query(staff_id, recovery_identity), correlation
    )


@router.get(
    "/{staff_id}",
    response_model=BaseResponse[StaffPayablesQueryView],
)
def query_staff_payables(
    staff_id: int = Path(..., gt=0),
    principal: AdminPrincipal = Depends(require_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _call_endpoint(
        lambda: application.query(staff_id),
        "成功取得月嫂應付款與付款事件",
        CorrelationId(f"staff-payables-query:{staff_id}"),
    )


@router.get(
    "/historical-payouts/{case_no}/{staff_id}",
    response_model=BaseResponse[HistoricalStaffPayoutQueryView],
)
def query_historical_staff_payout(
    case_no: str = Path(..., min_length=1, max_length=50),
    staff_id: int = Path(..., gt=0),
    principal: AdminPrincipal = Depends(require_admin),
    application: HistoricalStaffPayoutWorkflow = Depends(
        get_historical_staff_payout_workflow
    ),
):
    del principal
    correlation = CorrelationId(f"historical-staff-query:{case_no}:{staff_id}")
    return _call_historical_staff_endpoint(
        lambda: _historical_staff_query_view(application.query(case_no, staff_id)),
        "成功取得歷史月嫂付款候選",
        correlation,
    )


@router.post(
    "/historical-payouts/preview",
    response_model=BaseResponse[HistoricalStaffPayoutPreviewView],
)
def preview_historical_staff_payout(
    body: HistoricalStaffPayoutIntentBody,
    principal: AdminPrincipal = Depends(require_admin),
    application: HistoricalStaffPayoutWorkflow = Depends(
        get_historical_staff_payout_workflow
    ),
):
    del principal
    correlation = CorrelationId(f"historical-staff-preview:{body.case_no}:{body.staff_id}")
    return _call_historical_staff_endpoint(
        lambda: _historical_staff_preview_view(application.preview(_historical_staff_intent(body))),
        "成功預覽歷史月嫂付款確認",
        correlation,
    )


@router.post(
    "/historical-payouts/apply",
    response_model=BaseResponse[HistoricalStaffPayoutReceiptView],
)
def apply_historical_staff_payout(
    body: HistoricalStaffPayoutApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_admin),
    application: HistoricalStaffPayoutWorkflow = Depends(
        get_historical_staff_payout_workflow
    ),
):
    correlation = CorrelationId(correlation_id)
    return _call_historical_staff_endpoint(
        lambda: _historical_staff_receipt_view(
            application.apply(
                ApplyHistoricalStaffPayout(
                    _historical_staff_intent(body),
                    ExpectedVersion(body.expected_staff_payables_version),
                    body.expected_adoption_receipt_id,
                    PreviewFingerprint(body.preview_fingerprint),
                    IdempotencyKey(idempotency_key),
                    ActorContext(str(principal.username or "").strip()),
                    body.reason.strip(),
                    correlation,
                )
            )
        ),
        "歷史月嫂付款確認已提交",
        correlation,
    )


@router.get(
    "/historical-payouts/{case_no}/{staff_id}/readback",
    response_model=BaseResponse[HistoricalStaffPayoutReadbackView],
)
def readback_historical_staff_payout(
    case_no: str = Path(..., min_length=1, max_length=50),
    staff_id: int = Path(..., gt=0),
    principal: AdminPrincipal = Depends(require_admin),
    application: HistoricalStaffPayoutWorkflow = Depends(
        get_historical_staff_payout_workflow
    ),
):
    del principal
    correlation = CorrelationId(f"historical-staff-readback:{case_no}:{staff_id}")
    return _call_historical_staff_endpoint(
        lambda: _historical_staff_readback_view(application.readback(case_no, staff_id)),
        "成功重新讀取歷史月嫂付款狀態",
        correlation,
    )


@router.get("/payout-differences/{payout_difference_identity}", response_model=BaseResponse[StaffPayoutDifferenceSourceView])
def query_payout_difference_source(
    payout_difference_identity: str = Path(..., min_length=1, max_length=191),
    principal: AdminPrincipal = Depends(require_system_admin),
    application: StaffPayoutApplication = Depends(get_staff_payout_application),
):
    del principal
    return _call_endpoint(lambda: application.query_payout_difference_source(payout_difference_identity), "成功取得月嫂付款差額來源", CorrelationId(f"staff-payout-difference-source:{payout_difference_identity}"))


@router.post(
    "/overpayment-recoveries/collection/preview",
    response_model=BaseResponse[StaffOverpaymentRecoveryPreviewView],
)
def preview_overpayment_recovery_collection(
):
    _raise_unmatched_recovery_retired()


@router.post(
    "/overpayment-recoveries/collection/apply",
    response_model=BaseResponse[StaffOverpaymentRecoveryReceiptView],
)
def apply_overpayment_recovery_collection(
):
    _raise_unmatched_recovery_retired()


@router.post("/overpayment-recoveries/matched/preview", response_model=BaseResponse[StaffOverpaymentRecoveryPreviewView])
def preview_matched_overpayment_recovery_collection(
    body: StaffOverpaymentRecoveryMatchedPreviewBody,
    correlation_id: _CorrelationHeader = "staff-overpayment-recovery-matched-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow: StaffOverpaymentRecoveryWorkflow = Depends(get_staff_overpayment_recovery_application),
):
    del principal
    correlation = CorrelationId(correlation_id)
    return _call_endpoint(lambda: _recovery_preview_payload(workflow.preview(_matched_recovery_selection(body), correlation, _required_evidence(body))), "成功產生已配對月嫂追償收款預覽", correlation)


@router.post("/overpayment-recoveries/matched/apply", response_model=BaseResponse[StaffOverpaymentRecoveryReceiptView])
def apply_matched_overpayment_recovery_collection(
    body: StaffOverpaymentRecoveryMatchedApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow: StaffOverpaymentRecoveryWorkflow = Depends(get_staff_overpayment_recovery_application),
):
    correlation = CorrelationId(correlation_id)
    request = StaffOverpaymentRecoveryApplyRequest(
        _matched_recovery_selection(body), ExpectedVersion(body.expected_recovery_version),
        ExpectedVersion(body.expected_staff_payables_version), PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(idempotency_key), ActorContext(str(principal.username or "").strip()), body.reason, correlation, _required_evidence(body),
    )
    return _call_endpoint(lambda: _materialize(workflow.apply(request)), "已核銷已配對月嫂追償入款", correlation)


@router.post("/overpayment-recoveries/matching/preview", response_model=BaseResponse[StaffOverpaymentRecoveryMatchingPreviewView])
def preview_overpayment_recovery_matching(
    body: StaffOverpaymentRecoveryMatchingPreviewBody,
    correlation_id: _CorrelationHeader = "staff-overpayment-recovery-matching-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow: StaffOverpaymentRecoveryMatchingWorkflow = Depends(get_staff_overpayment_recovery_matching_application),
):
    del principal
    correlation = CorrelationId(correlation_id)
    return _call_matching_endpoint(lambda: _matching_preview_payload(workflow.preview(_matching_selection(body), correlation, _required_evidence(body))), "成功產生月嫂追償入款配對預覽", correlation)


@router.post("/overpayment-recoveries/matching/apply", response_model=BaseResponse[StaffOverpaymentRecoveryMatchingReceiptView])
def apply_overpayment_recovery_matching(
    body: StaffOverpaymentRecoveryMatchingApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow: StaffOverpaymentRecoveryMatchingWorkflow = Depends(get_staff_overpayment_recovery_matching_application),
):
    correlation = CorrelationId(correlation_id)
    request = StaffOverpaymentRecoveryMatchingApplyRequest(
        _matching_selection(body), ExpectedVersion(body.expected_recovery_version),
        ExpectedVersion(body.expected_staff_payables_version), PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(idempotency_key), ActorContext(str(principal.username or "").strip()),
        body.reason, correlation, _required_evidence(body),
    )
    return _call_matching_endpoint(lambda: _matching_receipt_payload(workflow.apply(request)), "已建立月嫂追償入款配對", correlation)


@router.post(
    "/overpayment-recoveries/adjustment/preview",
    response_model=BaseResponse[StaffOverpaymentRecoveryAdjustmentPreviewView],
)
def preview_overpayment_recovery_adjustment(
    body: StaffOverpaymentRecoveryAdjustmentPreviewBody,
    correlation_id: _CorrelationHeader = "staff-overpayment-recovery-adjustment-preview",
    principal: AdminPrincipal = Depends(
        require_capability("staff_payables.recovery.adjust")
    ),
    workflow: StaffOverpaymentRecoveryWorkflow = Depends(
        get_staff_overpayment_recovery_application
    ),
):
    del principal
    correlation = CorrelationId(correlation_id)
    return _call_endpoint(
        lambda: _recovery_adjustment_preview_payload(
            workflow.preview(_recovery_adjustment_selection(body), correlation, _required_evidence(body))
        ),
        "成功產生月嫂超額付款追償調整預覽",
        correlation,
    )


@router.post(
    "/overpayment-recoveries/adjustment/apply",
    response_model=BaseResponse[StaffOverpaymentRecoveryReceiptView],
)
def apply_overpayment_recovery_adjustment(
    body: StaffOverpaymentRecoveryAdjustmentApplyBody,
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(
        require_capability("staff_payables.recovery.adjust")
    ),
    workflow: StaffOverpaymentRecoveryWorkflow = Depends(
        get_staff_overpayment_recovery_application
    ),
):
    correlation = CorrelationId(correlation_id)
    request = StaffOverpaymentRecoveryApplyRequest(
        _recovery_adjustment_selection(body),
        ExpectedVersion(body.expected_recovery_version),
        ExpectedVersion(body.expected_staff_payables_version),
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(idempotency_key),
        ActorContext(str(principal.username or "").strip()),
        body.reason,
        correlation,
        _required_evidence(body),
    )
    return _call_endpoint(
        lambda: _materialize(workflow.apply(request)),
        "已套用月嫂超額付款追償調整",
        correlation,
    )


def _preview_response(application, build_selection, correlation_id):
    return _call_endpoint(
        lambda: _build_preview_payload(
            application,
            build_selection,
            correlation_id,
        ),
        "成功產生月嫂付款核銷預覽",
        correlation_id,
    )


def _build_preview_payload(application, build_selection, correlation_id):
    selection = build_selection()
    preview = application.preview(selection, correlation_id)
    return _preview_payload(preview, selection.event_type)


def _apply_response(build_request, job_application):
    request = build_request()
    try:
        acceptance = job_application.enqueue(
            _staff_payout_command(str(uuid.uuid4()), request)
        )
    except DurableJobCommandConflict as error:
        raise durable_job_conflict_http_error(
            error,
            request.correlation_id.value,
        ) from error

    return BaseResponse(
        data=JobAcceptedResponse(
            job_id=acceptance.job_id,
            status_url=f"/api/v1/jobs/{acceptance.job_id}",
        ),
        message="202 Accepted",
    )


def _staff_payout_command(job_id, request):
    return DurableJobCommand(
        job_id,
        request.idempotency_key.value,
        "staff_payout_apply",
        1,
        _staff_payout_payload(request),
        request.actor.actor_id,
        request.correlation_id.value,
    )


def _staff_payout_payload(request):
    selection = request.selection
    return {
        "actor": request.actor.actor_id,
        "correlation_id": request.correlation_id.value,
        "expected_bank_facts_version": request.expected_bank_facts_version.value,
        "expected_staff_payables_version": request.expected_staff_payables_version.value,
        "idempotency_key": request.idempotency_key.value,
        "preview_fingerprint": request.preview_fingerprint.value,
        "reason": request.reason,
        "selection": {
            "event_type": selection.event_type.value,
            "bank_fact_identities": list(selection.bank_fact_identities),
            "obligation_identities": list(selection.obligation_identities),
            "reopen_fact_identity": selection.reopen_fact_identity,
            "difference_mode": None if selection.difference_mode is None else selection.difference_mode.value,
            **({'confirm_subsidy_split': True} if selection.confirm_subsidy_split else {}),
            **({'confirm_subsidy_scheme': selection.confirm_subsidy_scheme} if selection.confirm_subsidy_scheme else {}),
            **({'confirm_taishin_combined': True} if selection.confirm_taishin_combined else {}),
        },
    }


def _payout_selection(body) -> StaffPayoutSelection:
    return StaffPayoutSelection(
        StaffPayoutEventType.PAYOUT,
        _canonical_integer_identities(body.finance_import_row_ids),
        _canonical_text_identities(body.obligation_identities),
        confirm_subsidy_split=body.confirm_subsidy_split,
        confirm_subsidy_scheme=body.confirm_subsidy_scheme,
        confirm_taishin_combined=body.confirm_taishin_combined,
    )


def _payout_difference_selection(body) -> StaffPayoutSelection:
    return StaffPayoutSelection(
        StaffPayoutEventType.PAYOUT,
        _canonical_integer_identities(body.finance_import_row_ids),
        _canonical_text_identities(body.obligation_identities),
        difference_mode=StaffPayoutDifferenceMode(body.mode),
    )


def _return_selection(body) -> StaffPayoutSelection:
    identity = build_return_reopen_identity(
        body.return_finance_import_row_id,
        body.source_payout_event_id,
    )
    return StaffPayoutSelection(
        StaffPayoutEventType.RETURN,
        (),
        _canonical_text_identities(body.obligation_identities),
        identity,
    )


def _reversal_selection(body) -> StaffPayoutSelection:
    identity = build_reversal_reopen_identity(
        body.source_payout_event_id,
        body.occurred_on,
    )
    return StaffPayoutSelection(
        StaffPayoutEventType.REVERSAL,
        (),
        _canonical_text_identities(body.obligation_identities),
        identity,
    )


def _apply_request(selection, body, key, correlation, principal):
    actor_id = immutable_admin_job_actor(principal, correlation)
    return StaffPayoutApplyRequest(
        selection,
        ExpectedVersion(body.expected_staff_payables_version),
        ExpectedVersion(body.expected_bank_facts_version),
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(key),
        ActorContext(actor_id),
        body.reason,
        CorrelationId(correlation),
    )


def _matched_recovery_selection(body) -> StaffOverpaymentRecoverySelection:
    return StaffOverpaymentRecoverySelection(body.recovery_identity.strip(), StaffOverpaymentRecoveryAction.COLLECT, str(body.finance_import_row_id), matching_identity=body.matching_identity.strip(), matching_version=body.matching_version)


def _raise_unmatched_recovery_retired() -> None:
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "error": {
                "code": "staff_overpayment_recovery_matching_required",
                "message": "追償收款必須先建立不可變入款配對。",
                "replacement": "/overpayment-recoveries/matching/preview",
            }
        },
    )


def _recovery_adjustment_selection(body) -> StaffOverpaymentRecoverySelection:
    return StaffOverpaymentRecoverySelection(
        body.recovery_identity.strip(),
        StaffOverpaymentRecoveryAction.ADJUST,
        adjustment_amount=MoneyNTD(body.adjustment_amount_ntd),
    )


def _matching_selection(body) -> StaffOverpaymentRecoveryMatchingSelection:
    return StaffOverpaymentRecoveryMatchingSelection(body.recovery_identity.strip(), str(body.finance_import_row_id))


def _matching_receipt_payload(receipt):
    return {name: _materialize(getattr(receipt, name))
            for name in StaffOverpaymentRecoveryMatchingReceiptView.model_fields}


def _matching_preview_payload(preview):
    candidate = preview.candidate
    return {"recovery_identity": candidate.recovery_identity, "staff_id": candidate.staff_id, "finance_import_row_identity": candidate.finance_import_row_identity, "recovery_version": candidate.recovery_version, "staff_payables_version": candidate.staff_payables_version, "preview_fingerprint": preview.fingerprint.value}


def _recovery_preview_payload(preview):
    candidate = preview.candidate
    return {
        "recovery_identity": candidate.recovery_identity,
        "recovery_version": preview.recovery_version,
        "staff_payables_version": preview.staff_payables_version,
        "received_amount_ntd": candidate.received_amount.amount,
        "remaining_before_ntd": candidate.remaining_before.amount,
        "remaining_after_ntd": candidate.remaining_after.amount,
        "resulting_status": candidate.resulting_status.value,
        "preview_fingerprint": preview.fingerprint.value,
    }


def _recovery_adjustment_preview_payload(preview):
    candidate = preview.candidate
    return {
        "recovery_identity": candidate.recovery_identity,
        "recovery_version": preview.recovery_version,
        "staff_payables_version": preview.staff_payables_version,
        "adjustment_amount_ntd": candidate.adjustment_amount.amount,
        "remaining_before_ntd": candidate.remaining_before.amount,
        "remaining_after_ntd": candidate.remaining_after.amount,
        "resulting_status": candidate.resulting_status.value,
        "preview_fingerprint": preview.fingerprint.value,
    }


def _subsidy_split_preview_values(split: StaffSubsidySplit) -> dict[str, str | int | date | None]:
    return {
        'case_no': split.case_no, 'total_ntd': split.total_ntd, 'subsidy_ntd': split.subsidy_ntd,
        'client_remaining_ntd': split.client_remaining_ntd, 'subsidy_remaining_ntd': split.subsidy_remaining_ntd,
        'client_due_date': next((p.due_date for p in split.installments if p.funding_kind == 'client'), None),
        'subsidy_due_date': next((p.due_date for p in split.installments if p.funding_kind == 'subsidy'), None),
    }


def _preview_payload(preview, event_type) -> StaffPayoutPreviewView:
    """Convert the Domain candidate once at the HTTP boundary into its closed public view."""
    split = getattr(preview, 'subsidy_split', None)
    split_view = None if split is None else _subsidy_split_preview_values(split)
    prepared_splits = getattr(preview, 'subsidy_splits', ())
    split_effects = [
        {
            **_subsidy_split_preview_values(prepared),
            'confirms_scheme_one': prepared.confirm_plan,
            'establishes_installments': prepared.establish_installments,
        }
        for prepared in prepared_splits
        if prepared.confirm_plan or prepared.establish_installments
    ] if event_type is StaffPayoutEventType.PAYOUT else []
    confirmation = getattr(preview, 'subsidy_confirmation', None)
    confirmation_view = None if confirmation is None else {
        'scheme': confirmation.scheme,
        'subsidy_ntd': confirmation.subsidy_ntd,
        'confirmation_only': confirmation.confirmation_only,
        'already_confirmed': confirmation.already_confirmed,
        'refund': None if confirmation.refund_plan is None else {
            'amount_ntd': confirmation.refund_plan.amount.amount,
            'due_date': confirmation.refund_plan.due_date,
        },
        'reason': confirmation.reason,
    }
    return StaffPayoutPreviewView.model_validate(
        {
            "event_type": event_type.value,
            "staff_payables_version": preview.staff_payables_version,
            "bank_facts_version": preview.bank_facts_version,
            "candidate": _materialize(preview.candidate),
            "preview_fingerprint": preview.fingerprint.value,
            'subsidy_split': split_view,
            'subsidy_splits': split_effects,
            'subsidy_confirmation': confirmation_view,
        }
    )


def _canonical_integer_identities(values) -> tuple[str, ...]:
    identities = tuple(str(value) for value in values)
    _reject_duplicates(identities)
    return tuple(sorted(identities, key=int))


def _canonical_text_identities(values) -> tuple[str, ...]:
    identities = tuple(value.strip() for value in values)
    if any(not value for value in identities):
        raise ValueError("invalid_staff_payout_intent")
    _reject_duplicates(identities)
    return tuple(sorted(identities))


def _reject_duplicates(identities) -> None:
    if len(identities) != len(set(identities)):
        raise ValueError("invalid_staff_payout_intent")


def _call_endpoint(command, message, correlation_id):
    try:
        return BaseResponse(data=command(), message=message)
    except StaffPayoutReconciliationError as error:
        _raise_typed_error(error.error)
    except StaffOverpaymentRecoveryError as error:
        _raise_typed_error(error.error)
    except OperationalError as error:
        _raise_mysql_error(error, correlation_id)
    except ValueError as error:
        _raise_value_error(error, correlation_id)
    except HTTPException:
        raise
    except Exception as error:
        raise _internal_error(correlation_id) from error


def _call_recovery_query_endpoint(command, correlation_id):
    try:
        return BaseResponse(data=command(), message="成功取得月嫂追償根事實")
    except ValueError as error:
        code = str(error) or "staff_overpayment_recovery_query_invalid"
        category = "not_found" if code == "staff_overpayment_recovery_not_found" else "conflict"
        status_code = 404 if category == "not_found" else 409
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": {
                    "category": category,
                    "code": code,
                    "message": "月嫂追償根事實查詢未通過 owner 驗證。",
                    "correlation_id": correlation_id.value,
                }
            },
        ) from error


def _required_evidence(body) -> str:
    evidence = body.evidence_reference
    if evidence is None or not evidence.strip():
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "category": "validation",
                    "code": "evidence_reference_required",
                    "message": "追償操作必須提供獨立 evidence_reference。",
                }
            },
        )
    return evidence


def _call_matching_endpoint(command, message, correlation_id):
    try:
        return BaseResponse(data=command(), message=message)
    except StaffOverpaymentRecoveryMatchingError as error:
        _raise_typed_error(error.error)
    except ValueError as error:
        _raise_value_error(error, correlation_id)


def _raise_typed_error(error: TypedError) -> None:
    status_code = {
        ErrorCategory.VALIDATION: 422,
        ErrorCategory.FORBIDDEN: 403,
        ErrorCategory.NOT_FOUND: 404,
        ErrorCategory.DOMAIN_BLOCKED: 409,
        ErrorCategory.CONFLICT: 409,
        ErrorCategory.IDEMPOTENCY_MISMATCH: 409,
        ErrorCategory.UNAVAILABLE: 503,
        ErrorCategory.INTERNAL: 500,
    }[error.category]
    headers = {"Retry-After": "1"} if error.retryable else None
    raise _http_error(status_code, error, headers=headers)


def _raise_mysql_error(error, correlation_id):
    mysql_code = int(error.args[0]) if error.args else 0
    retryable = mysql_code in _RETRYABLE_MYSQL_CODES
    category = ErrorCategory.UNAVAILABLE if retryable else ErrorCategory.INTERNAL
    status_code = 503 if retryable else 500
    typed = TypedError(
        category,
        "transaction_failed",
        "月嫂付款交易暫時無法完成。" if retryable else "月嫂付款資料庫交易失敗。",
        correlation_id,
        retryable=retryable,
    )
    headers = {"Retry-After": "1"} if retryable else None
    raise _http_error(status_code, typed, headers=headers) from error


def _raise_value_error(error, correlation_id) -> NoReturn:
    code = str(error) or "invalid_staff_payout_intent"
    message = (
        "請選擇一筆永豐出款與一筆月嫂應付，且只能同時確認一種補助方案。"
        if code == "staff_payout_subsidy_scheme_selection_invalid"
        else "月嫂付款核銷請求未通過驗證。"
    )
    typed = TypedError(
        ErrorCategory.VALIDATION,
        code,
        message,
        correlation_id,
    )
    raise _http_error(422, typed) from error


def _internal_error(correlation_id):
    return _http_error(
        500,
        TypedError(
            ErrorCategory.INTERNAL,
            "transaction_failed",
            "月嫂付款核銷交易失敗。",
            correlation_id,
        ),
    )


def _http_error(status_code, error, *, headers=None):
    return HTTPException(
        status_code=status_code,
        detail={"error": _materialize(error)},
        headers=headers,
    )


def _materialize(value):
    if isinstance(
        value,
        (CorrelationId, ExpectedVersion, IdempotencyKey, PreviewFingerprint),
    ):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _materialize(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return _materialize_collection(value)


def _materialize_collection(value):
    if isinstance(value, dict):
        return {str(key): _materialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_materialize(item) for item in value]
    return value


def _historical_staff_intent(body: HistoricalStaffPayoutIntentBody):
    return HistoricalStaffPayoutIntent(
        body.case_no,
        body.staff_id,
        HistoricalStaffConfirmationKind(body.confirmation_kind),
        tuple(body.obligation_identities),
        body.payment_date,
        body.payment_date_unknown_reason,
        HistoricalStaffSourceAvailability(body.source_availability),
        body.evidence_reference,
    )


def _historical_staff_obligation_view(item):
    return HistoricalStaffObligationView(
        obligation_identity=item.identity,
        case_no=item.case_no,
        staff_id=item.staff_id,
        amount_due_ntd=item.amount_due_ntd,
        payroll_version=item.payroll_version,
        direction=item.direction,
        status=item.status,
    )


def _historical_staff_query_view(facts):
    return HistoricalStaffPayoutQueryView(
        case_no=facts.case_no,
        staff_id=facts.staff_id,
        staff_payables_version=facts.staff_payables_version,
        adoption_receipt_id=facts.adoption_receipt_id,
        adopted=facts.adopted,
        normal_bank_candidate_identities=list(facts.normal_bank_candidate_identities),
        obligations=[_historical_staff_obligation_view(item) for item in facts.obligations],
    )


def _historical_staff_preview_view(preview):
    candidate = preview.candidate
    return HistoricalStaffPayoutPreviewView(
        case_no=candidate.intent.case_no,
        staff_id=candidate.intent.staff_id,
        staff_payables_version=candidate.staff_payables_version,
        adoption_receipt_id=candidate.adoption_receipt_id,
        obligations=[_historical_staff_obligation_view(item) for item in candidate.obligations],
        amount_snapshot_ntd=candidate.amount_snapshot_ntd,
        blockers=list(candidate.blockers),
        can_apply=candidate.can_apply,
        preview_fingerprint=candidate.fingerprint.value,
    )


def _historical_staff_receipt_view(receipt):
    return HistoricalStaffPayoutReceiptView(
        event_identity=receipt.event_identity,
        case_no=receipt.case_no,
        staff_id=receipt.staff_id,
        obligation_identities=list(receipt.obligation_identities),
        amount_snapshot_ntd=receipt.amount_snapshot_ntd,
        resulting_staff_payables_version=receipt.resulting_staff_payables_version,
        preview_fingerprint=receipt.preview_fingerprint.value,
    )


def _historical_staff_readback_view(readback):
    return HistoricalStaffPayoutReadbackView(
        case_no=readback.facts.case_no,
        staff_id=readback.facts.staff_id,
        staff_payables_version=readback.facts.staff_payables_version,
        obligations=[
            _historical_staff_obligation_view(item) for item in readback.facts.obligations
        ],
        projections=[
            HistoricalStaffPayoutProjectionView(
                obligation_identity=item.obligation_identity,
                amount_snapshot_ntd=item.amount_snapshot_ntd,
                obligation_payroll_version=item.obligation_payroll_version,
            )
            for item in readback.projections
        ],
        owner_terminal=readback.owner_terminal,
    )


def _call_historical_staff_endpoint(command, message, correlation_id):
    try:
        return BaseResponse(data=command(), message=message)
    except HistoricalStaffPayoutError as error:
        _raise_typed_error(error.error)
    except ValueError as error:
        _raise_value_error(error, correlation_id)


__all__ = ["router"]
