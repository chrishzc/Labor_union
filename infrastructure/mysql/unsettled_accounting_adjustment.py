"""Adjust eligible unpaid principal without changing the underlying payment evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
import json
from typing import Literal

from domains.client_finance.obligation_planning import (
    ClientFinanceTermsCandidate, ClientObligationActionKind, _full_subsidy, build_client_finance_terms_candidate,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import build_case_payroll_candidate
from domains.payroll.installments import (
    PayrollInstallment, allocate_primary_staff_subsidy, confirmed_subsidy_installments, payroll_installments,
)
from infrastructure.mysql.accounting_freeze import StaffDetailMutability, classify_staff_obligation_mutability
from infrastructure.mysql.client_finance_terms_writer import persist_client_finance_terms_impact
from infrastructure.mysql.client_obligation_writer import classify_client_obligation_mutability
from infrastructure.mysql.client_payments_query_repository import (
    ClientCoverageReconciliationRequired, query_case_accounting,
)
from infrastructure.mysql.formal_payroll_schedule import find_formal_payroll_generation
from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash
from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total
from infrastructure.mysql.order_terms_read_model import (
    is_holiday_pricing_excluded, load_calculable_client_finance_facts, lock_staff_mutexes,
    preflight_staff_ids, select_order, select_scheduling_aggregate,
)
from infrastructure.mysql.payroll_installments import (
    query_subsidy_completion_date, early_end_full_subsidy_funding_pending, unestablished_split_funding_deferred,
)
from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository, lock_service_pay_owners
from infrastructure.mysql.pricing_configuration_repository import (
    find_service_shortening_pricing_basis, is_pricing_input_missing,
)
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from pymysql.cursors import DictCursor
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.client_finance.pricing_configuration import PricingConflict
from subsystems.orders.terms_workflow import ClientFinanceImpactPersistenceCommand
from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll
from subsystems.payroll.rebuild_workflow import (
    PayrollRebuildPreview, PayrollRebuildWorkflow, StaffObligationActionKind,
    _build_actions, build_source_preview,
)


_FUNDING_REVIEW_ERRORS = frozenset({
    "staff_subsidy_split_amount_conflict", "staff_subsidy_primary_service_missing",
    "staff_subsidy_primary_capacity_insufficient", "staff_subsidy_split_schedule_changed",
})


@dataclass(frozen=True, slots=True)
class _AmountRow:
    obligation_identity: str
    before_ntd: int
    after_ntd: int | None
    paid_ntd: int
    remaining_before_ntd: int | None
    remaining_after_ntd: int | None


@dataclass(frozen=True, slots=True)
class ClientAdjustmentRow(_AmountRow):
    after_ntd: int
    payment_stage: str
    action: Literal["unchanged", "adjust_unpaid", "protected"] = "unchanged"


@dataclass(frozen=True, slots=True)
class PayrollAdjustmentRow(_AmountRow):
    staff_id: int
    assignment_id: int | None = None
    service_days: int | None = None
    service_hours: float | None = None
    delta_ntd: int | None = 0
    action: Literal["unchanged", "adjust_unpaid", "create_missing", "protected"] = "unchanged"


@dataclass(frozen=True, slots=True)
class UnsettledAdjustmentView:
    status: Literal["ready", "blocked", "not_needed"]
    reason_code: str | None = None
    preview_fingerprint: str | None = None
    client_before_ntd: int | None = None
    client_after_ntd: int | None = None
    payroll_before_ntd: int | None = None
    payroll_after_ntd: int | None = None
    client_paid_ntd: int | None = None
    payroll_paid_ntd: int | None = None
    client_rows: tuple[ClientAdjustmentRow, ...] = ()
    payroll_rows: tuple[PayrollAdjustmentRow, ...] = ()


@dataclass(frozen=True, slots=True)
class _Plan:
    view: UnsettledAdjustmentView
    client: ClientFinanceTermsCandidate | None = None
    payroll: PayrollRebuildPreview | None = None
    basis: str | None = None
    shortening_receipt_id: int | None = None
    holiday_default_facts: tuple[tuple[str, int], ...] = ()
    historical_preview: dict | None = None
    installment_updates: tuple[tuple[str, tuple[PayrollInstallment, ...]], ...] = ()
    staff_review_reasons: tuple[str, ...] = ()
    verified_shortening: bool = False
    completed_end: date | None = None
    reconcile_legacy_receipt: bool = False
    pending_completion: bool = False


@dataclass(frozen=True, slots=True)
class _InstallmentPlan:
    updates: tuple[tuple[str, tuple[PayrollInstallment, ...]], ...] = ()
    held_ids: frozenset[str] = frozenset()
    review: tuple[str, ...] = ()


class MySqlUnsettledAccountingAdjustment:
    def __init__(self, connection):
        self.connection = connection

    def query(self, case_no: str) -> UnsettledAdjustmentView:
        with MySqlUnitOfWork(self.connection):
            return self._plan(case_no, lock=False).view

    def apply(self, case_no: str, fingerprint: str, reason: str, actor: str, key: str) -> UnsettledAdjustmentView:
        receipt_key = "unsettled:" + fingerprint_payload({"key": key}).value
        digest = fingerprint_payload(
            {"case": case_no, "fingerprint": fingerprint, "reason": reason, "actor": actor},
        ).value
        with self.connection.cursor(DictCursor) as cursor:
            ids = preflight_staff_ids(cursor, case_no)
        with MySqlUnitOfWork(self.connection) as unit:
            with self.connection.cursor(DictCursor) as cursor:
                schedule = self._lock_owners(cursor, case_no, ids)
                cursor.execute(
                    "SELECT actor,request_fingerprint,result_snapshot FROM admin_command_receipts "
                    "WHERE command_family='unsettled-accounting-adjustment/v1' AND idempotency_key=%s FOR UPDATE",
                    (receipt_key,),
                )
                replay = cursor.fetchone()
                if replay is not None:
                    if replay["actor"] != actor or replay["request_fingerprint"] != digest:
                        raise PricingConflict("pricing_idempotency_conflict")
                    payload = replay["result_snapshot"]
                    data = (json.loads(payload) if isinstance(payload, str) else payload)["adjustment"]
                    return UnsettledAdjustmentView(
                        **{key: value for key, value in data.items() if key not in {"client_rows", "payroll_rows"}},
                        client_rows=tuple(ClientAdjustmentRow(**row) for row in data.get("client_rows", ())),
                        payroll_rows=tuple(PayrollAdjustmentRow(**row) for row in data.get("payroll_rows", ())),
                    )
                plan = self._plan(case_no, lock=True)
                if plan.view.status != "ready" or plan.view.preview_fingerprint != fingerprint:
                    raise PricingConflict("unsettled_adjustment_stale")
                result = self._persist_plan(cursor, case_no, plan, schedule, actor, reason, receipt_key, digest)
            unit.commit()
            return result

    def refresh_in_transaction(
        self, cursor, case_no: str, *, actor: str, refresh_client: bool,
        staff_review_reasons: list[str] | None = None,
        payroll_only: bool = False,
    ) -> bool:
        """Recalculate only eligible unpaid facts under the caller's case transaction."""
        from infrastructure.mysql.open_staff_payable_refresh import SettlementReviewRequired

        ids = preflight_staff_ids(cursor, case_no)
        schedule = self._lock_owners(cursor, case_no, ids)
        plan = self._plan(case_no, lock=True, refresh_client=refresh_client, payroll_only=payroll_only)
        if staff_review_reasons is not None:
            staff_review_reasons.extend(plan.staff_review_reasons)
        if plan.view.status == "not_needed" or (
            plan.view.status == "blocked" and plan.view.reason_code in plan.staff_review_reasons
        ):
            return False
        if (plan.view.status != "ready" or plan.holiday_default_facts
                or (plan.client is not None and not plan.verified_shortening
                    and load_frozen_holiday_case_total(cursor, case_no) is not None)):
            raise SettlementReviewRequired(plan.view.reason_code or "protected_principal_requires_review")
        # The current source version/fingerprint identifies the operation, including
        # repeat runs by a different administrator. Updating the facts consumes it.
        reason = "重新整理未結清帳務"
        fingerprint = plan.view.preview_fingerprint
        receipt_key = "unsettled:refresh:" + fingerprint_payload(
            {"case": case_no, "fingerprint": fingerprint},
        ).value
        digest = fingerprint_payload({"case": case_no, "fingerprint": fingerprint, "reason": reason, "actor": actor}).value
        self._persist_plan(cursor, case_no, plan, schedule, actor, reason, receipt_key, digest)
        return True

    def plan_formal_historical_in_transaction(self, cursor, case_no: str) -> _Plan:
        order = select_order(cursor, case_no, lock=True)
        return self._plan_for_order(cursor, order, lock=True)

    def apply_formal_historical_in_transaction(
        self, cursor, case_no: str, plan: _Plan, *, actor: ActorContext, reason: str, key: IdempotencyKey,
    ) -> None:
        if plan.view.status == "blocked" and plan.view.reason_code not in plan.staff_review_reasons:
            raise ValueError(plan.view.reason_code or "protected_principal_requires_review")
        if plan.view.status != "ready":
            return
        fingerprint = plan.view.preview_fingerprint
        receipt_key = "unsettled:historical:" + fingerprint_payload({"key": key.value}).value
        digest = fingerprint_payload({
            "case": case_no, "fingerprint": fingerprint, "actor": actor.actor_id, "reason": reason,
        }).value
        self._persist_plan(cursor, case_no, plan, None, actor.actor_id, reason, receipt_key, digest)

    @staticmethod
    def _lock_owners(cursor, case_no, ids):
        # Serialize on order, schedule, then each staff mutex, as for terms changes.
        select_order(cursor, case_no, lock=True)
        schedule = select_scheduling_aggregate(cursor, case_no, lock=True)
        lock_staff_mutexes(cursor, ids)
        if preflight_staff_ids(cursor, case_no) != ids:
            raise PricingConflict("unsettled_adjustment_stale")
        return schedule

    def _persist_plan(self, cursor, case_no, plan, schedule, actor, reason, receipt_key, digest):
        context, correlation = ActorContext(actor), CorrelationId(receipt_key)
        if plan.client is not None:
            persist_client_finance_terms_impact(cursor, ClientFinanceImpactPersistenceCommand(
                plan.client, IdempotencyKey(receipt_key), context, reason,
                correlation, "unsettled-adjustment", plan.basis or receipt_key,
                completion_correction_end_date=plan.completed_end,
                defer_refund_until_completion=plan.verified_shortening and plan.completed_end is None,
            ), synchronize_government=plan.verified_shortening, synchronize_payment_terms=False)
        elif plan.verified_shortening:
            # A previously corrected client principal does not imply that an
            # existing government amount-control projection was synchronized.
            from infrastructure.mysql.government_period_difference_repository import synchronize_government_case_amount
            synchronize_government_case_amount(cursor, case_no, receipt_key, actor, reason)
        if plan.historical_preview is not None:
            observed = synchronize_historical_payroll(
                self.connection, case_no, actor=context, _include_review_sources=True,
            )
            if observed != plan.historical_preview:
                raise PricingConflict("unsettled_adjustment_stale")
        closing = {
            action.obligation_identity for action in plan.payroll.actions
            if action.action is StaffObligationActionKind.REPLACE_UNPAID and action.after_amount.is_zero
        } & {identity for identity, _ in plan.installment_updates} if plan.payroll is not None else set()
        before_close = classify_staff_obligation_mutability(cursor, case_no, lock=True) if closing else None
        if plan.payroll is not None:
            workflow = PayrollRebuildWorkflow(
                MySqlPayrollRebuildRepository(self.connection, checked_detail_correction=True),
                lambda: MySqlUnitOfWork(self.connection),
            )
            workflow.persist_source_preview(
                case_no, plan.payroll, actor=context, key=IdempotencyKey(receipt_key),
                correlation_id=correlation, synchronize_funding=False, synchronize_due_date=False, reason=reason,
            )
        if plan.installment_updates:
            from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired, StaffObligationWriter

            writer = StaffObligationWriter(cursor, classify_staff_obligation_mutability(cursor, case_no, lock=True))
            for identity, portions in plan.installment_updates:
                try:
                    if before_close is not None and identity in closing:
                        StaffObligationWriter(cursor, before_close).apply_funding(
                            identity, portions, closed_in_transaction=True,
                        )
                    else:
                        writer.apply_funding(identity, portions)
                except SettlementReviewRequired as error:
                    raise PricingConflict("unsettled_adjustment_stale") from error
        result = replace(
            plan.view, status="not_needed",
            reason_code=plan.staff_review_reasons[0] if plan.staff_review_reasons else None, preview_fingerprint=None,
            client_before_ntd=plan.view.client_after_ntd,
            payroll_before_ntd=sum(
                row.before_ntd if row.action == "protected" or row.after_ntd is None else row.after_ntd
                for row in plan.view.payroll_rows
            ) if plan.view.payroll_before_ntd is not None else None,
            client_rows=tuple(
                replace(
                    row, before_ntd=row.after_ntd, remaining_before_ntd=row.remaining_after_ntd, action="unchanged",
                ) if row.action == "adjust_unpaid" else row
                for row in plan.view.client_rows
            ),
            payroll_rows=tuple(replace(
                row, before_ntd=row.after_ntd if row.after_ntd is not None else row.before_ntd,
                remaining_before_ntd=row.remaining_after_ntd, delta_ntd=0, action="unchanged",
            ) if row.action != "protected" else row for row in plan.view.payroll_rows),
        )
        snapshot = {"adjustment": asdict(result)}
        marker = _verified_early_end_reconciliation_marker(cursor, case_no, plan, actor, receipt_key, reason)
        if marker is not None:
            snapshot["early_end_reconciliation"] = marker
        elif plan.reconcile_legacy_receipt and not (plan.client or plan.payroll or plan.installment_updates):
            # No principal changed, so a failed marker must not leave a
            # successful receipt or consume an idempotency key.
            from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired
            raise SettlementReviewRequired("protected_principal_requires_review")
        if plan.holiday_default_facts:
            # This is a new accepted baseline, not permission to unfreeze
            # the old receipts or any future holiday change.
            snapshot["frozen_schedule_version"] = int(schedule["aggregate_version"])
            snapshot["holiday_default_facts"] = plan.holiday_default_facts
            snapshot["case_results"] = [{"case_no": case_no, "case_total_amount": result.client_after_ntd}]
            if plan.shortening_receipt_id is not None:
                snapshot["service_shortening_receipts"] = {case_no: plan.shortening_receipt_id}
        cursor.execute(
            "INSERT INTO admin_command_receipts "
            "(command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) "
            "VALUES('unsettled-accounting-adjustment/v1',%s,%s,%s,%s,%s,%s)",
            (receipt_key, digest, plan.view.preview_fingerprint, actor, reason, json.dumps(snapshot)),
        )
        return result

    def _plan(self, case_no: str, *, lock: bool, refresh_client: bool = False, payroll_only: bool = False) -> _Plan:
        try:
            with self.connection.cursor(DictCursor) as cursor:
                order = select_order(cursor, case_no, lock=lock)
                return self._plan_for_order(cursor, order, lock=lock, refresh_client=refresh_client, payroll_only=payroll_only)
        except ClientCoverageReconciliationRequired:
            return _Plan(UnsettledAdjustmentView("blocked", "protected_principal_requires_review"))
        except ValueError as error:
            if not is_pricing_input_missing(error):
                raise
            return _Plan(UnsettledAdjustmentView("blocked", str(error)))

    def _plan_for_order(self, cursor, order, *, lock, refresh_client=False, payroll_only=False):
        case_no = order["case_no"]
        suffix = " FOR UPDATE" if lock else ""
        historical = order["status"] in (
            OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
        )
        if historical:
            if find_formal_payroll_generation(cursor, case_no, lock=lock) is None:
                return self._historical_plan(cursor, order, lock=lock)
        elif order["status"] not in (
            OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.COMPLETED,
        ) or is_holiday_pricing_excluded(cursor, order, lock=lock):
            return _Plan(UnsettledAdjustmentView("not_needed"))
        shortening = None if historical else find_service_shortening_pricing_basis(cursor, order, lock=lock)
        cursor.execute(
            "SELECT scheme,version FROM finance_case_subsidy_plan_events "
            "WHERE case_no=%s ORDER BY version DESC LIMIT 1" + suffix, (case_no,),
        )
        scheme = cursor.fetchone()
        actual_shortening = shortening
        holiday_baseline = None if historical else load_frozen_holiday_case_total(cursor, case_no, shortening=shortening)
        general_payroll = historical or order["status"] in (OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.COMPLETED)
        if not general_payroll and holiday_baseline is None:
            return _Plan(UnsettledAdjustmentView("not_needed"))

        mutability = classify_staff_obligation_mutability(cursor, case_no, lock=lock)
        if mutability.root_closed:
            return _Plan(UnsettledAdjustmentView("blocked", "protected_principal_requires_review"))
        payroll_repository = MySqlPayrollRebuildRepository(self.connection, checked_detail_correction=True)
        try:
            payroll_facts = payroll_repository.load(case_no, for_update=lock)
        except ValueError as error:
            if str(error) not in ("payroll_effective_generation_missing", "payroll_scheduling_aggregate_missing"):
                raise
            return _Plan(UnsettledAdjustmentView("blocked", "case_pricing_service_facts_required"))
        if payroll_facts.existing_obligations:
            try:
                payroll_facts = payroll_repository.resolve_handover_obligations(
                    payroll_facts, for_update=lock, keep_unmatched=True,
                )
            except ValueError as error:
                if str(error) not in ("payroll_handover_settlement_required", "payroll_assignment_lineage_invalid"):
                    raise
                return _Plan(UnsettledAdjustmentView("blocked", "payroll_backfill_original_obligation_conflict"))
            existing_assignments = {item.assignment_identity for item in payroll_facts.existing_obligations}
            if len(existing_assignments) != len(payroll_facts.existing_obligations):
                return _Plan(UnsettledAdjustmentView("blocked", "payroll_backfill_original_obligation_conflict"))
        if not any(row.effective for row in payroll_facts.service_facts):
            return _Plan(UnsettledAdjustmentView("blocked", "case_pricing_service_facts_required"))
        calculated = build_case_payroll_candidate(
            payroll_facts.service_facts, payroll_facts.rate_snapshots, payroll_facts.terms, payroll_facts.adjustments,
        )
        base_actions = _build_actions(
            calculated,
            tuple(replace(item, payout_history_exists=not mutability.decision(item.obligation_identity).mutable)
                  for item in payroll_facts.existing_obligations),
            payroll_facts.staff_payment_due_date,
        )
        payroll = build_source_preview(case_no, payroll_facts.payroll_version, calculated, base_actions)
        staff_roots = mutability.evidence
        staff_paid = sum(int(row["paid"]) for row in staff_roots.values())
        root_evidence = {row.obligation_identity: row for row in payroll_facts.existing_obligations}
        changed_payroll = tuple(
            replace(action, due_date=root_evidence[action.obligation_identity].due_date or action.due_date)
            if action.obligation_identity in root_evidence else action
            for action in payroll.actions if action.delta_amount.amount
        )
        protected = frozenset(
            action.obligation_identity for action in changed_payroll
            if not mutability.decision(action.obligation_identity).mutable
        )
        changed_payroll = tuple(action for action in changed_payroll if action.obligation_identity not in protected)
        review = ("payroll_frozen_difference_requires_review",) if protected else ()
        view = UnsettledAdjustmentView(
            "not_needed", payroll_before_ntd=sum(item.amount_due.amount for item in payroll_facts.existing_obligations),
            payroll_after_ntd=payroll.payroll.total_payable.amount, payroll_paid_ntd=staff_paid,
            payroll_rows=_payroll_preview_rows(payroll, staff_roots, root_evidence, mutability),
        )
        client = None
        finance = None
        actions = ()
        holiday_correction = False
        basis = "payroll"
        holiday_defaults = ()
        ledger = ()
        verified_shortening = False
        completed_end = None
        pending_completion = False
        if not historical and not payroll_only and (actual_shortening is not None or holiday_baseline is not None or refresh_client):
            finance, _ = load_calculable_client_finance_facts(
                cursor, order, lock=lock, allow_planned=False, preserve_payment_due_dates=True,
            )
            if finance is None:
                return _Plan(replace(view, status="blocked", reason_code="case_pricing_service_facts_required"))
            items, ledger = query_case_accounting(self.connection, case_no, for_update=lock)
            stage_map = {item.payment_stage: item for item in finance.existing_obligations}
            stage_ids = {row.obligation_identity for row in finance.existing_obligations}
            stage_items = {item.identity: item for item in items if item.identity in stage_ids}
            holiday_correction = holiday_baseline is not None and _only_deposit(ledger, stage_map)
            if actual_shortening is not None:
                cash = finance.full_subsidy_client_cash or load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
                if cash is not None:
                    finance = replace(finance, full_subsidy_client_cash=cash)
                    client_mutability = classify_client_obligation_mutability(cursor, case_no, lock=lock)
                    coverage = sum(item.subsidy_covered_ntd for item in stage_items.values())
                    if coverage:
                        from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
                        # Confirmed scheme and current entitlement must still
                        # support any already-posted coverage. Never shift or
                        # reverse its source to force a new amount.
                        subsidy = (query_case_subsidy_amount(self.connection, case_no, lock=lock).amount_ntd
                                   if scheme and scheme["scheme"] == "split" else None)
                        if subsidy is None or not 0 <= coverage <= subsidy:
                            return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
                    basis = f"shortening:{actual_shortening.receipt_id}"
                    client, view = _verified_shortening_client_plan(
                        finance, basis, stage_map, stage_items, ledger, view, client_mutability,
                    )
                    if view.status == "blocked":
                        return _Plan(view)
                    verified_shortening = True
                    actions = client.actions if client is not None else ()
                    if order["status"] == OrderLifecycleStatus.COMPLETED:
                        completed_end = order.get("actual_end_date")
                    else:
                        pending_completion = order["status"] == OrderLifecycleStatus.IN_SERVICE
            if not verified_shortening and (actual_shortening or holiday_correction or
                                            (refresh_client and holiday_baseline is None)) and not _full_subsidy(finance):
                basis = (f"shortening:{actual_shortening.receipt_id}" if actual_shortening
                         else "holiday" if holiday_correction else "unpaid-refresh")
                client_mutability = classify_client_obligation_mutability(cursor, case_no, lock=lock)
                client, view = _client_plan(finance, basis, stage_map, stage_items, ledger, view, client_mutability)
                if view.status == "blocked":
                    return _Plan(view)
                actions = client.actions if client is not None else ()
                holiday_defaults = (_holiday_default_facts(cursor, finance.charge_days, lock=lock)
                                    if holiday_baseline is not None else ())
            elif not verified_shortening and holiday_baseline is not None and changed_payroll:
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            elif not general_payroll:
                return _Plan(UnsettledAdjustmentView("not_needed"))
        member_by_assignment = {member.assignment_identity: member for member in payroll.payroll.assignments}
        first_establishment = False
        if any(action.action is StaffObligationActionKind.CREATE for action in changed_payroll):
            if not general_payroll:
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            potential = lock_service_pay_owners(self.connection, case_no, for_update=lock)
            first_establishment = not potential and not root_evidence and all(
                action.action is StaffObligationActionKind.CREATE for action in changed_payroll
            )
            lineage_conflicts = frozenset(
                action.obligation_identity
                for action in changed_payroll if action.action is StaffObligationActionKind.CREATE
                if any(
                    root.assignment_id == int(action.assignment_identity.removeprefix("assignment:"))
                    or (root.cancelled and root.staff_id == member_by_assignment[action.assignment_identity].staff_id)
                    for root in potential
                )
            )
            if lineage_conflicts:
                reason = "payroll_backfill_original_obligation_conflict"
                if not historical:
                    return _Plan(replace(view, status="blocked", reason_code=reason))
                # An old cancelled or ambiguous obligation cannot be recreated.
                # A different caregiver with an independently proven owner can.
                review = (*review, reason)
                current = {
                    **mutability.obligations,
                    **{identity: StaffDetailMutability(reason) for identity in lineage_conflicts},
                }
                mutability = replace(mutability, obligations=current)
                changed_payroll = tuple(a for a in changed_payroll if a.obligation_identity not in lineage_conflicts)
                view = replace(view, payroll_rows=tuple(
                    replace(row, action="protected", remaining_after_ntd=None)
                    if row.obligation_identity in lineage_conflicts else row for row in view.payroll_rows
                ))
        for action in changed_payroll:
            if action.action is StaffObligationActionKind.CREATE:
                if action.due_date is None:
                    return _Plan(replace(view, status="blocked", reason_code="payroll_completion_due_date_basis_missing"))
                continue
            original = root_evidence.get(action.obligation_identity)
            source = staff_roots.get(action.obligation_identity)
            member = member_by_assignment.get(action.assignment_identity)
            if (action.action is not StaffObligationActionKind.REPLACE_UNPAID or original is None or source is None
                    or original.handover_corrections_exist
                    or (member is not None and member.staff_id != int(source["staff_id"]))):
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
        confirmed_split = bool(scheme and scheme["scheme"] == "split")
        try:
            prior_pending = False
            if confirmed_split and order["status"] == OrderLifecycleStatus.IN_SERVICE:
                schedule = select_scheduling_aggregate(cursor, case_no, lock=lock)
                prior_pending = bool(unestablished_split_funding_deferred(
                    cursor, case_no, int(scheme["version"]), order_version=order["lifecycle_version"],
                    scheduling_version=schedule["aggregate_version"], lock=lock,
                ))
            pending_full_subsidy = bool(
                (actual_shortening is not None or prior_pending) and confirmed_split
                and early_end_full_subsidy_funding_pending(
                    cursor, case_no, mutability=mutability, lock=lock,
                    full_subsidy=True if prior_pending else _full_subsidy(finance) if finance is not None else None,
                )
            )
            # Principal remains independently recalculable; an unestablished
            # full-subsidy funding route remains a decision, not a split payment.
            funding = _InstallmentPlan() if pending_full_subsidy else self._plan_installments(
                cursor, case_no, payroll, changed_payroll, mutability,
                confirmed_split=confirmed_split, lock=lock,
            )
        except ValueError as error:
            if str(error) not in _FUNDING_REVIEW_ERRORS:
                raise
            if not (first_establishment and confirmed_split and self._can_defer_partial_split(case_no)):
                return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
            funding = _InstallmentPlan(review=("payroll_funding_requires_review",))
        if confirmed_split and client is not None and funding.held_ids:
            # A conflicting split allocation cannot be represented as a
            # completed client-side shortening while its funding is unresolved.
            return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
        if first_establishment and confirmed_split and funding.held_ids and self._can_defer_partial_split(case_no):
            # A partial split without funding rows cannot produce a bank
            # export. No prior principal or split can be stranded here.
            funding = _InstallmentPlan(review=("payroll_funding_requires_review",))
        installment_updates = funding.updates
        review = tuple(dict.fromkeys((*review, *funding.review)))
        if funding.held_ids:
            changed_payroll = tuple(a for a in changed_payroll if a.obligation_identity not in funding.held_ids)
            view = replace(view, payroll_rows=tuple(
                replace(row, action="protected", remaining_after_ntd=None)
                if row.obligation_identity in funding.held_ids else row for row in view.payroll_rows
            ))
        reconcile_legacy_receipt = (
            verified_shortening and not review and (pending_completion or completed_end is not None)
            and _needs_legacy_shortening_reconciliation(cursor, case_no, actual_shortening.receipt_id, lock=lock)
        )
        if not actions and not changed_payroll and not installment_updates and not reconcile_legacy_receipt:
            return _Plan(replace(view, status="blocked" if review else "not_needed",
                                 reason_code=review[0] if review else None), staff_review_reasons=review)
        payroll = build_source_preview(case_no, payroll.payroll_version, payroll.payroll, changed_payroll)
        fingerprint = fingerprint_payload({
            "case": case_no, "order_version": order["lifecycle_version"], "basis": basis,
            "scheme": scheme, "holiday_baseline": holiday_baseline, "holiday_defaults": holiday_defaults,
            "amounts": asdict(view), "verified_shortening": verified_shortening,
            "completed_end": completed_end.isoformat() if completed_end is not None else None,
            "legacy_reconciliation": reconcile_legacy_receipt,
            "client": client.fingerprint.value if client is not None else None, "payroll": payroll.fingerprint.value,
            "ledger": tuple((tx.identity, tx.amount_ntd) for tx in ledger),
            "installments": tuple((identity, tuple((p.funding_kind, p.amount, p.due_date.isoformat() if p.due_date else None)
                                                    for p in portions))
                                  for identity, portions in installment_updates),
            "funding_before": _installment_fingerprint(mutability),
            "staff_review": review,
        }).value
        return _Plan(replace(view, status="ready", preview_fingerprint=fingerprint,
                             reason_code=("protected_accounting_difference" if actual_shortening else
                                          "holiday_difference_pending" if holiday_correction else
                                          review[0] if review else "payroll_entitlement_mismatch")),
                     client if actions else None, payroll if changed_payroll else None, basis,
                     shortening.receipt_id if shortening is not None else None, holiday_defaults,
                     installment_updates=installment_updates, staff_review_reasons=review,
                     verified_shortening=verified_shortening, completed_end=completed_end,
                     reconcile_legacy_receipt=reconcile_legacy_receipt, pending_completion=pending_completion)

    def _plan_installments(self, cursor, case_no, payroll, changed, mutability, *, confirmed_split, lock):
        changed_ids = {action.obligation_identity for action in changed}
        if not confirmed_split and not changed_ids:
            return _InstallmentPlan()
        existing = mutability.installments
        members = {item.assignment_identity: item for item in payroll.payroll.assignments}
        mutable = tuple(action for action in payroll.actions
                        if mutability.decision(action.obligation_identity).mutable)
        allocations = {}
        updates = []
        review = ()
        held_ids = frozenset()
        completed_on = query_subsidy_completion_date(cursor, case_no, for_update=lock) if confirmed_split else None
        if confirmed_split:
            from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

            subsidy = query_case_subsidy_amount(self.connection, case_no, lock=lock).amount_ntd
            if completed_on is None or subsidy is None:
                raise ValueError("staff_subsidy_split_amount_conflict")
            frozen_subsidy = 0
            for action in payroll.actions:
                identity = action.obligation_identity
                if mutability.decision(identity).mutable:
                    continue
                portions = {part.funding_kind: part for part in existing.get(identity, ())}
                amounts_before = {kind: part.amount_ntd for kind, part in portions.items()}
                fixed = tuple(part for part in portions.values() if not part.decision.mutable)
                adjustable = tuple(part for part in portions.values() if part.decision.mutable)
                # A paid root stays at its original principal. If just one
                # segment remains unpaid, its only conservative value is the remainder.
                if len(fixed) == len(adjustable) == 1:
                    remaining = action.before_amount.amount - fixed[0].amount_ntd
                    if remaining >= 0:
                        old = adjustable[0]
                        amounts_before[old.funding_kind] = remaining
                        if old.amount_ntd != remaining:
                            updates.append((identity, (PayrollInstallment(old.funding_kind, remaining, old.due_date),)))
                frozen_subsidy += amounts_before.get("subsidy", 0)
            service = {}
            amounts = {}
            for action in mutable:
                member = members.get(action.assignment_identity)
                if member is not None and action.after_amount.amount > 0:
                    service[member.staff_id] = (Decimal(str(member.actual_hours)), member.official_service_day_count)
                    amounts[member.staff_id] = action.after_amount.amount
            available = subsidy - frozen_subsidy
            if available < 0:
                # Posted funding cannot be reduced or moved to another
                # caregiver. No subsidy remains to allocate on unpaid details.
                available = 0
                review = ("payroll_funding_requires_review",)
            try:
                allocations = allocate_primary_staff_subsidy(available, service, amounts)
            except ValueError as error:
                if str(error) not in _FUNDING_REVIEW_ERRORS:
                    raise
                review = ("payroll_funding_requires_review",)
                # Do not guess where an unresolved positive subsidy goes. A
                # previously established client-only detail, or a cancellation
                # to zero, does not depend on the unresolved allocation.
                independent = frozenset(
                    action.obligation_identity for action in mutable
                    if action.after_amount.is_zero or _confirmed_client_only(existing.get(action.obligation_identity, ()))
                )
                held_ids = frozenset(action.obligation_identity for action in mutable
                                     if action.obligation_identity not in independent)
                allocations = dict.fromkeys(amounts, 0)
        for action in mutable:
            identity = action.obligation_identity
            old = {part.funding_kind: part for part in existing.get(identity, ())}
            if identity in held_ids or (not confirmed_split and identity not in changed_ids):
                continue
            member = members.get(action.assignment_identity)
            total = action.after_amount.amount
            if confirmed_split and total > 0:
                if member is None or completed_on is None:
                    raise ValueError("staff_subsidy_split_amount_conflict")
                portions = confirmed_subsidy_installments(total, allocations[member.staff_id], action.due_date, completed_on)
            elif member is not None and member.tiered_pricing:
                due_basis = query_subsidy_completion_date(cursor, case_no, for_update=lock)
                portions = payroll_installments(member, due_basis)
            elif old and total > 0:
                subsidy = old["subsidy"].amount_ntd if "subsidy" in old else 0
                if subsidy > 0:
                    raise ValueError("staff_subsidy_split_schedule_changed")
                portions = (PayrollInstallment("client", total, action.due_date),)
            else:
                portions = ()
            targets = {p.funding_kind: p for p in portions}
            for kind, original in old.items():
                target = targets.get(kind)
                targets[kind] = PayrollInstallment(kind, target.amount if target else 0,
                                                  original.due_date or (target.due_date if target else None))
            different = tuple(p for kind, p in sorted(targets.items())
                              if kind not in old or (p.amount, p.due_date) != (old[kind].amount_ntd, old[kind].due_date))
            if different:
                updates.append((identity, different))
        return _InstallmentPlan(tuple(updates), held_ids, review)

    def _can_defer_partial_split(self, case_no: str) -> bool:
        from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

        handoff = query_subsidy_payable_handoff(self.connection, case_no)
        # Full subsidy has a distinct unsplit Taishin route. Do not expose
        # a new payment there as a side effect of deferring partial funding.
        return (handoff.confirmed and handoff.scheme == "split" and not handoff.full_subsidy
                and handoff.subsidy_ntd is not None and handoff.subsidy_ntd > 0)

    def _historical_plan(self, cursor, order, *, lock):
        case_no = order["case_no"]
        prior_roots = lock_service_pay_owners(self.connection, case_no, for_update=lock)
        mutability = classify_staff_obligation_mutability(cursor, case_no, lock=lock)
        if mutability.root_closed:
            return _Plan(UnsettledAdjustmentView("blocked", "protected_principal_requires_review"))
        evidence = mutability.evidence
        historical = synchronize_historical_payroll(
            self.connection, case_no, dry_run=True, _include_review_sources=True,
        )
        items = historical.get("items") or (historical,)
        proposed = tuple(item for item in items if item.get("action") == "created")
        if not proposed and historical.get("reason") == "already_synced":
            return _Plan(UnsettledAdjustmentView("not_needed"))
        if not proposed and items and all(item.get("action") == "updated" for item in items):
            return _Plan(UnsettledAdjustmentView("not_needed"))
        existing = {row["assignment_id"]: row for row in evidence.values()}
        rows = []
        for item in items:
            assignment, staff = item.get("assignment_id"), item.get("staff_id")
            original = existing.get(assignment)
            if not assignment or not staff:
                continue
            identity = item.get("obligation_identity") or (
                original["obligation_identity"] if original else f"staff-obligation:assignment:{assignment}")
            before = int(original["amount_due_ntd"]) if original else 0
            paid = int(original["paid"]) if original else 0
            after = item.get("proposed_ntd") if item.get("action") == "created" else None
            rows.append(PayrollAdjustmentRow(
                identity, before, after, paid, 0 if original and original["status"] == "settled" else max(0, before-paid),
                after if original is None else None,
                staff, assignment, item.get("service_days"), item.get("service_hours"),
                after-before if after is not None else None, "create_missing" if after is not None else "protected",
            ))
        pending_reasons = frozenset(
            str(item["pending_reason"]) for item in (historical, *proposed) if item.get("pending_reason")
        )
        funding_pending = bool(pending_reasons)
        can_confirm = (
            order["status"] == OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED and not prior_roots
            and len(items) == len(proposed) and bool(proposed)
            and pending_reasons <= {"historical_payroll_funding_pending"}
            and all(item.get("obligation_identity") and item.get("due_date")
                    and item.get("service_days") and item.get("service_hours") and item.get("proposed_ntd", 0) > 0
                    for item in proposed)
        )
        view = UnsettledAdjustmentView(
            "blocked", "historical_payroll_source_requires_review",
            payroll_before_ntd=sum(int(row["amount_due_ntd"]) for row in evidence.values()) if evidence or not prior_roots else None,
            payroll_after_ntd=sum(row.after_ntd for row in rows if row.after_ntd is not None) if can_confirm else None,
            payroll_paid_ntd=sum(int(row["paid"]) for row in evidence.values()),
            payroll_rows=tuple(rows),
        )
        if not can_confirm:
            return _Plan(view)
        cursor.execute(
            "SELECT scheme,version FROM finance_case_subsidy_plan_events "
            "WHERE case_no=%s ORDER BY version DESC LIMIT 1" + (" FOR UPDATE" if lock else ""), (case_no,),
        )
        scheme = cursor.fetchone()
        if funding_pending and (not scheme or scheme["scheme"] != "split"
                                or not self._can_defer_partial_split(case_no)):
            return _Plan(replace(view, reason_code="payroll_funding_requires_review"))
        review = ("payroll_funding_requires_review",) if funding_pending else ()
        fingerprint = fingerprint_payload({
            "case": case_no, "order_version": order["lifecycle_version"], "scheme": scheme,
            "historical_review": historical,
        }).value
        return _Plan(replace(view, status="ready", reason_code=review[0] if review else "payroll_entitlement_mismatch",
                             preview_fingerprint=fingerprint), historical_preview=historical,
                     staff_review_reasons=review)


