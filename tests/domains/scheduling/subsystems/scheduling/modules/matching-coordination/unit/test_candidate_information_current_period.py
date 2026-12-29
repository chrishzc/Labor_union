"""Fresh candidate information and coverage use the same current Orders period."""

from datetime import date, timedelta
from types import SimpleNamespace
import json

import pytest
from subsystems.scheduling import candidate_contact_pool_workflow as workflow


class Cursor:
    rowcount = 1
    lastrowid = 9

    def __init__(self, existing=None, *, saved_dates=()):
        self.saved_dates = saved_dates
        self.existing = existing
        self.current = None
        self.statements = []
        self.entry = {
            "pool_id": 3, "staff_id": 7, "order_status": "洽談中",
            "line_user_id": "U" + "a" * 32,
            "service_start_date": date(2026, 9, 1), "service_end_date": date(2026, 9, 20),
            "order_start_date": date(2026, 11, 20), "order_end_date": date(2026, 12, 19),
            "coverage_fingerprint": "old-coverage", "active_marker": 1, "candidate_status": "active",
        }

    def execute(self, statement, parameters):
        self.statements.append((statement, parameters))
        if "AS blocker FROM orders WHERE orders.case_no=" in statement:
            self.current = {"blocker": None}
        elif "SELECT p.id AS pool_id" in statement:
            self.current = self.entry
        elif "SELECT id,pool_id,candidate_id,event_type" in statement:
            self.current = self.existing
        elif statement.startswith('SELECT id FROM caregiver_candidate_contact_events'):
            self.current = None

    def fetchone(self):
        return self.current

    def fetchall(self):
        assert "FROM confirmed_service_date_versions" in self.statements[-1][0]
        return [{"service_date": day} for day in self.saved_dates]


@pytest.fixture
def ports(monkeypatch):
    calls = []

    def require(case, staff, start, end):
        calls.append(("coverage", start, end))
        return {"staff_id": staff}

    class Information:
        def __init__(self, connection):
            pass

        def preview_candidate_information(self, case, candidate, info_type, **kwargs):
            calls.append(("preview", kwargs["service_period"]))
            start, end = kwargs["service_period"]
            return SimpleNamespace(info_type=info_type, staff_name="月嫂甲", preview_fingerprint=f"{start}:{end}", line_sections=(
                SimpleNamespace(title="服務約定", rows=(("預計服務開始日", str(start)), ("預計服務結束日", str(end)))),
            ))

    class Delivery:
        def __init__(self, connection):
            pass

        def enqueue(self, request):
            calls.append(("enqueue",))
            return SimpleNamespace(task_id=SimpleNamespace(value=10))

    monkeypatch.setattr(workflow, "_require_current_candidate", require)
    monkeypatch.setattr(workflow, "_coverage_fingerprint", lambda *args: "current-coverage")
    monkeypatch.setattr(workflow, "MySqlOrderInformationRepository", Information)
    monkeypatch.setattr(workflow, "MySqlLineDeliveryTaskRepository", Delivery)
    monkeypatch.setattr(workflow, "configured_message_payload", lambda _connection, _key, card, _values: card)
    monkeypatch.setattr("subsystems.line.table_image_messages.image_url", lambda _key, index, _now: f"https://example.test/image/{index}")
    return calls


def test_standard_send_refreshes_changed_period_and_preserves_history(ports):
    cursor = Cursor()
    preview, _ = workflow._information_package_preview(object(), "CASE-1", 17, service_period=(date(2026, 11, 20), date(2026, 12, 19)))
    ports.clear()
    receipt = workflow._send_information_in_transaction(
        object(), cursor, "CASE-1", 17, "admin", "send-current", preview.preview_fingerprint,
    )
    assert receipt["line_task_id"] == 10
    assert ("coverage", "2026-11-20", "2026-12-19") in ports
    assert ("preview", (date(2026, 11, 20), date(2026, 12, 19))) in ports
    update = next(values for sql, values in cursor.statements if sql.startswith("UPDATE caregiver_candidate_contact_entries"))
    assert update[:2] == (date(2026, 11, 20), date(2026, 12, 19))
    event = next(values for sql, values in cursor.statements if "candidate_period_refreshed" in str(values))
    payload = json.loads(event[-1])
    assert payload["before_end_date"] == "2026-09-20"
    assert payload["after_end_date"] == "2026-12-19"


