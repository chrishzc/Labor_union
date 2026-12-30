"""
File: matching_notification_application.py
Description: 協調媒合通知、人工回覆與 assignment conversion 後的雙向 LINE durable intents。
"""

from __future__ import annotations

from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE
from subsystems.line.message_copy_catalog import configured_payload

import hashlib
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Callable

from domains.case_import.registration_details import INGREDIENT_PURCHASE_SURVEY_FIELD
from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery_idempotency import resolve_delivery_key, versioned_delivery_key
from domains.line.delivery import (
    LineDeliveryRequest,
    LineMessageKind,
    LineRecipient,
    LineRecipientType,
)
from domains.line.identities import LineUserId
from domains.scheduling.matching_communication import (
    CaregiverWillingness,
    CustomerMatchingDecision,
    MatchingCommunicationConflictError,
    MatchingCommunicationStaleError,
    MatchingDecisionNotReadyError,
    MatchingNotificationKind,
    MatchingPlanReference,
    MatchingRecipientMismatchError,
    MatchingResponseSource,
    CandidateMatchingError,
    matching_order_is_open,
    record_caregiver_willingness,
    record_customer_decision,
)
from shared_kernel.clock import SystemBusinessClock
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.line.capabilities import (
    LineCapability,
    require_line_capability,
)
from subsystems.orders.order_information import CandidateInformationSection
from subsystems.scheduling.matching_line_cards import (
    MATCHING_ASSISTANCE_DIRECTIONS,
    caregiver_information_card,
    customer_confirmation_card,
    customer_profiles_card,
)
from subsystems.scheduling.matching_notification_contracts import (
    ApplyManualCustomerProfilesCommand,
    CustomerConfirmationPreview,
    CustomerConfirmationInformationPreview,
    CustomerConfirmationInstallmentPreview,
    CustomerConfirmationWebProfilePreview,
    CustomerConfirmationWeeklyServicePreview,
    ManualCustomerProfilesPreview,
    ManualCustomerProfilesReceipt,
    ManualMatchingResponseRejectedError,
    MatchingContactState,
    MatchingNotificationProjectionStatus,
    MatchingNotificationResult,
    MatchingResponseResult,
    PreviewManualCustomerProfilesCommand,
    RecordManualMatchingResponseCommand,
    RequestCaregiverInformationCommand,
    RequestCustomerProfilesCommand,
)
from subsystems.scheduling.segmented_availability import NEGOTIATION_ADVISORY_REASONS
from subsystems.scheduling.segmented_availability_query import (
    search_segmented_caregiver_availability,
)
from subsystems.scheduling.ports import SegmentedAvailabilityFactsPort


class MatchingPlanDateMismatchError(ValueError):
    """The saved formal plan no longer covers the current Orders dates."""


class MatchingOccupancyConflictError(MatchingDecisionNotReadyError):
    """The selected caregiver has confirmed overlapping occupancy."""


class MatchingOccupancyTimePendingError(ValueError):
    """Existing occupancy lacks a traceable service time."""


_OCCUPANCY_LABELS = {
    "assignment": "正式排班",
    "schedule": "服務班次",
    "legacy_schedule": "舊制排班",
    "active_lock": "其他案件保留",
    "established_order_lock": "已成立案件檔期鎖定",
    "staff_unavailability": "不可服務期間",
    "historical_reservation": "歷史預定",
}