def _needs_legacy_shortening_reconciliation(cursor, case_no, receipt_id, *, lock):
    # Only the original erroneous reminder is retired by a new immutable
    # resolution receipt. Other old freezes or subsequent changes remain.
    cursor.execute(
        "SELECT 1 FROM order_terms_apply_receipts original "
        "WHERE original.case_no=%s AND original.id=%s "
        "AND JSON_TYPE(JSON_EXTRACT(original.result_snapshot,'$.accounting_freeze_reminder'))='STRING' "
        "AND NOT JSON_CONTAINS_PATH(original.result_snapshot,'one','$.split_shortening_coverage_target') "
        "AND NOT EXISTS (SELECT 1 FROM admin_command_receipts repair "
        "WHERE repair.command_family='unsettled-accounting-adjustment/v1' "
        "AND JSON_UNQUOTE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.case_no'))=original.case_no "
        "AND JSON_TYPE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.order_terms_receipt_id'))='INTEGER' "
        "AND CAST(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.order_terms_receipt_id') AS UNSIGNED)=original.id "
        "AND JSON_UNQUOTE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.status')) "
        "IN ('settled','deferred_until_completion'))" + (" FOR UPDATE" if lock else ""),
        (case_no, receipt_id),
    )
    return cursor.fetchone() is not None