def test_send_uses_current_saved_dates_for_preview_coverage_and_persisted_period(ports):
    start, end = date(2027, 1, 25), date(2027, 3, 18)
    cursor = Cursor(saved_dates=(start, end))
    cursor.entry.update(order_start_date=date(2027, 1, 24), order_end_date=date(2027, 3, 22))
    preview, _ = workflow._information_package_preview(object(), "CASE-1", 17, service_period=(start, end))
    ports.clear()

    receipt = workflow._send_information_in_transaction(
        object(), cursor, "CASE-1", 17, "admin", "send-saved", preview.preview_fingerprint,
    )

    assert receipt["line_task_id"] == 10
    assert ("coverage", "2027-01-25", "2027-03-18") in ports
    assert ("preview", (start, end)) in ports
    update = next(values for sql, values in cursor.statements if sql.startswith("UPDATE caregiver_candidate_contact_entries"))
    assert update[:2] == (start, end)
    event = next(values for sql, values in cursor.statements if "candidate_period_refreshed" in str(values))
    assert json.loads(event[-1])["after_end_date"] == "2027-03-18"


def test_changed_saved_dates_reject_the_previous_preview_before_updates_or_delivery(ports):
    start, new_end = date(2027, 1, 25), date(2027, 3, 18)
    cursor = Cursor(saved_dates=(start, new_end))
    previous, _ = workflow._information_package_preview(
        object(), "CASE-1", 17, service_period=(start, date(2027, 3, 17)),
    )
    ports.clear()
    with pytest.raises(ValueError, match="candidate_information_preview_stale"):
        workflow._send_information_in_transaction(
            object(), cursor, "CASE-1", 17, "admin", "send-stale-saved", previous.preview_fingerprint,
        )
    assert all(sql.startswith("SELECT") for sql, _ in cursor.statements)
    assert ("enqueue",) not in ports


def test_old_preview_is_rejected_before_any_send_or_period_write(ports):
    cursor = Cursor()
    with pytest.raises(ValueError, match="candidate_information_preview_stale"):
        workflow._send_information_in_transaction(
            object(), cursor, "CASE-1", 17, "admin", "stale-current", "old",
        )
    assert not any(call[0] == "enqueue" for call in ports)
    assert all(sql.startswith("SELECT") for sql, _ in cursor.statements)


def test_existing_receipt_replays_without_refreshing_or_sending(ports):
    cursor = Cursor({"id": 20, "pool_id": 3, "candidate_id": 17, "event_type": "info_1_sent",
                     "actor": "admin", "payload": {"preview_fingerprint": "old", "line_task_id": 10, "information_package": True}})
    receipt = workflow._send_information_in_transaction(
        object(), cursor, "CASE-1", 17, "admin", "replay-old", "old",
    )
    assert receipt["status"] == "idempotent_replay"
    assert ports == []
    assert all(sql.startswith("SELECT") for sql, _ in cursor.statements)


