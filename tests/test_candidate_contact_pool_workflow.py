"""File: test_candidate_contact_pool_workflow.py
Description: 驗證候選聯繫池 projection 與 typed query state。
"""

import json
from datetime import date, datetime, timezone

import pytest

import subsystems.scheduling.candidate_contact_pool_workflow as workflow

from subsystems.scheduling.candidate_contact_pool_workflow import (
    CandidateContactEventState,
    CandidateContactEntryState,
    CandidateContactPoolState,
    CandidateInformationDelivery,
    CandidateInformationState,
    _candidate_projection,
    _coverage_fingerprint,
    _manual_information_preview,
)
from shared_kernel.fingerprints import fingerprint_payload


def test_candidate_contact_event_state_constructor_validation():
    occurred_at = datetime(2026, 8, 22, 10, 0, tzinfo=timezone.utc)
    fingerprint = "a" * 64
    added = CandidateContactEventState(
        id=1,
        candidate_id=None,
        event_key="evt-added",
        event_type="candidates_added",
        actor="admin",
        occurred_at=occurred_at,
        payload_fingerprint=fingerprint,
    )
    changed = CandidateContactEventState(
        id=2,
        candidate_id=8,
        event_key="evt-changed",
        event_type="willingness_changed",
        actor="admin",
        occurred_at=occurred_at,
        payload_fingerprint=fingerprint,
    )
    state = CandidateContactPoolState(
        pool_id=3,
        case_no="CASE-1",
        candidates=(),
        events=(added, changed),
    )
    assert state.events == (added, changed)

    with pytest.raises(ValueError):
        CandidateContactEventState(
            id=3,
            candidate_id=8,
            event_key="evt",
            event_type="candidates_added",
            actor="admin",
            occurred_at=occurred_at,
            payload_fingerprint=fingerprint,
        )
    with pytest.raises(ValueError):
        CandidateContactEventState(
            id=4,
            candidate_id=None,
            event_key="evt",
            event_type="info_1_sent",
            actor="admin",
            occurred_at=occurred_at,
            payload_fingerprint=fingerprint,
        )
    with pytest.raises(ValueError):
        CandidateContactEventState(
            id=5,
            candidate_id=8,
            event_key="evt",
            event_type="willingness_changed",
            actor="admin",
            occurred_at=occurred_at,
            payload_fingerprint="G" * 64,
        )
    with pytest.raises(ValueError):
        CandidateContactPoolState(
            pool_id=3,
            case_no="CASE-1",
            candidates=(),
            events=(changed, added),
        )


def test_candidate_projection_ignores_irrelevant_legacy_event_payloads():
    events = [
        {
            "event_type": "candidates_added",
            "payload": "",
            "occurred_at": datetime(2026, 8, 12, tzinfo=timezone.utc),
        },
        {
            "event_type": "info_1_sent",
            "payload": '{"delivery_status":"queued"}',
            "occurred_at": datetime(2026, 8, 12, 1, tzinfo=timezone.utc),
        },
    ]

    willingness, reason, _, information = _candidate_projection(events)

    assert willingness == "pending"
    assert reason is None
    assert information["1"] == {"status": "queued", "sent_at": "2026-08-12T01:00:00+00:00"}


def test_coverage_fingerprint_is_stable_for_fresh_availability_facts():
    candidate = {
        "staff_id": 531,
        "case_period_start": "2026-12-06",
        "case_period_end": "2026-12-20",
        "required_service_dates": ["2026-12-06", "2026-12-07"],
        "supported_service_dates": ["2026-12-06", "2026-12-07"],
        "source_scheduling_version": 9,
    }

    assert _coverage_fingerprint("115000015", candidate) == _coverage_fingerprint(
        "115000015", candidate
    )


