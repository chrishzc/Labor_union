"""Admin read-only preview APIs mirroring verified caregiver LIFF self-service views."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Response

from api.dependencies.admin_auth import require_admin
from api.dependencies.staff_availability import (
    StaffAvailabilityApplication,
    get_staff_availability_application,
)
from api.dependencies.staff_profile_change import (
    staff_profile_change_application,
    staff_profile_change_staging,
)
from api.error_contracts import typed_http_error
from api.routes.staff_availability import (
    call_staff_availability,
    staff_availability_block_payload,
)
from api.schemas.base import BaseResponse
from api.schemas.line_staff_self_service import (
    StaffAvailabilityLiffPage,
    StaffLiffPreviewContextView,
    StaffOrderPageView,
    StaffPayoutPageView,
    StaffScheduleView,
)
from api.schemas.staff_availability import StaffUnavailabilityBlockView
from domains.scheduling.staff_availability import StaffAvailabilityBlockStatus
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.redis.registration_connection import RegistrationRedisConfigurationError
from infrastructure.redis.staff_profile_change_staging import StaffProfileStagingUnavailable
from shared_kernel.identities import CorrelationId
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.scheduling import staff_monthly_calendar_query as _staff_monthly_calendar_query
from subsystems.scheduling.staff_availability_workflow import StaffAvailabilityRecordsQuery
from subsystems.scheduling.staff_monthly_calendar_query import get_staff_monthly_calendar_schedule
from subsystems.staff_payables.staff_payout_self_service_query import StaffPayoutSelfServiceQuery


_staff_monthly_calendar_query.get_connection = get_connection


router = APIRouter(
    prefix="/api/v1/line/admin/staff-liff-preview",
    tags=["LINE Staff LIFF Preview"],
)


def _required_preview_staff(unit_of_work, staff_id: int) -> dict[str, object]:
    staff = unit_of_work.customer_service.staff_preview_context(staff_id)
    if not staff:
        raise typed_http_error(
            404,
            "not_found",
            "staff_not_found",
            "找不到指定的月嫂資料。",
            "line-staff-liff-preview:staff-not-found",
        )
    return staff


@router.get("/{staff_id}/context", response_model=BaseResponse[StaffLiffPreviewContextView])
def preview_staff_context(
    staff_id: int = Path(..., gt=0),
    _: AdminPrincipal = Depends(require_admin),
):
    """Return read-only caregiver identity & LINE binding diagnostic metadata for admin preview."""
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_preview_staff(unit_of_work, staff_id)
    return BaseResponse(data=StaffLiffPreviewContextView.model_validate(staff))


@router.get("/{staff_id}/schedule", response_model=BaseResponse[StaffScheduleView])
def preview_staff_schedule(
    staff_id: int = Path(..., gt=0),
    year: int = Query(ge=1900, le=2100),
    month: int = Query(ge=1, le=12),
    _: AdminPrincipal = Depends(require_admin),
):
    """Return the exact monthly calendar payload visible to the caregiver in LIFF."""
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_preview_staff(unit_of_work, staff_id)
    schedule = get_staff_monthly_calendar_schedule(
        staff_id,
        year,
        month,
        include_historical_reservations=False,
    )
    return BaseResponse(data={**schedule, "staff_name": str(staff["staff_name"])})


@router.get("/{staff_id}/availability-blocks", response_model=BaseResponse[StaffAvailabilityLiffPage])
def preview_staff_availability_blocks(
    staff_id: int = Path(..., gt=0),
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    _: AdminPrincipal = Depends(require_admin),
    application: StaffAvailabilityApplication = Depends(get_staff_availability_application),
):
    """Return effective unavailability blocks visible to the caregiver in LIFF."""
    with open_line_unit_of_work() as unit_of_work:
        _required_preview_staff(unit_of_work, staff_id)

    def query_page():
        records = application.query_records(StaffAvailabilityRecordsQuery(staff_id, after_id, limit))
        return BaseResponse(
            data=StaffAvailabilityLiffPage(
                staff_id=staff_id,
                items=[
                    StaffUnavailabilityBlockView.model_validate(staff_availability_block_payload(block))
                    for block in records
                    if block.status is StaffAvailabilityBlockStatus.EFFECTIVE
                ],
                next_after_id=records[-1].block_id if len(records) == limit else None,
            )
        )

    return call_staff_availability(query_page, CorrelationId("line-staff-liff-preview:availability-blocks"))


@router.get("/{staff_id}/orders", response_model=BaseResponse[StaffOrderPageView])
def preview_staff_orders(
    staff_id: int = Path(..., gt=0),
    keyword: str = Query(default="", max_length=100),
    closure_filter: Literal["all", "open", "closed"] = Query(default="all"),
    _: AdminPrincipal = Depends(require_admin),
):
    """Return the exact assignment-owned order summaries visible to the caregiver in LIFF."""
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_preview_staff(unit_of_work, staff_id)
        items = unit_of_work.customer_service.staff_orders(
            staff_id,
            keyword.strip(),
            closure_filter=closure_filter,
        )
    return BaseResponse(
        data={
            "staff_id": staff_id,
            "staff_name": str(staff["staff_name"]),
            "items": items,
        }
    )


@router.get("/{staff_id}/payouts", response_model=BaseResponse[StaffPayoutPageView])
def preview_staff_payouts(
    staff_id: int = Path(..., gt=0),
    year: int = Query(ge=1900, le=2100),
    month: int = Query(ge=1, le=12),
    _: AdminPrincipal = Depends(require_admin),
):
    """Return the exact monthly payout breakdown visible to the caregiver in LIFF."""
    with open_line_unit_of_work() as unit_of_work:
        staff = _required_preview_staff(unit_of_work, staff_id)
        payout_query = StaffPayoutSelfServiceQuery(unit_of_work.staff_payout_self_service)
        items = payout_query.query(staff_id, year, month)
        unscheduled_items = payout_query.query_unscheduled(staff_id)
    return BaseResponse(
        data=StaffPayoutPageView(
            staff_id=staff_id,
            staff_name=str(staff["staff_name"]),
            year=year,
            month=month,
            items=list(items),
            unscheduled_items=list(unscheduled_items),
        )
    )


@router.get("/{staff_id}/profile", response_model=BaseResponse[dict[str, object]])
def preview_staff_profile(
    response: Response,
    staff_id: int = Path(..., gt=0),
    _: AdminPrincipal = Depends(require_admin),
):
    """Return the exact read-only profile form payload visible to the caregiver in LIFF."""
    with open_line_unit_of_work() as unit_of_work:
        _required_preview_staff(unit_of_work, staff_id)
    with staff_profile_change_application() as (application, _):
        form = application.form(staff_id)
    try:
        applications = [
            {key: item[key] for key in ("id", "status", "version")}
            for item in staff_profile_change_staging().for_staff(staff_id)
        ]
    except (RegistrationRedisConfigurationError, StaffProfileStagingUnavailable):
        applications = []
    form["applications"] = applications
    response.headers["Cache-Control"] = "no-store"
    return BaseResponse(data=form)


__all__ = ["router"]
