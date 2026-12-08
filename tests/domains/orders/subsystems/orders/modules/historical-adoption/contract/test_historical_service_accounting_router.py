"""HTTP contract for one-screen historical service accounting."""

from datetime import date
from dataclasses import replace
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api.dependencies.admin_auth import require_system_admin
from api.dependencies.historical_service_accounting import get_historical_service_accounting_workflow
from api.routes.historical_service_accounting import router
from domains.orders.historical_service_accounting import HistoricalActualServiceDaysInput
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import PayrollPolicyKind, rate_snapshot
from shared_kernel.money import MoneyNTD
from subsystems.orders.historical_service_accounting_workflow import (
    HistoricalFormalScheduleFacts,
    HistoricalOrderActualStartDateFacts,
    HistoricalServiceAccountingAssignmentFacts,
    HistoricalServiceAccountingFacts,
    HistoricalServiceAccountingBaseline,
    HistoricalServiceAccountingReceipt,
    HistoricalServiceAccountingWorkflow,
    HistoricalStaffServiceDates,
    StoredHistoricalServiceAccountingReceipt,
)


class _Repository:
    def __init__(self):
        self.facts = HistoricalServiceAccountingFacts(
            "CASE-19",
            OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
            3,
            19,
            "historical-source:19",
            0,
            2,
            4,
            40,
            9,
            MoneyNTD(4_000),
            "一般市民",
            (
                HistoricalServiceAccountingAssignmentFacts(
                    "assignment:19",
                    3,
                    "月嫂甲",
                    rate_snapshot("assignment:19", "policy:1", PayrollPolicyKind.CITIZEN),
                    MoneyNTD(0),
                ),
            ),
            "client-policy:case-19",
            MoneyNTD(300),
            date(2026, 4, 20),
            None,
        )

    def load(self, case_no, *, for_update):
        assert case_no == "CASE-19"
        return self.facts

    def find_receipt(self, key):
        return None

    def preview_day_count_repricing(self, facts, candidate, *, for_update):
        return None

    def persist(self, request, candidate):
        return HistoricalServiceAccountingReceipt(
            "CASE-19",
            1,
            candidate.facts.client_finance_version,
            candidate.facts.payroll_version,
            candidate.service_days.total_actual_service_days,
            candidate.client_finance.total_receivable.amount,
            candidate.payroll.total_payable.amount,
            candidate.fingerprint,
        )


class _Unit:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        return None


def _client():
    app = FastAPI()
    app.include_router(router)
    workflow = HistoricalServiceAccountingWorkflow(_Repository(), _Unit)
    app.dependency_overrides[require_system_admin] = lambda: type("Principal", (), {"username": "operator"})()
    app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: workflow
    return TestClient(app)


class _ActualStartRepository(_Repository):
    stored: StoredHistoricalServiceAccountingReceipt | None = None

    def load_order_actual_start_date(self, case_no, *, for_update):
        facts = self.load(case_no, for_update=for_update)
        return HistoricalOrderActualStartDateFacts(
            case_no, facts.lifecycle_status, facts.lifecycle_version, facts.adoption_receipt_id,
            facts.order_actual_start_date, facts.completed_on, not facts.can_correct_order_actual_start_date,
            facts.historical_day_revision, facts.client_finance_version, facts.payroll_version,
        )

    def lock_attribution_order(self, case_no):
        assert case_no == self.facts.case_no

    def find_receipt(self, key):
        return self.stored

    def persist_attribution(self, intent, preview, command, **kwargs):
        change = preview.order_actual_start_date_change
        assert change is not None
        assert preview.volume_repricing is None
        assert preview.formal_schedule is None
        facts = self.facts
        self.facts = replace(facts, order_actual_start_date=change.after, lifecycle_version=facts.lifecycle_version + 1)
        receipt = HistoricalServiceAccountingReceipt(
            facts.case_no, facts.historical_day_revision, facts.client_finance_version, facts.payroll_version,
            None, None, None, preview.fingerprint, order_actual_start_date=change.after,
        )
        self.stored = StoredHistoricalServiceAccountingReceipt(command, receipt)
        return receipt


def test_whole_order_actual_start_correction_round_trip_without_schedule_period():
    client = _client()
    repository = _ActualStartRepository()
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: HistoricalServiceAccountingWorkflow(repository, _Unit)
    path = "/api/v1/orders/CASE-19/historical-service-accounting"
    before = client.get(path).json()["data"]
    assert before["order_actual_start_date"] is None
    assert before["can_correct_order_actual_start_date"] is True
    assert "schedule_period" not in before

    body = {"caregivers": [], "evidence": "紙本首次服務紀錄", "order_actual_start_date": "2026-04-04"}
    preview = client.post(path + "/attribution/preview", json=body)
    assert preview.status_code == 200
    preview_data = preview.json()["data"]
    assert preview_data["order_actual_start_date_change"] == {"before": None, "after": "2026-04-04"}
    assert preview_data["service_facts"] == preview_data["caregivers"] == []
    assert client.get(path).json()["data"] == before

    apply_body = {**body, "preview_fingerprint": preview_data["preview_fingerprint"], "reason": "依首次服務紀錄補正"}
    headers = {"X-Correlation-ID": "correct-start", "Idempotency-Key": "correct-start:19"}
    applied = client.post(path + "/attribution/apply", headers=headers, json=apply_body)
    assert applied.status_code == 200
    receipt = applied.json()["data"]
    assert receipt["order_actual_start_date"] == "2026-04-04"
    assert receipt["client_obligation_amount_ntd"] is receipt["staff_obligation_amount_ntd"] is None
    assert client.get(path).json()["data"] == {
        **before, "lifecycle_version": before["lifecycle_version"] + 1, "order_actual_start_date": "2026-04-04",
    }
    replay = client.post(path + "/attribution/apply", headers=headers, json=apply_body)
    assert replay.status_code == 200
    assert replay.json()["data"] == {**receipt, "replayed": True}


