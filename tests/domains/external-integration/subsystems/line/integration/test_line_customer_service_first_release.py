"""
File: test_line_customer_service_first_release.py
Description: 驗證客服、Rich Menu、LIFF 與 durable LINE delivery 第一版 canonical 邊界。
"""

from datetime import date, datetime, timezone
from contextlib import nullcontext
import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from api.routes import line_identity
from api.routes import line_mobile_admin
from api.routes.customer_service import router as customer_service_router
from api.schemas.line_identity import LineIdentityFlowOpenRequest
from domains.customer_service.ticket import (
    CustomerServiceCategory,
    CustomerServiceStatus,
    CustomerServiceTransitionError,
    transition_ticket,
)
from domains.line.faq_chat_layout import FaqButton, FaqCardView, FaqLayout, FaqPreview
from domains.line.identities import LineSourceType, LineUserId
from shared_kernel.migration_release import load_migration_release_manifest
from subsystems.line.service_help_application import LineServiceHelpApplication
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers


PROJECT_ROOT = Path(__file__).resolve().parents[6]


class DeliveryTasks:
    def __init__(self):
        self.requests = []

    def enqueue(self, request):
        self.requests.append(request)


class CustomerServiceRepository:
    def __init__(self):
        self.messages = []

    def create_or_append(self, command):
        self.messages.append(command)
        return SimpleNamespace(ticket_id=31)

    def latest_client_case(self, _line_user_id):
        return None


class Audit:
    def __init__(self):
        self.intents = []

    def append(self, intent):
        self.intents.append(intent)


class ReplyProvider:
    def __init__(self):
        self.calls = []

    def reply(self, reply_token, message):
        self.calls.append((reply_token, message))
        raise AssertionError("service-help must not call LINE provider before commit")


def _inbox(event_id="event-1"):
    return SimpleNamespace(
        event=SimpleNamespace(
            event_id=SimpleNamespace(value=event_id),
            source=SimpleNamespace(
                source_type=LineSourceType.USER, user_id=LineUserId("U123456789"),
            ),
            payload_json=json.dumps({"replyToken": f"reply-{event_id}"}),
        )
    )


def _unit_of_work():
    return SimpleNamespace(
        delivery_tasks=DeliveryTasks(),
        customer_service=CustomerServiceRepository(),
        audit=Audit(),
    )


def test_customer_service_ticket_state_machine_rejects_backwards_transition():
    assert transition_ticket(CustomerServiceStatus.WAITING, CustomerServiceStatus.HANDLING) is CustomerServiceStatus.HANDLING
    with pytest.raises(CustomerServiceTransitionError):
        transition_ticket(CustomerServiceStatus.RESOLVED, CustomerServiceStatus.HANDLING)
    with pytest.raises(CustomerServiceTransitionError):
        transition_ticket(CustomerServiceStatus.HANDLING, CustomerServiceStatus.WAITING)


def test_service_help_menu_is_a_canonical_flex_delivery():
    unit_of_work = _unit_of_work()
    application = LineServiceHelpApplication(
        lambda: datetime(2026, 8, 11, tzinfo=timezone.utc),
        faq_layout=SimpleNamespace(published_layout=FaqLayout),
    )

    handled = application.handle(_inbox(), unit_of_work, LineUserId("U123456789"), "常見問題")

    assert handled is True
    assert len(unit_of_work.delivery_tasks.requests) == 1
    request = unit_of_work.delivery_tasks.requests[0]
    assert request.message_kind.value == "flex"
    assert request.idempotency_key.value == "service-help:menu:event-1"
    assert "customer-service:handoff:confirm" not in request.payload_json
    assert "target=ai_assistant" not in request.payload_json
    assert "月嫂身分認證" not in request.payload_json


def test_service_help_never_uses_reply_token_before_durable_delivery():
    unit_of_work = _unit_of_work()
    provider = ReplyProvider()
    assert "reply_provider" not in inspect.signature(LineServiceHelpApplication).parameters
    application = LineServiceHelpApplication(
        lambda: datetime(2026, 8, 11, tzinfo=timezone.utc),
        faq_layout=SimpleNamespace(published_layout=FaqLayout),
    )

    handled = application.handle(_inbox(), unit_of_work, LineUserId("U123456789"), "常見問題")

    assert handled is True
    assert provider.calls == []
    assert len(unit_of_work.delivery_tasks.requests) == 1
    request = unit_of_work.delivery_tasks.requests[0]
    assert request.message_kind.value == "flex"
    assert request.idempotency_key.value == "service-help:menu:event-1"


def test_old_handoff_postback_background_path_is_inert():
    unit_of_work = _unit_of_work()
    application = LineServiceHelpApplication(
        lambda: datetime(2026, 8, 11, tzinfo=timezone.utc)
    )

    handled = application.handle_postback(
        _inbox("event-2"),
        unit_of_work,
        LineUserId("U123456789"),
        "customer-service:handoff:confirm",
    )

    assert handled is False
    assert unit_of_work.customer_service.messages == []
    assert unit_of_work.audit.intents == []
    assert unit_of_work.delivery_tasks.requests == []


