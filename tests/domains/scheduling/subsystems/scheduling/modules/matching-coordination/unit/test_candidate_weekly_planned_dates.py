from datetime import date

import pytest

from api.schemas.candidate_contact_pool import CaseWeeklyServicePreviewView
from infrastructure.mysql.matching_notification_repository import MySqlMatchingNotificationRepository


class Cursor:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def execute(self, sql, params):
        assert sql.lstrip().startswith("SELECT")
        self.holidays = "FROM holidays" in sql
        if not self.holidays:
            assert "CASE-PLAN" in params

    def fetchone(self):
        return {"segment_id": 1, "staff_id": 100, "assigned_start_date": date(2026, 11, 5),
                "assigned_end_date": date(2026, 11, 9), "case_no": "CASE-PLAN", "client_name": "合成客戶",
                "staff_name": "合成月嫂", "weekly_rest_days": '["週六", "週日"]',
                "custom_rest_dates": ["2026-11-07", "2026-11-08"], "service_hours_per_day": 8, "service_days": 3}

    def fetchall(self):
        if self.holidays:
            return [
                {"holiday_date": date(2026, 11, 6), "holiday_name": "區間假日"},
                {"holiday_date": date(2026, 11, 7), "holiday_name": "另一假日"},
            ]
        return [{"service_date": value} for value in (date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 9))]


class Connection:
    def cursor(self):
        return Cursor()


def test_transient_dates_override_saved_dates_and_staff_preferences_without_writes():
    result = MySqlMatchingNotificationRepository(Connection()).candidate_weekly_service_preview(
        "CASE-PLAN", 1, (date(2026, 11, 5), date(2026, 11, 7), date(2026, 11, 9)),
    )
    assert result["date_basis"] == "draft"
    assert [(row["weekly_work_days"], row["weekly_hours"]) for row in result["rows"]] == [(2, 16), (1, 8)]
    assert result["projected_service_days"] == 3
    assert result["rows"][0]["special_leave_text"] == "2026-11-06 區間假日；2026-11-07 另一假日（原特殊休假）；2026-11-08：原特殊休假"
    assert result["rows"][1]["special_leave_text"] == ""


def test_reopen_reads_saved_dates_without_reinterpreting_service_text_or_weekdays():
    result = MySqlMatchingNotificationRepository(Connection()).candidate_weekly_service_preview("CASE-PLAN", 1)
    assert result["date_basis"] == "confirmed"
    assert result["projected_service_days"] == 3

def test_shared_staff_weekly_preview_carries_the_same_holiday_text_through_its_response_model():
    payload = MySqlMatchingNotificationRepository(Connection()).case_weekly_service_preview(
        "CASE-PLAN",
    )
    response = CaseWeeklyServicePreviewView.model_validate(payload)
    assert response.rows[0].special_leave_text == (
        "2026-11-06 區間假日；2026-11-07 另一假日（原特殊休假）；2026-11-08：原特殊休假"
    )
    assert response.rows[1].special_leave_text == ""


def test_shared_weekly_preview_retains_zero_day_start_week_and_line_reminder():
    from subsystems.orders.order_information import build_weekly_information

    start = date(2027, 5, 1)
    service_dates = (date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5))
    class MayCursor(Cursor):
        def execute(self, sql, params):
            super().execute(sql, params)
            if self.holidays:
                assert params == (start, service_dates[-1])

        def fetchone(self):
            return {"service_start_date": start, "service_days": 3,
                    "service_hours_per_day": 8, "custom_rest_dates": []}

        def fetchall(self):
            if self.holidays:
                return [{"holiday_date": start, "holiday_name": "勞動節"}]
            return [{"service_date": value} for value in service_dates]

    class MayConnection:
        def cursor(self):
            return MayCursor()

    repository = MySqlMatchingNotificationRepository(MayConnection())
    for selection in (None, service_dates):
        payload = repository.case_weekly_service_preview("CASE-PLAN", selection)
        response = CaseWeeklyServicePreviewView.model_validate(payload)
        assert [(row.weekly_work_days, row.weekly_hours) for row in response.rows] == [(0, 0), (3, 24)]
        assert response.rows[0].week_start_date == date(2027, 4, 26)
        assert response.rows[0].special_leave_text == "2027-05-01 勞動節"
        if selection is None:
            common = build_weekly_information("CASE-PLAN", start, payload)
            assert common.send_allowed
            assert "2027-05-01 勞動節" in common.line_sections[0].rows[0][1]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("basis", ["confirmed", "draft", "planned"])