def _verified_early_end_reconciliation_marker(cursor, case_no, plan, actor, receipt_key, reason):
    if not plan.reconcile_legacy_receipt:
        return None
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

    if query_case_subsidy_amount(cursor.connection, case_no, lock=True).amount_ntd is None:
        return None
    if plan.completed_end is not None:
        from infrastructure.mysql.open_accounting_refresh_repository import (
            _can_repair_completed_shortening_refund, _require_early_end_refund_covered,
            _reconcile_verified_shortening_refund,
        )
        from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired

        try:
            _require_early_end_refund_covered(cursor.connection, cursor, case_no)
        except SettlementReviewRequired as error:
            if str(error) != "client_early_end_refund_missing" or not _can_repair_completed_shortening_refund(cursor, case_no):
                return None
            _reconcile_verified_shortening_refund(
                cursor, case_no, key=receipt_key + ":legacy-refund", actor=actor, reason=reason,
            )
            try:
                _require_early_end_refund_covered(cursor.connection, cursor, case_no)
            except SettlementReviewRequired:
                return None
        status = "settled"
    elif plan.pending_completion:
        status = "deferred_until_completion"
    else:
        return None
    return {"case_no":case_no, "order_terms_receipt_id":plan.shortening_receipt_id, "status":status}


def _verified_shortening_client_plan(finance, basis, stage_map, stage_items, ledger, view, mutability):
    """A formal shortening may correct effective principal, never the posted cash.

    The canonical terms writer owns settled-stage controls and case-level refunds.
    Keep due dates on existing stages; reject ambiguous or noncash histories.
    """
    cash = finance.full_subsidy_client_cash
    if (cash is None or cash.unsupported_history or mutability.root_closed
            or not 0 <= cash.net_general_refunded_ntd <= cash.net_received_ntd
            or any(row.manual_amount is not None for row in finance.existing_obligations)
            or any(tx.item_identity == "unallocated" for tx in ledger)):
        return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    if any(
        (item.recognized_ntd or item.root_settled_ntd
         or item.actual_ntd < 0 or source.net_receipt_amount is None
         or item.actual_ntd != source.net_receipt_amount.amount
         or item.actual_ntd != source.net_settled_amount.amount
         or source.obligation_identity not in mutability.reasons
         or mutability.reasons.get(source.obligation_identity) not in
         (None, "detail_not_open", "posted_cash_history", "separate_correction", "posted_subsidy_coverage"))
        for source in stage_map.values()
        if (item := stage_items.get(source.obligation_identity)) is not None
    ) or any(source.obligation_identity not in stage_items and not (
        source.is_cancelled and not source.formal_history_exists and source.net_settled_amount.is_zero
    ) for source in stage_map.values()):
        return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    client = build_client_finance_terms_candidate(finance, basis, settle_full_subsidy=True)
    if client.blockers:
        return None, replace(view, status="blocked", reason_code=client.blockers[0])
    def effective_before(source):
        # A settled obligation may retain its original nominal and immutable
        # allocations even after the automatic effective principal is reduced.
        # Comparing nominal again would reprice it on every refresh.
        if source is None:
            return 0
        return (source.automatic_amount if source.automatic_amount is not None
                else source.contracted_amount).amount

    changes = {stage.payment_stage for stage in client.stage_plans
               if stage.amount.amount != effective_before(stage_map.get(stage.payment_stage))}
    if any(
        source.payment_stage in changes and (
            item.subsidy_covered_ntd or mutability.reasons.get(source.obligation_identity) == "posted_subsidy_coverage"
        ) for source in stage_map.values()
        if (item := stage_items.get(source.obligation_identity)) is not None
    ):
        # The canonical controlled-amount writer rejects repricing a covered
        # stage. An unchanged stage needs no write (nor a compensating
        # coverage reversal); other still-unpaid stages may safely change.
        return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    rows = []
    for stage, action in zip(client.stage_plans, client.actions, strict=True):
        source = stage_map.get(stage.payment_stage)
        identity = source.obligation_identity if source is not None else action.obligation_identity
        item = stage_items.get(identity)
        before = effective_before(source)
        after = stage.amount.amount
        paid = item.actual_ntd if item is not None else 0
        if before or after or paid:
            remaining = item.remaining_ntd if item is not None else None
            rows.append(ClientAdjustmentRow(identity, before, after, paid, remaining,
                        max(0, after-paid) if stage.payment_stage in changes else remaining,
                        stage.payment_stage.value,
                        "adjust_unpaid" if stage.payment_stage in changes else "unchanged"))
    view = replace(view, client_before_ntd=sum(row.before_ntd for row in rows),
                   client_after_ntd=sum(row.after_ntd for row in rows),
                   client_paid_ntd=sum(row.paid_ntd for row in rows), client_rows=tuple(rows))
    if not changes:
        return None, view
    def due(stage):
        source = stage_map.get(stage.payment_stage)
        return source.due_date if source is not None else stage.due_date
    return replace(
        client, payment_terms=None, subsidy_return_plan=None,
        actions=tuple(replace(action, after_due_date=stage_map[action.payment_stage].due_date)
                      if action.payment_stage in stage_map and action.action is not ClientObligationActionKind.CREATE_REFUND
                      else action for action in client.actions if action.payment_stage in changes),
        stage_plans=tuple(replace(stage, due_date=due(stage)) for stage in client.stage_plans
                          if stage.payment_stage in changes),
    ), view


