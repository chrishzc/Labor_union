from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import AdminPrincipal, require_admin
from api.routes.open_accounting_refresh import (
    get_open_accounting_refresh_repository,
    router,
)
from subsystems.finance_import.open_accounting_refresh import (
    CaseRefreshFailed,
    CaseRefreshResult,
    refresh_open_accounting,
)


class Repository:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pages: list[str] = []

    def count_root_or_settled(self) -> int:
        return 3

    def candidates(self, after: str, limit: int) -> tuple[str, ...]:
        self.pages.append(after)
        return tuple(case for case in ("A", "B", "C", "D") if case > after)[:limit]

    def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
        self.calls.append((case_no, actor))
        if case_no == "B":
            raise CaseRefreshFailed(case_no)
        if case_no == "C":
            return CaseRefreshResult(root_settled=True)
        if case_no == "D":
            return CaseRefreshResult(orders=1, staff_obligations=2, installments=2, refunds=1)
        return CaseRefreshResult()


def test_keyset_batch_continues_after_failed_case_and_counts_only_changes(caplog):
    repo = Repository()
    result = refresh_open_accounting(repo, actor="test-admin", batch_size=2)

    assert repo.pages == ["", "B", "D"]
    assert repo.calls == [(case, "test-admin") for case in "ABCD"]
    assert result.scanned_open_cases == 4
    assert result.updated_cases == result.skipped_root_settled_cases == result.failed_cases == 1
    assert result.updated_order_due_dates == result.updated_refunds == 1
    assert result.updated_staff_obligations == result.updated_installments == 2
    assert "case_no=B" in caplog.text


def test_production_route_requires_finance_write_permission_and_returns_no_store_results():
    app = FastAPI()
    app.include_router(router)
    repo = Repository()
    app.dependency_overrides[get_open_accounting_refresh_repository] = lambda: repo
    path = "/api/v1/finance/accounting/refresh-open"
    with TestClient(app) as client:
        app.dependency_overrides[require_admin] = lambda: AdminPrincipal(None, "read-only", "Test", "viewer")
        assert client.post(path).status_code == 403
        assert repo.calls == []
        app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
            None, "planner", "Test", "viewer", capabilities=frozenset({"system.administration"}),
        )
        response = client.post(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["success"] is True
        data = response.json()["data"]
        assert data.pop("as_of")
        assert data == {
            "scanned_open_cases": 4, "scanned_cases": 4, "skipped_root_or_settled_cases": 3, "updated_cases": 1, "skipped_root_settled_cases": 1,
            "updated_order_due_dates": 1, "updated_staff_obligations": 2, "updated_installments": 2,
            "updated_refunds": 1, "failed_cases": 1,
            "rebalanced_installments": 0, "synced_projections": 0, "blocked_settlement_cases": [],
        }
        assert repo.calls == [(case, "planner") for case in "ABCD"]


def test_batch_reports_blocked_case_separately_from_failure_and_applied_repairs():
    class BlockedRepository(Repository):
        def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
            if case_no == "A":
                return CaseRefreshResult(settlement_blocked=True)
            if case_no == "D":
                return CaseRefreshResult(rebalanced_installments=2, synced_projections=1)
            return super().refresh_case(case_no, actor=actor)

    result = refresh_open_accounting(BlockedRepository(), actor="test-admin")
    assert result.blocked_settlement_cases == ("A",)
    assert result.updated_cases == result.failed_cases == 1
    assert result.rebalanced_installments == 2
    assert result.synced_projections == 1