class MatchingNotificationApplication:
    def __init__(
        self,
        unit_of_work_factory,
        now: Callable[[], datetime],
        *,
        token_factory: Callable[[], str] | None = None,
        interaction_lifetime: timedelta = timedelta(days=7),
        availability_validator: Callable[[MatchingContactState], None] | None = None,
        availability_facts_port: SegmentedAvailabilityFactsPort | None = None,
        staff_web_profile_url: Callable[[int, str], str] | None = None,
    ) -> None:
        if availability_validator is None and availability_facts_port is None:
            raise RuntimeError("matching availability facts port is not configured")
        self._unit_of_work_factory = unit_of_work_factory
        self._now = now
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(24))
        self._interaction_lifetime = interaction_lifetime
        self._staff_web_profile_url = staff_web_profile_url
        self._availability_validator = availability_validator or (
            lambda state: _validate_availability(state, availability_facts_port)
        )

    def get_contact_state(
        self,
        actor: ActorContext,
        case_no: str,
        plan_id: int,
    ) -> MatchingContactState:
        require_line_capability(actor, LineCapability.MATCHING_READ)
        with self._unit_of_work_factory() as unit_of_work:
            state = unit_of_work.matching_notifications.get_contact_state(case_no, plan_id, include_acceptance_failure=True)
        if state is None:
            raise LookupError("matching plan not found")
        return state

    def preview_customer_confirmation(
        self,
        actor: ActorContext,
        plan: MatchingPlanReference,
    ) -> CustomerConfirmationPreview:
        """Return the complete, read-only Stage 5 readiness projection."""
        require_line_capability(actor, LineCapability.MATCHING_READ)
        with self._unit_of_work_factory() as unit_of_work:
            state = _required_state(
                unit_of_work, plan.case_no, plan.plan_id, False
            )
            _require_expected_state(state, plan.version)
            blockers: list[str] = []
            if not state.plan_is_active or state.plan_status != "proposed":
                blockers.append("正式媒合方案已失效或不再處於推薦階段。")
            if state.matching_blocker == "candidate_matching_data_needs_review":
                blockers.append("目前排班資料待核對。請先確認排班紀錄，再重新查詢。")
            elif state.matching_blocker is not None or not matching_order_is_open(
                state.order_status, replacement_round=state.replacement_matching_open,
            ):
                blockers.append("案件已不在洽談中，不能寄送確認資訊。")
            if not state.all_willing:
                blockers.append("仍有月嫂尚未確認願意承接正式方案。")
            if state.customer_decision not in {CustomerMatchingDecision.PENDING, CustomerMatchingDecision.CONTACT_REQUESTED}:
                blockers.append("客戶已決定原方案，請先處理原確認及檔期。")
            if state.customer_line_user_id is None:
                blockers.append("客戶尚未完成 LINE 綁定。")
            try:
                self._availability_validator(state)
            except ValueError as error:
                blockers.append(_availability_blocker(error))

            raw = unit_of_work.matching_notifications.customer_confirmation_preview(
                plan.case_no, plan.plan_id
            )
            blockers.extend(str(item) for item in raw["blockers"])
            profiles = tuple(
                CustomerConfirmationWebProfilePreview(int(item["id"]), str(item["name"]))
                for item in raw["caregiver_web_profiles"]
            )
        return CustomerConfirmationPreview(
            plan=state.plan,
            order_information_1_ready=bool(raw["order_information_1_ready"]),
            order_information_2_ready=bool(raw["order_information_2_ready"]),
            weekly_service_ready=bool(raw["weekly_service_ready"]),
            weekly_service_row_count=int(raw["weekly_service_row_count"]),
            order_information_1=_customer_information_preview(
                raw["order_information_1"], bank_account_info=raw.get("bank_account_info"),
            ),
            order_information_2=_customer_information_preview(raw["order_information_2"]),
            weekly_service_rows=tuple(
                CustomerConfirmationWeeklyServicePreview(
                    serial_number=int(item["serial_number"]),
                    staff_id=int(item["staff_id"]) if item.get("staff_id") is not None else None,
                    staff_name=str(item["staff_name"]),
                    week_start_date=str(item["week_start_date"]),
                    week_end_date=str(item["week_end_date"]),
                    service_hours_per_day=float(item["service_hours_per_day"]),
                    weekly_work_days=int(item["weekly_work_days"]),
                    weekly_hours=float(item["weekly_hours"]),
                    special_leave_text=str(item.get("special_leave_text") or ""),
                )
                for item in raw["weekly_service_rows"]
            ),
            caregiver_web_profiles=profiles,
            blockers=tuple(dict.fromkeys(blockers)),
            service_period_start=raw.get("service_period_start"),
            service_period_end=raw.get("service_period_end"),
            estimated_installments=_customer_installment_preview(
                raw.get("estimated_installments")
            ),
            special_leave_reminders=tuple(
                str(item) for item in raw.get("special_leave_reminders", ())
            ),
        )

    def request_caregiver_information(
        self,
        command: RequestCaregiverInformationCommand,
    ) -> MatchingNotificationResult:
        require_line_capability(command.actor, LineCapability.MATCHING_SEND)
        with self._unit_of_work_factory() as unit_of_work:
            replay = unit_of_work.matching_notifications.get_intent_result(
                command.idempotency_key,
                command.fingerprint.value,
            )
            if replay is not None:
                unit_of_work.commit()
                return replay
            result = self._create_caregiver_notification(unit_of_work, command)
            unit_of_work.commit()
        return result

    def request_customer_profiles(
        self,
        command: RequestCustomerProfilesCommand,
    ) -> MatchingNotificationResult:
        require_line_capability(command.actor, LineCapability.MATCHING_SEND)
        with self._unit_of_work_factory() as unit_of_work:
            replay = unit_of_work.matching_notifications.get_intent_result(
                command.idempotency_key,
                command.fingerprint.value,
            )
            if replay is not None:
                unit_of_work.commit()
                return replay
            result = self._create_customer_notification(unit_of_work, command)
            unit_of_work.commit()
        return result

    def request_customer_confirmation(
        self,
        command: RequestCustomerProfilesCommand,
    ) -> MatchingNotificationResult:
        """Create one all-or-nothing customer confirmation package."""
        require_line_capability(command.actor, LineCapability.MATCHING_SEND)
        with self._unit_of_work_factory() as unit_of_work:
            replay = unit_of_work.matching_notifications.get_intent_result(
                command.idempotency_key, command.fingerprint.value,
            )
            if replay is not None:
                unit_of_work.commit()
                return replay
            result = self._create_customer_confirmation(unit_of_work, command)
            unit_of_work.commit()
        return result

    def require_customer_web_profile(self, token: str, recipient: LineUserId, staff_id: int) -> None:
        reference = _token_hash(token)
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.matching_notifications
            interaction = repository.interaction(reference, lock=False)
            if (
                interaction is None or interaction["action_scope"] != "customer_decision"
                or interaction["interaction_status"] not in {"active", "consumed"}
                or str(interaction["recipient_line_user_id"]) != recipient.value
                or aware_datetime(interaction["expires_at_utc"]) <= self._now()
            ):
                raise LookupError("customer_staff_web_profile_not_found")
            plan_id = int(interaction["plan_id"])
            state = repository.get_contact_state(str(interaction["case_no"]), plan_id)
            if (
                state is None or not state.plan_is_active or state.customer_line_user_id != recipient
                or all(segment.staff_id != staff_id for segment in state.segments)
            ):
                raise LookupError("customer_staff_web_profile_not_found")
            snapshot = repository.customer_confirmation_snapshot(plan_id, reference, recipient)
            if not snapshot or staff_id not in snapshot.get("staff_web_profile_ids", ()):
                raise LookupError("customer_staff_web_profile_not_found")

    def preview_manual_customer_profiles(
        self,
        command: PreviewManualCustomerProfilesCommand,
    ) -> ManualCustomerProfilesPreview:
        require_line_capability(command.actor, LineCapability.MATCHING_OVERRIDE)
        with self._unit_of_work_factory() as unit_of_work:
            state = _required_state(
                unit_of_work, command.plan.case_no, command.plan.plan_id, False
            )
            return _manual_customer_profiles_preview(
                unit_of_work, command, state, self._availability_validator
            )

    def apply_manual_customer_profiles(
        self,
        command: ApplyManualCustomerProfilesCommand,
    ) -> ManualCustomerProfilesReceipt:
        require_line_capability(command.actor, LineCapability.MATCHING_OVERRIDE)
        with self._unit_of_work_factory() as unit_of_work:
            replay = unit_of_work.matching_notifications.get_manual_customer_profiles_result(
                command.idempotency_key,
                command.preview_fingerprint.value,
            )
            if replay is not None:
                unit_of_work.commit()
                return replay
            state = _required_state(
                unit_of_work, command.plan.case_no, command.plan.plan_id, True
            )
            preview = _manual_customer_profiles_preview(
                unit_of_work, command, state, self._availability_validator
            )
            if preview.preview_fingerprint != command.preview_fingerprint:
                raise MatchingCommunicationStaleError(
                    "manual customer profiles preview fingerprint is stale"
                )
            evidence = unit_of_work.matching_notifications.append_manual_customer_profiles(
                plan=state.plan,
                segment_ids=preview.segment_ids,
                confirmation_method=command.confirmation_method,
                reason=command.reason,
                actor_id=command.actor.actor_id,
                idempotency_key=command.idempotency_key,
                fingerprint=command.preview_fingerprint.value,
            )
            unit_of_work.commit()
        return ManualCustomerProfilesReceipt(state.plan, evidence, replayed=False)

    def record_line_response(
        self,
        *,
        token: str,
        decision: str,
        line_user_id: LineUserId,
        idempotency_key: IdempotencyKey,
        correlation_id: CorrelationId,
        occurred_at: datetime,
    ) -> MatchingResponseResult:
        with self._unit_of_work_factory() as unit_of_work:
            result = self.record_line_response_in_unit_of_work(
                unit_of_work,
                token=token,
                decision=decision,
                line_user_id=line_user_id,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                occurred_at=occurred_at,
            )
            unit_of_work.commit()
        return result

    def record_line_response_in_unit_of_work(
        self,
        unit_of_work,
        *,
        token: str,
        decision: str,
        line_user_id: LineUserId,
        idempotency_key: IdempotencyKey,
        correlation_id: CorrelationId,
        occurred_at: datetime,
        send_reply: bool = True,
    ) -> MatchingResponseResult:
        result = self._record_line_response(
            unit_of_work,
            token,
            decision,
            line_user_id,
            idempotency_key,
            occurred_at,
            check_snapshot=not send_reply,
        )
        if send_reply:
            unit_of_work.delivery_tasks.enqueue(
                _response_confirmation(result, line_user_id, correlation_id, occurred_at, unit_of_work)
            )
        return result

    def acknowledge_customer_postback(self, unit_of_work, token, decision, line_user_id, event):
        if decision != "contact_requested":
            interaction = unit_of_work.matching_notifications.interaction(_token_hash(token), lock=False)
            if interaction is None or interaction.get("action_scope") != "customer_decision":
                raise LookupError("customer matching interaction not found")
            state = _required_state(unit_of_work, str(interaction["case_no"]), int(interaction["plan_id"]), False)
            self._validate_customer_decision_readiness(
                unit_of_work.matching_notifications, interaction, state, decision,
                line_user_id, event.occurred_at, check_snapshot=True, token_hash=_token_hash(token),
            )
        event_id = event.event_id.value
        text = matching_response_text(None, CustomerMatchingDecision(decision))
        reply_key = "matching-assistance-directions" if decision == "contact_requested" else "matching-customer-receipt"
        unit_of_work.delivery_tasks.enqueue(LineDeliveryRequest(
            LineRecipient(LineRecipientType.USER, line_user_id),
            LineMessageKind.TEXT,
            canonical_line_payload_json({"type": "text", "text": text}),
            event.occurred_at,
            IdempotencyKey(f"{reply_key}:{event_id}"),
            CorrelationId(f"line-event:{event_id}"),
            REPLY_ONLY_WEBHOOK_SOURCE,
            event_id,
        ))

    def record_manual_response(
        self,
        command: RecordManualMatchingResponseCommand,
    ) -> MatchingResponseResult:
        require_line_capability(command.actor, LineCapability.MATCHING_OVERRIDE)
        with self._unit_of_work_factory() as unit_of_work:
            state = _required_state(unit_of_work, command.plan.case_no, command.plan.plan_id, True)
            replay = _manual_response_replay(unit_of_work, command, state)
            if replay is not None:
                _require_manual_response_receipt(
                    replay,
                    command,
                    receipt_may_have_current_version=True,
                )
                unit_of_work.commit()
                return replay
            try:
                _require_expected_state(state, command.plan.version)
            except MatchingCommunicationStaleError as error:
                # Missing receipts alone cannot rule out an older in-flight
                # request. A monotonic version mismatch also prevents that
                # request from committing after this rejection releases its lock.
                raise ManualMatchingResponseRejectedError(error) from error
            result = _append_manual_response(unit_of_work, command, state, self._now())
            _require_manual_response_receipt(result, command)
            unit_of_work.commit()
        return result

    def _create_caregiver_notification(self, unit_of_work, command):
        state = _required_state(unit_of_work, command.plan.case_no, command.plan.plan_id, True)
        _require_sendable_state(state, command.plan.version)
        self._availability_validator(state)
        segment = next((item for item in state.segments if item.segment_id == command.segment_id), None)
        if segment is None:
            raise LookupError("matching segment not found")
        if segment.staff_line_user_id is None:
            raise MatchingDecisionNotReadyError("caregiver has no LINE binding")
        facts = unit_of_work.matching_notifications.caregiver_card_facts(
            command.plan.plan_id,
            command.segment_id,
            include_salary_trial=command.notification_kind is MatchingNotificationKind.CAREGIVER_INFO_1,
        )
        token = self._token_factory()
        payload_json = caregiver_information_card(command.notification_kind, facts, token)
        return self._append_notification(
            unit_of_work,
            command,
            segment.staff_line_user_id,
            command.segment_id,
            command.notification_kind,
            facts,
            payload_json,
            token,
            "caregiver_willingness",
        )

    def _create_customer_notification(self, unit_of_work, command):
        state = _required_state(unit_of_work, command.plan.case_no, command.plan.plan_id, True)
        _require_sendable_state(state, command.plan.version)
        self._availability_validator(state)
        if not state.all_willing:
            raise MatchingDecisionNotReadyError("all caregivers must be willing")
        if state.customer_profiles_are_available:
            raise MatchingCommunicationConflictError("customer profiles are already available")
        if state.customer_line_user_id is None:
            raise MatchingDecisionNotReadyError("customer has no LINE binding")
        profiles = unit_of_work.matching_notifications.customer_profile_facts(command.plan.plan_id)
        if not 1 <= len(profiles) <= 4:
            raise MatchingDecisionNotReadyError("customer profile count must be between 1 and 4")
        token = self._token_factory()
        profiles = self._web_profiles(profiles, token)
        payload_json = customer_profiles_card(
            command.plan.case_no,
            profiles,
            token,
            command.note,
        )
        snapshot = {
            "case_no": command.plan.case_no,
            "profile_count": len(profiles),
            "note": command.note,
            "staff_web_profile_ids": [profile["id"] for profile in profiles],
            "staff_web_reference": _token_hash(token),
        }
        return self._append_notification(
            unit_of_work,
            command,
            state.customer_line_user_id,
            None,
            MatchingNotificationKind.CUSTOMER_PROFILES,
            snapshot,
            payload_json,
            token,
            "customer_decision",
        )

    def _create_customer_confirmation(self, unit_of_work, command):
        state = _required_state(unit_of_work, command.plan.case_no, command.plan.plan_id, True)
        replay = unit_of_work.matching_notifications.get_intent_result(
            command.idempotency_key, command.fingerprint.value, lock=True,
        )
        if replay is not None:
            return replay
        _require_sendable_state(state, command.plan.version)
        try:
            self._availability_validator(state)
        except ValueError as error:
            raise MatchingDecisionNotReadyError(_availability_blocker(error)) from error
        if not state.all_willing:
            raise MatchingDecisionNotReadyError("all caregivers must be willing")
        if state.customer_decision not in {CustomerMatchingDecision.PENDING, CustomerMatchingDecision.CONTACT_REQUESTED}:
            raise MatchingCommunicationConflictError("customer recommendation was already decided")
        if state.customer_line_user_id is None:
            raise MatchingDecisionNotReadyError("customer has no LINE binding")
        package = unit_of_work.matching_notifications.customer_confirmation_package(
            command.plan.case_no, command.plan.plan_id,
        )
        profiles = package["profiles"]
        if not 1 <= len(profiles) <= 4:
            raise MatchingDecisionNotReadyError("customer profile count must be between 1 and 4")
        profile_ids = tuple({int(profile["id"]): profile for profile in profiles}.keys())
        package_fingerprint = _customer_confirmation_fingerprint(
            package["order_information_1"],
            package["order_information_2"],
            package["weekly_service_rows"],
            profile_ids,
            command.note,
            bank_account_info=package.get("bank_account_info"),
        )
        base_key = versioned_delivery_key(
            "matching-customer-confirmation",
            target=f"{command.plan.case_no}:{command.plan.plan_id}",
            version=command.plan.version,
            content_fingerprint=package_fingerprint,
        )
        _, existing_task = resolve_delivery_key(unit_of_work.delivery_tasks, base_key)
        if existing_task is not None:
            raw_intent = str(existing_task.request.source_aggregate_identity)
            intent_id = int(raw_intent) if raw_intent.isdigit() else 0
            return MatchingNotificationResult(
                intent_id,
                command.plan,
                MatchingNotificationKind.CUSTOMER_PROFILES,
                MatchingNotificationProjectionStatus.PROJECTED,
                existing_task.task_id,
            )
        token = self._token_factory()
        profiles = self._web_profiles(profiles, token)
        payload_json = customer_confirmation_card(
            command.plan.case_no, profiles, package["order_information_1"],
            package["order_information_2"], package["weekly_service_rows"],
            token, command.note, bank_account_info=package.get("bank_account_info"),
        )
        snapshot = {
            "package_type": "customer_confirmation",
            "case_no": command.plan.case_no, "note": command.note,
            "order_information_1": package["order_information_1"],
            "order_information_2": package["order_information_2"],
            "weekly_service_rows": package["weekly_service_rows"],
            "weekly_service_projection": "segment_clamped_v1",
            "bank_account_info": package.get("bank_account_info"),
            "staff_web_profile_ids": [profile["id"] for profile in profiles],
            "confirmation_reference": _token_hash(token),
        }
        unit_of_work.matching_notifications.revoke_customer_interactions(command.plan.plan_id)
        return self._append_notification(
            unit_of_work, command, state.customer_line_user_id, None,
            MatchingNotificationKind.CUSTOMER_PROFILES, snapshot, payload_json,
            token, "customer_decision",
        )

    def _web_profiles(self, profiles, token):
        if self._staff_web_profile_url is None:
            raise MatchingDecisionNotReadyError("月嫂個人網頁連結尚未設定。")
        return tuple(
            {"id": int(item["id"]), "name": item["name"],
             "staff_web_url": self._staff_web_profile_url(int(item["id"]), token)}
            for item in {int(profile["id"]): profile for profile in profiles}.values()
        )

    # Intent, one-time action, delivery task, and projection are one transaction.
    def _append_notification(self, unit_of_work, command, recipient, segment_id,
                             kind, snapshot, payload_json, token, action_scope):
        repository = unit_of_work.matching_notifications
        import json
        key = ("card-customer-confirmation" if snapshot.get("package_type") == "customer_confirmation" else "card-customer-profiles") if kind is MatchingNotificationKind.CUSTOMER_PROFILES else "card-caregiver-information" + ("-2" if kind is MatchingNotificationKind.CAREGIVER_INFO_2 else "")
        payload_json = canonical_line_payload_json(configured_payload(unit_of_work, key, json.loads(payload_json), {"case_no": command.plan.case_no}))
        delivery_idempotency_key: IdempotencyKey | None = None
        if snapshot.get('package_type') == 'customer_confirmation':
            from subsystems.line.table_image_contracts import information_document, weekly_document
            from subsystems.line.table_image_messages import with_table_images
            documents = (information_document('訂單資訊－1｜客戶費用', command.plan.case_no, snapshot['order_information_1'], info_type=1,
                                             bank_account_info=snapshot.get('bank_account_info')),
                         information_document('訂單資訊－2', command.plan.case_no, snapshot['order_information_2'], info_type=2),
                         weekly_document(command.plan.case_no, snapshot['weekly_service_rows']))
            package_fingerprint = _customer_confirmation_fingerprint(
                snapshot['order_information_1'],
                snapshot['order_information_2'],
                snapshot['weekly_service_rows'],
                snapshot['staff_web_profile_ids'],
                snapshot.get('note'),
                bank_account_info=snapshot.get('bank_account_info'),
            )
            base_key = versioned_delivery_key(
                'matching-customer-confirmation',
                target=f'{command.plan.case_no}:{command.plan.plan_id}',
                version=command.plan.version,
                content_fingerprint=package_fingerprint,
            )
            delivery_idempotency_key, _ = resolve_delivery_key(
                unit_of_work.delivery_tasks, base_key
            )
            delivery_key = delivery_idempotency_key.value
            now = self._now()
            pictured = with_table_images(
                json.loads(payload_json), documents, delivery_key, now,
                customer_profile_count=len(snapshot["staff_web_profile_ids"]),
            )
            payload_json = canonical_line_payload_json(pictured)
        intent_id = repository.append_notification_intent(
            plan=command.plan,
            segment_id=segment_id,
            kind=kind,
            recipient=recipient,
            payload_snapshot=snapshot,
            idempotency_key=command.idempotency_key,
            fingerprint=command.fingerprint.value,
            actor_id=command.actor.actor_id,
        )
        repository.open_interaction(
            token_hash=_token_hash(token),
            plan_id=command.plan.plan_id,
            segment_id=segment_id,
            action_scope=action_scope,
            recipient=recipient,
            expires_at=self._now() + self._interaction_lifetime,
        )
        delivery = unit_of_work.delivery_tasks.enqueue(
            _matching_delivery(
                command, recipient, payload_json, intent_id, self._now(),
                delivery_key=delivery_idempotency_key,
            )
        )
        repository.project_intent(intent_id, delivery.task_id, self._now())
        return MatchingNotificationResult(
            intent_id,
            command.plan,
            kind,
            MatchingNotificationProjectionStatus.PROJECTED,
            delivery.task_id,
        )

    def _record_line_response(self, unit_of_work, token, decision, line_user_id,
                              idempotency_key, occurred_at, *, check_snapshot=False):
        token_hash = _token_hash(token)
        repository = unit_of_work.matching_notifications
        interaction = repository.interaction(token_hash, lock=False)
        if interaction is None:
            raise LookupError("matching interaction not found")
        state = _required_state(
            unit_of_work,
            str(interaction["case_no"]),
            int(interaction["plan_id"]),
            True,
        )
        interaction = repository.interaction(token_hash)
        if interaction is None:
            raise LookupError("matching interaction not found")
        if interaction.get("action_scope") == "customer_decision":
            self._validate_customer_decision_readiness(
                repository, interaction, state, decision, line_user_id, occurred_at,
                check_snapshot=check_snapshot, token_hash=token_hash,
            )
        else:
            _require_active_interaction(interaction, line_user_id, occurred_at, state)
        return _append_line_response(
            unit_of_work,
            interaction,
            state,
            decision,
            line_user_id,
            idempotency_key,
            occurred_at,
            token_hash,
        )


    def _validate_customer_decision_readiness(
        self, repository, interaction, state, decision, line_user_id, occurred_at,
        *, check_snapshot: bool, token_hash: str,
    ):
        _require_active_interaction(interaction, line_user_id, occurred_at, state)
        _require_customer_response_pending(state)
        if state.customer_line_user_id != line_user_id:
            raise MatchingRecipientMismatchError("LINE responder is no longer bound to the case")
        if decision != "accepted":
            return
        if not state.all_willing:
            raise MatchingDecisionNotReadyError("all caregivers must be willing")
        try:
            self._availability_validator(state)
        except ValueError as error:
            raise MatchingDecisionNotReadyError(_availability_blocker(error)) from error
        if check_snapshot:
            snapshot = repository.customer_confirmation_snapshot(state.plan.plan_id, token_hash, line_user_id)
            if not snapshot:
                raise MatchingDecisionNotReadyError("客戶確認資訊或服務日期尚未就緒，請重新確認。")
            if (
                any(key in snapshot for key in ("order_information_1", "order_information_2",
                                                "weekly_service_rows", "weekly_service_projection"))
                or snapshot.get("package_type") == "customer_confirmation"
            ):
                try:
                    current = repository.customer_confirmation_package(state.plan.case_no, state.plan.plan_id)
                except (LookupError, ValueError) as error:
                    raise MatchingDecisionNotReadyError("客戶確認資訊或服務日期尚未就緒，請重新確認。") from error
                if not _customer_confirmation_content_matches(snapshot, current):
                    raise MatchingCommunicationStaleError("客戶確認內容已變更，請重新寄送後再請客戶確認。")
            elif not (
                any(snapshot.get(key) == token_hash for key in
                    ("resume_reference", "staff_web_reference", "confirmation_reference"))
                and (snapshot.get("caregiver_resumes") or snapshot.get("staff_web_profile_ids"))
            ):
                raise MatchingDecisionNotReadyError("客戶確認資訊或服務日期尚未就緒，請重新確認。")