def test_manual_information_preview_binds_candidate_version_and_evidence():
    occurred_at = datetime(2026, 8, 24, 10, 0, tzinfo=timezone.utc)
    candidate = CandidateContactEntryState(
        id=8,
        staff_id=531,
        service_start_date=date(2026, 9, 1),
        service_end_date=date(2026, 9, 3),
        status="active",
        created_at=occurred_at,
        staff_name="王小美",
        willingness="pending",
        reason=None,
        information=CandidateInformationState(),
    )
    state = CandidateContactPoolState(
        pool_id=3,
        case_no="CASE-1",
        candidates=(candidate,),
        events=(
            CandidateContactEventState(
                id=11,
                candidate_id=None,
                event_key="evt-added",
                event_type="candidates_added",
                actor="admin",
                occurred_at=occurred_at,
                payload_fingerprint="a" * 64,
            ),
        ),
    )

    preview = _manual_information_preview(
        state,
        8,
        1,
        "phone",
        "已透過電話逐項說明粗篩案況",
        "admin",
    )

    assert preview["expected_version"] == 11
    assert preview["staff_id"] == 531
    assert preview["current_status"] is None
    assert preview["apply_allowed"] is True
    assert len(preview["preview_fingerprint"]) == 64

    selected = CandidateContactPoolState(
        pool_id=3,
        case_no="CASE-1",
        candidates=(
            CandidateContactEntryState(
                id=8,
                staff_id=531,
                service_start_date=date(2026, 9, 1),
                service_end_date=date(2026, 9, 3),
                status="selected",
                created_at=occurred_at,
                staff_name="王小美",
                willingness="willing",
                reason=None,
                information=CandidateInformationState(),
            ),
        ),
    )
    with pytest.raises(ValueError, match="read_only"):
        _manual_information_preview(
            selected, 8, 1, "phone", "電話確認", "admin"
        )


def test_candidate_projection_preserves_manual_confirmation_as_distinct_delivery_fact():
    occurred_at = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    _, _, _, information = _candidate_projection(
        [
            {
                "event_type": "info_1_sent",
                "payload": json.dumps(
                    {
                        "delivery_status": "manually_confirmed",
                        "confirmation_method": "phone",
                        "reason": "電話確認",
                    }
                ),
                "occurred_at": occurred_at,
            }
        ]
    )

    assert information["1"] == {
        "status": "manually_confirmed",
        "sent_at": occurred_at.isoformat(),
    }


def test_query_pool_returns_typed_full_projection_and_closes_resources(monkeypatch):
    pool = {"id": 3, "case_no": "CASE-1"}
    created_at = datetime(2026, 8, 22, 10, 0, tzinfo=timezone.utc)
    sent_at = datetime(2026, 8, 22, 10, 1, tzinfo=timezone.utc)
    entries = [
        {
            "id": 8,
            "staff_id": 7,
            "service_start_date": date(2026, 9, 1),
            "service_end_date": date(2026, 9, 3),
            "status": "active",
            "created_at": created_at,
            "staff_name": "王小美",
        }
    ]
    events = [
        {
            "id": 11,
            "candidate_id": 8,
            "event_type": "info_1_sent",
            "event_key": "evt-info",
            "actor": "admin",
            "payload": json.dumps({"delivery_status": "queued"}),
            "occurred_at": sent_at,
        },
        {
            "id": 12,
            "candidate_id": 8,
            "event_type": "willingness_changed",
            "event_key": "evt-willingness",
            "actor": "admin",
            "payload": json.dumps({"willingness": "willing", "reason": None}),
            "occurred_at": sent_at,
        },
    ]

    class FakeCursor:
        def __init__(self):
            self.fetchall_calls = 0
            self.closed = False

        def execute(self, query, params):
            del query, params

        def fetchone(self):
            return pool

        def fetchall(self):
            self.fetchall_calls += 1
            return entries if self.fetchall_calls == 1 else events

        def close(self):
            self.closed = True

        def commit(self):
            raise AssertionError("query_pool must not commit")

        def rollback(self):
            raise AssertionError("query_pool must not rollback")

    class FakeConnection:
        def __init__(self, cursor):
            self._cursor = cursor
            self.closed = False

        def cursor(self):
            return self._cursor

        def close(self):
            self.closed = True

        def commit(self):
            raise AssertionError("query_pool must not commit")

        def rollback(self):
            raise AssertionError("query_pool must not rollback")

    fake_cursor = FakeCursor()
    fake_connection = FakeConnection(fake_cursor)
    monkeypatch.setattr(workflow, "get_connection", lambda: fake_connection)

    result = workflow.query_pool("CASE-1")

    assert isinstance(result, CandidateContactPoolState)
    assert result.pool_id == 3
    assert result.case_no == "CASE-1"
    assert isinstance(result.candidates, tuple)
    assert len(result.candidates) == 1
    entry = result.candidates[0]
    assert isinstance(entry, CandidateContactEntryState)
    assert entry.service_start_date == date(2026, 9, 1)
    assert entry.service_end_date == date(2026, 9, 3)
    assert entry.created_at == created_at
    assert isinstance(entry.information, CandidateInformationState)
    assert isinstance(entry.information.information_1, CandidateInformationDelivery)
    assert entry.information.information_1.status == "queued"
    assert entry.information.information_1.sent_at == sent_at
    assert entry.willingness == "willing"
    assert entry.reason is None
    assert len(result.events) == 2
    assert [event.id for event in result.events] == [11, 12]
    assert result.events[0].event_key == "evt-info"
    assert result.events[0].actor == "admin"
    assert result.events[0].payload_fingerprint == fingerprint_payload(
        {"delivery_status": "queued"}
    ).value
    assert len(result.events[1].payload_fingerprint) == 64
    assert not hasattr(result.events[0], "payload")
    assert fake_cursor.closed is True
    assert fake_connection.closed is True


