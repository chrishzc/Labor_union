"""
File: service_date_confirmation_repository.py
Description: 實作 confirmed service dates persistence 與 typed borrowed owner read。
"""

from __future__ import annotations

from dataclasses import asdict, replace
import json
from subsystems.scheduling.precontract_matching_plan_sync_contracts import MatchingPlanSyncResult

from domains.scheduling.assignment_plan import first_shift_conflict
from infrastructure.mysql.scheduling_occupancy_facts import load_case_service_time, load_occupancy_snapshot

from datetime import timedelta

from pymysql.err import IntegrityError

from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from subsystems.orders.historical_restart_arrangement import (
    HistoricalRestartArrangementLifecycleFacts,
    HistoricalRestartArrangementReceipt,
)
from infrastructure.mysql.order_terms_read_model import (
    _load_lifecycle,
    _order_facts,
    select_order,
)
from infrastructure.mysql.order_lifecycle_impact_writer import (
    persist_order_lifecycle_impact,
    persist_order_lifecycle_projection,
)
from infrastructure.mysql.payroll_terms_writer import (
    load_historical_restart_arrangement_rates,
    persist_historical_restart_arrangement_rates,
)
from infrastructure.mysql.scheduling_replacement_writer import (
    persist_scheduling_replacement,
)
from subsystems.orders.service_date_confirmation_workflow import (
    RestartSchedulingAssignmentFacts,
    ServiceDateConfirmationFacts,
    ServiceDateConfirmationReceipt,
)


