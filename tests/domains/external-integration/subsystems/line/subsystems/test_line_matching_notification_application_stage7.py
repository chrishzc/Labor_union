"""
File: test_line_matching_notification_application_stage7.py
Description: 驗證 Stage 7 matching LINE 通知與互動 durable intent。
"""

import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from domains.line.delivery import (
    LineDeliveryStatus,
    LineMessageKind,
    LineRecipientType,
)
from domains.line.identities import LineDeliveryTaskId, LineUserId
from domains.scheduling.matching_communication import (
    CaregiverWillingness,
    CustomerMatchingDecision,
    MatchingCommunicationConflictError,
    MatchingCommunicationStaleError,
    MatchingNotificationKind,
    MatchingPlanReference,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.line.delivery_contracts import LineDeliveryCommandOutcome
from subsystems.scheduling.matching_notification_application import (
    MatchingNotificationApplication,
)
from subsystems.scheduling.matching_notification_contracts import (
    ApplyManualCustomerProfilesCommand,
    ManualCustomerProfilesEvidence,
    ManualMatchingConfirmationMethod,
    MatchingContactState,
    MatchingResponseResult,
    MatchingSegmentContact,
    PreviewManualCustomerProfilesCommand,
    RecordManualMatchingResponseCommand,
    RequestCaregiverInformationCommand,
)

NOW = datetime(2026, 8, 9, tzinfo=timezone.utc)


class _MatchingRepository:
    def __init__(self, state) -> None:
        self.state = state
        self.intent_arguments = None
        self.interaction_arguments = None
        self.projection_arguments = None
        self.manual_profile_arguments = None

    def get_intent_result(self, key, fingerprint):
        return None

    def get_response_result(self, key, fingerprint):
        return None

    def interaction(self, token_hash, *, lock=True):
        return getattr(self, "_interaction_data", None)

    def get_contact_state(self, case_no, plan_id, *, lock=False):
        return self.state

    def get_manual_customer_profiles_result(self, key, fingerprint):
        return None

    def caregiver_card_facts(self, plan_id, segment_id, *, include_salary_trial=False):
        self.salary_trial_requested = include_salary_trial
        return {
            "case_no": "CASE-1",
            "start_date": "2026-09-01",
            "end_date": "2026-09-10",
            "city": "台北市",
            "service_type": "到府服務",
        }

    def customer_profile_facts(self, plan_id):
        return ({"id": 30, "name": "林月嫂"},)

    def append_manual_customer_profiles(self, **arguments):
        self.manual_profile_arguments = arguments
        return ManualCustomerProfilesEvidence(
            (61,),
            arguments["confirmation_method"],
            arguments["reason"],
            arguments["actor_id"],
            arguments["idempotency_key"],
            PreviewFingerprint(arguments["fingerprint"]),
        )

    def append_notification_intent(self, **arguments):
        self.intent_arguments = arguments
        return 31

    def open_interaction(self, **arguments):
        self.interaction_arguments = arguments

    def project_intent(self, *arguments):
        self.projection_arguments = arguments

    def append_response(self, **arguments):
        self.response_arguments = arguments
        return MatchingResponseResult(
            51,
            MatchingPlanReference(
                arguments["plan"].case_no,
                arguments["plan"].plan_id,
                arguments["plan"].version + 1,
            ),
            arguments["source"],
            customer_decision=CustomerMatchingDecision(arguments["response_value"]),
            segment_id=arguments["segment_id"],
            idempotency_key=arguments["idempotency_key"],
        )


class _DeliveryRepository:
    def __init__(
        self,
        outcomes: tuple[LineDeliveryCommandOutcome, ...] = (),
    ) -> None:
        self.requests = []
        self.outcomes = outcomes

    def enqueue(self, request):
        request_index = len(self.requests)
        self.requests.append(request)
        outcome = (
            self.outcomes[request_index]
            if request_index < len(self.outcomes)
            else LineDeliveryCommandOutcome.CREATED
        )
        return SimpleNamespace(
            outcome=outcome,
            task_id=LineDeliveryTaskId(41 + request_index),
        )


class _UnitOfWork:
    def __init__(
        self,
        state,
        delivery_outcomes: tuple[LineDeliveryCommandOutcome, ...] = (),
        active_group_targets=(),
    ) -> None:
        self.matching_notifications = _MatchingRepository(state)
        self.delivery_tasks = _DeliveryRepository(delivery_outcomes)
        self.runtime_monitor = SimpleNamespace(
            find_active_group_targets=lambda **_: active_group_targets
        )
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *arguments):
        return False

    def commit(self):
        self.committed = True


