"""Admin command for updating eligible unpaid accounting amounts and projections."""

from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, NonNegativeInt
from pymysql import MySQLError

from api.dependencies.admin_auth import AdminPrincipal, require_system_admin
from api.error_contracts import internal_query_error, query_correlation_id
from api.schemas.base import BaseResponse
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.open_accounting_refresh_repository import (
    MySqlOpenAccountingRefreshRepository,
)
from subsystems.finance_import.open_accounting_refresh import (
    OpenAccountingRefreshPort,
    refresh_open_accounting,
)

router = APIRouter(prefix="/api/v1/finance", tags=["Finance Accounting"])


class RefreshedCaseSettlementView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    ongoing_completed: bool | None
    ongoing_blocking_reasons: tuple[str, ...]


class OpenAccountingRefreshView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned_open_cases: NonNegativeInt
    scanned_cases: NonNegativeInt
    skipped_root_or_settled_cases: NonNegativeInt
    as_of: datetime
    updated_cases: NonNegativeInt
    skipped_root_settled_cases: NonNegativeInt
    updated_order_due_dates: NonNegativeInt
    updated_staff_obligations: NonNegativeInt
    updated_installments: NonNegativeInt
    updated_refunds: NonNegativeInt
    failed_cases: NonNegativeInt
    rebalanced_installments: NonNegativeInt
    synced_projections: NonNegativeInt
    blocked_settlement_cases: tuple[str, ...]
    recomputed_principal_cases: NonNegativeInt = 0
    created_subsidy_refunds: NonNegativeInt = 0
    retired_subsidy_installments: NonNegativeInt = 0
    created_subsidy_coverage_receipts: NonNegativeInt = 0
    settlement_states: tuple[RefreshedCaseSettlementView, ...] = ()
    settlement_states_omitted: NonNegativeInt = 0


def get_open_accounting_refresh_repository() -> Iterator[OpenAccountingRefreshPort]:
    connection = get_connection()
    try:
        yield MySqlOpenAccountingRefreshRepository(connection)
    finally:
        connection.close()


@router.post("/accounting/refresh-open", response_model=BaseResponse[OpenAccountingRefreshView])
def refresh_open(
    request: Request,
    response: Response,
    principal: Annotated[AdminPrincipal, Depends(require_system_admin)],
    repository: Annotated[OpenAccountingRefreshPort, Depends(get_open_accounting_refresh_repository)],
) -> BaseResponse[OpenAccountingRefreshView]:
    response.headers["Cache-Control"] = "no-store"
    actor = f"admin_user_id:{principal.id}" if principal.id is not None else principal.username
    try:
        result = refresh_open_accounting(repository, actor=actor)
    except MySQLError:
        raise internal_query_error(
            "accounting_refresh_failed",
            "未能確認整批帳務是否已整理完成，請稍後重新查詢帳務。",
            query_correlation_id(request),
        ) from None
    return BaseResponse(data=OpenAccountingRefreshView(**asdict(result), scanned_cases=result.scanned_open_cases), message="未結清帳務整理完成")
