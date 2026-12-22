"""Order information shares the scheduled holiday/rest presentation without changing contract facts."""
from datetime import date, timedelta

import pytest

from infrastructure.mysql import order_information_repository as adapter
from infrastructure.mysql.order_information_repository import MySqlOrderInformationRepository


@pytest.fixture(autouse=True)
def unrelated_pricing(monkeypatch):
    # Exercise the actual order-document repository and projection with only
    # unrelated payment, pricing and payroll reads replaced.
    monkeypatch.setattr(adapter, "_apply_explicit_rate_correction", lambda _cursor, case, _case_no: case)
    monkeypatch.setattr(adapter, "_merge_contract_payment_facts", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(adapter, "_load_typed_payroll_facts", lambda *_args: None)
    monkeypatch.setattr(adapter, "_merge_caregiver_estimate", lambda *_args, **_kwargs: None)


class _SpecialHolidaysCursor:
    def __init__(self, custom_dates, holidays, *, assigned=(date(2026, 9, 3), date(2026, 9, 10)),
                 planned=(date(2026, 9, 1), date(2026, 9, 20))):
        self.rows = []
        self.executed = []
        self.custom_dates = custom_dates
        self.holidays = holidays
        self.assigned = assigned
        self.planned = planned

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, statement, params):
        assert statement.lstrip().startswith("SELECT")
        self.executed.append((statement, params))
        if statement == adapter._CASE_SQL:
            self.rows = [{
                "case_no": "CASE-1", "client_name": "測試客戶",
                "custom_rest_dates": self.custom_dates,
                "planned_start_date": self.planned[0], "planned_end_date": self.planned[1],
                "service_days": 20, "service_hours_per_day": 8, "requires_cooking": False,
                "service_start_time": timedelta(hours=8), "service_end_time": timedelta(hours=16),
                "service_end_day_offset": 0, "client_identity_status": "一般市民",
            }]
        elif any(source in statement for source in (
            "FROM case_staff_assignments", "FROM caregiver_matching_plans plan",
            "FROM caregiver_candidate_contact_entries",
        )):
            self.rows = [{
                "assignment_id": 7, "staff_id": 9, "status": "active", "staff_name": "測試月嫂",
                "assigned_start_date": self.assigned[0], "assigned_end_date": self.assigned[1],
            }]
        elif "FROM holidays" in statement and "holiday_name" in statement:
            self.rows = [dict(holiday_date=day, holiday_name=name) for day, name in self.holidays
                         if params[0] <= day <= params[1]]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    def cursor(self):
        return self.cursor_instance


@pytest.mark.parametrize(("custom_dates", "holidays", "expected"), [
    ([], [(date(2026, 9, 5), "節日甲")], "2026-09-05 節日甲"),
    ('["2026-09-07", "2026-09-05", "2026-09-05", "2026-09-02", "2026-09-11"]',
     [(date(2026, 9, 2), "區間外"), (date(2026, 9, 5), "節日甲"), (date(2026, 9, 6), "節日乙")],
     "2026-09-05 節日甲（原特殊休假）；2026-09-06 節日乙；2026-09-07：原特殊休假"),
    ([], [(date(2026, 9, 2), "區間外")], "無"),
])
@pytest.mark.parametrize("audience", ["customer", "candidate", "formal"])
def test_order_information_special_holidays_merges_weekly_style_in_assignment_period(custom_dates, holidays, expected, audience):
    connection = _Connection()
    connection.cursor_instance = _SpecialHolidaysCursor(custom_dates, holidays)
    repository = MySqlOrderInformationRepository(connection)
    if audience == "customer":
        sections = repository.load_customer_case_information("CASE-1").information_one
    elif audience == "candidate":
        sections = repository.preview_candidate_information(
            "CASE-1", 91, 1, service_period=connection.cursor_instance.assigned,
        ).line_sections
    else:
        formal = repository.preview_matching_plan_information("CASE-1", 51, 1)[0]
        assert f"特殊休假日：{expected}" in formal["text"]
        sections = formal["line_sections"]
    rows = dict(next(section["rows"] if isinstance(section, dict) else section.rows for section in sections
                     if (section["title"] if isinstance(section, dict) else section.title) == "其他約定"))
    assert rows["特殊休假日"] == expected
    assert [(params) for sql, params in connection.cursor_instance.executed
            if "FROM holidays" in sql and "holiday_name" in sql] == [connection.cursor_instance.assigned]


def test_order_information_special_holidays_missing_assignment_uses_planned_period():
    connection = _Connection()
    cursor = _SpecialHolidaysCursor([], [(date(2026, 9, 2), "節日甲")], assigned=(None, None))
    connection.cursor_instance = cursor
    snapshot = MySqlOrderInformationRepository(connection).load_owner_snapshot("CASE-1", 7)
    assert snapshot.facts["special_holidays"] == "2026-09-02 節日甲"
    assert [params for sql, params in cursor.executed if "FROM holidays" in sql and "holiday_name" in sql] == [cursor.planned]


def test_order_information_special_holidays_missing_period_preserves_custom_text():
    connection = _Connection()
    cursor = _SpecialHolidaysCursor('["2026-09-07", "2026-09-03"]', [], assigned=(None, None),
                                    planned=(date(2026, 9, 1), None))
    connection.cursor_instance = cursor
    snapshot = MySqlOrderInformationRepository(connection).load_owner_snapshot("CASE-1", 7)
    assert snapshot.facts["special_holidays"] == "2026-09-07、2026-09-03"
    assert not any("FROM holidays" in sql and "holiday_name" in sql for sql, _ in cursor.executed)


def test_case_information_preview_uses_planned_dates_and_ignores_non_dates():
    connection = _Connection()
    cursor = _SpecialHolidaysCursor(
        '["bad", " 2026-09-01 ", "2026-08-31"]', [(date(2026, 9, 20), "節日甲")],
    )
    connection.cursor_instance = cursor
    repository = MySqlOrderInformationRepository(connection)
    preview = repository.preview_case_information("CASE-1", 1)
    other = dict(next(section.rows for section in preview.line_sections if section.title == "其他約定"))
    assert other["特殊休假日"] == "2026-09-01：原特殊休假；2026-09-20 節日甲"
    assert [params for sql, params in cursor.executed if "FROM holidays" in sql and "holiday_name" in sql] == [cursor.planned]


def test_staff_owner_projection_no_holiday_or_custom_dates_returns_none():
    connection = _Connection()
    connection.cursor_instance = _SpecialHolidaysCursor([], [])
    snapshot = MySqlOrderInformationRepository(connection).load_owner_snapshot("CASE-1", 7)
    assert snapshot.facts["special_holidays"] is None
