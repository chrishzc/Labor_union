"""
File: client_beclass_workbook_import_repository.py
Description: 保存 Client BeClass workbook claim、receipt 與受鎖定的來源根事實寫入。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from hashlib import sha256

from domains.case_import.client_beclass_binding import (
    ClientBeClassCaseUnavailableReason,
    classify_client_case_binding,
)
from domains.case_import.order_information import order_information_survey, project_order_information
from domains.case_import.registration_details import INGREDIENT_PURCHASE_SURVEY_FIELD
from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.case_import.client_beclass_workbook_import import (
    ClientBeClassCaseAvailability,
    ClientBeClassCaseCandidate,
    mask_client_beclass_phone,
)

_MANUAL_CASE_RECEIPT = (
    "EXISTS (SELECT 1 FROM case_import_receipts receipt "
    "WHERE receipt.idempotency_key=CONCAT('manual-non-citizen:',beclass_records.bound_case_no) "
    "AND receipt.case_no=beclass_records.bound_case_no AND receipt.client_id=beclass_records.client_id "
    "AND receipt.provisional_registration_id IS NULL) AS manual_creation_receipt"
)


class ClientBeClassWorkbookImportRepository:
    _WORKBOOK_FAMILY = "client_beclass_workbook_ingest"
    _ROW_FAMILY = "client_beclass_row_intake"
    _SOURCE_COLUMNS = (
        "query_no", "created_at", "name", "email", "phone", "tel", "ext",
        "city", "zip_code", "address", "refund_bank_code",
        "refund_account_no", "admin_notes", "birth_date", "survey_details",
    )

    def __init__(self, connection) -> None:
        self.connection = connection

    def acquire_lock(self, key: str) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s,30) AS acquired", (self._lock_name(key),))
            row = cursor.fetchone()
        return bool(row and row["acquired"] == 1)

    def release_lock(self, key: str) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT RELEASE_LOCK(%s)", (self._lock_name(key),))

    def load_workbook_receipt(self, key: str):
        return self._load_receipt(self._WORKBOOK_FAMILY, key)

    def load_workbook_claim(self, key: str) -> str | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT command_fingerprint FROM application_command_claims "
                "WHERE idempotency_key=%s AND command_family=%s FOR UPDATE",
                (key, self._WORKBOOK_FAMILY),
            )
            row = cursor.fetchone()
        return None if row is None else str(row["command_fingerprint"])

    def load_row_receipt(self, key: str):
        return self._load_receipt(self._ROW_FAMILY, key)

    def source_state(self, payload: dict[str, object]) -> str:
        query_no = payload.get("query_no")
        if not query_no:
            return "absent"
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)},bound_case_no,client_id,{_MANUAL_CASE_RECEIPT} "
                "FROM beclass_records WHERE query_no=%s ORDER BY id LIMIT 2",
                (query_no,),
            )
            stored = next((row for row in cursor.fetchall() if not _is_manual_non_citizen_placeholder(row)), None)
        if stored is None:
            return "absent"
        return "exact" if _same_source(stored, payload) else "conflict"

    def bound_sources_for_query(self, query_no: str):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id,bound_case_no FROM beclass_records "
                "WHERE query_no=%s ORDER BY id FOR UPDATE",
                (query_no,),
            )
            return tuple(
                {"root_id": int(row["id"]), "case_no": str(row["bound_case_no"])}
                for row in cursor.fetchall()
                if row["bound_case_no"] is not None
            )

    def bound_case_no_for_root(self, root_id: int | None) -> str | None:
        if root_id is None:
            return None
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT bound_case_no FROM beclass_records WHERE id=%s FOR UPDATE",
                (root_id,),
            )
            row = cursor.fetchone()
        return None if row is None or row["bound_case_no"] is None else str(row["bound_case_no"])

    def bound_case_nos_for_workbook(self, digest: str) -> tuple[str, ...]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT result_snapshot FROM admin_command_receipts "
                "WHERE command_family=%s AND idempotency_key LIKE %s",
                (self._ROW_FAMILY, f"client-beclass-workbook:{digest}:row:%"),
            )
            root_ids = tuple(
                sorted(
                    {
                        int(root_id)
                        for row in cursor.fetchall()
                        if (root_id := json.loads(row["result_snapshot"]).get("root_id"))
                        is not None
                    }
                )
            )
            if not root_ids:
                return ()
            placeholders = ",".join(["%s"] * len(root_ids))
            cursor.execute(
                "SELECT bound_case_no FROM beclass_records "
                f"WHERE id IN ({placeholders}) AND bound_case_no IS NOT NULL "
                "ORDER BY bound_case_no FOR UPDATE",
                root_ids,
            )
            return tuple(
                sorted({str(row["bound_case_no"]) for row in cursor.fetchall()})
            )

    def claim_workbook(self, key: str, fingerprint: str, correlation_id: str) -> str:
        return self._claim(key, self._WORKBOOK_FAMILY, fingerprint, correlation_id)

    def claim_row(self, key: str, fingerprint: str, correlation_id: str) -> str:
        outcome = self._claim(key, self._ROW_FAMILY, fingerprint, correlation_id)
        if outcome == "conflict":
            raise RuntimeError("client_beclass_row_claim_conflict")
        return outcome

    def resolve_unique_client_case(self, name: str | None, phone: str | None):
        resolution = self.resolve_client_case_binding(name, phone)
        return resolution.bound_root() if resolution.issue_code is None else None

    def resolve_client_case_binding(
        self, name: str | None, phone: str | None, *, for_update: bool = True
    ):
        if not name or not phone:
            return classify_client_case_binding((), ())
        lock_clause = " FOR UPDATE" if for_update else ""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT client.id FROM clients client "
                "WHERE client.name=%s AND client.phone=%s "
                f"ORDER BY client.id{lock_clause}",
                (name, phone),
            )
            client_ids = tuple(int(row["id"]) for row in cursor.fetchall())
            if len(client_ids) != 1:
                return classify_client_case_binding(client_ids, ())
            cursor.execute(
                "SELECT case_no FROM orders WHERE client_id=%s "
                f"ORDER BY case_no{lock_clause}",
                (client_ids[0],),
            )
            case_nos = tuple(str(row["case_no"]) for row in cursor.fetchall())
        return classify_client_case_binding(client_ids, case_nos)

    def create_bound_source_if_absent(
        self, payload: dict[str, object], client_case, *, allow_additional_case: bool = False,
    ) -> int | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT bound_case_no,client_id,{','.join(self._SOURCE_COLUMNS)},{_MANUAL_CASE_RECEIPT} "
                "FROM beclass_records WHERE query_no=%s ORDER BY id FOR UPDATE",
                (payload["query_no"],),
            )
            client_id = int(client_case["id"])
            case_no = str(client_case["case_no"])
            if any(
                not allow_additional_case or row["bound_case_no"] is None
                or row["bound_case_no"].casefold() == case_no.casefold()
                or not _same_source(row, payload)
                for row in cursor.fetchall()
                if not _is_manual_non_citizen_placeholder(row)
            ):
                return None
            if case_no.startswith("A"):
                cursor.execute(
                    f"SELECT id,query_no,bound_case_no,client_id,survey_details,{_MANUAL_CASE_RECEIPT} "
                    "FROM beclass_records WHERE bound_case_no=%s ORDER BY id LIMIT 2 FOR UPDATE",
                    (case_no,),
                )
                existing = cursor.fetchall()
                if existing:
                    if len(existing) != 1 or not _is_manual_non_citizen_placeholder(existing[0], client_id=client_id):
                        return None
                    root = existing[0]
                    survey = _first_workbook_survey(root["survey_details"], payload)
                    cursor.execute(
                        "UPDATE beclass_records SET query_no=%s,survey_details=%s WHERE id=%s",
                        (payload["query_no"], _survey_json(survey), root["id"]),
                    )
                    if cursor.rowcount != 1:
                        raise RuntimeError("client_beclass_root_update_failed")
                    record_id = int(root["id"])
                    MySqlBeClassCorrectionRepository(self.connection).refresh_first_workbook_answers(
                        record_id,
                        project_order_information(root["survey_details"]).values,
                        project_order_information(survey).values,
                    )
                    return record_id
            bound_payload = {**payload, "client_id": client_id, "bound_case_no": case_no}
            columns = tuple(sorted(bound_payload))
            cursor.execute(f"INSERT INTO beclass_records ({','.join(f'`{column}`' for column in columns)}) VALUES ({','.join(['%s'] * len(columns))})", tuple(bound_payload[column] for column in columns))
            if cursor.rowcount != 1:
                raise RuntimeError("client_beclass_root_insert_failed")
            return int(cursor.lastrowid)

    def case_availability(
        self, name: str, phone: str, *, for_update: bool, case_no: str | None = None,
        allow_partial_match: bool = False,
    ) -> ClientBeClassCaseAvailability:
        if not name or not phone:
            return ClientBeClassCaseAvailability((), {})
        case_clause = " AND o.case_no=%s" if case_no is not None else ""
        params = (name, phone) if case_no is None else (name, phone, case_no)
        lock = " FOR UPDATE" if for_update else ""
        identity_clause = "(c.name=%s OR c.phone=%s)" if allow_partial_match else "(c.name=%s AND c.phone=%s)"
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no, c.id AS client_id, c.name, c.phone, c.city, "
                "hcm.id AS hcm_client_id, hcm.created_at, o.start_date "
                "FROM clients c STRAIGHT_JOIN orders o ON o.client_id=c.id "
                "LEFT JOIN clients hcm ON hcm.case_no=o.case_no "
                f"WHERE {identity_clause}{case_clause} ORDER BY o.case_no{lock}",
                params,
            )
            rows = tuple(
                row for row in cursor.fetchall()
                if ((row["name"] == name and row["phone"] == phone)
                    or (allow_partial_match and (row["name"] == name or row["phone"] == phone)))
                and (case_no is None or row["case_no"] == case_no)
            )
            if not rows:
                return ClientBeClassCaseAvailability((), {})
            # Read binding occupancy after locking the candidate order, using
            # a current read even if an earlier source read opened a snapshot.
            placeholders = ",".join(["%s"] * len(rows))
            cursor.execute(
                f"SELECT bound_case_no, record_origin,query_no,client_id,survey_details,{_MANUAL_CASE_RECEIPT} "
                "FROM beclass_records "
                f"WHERE bound_case_no IN ({placeholders}){lock}",
                tuple(row["case_no"] for row in rows),
            )
            bound_sources = {}
            for source in cursor.fetchall():
                bound_sources.setdefault(source["bound_case_no"].casefold(), []).append(source)
        candidates = []
        unavailable = {}
        for row in rows:
            number = row["case_no"]
            existing = bound_sources.get(number.casefold(), [])
            manual_case = len(existing) == 1 and _is_manual_non_citizen_placeholder(existing[0], client_id=row["client_id"])
            if existing and not manual_case:
                unavailable[number] = (
                    ClientBeClassCaseUnavailableReason.MANUALLY_REGISTERED
                    if existing[0]["record_origin"] == "admin_manual"
                    else ClientBeClassCaseUnavailableReason.ALREADY_BOUND
                )
            elif row["hcm_client_id"] is None and not manual_case:
                unavailable[number] = ClientBeClassCaseUnavailableReason.HCM_CASE_MISSING
            else:
                candidates.append(ClientBeClassCaseCandidate(
                    number, row["client_id"], row["name"] or "",
                    mask_client_beclass_phone(row["phone"] or ""), row["city"],
                    None if row["created_at"] is None else str(row["created_at"]),
                    None if row["start_date"] is None else str(row["start_date"]),
                    full_identity_match=row["name"] == name and row["phone"] == phone,
                    manual_non_citizen_first_workbook=manual_case,
                ))
        return ClientBeClassCaseAvailability(tuple(candidates), unavailable)

    def require_matching_client_root(self, receipt) -> None:
        root_id = receipt.get("root_id")
        if root_id is None:
            return
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT id FROM beclass_records WHERE id=%s FOR UPDATE", (root_id,))
            if cursor.fetchone() is None:
                raise RuntimeError("client_beclass_replay_root_drift")

    def save_workbook_receipt(
        self,
        key: str,
        fingerprint: str,
        preview: str,
        actor: str,
        result: dict[str, object],
    ) -> None:
        self._save_receipt(
            self._WORKBOOK_FAMILY,
            key,
            fingerprint,
            preview,
            actor,
            result,
            None,
        )

    def save_row_receipt(self, key: str, fingerprint: str, root_id: int | None, outcome: str, review_identity: str | None, actor: str) -> str:
        return self._save_receipt(self._ROW_FAMILY, key, fingerprint, fingerprint, actor, {"outcome": outcome, "root_id": root_id, "review_identity": review_identity}, root_id)

    def _load_receipt(self, family: str, key: str):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT id,request_fingerprint,result_snapshot FROM admin_command_receipts WHERE command_family=%s AND idempotency_key=%s FOR UPDATE", (family, key))
            row = cursor.fetchone()
        if row is not None:
            result = json.loads(row["result_snapshot"])
            row["root_id"] = result.get("root_id")
        return row

    def _claim(self, key: str, family: str, fingerprint: str, correlation_id: str) -> str:
        with self.connection.cursor() as cursor:
            cursor.execute("INSERT IGNORE INTO application_command_claims (idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) VALUES (%s,%s,%s,%s,%s)", (key, family, fingerprint, fingerprint, correlation_id))
            if cursor.rowcount == 1:
                return "created"
            cursor.execute("SELECT command_family,command_fingerprint FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE", (key,))
            row = cursor.fetchone()
        return "resume" if row and row["command_family"] == family and row["command_fingerprint"] == fingerprint else "conflict"

    def _save_receipt(
        self,
        family: str,
        key: str,
        fingerprint: str,
        preview: str,
        actor: str,
        result: dict[str, object],
        root_id: int | None,
    ) -> str:
        del root_id
        persisted_result = dict(result)
        with self.connection.cursor() as cursor:
            cursor.execute("INSERT INTO admin_command_receipts (command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s)", (family, key, fingerprint, preview, actor, "Client BeClass workbook intake", json.dumps(persisted_result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))))
            receipt_id = int(cursor.lastrowid or 0)
        if receipt_id <= 0:
            raise RuntimeError("client_beclass_receipt_identity_missing")
        return f"admin_command_receipt:{receipt_id}"

    @staticmethod
    def _lock_name(key: str) -> str:
        return f"client-beclass:{sha256(key.encode()).hexdigest()[:48]}"


def _comparable_source(payload: dict[str, object]) -> dict[str, object]:
    result = {
        column: _comparable_value(column, payload.get(column))
        for column in ClientBeClassWorkbookImportRepository._SOURCE_COLUMNS
    }
    return result


_WORKBOOK_SOURCE_FINGERPRINT = "_client_beclass_workbook_source_fingerprint"


def _is_manual_non_citizen_placeholder(
    source: dict[str, object], *, client_id: int | None = None,
) -> bool:
    case_no = source.get("bound_case_no")
    if not source.get("manual_creation_receipt") or not isinstance(case_no, str) or not case_no.startswith("A"):
        return False
    survey = _survey_mapping(source.get("survey_details"))
    return (
        source.get("query_no") == case_no
        and (client_id is None or source.get("client_id") == client_id)
        and survey.get("_source") == "manual_non_citizen_creation"
        and _WORKBOOK_SOURCE_FINGERPRINT not in survey
    )


def _first_workbook_survey(original: object, payload: dict[str, object]) -> dict[str, object]:
    survey = _survey_mapping(original)
    current = project_order_information(survey)
    incoming = _survey_mapping(payload.get("survey_details"))
    answers = project_order_information(incoming)
    care_values = {
        field: value
        for field, value in answers.values.items()
        if field != "multi_birth_count" and field not in answers.issues and value is not None
        and (current.values.get(field) is None
             or (field == "other_babies_present" and survey.get("_manual_other_babies_default") is True))
    }
    survey.update(order_information_survey(care_values))
    if "ingredient_purchase" in care_values:
        survey[INGREDIENT_PURCHASE_SURVEY_FIELD] = care_values["ingredient_purchase"]
    for title, answer in incoming.items():
        if title.startswith("可以接受中藥補品") and title not in survey:
            survey[title] = answer
    survey[_WORKBOOK_SOURCE_FINGERPRINT] = fingerprint_payload(_comparable_source(payload)).value
    return survey


def _same_source(stored: dict[str, object], payload: dict[str, object]) -> bool:
    survey = _survey_mapping(stored.get("survey_details"))
    fingerprint = survey.get(_WORKBOOK_SOURCE_FINGERPRINT)
    incoming = _comparable_source(payload)
    if fingerprint is not None and stored.get("manual_creation_receipt") and survey.get("_source") == "manual_non_citizen_creation":
        return fingerprint == fingerprint_payload(incoming).value
    return _comparable_source(stored) == incoming


def _survey_mapping(value: object) -> dict[str, object]:
    data = json.loads(value) if isinstance(value, str) else value
    return dict(data) if isinstance(data, Mapping) else {}


def _survey_json(survey: dict[str, object]) -> str:
    return json.dumps(survey, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _comparable_value(column: str, value: object) -> object:
    if value is None:
        return None
    if column == "birth_date":
        return str(value)
    if column != "survey_details":
        return value
    parsed = json.loads(value) if isinstance(value, str) else value
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