def test_whole_order_actual_start_correction_apply_accepts_empty_reason():
    client = _client()
    repository = _ActualStartRepository()
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: HistoricalServiceAccountingWorkflow(repository, _Unit)  # type: ignore[arg-type]
    path = "/api/v1/orders/CASE-19/historical-service-accounting"
    body = {"caregivers": [], "evidence": "紙本首次服務紀錄", "order_actual_start_date": "2026-04-04"}
    preview = client.post(path + "/attribution/preview", json=body)
    assert preview.status_code == 200
    applied = client.post(
        path + "/attribution/apply",
        headers={"X-Correlation-ID": "correct-start-empty-reason", "Idempotency-Key": "correct-start-empty-reason:19"},
        json={**body, "preview_fingerprint": preview.json()["data"]["preview_fingerprint"], "reason": ""},
    )
    assert applied.status_code == 200
    assert applied.json()["data"]["order_actual_start_date"] == "2026-04-04"
    assert repository.stored is not None


def test_whole_order_actual_start_correction_rejects_formal_schedule_created_after_preview():
    client = _client()
    repository = _ActualStartRepository()
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: HistoricalServiceAccountingWorkflow(repository, _Unit)
    path = "/api/v1/orders/CASE-19/historical-service-accounting"
    body = {"caregivers": [], "evidence": "紙本首次服務紀錄", "order_actual_start_date": "2026-04-04"}
    preview = client.post(path + "/attribution/preview", json=body)
    assert preview.status_code == 200
    repository.facts = replace(repository.facts, formal_schedule=HistoricalFormalScheduleFacts(
        date(2026, 4, 1), date(2026, 4, 20), None, 1, 1, ((3, 19),),
        (HistoricalStaffServiceDates(3, (date(2026, 4, 4),)),), True,
    ))
    blocked = client.post(path + "/attribution/preview", json=body)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["error"]["code"] == "historical_order_actual_start_date_formal_schedule_exists"
    assert client.get(path).json()["data"]["can_correct_order_actual_start_date"] is False

    applied = client.post(
        path + "/attribution/apply",
        headers={"X-Correlation-ID": "correct-start", "Idempotency-Key": "correct-start:19"},
        json={**body, "preview_fingerprint": preview.json()["data"]["preview_fingerprint"], "reason": "封存原紙本"},
    )
    assert applied.status_code == 409
    assert applied.json()["detail"]["error"]["code"] == "historical_attribution_preview_stale"
    assert repository.stored is None


@pytest.mark.parametrize(("fields", "status", "code"), [
    ({"order_actual_start_date": "2026-04-21"}, 409, "historical_order_actual_start_date_after_completion"),
    ({"order_actual_start_date": "9999-01-01"}, 409, "historical_order_actual_start_date_future"),
    ({"order_actual_start_date": "20260404"}, 422, None),
    ({"caregivers": [{"staff_id": 3, "actual_service_days": 3}]}, 422, None),
])
def test_whole_order_actual_start_correction_enforces_exclusive_date_bounds(fields, status, code):
    client = _client()
    repository = _ActualStartRepository()
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: HistoricalServiceAccountingWorkflow(repository, _Unit)
    body = {"caregivers": [], "evidence": "紙本首次服務紀錄", "order_actual_start_date": "2026-04-04", **fields}
    response = client.post("/api/v1/orders/CASE-19/historical-service-accounting/attribution/preview", json=body)
    assert response.status_code == status
    if code is not None:
        assert response.json()["detail"]["error"]["code"] == code
    assert repository.stored is None


