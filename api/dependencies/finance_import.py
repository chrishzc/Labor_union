"""Per-request Finance Import application construction."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Protocol, overload
from fastapi import Depends
from domains.finance_import.correction import (
    ClientRefundCorrectionPreview, FinanceImportCorrectionCandidate, FinanceImportCorrectionFacts,
    FinanceImportCorrectionSelection, ServiceEndReceiptQuote,
)
from shared_kernel.identities import CorrelationId
from domains.finance_import.planning import CanonicalFinanceImportRow

from infrastructure.mysql.finance_import_repository import (
    FinanceImportMySqlUnitOfWork,
    MySqlFinanceImportRepository,
)
from infrastructure.mysql.finance_import_owning_domain_composite import (
    MySqlFinanceImportOwningDomainComposite,
)
from infrastructure.mysql.historical_reprocess_repository import (
    MySqlHistoricalReprocessRepository,
)
from infrastructure.mysql.mysql_adapter import get_connection
from scripts.imports.finance_statement_normalizer import normalize_workbook
from subsystems.finance_import.ingestion import ingest_finance_workbook
from subsystems.finance_import.query import FinanceImportQueryService
from subsystems.finance_import.correction_workflow import (
    FinanceImportCorrectionApplyRequest,
    FinanceImportCorrectionWorkflow,
)
from subsystems.finance_import.import_workflow import (
    FinanceImportApplyRequest,
    FinanceImportDispatchResult,
    FinanceImportRepositoryUnavailable,
    FinanceImportWorkflow,
)
from subsystems.finance_import.historical_reprocess_workflow import (
    HistoricalReprocessApplyRequest,
    HistoricalReprocessWorkflow,
)
from subsystems.finance_import.refund_return_review_workflow import (
    RefundReturnReviewApplyRequest,
    RefundReturnReviewWorkflow,
)


class FinanceImportOwningDomainCompositePort(Protocol):
    def bind_request(self, request): ...

    def clear_request(self): ...

    def resolve(self, candidate: CanonicalFinanceImportRow) -> CanonicalFinanceImportRow: ...
    def resolve_pending_government(self, candidate: CanonicalFinanceImportRow) -> CanonicalFinanceImportRow: ...

    @overload
    def post(self, candidate: CanonicalFinanceImportRow) -> FinanceImportDispatchResult: ...

    @overload
    def post(self, candidate: FinanceImportCorrectionCandidate) -> int: ...

    def validate_client_refund(self, candidate: FinanceImportCorrectionCandidate, correlation_id: CorrelationId) -> None: ...
    def preview_client_refund(
        self, selection: FinanceImportCorrectionSelection, facts: FinanceImportCorrectionFacts, correlation_id: CorrelationId,
    ) -> ClientRefundCorrectionPreview: ...
    def preview_service_end_receipt(self, selection: FinanceImportCorrectionSelection) -> ServiceEndReceiptQuote: ...


class UnavailableOwningDomainCompositePort:
    def preview_service_end_receipt(self, selection: FinanceImportCorrectionSelection) -> ServiceEndReceiptQuote:
        del selection
        raise FinanceImportRepositoryUnavailable("Owning Finance Domain composite writer is not configured.")

    def preview_client_refund(self, selection, facts, correlation_id):
        del selection, facts, correlation_id
        raise FinanceImportRepositoryUnavailable("Owning Finance Domain composite writer is not configured.")

    def validate_client_refund(self, candidate, correlation_id):
        del candidate, correlation_id
        raise FinanceImportRepositoryUnavailable("Owning Finance Domain composite writer is not configured.")

    def bind_request(self, request):
        del request

    def clear_request(self):
        return None

    def resolve(self, candidate):
        return candidate

    def resolve_pending_government(self, candidate):
        return candidate

    def post(self, candidate):
        del candidate
        raise FinanceImportRepositoryUnavailable(
            "Owning Finance Domain composite writer is not configured."
        )


@dataclass(slots=True)
class FinanceImportApplication:
    workflow: FinanceImportWorkflow
    correction_workflow: FinanceImportCorrectionWorkflow
    posting_port: FinanceImportOwningDomainCompositePort

    def preview_batch(self, batch_identity, correlation_id, staff_subsidy_selections=(), automatic=False, review_row_identity=None):
        return self.workflow.preview(batch_identity, correlation_id, staff_subsidy_selections, automatic, review_row_identity)

    def apply_batch(self, request: FinanceImportApplyRequest):
        self.posting_port.bind_request(request)
        try:
            return self.workflow.apply(request)
        finally:
            self.posting_port.clear_request()

    def reconcile_pending(self, request):
        self.posting_port.bind_request(request)
        try:
            return self.workflow.reconcile_pending(request)
        finally:
            self.posting_port.clear_request()

    def preview_correction(self, selection, correlation_id):
        return self.correction_workflow.preview(selection, correlation_id)

    def correct_and_post(self, request: FinanceImportCorrectionApplyRequest):
        self.posting_port.bind_request(request)
        try:
            return self.correction_workflow.correct_and_post(request)
        finally:
            self.posting_port.clear_request()


@dataclass(slots=True)
class HistoricalReprocessApplication:
    workflow: HistoricalReprocessWorkflow
    posting_port: FinanceImportOwningDomainCompositePort

    def preview(self, batch_identity, correlation_id, owner_selections=()):
        return self.workflow.preview(batch_identity, correlation_id, owner_selections)

    def apply(self, request: HistoricalReprocessApplyRequest):
        self.posting_port.bind_request(request)
        try:
            return self.workflow.apply(request)
        finally:
            self.posting_port.clear_request()


@dataclass(slots=True)
class RefundReturnReviewApplication:
    workflow: RefundReturnReviewWorkflow

    def preview(self, selection, correlation_id):
        return self.workflow.preview(selection, correlation_id)

    def apply(self, request: RefundReturnReviewApplyRequest):
        return self.workflow.apply(request)


def build_finance_import_application(
    connection,
    posting_port: FinanceImportOwningDomainCompositePort,
) -> FinanceImportApplication:
    repository = MySqlFinanceImportRepository(connection)
    unit_of_work_factory = lambda: FinanceImportMySqlUnitOfWork(connection)
    return FinanceImportApplication(
        FinanceImportWorkflow(
            repository,
            posting_port,
            unit_of_work_factory,
            backfill_pending_payroll=(
                posting_port.backfill_pending_payroll
                if isinstance(posting_port, MySqlFinanceImportOwningDomainComposite) else None
            ),
        ),
        FinanceImportCorrectionWorkflow(
            repository,
            posting_port,
            unit_of_work_factory,
        ),
        posting_port,
    )


def get_finance_import_application():
    connection = get_connection()
    application = build_finance_import_application(
        connection,
        MySqlFinanceImportOwningDomainComposite(connection),
    )
    try:
        yield application
    finally:
        connection.close()


def get_historical_reprocess_application():
    connection = get_connection()
    posting_port = MySqlFinanceImportOwningDomainComposite(connection)
    application = HistoricalReprocessApplication(
        HistoricalReprocessWorkflow(
            MySqlHistoricalReprocessRepository(connection),
            posting_port,
            lambda: FinanceImportMySqlUnitOfWork(connection),
        ),
        posting_port,
    )
    try:
        yield application
    finally:
        connection.close()


def get_refund_return_review_application():
    connection = get_connection()
    try:
        yield RefundReturnReviewApplication(
            RefundReturnReviewWorkflow(
                MySqlFinanceImportRepository(connection),
                lambda: FinanceImportMySqlUnitOfWork(connection),
            )
        )
    finally:
        connection.close()


def get_finance_import_ingestion_service():
    return partial(
        ingest_finance_workbook,
        connection_factory=get_connection,
        normalizer=normalize_workbook,
    )


def get_finance_import_query_service():
    from functools import partial
    from infrastructure.mysql.bank_pairing_candidate_amounts import load_bank_pairing_candidate_amounts
    from infrastructure.mysql.client_registry_query_repository import load_registry_payment_estimates
    from infrastructure.mysql.subsidy_confirmation_repository import match_client_subsidy_month, qualify_staff_subsidy_manual_review

    connection = get_connection()
    try:
        yield FinanceImportQueryService(
            connection,
            match_client_month=partial(match_client_subsidy_month, connection),
            load_payment_estimates=load_registry_payment_estimates,
            load_pairing_amounts=load_bank_pairing_candidate_amounts,
            qualify_staff_subsidy_manual_review=partial(qualify_staff_subsidy_manual_review, connection),
        )
    finally:
        connection.close()


def get_statement_archive_application():
    from infrastructure.mysql.finance_statement_archive_repository import MySqlStatementArchiveRepository
    from subsystems.finance_import.statement_archive import StatementArchiveApplication
    connection = get_connection()
    try:
        yield StatementArchiveApplication(MySqlStatementArchiveRepository(connection))
    finally:
        connection.close()


def get_accounting_workspace():
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    connection = get_connection()
    try:
        yield build_accounting_workspace(connection)
    finally:
        connection.close()


def get_finance_case_list_query():
    import os
    from api.dependencies.orders_stage_projection import build_orders_stage_projection_application
    from infrastructure.line.messaging_api_adapter import LineMessagingApiAdapter
    from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting_batch
    from infrastructure.mysql.order_summary_query_repository import MySqlOrderSummaryQueryRepository
    from subsystems.finance_import.case_list_query import CaseListSource, query_finance_case_list_page
    from subsystems.orders.summary_query import OrderSummaryQueryService

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")

        def read_cases(cases: dict[str, str]) -> dict[str, CaseListSource | None]:
            return query_case_list_accounting_batch(connection, cases)

        def read_client_line_names(case_nos: tuple[str, ...]) -> dict[str, tuple[bool, str | None]]:
            if not case_nos:
                return {}
            placeholders = ",".join(["%s"] * len(case_nos))
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT o.case_no, b.line_user_id "
                    f"FROM orders o "
                    f"JOIN line_identity_role_bindings b "
                    f"  ON b.subject_type='customer' "
                    f" AND b.binding_status='bound' "
                    f" AND b.subject_reference=CAST(o.client_id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
                    f"WHERE o.case_no IN ({placeholders})",
                    case_nos,
                )
                rows = cursor.fetchall() or ()
            user_by_case = {str(row["case_no"]): str(row["line_user_id"]) for row in rows if row.get("line_user_id")}
            token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
            names = (
                LineMessagingApiAdapter(token, timeout_seconds=1.0).display_names(tuple(user_by_case.values()))
                if token and user_by_case else {}
            )
            return {
                case_no: (case_no in user_by_case, names.get(user_by_case[case_no]) if case_no in user_by_case else None)
                for case_no in case_nos
            }

        yield partial(
            query_finance_case_list_page,
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(connection, search_staff=True)).query,
            build_orders_stage_projection_application(connection).query,
            read_cases,
            client_line_names=read_client_line_names,
        )
    finally:
        connection.close()


def get_monthly_accounting_query(application=Depends(get_accounting_workspace)):
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.accounts_payable_export_sources import query_verified_unsplit_advance_bank
    from infrastructure.mysql.monthly_accounting_repository import (
        MySqlMonthlyAccountingSource,
        build_monthly_batch_loaders,
    )
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery

    connection = application.state.connection
    source = MySqlMonthlyAccountingSource(connection)
    monthly_cases_batch = None
    advance_route_batch = None
    payroll_estimates_batch = None
    if isinstance(application.state, MySqlAccountingWorkspaceState):
        monthly_cases_batch, advance_route_batch, payroll_estimates_batch = build_monthly_batch_loaders(
            connection, application, source,
        )
    return MonthlyAccountingQuery(
        source,
        partial(application.query, include_sources=False),
        monthly_case_query=partial(application.query, include_sources=False, include_collection_scheme=True),
        advance_route=partial(query_verified_unsplit_advance_bank, connection),
        monthly_cases_batch=monthly_cases_batch,
        advance_route_batch=advance_route_batch,
        payroll_estimates_batch=payroll_estimates_batch,
    )


__all__ = [
    "FinanceImportApplication",
    "FinanceImportOwningDomainCompositePort",
    "HistoricalReprocessApplication",
    "RefundReturnReviewApplication",
    "UnavailableOwningDomainCompositePort",
    "build_finance_import_application",
    "get_finance_import_application",
    "get_finance_import_ingestion_service",
    "get_finance_import_query_service",
    "get_historical_reprocess_application",
    "get_refund_return_review_application",
]
