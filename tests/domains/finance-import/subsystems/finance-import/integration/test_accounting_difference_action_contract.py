"""Contract for retaining explicit accounting commands after alias retirement."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api.dependencies.admin_auth import require_system_admin
from api.routes import accounting_differences
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.difference_resolution import ClientDifferenceView
from subsystems.staff_payables.recovery_disposition import StaffRecoveryDispositionView


@pytest.mark.parametrize(
    ("endpoint", "dependency", "view", "current_action"),
    [
        (
            "client-finance/differences",
            accounting_differences.get_client_application,
            ClientDifferenceView("case-test", 8, (), ()),
            "reduce_service_fee",
        ),
        (
            "staff-payables/recovery-dispositions",
            accounting_differences.get_staff_application,
            StaffRecoveryDispositionView("case-test", (), ()),
            "absorb_overpayment",
        ),
    ],
)
@pytest.mark.parametrize("retired_action", ["settle_direct", "recognize_diff"])
def test_retired_difference_action_does_not_call_apply(
    endpoint, dependency, view, current_action, retired_action,
):
    commands = []

    def apply(command):
        commands.append(command)
        return view

    app = FastAPI()
    app.include_router(accounting_differences.router)
    app.dependency_overrides[require_system_admin] = lambda: AdminPrincipal(
        id=1, username="admin", display_name="測試", role="system_admin"
    )
    app.dependency_overrides[dependency] = lambda: SimpleNamespace(apply=apply)
    url = f"/api/v1/orders/case-test/{endpoint}"
    payload = {"identity": "target:1", "amount_ntd": 10, "expected_version": 7, "key": "test-1"}

    with TestClient(app) as client:
        rejected = client.post(url, json={**payload, "action": retired_action})
        assert rejected.status_code == 422
        assert rejected.json()["detail"][0]["loc"] == ["body", "action"]
        assert commands == []
        accepted = client.post(url, json={**payload, "action": current_action})
        assert accepted.status_code == 200
        assert accepted.json()["data"]["case_no"] == "case-test"
        assert [(entry.action, entry.expected_version) for entry in commands] == [(current_action, 7)]
