"""
File: matching_notification_repository.py
Description: 持久化媒合通知、互動與回覆，拒絕退休人員的新派送與回覆。
"""

from __future__ import annotations

from infrastructure.mysql.effective_case_service_rate import BIRTH_COUNT_JOINS, BIRTH_COUNT_SQL

import json
from hashlib import sha256
from datetime import datetime, date, timedelta
from typing import Any, Mapping

from domains.line.delivery import LineDeliveryStatus
from domains.line.identities import LineDeliveryTaskId, LineUserId
from domains.scheduling.matching_communication import (
    CaregiverWillingness,
    CustomerMatchingDecision,
    MatchingCommunicationConflictError,
    MatchingDecisionNotReadyError,
    MatchingNotificationKind,
    MatchingPlanReference,
    MatchingResponseSource,
)
from infrastructure.mysql.line_repository_support import database_utc, aware_utc
from infrastructure.mysql.replacement_matching_query import candidate_matching_blocker
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import IdempotencyKey
from subsystems.line.signing_reminder_dismissal import SIGNING_REMINDER, SIGNING_REMINDER_DISMISSED
from subsystems.scheduling.matching_notification_contracts import (
    CustomerRecommendationFollowup,
    CustomerAcceptanceFailure,
    ManualCustomerProfilesEvidence,
    ManualCustomerProfilesReceipt,
    ManualMatchingConfirmationMethod,
    MatchingContactState,
    MatchingNotificationProjectionStatus,
    MatchingNotificationResult,
    MatchingResponseResult,
    MatchingSegmentContact,
)
from infrastructure.mysql.order_information_repository import MySqlOrderInformationRepository
from infrastructure.mysql.special_leave_read_model import load_special_leave_reminders
from subsystems.scheduling.proposed_weekly_service_projection import (
    ProposedServiceSegment,
    matching_service_date_bounds,
    project_proposed_weekly_service,
)


class MySqlMatchingNotificationRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._locked_waiting_staff: dict[str, tuple[int, ...]] = {}

    def retire_for_controlled_reopen(
        self,
        case_no: str,
        *,
        actor_id: str,
        cancellation_event_id: int,
        reopen_event_id: int,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, communication_version FROM caregiver_matching_plans "
                "WHERE case_no=%s AND is_active=1 AND status IN ('draft','proposed','accepted') "
                "ORDER BY id FOR UPDATE",
                (case_no,),
            )
            for plan in cursor.fetchall():
                plan_id = int(plan["id"])
                prior_version = int(plan["communication_version"])
                cursor.execute(
                    "UPDATE matching_line_interactions SET interaction_status='revoked' "
                    "WHERE plan_id=%s AND interaction_status='active'",
                    (plan_id,),
                )
                cursor.execute(
                    "UPDATE caregiver_matching_plans "
                    "SET status='superseded', is_active=NULL, communication_version=communication_version+1 "
                    "WHERE id=%s AND case_no=%s AND is_active=1 AND communication_version=%s",
                    (plan_id, case_no, prior_version),
                )
                if cursor.rowcount != 1:
                    raise MatchingCommunicationConflictError("matching plan version is stale")
                cursor.execute(
                    "INSERT INTO caregiver_matching_plan_events "
                    "(plan_id, segment_id, event_type, event_key, actor, payload) "
                    "VALUES (%s,NULL,'plan_cancelled',%s,%s,%s)",
                    (
                        plan_id,
                        f"reopen-recommendation:{reopen_event_id}:{plan_id}",
                        actor_id,
                        json.dumps({
                            "source": "controlled_reopen",
                            "cancellation_event_id": cancellation_event_id,
                            "reopen_event_id": reopen_event_id,
                            "prior_communication_version": prior_version,
                        }),
                    ),
                )

    def get_contact_state(
        self,
        case_no: str,
        plan_id: int,
        *,
        lock: bool = False,
        include_acceptance_failure: bool = False,
    ) -> MatchingContactState | None:
        if lock:
            from subsystems.scheduling.availability_lock_acquisition_workflow import lock_current_matching_staff
            self._locked_waiting_staff[case_no] = lock_current_matching_staff(self._connection, case_no)
        with self._connection.cursor() as cursor:
            plan = self._plan_row(cursor, case_no, plan_id, lock)
            if plan is None:
                return None
            segments = self._segment_rows(cursor, plan_id)
            responses = self._latest_responses(cursor, plan_id)
            deliveries = self._latest_deliveries(cursor, plan_id)
            manual_profiles = self._manual_profile_events(cursor, plan_id)
            history = None
            if plan.get("plan_version", 0) > 1:
                from infrastructure.mysql.precontract_matching_plan_sync import read_prior_matching_confirmation
                history = read_prior_matching_confirmation(cursor, case_no, plan_id, lock=lock)
            plan["matching_blocker"] = candidate_matching_blocker(cursor, case_no)
            plan["replacement_matching_open"] = plan["order_status"] == "訂單成立" and plan["matching_blocker"] is None
            failure = None
            if (include_acceptance_failure and not lock and plan["is_active"] and plan["status"] == "proposed"
                and plan.get("client_line_user_id") and any(
                    row["notification_kind"] == "customer_profiles" and row["segment_id"] is None
                    for row in deliveries
                )
                and _response_map(responses).get((None, "customer_decision"), "pending") in ("pending", "contact_requested")):
                failure = _latest_customer_acceptance_failure(cursor, plan_id, plan["client_line_user_id"])
        return _contact_state(plan, segments, responses, deliveries, manual_profiles, history, failure)

    def get_manual_customer_profiles_result(
        self,
        key: IdempotencyKey,
        fingerprint: str,
    ) -> ManualCustomerProfilesReceipt | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_MANUAL_PROFILE_BY_KEY_SQL, (key.value,))
            rows = tuple(dict(row) for row in (cursor.fetchall() or ()))
            if not rows:
                return None
            plan_id = int(rows[0]["plan_id"])
            segments = self._segment_rows(cursor, plan_id)
        evidence = _manual_profile_evidence(rows, segments, required=True)
        if evidence.preview_fingerprint.value != fingerprint:
            raise MatchingCommunicationConflictError(
                "manual customer profiles idempotency key has a different payload"
            )
        plan = MatchingPlanReference(
            str(rows[0]["case_no"]),
            plan_id,
            int(rows[0]["communication_version"]),
        )
        return ManualCustomerProfilesReceipt(plan, evidence, replayed=True)

    def append_manual_customer_profiles(
        self,
        *,
        plan: MatchingPlanReference,
        segment_ids: tuple[int, ...],
        confirmation_method: ManualMatchingConfirmationMethod,
        reason: str,
        actor_id: str,
        idempotency_key: IdempotencyKey,
        fingerprint: str,
    ) -> ManualCustomerProfilesEvidence:
        payload = {
            "delivery_status": "manually_confirmed",
            "confirmation_method": confirmation_method.value,
            "reason": reason,
            "actor_id": actor_id,
            "idempotency_key": idempotency_key.value,
            "preview_fingerprint": fingerprint,
        }
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        event_ids: list[int] = []
        with self._connection.cursor() as cursor:
            for segment_id in segment_ids:
                event_key = "manual-profile:" + sha256(
                    f"{idempotency_key.value}:{segment_id}".encode("utf-8")
                ).hexdigest()
                cursor.execute(
                    _INSERT_MANUAL_PROFILE_SQL,
                    (plan.plan_id, segment_id, event_key, actor_id, payload_json),
                )
                event_ids.append(int(cursor.lastrowid))
        return ManualCustomerProfilesEvidence(
            tuple(event_ids),
            confirmation_method,
            reason,
            actor_id,
            idempotency_key,
            PreviewFingerprint(fingerprint),
        )

    def get_intent_result(
        self,
        key: IdempotencyKey,
        fingerprint: str,
        *,
        lock: bool = False,
    ) -> MatchingNotificationResult | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_INTENT_BY_KEY_SQL + (" FOR UPDATE" if lock else ""), (key.value,))
            row = cursor.fetchone()
        if not isinstance(row, Mapping):
            return None
        if str(row["payload_fingerprint"]) != fingerprint:
            raise MatchingCommunicationConflictError(
                "matching notification idempotency key has a different payload"
            )
        return _notification_result(row)

    def append_notification_intent(
        self,
        *,
        plan: MatchingPlanReference,
        segment_id: int | None,
        kind: MatchingNotificationKind,
        recipient: LineUserId,
        payload_snapshot: Mapping[str, object],
        idempotency_key: IdempotencyKey,
        fingerprint: str,
        actor_id: str,
    ) -> int:
        payload_json = json.dumps(payload_snapshot, ensure_ascii=False, sort_keys=True)
        with self._connection.cursor() as cursor:
            cursor.execute(
                _INSERT_INTENT_SQL,
                (
                    plan.plan_id,
                    segment_id,
                    kind.value,
                    recipient.value,
                    payload_json,
                    idempotency_key.value,
                    fingerprint,
                    actor_id,
                ),
            )
            return int(cursor.lastrowid)

    def project_intent(
        self,
        intent_id: int,
        delivery_task_id: LineDeliveryTaskId,
        projected_at: datetime,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _PROJECT_INTENT_SQL,
                (delivery_task_id.value, database_utc(projected_at), intent_id),
            )
            if cursor.rowcount != 1:
                raise MatchingCommunicationConflictError("matching intent was already projected")

    def open_interaction(
        self,
        *,
        token_hash: str,
        plan_id: int,
        segment_id: int | None,
        action_scope: str,
        recipient: LineUserId,
        expires_at: datetime,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _INSERT_INTERACTION_SQL,
                (
                    token_hash,
                    plan_id,
                    segment_id,
                    action_scope,
                    recipient.value,
                    database_utc(expires_at),
                ),
            )

    def revoke_customer_interactions(self, plan_id: int) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE matching_line_interactions SET interaction_status='revoked' "
                "WHERE plan_id=%s AND action_scope='customer_decision' AND interaction_status<>'revoked'",
                (plan_id,),
            )

    def customer_confirmation_delivery_is_current(self, intent_id: str) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT i.recipient_line_user_id, p.case_no, i.plan_id, "
                "JSON_UNQUOTE(JSON_EXTRACT(i.payload_snapshot,'$.confirmation_reference')) AS reference "
                "FROM matching_notification_intents i JOIN caregiver_matching_plans p ON p.id=i.plan_id "
                "WHERE i.id=%s AND JSON_UNQUOTE(JSON_EXTRACT(i.payload_snapshot,'$.package_type'))='customer_confirmation'",
                (intent_id,),
            )
            intent = cursor.fetchone()
        if not intent:
            return True
        state = self.get_contact_state(intent["case_no"], int(intent["plan_id"]))
        if state is None or not state.plan_is_active or state.plan_status != "proposed" or not state.all_willing:
            return False
        if state.customer_line_user_id is None or state.customer_line_user_id.value != intent["recipient_line_user_id"]:
            return False
        if not intent["reference"]:
            return False
        interaction = self.interaction(intent["reference"], lock=False)
        return interaction is not None and interaction["interaction_status"] == "active"

    def interaction(self, token_hash: str, *, lock: bool = True) -> Mapping[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_INTERACTION_BY_TOKEN_SQL + (" FOR UPDATE" if lock else ""), (token_hash,))
            row = cursor.fetchone()
        return dict(row) if isinstance(row, Mapping) else None

    def customer_confirmation_snapshot(self, plan_id, reference, recipient):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT i.payload_snapshot FROM matching_notification_intents i "
                "JOIN line_delivery_tasks t ON t.id=i.delivery_task_id "
                "WHERE i.plan_id=%s AND i.notification_kind='customer_profiles' "
                "AND i.recipient_line_user_id=%s "
                "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(i.payload_snapshot,'$.confirmation_reference')), "
                "JSON_UNQUOTE(JSON_EXTRACT(i.payload_snapshot,'$.resume_reference')), "
                "JSON_UNQUOTE(JSON_EXTRACT(i.payload_snapshot,'$.staff_web_reference')))=%s",
                (plan_id, recipient.value, reference),
            )
            row = cursor.fetchone()
        if not isinstance(row, Mapping):
            return None
        snapshot = row["payload_snapshot"]
        return json.loads(snapshot) if isinstance(snapshot, str) else snapshot

    def append_response(
        self,
        *,
        plan: MatchingPlanReference,
        segment_id: int | None,
        response_type: str,
        response_value: str,
        source: MatchingResponseSource,
        actor_id: str,
        line_user_id: LineUserId | None,
        reason: str | None,
        idempotency_key: IdempotencyKey,
        fingerprint: str,
        occurred_at: datetime,
        token_hash: str | None = None,
    ) -> MatchingResponseResult:
        existing = self._existing_response(idempotency_key, fingerprint)
        if existing is not None:
            return existing
        if response_type == 'caregiver_willingness' and source is MatchingResponseSource.ADMIN:
            with self._connection.cursor() as cursor:
                cursor.execute('SELECT assignment.id FROM case_staff_assignments assignment '
                               'JOIN scheduling_aggregates aggregate ON aggregate.case_no=assignment.case_no '
                               'AND aggregate.effective_generation_id=assignment.generation_id '
                               'WHERE assignment.case_no=%s LIMIT 1 FOR UPDATE', (plan.case_no,))
                if cursor.fetchone() is not None:
                    raise MatchingDecisionNotReadyError('recommendation_has_assignment')
        self._advance_version(plan)
        event_id = self._insert_response(
            plan,
            segment_id,
            response_type,
            response_value,
            source,
            actor_id,
            line_user_id,
            reason,
            idempotency_key,
            fingerprint,
            occurred_at,
        )
        if response_type == 'caregiver_willingness' and source is MatchingResponseSource.ADMIN:
            self._append_candidate_notice(plan, segment_id, response_value, actor_id, reason, event_id, occurred_at)
        if token_hash is not None:
            self._consume_interaction(token_hash, line_user_id, occurred_at)
        if response_type == 'customer_decision' and response_value == 'accepted':
            from subsystems.scheduling.availability_lock_acquisition_workflow import reserve_confirmed_matching_plan
            reserve_confirmed_matching_plan(self._connection, plan.case_no, actor_id, self._locked_waiting_staff.get(plan.case_no, ()))
        return MatchingResponseResult(
            event_id,
            MatchingPlanReference(plan.case_no, plan.plan_id, plan.version + 1),
            source,
            caregiver_willingness=(
                CaregiverWillingness(response_value)
                if response_type == "caregiver_willingness" else None
            ),
            customer_decision=(
                CustomerMatchingDecision(response_value)
                if response_type == "customer_decision" else None
            ),
            segment_id=segment_id,
            idempotency_key=idempotency_key,
        )

    def _append_candidate_notice(self, plan, segment_id, willingness, actor_id, reason, response_event_id, occurred_at):
        """Keep a notified consent change in both current views, within the caller's single UoW."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                'SELECT entry.id,entry.pool_id FROM caregiver_candidate_contact_entries entry '
                'JOIN caregiver_candidate_contact_pools pool ON pool.id=entry.pool_id '
                'JOIN caregiver_matching_plan_segments segment ON segment.staff_id=entry.staff_id '
                'WHERE pool.case_no=%s AND segment.plan_id=%s AND segment.id=%s '
                "AND entry.active_marker=1 AND entry.status='active' "
                'AND entry.service_start_date<=segment.assigned_start_date '
                'AND entry.service_end_date>=segment.assigned_end_date ORDER BY entry.id FOR UPDATE',
                (plan.case_no, plan.plan_id, segment_id),
            )
            entries = tuple(cursor.fetchall() or ())
            payload = json.dumps({'willingness': willingness, 'reason': reason, 'source': 'admin',
                                  'formal_plan_id': plan.plan_id, 'formal_segment_id': segment_id,
                                  'formal_response_event_id': response_event_id}, ensure_ascii=False, sort_keys=True)
            for entry in entries:
                cursor.execute(
                    'INSERT INTO caregiver_candidate_contact_events '
                    '(pool_id,candidate_id,event_type,event_key,actor,payload,occurred_at) '
                    "VALUES (%s,%s,'willingness_changed',%s,%s,%s,%s)",
                    (entry['pool_id'], entry['id'], f"matching-notice:{response_event_id}:{entry['id']}", actor_id, payload, database_utc(occurred_at)),
                )

    def get_response_result(
        self, idempotency_key: IdempotencyKey, fingerprint: str,
    ) -> MatchingResponseResult | None:
        return self._existing_response(idempotency_key, fingerprint)

    def caregiver_card_facts(
        self, plan_id: int, segment_id: int, *, include_salary_trial: bool,
    ) -> dict[str, object]:
        with self._connection.cursor() as cursor:
            cursor.execute(_CAREGIVER_CARD_FACTS_SQL, (plan_id, segment_id))
            row = cursor.fetchone()
        if not isinstance(row, Mapping):
            raise LookupError("matching segment not found")
        facts = dict(row)
        if include_salary_trial:
            trial = MySqlOrderInformationRepository(self._connection).preview_caregiver_segment_trial(
                str(facts["case_no"]), plan_id, segment_id,
            )
            facts.update(trial)
        return facts

    def customer_profile_facts(self, plan_id: int) -> tuple[dict[str, object], ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(_CUSTOMER_PROFILE_FACTS_SQL, (plan_id,))
            rows = cursor.fetchall() or ()
        return tuple(_profile_row(row) for row in rows)

    def customer_confirmation_package(
        self, case_no: str, plan_id: int,
    ) -> dict[str, object]:
        """Compose all Stage 5 facts before a delivery intent can be written."""
        return self._load_customer_confirmation_core(
            case_no, plan_id, for_update=True, collect_blockers=False,
        )

    def _customer_confirmation_bank_account(self, case_no):
        from subsystems.line.service_start_messages import resolve_case_bank_account_info

        with self._connection.cursor() as cursor:
            return resolve_case_bank_account_info(cursor, case_no)

    def case_weekly_service_preview(self, case_no: str, service_dates: tuple[date, ...] | None = None) -> dict[str, object]:
        from subsystems.scheduling.proposed_weekly_service_projection import project_order_weekly_service
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT case_no,pricing_override_event_id,service_days,service_hours_per_day,custom_rest_dates,COALESCE(actual_start_date,start_date) AS service_start_date FROM orders WHERE case_no=%s", (case_no,))
            order = cursor.fetchone()
            cursor.execute(
                "SELECT d.service_date FROM confirmed_service_date_versions v "
                "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
                "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal", (case_no,),
            )
            saved = frozenset(_date(item["service_date"]) for item in cursor.fetchall())
            if not isinstance(order, Mapping):
                raise ValueError("order_information_target_not_found")
            quotas = _weekly_service_quotas(cursor, order)
        dates = frozenset(service_dates) if service_dates is not None else saved
        hours = order.get("service_hours_per_day")
        if hours is None or float(hours) <= 0:
            raise ValueError("order_service_hours_invalid")
        service_start_date = _date(order["service_start_date"]) if order.get("service_start_date") else None
        rows = project_order_weekly_service(
            dates, float(hours), service_start_date=service_start_date,
            service_day_quotas=quotas,
        )
        if dates:
            rows = _attach_special_leave_text(rows, _special_leave_reminders(self._connection, ({
                "assigned_start_date": min(service_start_date, min(dates)) if service_start_date else min(dates),
                "assigned_end_date": max(dates),
                "custom_rest_dates": order.get("custom_rest_dates"),
            },)))
        warnings = []
        if not dates:
            warnings.append("請先試算並保存預計服務日期，才能寄送每週服務說明。")
        elif len(dates) != order.get("service_days"):
            warnings.append("預計服務日期與約定天數不同，請重新確認。")
        return {"case_no": case_no, "required_service_days": order.get("service_days"),
                "projected_service_days": len(dates), "date_basis": "draft" if service_dates is not None else "confirmed" if saved else "planned",
                "warnings": warnings, "rows": rows}

    def candidate_weekly_service_preview(
        self, case_no: str, candidate_id: int, service_dates: tuple[date, ...] | None = None,
    ) -> dict[str, object]:
        with self._connection.cursor() as cursor:
            cursor.execute(_CANDIDATE_WEEKLY_FACTS_SQL, (candidate_id, case_no))
            row = cursor.fetchone()
            cursor.execute(
                "SELECT d.service_date FROM confirmed_service_date_versions v "
                "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
                "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal", (case_no,),
            )
            confirmed_dates = frozenset(_date(item["service_date"]) for item in cursor.fetchall())
            if not isinstance(row, Mapping):
                raise LookupError("candidate contact not found")
            quotas = _weekly_service_quotas(cursor, row)
        segment = dict(row)
        selected_dates = confirmed_dates
        if service_dates is not None:
            selected_dates = frozenset(service_dates)
        if selected_dates:
            segment.update(assigned_start_date=min(_date(segment["assigned_start_date"]), min(selected_dates)),
                           assigned_end_date=max(selected_dates), service_dates=selected_dates)
        rows = _proposed_weekly_rows((segment,), service_day_quotas=quotas)
        if rows:
            rows = _attach_special_leave_text(rows, _special_leave_reminders(self._connection, (segment,)))
        return {
            "rows": rows, "required_service_days": row.get("service_days"),
            "projected_service_days": sum(item["weekly_work_days"] for item in rows),
            "date_basis": "draft" if service_dates is not None else "confirmed" if confirmed_dates else "planned",
            "staff_id": int(row["staff_id"]),
        }

    def customer_confirmation_preview(
        self, case_no: str, plan_id: int,
    ) -> dict[str, object]:
        """Read the same canonical Stage 5 sources without creating an intent."""
        core = self._load_customer_confirmation_core(
            case_no, plan_id, for_update=False, collect_blockers=True,
        )
        return {
            **{key: value for key, value in core.items() if key != "profiles"},
            "caregiver_web_profiles": core["profiles"],
        }

    def _load_customer_confirmation_core(
        self, case_no: str, plan_id: int, *, for_update: bool, collect_blockers: bool,
    ) -> dict[str, object]:
        """Share the factual package; only Preview may collect readiness blockers."""
        with self._connection.cursor() as cursor:
            cursor.execute(_CONFIRMATION_SCHEDULE_FACTS_SQL, (plan_id, case_no))
            segments = tuple(dict(row) for row in (cursor.fetchall() or ()))
            quotas = _weekly_service_quotas(cursor, segments[0]) if segments else ()
            cursor.execute(_CUSTOMER_PROFILE_FACTS_SQL, (plan_id,))
            profiles = tuple(_profile_row(row) for row in (cursor.fetchall() or ()))
        if not segments:
            raise LookupError("matching plan segments not found")

        blockers: list[str] = []
        if not 1 <= len(profiles) <= 4 or len(profiles) != len(segments):
            message = "正式推薦月嫂資料不完整，請重新讀取目前方案。"
            if not collect_blockers:
                raise MatchingDecisionNotReadyError(message)
            blockers.append(message)

        information = MySqlOrderInformationRepository(self._connection)
        info_1_ready = True
        info_1 = ()
        try:
            info_1 = information.preview_matching_plan_information(case_no, plan_id, 1, for_update=for_update)
        except (LookupError, ValueError):
            if not collect_blockers:
                raise
            info_1_ready = False
            blockers.append("訂單資訊－1 尚未就緒。")

        info_2_ready = True
        info_2 = ()
        try:
            info_2 = information.preview_matching_plan_information(case_no, plan_id, 2, for_update=for_update)
        except (LookupError, ValueError):
            if not collect_blockers:
                raise
            info_2_ready = False
            blockers.append("訂單資訊－2 尚未就緒。")

        weekly_row_count = 0
        weekly_ready = True
        weekly = ()
        service_period_start = service_period_end = None
        special_leave_reminders: tuple[str, ...] = ()
        try:
            weekly = _customer_confirmation_weekly_rows(segments, service_day_quotas=quotas)
            weekly_row_count = len(weekly)
            if weekly_row_count == 0:
                raise ValueError("weekly service projection is empty")
            start, end = matching_service_date_bounds(
                _json_dates(segments[0].get("service_dates")), segments[0]["service_days"],
            )
            service_period_start, service_period_end = start.isoformat(), end.isoformat()
            reminders = _special_leave_reminders(self._connection, segments)
            weekly = _attach_special_leave_text(weekly, reminders)
            special_leave_reminders = tuple(text for _day, text in reminders)
        except MatchingDecisionNotReadyError as error:
            if not collect_blockers:
                raise
            weekly_ready = False
            blockers.append(str(error))
        except (LookupError, TypeError, ValueError):
            if not collect_blockers:
                raise
            weekly_ready = False
            blockers.append("每周服務中說明尚未就緒。")

        result = {
            "order_information_1": info_1,
            "order_information_2": info_2,
            "weekly_service_rows": weekly,
            "profiles": profiles,
            "bank_account_info": self._customer_confirmation_bank_account(case_no),
        }
        if not collect_blockers:
            # Reproduce the historical natural-week projection solely to verify
            # previously sent snapshots, never to render a new card.
            result["legacy_weekly_service_rows"] = _attach_special_leave_text(
                _customer_confirmation_weekly_rows(segments, service_day_quotas=quotas, legacy=True),
                reminders,
            )
            return result
        return {
            **result,
            "order_information_1_ready": info_1_ready,
            "order_information_2_ready": info_2_ready,
            "weekly_service_ready": weekly_ready,
            "weekly_service_row_count": weekly_row_count,
            "service_period_start": service_period_start,
            "service_period_end": service_period_end,
            "estimated_installments": (
                information.contract_payment_preview(case_no) if info_1_ready else None
            ),
            "special_leave_reminders": special_leave_reminders,
            "blockers": tuple(dict.fromkeys(blockers)),
        }

    def customer_recommendation_followup_count(self, now: datetime) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total " + _CUSTOMER_FOLLOWUPS_SOURCE_SQL,
                           (database_utc(now - timedelta(days=7)),))
            return int(cursor.fetchone()["total"])

    def customer_recommendation_followups(self, now: datetime, *, limit: int = 100, offset: int = 0) -> tuple[CustomerRecommendationFollowup, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("customer_recommendation_followup_limit_invalid")
        if type(offset) is not int or offset < 0:
            raise ValueError("customer_recommendation_followup_offset_invalid")
        with self._connection.cursor() as cursor:
            cursor.execute(_CUSTOMER_FOLLOWUPS_SQL, (database_utc(now - timedelta(days=7)), limit, offset))
            rows = tuple(cursor.fetchall() or ())
        return tuple(CustomerRecommendationFollowup(
            case_no=str(row["case_no"]), plan_id=int(row["plan_id"]),
            status="awaiting_signing" if row["decision"] == "accepted" else "response_failed" if row["response_failure"] else "reply_reminder",
            reminder_due_at=(aware_utc(row["sent_at_utc"]) + timedelta(days=7)) if row.get("sent_at_utc") else None,
            ticket_id=None,
            failure_reason=None if row["decision"] == "accepted" else row["response_failure"],
            signing_reminder_occurrence=(row["signing_reminder_occurrence"] if row["decision"] == "accepted" else None),
            notification_occurrence=(f"{row['decision_event_id'] or ''}:"
                                     f"{row['response_failure_event_id'] or ''}:{row['sent_at_utc'] or ''}"),
        ) for row in rows)

    def lock_recommendation_plan(self, plan_id: int) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT p.id FROM caregiver_matching_plans p JOIN orders ON orders.case_no=p.case_no "
                "WHERE p.id=%s FOR UPDATE", (plan_id,),
            )
            cursor.fetchone()

    def current_signing_reminder(self, plan_id: int, occurrence: str) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 " + _CUSTOMER_FOLLOWUPS_SOURCE_SQL
                + " AND followup.plan_id=%s AND followup.signing_reminder_occurrence=%s AND followup.decision='accepted'",
                (None, plan_id, occurrence),
            )
            return cursor.fetchone() is not None

    def _plan_row(self, cursor, case_no, plan_id, lock):
        suffix = " FOR UPDATE" if lock else ""
        cursor.execute(_PLAN_SQL + suffix, (plan_id, case_no))
        row = cursor.fetchone()
        return dict(row) if isinstance(row, Mapping) else None

    def _segment_rows(self, cursor, plan_id):
        cursor.execute(_SEGMENTS_SQL, (plan_id,))
        return tuple(dict(row) for row in (cursor.fetchall() or ()))

    def _latest_responses(self, cursor, plan_id):
        cursor.execute(_RESPONSES_SQL, (plan_id,))
        return tuple(dict(row) for row in (cursor.fetchall() or ()))

    def _latest_deliveries(self, cursor, plan_id):
        cursor.execute(_DELIVERIES_SQL, (plan_id,))
        return tuple(dict(row) for row in (cursor.fetchall() or ()))

    def _manual_profile_events(self, cursor, plan_id):
        cursor.execute(_MANUAL_PROFILE_EVENTS_SQL, (plan_id,))
        return tuple(dict(row) for row in (cursor.fetchall() or ()))

    def _existing_response(self, key, fingerprint):
        with self._connection.cursor() as cursor:
            cursor.execute(_RESPONSE_BY_KEY_SQL, (key.value,))
            row = cursor.fetchone()
        if not isinstance(row, Mapping):
            return None
        if str(row["payload_fingerprint"]) != fingerprint:
            raise MatchingCommunicationConflictError(
                "matching response idempotency key has a different payload"
            )
        return _response_result(row)

    def _advance_version(self, plan):
        with self._connection.cursor() as cursor:
            cursor.execute(
                _ADVANCE_VERSION_SQL,
                (plan.plan_id, plan.case_no, plan.version),
            )
            if cursor.rowcount != 1:
                raise MatchingCommunicationConflictError("matching plan version is stale")

    # Response insertion is kept cohesive so the immutable fact matches one version advance.
    def _insert_response(self, plan, segment_id, response_type, response_value, source,
                         actor_id, line_user_id, reason, key, fingerprint, occurred_at):
        with self._connection.cursor() as cursor:
            cursor.execute(
                _INSERT_RESPONSE_SQL,
                (
                    plan.plan_id, segment_id, response_type, response_value,
                    source.value, actor_id,
                    line_user_id.value if line_user_id else None,
                    reason, key.value, fingerprint, database_utc(occurred_at),
                ),
            )
            return int(cursor.lastrowid)

    def _consume_interaction(self, token_hash, line_user_id, occurred_at):
        with self._connection.cursor() as cursor:
            cursor.execute(
                _CONSUME_INTERACTION_SQL,
                (
                    database_utc(occurred_at),
                    line_user_id.value if line_user_id else None,
                    token_hash,
                ),
            )
            if cursor.rowcount != 1:
                raise MatchingCommunicationConflictError("matching interaction is not active")


def _contact_state(plan, segments, responses, deliveries, manual_profiles=(), history=None, failure=None):
    response_map = _response_map(responses)
    delivery_map = _delivery_map(deliveries)
    confirmation_task_id = next(
        (
            row.get("delivery_task_id")
            for row in deliveries
            if row.get("segment_id") is None and row["notification_kind"] == "customer_profiles"
        ),
        None,
    )
    contact_segments = tuple(
        _segment_contact(row, response_map, delivery_map) for row in segments
    )
    reference = MatchingPlanReference(
        str(plan["case_no"]), int(plan["id"]), int(plan["communication_version"])
    )
    return MatchingContactState(
        reference,
        str(plan["status"]),
        bool(plan["is_active"]),
        str(plan["order_status"]),
        LineUserId(str(plan["client_line_user_id"])) if plan.get("client_line_user_id") else None,
        CustomerMatchingDecision(response_map.get((None, "customer_decision"), "pending")),
        delivery_map.get((None, "customer_profiles")),
        contact_segments,
        _manual_profile_evidence(manual_profiles, segments),
        bool(plan.get("replacement_matching_open", False)),
        plan.get("matching_blocker"),
        customer_confirmation_task_id=LineDeliveryTaskId(int(confirmation_task_id)) if confirmation_task_id is not None else None,
        prior_matching_confirmation=None if history is None else {key: value for key,value in history.items() if key not in {"responses","legacy_willingness_event_id"}},
        latest_customer_acceptance_failure=failure,
    )


def _manual_profile_evidence(rows, segments, *, required=False):
    if not rows:
        if required:
            raise MatchingCommunicationConflictError(
                "manual customer profiles receipt is incomplete"
            )
        return None
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        key = str(row.get("idempotency_key") or "")
        if key:
            groups.setdefault(key, []).append(row)
    expected_segments = {int(segment["segment_id"]) for segment in segments}
    for key, group in groups.items():
        actual_segments = {int(row["segment_id"]) for row in group}
        if actual_segments != expected_segments:
            continue
        first = group[0]
        fingerprint = str(first["preview_fingerprint"])
        method = str(first["confirmation_method"])
        reason = str(first["reason"])
        actor_id = str(first["actor_id"])
        if any(
            str(row["preview_fingerprint"]) != fingerprint
            or str(row["confirmation_method"]) != method
            or str(row["reason"]) != reason
            or str(row["actor_id"]) != actor_id
            for row in group
        ):
            raise MatchingCommunicationConflictError(
                "manual customer profiles evidence is inconsistent"
            )
        return ManualCustomerProfilesEvidence(
            tuple(sorted(int(row["id"]) for row in group)),
            ManualMatchingConfirmationMethod(method),
            reason,
            actor_id,
            IdempotencyKey(key),
            PreviewFingerprint(fingerprint),
        )
    if required:
        raise MatchingCommunicationConflictError(
            "manual customer profiles receipt is incomplete"
        )
    return None


def _segment_contact(row, responses, deliveries):
    segment_id = int(row["segment_id"])
    return MatchingSegmentContact(
        segment_id,
        int(row["segment_order"]),
        int(row["staff_id"]),
        str(row["staff_name"]),
        LineUserId(str(row["staff_line_user_id"])) if row.get("staff_line_user_id") else None,
        str(row["assigned_start_date"]),
        str(row["assigned_end_date"]),
        CaregiverWillingness(responses.get(
            (segment_id, "caregiver_willingness"),
            row.get("legacy_willingness") or row.get("candidate_willingness") or "pending",
        )),
        deliveries.get((segment_id, "caregiver_info_1")),
        deliveries.get((segment_id, "caregiver_info_2")),
        staff_union_no=row.get("staff_union_no"),
    )


def _response_map(rows):
    values = {}
    for row in rows:
        key = (row.get("segment_id"), str(row["response_type"]))
        values.setdefault(key, str(row["response_value"]))
    return values


def _delivery_map(rows):
    values = {}
    for row in rows:
        key = (row.get("segment_id"), str(row["notification_kind"]))
        values.setdefault(key, LineDeliveryStatus(str(row["processing_status"])))
    return values


def _notification_result(row):
    task_id = row.get("delivery_task_id")
    return MatchingNotificationResult(
        int(row["id"]),
        MatchingPlanReference(str(row["case_no"]), int(row["plan_id"]), int(row["communication_version"])),
        MatchingNotificationKind(str(row["notification_kind"])),
        MatchingNotificationProjectionStatus(str(row["projection_status"])),
        LineDeliveryTaskId(int(task_id)) if task_id is not None else None,
    )


def _response_result(row):
    response_type = str(row["response_type"])
    response_value = str(row["response_value"])
    return MatchingResponseResult(
        int(row["id"]),
        MatchingPlanReference(str(row["case_no"]), int(row["plan_id"]), int(row["communication_version"])),
        MatchingResponseSource(str(row["response_source"])),
        CaregiverWillingness(response_value) if response_type == "caregiver_willingness" else None,
        CustomerMatchingDecision(response_value) if response_type == "customer_decision" else None,
        segment_id=(int(row["segment_id"]) if row["segment_id"] is not None else None),
        idempotency_key=IdempotencyKey(str(row["idempotency_key"])),
    )


def _profile_row(row):
    value = dict(row)
    for field in ("service_regions", "special_skills"):
        raw = value.get(field)
        if isinstance(raw, str):
            value[field] = json.loads(raw)
    return value


def _current_resumes(segments, rows):
    expected = {int(segment["staff_id"]): str(segment["staff_name"]) for segment in segments}
    by_staff = {int(row["staff_id"]): row for row in rows if row.get("file_id")}
    result = []
    for staff_id, name in expected.items():
        row = by_staff.get(staff_id)
        if row is None:
            continue
        if str(row.get("mime_type")) != "application/pdf":
            continue
        result.append({
            "staff_id": staff_id, "staff_name": name,
            "file_id": str(row["file_id"]), "filename": str(row["filename"]),
            "version": int(row["version_number"]),
        })
    return tuple(result)


def _resume_previews(segments, rows):
    expected = {int(segment["staff_id"]): str(segment["staff_name"]) for segment in segments}
    by_staff = {int(row["staff_id"]): row for row in rows if row.get("file_id")}
    result = []
    blockers = []
    for staff_id, name in expected.items():
        row = by_staff.get(staff_id)
        if row is None:
            blocker = f"月嫂 {name} 未附履歷 PDF，請先上傳。"
            result.append({
                "staff_id": staff_id,
                "staff_name": name,
                "ready": False,
                "filename": None,
                "version": None,
                "blocker": blocker,
            })
            blockers.append(blocker)
            continue
        if str(row.get("mime_type")) != "application/pdf":
            blocker = f"月嫂 {name} 未附有效的履歷 PDF，請重新上傳。"
            result.append({
                "staff_id": staff_id,
                "staff_name": name,
                "ready": False,
                "filename": str(row["filename"]),
                "version": int(row["version_number"]),
                "blocker": blocker,
            })
            blockers.append(blocker)
            continue
        result.append({
            "staff_id": staff_id,
            "staff_name": name,
            "ready": True,
            "filename": str(row["filename"]),
            "version": int(row["version_number"]),
            "blocker": None,
        })
    return tuple(result), tuple(blockers)


def _special_leave_reminders(connection, segments):
    """List original special rest dates and national holidays in the scheduled interval."""
    if not segments:
        return ()
    start = min(_date(segment["assigned_start_date"]) for segment in segments)
    end = max(_date(segment["assigned_end_date"]) for segment in segments)
    return load_special_leave_reminders(
        connection, start, end, _json_dates(segments[0].get("custom_rest_dates")),
    )


def _attach_special_leave_text(rows, reminders):
    return tuple({
        **row,
        "special_leave_text": "；".join(
            text for day, text in reminders
            if _date(row["week_start_date"]) <= day <= _date(row["week_end_date"])
        ),
    } for row in rows)


def _weekly_service_quotas(cursor, order_row):
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
    return tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, order_row))


def _customer_confirmation_weekly_rows(segments, *, service_day_quotas=(), legacy=False):
    """Use saved Orders dates; only multi-caregiver plans allocate by segment."""
    dates = _json_dates(segments[0].get("service_dates"))
    if not dates:
        raise MatchingDecisionNotReadyError("請先試算並保存預計服務日期，才能寄送客戶確認資訊。")
    if len(dates) != segments[0]["service_days"]:
        raise MatchingDecisionNotReadyError("預計服務日期與約定天數不同，請重新確認。")

    allocated = set()
    projected = []
    for segment in segments:
        selected = dates if len(segments) == 1 else frozenset(
            day for day in dates
            if _date(segment["assigned_start_date"]) <= day <= _date(segment["assigned_end_date"])
        )
        if not selected or allocated.intersection(selected):
            raise MatchingDecisionNotReadyError("推薦月嫂服務區段未完整且唯一涵蓋已保存日期，請重新確認分段。")
        allocated.update(selected)
        start, end = matching_service_date_bounds(selected, len(selected))
        assigned_start = _date(segment["assigned_start_date"])
        assigned_end = _date(segment["assigned_end_date"])
        # A valid segment includes its leading/trailing non-work dates, such as
        # national holidays. Saved dates still determine workload; preserve the
        # previous single-caregiver fallback when dates have moved outside it.
        if not legacy and assigned_start <= start <= end <= assigned_end:
            start, end = assigned_start, assigned_end
        projected.append({
            **segment, "service_dates": selected,
            "assigned_start_date": start, "assigned_end_date": end,
        })
    if allocated != dates:
        raise MatchingDecisionNotReadyError("推薦月嫂服務區段未完整且唯一涵蓋已保存日期，請重新確認分段。")
    rows = _proposed_weekly_rows(projected, include_staff_identity=True, service_day_quotas=service_day_quotas)
    if legacy:
        return tuple({
            **row,
            "week_start_date": _natural_week_start(_date(row["week_start_date"])).isoformat(),
            "week_end_date": (_natural_week_start(_date(row["week_end_date"])) + timedelta(days=6)).isoformat(),
        } for row in rows)
    return rows


def _natural_week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _natural_week_number(day: date) -> str:
    monday = _natural_week_start(day)
    return f"{monday.month}-{((monday.day - 1) // 7) + 1}"


def _proposed_weekly_rows(segments, *, include_staff_identity=False, service_day_quotas=()):
    special_dates = _json_dates(segments[0].get("custom_rest_dates"))
    projection = project_proposed_weekly_service(
        (ProposedServiceSegment(
            segment_id=int(item["segment_id"]), staff_id=int(item["staff_id"]),
            start_date=_date(item["assigned_start_date"]), end_date=_date(item["assigned_end_date"]),
            weekly_rest_days=frozenset(_json_ints(item.get("weekly_rest_days"))),
            service_hours_per_day=float(item["service_hours_per_day"]),
            special_rest_dates=special_dates,
            service_dates=_json_dates(item["service_dates"]) if item.get("service_dates") is not None else None,
        ) for item in segments),
        service_day_quotas=service_day_quotas,
    )
    source = {int(item["segment_id"]): item for item in segments}
    return tuple({
        **({"staff_id": int(source[row.segment_id]["staff_id"])} if include_staff_identity else {}),
        "week_number": _natural_week_number(row.week_start_date),
        "serial_number": index,
        "case_no": str(source[row.segment_id]["case_no"]),
        "employer_name": str(source[row.segment_id]["client_name"]),
        "staff_name": str(source[row.segment_id]["staff_name"]),
        "week_start_date": row.week_start_date.isoformat(),
        "week_end_date": row.week_end_date.isoformat(),
        "service_hours_per_day": float(row.service_hours_per_day),
        "weekly_work_days": row.weekly_work_days,
        "weekly_hours": row.weekly_hours,
    } for index, row in enumerate(projection, start=1))


def _json_ints(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError:
        parsed = ()
    weekday_names = {
        "週一": 0,
        "週二": 1,
        "週三": 2,
        "週四": 3,
        "週五": 4,
        "週六": 5,
        "週日": 6,
        "週天": 6,
    }
    result = []
    for item in parsed or ():
        text = str(item).strip()
        if text in weekday_names:
            result.append(weekday_names[text])
        elif text.isdigit() and 0 <= int(text) <= 6:
            result.append(int(text))
    return tuple(dict.fromkeys(result))


def _json_dates(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError:
        parsed = ()
    return frozenset(_date(item) for item in (parsed or ()))


def _date(value):
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


_PLAN_SQL = """SELECT p.id,p.case_no,p.communication_version,p.status,p.is_active,p.version AS plan_version,
o.status AS order_status,customer_binding.line_user_id AS client_line_user_id
FROM caregiver_matching_plans p JOIN orders o ON o.case_no=p.case_no
JOIN clients c ON c.id=o.client_id
LEFT JOIN line_identity_role_bindings customer_binding
ON customer_binding.subject_type='customer'
AND customer_binding.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
AND customer_binding.binding_status='bound'
AND customer_binding.line_user_id=c.line_user_id
WHERE p.id=%s AND p.case_no=%s"""
_SEGMENTS_SQL = """SELECT s.id AS segment_id,s.segment_order,s.staff_id,
s.assigned_start_date,s.assigned_end_date,st.name AS staff_name,st.union_no AS staff_union_no,
staff_binding.line_user_id AS staff_line_user_id,
(SELECT JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.willingness'))
 FROM caregiver_matching_plan_events event WHERE event.plan_id=s.plan_id
 AND event.segment_id=s.id AND event.event_type='willingness_changed'
 ORDER BY event.occurred_at DESC,event.id DESC LIMIT 1) AS legacy_willingness,
