"""Formal staff onboarding writes and the durable completion receipt."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pymysql.err import IntegrityError

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import (
    LineDeliveryRequest,
    LineMessageKind,
    LineRecipient,
    LineRecipientType,
)
from domains.line.identities import LineUserId
from domains.line.identity_binding import (
    LineBindingSubjectType,
    LineIdentityBindingStatus,
    LineIdentityClaim,
)
from domains.scheduling.staff_matching_preferences import (
    IntegerRangePreference,
    IntegerSetPreference,
    PreferenceValue,
)
from domains.staff.case_preference_manual import (
    RELATION_SPECS,
    canonical_service_period,
)
from domains.staff.onboarding_application import (
    StaffOnboardingApplication,
    StaffOnboardingPreferences,
)
from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from infrastructure.mysql.line_unit_of_work import ManagedLineMySqlUnitOfWork
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.staff_matching_preference_repository import (
    MySqlStaffMatchingPreferenceRepository,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.line.delivery_contracts import LineDeliveryCommandOutcome
from subsystems.line.rich_menu_binding import schedule_resolved_identity_menu
from subsystems.staff.onboarding_application_workflow import StaffApprovalConflict

_FAMILY = "staff_onboarding_approval/v1"
_SUBJECT = LineBindingSubjectType.STAFF
_ACTIVE = {
    LineIdentityBindingStatus.PENDING_REVIEW,
    LineIdentityBindingStatus.BOUND,
    LineIdentityBindingStatus.REVOCATION_PENDING,
}
_CONFLICTS = {
    "uq_staff_union_no": "staff_application_union_no_conflict",
    "identity_card": "staff_application_identity_conflict",
    "uq_staff_bank_accounts_account_no": "staff_application_account_conflict",
}


class MySqlStaffOnboardingApplicationRepository:
    def __init__(self, connection_factory: Callable[[], Any] = get_connection) -> None:
        self._connection_factory = connection_factory

    def is_staff_bound(self, line_user_id: str) -> bool:
        unit = ManagedLineMySqlUnitOfWork(self._connection_factory())
        snapshot = None
        with unit:
            snapshot = unit.identities.get(LineUserId(line_user_id), _SUBJECT)
        return snapshot is not None and snapshot.status in _ACTIVE

    def union_no_available(self, union_no: str) -> bool:
        connection = self._connection_factory()
        available = False
        with ManagedLineMySqlUnitOfWork(connection), connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM staff WHERE union_no=%s LIMIT 1", (union_no,))
            available = cursor.fetchone() is None
        return available

    def suggest_union_no(self) -> str | None:
        connection = self._connection_factory()
        maximum = None
        with ManagedLineMySqlUnitOfWork(connection), connection.cursor() as cursor:
            cursor.execute(
                "SELECT MAX(CAST(SUBSTRING(union_no,2) AS UNSIGNED)) AS suffix "
                "FROM staff WHERE REGEXP_LIKE(union_no,'^E[0-9]{1,9}$','c')",
            )
            maximum = cursor.fetchone()["suffix"]
        candidate = int(maximum or 0) + 1
        return f"E{candidate:03d}" if candidate <= 999_999_999 else None

    def completed_approval(self, application_id: str, claim_id: str) -> str | None:
        connection = self._connection_factory()
        row = None
        with ManagedLineMySqlUnitOfWork(connection), connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_fingerprint, result_snapshot FROM admin_command_receipts "
                "WHERE command_family=%s AND idempotency_key=%s",
                (_FAMILY, f"staff-onboarding:{application_id}"),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        result = row["result_snapshot"]
        union_no = str((json.loads(result) if isinstance(result, str) else result)["union_no"])
        fingerprint = fingerprint_payload({"claim_id": claim_id, "union_no": union_no}).value
        if row["request_fingerprint"] != fingerprint:
            return None
        return union_no

    def approve(
        self,
        application_id: str,
        claim_id: str,
        line_user_id: str,
        union_no: str,
        application: StaffOnboardingApplication,
        actor: str,
        correlation_id: str,
    ) -> str:
        key = f"staff-onboarding:{application_id}"
        fingerprint = fingerprint_payload({"claim_id": claim_id, "union_no": union_no}).value
        user = LineUserId(line_user_id)
        correlation = CorrelationId(correlation_id)
        connection = self._connection_factory()
        unit = ManagedLineMySqlUnitOfWork(connection)
        with unit:
            _lock_approval(connection, key, application_id, fingerprint, correlation.value)
            receipts = AdminCommandRepository(connection)
            saved = receipts.load_receipt(_FAMILY, key)
            if saved is not None:
                if saved["request_fingerprint"] != fingerprint:
                    raise StaffApprovalConflict("staff_application_approval_conflict")
                result = saved["result_snapshot"]
                return str((json.loads(result) if isinstance(result, str) else result)["union_no"])

            unit.platform_users.ensure_verified_user(user)
            current = unit.identities.get(user, _SUBJECT)
            if current is not None and current.status in _ACTIVE:
                raise StaffApprovalConflict("staff_application_already_bound")
            if any(item.subject_type != _SUBJECT and item.status in _ACTIVE
                   for item in unit.identities.list_by_user(user, lock=True)):
                raise StaffApprovalConflict("staff_application_line_role_conflict")
            staff_id = _create_staff(connection, union_no, application)
            _save_preferences(connection, staff_id, application.preferences, actor)
            claim = LineIdentityClaim(user, _SUBJECT, str(staff_id))
            if current is not None and current.status is LineIdentityBindingStatus.REVOKED:
                current = unit.identities.save_claim(claim, current.version)
            try:
                unit.staff.bind_staff(str(staff_id), user, None)
            except RuntimeError as error:
                if str(error) == "line_identity_already_used_by_staff":
                    raise StaffApprovalConflict("staff_application_already_bound") from None
                raise
            unit.identities.bind(
                claim, current.version if current is not None else ExpectedVersion(0),
                actor, IdempotencyKey(f"{key}:bind"), correlation.value,
            )
            schedule_resolved_identity_menu(unit, user)
            delivery = unit.delivery_tasks.enqueue(LineDeliveryRequest(
                LineRecipient(LineRecipientType.USER, user), LineMessageKind.TEXT,
                canonical_line_payload_json({"type": "text", "text": "您的月嫂申請已核准，並已完成 LINE 帳號綁定。"}),
                datetime.now(UTC), IdempotencyKey(f"{key}:approved"), correlation,
                "staff_onboarding_application", application_id,
            ))
            if delivery.outcome is not LineDeliveryCommandOutcome.CREATED:
                raise RuntimeError("staff_application_approval_delivery_conflict")
            receipts.save_receipt(_FAMILY, key, fingerprint, fingerprint, actor, "核准新月嫂申請",
                                  {"staff_id": staff_id, "union_no": union_no})
            unit.commit()
        return union_no


def _duplicate(error: IntegrityError) -> bool:
    return bool(error.args) and error.args[0] == 1062


def _lock_approval(connection, key: str, application_id: str, fingerprint: str, correlation: str) -> None:
    with connection.cursor() as cursor:
        try:
            cursor.execute(
                "INSERT INTO application_command_claims "
                "(idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) "
                "VALUES (%s,%s,%s,%s,%s)", (key, _FAMILY, application_id, fingerprint, correlation),
            )
        except IntegrityError as error:
            if not _duplicate(error):
                raise
            cursor.execute(
                "SELECT command_fingerprint FROM application_command_claims "
                "WHERE idempotency_key=%s FOR UPDATE", (key,),
            )
            row = cursor.fetchone()
            if row is None or row["command_fingerprint"] != fingerprint:
                raise StaffApprovalConflict("staff_application_approval_conflict") from None


def _create_staff(connection, union_no: str, application: StaffOnboardingApplication) -> int:
    p, b = application.profile, application.bank
    prefs = application.preferences
    notes = prefs.notes
    if prefs.preferred_start_times and not prefs.service_hours:
        start_note = "偏好開始時間：" + "、".join(prefs.preferred_start_times)
        notes = "\n".join(filter(None, (start_note, notes)))
    with connection.cursor() as cursor:
        for query, value, code in (
            ("SELECT id FROM staff WHERE union_no=%s", union_no, "staff_application_union_no_conflict"),
            ("SELECT id FROM staff WHERE identity_card=%s", p.identity_card, "staff_application_identity_conflict"),
            ("SELECT id FROM staff_bank_accounts WHERE account_no=%s", b.account_no, "staff_application_account_conflict"),
        ):
            cursor.execute(query, (value,))
            if cursor.fetchone() is not None:
                raise StaffApprovalConflict(code)
        try:
            cursor.execute(
                "INSERT INTO staff (union_no,name,identity_card,birthday,phone,tel,tel_ext,email,city,zip_code,"
                "address,education,emergency_contact_name,emergency_contact_phone,admin_notes,care_babies,"
                "status,registered_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',UTC_TIMESTAMP())",
                (union_no, p.name, p.identity_card, p.birthday, p.phone, p.tel, p.tel_ext, p.email, p.city, p.zip_code,
                 p.address, p.education, p.emergency_contact_name, p.emergency_contact_phone, notes,
                 2 if "雙胞胎" in prefs.baby_types else 1),
            )
            staff_id = int(cursor.lastrowid)
            cursor.execute(
                "INSERT INTO staff_bank_accounts "
                "(staff_id,bank_code,branch_code,account_no,is_primary,is_active) VALUES (%s,%s,%s,%s,1,1)",
                (staff_id, b.bank_code, b.branch_code, b.account_no),
            )
        except IntegrityError as error:
            # The pre-checks are advisory. Unique keys arbitrate concurrent ownership.
            if _duplicate(error):
                for constraint, code in _CONFLICTS.items():
                    if constraint in str(error.args[1]):
                        raise StaffApprovalConflict(code) from None
            raise
    return staff_id


def _service_periods(preferences: StaffOnboardingPreferences) -> tuple[str, ...]:
    if not preferences.preferred_start_times:
        return tuple(f"{hours}小時" for hours in preferences.service_hours)
    periods = []
    for hours in preferences.service_hours:
        for start in preferences.preferred_start_times:
            hh, mm = map(int, start.split(":"))
            day, minute = divmod(hh * 60 + mm + hours * 60 + (30 if hours == 8 else 0), 1440)
            periods.append(canonical_service_period(hours, start, f"{minute // 60:02d}:{minute % 60:02d}", day))
    return tuple(periods)


def _save_preferences(connection, staff_id: int, preferences: StaffOnboardingPreferences, actor: str) -> None:
    choices = {
        "service_regions": preferences.service_regions,
        "service_periods": _service_periods(preferences),
        "holiday_availability": preferences.holiday_availability,
        "rest_schedule": preferences.rest_schedule,
        "baby_types": preferences.baby_types,
    }
    with connection.cursor() as cursor:
        for key, (table, column, _) in RELATION_SPECS.items():
            values = choices.get(key, ())
            if values:
                cursor.executemany(f"INSERT INTO {table} (staff_id,{column}) VALUES (%s,%s)",
                                   [(staff_id, value) for value in dict.fromkeys(values)])
        if preferences.transportation:
            cursor.executemany("INSERT INTO staff_transportation (staff_id,vehicle_type) VALUES (%s,%s)",
                               [(staff_id, value) for value in dict.fromkeys(preferences.transportation)])
    matching: dict[str, PreferenceValue] = {}
    if preferences.min_days is not None and preferences.max_days is not None:
        matching["preferred_service_days"] = IntegerRangePreference(preferences.min_days, preferences.max_days)
    if preferences.service_hours:
        matching["daily_service_hours"] = IntegerSetPreference(tuple(sorted(set(preferences.service_hours))))
    MySqlStaffMatchingPreferenceRepository(connection).save_profile(staff_id, matching, 1, actor)
