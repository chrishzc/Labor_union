"""Per-request construction for the Orders Terms application workflow."""

from __future__ import annotations

from dataclasses import dataclass

from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from infrastructure.mysql.mysql_adapter import get_connection
from shared_kernel.clock import SystemBusinessClock
from subsystems.orders.terms_workflow import (
    OrderTermsQueryFacts, OrderTermsRegistryFacts, OrderTermsWorkflow,
)


@dataclass(slots=True)
class OrderTermsApplication:
    connection: object
    repository: MySqlOrderTermsRepository
    workflow: OrderTermsWorkflow

    def query(self, case_no: str) -> OrderTermsQueryFacts:
        return self.repository.load_for_query(case_no)

    def query_registry(self, case_no: str) -> OrderTermsRegistryFacts:
        return self.repository.load_for_registry(case_no)

    def preview(self, case_no, proposed_terms, **replacement):
        return self.workflow.preview(case_no, proposed_terms, **replacement)

    def apply(self, request):
        return self.workflow.apply(request)

    def align_matching_plan(self, case_no, *, actor, key, **expected):
        from dataclasses import asdict
        import json
        from infrastructure.mysql.admin_command_repository import AdminCommandRepository
        from infrastructure.mysql.precontract_matching_plan_sync import (
            MatchingPlanSyncResult, sync_precontract_matching_plan_on_order_dates_change,
        )
        from shared_kernel.fingerprints import fingerprint_payload
        family = "precontract_matching_plan_dates_sync"
        signature = fingerprint_payload({"case_no": case_no, "actor": actor, **expected}).value
        receipts = AdminCommandRepository(self.connection)
        with MySqlUnitOfWork(self.connection) as uow:
            claim = receipts.claim_receipt(family, key, signature)
            if claim == "conflict":
                raise ValueError("matching_plan_sync_idempotency_conflict")
            if claim == "replay":
                receipt = receipts.load_receipt(family, key)
                if receipt is None or receipt["request_fingerprint"] != signature:
                    raise ValueError("matching_plan_sync_receipt_conflict")
                value = receipt["result_snapshot"]
                return json.loads(value) if isinstance(value, str) else value
            result = sync_precontract_matching_plan_on_order_dates_change(
                self.connection, case_no, actor=actor, **expected,
            )
            value = asdict(result or MatchingPlanSyncResult("unchanged"))
            if result is not None and result.status == "synced":
                receipts.save_receipt(family, key, signature, signature, actor, "媒合方案服務日期對齊", value)
                uow.commit()
            # Non-writing outcomes are observations, not immutable command
            # receipts. Exiting without commit rolls the claim back as well.
            return value


def get_order_terms_application():
    connection = get_connection()
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(
        repository,
        lambda: MySqlUnitOfWork(connection),
        SystemBusinessClock(),
    )
    try:
        yield OrderTermsApplication(connection, repository, workflow)
    finally:
        connection.close()