(SELECT JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.willingness'))
 FROM caregiver_candidate_contact_entries entry
 JOIN caregiver_candidate_contact_pools pool ON pool.id=entry.pool_id
 JOIN caregiver_matching_plans origin_plan ON origin_plan.case_no=pool.case_no
 JOIN caregiver_candidate_contact_events event ON event.candidate_id=entry.id
 AND event.pool_id=pool.id AND event.event_type='willingness_changed'
 WHERE origin_plan.id=s.plan_id AND entry.staff_id=s.staff_id
 AND entry.active_marker=1 AND entry.status='active'
 AND entry.service_start_date<=s.assigned_start_date
 AND entry.service_end_date>=s.assigned_end_date
 ORDER BY event.occurred_at DESC,event.id DESC LIMIT 1) AS candidate_willingness
FROM caregiver_matching_plan_segments s
JOIN staff st ON st.id=s.staff_id LEFT JOIN staff_lifecycle_states lifecycle ON lifecycle.staff_id=st.id
LEFT JOIN line_identity_role_bindings staff_binding
ON staff_binding.subject_type='staff'
AND staff_binding.subject_reference=CAST(st.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
AND staff_binding.binding_status='bound'
AND staff_binding.line_user_id=st.line_user_id
WHERE s.plan_id=%s AND st.status='active' AND COALESCE(lifecycle.lifecycle_state,'active')='active' ORDER BY s.segment_order"""
_RESPONSES_SQL = """SELECT segment_id,response_type,response_value FROM
matching_response_events WHERE plan_id=%s ORDER BY occurred_at_utc DESC,id DESC"""
_DELIVERIES_SQL = """SELECT i.segment_id,i.notification_kind,t.processing_status,t.id AS delivery_task_id
FROM matching_notification_intents i JOIN line_delivery_tasks t ON t.id=i.delivery_task_id
WHERE i.plan_id=%s ORDER BY i.created_at_utc DESC,i.id DESC"""
_MANUAL_PROFILE_EVENTS_SQL = """SELECT e.id,e.plan_id,e.segment_id,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.confirmation_method')) AS confirmation_method,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.reason')) AS reason,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.actor_id')) AS actor_id,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.idempotency_key')) AS idempotency_key,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.preview_fingerprint')) AS preview_fingerprint
FROM caregiver_matching_plan_events e WHERE e.plan_id=%s
AND e.event_type='resume_sent'
AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.delivery_status'))='manually_confirmed'
ORDER BY e.occurred_at DESC,e.id DESC"""
_MANUAL_PROFILE_BY_KEY_SQL = """SELECT e.id,e.plan_id,e.segment_id,
p.case_no,p.communication_version,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.confirmation_method')) AS confirmation_method,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.reason')) AS reason,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.actor_id')) AS actor_id,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.idempotency_key')) AS idempotency_key,
JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.preview_fingerprint')) AS preview_fingerprint
FROM caregiver_matching_plan_events e JOIN caregiver_matching_plans p ON p.id=e.plan_id
WHERE e.event_type='resume_sent'
AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.delivery_status'))='manually_confirmed'
AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.idempotency_key'))=%s
ORDER BY e.id"""
_INSERT_MANUAL_PROFILE_SQL = """INSERT INTO caregiver_matching_plan_events
(plan_id,segment_id,event_type,event_key,actor,payload)
VALUES (%s,%s,'resume_sent',%s,%s,%s)"""
_INTENT_BY_KEY_SQL = """SELECT i.*,p.case_no,p.communication_version
FROM matching_notification_intents i JOIN caregiver_matching_plans p ON p.id=i.plan_id
WHERE i.idempotency_key=%s"""
_INSERT_INTENT_SQL = """INSERT INTO matching_notification_intents
(plan_id,segment_id,notification_kind,recipient_line_user_id,payload_snapshot,
idempotency_key,payload_fingerprint,created_by_actor_id)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"""
_PROJECT_INTENT_SQL = """UPDATE matching_notification_intents SET
projection_status='projected',delivery_task_id=%s,projected_at_utc=%s
WHERE id=%s AND projection_status='pending'"""
_INSERT_INTERACTION_SQL = """INSERT INTO matching_line_interactions
(token_hash,plan_id,segment_id,action_scope,recipient_line_user_id,expires_at_utc)
VALUES (%s,%s,%s,%s,%s,%s)"""
_INTERACTION_BY_TOKEN_SQL = """SELECT i.*,p.case_no,p.communication_version,p.status,
p.is_active FROM matching_line_interactions i JOIN caregiver_matching_plans p ON p.id=i.plan_id
LEFT JOIN caregiver_matching_plan_segments s ON s.id=i.segment_id LEFT JOIN staff st ON st.id=s.staff_id
LEFT JOIN staff_lifecycle_states lifecycle ON lifecycle.staff_id=st.id WHERE i.token_hash=%s
AND (i.segment_id IS NULL OR (st.status='active' AND COALESCE(lifecycle.lifecycle_state,'active')='active'))"""
_RESPONSE_BY_KEY_SQL = """SELECT e.*,p.case_no,p.communication_version
FROM matching_response_events e JOIN caregiver_matching_plans p ON p.id=e.plan_id
WHERE e.idempotency_key=%s"""
_ADVANCE_VERSION_SQL = """UPDATE caregiver_matching_plans SET
communication_version=communication_version+1 WHERE id=%s AND case_no=%s
AND communication_version=%s AND is_active=1"""
_INSERT_RESPONSE_SQL = """INSERT INTO matching_response_events
(plan_id,segment_id,response_type,response_value,response_source,actor_id,line_user_id,
reason,idempotency_key,payload_fingerprint,occurred_at_utc)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
_CONSUME_INTERACTION_SQL = """UPDATE matching_line_interactions SET
interaction_status='consumed',consumed_at_utc=%s,consumed_by_line_user_id=%s
WHERE token_hash=%s AND (interaction_status='active'
OR (interaction_status='expired' AND action_scope='customer_decision'))"""
_CAREGIVER_CARD_FACTS_SQL = (
    "SELECT p.case_no,s.assigned_start_date AS start_date,s.assigned_end_date AS end_date,"
    "c.city,c.service_type,c.service_time," + BIRTH_COUNT_SQL + " AS multi_birth_count,"
    "c.residence_type FROM caregiver_matching_plans p "
    "JOIN caregiver_matching_plan_segments s ON s.plan_id=p.id "
    "JOIN orders o ON o.case_no=p.case_no JOIN clients c ON c.id=o.client_id"
    + BIRTH_COUNT_JOINS + "WHERE p.id=%s AND s.id=%s"
)
_CUSTOMER_PROFILE_FACTS_SQL = """SELECT st.id,st.name,st.city,st.has_massage_cert,
st.care_babies,st.service_regions,st.special_skills
FROM caregiver_matching_plan_segments s JOIN staff st ON st.id=s.staff_id
WHERE s.plan_id=%s ORDER BY s.segment_order"""
_CONFIRMATION_SCHEDULE_FACTS_SQL = """SELECT segment.id AS segment_id,segment.staff_id,
segment.assigned_start_date,segment.assigned_end_date,plan.case_no,client.name AS client_name,
staff.name AS staff_name,staff.weekly_rest_days,orders.custom_rest_dates,orders.service_hours_per_day,orders.service_days,orders.pricing_override_event_id,
(SELECT JSON_ARRAYAGG(d.service_date) FROM confirmed_service_date_versions v
 JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id
 WHERE v.case_no=plan.case_no AND v.is_current=1) AS service_dates
FROM caregiver_matching_plans plan JOIN caregiver_matching_plan_segments segment ON segment.plan_id=plan.id
JOIN orders ON orders.case_no=plan.case_no JOIN clients client ON client.id=orders.client_id
JOIN staff ON staff.id=segment.staff_id WHERE plan.id=%s AND plan.case_no=%s
ORDER BY segment.segment_order,segment.id"""
_CANDIDATE_WEEKLY_FACTS_SQL = """SELECT entry.id AS segment_id,entry.staff_id,
entry.service_start_date AS assigned_start_date,entry.service_end_date AS assigned_end_date,
pool.case_no,client.name AS client_name,staff.name AS staff_name,staff.weekly_rest_days,
orders.custom_rest_dates,orders.service_hours_per_day,orders.service_days,orders.pricing_override_event_id
FROM caregiver_candidate_contact_entries entry
JOIN caregiver_candidate_contact_pools pool ON pool.id=entry.pool_id
JOIN orders ON orders.case_no=pool.case_no JOIN clients client ON client.id=orders.client_id
JOIN staff ON staff.id=entry.staff_id
WHERE entry.id=%s AND pool.case_no=%s AND entry.active_marker=1"""
_CURRENT_RESUMES_SQL = """SELECT segment.staff_id,object.opaque_object_id AS file_id,object.filename,
object.version_number,object.content_type AS mime_type
FROM caregiver_matching_plan_segments segment
LEFT JOIN controlled_file_objects object ON object.owner_type='staff'
 AND object.purpose='staff_resume'
 AND CAST(object.subject_reference AS BINARY)=CAST(segment.staff_id AS BINARY)
 AND object.object_key='resume'
 AND NOT EXISTS (SELECT 1 FROM controlled_file_objects newer
   WHERE newer.owner_type=object.owner_type AND newer.purpose=object.purpose
   AND newer.subject_reference=object.subject_reference AND newer.object_key=object.object_key
   AND newer.version_number>object.version_number)
WHERE segment.plan_id=%s ORDER BY segment.segment_order"""


