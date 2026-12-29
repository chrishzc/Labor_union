"""MySQL adapter for the Client-owned profile change workflow."""

from __future__ import annotations

import json
from typing import Any, Mapping


class MySqlClientProfileRepository:
    """Keep Client root writes behind one typed repository boundary."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._prelocked_matching_staff = ()

    def load_email_fill_target(self, case_no: str, *, for_update: bool = False) -> dict[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT c.id AS client_id,c.client_profile_version,c.email FROM orders o "
                           "JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s" + suffix, (case_no,))
            return cursor.fetchone()

    def load_profile(self, client_id: int, *, for_update: bool = False) -> dict[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id AS client_id,client_profile_version,name,gender,phone,email,city,district,address,"
                "residence_type,delivery_type,baby_info,notes,due_month,reject_reason,service_type,admin_notes,identity_status FROM clients WHERE id=%s" + suffix,
                (client_id,),
            )
            return cursor.fetchone()

    def load_profile_by_case_no(self, case_no: str, *, for_update: bool = False) -> dict[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.id AS client_id,o.case_no,c.client_profile_version,c.name,c.gender,c.phone,c.email,c.city,c.district,c.address,"
                "c.residence_type,c.delivery_type,c.baby_info,c.notes,c.due_month,c.reject_reason,c.service_type,c.admin_notes,"
                "c.identity_status,o.status AS order_status,o.actual_start_date,o.actual_end_date FROM orders o "
                "JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s" + suffix,
                (case_no,),
            )
            return cursor.fetchone()

    def prepare_identity_change(self, case_no: str, client_id: int, *, target: str, lock: bool):
        from infrastructure.mysql.order_terms_read_model import select_order, load_calculable_client_finance_facts
        from infrastructure.mysql.pricing_configuration_repository import (
            MySqlPricingConfigurationRepository, identity_reclassification_terms, require_unsettled_case_subsidy,
        )

        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no FROM orders WHERE client_id=%s ORDER BY case_no LIMIT 2"
                + (" FOR UPDATE" if lock else ""), (client_id,),
            )
            if len(cursor.fetchall()) != 1:
                raise ValueError("profile_identity_shared_client_conflict")
            order = select_order(cursor, case_no, lock=lock)
            if order.get("ordered_service_plans"):
                # The scalar identity pricing writer cannot preserve an explicitly
                # selected plan snapshot (even when it contains only one segment).
                from subsystems.client_profile.contracts import ClientProfileRequestConflictError
                raise ClientProfileRequestConflictError("profile_identity_segmented_plans_require_update")
            if target == "補助市民":
                from infrastructure.mysql.payroll_rebuild_repository import _load_obligations
                require_unsettled_case_subsidy(cursor, case_no, lock=lock)
                staff_obligations = _load_obligations(cursor, case_no, lock)
                if any(row["payout_history_exists"] for row in staff_obligations):
                    raise ValueError("profile_identity_settled_financial_history")
                terms = identity_reclassification_terms(cursor, order, target, lock=lock)
            cursor.execute(
                "SELECT case_no FROM client_payment_terms WHERE case_no=%s"
                + (" FOR UPDATE" if lock else ""), (case_no,),
            )
            if cursor.fetchone() is None and order["pricing_override_event_id"] is None:
                if target == "補助市民":
                    # An uninitialized case may adopt its bound policy; orphaned financial
                    # facts must not be silently left with the old identity.
                    cursor.execute("SELECT obligation_identity FROM client_obligations WHERE case_no=%s LIMIT 1"
                                   + (" FOR UPDATE" if lock else ""), (case_no,))
                    if cursor.fetchone() is not None or staff_obligations:
                        raise ValueError("case_pricing_service_facts_required")
                    return None, terms
                return None
            if target == "補助市民":
                finance, _ = load_calculable_client_finance_facts(cursor, order, lock=lock)
                if finance is None:
                    raise ValueError("case_pricing_service_facts_required")
                if finance.existing_subsidy_return_count or any(
                    item.net_settled_amount.amount > 0 or item.formal_history_exists
                    for item in finance.existing_obligations
                ):
                    raise ValueError("profile_identity_settled_financial_history")
            else:
                terms = identity_reclassification_terms(cursor, order, target, lock=lock)
        pricing = MySqlPricingConfigurationRepository(self._connection)
        return pricing.case(case_no, lock=lock), terms

    def has_active_candidate_contacts(self, case_no: str) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT e.id FROM caregiver_candidate_contact_pools p "
                "JOIN caregiver_candidate_contact_entries e ON e.pool_id=p.id "
                "WHERE p.case_no=%s AND e.active_marker=1 AND e.status IN ('active','selected') LIMIT 1",
                (case_no,),
            )
            return cursor.fetchone() is not None

    def apply_identity_pricing(self, prepared, *, actor_id: str, reason: str, key: str):
        from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository

        if prepared is not None:
            facts, terms = prepared
            if facts is None:
                return
            MySqlPricingConfigurationRepository(self._connection).save_case(
                facts, terms, actor_id, reason, key, identity_reclassification=True,
            )

    def claim_admin_command(self, *, case_no: str, idempotency_key: str, command_fingerprint: str, correlation_id: str) -> None:
        family = "client_profile_admin_change/v1"
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO application_command_claims "
                "(idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) "
                "VALUES (%s,%s,%s,%s,%s)",
                (idempotency_key, family, case_no, command_fingerprint, correlation_id),
            )
            if cursor.rowcount == 1:
                return
            cursor.execute(
                "SELECT command_family,aggregate_identity,command_fingerprint "
                "FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE",
                (idempotency_key,),
            )
            claim = cursor.fetchone()
        if (
            claim is None
            or claim["command_family"] != family
            or claim["aggregate_identity"] != case_no
            or claim["command_fingerprint"] != command_fingerprint
        ):
            raise RuntimeError("idempotency_mismatch")

    def find_admin_receipt(self, key: str, *, for_update: bool = False) -> dict[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_fingerprint AS command_fingerprint,preview_fingerprint,result_snapshot "
                "FROM admin_command_receipts WHERE command_family=%s AND idempotency_key=%s" + suffix,
                ("client_profile_admin_change/v1", key),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return {**row, "result": _decode_json(row.get("result_snapshot"), {})}

    def apply_admin_change(self, *, client_id: int, expected_version: int, before: Mapping[str, str], requested: Mapping[str, str], actor_id: str, reason: str, idempotency_key: str, correlation_id: str) -> int:
        fields = tuple(sorted(requested))
        assignments = ",".join(f"{field}=%s" for field in fields)
        resulting_version = expected_version + 1
        values = tuple(
            (requested[field] or None) if field == "district" else requested[field]
            for field in fields
        )
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE clients SET " + assignments + ",client_profile_version=%s "
                "WHERE id=%s AND client_profile_version=%s",
                values
                + (resulting_version, client_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("client_profile_version_stale")
            cursor.execute(
                "INSERT INTO client_profile_admin_change_events "
                "(client_id,expected_version,resulting_version,actor_id,reason,idempotency_key,"
                "correlation_id,before_values_json,after_values_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    client_id, expected_version, resulting_version, actor_id, reason,
                    idempotency_key, correlation_id, _json(before), _json(requested),
                ),
            )
        return resulting_version

    def prelock_matching_plans(self, case_no):
        from infrastructure.mysql.precontract_matching_plan_sync import prelock_matching_staff
        self._prelocked_matching_staff = prelock_matching_staff(self._connection, case_no, all_client_cases=True)

    def sync_matching_plans(self, client_id, *, actor):
        from dataclasses import asdict
        from infrastructure.mysql.precontract_matching_plan_sync import sync_precontract_matching_plan_on_order_dates_change
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE client_id=%s AND status='洽談中' ORDER BY case_no", (client_id,))
            cases = tuple(row["case_no"] for row in cursor.fetchall())
        results = []
        for case_no in cases:
            result = sync_precontract_matching_plan_on_order_dates_change(
                self._connection, case_no, actor=actor,
                prelocked_staff_ids=self._prelocked_matching_staff,
                prefer_confirmed_dates=False,
            )
            if result is not None:
                results.append({"case_no":case_no, **asdict(result)})
        return results

    def save_admin_receipt(self, *, idempotency_key: str, command_fingerprint: str, preview_fingerprint: str, actor_id: str, reason: str, result: Mapping[str, Any]) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO admin_command_receipts "
                "(command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    "client_profile_admin_change/v1", idempotency_key,
                    command_fingerprint, preview_fingerprint, actor_id, reason, _json(result),
                ),
            )


def _decode_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return default
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return default
    return decoded


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