def _client_plan(finance, basis, stage_map, stage_items, ledger, view, mutability):
    client = build_client_finance_terms_candidate(finance, basis)
    view = replace(
        view,
        client_before_ntd=sum(item.contracted_amount.amount for item in finance.existing_obligations),
        client_after_ntd=sum(stage.amount.amount for stage in client.stage_plans),
        client_paid_ntd=sum(item.actual_ntd for item in stage_items.values()),
        client_rows=_client_preview_rows(client, stage_map, stage_items, mutability),
    )
    if client.blockers:
        return None, replace(view, status="blocked", reason_code=client.blockers[0])
    changed_stages = {
        stage.payment_stage for stage in client.stage_plans
        if stage.amount.amount != (
            stage_map[stage.payment_stage].contracted_amount.amount if stage.payment_stage in stage_map else 0
        )
    }
    if not changed_stages:
        return None, view
    if any(tx.item_identity == "unallocated" for tx in ledger):
        return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    actions = tuple(
        action for action in client.actions
        if action.payment_stage in changed_stages and _client_action_allowed(
            action, stage_map.get(action.payment_stage), stage_items.get(action.obligation_identity), mutability,
        )
    )
    if not actions:
        return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    selected_stages = {action.payment_stage for action in actions}
    if selected_stages != changed_stages:
        view = replace(view, client_after_ntd=sum(
            stage.amount.amount if stage.payment_stage in selected_stages else
            stage_map[stage.payment_stage].contracted_amount.amount if stage.payment_stage in stage_map else 0
            for stage in client.stage_plans
        ))
    # Existing due dates are authoritative; the Apply path opts out of term writes.
    return replace(
        client, payment_terms=None,
        actions=tuple(replace(action, after_due_date=stage_map[action.payment_stage].due_date)
                      for action in actions),
        stage_plans=tuple(replace(stage, due_date=stage_map[stage.payment_stage].due_date)
                          for stage in client.stage_plans if stage.payment_stage in selected_stages),
    ), view