class _Step3SalaryConnection:
    """Synthetic owner rows; keep the production query, projection and renderers."""

    def __init__(self, *, segmented=False):
        from datetime import timedelta

        days, hours, rate, floor_fee = (5, 8, 300, 1000) if segmented else (2, 1.5, 301, 0)
        start = date(2026, 9, 1)
        self.dates = tuple(start + timedelta(days=offset) for offset in range(days))
        self.order = {
            "case_no": "CASE-1",
            "planned_start_date": self.dates[0],
            "planned_end_date": self.dates[-1],
            "service_days": days,
            "service_hours_per_day": hours,
            "service_start_time": timedelta(hours=8),
            "service_end_time": timedelta(hours=8 + hours),
            "service_end_day_offset": 0,
            "requires_cooking": False,
            "floor_fee": floor_fee,
            "client_identity_status": "一般市民",
            "payroll_hourly_rate_ntd": rate,
        }
        self.target = {
            "staff_name": "測試月嫂甲", "line_user_id": "U" + "a" * 32,
            "assigned_start_date": self.dates[0], "assigned_end_date": self.dates[-1],
        }
        self.segments = tuple({
            "assignment_id": segment,
            "staff_id": staff,
            "assigned_start_date": self.dates[first],
            "assigned_end_date": self.dates[last],
            "staff_name": name,
        } for segment, staff, first, last, name in (
            ((17, 9, 0, 2, "測試月嫂甲"), (18, 10, 3, 4, "測試月嫂乙")) if segmented else ()
        ))
        self.rows = []
        self.segmented = segmented

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, statement, params):
        assert statement.lstrip().startswith("SELECT"), statement
        if "FROM orders" in statement:
            self.rows = [self.order.copy()]
        elif "FROM caregiver_candidate_contact_entries" in statement:
            self.rows = [self.target.copy()]
        elif "FROM caregiver_matching_plans p " in statement:
            plan_id, segment_id = params
            assert plan_id == 51
            selected = next(segment for segment in self.segments if segment["assignment_id"] == segment_id)
            self.rows = [{
                "case_no": "CASE-1", "start_date": selected["assigned_start_date"],
                "end_date": selected["assigned_end_date"], "city": "台北市", "service_type": "到府服務",
            }]
        elif "FROM caregiver_matching_plans plan" in statement:
            self.rows = list(self.segments)
        elif "confirmed_service_date_versions" in statement:
            self.rows = [{"service_date": day} for day in self.dates]
        elif "FROM holidays" in statement:
            self.rows = []
            if self.segmented:
                row = {"holiday_date": self.dates[3]}
                if "holiday_name" in statement:
                    row["holiday_name"] = "測試國定假日"
                self.rows = [row]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(("segmented_fixture", "amount"), ((False, "903"), (True, "15,400")))
