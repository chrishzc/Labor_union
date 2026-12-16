"""
File: test_line_identity_stage4.py
Description: 驗證 webhook identity entry、verified platform root、flow 與人工 review binding。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from domains.line.identities import (
    LineIdentityFlowId,
    LineReviewRequestId,
    LineSourceType,
    LineUserId,
    LineWebhookEventId,
)
from domains.line.identity_binding import (
    LineBindingSubjectType,
    LineIdentityBindingSnapshot,
    LineIdentityBindingStatus,
)
from domains.line.identity_flow import (
    LineIdentityFlowConflict,
    LineIdentityFlowPurpose,
    LineIdentityFlowSnapshot,
    LineIdentityFlowStatus,
)
from domains.line.platform_user import LineFriendStatus, LinePlatformUserSnapshot
from domains.line.review import (
    LineReviewDecision,
    LineReviewSnapshot,
    LineReviewStatus,
    LineReviewType,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.line.capabilities import LineCapability, LineCapabilityDeniedError
from subsystems.line.identity_application import (
    LineIdentityApplication,
    LineIdentityAuthenticationError,
)
from subsystems.line.identity_contracts import (
    LineIdentityCandidate,
    LineIdentityCommandOutcome,
    OpenLineIdentityFlowResult,
    StaffIdentityProof,
)
from subsystems.line.identity_review_application import (
    LineIdentityReviewApplication,
    LineReviewDataConflictError,
)
from subsystems.line.review_contracts import (
    CreateLineReviewResult,
    DecideLineReviewCommand,
    LineReviewCommandOutcome,
    PreviewLineReviewDecisionCommand,
)
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers
from subsystems.line.service_help_application import LineServiceHelpApplication

NOW = datetime(2026, 8, 8, 12, tzinfo=timezone.utc)


class FakeUow:
    def __init__(self, **repositories) -> None:
        self.__dict__.update(repositories)
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self) -> None:
        self.committed = True


class RecordingRepository:
    def __init__(self) -> None:
        self.items = []

    def append(self, item):
        self.items.append(item)

    def enqueue(self, item):
        self.items.append(item)
        return item


def test_verified_liff_user_is_observed_before_identity_flow_open() -> None:
    operations = []

    class PlatformUsers:
        def ensure_verified_user(self, line_user_id):
            operations.append(("ensure_verified_user", line_user_id))
            return LinePlatformUserSnapshot(
                line_user_id,
                LineFriendStatus.UNKNOWN,
                ExpectedVersion(0),
            )

    class IdentityFlows:
        def open(self, command):
            assert operations == [("ensure_verified_user", command.line_user_id)]
            operations.append(("open_flow", command.line_user_id))
            return _opened_flow(command)

    uow = FakeUow(platform_users=PlatformUsers(), identity_flows=IdentityFlows())
    application = LineIdentityApplication(lambda: uow, lambda: NOW)

    result = application.open_flow(
        LineIdentityFlowPurpose.CUSTOMER_BINDING,
        LineUserId("U-verified"),
        IdempotencyKey("verified-flow:1"),
        CorrelationId("verified-flow:1"),
    )

    assert result.line_user_id == LineUserId("U-verified")
    assert operations == [
        ("ensure_verified_user", LineUserId("U-verified")),
        ("open_flow", LineUserId("U-verified")),
    ]
    assert uow.committed is True


def test_open_flow_never_mutates_selected_role_state() -> None:
    line_user_id = LineUserId("U-single-role-flow")

    class Identities:
        def list_by_user(self, *_):
            raise AssertionError("opening a flow must not inspect dual-role state")

        def selected_role(self, *_):
            raise AssertionError("opening a flow must not read selected role")

        def select_role(self, *_):
            raise AssertionError("opening a flow must not switch identity")

    class FlowRepository:
        def __init__(self):
            self.calls = 0

        def open(self, command):
            self.calls += 1
            result = _opened_flow(command)
            if self.calls == 2:
                return OpenLineIdentityFlowResult(
                    result.flow_id,
                    result.purpose,
                    result.line_user_id,
                    result.expires_at,
                    LineIdentityCommandOutcome.EXISTING,
                )
            return result

    flows = FlowRepository()
    uow = FakeUow(
        platform_users=SimpleNamespace(ensure_verified_user=lambda _: None),
        identity_flows=flows,
        identities=Identities(),
    )
    application = LineIdentityApplication(lambda: uow, lambda: NOW)

    for _ in range(2):
        application.open_flow(
            LineIdentityFlowPurpose.CUSTOMER_BINDING,
            line_user_id,
            IdempotencyKey("single-role-flow:1"),
            CorrelationId("single-role-flow:1"),
        )

    assert flows.calls == 2
    assert uow.committed is True


@pytest.mark.parametrize(
    "binding",
    [
        None,
        LineIdentityBindingSnapshot(
            LineUserId("U-not-staff"),
            LineIdentityBindingStatus.REVOKED,
            ExpectedVersion(2),
            LineBindingSubjectType.STAFF,
            "51",
        ),
    ],
)
def test_staff_self_service_flow_requires_current_staff_binding(binding) -> None:
    class Identities:
        def get(self, line_user_id, subject_type=None):
            assert line_user_id == LineUserId("U-not-staff")
            assert subject_type is LineBindingSubjectType.STAFF
            return binding

    uow = FakeUow(
        platform_users=SimpleNamespace(ensure_verified_user=lambda _: None),
        identity_flows=SimpleNamespace(
            open=lambda _command: pytest.fail("unauthorized staff flow must not open")
        ),
        identities=Identities(),
    )
    application = LineIdentityApplication(lambda: uow, lambda: NOW)

    with pytest.raises(
        LineIdentityAuthenticationError,
        match="staff_self_service_binding_required",
    ):
        application.open_flow(
            LineIdentityFlowPurpose.STAFF_SELF_SERVICE,
            LineUserId("U-not-staff"),
            IdempotencyKey("staff-self-service:unauthorized"),
            CorrelationId("staff-self-service:unauthorized"),
        )

    assert uow.committed is False


@pytest.mark.parametrize("message", (
    "我是月嫂", "我要綁定月嫂", "如果我是月嫂，要去哪裡看排班？", "服務登記",
    "綁定訂單", "綁定", "查詢訂單", "訂單查詢", "請問怎麼綁定訂單？",
))
def test_retired_identity_text_does_not_open_flow_or_queue_reply(message) -> None:
    def unexpected_flow(_command):
        pytest.fail("retired text must not open an identity flow")

    deliveries = RecordingRepository()
    platform_events = []
    uow = FakeUow(
        platform_users=SimpleNamespace(apply_friend_event=platform_events.append),
        identity_flows=SimpleNamespace(open=unexpected_flow),
        delivery_tasks=deliveries,
    )
    handler = LineWebhookIdentityHandlers(
        lambda: NOW,
        lambda purpose, flow_id: f"https://example.test/{purpose}/{flow_id}",
        service_help_application=LineServiceHelpApplication(lambda: NOW),
    )

    inbox = _message_inbox(message)
    assert handler.handle_reply_message(inbox, uow) is False
    handler.handle_message(inbox, uow)

    assert platform_events[0].line_user_id == LineUserId("U-staff")
    assert deliveries.items == []


@pytest.mark.parametrize("message", ("綁定工會帳號", "綁定後台帳號", "綁定system_admin"))
def test_default_admin_identity_commands_open_admin_flow(message, monkeypatch, tmp_path) -> None:
    from subsystems.line import navigation_catalog

    monkeypatch.setattr(navigation_catalog, "CATALOG_STORAGE_PATH", tmp_path / "aliases.json")
    deliveries = RecordingRepository()
    uow = FakeUow(
        platform_users=SimpleNamespace(apply_friend_event=lambda _: None),
        identity_flows=SimpleNamespace(open=lambda command: _opened_flow(command)),
        delivery_tasks=deliveries,
    )
    handler = LineWebhookIdentityHandlers(
        lambda: NOW,
        lambda flow_purpose, flow_id: f"https://example.test/{flow_purpose}/{flow_id}",
    )

    handler.handle_message(_message_inbox(message), uow)

    reply_text = json.loads(deliveries.items[0].payload_json)["text"]
    assert "https://example.test/admin_binding/" in reply_text
    assert "此連結將於 15 分鐘後失效" in reply_text
    assert "歡迎加入" not in reply_text


def test_staff_apply_binds_exact_unclaimed_match_without_manual_review() -> None:
    flow = _active_staff_flow()
    identities = PendingIdentityRepository()
    staff = StaffOwnerRepository()
    reviews = ReviewCreationRepository()
    deliveries = RecordingRepository()
    uow = FakeUow(
        identity_flows=FlowRepository(flow),
        identities=identities,
        staff=staff,
        reviews=reviews,
        delivery_tasks=deliveries,
        audit=RecordingRepository(),
        outbox=RecordingRepository(),
    )
    application = LineIdentityApplication(lambda: uow, lambda: NOW)
    proof = StaffIdentityProof("王月嫂", "A123456789", date(1980, 1, 2))
    preview = application.preview_staff(flow.flow_id, flow.line_user_id, proof)

    result = application.apply_staff(
        flow.flow_id,
        flow.line_user_id,
        proof,
        preview.expected_version,
        preview.preview_fingerprint,
        CorrelationId("staff-application:1"),
    )

    assert result.status.value == "bound"
    assert result.review_request_id is None
    assert staff.bind_calls == [("12", LineUserId("U-staff"), None)]
    assert identities.bound_claims[0].subject_type is LineBindingSubjectType.STAFF
    assert reviews.create_calls == []
    assert len(uow.outbox.items) == 1
    assert uow.committed is True
    assert deliveries.items == []


def test_validate_flow_rejects_expired_link_before_identity_form_is_shown() -> None:
    expired_flow = LineIdentityFlowSnapshot(
        LineIdentityFlowId("flow-expired"),
        LineIdentityFlowPurpose.STAFF_VERIFICATION,
        LineUserId("U-staff"),
        LineIdentityFlowStatus.ACTIVE,
        NOW,
        "staff-flow:expired",
    )
    application = LineIdentityApplication(
        lambda: FakeUow(identity_flows=FlowRepository(expired_flow)),
        lambda: NOW,
    )

    with pytest.raises(LineIdentityFlowConflict, match="expired"):
        application.validate_flow(
            expired_flow.flow_id,
            expired_flow.purpose,
            expired_flow.line_user_id,
        )


def test_review_approval_requires_capability_and_binds_in_one_uow() -> None:
    snapshot = _pending_staff_review()
    identities = ApprovalIdentityRepository(snapshot)
    staff = StaffOwnerRepository()
    reviews = ReviewDecisionRepository(snapshot)
    receipts = ReceiptRepository()
    uow = FakeUow(
        reviews=reviews,
        identities=identities,
        staff=staff,
        customers=SimpleNamespace(),
        admins=SimpleNamespace(),
        receipts=receipts,
        audit=RecordingRepository(),
        delivery_tasks=RecordingRepository(),
        outbox=RecordingRepository(),
    )
    application = LineIdentityReviewApplication(lambda: uow, lambda: NOW)
    command = _approve_command(LineCapability.IDENTITY_REVIEW.value)

    result = application.decide(command)

    assert result.snapshot.status is LineReviewStatus.APPROVED
    assert staff.bind_calls == [("12", LineUserId("U-staff"), None)]
    assert identities.bound is True
    assert reviews.decided is True
    assert receipts.items
    assert uow.delivery_tasks.items == []
    assert uow.committed is True

    denied = _approve_command()
    with pytest.raises(LineCapabilityDeniedError):
        application.decide(denied)


@pytest.mark.parametrize("decision,expected_count", [
    (LineReviewDecision.APPROVE, 1),
    (LineReviewDecision.REJECT, 0),
])
def test_customer_binding_notification_is_in_review_transaction_and_exact_replay_is_quiet(decision, expected_count):
    from domains.line.review import build_review_decision_candidate
    from domains.line.delivery import LineRecipientType

    snapshot = replace(_pending_staff_review(), review_type=LineReviewType.CLIENT_REBIND,
                       subject_type=LineBindingSubjectType.CUSTOMER, line_user_id=LineUserId("U-mother"))
    actor = ActorContext("admin:7", (LineCapability.IDENTITY_REVIEW.value,))
    candidate = build_review_decision_candidate(snapshot, decision, expected_version=snapshot.version,
                                               actor=actor, reason="資料核對完成")
    command = DecideLineReviewCommand(snapshot.request_id, decision, snapshot.version, actor,
        "資料核對完成", candidate.fingerprint, IdempotencyKey("customer-review:41"), CorrelationId("review:41"))

    class Identities(ApprovalIdentityRepository):
        def get(self, _, subject_type=None):
            return self.pending

        def revoke(self, *_):
            pass

    class Receipts(RecordingRepository):
        def get(self, key):
            return next((x for x in self.items if x.key == key), None)

    class Delivery(RecordingRepository):
        def enqueue(self, item):
            assert reviews.decided and receipts.items and not uow.committed
            return super().enqueue(item)

    reviews = ReviewDecisionRepository(snapshot)
    receipts = Receipts()
    delivery = Delivery()
    uow = FakeUow(reviews=reviews, identities=Identities(snapshot),
        customers=SimpleNamespace(bind_customer=lambda *_: None),
        receipts=receipts, audit=RecordingRepository(), delivery_tasks=delivery, outbox=RecordingRepository())
    service = LineIdentityReviewApplication(lambda: uow, lambda: NOW)

    assert service.decide(command).outcome is LineReviewCommandOutcome.CREATED
    assert uow.committed
    assert service.decide(command).outcome is LineReviewCommandOutcome.EXISTING
    assert len(delivery.items) == expected_count
    if expected_count:
        notice, = delivery.items
        assert notice.recipient.recipient_type is LineRecipientType.USER
        assert notice.recipient.identity == snapshot.line_user_id
        assert notice.idempotency_key.value == "customer-binding-approved:41"
        assert notice.source_aggregate_identity == "41:2"
        assert json.loads(notice.payload_json) == {"type": "text", "text": "您的 LINE 帳號已完成工會身分綁定。"}
    else:
        assert not uow.identities.bound


def test_delete_pending_review_records_audit_and_replays_without_delivery() -> None:
    snapshot = _pending_staff_review()
    calls = []
    reviews = SimpleNamespace(delete_pending=lambda *args: calls.append(args))

    class ReplayReceipts(RecordingRepository):
        def get(self, key):
            return next((item for item in self.items if item.key == key), None)

    uow = FakeUow(reviews=reviews, receipts=ReplayReceipts(), audit=RecordingRepository())
    app = LineIdentityReviewApplication(lambda: uow, lambda: NOW)
    actor = ActorContext("admin:1", (LineCapability.IDENTITY_REVIEW.value,))
    key = IdempotencyKey("remove-review")
    app.delete_pending(snapshot.request_id, snapshot.version, actor, key)
    app.delete_pending(snapshot.request_id, snapshot.version, actor, key)

    assert calls == [(snapshot.request_id, snapshot.version)]
    assert len(uow.audit.items) == 1
    with pytest.raises(LineReviewDataConflictError, match="刪除請求識別碼已被使用"):
        app.delete_pending(snapshot.request_id, ExpectedVersion(2), actor, key)


def test_review_rejection_exact_replay_keeps_one_receipt_without_delivery() -> None:
    snapshot = _pending_staff_review()

    class RejectIdentities(ApprovalIdentityRepository):
        def __init__(self, review) -> None:
            super().__init__(review)
            self.revocations = []

        def revoke(self, line_user_id, version, actor_id, key, correlation_id, subject_type):
            self.revocations.append(
                (line_user_id, version, actor_id, key, correlation_id, subject_type)
            )

    class ReplayReceipts(RecordingRepository):
        def get(self, key):
            return next((item for item in self.items if item.key == key), None)

    identities = RejectIdentities(snapshot)
    receipts = ReplayReceipts()
    deliveries = RecordingRepository()
    uow = FakeUow(
        reviews=ReviewDecisionRepository(snapshot),
        identities=identities,
        staff=StaffOwnerRepository(),
        customers=SimpleNamespace(),
        admins=SimpleNamespace(),
        receipts=receipts,
        audit=RecordingRepository(),
        delivery_tasks=deliveries,
        outbox=RecordingRepository(),
    )
    application = LineIdentityReviewApplication(lambda: uow, lambda: NOW)
    command = _reject_command()

    created = application.decide(command)
    replay = application.decide(command)

    assert created.outcome is LineReviewCommandOutcome.CREATED
    assert created.snapshot.status is LineReviewStatus.REJECTED
    assert replay.outcome is LineReviewCommandOutcome.EXISTING
    assert len(identities.revocations) == 1
    assert len(receipts.items) == 1
    assert deliveries.items == []


def test_review_decision_preview_is_zero_write_and_apply_rejects_stale_preview() -> None:
    snapshot = _pending_staff_review()
    uow = FakeUow(
        reviews=ReviewDecisionRepository(snapshot),
        identities=ApprovalIdentityRepository(snapshot),
        staff=StaffOwnerRepository(),
        customers=SimpleNamespace(),
        admins=SimpleNamespace(),
        receipts=ReceiptRepository(),
        audit=RecordingRepository(),
        delivery_tasks=RecordingRepository(),
        outbox=RecordingRepository(),
    )
    application = LineIdentityReviewApplication(lambda: uow, lambda: NOW)
    actor = ActorContext("admin:7", (LineCapability.IDENTITY_REVIEW.value,))

    preview = application.preview(
        PreviewLineReviewDecisionCommand(
            LineReviewRequestId(41),
            LineReviewDecision.APPROVE,
            ExpectedVersion(0),
            actor,
            "資料核對完成",
        )
    )

    assert preview.candidate.before_status is LineReviewStatus.PENDING
    assert preview.candidate.after_status is LineReviewStatus.APPROVED
    assert uow.committed is False

    stale = DecideLineReviewCommand(
        LineReviewRequestId(41),
        LineReviewDecision.APPROVE,
        ExpectedVersion(0),
        actor,
        "資料核對完成",
        fingerprint_payload({"stale": True}),
        IdempotencyKey("review-decision:stale"),
        CorrelationId("review:stale"),
    )
    with pytest.raises(LineReviewDataConflictError) as captured:
        application.decide(stale)

    assert captured.value.code == "line_review_preview_stale"
    assert uow.committed is False


def test_review_owner_drift_returns_specific_typed_conflict() -> None:
    snapshot = _pending_staff_review()
    uow = FakeUow(
        reviews=ReviewDecisionRepository(snapshot),
        identities=ApprovalIdentityRepository(snapshot),
        staff=ConflictingStaffOwnerRepository(),
        customers=SimpleNamespace(),
        admins=SimpleNamespace(),
        receipts=ReceiptRepository(),
        audit=RecordingRepository(),
        delivery_tasks=RecordingRepository(),
        outbox=RecordingRepository(),
    )
    application = LineIdentityReviewApplication(lambda: uow, lambda: NOW)

    with pytest.raises(LineReviewDataConflictError) as captured:
        application.decide(_approve_command(LineCapability.IDENTITY_REVIEW.value))

    assert captured.value.code == "staff_identity_binding_conflict"
    assert "月嫂目前綁定" in str(captured.value)
    assert uow.committed is False


class FlowRepository:
    def __init__(self, flow) -> None:
        self.flow = flow

    def get(self, _):
        return self.flow

    def consume(self, flow_id, purpose, line_user_id, _):
        assert (flow_id, purpose, line_user_id) == (
            self.flow.flow_id,
            self.flow.purpose,
            self.flow.line_user_id,
        )
        return self.flow


class PendingIdentityRepository:
    def __init__(self) -> None:
        self.saved_claims = []
        self.bound_claims = []
        self.bound = None

    def get_by_subject(self, *_):
        return None

    def get(self, _, subject_type=None):
        assert subject_type in {None, LineBindingSubjectType.STAFF}
        return self.bound

    def list_by_user(self, _):
        return () if self.bound is None else (self.bound,)

    def save_claim(self, claim, _):
        self.saved_claims.append(claim)
        return LineIdentityBindingSnapshot(
            claim.line_user_id,
            LineIdentityBindingStatus.PENDING_REVIEW,
            ExpectedVersion(1),
            claim.subject_type,
            claim.subject_reference,
        )

    def bind(self, claim, expected_version, *_):
        assert expected_version == ExpectedVersion(0)
        self.bound_claims.append(claim)
        self.bound = LineIdentityBindingSnapshot(
            claim.line_user_id,
            LineIdentityBindingStatus.BOUND,
            ExpectedVersion(1),
            claim.subject_type,
            claim.subject_reference,
        )
        return self.bound

    def reset_failure_streak(self, *_):
        return None


class StaffOwnerRepository:
    def __init__(self) -> None:
        self.bind_calls = []

    def resolve_staff(self, _):
        return LineIdentityCandidate(LineBindingSubjectType.STAFF, "12")

    def bind_staff(self, subject_reference, line_user_id, old_line_user_id):
        self.bind_calls.append((subject_reference, line_user_id, old_line_user_id))


class ConflictingStaffOwnerRepository(StaffOwnerRepository):
    def bind_staff(self, *_):
        raise RuntimeError("staff_identity_binding_conflict")


class ReviewCreationRepository:
    def __init__(self):
        self.create_calls = []

    def create(self, command):
        self.create_calls.append(command)
        snapshot = LineReviewSnapshot(
            LineReviewRequestId(41),
            command.review_type,
            LineReviewStatus.PENDING,
            ExpectedVersion(0),
            command.line_user_id,
            command.subject_type,
            command.subject_reference,
            command.request_fingerprint,
            command.evidence_json,
        )
        return CreateLineReviewResult(LineReviewCommandOutcome.CREATED, snapshot)


class ApprovalIdentityRepository:
    def __init__(self, review) -> None:
        self.pending = LineIdentityBindingSnapshot(
            review.line_user_id,
            LineIdentityBindingStatus.PENDING_REVIEW,
            ExpectedVersion(1),
            review.subject_type,
            review.subject_reference,
        )
        self.bound = False

    def get_by_subject(self, *_):
        return self.pending

    def get(self, _, subject_type=None):
        assert subject_type in {None, LineBindingSubjectType.STAFF}
        return self.pending

    def list_by_user(self, _):
        if not self.bound:
            return (self.pending,)
        return (
            LineIdentityBindingSnapshot(
                self.pending.line_user_id,
                LineIdentityBindingStatus.BOUND,
                ExpectedVersion(2),
                self.pending.subject_type,
                self.pending.subject_reference,
            ),
        )

    def bind(self, claim, expected_version, *_):
        assert expected_version == ExpectedVersion(1)
        self.bound = True
        return LineIdentityBindingSnapshot(
            claim.line_user_id,
            LineIdentityBindingStatus.BOUND,
            ExpectedVersion(2),
            claim.subject_type,
            claim.subject_reference,
        )


class ReviewDecisionRepository:
    def __init__(self, snapshot) -> None:
        self.snapshot = snapshot
        self.decided = False

    def get(self, _):
        return self.snapshot

    def decide(self, *_):
        self.decided = True


class ReceiptRepository(RecordingRepository):
    def get(self, _):
        return None


def _opened_flow(command):
    return OpenLineIdentityFlowResult(
        LineIdentityFlowId("flow-staff"),
        command.purpose,
        command.line_user_id,
        command.expires_at,
        LineIdentityCommandOutcome.CREATED,
    )


def _message_inbox(text):
    source = SimpleNamespace(source_type=LineSourceType.USER, user_id=LineUserId("U-staff"))
    event = SimpleNamespace(
        event_id=LineWebhookEventId("event-staff"),
        source=source,
        occurred_at=NOW,
        payload_json=json.dumps({"message": {"type": "text", "text": text}}),
    )
    return SimpleNamespace(event=event)


def _active_staff_flow():
    return LineIdentityFlowSnapshot(
        LineIdentityFlowId("flow-staff"),
        LineIdentityFlowPurpose.STAFF_VERIFICATION,
        LineUserId("U-staff"),
        LineIdentityFlowStatus.ACTIVE,
        NOW + timedelta(minutes=15),
        "staff-flow:1",
    )


def _pending_staff_review():
    return LineReviewSnapshot(
        LineReviewRequestId(41),
        LineReviewType.STAFF_VERIFICATION,
        LineReviewStatus.PENDING,
        ExpectedVersion(0),
        LineUserId("U-staff"),
        LineBindingSubjectType.STAFF,
        "12",
        fingerprint_payload({"review": 41}),
    )


def _approve_command(*capabilities):
    return DecideLineReviewCommand(
        LineReviewRequestId(41),
        LineReviewDecision.APPROVE,
        ExpectedVersion(0),
        ActorContext("admin:7", tuple(sorted(capabilities))),
        "資料核對完成",
        fingerprint_payload(
            {
                "request_id": 41,
                "review_type": "staff_verification",
                "decision": "approve",
                "expected_version": 0,
                "actor_id": "admin:7",
                "reason": "資料核對完成",
            }
        ),
        IdempotencyKey("review-decision:41"),
        CorrelationId("review:41"),
    )


def _reject_command():
    return DecideLineReviewCommand(
        LineReviewRequestId(41),
        LineReviewDecision.REJECT,
        ExpectedVersion(0),
        ActorContext("admin:7", (LineCapability.IDENTITY_REVIEW.value,)),
        "資料無法核對",
        fingerprint_payload(
            {
                "request_id": 41,
                "review_type": "staff_verification",
                "decision": "reject",
                "expected_version": 0,
                "actor_id": "admin:7",
                "reason": "資料無法核對",
            }
        ),
        IdempotencyKey("review-rejection:41"),
        CorrelationId("review-rejection:41"),
    )
