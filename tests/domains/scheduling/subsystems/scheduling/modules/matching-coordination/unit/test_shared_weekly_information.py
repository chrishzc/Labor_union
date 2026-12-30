"""Case-shared weekly documents have no invented staff or assignment identity."""
from datetime import date, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace

import pytest
from subsystems.line.table_image_contracts import weekly_document
from subsystems.orders.order_information import bind_weekly_information, build_candidate_information, build_weekly_information
from subsystems.scheduling import candidate_contact_pool_workflow as candidate_workflow
from infrastructure.line.messaging_api_adapter import _request_body
from subsystems.scheduling.proposed_weekly_service_projection import project_order_weekly_service
from subsystems.scheduling.matching_line_cards import candidate_contact_information_card
from subsystems.scheduling.candidate_contact_pool_workflow import _typed_candidate_projection
from domains.scheduling.matching_communication import MatchingDecisionNotReadyError
from infrastructure.mysql.matching_notification_repository import (
    MySqlMatchingNotificationRepository, _CONFIRMATION_SCHEDULE_FACTS_SQL,
    _CUSTOMER_PROFILE_FACTS_SQL, _CURRENT_RESUMES_SQL,
)


def confirmation_repository(
    monkeypatch, saved, periods, required_days=None, *, holidays=(),
    custom_rest_dates="[]", installments=None, ordered_pricing_payload=None, hours_per_day=8.5,
):
    segments = tuple(dict(
        segment_id=index, staff_id=index, case_no="CASE-1", client_name="測試客戶",
        staff_name=f"測試月嫂{index}", assigned_start_date=start, assigned_end_date=end,
        service_hours_per_day=hours_per_day, weekly_rest_days="[5,6]", custom_rest_dates=custom_rest_dates,
        service_days=len(saved) if required_days is None else required_days,
        service_dates=json.dumps(saved),
        pricing_override_event_id=42 if ordered_pricing_payload is not None else None,
    ) for index, (start, end) in enumerate(periods, start=1))

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def execute(self, sql, params):
            if sql == _CONFIRMATION_SCHEDULE_FACTS_SQL:
                # The reader must retrieve all saved dates before allocating to caregivers.
                assert "BETWEEN segment.assigned_start_date" not in sql
                assert "orders.service_days" in sql
                self.rows = segments
            elif "FROM case_pricing_events" in sql:
                assert params == (42, "CASE-1")
                self.rows = ({"pricing_json": ordered_pricing_payload},)
            elif sql == _CUSTOMER_PROFILE_FACTS_SQL:
                self.rows = tuple({"id": row["staff_id"], "name": row["staff_name"]} for row in segments)
            elif sql == _CURRENT_RESUMES_SQL:
                self.rows = ()
            elif "FROM holidays" in sql:
                self.rows = holidays
            else:
                raise AssertionError(sql)

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class Connection:
        def cursor(self):
            return Cursor()

    monkeypatch.setattr(
        "infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.preview_matching_plan_information",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.contract_payment_preview",
        lambda *_args, **_kwargs: installments,
    )
    return MySqlMatchingNotificationRepository(Connection())


@pytest.mark.parametrize("saved,periods", [
    (["2026-10-05", "2026-10-10", "2026-10-12"], [("2026-10-05", "2026-10-09")]),
    (["2026-10-12", "2026-10-17"], [("2026-10-05", "2026-10-09")]),
    (["2026-10-05", "2026-10-10", "2026-10-12"], [
        ("2026-10-05", "2026-10-10"), ("2026-10-11", "2026-10-12"),
    ]),
])
def test_customer_preview_and_send_use_all_saved_dates_including_weekends(monkeypatch, saved, periods):
    repository = confirmation_repository(monkeypatch, saved, periods)
    preview = repository.customer_confirmation_preview("CASE-1", 1)
    package = repository.customer_confirmation_package("CASE-1", 1)
    common = project_order_weekly_service(frozenset(date.fromisoformat(value) for value in saved), 8.5)

    assert preview["weekly_service_ready"] and not preview["blockers"]
    assert (preview["service_period_start"], preview["service_period_end"]) == (min(saved), max(saved))
    assert preview["weekly_service_rows"] == package["weekly_service_rows"]
    for key in ("weekly_work_days", "weekly_hours"):
        assert sum(row[key] for row in preview["weekly_service_rows"]) == sum(row[key] for row in common)
        for week in common:
            assert sum(row[key] for row in preview["weekly_service_rows"]
                       if week["week_start_date"] <= row["week_start_date"] <= week["week_end_date"]) == week[key]
    assert {row["staff_id"] for row in preview["weekly_service_rows"]} == set(range(1, len(periods) + 1))