def _state():
    return MatchingContactState(
        MatchingPlanReference("CASE-1", 10, 0),
        "proposed",
        True,
        "洽談中",
        LineUserId("U-customer"),
        CustomerMatchingDecision.PENDING,
        None,
        (
            MatchingSegmentContact(
                20,
                1,
                30,
                "林月嫂",
                LineUserId("U-caregiver"),
                "2026-09-01",
                "2026-09-10",
                CaregiverWillingness.PENDING,
            ),
        ),
    )


@pytest.mark.parametrize("decision", [CustomerMatchingDecision.ACCEPTED, CustomerMatchingDecision.DECLINED])
@pytest.mark.parametrize("reason", ["", "電話確認客戶的正式決定"])
def test_manual_customer_decision_allows_optional_reason_without_line_delivery(decision, reason) -> None:
    unit_of_work = _UnitOfWork(_state())
    application = MatchingNotificationApplication(
        lambda: unit_of_work,
        lambda: NOW,
        availability_validator=lambda state: None,
    )
    command = RecordManualMatchingResponseCommand(
        MatchingPlanReference("CASE-1", 10, 0),
        None,
        None,
        decision,
        reason,
        ActorContext("admin:1", ("line.matching.override",)),
        ExpectedVersion(0),
        IdempotencyKey("manual-customer:1"),
        CorrelationId("manual-customer-correlation:1"),
    )

    result = application.record_manual_response(command)

    assert result.customer_decision is decision
    assert result.plan.version == 1
    assert unit_of_work.committed
    assert unit_of_work.matching_notifications.response_arguments["line_user_id"] is None
    assert unit_of_work.matching_notifications.response_arguments["reason"] == reason
    assert unit_of_work.matching_notifications.response_arguments["actor_id"] == "admin:1"
    assert unit_of_work.matching_notifications.intent_arguments is None
    assert unit_of_work.delivery_tasks.requests == []


@pytest.mark.parametrize("failure_stage", ["version", "writer", "replay_lookup", "commit"])
def test_manual_rejection_only_certifies_not_committed_after_replay_lookup(monkeypatch, failure_stage):
    from subsystems.scheduling.matching_notification_contracts import ManualMatchingResponseRejectedError

    unit_of_work = _UnitOfWork(_state())
    application = MatchingNotificationApplication(lambda: unit_of_work, lambda: NOW, availability_validator=lambda _: None)
    command = RecordManualMatchingResponseCommand(
        MatchingPlanReference("CASE-1", 10, 0), None, None, CustomerMatchingDecision.ACCEPTED, "",
        ActorContext("admin:1", ("line.matching.override",)), ExpectedVersion(0),
        IdempotencyKey("manual-customer-failure"), CorrelationId("manual-customer-failure"),
    )

    def fail(*_args, **_kwargs):
        raise ValueError("automatic_waiting_deposit_occupancy_conflict")

    if failure_stage == "version":
        from dataclasses import replace
        unit_of_work.matching_notifications.state = replace(_state(), plan=MatchingPlanReference("CASE-1", 10, 1))
    elif failure_stage == "commit":
        monkeypatch.setattr(unit_of_work, "commit", fail)
    else:
        monkeypatch.setattr(unit_of_work.matching_notifications,
                            "append_response" if failure_stage == "writer" else "get_response_result", fail)
    with pytest.raises(ValueError) as caught:
        application.record_manual_response(command)
    assert isinstance(caught.value, ManualMatchingResponseRejectedError) == (failure_stage == "version")
    assert not unit_of_work.committed


def test_manual_customer_profiles_requires_preview_and_appends_distinct_evidence() -> None:
    willing_state = replace(
        _state(),
        segments=(replace(_state().segments[0], willingness=CaregiverWillingness.WILLING),),
    )
    unit_of_work = _UnitOfWork(willing_state)
    application = MatchingNotificationApplication(
        lambda: unit_of_work,
        lambda: NOW,
        availability_validator=lambda state: None,
    )
    actor = ActorContext("admin:1", ("line.matching.override",))
    preview_command = PreviewManualCustomerProfilesCommand(
        willing_state.plan,
        ManualMatchingConfirmationMethod.PHONE,
        "已逐一向客戶說明正式方案內月嫂履歷",
        actor,
        ExpectedVersion(0),
    )

    preview = application.preview_manual_customer_profiles(preview_command)
    receipt = application.apply_manual_customer_profiles(
        ApplyManualCustomerProfilesCommand(
            willing_state.plan,
            preview.confirmation_method,
            preview.reason,
            actor,
            ExpectedVersion(0),
            preview.preview_fingerprint,
            IdempotencyKey("manual-profiles:1"),
            CorrelationId("manual-profiles-correlation:1"),
        )
    )

    assert preview.segment_ids == (20,)
    assert receipt.evidence.confirmation_method is ManualMatchingConfirmationMethod.PHONE
    assert receipt.replayed is False
    assert unit_of_work.matching_notifications.manual_profile_arguments["segment_ids"] == (20,)
    assert unit_of_work.committed is True


