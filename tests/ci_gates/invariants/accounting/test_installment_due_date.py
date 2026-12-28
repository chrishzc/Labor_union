"""Client Finance §3.1: audited dates only, exact detail eligibility and replay."""
from dataclasses import replace
from datetime import date
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_admin
from api.dependencies.client_payments import get_installment_due_date_application
from api.routes.client_payments import router
from domains.client_finance.installment_due_date import (
    InstallmentDueDateCandidate, InstallmentDueDateFact, eligible_due_date_candidates,
)
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.installment_due_date_workflow import (
    InstallmentDueDateApplication, InstallmentDueDateQuery, InstallmentDueDateReceipt,
)


OLD = date(2027, 1, 18)
NEW = date(2027, 1, 11)
CASE = "synthetic-121"
STAGE = CASE + ":first"


@pytest.mark.parametrize("changes", [
    {"mutable": False}, {"status": "settled"}, {"amount_due_ntd": 999},
    {"direction": "payable_to_client"}, {"obligation_type": "deposit"},
])
def test_only_entirely_unpaid_open_installments_are_candidates(changes):
    eligible = InstallmentDueDateFact(STAGE, "first", "receivable_from_client", OLD, "open", 1000, 1000, True)
    args = dict(historical=False, root_closed=False, has_terms=True)
    assert len(eligible_due_date_candidates((eligible,), **args)) == 1
    assert not eligible_due_date_candidates((replace(eligible, **changes),), **args)
    assert not eligible_due_date_candidates((eligible, replace(eligible, obligation_identity="different")), **args)
    for override in ({"historical": True}, {"root_closed": True}, {"has_terms": False}):
        assert not eligible_due_date_candidates((eligible,), **{**args, **override})


class MemoryRepository:
    def __init__(self):
        self.version = 1
        self.due_date = OLD
        self.saved = {}
        self.write_count = 0
        self.protected = False

    def query(self, case_no, *, lock=False):
        candidates = () if self.protected else (InstallmentDueDateCandidate(STAGE, "first", self.due_date),)
        return InstallmentDueDateQuery(case_no, self.version, NEW, candidates)

    def replay(self, command):
        stored = self.saved.get(command.key)
        if stored:
            from domains.client_finance.installment_due_date import InstallmentDueDateConflict
            if stored[0] != command:
                raise InstallmentDueDateConflict("client_due_date_idempotency_conflict")
            return stored[1]
        return None

    def persist(self, command, candidate):
        assert candidate.due_date == self.due_date
        self.version += 1
        self.write_count += 1
        self.due_date = command.new_due_date
        receipt = InstallmentDueDateReceipt(command.case_no, command.obligation_identity, OLD,
                                            self.due_date, self.version, True, 0)
        self.saved[command.key] = (command, receipt)
        return receipt


def test_registered_http_route_requires_authorized_admin_and_valid_owner_version():
    store = MemoryRepository()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_installment_due_date_application] = lambda: InstallmentDueDateApplication(
        store, lambda: nullcontext(SimpleNamespace(commit=lambda: None)),
    )
    endpoint = f"/api/v1/client-payments/{CASE}/due-date-adjustments"
    headers = {"Idempotency-Key": "test", "X-Correlation-ID": "test"}
    body = {"obligation_identity": STAGE, "new_due_date": NEW.isoformat(),
            "expected_account_version": 1, "reason": "事後開工日明確變更"}
    current_actor = [AdminPrincipal(1, "synthetic", "Synthetic", "system_admin")]
    app.dependency_overrides[require_admin] = lambda: current_actor[0]
    with TestClient(app) as client:
        assert client.get(endpoint).json()["data"]["candidates"][0]["obligation_identity"] == STAGE
        current_actor[0] = AdminPrincipal(2, "synthetic", "Synthetic", "viewer")
        assert client.post(endpoint, headers=headers, json=body).status_code == 403
        assert store.write_count == 0
        current_actor[0] = AdminPrincipal(1, "synthetic", "Synthetic", "system_admin")
        for invalid in ({"reason": " "}, {"amount_due_ntd": 0}, {"expected_account_version": True}):
            assert client.post(endpoint, headers=headers, json={**body, **invalid}).status_code == 422
        result = client.post(endpoint, headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["data"] == {
            "case_no": CASE, "obligation_identity": STAGE, "old_due_date": OLD.isoformat(),
            "new_due_date": NEW.isoformat(), "resulting_account_version": 2, "changed": True, "cancelled_reminders": 0,
        }
        assert client.post(endpoint, headers=headers, json=body).json()["data"] == result.json()["data"]
        conflict = client.post(endpoint, headers=headers, json={**body, "reason": "different"})
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error"]["code"] == "client_due_date_idempotency_conflict"
        stale = client.post(endpoint, headers={**headers, "Idempotency-Key": "other"}, json=body)
        assert stale.status_code == 409
        assert stale.json()["detail"]["error"]["code"] == "client_due_date_version_conflict"
        store.protected = True
        protected = client.post(endpoint, headers={**headers, "Idempotency-Key": "protected"},
                                json={**body, "expected_account_version": 2})
        assert protected.status_code == 409
        assert protected.json()["detail"]["error"]["code"] == "client_due_date_target_protected"
        assert store.write_count == 1
