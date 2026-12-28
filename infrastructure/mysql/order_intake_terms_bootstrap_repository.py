"""MySQL adapter for Orders early intake terms correction and completion."""

from __future__ import annotations

from datetime import date

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.order_terms_read_model import _mysql_time
from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from subsystems.orders.order_intake_terms_bootstrap import (
    OrderIntakeTermsBootstrapFacts,
    IntakeServiceTime,
)


class MySqlOrderIntakeTermsBootstrapRepository:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._receipts = AdminCommandRepository(connection)
        self._prelocked_matching_staff = ()

    def load_case(self, case_no: str, *, for_update: bool):
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.status,o.lifecycle_version,o.start_date,"
                "o.service_days,o.actual_start_date,c.name AS client_name,"
                "o.service_hours_per_day,o.service_start_time,o.service_end_time,o.service_end_day_offset,"
                "EXISTS(SELECT 1 FROM order_service_data_locks l "
                "WHERE l.case_no=o.case_no) AS service_data_locked,"
                "(EXISTS(SELECT 1 FROM client_finance_accounts f "
                "WHERE f.case_no=o.case_no) OR "
                "EXISTS(SELECT 1 FROM client_payment_terms t "
                "WHERE t.case_no=o.case_no)) AS client_finance_present,"
                "(EXISTS(SELECT 1 FROM payroll_case_accounts p "
                "WHERE p.case_no=o.case_no) OR "
                "EXISTS(SELECT 1 FROM case_payroll_rate_policy_snapshots r "
                "WHERE r.case_no=o.case_no)) AS payroll_present,"
                "s.case_no AS scheduling_case_no,s.aggregate_version,"
                "s.generation_counter,s.effective_generation_id,"
                "EXISTS(SELECT 1 FROM case_staff_assignments a "
                "WHERE a.case_no=o.case_no) AS assignment_exists "
                "FROM orders o LEFT JOIN clients c ON c.case_no=o.case_no "
                "LEFT JOIN scheduling_aggregates s "
                "ON s.case_no=o.case_no WHERE o.case_no=%s" + suffix,
                (case_no,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        scheduling_present = row["scheduling_case_no"] is not None
        assignment_exists = bool(row["assignment_exists"])
        scheduling_pristine = (
            not assignment_exists
            and (
                not scheduling_present
                or (
                    int(row["aggregate_version"] or 0) == 0
                    and int(row["generation_counter"] or 0) == 0
                    and row["effective_generation_id"] is None
                )
            )
        )
        service_days = row["service_days"]
        client_name = row["client_name"]
        normalized_client_name = (
            str(client_name).strip()
            if client_name is not None and str(client_name).strip()
            else None
        )
        return OrderIntakeTermsBootstrapFacts(
            case_no=str(row["case_no"]),
            status=OrderLifecycleStatus(str(row["status"])),
            lifecycle_version=int(row["lifecycle_version"]),
            start_date=row["start_date"],
            service_days=None if service_days is None else int(service_days),
            actual_start_date=row["actual_start_date"],
            service_data_locked=bool(row["service_data_locked"]),
            client_finance_present=bool(row["client_finance_present"]),
            payroll_present=bool(row["payroll_present"]),
            scheduling_present=scheduling_present or assignment_exists,
            scheduling_pristine=scheduling_pristine,
            client_name=normalized_client_name,
            service_hours_per_day=None if row['service_hours_per_day'] is None else float(row['service_hours_per_day']),
            service_start_time=_mysql_time(row['service_start_time']),
            service_end_time=_mysql_time(row['service_end_time']),
            service_end_day_offset=row['service_end_day_offset'],
        )

    def prelock_matching_plan(self, case_no):
        from infrastructure.mysql.precontract_matching_plan_sync import prelock_matching_staff
        self._prelocked_matching_staff = prelock_matching_staff(self._connection, case_no)

    def sync_matching_plan(self, case_no, *, actor):
        from infrastructure.mysql.precontract_matching_plan_sync import sync_precontract_matching_plan_on_order_dates_change
        return sync_precontract_matching_plan_on_order_dates_change(self._connection, case_no, actor=actor, prelocked_staff_ids=self._prelocked_matching_staff)

    def update_early_terms(
        self,
        case_no: str,
        expected_lifecycle_version: int,
        start_date: date,
        service_days: int,
        *,
        update_start_date: bool,
        update_service_days: bool,
        service_time: IntakeServiceTime | None = None,
    ) -> int:
        assignments: list[str] = []
        parameters: list[object] = []
        if update_start_date:
            assignments.append("start_date=%s")
            parameters.append(start_date)
        if update_service_days:
            assignments.append("service_days=%s")
            parameters.append(service_days)
        if service_time is not None:
            assignments.extend(('service_hours_per_day=%s', 'service_start_time=%s', 'service_end_time=%s', 'service_end_day_offset=%s'))
            parameters.extend((service_time.service_hours_per_day, service_time.start_time,
                               service_time.end_time, service_time.end_day_offset))
        if not assignments:
            raise RuntimeError("order_intake_terms_bootstrap_nothing_to_write")
        assignments.append("lifecycle_version=lifecycle_version+1")
        parameters.extend((case_no, expected_lifecycle_version))
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET "
                + ",".join(assignments)
                + " WHERE case_no=%s AND lifecycle_version=%s",
                tuple(parameters),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("order_intake_terms_bootstrap_write_conflict")
        return expected_lifecycle_version + 1

    def update_missing_client_name(self, case_no: str, client_name: str) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE clients SET name=%s WHERE case_no=%s "
                "AND (name IS NULL OR TRIM(name)='')",
                (client_name, case_no),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("order_intake_client_name_write_conflict")

    def complete_intake(
        self,
        case_no: str,
        expected_lifecycle_version: int,
    ) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status=%s,lifecycle_version=lifecycle_version+1 "
                "WHERE case_no=%s AND lifecycle_version=%s AND status=%s",
                (
                    OrderLifecycleStatus.DISCUSSION.value,
                    case_no,
                    expected_lifecycle_version,
                    OrderLifecycleStatus.PENDING_COMPLETION.value,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("order_intake_completion_write_conflict")
        return expected_lifecycle_version + 1

    def load_receipt(self, family: str, key: str, *, for_update: bool = True):
        if for_update:
            return self._receipts.load_receipt(family, key)
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_fingerprint,result_snapshot FROM admin_command_receipts "
                "WHERE command_family=%s AND idempotency_key=%s", (family, key),
            )
            return cursor.fetchone()

    def save_receipt(
        self,
        family: str,
        key: str,
        request_fingerprint: str,
        preview_fingerprint: str,
        actor: str,
        reason: str,
        result: dict[str, object],
    ) -> None:
        self._receipts.save_receipt(
            family,
            key,
            request_fingerprint,
            preview_fingerprint,
            actor,
            reason,
            result,
        )


__all__ = ["MySqlOrderIntakeTermsBootstrapRepository"]