@pytest.mark.parametrize("kind,with_salary", (
    (MatchingNotificationKind.CAREGIVER_INFO_1, True),
    (MatchingNotificationKind.CAREGIVER_INFO_2, False),
))
def test_caregiver_card_intent_action_and_delivery_share_one_commit(kind, with_salary) -> None:
    unit_of_work = _UnitOfWork(_state())
    application = MatchingNotificationApplication(
        lambda: unit_of_work,
        lambda: NOW,
        token_factory=lambda: "safe-token-12345678901234567890",
        availability_validator=lambda state: None,
    )
    command = RequestCaregiverInformationCommand(
        MatchingPlanReference("CASE-1", 10, 0),
        20,
        kind,
        ActorContext("admin:1", ("line.matching.send",)),
        ExpectedVersion(0),
        IdempotencyKey("matching-info:1"),
        CorrelationId("correlation:1"),
    )

    result = application.request_caregiver_information(command)

    assert result.line_delivery_task_id == LineDeliveryTaskId(41)
    assert unit_of_work.matching_notifications.salary_trial_requested is with_salary
    assert unit_of_work.committed
    assert unit_of_work.matching_notifications.intent_arguments["recipient"] == LineUserId(
        "U-caregiver"
    )
    assert "safe-token" not in str(
        unit_of_work.matching_notifications.intent_arguments["payload_snapshot"]
    )
    request = unit_of_work.delivery_tasks.requests[0]
    assert request.message_kind.value == "flex"
    assert "matching:safe-token-12345678901234567890:willing" in request.payload_json
    assert unit_of_work.matching_notifications.projection_arguments[0] == 31


def test_record_line_response_accepted_only_acknowledges_customer_without_group_notification() -> None:
    state = _state()
    state = replace(state, segments=(replace(state.segments[0], willingness=CaregiverWillingness.WILLING),))
    unit_of_work = _UnitOfWork(
        state,
        active_group_targets=({"group_id": "C-group-target"},),
    )
    unit_of_work.matching_notifications._interaction_data = {
        "case_no": "CASE-1",
        "plan_id": 10,
        "recipient_line_user_id": "U-customer",
        "interaction_status": "active",
        "expires_at_utc": datetime(2026, 8, 10, tzinfo=timezone.utc),
        "action_scope": "customer_decision",
        "segment_id": None,
    }
    application = MatchingNotificationApplication(
        lambda: unit_of_work,
        lambda: NOW,
        availability_validator=lambda state: None,
    )

    result = application.record_line_response_in_unit_of_work(
        unit_of_work,
        token="token-12345678901234567890",
        decision="accepted",
        line_user_id=LineUserId("U-customer"),
        idempotency_key=IdempotencyKey("matching-postback:event-1"),
        correlation_id=CorrelationId("line-event:event-1"),
        occurred_at=NOW,
    )

    assert result.customer_decision is CustomerMatchingDecision.ACCEPTED
    assert len(unit_of_work.delivery_tasks.requests) == 1
    customer_confirmation = unit_of_work.delivery_tasks.requests[0]
    assert customer_confirmation.recipient.identity.value == "U-customer"
    assert customer_confirmation.message_kind == LineMessageKind.TEXT
    assert json.loads(customer_confirmation.payload_json)["text"] == "已收到您接受配對的回覆，後續由工會安排簽約。"


@pytest.mark.parametrize(("sent_purchase", "saved_diet", "stale"), [
    (None, "葷食", False),
    (None, "素食", True),
    ("自行準備", "葷食", False),
    ("需月嫂代購(實報實銷)", "葷食", True),
    ("待確認", "葷食", True),
])
def test_background_customer_acceptance_checks_the_sent_ingredient_purchase_row(
    sent_purchase: str | None, saved_diet: str, stale: bool,
) -> None:
    state = _state()
    state = replace(state, segments=(replace(state.segments[0], willingness=CaregiverWillingness.WILLING),))
    unit_of_work = _UnitOfWork(state)
    repository = unit_of_work.matching_notifications
    repository._interaction_data = {
        "case_no": "CASE-1",
        "plan_id": 10,
        "recipient_line_user_id": "U-customer",
        "interaction_status": "active",
        "expires_at_utc": datetime(2026, 8, 10, tzinfo=timezone.utc),
        "action_scope": "customer_decision",
        "segment_id": None,
    }

    def package(diet: str, purchase: str | None) -> dict[str, object]:
        rows = [("飲食習慣", diet)]
        if purchase is not None:
            rows.append(("代購食材", purchase))
        return {
            "order_information_1": (),
            "order_information_2": ({
                "segment_id": 20,
                "text": "\n".join(f"{label}：{value}" for label, value in rows),
                "line_sections": ({"title": "飲食與照護需求", "rows": tuple(rows)},),
            },),
            "weekly_service_rows": (),
        }

    repository.customer_confirmation_snapshot = lambda *_: json.loads(json.dumps(package("葷食", sent_purchase)))
    repository.customer_confirmation_package = lambda *_: package(saved_diet, "自行準備")
    application = MatchingNotificationApplication(lambda: unit_of_work, lambda: NOW, availability_validator=lambda _: None)

    def accept() -> MatchingResponseResult:
        return application.record_line_response_in_unit_of_work(
            unit_of_work,
            token="token-12345678901234567890",
            decision="accepted",
            line_user_id=LineUserId("U-customer"),
            idempotency_key=IdempotencyKey("matching-postback:event-1"),
            correlation_id=CorrelationId("line-event:event-1"),
            occurred_at=NOW,
            send_reply=False,
        )

    if stale:
        with pytest.raises(MatchingCommunicationStaleError):
            accept()
        assert not hasattr(repository, "response_arguments")
    else:
        assert accept().customer_decision is CustomerMatchingDecision.ACCEPTED
    assert unit_of_work.delivery_tasks.requests == []


