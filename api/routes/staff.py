"""
File: staff.py
Description: 提供管理員會話保護的 bounded Staff 摘要 cursor 查詢與退役全量入口。
"""

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel
from domains.staff.retirement import StaffLifecycleState
from pymysql.err import OperationalError, ProgrammingError

from api.dependencies.admin_auth import require_admin, require_registry_reader
from api.dependencies.staff_case_preference_summary import (
    get_staff_case_preference_summary_application,
)
from api.dependencies.staff_summary import get_staff_summary_application
from api.dependencies.staff_profile import get_staff_profile_application
from api.dependencies.staff_roster_export import get_staff_roster_export_application
from api.dependencies.controlled_files import get_controlled_file_workflow
from api.error_contracts import internal_query_error, query_correlation_id, typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.staff_case_preference_summary import StaffCasePreferenceSummaryView
from api.schemas.staff_summary import StaffSummaryPageView, StaffSummaryView
from api.schemas.staff_profile import StaffProfileView, StaffRosterPageView
from subsystems.controlled_files.workflow import (
    ControlledFileOwner,
    ControlledFilePurpose,
    ControlledFileWorkflow,
)
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.staff.case_preference_summary_query import (
    StaffCasePreferenceSummaryContractError,
    StaffCasePreferenceSummaryQueryApplication,
)
from subsystems.staff.summary_query import (
    StaffSummaryContractError,
    StaffSummaryQueryApplication,
    StaffSummaryQueryRequest,
)
from subsystems.staff.profile_query import (
    StaffProfileContractError,
    StaffProfileNotFound,
    StaffProfileQueryApplication,
)
from subsystems.staff.staff_roster_export import (
    StaffRosterExportApplication,
    XLSX_MEDIA_TYPE,
)

router = APIRouter(prefix="/api/v1/staff", tags=["Staff 服務人員/月嫂名冊"])


class StaffResumeItemView(BaseModel):
    file_id: str
    filename: str
    version: int


class StaffResumeView(BaseModel):
    staff_id: int
    resume: StaffResumeItemView | None


@router.get("/roster", response_model=BaseResponse[StaffRosterPageView])
def get_staff_roster(
    page_size: int = Query(default=200, ge=1, le=200),
    after_id: int | None = Query(default=None, ge=1),
    staff_id: int | None = Query(default=None, ge=1),
    lifecycle_state: StaffLifecycleState | None = Query(default=None),
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: StaffProfileQueryApplication = Depends(get_staff_profile_application),
) -> BaseResponse[StaffRosterPageView]:
    del principal
    correlation = uuid4().hex
    try:
        page = application.query_page(StaffSummaryQueryRequest(page_size, after_id, staff_id), lifecycle_state=lifecycle_state)
    except StaffProfileContractError as error:
        raise internal_query_error("staff_roster_projection_invalid", "月嫂完整主檔清單目前無法讀取。", correlation) from error
    except ValueError as error:
        raise typed_http_error(422, "validation", "staff_roster_query_invalid", "名冊分頁查詢條件不正確。", correlation) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error("staff_roster_database_error", "月嫂完整主檔清單查詢失敗。", correlation) from error
    return BaseResponse(data=StaffRosterPageView.model_validate(page, from_attributes=True), message="成功取得月嫂完整主檔清單")


@router.get(
    "/export/roster",
    response_class=Response,
    responses={200: {"content": {XLSX_MEDIA_TYPE: {}}}},
)
def export_staff_roster(
    request: Request,
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: StaffRosterExportApplication = Depends(get_staff_roster_export_application),
) -> Response:
    """Export all active and retired staff records as an XLSX workbook."""
    del principal
    correlation = query_correlation_id(request)
    try:
        content = application.export()
        return Response(
            content=content,
            media_type=XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": 'attachment; filename="staff-roster.xlsx"',
                "Cache-Control": "no-store",
            },
        )
    except Exception as error:
        raise internal_query_error(
            "staff_roster_export_internal_error",
            "月嫂名冊匯出失敗。",
            correlation,
        ) from error


@router.get("/{staff_id}/profile", response_model=BaseResponse[StaffProfileView])
def get_staff_profile(
    staff_id: int = Path(..., ge=1),
    correlation_id: Annotated[
        str | None,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = None,
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: StaffProfileQueryApplication = Depends(get_staff_profile_application),
) -> BaseResponse[StaffProfileView]:
    """Return selected Staff personal facts through a bounded admin projection."""
    del principal
    correlation = correlation_id or uuid4().hex
    try:
        profile = application.query(staff_id)
    except StaffProfileNotFound as error:
        raise typed_http_error(
            404,
            "not_found",
            "staff_profile_not_found",
            "查無服務人員個人資料。",
            correlation,
        ) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "staff_profile_query_internal_error",
            "服務人員個人資料查詢失敗。",
            correlation,
        ) from error
    except StaffProfileContractError as error:
        raise internal_query_error(
            "staff_profile_projection_invalid",
            "服務人員個人資料投影契約無效。",
            correlation,
        ) from error
    return BaseResponse(
        data=StaffProfileView.model_validate(profile, from_attributes=True),
        message="成功取得服務人員個人資料",
    )


