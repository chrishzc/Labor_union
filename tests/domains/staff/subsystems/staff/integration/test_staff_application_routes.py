"""Exercise real FastAPI validation/auth boundaries without live LINE or data."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_registry_writer
from api.dependencies.staff_applications import (
    staff_application_intake,
    staff_application_review,
)
from api.routes import staff_applications
from domains.line.identities import LineUserId
from infrastructure.redis.staff_application_staging_repository import (
    StaffApplicationRecord,
)
from subsystems.staff.onboarding_application_workflow import (
    StaffApprovalConflict,
    StaffOnboardingApplicationWorkflow,
)

_SUBJECT = "U-synthetic-staff-applicant"
_ID = "a" * 32
_DATA = {
    "profile": {
        "name": "測試月嫂", "identity_card": " ａｂ１２３４５６７８ ", "birthday": "1985-07-01",
        "phone": "0900000000", "email": "care@example.test", "city": "新竹市", "address": "測試地址",
    },
    "bank": {"bank_code": "000", "branch_code": "0000", "account_no": "0000000123", "account_holder": "測試月嫂"},
    "preferences": {"rest_schedule": ["周休一日"], "baby_types": ["單胞胎"], "holiday_availability": ["端午"]},
}


class _Staging:
    def __init__(self):
        self.record = None
        self.calls = 0
        self.fail_complete = False

    def current(self, line_user_id, submission_id=None):
        return self.record if line_user_id == _SUBJECT else None

    def submit(self, line_user_id, submission_id, payload):
        assert line_user_id == _SUBJECT
        self.calls += 1
        self.record = StaffApplicationRecord(
            id=_ID, status="pending", version=1, submitted_at=datetime.now(UTC),
            name="測試月嫂", bank_account_masked="****0123", payload=payload, line_user_id=line_user_id,
        )
        return self.record

    def list(self, status):
        if self.record is None:
            return ()
        return (self.get(_ID, include_payload=False),)

    def count_pending(self):
        return int(self.record is not None and self.record.status == "pending")

    def get(self, application_id, *, include_payload=True):
        if self.record is None or application_id != _ID:
            return None
        return self.record if include_payload else replace(self.record, payload=None, line_user_id=None)

    def claim(self, application_id, expected_version, claim_id):
        assert application_id == _ID
        if self.record.status == "approving":
            assert self.record.claim_id == claim_id
            return self.record
        assert self.record.version == expected_version
        self.record = replace(self.record, status="approving", claim_id=claim_id, version=self.record.version + 1)
        return self.record

    def complete(self, application_id, claim_id, approved_union_no):
        assert self.record.claim_id == claim_id
        if self.fail_complete:
            raise RuntimeError("simulated lost completion")
        self.record = replace(
            self.record, status="approved", version=self.record.version + 1,
            approved_union_no=approved_union_no, payload=None, line_user_id=None,
            name=None, bank_account_masked=None,
        )
        return self.record

    def release(self, application_id, claim_id):
        assert self.record.claim_id == claim_id
        self.record = replace(self.record, status="pending", claim_id=None, version=self.record.version + 1)
        return self.record


class _Formal:
    def __init__(self):
        self.saved = {}
        self.reject_union = False

    def is_staff_bound(self, user):
        return user == "U-other-already-bound"

    def union_no_available(self, number):
        return number != "E001"

    def suggest_union_no(self):
        return "E002"

    def approve(self, application_id, claim_id, line_user_id, union_no, application, actor, correlation_id):
        assert line_user_id == _SUBJECT
        assert application.bank.account_no == "0000000123"
        assert actor == "test-reviewer"
        if self.reject_union:
            raise StaffApprovalConflict("staff_application_union_no_conflict")
        return self.saved.setdefault((application_id, claim_id), union_no)


@pytest.fixture
def routes(monkeypatch):
    staging, formal = _Staging(), _Formal()
    workflow = StaffOnboardingApplicationWorkflow(staging, formal)
    service = FastAPI()
    service.include_router(staff_applications.public_router)
    service.include_router(staff_applications.admin_router)
    service.dependency_overrides[staff_application_intake] = lambda: workflow
    service.dependency_overrides[staff_application_review] = lambda: workflow
    wakes = []
    monkeypatch.setattr(staff_applications, "_verify_liff_token", lambda token: LineUserId(token))
    monkeypatch.setattr(staff_applications, "admin_actor_context", lambda _: SimpleNamespace(actor_id="test-reviewer"))
    monkeypatch.setattr(staff_applications, "publish_line_wakeup_best_effort", lambda: wakes.append(True))
    with TestClient(service) as client:
        yield client, service, staging, formal, wakes


def _submit(client, **extra):
    return client.post("/api/v1/line/staff-applications/submit",
                       json={"id_token": _SUBJECT, "submission_id": str(uuid4()), **_DATA, **extra})


def test_public_intake_uses_verified_subject_and_never_accepts_client_subject(routes):
    client, _, staging, _, _ = routes
    rejected = _submit(client, line_user_id="must-not-echo", id_token="secret-test-token")
    assert rejected.status_code == 422
    assert rejected.headers["cache-control"] == "no-store"
    assert "must-not-echo" not in rejected.text and "secret-test-token" not in rejected.text
    assert staging.calls == 0
    response = _submit(client)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["data"] == {"status": "pending", "application_id": _ID}
    assert staging.record.payload["profile"]["identity_card"] == "AB12345678"
    assert staging.record.payload["preferences"]["rest_schedule"] == ("週休一日",)
    response = client.post("/api/v1/line/staff-applications/preflight", json={"id_token": "U-other-already-bound"})
    assert response.json()["data"] == {"status": "already_bound", "application_id": None}


def test_registry_review_is_protected_and_list_is_masked(routes):
    client, service, _, _, _ = routes
    _submit(client)
    index = "/api/v1/admin/staff-applications"
    assert client.get(index).status_code in (401, 403)
    service.dependency_overrides[require_registry_writer] = lambda: SimpleNamespace()
    page = client.get(index)
    assert page.status_code == 200
    assert page.json()["data"]["items"][0]["bank_account_masked"] == "****0123"
    assert b"0000000123" not in page.content
    detail = client.get(f"{index}/{_ID}")
    assert detail.headers["cache-control"] == "no-store"
    assert detail.json()["data"]["application"]["bank"]["account_no"] == "0000000123"


def test_approval_replays_same_formal_receipt_after_lost_redis_completion(routes):
    client, service, staging, formal, wakes = routes
    _submit(client)
    service.dependency_overrides[require_registry_writer] = lambda: SimpleNamespace()
    path = f"/api/v1/admin/staff-applications/{_ID}/approve"
    staging.fail_complete = True
    assert client.post(path, json={"expected_version": 1, "union_no": "E002"}).status_code == 500
    assert staging.record.status == "approving" and len(formal.saved) == 1 and not wakes
    staging.fail_complete = False
    body = client.post(path, json={"expected_version": 2, "union_no": "E002"})
    assert body.json()["data"] == {"id": _ID, "status": "approved", "version": 3}
    assert len(formal.saved) == 1 and wakes == [True]
    assert staging.record.payload is None


def test_known_approval_conflict_releases_claim_and_does_not_publish(routes):
    client, service, staging, formal, wakes = routes
    _submit(client)
    service.dependency_overrides[require_registry_writer] = lambda: SimpleNamespace()
    formal.reject_union = True
    response = client.post(f"/api/v1/admin/staff-applications/{_ID}/approve",
                           json={"expected_version": 1, "union_no": "E001"})
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "staff_application_union_no_conflict"
    assert staging.record.status == "pending" and staging.record.payload is not None
    assert not formal.saved and not wakes



def test_liff_html_routes_serve_production_pages_without_cache():
    from api.routes.line_identity import page_router
    service = FastAPI()
    service.include_router(page_router)
    with TestClient(service) as client:
        for url, copy in [
            ("/line-staff-gateway", "新月嫂申請"),
            ("/line-staff-application", "送出新月嫂申請"),
        ]:
            response = client.get(url)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache, no-store, must-revalidate"
            assert copy in response.text



def test_public_runtime_mounts_only_intake_endpoints_and_caps_request_size(routes):
    from api.nas_apps import line_app

    public = line_app()
    _, source, staging, _, _ = routes
    public.dependency_overrides[staff_application_intake] = source.dependency_overrides[staff_application_intake]
    client = TestClient(public)
    preflight = client.post("/api/v1/line/staff-applications/preflight", json={"id_token": _SUBJECT})
    assert preflight.json()["data"]["status"] == "eligible"
    assert client.get("/api/v1/admin/staff-applications").status_code == 404
    response = _submit(client, excessive="a" * (310 * 1024))
    assert response.status_code == 413
    assert staging.calls == 0


def test_staff_application_terminology_uses_union_gonghui():
    from pathlib import Path
    from api.routes import staff_applications as routes_module

    assert "工會編號" in routes_module._MESSAGES["staff_application_union_no_invalid"]
    assert "工會編號" in routes_module._MESSAGES["staff_application_union_no_conflict"]
    assert all("公會編號" not in msg for msg in routes_module._MESSAGES.values())
    html_text = Path("line/static/staff_application.html").read_text(encoding="utf-8")
    assert "工會編號" in html_text
    assert "公會編號" not in html_text