def test_service_help_accepts_canonical_progress_command_and_uses_approved_copy():
    def preview(category_id):
        assert category_id == "payment_subsidy"
        return FaqPreview(FaqCardView(
            category_id, "費用與補助", "", "詢問 AI 客服",
            (FaqButton("qa-fee", "費用說明", "正式問題", "正式答案"),),
        ), ())

    unit_of_work = _unit_of_work()
    application = LineServiceHelpApplication(
        lambda: datetime(2026, 8, 11, tzinfo=timezone.utc),
        faq_layout=SimpleNamespace(preview_published=preview),
    )

    handled = application.handle(_inbox("event-4"), unit_of_work, LineUserId("U123456789"), "查詢服務進度")

    assert handled is True
    assert "預約與登記" in unit_of_work.delivery_tasks.requests[0].payload_json

    application.handle(_inbox("event-5"), unit_of_work, LineUserId("U123456789"), "收費與補助")

    fee_payload = json.loads(unit_of_work.delivery_tasks.requests[1].payload_json)
    [button] = fee_payload["contents"]["body"]["contents"]
    assert button["action"] == {"type": "postback", "data": "faq:v1:question:qa-fee", "label": "費用說明"}


def test_service_registration_text_does_not_reply():
    unit_of_work = _unit_of_work()
    application = LineServiceHelpApplication(lambda: datetime(2026, 8, 11, tzinfo=timezone.utc))

    handled = application.handle(_inbox("event-registration"), unit_of_work, LineUserId("U123456789"), "服務登記")

    assert handled is False
    assert unit_of_work.delivery_tasks.requests == []


def test_unbound_progress_directs_to_rich_menu_without_creating_binding_flow():
    unit_of_work = _unit_of_work()
    unit_of_work.identity_flows = SimpleNamespace(open=lambda _: pytest.fail("progress must not open an identity flow"))
    application = LineServiceHelpApplication(lambda: datetime(2026, 8, 11, tzinfo=timezone.utc))

    handled = application.handle(_inbox("event-6"), unit_of_work, LineUserId("U123456789"), "查詢服務進度")

    assert handled is True
    [reply] = unit_of_work.delivery_tasks.requests
    assert "訪客圖文選單點選「預約與登記」" in reply.payload_json
    assert "https://" not in reply.payload_json


def test_webhook_handler_delegates_service_help_to_the_injected_owner_workflow():
    service_help = _RecordingServiceHelpApplication()
    handler = LineWebhookIdentityHandlers(
        lambda: datetime(2026, 8, 11, tzinfo=timezone.utc),
        lambda _purpose, _flow_id: "https://example.test/identity",
        service_help_application=service_help,
    )
    inbox = SimpleNamespace(
        event=SimpleNamespace(
            event_id=SimpleNamespace(value="event-3"),
            occurred_at=datetime(2026, 8, 11, tzinfo=timezone.utc),
            payload_json='{"message":{"type":"text","text":"常見問題"}}',
            source=SimpleNamespace(
                source_type=SimpleNamespace(value="user"),
                user_id=LineUserId("U123456789"),
            ),
        )
    )
    unit_of_work = SimpleNamespace(platform_users=SimpleNamespace(apply_friend_event=lambda _event: None))

    handler.handle_message(inbox, unit_of_work)

    assert service_help.calls == [("U123456789", "常見問題")]


class _RecordingServiceHelpApplication:
    def __init__(self):
        self.calls = []

    def handle(self, _inbox, _unit_of_work, line_user_id, text):
        self.calls.append((line_user_id.value, text))
        return True


def test_first_release_schema_has_versioned_ticket_and_append_only_events():
    schema = (PROJECT_ROOT / "db/schema_parts/185_customer_service_runtime.sql").read_text(encoding="utf-8")
    assert "version BIGINT NOT NULL" in schema
    assert "customer_service_ticket_events" in schema
    assert "UNIQUE KEY uq_customer_service_event_key" in schema
    assert "active_marker" in schema


def test_stage11_migration_manifest_hashes_customer_service_artifacts():
    path = PROJECT_ROOT / "db/migration_releases/labor_union_2026_08_11_line_stage11_v1.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    artifacts = [*manifest["artifacts"], manifest["descriptor_artifact"]]
    for artifact in artifacts:
        content = (PROJECT_ROOT / artifact["relative_path"]).read_bytes()
        assert hashlib.sha256(content).hexdigest() == artifact["sha256"]


def test_stage11_manifest_is_accepted_by_the_canonical_loader():
    path = (
        PROJECT_ROOT
        / "db/migration_releases/labor_union_2026_08_11_line_stage11_v1.json"
    )
    manifest = load_migration_release_manifest(path, PROJECT_ROOT)
    artifact_names = [item.artifact.name for item in manifest.schema_artifacts]
    assert artifact_names == ["185_customer_service_runtime.sql"]


def test_customer_context_uses_canonical_identity_binding_ssot():
    repository = (
        PROJECT_ROOT / "infrastructure/mysql/customer_service_repository.py"
    ).read_text(encoding="utf-8")
    assert "FROM line_identity_role_bindings b" in repository
    assert "FROM line_identity_bindings b" not in repository
    assert "WHERE c.line_user_id=%s" not in repository