def test_customer_preview_includes_installments_and_special_leave_reminders(monkeypatch):
    installments = {
        "deposit_amount_ntd": 13000,
        "first_payment_amount_ntd": 45000,
        "second_payment_amount_ntd": 3000,
        "floor_fee_ntd": 1000,
        "total_amount_ntd": 61000,
    }
    repository = confirmation_repository(
        monkeypatch,
        ["2026-10-07", "2026-10-10", "2026-10-12"],
        [("2026-10-05", "2026-10-12")],
        holidays=(
            {"holiday_date": date(2026, 10, 6), "holiday_name": "區間假日"},
            {"holiday_date": date(2026, 10, 10), "holiday_name": "國慶日"},
        ),
        custom_rest_dates='["2026-10-10","2026-10-11"]',
        installments=installments,
    )

    preview = repository.customer_confirmation_preview("CASE-1", 1)
    package = repository.customer_confirmation_package("CASE-1", 1)

    assert preview["estimated_installments"] == installments
    assert preview["estimated_installments"]["deposit_amount_ntd"] - 1000 == 12000
    assert preview["estimated_installments"]["total_amount_ntd"] == 13000 + 45000 + 3000
    assert preview["special_leave_reminders"] == (
        "2026-10-06 區間假日",
        "2026-10-10 國慶日（原特殊休假）",
        "2026-10-11：原特殊休假",
    )
    assert preview["weekly_service_rows"] == package["weekly_service_rows"]
    section, = weekly_document("CASE-1", package["weekly_service_rows"]).sections
    assert section.rows[0][1].splitlines()[1] == "；".join(preview["special_leave_reminders"])
    assert len(section.rows[1][1].splitlines()) == 1
    assert any(
        "2026-10-10 國慶日" in row["special_leave_text"]
        for row in preview["weekly_service_rows"]
    )


@pytest.mark.parametrize("saved,periods,required,reason", [
    ([], [("2026-10-05", "2026-10-09")], 2, "請先試算並保存"),
    (["2026-10-05"], [("2026-10-05", "2026-10-09")], 2, "與約定天數不同"),
    (["2026-10-05", "2026-10-10", "2026-10-12"], [
        ("2026-10-05", "2026-10-09"), ("2026-10-12", "2026-10-12"),
    ], 3, "未完整且唯一涵蓋"),
    (["2026-10-05", "2026-10-10", "2026-10-12"], [
        ("2026-10-05", "2026-10-10"), ("2026-10-10", "2026-10-12"),
    ], 3, "未完整且唯一涵蓋"),
    (["2026-10-12"], [("2026-10-05", "2026-10-09"), ("2026-10-12", "2026-10-12")], 1, "未完整且唯一涵蓋"),
])
def test_customer_preview_and_send_reject_unsaved_incomplete_or_ambiguous_dates(monkeypatch, saved, periods, required, reason):
    repository = confirmation_repository(monkeypatch, saved, periods, required)
    preview = repository.customer_confirmation_preview("CASE-1", 1)
    assert not preview["weekly_service_ready"]
    assert preview["weekly_service_rows"] == () and preview["weekly_service_row_count"] == 0
    assert any(reason in blocker for blocker in preview["blockers"])
    with pytest.raises(MatchingDecisionNotReadyError, match=reason):
        repository.customer_confirmation_package("CASE-1", 1)

