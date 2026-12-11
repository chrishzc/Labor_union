"""
File: test_staff_monthly_calendar_service.py
Description: 驗證月嫂月份排班、等待鎖與服務前防撞緩衝的唯讀投影。
"""

from contextlib import closing
from datetime import date, datetime, timedelta
import sqlite3

from subsystems.scheduling import staff_monthly_calendar_query as staff_monthly_calendar_schedule_service
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
import pytest


BUSINESS_CLOCK = FixedBusinessClock(datetime(2026, 8, 23, 12, 0, tzinfo=TAIPEI_TIME_ZONE))


class FakeCursor:
    def __init__(self, responses):
        self.responses = list(responses)
        self.current = None
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))
        self.current = self.responses.pop(0)

    def fetchone(self):
        if isinstance(self.current, list):
            return self.current[0] if self.current else None
        return self.current

    def fetchall(self):
        return self.current


class FakeConnection:
    def __init__(self, responses, reservations=()):
        self.cursor_obj = FakeCursor([*responses, reservations])
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


def row(**overrides):
    return {
        "work_date": date(2026, 7, 3),
        "is_work_day": True,
        "is_double_pay": False,
        "notes": None,
        "schedule_id": 100,
        "case_no": "115000001",
        "assignment_id": 1,
        "client_name": "客戶甲",
        **overrides,
    }


def test_historical_reservation_spans_month_boundary_as_nonworking_occupancy(monkeypatch):
    reservation = {
        "case_no": "HIS-001",
        "staff_id": 7,
        "staff_name": "月嫂甲",
        "client_name": "客戶甲",
        "order_status": "歷史訂單－未服務",
        "start_date": date(2026, 6, 30),
        "end_date": date(2026, 7, 2),
    }
    connection = FakeConnection([{"id": 7}, [], [], [], [], []], [reservation])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(7, 2026, 7)

    days = [row for row in result["days"] if row["status"] == "historical_reservation"]
    assert [row["work_date"] for row in days] == ["2026-07-01", "2026-07-02"]
    assert all(row["case_no"] == "HIS-001" and row["assignment_id"] is None and not row["is_work_day"] for row in days)
    assert result["schedule_map"][1]["status"] == "historical_reservation"
    assert result["schedule_map"][3]["status"] == "white"


