"""Keyset candidates and case-scoped transactions for unpaid due dates."""

from typing import Any, Protocol

from pymysql import MySQLError

from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
from infrastructure.mysql.open_staff_payable_refresh import SettlementReviewRequired
from infrastructure.mysql.root_obligation_settlement import root_accounting_is_closed
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork, TransactionConnection
from subsystems.finance_import.open_accounting_refresh import (
    CaseRefreshFailed,
    CaseRefreshResult,
)

_CANDIDATE = """
(
    EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='open')
    OR EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='open')
    OR (
        o.staff_payment_due_date IS NULL
        AND o.status IN ('待補件','洽談中','訂單成立','服務中','歷史訂單－服務中','訂單完成','歷史訂單－服務完成')
        AND NOT EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no)
        AND NOT EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no)
    )
)
"""


class _CursorContext(Protocol):
    def __enter__(self) -> Any: ...
    def __exit__(self, *exc_info: object) -> None: ...


class _Connection(TransactionConnection, Protocol):
    def cursor(self) -> _CursorContext: ...


class MySqlOpenAccountingRefreshRepository:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def count_root_or_settled(self) -> int:
        # Aggregate only for the receipt; excluded cases are not loaded or locked for refresh.
        with MySqlUnitOfWork(self.connection), self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*) AS skipped FROM orders o
                WHERE EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no=o.case_no)
                   OR (
                       (EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='settled')
                        OR EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='settled'))
                       AND NOT EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='open')
                       AND NOT EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='open')
                   )
                """
            )
            return int(cursor.fetchone()["skipped"])

    def candidates(self, after: str, limit: int) -> tuple[str, ...]:
        with MySqlUnitOfWork(self.connection), self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT o.case_no FROM orders o WHERE o.case_no>%s AND {_CANDIDATE} ORDER BY o.case_no LIMIT %s",
                (after, limit),
            )
            return tuple(row["case_no"] for row in cursor.fetchall())

    def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
        try:
            with MySqlUnitOfWork(self.connection) as uow, self.connection.cursor() as cursor:
                # Lock the order before checking markers, in the same order as Root close.
                cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
                if cursor.fetchone() is None:
                    return CaseRefreshResult()
                cursor.execute(
                    "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s FOR UPDATE", (case_no,),
                )
                if cursor.fetchone() is not None:
                    # Even an incomplete marker retains the due-date writer's existing freeze.
                    return CaseRefreshResult(root_settled=root_accounting_is_closed(self.connection, case_no))
                cursor.execute(f"SELECT 1 FROM orders o WHERE o.case_no=%s AND {_CANDIDATE}", (case_no,))
                if cursor.fetchone() is None:
                    return CaseRefreshResult()
                _require_early_end_refund_covered(self.connection, cursor, case_no)
                added = _establish_missing_confirmed_split(self.connection, cursor, case_no)
                change = sync_unpaid_case_due_dates(
                    cursor, case_no, completed=True, include_cancelled_refunds=True, include_subsidy_refunds=True,
                    refresh_payable_projections=True, actor=actor,
                )
                result = CaseRefreshResult(
                    orders=change.orders, staff_obligations=change.staff_obligations,
                    installments=change.installments, refunds=change.refunds,
                    rebalanced_installments=added + change.rebalanced_installments, synced_projections=change.synced_projections,
                )
                if result.changed:
                    uow.commit()
                return result
        except SettlementReviewRequired:
            return CaseRefreshResult(settlement_blocked=True)
        except (ValueError, LookupError, MySQLError) as error:
            raise CaseRefreshFailed(case_no) from error


def _establish_missing_confirmed_split(connection: Any, cursor: Any, case_no: str) -> int:
    from infrastructure.mysql.accounting_due_date import staff_payout_evidence_sql
    from infrastructure.mysql.payroll_installments import (
        establish_confirmed_subsidy_installments,
    )
    from infrastructure.mysql.staff_payable_correction_sql import (
        selectable_staff_obligation,
        staff_obligation_funding_not_held,
    )
    from infrastructure.mysql.subsidy_confirmation_repository import (
        preview_manual_subsidy_plan,
    )

    cursor.execute(
        "SELECT scheme,version FROM finance_case_subsidy_plan_events WHERE case_no=%s "
        "ORDER BY version DESC LIMIT 1 FOR UPDATE", (case_no,),
    )
    plan = cursor.fetchone()
    if plan is None or plan["scheme"] != "split":
        return 0
    cursor.execute(
        "SELECT o.obligation_identity FROM staff_obligations o "
        "WHERE o.case_no=%s AND o.status='open' AND o.direction='payable_to_staff' "
        f"AND {selectable_staff_obligation('o')} AND {staff_obligation_funding_not_held('o')} "
        f"AND NOT {staff_payout_evidence_sql('o')} "
        "AND NOT EXISTS (SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) "
        "ORDER BY o.obligation_identity FOR UPDATE", (case_no,),
    )
    missing = {row["obligation_identity"] for row in cursor.fetchall()}
    if not missing:
        return 0
    preview = preview_manual_subsidy_plan(
        connection, case_no, "split", int(plan["version"]), for_update=True, require_effective_scheme=True,
    )
    if preview.blocker is not None or preview.confirmation_only:
        return 0
    created = 0
    for item in preview.installments:
        if item.identity in missing and not item.replace_unpaid_client_only:
            establish_confirmed_subsidy_installments(cursor, item.identity, item.portions)
            created += len(item.portions)
    return created

def _require_early_end_refund_covered(connection: Any, cursor: Any, case_no: str) -> None:
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace,
    )
    from infrastructure.mysql.full_subsidy_client_cash import (
        load_full_subsidy_client_cash,
    )

    cursor.execute(
        "SELECT 1 FROM orders o WHERE o.case_no=%s AND (o.actual_end_date<o.end_date "
        "OR EXISTS (SELECT 1 FROM order_cancellation_events e WHERE e.case_no=o.case_no))", (case_no,),
    )
    if cursor.fetchone() is None:
        return
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
    if cash is None or cash.net_received_ntd <= cash.net_general_refunded_ntd:
        return
    try:
        case = build_accounting_workspace(connection, include_staff_availability=False).query(case_no, for_update=True)
    except (LookupError, ValueError) as error:
        raise SettlementReviewRequired("client_early_end_terms_unconfirmed") from error
    cancelled = case.cancellation_settlement
    if cancelled is not None:
        # The cancellation writer already determined the refund, accounting for
        # retained service, fees and earlier cash. Compare only its current obligation.
        if cancelled.refund_due_ntd <= cash.open_general_refund_ntd + cash.net_general_refunded_ntd:
            return
        raise SettlementReviewRequired("client_early_end_refund_missing")
    if case.scheme_case_total_ntd is None or case.scheme_conflict:
        raise SettlementReviewRequired("client_early_end_terms_unconfirmed")
    total = case.scheme_case_total_ntd
    selected = case.subsidy_plan.selected_scheme if case.subsidy_plan is not None else None
    if selected in {"split", "direct"}:
        subsidy = case.subsidy_ntd
        if subsidy is None or not 0 <= subsidy <= total:
            raise SettlementReviewRequired("client_early_end_terms_unconfirmed")
        total -= subsidy
    if cash.net_received_ntd - cash.net_general_refunded_ntd - total > cash.open_general_refund_ntd:
        raise SettlementReviewRequired("client_early_end_refund_missing")
