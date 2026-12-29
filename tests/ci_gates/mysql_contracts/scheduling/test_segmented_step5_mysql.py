"""Read/write Step 5 using native confirmed dates and bound pricing in disposable MySQL."""

from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import runpy
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pymysql
import pytest

from api.dependencies.admin_auth import require_line_matching_override
from api.dependencies.service_date_confirmation import (
    get_service_date_adjustment_workflow, get_service_date_confirmation_workflow,
)
from api.routes.service_date_confirmation import router
from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.orders.service_date_confirmation import ConfirmedServiceDateCandidate
from infrastructure.mysql.matching_schedule_confirmation_repository import MySqlMatchingScheduleConfirmationRepository
from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
from infrastructure.mysql.service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.orders.actual_start_workflow import ActualStartDateOnlyApplyRequest, ActualStartWorkflow
from subsystems.orders.service_date_confirmation_workflow import ServiceDateConfirmationWorkflow
from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentWorkflow


_DISPOSABLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"))
disposable_database = _DISPOSABLE["disposable_database"]


@pytest.mark.parametrize("reverse", (False, True))
def test_step5_segmented_query_split_apply_and_actual_start_reset(disposable_database, reverse):
    case = "SYNTH-STEP5-" + uuid4().hex[:12]
    start = date(2027, 5, 3)
    dates = tuple(start + timedelta(days=2*i) for i in range(44))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    subsidy = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                              HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), subsidy))
    if reverse:
        plans = tuple(reversed(plans))
    expected = [float(plan.daily_hours) for plan in plans for _ in range(plan.service_days)]
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                           "VALUES(%s,'Synthetic Step5','補助市民','連續服務')", (case,))
            client = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,"
                "service_end_time,service_end_day_offset) VALUES(%s,%s,'洽談中',1,%s,%s,44,%s,0,0,"
                "'08:00:00',%s,0)", (case, client, start, dates[-1], expected[0],
                    "21:00:00" if expected[0] == 13 else "16:00:00"))
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter) VALUES(%s,0,0)", (case,))
            _append_case_pricing_event(cursor, case, 0, ordered_plans_payload(subsidy, plans),
                                       "synthetic", "Step5 fixture", terms_order_version=1)
            cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic Step5 caregiver','active')")
            staff = cursor.lastrowid
            cursor.execute("INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by)"
                           " VALUES(%s,1,'proposed',1,%s,%s,'fixture')", (case, start, dates[-1]))
            plan = cursor.lastrowid
            cursor.execute("INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date)"
                           " VALUES(%s,1,%s,%s,%s)", (plan, staff, start, dates[-1]))
        confirmation = MySqlServiceDateConfirmationRepository(connection)
        candidate = ConfirmedServiceDateCandidate(case, 1, 0, dates, 44)
        confirmation.save(candidate, actor="synthetic", reason="fixture", idempotency_key=f"{case}-confirm",
                          command_fingerprint=candidate.fingerprint.value, staff_ids=(staff,) * 44)
        connection.commit()
        adjustment = ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection),
                                                   lambda: MySqlUnitOfWork(connection))
        workflow = ServiceDateConfirmationWorkflow(confirmation, lambda: MySqlUnitOfWork(connection),
                                                  MySqlMatchingScheduleConfirmationRepository(connection), adjustment)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_line_matching_override] = lambda: AdminPrincipal(
            id=1, username="synthetic", display_name="Synthetic", role="system_admin")
        app.dependency_overrides[get_service_date_confirmation_workflow] = lambda: workflow
        app.dependency_overrides[get_service_date_adjustment_workflow] = lambda: adjustment
        http = TestClient(app)
        path = f"/api/v1/orders/{case}/service-dates"

        def read():
            response = http.get(path)
            assert response.status_code == 200, response.text
            return response.json()["data"]["date_adjustment"]

        before = read()
        assert before["total_hours"] == 472
        assert [day["service_hours"] for day in before["days"]] == expected
        assert before["nominal_daily_hours"] == expected
        eight = dates[expected.index(8)]
        thirteen = dates[expected.index(13)]
        target = eight + timedelta(days=1)
        intent = {"source_dates": [eight.isoformat()], "targets": [
            {"service_date": eight.isoformat(), "staff_id": staff},
            {"service_date": target.isoformat(), "staff_id": staff}]}
        invalid = http.post(path + "/adjustment/preview", json={"source_dates": [thirteen.isoformat()], "targets": [
            {"service_date": thirteen.isoformat(), "staff_id": staff},
            {"service_date": target.isoformat(), "staff_id": staff}]})
        assert invalid.status_code == 422, invalid.text
        assert invalid.json()["detail"]["error"]["code"] == "service_date_adjustment_invalid_hours_or_day_count"
        # Moving the second half across the financial plan boundary used to
        # keep total hours apparently correct while reclassifying the plan.
        crossing = dates[-1] + timedelta(days=1) if reverse else dates[0] + timedelta(days=1)
        crossing_intent = {"source_dates": [eight.isoformat()], "targets": [
            {"service_date": eight.isoformat(), "staff_id": staff},
            {"service_date": crossing.isoformat(), "staff_id": staff}]}
        rejected = http.post(path + "/adjustment/preview", json=crossing_intent)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["detail"]["error"]["code"] == "service_date_adjustment_plan_boundary_shift_not_allowed"
        assert read() == before
        preview = http.post(path + "/adjustment/preview", json=intent).json()["data"]
        assert [row["service_hours"] for row in preview["removed"]] == [8]
        assert [row["service_hours"] for row in preview["inserted"]] == [4, 4]
        def apply(body, quote, operation):
            return http.post(path + "/adjustment/apply", headers={"Idempotency-Key": f"{case}-{operation}",
                "X-Correlation-ID": f"{case}-{operation}"}, json={**body,
                "expected_order_version": quote["order_version"], "expected_scheduling_version": quote["scheduling_version"],
                "expected_confirmed_version": quote["confirmed_version"], "preview_fingerprint": quote["preview_fingerprint"]})

        invalid_apply = apply(crossing_intent, preview, "invalid-crossing")
        assert invalid_apply.status_code == 422, invalid_apply.text
        assert invalid_apply.json()["detail"]["error"]["code"] == "service_date_adjustment_plan_boundary_shift_not_allowed"
        assert read() == before
        applied = apply(intent, preview, "split")
        assert applied.json()["success"], applied.text
        after = read()
        assert after["total_hours"] == 472 and len(after["days"]) == 45
        assert {row["service_date"]: row["service_hours"] for row in after["days"]}[target.isoformat()] == 4
        assert {row["service_date"]: row["service_hours"] for row in after["days"]}[thirteen.isoformat()] == 13

        # Reverse the exact original receipt, then create another legal split
        # so the separate actual-start reset owner remains covered as well.
        reverse_intent = {"source_dates": [target.isoformat()],
                          "reverse_receipt_id": applied.json()["data"]["receipt_id"]}
        reverse_preview = http.post(path + "/adjustment/preview", json=reverse_intent).json()["data"]
        assert [row["service_hours"] for row in reverse_preview["inserted"]] == [8]
        reverse_applied = apply(reverse_intent, reverse_preview, "reverse")
        assert reverse_applied.json()["success"], reverse_applied.text
        reversed_readback = read()
        assert [row["service_hours"] for row in reversed_readback["days"]] == expected
        assert all(row["hours_override"] is None for row in reversed_readback["days"])
        split_again = http.post(path + "/adjustment/preview", json=intent).json()["data"]
        second_apply = apply(intent, split_again, "split-again")
        assert second_apply.json()["success"], second_apply.text

        actual = MySqlOrderActualStartRepository(connection)
        actual_workflow = ActualStartWorkflow(actual, lambda: MySqlUnitOfWork(connection),
            FixedBusinessClock(datetime(2027, 4, 30, tzinfo=TAIPEI_TIME_ZONE)))
        facts = actual.load_actual_start_query(case, for_update=False)
        new_start = start + timedelta(days=2)
        reset = actual_workflow.preview_date_only(facts, new_start)
        assert tuple(reset.service_date_adjustment_reset.nominal_daily_hours) == tuple(expected)
        request = ActualStartDateOnlyApplyRequest(case, new_start, ExpectedVersion(facts.order_version),
            reset.fingerprint, CorrelationId(f"{case}-reset"), reset_service_date_adjustments=True,
            idempotency_key=IdempotencyKey(f"{case}-reset"), actor=ActorContext("synthetic"))
        reset_receipt = actual_workflow.apply_date_only(request)
        assert reset_receipt.service_date_adjustment_reset.total_hours == 472
        restored = read()
        assert restored["total_hours"] == 472 and len(restored["days"]) == 44
        assert [row["service_hours"] for row in restored["days"]] == expected
        assert all(row["hours_override"] is None for row in restored["days"])