class MySqlServiceDateConfirmationRepository:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._prelocked_matching_staff = ()

    def bind_prelocked_matching_staff(self, staff_ids):
        self._prelocked_matching_staff = tuple(staff_ids)

    def load(self, case_no, *, lock=False):
        lock_clause = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.lifecycle_version,o.start_date,o.actual_start_date,o.service_days,"
                "o.service_hours_per_day,"
                "COALESCE(g.aggregate_version,0) AS scheduling_version "
                "FROM orders o LEFT JOIN scheduling_aggregates g ON g.case_no=o.case_no "
                "WHERE o.case_no=%s" + lock_clause,
                (case_no,),
            )
            order = cursor.fetchone()
            if not order:
                raise ValueError("service_date_confirmation_case_not_found")
            cursor.execute(
                "SELECT id,version,order_version FROM confirmed_service_date_versions "
                "WHERE case_no=%s AND is_current=1" + lock_clause,
                (case_no,),
            )
            current = cursor.fetchone()
            current_dates = self._dates(cursor, current["id"], lock=lock) if current else ()
            effective_dates = self._effective_service_dates(cursor, case_no, order, lock=lock)
            restart_generation, restart_assignments = self._restart_scheduling_source(
                cursor, case_no, int(order["service_days"]), lock=lock
            )
            first_schedule_basis_dates = ()
            first_schedule_adjusted_days = ()
            if current and not effective_dates and restart_generation is not None:
                from infrastructure.mysql.service_date_adjustment_repository import load_first_schedule_dates
                baseline, first_schedule_adjusted_days = load_first_schedule_dates(cursor, case_no, lock=lock)
                first_schedule_basis_dates = tuple(day.service_date for day in baseline)
        return ServiceDateConfirmationFacts(
            str(order["case_no"]),
            int(order["lifecycle_version"] or 0),
            int(order["scheduling_version"] or 0),
            int(order["service_days"]),
            effective_dates,
            self._selectable_dates(order),
            int(current["version"]) if current else None,
            current_dates,
            restart_generation,
            restart_assignments,
            float(order["service_hours_per_day"]),
            int(current["order_version"]) if current else None,
            effective_service_dates=effective_dates,
            first_schedule_basis_dates=first_schedule_basis_dates,
            first_schedule_adjusted_days=first_schedule_adjusted_days,
        )

    def load_service_dates(
        self, case_no: str, *, for_update: bool = False
    ) -> ServiceDateConfirmationFacts:
        """Expose the owner root through the shared typed M3 read port."""

        return self.load(case_no, lock=for_update)

    def load_arrangement_lifecycle(self, case_no, *, lock):
        with self._connection.cursor() as cursor:
            order = select_order(cursor, case_no, lock=lock)
            lifecycle = _load_lifecycle(cursor, order, lock)
            cursor.execute(
                "SELECT control_key FROM order_lifecycle_control_state "
                "WHERE case_no=%s AND control_type='human_hold' "
                "AND state='active' AND scope IN ('order','enter_service')"
                + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            if cursor.fetchone() is not None:
                raise ValueError("historical_arrangement_enter_service_hold_blocked")
            return HistoricalRestartArrangementLifecycleFacts(
                _order_facts(order), lifecycle,
            )

    def persist_arrangement_lifecycle(self, command):
        with self._connection.cursor() as cursor:
            persist_order_lifecycle_impact(cursor, command)
            try:
                persist_order_lifecycle_projection(cursor, command)
            except RuntimeError as error:
                if str(error) == "order_version_conflict":
                    raise ValueError("historical_arrangement_stale_version") from error
                raise

    def lock_arrangement_staff(self, staff_ids):
        if staff_ids != tuple(sorted(set(staff_ids))) or not staff_ids:
            raise ValueError("historical_arrangement_staff_set_invalid_blocked")
        placeholders = ",".join("%s" for _ in staff_ids)
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT s.id,s.status,COALESCE(l.lifecycle_state,'active') AS lifecycle_state "
                "FROM staff s LEFT JOIN staff_lifecycle_states l ON l.staff_id=s.id "
                f"WHERE s.id IN ({placeholders}) ORDER BY s.id FOR UPDATE",
                staff_ids,
            )
            rows = tuple(cursor.fetchall())
        if tuple(int(row["id"]) for row in rows) != staff_ids or any(
            row["status"] != "active" or row["lifecycle_state"] == "retired"
            for row in rows
        ):
            raise ValueError("historical_arrangement_staff_ineligible_blocked")

    def validate_arrangement_availability(self, candidate, *, lock: bool) -> None:
        staff_ids = tuple(sorted({item.staff_id for item in candidate.assignments}))
        first_service_date = min(day for item in candidate.assignments for day in item.service_dates)
        with self._connection.cursor() as cursor:
            placeholders = ",".join("%s" for _ in staff_ids)
            cursor.execute(
                "SELECT s.id,s.status,COALESCE(l.lifecycle_state,'active') AS lifecycle_state "
                "FROM staff s LEFT JOIN staff_lifecycle_states l ON l.staff_id=s.id "
                f"WHERE s.id IN ({placeholders}) ORDER BY s.id"
                + (" FOR UPDATE" if lock else ""),
                staff_ids,
            )
            rows = tuple(cursor.fetchall())
            if tuple(int(row["id"]) for row in rows) != staff_ids or any(
                row["status"] != "active" or row["lifecycle_state"] == "retired"
                for row in rows
            ):
                raise ValueError("historical_arrangement_staff_ineligible_blocked")
            occupied, _ = load_occupancy_snapshot(
                cursor, staff_ids, candidate.case_no, lock=lock, actual_start_date=first_service_date,
            )
            service_time = load_case_service_time(cursor, candidate.case_no, lock=lock)
        if first_shift_conflict(candidate.case_no, service_time, candidate.assignments, occupied):
            raise ValueError("historical_arrangement_occupancy_conflict")

    def arrangement_rate_fingerprint(self, candidate, *, lock):
        with self._connection.cursor() as cursor:
            policies = load_historical_restart_arrangement_rates(
                cursor, candidate.case_no, candidate.assignments, lock=lock,
            )
        return fingerprint_payload({"rates": policies})

    def replay_arrangement(self, key, command_fingerprint, *, lock):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT command_family,command_fingerprint,preview_fingerprint,"
                "result_snapshot FROM scheduling_command_receipts "
                "WHERE idempotency_key=%s" + (" FOR UPDATE" if lock else ""),
                (key,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        if (
            row["command_family"] != "orders_historical_restart_arrangement"
            or row["command_fingerprint"] != command_fingerprint
        ):
            raise ValueError("historical_arrangement_idempotency_conflict")
        stored = row["result_snapshot"]
        payload = json.loads(stored) if isinstance(stored, str) else stored
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("assignment_ids"), dict)
            or not isinstance(payload.get("case_no"), str)
            or not payload["case_no"]
            or not isinstance(payload.get("scheduling_version"), int)
            or not isinstance(payload.get("generation_number"), int)
            or not payload["assignment_ids"]
            or any(
                not isinstance(value, int) or value <= 0
                for value in payload["assignment_ids"].values()
            )
        ):
            raise ValueError("historical_arrangement_receipt_integrity_blocked")
        assignment_ids = payload["assignment_ids"]
        return HistoricalRestartArrangementReceipt(
            str(payload["case_no"]),
            int(payload["scheduling_version"]),
            int(payload["generation_number"]),
            tuple(int(value) for _, value in sorted(assignment_ids.items())),
            PreviewFingerprint(str(row["preview_fingerprint"])),
        )

    def persist_arrangement(self, command):
        with self._connection.cursor() as cursor:
            policies = load_historical_restart_arrangement_rates(
                cursor, command.candidate.case_no,
                command.candidate.assignments, lock=True,
            )
            try:
                result = persist_scheduling_replacement(cursor, command)
            except IntegrityError as error:
                if error.args and error.args[0] == 1062:
                    detail = str(error)
                    if (
                        "uq_staff_schedule_effective_date" in detail
                        or "scheduling_effective_occupancy.PRIMARY" in detail
                    ):
                        raise ValueError("historical_arrangement_occupancy_conflict") from error
                    if (
                        "uq_scheduling_command_receipt_key" in detail
                        or "uq_scheduling_rebuild_idempotency" in detail
                    ):
                        raise ValueError("historical_arrangement_idempotency_conflict") from error
                raise
            persist_historical_restart_arrangement_rates(cursor, policies, result)
        resolved = result.assignment_resolution.assignment_id_by_candidate_key
        return HistoricalRestartArrangementReceipt(
            command.candidate.case_no,
            result.scheduling_version,
            command.candidate.generation_number,
            tuple(resolved[item.candidate_key] for item in command.candidate.assignments),
            command.preview_fingerprint,
        )

    def replay(self, idempotency_key, command_fingerprint, *, actor, reason, for_update=False):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT r.command_fingerprint,v.* FROM confirmed_service_date_receipts r "
                "JOIN confirmed_service_date_versions v ON v.id=r.confirmed_version_id "
                "WHERE r.idempotency_key=%s" + (" FOR UPDATE" if for_update else ""),
                (idempotency_key,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            if row["command_fingerprint"] != command_fingerprint:
                raise ValueError("service_date_confirmation_idempotency_conflict")
            if (
                row["confirmed_by_actor_id"] != actor
                or row["reason"] != reason
            ):
                raise ValueError("service_date_confirmation_idempotency_conflict")
            dates = self._dates(cursor, row["id"], lock=for_update)
        receipt = _receipt(row, dates)
        from infrastructure.mysql.admin_command_repository import AdminCommandRepository
        stored = AdminCommandRepository(self._connection).load_receipt("service_date_matching_sync", idempotency_key)
        if stored:
            if stored["request_fingerprint"] != command_fingerprint:
                raise ValueError("service_date_confirmation_idempotency_conflict")
            value = stored["result_snapshot"]
            receipt = replace(receipt, matching_plan_sync=MatchingPlanSyncResult.from_snapshot(json.loads(value) if isinstance(value, str) else value))
        return receipt

    def save(
        self, candidate, *, actor, reason, idempotency_key, command_fingerprint,
        staff_ids: tuple[int | None, ...] = (), sync_matching_plan: bool = True,
    ):
        if staff_ids and len(staff_ids) != len(candidate.service_dates):
            raise ValueError("service_date_confirmation_staff_count_mismatch")
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE confirmed_service_date_versions SET is_current=NULL,invalidated_at_utc=UTC_TIMESTAMP(6) "
                "WHERE case_no=%s AND is_current=1",
                (candidate.case_no,),
            )
            cursor.execute(
                "SELECT COALESCE(MAX(version),0)+1 AS next_version FROM confirmed_service_date_versions "
                "WHERE case_no=%s FOR UPDATE",
                (candidate.case_no,),
            )
            version = int(cursor.fetchone()["next_version"])
            cursor.execute(
                "INSERT INTO confirmed_service_date_versions "
                "(case_no,version,order_version,scheduling_version,service_day_count,service_date_fingerprint,"
                "is_current,confirmed_by_actor_id,reason) VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s)",
                (candidate.case_no, version, candidate.order_version, candidate.scheduling_version,
                 candidate.contracted_service_days, candidate.fingerprint.value, actor, reason or None),
            )
            version_id = int(cursor.lastrowid)
            if staff_ids:
                cursor.executemany(
                    "INSERT INTO confirmed_service_date_days (confirmed_version_id,ordinal,service_date,staff_id) "
                    "VALUES (%s,%s,%s,%s)",
                    [(version_id, index, day, staff_ids[index - 1])
                     for index, day in enumerate(candidate.service_dates, start=1)],
                )
            else:
                cursor.executemany(
                    "INSERT INTO confirmed_service_date_days (confirmed_version_id,ordinal,service_date) VALUES (%s,%s,%s)",
                    [(version_id, index, value) for index, value in enumerate(candidate.service_dates, start=1)],
                )
            cursor.execute(
                "INSERT INTO confirmed_service_date_receipts "
                "(idempotency_key,command_fingerprint,confirmed_version_id,actor_id) VALUES (%s,%s,%s,%s)",
                (idempotency_key, command_fingerprint, version_id, actor),
            )
            sync_negotiation_order_service_date_bounds(
                cursor, candidate.case_no, candidate.service_dates,
            )
        plan_sync = None
        if sync_matching_plan:
            from infrastructure.mysql.precontract_matching_plan_sync import sync_precontract_matching_plan_on_order_dates_change
            plan_sync = sync_precontract_matching_plan_on_order_dates_change(self._connection, candidate.case_no, actor=actor, prelocked_staff_ids=self._prelocked_matching_staff)
            if plan_sync is not None:
                from infrastructure.mysql.admin_command_repository import AdminCommandRepository
                AdminCommandRepository(self._connection).save_receipt("service_date_matching_sync", idempotency_key, command_fingerprint, candidate.fingerprint.value, actor, reason, asdict(plan_sync))
        return ServiceDateConfirmationReceipt(
            candidate.case_no,
            version,
            candidate.order_version,
            candidate.scheduling_version,
            candidate.service_dates,
            candidate.fingerprint,
            matching_plan_sync=plan_sync,
        )

    @staticmethod
    def _dates(cursor, version_id, *, lock=False):
        cursor.execute(
            "SELECT service_date FROM confirmed_service_date_days WHERE confirmed_version_id=%s "
            "ORDER BY ordinal" + (" FOR UPDATE" if lock else ""),
            (version_id,),
        )
        return tuple(row["service_date"] for row in cursor.fetchall())

    @staticmethod
    def _effective_service_dates(cursor, case_no, order, *, lock=False):
        cursor.execute(
            "SELECT s.work_date,s.service_hours_override FROM staff_schedule s JOIN scheduling_aggregates g "
            "ON g.effective_generation_id=s.generation_id WHERE g.case_no=%s "
            "AND s.effective_marker=1 AND s.is_work_day=1 ORDER BY s.work_date"
            + (" FOR UPDATE" if lock else ""),
            (case_no,),
        )
        rows = cursor.fetchall()
        dates = tuple(dict.fromkeys(row["work_date"] for row in rows))
        if len(dates) == int(order["service_days"]) or any(row.get("service_hours_override") is not None for row in rows):
            return dates
        return ()

    @staticmethod
    def _selectable_dates(order):
        start_date = order["actual_start_date"] or order["start_date"]
        return tuple(
            start_date + timedelta(days=offset)
            for offset in range(int(order["service_days"]) * 7 + 30)
        )

    @staticmethod
    def _restart_scheduling_source(cursor, case_no, contracted_days, *, lock=False):
        lock_clause = " FOR UPDATE" if lock else ""
        cursor.execute(
            "SELECT generation.generation_number, "
            "JSON_EXTRACT(restart_event.facts_snapshot,'$.matching_binding') AS matching_binding "
            "FROM scheduling_aggregates aggregate "
            "JOIN scheduling_generations generation ON generation.id=aggregate.effective_generation_id "
            "JOIN scheduling_command_receipts restart_receipt "
            "ON restart_receipt.resulting_generation_id=generation.id "
            "AND restart_receipt.case_no=aggregate.case_no "
            "AND restart_receipt.command_family='orders_historical_precision_restart' "
            "LEFT JOIN order_lifecycle_state_events restart_event "
            "ON restart_event.case_no=aggregate.case_no "
            "AND restart_event.idempotency_key=restart_receipt.idempotency_key "
            "AND restart_event.trigger_event='orders_historical_precision_restart' "
            "WHERE aggregate.case_no=%s AND generation.status='effective' "
            "AND generation.effective_marker=1 "
            "AND NOT EXISTS (SELECT 1 FROM case_staff_assignments current_assignment "
            "WHERE current_assignment.generation_id=generation.id)" + lock_clause,
            (case_no,),
        )
        generation = cursor.fetchone()
        if generation is None:
            return None, ()
        if generation.get("matching_binding") is not None:
            binding = json.loads(generation["matching_binding"])
            cursor.execute(
                "SELECT segment.id,segment.staff_id,staff.name AS staff_name "
                "FROM caregiver_matching_plans plan "
                "JOIN caregiver_matching_plan_segments segment ON segment.plan_id=plan.id "
                "JOIN staff ON staff.id=segment.staff_id "
                "WHERE plan.case_no=%s AND plan.id=%s AND plan.version=%s "
                "AND plan.is_active=1 AND plan.status='proposed' "
                "ORDER BY segment.segment_order" + lock_clause,
                (case_no, binding["plan_id"], binding["plan_version"]),
            )
            segments = tuple(cursor.fetchall())
            if (len(segments) != 1 or segments[0]["id"] != binding["segment_id"]
                or segments[0]["staff_id"] != binding["staff_id"]):
                raise ValueError("historical_arrangement_matching_plan_conflict")
            assignment = RestartSchedulingAssignmentFacts(
                binding["source_assignment_id"], segments[0]["staff_id"], 1,
                contracted_days, segments[0]["staff_name"],
            )
            return int(generation["generation_number"]), (assignment,)
        # Receipts committed before matching plans were bound retain their original source.
        cursor.execute(
            "SELECT evidence.assignment_id,evidence.staff_id,evidence.caregiver_ordinal,"
            "staff.name AS staff_name,"
            "COUNT(schedule.id) AS service_day_count "
            "FROM historical_order_adoption_receipts receipt "
            "JOIN historical_order_pairing_evidence evidence ON evidence.receipt_id=receipt.id "
            "JOIN staff ON staff.id=evidence.staff_id "
            "LEFT JOIN staff_schedule schedule ON schedule.assignment_id=evidence.assignment_id "
            "AND schedule.is_work_day=1 "
            "WHERE receipt.id=(SELECT MAX(candidate.id) FROM historical_order_adoption_receipts candidate "
            "WHERE candidate.case_no=%s AND candidate.outcome='adopted') "
            "AND evidence.staff_id IS NOT NULL "
            "GROUP BY evidence.assignment_id,evidence.staff_id,evidence.caregiver_ordinal,staff.name "
            "ORDER BY evidence.caregiver_ordinal" + lock_clause,
            (case_no,),
        )
        rows = tuple(cursor.fetchall())
        assignments = tuple(
            RestartSchedulingAssignmentFacts(
                None if row["assignment_id"] is None else int(row["assignment_id"]),
                int(row["staff_id"]),
                index,
                contracted_days if len(rows) == 1 else int(row["service_day_count"]),
                str(row["staff_name"]),
            )
            for index, row in enumerate(rows, start=1)
        )
        return int(generation["generation_number"]), assignments


def sync_negotiation_order_service_date_bounds(
    cursor, case_no: str, service_dates: tuple,
) -> None:
    """Keep negotiation orders' planned bounds aligned with saved service dates."""
    if not service_dates:
        return
    cursor.execute(
        "UPDATE orders SET start_date=%s, end_date=%s "
        "WHERE case_no=%s AND status='洽談中' AND actual_start_date IS NULL "
        "AND NOT EXISTS ("
        "SELECT 1 FROM scheduling_aggregates g "
        "JOIN staff_schedule s ON s.generation_id=g.effective_generation_id "
        "WHERE g.case_no=orders.case_no AND s.effective_marker=1 AND s.is_work_day=1"
        ")",
        (min(service_dates), max(service_dates), case_no),
    )


def _receipt(row, dates):
    return ServiceDateConfirmationReceipt(
        str(row["case_no"]),
        int(row["version"]),
        int(row["order_version"]),
        int(row["scheduling_version"]),
        dates,
        PreviewFingerprint(str(row["service_date_fingerprint"])),
    )
