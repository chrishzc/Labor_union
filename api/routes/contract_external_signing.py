"""
File: contract_external_signing.py
Description: 提供外部簽約查詢、人工回報、PDF staging、Apply、receipt 與 readback API。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from io import BytesIO
from pathlib import Path
import re
from typing import Annotated, Any, Literal, Mapping
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Path as ApiPath, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import Headers

from api.dependencies.admin_auth import admin_actor_context, require_persisted_admin
from api.dependencies.contract_external_signing import (
    ContractExternalSigningApplication,
    get_contract_external_signing_application,
    get_full_contract_preview_application,
    testing_signing_skip_allowed,
)
from api.error_contracts import query_correlation_id, typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.full_contract_preview import FullContractPreviewView
from domains.contract_signing.external_signing import ExternalSigningRuleError, SignedContractDocumentTarget
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.contract_signing.external_signing_contracts import (
    ApplyLegacyManualRecoveryReport,
    ExternalCompletionReportScope,
    ExternalSigningTypedError,
    ManualAttestationEvidence,
    ManualAttestationMethod,
    PreviewLegacyManualRecoveryReport,
    RecordManualExternalClientSigningReport,
    RecordManualExternalStaffSigningReport,
)
from subsystems.contract_signing.external_signing_workflow import (
    RecordExternalSigningHandoff,
)
from subsystems.contract_signing.final_document_workflow import (
    ApplyFinalSignedContractUpload,
    FinalDocumentWorkflowError,
    PreviewFinalSignedContractUpload,
    SIGNED_ARCHIVE_SUPERSEDED,
    SignedArchiveResult,
    SignedContractDocumentUpload,
    signed_contract_intent,
    signed_contract_object_key,
)
from subsystems.contract_signing.full_contract_preview import (
    FullContractPreviewApplication,
    FullContractPreviewError,
    FullContractPreviewResult,
)
from subsystems.contract_signing.contract_renderer import ContractRendererError
from infrastructure.file.browser_contract_renderer import render_contract_print_html
from subsystems.contract_signing.unsigned_contract_pdf import UnsignedContractPdfError
from subsystems.controlled_files.contracts import ControlledFileStorageError
from subsystems.controlled_files.workflow import (
    ControlledFileIntent,
    ControlledFileOwner,
    ControlledFilePurpose,
    ControlledFileWorkflowError,
    StageControlledFile,
)
from subsystems.orders.contract_completion_workflow import ContractCompletionWorkflowError


router = APIRouter(prefix="/api/v1/orders", tags=["Contract External Signing"])

_CASE = r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,49}$"
_SESSION = r"^ces_[0-9a-f]{32}$"
_STAGING = r"^cfs_[0-9a-f]{32}$"
_RECEIPT = r"^cesr_[0-9a-f]{32}$"
_PREVIEW_TOKEN = r"^cp_[A-Za-z0-9_-]{43}$"
_IDEMPOTENCY = r"^[a-z0-9][a-z0-9._:-]{0,190}$"
_CORRELATION = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,190}$"
_MAX_PDF_BYTES = 20 * 1024 * 1024


class CompletionReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_status_version: int = Field(ge=0)
    expected_document_version_id: int = Field(ge=1)
    confirmation_method: ManualAttestationMethod
    reason: str = Field(default="", max_length=1000)


class ClientCompletionReportBody(CompletionReportBody):
    expected_commitment_id: int = Field(ge=1)


class LegacyRecoveryPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: ExternalCompletionReportScope
    matching_segment_id: int | None = Field(default=None, ge=1)
    legacy_document_version_id: int = Field(ge=1)
    signing_event_id: int = Field(ge=1)
    command_receipt_id: int = Field(ge=1)
    confirmation_method: ManualAttestationMethod
    reason: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def require_scope_target(self):
        if (
            self.scope is ExternalCompletionReportScope.STAFF
            and self.matching_segment_id is None
        ):
            raise ValueError("staff recovery requires matching_segment_id")
        if (
            self.scope is ExternalCompletionReportScope.CLIENT
            and self.matching_segment_id is not None
        ):
            raise ValueError("client recovery cannot contain matching_segment_id")
        return self


class LegacyRecoveryApplyBody(LegacyRecoveryPreviewBody):
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_status_version: int = Field(ge=0)


class LegacyRecoveryTargetView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: ExternalCompletionReportScope
    matching_segment_id: int | None = Field(default=None, ge=1)
    target_subject_reference: str = Field(min_length=1, max_length=191)
    current_document_version_id: int = Field(ge=1)
    reported: bool
    legacy_document_version_id: int | None = Field(default=None, ge=1)
    signing_event_id: int | None = Field(default=None, ge=1)
    command_receipt_id: int | None = Field(default=None, ge=1)
    legacy_media_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_scope_target(self):
        if (
            self.scope is ExternalCompletionReportScope.STAFF
            and self.matching_segment_id is None
        ):
            raise ValueError("staff recovery target requires matching_segment_id")
        if (
            self.scope is ExternalCompletionReportScope.CLIENT
            and self.matching_segment_id is not None
        ):
            raise ValueError("client recovery target cannot contain matching_segment_id")
        legacy_values = (
            self.legacy_document_version_id,
            self.signing_event_id,
            self.command_receipt_id,
            self.legacy_media_sha256,
        )
        if any(value is not None for value in legacy_values) and not all(
            value is not None for value in legacy_values
        ):
            raise ValueError("legacy recovery target tuple must be complete")
        return self


class LegacyRecoveryQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(pattern=_CASE)
    session_id: str = Field(pattern=_SESSION)
    matching_plan_id: int = Field(ge=1)
    current_document_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    commitment_id: int | None = Field(default=None, ge=1)
    state: Literal[
        "staff_reporting",
        "staff_reports_complete",
        "client_reported_final_pdf_pending",
        "completed",
    ]
    status_version: int = Field(ge=0)
    targets: list[LegacyRecoveryTargetView]

    @model_validator(mode="after")
    def require_scope_target_cardinality(self):
        staff = [
            target
            for target in self.targets
            if target.scope is ExternalCompletionReportScope.STAFF
        ]
        clients = [
            target
            for target in self.targets
            if target.scope is ExternalCompletionReportScope.CLIENT
        ]
        if not staff:
            raise ValueError("legacy recovery query requires at least one staff target")
        if len(clients) != 1:
            raise ValueError("legacy recovery query requires exactly one client target")
        segment_ids = [target.matching_segment_id for target in staff]
        if len(segment_ids) != len(set(segment_ids)):
            raise ValueError("legacy recovery query staff targets must be unique")
        return self


class LegacyRecoveryPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str = Field(pattern=_SESSION)
    expected_status_version: int = Field(ge=0)
    scope: ExternalCompletionReportScope
    matching_segment_id: int | None = Field(default=None, ge=1)
    current_document_version_id: int = Field(ge=1)
    current_document_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    current_commitment_id: int | None = Field(default=None, ge=1)
    legacy_media_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    blockers: list[str]
    can_apply: bool

    @model_validator(mode="after")
    def require_scope_target(self):
        if (
            self.scope is ExternalCompletionReportScope.STAFF
            and self.matching_segment_id is None
        ):
            raise ValueError("staff recovery preview requires matching_segment_id")
        if (
            self.scope is ExternalCompletionReportScope.CLIENT
            and self.matching_segment_id is not None
        ):
            raise ValueError("client recovery preview cannot contain matching_segment_id")
        return self


class SignedDocumentTargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["client", "staff"]
    matching_segment_id: int | None = Field(default=None, ge=1)
    document_version_id: int = Field(ge=1)

    @model_validator(mode="after")
    def require_target(self):
        if (self.scope == "staff") != (self.matching_segment_id is not None):
            raise ValueError("contract scope must match its service segment")
        return self

    def target(self):
        return SignedContractDocumentTarget(self.scope, self.matching_segment_id, self.document_version_id)


class SignedDocumentUploadBody(SignedDocumentTargetBody):
    staging_id: str = Field(pattern=_STAGING)
    expected_staging_version: int = Field(ge=1)


class SignedDocumentPreviewBody(SignedDocumentUploadBody):
    session_id: str = Field(pattern=_SESSION)
    expected_status_version: int = Field(ge=1)


class FinalPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(pattern=_SESSION)
    expected_status_version: int = Field(ge=1)
    documents: list[SignedDocumentUploadBody] = Field(min_length=1, max_length=5)


class HandoffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_status_version: int = Field(ge=0)


class FinalApplyBody(FinalPreviewBody):
    preview_token: str = Field(pattern=_PREVIEW_TOKEN)
    signatures_confirmed: bool = False
    testing_skip_confirmed: bool = False

    @model_validator(mode="after")
    def require_completion_confirmation(self):
        if self.signatures_confirmed == self.testing_skip_confirmed:
            raise ValueError("confirm either real signatures or a testing skip")
        return self


class SigningSessionVersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(pattern=_SESSION)
    expected_status_version: int = Field(ge=1)


class UnsignedDocumentView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    document_version_id: int = Field(ge=1)
    filename: str = Field(min_length=1, max_length=255)
    mime_type: Literal["application/pdf"]
    size_bytes: int = Field(ge=1)


class StaffTargetView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    matching_segment_id: int = Field(ge=1)
    staff_subject_reference: str = Field(min_length=1, max_length=191)
    document_version_id: int = Field(ge=1)
    reported: bool


class ClientTargetView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_subject_reference: str = Field(min_length=1, max_length=191)
    document_version_id: int | None = Field(default=None, ge=1)
    reported: bool


class ManualSigningNotificationTargetView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["staff", "client"]
    subject_reference: str = Field(min_length=1, max_length=191)


class SigningReminderView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    receipt_id: str = Field(pattern=_RECEIPT)
    session_id: str | None = Field(pattern=_SESSION)
    status_version: int = Field(ge=0)
    replayed: bool
    manual_notification_targets: list[ManualSigningNotificationTargetView]


class UnsignedTargetDocumentView(UnsignedDocumentView):
    scope: Literal["client", "staff"]
    matching_segment_id: int | None = Field(default=None, ge=1)


class ExternalSigningQueryView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_no: str = Field(pattern=_CASE)
    session_id: str = Field(pattern=_SESSION)
    state: Literal[
        "staff_reporting",
        "staff_reports_complete",
        "client_reported_final_pdf_pending",
        "completed",
        "superseded",
    ]
    status_version: int = Field(ge=0)
    handoff_recorded: bool
    handoff_logged: bool = False
    signing_blockers: list[str] = Field(default_factory=list)
    handoff_included_reminders: bool = False
    testing_skip_allowed: bool = False
    manual_notification_targets: list[ManualSigningNotificationTargetView] = Field(default_factory=list)
    signing_reminder: SigningReminderView | None = None
    matching_plan_id: int = Field(ge=1)
    commitment_id: int | None = Field(default=None, ge=1)
    unsigned_document: UnsignedDocumentView | None
    unsigned_documents: list[UnsignedTargetDocumentView] = Field(default_factory=list)
    staff_targets: list[StaffTargetView]
    client_target: ClientTargetView


class ContractPreparationSegmentView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_id: int = Field(ge=1)
    staff_id: int = Field(ge=1)


class ContractPreparationDocumentView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_version_id: int = Field(ge=1)
    scope: Literal["staff_segment", "client_contract"]
    role: Literal["template_generated", "signed_return"]
    target_key: str = Field(min_length=1, max_length=191)
    mime_type: str = Field(min_length=1, max_length=100)


class ContractPreparationQueryView(BaseModel):
    """A document preparation projection, without a business signing session."""

    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(pattern=_CASE)
    state: Literal["preparing"]
    staff_segments: list[ContractPreparationSegmentView]
    documents: list[ContractPreparationDocumentView]
    handoff_logged: bool = False
    testing_skip_allowed: bool = False
    signing_reminder: SigningReminderView | None = None
    signing_blockers: list[str] = Field(default_factory=list)


class ExternalSigningReceiptView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    receipt_id: str = Field(pattern=_RECEIPT)
    command_type: Literal[
        "record_staff_report",
        "record_client_report",
        "apply_final_signed_contract",
    ]
    schema_version: Literal["contract-external-signing-receipt.v1"]
    session_id: str = Field(pattern=_SESSION)
    outcome_state: Literal["recorded", "completed"]
    resulting_status_version: int = Field(ge=1)
    resulting_state: Literal[
        "staff_reporting",
        "staff_reports_complete",
        "client_reported_final_pdf_pending",
        "completed",
        "superseded",
    ]
    matching_segment_id: int | None = Field(default=None, ge=1)
    final_document_id: str | None = Field(default=None, pattern=r"^cfd_[0-9a-f]{32}$")
    replayed: bool
    applied_at: datetime

    @model_validator(mode="after")
    def require_closed_command_result_union(self):
        valid = {
            "record_staff_report": (
                self.outcome_state == "recorded"
                and self.resulting_state in {"staff_reporting", "staff_reports_complete"}
                and self.matching_segment_id is not None
                and self.final_document_id is None
            ),
            "record_client_report": (
                self.outcome_state == "recorded"
                and self.resulting_state == "client_reported_final_pdf_pending"
                and self.matching_segment_id is None
                and self.final_document_id is None
            ),
            "apply_final_signed_contract": (
                self.outcome_state == "completed"
                and self.resulting_state == "completed"
                and self.matching_segment_id is None
                and self.final_document_id is not None
            ),
        }
        if not valid[self.command_type]:
            raise ValueError("external signing receipt command result is invalid")
        return self


def _application():
    yield from get_contract_external_signing_application()


@router.get(
    "/{case_no}/contract-external-signing",
    response_model=BaseResponse[ExternalSigningQueryView | ContractPreparationQueryView],
)
def query_external_signing(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    return _call(
        lambda: BaseResponse(data=_public_query(application.query_case(case_no))),
        "query",
    )


@router.post("/{case_no}/contract-external-signing/handoff")
def record_external_signing_handoff(
    body: HandoffBody,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        receipt = application.reports.record_handoff(
            RecordExternalSigningHandoff(
                case_no=case_no,
                expected_status_version=ExpectedVersion(body.expected_status_version),
                actor=admin_actor_context(principal),
                idempotency_key=IdempotencyKey(idempotency_key),
                correlation_id=CorrelationId(correlation_id),
            )
        )
        return BaseResponse(
            data={
                "session_id": receipt.session_id,
                "resulting_status_version": receipt.resulting_status_version,
                "replayed": receipt.replayed,
                "handoff_included_reminders": receipt.handoff_included_reminders,
                "manual_notification_targets": [
                    {"scope": target.scope.value, "subject_reference": target.subject_reference}
                    for target in receipt.manual_notification_targets
                ],
            }
        )

    return _call(action, correlation_id)


@router.post(
    "/{case_no}/contract-signing/client/preview",
    response_model=BaseResponse[FullContractPreviewView],
)
def preview_full_client_contract(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    return _call(
        lambda: BaseResponse(
            data=_public_full_preview(application.full_preview.preview_client(case_no))
        ),
        "full-contract-preview",
    )


@router.post(
    "/{case_no}/contract-signing/staff-segments/{segment_id}/preview",
    response_model=BaseResponse[FullContractPreviewView],
)
def preview_full_staff_contract(
    case_no: str = ApiPath(pattern=_CASE),
    segment_id: int = ApiPath(ge=1),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    return _call(
        lambda: BaseResponse(
            data=_public_full_preview(
                application.full_preview.preview_staff_segment(case_no, segment_id)
            )
        ),
        "full-contract-preview",
    )


def _contract_print_response(preview: FullContractPreviewResult) -> Response:
    if not preview.ready_to_print or preview.workbook_content is None:
        raise FullContractPreviewError(
            "contract_print_source_unavailable", "契約模板或文件資料無法列印，請重新讀取。"
        )
    label = "客戶服務契約" if preview.scope == "client" else "月嫂委任契約"
    return Response(
        render_contract_print_html(
            preview.workbook_content,
            title=f"{preview.case_no}－{label}",
            missing_fields=bool(preview.warnings),
        ),
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{case_no}/contract-signing/client/print", response_class=Response)
def print_client_contract(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: FullContractPreviewApplication = Depends(get_full_contract_preview_application),
):
    return _call(
        lambda: _contract_print_response(application.preview_client(case_no)),
        "contract-print",
    )


@router.get("/{case_no}/contract-signing/staff-segments/{segment_id}/print", response_class=Response)
def print_staff_contract(
    case_no: str = ApiPath(pattern=_CASE),
    segment_id: int = ApiPath(ge=1),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: FullContractPreviewApplication = Depends(get_full_contract_preview_application),
):
    return _call(
        lambda: _contract_print_response(application.preview_staff_segment(case_no, segment_id)),
        "contract-print",
    )


@router.get("/{case_no}/contract-external-signing/legacy-recovery")
def query_legacy_recovery(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        result = application.reports.query_legacy_manual_recovery(case_no)
        return BaseResponse(data=_public_legacy_recovery_query(result))

    return _call(action, "legacy-recovery-query")


@router.post("/{case_no}/contract-external-signing/legacy-recovery/preview")
def preview_legacy_recovery(
    body: LegacyRecoveryPreviewBody,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        result = application.reports.preview_legacy_manual_recovery(
            _legacy_preview_request(case_no, body)
        )
        return BaseResponse(data=_public_legacy_recovery_preview(result))

    return _call(action, "legacy-recovery-preview")


@router.post("/{case_no}/contract-external-signing/legacy-recovery/apply")
def apply_legacy_recovery(
    body: LegacyRecoveryApplyBody,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    receipt_id: str = Header(alias="X-Receipt-ID", pattern=_RECEIPT),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    _require_receipt_identity(idempotency_key, receipt_id, correlation_id)

    def action():
        receipt = application.reports.apply_legacy_manual_recovery(
            ApplyLegacyManualRecoveryReport(
                preview=_legacy_preview_request(case_no, body),
                preview_fingerprint=PreviewFingerprint(body.preview_fingerprint),
                expected_status_version=ExpectedVersion(body.expected_status_version),
                occurred_at=datetime.now(timezone.utc),
                actor=admin_actor_context(principal),
                idempotency_key=IdempotencyKey(idempotency_key),
                correlation_id=CorrelationId(correlation_id),
            )
        )
        view = application.read_receipt(case_no, receipt_id)
        if view is None:
            raise RuntimeError("external signing receipt missing after commit")
        view["replayed"] = receipt.replayed
        return BaseResponse(data=_public_receipt(view))

    return _call(action, correlation_id)


def _retired_unsigned_pdf(request: Request) -> HTTPException:
    error = typed_http_error(
        410,
        "not_found",
        "resource_retired",
        "未簽契約 PDF 產生及下載已停用，請使用瀏覽器列印。",
        query_correlation_id(request),
    )
    error.headers = {"Cache-Control": "no-store"}
    return error


@router.post("/{case_no}/contract-external-signing/client/unsigned-pdf", include_in_schema=False)
@router.get("/{case_no}/contract-external-signing/unsigned-pdf", include_in_schema=False)
def retired_client_prepare_or_unsigned_download(
    request: Request,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
) -> None:
    raise _retired_unsigned_pdf(request)


@router.post(
    "/{case_no}/contract-external-signing/staff-segments/{segment_id}/unsigned-pdf",
    include_in_schema=False,
)
def retired_staff_unsigned_pdf(
    request: Request,
    case_no: str = ApiPath(pattern=_CASE),
    segment_id: int = ApiPath(ge=1),
    _: AdminPrincipal = Depends(require_persisted_admin),
) -> None:
    raise _retired_unsigned_pdf(request)


@router.post("/{case_no}/contract-external-signing/staff-segments/{segment_id}/completion-reports")
def record_staff_report(
    body: CompletionReportBody,
    case_no: str = ApiPath(pattern=_CASE),
    segment_id: int = ApiPath(ge=1),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    receipt_id: str = Header(alias="X-Receipt-ID", pattern=_RECEIPT),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    _require_receipt_identity(idempotency_key, receipt_id, correlation_id)

    def action():
        facts = _require_facts(application, case_no)
        target = facts.staff_target(segment_id)
        if target is None:
            raise ExternalSigningTypedError(
                category="domain_blocked",
                code="external_staff_report_target_not_found",
                message="找不到指定簽署對象。",
            )
        receipt = application.reports.apply_manual_staff_report(
            RecordManualExternalStaffSigningReport(
                session_id=facts.session_id,
                case_no=case_no,
                matching_plan_id=facts.matching_plan_id,
                matching_segment_id=segment_id,
                expected_document_version_id=body.expected_document_version_id,
                attested_subject_reference=target.staff_subject_reference,
                attestation=_attestation(body, receipt_id),
                source_event_identity=receipt_id,
                source_payload_sha256=_payload_hash(body, case_no, segment_id),
                occurred_at=datetime.now(timezone.utc),
                expected_status_version=ExpectedVersion(body.expected_status_version),
                actor=admin_actor_context(principal),
                idempotency_key=IdempotencyKey(idempotency_key),
                correlation_id=CorrelationId(correlation_id),
            )
        )
        view = application.read_receipt(case_no, receipt_id)
        if view is None:
            raise RuntimeError("external signing receipt missing after commit")
        view["replayed"] = receipt.replayed
        return BaseResponse(data=_public_receipt(view))

    return _call(action, correlation_id)


@router.post("/{case_no}/contract-external-signing/client/completion-reports")
def record_client_report(
    body: ClientCompletionReportBody,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    receipt_id: str = Header(alias="X-Receipt-ID", pattern=_RECEIPT),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    _require_receipt_identity(idempotency_key, receipt_id, correlation_id)

    def action():
        facts = _require_facts(application, case_no)
        receipt = application.reports.apply_manual_client_report(
            RecordManualExternalClientSigningReport(
                session_id=facts.session_id,
                case_no=case_no,
                matching_plan_id=facts.matching_plan_id,
                expected_document_version_id=body.expected_document_version_id,
                expected_commitment_id=body.expected_commitment_id,
                attested_subject_reference=facts.client_subject_reference,
                attestation=_attestation(body, receipt_id),
                source_event_identity=receipt_id,
                source_payload_sha256=_payload_hash(body, case_no, None),
                occurred_at=datetime.now(timezone.utc),
                expected_status_version=ExpectedVersion(body.expected_status_version),
                actor=admin_actor_context(principal),
                idempotency_key=IdempotencyKey(idempotency_key),
                correlation_id=CorrelationId(correlation_id),
            )
        )
        view = application.read_receipt(case_no, receipt_id)
        if view is None:
            raise RuntimeError("external signing receipt missing after commit")
        view["replayed"] = receipt.replayed
        return BaseResponse(data=_public_receipt(view))

    return _call(action, correlation_id)


class ContractSigningDateUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_signing_date: date | None = None
    sync_deposit_due_date: bool = True


class ContractSigningDateStateView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    order_status: str
    planned_start_date: date | None
    planned_end_date: date | None
    service_days: int | None
    contract_signing_date: date | None
    deposit_due_date: date | None
    deposit_due_date_frozen: bool
    deposit_freeze_reason: str | None
    deposit_settled: bool
    is_archived: bool
    deposit_line_reminder_sent: bool
    default_sync_deposit_due_date: bool


class ContractSigningDateUpdateResultView(ContractSigningDateStateView):
    deposit_due_date_updated: bool
    cancelled_line_reminder_count: int


class SignedArchiveVersionView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_number: int = Field(ge=1)
    file_id: str = Field(pattern=r"^cf_[0-9a-f]{32}$")
    filename: str = Field(min_length=1, max_length=255)
    return_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    signing_date_snapshot: str | None = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    note: str | None = Field(max_length=500)
    uploaded_by: str
    uploaded_at: str
    is_latest: bool


class SignedArchiveVersionAppendView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(pattern=r"^(client|staff:[1-9][0-9]*)$")
    version: SignedArchiveVersionView
    versions: list[SignedArchiveVersionView] = Field(min_length=1)
    replayed: bool


ContractSigningDateStateResponse = BaseResponse[ContractSigningDateStateView]
ContractSigningDateUpdateResponse = BaseResponse[ContractSigningDateUpdateResultView]
SignedArchiveVersionAppendResponse = BaseResponse[SignedArchiveVersionAppendView]


@router.get("/{case_no}/contract-external-signing/signing-date")
def query_contract_signing_date(
    response: Response,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
) -> ContractSigningDateStateResponse:
    response.headers["Cache-Control"] = "no-store"

    def action():
        state = application.signing_dates.query(case_no)
        return BaseResponse(data=_public_signing_date_state(state))

    return _call(action, "signing-date-query")


@router.put("/{case_no}/contract-external-signing/signing-date")
def update_contract_signing_date(
    body: ContractSigningDateUpdateBody,
    response: Response,
    case_no: str = ApiPath(pattern=_CASE),
    correlation_id: str = Header(default="signing-date-update", alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
) -> ContractSigningDateUpdateResponse:
    response.headers["Cache-Control"] = "no-store"

    def action():
        result = application.signing_dates.update(
            case_no,
            contract_signing_date=body.contract_signing_date,
            sync_deposit_due_date=body.sync_deposit_due_date,
            actor=admin_actor_context(principal),
            correlation_id=CorrelationId(correlation_id),
        )
        return BaseResponse(data=_public_signing_date_update_result(result))

    return _call(action, correlation_id)


@router.get("/{case_no}/contract-external-signing/signed-archive")
def query_signed_archive(
    response: Response,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    response.headers["Cache-Control"] = "no-store"
    return _call(lambda: BaseResponse(data=application.final_documents.signed_archive_status(case_no)), "signed-archive")


SignedArchiveResultResponse = BaseResponse[Annotated[SignedArchiveResult, Field(discriminator="state")]]


@router.get("/{case_no}/contract-external-signing/signed-archive/result")
def query_signed_archive_result(
    response: Response,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
) -> SignedArchiveResultResponse:
    response.headers["Cache-Control"] = "no-store"
    return _call(
        lambda: SignedArchiveResultResponse(
            data=application.final_documents.signed_archive_result(case_no, IdempotencyKey(idempotency_key)),
        ),
        "signed-archive-result",
    )


@router.post("/{case_no}/contract-external-signing/signed-archive")
def archive_signed_contract(
    case_no: str = ApiPath(pattern=_CASE),
    client: UploadFile = File(),
    staff: list[UploadFile] = File(default_factory=list),
    staff_segment_ids: list[int] = Form(default_factory=list),
    expected_rematch_event_id: int | None = Form(None, ge=1),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        if len(staff) != len(staff_segment_ids):
            raise ValueError("請將每份月嫂契約放入對應欄位。")
        files = []
        for target, file in [("client", client), *(
            (f"staff:{segment}", upload)
            for segment, upload in sorted(zip(staff_segment_ids, staff), key=lambda pair: pair[0])
        )]:
            filename = Path(file.filename or "").name
            content = file.file.read(_MAX_PDF_BYTES + 1)
            if (not filename.lower().endswith(".pdf") or file.content_type != "application/pdf"
                    or not content.startswith(b"%PDF-") or len(content) > _MAX_PDF_BYTES):
                raise ValueError("請上傳 PDF 檔案，每份上限 20 MB。")
            files.append((target, filename, content))
        result = application.final_documents.archive_signed_files(
            case_no, tuple(files), actor=admin_actor_context(principal),
            idempotency_key=IdempotencyKey(idempotency_key), correlation_id=CorrelationId(correlation_id),
            expected_rematch_event_id=expected_rematch_event_id,
        )
        return BaseResponse(data=result)

    return _call(action, correlation_id)


@router.post("/{case_no}/contract-external-signing/signed-archive/versions")
def append_signed_archive_version(
    case_no: str = ApiPath(pattern=_CASE),
    target: str = Form(pattern=r"^(client|staff:[1-9][0-9]*)$"),
    document: UploadFile = File(),
    return_date: date = Form(),
    note: str | None = Form(default=None, max_length=500),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
) -> SignedArchiveVersionAppendResponse:
    def action():
        filename = Path(document.filename or "").name
        content = document.file.read(_MAX_PDF_BYTES + 1)
        if (
            not filename.lower().endswith(".pdf")
            or document.content_type != "application/pdf"
            or not content.startswith(b"%PDF-")
            or len(content) > _MAX_PDF_BYTES
        ):
            raise ValueError("請上傳 PDF 檔案，每份上限 20 MB。")
        result = application.final_documents.append_signed_archive_version(
            case_no,
            target,
            filename,
            content,
            return_date=return_date,
            note=note,
            actor=admin_actor_context(principal),
            idempotency_key=IdempotencyKey(idempotency_key),
            correlation_id=CorrelationId(correlation_id),
        )
        return BaseResponse(data=SignedArchiveVersionAppendView.model_validate(result).model_dump(mode="json"))

    return _call(action, correlation_id)


@router.get("/{case_no}/contract-external-signing/signed-archive/download/{file_id}")
def download_signed_archive_file(
    case_no: str = ApiPath(pattern=_CASE),
    file_id: str = ApiPath(pattern=r"^cf_[0-9a-f]{32}$"),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        application.final_documents.require_signed_archive_download_authorized(case_no, file_id)
        content = application.controlled_files.download(file_id)
        return Response(
            content=content.content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(content.filename, safe=""),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return _call(action, "signed-archive-download")


@router.post("/{case_no}/contract-external-signing/final-document/staging")
def stage_final_document(
    case_no: str = ApiPath(pattern=_CASE),
    document: UploadFile = File(),
    session_id: str = Form(pattern=_SESSION),
    expected_status_version: int = Form(ge=1),
    scope: Literal["client", "staff"] = Form(),
    document_version_id: int = Form(ge=1),
    matching_segment_id: int | None = Form(default=None, ge=1),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        target = SignedDocumentTargetBody(scope=scope, matching_segment_id=matching_segment_id, document_version_id=document_version_id).target()
        current = _require_facts(application, case_no)
        if current.session_id != session_id:
            raise FinalDocumentWorkflowError("external_signing_session_superseded")
        application.final_documents.validate_target(case_no, session_id, ExpectedVersion(expected_status_version), target)
        content = document.file.read(_MAX_PDF_BYTES + 1)
        filename = Path(document.filename or "").name
        if (
            not filename.lower().endswith(".pdf")
            or document.content_type != "application/pdf"
            or not content.startswith(b"%PDF-")
            or not content.rstrip().endswith(b"%%EOF")
            or len(content) > _MAX_PDF_BYTES
        ):
            raise ValueError("final signed contract must be a valid PDF")
        result = application.controlled_files.stage(
            StageControlledFile(
                owner=ControlledFileOwner.CONTRACT_SIGNING,
                purpose=ControlledFilePurpose.FINAL_SIGNED_CONTRACT,
                subject_reference=case_no,
                object_key=signed_contract_object_key(session_id, target),
                logical_folder=f"contract-signing/{case_no}",
                filename=filename,
                mime_type="application/pdf",
                content=content,
                idempotency_key=IdempotencyKey(idempotency_key),
                actor=admin_actor_context(principal),
                correlation_id=CorrelationId(correlation_id),
            )
        )
        return BaseResponse(data={
            "staging_id": result.staging_id,
            "filename": result.filename,
            "mime_type": result.mime_type,
            "size_bytes": result.size_bytes,
            "expires_at": result.expires_at,
            "scope": target.scope, "matching_segment_id": target.matching_segment_id,
            "document_version_id": target.document_version_id,
            "expected_staging_version": 1,
        })

    return _call(action, correlation_id)


def _require_testing_skip(correlation_id: str) -> None:
    if not testing_signing_skip_allowed():
        raise typed_http_error(403, "forbidden", "contract_testing_skip_unavailable",
                               "只有本機測試環境可跳過簽署文件回收。", correlation_id)


def _testing_placeholder_pdf() -> bytes:
    """A valid one-page fixture, visibly distinct from a signed contract."""
    text = b"BT /F1 20 Tf 50 760 Td (TEST ONLY - NOT A SIGNED CONTRACT) Tj 0 -40 Td (Manual testing skip of signed document collection.) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(text)).encode() + b" >>\nstream\n" + text + b"\nendstream",
    ]
    content = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(content))
        content += str(number).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    xref = len(content)
    content += b"xref\n0 6\n0000000000 65535 f \n"
    content += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    return content + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


@router.post("/{case_no}/contract-external-signing/final-document/testing-skip")
def prepare_testing_skip(
    body: SigningSessionVersionBody,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    _require_testing_skip(correlation_id)

    def action():
        facts = _require_return_session(application, case_no, body.session_id)
        if facts.client_document_version_id is None:
            raise FinalDocumentWorkflowError("final_signed_contract_documents_incomplete")
        targets = [SignedContractDocumentTarget("client", None, facts.client_document_version_id)]
        targets.extend(SignedContractDocumentTarget("staff", row.matching_segment_id, row.document_version_id) for row in facts.staff_targets)
        documents = []
        for target in targets:
            lane = "client" if target.scope == "client" else f"staff-{target.matching_segment_id}"
            filename = f"TEST-ONLY-{lane}-v{target.document_version_id}.pdf"
            with BytesIO(_testing_placeholder_pdf()) as stream:
                staged = stage_final_document(
                    case_no=case_no, document=UploadFile(stream, filename=filename, headers=Headers({"content-type": "application/pdf"})),
                    session_id=body.session_id, expected_status_version=body.expected_status_version,
                    scope=target.scope, document_version_id=target.document_version_id,
                    matching_segment_id=target.matching_segment_id,
                    idempotency_key="contract-test-stage:" + hashlib.sha256(f"{idempotency_key}:{lane}".encode()).hexdigest(),
                    correlation_id=correlation_id, principal=principal, application=application,
                ).data
            documents.append(SignedDocumentUploadBody.model_validate({key: staged[key] for key in ("scope", "matching_segment_id", "document_version_id", "staging_id", "expected_staging_version")}))
        return preview_final_document(FinalPreviewBody(session_id=body.session_id, expected_status_version=body.expected_status_version, documents=documents), case_no, principal, application)

    return _call(action, correlation_id)


@router.get("/{case_no}/contract-external-signing/final-document/returns")
def query_signed_document_returns(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        facts = _require_facts(application, case_no)
        documents = application.final_documents.staged_documents(case_no, facts.session_id, ExpectedVersion(facts.status_version))
        return BaseResponse(data={"case_no": case_no, "session_id": facts.session_id,
                                  "status_version": facts.status_version,
                                  "documents": [_public_signed_document_preview(row) for row in documents]})
    return _call(action, "query")


@router.post("/{case_no}/contract-external-signing/final-document/document-preview")
def preview_signed_document(
    body: SignedDocumentPreviewBody,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        _require_return_session(application, case_no, body.session_id)
        result = application.final_documents.preview_document(
            case_no, body.session_id, ExpectedVersion(body.expected_status_version),
            _signed_document_upload(case_no, body.session_id, body),
        )
        return BaseResponse(data=_public_signed_document_preview(result))
    return _call(action, "preview")


@router.post("/{case_no}/contract-external-signing/final-document/preview")
def preview_final_document(
    body: FinalPreviewBody,
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        _require_return_session(application, case_no, body.session_id)
        result = application.final_documents.preview(_final_preview_request(case_no, body))
        return BaseResponse(data={
            "preview_token": result.preview_token,
            "session_id": body.session_id,
            "expected_status_version": result.expected_status_version,
            "documents": [_public_signed_document_preview(row) for row in result.documents],
            "blockers": list(result.blockers), "can_apply": not result.blockers,
        })
    return _call(action, "preview")


@router.post("/{case_no}/contract-external-signing/final-document/apply")
def apply_final_document(
    body: FinalApplyBody,
    case_no: str = ApiPath(pattern=_CASE),
    idempotency_key: str = Header(alias="Idempotency-Key", pattern=_IDEMPOTENCY),
    receipt_id: str = Header(alias="X-Receipt-ID", pattern=_RECEIPT),
    correlation_id: str = Header(alias="X-Correlation-ID", pattern=_CORRELATION),
    principal: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    _require_receipt_identity(idempotency_key, receipt_id, correlation_id)
    if body.testing_skip_confirmed:
        _require_testing_skip(correlation_id)

    def action():
        # An already committed exact command remains replayable even after the session advances.
        receipt = application.final_documents.apply(
            ApplyFinalSignedContractUpload(
                _final_preview_request(case_no, body), body.preview_token,
                IdempotencyKey(idempotency_key), admin_actor_context(principal),
                "測試用：手動跳過簽署文件回收，使用 TEST ONLY 占位文件；未驗證真實簽署。" if body.testing_skip_confirmed else "已分別核對客戶服務契約與所有月嫂委任契約的完整簽署。", CorrelationId(correlation_id),
                testing_skip_confirmed=body.testing_skip_confirmed,
            )
        )
        view = application.read_receipt(case_no, receipt_id)
        if view is None:
            raise RuntimeError("external signing receipt missing after commit")
        view["replayed"] = receipt.replayed
        return BaseResponse(data=_public_receipt(view))

    return _call(action, correlation_id)


@router.get("/{case_no}/contract-external-signing/receipts/{receipt_id}")
def read_receipt(
    case_no: str = ApiPath(pattern=_CASE),
    receipt_id: str = ApiPath(pattern=_RECEIPT),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    result = application.read_receipt(case_no, receipt_id)
    if result is None:
        raise typed_http_error(404, "not_found", "external_signing_receipt_not_found", "找不到命令收據。", "receipt")
    return BaseResponse(data=_public_receipt(result))


@router.get("/{case_no}/contract-external-signing/final-document/readback")
def readback_final_document(
    case_no: str = ApiPath(pattern=_CASE),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        facts = _require_facts(application, case_no)
        result = application.final_documents.readback(case_no)
        return BaseResponse(data={
            "case_no": result.case_no,
            "session_id": facts.session_id,
            "final_document_id": result.final_document_id,
            "controlled_file_id": result.file_id,
            "version_number": result.version,
            "filename": result.filename,
            "mime_type": result.mime_type,
            "size_bytes": result.size_bytes,
            "status": result.status,
            "integrity_verified": True,
            "applied_at": result.applied_at,
            "documents": [_public_signed_document_readback(row) for row in application.final_documents.readback_documents(case_no)],
        })

    return _call(action, "readback")


def _require_facts(application, case_no):
    facts = application.load_facts(case_no)
    if facts is None:
        application.reports.query_case(case_no)
        raise AssertionError("query_case must return or raise")
    return facts


def _public_query(value: Mapping[str, Any]) -> dict[str, Any]:
    reminder = value.get("signing_reminder")
    value = {**value, "signing_reminder": None if reminder is None else _public_reminder(reminder),
             "testing_skip_allowed": testing_signing_skip_allowed()}
    if value.get("state") == "preparing":
        return ContractPreparationQueryView.model_validate(value).model_dump(mode="json")
    return ExternalSigningQueryView.model_validate(value).model_dump(mode="json")


def _public_reminder(receipt):
    return SigningReminderView.model_validate({
        "receipt_id": receipt.receipt_id, "session_id": receipt.session_id,
        "status_version": receipt.status_version, "replayed": receipt.replayed,
        "manual_notification_targets": [{"scope": target.scope.value, "subject_reference": target.subject_reference} for target in receipt.manual_notification_targets],
    }).model_dump(mode="json")


def _public_full_preview(value) -> dict[str, Any]:
    payload = {
        "case_no": value.case_no,
        "scope": value.scope.value,
        "assignment_id": value.assignment_id,
        "template_key": value.template_key,
        "template_version": value.template_version,
        "owner_fingerprints": dict(value.owner_fingerprints),
        "field_values": dict(value.field_values),
        "field_states": dict(value.field_states),
        "field_labels": dict(value.field_labels),
        "field_keys": dict(value.field_keys),
        "warnings": list(value.warnings),
        "blockers": list(value.blockers),
        "preview_fingerprint": value.preview_fingerprint.value,
        "ready_to_print": value.ready_to_print,
    }
    return FullContractPreviewView.model_validate(payload).model_dump(mode="json")

def _public_signing_date_state(value) -> dict[str, Any]:
    return ContractSigningDateStateView.model_validate({
        "case_no": value.case_no,
        "order_status": value.order_status,
        "planned_start_date": value.planned_start_date,
        "planned_end_date": value.planned_end_date,
        "service_days": value.service_days,
        "contract_signing_date": value.contract_signing_date,
        "deposit_due_date": value.deposit_due_date,
        "deposit_due_date_frozen": value.deposit_due_date_frozen,
        "deposit_freeze_reason": value.deposit_freeze_reason,
        "deposit_settled": value.deposit_settled,
        "is_archived": value.is_archived,
        "deposit_line_reminder_sent": value.deposit_line_reminder_sent,
        "default_sync_deposit_due_date": value.default_sync_deposit_due_date,
    }).model_dump(mode="json")


def _public_signing_date_update_result(result) -> dict[str, Any]:
    payload = _public_signing_date_state(result.state)
    payload["deposit_due_date_updated"] = result.deposit_due_date_updated
    payload["cancelled_line_reminder_count"] = result.cancelled_line_reminder_count
    return ContractSigningDateUpdateResultView.model_validate(payload).model_dump(mode="json")


def _public_receipt(value: Mapping[str, Any]) -> dict[str, Any]:
    return ExternalSigningReceiptView.model_validate(value).model_dump(mode="json")


def _legacy_preview_request(
    case_no: str, body: LegacyRecoveryPreviewBody
) -> PreviewLegacyManualRecoveryReport:
    return PreviewLegacyManualRecoveryReport(
        case_no=case_no,
        scope=body.scope,
        matching_segment_id=body.matching_segment_id,
        legacy_document_version_id=body.legacy_document_version_id,
        signing_event_id=body.signing_event_id,
        command_receipt_id=body.command_receipt_id,
        confirmation_method=body.confirmation_method,
        reason=body.reason.strip(),
    )


def _public_legacy_recovery_query(value) -> dict[str, Any]:
    payload = {
        "case_no": value.case_no,
        "session_id": value.session_id,
        "matching_plan_id": value.matching_plan_id,
        "current_document_set_sha256": value.current_document_set_sha256,
        "commitment_id": value.commitment_id,
        "state": value.state.value,
        "status_version": value.status_version,
        "targets": [
            {
                "scope": target.scope.value,
                "matching_segment_id": target.matching_segment_id,
                "target_subject_reference": target.target_subject_reference,
                "current_document_version_id": target.current_document_version_id,
                "reported": target.reported,
                "legacy_document_version_id": target.legacy_document_version_id,
                "signing_event_id": target.signing_event_id,
                "command_receipt_id": target.command_receipt_id,
                "legacy_media_sha256": target.legacy_media_sha256,
            }
            for target in value.targets
        ],
    }
    return LegacyRecoveryQueryView.model_validate(payload).model_dump(mode="json")


def _public_legacy_recovery_preview(value) -> dict[str, Any]:
    payload = {
        "preview_fingerprint": value.preview_fingerprint.value,
        "session_id": value.session_id,
        "expected_status_version": value.expected_status_version,
        "scope": value.scope.value,
        "matching_segment_id": value.matching_segment_id,
        "current_document_version_id": value.current_document_version_id,
        "current_document_set_sha256": value.current_document_set_sha256,
        "current_commitment_id": value.current_commitment_id,
        "legacy_media_sha256": value.legacy_media_sha256,
        "blockers": list(value.blockers),
        "can_apply": value.can_apply,
    }
    return LegacyRecoveryPreviewView.model_validate(payload).model_dump(mode="json")


def _attestation(body: CompletionReportBody, receipt_id: str) -> ManualAttestationEvidence:
    evidence = f"manual-evidence:{receipt_id}"
    return ManualAttestationEvidence(
        body.confirmation_method,
        body.reason.strip(),
        evidence,
        hashlib.sha256(evidence.encode("utf-8")).hexdigest(),
    )


def _payload_hash(body: BaseModel, case_no: str, segment_id: int | None) -> str:
    payload = {"case_no": case_no, "segment_id": segment_id, **body.model_dump(mode="json")}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _require_return_session(application, case_no, session_id):
    facts = _require_facts(application, case_no)
    if facts.session_id != session_id:
        raise FinalDocumentWorkflowError("external_signing_session_superseded")
    return facts


def _signed_document_upload(case_no, session_id, body):
    target = body.target()
    return SignedContractDocumentUpload(
        target, signed_contract_intent(case_no, session_id, target, body.staging_id),
        ExpectedVersion(body.expected_staging_version),
    )


def _final_preview_request(case_no, body):
    return PreviewFinalSignedContractUpload(
        body.session_id, case_no, ExpectedVersion(body.expected_status_version),
        tuple(_signed_document_upload(case_no, body.session_id, row) for row in body.documents),
    )


def _public_signed_document_preview(row):
    return {"scope": row.target.scope, "matching_segment_id": row.target.matching_segment_id,
            "document_version_id": row.target.document_version_id,
            "staging_id": row.staging_id, "expected_staging_version": row.expected_staging_version,
            "filename": row.filename, "mime_type": row.mime_type, "size_bytes": row.size_bytes,
            "blockers": list(row.blockers), "can_apply": not row.blockers}


def _public_signed_document_readback(row):
    return {"scope": row.target.scope, "matching_segment_id": row.target.matching_segment_id,
            "document_version_id": row.target.document_version_id, "controlled_file_id": row.file_id,
            "version_number": row.version, "filename": row.filename,
            "mime_type": row.mime_type, "size_bytes": row.size_bytes}


@router.get("/{case_no}/contract-external-signing/final-document/download/{file_id}")
def download_signed_document(
    case_no: str = ApiPath(pattern=_CASE), file_id: str = ApiPath(pattern=r"^cf_[0-9a-f]{32}$"),
    _: AdminPrincipal = Depends(require_persisted_admin),
    application: ContractExternalSigningApplication = Depends(_application),
):
    def action():
        result = application.final_documents.readback(case_no)
        members = application.final_documents.readback_documents(case_no)
        authorized = {row.file_id for row in members} if members else {result.file_id}
        if file_id not in authorized:
            raise FinalDocumentWorkflowError("final_contract_document_not_found", category="not_found")
        content = application.controlled_files.download(file_id)
        return Response(content=content.content, media_type="application/pdf", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(content.filename, safe=""),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })
    return _call(action, "download")


def _require_receipt_identity(idempotency_key: str, receipt_id: str, correlation_id: str) -> None:
    suffix = idempotency_key.rsplit(":", 1)[-1]
    expected = f"cesr_{suffix}" if re.fullmatch(r"[0-9a-f]{32}", suffix) else None
    if expected != receipt_id:
        raise typed_http_error(422, "validation", "external_signing_receipt_identity_mismatch", "Receipt identity 與命令識別不一致。", correlation_id)


def _call(action, correlation_id: str):
    try:
        return action()
    except HTTPException:
        raise
    except ContractRendererError as error:
        raise typed_http_error(503 if error.retryable else 409, 'unavailable' if error.retryable else 'domain_blocked', error.code, str(error), correlation_id, retryable=error.retryable) from error
    except ContractCompletionWorkflowError as error:
        typed = error.error
        raise typed_http_error(409, str(typed.category), typed.code, typed.message, correlation_id, retryable=typed.retryable) from error
    except (ExternalSigningTypedError, ExternalSigningRuleError, FinalDocumentWorkflowError, FullContractPreviewError) as error:
        category = getattr(error, "category", "conflict")
        if isinstance(error, FinalDocumentWorkflowError) and error.code == SIGNED_ARCHIVE_SUPERSEDED:
            gone = typed_http_error(410, category, error.code, "原簽回歸檔已因開始重配撤回。", correlation_id)
            gone.headers = {"Cache-Control": "no-store"}
            raise gone from error
        status = 404 if getattr(error, "not_found", False) or category == "not_found" else 409
        raise typed_http_error(status, category, str(getattr(error, "code", "external_signing_conflict")), str(error), correlation_id, retryable=getattr(error, "retryable", False)) from error
    except UnsignedContractPdfError as error:
        status = 404 if error.category == "not_found" else 503 if error.retryable else 409
        raise typed_http_error(status, error.category, error.code, str(error), correlation_id, retryable=error.retryable) from error
    except (ControlledFileWorkflowError, ControlledFileStorageError) as error:
        raise typed_http_error(503 if getattr(error, "retryable", False) else 409, "unavailable" if getattr(error, "retryable", False) else "conflict", getattr(error, "code", "controlled_file_error"), str(error), correlation_id, retryable=getattr(error, "retryable", False)) from error
    except (TypeError, ValueError) as error:
        raise typed_http_error(422, "validation", "contract_external_signing_input_invalid", str(error), correlation_id) from error


__all__ = ["router"]
