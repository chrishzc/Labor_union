"""
File: case_import_repository.py
Description: 原子保存 Case Import roots、事件、bootstrap 與 replay receipt。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time
import json
from typing import Iterator, Mapping

from pymysql.err import IntegrityError, OperationalError

from domains.bootstrap.case_architecture import (
    BootstrapDomainError,
    PayrollPolicyKind,
    RatePolicyFacts,
    payroll_policy_kind_for_case,
)
from domains.case_import.case_import import (
    CaseImportCandidate,
    CaseImportDomainError,
    CaseImportFacts,
    CaseImportIssue,
    HcmIdentityFacts,
    ProvisionalRegistrationFacts,
    imported_order_intake_terms,
)
from domains.case_import.order_information import project_order_information
from domains.client_finance.subsidy_coverage import normalize_subsidy_policy_identity
from infrastructure.mysql.case_architecture_bootstrap_repository import (
    MySqlCaseArchitectureBootstrapRepository,
)
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.money import MoneyNTD
from subsystems.case_import.case_import_workflow import (
    ApplyCaseImport,
    CaseImportClaimState,
    CaseImportReceipt,
    CaseImportStorageError,
    ProvisionalCaseIssueResult,
    StoredCaseImportReceipt,
)

_COMMAND_FAMILY = "case_import"
_RETRYABLE_MYSQL_CODES = frozenset({1062, 1205, 1213})


class CaseImportMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            _raise_storage_error(error)

    def commit(self) -> None:
        try:
            super().commit()
        except OperationalError as error:
            _raise_storage_error(error)


class MySqlCaseImportRepository:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._bootstrap = MySqlCaseArchitectureBootstrapRepository(connection)

    def case_exists(self, case_no: str) -> bool:
        with _mysql_cursor(self._connection) as cursor:
            return _case_exists(cursor, case_no, lock=False)

    def load_hcm_identity_facts(
        self, case_no: str, ip_address: str, client_name: str
    ) -> HcmIdentityFacts:
        with _mysql_cursor(self._connection) as cursor:
            case_client_ids = _client_ids_for_field(cursor, "case_no", case_no)
            ip_name_client_ids = _client_ids_for_ip_and_name(
                cursor, ip_address, client_name
            )
            cursor.execute("SELECT 1 FROM orders WHERE case_no=%s LIMIT 1", (case_no,))
            order_exists = cursor.fetchone() is not None
        return HcmIdentityFacts(case_client_ids, ip_name_client_ids, order_exists)

    def load(self, intent, *, for_update):
        with _mysql_cursor(self._connection) as cursor:
            from infrastructure.mysql.pricing_configuration_repository import policy_from_payload, select_initial_pricing
            exists = _case_exists(cursor, intent.case_no, lock=for_update)
            multi_birth_count = _load_multi_birth_count(
                cursor, intent, lock=for_update
            )
            policy = _load_rate_policy(
                cursor,
                intent,
                multi_birth_count,
                lock=for_update,
                pricing_identity_rule=intent.pricing_identity_rule,
            )
            registration = _load_provisional_registration(cursor, intent, lock=for_update)
            pricing_row = None if exists else select_initial_pricing(cursor)
            identity = next((item.value for item in intent.client_attributes if item.name == "identity_status"), None)
            pricing = None
            if pricing_row and intent.is_complete and identity:
                bound_policy = policy_from_payload(pricing_row["policy_json"])
                if not bound_policy.uses_legacy_identity_names:
                    policy_identity = normalize_subsidy_policy_identity(identity)
                    if any(item.identity_name == policy_identity for item in bound_policy.identities):
                        terms = bound_policy.for_case(identity, twins=multi_birth_count == "雙胞胎")
                        if terms.deposit_service_days is not None or identity in {"原住民", "補助市民"}:
                            pricing = terms
        return CaseImportFacts(
            exists,
            policy,
            registration,
            multi_birth_count,
            intent.pricing_identity_rule,
            int(pricing_row["id"]) if pricing_row else None,
            pricing,
        )

    def claim_command(self, command, command_fingerprint):
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _CLAIM_INSERT_SQL,
                (
                    command.idempotency_key.value,
                    _COMMAND_FAMILY,
                    command.intent.case_no,
                    command_fingerprint.value,
                    command.correlation_id.value,
                ),
            )
            if int(cursor.rowcount) == 1:
                return CaseImportClaimState.CREATED
            return _load_claim_state(cursor, command, command_fingerprint)

    def find_receipt(self, key):
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def insert_case_roots(self, candidate) -> int:
        with _mysql_cursor(self._connection) as cursor:
            client_id = _upsert_case_client(cursor, candidate)
            _insert_order(cursor, candidate, client_id)
            from infrastructure.mysql.pricing_configuration_repository import bind_initial_pricing
            if candidate.pricing_policy_id is not None:
                bind_initial_pricing(cursor, candidate.case_no, policy_id=candidate.pricing_policy_id)
        return client_id

    def consume_provisional_registration(self, command, candidate, client_id, import_event_id):
        registration = candidate.provisional_registration
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                "UPDATE beclass_records SET query_no=%s,bound_case_no=%s,client_id=%s "
                "WHERE id=%s AND query_no IS NULL",
                (candidate.case_no, candidate.case_no, client_id, registration.beclass_record_id),
            )
            if int(cursor.rowcount) != 1:
                raise CaseImportStorageError("Provisional BeClass record changed.", retryable=False)
            cursor.execute(
                _PROVISIONAL_ISSUE_EVENT_INSERT_SQL,
                (registration.registration_id, candidate.case_no, client_id, registration.beclass_record_id,
                 import_event_id, command.idempotency_key.value, command.actor.actor_id, command.correlation_id.value),
            )
            event_id = int(cursor.lastrowid or 0)
            cursor.execute(
                "UPDATE provisional_client_registrations SET status='case_issued',active_line_user_id=NULL "
                "WHERE id=%s AND status='submitted' AND active_line_user_id=%s",
                (registration.registration_id, registration.line_user_id),
            )
            if int(cursor.rowcount) != 1:
                raise CaseImportStorageError("Provisional registration changed.", retryable=False)
        if event_id <= 0:
            raise CaseImportStorageError("Provisional issue event missing.", retryable=False)
        from infrastructure.mysql.hcm_beclass_reconciliation_adapter import MySqlHcmBeClassReconciliationAdapter

        try:
            version = MySqlHcmBeClassReconciliationAdapter(self._connection).fill_provisional_cooking_requirement(
                candidate.case_no, registration.beclass_record_id,
            )
        except (OperationalError, IntegrityError) as error:
            _raise_storage_error(error)
        return ProvisionalCaseIssueResult(event_id, 0 if version is None else version)

    def create_architecture_bootstrap(self, command, candidate) -> int:
        if candidate.bootstrap is None:
            return None
        event_id = self._bootstrap.create_bootstrap(command, candidate.bootstrap)
        # Borrow the same accounting writer as the normal bootstrap workflow.
        # The Case Import outer transaction also owns these subsequent events.
        self._bootstrap.synchronize_client_charges(command, candidate.bootstrap, event_id)
        return event_id

    # Kept cohesive because this is one immutable event serialization boundary.
    def append_import_event(
        self,
        command,
        candidate,
        client_id,
        bootstrap_event_id,
    ) -> int:
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _IMPORT_EVENT_INSERT_SQL,
                (
                    candidate.case_no,
                    client_id,
                    bootstrap_event_id,
                    candidate.source_fingerprint.value,
                    candidate.fingerprint.value,
                    _canonical_json(_source_snapshot(candidate)),
                    command.idempotency_key.value,
                    command.actor.actor_id,
                    command.reason,
                    command.correlation_id.value,
                ),
            )
            event_id = int(cursor.lastrowid or 0)
        if event_id <= 0:
            raise RuntimeError("case_import_event_insert_failed")
        return event_id

    # Kept cohesive because receipt columns mirror one replay evidence payload.
    def save_receipt(self, key, stored) -> None:
        receipt = stored.receipt
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _RECEIPT_INSERT_SQL,
                (
                    key.value,
                    stored.command_fingerprint.value,
                    receipt.source_fingerprint.value,
                    receipt.preview_fingerprint.value,
                    receipt.case_no,
                    receipt.client_id,
                    receipt.import_event_id,
                    receipt.bootstrap_event_id,
                    receipt.order_version,
                    receipt.client_finance_version,
                    receipt.payroll_version,
                    receipt.scheduling_version,
                    receipt.scheduling_generation,
                    receipt.provisional_registration_id,
                    receipt.provisional_case_issue_event_id,
                    _canonical_json(_receipt_payload(receipt)),
                ),
            )


@contextmanager
def _mysql_cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except (OperationalError, IntegrityError) as error:
        _raise_storage_error(error)


def _raise_storage_error(error):
    code = int(error.args[0]) if error.args else 0
    raise CaseImportStorageError(
        "Case import MySQL transaction failed.",
        retryable=code in _RETRYABLE_MYSQL_CODES,
    ) from error


def _case_exists(cursor, case_no, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT case_no FROM clients WHERE case_no=%s" + suffix,
        (case_no,),
    )
    client_exists = cursor.fetchone() is not None
    cursor.execute(
        "SELECT case_no FROM orders WHERE case_no=%s" + suffix,
        (case_no,),
    )
    return client_exists or cursor.fetchone() is not None


def _client_ids_for_field(cursor, field_name, value):
    if field_name not in {"case_no", "ip_address"}:
        raise ValueError("unsupported_hcm_identity_field")
    cursor.execute(
        f"SELECT id FROM clients WHERE `{field_name}`=%s ORDER BY id LIMIT 2",
        (value,),
    )
    return tuple(int(row["id"]) for row in cursor.fetchall())


def _client_ids_for_ip_and_name(cursor, ip_address, client_name):
    cursor.execute(
        "SELECT id FROM clients WHERE ip_address=%s AND name=%s ORDER BY id LIMIT 2",
        (ip_address, client_name),
    )
    return tuple(int(row["id"]) for row in cursor.fetchall())


def _load_provisional_registration(cursor, intent, *, lock):
    if intent.provisional_registration_id is None:
        return None
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT registration.id,registration.line_user_id,registration.status,registration.client_id,"
        "registration.beclass_record_id,record.query_no,"
        "EXISTS(SELECT 1 FROM provisional_registration_conflicts conflict "
        "WHERE conflict.registration_id=registration.id AND conflict.status='open') AS has_open_conflict "
        "FROM provisional_client_registrations registration "
        "LEFT JOIN beclass_records record ON record.id=registration.beclass_record_id "
        "WHERE registration.id=%s" + suffix,
        (intent.provisional_registration_id,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        return None
    return ProvisionalRegistrationFacts(
        int(row["id"]), str(row["line_user_id"]), str(row["status"]),
        None if row["client_id"] is None else int(row["client_id"]),
        None if row["beclass_record_id"] is None else int(row["beclass_record_id"]),
        None if row["query_no"] is None else str(row["query_no"]), bool(row["has_open_conflict"]),
    )


def _load_multi_birth_count(cursor, intent, *, lock) -> str | None:
    if intent.provisional_registration_id is None:
        return intent.multi_birth_count
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT record.survey_details FROM provisional_client_registrations registration "
        "JOIN beclass_records record ON record.id=registration.beclass_record_id "
        "WHERE registration.id=%s" + suffix,
        (intent.provisional_registration_id,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        return None
    projection = project_order_information(row["survey_details"])
    if projection.issues.get("multi_birth_count") is not None:
        return None
    value = projection.values["multi_birth_count"]
    return value if isinstance(value, str) else None


def _load_rate_policy(cursor, intent, multi_birth_count, *, lock, pricing_identity_rule=None):
    if intent.bootstrap is None:
        return None
    identity = str(_client_attribute(intent, "identity_status"))
    try:
        policy_kind = payroll_policy_kind_for_case(
            identity,
            multi_birth_count,
            pricing_identity_rule,
        )
    except BootstrapDomainError as error:
        raise CaseImportDomainError(
            CaseImportIssue.BOOTSTRAP_BLOCKED,
            str(error),
        ) from error
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT policy_version,policy_kind,hourly_rate_ntd,effective_from,"
        "effective_until FROM payroll_rate_policies "
        "WHERE policy_version=%s AND policy_kind=%s" + suffix,
        (intent.bootstrap.payroll_policy_version, policy_kind.value),
    )
    return _rate_policy(cursor.fetchone())


def _rate_policy(row):
    if not isinstance(row, Mapping):
        return None
    return RatePolicyFacts(
        str(row["policy_version"]),
        PayrollPolicyKind(str(row["policy_kind"])),
        MoneyNTD(_integer_ntd(row["hourly_rate_ntd"])),
        row["effective_from"],
        row["effective_until"],
    )


def _client_write_pairs(candidate) -> list[tuple[str, object]]:
    from domains.clients.profile import derive_citizen_district

    pairs = [(item.name, item.value) for item in candidate.client_attributes]
    names = {name for name, _ in pairs}
    if "district" not in names:
        by_name = dict(pairs)
        pairs.append((
            "district",
            derive_citizen_district(
                by_name.get("city"),
                by_name.get("address"),
                identity_status=by_name.get("identity_status"),
            ),
        ))
    return pairs


def _upsert_case_client(cursor, candidate):
    registration = candidate.provisional_registration
    if registration is None:
        return _insert_client(cursor, candidate)
    pairs = _client_write_pairs(candidate)
    assignments = ",".join(f"`{name}`=%s" for name, _ in pairs)
    cursor.execute(
        f"UPDATE clients SET {assignments} WHERE id=%s AND case_no IS NULL AND line_user_id=%s",
        tuple(value for _, value in pairs) + (registration.client_id, registration.line_user_id),
    )
    if int(cursor.rowcount) != 1:
        raise CaseImportStorageError("Provisional client changed.", retryable=False)
    return registration.client_id


def _insert_client(cursor, candidate):
    pairs = _client_write_pairs(candidate)
    columns = ",".join(f"`{name}`" for name, _ in pairs)
    placeholders = ",".join("%s" for _ in pairs)
    cursor.execute(
        f"INSERT INTO clients ({columns}) VALUES ({placeholders})",
        tuple(value for _, value in pairs),
    )
    client_id = int(cursor.lastrowid or 0)
    if client_id <= 0:
        raise RuntimeError("case_import_client_insert_failed")
    return client_id


def _insert_order(cursor, candidate, client_id) -> None:
    order = candidate.order
    if order is None:
        terms = imported_order_intake_terms(candidate)
        service_time = terms.service_time
        cursor.execute(
            "INSERT INTO orders (case_no,client_id,status,lifecycle_version,start_date,service_days,"
            "service_hours_per_day,service_start_time,service_end_time,service_end_day_offset) "
            "VALUES (%s,%s,'待補件',0,%s,%s,%s,%s,%s,%s)",
            (
                candidate.case_no, client_id, terms.planned_start_date, terms.service_days,
                None if service_time is None else service_time.service_hours_per_day,
                None if service_time is None else service_time.service_start_time,
                None if service_time is None else service_time.service_end_time,
                None if service_time is None else service_time.service_end_day_offset,
            ),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("case_import_partial_order_insert_failed")
        return
    cursor.execute(
        _ORDER_INSERT_SQL,
        (
            candidate.case_no,
            client_id,
            order.service_days,
            order.service_hours_per_day,
            order.planned_start_date,
            order.planned_end_date,
            order.service_start_time,
            order.service_end_time,
            order.service_end_day_offset,
            None if order.requires_cooking is None else int(order.requires_cooking),
        ),
    )
    if int(cursor.rowcount) != 1:
        raise RuntimeError("case_import_order_insert_failed")
    if order.planned_end_date is not None:
        from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

        sync_unpaid_case_due_dates(cursor, candidate.case_no, include_refunds=False)


def _load_claim_state(cursor, command, fingerprint):
    cursor.execute(
        "SELECT command_family,aggregate_identity,command_fingerprint "
        "FROM application_command_claims "
        "WHERE idempotency_key=%s FOR UPDATE",
        (command.idempotency_key.value,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise RuntimeError("case_import_command_claim_missing")
    matches = (
        str(row["command_family"]) == _COMMAND_FAMILY
        and str(row["aggregate_identity"]) == command.intent.case_no
        and str(row["command_fingerprint"]) == fingerprint.value
    )
    return CaseImportClaimState.MATCHED if matches else CaseImportClaimState.MISMATCH


def _stored_receipt(row):
    receipt = CaseImportReceipt(
        str(row["case_no"]),
        int(row["client_id"]),
        int(row["order_version"]),
        int(row["client_finance_version"]),
        int(row["payroll_version"]),
        int(row["scheduling_version"]),
        int(row["scheduling_generation"]),
        int(row["import_event_id"]),
        None if row["bootstrap_event_id"] is None else int(row["bootstrap_event_id"]),
        PreviewFingerprint(str(row["source_fingerprint"])),
        PreviewFingerprint(str(row["preview_fingerprint"])),
        None if row["provisional_registration_id"] is None else int(row["provisional_registration_id"]),
        None if row["provisional_case_issue_event_id"] is None else int(row["provisional_case_issue_event_id"]),
    )
    if _json_object(row["result_snapshot"]) != _receipt_payload(receipt):
        raise RuntimeError("case_import_receipt_corrupt")
    return StoredCaseImportReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


def _receipt_payload(receipt):
    return {
        "bootstrap_event_id": receipt.bootstrap_event_id,
        "case_no": receipt.case_no,
        "client_finance_version": receipt.client_finance_version,
        "client_id": receipt.client_id,
        "import_event_id": receipt.import_event_id,
        "order_version": receipt.order_version,
        "payroll_version": receipt.payroll_version,
        "scheduling_generation": receipt.scheduling_generation,
        "scheduling_version": receipt.scheduling_version,
        "provisional_registration_id": receipt.provisional_registration_id,
        "provisional_case_issue_event_id": receipt.provisional_case_issue_event_id,
    }


def _source_snapshot(candidate):
    order = candidate.order
    snapshot = {
        "case_no": candidate.case_no,
        "client_attributes": {
            item.name: _json_value(item.value)
            for item in candidate.client_attributes
        },
        "order": None if order is None else {
            "planned_end_date": order.planned_end_date.isoformat(),
            "planned_start_date": order.planned_start_date.isoformat(),
            "service_days": order.service_days,
            "service_end_day_offset": order.service_end_day_offset,
            "service_end_time": order.service_end_time.isoformat(),
            "service_hours_per_day": order.service_hours_per_day,
            "requires_cooking": order.requires_cooking,
            "service_start_time": order.service_start_time.isoformat(),
        },
    }
    if candidate.partial_service_time is not None:
        terms = candidate.partial_service_time
        snapshot["partial_service_time"] = {
            "service_hours_per_day": terms.service_hours_per_day,
            "service_start_time": terms.service_start_time.isoformat(),
            "service_end_time": terms.service_end_time.isoformat(),
            "service_end_day_offset": terms.service_end_day_offset,
        }
    return snapshot


def _client_attribute(intent, name):
    return next(item.value for item in intent.client_attributes if item.name == name)


def _json_value(value):
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    return value


def _canonical_json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _json_object(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    return parsed if isinstance(parsed, Mapping) else {}


def _integer_ntd(value):
    integer = int(value)
    if integer != value:
        raise ValueError("non_integer_payroll_input")
    return integer


_CLAIM_INSERT_SQL = (
    "INSERT IGNORE INTO application_command_claims "
    "(idempotency_key,command_family,aggregate_identity,"
    "command_fingerprint,correlation_id) VALUES (%s,%s,%s,%s,%s)"
)
_ORDER_INSERT_SQL = (
    "INSERT INTO orders "
    "(case_no,client_id,status,lifecycle_version,service_days,"
    "service_hours_per_day,start_date,end_date,service_start_time,"
    "service_end_time,service_end_day_offset,requires_cooking) "
    "VALUES (%s,%s,'洽談中',0,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_IMPORT_EVENT_INSERT_SQL = (
    "INSERT INTO case_import_events "
    "(case_no,client_id,bootstrap_event_id,source_fingerprint,"
    "candidate_fingerprint,source_snapshot,idempotency_key,actor,reason,"
    "correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,source_fingerprint,preview_fingerprint,"
    "case_no,client_id,import_event_id,bootstrap_event_id,order_version,"
    "client_finance_version,payroll_version,scheduling_version,"
    "scheduling_generation,provisional_registration_id,provisional_case_issue_event_id,result_snapshot FROM case_import_receipts "
    "WHERE idempotency_key=%s FOR UPDATE"
)
_RECEIPT_INSERT_SQL = (
    "INSERT INTO case_import_receipts "
    "(idempotency_key,command_fingerprint,source_fingerprint,"
    "preview_fingerprint,case_no,client_id,import_event_id,"
    "bootstrap_event_id,order_version,client_finance_version,"
    "payroll_version,scheduling_version,scheduling_generation,provisional_registration_id,"
    "provisional_case_issue_event_id,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_PROVISIONAL_ISSUE_EVENT_INSERT_SQL = (
    "INSERT INTO provisional_registration_case_issue_events "
    "(registration_id,case_no,client_id,beclass_record_id,case_import_event_id,idempotency_key,actor,correlation_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
)

__all__ = ["CaseImportMySqlUnitOfWork", "MySqlCaseImportRepository"]
