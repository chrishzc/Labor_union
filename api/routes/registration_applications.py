"""
File: registration_applications.py
Description: 非市民需求申請之內部審核與手動新增非市民新案 API。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from api.dependencies.admin_auth import require_admin, admin_actor_context
from api.dependencies.registration_applications import get_registration_review_application
from api.schemas.base import BaseResponse
from api.error_contracts import typed_http_error
from subsystems.case_import.provisional_registration_types import (
    ProvisionalRegistrationConflictError, ProvisionalRegistrationStorageError,
)
from subsystems.line.identity_application import LineIdentityConflictError
from subsystems.case_import.registration_staging import RegistrationReviewApplication
from shared_kernel.identities import CorrelationId
from subsystems.case_import.case_import_workflow import CaseImportWorkflowError


router = APIRouter(prefix="/api/v1/admin/registration-applications", tags=["非市民申請審核"])


class ApplicationField(BaseModel):
    label: str
    value: str


class ApplicationView(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    registration_id: int = Field(gt=0)
    version: int = Field(gt=0)
    name: str | None
    phone: str | None
    status: Literal["pending", "approving", "approved", "rejected", "expired"]
    submitted_at_utc: datetime
    expires_at_utc: datetime
    approved: bool
    fields: list[ApplicationField]
    registration_kind: Literal["subsidy", "non_citizen"] = "subsidy"
    case_no: str | None = None
    approved_at_utc: str | None = None
    passbook_image_url: str | None = None
    matched_existing_case_no: str | None = None
    matched_existing_client_id: int | None = Field(default=None, gt=0)
    matched_existing_identity_status: str | None = None
    existing_match_warning: str | None = None


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)


class ManualNonCitizenCaseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    beclass_details: dict[str, str | bool | int | float | None] | None = None
    mode: Literal["new"] = "new"
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=8, max_length=20)
    gender: str = "女"
    identity_status: str = "非市民"
    service_start_date: str = Field(description="YYYY-MM-DD")
    service_end_date: str | None = None
    service_days: int = Field(ge=1)
    service_time: str
    service_type: str = "連續服務"
    delivery_type: str = "自然產"
    residence_type: str = "電梯大樓"
    baby_info: str
    city: str | None = None
    address: str | None = None
    due_month: str | None = None
    birth_date: str | None = None
    email: str
    line_id: str | None = None
    notes: str | None = None
    admin_notes: str | None = None
    requires_cooking: bool = False
    refund_bank_code: str
    refund_account_no: str
    holiday_double_pay: Literal["是", "否"] | None = None


class NonCitizenCaseNumberView(BaseModel):
    case_no: str
    virtual_account: str


class ManualNonCitizenCaseReceiptView(NonCitizenCaseNumberView):
    client_id: int
    message: str


def _lookup_existing_matches(snapshots) -> dict[int, dict[str, object]]:
    lookups: list[tuple[int, str, str, str | None]] = []
    for snapshot in snapshots:
        candidate = getattr(snapshot, "candidate", None)
        if candidate is None or snapshot.status != "pending":
            continue
        name = str(candidate.client_payload.get("name") or "").strip()
        phone = str(candidate.client_payload.get("phone") or "").strip()
        if not name and not phone:
            continue
        lookups.append((snapshot.registration_id, name, phone, candidate.line_user_id))
    if not lookups:
        return {}
    try:
        from infrastructure.mysql.mysql_adapter import get_connection
        from infrastructure.mysql.provisional_registration_repository import find_existing_formal_client

        connection = get_connection()
    except Exception:
        return {}
    try:
        matches: dict[int, dict[str, object]] = {}
        with connection.cursor() as cursor:
            for registration_id, name, phone, line_user_id in lookups:
                matched = find_existing_formal_client(
                    cursor,
                    name=name,
                    phone=phone,
                    line_user_id=line_user_id,
                    lock=False,
                )
                if matched is not None:
                    matches[registration_id] = matched
        return matches
    except Exception:
        return {}
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _view(snapshot, existing_match: dict[str, object] | None = None) -> ApplicationView:
    candidate = snapshot.candidate
    matched_case_no = str(existing_match["case_no"]) if existing_match else None
    matched_client_id = int(existing_match["client_id"]) if existing_match else None
    matched_identity_status = (
        str(existing_match["identity_status"]).strip()
        if existing_match and existing_match.get("identity_status")
        else None
    )
    match_warning = (
        f"此人已有市府匯入案件 {matched_case_no}"
        f"（{matched_identity_status or '一般市民'}），核准時將核對既有客戶，請勿重複建立非市民案件。"
        if matched_case_no
        else None
    )
    common = dict(registration_id=snapshot.registration_id, version=snapshot.version,
        status=snapshot.status, submitted_at_utc=snapshot.submitted_at_utc.isoformat(),
        expires_at_utc=snapshot.expires_at_utc.isoformat(),
        registration_kind=snapshot.registration_kind, case_no=snapshot.case_no,
        approved=snapshot.status == 'approved',
        approved_at_utc=snapshot.approved_at_utc.isoformat() if snapshot.approved_at_utc else None,
        matched_existing_case_no=matched_case_no,
        matched_existing_client_id=matched_client_id,
        matched_existing_identity_status=matched_identity_status,
        existing_match_warning=match_warning)
    if candidate is None:
        return ApplicationView(**common, name=None, phone=None, fields=[])
    labels = {"name": "姓名", "phone": "電話", "address": "服務地址", "city": "縣市",
              "service_days": "需求天數", "due_month": "預計日期", "gender": "性別",
              "email": "電子郵件", "birth_date": "生日", "tel": "市話", "ext": "分機", "zip_code": "郵遞區號"}
    values = {**candidate.client_payload, **{key: value for key, value in candidate.beclass_payload.items() if key != "survey_details"}}
    values.pop("line_user_id", None)
    values.update({key: value for key, value in candidate.beclass_payload["survey_details"].items() if not key.startswith("_")})
    fields = [ApplicationField(label=labels.get(key, key), value=("未填寫" if value is None else
              json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)))
              for key, value in values.items()]
    meta = candidate.beclass_payload["survey_details"].get("_liff_meta", {})
    passbook_url = (
        f"/api/v1/admin/registration-applications/{snapshot.registration_id}/passbook-image"
        if isinstance(meta, dict) and meta.get("passbook_image_id")
        else None
    )
    return ApplicationView(**common, name=str(candidate.client_payload["name"]),
                           phone=str(candidate.client_payload["phone"]), fields=fields,
                           passbook_image_url=passbook_url)



def _translate(operation):
    try:
        return operation()
    except ProvisionalRegistrationConflictError as error:
        reason = str(error)
        if reason.startswith("existing_citizen_case_conflict:"):
            case_no = reason.split(":", 1)[1]
            raise typed_http_error(
                409, "conflict", "existing_citizen_case_conflict",
                f"此人已有市府匯入案件 {case_no}，請勿以非市民身分重複建案。", uuid4().hex,
            ) from None
        if reason == "registration_existing_client_bound_to_other_line":
            raise typed_http_error(
                409, "conflict", "registration_existing_client_bound_to_other_line",
                "此客戶已綁定其他 LINE 帳號，請先於身分綁定頁面核對。", uuid4().hex,
            ) from None
        raise typed_http_error(409, "conflict", "registration_application_conflict",
            "申請或 LINE 綁定狀態已變更，請重新查詢後確認。", uuid4().hex) from None
    except LineIdentityConflictError as error:
        reason = str(error)
        detail = reason if "已有市府匯入案件" in reason else "申請或 LINE 綁定狀態已變更，請重新查詢後確認。"
        raise typed_http_error(409, "conflict", "registration_application_conflict",
            detail, uuid4().hex) from None
    except ProvisionalRegistrationStorageError:
        raise typed_http_error(503, "unavailable", "registration_application_unavailable",
            "申請資料暫時無法使用，請稍後重試。", uuid4().hex, retryable=True) from None
    except CaseImportWorkflowError as error:
        category = error.error.category.value
        status = {"validation": 422, "domain_blocked": 422, "conflict": 409,
                  "idempotency_mismatch": 409, "forbidden": 403, "not_found": 404,
                  "unavailable": 503, "internal": 500}[category]
        raise typed_http_error(status, category, error.error.code,
            "正式案件建立未完成，請依提示檢查資料後重新查詢。", error.error.correlation_id.value,
            retryable=error.error.retryable) from None


@router.get("", response_model=BaseResponse[list[ApplicationView]])
def pending_applications(response: Response, after_id: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=200),
                         principal=Depends(require_admin),
                         application: RegistrationReviewApplication = Depends(get_registration_review_application)):
    response.headers["Cache-Control"] = "no-store"
    def load():
        snapshots = application.pending_registrations(after_id=after_id, limit=limit)
        matches = _lookup_existing_matches(snapshots)
        return [_view(item, matches.get(item.registration_id)) for item in snapshots]
    return BaseResponse(data=_translate(load))


@router.get("/{registration_id}/passbook-image")
def application_passbook_image(
    registration_id: int,
    principal=Depends(require_admin),
    application: RegistrationReviewApplication = Depends(get_registration_review_application),
):
    del principal
    result = _translate(lambda: application.passbook_image(registration_id))
    if result is None:
        raise typed_http_error(404, "not_found", "passbook_image_not_found", "查無待審存摺封面圖片。", uuid4().hex)
    meta, content = result
    return Response(
        content=content,
        media_type=meta.get("mime_type", "image/jpeg"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{registration_id}", response_model=BaseResponse[ApplicationView])
def application_detail(registration_id: int, response: Response, principal=Depends(require_admin),
                        application: RegistrationReviewApplication = Depends(get_registration_review_application)):
    response.headers["Cache-Control"] = "no-store"
    def load():
        snapshot = application.registration_application(registration_id)
        matches = _lookup_existing_matches((snapshot,))
        return _view(snapshot, matches.get(snapshot.registration_id))
    return BaseResponse(data=_translate(load))


def _approval_message(view: ApplicationView) -> str:
    if view.registration_kind == "non_citizen" and view.case_no:
        return f"非市民申請已核准，已建立正式案件 {view.case_no}。"
    if view.case_no:
        return f"需求申請已核准，已將問卷關聯至案件 {view.case_no}。"
    return "需求申請已核准，已建立客戶與問卷資料（待市府匯入／建案後列入案件清單）。"


@router.post("/{registration_id}/approve", response_model=BaseResponse[ApplicationView])
def approve_application(registration_id: int, body: ApprovalRequest, response: Response, principal=Depends(require_admin),
                         application: RegistrationReviewApplication = Depends(get_registration_review_application)):
    response.headers["Cache-Control"] = "no-store"
    def approve():
        snapshot = application.approve_registration(registration_id, body.expected_version,
            admin_actor_context(principal).actor_id, CorrelationId(f"registration-approval:{registration_id}"))
        if snapshot.status == "approved":
            from api.dependencies.line_runtime import publish_line_wakeup_best_effort
            publish_line_wakeup_best_effort()
        return _view(snapshot)
    result = _translate(approve)
    return BaseResponse(data=result, message=_approval_message(result))


@router.post("/{registration_id}/reject", response_model=BaseResponse[ApplicationView])
def reject_application(registration_id: int, body: ApprovalRequest, response: Response, principal=Depends(require_admin),
                       application: RegistrationReviewApplication = Depends(get_registration_review_application)):
    response.headers["Cache-Control"] = "no-store"
    snapshot = _translate(lambda: application.reject_registration(
        registration_id, body.expected_version, admin_actor_context(principal).actor_id))
    return BaseResponse(data=_view(snapshot), message=("申請已到期，問卷內容已清除。"
        if snapshot.status == "expired" else "非市民申請已拒絕，問卷內容已清除。"))


@router.get("/manual-non-citizen/next-number", response_model=BaseResponse[NonCitizenCaseNumberView])
def get_next_non_citizen_number(principal=Depends(require_admin)):
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.non_citizen_case_number_repository import preview_non_citizen_case_number

    connection = get_connection()
    try:
        case_no, account = preview_non_citizen_case_number(connection, datetime.now(timezone.utc))
        return BaseResponse(data=NonCitizenCaseNumberView(case_no=case_no, virtual_account=account))
    except ProvisionalRegistrationConflictError as exc:
        raise typed_http_error(
            409, "conflict", "non_citizen_case_sequence_exhausted", "本年度可配案號已用完。", uuid4().hex
        ) from exc
    finally:
        connection.close()


@router.post("/manual-non-citizen", response_model=BaseResponse[ManualNonCitizenCaseReceiptView])
def create_manual_non_citizen(
    body: ManualNonCitizenCaseCreateRequest,
    principal=Depends(require_admin),
):
    from infrastructure.mysql.mysql_adapter import get_connection
    from subsystems.case_import.non_citizen_registration_application import (
        create_manual_non_citizen_case, ManualNonCitizenIdempotencyConflict,
    )
    actor = admin_actor_context(principal).actor_id
    connection = get_connection()
    try:
        result = create_manual_non_citizen_case(connection, body.model_dump(), actor)
        return BaseResponse(
            data=ManualNonCitizenCaseReceiptView(**result),
            message=result["message"],
        )
    except ManualNonCitizenIdempotencyConflict as exc:
        raise typed_http_error(
            409, "idempotency_mismatch", "idempotency_mismatch",
            "本次操作識別已用於不同內容，請先核對原建案結果。", uuid4().hex,
        ) from exc
    except ValueError as exc:
        raise typed_http_error(422, "validation", "manual_non_citizen_invalid", str(exc), uuid4().hex) from exc
    except ProvisionalRegistrationConflictError as exc:
        raise typed_http_error(
            409, "conflict", "non_citizen_case_sequence_exhausted", "本年度可配案號已用完。", uuid4().hex
        ) from exc
    except CaseImportWorkflowError as exc:
        raise typed_http_error(
            422, "domain_blocked", exc.error.code, f"建案失敗：{exc.error.message}",
            exc.error.correlation_id.value
        ) from exc
    finally:
        connection.close()