def weekly(basis="confirmed"):
    rows = project_order_weekly_service(frozenset((date(2026, 10, 4), date(2026, 10, 5))), 8.5)
    return {"rows": rows, "date_basis": basis, "warnings": [], "required_service_days": 2, "projected_service_days": 2}

def test_saved_weekly_document_is_common_but_preview_is_recipient_bound():
    common = build_weekly_information("CASE-1", date(2026, 10, 4), weekly())
    assert common.send_allowed
    assert len(common.line_sections[0].rows) == 2
    assert "8.5" in common.line_sections[0].rows[0][1]
    a = bind_weekly_information(common, 3, "月嫂甲", "UA")
    b = bind_weekly_information(common, 4, "月嫂乙", "UB")
    assert a.line_sections == b.line_sections and a.text == b.text
    assert a.preview_fingerprint != b.preview_fingerprint

@pytest.mark.parametrize("basis", ["draft", "planned"])
def test_unsaved_dates_cannot_be_sent(basis):
    common = build_weekly_information("CASE-1", date(2026, 10, 4), weekly(basis))
    assert not common.send_allowed
    with pytest.raises(ValueError, match="candidate_weekly_service_dates_not_ready"):
        bind_weekly_information(common, 3, "月嫂甲", "UA")

def test_third_document_does_not_create_willingness_callbacks_or_overwrite_other_records():
    common = build_weekly_information("CASE-1", date(2026, 10, 4), weekly())
    card = json.loads(candidate_contact_information_card("CASE-1", 3, tuple((s.title, s.rows) for s in common.line_sections), "ref"))
    assert "postback" not in json.dumps(card)
    assert "願意承接" not in json.dumps(card, ensure_ascii=False)
    events = [dict(id=1, event_type="info_1_sent", occurred_at=datetime(2026, 10, 1), payload={"delivery_status": "sent", "line_task_id": 5}),
              dict(id=2, event_type="willingness_changed", occurred_at=datetime(2026, 10, 2), payload={"willingness": "willing"}),
              dict(id=3, event_type="info_3_sent", occurred_at=datetime(2026, 10, 3), payload={"delivery_status": "queued", "line_task_id": 6})]
    willingness, reason, event_id, information = _typed_candidate_projection(events)
    assert willingness == "willing" and event_id == 2 and reason is None
    assert information.information_1.event_id == 1 and information.information_2 is None
    assert information.information_3.event_id == 3 and information.information_3.line_task_id == 6

@pytest.mark.parametrize("kind", [1, 2, 3])
@pytest.mark.parametrize("actual,expected", [("pending", "queued"), ("processing", "pending"), ("sent", "sent"), ("failed", "failed"), ("retryable_failed", "retryable_failed"), ("cancelled", "cancelled")])
def test_current_delivery_uses_line_task_fact_and_retains_exact_receipt(kind, actual, expected):
    sent = datetime(2026, 10, 14, 9)
    event = dict(id=8, event_type=f"info_{kind}_sent", occurred_at=datetime(2026, 10, 13),
        payload={"delivery_status": "queued", "line_task_id": 19},
        current_delivery_status=actual, current_sent_at_utc=sent if actual == "sent" else None)
    _will, _reason, _event_id, information = _typed_candidate_projection([event])
    delivery = getattr(information, f"information_{kind}")
    assert delivery.status == expected and delivery.event_id == 8 and delivery.line_task_id == 19
    assert delivery.sent_at == (sent if actual == "sent" else event["occurred_at"])
    assert event["payload"]["delivery_status"] == "queued"  # original event stays immutable


