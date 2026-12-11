"""Keyset candidates and case-scoped transactions for unpaid due dates."""

from typing import Any, Literal, Protocol

from pymysql import MySQLError

from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
from infrastructure.mysql.root_obligation_settlement import root_accounting_is_closed
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork, TransactionConnection
from subsystems.finance_import.open_accounting_refresh import CaseRefreshFailed, CaseRefreshResult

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
    def __exit__(self, *exc_info: object) -> Literal[False] | None: ...


class _Connection(TransactionConnection, Protocol):
    def cursor(self) -> _CursorContext: ...


class MySqlOpenAccountingRefreshRepository:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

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
                change = sync_unpaid_case_due_dates(
                    cursor, case_no, completed=True, include_cancelled_refunds=True, actor=actor,
                )
                result = CaseRefreshResult(
                    orders=change.orders, staff_obligations=change.staff_obligations,
                    installments=change.installments, refunds=change.refunds,
                )
                if any((change.orders, change.staff_obligations, change.installments, change.refunds)):
                    uow.commit()
                return result
        except (ValueError, LookupError, MySQLError) as error:
            raise CaseRefreshFailed(case_no) from error
