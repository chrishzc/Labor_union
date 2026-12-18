"""
File: orders_stage_projection.py
Description: 建立每次請求專用的 Orders 七階段唯讀 query application。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from infrastructure.mysql.historical_client_finance_completion_read_adapter import (
    MySqlClientFinanceCompletionReadAdapter,
)
from infrastructure.mysql.historical_orders_scheduling_completion_read_adapter import (
    MySqlHistoricalOrdersSchedulingCompletionReadAdapter,
)
from infrastructure.mysql.historical_staff_payables_completion_read_adapter import (
    MySqlStaffPayablesCompletionReadAdapter,
)
from subsystems.orders.historical_completion_query import HistoricalCompletionQueryWorkflow

from infrastructure.mysql.historical_orders_stage_projection_repository import (
    MySqlHistoricalAwareOrdersStageProjectionRepository,
)
from infrastructure.mysql.historical_stage_baseline_repository import (
    MySqlHistoricalStageBaselineRepository,
)
from infrastructure.mysql.mysql_adapter import get_connection
from shared_kernel.clock import SystemBusinessClock
from subsystems.orders.historical_stage_baseline_overlay import (
    HistoricalStageBaselineOverlayService,
    OperationalTimelineQueryPort,
)
from subsystems.orders.stage_projection_query import OrderStageProjectionQueryService, StageProjectionQuery


@dataclass(slots=True)
class OrdersStageProjectionApplication:
    service: OperationalTimelineQueryPort

    def query(self, request: StageProjectionQuery):
        return self.service.query(request)


def build_orders_stage_projection_application(connection, *, desktop_staff_due: bool = False) -> OrdersStageProjectionApplication:
    read_staff_due = None
    if desktop_staff_due:
        from pymysql.err import OperationalError, ProgrammingError
        from infrastructure.mysql.staff_case_due_evidence_repository import read_staff_case_due_evidence

        def read_staff_due(cases, today):
            try:
                return read_staff_case_due_evidence(connection, cases, today=today)
            except (OperationalError, ProgrammingError) as exc:
                logging.getLogger(__name__).warning("Staff due evidence unavailable: %s", type(exc).__name__)
                return {}

    base = OrderStageProjectionQueryService(
        MySqlHistoricalAwareOrdersStageProjectionRepository(connection),
        SystemBusinessClock(),
        read_staff_due=read_staff_due,
    )
    return OrdersStageProjectionApplication(
        HistoricalStageBaselineOverlayService(
            base,
            MySqlHistoricalStageBaselineRepository(connection),
            HistoricalCompletionQueryWorkflow(
                MySqlHistoricalOrdersSchedulingCompletionReadAdapter(connection),
                MySqlClientFinanceCompletionReadAdapter(connection),
                MySqlStaffPayablesCompletionReadAdapter(connection),
            ),
        )
    )


def get_orders_stage_projection_application():
    connection = get_connection()
    try:
        yield build_orders_stage_projection_application(connection)
    finally:
        connection.close()


def get_desktop_orders_stage_projection_application():
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        yield build_orders_stage_projection_application(connection, desktop_staff_due=True)
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


__all__ = [
    "OrdersStageProjectionApplication", "get_orders_stage_projection_application",
    "get_desktop_orders_stage_projection_application",
]