def _customer_confirmation_content_matches(
    snapshot: Mapping[str, Any], current: Mapping[str, Any],
) -> bool:
    info_two = "order_information_2"
    content_keys = ("order_information_1", info_two, "weekly_service_rows")
    modern = "weekly_service_projection" in snapshot
    if modern:
        content_keys = (*content_keys, "bank_account_info")
    if any(key not in snapshot or key not in current for key in content_keys):
        return False
    sent_content = {key: snapshot[key] for key in content_keys}
    current_content = {key: current[key] for key in content_keys}
    if not modern and snapshot.get("bank_account_info") is not None:
        sent_content["bank_account_info"] = snapshot["bank_account_info"]
        current_content["bank_account_info"] = current.get("bank_account_info")
    sent_info_two = sent_content[info_two]
    if (
        not modern
        and sent_info_two
        and all(item.get("line_sections") for item in sent_info_two)
        and not any(
            label == INGREDIENT_PURCHASE_SURVEY_FIELD
            for item in sent_info_two
            for section in item["line_sections"]
            for label, _ in section["rows"]
        )
    ):
        # Older table images disclosed only the rows that existed when they were sent.
        sent_content[info_two] = _legacy_information_two(sent_info_two)
        current_content[info_two] = _legacy_information_two(current_content[info_two])
    if fingerprint_payload(sent_content) == fingerprint_payload(current_content):
        return True
    # Before segment clamping, the same service dates were rendered as whole
    # natural weeks. Compare the complete legacy projection, not just totals.
    if not modern and "legacy_weekly_service_rows" in current:
        legacy_content = {**current_content, "weekly_service_rows": current["legacy_weekly_service_rows"]}
        return fingerprint_payload(sent_content) == fingerprint_payload(legacy_content)
    return False