def test_merge_menu_copy_uses_canonical_entry_and_verified_staff_liff_targets():
    menu = json.loads(
        (PROJECT_ROOT / "config/line_menu.json").read_text(encoding="utf-8")
    )
    identity = (PROJECT_ROOT / "line/static/identity.html").read_text(encoding="utf-8")
    staff_orders = (PROJECT_ROOT / "line/static/staff_order_search.html").read_text(encoding="utf-8")
    action_uris = {
        button["action"]["uri"]
        for menu_definition in menu["menus"]
        for button in menu_definition["buttons"]
        if button.get("action", {}).get("type") == "uri"
    }
    message_texts = {
        button["action"]["text"]
        for menu_definition in menu["menus"]
        for button in menu_definition["buttons"]
        if button.get("action", {}).get("type") == "message"
    }
    customer_menu = next(item for item in menu["menus"] if item["id"] == "customer_menu")
    customer_quadrants = [
        (
            button["label"],
            button["action"]["type"],
            button["action"].get("text"),
            button["action"].get("uri") or button["action"].get("data"),
        )
        for button in customer_menu["buttons"]
    ]
    assert "?entry=gateway" in action_uris or "?entry=registration" in action_uris
    assert "?target=registration" not in action_uris
    assert "?target=faq" not in action_uris  # FAQ is a tab of the merged LIFF entry.
    assert "常見問題" in message_texts
    assert "服務說明" not in message_texts
    assert "常見問答" not in message_texts
    assert customer_menu["size"] == {"width": 2500, "height": 843}
    assert customer_quadrants == [
        ("案件資訊", "postback", None, "customer:case-information"),
        ("常見問題", "message", "常見問題", None),
    ]
    assert "?target=staff_order_search" in action_uris
    assert "?target=staff_schedule" in action_uris
    assert "?target=staff_baby_log" not in action_uris
    assert "?target=staff_payout" in action_uris
    assert "flow_id=${encodeURIComponent(flowId)}" in identity
    assert "development_line_user_id" not in staff_orders
    assert "userId" not in staff_orders


def test_staff_self_service_exposes_leave_flow_and_retires_baby_log():
    schedule = (
        PROJECT_ROOT / "line/static/staff_schedule.html"
    ).read_text(encoding="utf-8")
    assert not (PROJECT_ROOT / "line/static/staff_baby_log.html").exists()

    assert "/api/v1/line/staff-self-service/leave-results/" in schedule
    assert "leaveResultPost('propose'," in schedule
    assert "submitPostponeProposal" in schedule
    assert '/leave-requests/preview' not in schedule
    assert 'confirmLeave' not in schedule
    assert "LINE provider" not in schedule
    assert 'params.get("userId")' not in schedule
    assert 'searchParams.get("userId")' not in schedule
    assert 'development_line_user_id: ""' in schedule


def test_identity_flow_requires_and_forwards_client_idempotency_key(monkeypatch):
    recorded = {}

    class _IdentityApplication:
        def open_flow(self, purpose, line_user_id, idempotency_key, correlation_id):
            recorded.update(
                purpose=purpose.value,
                line_user_id=line_user_id.value,
                idempotency_key=idempotency_key.value,
                correlation_id=correlation_id.value,
            )
            return SimpleNamespace(
                flow_id=SimpleNamespace(value="flow-1"),
                purpose=purpose,
                expires_at=datetime(2026, 8, 11, tzinfo=timezone.utc),
            )

    monkeypatch.setattr(
        line_identity,
        "_verified_line_user_id",
        lambda _payload: LineUserId("U123456789"),
    )
    monkeypatch.setattr(
        line_identity,
        "get_line_identity_application",
        lambda: _IdentityApplication(),
    )
    payload = LineIdentityFlowOpenRequest(
        purpose="staff_self_service",
        idempotency_key="staff-self-service:browser-session-1",
    )

    response = line_identity.open_identity_flow(payload)

    assert response.data.flow_id == "flow-1"
    assert recorded["idempotency_key"] == "staff-self-service:browser-session-1"
    with pytest.raises(ValidationError):
        LineIdentityFlowOpenRequest(purpose="staff_self_service")


def test_deferred_history_records_legacy_paths_that_must_not_return():
    history = (PROJECT_ROOT / "document/架構重整/03_追蹤清單與證據/LINE_merge功能未移植_history_20260811.md").read_text(encoding="utf-8")
    assert "query string `userId`" in history
    assert "人工 Preview／Apply" in history
    assert "直接 UPDATE clients" in history


def test_mobile_admin_actor_comes_from_verified_current_line_binding(monkeypatch):
    monkeypatch.setattr(
        line_mobile_admin,
        "get_liff_token_verifier",
        lambda: SimpleNamespace(
            verify=lambda _: SimpleNamespace(line_user_id=LineUserId("U-admin"))
        ),
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "open_line_unit_of_work",
        lambda: nullcontext(SimpleNamespace(admins=SimpleNamespace(
            get_linked_admin=lambda _: SimpleNamespace(
                admin_user_id=7,
                display_name="Reviewer",
                role="line_viewer",
            )
        ))),
    )

    principal, actor = line_mobile_admin._mobile_admin_context("verified-token")

    assert principal.id == 7
    assert principal.username == "admin:7"
    assert principal.linked_line_user_id == "U-admin"
    assert actor.actor_id == "admin:7"
    assert "line.identity.review" in actor.permission_scope
    assert "line_viewer" not in actor.permission_scope


def test_customer_service_preview_apply_routes_keep_legacy_patch_as_retired_guard():
    routes = {
        (route.path, method)
        for route in customer_service_router.routes
        for method in route.methods
    }

    assert ("/api/v1/customer-service/tickets/{ticket_id}", "PATCH") in routes
    assert (
        "/api/v1/customer-service/tickets/{ticket_id}/update/preview",
        "POST",
    ) in routes
    assert (
        "/api/v1/customer-service/tickets/{ticket_id}/update/apply",
        "POST",
    ) in routes


