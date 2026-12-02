"""Verified LIFF APIs for caregiver orders, schedules, payouts and availability."""

from __future__ import annotations

import os
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from api.error_contracts import typed_http_error
from api.dependencies.line_identity import get_liff_token_verifier
from api.dependencies.staff_availability import StaffAvailabilityApplication, get_staff_availability_application
from api.routes.staff_availability import (
    call_staff_availability,
    staff_availability_block_payload,
    staff_availability_preview_payload,
    staff_availability_receipt_payload,
)
from api.schemas.base import BaseResponse
from api.schemas.line_staff_self_service import (
    StaffAvailabilityLiffApplyBody,
    StaffAvailabilityLiffPage,
    StaffAvailabilityLiffPreviewBody,
    StaffAvailabilityLiffQueryBody,
    StaffLiffRequest,
    StaffOrderPageView,
    StaffOrderSearchRequest,
    StaffPayoutPageView,
    StaffScheduleView,
)
from api.schemas.staff_availability import (
    StaffAvailabilityPreviewView,
    StaffAvailabilityReceiptView,
    StaffUnavailabilityBlockView,
)
from subsystems.staff_payables.staff_payout_self_service_query import (
    StaffPayoutSelfServiceQuery,
)
from domains.line.identities import LineUserId
from domains.line.identity_flow import (
    LineIdentityFlowId,
    LineIdentityFlowPurpose,
    validate_identity_flow,
)
from domains.scheduling.staff_availability import (
    StaffAvailabilityAction,
    StaffAvailabilityBlockStatus,
    StaffAvailabilityIntent,
)
from infrastructure.line.liff_token_verifier import (
    InvalidLiffTokenError,
    LiffVerificationUnavailableError,
)
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.mysql_adapter import get_connection
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.scheduling import staff_monthly_calendar_query as _staff_monthly_calendar_query
from subsystems.scheduling.staff_availability_workflow import (
    StaffAvailabilityApplyRequest,
    StaffAvailabilityPreviewRequest,
    StaffAvailabilityRecordsQuery,
)
from subsystems.scheduling.staff_monthly_calendar_query import get_staff_monthly_calendar_schedule


_staff_monthly_calendar_query.get_connection = get_connection


router = APIRouter(prefix="/api/v1/line/staff-self-service", tags=["LINE Staff Self Service"])


@router.post("/orders", response_model=BaseResponse[StaffOrderPageView])
def order_search(payload: StaffOrderSearchRequest):
    line_user_id = _verified_line_user_id(payload)
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_staff(unit_of_work.customer_service.staff_subject(line_user_id.value))
        items = unit_of_work.customer_service.staff_orders(
            int(staff["staff_id"]),
            payload.keyword.strip(),
            closure_filter=payload.closure_filter,
        )
    return BaseResponse(data={"staff_id": int(staff["staff_id"]), "staff_name": staff["staff_name"], "items": items})


@router.post("/schedule", response_model=BaseResponse[StaffScheduleView])
def monthly_schedule(
    payload: StaffLiffRequest,
    year: int = Query(ge=1900, le=2100),
    month: int = Query(ge=1, le=12),
):
    line_user_id = _verified_line_user_id(payload)
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_staff(unit_of_work.customer_service.staff_subject(line_user_id.value))
    schedule = get_staff_monthly_calendar_schedule(
        int(staff["staff_id"]), year, month, include_historical_reservations=False,
    )
    return BaseResponse(data={**schedule, "staff_name": staff["staff_name"]})


@router.post("/availability-blocks/query", response_model=BaseResponse[StaffAvailabilityLiffPage])
def query_own_availability_blocks(
    payload: StaffAvailabilityLiffQueryBody,
    application: StaffAvailabilityApplication = Depends(get_staff_availability_application),
):
    staff_id = _availability_staff_id(payload.line_id_token)

    def query_page():
        records = application.query_records(StaffAvailabilityRecordsQuery(staff_id, payload.after_id, payload.limit))
        return BaseResponse(data=StaffAvailabilityLiffPage(
            staff_id=staff_id,
            items=[
                StaffUnavailabilityBlockView.model_validate(staff_availability_block_payload(block))
                for block in records
                if block.status is StaffAvailabilityBlockStatus.EFFECTIVE
            ],
            next_after_id=records[-1].block_id if len(records) == payload.limit else None,
        ))

    return call_staff_availability(query_page, CorrelationId("line-staff-availability:query"))


