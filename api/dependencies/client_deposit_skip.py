from dataclasses import dataclass
import logging
from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository,UnitOfWork
from infrastructure.mysql.mysql_adapter import get_connection
from subsystems.client_finance.deposit_skip_workflow import DepositSkipWorkflow
from subsystems.orders.client_finance_outbox_consumer import consume_client_finance_orders_case_override

_logger = logging.getLogger(__name__)


def _dispatch_automatic_first_schedule_best_effort(connection: object, case_no: str) -> None:
    if not hasattr(connection, "cursor"):
        return
    try:
        from api.dependencies.service_arrangement_automation import build_service_arrangement_automation
        from infrastructure.mysql.automatic_service_arrangement_repository import _CURRENT_ROUND_RECOMMENDATION_SQL

        with connection.cursor() as cursor:  # type: ignore[attr-defined]
            cursor.execute(
                "SELECT p.id FROM caregiver_matching_plans p "
                "WHERE p.case_no=%s AND p.is_active=1 AND p.status IN ('proposed','accepted') "
                f"AND {_CURRENT_ROUND_RECOMMENDATION_SQL} "
                "ORDER BY p.id DESC LIMIT 1",
                (case_no,),
            )
            row = cursor.fetchone()
        if hasattr(connection, "rollback"):
            connection.rollback()  # type: ignore[attr-defined]
        if row is None or row.get("id") is None:
            return
        build_service_arrangement_automation(connection).dispatch_case(case_no, int(row["id"]))
    except Exception as error:
        if hasattr(connection, "rollback"):
            try:
                connection.rollback()  # type: ignore[attr-defined]
            except Exception:
                pass
        _logger.warning("Automatic first schedule dispatch after deposit skip deferred: %s", type(error).__name__)


@dataclass(slots=True)
class Application:
    workflow:DepositSkipWorkflow
    connection:object
    def preview(self,s):return self.workflow.preview(s)
    def query(self,s):return self.workflow.query(s)
    def apply(self,r):
        receipt=self.workflow.apply(r)
        consume_client_finance_orders_case_override(self.connection,r.selection.case_no)
        _dispatch_automatic_first_schedule_best_effort(self.connection,r.selection.case_no)
        return receipt
def get_client_deposit_skip_application():
    c=get_connection(); repo=MySqlClientDepositSkipRepository(c)
    try:yield Application(DepositSkipWorkflow(repo,lambda:UnitOfWork(c)),c)
    finally:c.close()