__all__ = ["MySqlMatchingNotificationRepository"]


# A failure belongs to the current, sent confirmation reference and the latest
# acceptance event by its bound private LINE recipient. A reply-only rejection
# is durable even after LINE payload retention scrubs the message body.
_LATEST_CUSTOMER_ACCEPTANCE_FAILURE_SQL = """
SELECT inbox.processing_status, inbox.error_message, inbox.occurred_at_utc,
       rejection.idempotency_key AS rejection_key
FROM matching_notification_intents intent
JOIN matching_line_interactions interaction ON interaction.plan_id=intent.plan_id
 AND interaction.action_scope='customer_decision'
 AND interaction.interaction_status<>'revoked'
 AND interaction.token_hash=COALESCE(
       JSON_UNQUOTE(JSON_EXTRACT(intent.payload_snapshot,'$.confirmation_reference')),
       JSON_UNQUOTE(JSON_EXTRACT(intent.payload_snapshot,'$.resume_reference')),
       JSON_UNQUOTE(JSON_EXTRACT(intent.payload_snapshot,'$.staff_web_reference')))
 AND CAST(interaction.recipient_line_user_id AS BINARY)=CAST(intent.recipient_line_user_id AS BINARY)
JOIN line_inbox_events inbox ON CAST(inbox.source_user_id AS BINARY)=CAST(interaction.recipient_line_user_id AS BINARY)
 AND inbox.source_type='user' AND inbox.event_type='postback'
 AND (JSON_UNQUOTE(JSON_EXTRACT(inbox.payload_snapshot,'$._webhook_receipt.matching_accepted_token_sha256'))=interaction.token_hash
 OR (TRIM(JSON_UNQUOTE(JSON_EXTRACT(inbox.payload_snapshot,'$.postback.data'))) REGEXP '^matching:[A-Za-z0-9_-]{20,191}:accepted$'
 AND SHA2(SUBSTRING_INDEX(SUBSTRING_INDEX(TRIM(JSON_UNQUOTE(JSON_EXTRACT(inbox.payload_snapshot,'$.postback.data'))),':',2),':',-1),256)=interaction.token_hash))
LEFT JOIN line_delivery_tasks rejection ON rejection.idempotency_key IN (
 CONCAT('matching-postback-rejected:content:',SHA2(inbox.event_identity,256)),
 CONCAT('matching-postback-rejected:not_ready:',SHA2(inbox.event_identity,256)))
 AND rejection.source_aggregate_type='line_webhook_reply'
 AND CAST(rejection.source_aggregate_identity AS BINARY)=CAST(inbox.event_identity AS BINARY)
 AND rejection.recipient_type='user'
 AND CAST(rejection.recipient_identity AS BINARY)=CAST(inbox.source_user_id AS BINARY)
WHERE intent.id=(SELECT latest.id FROM matching_notification_intents latest
  WHERE latest.plan_id=%s AND latest.notification_kind='customer_profiles'
  AND latest.segment_id IS NULL ORDER BY latest.created_at_utc DESC, latest.id DESC LIMIT 1)
 AND CAST(intent.recipient_line_user_id AS BINARY)=CAST(%s AS BINARY)
ORDER BY inbox.occurred_at_utc DESC, inbox.id DESC LIMIT 1
"""