def test_query_exposes_readback_while_day_count_preview_and_apply_routes_are_retired():
    client = _client()
    repository = _Repository()
    persisted: list[object] = []
    repository.persist = lambda *args, **kwargs: persisted.append((args, kwargs))
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: HistoricalServiceAccountingWorkflow(repository, _Unit)

    query = client.get("/api/v1/orders/CASE-19/historical-service-accounting")
    assert query.status_code == 200
    assert query.json()["data"]["assignments"][0]["staff_name"] == "月嫂甲"
    assert "accounting_pending" not in query.json()["data"]

    openapi_paths = client.app.openapi()["paths"]
    assert "/api/v1/orders/{case_no}/historical-service-accounting" in openapi_paths
    assert "/api/v1/orders/{case_no}/historical-service-accounting/preview" not in openapi_paths
    assert "/api/v1/orders/{case_no}/historical-service-accounting/apply" not in openapi_paths
    assert "/api/v1/orders/{case_no}/historical-service-accounting/attribution/preview" in openapi_paths
    assert "/api/v1/orders/{case_no}/historical-service-accounting/attribution/apply" in openapi_paths

    body = {"caregivers": [{"assignment_identity": "assignment:19", "staff_id": 3, "actual_service_days": 3}]}
    assert client.post("/api/v1/orders/CASE-19/historical-service-accounting/preview", json=body).status_code in (404, 405)
    assert client.post("/api/v1/orders/CASE-19/historical-service-accounting/apply", json=body).status_code in (404, 405)
    assert persisted == []


def test_completed_service_fact_stale_apply_returns_typed_conflict():
    client = _client()
    calls = []

    class Workflow:
        def apply_attribution(self, intent, fingerprint, **kwargs):
            assert intent.service_facts[0].service_hours_per_day == 8
            calls.append(intent)
            raise ValueError("historical_attribution_preview_stale")

    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: Workflow()
    response = client.post(
        "/api/v1/orders/CASE-19/historical-service-accounting/attribution/apply",
        headers={"X-Correlation-ID": "service-fact-stale", "Idempotency-Key": "service-fact-stale"},
        json={
            "caregivers": [{"staff_id": 3, "actual_service_days": 3}],
            "evidence": "逐人來源證據", "reason": "核對服務時段",
            "preview_fingerprint": "a" * 64,
            "service_facts": [{
                "assignment_identity": "assignment:19", "staff_id": 3,
                "actual_start_date": "2026-03-01", "actual_end_date": "2026-04-20",
                "service_start_time": "08:00", "service_end_time": "16:00",
                "service_hours_per_day": "8", "service_end_day_offset": 0,
            }],
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["category"] == "conflict"
    assert response.json()["detail"]["error"]["code"] == "historical_attribution_preview_stale"
    assert len(calls) == 1


def _partial_service_fact_body():
    return {
        "caregivers": [], "evidence": "已確認個別服務時段",
        "service_facts": [{
            "assignment_identity": "assignment:20", "staff_id": 4,
            "actual_start_date": "2026-03-01", "actual_end_date": "2026-04-20",
            "service_start_time": "08:00", "service_end_time": "16:00",
            "service_hours_per_day": "8", "service_end_day_offset": 0,
        }],
    }


def test_partial_service_fact_preview_accepts_unknown_days_and_keeps_amounts_pending():
    from subsystems.client_finance.pricing_configuration import HistoricalPersonPricing, HistoricalRepricingPlan
    client = _client()
    repository = _Repository()
    known = replace(repository.facts.assignments[0], actual_service_days=3, actual_service_hours=Decimal("27"))
    unknown = replace(known, assignment_identity="assignment:20", staff_id=4, staff_name="月嫂乙",
                      rate_snapshot=replace(known.rate_snapshot, assignment_identity="assignment:20"),
                      actual_service_days=None, actual_service_hours=None)
    repository.facts = replace(repository.facts, assignments=(known, unknown), historical_day_revision=1,
        service_baseline=HistoricalServiceAccountingBaseline(41, 40, Decimal("360"), 4000, 99000, 108000))

    def preview_volume(case_no, before, after, *, for_update):
        return HistoricalRepricingPlan(case_no, 2, 4, (), (), persons=(
            HistoricalPersonPricing("assignment:20", 4, "月嫂乙", None, None, None, None),
        ), pending=("historical_pricing_total_service_hours_required",))

    repository.preview_service_volume = preview_volume
    workflow = HistoricalServiceAccountingWorkflow(repository, _Unit)
    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: workflow
    response = client.post("/api/v1/orders/CASE-19/historical-service-accounting/attribution/preview",
                           json=_partial_service_fact_body())
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["service_facts"][0]["after"]["actual_start_date"] == "2026-03-01"
    assert result["caregivers"][0]["actual_service_days"] is None
    assert result["caregivers"][0]["entitlement_ntd"] is None
    assert result["client_delta_ntd"] is None
    assert result["subsidy_delta_ntd"] is None


def test_partial_service_fact_wrong_assignment_returns_typed_domain_blocker():
    client = _client()

    class Workflow:
        def preview_attribution(self, intent):
            assert intent.days_by_staff == ()
            raise ValueError("historical_completed_service_assignment_mismatch")

    client.app.dependency_overrides[get_historical_service_accounting_workflow] = lambda: Workflow()
    response = client.post("/api/v1/orders/CASE-19/historical-service-accounting/attribution/preview",
                           json=_partial_service_fact_body())
    assert response.status_code == 409
    error = response.json()["detail"]["error"]
    assert error["category"] == "domain_blocked"
    assert error["code"] == "historical_completed_service_assignment_mismatch"