@pytest.fixture
def package_send(monkeypatch):
    start, end = date(2026, 10, 4), date(2026, 10, 5)
    recipient = "U" + "a" * 32
    facts = {"dates_saved": True, "recipient": recipient, "address": "測試市範例路 1 號"}
    queued, events = [], []

    class Cursor:
        lastrowid = 31

        def execute(self, sql, params):
            if sql.startswith("SELECT p.id AS pool_id"):
                self.row = dict(pool_id=9, staff_id=4, line_user_id=facts["recipient"], order_status="negotiating",
                    active_marker=1, candidate_status="active",
                    service_start_date=start, service_end_date=end, order_start_date=start, order_end_date=end)
            elif sql.startswith("SELECT id,pool_id"):
                self.row = next((event for event in events if event["event_key"] == params[0]), None)
            elif sql.startswith("SELECT id FROM caregiver_candidate_contact_events"):
                self.row = next((event for event in events if event["payload"].get("information_package")), None)
            elif "FROM confirmed_service_date_versions" in sql:
                self.rows = [{"service_date": day} for day in (start, end)] if facts["dates_saved"] else []
            elif sql.startswith("INSERT INTO caregiver_candidate_contact_events"):
                pool_id, candidate_id, event_type, event_key, actor, payload = params
                self.lastrowid = 31 + len(events)
                events.append(dict(id=self.lastrowid, pool_id=pool_id, candidate_id=candidate_id, event_type=event_type,
                    event_key=event_key, actor=actor, payload=json.loads(payload), occurred_at=datetime(2026, 10, 1)))
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    class Repository:
        def preview_candidate_information(self, case_no, candidate_id, kind, **_options):
            if kind == 3:
                data = weekly() if facts["dates_saved"] else {"date_basis": "planned", "warnings": (), "rows": ()}
                if data["rows"]:
                    data["rows"] = (dict(data["rows"][0], special_leave_text="2026-10-04 區間假日"), *data["rows"][1:])
                common = build_weekly_information(case_no, start, data)
                return bind_weekly_information(common, candidate_id, "月嫂甲", facts["recipient"],
                                               require_saved_dates=_options["require_saved_dates"])
            sheet_facts = {"case_no": case_no, "staff_name": "月嫂甲", "address": facts["address"]}
            return build_candidate_information(case_no, candidate_id, kind, sheet_facts, {}, facts["recipient"])

    def enqueue(request):
        queued.append(request)
        task_id = 41 + len(queued)
        return SimpleNamespace(task_id=SimpleNamespace(value=task_id))

    connection, cursor = object(), Cursor()
    monkeypatch.setattr(candidate_workflow, "MySqlOrderInformationRepository", lambda _: Repository())
    monkeypatch.setattr(candidate_workflow, "MySqlLineDeliveryTaskRepository", lambda _: SimpleNamespace(enqueue=enqueue))
    monkeypatch.setattr(candidate_workflow, "_run_in_application_uow", lambda operation: operation(connection, cursor))
    monkeypatch.setattr(candidate_workflow, "require_candidate_matching_open", lambda *_: None)
    monkeypatch.setattr(candidate_workflow, "_require_current_candidate", lambda *_: {})
    monkeypatch.setattr(candidate_workflow, "configured_message_payload", lambda _connection, _key, card, _values: card)
    monkeypatch.setattr("subsystems.line.table_image_messages.image_url", lambda _key, index, _now: f"https://example.test/image/{index}")

    def preview(*, resend=False):
        return candidate_workflow._information_package_preview(connection, "CASE-1", 3, resend=resend)[0]

    def send(fingerprint, key="initial-package", *, resend=False):
        return candidate_workflow.send_information("CASE-1", 3, "operator", key, fingerprint,
                                                   resend=resend)

    return SimpleNamespace(facts=facts, queued=queued, events=events, preview=preview, send=send)