def _latest_customer_acceptance_failure(cursor, plan_id, recipient):
    cursor.execute(_LATEST_CUSTOMER_ACCEPTANCE_FAILURE_SQL, (plan_id, recipient))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        return None
    reason = None
    if row["processing_status"] == "processed":
        key = str(row.get("rejection_key") or "")
        if key.startswith("matching-postback-rejected:content:"):
            reason = "客戶確認內容已變更，請重新寄送後再請客戶確認。"
        elif key.startswith("matching-postback-rejected:not_ready:"):
            reason = "配對尚未就緒，請核對月嫂意願、檔期與服務日期後重新確認。"
    elif row["processing_status"] == "terminal_failed":
        message = str(row["error_message"] or "")
        if message.startswith("LINE responder"):
            return None
        if message == "客戶確認內容已變更，請重新寄送後再請客戶確認。":
            reason = message
        elif message == "automatic_waiting_deposit_occupancy_conflict" or message.startswith(("正式方案中的月嫂目前檔期已有衝突", "時段待確認")):
            reason = "月嫂檔期或服務時段需要重新確認，請核對推薦方案。"
        elif message in ("all caregivers must be willing", "正式方案日期或分段與目前案件服務日期不一致，請重新確認服務日期與分段。"):
            reason = "配對尚未就緒，請核對月嫂意願、檔期與服務日期後重新確認。"
        else:
            reason = "客戶回覆未能完成處理，請核對案件與收件紀錄。"
    return CustomerAcceptanceFailure(aware_utc(row["occurred_at_utc"]), reason) if reason else None