def _client_action_allowed(action, source, item, mutability):
    if action.action not in (ClientObligationActionKind.REPLACE_OPEN, ClientObligationActionKind.CANCEL_OPEN):
        return False
    if source is None or source.manual_amount is not None or item is None or mutability.root_closed:
        return False
    if source.obligation_identity not in mutability.reasons:
        return False
    reason = mutability.reasons[source.obligation_identity]
    # The existing open-partial-receipt route changes only the unpaid balance.
    # It never treats a fully returned receipt or historic link as unpaid.
    if reason is not None and not (reason == "posted_cash_history" and item.actual_ntd > 0):
        return False
    if (item.subsidy_covered_ntd or item.recognized_ntd or item.settled or item.payment_evidence
            or item.actual_ntd < 0 or item.actual_ntd != source.net_settled_amount.amount):
        return False
    if source.formal_history_exists and item.actual_ntd == 0:
        # A fully reversed or noncash-only stage still has history.
        return False
    return action.after_amount.amount >= item.actual_ntd


def _only_deposit(ledger, stage_map):
    deposits = {row.obligation_identity for row in stage_map.values() if row.payment_stage.value == "deposit"}
    return bool(ledger) and all(
        tx.kind == "receipt" and tx.item_identity in deposits and tx.amount_ntd > 0 for tx in ledger
    ) and all(
        not row.formal_history_exists or row.obligation_identity in deposits for row in stage_map.values()
    )