def test_candidate_information_package_is_one_push_and_one_receipt(package_send):
    preview = package_send.preview()
    assert [document.info_type for document in preview.documents] == [1, 2, 3]
    assert ("服務地址", package_send.facts["address"]) in preview.documents[0].line_sections[0].rows
    receipt = package_send.send(preview.preview_fingerprint)
    assert receipt == {"status": "queued", "event_id": 31, "line_task_id": 42}
    assert package_send.send(preview.preview_fingerprint) == {**receipt, "status": "idempotent_replay"}
    recipient = package_send.facts["recipient"]
    package_send.facts["recipient"] = None
    assert package_send.send(preview.preview_fingerprint) == {**receipt, "status": "idempotent_replay"}
    package_send.facts["recipient"] = recipient
    with pytest.raises(ValueError, match="candidate_information_package_already_queued"):
        package_send.send(preview.preview_fingerprint, "another-key")

    (request,) = package_send.queued
    first_image, second_image, weekly_image = json.loads(request.payload_json)["_table_documents"]
    weekly_section, = weekly_image["document"]["sections"]
    assert weekly_section["rows"][0][1].splitlines()[1] == "2026-10-04 區間假日"
    assert len(weekly_section["rows"][1][1].splitlines()) == 1
    assert any(row[index:index + 2] == ["服務地址", package_send.facts["address"]]
               for section in first_image["document"]["sections"] for row in section["rows"] for index in (0, 2))
    assert all(package_send.facts["address"] not in row
               for section in second_image["document"]["sections"] for row in section["rows"])
    payload = json.loads(_request_body(request))
    assert payload["to"] == package_send.facts["recipient"]
    *images, message = payload["messages"]
    assert len(images) == 3
    for index, image in enumerate(images):
        assert image["type"] == "image"
        assert image["originalContentUrl"] == f"https://example.test/image/{index}"
    assert message["type"] == "flex"
    assert message["contents"]["type"] == "carousel"
    (card,) = message["contents"]["contents"]
    assert card["type"] == "bubble"
    assert any(item.get("text") == "有疑問請直接聯絡工會。" for item in card["body"]["contents"])
    actions = [button["action"] for button in card["footer"]["contents"]]
    assert [action["label"] for action in actions] == list(preview.reply_actions)
    reference = hashlib.sha256(b"initial-package").hexdigest()
    assert actions[0]["data"] == f"candidate-contact:{reference}:willing"
    assert actions[1]["type"] == "postback"
    assert actions[1]["data"] == f"candidate-contact:{reference}:unwilling"
    assert [action["label"] for action in actions] == ["可以接案", "無法接案"]
    assert "_table_documents" not in message
    (event,) = package_send.events
    assert event["event_type"] == "info_1_sent"
    information = _typed_candidate_projection(package_send.events)[-1]
    assert information.information_1 is None
    assert information.package.event_id == receipt["event_id"]
    assert information.package.line_task_id == receipt["line_task_id"]


@pytest.mark.parametrize("previous", [False, True])
def test_resend_accepts_new_commands_without_previous_delivery_or_saved_dates(package_send, previous):
    if previous:
        package_send.send(package_send.preview().preview_fingerprint)
    package_send.facts["address"] = "測試市範例路 2 號"
    package_send.facts["dates_saved"] = False
    second = package_send.send(None, "resend", resend=True)
    assert second["status"] == "queued"
    package_send.facts["address"] = "測試市範例路 3 號"
    assert package_send.send(None, "resend", resend=True) == {
        **second, "status": "idempotent_replay",
    }
    third = package_send.send(None, "again", resend=True)
    assert third["event_id"] > second["event_id"]
    assert len(package_send.queued) == 2 + previous
    assert "測試市範例路 2 號" in package_send.queued[-2].payload_json
    assert "測試市範例路 3 號" in package_send.queued[-1].payload_json
    assert "尚未保存" in package_send.queued[-1].payload_json
    fourth = package_send.send(None, "same-saved-version", resend=True)
    assert fourth["event_id"] > third["event_id"]
    assert fourth["line_task_id"] > third["line_task_id"]
    assert "測試市範例路 3 號" in package_send.queued[-1].payload_json
    if previous:
        assert "測試市範例路 1 號" in package_send.queued[0].payload_json


