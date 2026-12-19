"""Tests for shared deterministic LINE delivery idempotency across the 4 sending flows."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import (
    LineDeliveryRequest,
    LineDeliveryStatus,
    LineDeliveryTaskSnapshot,
    LineMessageKind,
    LineRecipient,
    LineRecipientType,
)
from domains.line.delivery_idempotency import (
    active_delivery_exists,
    daily_versioned_delivery_key,
    resolve_delivery_key,
    versioned_delivery_key,
)
from domains.line.identities import LineDeliveryTaskId, LineUserId
from domains.scheduling.matching_communication import (
    CaregiverWillingness,
    CustomerMatchingDecision,
    MatchingPlanReference,
)
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.client_finance.deposit_payment_query import DepositPayment
from subsystems.client_finance.overdue_payment_query import OverdueClientPayment
from subsystems.client_finance.payment_reminder_query import ClientPaymentReminderFacts
from subsystems.line.capabilities import LineCapability
from subsystems.line.deposit_notifications import DepositNotificationApplication
from subsystems.line.payment_overdue_reminders import (
    PaymentOverdueReminderApplication,
    ReminderRecipient,
)
from subsystems.orders.notification_continuation_query import OrderNotificationContinuationFacts
from subsystems.scheduling import candidate_contact_pool_workflow as candidate_workflow
from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
from subsystems.scheduling.matching_notification_contracts import (
    MatchingContactState,
    MatchingNotificationProjectionStatus,
    MatchingNotificationResult,
    MatchingSegmentContact,
    RequestCustomerProfilesCommand,
)


def _snapshot(
    task_id: int,
    key: IdempotencyKey,
    *,
    status: LineDeliveryStatus = LineDeliveryStatus.PENDING,
    source_aggregate_type: str = "test_source",
    source_aggregate_identity: str = "CASE-1",
    correlation_id: str = "corr-1",
) -> LineDeliveryTaskSnapshot:
    return LineDeliveryTaskSnapshot(
        task_id=LineDeliveryTaskId(task_id),
        request=LineDeliveryRequest(
            recipient=LineRecipient(LineRecipientType.USER, LineUserId("U" + "a" * 32)),
            message_kind=LineMessageKind.TEXT,
            payload_json=canonical_line_payload_json({"type": "text", "text": "hello"}),
            scheduled_at=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
            idempotency_key=key,
            correlation_id=CorrelationId(correlation_id),
            source_aggregate_type=source_aggregate_type,
            source_aggregate_identity=source_aggregate_identity,
        ),
        status=status,
        completed_attempts=0,
    )


class _InMemoryDeliveryRepo:
    def __init__(self) -> None:
        self.tasks_by_key: dict[str, LineDeliveryTaskSnapshot] = {}
        self.enqueued: list[LineDeliveryRequest] = []
        self._next_id = 1

    def get_by_idempotency_key(self, key: IdempotencyKey, *, lock: bool = False) -> LineDeliveryTaskSnapshot | None:
        return self.tasks_by_key.get(key.value)

    def enqueue(self, request: LineDeliveryRequest) -> LineDeliveryTaskSnapshot:
        existing = self.tasks_by_key.get(request.idempotency_key.value)
        if existing is not None:
            return existing
        snapshot = LineDeliveryTaskSnapshot(
            task_id=LineDeliveryTaskId(self._next_id),
            request=request,
            status=LineDeliveryStatus.PENDING,
            completed_attempts=0,
        )
        self._next_id += 1
        self.tasks_by_key[request.idempotency_key.value] = snapshot
        self.enqueued.append(request)
        return snapshot

    def set_status(self, task_id: int, status: LineDeliveryStatus) -> None:
        for key, snapshot in list(self.tasks_by_key.items()):
            if snapshot.task_id.value == task_id:
                self.tasks_by_key[key] = replace(snapshot, status=status)
                return
        raise AssertionError(f"task {task_id} not found")


def test_versioned_and_daily_delivery_keys_are_deterministic_bounded_and_taipei_aware():
    key_a = versioned_delivery_key("deposit-reminder", target="115000100", version=3)
    key_b = versioned_delivery_key("deposit-reminder", target="115000100", version="3")
    key_c = versioned_delivery_key("deposit-reminder", target="115000100", version=3, content_fingerprint="abc")
    key_d = versioned_delivery_key("deposit-reminder", target="115000101", version=3)

    assert isinstance(key_a, IdempotencyKey)
    assert len(key_a.value) <= 191
    assert key_a == key_b
    assert key_a != key_c
    assert key_a != key_d

    same_day_morning_utc = datetime(2026, 12, 18, 0, 1, tzinfo=timezone.utc)
    same_day_late_taipei_in_utc = datetime(2026, 12, 18, 15, 59, tzinfo=timezone.utc)  # 23:59 Asia/Taipei
    next_day_taipei_in_utc = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)  # 00:00 Asia/Taipei next day
    explicit_taipei = datetime(2026, 12, 18, 23, 59, tzinfo=timezone(timedelta(hours=8)))

    k1 = daily_versioned_delivery_key("payment-overdue", target="ob-1", version="5000:2026-12-01", now=same_day_morning_utc)
    k2 = daily_versioned_delivery_key("payment-overdue", target="ob-1", version="5000:2026-12-01", now=same_day_late_taipei_in_utc)
    k3 = daily_versioned_delivery_key("payment-overdue", target="ob-1", version="5000:2026-12-01", now=explicit_taipei)
    k4 = daily_versioned_delivery_key("payment-overdue", target="ob-1", version="5000:2026-12-01", now=next_day_taipei_in_utc)

    assert k1 == k2 == k3
    assert k4 != k1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (LineDeliveryStatus.PENDING, True),
        (LineDeliveryStatus.PROCESSING, True),
        (LineDeliveryStatus.SENT, True),
        (LineDeliveryStatus.RETRYABLE_FAILED, True),
        (LineDeliveryStatus.FAILED, False),
        (LineDeliveryStatus.CANCELLED, False),
    ],
)
def test_active_delivery_exists_tracks_terminal_vs_active_statuses(status, expected):
    assert active_delivery_exists(None) is False
    snap = _snapshot(1, IdempotencyKey("k1"), status=status)
    assert active_delivery_exists(snap) is expected


def test_resolve_delivery_key_replays_active_and_allocates_retry_after_failed_or_cancelled():
    repo = _InMemoryDeliveryRepo()
    base = versioned_delivery_key("test-scope", target="T-1", version=1)

    resolved_key, existing = resolve_delivery_key(repo, base)
    assert resolved_key == base
    assert existing is None

    repo.tasks_by_key[base.value] = _snapshot(10, base, status=LineDeliveryStatus.SENT)
    resolved_key, existing = resolve_delivery_key(repo, base)
    assert resolved_key == base
    assert existing is not None and existing.task_id.value == 10

    repo.tasks_by_key[base.value] = _snapshot(10, base, status=LineDeliveryStatus.FAILED)
    retry_key_1, existing_1 = resolve_delivery_key(repo, base)
    assert retry_key_1 == IdempotencyKey(f"{base.value}:r:10")
    assert existing_1 is None

    repo.tasks_by_key[retry_key_1.value] = _snapshot(11, retry_key_1, status=LineDeliveryStatus.CANCELLED)
    retry_key_2, existing_2 = resolve_delivery_key(repo, base)
    assert retry_key_2 == IdempotencyKey(f"{base.value}:r:11")
    assert existing_2 is None

    repo.tasks_by_key[retry_key_2.value] = _snapshot(12, retry_key_2, status=LineDeliveryStatus.PENDING)
    replayed_key, existing_3 = resolve_delivery_key(repo, base)
    assert replayed_key == retry_key_2
    assert existing_3 is not None and existing_3.task_id.value == 12


def test_matching_customer_confirmation_dedupes_different_client_keys_without_revoking(monkeypatch):
    monkeypatch.setattr(
        "subsystems.scheduling.matching_notification_application.customer_confirmation_card",
        lambda *args, **kwargs: canonical_line_payload_json({"type": "text", "text": "confirm"}),
    )
    monkeypatch.setattr(
        "subsystems.line.table_image_messages.with_table_images",
        lambda card, *args, **kwargs: card,
    )
    delivery_repo = _InMemoryDeliveryRepo()
    revoke_calls: list[int] = []
    appends: list[IdempotencyKey] = []

    class FakeMatchingRepo:
        def __init__(self) -> None:
            self.plan = MatchingPlanReference("CASE-MC-1", 10, 2)
            self.state = MatchingContactState(
                self.plan,
                "proposed",
                True,
                "洽談中",
                LineUserId("U" + "b" * 32),
                CustomerMatchingDecision.PENDING,
                None,
                (
                    MatchingSegmentContact(
                        20,
                        1,
                        30,
                        "月嫂甲",
                        LineUserId("U" + "c" * 32),
                        "2026-12-20",
                        "2027-01-10",
                        CaregiverWillingness.WILLING,
                    ),
                ),
            )
            self.note_version = "note-1"

        def get_intent_result(self, key, fingerprint, *, lock=False):
            return None

        def get_contact_state(self, case_no, plan_id, *, lock=False):
            return self.state

        def customer_profile_facts(self, plan_id):
            return [{"id": 30, "name": "月嫂甲"}]

        def customer_confirmation_package(self, plan_id, case_no):
            return {
                "profiles": ({"id": 30, "name": "月嫂甲"},),
                "order_information_1": (
                    {"line_sections": ({"title": "客戶付款約定", "rows": (("訂金金額", "12,000"),)},)},
                ),
                "order_information_2": (
                    {"line_sections": ({"title": "其他約定", "rows": (("備註", self.note_version),)},)},
                ),
                "weekly_service_rows": (
                    {
                        "week_number": 1,
                        "week_start_date": "2026-12-20",
                        "week_end_date": "2026-12-26",
                        "service_hours_per_day": 9,
                        "weekly_work_days": 5,
                        "weekly_hours": 45,
                    },
                ),
            }

        def revoke_customer_interactions(self, plan_id):
            revoke_calls.append(plan_id)

        def append_notification_intent(self, **kwargs):
            appends.append(kwargs["idempotency_key"])
            return len(appends)

        def open_interaction(self, **kwargs):
            return None

        def project_intent(self, intent_id, task_id, projected_at):
            return None

    matching_repo = FakeMatchingRepo()
    token_counter = iter(["tok-1", "tok-2", "tok-3", "tok-4"])

    class FakeUow:
        matching_notifications = matching_repo
        delivery_tasks = delivery_repo

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def commit(self):
            pass

    app = MatchingNotificationApplication(
        lambda: FakeUow(),
        lambda: datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc),
        availability_validator=lambda _state: None,
        token_factory=lambda: next(token_counter),
        staff_web_profile_url=lambda staff_id, token: f"https://example.test/staff/{staff_id}?t={token}",
    )

    actor_1 = ActorContext("admin-1", (LineCapability.MATCHING_SEND.value,))
    actor_2 = ActorContext("admin-2", (LineCapability.MATCHING_SEND.value,))

    res_1 = app.request_customer_confirmation(
        RequestCustomerProfilesCommand(
            matching_repo.plan,
            "請確認推薦資訊",
            actor_1,
            ExpectedVersion(2),
            IdempotencyKey("ui-uuid-1"),
            CorrelationId("corr-1"),
        )
    )
    res_2 = app.request_customer_confirmation(
        RequestCustomerProfilesCommand(
            matching_repo.plan,
            "請確認推薦資訊",
            actor_2,
            ExpectedVersion(2),
            IdempotencyKey("ui-uuid-2"),
            CorrelationId("corr-2"),
        )
    )

    assert res_1.line_delivery_task_id == res_2.line_delivery_task_id == LineDeliveryTaskId(1)
    assert len(delivery_repo.enqueued) == 1
    assert len(revoke_calls) == 1  # Second click did NOT revoke the active interaction token.

    # Changed content (e.g. note) creates a new delivery task.
    res_3 = app.request_customer_confirmation(
        RequestCustomerProfilesCommand(
            matching_repo.plan,
            "請確認更新後推薦資訊",
            actor_2,
            ExpectedVersion(2),
            IdempotencyKey("ui-uuid-3"),
            CorrelationId("corr-3"),
        )
    )
    assert res_3.line_delivery_task_id == LineDeliveryTaskId(2)
    assert len(delivery_repo.enqueued) == 2

    # When task 1 is marked FAILED, retrying the original note allocates a retry key and enqueues a new task.
    delivery_repo.set_status(1, LineDeliveryStatus.FAILED)
    res_4 = app.request_customer_confirmation(
        RequestCustomerProfilesCommand(
            matching_repo.plan,
            "請確認推薦資訊",
            actor_2,
            ExpectedVersion(2),
            IdempotencyKey("ui-uuid-4"),
            CorrelationId("corr-4"),
        )
    )
    assert res_4.line_delivery_task_id == LineDeliveryTaskId(3)
    assert len(delivery_repo.enqueued) == 3


def test_candidate_information_resend_dedupes_identical_preview_fingerprint_and_allows_retry_on_failure(monkeypatch):
    delivery_repo = _InMemoryDeliveryRepo()

    class Cursor:
        rowcount = 1

        def __init__(self) -> None:
            self.current = None
            self.next_event_id = 50
            self.events: list[tuple] = []

        @property
        def lastrowid(self) -> int:
            return self.next_event_id

        def execute(self, statement, params=()):
            if "AS blocker FROM orders" in statement:
                self.current = {"blocker": None}
            elif "SELECT p.id AS pool_id" in statement:
                self.current = {
                    "pool_id": 3,
                    "staff_id": 7,
                    "order_status": "洽談中",
                    "line_user_id": "U" + "d" * 32,
                    "service_start_date": date(2026, 12, 20),
                    "service_end_date": date(2026, 12, 21),
                    "order_start_date": date(2026, 12, 20),
                    "order_end_date": date(2026, 12, 21),
                    "coverage_fingerprint": "cov-1",
                    "active_marker": 1,
                    "candidate_status": "active",
                }
            elif "SELECT id,pool_id,candidate_id,event_type" in statement:
                self.current = None
            elif "SELECT id FROM caregiver_candidate_contact_events" in statement:
                self.current = {"id": 49}
            elif statement.lstrip().startswith("INSERT INTO caregiver_candidate_contact_events"):
                self.next_event_id += 1
                self.events.append((statement, params))
            else:
                self.current = None

        def fetchone(self):
            return self.current

        def fetchall(self):
            return [{"service_date": date(2026, 12, 20)}, {"service_date": date(2026, 12, 21)}]

    class DeliveryAdapter:
        def __init__(self, _conn) -> None:
            pass

        def get_by_idempotency_key(self, key, *, lock=False):
            return delivery_repo.get_by_idempotency_key(key, lock=lock)

        def enqueue(self, request):
            return delivery_repo.enqueue(request)

    monkeypatch.setattr(candidate_workflow, "_require_current_candidate", lambda *a: {"staff_id": 7})
    monkeypatch.setattr(candidate_workflow, "_coverage_fingerprint", lambda *a: "cov-1")
    monkeypatch.setattr(
        candidate_workflow,
        "_information_package_preview",
        lambda _conn, _case, _cid, *, service_period, **_kw: (
            SimpleNamespace(
                preview_fingerprint=f"fp-{service_period[0]}",
                documents=(SimpleNamespace(info_type=1, staff_name="月嫂甲", line_sections=()),),
            ),
            {"type": "text", "text": "info"},
        ),
    )
    monkeypatch.setattr(candidate_workflow, "with_table_images", lambda card, *a, **kw: card)
    monkeypatch.setattr(candidate_workflow, "configured_message_payload", lambda _c, _k, card, _v: card)
    monkeypatch.setattr(candidate_workflow, "MySqlLineDeliveryTaskRepository", DeliveryAdapter)

    cursor = Cursor()
    r1 = candidate_workflow._send_information_in_transaction(
        object(), cursor, "CASE-CP-1", 17, "admin-1", "ui-resend-uuid-1", "fp-2026-12-20", True
    )
    r2 = candidate_workflow._send_information_in_transaction(
        object(), cursor, "CASE-CP-1", 17, "admin-2", "ui-resend-uuid-2", "fp-2026-12-20", True
    )
    assert r1["status"] == "queued" and r1["line_task_id"] == 1
    assert r2["status"] == "idempotent_replay" and r2["line_task_id"] == 1
    assert len(delivery_repo.enqueued) == 1
    assert len(cursor.events) == 1

    # When task 1 fails, resending the same fingerprint allocates a retry key and enqueues task 2.
    delivery_repo.set_status(1, LineDeliveryStatus.FAILED)
    r3 = candidate_workflow._send_information_in_transaction(
        object(), cursor, "CASE-CP-1", 17, "admin-2", "ui-resend-uuid-3", "fp-2026-12-20", True
    )
    assert r3["status"] == "queued" and r3["line_task_id"] == 2
    assert len(delivery_repo.enqueued) == 2


def test_deposit_reminder_dedupes_within_taipei_day_and_allows_next_day_version_or_failure_retry():
    delivery_repo = _InMemoryDeliveryRepo()
    current_now = [datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)]  # 10:00 Asia/Taipei
    current_payment = [
        DepositPayment(
            case_no="115000300",
            obligation_identity="dep-ob-1",
            obligation_version=2,
            amount_ntd=12000,
            due_date=date(2026, 12, 25),
            virtual_account="12345678901234",
            settlement_identity=None,
            received_on=None,
        )
    ]

    class FakeDepositUow:
        delivery_tasks = delivery_repo

        def __init__(self) -> None:
            self.deposit_payments = SimpleNamespace(get=lambda case_no, lock=False: current_payment[0])
            self.deposit_notifications = SimpleNamespace(
                contract_completed=lambda case_no, lock=False: True,
                customer_line_user_id=lambda case_no, lock=False: "U" + "e" * 32,
            )
            self.payment_reminder_notifications = SimpleNamespace(pending=lambda _identity: False)
            self.audit = SimpleNamespace(append=Mock())
            self.commit = Mock()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    app = DepositNotificationApplication(
        lambda: FakeDepositUow(),
        lambda: current_now[0],
        liff_id="liff-123",
        bank_code="807",
    )
    actor_1 = ActorContext("admin-1", (LineCapability.TASK_SEND.value,))
    actor_2 = ActorContext("admin-2", (LineCapability.TASK_SEND.value,))

    assert app.send_reminder("115000300", 2, IdempotencyKey("front-uuid-1"), actor_1) == (1, "pending")
    # Same Taipei day, same obligation_version, completely different actor and frontend UUID -> replay task 1.
    assert app.send_reminder("115000300", 2, IdempotencyKey("front-uuid-2"), actor_2) == (1, "pending")
    assert len(delivery_repo.enqueued) == 1

    # Failed task allows retry even on the same Taipei day & version.
    delivery_repo.set_status(1, LineDeliveryStatus.FAILED)
    assert app.send_reminder("115000300", 2, IdempotencyKey("front-uuid-3"), actor_1) == (2, "pending")
    assert len(delivery_repo.enqueued) == 2

    # Next Taipei day allows sending again for the same obligation_version.
    current_now[0] = datetime(2026, 12, 18, 16, 1, tzinfo=timezone.utc)  # 2026-12-19 00:01 Asia/Taipei
    assert app.send_reminder("115000300", 2, IdempotencyKey("front-uuid-4"), actor_1) == (3, "pending")

    # Bumped obligation_version on the same Taipei day produces a distinct task.
    current_payment[0] = replace(current_payment[0], obligation_version=3)
    assert app.send_reminder("115000300", 3, IdempotencyKey("front-uuid-5"), actor_1) == (4, "pending")
    assert len(delivery_repo.enqueued) == 4


@pytest.mark.parametrize("case_scope", [False, True])
def test_payment_overdue_and_case_reminders_dedupe_within_taipei_day_and_allow_next_day_or_failure_retry(case_scope):
    delivery_repo = _InMemoryDeliveryRepo()
    current_now = [datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)]
    current_payment = [
        OverdueClientPayment(
            case_no="115000400",
            payment_stage="first",
            obligation_identity="first-ob-1",
            projection_version=4,
            obligation_event_id=9,
            due_date=date(2026, 12, 15),
            remaining_amount_ntd=24000,
        )
    ]

    class FakeOverdueUow:
        delivery_tasks = delivery_repo

        def __init__(self) -> None:
            recipient = ReminderRecipient(
                LineRecipient(LineRecipientType.USER, LineUserId("U" + "f" * 32)),
                0,
            )
            self.payment_overdue_reminders = SimpleNamespace(
                payment=lambda obligation_identity, lock=False: current_payment[0],
                recipient=lambda case_no, lock=False: recipient,
                has_pending=lambda *a, **kw: False,
                case_facts=lambda case_no: (
                    ClientPaymentReminderFacts(
                        current_payment[0],
                        date(2026, 12, 18),
                        True,
                        "服務中",
                        OrderNotificationContinuationFacts(),
                    ),
                ),
            )
            self.audit = SimpleNamespace(append=Mock())
            self.commit = Mock()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    app = PaymentOverdueReminderApplication(lambda: FakeOverdueUow(), lambda: current_now[0])
    call = app.send_case if case_scope else app.send
    actor_1 = ActorContext("admin-1")
    actor_2 = ActorContext("admin-2")

    assert call(current_payment[0], "ui-key-1", actor_1) == (1, "pending")
    assert call(current_payment[0], "ui-key-2", actor_2) == (1, "pending")
    assert len(delivery_repo.enqueued) == 1

    delivery_repo.set_status(1, LineDeliveryStatus.FAILED)
    assert call(current_payment[0], "ui-key-3", actor_1) == (2, "pending")
    assert len(delivery_repo.enqueued) == 2

    current_now[0] = datetime(2026, 12, 18, 16, 1, tzinfo=timezone.utc)
    assert call(current_payment[0], "ui-key-4", actor_1) == (3, "pending")

    changed = replace(current_payment[0], remaining_amount_ntd=18000)
    current_payment[0] = changed
    assert call(changed, "ui-key-5", actor_1) == (4, "pending")
    assert len(delivery_repo.enqueued) == 4