@router.get("/{staff_id}/resume", response_model=BaseResponse[StaffResumeView])
def get_staff_resume(
    staff_id: int = Path(..., ge=1),
    principal: AdminPrincipal = Depends(require_registry_reader),
    profile_application: StaffProfileQueryApplication = Depends(get_staff_profile_application),
    workflow: ControlledFileWorkflow = Depends(get_controlled_file_workflow),
) -> BaseResponse[StaffResumeView]:
    """Return only the current logical STAFF_RESUME for one existing staff member."""
    del principal
    try:
        profile_application.query(staff_id)
    except StaffProfileNotFound as error:
        raise HTTPException(status_code=404, detail="查無服務人員個人資料。") from error
    current = workflow.find_current_readback(
        ControlledFileOwner.STAFF, ControlledFilePurpose.STAFF_RESUME,
        str(staff_id), "resume",
    )
    return BaseResponse(
        data=StaffResumeView(
            staff_id=staff_id,
            resume=(
                StaffResumeItemView(
                    file_id=current.file_id,
                    filename=current.filename,
                    version=current.version,
                ) if current is not None else None
            ),
        ),
        message="成功取得目前月嫂履歷",
    )


@router.get("/summaries", response_model=BaseResponse[StaffSummaryPageView])
def get_staff_summaries(
    page_size: int = Query(default=200, ge=1, le=200),
    after_id: int | None = Query(default=None, ge=1),
    staff_id: int | None = Query(default=None, ge=1),
    lifecycle_state: StaffLifecycleState | None = Query(default=None),
    correlation_id: Annotated[
        str | None,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = None,
    principal: AdminPrincipal = Depends(require_admin),
    application: StaffSummaryQueryApplication = Depends(get_staff_summary_application),
) -> BaseResponse[StaffSummaryPageView]:
    """Return a bounded staff selector page without exposing the staff master."""
    del principal
    correlation = correlation_id or uuid4().hex
    if staff_id is not None and after_id is not None:
        raise typed_http_error(
            422,
            "validation",
            "staff_summary_query_params_conflict",
            "staff_id 與 after_id 不得同時提供。",
            correlation,
        )
    try:
        page = application.query(
            StaffSummaryQueryRequest(
                page_size=page_size,
                after_id=after_id,
                staff_id=staff_id,
                lifecycle_state=lifecycle_state,
            )
        )
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "staff_summary_query_internal_error",
            "服務人員摘要查詢失敗。",
            correlation,
        ) from error
    except StaffSummaryContractError as error:
        raise internal_query_error(
            "staff_summary_projection_invalid",
            "服務人員摘要投影契約無效。",
            correlation,
        ) from error
    except Exception as error:
        raise internal_query_error(
            "staff_summary_query_internal_error",
            "服務人員摘要查詢失敗。",
            correlation,
        ) from error
    return BaseResponse(
        data=StaffSummaryPageView(
            items=[
                StaffSummaryView.model_validate(item, from_attributes=True)
                for item in page.items
            ],
            next_cursor=page.next_cursor,
        ),
        message="成功取得服務人員摘要",
    )


@router.get(
    "/{staff_id}/case-preference-summary",
    response_model=BaseResponse[StaffCasePreferenceSummaryView],
)
def get_staff_case_preference_summary(
    staff_id: int = Path(..., ge=1),
    correlation_id: Annotated[
        str | None,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = None,
    principal: AdminPrincipal = Depends(require_admin),
    application: StaffCasePreferenceSummaryQueryApplication = Depends(
        get_staff_case_preference_summary_application
    ),
) -> BaseResponse[StaffCasePreferenceSummaryView]:
    """Return one bounded Staff case-preference projection for roster consumers."""
    del principal
    correlation = correlation_id or uuid4().hex
    try:
        summary = application.get(staff_id)
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "staff_case_preference_summary_query_internal_error",
            "服務人員案件偏好摘要查詢失敗。",
            correlation,
        ) from error
    except StaffCasePreferenceSummaryContractError as error:
        raise internal_query_error(
            "staff_case_preference_summary_projection_invalid",
            "服務人員案件偏好摘要投影契約無效。",
            correlation,
        ) from error
    except Exception as error:
        raise internal_query_error(
            "staff_case_preference_summary_query_internal_error",
            "服務人員案件偏好摘要查詢失敗。",
            correlation,
        ) from error

    if summary is None:
        raise typed_http_error(
            404,
            "not_found",
            "staff_not_found",
            "查無服務人員。",
            correlation,
        )

    return BaseResponse(
        data=StaffCasePreferenceSummaryView.from_summary(summary),
        message="成功取得服務人員案件偏好摘要",
    )


@router.get("", include_in_schema=False)
def get_all_staff() -> None:
    """Reject the retired unbounded staff directory endpoint."""
    raise HTTPException(
        status_code=410,
        detail="全量服務人員名冊已退役，請使用 /summaries cursor 分頁查詢。",
    )
