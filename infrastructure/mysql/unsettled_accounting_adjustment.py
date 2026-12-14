"""Adjust eligible unpaid principal without changing the underlying payment evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
from typing import Literal

from domains.client_finance.obligation_planning import (
    ClientFinanceTermsCandidate, ClientObligationActionKind, _full_subsidy, build_client_finance_terms_candidate,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import build_case_payroll_candidate
from domains.payroll.installments import payroll_installments
from infrastructure.mysql.accounting_freeze import (
    has_client_manual_override, has_paid_subsidy_installment, has_settled_subsidy_return,
    has_staff_manual_override, has_staff_principal_control, staff_principal_control_predicate,
)
from infrastructure.mysql.client_difference_repository import _has_separate_correction
from infrastructure.mysql.client_finance_terms_writer import persist_client_finance_terms_impact
from infrastructure.mysql.client_payments_query_repository import (
    ClientCoverageReconciliationRequired, query_case_accounting,
)
from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total
from infrastructure.mysql.order_terms_read_model import (
    is_holiday_pricing_excluded, load_calculable_client_finance_facts, lock_staff_mutexes,
    preflight_staff_ids, select_order, select_scheduling_aggregate,
)
from infrastructure.mysql.payroll_installments import (
    sync_unpaid_installments_for_amount, validate_unpaid_installments_for_amount,
)
from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository, lock_service_pay_owners
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount, staff_obligation_funding_not_held,
)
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
    installment_ids: tuple[str, ...] = ()
    basis: str | None = None
    shortening_receipt_id: int | None = None
    holiday_default_facts: tuple[tuple[str, int], ...] = ()
    historical_preview: dict | None = None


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

    def refresh_in_transaction(self, cursor, case_no: str, *, actor: str, refresh_client: bool) -> bool:
        """Recalculate only eligible unpaid facts under the caller's case transaction."""
        from infrastructure.mysql.open_staff_payable_refresh import SettlementReviewRequired

        ids = preflight_staff_ids(cursor, case_no)
        schedule = self._lock_owners(cursor, case_no, ids)
        plan = self._plan(case_no, lock=True, refresh_client=refresh_client)
        if plan.view.status == "not_needed":
            return False
        if (plan.view.status != "ready" or plan.holiday_default_facts
                or load_frozen_holiday_case_total(cursor, case_no) is not None
                or has_client_manual_override(cursor, case_no, lock=True)
                or has_staff_manual_override(cursor, case_no, lock=True)
                or has_paid_subsidy_installment(cursor, case_no, lock=True)
                or has_settled_subsidy_return(cursor, case_no, lock=True)):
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
            ), synchronize_government=False, synchronize_payment_terms=False)
        if plan.historical_preview is not None:
            observed = synchronize_historical_payroll(
                self.connection, case_no, actor=context, _include_review_sources=True,
            )
            if observed != plan.historical_preview:
                raise PricingConflict("unsettled_adjustment_stale")
        if plan.payroll is not None:
            for action in plan.payroll.actions:
                if action.obligation_identity in plan.installment_ids:
                    if not sync_unpaid_installments_for_amount(
                        cursor, action.obligation_identity, action.before_amount.amount, action.after_amount.amount,
                    ):
                        raise PricingConflict("payroll_funding_requires_review")
            workflow = PayrollRebuildWorkflow(
                MySqlPayrollRebuildRepository(self.connection), lambda: MySqlUnitOfWork(self.connection),
            )
            workflow.persist_source_preview(
                case_no, plan.payroll, actor=context, key=IdempotencyKey(receipt_key),
                correlation_id=correlation, synchronize_funding=False, synchronize_due_date=False, reason=reason,
            )
        result = replace(
            plan.view, status="not_needed", reason_code=None, preview_fingerprint=None,
            client_before_ntd=plan.view.client_after_ntd, payroll_before_ntd=plan.view.payroll_after_ntd,
            client_rows=tuple(replace(row, before_ntd=row.after_ntd, remaining_before_ntd=row.remaining_after_ntd)
                              for row in plan.view.client_rows),
            payroll_rows=tuple(replace(
                row, before_ntd=row.after_ntd if row.after_ntd is not None else row.before_ntd,
                remaining_before_ntd=row.remaining_after_ntd, delta_ntd=0, action="unchanged",
            ) for row in plan.view.payroll_rows),
        )
        snapshot = {"adjustment": asdict(result)}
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

    def _plan(self, case_no: str, *, lock: bool, refresh_client: bool = False) -> _Plan:
        try:
            with self.connection.cursor(DictCursor) as cursor:
                order = select_order(cursor, case_no, lock=lock)
                return self._plan_for_order(cursor, order, lock=lock, refresh_client=refresh_client)
        except ClientCoverageReconciliationRequired:
            return _Plan(UnsettledAdjustmentView("blocked", "protected_principal_requires_review"))
        except ValueError as error:
            if not is_pricing_input_missing(error):
                raise
            return _Plan(UnsettledAdjustmentView("blocked", str(error)))

    def _plan_for_order(self, cursor, order, *, lock, refresh_client=False):
        case_no = order["case_no"]
        if order["status"] in (OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
                               OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED):
            return self._historical_plan(cursor, order, lock=lock)
        if order["status"] not in (
            OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.COMPLETED,
        ) or is_holiday_pricing_excluded(cursor, order, lock=lock):
            return _Plan(UnsettledAdjustmentView("not_needed"))
        suffix = " FOR UPDATE" if lock else ""
        shortening = find_service_shortening_pricing_basis(cursor, order, lock=lock)
        cursor.execute(
            "SELECT scheme,version FROM finance_case_subsidy_plan_events "
            "WHERE case_no=%s ORDER BY version DESC LIMIT 1" + suffix, (case_no,),
        )
        scheme = cursor.fetchone()
        actual_shortening = shortening if scheme and scheme["scheme"] in ("advance", "direct") else None
        holiday_baseline = load_frozen_holiday_case_total(cursor, case_no, shortening=shortening)
        general_payroll = order["status"] in (OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.COMPLETED)
        if not general_payroll and holiday_baseline is None:
            return _Plan(UnsettledAdjustmentView("not_needed"))

        payroll_facts = MySqlPayrollRebuildRepository(self.connection).load(case_no, for_update=lock)
        if not any(row.effective for row in payroll_facts.service_facts):
            return _Plan(UnsettledAdjustmentView("blocked", "case_pricing_service_facts_required"))
        calculated = build_case_payroll_candidate(
            payroll_facts.service_facts, payroll_facts.rate_snapshots, payroll_facts.terms, payroll_facts.adjustments,
        )
        base_actions = _build_actions(calculated, payroll_facts.existing_obligations, payroll_facts.staff_payment_due_date)
        payroll = build_source_preview(case_no, payroll_facts.payroll_version, calculated, base_actions)
        staff_roots = _staff_payment_evidence(cursor, case_no)
        staff_paid = sum(int(row["paid"]) for row in staff_roots.values())
        root_evidence = {row.obligation_identity: row for row in payroll_facts.existing_obligations}
        changed_payroll = tuple(
            replace(action, due_date=root_evidence[action.obligation_identity].due_date)
            if action.obligation_identity in root_evidence else action
            for action in payroll.actions if action.delta_amount.amount
        )
        view = UnsettledAdjustmentView(
            "not_needed", payroll_before_ntd=sum(item.amount_due.amount for item in payroll_facts.existing_obligations),
            payroll_after_ntd=payroll.payroll.total_payable.amount, payroll_paid_ntd=staff_paid,
            payroll_rows=_payroll_preview_rows(payroll, staff_roots, root_evidence),
        )
        client = None
        actions = ()
        holiday_correction = False
        basis = "payroll"
        holiday_defaults = ()
        ledger = ()
        if actual_shortening is not None or holiday_baseline is not None or refresh_client:
            finance, _ = load_calculable_client_finance_facts(
                cursor, order, lock=lock, allow_planned=False, preserve_payment_due_dates=True,
            )
            if finance is None:
                return _Plan(replace(view, status="blocked", reason_code="case_pricing_service_facts_required"))
            items, ledger = query_case_accounting(self.connection, case_no, for_update=lock)
            stage_map = {item.payment_stage: item for item in finance.existing_obligations}
            stage_ids = {row.obligation_identity for row in finance.existing_obligations}
            stage_items = {item.identity: item for item in items if item.identity in stage_ids}
            holiday_correction = holiday_baseline is not None and _only_deposit(
                ledger, stage_map, payroll_facts.existing_obligations,
            )
            if (actual_shortening or holiday_correction or (refresh_client and holiday_baseline is None)) and not _full_subsidy(finance):
                basis = (f"shortening:{actual_shortening.receipt_id}" if actual_shortening
                         else "holiday" if holiday_correction else "unpaid-refresh")
                client, view = _client_plan(cursor, finance, basis, stage_map, stage_items, ledger, view)
                if view.status == "blocked":
                    return _Plan(view)
                actions = client.actions if client is not None else ()
                holiday_defaults = (_holiday_default_facts(cursor, finance.charge_days, lock=lock)
                                    if holiday_baseline is not None else ())
            elif holiday_baseline is not None and changed_payroll:
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            elif not general_payroll:
                return _Plan(UnsettledAdjustmentView("not_needed"))
        if not actions and not changed_payroll:
            return _Plan(view)
        if scheme and scheme["scheme"] == "split":
            return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
        if changed_payroll:
            cursor.execute(
                "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s" + suffix, (case_no,),
            )
            if cursor.fetchone() is not None:
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))

        member_by_assignment = {member.assignment_identity: member for member in payroll.payroll.assignments}
        if any(action.action is StaffObligationActionKind.CREATE for action in changed_payroll):
            if not general_payroll:
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            potential = lock_service_pay_owners(self.connection, case_no, for_update=lock)
            if any(
                root.assignment_id == int(action.assignment_identity.removeprefix("assignment:"))
                or (root.cancelled and root.staff_id == member_by_assignment[action.assignment_identity].staff_id)
                for action in changed_payroll if action.action is StaffObligationActionKind.CREATE
                for root in potential
            ):
                return _Plan(replace(view, status="blocked", reason_code="payroll_backfill_original_obligation_conflict"))
        installment_ids = []
        for action in changed_payroll:
            if action.action is StaffObligationActionKind.CREATE:
                if action.due_date is None:
                    return _Plan(replace(view, status="blocked", reason_code="payroll_completion_due_date_basis_missing"))
                member = member_by_assignment[action.assignment_identity]
                if any(portion.funding_kind == "subsidy" for portion in payroll_installments(member, None)):
                    return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
                continue
            original = root_evidence.get(action.obligation_identity)
            source = staff_roots.get(action.obligation_identity)
            member = member_by_assignment.get(action.assignment_identity)
            if (action.action is not StaffObligationActionKind.REPLACE_UNPAID or original is None or source is None
                    or original.handover_corrections_exist
                    or (member is not None and member.staff_id != int(source["staff_id"]))
                    or not source.get("funding_not_held", True) or int(source["paid"]) != 0):
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            if has_staff_principal_control(cursor, action.obligation_identity, lock=lock):
                return _Plan(replace(view, status="blocked", reason_code="protected_principal_requires_review"))
            try:
                portions = validate_unpaid_installments_for_amount(
                    cursor, action.obligation_identity, action.before_amount.amount, action.after_amount.amount,
                    for_update=lock,
                )
            except ValueError as error:
                if str(error) not in {"staff_subsidy_split_schedule_changed", "payroll_installment_amount_below_subsidy"}:
                    raise
                return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
            if any(p.funding_kind == "subsidy" and p.amount > 0 for p in portions):
                return _Plan(replace(view, status="blocked", reason_code="payroll_funding_requires_review"))
            if portions:
                installment_ids.append(action.obligation_identity)

        payroll = build_source_preview(case_no, payroll.payroll_version, payroll.payroll, changed_payroll)
        fingerprint = fingerprint_payload({
            "case": case_no, "order_version": order["lifecycle_version"], "basis": basis,
            "scheme": scheme, "holiday_baseline": holiday_baseline, "holiday_defaults": holiday_defaults,
            "amounts": asdict(view),
            "client": client.fingerprint.value if client is not None else None, "payroll": payroll.fingerprint.value,
            "ledger": tuple((tx.identity, tx.amount_ntd) for tx in ledger), "installments": installment_ids,
        }).value
        return _Plan(replace(view, status="ready", preview_fingerprint=fingerprint,
                             reason_code=("protected_accounting_difference" if actual_shortening else
                                          "holiday_difference_pending" if holiday_correction else "payroll_entitlement_mismatch")),
                     client if actions else None, payroll if changed_payroll else None, tuple(installment_ids), basis,
                     shortening.receipt_id if shortening is not None else None, holiday_defaults)

    def _historical_plan(self, cursor, order, *, lock):
        case_no = order["case_no"]
        prior_roots = lock_service_pay_owners(self.connection, case_no, for_update=lock)
        evidence = _staff_payment_evidence(cursor, case_no)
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
        can_confirm = (
            order["status"] == OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED and not prior_roots
            and len(items) == len(proposed) and bool(proposed)
            and not historical.get("pending_reason")
            and all(item.get("obligation_identity") and item.get("due_date") and not item.get("pending_reason")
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
        if scheme and scheme["scheme"] == "split":
            return _Plan(replace(view, reason_code="payroll_funding_requires_review"))
        fingerprint = fingerprint_payload({
            "case": case_no, "order_version": order["lifecycle_version"], "scheme": scheme,
            "historical_review": historical,
        }).value
        return _Plan(replace(view, status="ready", reason_code="payroll_entitlement_mismatch",
                             preview_fingerprint=fingerprint), historical_preview=historical)


def _client_plan(cursor, finance, basis, stage_map, stage_items, ledger, view):
    client = build_client_finance_terms_candidate(finance, basis)
    view = replace(
        view,
        client_before_ntd=sum(item.contracted_amount.amount for item in finance.existing_obligations),
        client_after_ntd=sum(stage.amount.amount for stage in client.stage_plans),
        client_paid_ntd=sum(item.actual_ntd for item in stage_items.values()),
        client_rows=_client_preview_rows(client, stage_map, stage_items),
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
    actions = tuple(action for action in client.actions if action.payment_stage in changed_stages)
    for action in actions:
        source = stage_map.get(action.payment_stage)
        item = stage_items.get(action.obligation_identity)
        if not _client_action_allowed(action, source, item) or (
            source is not None and _has_separate_correction(cursor, source.obligation_identity)
        ):
            return None, replace(view, status="blocked", reason_code="protected_principal_requires_review")
    # Existing due dates are authoritative; the Apply path opts out of term writes.
    return replace(
        client, payment_terms=None,
        actions=tuple(replace(action, after_due_date=stage_map[action.payment_stage].due_date)
                      for action in actions),
        stage_plans=tuple(replace(stage, due_date=stage_map[stage.payment_stage].due_date)
                          for stage in client.stage_plans if stage.payment_stage in changed_stages),
    ), view


def _client_action_allowed(action, source, item):
    if action.action not in (ClientObligationActionKind.REPLACE_OPEN, ClientObligationActionKind.CANCEL_OPEN):
        return False
    if source is None or source.manual_amount is not None or item is None:
        return False
    if (item.subsidy_covered_ntd or item.recognized_ntd or item.settled or item.payment_evidence
            or item.actual_ntd < 0 or item.actual_ntd != source.net_settled_amount.amount):
        return False
    if source.formal_history_exists and item.actual_ntd == 0:
        # A fully reversed or noncash-only stage still has history.
        return False
    return action.after_amount.amount >= item.actual_ntd


def _only_deposit(ledger, stage_map, staff):
    deposits = {row.obligation_identity for row in stage_map.values() if row.payment_stage.value == "deposit"}
    return bool(ledger) and all(
        tx.kind == "receipt" and tx.item_identity in deposits and tx.amount_ntd > 0 for tx in ledger
    ) and not any(item.payout_history_exists for item in staff) and all(
        not row.formal_history_exists or row.obligation_identity in deposits for row in stage_map.values()
    )


def _client_preview_rows(client, stage_map, stage_items):
    entries = []
    for stage, action in zip(client.stage_plans, client.actions, strict=True):
        source = stage_map.get(stage.payment_stage)
        identity = source.obligation_identity if source is not None else action.obligation_identity
        item = stage_items.get(identity)
        before = source.contracted_amount.amount if source is not None else 0
        after = stage.amount.amount
        paid = item.actual_ntd if item is not None else 0
        remaining_before = item.remaining_ntd if item is not None else None
        can_change = _client_action_allowed(action, source, item)
        remaining_after = remaining_before if before == after else max(0, after - paid) if can_change else None
        if before or after or paid:
            entries.append(ClientAdjustmentRow(
                identity, before, after, paid, remaining_before, remaining_after, stage.payment_stage.value,
            ))
    return tuple(entries)


def _payroll_preview_rows(preview, staff_roots, root_evidence):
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
                     or bool(source and (paid or source.get("amount_controlled") or
                                        not source.get("funding_not_held", True))))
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


def _staff_payment_evidence(cursor, case_no):
    cursor.execute(
        "SELECT root.obligation_identity,root.assignment_id,root.staff_id,"
        "CASE WHEN MAX(historical.confirmation_kind) IS NOT NULL THEN 'settled' ELSE root.status END AS status,"
        f"ANY_VALUE({effective_staff_obligation_amount('root')}) AS amount_due_ntd,"
        f"ANY_VALUE({staff_obligation_funding_not_held('root')}) AS funding_not_held,"
        "ANY_VALUE(EXISTS(SELECT 1 FROM payroll_amount_controls control "
        "WHERE control.obligation_identity=root.obligation_identity "
        f"AND {staff_principal_control_predicate('control')})) AS amount_controlled,"
        "COALESCE(SUM(CASE WHEN p.event_type='payout' THEN l.allocated_amount_ntd "
        "WHEN p.event_type IN ('return','reversal') THEN -l.allocated_amount_ntd ELSE 0 END),0) "
        "+ COALESCE(MAX(CASE WHEN historical.confirmation_kind='paid' THEN historical.amount_snapshot_ntd END),0) AS paid "
        "FROM staff_obligations root LEFT JOIN historical_staff_payout_projections historical "
        "ON historical.obligation_identity=root.obligation_identity "
        "AND historical.obligation_payroll_version=root.payroll_version "
        f"AND historical.amount_snapshot_ntd={effective_staff_obligation_amount('root')} "
        "LEFT JOIN staff_obligations obligation "
        "ON obligation.case_no=root.case_no AND (obligation.obligation_identity=root.obligation_identity "
        "OR obligation.source_obligation_identity=root.obligation_identity) "
        "LEFT JOIN staff_payout_obligation_links l ON l.obligation_identity=obligation.obligation_identity "
        "LEFT JOIN staff_payout_events p ON p.id=l.payout_event_id "
        "WHERE root.case_no=%s AND root.obligation_kind='service_pay' AND root.status<>'cancelled' "
        "GROUP BY root.obligation_identity,root.assignment_id,root.staff_id,root.status", (case_no,),
    )
    return {row["obligation_identity"]: row for row in cursor.fetchall()}
