"""
File: provisional_registration_repository.py
Description: 管理 LINE 臨時登記之寫入、審核核准與可編修核准通知入列。
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping

from pymysql.err import IntegrityError, OperationalError

from domains.case_import.provisional_registration import ProvisionalRegistrationCandidate
from shared_kernel.identities import CorrelationId, IdempotencyKey
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from subsystems.case_import.provisional_registration_types import (
    ProvisionalRegistrationConflict,
    ProvisionalRegistrationConflictError,
    ProvisionalRegistrationReceipt,
    ProvisionalRegistrationStorageError,
    RegistrationApplicationSnapshot,
)
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork


class ProvisionalRegistrationMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            raise ProvisionalRegistrationStorageError("registration_transaction_start_failed") from error


class MySqlProvisionalRegistrationRepository:
    def __init__(
        self,
        connection,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._connection = connection
        self._now = now or (lambda: datetime.now(timezone.utc))

    def apply(self, candidate) -> ProvisionalRegistrationReceipt | ProvisionalRegistrationConflict:
        with _cursor(self._connection) as cursor:
            record = _claim_active_registration(cursor, candidate)
            if _has_different_payload(record, candidate):
                return _record_conflict(cursor, record, candidate)
            if _is_complete(record):
                return _receipt(record, candidate, replayed=True)
            replayed = bool(record.get("already_submitted"))
            return ProvisionalRegistrationReceipt(
                int(record["id"]), None, None,
                str(candidate.client_payload["name"]), replayed, False,
            )

    def pending_applications(self, *, after_id=0, limit=50) -> tuple[RegistrationApplicationSnapshot, ...]:
        with _cursor(self._connection) as cursor:
            cursor.execute(_APPLICATION_SELECT + " WHERE id>%s AND client_id IS NULL AND beclass_record_id IS NULL "
                           "AND application_payload IS NOT NULL ORDER BY id LIMIT %s", (after_id, limit))
            return tuple(_application_snapshot(row) for row in cursor.fetchall())

    def load_application(self, registration_id, *, for_update=False) -> RegistrationApplicationSnapshot:
        with _cursor(self._connection) as cursor:
            cursor.execute(_APPLICATION_SELECT + " WHERE id=%s" + (" FOR UPDATE" if for_update else ""), (registration_id,))
            row = cursor.fetchone()
            if row is None or row.get("application_payload") is None:
                raise ProvisionalRegistrationConflictError("registration_application_not_found")
            return _application_snapshot(row)

    def registration_id_high_water(self):
        with _cursor(self._connection) as cursor:
            cursor.execute(
                "SELECT GREATEST("
                "(SELECT COALESCE(MAX(id),0) FROM provisional_client_registrations),"
                "(SELECT COALESCE(MAX(CAST(aggregate_identity AS UNSIGNED)),0) FROM line_domain_audit_events "
                "WHERE action='line.identity.provisional.deleted' AND aggregate_type='provisional_client_registration')"
                ") AS high_water"
            )
            return int(cursor.fetchone()["high_water"])

    def approval_receipt(self, registration_id, operation_id):
        with _cursor(self._connection) as cursor:
            cursor.execute("SELECT result_snapshot FROM admin_command_receipts "
                           "WHERE command_family='registration_approval/v1' AND idempotency_key=%s",
                           (operation_id,))
            row = cursor.fetchone()
        if row is None:
            return None
        saved = json.loads(row["result_snapshot"]) if isinstance(row["result_snapshot"], str) else row["result_snapshot"]
        if saved.get("registration_id") != registration_id or saved.get("operation_id") != operation_id:
            raise ProvisionalRegistrationConflictError("registration_operation_mismatch")
        return saved["receipt"]

    def prepare_staged_approval(self, staged):
        """Human approval only: insert the minimal FK parent in the existing outer UoW."""
        candidate = staged.candidate
        with _cursor(self._connection) as cursor:
            cursor.execute("INSERT IGNORE INTO provisional_client_registrations "
                           "(id,line_user_id,active_line_user_id,payload_fingerprint,application_payload) "
                           "VALUES (%s,%s,%s,%s,NULL)",
                           (staged.registration_id, candidate.line_user_id, candidate.line_user_id,
                            candidate.payload_fingerprint.value))
            cursor.execute(_APPLICATION_SELECT + " WHERE id=%s FOR UPDATE", (staged.registration_id,))
            row = cursor.fetchone()
        if (not row or row["line_user_id"] != candidate.line_user_id
                or row["payload_fingerprint"] != candidate.payload_fingerprint.value
                or row["application_payload"] is not None):
            raise ProvisionalRegistrationConflictError("registration_parent_mismatch")
        return RegistrationApplicationSnapshot(staged.registration_id, int(row["application_version"]),
            candidate, row["client_id"], row["beclass_record_id"], row["approved_by_actor"],
            row.get("case_no"), row.get("approved_at_utc"))

    def save_approval_receipt(self, staged, outcome):
        with _cursor(self._connection) as cursor:
            cursor.execute("SELECT approved_at_utc FROM provisional_client_registrations WHERE id=%s", (staged.registration_id,))
            approved_at = cursor.fetchone()["approved_at_utc"]
            if approved_at.tzinfo is None:
                approved_at = approved_at.replace(tzinfo=timezone.utc)
            receipt = {"client_id": outcome.client_id, "beclass_record_id": outcome.beclass_record_id,
                       "case_no": outcome.case_no, "approved_at_utc": approved_at.isoformat()}
            fingerprint = fingerprint_payload({"registration_id": staged.registration_id,
                "operation_id": staged.operation_id, "payload_fingerprint": staged.candidate.payload_fingerprint.value})
            cursor.execute("INSERT INTO admin_command_receipts "
                "(command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) "
                "VALUES ('registration_approval/v1',%s,%s,%s,%s,'',%s)",
                (staged.operation_id, fingerprint.value, fingerprint.value, staged.actor,
                 json.dumps({"registration_id": staged.registration_id, "operation_id": staged.operation_id,
                             "receipt": receipt}, sort_keys=True)))
        return receipt

    def approve(self, registration_id, expected_version, actor, *, snapshot=None) -> ProvisionalRegistrationReceipt:
        snapshot = snapshot or self.load_application(registration_id, for_update=True)
        candidate = snapshot.candidate
        if snapshot.client_id is not None and snapshot.beclass_record_id is not None:
            if candidate.registration_kind == "non_citizen" and snapshot.case_no is None:
                raise ProvisionalRegistrationConflictError("registration_case_issue_incomplete")
            return ProvisionalRegistrationReceipt(registration_id, snapshot.client_id, snapshot.beclass_record_id,
                                                   str(candidate.client_payload["name"]), True, False, snapshot.case_no)
        if snapshot.version != expected_version or snapshot.client_id is not None or snapshot.beclass_record_id is not None:
            raise ProvisionalRegistrationConflictError("registration_application_stale")
        approved_at = self._now()
        existing_client_line_user_id: str | None = None
        reused_existing_client = False
        questionnaire_conflict = False
        case_no: str | None = None
        with _cursor(self._connection) as cursor:
            existing = find_existing_formal_client(
                cursor,
                name=candidate.client_payload.get("name"),
                phone=candidate.client_payload.get("phone"),
                line_user_id=candidate.line_user_id,
                lock=True,
            )
            if candidate.registration_kind == "non_citizen":
                if existing is not None and str(existing.get("identity_status") or "").strip() != "非市民":
                    raise ProvisionalRegistrationConflictError(
                        f"existing_citizen_case_conflict:{existing['case_no']}"
                    )
                client_id = _insert_client(cursor, candidate)
                beclass_id = _insert_beclass_record(cursor, candidate, client_id=client_id, bound_case_no=None)
            elif existing is not None:
                matched_line_uid = str(existing.get("line_user_id") or "").strip() or None
                if matched_line_uid is not None and matched_line_uid != candidate.line_user_id:
                    raise ProvisionalRegistrationConflictError(
                        "registration_existing_client_bound_to_other_line"
                    )
                reused_existing_client = True
                existing_client_line_user_id = matched_line_uid
                client_id = int(existing["client_id"])
                case_no = str(existing["case_no"])
                cursor.execute(
                    "SELECT id FROM beclass_records WHERE bound_case_no=%s LIMIT 1 FOR UPDATE",
                    (case_no,),
                )
                if cursor.fetchone() is not None:
                    questionnaire_conflict = True
                    beclass_id = _insert_beclass_record(cursor, candidate, client_id=client_id, bound_case_no=None)
                else:
                    beclass_id = _insert_beclass_record(cursor, candidate, client_id=client_id, bound_case_no=case_no)
            else:
                client_id = _insert_client(cursor, candidate)
                beclass_id = _insert_beclass_record(cursor, candidate, client_id=client_id, bound_case_no=None)
            cursor.execute("UPDATE provisional_client_registrations SET client_id=%s,beclass_record_id=%s,"
                           "application_version=application_version+1,approved_by_actor=%s,approved_at_utc=%s "
                           "WHERE id=%s AND application_version=%s AND client_id IS NULL AND beclass_record_id IS NULL",
                           (client_id, beclass_id, actor, approved_at.astimezone(timezone.utc).replace(tzinfo=None),
                            registration_id, expected_version))
            if cursor.rowcount != 1:
                raise ProvisionalRegistrationConflictError("registration_application_stale")
        if candidate.registration_kind == "non_citizen":
            case_no = self._issue_non_citizen_case(registration_id, candidate, actor, approved_at)
        return ProvisionalRegistrationReceipt(
            registration_id,
            client_id,
            beclass_id,
            str(candidate.client_payload["name"]),
            False,
            False,
            case_no,
            reused_existing_client=reused_existing_client,
            existing_client_line_user_id=existing_client_line_user_id,
            questionnaire_conflict=questionnaire_conflict,
        )

    def find_existing_formal_client(
        self,
        *,
        name: str | None,
        phone: str | None,
        line_user_id: str | None = None,
        lock: bool = False,
    ) -> dict[str, Any] | None:
        with _cursor(self._connection) as cursor:
            return find_existing_formal_client(
                cursor,
                name=name,
                phone=phone,
                line_user_id=line_user_id,
                lock=lock,
            )

    def _issue_non_citizen_case(self, registration_id, candidate, actor, approved_at) -> str:
        from infrastructure.mysql.case_import_repository import MySqlCaseImportRepository
        from infrastructure.mysql.non_citizen_case_number_repository import allocate_non_citizen_case_number
        from shared_kernel.identities import ActorContext, ExpectedVersion
        from subsystems.case_import.case_import_workflow import ApplyCaseImport, CaseImportWorkflow
        from subsystems.case_import.non_citizen_registration_application import non_citizen_case_intent
        case_no = allocate_non_citizen_case_number(self._connection, approved_at)
        with _cursor(self._connection) as cursor:
            cursor.execute("SELECT holiday_date FROM holidays")
            holidays = {row["holiday_date"] for row in cursor.fetchall()}
        intent = non_citizen_case_intent(candidate, case_no, approved_at, registration_id, holidays)
        workflow = CaseImportWorkflow(MySqlCaseImportRepository(self._connection), lambda: None)
        correlation = CorrelationId(f"non-citizen-approval:{registration_id}")
        preview = workflow.preview(intent, correlation)
        receipt = workflow.apply_in_current_uow(ApplyCaseImport(
            intent, ExpectedVersion(preview.import_version), preview.fingerprint,
            IdempotencyKey(f"non-citizen-approval:{registration_id}"), ActorContext(actor),
            "工會核准非市民服務申請", correlation,
        ))
        return receipt.case_no

@contextmanager
def _cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except OperationalError as error:
        raise ProvisionalRegistrationStorageError("registration_database_unavailable") from error
    except IntegrityError as error:
        raise ProvisionalRegistrationStorageError("registration_database_conflict") from error


def _claim_active_registration(cursor, candidate):
    cursor.execute(_CLAIM_SQL, (candidate.line_user_id, candidate.line_user_id, candidate.payload_fingerprint.value,
                              json.dumps(_candidate_snapshot(candidate), ensure_ascii=False, sort_keys=True)))
    created = int(cursor.rowcount) == 1
    cursor.execute(_ACTIVE_SELECT_SQL, (candidate.line_user_id,))
    record = cursor.fetchone()
    if not isinstance(record, Mapping):
        raise ProvisionalRegistrationStorageError("registration_claim_missing")
    return {**record, "already_submitted": not created}


def _has_different_payload(record, candidate) -> bool:
    return str(record["payload_fingerprint"]) != candidate.payload_fingerprint.value


def _record_conflict(cursor, record, candidate):
    cursor.execute(
        _CONFLICT_INSERT_SQL,
        (
            int(record["id"]),
            candidate.payload_fingerprint.value,
            json.dumps(_candidate_snapshot(candidate), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ),
    )
    cursor.execute("SELECT id FROM provisional_registration_conflicts WHERE registration_id=%s "
                   "AND proposed_payload_fingerprint=%s FOR UPDATE", (int(record["id"]), candidate.payload_fingerprint.value))
    conflict = cursor.fetchone()
    if not conflict:
        raise ProvisionalRegistrationStorageError("registration_conflict_insert_failed")
    conflict_id = int(conflict["id"])
    return ProvisionalRegistrationConflict(int(record["id"]), conflict_id)


def _is_complete(record) -> bool:
    return bool(record.get("client_id")) and bool(record.get("beclass_record_id"))


def _receipt(record, candidate, *, replayed):
    if not _is_complete(record):
        raise ProvisionalRegistrationStorageError("registration_receipt_incomplete")
    return ProvisionalRegistrationReceipt(
        int(record["id"]), int(record["client_id"]), int(record["beclass_record_id"]),
        str(candidate.client_payload["name"]), replayed, False,
        record.get("case_no"),
    )


def _insert_client(cursor, candidate) -> int:
    from domains.clients.profile import derive_citizen_district

    payload = candidate.client_payload
    identity_status = payload.get("identity_status") or (
        "非市民" if candidate.registration_kind == "non_citizen" else "一般市民"
    )
    district = derive_citizen_district(
        payload.get("city"), payload.get("address"), identity_status=identity_status,
    )
    cursor.execute(
        "INSERT INTO clients (name,phone,address,service_days,due_month,line_user_id,gender,city,district,identity_status,created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP())",
        tuple(payload[name] for name in ("name", "phone", "address", "service_days", "due_month", "line_user_id", "gender", "city"))
        + (district, identity_status),
    )
    return _last_insert_id(cursor, "provisional_registration_client_insert_failed")


def _insert_beclass_record(
    cursor,
    candidate,
    *,
    client_id: int | None = None,
    bound_case_no: str | None = None,
) -> int:
    payload = candidate.beclass_payload
    survey = dict(payload["survey_details"])
    from domains.case_import.refund_account import REFUND_SURVEY_FIELDS
    for field in REFUND_SURVEY_FIELDS:
        survey.pop(field, None)
    survey["_liff_meta"] = {**dict(survey["_liff_meta"]), "submitted_at": datetime.now(timezone.utc).isoformat()}
    cursor.execute(
        "INSERT INTO beclass_records "
        "(name,email,birth_date,phone,tel,ext,city,zip_code,address,refund_bank_code,refund_account_no,"
        "query_no,client_id,bound_case_no,created_at,survey_details) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(),%s)",
        tuple(payload[name] for name in ("name", "email", "birth_date", "phone", "tel", "ext", "city", "zip_code", "address"))
        + (
            payload.get("refund_bank_code"),
            payload.get("refund_account_no"),
            bound_case_no,
            client_id,
            bound_case_no,
            json.dumps(survey, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ),
    )
    return _last_insert_id(cursor, "provisional_registration_beclass_insert_failed")


def _normalize_phone_digits(value: object) -> str:
    return re.sub(r"[\s\-()]+", "", str(value or "").strip())


def find_existing_formal_client(
    cursor,
    *,
    name: object,
    phone: object,
    line_user_id: str | None = None,
    lock: bool = False,
) -> dict[str, Any] | None:
    clean_name = str(name or "").strip()
    clean_phone = _normalize_phone_digits(phone)
    clean_line_uid = str(line_user_id or "").strip() or None
    if not clean_name and not clean_phone and not clean_line_uid:
        return None
    predicates: list[str] = []
    params: list[Any] = []
    if clean_name and clean_phone:
        predicates.append(
            "(TRIM(COALESCE(c.name,''))=%s AND REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.phone,''),'-',''),' ',''),'(',''),')','')=%s)"
        )
        params.extend((clean_name, clean_phone))
    if clean_line_uid:
        predicates.append(
            "(c.line_user_id=%s OR EXISTS ("
            "SELECT 1 FROM line_identity_role_bindings rb "
            "WHERE rb.subject_type='customer' AND rb.binding_status='bound' "
            "AND rb.line_user_id=%s "
            "AND rb.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci"
            "))"
        )
        params.extend((clean_line_uid, clean_line_uid))
    if not predicates:
        return None
    sql = (
        "SELECT c.id AS client_id, o.case_no AS case_no, c.identity_status AS identity_status, "
        "c.line_user_id AS line_user_id, o.status AS order_status "
        "FROM orders o "
        "JOIN clients c ON c.id=o.client_id "
        "WHERE o.case_no IS NOT NULL AND (" + " OR ".join(predicates) + ") "
        "ORDER BY CASE WHEN o.status IN ('訂單取消','成立後未服務','歷史訂單－未服務') THEN 1 ELSE 0 END ASC, "
        "CASE WHEN COALESCE(c.identity_status,'')<>'非市民' THEN 0 ELSE 1 END ASC, "
        "o.created_at DESC, o.case_no DESC LIMIT 1"
        + (" FOR UPDATE" if lock else "")
    )
    cursor.execute(sql, tuple(params))
    row = cursor.fetchone()
    if not row or not row.get("case_no") or not row.get("client_id"):
        return None
    return {
        "client_id": int(row["client_id"]),
        "case_no": str(row["case_no"]),
        "identity_status": row.get("identity_status"),
        "line_user_id": row.get("line_user_id"),
        "order_status": row.get("order_status"),
    }


def _complete_registration(cursor, registration_id, client_id, beclass_record_id) -> None:
    cursor.execute(
        "UPDATE provisional_client_registrations SET client_id=%s,beclass_record_id=%s "
        "WHERE id=%s AND client_id IS NULL AND beclass_record_id IS NULL",
        (client_id, beclass_record_id, registration_id),
    )
    if int(cursor.rowcount) != 1:
        raise ProvisionalRegistrationStorageError("registration_completion_conflict")


def _last_insert_id(cursor, code) -> int:
    value = int(cursor.lastrowid or 0)
    if value <= 0:
        raise ProvisionalRegistrationStorageError(code)
    return value


_CLAIM_SQL = (
    "INSERT IGNORE INTO provisional_client_registrations "
    "(line_user_id,active_line_user_id,payload_fingerprint,application_payload,status) VALUES (%s,%s,%s,%s,'submitted')"
)
_ACTIVE_SELECT_SQL = (
    "SELECT id,payload_fingerprint,client_id,beclass_record_id "
    "FROM provisional_client_registrations WHERE active_line_user_id=%s FOR UPDATE"
)
_CONFLICT_INSERT_SQL = (
    "INSERT IGNORE INTO provisional_registration_conflicts "
    "(registration_id,proposed_payload_fingerprint,proposed_payload) VALUES (%s,%s,%s)"
)

_APPLICATION_SELECT = ("SELECT id,application_version,application_payload,payload_fingerprint,line_user_id,"
                       "client_id,beclass_record_id,approved_by_actor,approved_at_utc,"
                       "(SELECT e.case_no FROM provisional_registration_case_issue_events e "
                       "WHERE e.registration_id=provisional_client_registrations.id) AS case_no "
                       "FROM provisional_client_registrations")


def _application_snapshot(row) -> RegistrationApplicationSnapshot:
    payload = row["application_payload"]
    payload = json.loads(payload) if isinstance(payload, str) else payload
    if fingerprint_payload(payload).value != row["payload_fingerprint"]:
        raise ProvisionalRegistrationStorageError("registration_application_payload_mismatch")
    if payload["client"]["line_user_id"] != row["line_user_id"]:
        raise ProvisionalRegistrationStorageError("registration_application_identity_mismatch")
    candidate = ProvisionalRegistrationCandidate(str(row["line_user_id"]), payload["client"], payload["beclass"],
                                                 PreviewFingerprint(row["payload_fingerprint"]))
    approved_at = row.get("approved_at_utc")
    if approved_at is not None and approved_at.tzinfo is None:
        approved_at = approved_at.replace(tzinfo=timezone.utc)
    return RegistrationApplicationSnapshot(int(row["id"]), int(row["application_version"]), candidate,
                                           row["client_id"], row["beclass_record_id"], row["approved_by_actor"],
                                           row.get("case_no"), approved_at)


def _candidate_snapshot(candidate):
    return {"client": candidate.client_payload, "beclass": candidate.beclass_payload}


__all__ = [
    "MySqlProvisionalRegistrationRepository",
    "ProvisionalRegistrationMySqlUnitOfWork",
    "ProvisionalRegistrationStorageError",
    "find_existing_formal_client",
]