def test_customer_menu_case_information_postback_replies_flex_card(monkeypatch):
    """實際點擊客戶選單時回覆案情，輸入相同文字時不查詢。"""
    from domains.line.identities import LineWebhookEventId, LineSourceType
    from domains.line.delivery import LineMessageKind

    now = datetime(2026, 11, 16, 8, 30, tzinfo=timezone.utc)
    handlers = LineWebhookIdentityHandlers(lambda: now, lambda p, f: f"https://example.com/liff?p={p}&f={f}")

    def make_inbox(postback_data=None, text_msg=None, user_id="U-customer-test"):
        if postback_data:
            payload = {"postback": {"data": postback_data}}
        else:
            payload = {"message": {"type": "text", "text": text_msg}}
        event = SimpleNamespace(
            event_id=LineWebhookEventId("evt-case-info-test"),
            source=SimpleNamespace(source_type=LineSourceType.USER, user_id=LineUserId(user_id)),
            occurred_at=now,
            payload_json=json.dumps(payload),
        )
        return SimpleNamespace(event=event)

    card_payload = {
        "type": "flex",
        "altText": "案件 115000179 服務條件與費用約定",
        "contents": {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": []}},
    }
    monkeypatch.setattr("subsystems.line.webhook_identity_handlers.load_case_information_card",
                        lambda _, case_no, **kwargs: card_payload if case_no == "115000179" and kwargs.get("include_client_verification") is True else None)
    rows = iter(({"subject_reference": "21"}, {"case_no": "115000179"}))
    uow = SimpleNamespace(
        delivery_tasks=DeliveryTasks(),
        _connection=SimpleNamespace(cursor=lambda: nullcontext(SimpleNamespace(
            execute=lambda *_: None, fetchone=lambda: next(rows),
        ))),
        platform_users=SimpleNamespace(apply_friend_event=lambda _: None),
    )

    # 1. Postback 點擊【案件資訊】
    inbox_pb = make_inbox(postback_data="customer:case-information")
    assert handlers.handle_reply_postback(inbox_pb, uow) is True
    assert len(uow.delivery_tasks.requests) == 1
    req1 = uow.delivery_tasks.requests[0]
    assert req1.message_kind is LineMessageKind.FLEX
    assert "115000179" in req1.payload_json

    for text in ("案件資訊", "服務條件與費用"):
        inbox_msg = make_inbox(text_msg=text)
        assert handlers.handle_reply_message(inbox_msg, uow) is False
        handlers.handle_message(inbox_msg, uow)
    assert uow.delivery_tasks.requests == [req1]


def test_customer_menu_case_information_unbound_and_no_case_guidance():
    """驗證未綁定或無案件時回覆友善引導文字。"""
    from domains.line.identities import LineWebhookEventId, LineSourceType
    from domains.line.delivery import LineMessageKind

    now = datetime(2026, 11, 16, 8, 30, tzinfo=timezone.utc)
    handlers = LineWebhookIdentityHandlers(lambda: now, lambda p, f: f"https://example.com/liff?p={p}&f={f}")

    event = SimpleNamespace(
        event_id=LineWebhookEventId("evt-unbound-test"),
        source=SimpleNamespace(source_type=LineSourceType.USER, user_id=LineUserId("U-unbound")),
        occurred_at=now,
        payload_json=json.dumps({"postback": {"data": "customer:case-information"}}),
    )
    inbox = SimpleNamespace(event=event)

    uow_unbound = SimpleNamespace(
        delivery_tasks=DeliveryTasks(),
        _connection=SimpleNamespace(cursor=lambda: nullcontext(SimpleNamespace(
            execute=lambda *_: None,
            fetchone=lambda: None,
        ))),
    )
    assert handlers.handle_reply_postback(inbox, uow_unbound) is True
    assert len(uow_unbound.delivery_tasks.requests) == 1
    req = uow_unbound.delivery_tasks.requests[0]
    assert req.message_kind is LineMessageKind.TEXT
    assert "預約與登記" in req.payload_json


@pytest.mark.parametrize(
    ("contract_completed", "saved_dates", "signing_date"),
    [
        pytest.param(False, (), None, id="before-signing"),
        pytest.param(False, (date(2027, 3, 7), date(2027, 3, 18)), None, id="before-signing-saved-dates"),
        pytest.param(False, (date(2027, 3, 7), date(2027, 3, 18)), date(2027, 3, 1), id="manual-signing-date"),
        pytest.param(True, (date(2027, 3, 7), date(2027, 3, 18)), None, id="signed"),
        pytest.param(True, (date(2027, 3, 7), date(2027, 3, 18)), date(2027, 3, 1), id="signed-with-manual-date"),
    ],
)
def test_customer_menu_and_group_share_both_live_sheets_and_contract_status(
    monkeypatch, contract_completed, saved_dates, signing_date,
):
    from contextlib import closing
    import sqlite3
    from domains.line.identities import LineWebhookEventId
    from infrastructure.mysql.contract_signing_date_repository import MySqlContractSigningDateRepository
    from shared_kernel.identities import ActorContext, CorrelationId
    from domains.line.order_group import LineOrderGroupBindingStatus
    from infrastructure.mysql import order_information_repository
    from infrastructure.mysql.deposit_notification_repository import MySqlDepositNotificationRepository
    from subsystems.client_finance import virtual_account_resolution
    from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE
    from subsystems.line.group_helper_application import LineGroupHelperApplication

    case_no = "116000001"
    account = "7" * 14
    case = {
        "case_no": case_no, "client_name": "測試客戶", "client_address": "測試服務地址",
        "planned_start_date": date(2027, 3, 5), "planned_end_date": date(2027, 3, 20),
    }
    queries = []
    # Exercise the real date-write SQL against a disposable database, then use its
    # readback in the customer projection. The remainder of the LINE facts are synthetic.
    with closing(sqlite3.connect(":memory:")) as storage:
        storage.execute("CREATE TABLE orders(case_no TEXT PRIMARY KEY, contract_signing_date DATE)")
        storage.execute("INSERT INTO orders VALUES (?, ?)", (case_no, "2027-02-28"))

        class SigningCursor:
            def execute(self, sql, params):
                storage.execute(sql.replace("%s", "?"), tuple(
                    value.isoformat() if isinstance(value, date) else value for value in params
                ))

        signing_repo = MySqlContractSigningDateRepository(
            SimpleNamespace(cursor=lambda: nullcontext(SigningCursor()))
        )
        signing_repo.save_signing_date(
            case_no, contract_signing_date=signing_date, new_deposit_due_date=None,
            actor=ActorContext("admin:synthetic"), correlation_id=CorrelationId("synthetic-signing-date"),
        )
        storage.commit()
        saved = storage.execute(
            "SELECT contract_signing_date FROM orders WHERE case_no=?", (case_no,)
        ).fetchone()[0]
        persisted_signing_date = date.fromisoformat(saved) if saved else None
        assert persisted_signing_date == signing_date

    class Cursor:
        def execute(self, sql, params):
            queries.append((sql, params))
            self.sql = sql

        def fetchone(self):
            if self.sql.startswith("SELECT subject_reference"):
                return {"subject_reference": "21"}
            if self.sql.startswith("SELECT o.case_no FROM orders o WHERE o.client_id="):
                return {"case_no": case_no}
            if self.sql == order_information_repository._CASE_SQL:
                row = dict(case)
                if "o.contract_signing_date" in self.sql:
                    row["contract_signing_date"] = persisted_signing_date
                return row
            if "event_type='contract_completed'" in self.sql:
                assert "flow.contract_identity=o.contract_identity" in self.sql
                return {"case_no": case_no} if contract_completed else None
            pytest.fail(f"Unexpected query {self.sql}")

        def fetchall(self):
            if self.sql == order_information_repository._ASSIGNMENTS_SQL:
                if contract_completed:
                    return [{"staff_name": "測試月嫂", "status": "active",
                             "assigned_start_date": case["planned_start_date"],
                             "assigned_end_date": case["planned_end_date"]}]
                return []
            if self.sql == order_information_repository._ACTIVE_PLAN_STAFF_SQL:
                return [{"staff_name": "測試月嫂"}]
            if "FROM confirmed_service_date_versions v" in self.sql:
                assert "v.is_current=1" in self.sql and queries[-1][1] == (case_no,)
                return [{"service_date": day} for day in saved_dates]
            if "FROM holidays" in self.sql and "holiday_name" in self.sql:
                expected_range = ((min(saved_dates), max(saved_dates))
                                  if saved_dates and not contract_completed
                                  else (case["planned_start_date"], case["planned_end_date"]))
                assert queries[-1][1] == expected_range
                return [{"holiday_date": date(2027, 3, 10), "holiday_name": "測試節日"}]
            pytest.fail(f"Unexpected query {self.sql}")

    monkeypatch.setattr(order_information_repository, "_apply_explicit_rate_correction", lambda _, row, __: row)
    monkeypatch.setattr(order_information_repository, "_merge_contract_payment_facts",
                        lambda _, __, facts, **_kwargs: facts.update(
                            deposit_amount=5000, deposit_due_date=date(2027, 3, 3)))
    bank_reads = []
    monkeypatch.setattr(virtual_account_resolution, "resolve_case_virtual_account",
                        lambda _, value: bank_reads.append(value) or ({"virtual_account": account} if value == case_no else {}))

    connection = SimpleNamespace(cursor=lambda: nullcontext(Cursor()))
    uow = SimpleNamespace(
        _connection=connection,
        order_information=order_information_repository.MySqlOrderInformationRepository(connection),
        deposit_notifications=MySqlDepositNotificationRepository(connection),
        delivery_tasks=DeliveryTasks(),
    )
    now = datetime(2026, 11, 16, 8, 30, tzinfo=timezone.utc)
    handlers = LineWebhookIdentityHandlers(lambda: now, lambda *_: "")
    inbox = SimpleNamespace(event=SimpleNamespace(
        event_id=LineWebhookEventId("evt-case-info-sheets"),
        source=SimpleNamespace(source_type=LineSourceType.USER, user_id=LineUserId("U-customer-test")),
        occurred_at=now,
        payload_json=json.dumps({"postback": {"data": "customer:case-information"}}),
    ))

    assert handlers.handle_reply_postback(inbox, uow) is True
    request, = uow.delivery_tasks.requests
    assert request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    assert queries[1][1] == (21,)
    view = json.loads(request.payload_json)["contents"]
    assert view["type"] == "carousel"
    first, second = (json.dumps(bubble, ensure_ascii=False) for bubble in view["contents"])
    display_signed = contract_completed or signing_date is not None
    signed_status = "目前狀態:已簽約已定案"
    unsigned_status = "目前狀態:未簽約未定案"
    status = signed_status if display_signed else unsigned_status
    assert status in first and status in second
    assert (unsigned_status if display_signed else signed_status) not in first + second
    assert ("匯款帳號" in json.loads(request.payload_json)["altText"]) == display_signed
    assert '"text": "預計訂金繳款日"' in first
    assert ('"text": "2027-03-03"' in first) == display_signed
    assert ('"text": "未簽約"' in first) != display_signed
    assert "訂單資訊－1" in first and "測試服務地址" in first and "NT$ 5,000" in first
    assert "2027-03-10 測試節日" in first
    if contract_completed or signing_date is not None:
        assert "匯款帳號" in first and '"type": "clipboard"' in first and account in first
    else:
        assert "案件專屬匯款帳號" not in first
        assert "複製帳號" not in first
        assert '"type": "clipboard"' not in first
        assert account not in first
    assert "訂單資訊－2" in second and "代購食材" in second and account not in second
    assert "table-images" not in request.payload_json
    if saved_dates and not contract_completed:
        assert "2027-03-07" in first and "2027-03-18" in first
        assert "2027-03-05" not in first and "2027-03-20" not in first
    else:
        assert "2027-03-05" in first and "2027-03-20" in first

    uow.order_groups = SimpleNamespace(get_by_group=lambda group_id: (
        SimpleNamespace(case_no=case_no, status=LineOrderGroupBindingStatus.ACTIVE)
        if group_id == "G-case-info" else None
    ))
    uow.group_helper_context = lambda bound_case, _: {"case_no": bound_case}
    group_app = LineGroupHelperApplication(lambda: now)

    def group_inbox(group_id):
        return SimpleNamespace(event=SimpleNamespace(
            event_id=LineWebhookEventId("evt-group-case-info"),
            source=SimpleNamespace(source_type=LineSourceType.GROUP, source_id=group_id,
                                   user_id=LineUserId("U-group-member")),
            occurred_at=now,
            payload_json=json.dumps({"postback": {"data": "group-helper:case-information"}}),
        ))

    assert group_app.handle_postback(group_inbox("G-case-info"), uow)
    group_request = uow.delivery_tasks.requests[-1]
    customer_bubbles = json.loads(request.payload_json)["contents"]["contents"]
    group_bubbles = json.loads(group_request.payload_json)["contents"]["contents"]
    assert len(customer_bubbles) == len(group_bubbles) == 2
    assert "產婦登記資料核對" in json.dumps(customer_bubbles[0], ensure_ascii=False)
    assert "產婦登記資料核對" not in json.dumps(group_bubbles[0], ensure_ascii=False)
    assert group_bubbles[1] == customer_bubbles[1]
    group_first, group_second = (json.dumps(bubble, ensure_ascii=False) for bubble in group_bubbles)
    group_status = signed_status if display_signed else unsigned_status
    assert group_status in group_first and group_status in group_second
    assert (unsigned_status if display_signed else signed_status) not in group_first + group_second
    assert ("匯款帳號" in json.loads(group_request.payload_json)["altText"]) == display_signed
    assert '"text": "預計訂金繳款日"' in group_first
    assert ('"text": "2027-03-03"' in group_first) == display_signed
    assert ('"text": "未簽約"' in group_first) != display_signed
    assert "2027-03-10 測試節日" in group_first
    assert account not in group_second
    if display_signed:
        assert "案件專屬匯款帳號" in group_first
        assert account in group_first
        assert '"type": "clipboard"' in group_first
    else:
        assert "案件專屬匯款帳號" not in group_first
        assert account not in group_first
        assert '"type": "clipboard"' not in group_first
    assert group_request.recipient.identity.value == "G-case-info"
    assert group_request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    before = len(queries)
    assert group_app.handle_postback(group_inbox("G-unbound"), uow)
    assert uow.delivery_tasks.requests == [request, group_request]
    assert len(queries) == before
    assert bank_reads == ([case_no, case_no] if display_signed else [])


def test_case_bank_account_resolution_by_year_rules():
    """驗證案件專屬匯款帳號之年度分水嶺規則：115年度前查匯入表，116年度後走內建流水。"""
    from subsystems.line.service_start_messages import resolve_case_bank_account_info

    class FakeCursor:
        def __init__(self, mappings):
            self.mappings = mappings
            self._current_result = None

        def execute(self, query, params):
            case_no = params[0]
            val = self.mappings.get(case_no)
            self._current_result = {"virtual_account": val} if val else None

        def fetchone(self):
            return self._current_result

    # 1. 115年度前：查得匯入帳號
    cur = FakeCursor({"115000001": "99781699000123", "A115001": "99781699000555"})
    info_115_found = resolve_case_bank_account_info(cur, "115000001")
    assert info_115_found["bank_name"] == "永豐銀行"
    assert info_115_found["bank_code"] == "807"
    assert info_115_found["virtual_account"] == "99781699000123"
    assert "匯入" in info_115_found["account_note"]

    # 2. 115年度前（非市民）：查得匯入帳號
    info_a115_found = resolve_case_bank_account_info(cur, "A115001")
    assert info_a115_found["virtual_account"] == "99781699000555"

    # 3. 115年度前：未匯入帳號（查無）
    info_115_missing = resolve_case_bank_account_info(cur, "115000999")
    assert info_115_missing["virtual_account"] == "尚未匯入（請洽工會專員）"
    assert "待匯入" in info_115_missing["account_note"]

    # 4. 116年度起：市民內建流水帳號（前綴 99781699 + 116 + 3碼流水號）
    info_116_citizen = resolve_case_bank_account_info(cur, "116000001")
    assert info_116_citizen["virtual_account"] == "99781699116001"
    assert "內建流水" in info_116_citizen["account_note"]

    # 5. 116年度起：非市民內建流水帳號（A116001 -> 流水號+500 -> 99781699116501）
    info_116_non_citizen = resolve_case_bank_account_info(cur, "A116001")
    assert info_116_non_citizen["virtual_account"] == "99781699116501"
    assert "內建流水" in info_116_non_citizen["account_note"]


def test_case_information_card_renders_bank_account_box():
    """驗證案件資訊 Flex Bubble 在傳入 bank_account_info 時正確呈現匯款銀行與專屬帳號。"""
    from subsystems.line.service_start_messages import case_information_card

    sections = [
        SimpleNamespace(
            title="客戶付款約定",
            rows=[
                ("訂金金額", "NT$ 6,000"),
                ("客戶應付總額", "NT$ 12,000"),
            ],
        ),
    ]

    bank_info = {
        "bank_name": "永豐銀行",
        "bank_code": "807",
        "virtual_account": "99781699116001",
        "account_note": "116年度起案件（內建流水帳號）",
    }

    card = case_information_card(
        "116000001",
        "陳月嫂",
        sections,
        client_name="王小美",
        bank_account_info=bank_info,
    )
    card_json = json.dumps(card, ensure_ascii=False)

    assert "案件專屬匯款帳號" in card_json
    assert "永豐銀行（807）" in card_json
    assert "99781699116001" in card_json
    assert "ATM／網銀轉帳請輸入銀行代碼 807" in card_json
    assert "clipboard" in card_json
    assert "📋 複製帳號 (永豐807)" in card_json

    # 驗證即使無 sections 也能正常呈現帳號區塊
    empty_card = case_information_card(
        "116000001",
        "陳月嫂",
        [],
        bank_account_info=bank_info,
    )
    empty_card_json = json.dumps(empty_card, ensure_ascii=False)
    assert "案件專屬匯款帳號" in empty_card_json
    assert "99781699116001" in empty_card_json
    assert "clipboard" in empty_card_json


def test_all_payment_reminder_cards_render_bank_account_box_and_clipboard():
    """驗證所有繳費提醒卡片（訂金繳費提醒、第二期款繳費提醒、各期逾期提醒）均包含匯款帳號與一鍵複製按鈕。"""
    from subsystems.line.deposit_notifications import deposit_notification_payload, REMINDER
    from subsystems.line.payment_reminder_notifications import payment_reminder_card_payload

    # 1. 訂金繳費提醒卡
    deposit_card = deposit_notification_payload("116000001", 6000, "2027-01-15", REMINDER)
    dep_json = json.dumps(deposit_card, ensure_ascii=False)
    assert "案件專屬匯款帳號" in dep_json
    assert "永豐銀行（807）" in dep_json
    assert "99781699116001" in dep_json
    assert "clipboard" in dep_json
    assert "📋 複製帳號 (永豐807)" in dep_json

    # 2. 第二期款繳費提醒卡
    second_card = payment_reminder_card_payload("second", "116000001", 12000, "2027-04-10", "reminder")
    sec_json = json.dumps(second_card, ensure_ascii=False)
    assert "案件專屬匯款帳號" in sec_json
    assert "永豐銀行（807）" in sec_json
    assert "99781699116001" in sec_json
    assert "clipboard" in sec_json
    assert "📋 複製帳號 (永豐807)" in sec_json

    # 3. 逾期提醒卡（第一期款逾期）
    overdue_card = payment_reminder_card_payload("first", "116000001", 8000, "2027-03-01", "overdue")
    od_json = json.dumps(overdue_card, ensure_ascii=False)
    assert "案件專屬匯款帳號" in od_json
    assert "永豐銀行（807）" in od_json
    assert "99781699116001" in od_json
    assert "clipboard" in od_json
    assert "📋 複製帳號 (永豐807)" in od_json

    # 4. 驗證 115 年度歷史匯入帳號亦正確整合至繳費提醒卡
    info_115 = {
        "bank_name": "永豐銀行",
        "bank_code": "807",
        "virtual_account": "99781699000179",
        "account_note": "115年度前案件（匯入專屬帳號）",
    }
    dep_115_card = deposit_notification_payload("115000179", 6000, "2026-11-20", REMINDER, bank_account_info=info_115)
    dep_115_json = json.dumps(dep_115_card, ensure_ascii=False)
    assert "99781699000179" in dep_115_json
    assert "clipboard" in dep_115_json
    assert "📋 複製帳號 (永豐807)" in dep_115_json


def test_case_information_hides_bank_account_and_masks_deposit_due_date_before_signing(monkeypatch):
    """未簽約時預計訂金繳款日顯示「未簽約」並隱藏匯款帳號；已簽約後正常顯示；None 維持相容。"""
    from subsystems.line import case_information_query
    from subsystems.line.case_information_query import (
        CustomerCaseInformation,
        load_case_information_card,
    )
    from subsystems.line.service_start_messages import (
        case_information_card,
        customer_case_information_card,
    )
    from subsystems.orders.order_information import CandidateInformationSection

    sections_one = (
        CandidateInformationSection(
            "服務約定",
            (("案件編號 (case_no)", "115000214"), ("服務人員姓名", "林月嫂")),
        ),
        CandidateInformationSection(
            "客戶付款約定",
            (
                ("訂金金額", "NT$ 12,000"),
                ("預計訂金繳款日", "2026-12-18"),
                ("第一期金額", "NT$ 18,000"),
                ("預計第一期繳款日", "2027-01-01"),
            ),
        ),
    )
    sections_two = (
        CandidateInformationSection("飲食偏好", (("代購食材", "不限"),)),
    )
    bank_info = {
        "bank_name": "永豐銀行",
        "bank_code": "807",
        "virtual_account": "99781699115214",
        "account_note": "案件專屬虛擬帳號",
    }

    # 1. load_case_information_card 在 contract_completed=False 時不查銀行帳號、不顯示帳號且訂金繳款日顯示「未簽約」
    bank_calls = []
    monkeypatch.setattr(
        case_information_query,
        "resolve_case_bank_account_info",
        lambda _cursor, case_no: bank_calls.append(case_no) or bank_info,
    )
    unsigned_uow = SimpleNamespace(
        _connection=SimpleNamespace(cursor=lambda: nullcontext(object())),
        order_information=SimpleNamespace(
            load_customer_case_information=lambda _case_no: CustomerCaseInformation(
                "林月嫂", "王小姐", sections_one, sections_two
            )
        ),
        deposit_notifications=SimpleNamespace(contract_completed=lambda _case_no: False),
    )
    unsigned_card = load_case_information_card(unsigned_uow, "115000214")
    unsigned_json = json.dumps(unsigned_card, ensure_ascii=False)
    assert bank_calls == []
    assert "案件專屬匯款帳號" not in unsigned_json
    assert "複製帳號" not in unsigned_json
    assert "99781699115214" not in unsigned_json
    assert '"text": "預計訂金繳款日"' in unsigned_json
    assert '"text": "未簽約"' in unsigned_json
    assert "2026-12-18" not in unsigned_json

    # Default callers still do not opt in even if the stored manual date exists.
    unsigned_uow.order_information.load_customer_case_information = lambda _case_no: CustomerCaseInformation(
        "林月嫂", "王小姐", sections_one, sections_two, contract_signing_date=date(2026, 12, 1),
    )
    unopted_card = load_case_information_card(unsigned_uow, "115000214")
    assert unopted_card == unsigned_card
    assert bank_calls == []

    # 2. 即使直接呼叫 customer_case_information_card 誤傳 bank_account_info，contract_completed=False 仍強制隱藏
    forced_unsigned = customer_case_information_card(
        "115000214",
        "林月嫂",
        sections_one,
        sections_two,
        client_name="王小姐",
        bank_account_info=bank_info,
        contract_completed=False,
    )
    forced_unsigned_json = json.dumps(forced_unsigned, ensure_ascii=False)
    assert "案件專屬匯款帳號" not in forced_unsigned_json
    assert "複製帳號" not in forced_unsigned_json
    assert "99781699115214" not in forced_unsigned_json
    assert '"text": "未簽約"' in forced_unsigned_json
    assert "2026-12-18" not in forced_unsigned_json

    # 3. contract_completed=True 時顯示實際預計訂金繳款日、匯款帳號與複製按鈕
    signed_uow = SimpleNamespace(
        _connection=SimpleNamespace(cursor=lambda: nullcontext(object())),
        order_information=unsigned_uow.order_information,
        deposit_notifications=SimpleNamespace(contract_completed=lambda _case_no: True),
    )
    signed_card = load_case_information_card(signed_uow, "115000214")
    signed_json = json.dumps(signed_card, ensure_ascii=False)
    assert bank_calls == ["115000214"]
    assert '"text": "2026-12-18"' in signed_json
    assert "案件專屬匯款帳號" in signed_json
    assert "99781699115214" in signed_json
    assert "📋 複製帳號 (永豐807)" in signed_json

    # 4. contract_completed=None 維持既有相容行為（仍顯示原繳款日與匯款帳號）
    compat_single = case_information_card(
        "115000214",
        "林月嫂",
        sections_one,
        bank_account_info=bank_info,
        contract_completed=None,
    )
    compat_single_json = json.dumps(compat_single, ensure_ascii=False)
    assert '"text": "2026-12-18"' in compat_single_json
    assert "案件專屬匯款帳號" in compat_single_json
    assert "99781699115214" in compat_single_json

    compat_dual = customer_case_information_card(
        "115000214",
        "林月嫂",
        sections_one,
        sections_two,
        client_name="王小姐",
        bank_account_info=bank_info,
        contract_completed=None,
    )
    compat_dual_json = json.dumps(compat_dual, ensure_ascii=False)
    assert '"text": "2026-12-18"' in compat_dual_json
    assert "案件專屬匯款帳號" in compat_dual_json
    assert "99781699115214" in compat_dual_json