def _client_preview_rows(client, stage_map, stage_items, mutability):
    entries = []
    for stage, action in zip(client.stage_plans, client.actions, strict=True):
        source = stage_map.get(stage.payment_stage)
        identity = source.obligation_identity if source is not None else action.obligation_identity
        item = stage_items.get(identity)
        before = source.contracted_amount.amount if source is not None else 0
        after = stage.amount.amount
        paid = item.actual_ntd if item is not None else 0
        remaining_before = item.remaining_ntd if item is not None else None
        can_change = _client_action_allowed(action, source, item, mutability)
        label = "unchanged" if before == after else "adjust_unpaid" if can_change else "protected"
        remaining_after = remaining_before if before == after else max(0, after - paid) if can_change else None
        if before or after or paid:
            entries.append(ClientAdjustmentRow(
                identity, before, after, paid, remaining_before, remaining_after, stage.payment_stage.value, label,
            ))
    return tuple(entries)


def _payroll_preview_rows(preview, staff_roots, root_evidence, mutability):
    members = {item.assignment_identity: item for item in preview.payroll.assignments}
    entries = []
    for action in preview.actions:
        source = staff_roots.get(action.obligation_identity)
        before, after = action.before_amount.amount, action.after_amount.amount
        paid = int(source["paid"]) if source else 0
        member = members.get(action.assignment_identity)
        staff_id = int(source["staff_id"]) if source else member.staff_id if member else None
        if staff_id is None:
            raise ValueError("case_pricing_payroll_snapshot_required")
        remaining_before = (0 if source and source["status"] == "settled" else max(0, before - paid))
        original = root_evidence.get(action.obligation_identity)
        protected = (action.action is StaffObligationActionKind.APPEND_FROZEN_DELTA
                     or bool(original and original.handover_corrections_exist)
                     or not mutability.decision(action.obligation_identity).mutable)
        label = "unchanged" if before == after else "protected" if protected else (
            "create_missing" if action.action is StaffObligationActionKind.CREATE else "adjust_unpaid")
        remaining_after = remaining_before if before == after else after if not protected else None
        if before or after or paid:
            entries.append(PayrollAdjustmentRow(
                action.obligation_identity, before, after, paid, remaining_before, remaining_after, staff_id,
                int(action.assignment_identity.removeprefix("assignment:")),
                member.official_service_day_count if member else 0,
                float(member.actual_hours) if member else 0, after-before, label,
            ))
    return tuple(entries)




def _confirmed_client_only(portions):
    by_kind = {portion.funding_kind: portion for portion in portions}
    client, subsidy = by_kind.get("client"), by_kind.get("subsidy")
    return client is not None and client.amount_ntd > 0 and (subsidy is None or subsidy.amount_ntd == 0)

def _installment_fingerprint(mutability):
    return tuple(
        (identity, tuple((part.funding_kind, part.amount_ntd,
                          part.due_date.isoformat() if part.due_date else None, part.decision.reason_code)
                         for part in portions))
        for identity, portions in sorted(mutability.installments.items())
    )

def _holiday_default_facts(cursor, charge_days, *, lock):
    dates = sorted(day.service_date for day in charge_days)
    if not dates:
        return ()
    cursor.execute(
        "SELECT holiday_date,is_double_pay_default FROM holidays WHERE holiday_date BETWEEN %s AND %s "
        "ORDER BY holiday_date" + (" FOR UPDATE" if lock else ""), (dates[0], dates[-1]),
    )
    defaults = {row["holiday_date"]: int(row["is_double_pay_default"]) for row in cursor.fetchall()}
    return tuple((day.isoformat(), defaults.get(day, 0)) for day in dates)
