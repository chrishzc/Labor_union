"""Read a bounded page of completed cases with potential Payroll gaps."""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Protocol

from pymysql.cursors import DictCursor

from domains.orders.lifecycle import OrderLifecycleStatus


class _CandidateConnection(Protocol):
    def cursor(self) -> AbstractContextManager[DictCursor]: ...


class MySqlCompletedPayrollBackfillRepository:
    def __init__(self, connection: _CandidateConnection) -> None:
        self._connection = connection

    def find_cases(
        self, after_case_no: str | None, through_case_no: str | None, limit: int,
    ) -> tuple[str, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _CANDIDATE_SQL,
                (
                    OrderLifecycleStatus.COMPLETED.value,
                    OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value,
                    after_case_no or "", through_case_no, through_case_no, limit,
                ),
            )
            return tuple(str(row["case_no"]) for row in cursor.fetchall())


# Discovery is only a hint. The worker revalidates effective assignment, source,
# original account and payment evidence against the Payroll owner in its own UoW.
_CANDIDATE_SQL = """
SELECT completed.case_no
FROM orders completed
WHERE completed.status IN (%s, %s)
  AND completed.case_no > %s
  AND (%s IS NULL OR completed.case_no <= %s)
  AND (
    NOT EXISTS (
        SELECT 1 FROM staff_obligations obligation
        WHERE obligation.case_no = completed.case_no
          AND obligation.direction = 'payable_to_staff'
          AND obligation.obligation_kind = 'service_pay'
          AND obligation.status <> 'cancelled'
    )
    OR EXISTS (
        SELECT 1 FROM case_staff_assignments assignment
        WHERE assignment.case_no = completed.case_no
          AND assignment.status IN ('planned', 'active', 'completed')
          AND NOT EXISTS (
              SELECT 1 FROM staff_obligations obligation
              WHERE obligation.case_no = completed.case_no
                AND obligation.assignment_id = assignment.id
                AND obligation.staff_id = assignment.staff_id
                AND obligation.direction = 'payable_to_staff'
                AND obligation.obligation_kind = 'service_pay'
                AND obligation.status <> 'cancelled'
          )
    )
  )
ORDER BY completed.case_no
LIMIT %s
"""