def test_get_staff_monthly_calendar_schedule_keeps_per_day_rows_and_base_shape(monkeypatch):
    rows = [
        row(id=10, work_date=date(2026, 7, 3), assignment_id=11, is_work_day=True, client_name="客戶 A"),
        row(id=11, work_date=date(2026, 7, 3), assignment_id=12, is_work_day=False, client_name="客戶 A"),
        row(id=12, work_date=date(2026, 7, 5), assignment_id=13, is_work_day=True, client_name="客戶 B"),
    ]
    lock_rows = [
        {
            "work_date": date(2026, 7, 4),
            "staff_id": 7,
            "lock_id": 90,
            "plan_id": 80,
            "case_no": "115000002",
            "client_name": "客戶 C",
            "order_status": "洽談中",
            "staff_name": "月嫂甲",
        }
    ]
    assignment_buffer_rows = []
    connection = FakeConnection([{"id": 7}, rows, [], lock_rows, assignment_buffer_rows, []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=7
    )

    assert result["staff_id"] == 7
    assert result["year"] == 2026
    assert result["month"] == 7
    assert len(result["days"]) == 32
    assert result["days"][0]["status"] == "available"
    assert result["days"][0]["assignment_id"] is None
    assert result["days"][2]["work_date"] == "2026-07-03"
    assert result["days"][2]["status"] == "working"
    assert result["days"][2]["assignment_id"] == 11
    assert result["days"][2]["case_no"] == "115000001"
    assert result["days"][2]["client_name"] == "客戶 A"
    assert result["days"][3]["assignment_id"] == 12
    assert result["days"][3]["status"] == "resting"
    assert result["days"][5]["assignment_id"] == 13
    assert result["days"][5]["status"] == "working"
    waiting = next(
        item
        for item in result["days"]
        if item["work_date"] == "2026-07-04"
        and item["status"] == "waiting_deposit_lock"
    )
    assert waiting["assignment_id"] is None
    assert waiting["case_no"] == "115000002"
    assert waiting["lock_id"] == 90

    assert result["schedule_map"][3]["status"] == "red"
    assert result["schedule_map"][3]["assignment_id"] == 11
    assert result["schedule_map"][5]["status"] == "red"
    assert result["schedule_map"][4]["status"] == "yellow"

    for item in result["days"]:
        assert item["staff_id"] == 7
        assert "work_date" in item
        assert "status" in item
        assert "assignment_id" in item
        assert "case_no" in item
        assert "client_name" in item
        if item["assignment_id"] is not None:
            assert item["assignment_id"] != "115000001"

    query, params = connection.cursor_obj.executed[0]
    assert query == "SELECT 1 AS staff_exists FROM staff WHERE id = %s"
    assert params == (7,)


def test_same_day_shifts_and_overnight_continuation_are_distinct(monkeypatch):
    rows = [
        row(work_date=date(2026, 6, 30), assignment_id=10, service_start_time="22:00",
            service_end_time="06:00", service_end_day_offset=1),
        row(work_date=date(2026, 7, 1), assignment_id=11, service_start_time="08:00",
            service_end_time="12:00", service_end_day_offset=0),
        row(work_date=date(2026, 7, 1), assignment_id=12, service_start_time="13:00",
            service_end_time="17:00", service_end_day_offset=0),
    ]
    connection = FakeConnection([{"id": 7}, rows, [], [], [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)
    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(7, 2026, 7)
    first_day = [item for item in result["days"] if item["work_date"] == "2026-07-01"]
    assert [item["assignment_id"] for item in first_day] == [10, 11, 12]
    assert first_day[0]["service_date"] == "2026-06-30"
    assert first_day[0]["ends_at"] == "2026-07-01T06:00:00+08:00"
    assert first_day[2]["starts_at"] == "2026-07-01T13:00:00+08:00"

    query, params = connection.cursor_obj.executed[1]
    assert "JOIN case_staff_assignments" in query
    assert "o.status AS order_status" in query
    assert "o.order_status" not in query
    assert params == (7, date(2026, 6, 30), date(2026, 7, 31))
    query, params = connection.cursor_obj.executed[3]
    assert "JOIN caregiver_availability_locks" in query
    assert "o.status AS order_status" in query
    assert "o.order_status" not in query
    assert params == (7, date(2026, 6, 30), date(2026, 7, 31))
    query, params = connection.cursor_obj.executed[4]
    assert "COALESCE(o.actual_end_date, csa.assigned_end_date) AS calc_end_date" in query
    assert "assignment_id" in query
    assert params == (7,)
    assert connection.closed is True


@pytest.mark.parametrize("early_end", [False, True])
def test_formal_calendar_queries_only_read_current_generation_assignments(monkeypatch: pytest.MonkeyPatch, early_end: bool) -> None:
    connection = FakeConnection([{"id": 7}, [], [], [], [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)
    staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(7, 2026, 12, clock=BUSINESS_CLOCK)

    # Every assignment has an effective daily row. Only assignment 1 is current.
    fixtures = """
        WITH case_staff_assignments(id, case_no, generation_id, staff_id, status,
                                    assigned_start_date, assigned_end_date) AS (
            VALUES (1, 'CURRENT', 101, 7, 'planned', '2026-12-01', '2026-12-01'),
                   (2, 'SUPERSEDED', 102, 7, 'planned', '2026-12-01', '2026-12-01'),
                   (3, 'NO_POINTER', 103, 7, 'planned', '2026-12-01', '2026-12-01'),
                   (4, 'REPLACED', 104, 7, 'replaced', '2026-12-01', '2026-12-01'),
                   (5, 'CANCELLED', 105, 7, 'cancelled', '2026-12-01', '2026-12-01')
        ), scheduling_generations(id, status, effective_marker) AS (
            VALUES (101, 'effective', 1), (102, 'cancelled', NULL), (103, 'effective', 1),
                   (104, 'effective', 1), (105, 'effective', 1), (106, 'effective', 1)
        ), scheduling_aggregates(case_no, effective_generation_id) AS (
            VALUES ('CURRENT', 101), ('SUPERSEDED', 106), ('NO_POINTER', NULL),
                   ('REPLACED', 104), ('CANCELLED', 105)
        ), staff_schedule(id, assignment_id, work_date, effective_marker, is_work_day,
                          is_double_pay, notes, service_hours_override) AS (
            SELECT id, id, '2026-12-01', 1, 1, 0, NULL, NULL FROM case_staff_assignments
            UNION ALL SELECT 99, 1, '2026-12-02', NULL, 1, 0, NULL, NULL
        ), orders(case_no, client_id, status, actual_start_date, actual_end_date,
                  service_start_time, service_end_time, service_end_day_offset) AS (
            SELECT case_no, 10, '訂單成立', NULL, NULL, NULL, NULL, NULL FROM case_staff_assignments
        ), clients(id, name) AS (VALUES (10, '客戶甲')),
           staff(id, name) AS (VALUES (7, '月嫂甲'))
    """
    if early_end:
        fixtures = fixtures.replace("10, '訂單成立'", "10, '訂單完成'")
    executed = connection.cursor_obj.executed
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        for query, params in (executed[1], executed[4]):
            values = tuple(value.isoformat() if isinstance(value, date) else value for value in params)
            rows = db.execute(fixtures + query.replace("%s", "?"), values).fetchall()
            expected = [] if early_end and query == executed[4][0] else [1]
            assert [row["assignment_id"] for row in rows] == expected


def test_historical_overnight_assignment_preserves_each_service_date(monkeypatch):
    assignment = {
        "assignment_id": 10,
        "case_no": "HIS-010",
        "staff_id": 7,
        "staff_name": "月嫂甲",
        "client_name": "客戶甲",
        "order_status": "歷史訂單－服務完成",
        "assigned_start_date": date(2026, 10, 31),
        "assigned_end_date": date(2026, 11, 3),
        "historical_service_time": {"start_time": "22:00", "end_time": "06:00", "end_day_offset": 1},
    }
    official = row(
        work_date=date(2026, 11, 2), assignment_id=10, case_no="HIS-010",
        service_start_time="22:00", service_end_time="06:00", service_end_day_offset=1,
    )
    without_time = {
        **assignment, "assignment_id": 11, "case_no": "HIS-011",
        "assigned_end_date": date(2026, 10, 31), "historical_service_time": None,
    }
    connection = FakeConnection([{"id": 7}, [official], [assignment, without_time], [], [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(7, 2026, 11)

    assert [(item["work_date"], item["service_date"], item["status"]) for item in result["days"]
            if item["assignment_id"] == 10] == [
        ("2026-11-01", "2026-10-31", "historical_assignment"),
        ("2026-11-01", "2026-11-01", "historical_assignment"),
        ("2026-11-02", "2026-11-01", "historical_assignment"),
        ("2026-11-02", "2026-11-02", "working"),
        ("2026-11-03", "2026-11-02", "working"),
        ("2026-11-03", "2026-11-03", "historical_assignment"),
        ("2026-11-04", "2026-11-03", "historical_assignment"),
    ]
    assert not any(item["assignment_id"] == 11 for item in result["days"])
    assert set(result["schedule_map"]) == set(range(1, 31))
    assert result["schedule_map"][2]["status"] == "red"
    assert result["schedule_map"][4]["status"] == "historical"
    assert connection.cursor_obj.executed[2][1] == (
        7, "訂單取消", "成立後未服務", date(2026, 11, 30), date(2026, 10, 31),
    )


def test_get_staff_monthly_calendar_schedule_projects_effective_unavailability(monkeypatch):
    unavailability_rows = [
        {
            "unavailability_block_id": 31,
            "staff_id": 7,
            "block_kind": "long_leave",
            "start_date": date(2026, 7, 8),
            "end_date": date(2026, 7, 9),
            "reason": "返鄉休息",
        }
    ]
    connection = FakeConnection([{"id": 7}, [], [], [], [], unavailability_rows])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=7
    )

    unavailable = [
        item for item in result["days"] if item["status"] == "staff_unavailability"
    ]
    assert [item["work_date"] for item in unavailable] == ["2026-07-08", "2026-07-09"]
    assert all(item["unavailability_block_id"] == 31 for item in unavailable)
    assert all(item["unavailability_kind"] == "long_leave" for item in unavailable)
    assert all(item["unavailability_reason"] == "返鄉休息" for item in unavailable)
    query, params = connection.cursor_obj.executed[5]
    assert "FROM scheduling_staff_unavailability_blocks" in query
    assert "status = 'effective'" in query
    assert params == (7, date(2026, 7, 31), date(2026, 7, 1))


def test_get_staff_monthly_calendar_schedule_supports_30_day_month(monkeypatch):
    connection = FakeConnection([{"id": 7}, [], [], [], [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=6
    )

    assert len(result["days"]) == 30
    assert result["days"][0]["status"] == "available"


def test_get_staff_monthly_calendar_schedule_staff_not_found(monkeypatch):
    connection = FakeConnection([None])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    with pytest.raises(ValueError, match="服務人員不存在"):
        staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
            staff_id=999,
            year=2026,
            month=7,
        )


def test_get_staff_monthly_calendar_schedule_supports_31_day_month(monkeypatch):
    connection = FakeConnection([{"id": 7}, [], [], [], [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=5
    )

    assert len(result["days"]) == 31
    assert result["days"][0]["status"] == "available"
    assert result["days"][-1]["status"] == "available"


def test_completed_order_never_projects_a_synthetic_7_day_buffer(monkeypatch):
    buffer_rows = [
        {
            "assignment_id": 55,
            "case_no": "115000200",
            "staff_id": 7,
            "calc_start_date": date(2026, 6, 1),
            "calc_end_date": date(2026, 6, 30),
            "client_name": "客戶 Buffer",
            "order_status": "訂單完成",
            "staff_name": "月嫂甲",
        }
    ]
    connection = FakeConnection([{"id": 7}, [], [], [], buffer_rows, []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=7, clock=BUSINESS_CLOCK
    )

    for day in range(1, 8):
        item = result["days"][day - 1]
        assert item["status"] == "available"
        assert item["assignment_id"] is None


def test_future_service_keeps_its_post_assignment_collision_buffer(monkeypatch):
    buffer_rows = [{
        "assignment_id": 56,
        "case_no": "115000201",
        "staff_id": 7,
        "calc_start_date": date(2026, 12, 1),
        "calc_end_date": date(2026, 12, 31),
        "client_name": "客戶 Future",
        "order_status": "訂單成立",
        "staff_name": "月嫂甲",
    }]
    connection = FakeConnection([{"id": 7}, [], [], [], buffer_rows, []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2027, month=1, clock=BUSINESS_CLOCK
    )

    for day in range(1, 8):
        item = result["days"][day - 1]
        assert item["status"] == "buffer"
        assert item["assignment_id"] == 56


def test_get_staff_monthly_calendar_schedule_schedule_only_has_lock_rows(monkeypatch):
    lock_rows = [
        {
            "work_date": date(2026, 7, 10),
            "staff_id": 7,
            "lock_id": 91,
            "plan_id": 81,
            "case_no": "115000003",
            "client_name": "客戶 D",
            "order_status": "洽談中",
            "staff_name": "月嫂甲",
        }
    ]
    connection = FakeConnection([{"id": 7}, [], [], lock_rows, [], []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=7
    )

    waiting = result["days"][9]
    assert waiting["status"] == "waiting_deposit_lock"
    assert waiting["assignment_id"] is None
    assert waiting["case_no"] == "115000003"
    assert waiting["lock_id"] == 91
    assert waiting["plan_id"] == 81
    assert result["schedule_map"][10]["status"] == "yellow"


def test_get_staff_monthly_calendar_schedule_cross_month_and_mix(monkeypatch):
    rows = [
        row(id=15, work_date=date(2026, 7, 31), assignment_id=20, is_work_day=True, client_name="客戶 E"),
    ]
    lock_rows = [
        {
            "work_date": date(2026, 7, 1),
            "staff_id": 7,
            "lock_id": 95,
            "plan_id": 85,
            "case_no": "115000004",
            "client_name": "客戶 F",
            "order_status": "洽談中",
            "staff_name": "月嫂甲",
        },
        {
            "work_date": date(2026, 7, 31),
            "staff_id": 7,
            "lock_id": 96,
            "plan_id": 86,
            "case_no": "115000005",
            "client_name": "客戶 G",
            "order_status": "洽談中",
            "staff_name": "月嫂甲",
        }
    ]
    buffer_rows = [
        {
            "assignment_id": 60,
            "case_no": "115000201",
            "staff_id": 7,
            "calc_start_date": date(2026, 6, 1),
            "calc_end_date": date(2026, 6, 28),
            "client_name": "客戶 Buffer 2",
            "order_status": "訂單完成",
            "staff_name": "月嫂甲",
        }
    ]
    connection = FakeConnection([{"id": 7}, rows, [], lock_rows, buffer_rows, []])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)

    result = staff_monthly_calendar_schedule_service.get_staff_monthly_calendar_schedule(
        staff_id=7, year=2026, month=7
    )

    day_1_items = [d for d in result["days"] if d["work_date"] == "2026-07-01"]
    assert any(d["status"] == "waiting_deposit_lock" and d["lock_id"] == 95 for d in day_1_items)

    assert not any(item.get("assignment_id") == 60 for item in result["days"])
        
    day_31_items = [d for d in result["days"] if d["work_date"] == "2026-07-31"]
    assert any(d["status"] == "working" and d["assignment_id"] == 20 for d in day_31_items)
    assert result["schedule_map"][31]["status"] == "red"


def test_monthly_http_emits_order_date_fields_for_both_historical_statuses(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.routes import staff_monthly_schedule as route

    assignment = dict(
        assignment_id=18, case_no="HIS-A", staff_id=7, client_name="客戶甲", staff_name="月嫂甲",
        order_status="歷史訂單－服務完成", assigned_start_date=date(2026, 7, 2),
        assigned_end_date=date(2026, 7, 3), start_date=date(2026, 6, 27), end_date=date(2026, 7, 10),
        actual_start_date=date(2026, 7, 2), actual_end_date=date(2026, 7, 8),
    )
    reservation = dict(
        case_no="HIS-R", staff_id=7, client_name="客戶乙", staff_name="月嫂甲",
        order_status="歷史訂單－未服務", start_date=date(2026, 7, 9), end_date=date(2026, 8, 1),
        actual_start_date=None, actual_end_date=None,
    )
    connection = FakeConnection([{"id": 7}, [], [assignment], [], [], []], [reservation])
    monkeypatch.setattr(staff_monthly_calendar_schedule_service, "get_connection", lambda: connection)
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.require_system_admin] = lambda: object()
    with TestClient(app) as client:
        response = client.get("/api/v1/staff/7/monthly-schedule?year=2026&month=7")
    assert response.status_code == 200, response.text

    data = response.json()["data"]
    fields = ("order_start_date", "order_end_date", "order_actual_start_date", "order_actual_end_date")
    assigned = next(day for day in data["days"] if day["status"] == "historical_assignment")
    reserved = next(day for day in data["days"] if day["status"] == "historical_reservation")
    open_day = next(day for day in data["days"] if day["status"] == "available")
    assert tuple(assigned[field] for field in fields) == ("2026-06-27", "2026-07-10", "2026-07-02", "2026-07-08")
    assert tuple(reserved[field] for field in fields) == ("2026-07-09", "2026-08-01", None, None)
    assert not any(field in open_day for field in fields)
    assert "o.start_date,o.end_date,o.actual_start_date,o.actual_end_date" in connection.cursor_obj.executed[2][0]
    assert "o.start_date,o.end_date,o.actual_start_date,o.actual_end_date" in connection.cursor_obj.executed[-1][0]