@pytest.mark.parametrize("change,value,error", [
    ("dates_saved", False, "candidate_weekly_service_dates_not_ready"),
    ("recipient", "U" + "b" * 32, "candidate_information_preview_stale"),
    ("address", "測試市範例路 2 號", "candidate_information_preview_stale"),
])
def test_candidate_package_rechecks_readiness_before_any_write(package_send, change, value, error):
    preview = package_send.preview()
    package_send.facts[change] = value
    if change == "dates_saved":
        blocked = package_send.preview()
        assert blocked.preview_fingerprint is None
        assert [document.info_type for document in blocked.documents] == [1, 2]
    with pytest.raises(ValueError, match=error):
        package_send.send(preview.preview_fingerprint)
    assert package_send.queued == package_send.events == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("caregivers", [1, 2])
def test_customer_weekly_projection_allocates_whole_case_before_caregiver_split(monkeypatch, reverse, caregivers):
    from contextlib import nullcontext
    from datetime import timedelta, timezone
    from decimal import Decimal
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes import matches, staff_web_profile
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.line.identities import LineUserId
    from domains.scheduling.matching_communication import CaregiverWillingness, CustomerMatchingDecision, MatchingPlanReference
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
    from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
    from subsystems.scheduling.matching_notification_contracts import MatchingContactState, MatchingSegmentContact

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.CITIZEN, Decimal(120),
                                HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), selfpay), ServicePricingPlan(20, Decimal(8), eligible))
    if reverse:
        plans = plans[::-1]
    start = date(2027, 5, 3)
    dates = tuple(day for i in range(70) if (day := start + timedelta(days=i)).weekday() < 5 and day not in (
        date(2027, 5, 12), date(2027, 5, 20),
    ))[:44]
    periods = [(dates[0].isoformat(), dates[-1].isoformat())] if caregivers == 1 else [
        (dates[0].isoformat(), dates[9].isoformat()), (dates[10].isoformat(), dates[-1].isoformat()),
    ]
    repository = confirmation_repository(monkeypatch, [day.isoformat() for day in dates], periods,
                                         ordered_pricing_payload=ordered_plans_payload(eligible, plans),
                                         hours_per_day=float(plans[0].daily_hours))
    # Keep unrelated contact/fresh availability guards as explicit test ports;
    # the actual app, repo, service-date allocation and HTTP output are exercised.
    reference = MatchingPlanReference("CASE-1", 1, 0)
    state = MatchingContactState(reference, "proposed", True, "洽談中", LineUserId("U-synthetic-customer"),
                                 CustomerMatchingDecision.PENDING, None, tuple(
        MatchingSegmentContact(i, i, i, f"測試月嫂{i}", LineUserId(f"U-synthetic-caregiver{i}"),
                               first, last, CaregiverWillingness.WILLING)
        for i, (first, last) in enumerate(periods, start=1)
    ))
    monkeypatch.setattr(repository, "get_contact_state", lambda *args, **kwargs: state)
    application = MatchingNotificationApplication(lambda: nullcontext(SimpleNamespace(matching_notifications=repository)),
                                                    lambda: datetime.now(timezone.utc),
                                                    availability_validator=lambda *_: None)
    monkeypatch.setattr(matches, "matching_notifications", application)
    app = FastAPI()
    app.include_router(matches.router)
    app.include_router(staff_web_profile.router)
    app.dependency_overrides[matches.require_line_matching_reader] = lambda: SimpleNamespace(
        id=1, username="operator", effective_capabilities=lambda: frozenset({"line.matching.read"}),
    )
    response = TestClient(app).get("/api/v1/orders/CASE-1/matching-plans/1/customer-confirmation/preview",
                                   params={"expected_version": 0})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["weekly_service_ready"] and data["send_allowed"]
    rows = data["weekly_service_rows"]
    expected = [float(plan.daily_hours) for plan in plans for _ in range(plan.service_days)]
    assert [row["service_hours_per_day"] for row in rows for _ in range(row["weekly_work_days"])] == expected
    assert sum(row["weekly_work_days"] for row in rows) == 44
    assert sum(row["weekly_hours"] for row in rows) == 472
    assert {row["staff_id"] for row in rows} == set(range(1, caregivers + 1))
    if caregivers == 2:
        assert sum(row["weekly_work_days"] for row in rows if row["staff_id"] == 1) == 10
        assert sum(row["weekly_hours"] for row in rows if row["staff_id"] == 2) == sum(expected[10:])
    package = repository.customer_confirmation_package("CASE-1", 1)
    assert [row["weekly_hours"] for row in package["weekly_service_rows"]] == [row["weekly_hours"] for row in rows]
    section, = weekly_document("CASE-1", package["weekly_service_rows"]).sections
    assert sum(float(row[4]) for row in section.rows) == 472
    assert {float(row[2]) for row in section.rows} == {13, 8}