def _legacy_information_two(items: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    return tuple({
        **{key: value for key, value in item.items() if key != "text"},
        "line_sections": tuple({
            **section,
            "rows": tuple(row for row in section["rows"] if row[0] != INGREDIENT_PURCHASE_SURVEY_FIELD),
        } for section in item["line_sections"]),
    } for item in items)


def _customer_installment_preview(value) -> CustomerConfirmationInstallmentPreview | None:
    if not isinstance(value, Mapping):
        return None
    return CustomerConfirmationInstallmentPreview(
        deposit_amount_ntd=int(value["deposit_amount_ntd"]),
        first_payment_amount_ntd=int(value["first_payment_amount_ntd"]),
        second_payment_amount_ntd=int(value["second_payment_amount_ntd"]),
        floor_fee_ntd=int(value["floor_fee_ntd"]),
        total_amount_ntd=int(value["total_amount_ntd"]),
    )


def _customer_information_preview(items, *, bank_account_info=None) -> tuple[CustomerConfirmationInformationPreview, ...]:
    result = tuple(
        CustomerConfirmationInformationPreview(
            segment_id=int(item["segment_id"]),
            staff_id=int(item["staff_id"]),
            staff_name=str(item["staff_name"]),
            text=str(item["text"]),
            line_sections=tuple(
                CandidateInformationSection(section["title"], section["rows"])
                for section in item["line_sections"]
            ),
        )
        for item in items
    )
    if result and bank_account_info is not None:
        from subsystems.line.table_image_contracts import customer_confirmation_bank_section

        bank = customer_confirmation_bank_section(bank_account_info)
        last = result[-1]
        result = (*result[:-1], replace(
            last, line_sections=(*last.line_sections, CandidateInformationSection(bank.title, bank.rows)),
        ))
    return result


def _required_state(unit_of_work, case_no, plan_id, lock):
    state = unit_of_work.matching_notifications.get_contact_state(case_no, plan_id, lock=lock)
    if state is None:
        raise LookupError("matching plan not found")
    if state.plan.case_no != case_no or state.plan.plan_id != plan_id:
        raise LookupError("matching contact state does not match the requested plan")
    return state


def _manual_customer_profiles_preview(
    unit_of_work,
    command,
    state,
    availability_validator,
):
    _require_sendable_state(state, command.plan.version)
    availability_validator(state)
    if not state.all_willing:
        raise MatchingDecisionNotReadyError("all caregivers must be willing")
    if state.customer_profiles_are_available:
        raise MatchingCommunicationConflictError(
            "customer profiles are already available"
        )
    profiles = unit_of_work.matching_notifications.customer_profile_facts(
        command.plan.plan_id
    )
    if not 1 <= len(profiles) <= 4 or len(profiles) != len(state.segments):
        raise MatchingDecisionNotReadyError(
            "customer profile count must match the formal plan"
        )
    return ManualCustomerProfilesPreview(
        state.plan,
        tuple(segment.segment_id for segment in state.segments),
        command.confirmation_method,
        command.reason,
        command.fingerprint,
    )


def _require_sendable_state(state, expected_version):
    _require_expected_state(state, expected_version)
    if not state.plan_is_active or state.plan_status != "proposed":
        raise MatchingCommunicationStaleError("matching plan is not active and proposed")
    if state.matching_blocker is not None:
        raise CandidateMatchingError(state.matching_blocker)
    if not matching_order_is_open(state.order_status, replacement_round=state.replacement_matching_open):
        raise MatchingCommunicationStaleError("order is no longer in negotiation")


def _require_customer_response_pending(state):
    _require_sendable_state(state, state.plan.version)
    if state.customer_decision not in {CustomerMatchingDecision.PENDING, CustomerMatchingDecision.CONTACT_REQUESTED}:
        raise MatchingCommunicationConflictError("customer recommendation was already decided")


def _require_expected_state(state, expected_version):
    if state.plan.version != expected_version:
        raise MatchingCommunicationStaleError("matching communication version is stale")


def _require_active_interaction(interaction, line_user_id, occurred_at, state):
    if str(interaction["recipient_line_user_id"]) != line_user_id.value:
        raise MatchingRecipientMismatchError("LINE responder does not match the recipient")
    reusable_caregiver_response = (
        interaction.get("action_scope") == "caregiver_willingness"
        and str(interaction["interaction_status"]) == "consumed"
    )
    customer_response = interaction.get("action_scope") == "customer_decision"
    reusable_customer_response = (
        customer_response
        and (
            str(interaction["interaction_status"]) == "expired"
            or (str(interaction["interaction_status"]) == "consumed"
                and state.customer_decision is CustomerMatchingDecision.CONTACT_REQUESTED)
        )
    )
    if str(interaction["interaction_status"]) != "active" and not (reusable_caregiver_response or reusable_customer_response):
        raise MatchingCommunicationStaleError("matching interaction is no longer active")
    if not customer_response and aware_datetime(interaction["expires_at_utc"]) <= occurred_at:
        raise MatchingCommunicationStaleError("matching interaction has expired")


# This stays cohesive so one parsed action maps to one domain rule and immutable fact.
def _append_line_response(unit_of_work, interaction, state, decision, line_user_id,
                          key, occurred_at, token_hash):
    scope = str(interaction["action_scope"])
    segment_id = interaction.get("segment_id")
    if scope == "caregiver_willingness":
        if decision not in {"willing", "unwilling"}:
            raise MatchingCommunicationConflictError("invalid caregiver response action")
        value = CaregiverWillingness(decision)
        segment = next(
            (item for item in state.segments if item.segment_id == int(segment_id)),
            None,
        )
        if segment is None:
            raise LookupError("matching segment not found")
        record_caregiver_willingness(
            segment.willingness, value,
            plan_is_active=state.plan_is_active,
            recipient_matches=segment.staff_line_user_id == line_user_id,
            customer_decision=state.customer_decision,
        )
        response_type = scope
    else:
        if decision not in {"accepted", "declined"}:
            raise MatchingCommunicationConflictError("invalid customer response action")
        value = CustomerMatchingDecision(decision)
        record_customer_decision(
            state.customer_decision, value,
            plan_is_active=state.plan_is_active,
            recipient_matches=state.customer_line_user_id == line_user_id,
            # A zero-pool compromise is itself the client-facing proposal;
            # it deliberately has no caregiver profile payload to deliver.
            profiles_are_available=(
                state.customer_profiles_are_available
                or (scope == "customer_decision" and segment_id is None)
            ),
        )
        response_type = scope
    return unit_of_work.matching_notifications.append_response(
        plan=state.plan,
        segment_id=int(segment_id) if segment_id is not None else None,
        response_type=response_type,
        response_value=value.value,
        source=MatchingResponseSource.LINE,
        actor_id=f"line:{line_user_id.value}",
        line_user_id=line_user_id,
        reason=None,
        idempotency_key=key,
        fingerprint=_response_fingerprint(
            state.plan.plan_id,
            segment_id,
            value.value,
            "line",
            actor_id=f"line:{line_user_id.value}",
        ),
        occurred_at=occurred_at,
        token_hash=None if scope == "caregiver_willingness" or interaction.get("interaction_status") == "consumed" else token_hash,
    )


# This stays cohesive so both manual decision types share the same audited write path.
def _manual_response_replay(unit_of_work, command, state):
    if command.caregiver_willingness is not None:
        value = command.caregiver_willingness.value
    else:
        value = command.customer_decision.value
    result = unit_of_work.matching_notifications.get_response_result(
        command.idempotency_key,
        _response_fingerprint(
            state.plan.plan_id,
            command.segment_id,
            value,
            "admin",
            actor_id=command.actor.actor_id,
            reason=command.reason,
            expected_version=command.expected_version.value,
        ),
    )
    if result is None:
        return None
    _require_manual_response_receipt(
        result,
        command,
        receipt_may_have_current_version=True,
    )
    return replace(
        result,
        plan=MatchingPlanReference(
            result.plan.case_no,
            result.plan.plan_id,
            command.expected_version.value + 1,
        ),
    )


def _require_manual_response_receipt(
    result,
    command,
    *,
    receipt_may_have_current_version: bool = False,
) -> None:
    if not isinstance(result, MatchingResponseResult):
        raise MatchingCommunicationConflictError(
            "matching response receipt does not match command identity"
        )
    if (
        result.plan.case_no != command.plan.case_no
        or result.plan.plan_id != command.plan.plan_id
        or result.segment_id != command.segment_id
        or result.idempotency_key != command.idempotency_key
    ):
        raise MatchingCommunicationConflictError(
            "matching response receipt does not match command identity"
        )
    if (
        result.source is not MatchingResponseSource.ADMIN
        or (
            command.caregiver_willingness is not None
            and (
                result.caregiver_willingness is not command.caregiver_willingness
                or result.customer_decision is not None
            )
        )
        or (
            command.customer_decision is not None
            and (
                result.customer_decision is not command.customer_decision
                or result.caregiver_willingness is not None
            )
        )
    ):
        raise MatchingCommunicationConflictError(
            "matching response receipt does not match command response"
        )
    if (
        not receipt_may_have_current_version
        and result.plan.version != command.plan.version + 1
    ):
        raise MatchingCommunicationConflictError(
            "matching response receipt does not match command plan"
        )


def _append_manual_response(unit_of_work, command, state, occurred_at):
    if command.caregiver_willingness is not None:
        segment = next(
            (item for item in state.segments if item.segment_id == command.segment_id),
            None,
        )
        if segment is None:
            raise LookupError("matching segment not found")
        value = record_caregiver_willingness(
            segment.willingness, command.caregiver_willingness,
            plan_is_active=state.plan_is_active,
            recipient_matches=True,
            allow_correction=True,
        )
        response_type = "caregiver_willingness"
    else:
        value = record_customer_decision(
            state.customer_decision, command.customer_decision,
            plan_is_active=state.plan_is_active,
            recipient_matches=True,
            # 人工補登已由內部操作者保存原因與 audit；不得被 LINE recipient／delivery 缺漏阻擋。
            profiles_are_available=True,
        )
        response_type = "customer_decision"
    return unit_of_work.matching_notifications.append_response(
        plan=state.plan,
        segment_id=command.segment_id,
        response_type=response_type,
        response_value=value.value,
        source=MatchingResponseSource.ADMIN,
        actor_id=command.actor.actor_id,
        line_user_id=None,
        reason=command.reason,
        idempotency_key=command.idempotency_key,
        fingerprint=_response_fingerprint(
            state.plan.plan_id,
            command.segment_id,
            value.value,
            "admin",
            actor_id=command.actor.actor_id,
            reason=command.reason,
            expected_version=command.expected_version.value,
        ),
        occurred_at=occurred_at,
    )


def _customer_confirmation_fingerprint(
    order_information_1: Any,
    order_information_2: Any,
    weekly_service_rows: Any,
    staff_web_profile_ids: Sequence[int],
    note: str | None,
    *,
    bank_account_info: Mapping[str, str] | None = None,
) -> str:
    return fingerprint_payload({
        "order_information_1": order_information_1,
        "order_information_2": order_information_2,
        "weekly_service_rows": weekly_service_rows,
        "staff_web_profile_ids": [int(item) for item in staff_web_profile_ids],
        "note": note,
        **({"bank_account_info": bank_account_info} if bank_account_info is not None else {}),
    })


def _matching_delivery(
    command, recipient, payload_json, intent_id, scheduled_at,
    *, delivery_key: IdempotencyKey | None = None,
):
    return LineDeliveryRequest(
        LineRecipient(LineRecipientType.USER, recipient),
        LineMessageKind.FLEX,
        payload_json,
        scheduled_at,
        delivery_key or IdempotencyKey(f"matching-delivery:{command.idempotency_key.value}"),
        command.correlation_id,
        "matching_notification_intent",
        str(intent_id),
    )


def _response_confirmation(result, recipient, correlation_id, scheduled_at, unit=None):
    text = matching_response_text(result.caregiver_willingness, result.customer_decision)
    from domains.line.canonical_payload import canonical_line_payload_json
    event_identity = correlation_id.value.removeprefix("line-event:").strip() if correlation_id.value.startswith("line-event:") else ""
    source_type = REPLY_ONLY_WEBHOOK_SOURCE if event_identity else "matching_response_event"
    source_identity = event_identity or str(result.event_id)
    return LineDeliveryRequest(
        LineRecipient(LineRecipientType.USER, recipient),
        LineMessageKind.TEXT,
        canonical_line_payload_json(configured_payload(unit, "matching-willing-received" if result.caregiver_willingness is not None else "matching-customer-accepted" if result.customer_decision is CustomerMatchingDecision.ACCEPTED else "matching-customer-response", {"type": "text", "text": text})),
        scheduled_at,
        IdempotencyKey(f"matching-response-confirmation:{result.event_id}"),
        correlation_id,
        source_type,
        source_identity,
    )



def _response_fingerprint(
    plan_id,
    segment_id,
    decision,
    source,
    *,
    actor_id,
    reason=None,
    expected_version=None,
):
    payload = {
        "plan_id": plan_id,
        "segment_id": segment_id,
        "decision": decision,
        "source": source,
        "actor_id": actor_id,
        "reason": reason,
    }
    if expected_version is not None:
        payload["expected_version"] = expected_version
    return fingerprint_payload(
        payload
    ).value


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def aware_datetime(value):
    if not isinstance(value, datetime):
        raise TypeError("matching interaction expiry is invalid")
    return value.replace(tzinfo=self_timezone()) if value.tzinfo is None else value


def self_timezone():
    from datetime import timezone
    return timezone.utc


def _validate_availability(
    state: MatchingContactState,
    facts_port: SegmentedAvailabilityFactsPort,
) -> None:
    result = search_segmented_caregiver_availability(
        case_no=state.plan.case_no,
        segment_count=len(state.segments),
        segment_drafts=[
            {
                "staff_id": segment.staff_id,
                # A single recommendation keeps its original inquiry lineage;
                # confirmation and reservation use the current saved Orders dates.
                **({"start_date": segment.assigned_start_date,
                    "end_date": segment.assigned_end_date} if len(state.segments) > 1 else {}),
            }
            for segment in state.segments
        ],
        as_of=SystemBusinessClock().today().isoformat(),
        facts_port=facts_port,
        include_candidate_options=False,
        include_occupancy_periods=True,
        # The formal plan already owns the selected recipients. Revalidate
        # schedule occupancy without reapplying candidate-search preferences.
        filter_policy={
            "region": False,
            "cooking": False,
            "preferred_service_days": False,
            "daily_service_hours": False,
        },
    )
    conflicts = tuple(item for item in result.get("conflicts", ()) if item.get("reason_code") not in NEGOTIATION_ADVISORY_REASONS | {"historical_reservation", "active_lock", "same_day_other_shift"})
    reasons = {item.get("reason_code") for item in conflicts}
    if reasons & _OCCUPANCY_LABELS.keys():
        periods = result.get("occupancy_periods", {})
        details = []
        for segment in state.segments:
            occupied = {
                (start, end, _OCCUPANCY_LABELS[reason])
                for item in conflicts
                if item.get("staff_id") == segment.staff_id
                and (reason := item.get("reason_code")) in _OCCUPANCY_LABELS
                for start, end in periods.get((segment.staff_id, item["work_date"], reason), ())
            }
            if occupied:
                start, end, label = min(occupied)
                more = f"（另有 {len(occupied) - 1} 個衝突區間）" if len(occupied) > 1 else ""
                details.append(f"{segment.staff_name}（{label}）{start} 至 {end}{more}")
        if details:
            raise MatchingOccupancyConflictError(
                f"正式方案中的月嫂目前檔期已有衝突：{'；'.join(details)}。請重新確認。"
            )
        # Treat undated clock evidence as a conservative block without claiming
        # a precise shift overlap in the formal send/confirm error.
        if any(
            item["reason_code"] in {"assignment", "schedule", "legacy_schedule"}
            and "service_start_at" in item and item["service_start_at"] is None
            for item in conflicts
        ):
            raise MatchingOccupancyTimePendingError(
                "時段待確認：既有占用缺少可追溯的服務時段，請核對月嫂檔期。"
            )
        raise MatchingDecisionNotReadyError("matching plan is no longer fully available")
    if "requires_review" in reasons:
        raise MatchingOccupancyTimePendingError("時段待確認：既有占用缺少可追溯的服務時段，請核對月嫂檔期。")
    if reasons - {"buffer", "coverage_gap", "draft_overlap", "outside_case_period"}:
        raise ValueError("matching availability source requires review")
    if reasons & {"coverage_gap", "draft_overlap", "outside_case_period"} or result.get("feasibility") != "complete":
        raise MatchingPlanDateMismatchError(
            "matching plan does not cover the current Orders service dates"
        )


def _availability_blocker(error: ValueError) -> str:
    if isinstance(error, MatchingPlanDateMismatchError) or str(error) == "current confirmed service dates mismatch":
        return "正式方案日期或分段與目前案件服務日期不一致，請重新確認服務日期與分段。"
    if isinstance(error, (MatchingOccupancyConflictError, MatchingOccupancyTimePendingError)):
        return str(error)
    if isinstance(error, MatchingDecisionNotReadyError):
        return "正式方案中的月嫂目前檔期已有衝突，請重新確認。"
    return "案件服務日期或正式方案資料無法驗證，請重新確認服務日期。"


__all__ = ["MatchingNotificationApplication"]


def matching_response_text(caregiver_willingness, customer_decision):
    if caregiver_willingness is not None:
        text = "已收到您的承接意願，工會人員會依流程與您聯繫。"
    elif customer_decision is CustomerMatchingDecision.CONTACT_REQUESTED:
        text = MATCHING_ASSISTANCE_DIRECTIONS
    elif customer_decision is CustomerMatchingDecision.ACCEPTED:
        text = "已收到您接受配對的回覆，後續由工會安排簽約。"
    else:
        text = "已收到您的配對選擇，工會人員會依流程與您聯繫。"
    return text