@router.post("/availability-blocks/preview", response_model=BaseResponse[StaffAvailabilityPreviewView])
def preview_own_availability_block(
    payload: StaffAvailabilityLiffPreviewBody,
    application: StaffAvailabilityApplication = Depends(get_staff_availability_application),
):
    staff_id = _availability_staff_id(payload.line_id_token)
    return call_staff_availability(
        lambda: BaseResponse(data=staff_availability_preview_payload(
            application.preview(StaffAvailabilityPreviewRequest(_availability_intent(staff_id, payload)))
        )),
        CorrelationId("line-staff-availability:preview"),
    )


@router.post("/availability-blocks/apply", response_model=BaseResponse[StaffAvailabilityReceiptView])
def apply_own_availability_block(
    payload: StaffAvailabilityLiffApplyBody,
    application: StaffAvailabilityApplication = Depends(get_staff_availability_application),
):
    staff_id = _availability_staff_id(payload.line_id_token)
    key = IdempotencyKey(str(payload.idempotency_key))
    correlation = CorrelationId(f"line-staff-availability:{key.value}")

    def apply():
        receipt = application.apply(StaffAvailabilityApplyRequest(
            _availability_intent(staff_id, payload),
            ExpectedVersion(payload.expected_version),
            PreviewFingerprint(payload.preview_fingerprint),
            key,
            ActorContext(f"line-staff:{staff_id}"),
            correlation,
        ))
        return BaseResponse(data=staff_availability_receipt_payload(receipt))

    return call_staff_availability(apply, correlation)


def _availability_staff_id(token: str) -> int:
    line_user_id = _verify_liff_token(token)
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_staff(unit_of_work.customer_service.staff_subject(line_user_id.value))
    return int(staff["staff_id"])


def _availability_intent(staff_id: int, payload: StaffAvailabilityLiffPreviewBody) -> StaffAvailabilityIntent:
    return StaffAvailabilityIntent(
        StaffAvailabilityAction.CREATE_LONG_LEAVE,
        staff_id,
        payload.reason.strip(),
        payload.start_date,
        payload.end_date,
    )


@router.post("/payouts", response_model=BaseResponse[StaffPayoutPageView])
def monthly_payouts(
    payload: StaffLiffRequest,
    year: int = Query(ge=1900, le=2100),
    month: int = Query(ge=1, le=12),
):
    line_user_id = _verified_line_user_id(payload)
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_staff(unit_of_work.customer_service.staff_subject(line_user_id.value))
        payout_query = StaffPayoutSelfServiceQuery(
            unit_of_work.staff_payout_self_service
        )
        items = payout_query.query(int(staff["staff_id"]), year, month)
        unscheduled_items = payout_query.query_unscheduled(int(staff["staff_id"]))
    return BaseResponse(
        data=StaffPayoutPageView(
            staff_id=int(staff["staff_id"]),
            staff_name=staff["staff_name"],
            year=year,
            month=month,
            items=list(items),
            unscheduled_items=list(unscheduled_items),
        )
    )


def _required_staff(staff):
    if not staff:
        raise typed_http_error(
            403,
            "forbidden",
            "line_staff_binding_not_found",
            "此 LINE 帳號尚未綁定月嫂身分，請聯絡工會人員確認。",
            "line-staff-self-service:binding",
        )
    return staff


def _verified_line_user_id(payload) -> LineUserId:
    token = payload.line_id_token.strip()
    if token:
        return _verify_liff_token(token)
    flow_id = payload.flow_id.strip()
    if flow_id:
        return _verified_staff_self_service_flow(flow_id)
    fallback = payload.development_line_user_id.strip()
    if fallback and _development_fallback_enabled():
        return LineUserId(fallback)
    raise typed_http_error(
        401,
        "forbidden",
        "liff_token_required",
        "缺少有效的 LINE 登入狀態，請重新從 LINE 開啟此頁。",
        "line-staff-self-service:liff-token-required",
    )