def test_confirmation_core_preserves_fields_fingerprint_and_lock_mode(monkeypatch):
    from subsystems.scheduling.matching_notification_application import _customer_confirmation_fingerprint

    repository = confirmation_repository(
        monkeypatch,
        ["2026-10-07", "2026-10-10", "2026-10-12"],
        [("2026-10-05", "2026-10-12")],
        installments={"deposit_amount_ntd": 12000},
    )
    calls = []
    original = repository._load_customer_confirmation_core

    def tracked_core(*args, **kwargs):
        calls.append(("core", kwargs["for_update"], kwargs["collect_blockers"]))
        return original(*args, **kwargs)

    def information(_self, case_no, plan_id, kind, *, for_update=False):
        calls.append(("information", kind, for_update))
        return ({"case_no": case_no, "plan_id": plan_id, "kind": kind},)

    monkeypatch.setattr(repository, "_load_customer_confirmation_core", tracked_core)
    monkeypatch.setattr(
        "infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.preview_matching_plan_information",
        information,
    )
    monkeypatch.setattr(repository, "_customer_confirmation_bank_account", lambda _: {"bank_code": "TEST"})
    preview = repository.customer_confirmation_preview("CASE-1", 1)
    package = repository.customer_confirmation_package("CASE-1", 1)
    assert calls == [
        ("core", False, True), ("information", 1, False), ("information", 2, False),
        ("core", True, False), ("information", 1, True), ("information", 2, True),
    ]
    assert preview["caregiver_web_profiles"] == package["profiles"]
    assert preview["estimated_installments"] == {"deposit_amount_ntd": 12000}
    keys = ("order_information_1", "order_information_2", "weekly_service_rows", "bank_account_info")
    for key in keys:
        assert package[key] == preview[key]

    def fingerprint(data, profiles):
        return _customer_confirmation_fingerprint(
            *(data[key] for key in keys[:3]), [item["id"] for item in profiles], None,
            bank_account_info=data["bank_account_info"],
        )
    assert fingerprint(package, package["profiles"]) == fingerprint(preview, preview["caregiver_web_profiles"])
    assert package["legacy_weekly_service_rows"][-1]["week_end_date"] == "2026-10-18"
    assert package["weekly_service_rows"][-1]["week_end_date"] == "2026-10-12"
    assert "legacy_weekly_service_rows" not in preview


@pytest.mark.parametrize("missing", [1, 2])
def test_confirmation_core_missing_information_preview_collects_send_rejects(monkeypatch, missing):
    repository = confirmation_repository(
        monkeypatch, ["2026-10-07"], [("2026-10-07", "2026-10-07")],
    )

    def information(_self, _case_no, _plan_id, kind, *, for_update=False):
        if kind == missing:
            raise ValueError("missing order facts")
        return ({"kind": kind},)

    monkeypatch.setattr(
        "infrastructure.mysql.matching_notification_repository.MySqlOrderInformationRepository.preview_matching_plan_information",
        information,
    )
    preview = repository.customer_confirmation_preview("CASE-1", 1)
    assert not preview[f"order_information_{missing}_ready"]
    assert preview[f"order_information_{3-missing}_ready"]
    assert preview["weekly_service_ready"]
    assert preview[f"order_information_{missing}"] == ()
    assert preview["blockers"] == (f"訂單資訊－{missing} 尚未就緒。",)
    with pytest.raises(ValueError, match="missing order facts"):
        repository.customer_confirmation_package("CASE-1", 1)
