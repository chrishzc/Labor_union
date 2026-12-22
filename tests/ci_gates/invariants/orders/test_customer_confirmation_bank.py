"""Formal confirmation alone carries the case-level account (02A §3.2)."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api.routes import matches, staff_web_profile
from domains.line.identities import LineDeliveryTaskId, LineSourceType, LineUserId
from domains.scheduling.matching_communication import (
    CaregiverWillingness, CustomerMatchingDecision, MatchingPlanReference,
)
from infrastructure.mysql.line_message_preview_repository import MySqlLineMessagePreviewReader
from infrastructure.mysql.matching_notification_repository import (
    MySqlMatchingNotificationRepository, _CONFIRMATION_SCHEDULE_FACTS_SQL,
    _CUSTOMER_PROFILE_FACTS_SQL,
)
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.line.case_information_query import CustomerCaseInformation
from subsystems.line.group_helper_application import LineGroupHelperApplication
from subsystems.line.message_preview_samples import PublicPreviewReader
from subsystems.line.table_image_contracts import candidate_information_document, information_document
from subsystems.line.table_image_messages import provider_messages
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers
from subsystems.orders.order_information import CandidateInformationSection
from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
from subsystems.scheduling.matching_notification_contracts import (
    MatchingContactState, MatchingSegmentContact, RequestCustomerProfilesCommand,
)

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
CASE = "SYNTHETIC-BANK-CASE"
CUSTOMER = LineUserId("U-synthetic-customer")
CARE_GIVER = LineUserId("U-synthetic-staff")
# Explicitly fictional/non-payable number, not an account used on the live system.
NUMBER = "0" * 14
BANK_SECTION = "案件專屬匯款帳號"
INFO_ONE = ({"segment_id": 71, "staff_id": 30, "staff_name": "測試月嫂",
    "text": "訂單資訊－1", "line_sections": (
        {"title": "服務約定", "rows": (("每日服務時數", "8"),)},
        {"title": "客戶付款約定", "rows": (("訂金金額", "NT$ 4,800"),)},
        {"title": "其他約定", "rows": (("注意事項", "無"),)},
    )},)
INFO_TWO = ({"segment_id": 71, "staff_id": 30, "staff_name": "測試月嫂",
    "text": "訂單資訊－2", "line_sections": (
        {"title": "飲食與照護需求", "rows": (("飲食習慣", "清淡"),)},
    )},)


@pytest.fixture
def owner_repository(monkeypatch):
    """Run real projection and resolver, replacing only infrastructure facts."""
    state = {"account": None}
    calls = []
    segment = dict(segment_id=71, staff_id=30, case_no=CASE,
        client_name="測試客戶", staff_name="測試月嫂",
        assigned_start_date="2026-12-23", assigned_end_date="2026-12-23",
        service_hours_per_day=8, weekly_rest_days="[]", custom_rest_dates="[]",
        service_days=1, service_dates='["2026-12-23"]')

    class Cursor:
        def execute(self, sql, args):
            if sql == _CONFIRMATION_SCHEDULE_FACTS_SQL:
                self.rows = (segment,)
            elif sql == _CUSTOMER_PROFILE_FACTS_SQL:
                self.rows = ({"id": 30, "name": "測試月嫂"},)
            elif "FROM holidays" in sql:
                self.rows = ()
            elif "SELECT p.id FROM caregiver_matching_plans" in sql:
                self.rows = ({"id": 10},)
            else:
                raise AssertionError("unexpected synthetic query")
        def fetchall(self):
            return self.rows
        def fetchone(self):
            return self.rows[0] if self.rows else None

    @contextmanager
    def cursor():
        yield Cursor()

    def resolve(cur, case_no):
        assert isinstance(cur, Cursor) and case_no == CASE
        calls.append(case_no)
        return {"virtual_account": state["account"],
                "reason": None if state["account"] else "imported_account_missing"}

    monkeypatch.setattr("subsystems.client_finance.virtual_account_resolution.resolve_case_virtual_account", resolve)
    monkeypatch.setattr("infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.preview_matching_plan_information",
        lambda self, case, plan, kind, **kwargs: INFO_ONE if kind == 1 else INFO_TWO)
    monkeypatch.setattr("infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.contract_payment_preview",
        lambda *_: None)
    monkeypatch.setenv("CLIENT_DEPOSIT_BANK_NAME", "永豐銀行")
    monkeypatch.setenv("CLIENT_DEPOSIT_BANK_CODE", "807")
    connection = SimpleNamespace(cursor=cursor)
    return MySqlMatchingNotificationRepository(connection), connection, state, calls


def _formal_application(repo, monkeypatch):
    plan = MatchingPlanReference(CASE, 10, 0)
    state = MatchingContactState(plan, "proposed", True, "洽談中", CUSTOMER,
        CustomerMatchingDecision.PENDING, None,
        (MatchingSegmentContact(71, 1, 30, "測試月嫂", CARE_GIVER,
            "2026-12-23", "2026-12-23", CaregiverWillingness.WILLING),))
    deliveries, snapshots, revocations = {}, [], []
    repo.get_contact_state = lambda *_, **kw: state
    repo.get_intent_result = lambda *_, **kw: None
    repo.revoke_customer_interactions = revocations.append
    repo.open_interaction = lambda **_: None
    repo.project_intent = lambda *_: None

    def append(**kwargs):
        assert kwargs["recipient"] == CUSTOMER
        snapshots.append(kwargs["payload_snapshot"])
        return len(snapshots)
    repo.append_notification_intent = append

    def enqueue(request):
        delivery = SimpleNamespace(task_id=LineDeliveryTaskId(len(deliveries) + 1), request=request, status="pending")
        deliveries[request.idempotency_key.value] = delivery
        return delivery

    class Unit:
        matching_notifications = repo
        delivery_tasks = SimpleNamespace(enqueue=enqueue, get_by_idempotency_key=lambda key: deliveries.get(key.value))
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def commit(self):
            pass

    monkeypatch.setattr("subsystems.line.table_image_messages.image_url", lambda key, index, now: f"https://example.test/image/{index}")
    application = MatchingNotificationApplication(Unit, lambda: NOW, availability_validator=lambda _: None)
    application._staff_web_profile_url = lambda staff, token: "https://example.test/profile"

    def send(key):
        return application.request_customer_confirmation(RequestCustomerProfilesCommand(
            plan, "確認資訊", ActorContext("admin:1", ("line.matching.send",)),
            ExpectedVersion(0), IdempotencyKey(key), CorrelationId(key)))
    return application, plan, send, deliveries, snapshots, revocations


def test_customer_formal_send_preview_and_resend_share_bank_projection(owner_repository, monkeypatch):
    repo, connection, state, calls = owner_repository
    application, plan, send, deliveries, snapshots, revocations = _formal_application(repo, monkeypatch)
    monkeypatch.setattr(matches, "matching_notifications", application)
    principal = SimpleNamespace(id=1, username="operator",
        effective_capabilities=lambda: frozenset({"line.matching.read"}))
    app = FastAPI()
    app.include_router(matches.router)
    app.include_router(staff_web_profile.router)
    app.dependency_overrides[matches.require_line_matching_reader] = lambda: principal
    with TestClient(app) as client:
        for index, account, expected in (
            (1, None, "尚未匯入（請洽工會專員）"),
            (2, NUMBER, NUMBER),
        ):
            state["account"] = account
            result = send(f"send-{index}")
            assert result.line_delivery_task_id.value == index
            delivery = list(deliveries.values())[-1].request
            assert delivery.recipient.identity == CUSTOMER
            payload = json.loads(delivery.payload_json)
            first, second, weekly = payload["_table_documents"]
            sections = first["document"]["sections"]
            assert [s["title"] for s in sections][-2:] == ["其他約定", BANK_SECTION]
            assert ["匯款帳號", expected] in sections[-1]["rows"]
            assert ["收款銀行", "永豐銀行（807）"] in sections[-1]["rows"]
            assert BANK_SECTION not in json.dumps([second, weekly], ensure_ascii=False)
            messages = provider_messages(payload)
            assert [message["type"] for message in messages] == ["flex", "image", "image", "image", "flex"]
            actions = messages[-1]["contents"]["contents"][0]["footer"]["contents"]
            clip = [action["action"] for action in actions if action.get("action", {}).get("type") == "clipboard"]
            if account:
                assert clip == [{"type": "clipboard", "label": "📋 複製帳號 (永豐807)", "clipboardText": NUMBER}]
            else:
                assert not clip
            assert any(a.get("action", {}).get("label") == "接受此配對" for a in actions)
            assert snapshots[-1]["bank_account_info"]["virtual_account"] == expected

            response = client.get(f"/api/v1/orders/{CASE}/matching-plans/10/customer-confirmation/preview?expected_version=0")
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["order_information_1"][0]["line_sections"][-1] == {
                "title": BANK_SECTION, "rows": sections[-1]["rows"]}
            assert BANK_SECTION not in json.dumps(data["order_information_2"], ensure_ascii=False)

            preview = MySqlLineMessagePreviewReader(connection).card(CASE, 30, "card-customer-confirmation")
            docs = json.loads(preview.table_documents_json)
            assert docs[0]["sections"][-1] == sections[-1]

    # Fresh idempotency key but unchanged snapshot must still dedupe.
    assert send("same-account").line_delivery_task_id.value == 2
    assert len(deliveries) == len(snapshots) == len(revocations) == 2
    assert len(calls) >= 6


def test_bank_is_not_rendered_in_caregiver_documents_or_other_pages():
    bank = {"bank_name": "永豐銀行", "bank_code": "807", "virtual_account": NUMBER}
    other_sections = tuple((section["title"], section["rows"]) for section in INFO_ONE[0]["line_sections"] if section["title"] != "客戶付款約定")
    unexpected_bank = (BANK_SECTION, (("匯款帳號", NUMBER),))
    staff_doc = candidate_information_document(CASE, 1, (*other_sections, unexpected_bank))
    assert BANK_SECTION not in json.dumps(asdict(staff_doc), ensure_ascii=False)
    assert NUMBER not in json.dumps(asdict(staff_doc), ensure_ascii=False)
    for title, number, items in (("訂單資訊－1｜月嫂薪資", 1, INFO_ONE), ("訂單資訊－2", 2, INFO_TWO)):
        doc = information_document(title, CASE, items, info_type=number, bank_account_info=bank)
        assert BANK_SECTION not in json.dumps(asdict(doc), ensure_ascii=False)
    # Public example is synthetic, never a real account query.
    sample = PublicPreviewReader().card("ignored", 30, "card-customer-confirmation")
    assert BANK_SECTION in sample.table_documents_json
    assert NUMBER in sample.table_documents_json
    assert NUMBER in sample.payload_json


def test_existing_unsigned_rich_menu_and_group_hide_virtual_account(monkeypatch):
    def forbidden(*args):
        pytest.fail("unsigned case must never resolve account")
    monkeypatch.setattr("subsystems.line.case_information_query.resolve_case_bank_account_info", forbidden)
    principal = SimpleNamespace(cursor=lambda: _menu_cursor())
    sections = (CandidateInformationSection("客戶付款約定", (("預計訂金繳款日", "2026-12-23"),)),)
    sent = []
    unit = SimpleNamespace(_connection=principal, delivery_tasks=SimpleNamespace(enqueue=sent.append),
        order_information=SimpleNamespace(load_customer_case_information=lambda _: CustomerCaseInformation("測試月嫂", "測試客戶", sections, sections)),
        deposit_notifications=SimpleNamespace(contract_completed=lambda _: False))
    handler = LineWebhookIdentityHandlers(lambda: NOW, lambda *_: "")
    inbox = SimpleNamespace(event=SimpleNamespace(source=SimpleNamespace(user_id=CUSTOMER, source_type=LineSourceType.USER),
        event_id=SimpleNamespace(value="synthetic-case-info"), occurred_at=NOW))
    assert handler._handle_customer_case_information(inbox, unit)
    assert BANK_SECTION not in sent[0].payload_json
    assert "未簽約" in sent[0].payload_json
    group = LineGroupHelperApplication(lambda: NOW)
    cards = []
    monkeypatch.setattr(group, "_reply_flex", lambda *args: cards.append(args[3]))
    group._handle_case_information(inbox, unit, "synthetic-group", {"case_no": CASE})
    assert cards
    group_payload = json.dumps(cards[0], ensure_ascii=False)
    assert BANK_SECTION not in group_payload and "未簽約" in group_payload


@contextmanager
def _menu_cursor():
    class Cursor:
        def execute(self, sql, args):
            self.row = {"subject_reference": "1"} if "line_identity_role_bindings" in sql else {"case_no": CASE}
        def fetchone(self):
            return self.row
    yield Cursor()


def test_fingerprint_and_acceptance_compare_new_bank_but_leave_legacy_snapshot_valid():
    from subsystems.scheduling.matching_notification_application import (
        _customer_confirmation_content_matches, _customer_confirmation_fingerprint,
    )
    pending = {"bank_name": "永豐銀行", "bank_code": "807", "virtual_account": "待建立流水帳號"}
    assigned = {**pending, "virtual_account": NUMBER}
    args = (INFO_ONE, INFO_TWO, (), [30], "確認")
    assert _customer_confirmation_fingerprint(*args, bank_account_info=pending) != _customer_confirmation_fingerprint(*args, bank_account_info=assigned)
    base = {"order_information_1": INFO_ONE, "order_information_2": INFO_TWO, "weekly_service_rows": ()}
    assert _customer_confirmation_content_matches(base, {**base, "bank_account_info": assigned})
    assert not _customer_confirmation_content_matches({**base, "bank_account_info": pending}, {**base, "bank_account_info": assigned})


@pytest.mark.parametrize("invalid", ["待建立流水帳號", "尚未匯入（請洽工會專員）", "１２３", "123Ａ", ""])
def test_clipboard_is_only_for_ascii_digits(invalid):
    from subsystems.scheduling.matching_line_cards import customer_confirmation_card
    payload = customer_confirmation_card(
        CASE, ({"id": 30, "name": "測試月嫂"},), INFO_ONE, INFO_TWO, (), "token", "確認",
        bank_account_info={"bank_name": "永豐銀行", "bank_code": "807", "virtual_account": invalid})
    assert "clipboard" not in payload


def test_customer_bank_table_renderer_uses_dark_blue_bold_number(monkeypatch):
    from PIL import ImageDraw, ImageFont
    from infrastructure.line import table_image_renderer
    monkeypatch.setattr(table_image_renderer, "_font", lambda size: ImageFont.load_default(size=size))
    document = information_document(
        "訂單資訊－1｜客戶費用", CASE, INFO_ONE, info_type=1,
        bank_account_info={"bank_name": "永豐銀行", "bank_code": "807", "virtual_account": NUMBER})
    observed = []
    original = ImageDraw.ImageDraw.text

    def draw(self, position, text, *args, **kwargs):
        if text == NUMBER:
            observed.append((kwargs["fill"], kwargs["stroke_width"]))
        return original(self, position, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", draw)
    result = table_image_renderer.render_table_image(document)
    assert result.startswith(b"\x89PNG")
    assert observed == [("#1E3A8A", 1)]