def _verify_liff_token(token: str) -> LineUserId:
    try:
        return get_liff_token_verifier().verify(token).line_user_id
    except InvalidLiffTokenError as error:
        raise typed_http_error(
            401,
            "forbidden",
            "liff_token_invalid",
            "LINE 登入狀態已失效或與此 LIFF 不一致，請重新登入 LINE。",
            "line-staff-self-service:liff-token-invalid",
        ) from error
    except LiffVerificationUnavailableError as error:
        raise typed_http_error(
            503,
            "unavailable",
            "liff_verification_unavailable",
            "LINE 身分驗證服務暫時無法連線，請稍後再試。",
            "line-staff-self-service:liff-verification-unavailable",
            retryable=True,
        ) from error


def _verified_staff_self_service_flow(flow_id: str) -> LineUserId:
    with open_line_unit_of_work() as unit_of_work:
        snapshot = unit_of_work.identity_flows.get(LineIdentityFlowId(flow_id))
    if snapshot is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "line_flow_not_found", "message": "此操作連結已逾期失效或不存在，請返回案件群組重新點選小幫手選單【雙方合意延期】。"},
        )
    try:
        validate_identity_flow(
            snapshot,
            purpose=LineIdentityFlowPurpose.STAFF_SELF_SERVICE,
            line_user_id=snapshot.line_user_id,
            now=datetime.now(UTC),
        )
    except ValueError as error:
        raise HTTPException(
            status_code=401,
            detail={"code": "line_flow_invalid", "message": "此操作連結已逾期失效（安全有效時間為 15 分鐘），請返回案件群組重新點選小幫手選單【雙方合意延期】。"},
        ) from error
    return snapshot.line_user_id


def _development_fallback_enabled():
    environment = os.getenv("APP_ENV", "development").strip().lower()
    required = os.getenv("LIFF_REQUIRE_ID_TOKEN", "true").strip().lower()
    return environment in {"development", "dev", "local", "test"} and required in {"0", "false", "no", "off"}


__all__ = ["router"]


from dataclasses import asdict
from api.dependencies.service_start import get_service_start_application
from api.schemas.service_start import StaffServiceStartSubmission, ServiceStartView
from domains.scheduling.service_start import ServiceStartSubmission, ServiceStartDecision
from api.routes.service_start import call as _service_start_call


@router.post('/service-start/cases')
def service_start_cases(payload: StaffLiffRequest, app=Depends(get_service_start_application)):
    line_user_id=_verified_line_user_id(payload)
    with open_line_unit_of_work() as unit:
        staff=_required_staff(unit.customer_service.staff_subject(line_user_id.value))
    return BaseResponse(data={'items':[asdict(item) for item in app.staff_cases(int(staff['staff_id']))]})


@router.post('/service-start/submit',response_model=BaseResponse[ServiceStartView])
def submit_service_start(payload: StaffServiceStartSubmission, app=Depends(get_service_start_application)):
    line_user_id=_verified_line_user_id(payload)
    with open_line_unit_of_work() as unit:
        staff=_required_staff(unit.customer_service.staff_subject(line_user_id.value))
    return BaseResponse(data=asdict(_service_start_call(lambda:app.submit(ServiceStartSubmission(
        payload.case_no,int(staff['staff_id']),payload.segment_id,ServiceStartDecision(payload.decision),
        payload.start_date,payload.expected_order_version,payload.idempotency_key,payload.assignment_id)))))


class _StaffStartReadback(StaffLiffRequest):
    request_id:int


@router.post('/service-start/result',response_model=BaseResponse[ServiceStartView])
def service_start_result(payload: _StaffStartReadback, app=Depends(get_service_start_application)):
    line_user_id=_verified_line_user_id(payload)
    with open_line_unit_of_work() as unit:
        staff=_required_staff(unit.customer_service.staff_subject(line_user_id.value))
    return BaseResponse(data=asdict(_service_start_call(lambda:app.repository.view(payload.request_id,staff_id=int(staff['staff_id'])))))
