"""
File: payroll_rebuild_repository.py
Description: 提供獨立 Payroll 重建與月度匯總查詢的 MySQL 配接器。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from typing import Iterator

from pymysql.err import IntegrityError, OperationalError

from domains.payroll.calculation import (
    AssignmentRateSnapshot,
    OfficialAssignmentServiceFacts,
    PayrollAdjustment,
    PayrollPolicyKind,
    PayrollTerms,
    ordered_payroll_fully_subsidized,
)
from domains.payroll.monthly_aggregation import (
    MonthlyPayrollDirection,
    MonthlyPayrollObligationFact,
    build_staff_monthly_payroll_summary,
)
from domains.payroll.historical_calculation import HistoricalCasePayrollCandidate
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.client_finance.subsidy_coverage import (
    default_subsidy_hour_cap, is_full_subsidy_case, normalize_subsidy_policy_identity,
)
from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)
from infrastructure.mysql.service_date_adjustment_repository import load_holiday_priced_service_dates, load_payroll_service_dates
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.payroll.rebuild_workflow import (
    CompletedPayrollBackfillResult,
    ExistingServicePayOwner,
    ExistingStaffObligation,
    PayrollRebuildFacts,
    PayrollRebuildPersistence,
    PayrollRebuildReceipt,
    PayrollRebuildWorkflow,
    payroll_backfill_source_reason,
    StaffObligationActionKind,
    StoredPayrollReceipt,
)

_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})


class PayrollRebuildRepositoryUnavailable(RuntimeError):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class PayrollRebuildMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            _raise_repository_error(error)

    def commit(self) -> None:
        try:
            super().commit()
        except OperationalError as error:
            _raise_repository_error(error)


class MySqlPayrollRebuildRepository:
    def __init__(self, connection, *, finalize_projected_due_date: bool = False,
                 checked_detail_correction: bool = False,
                 preflight_service_hours: bool = False) -> None:
        self._connection = connection
        self._finalize_projected_due_date = finalize_projected_due_date
        self._checked_detail_correction = checked_detail_correction
        self._preflight_service_hours = preflight_service_hours

    def synchronize_installments(self, case_no, payroll):
        from infrastructure.mysql.payroll_installments import persist_payroll_installments
        with self._connection.cursor() as cursor:
            persist_payroll_installments(cursor, case_no, payroll)

    def load(self, case_no: str, *, for_update: bool) -> PayrollRebuildFacts:
        if for_update and self._preflight_service_hours:
            raise ValueError("payroll_preflight_read_cannot_lock")
        with _cursor(self._connection) as cursor:
            root = _load_root(cursor, case_no, for_update, missing_payroll_ok=self._checked_detail_correction)
            assignments = _load_assignments(cursor, root, for_update)
            from infrastructure.mysql.pricing_configuration_repository import (
                find_service_shortening_pricing_basis, load_case_ordered_service_plans,
            )
            plans = (
                load_case_ordered_service_plans(cursor, root, lock=for_update)
                if root.get("pricing_override_event_id") is not None else ()
            )
            confirmed_shortening = bool(plans and (
                root.get("order_status") == OrderLifecycleStatus.CANCELLED
                or find_service_shortening_pricing_basis(cursor, {
                    **root, "status": root.get("order_status"),
                }, lock=for_update) is not None
            ))
            if plans:
                root = dict(root, ordered_pricing_plans=plans, confirmed_plan_shortening=confirmed_shortening)
            slices = None
            if plans and root["effective_generation_id"] is not None:
                from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
                slices = load_current_financial_slices(
                    cursor, case_no, int(root["effective_generation_id"]), lock=for_update)
            if slices is None:
                schedules = _load_schedules(
                    cursor, root, assignments, for_update,
                    include_service_hours=self._preflight_service_hours or bool(plans),
                )
            else:
                from infrastructure.mysql.order_terms_read_model import (
                    is_holiday_pricing_excluded, load_financial_slice_holidays, project_financial_slice_holidays,
                )
                holiday_order = {"case_no": case_no, "status": root.get("order_status")}
                slices = (project_financial_slice_holidays(slices, ()) if
                          is_holiday_pricing_excluded(cursor, holiday_order, lock=for_update)
                          else load_financial_slice_holidays(cursor.connection, slices, lock=for_update))
                schedules = _financial_slice_schedules(slices, assignments)
                original_floor_fees = ()
                if _integer_ntd(root["floor_fee"]):
                    from infrastructure.mysql.terms_financial_slices import load_current_financial_floor_fees
                    original_floor_fees = load_current_financial_floor_fees(
                        cursor, case_no, int(root["effective_generation_id"]), lock=for_update)
                    if not original_floor_fees:
                        raise ValueError("payroll_financial_slice_floor_fee_basis_required")
                root = dict(root, financial_service_slices=slices,
                            original_assignment_floor_fees=original_floor_fees)
            rates = _load_rates(cursor, assignments, for_update)
            rates = _apply_explicit_case_rate(
                cursor,
                case_no,
                rates,
                for_update,
            )
            adjustments = _load_adjustments(cursor, assignments, for_update)
            obligations = _load_obligations(cursor, case_no, for_update)
            finalize = self._finalize_projected_due_date
            if finalize:
                from infrastructure.mysql.accounting_due_date import case_has_staff_payout

                finalize = not case_has_staff_payout(cursor, case_no, for_update=for_update)
            from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, payroll_tiers
            pricing = load_case_pricing(cursor, root, lock=for_update)
        facts = _rebuild_facts(
            root,
            assignments,
            schedules,
            rates,
            adjustments,
            obligations,
            pricing,
            finalize_projected_due_date=finalize,
        )
        return facts

    def find_receipt(self, key):
        with _cursor(self._connection) as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def find_legacy_backfill_created_assignment_ids(
        self, key: IdempotencyKey, receipt: PayrollRebuildReceipt,
    ) -> tuple[int, ...]:
        event_keys = tuple(_payroll_child_key(key, "event", index) for index in range(1, receipt.action_count + 1))
        if not event_keys:
            return ()
        placeholders = ",".join(["%s"] * len(event_keys))
        with _cursor(self._connection) as cursor:
            cursor.execute(
                "SELECT assignment_id FROM staff_obligation_events "
                "WHERE case_no=%s AND resulting_payroll_version=%s AND event_type='established' "
                f"AND idempotency_key IN ({placeholders}) ORDER BY id",
                (receipt.case_no, receipt.payroll_version, *event_keys),
            )
            return tuple(int(row["assignment_id"]) for row in cursor.fetchall())

    def resolve_handover_obligations(
        self, facts: PayrollRebuildFacts, *, for_update: bool, keep_unmatched: bool = False,
    ) -> PayrollRebuildFacts:
        """Match immutable paid roots to their current same-caregiver family."""
        from infrastructure.mysql.order_terms_read_model import _select_payroll_assignment_ancestry
        assignments = tuple({"id": _parse_assignment_identity(item.assignment_identity), "staff_id": item.staff_id}
                            for item in facts.service_facts)
        with _cursor(self._connection) as cursor:
            ancestry = _select_payroll_assignment_ancestry(cursor, facts.case_no, assignments, for_update)
        resolved = []
        for obligation in facts.existing_obligations:
            source = _parse_assignment_identity(obligation.assignment_identity)
            matches = [item["id"] for item in assignments
                       if source == item["id"] or source in ancestry[item["id"]]]
            if len(matches) == 1:
                resolved.append(replace(obligation, assignment_identity=_assignment_identity(matches[0])))
            elif not matches and (keep_unmatched or obligation.amount_due.is_zero):
                resolved.append(obligation)
            else:
                raise ValueError("payroll_handover_settlement_required")
        return replace(facts, existing_obligations=tuple(resolved))

    def persist_rebuild(self, persistence: PayrollRebuildPersistence) -> None:
        with _cursor(self._connection) as cursor:
            if self._checked_detail_correction:
                from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability
                case_no = persistence.request.case_no
                mutability = classify_staff_obligation_mutability(cursor, case_no, lock=True)
                if any(not mutability.decision(action.obligation_identity).mutable
                       or action.action is StaffObligationActionKind.APPEND_FROZEN_DELTA
                       for action in persistence.preview.actions):
                    raise ValueError("staff_obligation_frozen")
                cursor.execute("INSERT IGNORE INTO payroll_case_accounts(case_no) VALUES(%s)", (case_no,))
            for ordinal, action in enumerate(
                persistence.preview.actions,
                start=1,
            ):
                from infrastructure.mysql.payroll_amount_correction_repository import persist_controlled_payroll_amount
                if (not self._checked_detail_correction
                        and not isinstance(persistence.preview.payroll, HistoricalCasePayrollCandidate)
                        and persist_controlled_payroll_amount(self._connection,cursor,persistence,action)):
                    continue
                if action.action is StaffObligationActionKind.UNCHANGED:
                    continue
                _persist_action(cursor, persistence, action, ordinal,
                                checked_detail_correction=self._checked_detail_correction)
            _advance_version(cursor, persistence)
            if persistence.synchronize_due_date:
                _sync_projected_order_due_date(cursor, persistence)
            _append_outbox(cursor, persistence)
            _insert_receipt(cursor, persistence)
            from infrastructure.mysql.payroll_installments import persist_payroll_installments
            if (persistence.synchronize_funding
                    and not isinstance(persistence.preview.payroll, HistoricalCasePayrollCandidate)):
                assigned = frozenset(action.assignment_identity for action in persistence.preview.actions)
                untouched = frozenset(
                    item.assignment_identity for item in persistence.preview.payroll.assignments
                    if persistence.created_assignments_only and item.assignment_identity not in assigned
                )
                persist_payroll_installments(
                    cursor, persistence.request.case_no, persistence.preview.payroll, unchanged_paid=untouched,
                )

    def query_staff_month(self, staff_id: int, year: int, month: int):
        month_start, month_end = _month_range(year, month)
        with _cursor(self._connection) as cursor:
            cursor.execute(
                _MONTHLY_OBLIGATIONS_SQL,
                (staff_id, month_start, month_end),
            )
            rows = tuple(cursor.fetchall())
        facts = tuple(_monthly_fact(row) for row in rows)
        return build_staff_monthly_payroll_summary(
            staff_id,
            year,
            month,
            facts,
        )


@contextmanager
def _cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except (OperationalError, IntegrityError) as error:
        _raise_repository_error(error)


def _raise_repository_error(error) -> None:
    code = int(error.args[0]) if error.args else 0
    retryable = code in _RETRYABLE_MYSQL_CODES or code == 1062
    message = "Payroll rebuild storage is temporarily unavailable."
    if not retryable:
        message = "Payroll rebuild storage transaction failed."
    raise PayrollRebuildRepositoryUnavailable(
        message,
        retryable=retryable,
    ) from error


def fill_completed_payroll_gaps(connection, case_no, *, actor, key, correlation_id) -> CompletedPayrollBackfillResult:
    """Customer cash alone protects existing amounts, not absence of a staff payable."""
    from infrastructure.mysql.accounting_freeze import (
        classify_staff_obligation_mutability,
    )
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    repository = MySqlPayrollRebuildRepository(connection)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.status,o.actual_end_date,o.staff_payment_due_date,c.identity_status "
            "FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s FOR UPDATE", (case_no,),
        )
        order = cursor.fetchone()
        if not order or order["status"] != OrderLifecycleStatus.COMPLETED:
            return CompletedPayrollBackfillResult("skipped", "payroll_backfill_order_not_completed")
        cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
        cursor.fetchone()
        mutability = classify_staff_obligation_mutability(cursor, case_no, lock=True)
        if mutability.root_closed:
            return CompletedPayrollBackfillResult("skipped", "payroll_completion_existing_accounting_protected")
        try:
            facts = repository.load(case_no, for_update=True)
        except ValueError as error:
            return CompletedPayrollBackfillResult("skipped", payroll_backfill_source_reason(error))
        owners = lock_service_pay_owners(connection, case_no)
        # The intervened completion path fills gaps without replacing a stored date.
        scheme = MySqlAccountingWorkspaceState(connection).subsidy_plan(case_no, for_update=True).selected_scheme
        identity = normalize_subsidy_policy_identity(order["identity_status"] or "")
        projected_due = order["staff_payment_due_date"]
        full_subsidy = (
            query_case_payment_terms(connection, case_no).full_subsidy_eligibility
            if scheme in {"advance", "direct", "split"}
            or (projected_due is not None and _is_projectable_due_date(projected_due) and identity != "非市民")
            else None
        )
        if scheme in {"advance", "direct"} and full_subsidy is not False:
            return CompletedPayrollBackfillResult("skipped", "payroll_completion_funding_conflict")
        due_date = projected_due
        actual_end = order["actual_end_date"]
        if actual_end is not None and due_date is None:
            due_date = funding_due_date(actual_end, directly_subsidized=full_subsidy is True)
        workflow = PayrollRebuildWorkflow(repository, lambda: MySqlUnitOfWork(connection))
        result = workflow.backfill_completed_in_unit_of_work(
            replace(facts, staff_payment_due_date=due_date), owners,
            actor=actor, key=key, correlation_id=correlation_id, assignment_id=None, staff_id=None,
            synchronize_funding=False,
        )
        if result.reason is None and due_date is not None:
            if _complete_unpaid_service_dates(
                cursor, facts, due_date, scheme, order["actual_end_date"],
                advance_version=result.action != "created",
            ):
                effective_assignments = {
                    row.assignment_identity for row in facts.service_facts if row.effective
                }
                has_unprotected_payable = result.action == "created" or any(
                    row.assignment_identity in effective_assignments
                    and mutability.decision(row.obligation_identity).mutable
                    for row in facts.existing_obligations
                )
                if projected_due is None and has_unprotected_payable:
                    sync_unpaid_completed_order_due_date(cursor, case_no, due_date)
            else:
                return replace(result, reason="payroll_completion_due_date_conflict")
        elif result.reason is None:
            return replace(result, reason="payroll_completion_due_date_basis_missing")
        return result


def sync_unpaid_completed_order_due_date(cursor, case_no: str, due_date: date) -> None:
    from infrastructure.mysql.accounting_due_date import staff_payout_evidence_sql

    cursor.execute(
        "UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s AND status='訂單完成' "
        "AND (staff_payment_due_date IS NULL OR DAY(staff_payment_due_date)=15) "
        "AND NOT EXISTS(SELECT 1 FROM staff_obligations evidence WHERE evidence.case_no=orders.case_no "
        f"AND ({staff_payout_evidence_sql('evidence')}))",
        (due_date, case_no),
    )


def _is_projectable_due_date(due_date: date | None) -> bool:
    # Existing service-date correction also recognizes the contractual 15th
    # convention; the obligation has no separate estimate/manual origin field.
    return due_date is None or due_date.day == 15


def _complete_unpaid_service_dates(
    cursor, facts, due_date, scheme, completed_on, *, advance_version: bool,
) -> bool:
    from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability
    from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount
    from infrastructure.mysql.staff_payable_refresh_writer import StaffObligationWriter

    mutability = classify_staff_obligation_mutability(cursor, facts.case_no, lock=True)
    writer = StaffObligationWriter(cursor, mutability)

    assignments = {item.assignment_identity for item in facts.service_facts if item.effective}
    if not assignments:
        return False
    # Preflight every active payable before writing any date. A split with an
    # unconfirmed source or a conflicting prior date belongs to its owner flow.
    cursor.execute(
        "SELECT o.obligation_identity,o.assignment_id,o.due_date,"
        f"{effective_staff_obligation_amount('o')} AS effective_total "
        "FROM staff_obligations o WHERE o.case_no=%s AND o.obligation_kind='service_pay' "
        "AND o.direction='payable_to_staff' AND o.status='open' AND o.amount_due_ntd>0 "
        "ORDER BY o.assignment_id,o.obligation_identity FOR UPDATE", (facts.case_no,),
    )
    obligations = tuple(cursor.fetchall())
    writable = tuple(
        row for row in obligations
        if mutability.decision(row["obligation_identity"]).mutable
        and f"assignment:{row['assignment_id']}" in assignments
    )
    if len({row["assignment_id"] for row in writable}) != len(writable):
        return False
    plans = []
    for row in writable:
        identity = row["obligation_identity"]
        portions = mutability.installments.get(identity, ())
        if portions and sum(part.amount_ntd for part in portions) != row["effective_total"]:
            return False
        parts = []
        for part in portions:
            kind = part.funding_kind
            if kind not in {"client", "subsidy"} or (kind == "subsidy" and scheme != "split"):
                return False
            if not part.decision.mutable or part.amount_ntd <= 0:
                continue
            portion_due = (
                funding_due_date(completed_on, directly_subsidized=kind == "subsidy")
                if completed_on is not None else None
            )
            if portion_due is None:
                return False
            if part.due_date is None:
                parts.append((part.amount_ntd, portion_due, kind))
        root_due = due_date if row["due_date"] is None else None
        if root_due is not None or parts:
            plans.append((row, root_due, parts))
    for row, root_due, parts in plans:
        writer.maintain(row, due_date=root_due, installments=parts)
    if advance_version and plans:
        cursor.execute(
            "UPDATE payroll_case_accounts SET aggregate_version=aggregate_version+1 "
            "WHERE case_no=%s AND aggregate_version=%s", (facts.case_no, facts.payroll_version),
        )
        if cursor.rowcount != 1:
            raise ValueError("payroll_candidate_stale")
    return True


def lock_service_pay_owners(connection, case_no: str, *, for_update: bool = True) -> tuple[ExistingServicePayOwner, ...]:
    lock = " FOR UPDATE" if for_update else ""
    with _cursor(connection) as cursor:
        cursor.execute(
            "SELECT STRAIGHT_JOIN o.assignment_id,o.staff_id,o.status "
            "FROM case_staff_assignments a JOIN staff_obligations o "
            "ON o.assignment_id=a.id AND o.case_no=a.case_no "
            "WHERE a.case_no=%s AND o.obligation_kind='service_pay' AND o.direction='payable_to_staff' "
            "ORDER BY o.assignment_id,o.obligation_identity" + lock,
            (case_no,),
        )
        owners = tuple(
            ExistingServicePayOwner(int(row["assignment_id"]), int(row["staff_id"]), row["status"] == "cancelled")
            for row in cursor.fetchall()
        )
        cursor.execute(
            "SELECT STRAIGHT_JOIN e.assignment_id,e.staff_id "
            "FROM case_staff_assignments a JOIN staff_obligation_events e "
            "ON e.assignment_id=a.id AND e.case_no=a.case_no "
            "LEFT JOIN staff_obligations o ON o.case_no=e.case_no AND o.obligation_identity=e.obligation_identity "
            "WHERE a.case_no=%s AND e.event_type='established' AND e.obligation_kind='service_pay' "
            "AND e.direction='payable_to_staff' AND o.obligation_identity IS NULL "
            "ORDER BY e.assignment_id,e.id" + lock,
            (case_no,),
        )
        return owners + tuple(
            ExistingServicePayOwner(int(row["assignment_id"]), int(row["staff_id"]), True)
            for row in cursor.fetchall()
        )


def _load_root(cursor, case_no, lock, *, missing_payroll_ok=False):
    cursor.execute(_ROOT_SELECT_SQL + _lock_clause(lock), (case_no,))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("invalid_payroll_facts")
    if row["aggregate_version"] is None:
        if not missing_payroll_ok:
            raise ValueError("payroll_case_account_missing")
        row = {**row, "aggregate_version": 0}
    if row["scheduling_case_no"] is None:
        raise ValueError("payroll_scheduling_aggregate_missing")
    if row["effective_generation_id"] is None:
        if row["order_status"] == OrderLifecycleStatus.COMPLETED:
            raise ValueError("payroll_effective_generation_missing")
    elif row["generation_status"] != "effective":
        raise ValueError("payroll_effective_generation_missing")
    return dict(row)


def _load_assignments(cursor, root, lock):
    generation_id = root["effective_generation_id"]
    if generation_id is None:
        return ()
    cursor.execute(
        _ASSIGNMENT_SELECT_SQL + _lock_clause(lock),
        (root["case_no"], generation_id),
    )
    return tuple(cursor.fetchall())


def _load_schedules(cursor, root, assignments, lock, *, include_service_hours=False):
    generation_id = root["effective_generation_id"]
    if generation_id is None:
        return ()
    from infrastructure.mysql.order_terms_read_model import is_holiday_pricing_excluded
    if is_holiday_pricing_excluded(cursor, {"case_no": root["case_no"], "status": root.get("order_status")}, lock=lock):
        return load_payroll_service_dates(
            cursor, generation_id, assignments, int(root["service_days"]), lock=lock,
            include_service_hours=include_service_hours,
        )
    plans = root.get("ordered_pricing_plans", ())
    ordered = {
        "service_day_quotas": tuple(plan.quota for plan in plans),
        "confirmed_plan_shortening": root.get("confirmed_plan_shortening", False),
    } if plans else {}
    return load_holiday_priced_service_dates(
        cursor, generation_id, assignments, int(root["service_days"]),
        Decimal(str(root["service_hours_per_day"])), lock=lock, include_service_hours=include_service_hours,
        **ordered,
    )


def _financial_slice_schedules(slices, assignments):
    # Do not map protected historical payees onto unrelated current owners.
    # Existing settlement/handover owns those rows, not ordinary rebuild.
    payees = {_assignment_identity(row["id"]): int(row["staff_id"]) for row in assignments}
    if set(payees) != {part.payee_assignment_identity for part in slices} or any(
        payees[part.payee_assignment_identity] != part.payee_staff_id for part in slices
    ):
        raise ValueError("payroll_handover_settlement_required")
    unique = {(part.payee_assignment_identity, part.source_date) for part in slices}
    return tuple({"assignment_id": _parse_assignment_identity(owner), "work_date": day}
                 for owner, day in sorted(unique))


def _load_rates(cursor, assignments, lock):
    return _select_assignment_rows(
        cursor,
        _RATE_SELECT_SQL,
        assignments,
        lock,
    )


def _apply_explicit_case_rate(cursor, case_no, rates, lock):
    override = load_explicit_case_service_rate(cursor, case_no, lock=lock)
    if override is None:
        return rates
    return tuple(
        {
            **dict(row),
            "policy_version": override.policy_version,
            "policy_kind": override.policy_kind,
            "hourly_rate_ntd": override.hourly_rate_ntd,
        }
        for row in rates
    )


def _load_adjustments(cursor, assignments, lock):
    if lock and assignments:
        _lock_adjustments(cursor, assignments)
    return _select_assignment_rows(
        cursor,
        _ADJUSTMENT_SELECT_SQL,
        assignments,
        False,
    )


def _lock_adjustments(cursor, assignments) -> None:
    assignment_ids = tuple(int(row["id"]) for row in assignments)
    placeholders = ",".join("%s" for _ in assignment_ids)
    cursor.execute(
        "SELECT id FROM payroll_adjustment_allocations "
        f"WHERE assignment_id IN ({placeholders}) FOR UPDATE",
        assignment_ids,
    )
    cursor.fetchall()


def _load_obligations(cursor, case_no, lock):
    if lock:
        cursor.execute(
            "SELECT obligation_identity FROM staff_obligations "
            "WHERE case_no=%s FOR UPDATE",
            (case_no,),
        )
        cursor.fetchall()
    cursor.execute(_EXISTING_OBLIGATION_SELECT_SQL, (case_no,))
    return tuple(cursor.fetchall())


def _select_assignment_rows(cursor, sql, assignments, lock):
    assignment_ids = tuple(int(row["id"]) for row in assignments)
    if not assignment_ids:
        return ()
    placeholders = ",".join("%s" for _ in assignment_ids)
    cursor.execute(
        sql.format(placeholders) + _lock_clause(lock),
        assignment_ids,
    )
    return tuple(cursor.fetchall())


# Kept cohesive because every Payroll candidate must share one locked snapshot.
def _rebuild_facts(
    root,
    assignments,
    schedules,
    rates,
    adjustments,
    obligations,
    pricing=None,
    *,
    finalize_projected_due_date: bool = False,
):
    schedules_by_assignment = _schedule_index(assignments, schedules)
    adjustments_by_assignment = _amount_index(adjustments)
    service_facts = _service_facts(
        assignments,
        schedules_by_assignment,
    )
    service_dates = tuple(day for assignment in service_facts for day in assignment.service_dates)
    service_end_date = max(service_dates) if service_dates else None
    completed = root.get("order_status") in {
        OrderLifecycleStatus.COMPLETED,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }
    finalize = (
        finalize_projected_due_date and root.get("order_status") == OrderLifecycleStatus.COMPLETED
        and root.get("actual_end_date") is not None
        and _is_projectable_due_date(root.get("staff_payment_due_date"))
        and all(
            not row["payout_history_exists"] and not row.get("handover_corrections_exist")
            and _is_projectable_due_date(row["due_date"]) for row in obligations
        )
    )
    terms = _payroll_terms(root, pricing)
    return PayrollRebuildFacts(
        case_no=str(root["case_no"]),
        payroll_version=int(root["aggregate_version"]),
        service_facts=service_facts,
        rate_snapshots=_rate_snapshots(rates, pricing),
        terms=terms,
        adjustments=(),
        existing_obligations=_existing_obligations(obligations),
        staff_payment_due_date=_payment_due_date(
            root, pricing, len(set(service_dates)) if service_dates else None, service_end_date,
            finalize_projected_due_date=finalize,
            **({"terms": terms, "service_facts": service_facts} if terms.ordered_pricing_plans else {}),
        ),
        order_status=OrderLifecycleStatus(root["order_status"]) if root.get("order_status") else None,
        recalculate_projected_due_date=finalize or (service_end_date is not None and not completed),
    )


def _payment_due_date(
    root, pricing=None, service_day_count=None, service_end_date=None, *, finalize_projected_due_date=False,
    terms=None, service_facts=(),
):
    existing = root.get("staff_payment_due_date")
    actual_end_date = root.get("actual_end_date")
    if (existing is not None and not finalize_projected_due_date
            and (service_end_date is None or actual_end_date is not None)):
        return existing
    completed_on = actual_end_date or service_end_date or root.get("end_date")
    if completed_on is None:
        return existing
    if terms is not None and terms.ordered_pricing_plans and service_facts:
        return funding_due_date(
            completed_on, directly_subsidized=ordered_payroll_fully_subsidized(terms, service_facts),
        )
    identity = root.get("identity_status", root.get("client_identity_status"))
    days = service_day_count if service_day_count is not None else root.get("service_days")
    hours_per_day = root.get("service_hours_per_day")
    hours = Decimal(str(days)) * Decimal(str(hours_per_day)) if days and hours_per_day else None
    limit = pricing.subsidy_hours if pricing is not None else default_subsidy_hour_cap(identity or "")
    full_subsidy = is_full_subsidy_case(identity, hours, limit, floor_fee=root.get("floor_fee"))
    return funding_due_date(completed_on, directly_subsidized=full_subsidy is True)


def _schedule_index(assignments, schedules):
    valid_ids = {int(row["id"]) for row in assignments}
    result = {assignment_id: [] for assignment_id in valid_ids}
    for row in schedules:
        assignment_id = int(row["assignment_id"])
        if assignment_id not in result:
            raise ValueError("official_service_ownership_conflict")
        result[assignment_id].append(row)
    return result


def _amount_index(rows):
    return {
        int(row["assignment_id"]): MoneyNTD(_integer_ntd(row["amount_ntd"]))
        for row in rows
    }


def _service_facts(assignments, schedules):
    return tuple(
        OfficialAssignmentServiceFacts(
            assignment_identity=_assignment_identity(row["id"]),
            staff_id=int(row["staff_id"]),
            service_dates=tuple(
                item["work_date"] for item in schedules[int(row["id"])]
            ),
            holiday_hour_segments=tuple(
                (item["work_date"], offset, hours)
                for item in schedules[int(row["id"])]
                for offset, hours in item.get("holiday_hour_segments", ())
            ),
            service_hours_overrides=tuple(
                (item["work_date"], int(item["service_hours_override"]))
                for item in schedules[int(row["id"])] if item.get("service_hours_override") is not None
            ),
            financial_assignment_identity=next((
                item["financial_assignment_identity"]
                for item in schedules[int(row["id"])]
                if item.get("financial_assignment_identity") is not None
            ), None),
        )
        for row in sorted(assignments, key=lambda item: _assignment_identity(item["id"]))
    )


def _rate_snapshots(rows, pricing=None):
    if pricing is not None:
        from infrastructure.mysql.pricing_configuration_repository import payroll_tiers
        tiers = payroll_tiers(pricing)
    else:
        tiers = None
    return tuple(
        AssignmentRateSnapshot(
            _assignment_identity(row["assignment_id"]),
            str(row["policy_version"]),
            PayrollPolicyKind(str(row["policy_kind"])),
            MoneyNTD(tiers.base_rate if tiers else _integer_ntd(row["hourly_rate_ntd"])),
            tiers,
        )
        for row in rows
    )


def _payroll_terms(root, pricing=None):
    return PayrollTerms(
        int(root["service_days"]),
        Decimal(str(root["service_hours_per_day"])),
        MoneyNTD(_integer_ntd(root["floor_fee"])),
        ordered_pricing_plans=root.get("ordered_pricing_plans", ()),
        pricing_entitlement=pricing if root.get("ordered_pricing_plans") else None,
        confirmed_plan_shortening=root.get("confirmed_plan_shortening", False),
        financial_service_slices=root.get("financial_service_slices", ()),
        original_assignment_floor_fees=root.get("original_assignment_floor_fees", ()),
    )


def _payroll_adjustments(amounts):
    return tuple(
        PayrollAdjustment(_assignment_identity(key), value)
        for key, value in sorted(amounts.items())
        if not value.is_zero
    )


def _existing_obligations(rows):
    return tuple(
        ExistingStaffObligation(
            _assignment_identity(row["assignment_id"]),
            str(row["obligation_identity"]),
            MoneyNTD(_integer_ntd(row["effective_contractual_amount_ntd"])),
            bool(row["payout_history_exists"]),
            row["due_date"],
            bool(row.get("handover_corrections_exist", False)),
        )
        for row in rows
    )


def _persist_action(cursor, persistence, action, ordinal, *, checked_detail_correction=False):
    if action.action is StaffObligationActionKind.CREATE:
        _create_service_obligation(cursor, persistence, action, ordinal)
        return
    if action.action is StaffObligationActionKind.REPLACE_UNPAID:
        if checked_detail_correction:
            _replace_unpaid_obligation(cursor, persistence, action, ordinal, checked_detail_correction=True)
            return
        if (action.delta_amount.is_zero and action.due_date is not None
                and isinstance(persistence.preview.payroll, HistoricalCasePayrollCandidate)):
            _set_historical_missing_due_date(cursor, persistence, action)
            return
        if (action.delta_amount.is_zero and action.due_date is not None
                and not isinstance(persistence.preview.payroll, HistoricalCasePayrollCandidate)
                and _obligation_owner(cursor, action.obligation_identity)["due_date"] is None):
            from infrastructure.mysql.payroll_installments import (
                has_confirmed_payroll_split, validate_unpaid_installments_for_amount,
            )
            portions = ()
            if has_confirmed_payroll_split(cursor, persistence.request.case_no):
                portions = validate_unpaid_installments_for_amount(
                    cursor, action.obligation_identity, action.before_amount.amount, action.after_amount.amount,
                    for_update=True,
                )
            _replace_missing_due_date(cursor, persistence, action, ordinal, installments=portions)
            return
        _replace_unpaid_obligation(cursor, persistence, action, ordinal)
        return
    _append_frozen_delta(cursor, persistence, action, ordinal)


# Kept cohesive because event and first projection must share one owner and amount.
def _create_service_obligation(cursor, persistence, action, ordinal):
    owner = _assignment_owner(cursor, action.assignment_identity)
    owner["due_date"] = action.due_date
    event_id = _insert_event(
        cursor,
        persistence,
        action,
        ordinal,
        owner,
        obligation_identity=action.obligation_identity,
        obligation_kind="service_pay",
        direction="payable_to_staff",
        source_identity=None,
        event_type="established",
        before_amount=0,
        after_amount=action.after_amount.amount,
    )
    _insert_projection(
        cursor,
        persistence,
        owner,
        action.obligation_identity,
        "service_pay",
        "payable_to_staff",
        None,
        action.after_amount.amount,
        event_id,
    )


# Kept cohesive because immutable rebuild event and projection CAS cannot separate.
def _replace_unpaid_obligation(cursor, persistence, action, ordinal, *, checked_detail_correction=False):
    from infrastructure.mysql.payroll_installments import has_confirmed_payroll_split, sync_unpaid_installments_for_amount

    if not checked_detail_correction and has_confirmed_payroll_split(cursor, persistence.request.case_no):
        sync_unpaid_installments_for_amount(
            cursor, action.obligation_identity, action.before_amount.amount, action.after_amount.amount,
        )
    owner = _obligation_owner(cursor, action.obligation_identity)
    owner["due_date"] = action.due_date
    event_id = _insert_event(
        cursor,
        persistence,
        action,
        ordinal,
        owner,
        obligation_identity=action.obligation_identity,
        obligation_kind="service_pay",
        direction="payable_to_staff",
        source_identity=None,
        event_type="rebuilt",
        before_amount=action.before_amount.amount,
        after_amount=action.after_amount.amount,
    )
    from infrastructure.mysql.staff_payable_refresh_writer import replace_staff_service_projection

    replace_staff_service_projection(
        cursor, action.obligation_identity, persistence.request.case_no, action.after_amount.amount,
        action.due_date, event_id, persistence.receipt.payroll_version,
        verified_detail=checked_detail_correction,
    )


def _set_historical_missing_due_date(cursor, persistence, action):
    owner = _obligation_owner(cursor, action.obligation_identity)
    if owner["due_date"] is not None:
        raise ValueError("staff_obligation_due_date_already_established")
    from infrastructure.mysql.staff_payable_refresh_writer import fill_unpaid_staff_projection_due_date

    fill_unpaid_staff_projection_due_date(cursor, action.obligation_identity, persistence.request.case_no, action.due_date)


def _replace_missing_due_date(cursor, persistence, action, ordinal, *, installments=()):
    old_owner = _obligation_owner(cursor, action.obligation_identity)
    if old_owner["due_date"] is not None:
        raise ValueError("staff_obligation_due_date_already_established")
    closed_event_id = _insert_event(
        cursor,
        persistence,
        action,
        ordinal,
        old_owner,
        obligation_identity=action.obligation_identity,
        obligation_kind="service_pay",
        direction="payable_to_staff",
        source_identity=None,
        event_type="rebuilt",
        before_amount=action.before_amount.amount,
        after_amount=0,
        idempotency_purpose="due-date-close-event",
    )
    from infrastructure.mysql.staff_payable_refresh_writer import close_unpaid_staff_projection

    close_unpaid_staff_projection(
        cursor, action.obligation_identity, persistence.request.case_no, closed_event_id,
        persistence.receipt.payroll_version, missing_due_date=True,
    )

    successor_identity = _due_date_successor_identity(persistence, action)
    successor_owner = _assignment_owner(cursor, action.assignment_identity)
    if successor_owner["due_date"] is not None and successor_owner["due_date"] != action.due_date:
        raise ValueError("staff_obligation_due_date_stale")
    # The caller saves the first Orders due date after this synchronization.
    # Carry the fresh owner's calculated date, as for a new obligation.
    successor_owner["due_date"] = action.due_date
    established_event_id = _insert_event(
        cursor,
        persistence,
        action,
        ordinal,
        successor_owner,
        obligation_identity=successor_identity,
        obligation_kind="service_pay",
        direction="payable_to_staff",
        source_identity=action.obligation_identity,
        event_type="established",
        before_amount=0,
        after_amount=action.after_amount.amount,
        idempotency_purpose="due-date-successor-event",
    )
    _insert_projection(
        cursor,
        persistence,
        successor_owner,
        successor_identity,
        "service_pay",
        "payable_to_staff",
        action.obligation_identity,
        action.after_amount.amount,
        established_event_id,
    )
    if installments:
        from infrastructure.mysql.payroll_installments import carry_rebalanced_installments
        carry_rebalanced_installments(cursor, successor_identity, installments)


# Kept cohesive because delta sign owns direction, kind, lineage, and amount.
def _append_frozen_delta(cursor, persistence, action, ordinal):
    owner = _obligation_owner(cursor, action.obligation_identity)
    delta_identity = _delta_obligation_identity(persistence, action)
    positive = action.delta_amount.amount > 0
    obligation_kind = "adjustment" if positive else "reversal"
    direction = "payable_to_staff" if positive else "receivable_from_staff"
    amount_due = abs(action.delta_amount.amount)
    event_id = _insert_event(
        cursor,
        persistence,
        action,
        ordinal,
        owner,
        obligation_identity=delta_identity,
        obligation_kind=obligation_kind,
        direction=direction,
        source_identity=action.obligation_identity,
        event_type=obligation_kind,
        before_amount=0,
        after_amount=amount_due,
    )
    _insert_projection(
        cursor,
        persistence,
        owner,
        delta_identity,
        obligation_kind,
        direction,
        action.obligation_identity,
        amount_due,
        event_id,
    )


# Kept cohesive because immutable event identity and audit columns cannot drift.
def _insert_event(
    cursor,
    persistence,
    action,
    ordinal,
    owner,
    *,
    obligation_identity,
    obligation_kind,
    direction,
    source_identity,
    event_type,
    before_amount,
    after_amount,
    idempotency_purpose="event",
):
    cursor.execute(
        _EVENT_INSERT_SQL,
        (
            obligation_identity,
            owner["assignment_id"],
            persistence.request.case_no,
            owner["staff_id"],
            obligation_kind,
            direction,
            source_identity,
            event_type,
            before_amount,
            after_amount,
            owner["due_date"],
            persistence.preview.payroll.fingerprint.value,
            persistence.preview.payroll_version,
            persistence.receipt.payroll_version,
            _child_idempotency_key(persistence, idempotency_purpose, ordinal),
            persistence.request.actor.actor_id,
            persistence.request.reason,
        ),
    )
    return int(cursor.lastrowid)


# Kept cohesive because the projection row mirrors one immutable event owner.
def _insert_projection(
    cursor,
    persistence,
    owner,
    obligation_identity,
    obligation_kind,
    direction,
    source_identity,
    amount_due,
    event_id,
):
    from infrastructure.mysql.staff_payable_refresh_writer import insert_open_staff_obligation

    insert_open_staff_obligation(
        cursor,
        obligation_identity,
        owner["assignment_id"],
        persistence.request.case_no,
        owner["staff_id"],
        obligation_kind,
        direction,
        source_identity,
        amount_due,
        owner["due_date"],
        event_id,
        persistence.receipt.payroll_version,
    )


def _assignment_owner(cursor, assignment_identity):
    assignment_id = _parse_assignment_identity(assignment_identity)
    cursor.execute(_ASSIGNMENT_OWNER_SELECT_SQL, (assignment_id,))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("invalid_payroll_facts")
    return _owner(row)


def _obligation_owner(cursor, obligation_identity):
    cursor.execute(_OBLIGATION_OWNER_SELECT_SQL, (obligation_identity,))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("invalid_payroll_facts")
    return _owner(row)


def _owner(row):
    return {
        "assignment_id": int(row["assignment_id"]),
        "staff_id": int(row["staff_id"]),
        "due_date": row["due_date"],
    }


def _advance_version(cursor, persistence) -> None:
    cursor.execute(
        "UPDATE payroll_case_accounts SET aggregate_version=%s "
        "WHERE case_no=%s AND aggregate_version=%s",
        (
            persistence.receipt.payroll_version,
            persistence.request.case_no,
            persistence.preview.payroll_version,
        ),
    )
    if int(cursor.rowcount) != 1:
        raise ValueError("payroll_candidate_stale")


def _sync_projected_order_due_date(cursor, persistence: PayrollRebuildPersistence) -> None:
    if (
        persistence.created_assignments_only
        or isinstance(persistence.preview.payroll, HistoricalCasePayrollCandidate)
    ):
        return
    mutating = tuple(
        action for action in persistence.preview.actions
        if action.action in (StaffObligationActionKind.CREATE, StaffObligationActionKind.REPLACE_UNPAID)
    )
    if not mutating or any(
        action.action is StaffObligationActionKind.APPEND_FROZEN_DELTA
        for action in persistence.preview.actions
    ):
        return
    due_dates = {action.due_date for action in mutating if action.due_date is not None}
    if len(due_dates) != 1:
        return
    target_due = next(iter(due_dates))
    cursor.execute(
        "SELECT 1 FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay' "
        "AND status<>'cancelled' AND (status='settled' OR payout_history_exists=1 "
        "OR EXISTS(SELECT 1 FROM staff_payout_obligation_links l "
        "WHERE l.obligation_identity=staff_obligations.obligation_identity) "
        "OR EXISTS(SELECT 1 FROM historical_staff_payout_projections h "
        "WHERE h.obligation_identity=staff_obligations.obligation_identity)) LIMIT 1",
        (persistence.request.case_no,),
    )
    if cursor.fetchone() is not None:
        return
    cursor.execute(
        "UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s "
        "AND (staff_payment_due_date IS NULL OR (actual_end_date IS NULL "
        "AND status NOT IN ('訂單完成','歷史訂單－服務完成','歷史訂單－帳務完成')))",
        (target_due, persistence.request.case_no),
    )


def _append_outbox(cursor, persistence) -> None:
    payload = {
        "action_count": persistence.receipt.action_count,
        "case_no": persistence.receipt.case_no,
        "payroll_version": persistence.receipt.payroll_version,
        "total_payable_ntd": persistence.receipt.total_payable.amount,
    }
    cursor.execute(
        "INSERT INTO payroll_outbox "
        "(case_no,intent_key,intent_type,payload_snapshot) "
        "VALUES (%s,%s,'staff_obligation_changed',%s)",
        (
            persistence.request.case_no,
            _child_idempotency_key(persistence, "outbox", 1),
            _canonical_json(payload),
        ),
    )


def _insert_receipt(cursor, persistence: PayrollRebuildPersistence) -> None:
    result: dict[str, object] = {
        "action_count": persistence.receipt.action_count,
        "total_payable_ntd": persistence.receipt.total_payable.amount,
    }
    backfill = persistence.receipt.backfill_result
    if backfill is not None:
        result["completed_backfill"] = {
            "created_assignment_ids": backfill.created_assignment_ids,
            "reason": backfill.reason,
        }
    cursor.execute(
        _RECEIPT_INSERT_SQL,
        (
            persistence.request.idempotency_key.value,
            persistence.command_fingerprint.value,
            persistence.receipt.preview_fingerprint.value,
            persistence.receipt.case_no,
            persistence.receipt.payroll_version,
            _canonical_json(result),
        ),
    )


def _stored_receipt(row):
    result = _json_object(row["result_snapshot"])
    receipt = PayrollRebuildReceipt(
        case_no=str(row["case_no"]),
        payroll_version=int(row["resulting_payroll_version"]),
        action_count=int(result["action_count"]),
        total_payable=MoneyNTD(_integer_ntd(result["total_payable_ntd"])),
        preview_fingerprint=PreviewFingerprint(
            str(row["preview_fingerprint"])
        ),
        backfill_result=_stored_backfill_result(result.get("completed_backfill")),
    )
    return StoredPayrollReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


def _stored_backfill_result(value: object) -> CompletedPayrollBackfillResult | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("invalid_payroll_facts")
    assignment_ids = value.get("created_assignment_ids")
    reason = value.get("reason")
    if not isinstance(assignment_ids, list) or not assignment_ids or any(
        type(assignment_id) is not int or assignment_id <= 0 for assignment_id in assignment_ids
    ):
        raise ValueError("invalid_payroll_facts")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("invalid_payroll_facts")
    return CompletedPayrollBackfillResult("created", reason, tuple(assignment_ids))


def _monthly_fact(row):
    return MonthlyPayrollObligationFact(
        obligation_identity=str(row["obligation_identity"]),
        case_no=str(row["case_no"]),
        assignment_id=int(row["assignment_id"]),
        staff_id=int(row["staff_id"]),
        due_date=row["due_date"],
        direction=MonthlyPayrollDirection(str(row["direction"])),
        amount_due=MoneyNTD(_integer_ntd(row["amount_due_ntd"])),
    )


def _month_range(year, month):
    month_start = date(year, month, 1)
    if month == 12:
        return month_start, date(year + 1, 1, 1)
    return month_start, date(year, month + 1, 1)


def _delta_obligation_identity(persistence, action):
    fingerprint = fingerprint_payload(
        {
            "case_no": persistence.request.case_no,
            "source_obligation_identity": action.obligation_identity,
            "payroll_version": persistence.receipt.payroll_version,
            "delta_amount_ntd": action.delta_amount.amount,
        }
    )
    return f"staff-obligation-delta:{fingerprint.value}"


def _due_date_successor_identity(persistence, action):
    fingerprint = fingerprint_payload(
        {
            "case_no": persistence.request.case_no,
            "source_obligation_identity": action.obligation_identity,
            "due_date": action.due_date.isoformat(),
        }
    )
    return f"staff-obligation:{fingerprint.value}"


def _child_idempotency_key(persistence, purpose, ordinal):
    return _payroll_child_key(persistence.request.idempotency_key, purpose, ordinal)


def _payroll_child_key(key: IdempotencyKey, purpose: str, ordinal: int) -> str:
    fingerprint = fingerprint_payload(
        {
            "parent_key": key.value,
            "purpose": purpose,
            "ordinal": ordinal,
        }
    )
    return f"payroll-rebuild:{fingerprint.value}"


def _assignment_identity(assignment_id):
    return f"assignment:{int(assignment_id)}"


def _parse_assignment_identity(identity):
    prefix = "assignment:"
    if not isinstance(identity, str) or not identity.startswith(prefix):
        raise ValueError("invalid_payroll_facts")
    value = identity.removeprefix(prefix)
    if not value.isdigit() or int(value) <= 0:
        raise ValueError("invalid_payroll_facts")
    return int(value)


def _integer_ntd(value):
    if isinstance(value, bool):
        raise ValueError("non_integer_payroll_input")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    raise ValueError("non_integer_payroll_input")


def _canonical_json(payload):
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _json_object(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, dict):
        raise ValueError("invalid_payroll_facts")
    return parsed


def _lock_clause(lock):
    return " FOR UPDATE" if lock else ""


_ROOT_SELECT_SQL = (
    "SELECT o.case_no,o.service_days,o.service_hours_per_day,o.floor_fee,"
    "o.status AS order_status,o.actual_end_date,o.end_date,o.pricing_policy_id,o.pricing_override_event_id,o.pricing_revision,c.identity_status,"
    "o.staff_payment_due_date,account.aggregate_version,"
    "aggregate.case_no AS scheduling_case_no,aggregate.effective_generation_id,generation.status AS generation_status "
    "FROM orders o JOIN clients c ON c.case_no=o.case_no "
    "LEFT JOIN payroll_case_accounts account ON account.case_no=o.case_no "
    "LEFT JOIN scheduling_aggregates aggregate ON aggregate.case_no=o.case_no "
    "LEFT JOIN scheduling_generations generation "
    "ON generation.id=aggregate.effective_generation_id AND generation.case_no=aggregate.case_no "
    "WHERE o.case_no=%s"
)
_ASSIGNMENT_SELECT_SQL = (
    "SELECT id,staff_id FROM case_staff_assignments "
    "WHERE case_no=%s AND generation_id=%s AND status IN ('planned','active','completed') ORDER BY id"
)
_RATE_SELECT_SQL = (
    "SELECT assignment_id,policy_version,policy_kind,hourly_rate_ntd "
    "FROM assignment_payroll_rate_snapshots WHERE assignment_id IN ({}) "
    "ORDER BY assignment_id"
)
_ADJUSTMENT_SELECT_SQL = (
    "SELECT assignment_id,SUM(amount_ntd) AS amount_ntd "
    "FROM payroll_adjustment_allocations WHERE assignment_id IN ({}) "
    "GROUP BY assignment_id ORDER BY assignment_id"
)
_EXISTING_OBLIGATION_SELECT_SQL = (
    "SELECT base.assignment_id,base.obligation_identity,base.due_date,"
    "(base.status='settled' OR base.payout_history_exists OR EXISTS(SELECT 1 FROM staff_payout_obligation_links history "
    "WHERE history.obligation_identity=base.obligation_identity) "
    "OR EXISTS(SELECT 1 FROM historical_staff_payout_projections h "
    "WHERE h.obligation_identity=base.obligation_identity)) AS payout_history_exists,"
    "EXISTS(SELECT 1 FROM staff_obligations handover_delta "
    "WHERE handover_delta.source_obligation_identity=base.obligation_identity "
    "AND handover_delta.obligation_identity LIKE 'staff-handover:%%' "
    "AND handover_delta.status<>'cancelled') AS handover_corrections_exist,"
    "COALESCE((SELECT c.effective_ntd FROM payroll_amount_controls c WHERE c.obligation_identity=base.obligation_identity),base_event.after_amount_ntd + COALESCE(("
    "SELECT SUM(CASE WHEN child.direction='payable_to_staff' "
    "THEN child_event.after_amount_ntd ELSE -child_event.after_amount_ntd END) "
    "FROM staff_obligations child "
    "JOIN staff_obligation_events child_event "
    "ON child_event.id=child.current_event_id "
    "WHERE child.source_obligation_identity=base.obligation_identity "
    "AND child.case_no=base.case_no AND child.status<>'cancelled' "
    "AND child.obligation_identity NOT LIKE 'staff-obligation:adjustment:%%'"
    "),0)) AS effective_contractual_amount_ntd "
    "FROM staff_obligations base "
    "JOIN staff_obligation_events base_event ON base_event.id=base.current_event_id "
    "WHERE base.case_no=%s AND base.obligation_kind='service_pay' "
    "AND base.status<>'cancelled' ORDER BY base.assignment_id"
)
_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,preview_fingerprint,case_no,"
    "resulting_payroll_version,result_snapshot FROM payroll_apply_receipts "
    "WHERE idempotency_key=%s FOR UPDATE"
)
_ASSIGNMENT_OWNER_SELECT_SQL = (
    "SELECT assignment.id AS assignment_id,assignment.staff_id,"
    "orders.staff_payment_due_date AS due_date "
    "FROM case_staff_assignments assignment "
    "JOIN orders ON orders.case_no=assignment.case_no "
    "WHERE assignment.id=%s"
)
_OBLIGATION_OWNER_SELECT_SQL = (
    "SELECT assignment_id,staff_id,due_date FROM staff_obligations "
    "WHERE obligation_identity=%s"
)
_EVENT_INSERT_SQL = (
    "INSERT INTO staff_obligation_events "
    "(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
    "direction,source_obligation_identity,event_type,before_amount_ntd,"
    "after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,"
    "resulting_payroll_version,idempotency_key,actor,reason) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_RECEIPT_INSERT_SQL = (
    "INSERT INTO payroll_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,"
    "resulting_payroll_version,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s)"
)
_MONTHLY_AMOUNT_SQL = (
    "COALESCE(installments.amount_ntd,"
    + effective_staff_obligation_amount("obligations") + ")"
)
_MONTHLY_DUE_DATE_SQL = (
    "CASE WHEN installments.obligation_identity IS NULL "
    "THEN COALESCE(obligations.due_date,case_order.staff_payment_due_date) "
    "ELSE installments.due_date END"
)
# Paid source plans remain immutable; only a plan conserving current entitlement
# can supply the amounts and dates for monthly payable queries.
_MONTHLY_OBLIGATIONS_SQL = (
    "SELECT obligations.obligation_identity,obligations.assignment_id,obligations.case_no,"
    "obligations.staff_id,obligations.direction,"
    + _MONTHLY_AMOUNT_SQL + " AS amount_due_ntd,"
    + _MONTHLY_DUE_DATE_SQL + " AS due_date "
    "FROM staff_obligations obligations "
    "LEFT JOIN orders case_order ON case_order.case_no=obligations.case_no "
    "LEFT JOIN staff_obligation_installments installments "
    "ON installments.obligation_identity=obligations.obligation_identity "
    "WHERE obligations.staff_id=%s AND "
    + _MONTHLY_DUE_DATE_SQL + ">=%s AND "
    + _MONTHLY_DUE_DATE_SQL + "<%s "
    "AND obligations.status='open' AND "
    + selectable_staff_obligation("obligations") + " AND "
    + effective_staff_obligation_amount("obligations") + ">0 "
    "AND (installments.obligation_identity IS NULL OR "
    "(SELECT SUM(formed.amount_ntd) FROM staff_obligation_installments formed "
    "WHERE formed.obligation_identity=obligations.obligation_identity)="
    + effective_staff_obligation_amount("obligations") + ") AND "
    + _MONTHLY_AMOUNT_SQL + ">0 "
    "ORDER BY obligations.obligation_identity"
)


__all__ = [
    "MySqlPayrollRebuildRepository",
    "PayrollRebuildMySqlUnitOfWork",
    "PayrollRebuildRepositoryUnavailable",
]