_CUSTOMER_FOLLOWUPS_SOURCE_SQL = f"""FROM (
SELECT p.id AS plan_id,p.case_no,
CASE WHEN inbox.processing_status='terminal_failed' THEN inbox.id END AS response_failure_event_id,
CASE WHEN inbox.processing_status='terminal_failed' THEN
  CASE WHEN inbox.error_message IN ('automatic_waiting_deposit_occupancy_conflict','正式方案中的月嫂目前檔期已有衝突，請重新確認。')
       THEN '月嫂檔期已被占用，請核對衝突及推薦方案。'
       WHEN inbox.error_message LIKE '正式方案中的月嫂目前檔期已有衝突：%%'
         OR inbox.error_message LIKE '時段待確認：%%'
       THEN inbox.error_message
       WHEN inbox.error_message='正式方案日期或分段與目前案件服務日期不一致，請重新確認服務日期與分段。'
       THEN inbox.error_message
       WHEN inbox.error_message='客戶確認內容已變更，請重新寄送後再請客戶確認。'
       THEN inbox.error_message
       ELSE '客戶回覆未能完成處理，請核對案件與收件紀錄。' END END AS response_failure,
COALESCE(latest_decision.response_value,'pending') AS decision,
latest_decision.id AS decision_event_id,
SHA2(CONCAT(p.id, ':', latest_decision.id, ':', COALESCE(orders.contract_identity,'')),256) AS signing_reminder_occurrence,
(SELECT MAX(task.sent_at_utc) FROM matching_notification_intents i
JOIN line_delivery_tasks task ON task.id=i.delivery_task_id
WHERE i.plan_id=p.id AND i.notification_kind='customer_profiles'
AND task.processing_status='sent') AS sent_at_utc,
EXISTS(SELECT 1 FROM order_contract_flow_events flow
WHERE flow.case_no=orders.case_no AND flow.event_type='contract_completed'
AND flow.contract_identity=orders.contract_identity) AS signing_complete
FROM caregiver_matching_plans p JOIN orders ON orders.case_no=p.case_no
LEFT JOIN matching_response_events latest_decision ON latest_decision.id=(
SELECT r.id FROM matching_response_events r WHERE r.plan_id=p.id AND r.response_type='customer_decision'
ORDER BY r.occurred_at_utc DESC,r.id DESC LIMIT 1)
LEFT JOIN line_inbox_events inbox ON inbox.id=(
SELECT matched.id FROM matching_line_interactions interaction
JOIN line_inbox_events matched ON matched.source_user_id=interaction.recipient_line_user_id
AND matched.event_type='postback'
AND (JSON_UNQUOTE(JSON_EXTRACT(matched.payload_snapshot,'$._webhook_receipt.matching_accepted_token_sha256'))=interaction.token_hash
OR (JSON_UNQUOTE(JSON_EXTRACT(matched.payload_snapshot,'$.postback.data')) REGEXP '^matching:[A-Za-z0-9_-]+:accepted$'
AND SHA2(SUBSTRING_INDEX(SUBSTRING_INDEX(JSON_UNQUOTE(JSON_EXTRACT(matched.payload_snapshot,'$.postback.data')),':',2),':',-1),256)=interaction.token_hash))
WHERE interaction.plan_id=p.id AND interaction.action_scope='customer_decision'
AND interaction.interaction_status<>'revoked'
ORDER BY matched.id DESC LIMIT 1)
WHERE p.is_active=1 AND p.status IN ('proposed','accepted')
AND orders.status IN ('洽談中','訂單成立')
) followup WHERE ((response_failure IS NOT NULL AND decision IN ('pending','contact_requested'))
OR (decision='accepted' AND signing_complete=0 AND NOT EXISTS (
SELECT 1 FROM line_domain_audit_events dismissal
WHERE dismissal.aggregate_type='{SIGNING_REMINDER}' AND dismissal.aggregate_identity=followup.signing_reminder_occurrence
AND dismissal.action='{SIGNING_REMINDER_DISMISSED}'))
OR (decision IN ('pending','contact_requested') AND sent_at_utc<=%s))"""

_CUSTOMER_FOLLOWUPS_SQL = "SELECT * " + _CUSTOMER_FOLLOWUPS_SOURCE_SQL + " ORDER BY plan_id LIMIT %s OFFSET %s"