def test_offline_willing_candidate_refreshes_period_then_records_willingness(ports, monkeypatch):
    class OfflineCursor(Cursor):
        def __init__(self):
            super().__init__()
            self.entry.update(id=17, status="active", line_user_id=None)
            self.events = [
                {"id": 5, "event_type": "willingness_changed",
                 "payload": {"willingness": "willing", "reason": "old period"}},
            ]

        def execute(self, statement, parameters):
            super().execute(statement, parameters)
            if statement.startswith("SELECT case_no,status FROM orders"):
                self.current = {"case_no": "CASE-1", "status": "洽談中"}
            elif statement.startswith("SELECT id FROM caregiver_candidate_contact_pools"):
                self.current = {"id": 3}
            elif statement.startswith("SELECT id,status,service_start_date"):
                self.current = self.entry
            elif statement.startswith("UPDATE caregiver_candidate_contact_entries"):
                start, end, coverage, candidate = parameters
                assert candidate == self.entry["id"]
                self.entry.update(service_start_date=date.fromisoformat(str(start)),
                                  service_end_date=date.fromisoformat(str(end)), coverage_fingerprint=coverage)
            elif "'willingness_changed'" in statement and statement.startswith("INSERT"):
                self.lastrowid += 1
                self.events.append({
                    "id": self.lastrowid, "event_type": "willingness_changed",
                    "payload": json.loads(parameters[-1]),
                })
            elif "'candidates_added'" in statement and statement.startswith("INSERT"):
                self.existing = {"pool_id": 3, "candidate_id": None, "event_type": "candidates_added",
                                 "actor": parameters[-2], "payload": parameters[-1]}

    cursor = OfflineCursor()
    monkeypatch.setattr(workflow, "lock_active_candidate_staff", lambda *_: None)
    monkeypatch.setattr(workflow, "_run_in_application_uow", lambda operation: operation(object(), cursor))
    def coverage(case, staff, start, end):
        ports.append(("coverage", start, end))
        assert case == "CASE-1" and staff == 7
        return {"staff_id": staff, "case_period_start": start, "case_period_end": end}
    monkeypatch.setattr(workflow, "_require_current_candidate", coverage)
    update = [{"staff_id": 7, "start_date": "2026-11-20", "end_date": "2026-12-19"}]
    receipt = workflow.add_candidates("CASE-1", update, "admin", "offline-refresh")
    assert receipt == {"pool_id": 3, "candidate_ids": [17], "status": "recorded"}
    assert cursor.entry["line_user_id"] is None
    assert cursor.entry["service_start_date"] == date(2026, 11, 20)
    assert cursor.entry["service_end_date"] == date(2026, 12, 19)
    assert cursor.entry["coverage_fingerprint"] == "current-coverage"
    assert cursor.events[-1]["payload"]["response_kind"] == "candidate_period_refreshed"
    assert cursor.events[-1]["payload"]["before_start_date"] == "2026-09-01"
    assert cursor.events[-1]["payload"]["after_end_date"] == "2026-12-19"
    assert workflow._candidate_projection(cursor.events)[0] == "pending"
    assert workflow.add_candidates("CASE-1", update, "admin", "offline-refresh") == receipt
    assert len(cursor.events) == 2
    cursor.existing = None
    response = workflow.record_willingness("CASE-1", 17, "willing", "new period", "admin", "offline-response")
    assert response == {"status": "recorded", "event_id": cursor.events[-1]["id"]}
    assert workflow._candidate_projection(cursor.events)[0] == "willing"
    assert cursor.events[0]["payload"]["reason"] == "old period"
    assert not any("enqueue" in call for call in ports)


@pytest.mark.parametrize(("service_days", "cap"), [(41, 194), (None, 180)])
def test_information_current_period_uses_orders_range_before_any_send(ports, service_days, cap):
    start = date(2027, 1, 18)
    cursor = Cursor()
    cursor.entry.update(service_days=service_days, order_start_date=start,
                        order_end_date=start + timedelta(days=cap - 1))
    assert workflow._current_service_period(cursor.entry, ()) == (
        start, start + timedelta(days=cap - 1),
    )
    cursor.entry["order_end_date"] = start + timedelta(days=cap)
    with pytest.raises(workflow.CandidateMatchingError, match="candidate_inquiry_dates_too_long"):
        workflow._current_service_period(cursor.entry, ())
    assert all(sql.startswith("SELECT") for sql, _ in cursor.statements)
    assert ports == []