def _registered_postback(monkeypatch):
    from unittest.mock import Mock
    from api.dependencies import line_worker_operation as runtime

    for name in (
        "get_service_help_faq_readers", "StaffLeaveCustomerCoordinationApplication",
        "LineOrderGroupApplication", "LineGroupHelperApplication",
        "LineCandidateContactPostbackApplication", "LineServiceHelpApplication",
        "LineFeedbackApplication", "MySqlSegmentedAvailabilityFactsRepository",
    ):
        monkeypatch.setattr(runtime, name, Mock())
    for name in ("StaffLeaveCustomerCoordinationApplication", "LineGroupHelperApplication", "LineCandidateContactPostbackApplication", "LineServiceHelpApplication"):
        getattr(runtime, name).return_value.handle_postback.return_value = False
        getattr(runtime, name).return_value.handle.return_value = False
    handlers, _ = runtime._event_handlers(lambda: NOW)
    return handlers["postback"]


def _matching_inbox(data):
    from domains.line.identities import LineSourceType

    return SimpleNamespace(event=SimpleNamespace(
        event_id=SimpleNamespace(value="followup-event-1"),
        event_type="postback",
        occurred_at=NOW,
        payload_json=json.dumps({"postback": {"data": data}}),
        source=SimpleNamespace(
            source_type=LineSourceType.USER, user_id=LineUserId("U-caregiver"),
        ),
    ))


def test_registered_matching_postback_uses_exact_token_bound_owner_identity(monkeypatch):
    from hashlib import sha256
    from unittest.mock import Mock, call

    token = "synthetic-matching-token-20"
    token_hash = sha256(token.encode()).hexdigest()
    state = _state()
    repo = Mock()
    repo.interaction.side_effect = lambda key, **_: {
        "case_no": "CASE-1", "plan_id": 10, "segment_id": 20,
        "recipient_line_user_id": "U-caregiver", "interaction_status": "active",
        "action_scope": "caregiver_willingness",
        "expires_at_utc": datetime(2026, 8, 10, tzinfo=timezone.utc),
    } if key == token_hash else None
    repo.get_contact_state.return_value = state
    repo.append_response.side_effect = lambda **args: MatchingResponseResult(
        51, args["plan"], args["source"],
        caregiver_willingness=CaregiverWillingness(args["response_value"]),
        segment_id=args["segment_id"], idempotency_key=args["idempotency_key"],
    )
    unit = SimpleNamespace(matching_notifications=repo, delivery_tasks=Mock())

    _registered_postback(monkeypatch)(_matching_inbox(f"matching:{token}:willing"), unit)

    assert repo.interaction.call_args_list == [call(token_hash, lock=False), call(token_hash)]
    repo.get_contact_state.assert_called_once_with("CASE-1", 10, lock=True)
    repo.append_response.assert_called_once()
    args = repo.append_response.call_args.kwargs
    assert (args["plan"].case_no, args["plan"].plan_id, args["segment_id"]) == ("CASE-1", 10, 20)
    assert args["response_type"] == "caregiver_willingness"
    assert args["response_value"] == "willing"
    assert args["actor_id"] == "line:U-caregiver"
    assert args["idempotency_key"].value == "matching-postback:followup-event-1"
    unit.delivery_tasks.enqueue.assert_called_once()


def test_registered_matching_postback_rejects_legacy_fields_without_segment(monkeypatch):
    from unittest.mock import Mock

    repo = Mock()
    unit = SimpleNamespace(matching_notifications=repo, delivery_tasks=Mock())

    _registered_postback(monkeypatch)(
        _matching_inbox("action=willing&case_no=CASE-1&plan_id=10"), unit,
    )

    assert repo.mock_calls == []
    assert unit.delivery_tasks.mock_calls == []
