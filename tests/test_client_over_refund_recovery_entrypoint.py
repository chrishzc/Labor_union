from fastapi.testclient import TestClient
import pytest

from api.main import app


@pytest.mark.parametrize(
    ("retired", "replacement"),
    [
        (
            "/api/v1/orders/{case_no}/client-finance/refund-overage-recovery",
            "/api/v1/orders/{case_no}/client-finance/refund-overage-recovery/matched",
        ),
        (
            "/api/v1/staff-payables/overpayment-recoveries/collection",
            "/api/v1/staff-payables/overpayment-recoveries/matched",
        ),
    ],
    ids=["client", "staff"],
)
@pytest.mark.parametrize("operation", ["preview", "apply"])
def test_unmatched_collection_routes_are_unmounted(retired, replacement, operation):
    old_path = f"{retired}/{operation}"
    active_path = f"{replacement}/{operation}"
    response = TestClient(app).post(old_path.format(case_no="SYNTHETIC"))
    assert response.status_code == 405
    assert "GET" in response.headers["allow"]
    paths = app.openapi()["paths"]
    assert old_path not in paths
    assert "post" in paths[active_path]
    get_path = (
        "/api/v1/orders/{case_no}/client-finance/refund-overage-recovery/{recovery_identity}"
        if "{case_no}" in retired
        else "/api/v1/staff-payables/overpayment-recoveries/{staff_id}/{recovery_identity}"
    )
    assert "get" in paths[get_path]
