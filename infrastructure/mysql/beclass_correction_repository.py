"""MySQL persistence for effective Client BeClass corrections."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from domains.case_import.order_information import project_order_information
from domains.case_import.order_information import ORDER_INFORMATION_KEYS
from domains.case_import.registration_details import REGISTRATION_DETAIL_FIELDS, project_registration_details, project_birth_order, mask_beclass_values
from domains.case_import.refund_account import refund_fields_from_survey, effective_refund_account
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.case_import.beclass_correction_workflow import (
    BeClassCorrectionSnapshot,
    allows_manual_beclass_source,
    beclass_birth_count_correction_mode,
)


_SOURCE_FIELDS = (
    "name", "birth_date", "email", "phone", "tel", "ext", "city", "zip_code", "address", "admin_notes", "refund_bank_code", "refund_account_no",
)
_FAMILY = "client_beclass_correction/v1"


class MySqlBeClassCorrectionRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def original_refund_account(self, case_no: str):
        """Bounded repair source only. Never guess a binding or expose the raw survey."""
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT survey_details FROM beclass_records WHERE bound_case_no=%s ORDER BY id LIMIT 2", (case_no,))
            rows = tuple(cursor.fetchall() or ())
        if len(rows) != 1:
            raise ValueError("beclass_refund_source_not_unique")
        survey = _decode_json(rows[0].get("survey_details"), {})
        return effective_refund_account(refund_fields_from_survey(survey), {})

    def load(self, case_no: str, *, for_update: bool) -> Mapping[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no,status,requires_cooking,"
                "EXISTS(SELECT 1 FROM order_service_data_locks l WHERE l.case_no=orders.case_no) "
                "AS service_data_locked FROM orders WHERE case_no=%s" + suffix,
                (case_no,),
            )
            order = cursor.fetchone()
            if order is None:
                return None
            birth_count_correction_mode = beclass_birth_count_correction_mode(
                str(order.get("status") or ""),
                service_data_locked=bool(order.get("service_data_locked")),
            )
            cursor.execute(
                "SELECT id AS beclass_record_id,bound_case_no AS case_no,record_origin,survey_details," + ",".join(_SOURCE_FIELDS)
                + " FROM beclass_records WHERE bound_case_no=%s ORDER BY id LIMIT 2" + suffix,
                (case_no,),
            )
            sources = tuple(cursor.fetchall() or ())
            if not sources:
                if not allows_manual_beclass_source(order.get("status")):
                    return None
                return {
                    "beclass_record_id": None,
                    "case_no": str(order["case_no"]),
                    "aggregate_version": 0,
                    "original": {**{field: None for field in (*_SOURCE_FIELDS, *ORDER_INFORMATION_KEYS, *REGISTRATION_DETAIL_FIELDS)}, "requires_cooking": _cooking_requirement(order), "birth_order": None},
                    "corrections": {},
                    "source_kind": "admin_manual",
                    "birth_count_correction_mode": birth_count_correction_mode,
                }
            if len(sources) != 1:
                raise ValueError("beclass_binding_ambiguous")
            source = sources[0]
            cursor.execute(
                "SELECT aggregate_version,effective_values_json FROM beclass_record_correction_states "
                "WHERE beclass_record_id=%s" + suffix,
                (int(source["beclass_record_id"]),),
            )
            state = cursor.fetchone()
        order_information = project_order_information(source.get("survey_details"))
        original = {field: (str(source.get(field)) if field == "birth_date" and source.get(field) is not None else source.get(field)) for field in _SOURCE_FIELDS}
        original.update(project_registration_details(source.get("survey_details")))
        birth_order = project_birth_order(source.get("survey_details"))
        original["birth_order"] = str(birth_order) if birth_order is not None else None
        original.update({
            field: value if field not in order_information.issues else None
            for field, value in order_information.values.items()
        })
        original["requires_cooking"] = _cooking_requirement(order)
        corrections = _decode_json((state or {}).get("effective_values_json"), {})
        corrections.pop("requires_cooking", None)
        return {
            "beclass_record_id": int(source["beclass_record_id"]),
            "case_no": str(source["case_no"]),
            "aggregate_version": int((state or {}).get("aggregate_version") or 0),
            "original": original,
            "corrections": corrections,
            "source_kind": str(source.get("record_origin") or "imported"),
            "birth_count_correction_mode": birth_count_correction_mode,
        }

    def claim(self, *, case_no: str, key: IdempotencyKey, command_fingerprint: PreviewFingerprint, correlation_id: CorrelationId) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO application_command_claims "
                "(idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) "
                "VALUES (%s,%s,%s,%s,%s)",
                (key.value, _FAMILY, case_no, command_fingerprint.value, correlation_id.value),
            )
            if cursor.rowcount == 1:
                return
            cursor.execute(
                "SELECT command_family,aggregate_identity,command_fingerprint "
                "FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE",
                (key.value,),
            )
            claim = cursor.fetchone()
        if (
            claim is None
            or claim["command_family"] != _FAMILY
            or claim["aggregate_identity"] != case_no
            or claim["command_fingerprint"] != command_fingerprint.value
        ):
            raise ValueError("idempotency_mismatch")

    def load_receipt(self, key: IdempotencyKey, *, for_update: bool) -> Mapping[str, Any] | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_fingerprint,result_snapshot FROM admin_command_receipts "
                "WHERE command_family=%s AND idempotency_key=%s" + suffix,
                (_FAMILY, key.value),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return {
            "request_fingerprint": str(row["request_fingerprint"]),
            "result": _decode_json(row["result_snapshot"], {}),
        }

    def refresh_first_workbook_answers(
        self, record_id: int, before: Mapping[str, object], after: Mapping[str, object],
    ) -> None:
        """Refresh inherited answers in the saved effective snapshot under the source row lock."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT effective_values_json FROM beclass_record_correction_states "
                "WHERE beclass_record_id=%s FOR UPDATE",
                (record_id,),
            )
            state = cursor.fetchone()
            if state is None:
                return
            cursor.execute(
                "SELECT r.result_snapshot FROM beclass_record_correction_events e "
                "LEFT JOIN admin_command_receipts r ON r.command_family=%s "
                "AND r.idempotency_key=e.idempotency_key "
                "WHERE e.beclass_record_id=%s ORDER BY e.resulting_version FOR SHARE",
                (_FAMILY, record_id),
            )
            edited = set()
            events = cursor.fetchall()
            if not events:
                return
            for event in events:
                fields = _decode_json(event["result_snapshot"], {}).get("changed_fields")
                if not isinstance(fields, list):
                    return
                edited.update(fields)
            effective = _decode_json(state["effective_values_json"], {})
            refresh = {
                field: after[field] for field in after
                if field not in edited and before.get(field) != after[field]
            }
            if refresh:
                cursor.execute(
                    "UPDATE beclass_record_correction_states SET effective_values_json=%s "
                    "WHERE beclass_record_id=%s",
                    (_json({**effective, **refresh}), record_id),
                )

    def persist(self, *, snapshot: BeClassCorrectionSnapshot, after: Mapping[str, str | bool | int | float | None], actor: ActorContext, reason: str, key: IdempotencyKey, correlation_id: CorrelationId) -> tuple[int, int, int]:
        resulting_version = snapshot.version + 1
        if after.get("requires_cooking") is not snapshot.effective.get("requires_cooking"):
            from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
            from subsystems.case_import.beclass_correction_workflow import BeClassCorrectionConflict

            owner = MySqlOrderTermsRepository(self._connection)
            facts = owner.load_cooking_requirement(snapshot.case_no, for_update=True)
            if facts.requires_cooking is not snapshot.effective.get("requires_cooking") or not owner.edit_cooking_requirement(
                snapshot.case_no, after.get("requires_cooking"), facts.version,
            ):
                raise BeClassCorrectionConflict("beclass_cooking_requirement_stale")
        with self._connection.cursor() as cursor:
            beclass_record_id = snapshot.beclass_record_id
            if beclass_record_id is None:
                if snapshot.source_kind != "admin_manual":
                    raise ValueError("beclass_manual_source_invalid")
                cursor.execute(
                    "INSERT INTO beclass_records (bound_case_no,record_origin) VALUES (%s,'admin_manual')",
                    (snapshot.case_no,),
                )
                beclass_record_id = int(cursor.lastrowid)
            if "birth_date" in after and after.get("birth_date") != snapshot.effective.get("birth_date"):
                cursor.execute(
                    "UPDATE beclass_records SET birth_date=%s WHERE id=%s",
                    (after.get("birth_date"), beclass_record_id),
                )
            cursor.execute(
                "INSERT INTO beclass_record_correction_states "
                "(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                "VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                "aggregate_version=VALUES(aggregate_version),effective_values_json=VALUES(effective_values_json),"
                "updated_by=VALUES(updated_by)",
                (
                    beclass_record_id,
                    resulting_version,
                    _json({field: value for field, value in after.items() if field != "requires_cooking"}),
                    actor.actor_id,
                ),
            )
            cursor.execute(
                "INSERT INTO beclass_record_correction_events "
                "(beclass_record_id,expected_version,resulting_version,actor_id,reason,idempotency_key,"
                "correlation_id,before_values_json,after_values_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    beclass_record_id,
                    snapshot.version,
                    resulting_version,
                    actor.actor_id,
                    reason,
                    key.value,
                    correlation_id.value,
                    _json(mask_beclass_values(snapshot.effective)),
                    _json(mask_beclass_values(after)),
                ),
            )
            correction_event_id = int(cursor.lastrowid)
        return beclass_record_id, resulting_version, correction_event_id

    def save_receipt(self, *, key: IdempotencyKey, command_fingerprint: PreviewFingerprint, preview_fingerprint: PreviewFingerprint, actor: ActorContext, reason: str, result: Mapping[str, Any]) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO admin_command_receipts "
                "(command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    _FAMILY,
                    key.value,
                    command_fingerprint.value,
                    preview_fingerprint.value,
                    actor.actor_id,
                    reason,
                    _json(result),
                ),
            )


def _cooking_requirement(order: Mapping[str, Any]) -> bool | None:
    value = order.get("requires_cooking")
    return None if value is None else bool(value)


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _decode_json(value: Any, default: Any) -> Any:
    if isinstance(value, dict):
        return value
    if value is None:
        return default
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return default
    return decoded if isinstance(decoded, dict) else default


__all__ = ["MySqlBeClassCorrectionRepository"]