def test_workbench_full_case_http_previews_match_line_document(monkeypatch, segmented_fixture, amount):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes import candidate_contact_pool as routes

    connection = _Step3SalaryConnection(segmented=segmented_fixture)
    monkeypatch.setattr(routes.workflow, "get_connection", lambda: connection)
    app = FastAPI()
    for authorize in (routes.require_line_matching_reader, routes.require_line_matching_sender):
        app.dependency_overrides[authorize] = lambda: object()
    app.include_router(routes.router)

    root = "/api/v1/orders/CASE-1/candidate-contact-pool"
    with TestClient(app) as client:
        for path in (
            "/information/preview?info_type=1",
            "/candidates/91/information/preview?info_type=1",
            "/candidates/91/information/package/preview",
        ):
            response = client.get(root + path)
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            document = data
            if "documents" in data:
                document = next(item for item in data["documents"] if item["info_type"] == 1)
                weekly_document = next(item for item in data["documents"] if item["info_type"] == 3)
                weekly_values = [value for section in weekly_document["line_sections"] for _, value in section["rows"]]
                if segmented_fixture:
                    notice = f"{connection.dates[3].isoformat()} 測試國定假日"
                    assert any(value.splitlines()[-1] == notice for value in weekly_values)
                else:
                    assert all(len(value.splitlines()) == 1 for value in weekly_values)
            sections = {section["title"]: dict(section["rows"]) for section in document["line_sections"]}
            assert sections["月嫂薪資"]["預估總薪資"] == f"預估 NT$ {amount}"


def test_segment_line_packet_uses_only_target_pay_with_holiday_and_floor_share():
    from domains.scheduling.matching_communication import MatchingNotificationKind
    from infrastructure.mysql.matching_notification_repository import MySqlMatchingNotificationRepository
    from subsystems.scheduling.matching_line_cards import caregiver_information_card

    connection = _Step3SalaryConnection(segmented=True)
    repository = MySqlMatchingNotificationRepository(connection)
    for segment, amount, excluded in ((17, "7,800", "7,600"), (18, "7,600", "7,800")):
        packet = caregiver_information_card(
            MatchingNotificationKind.CAREGIVER_INFO_1,
            repository.caregiver_card_facts(51, segment, include_salary_trial=True),
            "safe-token-12345678901234567890",
        )
        rendered = json.dumps(json.loads(packet), ensure_ascii=False)
        assert f"預估 NT$ {amount}" in rendered
        assert excluded not in rendered and "15,400" not in rendered


def test_contact_event_whitelists_accept_all_schema_enum_values():
    from datetime import timezone
    from infrastructure.mysql.historical_baseline_matching_owner_adapter import _parse_pool
    from subsystems.scheduling.candidate_contact_pool_workflow import CandidateContactEventState

    all_event_types = (
        "candidates_added",
        "info_1_sent",
        "info_2_sent",
        "info_3_sent",
        "willingness_changed",
        "candidate_selected",
        "candidate_withdrawn",
    )
    fingerprint = "0" * 64
    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)

    for idx, event_type in enumerate(all_event_types, 1):
        state = CandidateContactEventState(
            id=idx,
            candidate_id=None if event_type == "candidates_added" else 101,
            event_key=f"evt:{idx}",
            event_type=event_type,
            actor="admin:1",
            occurred_at=now,
            payload_fingerprint=fingerprint,
        )
        assert state.event_type == event_type

    with pytest.raises(ValueError, match="event_type_invalid"):
        CandidateContactEventState(
            id=99,
            candidate_id=101,
            event_key="evt:99",
            event_type="unknown_event",
            actor="admin:1",
            occurred_at=now,
            payload_fingerprint=fingerprint,
        )

    pool = {"id": 31}
    entries = [{"id": 101, "pool_id": 31, "staff_id": 501, "active_marker": 1}]
    events = [
        {
            "id": idx,
            "pool_id": 31,
            "candidate_id": None if event_type == "candidates_added" else 101,
            "event_key": f"evt:{idx}",
            "event_type": event_type,
            "payload": {"candidate_ids": [101]} if event_type == "candidates_added" else {},
        }
        for idx, event_type in enumerate(all_event_types, 1)
    ]
    error, parsed_entries, parsed_events = _parse_pool(pool, entries, events, "115000214")
    assert error is None
    assert len(parsed_entries) == 1
    assert [e["event_type"] for e in parsed_events] == list(all_event_types)

    err_bad, _, _ = _parse_pool(
        pool,
        entries,
        [{**events[0], "candidate_id": 101, "event_type": "unknown_event", "payload": {}}],
        "115000214",
    )
    assert err_bad == "matching_candidate_pool_event_malformed"
