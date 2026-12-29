"""
File: order_terms_repository.py
Description: 實作 Orders Terms transaction 與 typed borrowed owner read adapter。
"""

from __future__ import annotations

from dataclasses import asdict, replace
from infrastructure.mysql.precontract_matching_plan_sync import (MatchingPlanSyncResult, prelock_matching_staff, query_precontract_matching_plan, sync_precontract_matching_plan_on_order_dates_change)

from collections.abc import Mapping
from datetime import date
import json
from typing import Any, cast

from pymysql.err import IntegrityError

from domains.orders.terms import OrderCookingRequirementFacts
from domains.scheduling.assignment_plan import service_shift_may_overlap
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import IdempotencyKey
from subsystems.orders.terms_workflow import (
    ClientFinanceImpactPersistenceCommand,
    CommandClaimState,
    LifecycleImpactPersistenceCommand,
    OrderTermsApplyRequest,
    OrderTermsPersistenceCommand,
    OrderTermsPreview,
    OrderTermsQueryFacts,
    OrderTermsReceipt,
    OrderTermsReceiptPersistenceCommand,
    OrderTermsRegistryFacts,
    PayrollImpactPersistenceCommand,
    SchedulingReplacementCommand,
    SchedulingReplacementResult,
    StoredTermsReceipt,
    TermsWorkflowFacts,
)

from .client_finance_terms_writer import persist_client_finance_terms_impact
from .order_terms_read_model import (
    load_order_facts,
    load_registry_terms_facts,
    load_terms_locked_facts,
    load_terms_preview_facts,
    load_terms_query_facts,
    preflight_staff_ids,
)
from .order_lifecycle_impact_writer import persist_order_lifecycle_impact
from .scheduling_replacement_writer import persist_scheduling_replacement
from .scheduling_occupancy_facts import _waiting_lock_rows, load_occupancy_snapshot
from .payroll_terms_writer import persist_payroll_terms_impact, persist_scheduling_assignment_rate_snapshots


class MySqlOrderTermsRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._prelocked_matching_staff = ()

    def load_for_query(self, case_no: str) -> OrderTermsQueryFacts:
        with self._connection.cursor() as cursor:
            facts = load_terms_query_facts(cursor, case_no)
            return replace(facts, matching_plan_sync=query_precontract_matching_plan(cursor, case_no))

    def sync_matching_plan(self, case_no, *, actor, sync_client_due_dates=True):
        return sync_precontract_matching_plan_on_order_dates_change(
            self._connection, case_no, actor=actor, prelocked_staff_ids=self._prelocked_matching_staff,
            sync_client_due_dates=sync_client_due_dates,
        )

    def load_for_preview(self, case_no: str, *, proposed_terms=None, floor_fee_correction: bool = False, allow_started_service_change: bool = False, has_replacement_service_dates: bool = False) -> TermsWorkflowFacts:
        with self._connection.cursor() as cursor:
            facts = load_terms_preview_facts(cursor, case_no, proposed_terms, floor_fee_correction=floor_fee_correction,
                                             allow_started_service_change=allow_started_service_change,
                                             has_replacement_service_dates=has_replacement_service_dates)
            if (proposed_terms is not None and not facts.order.historical_terms_correction_available
                    and facts.order.terms.service_time != proposed_terms.service_time):
                _validate_active_reservation_time(
                    cursor, case_no, proposed_terms.service_time, preflight_staff_ids(cursor, case_no), lock=False,
                )
            return facts

    def load_for_registry(self, case_no: str) -> OrderTermsRegistryFacts:
        with self._connection.cursor() as cursor:
            return load_registry_terms_facts(cursor, case_no)

    def load_cooking_requirement(
        self, case_no: str, *, for_update: bool = False,
    ) -> OrderCookingRequirementFacts:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.lifecycle_version,o.requires_cooking,"
                "EXISTS(SELECT 1 FROM order_service_data_locks l WHERE l.case_no=o.case_no) "
                "AS service_data_locked FROM orders o WHERE o.case_no=%s"
                + (" FOR UPDATE" if for_update else ""),
                (case_no,),
            )
            row = cursor.fetchone()
        if row is None:
            raise ValueError("order_not_found")
        return OrderCookingRequirementFacts(
            str(row["case_no"]), int(row["lifecycle_version"]),
            None if row["requires_cooking"] is None else bool(row["requires_cooking"]),
            bool(row["service_data_locked"]),
        )

    def update_cooking_requirement(
        self, case_no: str, requires_cooking: bool, expected_order_version: int,
    ) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET requires_cooking=%s,lifecycle_version=lifecycle_version+1 "
                "WHERE case_no=%s AND lifecycle_version=%s AND requires_cooking IS NULL",
                (requires_cooking, case_no, expected_order_version),
            )
            return cursor.rowcount == 1

    def edit_cooking_requirement(
        self, case_no: str, requires_cooking: bool | None, expected_order_version: int,
    ) -> bool:
        """Admin BeClass correction under its existing command/UOW; no pricing/schedule changes."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET requires_cooking=%s,lifecycle_version=lifecycle_version+1 "
                "WHERE case_no=%s AND lifecycle_version=%s",
                (requires_cooking, case_no, expected_order_version),
            )
            return cursor.rowcount == 1

    def load_order_terms(
        self, case_no: str, *, for_update: bool = False
    ):
        """Expose the owner root as a typed borrowed read for M3 coordination."""

        with self._connection.cursor() as cursor:
            return load_order_facts(cursor, case_no, for_update=for_update)

    def preflight_impacted_staff_ids(self, case_no: str) -> tuple[int, ...]:
        with self._connection.cursor() as cursor:
            return preflight_staff_ids(cursor, case_no)

    def load_for_apply(
        self,
        case_no: str,
        preflight_staff_ids: tuple[int, ...],
        *, proposed_terms=None, floor_fee_correction: bool = False, allow_started_service_change: bool = False,
        has_replacement_service_dates: bool = False,
    ) -> TermsWorkflowFacts:
        self._prelocked_matching_staff = prelock_matching_staff(self._connection, case_no)
        with self._connection.cursor() as cursor:
            facts = load_terms_locked_facts(
                cursor, case_no, preflight_staff_ids, proposed_terms=proposed_terms,
                floor_fee_correction=floor_fee_correction,
                allow_started_service_change=allow_started_service_change,
                has_replacement_service_dates=has_replacement_service_dates,
            )
            if (proposed_terms is not None and not facts.order.historical_terms_correction_available
                    and facts.order.terms.service_time != proposed_terms.service_time):
                _validate_active_reservation_time(
                    cursor, case_no, proposed_terms.service_time, preflight_staff_ids, lock=True,
                )
            return facts

    def claim_command(
        self,
        request: OrderTermsApplyRequest,
        command_fingerprint: PreviewFingerprint,
    ) -> CommandClaimState:
        with self._connection.cursor() as cursor:
            if _insert_command_claim(cursor, request, command_fingerprint):
                return CommandClaimState.CREATED
            claim_row = _lock_command_claim(cursor, cast(IdempotencyKey, request.idempotency_key))
        return _claim_state(request, command_fingerprint, claim_row)

    def find_receipt(
        self,
        key: IdempotencyKey,
        *,
        for_update: bool,
    ) -> StoredTermsReceipt | None:
        lock_clause = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL + lock_clause, (key.value,))
            receipt_row = cursor.fetchone()
        return None if receipt_row is None else _stored_receipt(receipt_row)

    def append_terms_event(
        self,
        request: OrderTermsApplyRequest,
        preview: OrderTermsPreview,
    ) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO order_terms_change_events "
                "(case_no,expected_order_version,resulting_order_version,"
                "preview_fingerprint,idempotency_key,actor,reason,"
                "correlation_id,before_terms,after_terms) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                _terms_event_values(request, preview),
            )
            return int(cursor.lastrowid)

    def persist_ordered_pricing_change(
        self, request: OrderTermsApplyRequest, preview: OrderTermsPreview, resulting_order_version: int,
    ) -> int:
        """Write the companion pricing event in the same locked Terms Apply UOW."""
        from infrastructure.mysql.pricing_configuration_repository import (
            _append_case_pricing_event, ordered_plans_payload,
        )
        change = preview.ordered_pricing_change
        if change is None:
            raise ValueError("pricing_service_plans_required")
        with self._connection.cursor() as cursor:
            return _append_case_pricing_event(
                cursor, request.case_no, change.revision,
                ordered_plans_payload(change.entitlement, change.plans),
                request.actor.actor_id, request.reason or "", terms_order_version=resulting_order_version,
            )

    def replace_scheduling_generation(
        self,
        command: SchedulingReplacementCommand,
    ) -> SchedulingReplacementResult:
        with self._connection.cursor() as cursor:
            result = persist_scheduling_replacement(cursor, command)
            if command.carry_existing_payroll_rates:
                persist_scheduling_assignment_rate_snapshots(cursor, command, result)
            return result

    def update_order_terms(
        self,
        command: OrderTermsPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_ORDER_UPDATE_SQL, _order_update_values(command))
            if cursor.rowcount != 1:
                raise RuntimeError("order_version_conflict")

    def replace_confirmed_service_dates(
        self,
        candidate,
        request: OrderTermsApplyRequest,
        command_fingerprint: PreviewFingerprint,
        *, sync_client_due_dates: bool = False,
    ):
        from infrastructure.mysql.matching_schedule_confirmation_repository import (
            MySqlMatchingScheduleConfirmationRepository,
        )
        from infrastructure.mysql.service_date_confirmation_repository import (
            MySqlServiceDateConfirmationRepository,
        )

        receipt = MySqlServiceDateConfirmationRepository(self._connection).save(
            candidate,
            actor=request.actor.actor_id,
            reason=request.reason,
            idempotency_key=cast(IdempotencyKey, request.idempotency_key).value,
            command_fingerprint=command_fingerprint.value,
            sync_matching_plan=False,
            sync_client_due_dates=sync_client_due_dates,
        )
        MySqlMatchingScheduleConfirmationRepository(
            self._connection
        ).invalidate_current_snapshot(candidate.case_no)
        return receipt

    def persist_client_finance_impact(
        self,
        command: ClientFinanceImpactPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            persist_client_finance_terms_impact(cursor, command)

    def persist_historical_correction(self, plan, request):
        from infrastructure.mysql.pricing_configuration_repository import persist_historical_repricing
        persist_historical_repricing(self._connection, plan, request.actor.actor_id, request.reason,
            request.idempotency_key.value)

    def persist_payroll_impact(
        self,
        command: PayrollImpactPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            persist_payroll_terms_impact(cursor, command)

    def persist_lifecycle_impact(
        self,
        command: LifecycleImpactPersistenceCommand,
    ) -> int:
        with self._connection.cursor() as cursor:
            return persist_order_lifecycle_impact(cursor, command)

    def save_receipt(
        self,
        command: OrderTermsReceiptPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _RECEIPT_INSERT_SQL,
                _receipt_insert_values(command),
            )
            from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

            sync_unpaid_case_due_dates(cursor, command.stored_receipt.receipt.case_no)


def _insert_command_claim(cursor, request, command_fingerprint) -> bool:
    try:
        cursor.execute(
            "INSERT INTO application_command_claims "
            "(idempotency_key,command_family,aggregate_identity,"
            "command_fingerprint,correlation_id) "
            "VALUES (%s,'orders_terms',%s,%s,%s)",
            (
                request.idempotency_key.value,
                request.case_no,
                command_fingerprint.value,
                request.correlation_id.value,
            ),
        )
    except IntegrityError as error:
        if _mysql_error_code(error) != 1062:
            raise
        return False
    return True


def _lock_command_claim(cursor, key: IdempotencyKey):
    cursor.execute(
        "SELECT command_family,aggregate_identity,command_fingerprint "
        "FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE",
        (key.value,),
    )
    claim_row = cursor.fetchone()
    if not isinstance(claim_row, Mapping):
        raise RuntimeError("idempotency_claim_missing")
    return claim_row


def _claim_state(request, command_fingerprint, claim_row) -> CommandClaimState:
    expected = (
        "orders_terms",
        request.case_no,
        command_fingerprint.value,
    )
    actual = (
        str(claim_row["command_family"]),
        str(claim_row["aggregate_identity"]),
        str(claim_row["command_fingerprint"]),
    )
    if actual == expected:
        return CommandClaimState.MATCHED
    return CommandClaimState.MISMATCH


def _terms_event_values(request, preview) -> tuple[object, ...]:
    after = preview.after.canonical_payload()
    plan = preview.historical_correction
    if plan is not None and plan.terms_pricing_revision is not None:
        from subsystems.client_finance.pricing_configuration import pricing_payload

        after["historical_accounting"] = pricing_payload({
            "source_versions": plan.source_versions,
            "terms_pricing_revision": plan.terms_pricing_revision,
            "pending": plan.pending,
            "carry": plan.carry,
            "pending_floor_fee_basis": plan.pending_floor_fee_basis,
            "pending_service_basis": plan.pending_service_basis,
        })
    return (
        request.case_no,
        preview.order_version,
        preview.order_version + 1,
        preview.fingerprint.value,
        request.idempotency_key.value,
        request.actor.actor_id,
        request.reason,
        request.correlation_id.value,
        _canonical_json(preview.before.canonical_payload()),
        _canonical_json(after),
    )


def _validate_active_reservation_time(cursor, case_no, service_time, staff_ids, *, lock):
    if not staff_ids:
        return
    reservations = tuple(row for row in _waiting_lock_rows(cursor, staff_ids, lock) if row["case_no"] == case_no)
    if not reservations:
        return
    if not service_time.complete:
        raise ValueError("service_time_terms_required")
    external, _ = load_occupancy_snapshot(cursor, staff_ids, case_no, lock=lock)
    if any(
        fact.source_case_no != case_no and fact.staff_id == row["staff_id"]
        and service_shift_may_overlap(row["occupancy_date"], service_time, fact)
        for row in reservations for fact in external
    ):
        raise ValueError("staff_occupancy_conflict")


def _order_update_values(command) -> tuple[object, ...]:
    terms = command.terms
    return (
        terms.planned_start_date,
        command.planned_end_date,
        terms.service_days,
        terms.service_hours_per_day,
        terms.requires_cooking,
        terms.floor_fee.amount,
        terms.service_time.start_time,
        terms.service_time.end_time,
        terms.service_time.end_day_offset,
        command.actual_end_date,
        command.actual_start_date,
        command.lifecycle_status.value,
        command.resulting_order_version,
        command.case_no,
        command.expected_order_version,
    )


def _receipt_insert_values(command) -> tuple[object, ...]:
    stored_receipt = command.stored_receipt
    receipt = stored_receipt.receipt
    payload = _receipt_payload(receipt)
    if command.early_end_accounting_reconciled:
        payload["early_end_accounting_reconciled"] = True
    if command.early_end_funding_review_ntd is not None:
        payload["early_end_funding_review_ntd"] = command.early_end_funding_review_ntd
    if command.early_end_split_basis is not None:
        self_pay, subsidy, gross, end, scheme_version = command.early_end_split_basis
        payload["early_end_split_basis"] = {
            "self_pay_ntd": self_pay, "subsidy_ntd": subsidy,
            "gross_ntd": gross, "formal_end_date": end.isoformat(), "scheme_version": scheme_version,
        }
    if getattr(command, "started_service_accounting_reconciled", False):
        payload["started_service_accounting_reconciled"] = True
        payload["started_service_refund_deferred"] = command.started_service_refund_deferred
        if command.started_service_funding_review_ntd is not None:
            payload["started_service_funding_review_ntd"] = command.started_service_funding_review_ntd
        if command.started_service_refund_basis is not None:
            payable, gross, subsidy, end, scheme, version, day_count = command.started_service_refund_basis
            payload["started_service_refund_basis"] = {
                "payable_ntd": payable, "gross_ntd": gross, "subsidy_ntd": subsidy,
                "formal_end_date": end.isoformat(), "scheme": scheme, "scheme_version": version,
                "official_service_day_count": day_count,
            }
    deferred_version = getattr(command, "unestablished_split_funding_deferred_version", None)
    if deferred_version is not None:
        payload["unestablished_split_funding_deferred"] = {"scheme_version": deferred_version}
    if command.split_shortening_coverage_target is not None:
        identity, amount, self_pay = command.split_shortening_coverage_target
        payload["split_shortening_coverage_target"] = {
            "obligation_identity": identity, "remaining_ntd": amount, "self_pay_ntd": self_pay,
        }
    return (
        command.key.value,
        stored_receipt.command_fingerprint.value,
        receipt.preview_fingerprint.value,
        receipt.case_no,
        command.terms_event_id,
        command.scheduling_receipt_id,
        command.lifecycle_event_id,
        receipt.order_version,
        receipt.scheduling_version,
        receipt.scheduling_generation,
        receipt.client_finance_version,
        receipt.payroll_version,
        receipt.lifecycle_status.value,
        int(receipt.service_data_lock_formed),
        command.correlation_id.value,
        _canonical_json(payload),
    )


def _stored_receipt(row: Mapping[str, Any]) -> StoredTermsReceipt:
    payload = _json_object(row["result_snapshot"])
    _require_exact_receipt_keys(payload)
    receipt = OrderTermsReceipt(
        case_no=_required_text(payload, "case_no"),
        order_version=_required_integer(payload, "order_version"),
        scheduling_version=_required_integer(payload, "scheduling_version"),
        scheduling_generation=_required_integer(
            payload,
            "scheduling_generation",
        ),
        client_finance_version=_optional_integer(
            payload,
            "client_finance_version",
        ),
        payroll_version=_optional_integer(payload, "payroll_version"),
        lifecycle_status=_lifecycle_status(payload),
        service_data_lock_formed=_required_boolean(
            payload,
            "service_data_lock_formed",
        ),
        cancelled_assignment_ids=_integer_tuple(
            payload,
            "cancelled_assignment_ids",
        ),
        created_assignment_keys=_text_tuple(
            payload,
            "created_assignment_keys",
        ),
        official_service_day_count=_required_integer(
            payload,
            "official_service_day_count",
        ),
        official_service_hours=_required_service_hours(payload),
        preview_fingerprint=PreviewFingerprint(
            _required_text(payload, "preview_fingerprint")
        ),
        accounting_freeze_reminder=_optional_text(
            payload, "accounting_freeze_reminder"
        ),
        matching_plan_sync=MatchingPlanSyncResult.from_snapshot(payload.get("matching_plan_sync")),
    )
    _validate_receipt_columns(row, receipt)
    return StoredTermsReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


def _receipt_payload(receipt: OrderTermsReceipt) -> dict[str, object]:
    payload: dict[str, object] = {
        "cancelled_assignment_ids": receipt.cancelled_assignment_ids,
        "case_no": receipt.case_no,
        "client_finance_version": receipt.client_finance_version,
        "created_assignment_keys": receipt.created_assignment_keys,
        "official_service_day_count": receipt.official_service_day_count,
        "official_service_hours": receipt.official_service_hours,
        "lifecycle_status": receipt.lifecycle_status.value,
        "order_version": receipt.order_version,
        "payroll_version": receipt.payroll_version,
        "preview_fingerprint": receipt.preview_fingerprint.value,
        "scheduling_generation": receipt.scheduling_generation,
        "scheduling_version": receipt.scheduling_version,
        "service_data_lock_formed": receipt.service_data_lock_formed,
    }
    if receipt.accounting_freeze_reminder is not None:
        payload["accounting_freeze_reminder"] = receipt.accounting_freeze_reminder
    if receipt.matching_plan_sync is not None:
        payload["matching_plan_sync"] = asdict(receipt.matching_plan_sync)
    return payload


def _validate_receipt_columns(row, receipt) -> None:
    expected = (
        receipt.case_no,
        receipt.order_version,
        receipt.scheduling_version,
        receipt.scheduling_generation,
        receipt.client_finance_version,
        receipt.payroll_version,
        receipt.lifecycle_status.value,
        int(receipt.service_data_lock_formed),
        receipt.preview_fingerprint.value,
    )
    actual = (
        str(row["case_no"]),
        int(row["order_version"]),
        int(row["scheduling_version"]),
        int(row["scheduling_generation"]),
        _optional_row_integer(row["client_finance_version"]),
        _optional_row_integer(row["payroll_version"]),
        str(row["lifecycle_status"]),
        int(row["service_data_lock_formed"]),
        str(row["preview_fingerprint"]),
    )
    if actual != expected:
        raise ValueError("order_terms_receipt_integrity_violation")


def _require_exact_receipt_keys(payload: Mapping[str, Any]) -> None:
    keys = set(payload)
    optional = {"matching_plan_sync", "accounting_freeze_reminder", "split_shortening_coverage_target",
                "early_end_accounting_reconciled", "early_end_split_basis", "early_end_funding_review_ntd",
                "started_service_accounting_reconciled", "started_service_refund_deferred",
                "started_service_refund_basis", "started_service_funding_review_ntd",
                "unestablished_split_funding_deferred"}
    if not _RECEIPT_PAYLOAD_KEYS <= keys <= (_RECEIPT_PAYLOAD_KEYS | optional):
        raise ValueError("order_terms_receipt_integrity_violation")
    if "early_end_accounting_reconciled" in keys and payload["early_end_accounting_reconciled"] is not True:
        raise ValueError("order_terms_receipt_integrity_violation")
    generic_keys = {"started_service_refund_deferred", "started_service_refund_basis", "started_service_funding_review_ntd"}
    if "started_service_accounting_reconciled" in keys:
        if (payload["started_service_accounting_reconciled"] is not True
                or "early_end_accounting_reconciled" in keys
                or type(payload.get("started_service_refund_deferred")) is not bool):
            raise ValueError("order_terms_receipt_integrity_violation")
    elif generic_keys & keys:
        raise ValueError("order_terms_receipt_integrity_violation")
    if "started_service_funding_review_ntd" in keys and (
        type(payload["started_service_funding_review_ntd"]) is not int
        or payload["started_service_funding_review_ntd"] == 0
    ):
        raise ValueError("order_terms_receipt_integrity_violation")
    if "started_service_refund_basis" in keys:
        b = payload["started_service_refund_basis"]
        if (not isinstance(b, Mapping)
                or set(b) != {"payable_ntd", "gross_ntd", "subsidy_ntd", "formal_end_date", "scheme",
                              "scheme_version", "official_service_day_count"}
                or any(_required_integer(b, key) < 0 for key in ("payable_ntd", "gross_ntd", "scheme_version"))
                or _required_integer(b, "official_service_day_count") <= 0
                or _required_integer(b, "payable_ntd") > _required_integer(b, "gross_ntd")
                or b["scheme"] not in (None, "split", "advance", "direct")
                or (b["scheme"] is None) != (_required_integer(b, "scheme_version") == 0)
                or (b["scheme"] == "split") != (type(b["subsidy_ntd"]) is int)
                or (type(b["subsidy_ntd"]) is int and b["subsidy_ntd"] < 0)
                or (b["scheme"] != "split" and b["subsidy_ntd"] is not None)
                or (b["scheme"] != "split" and b["payable_ntd"] != b["gross_ntd"])):
            raise ValueError("order_terms_receipt_integrity_violation")
        try:
            end = _required_text(b, "formal_end_date")
            if date.fromisoformat(end).isoformat() != end:
                raise ValueError("noncanonical date")
        except ValueError as exc:
            raise ValueError("order_terms_receipt_integrity_violation") from exc
    if "unestablished_split_funding_deferred" in keys:
        deferred = payload["unestablished_split_funding_deferred"]
        basis = payload.get("early_end_split_basis") or payload.get("started_service_refund_basis")
        if (not isinstance(deferred, Mapping) or set(deferred) != {"scheme_version"}
                or type(deferred["scheme_version"]) is not int or deferred["scheme_version"] <= 0
                or not isinstance(basis, Mapping)
                or basis.get("scheme_version") != deferred["scheme_version"]
                or ("started_service_refund_basis" in keys and basis.get("scheme") != "split")
                or not (payload.get("early_end_accounting_reconciled") is True
                        or payload.get("started_service_accounting_reconciled") is True)):
            raise ValueError("order_terms_receipt_integrity_violation")
    if "early_end_funding_review_ntd" in keys and (
        payload.get("early_end_accounting_reconciled") is not True
        or type(payload["early_end_funding_review_ntd"]) is not int
        or payload["early_end_funding_review_ntd"] == 0
    ):
        raise ValueError("order_terms_receipt_integrity_violation")
    if "early_end_split_basis" in keys:
        basis = payload["early_end_split_basis"]
        if (payload.get("early_end_accounting_reconciled") is not True
                or not isinstance(basis, Mapping)
                or set(basis) != {"self_pay_ntd", "subsidy_ntd", "gross_ntd", "formal_end_date", "scheme_version"}
                or any(_required_integer(basis, key) < 0 for key in ("self_pay_ntd", "subsidy_ntd", "gross_ntd"))
                or _required_integer(basis, "scheme_version") <= 0
                or _required_integer(basis, "self_pay_ntd") > _required_integer(basis, "gross_ntd")):
            raise ValueError("order_terms_receipt_integrity_violation")
        try:
            end = _required_text(basis, "formal_end_date")
            if date.fromisoformat(end).isoformat() != end:
                raise ValueError("noncanonical date")
        except ValueError as exc:
            raise ValueError("order_terms_receipt_integrity_violation") from exc
    if "split_shortening_coverage_target" in keys:
        target = payload["split_shortening_coverage_target"]
        if (not isinstance(target, Mapping) or set(target) != {"obligation_identity", "remaining_ntd", "self_pay_ntd"}
                or not _required_text(target, "obligation_identity") or _required_integer(target, "remaining_ntd") <= 0
                or _required_integer(target, "self_pay_ntd") <= 0):
            raise ValueError("order_terms_receipt_integrity_violation")


def _required_text(payload, key) -> str:
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("order_terms_receipt_integrity_violation")
    return value


def _optional_text(payload: Mapping[str, Any], key: str) -> str | None:
    if key not in payload:
        return None
    value = payload[key]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("order_terms_receipt_integrity_violation")
    return value


def _optional_integer(payload, key) -> int | None:
    value = payload[key]
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("order_terms_receipt_integrity_violation")
    return value


def _optional_row_integer(value) -> int | None:
    return None if value is None else int(value)


def _required_integer(payload, key) -> int:
    value = payload[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("order_terms_receipt_integrity_violation")
    return value


def _required_boolean(payload, key) -> bool:
    value = payload[key]
    if not isinstance(value, bool):
        raise ValueError("order_terms_receipt_integrity_violation")
    return value


def _lifecycle_status(payload):
    from domains.orders.lifecycle import OrderLifecycleStatus

    try:
        return OrderLifecycleStatus(_required_text(payload, "lifecycle_status"))
    except ValueError as error:
        raise ValueError("order_terms_receipt_integrity_violation") from error


def _integer_tuple(payload, key) -> tuple[int, ...]:
    values = payload[key]
    if not isinstance(values, list):
        raise ValueError("order_terms_receipt_integrity_violation")
    result = tuple(values)
    if any(not isinstance(value, int) or value <= 0 for value in result):
        raise ValueError("order_terms_receipt_integrity_violation")
    return result


def _text_tuple(payload, key) -> tuple[str, ...]:
    values = payload[key]
    if not isinstance(values, list):
        raise ValueError("order_terms_receipt_integrity_violation")
    result = tuple(values)
    if any(not isinstance(value, str) or not value.strip() for value in result):
        raise ValueError("order_terms_receipt_integrity_violation")
    return result


def _json_object(value: Any) -> Mapping[str, Any]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, Mapping):
        raise ValueError("receipt snapshot must be an object")
    return parsed


def _canonical_json(payload: Mapping[str, object]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _mysql_error_code(error: IntegrityError) -> int | None:
    return error.args[0] if error.args and isinstance(error.args[0], int) else None


_ORDER_UPDATE_SQL = (
    "UPDATE orders SET start_date=%s,end_date=%s,service_days=%s,"
    "service_hours_per_day=%s,requires_cooking=%s,floor_fee=%s,service_start_time=%s,"
    "service_end_time=%s,service_end_day_offset=%s,actual_end_date=%s,"
    "actual_start_date=COALESCE(%s,actual_start_date),"
    "status=%s,lifecycle_version=%s "
    "WHERE case_no=%s AND lifecycle_version=%s"
)

_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,preview_fingerprint,case_no,order_version,"
    "scheduling_version,scheduling_generation,client_finance_version,"
    "payroll_version,lifecycle_status,service_data_lock_formed,"
    "result_snapshot "
    "FROM order_terms_apply_receipts WHERE idempotency_key=%s"
)

_RECEIPT_INSERT_SQL = (
    "INSERT INTO order_terms_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,"
    "order_terms_event_id,scheduling_command_receipt_id,lifecycle_event_id,"
    "order_version,"
    "scheduling_version,scheduling_generation,client_finance_version,"
    "payroll_version,lifecycle_status,service_data_lock_formed,"
    "correlation_id,result_snapshot) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)

_RECEIPT_PAYLOAD_KEYS = {
    "cancelled_assignment_ids",
    "case_no",
    "client_finance_version",
    "created_assignment_keys",
    "lifecycle_status",
    "official_service_day_count",
    "official_service_hours",
    "order_version",
    "payroll_version",
    "preview_fingerprint",
    "scheduling_generation",
    "scheduling_version",
    "service_data_lock_formed",
}


def _required_service_hours(payload: Mapping[str, object]) -> int | float:
    value = payload.get("official_service_hours")
    if type(value) is not int and type(value) is not float:
        raise ValueError("order_terms_receipt_integrity_violation")
    if value < 0 or (isinstance(value, float) and not (value * 2).is_integer()):
        raise ValueError("order_terms_receipt_integrity_violation")
    return value