def test_shared_weekly_endpoint_uses_bound_ordered_quota_on_service_days(monkeypatch, reverse, basis):
    from datetime import timedelta
    from decimal import Decimal
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from api.routes import candidate_contact_pool
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
    from subsystems.orders.order_information import build_weekly_information

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.CITIZEN, Decimal(120),
                                HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), selfpay), ServicePricingPlan(20, Decimal(8), eligible))
    if reverse:
        plans = plans[::-1]
    start = date(2027, 5, 3)
    rest = date(2027, 5, 12)
    dates = tuple(day for i in range(70) if (day := start + timedelta(days=i)).weekday() < 5 and day not in (rest, date(2027, 5, 20)))[:44]

    class OrderedCursor(Cursor):
        def execute(self, sql, params):
            assert sql.lstrip().startswith("SELECT")
            self.sql = sql
            if "case_pricing_events" in sql:
                assert params == (42, "CASE-PLAN")

        def fetchone(self):
            if "case_pricing_events" in self.sql:
                return {"pricing_json": ordered_plans_payload(eligible, plans)}
            return {"case_no": "CASE-PLAN", "pricing_override_event_id": 42,
                    "service_start_date": start, "service_days": 44,
                    "service_hours_per_day": float(plans[0].daily_hours),
                    "custom_rest_dates": [rest.isoformat(), "2027-05-20"],
                    "segment_id": 10, "staff_id": 100, "staff_name": "合成月嫂", "client_name": "合成客戶",
                    "assigned_start_date": start, "assigned_end_date": dates[-1], "weekly_rest_days": "[5,6]"}

        def fetchall(self):
            if "FROM holidays" in self.sql:
                return [{"holiday_date": rest, "holiday_name": "合成假日"}]
            return [{"service_date": day} for day in dates] if basis == "confirmed" else []

    class OrderedConnection:
        def cursor(self):
            return OrderedCursor()

        def close(self):
            pass

    monkeypatch.setattr(candidate_contact_pool.workflow, "get_connection", OrderedConnection)
    monkeypatch.setattr(candidate_contact_pool.workflow, "search_candidate_inquiry_availability",
                        lambda *args, **kwargs: {"conflicts": []})
    monkeypatch.setattr(candidate_contact_pool.workflow, "search_segmented_caregiver_availability",
                        lambda *args, **kwargs: {"conflicts": []})
    app = FastAPI()
    app.include_router(candidate_contact_pool.router)
    app.dependency_overrides[candidate_contact_pool.require_line_matching_reader] = lambda: SimpleNamespace(username="reader")

    class Dates:
        def preview(self, case_no, selection):
            assert case_no == "CASE-PLAN" and selection == dates
            return SimpleNamespace(candidate=SimpleNamespace(service_dates=selection))

    app.dependency_overrides[candidate_contact_pool.get_service_date_confirmation_workflow] = Dates
    client = TestClient(app)
    path = "/api/v1/orders/CASE-PLAN/candidate-contact-pool/weekly-service/preview"
    response = client.post(path, json={"service_dates": [d.isoformat() for d in dates]}) if basis == "draft" else client.get(path)
    assert response.status_code == 200, response.text
    weekly = response.json()["data"]
    assert weekly["date_basis"] == basis
    candidate_path = "/api/v1/orders/CASE-PLAN/candidate-contact-pool/candidates/10/weekly-service/preview"
    candidate_response = (client.post(candidate_path, json={"service_dates": [d.isoformat() for d in dates]})
                          if basis == "draft" else client.get(candidate_path))
    assert candidate_response.status_code == 200, candidate_response.text
    candidate = candidate_response.json()["data"]
    assert candidate["date_basis"] == basis
    assert candidate["projected_service_days"] == 44
    assert sum(row["weekly_hours"] for row in candidate["rows"]) == 472
    assert {row["staff_name"] for row in candidate["rows"]} == {"合成月嫂"}
    assert [row["service_hours_per_day"] for row in candidate["rows"] for _ in range(row["weekly_work_days"])] == [
        float(plan.daily_hours) for plan in plans for _ in range(plan.service_days)
    ]
    if basis != "planned":
        # The recipient's segment dates are clipped; the Orders-wide preview
        # keeps the natural calendar week. Counts, durations, and reminders
        # must still be identical for every corresponding row.
        assert [{k: v for k, v in row.items() if k != "staff_name"} for row in candidate["rows"]] == [
            {**row, "week_start_date": max(start.isoformat(), row["week_start_date"]),
             "week_end_date": min(dates[-1].isoformat(), row["week_end_date"])}
            for row in weekly["rows"]
        ]
    if basis == "planned":
        assert weekly["rows"] == []
        assert weekly["warnings"]
        return

    rows = weekly["rows"]
    assert weekly["projected_service_days"] == 44
    assert sum(row["weekly_work_days"] for row in rows) == 44
    assert sum(row["weekly_hours"] for row in rows) == 472
    assert [row["serial_number"] for row in rows] == list(range(1, len(rows) + 1))
    expected_daily = [float(plan.daily_hours) for plan in plans for _ in range(plan.service_days)]
    actual_daily = [row["service_hours_per_day"] for row in rows for _ in range(row["weekly_work_days"])]
    assert actual_daily == expected_daily
    boundary = dates[plans[0].service_days]
    week_start = boundary - timedelta(days=boundary.weekday())
    boundary_rows = [row for row in rows if row["week_start_date"] == week_start.isoformat()]
    assert len(boundary_rows) == 2
    assert [row["service_hours_per_day"] for row in boundary_rows] == [float(plan.daily_hours) for plan in plans]
    common = build_weekly_information("CASE-PLAN", start, weekly)
    line_rows = [row for section in common.line_sections for row in section.rows]
    assert len(line_rows) == len(rows)
    assert any("每日 13 小時" in text for _, text in line_rows)
    assert any("每日 8 小時" in text for _, text in line_rows)
    assert common.send_allowed == (basis == "confirmed")


def test_bound_single_plan_keeps_legacy_week_row_shape():
    from decimal import Decimal
    from domains.orders.service_day_quota import ServiceDayQuota
    from subsystems.scheduling.proposed_weekly_service_projection import project_order_weekly_service

    dates = frozenset((date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 10)))
    legacy = project_order_weekly_service(dates, 8, service_start_date=date(2027, 5, 1))
    bound = project_order_weekly_service(dates, 8, service_start_date=date(2027, 5, 1),
                                         service_day_quotas=(ServiceDayQuota(3, Decimal(8)),))
    assert bound == legacy
