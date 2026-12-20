"""
File: test_line_mobile_admin_review_pagination.py
Description: 驗證 Mobile Admin 月嫂審核採真正 numbered server pagination，且 canonical cursor 查詢不退步。
"""

from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routes import line_identity, line_mobile_admin
from api.dependencies.admin_auth import require_persisted_admin
from domains.line.review import LineReviewStatus, LineReviewType
from infrastructure.mysql.line_identity_review_repository import (
    MySqlLineIdentityReviewRepository,
    _review_list_statement,
)
from subsystems.line.review_contracts import LineReviewListQuery, LineReviewPage


def test_every_active_mobile_admin_route_rejects_a_web_admin_session_dependency() -> None:
    active_paths = {
        "/api/v1/line/mobile-admin/profile",
        "/api/v1/line/mobile-admin/current-anomalies",
        "/api/v1/line/mobile-admin/operations-summary",
        "/api/v1/line/mobile-admin/customer-service/summary",
        "/api/v1/line/mobile-admin/customer-service/tickets",
        "/api/v1/line/mobile-admin/customer-service/tickets/{ticket_id}",
        "/api/v1/line/mobile-admin/customer-service/tickets/{ticket_id}/reply/preview",
        "/api/v1/line/mobile-admin/customer-service/tickets/{ticket_id}/reply/apply",
        "/api/v1/line/mobile-admin/identity-reviews",
        "/api/v1/line/mobile-admin/identity-reviews/{request_id}/decision/preview",
        "/api/v1/line/mobile-admin/identity-reviews/{request_id}/decision/apply",
        "/api/v1/line/mobile-admin/scheduling-review/query",
        "/api/v1/line/mobile-admin/scheduling-review/options",
        "/api/v1/line/mobile-admin/scheduling-review/preview",
        "/api/v1/line/mobile-admin/scheduling-review/apply",
        "/api/v1/line/mobile-admin/staff-leave-requests",
        "/api/v1/line/mobile-admin/staff-leave-requests/{request_id}/review",
    }
    routes = {route.path: route for route in line_mobile_admin.router.routes}

    for path in active_paths:
        dependency_calls = {dependency.call for dependency in routes[path].dependant.dependencies}
        assert require_persisted_admin not in dependency_calls, path


@pytest.mark.parametrize("split_line", [False, True], ids=["main", "line"])
def test_retired_single_step_identity_review_is_unregistered(split_line):
    from fastapi.routing import iter_route_contexts
    from fastapi.testclient import TestClient

    from api.main import app
    from api.nas_apps import line_app

    application = line_app() if split_line else app
    prefix = "/api/v1/line/mobile-admin/identity-reviews"
    decision = prefix + "/{request_id}/decision"
    registrations = [
        (method, route.path)
        for route in iter_route_contexts(application.routes)
        for method in route.methods or ()
    ]
    response = TestClient(application).post(
        prefix + "/42/decision",
        json={"line_id_token": "synthetic", "decision": "approve", "expected_version": 1},
    )
    assert response.status_code == 404
    assert not any(method == "POST" and path == decision for method, path in registrations)
    for method, path in (
        ("POST", prefix),
        ("POST", decision + "/preview"),
        ("POST", decision + "/apply"),
    ):
        assert sum(registered_method == method and registered_path == path
                   for registered_method, registered_path in registrations) == 1


def test_retired_customer_profile_review_routes_are_unregistered() -> None:
    prefix = "/api/v1/line/mobile-admin/client-profile/"
    assert not any(route.path.startswith(prefix) for route in line_mobile_admin.router.routes)


def test_retired_staff_leave_review_still_validates_line_bound_actor_without_writer(monkeypatch):
    captured=[]
    monkeypatch.setattr(line_mobile_admin,'_mobile_admin_context',lambda token,cap:(captured.append((token,cap)) or (SimpleNamespace(id=7),None)))
    monkeypatch.setattr(line_mobile_admin,'get_staff_leave_intake_application',lambda:pytest.fail('retired action must not create writer'))
    with pytest.raises(HTTPException) as failure:
        line_mobile_admin.mobile_staff_leave_review(19,line_mobile_admin._MobileStaffLeaveReviewRequest(
            line_id_token='verified-token',expected_version=2,action='accept',reason='',idempotency_key='legacy'))
    assert failure.value.status_code==410
    assert captured==[('verified-token',line_mobile_admin.LineCapability.REVIEW_DECIDE)]
    monkeypatch.setattr(line_mobile_admin,'_mobile_admin_context',lambda *args:(_ for _ in ()).throw(HTTPException(403,'unbound')))
    with pytest.raises(HTTPException) as unbound:
        line_mobile_admin.mobile_staff_leave_review(19,line_mobile_admin._MobileStaffLeaveReviewRequest(
            line_id_token='unbound',expected_version=2,action='accept',reason='',idempotency_key='legacy'))
    assert unbound.value.status_code==403


def _assignment_plan_query_payload(case_no="CASE-1"):
    return {
        "case_no": case_no,
        "order_version": 2,
        "scheduling_version": 3,
        "scheduling_generation": 4,
        "client_finance_version": 5,
        "payroll_version": 6,
        "contracted_service_days": 1,
        "service_hours_per_day": 8,
        "service_started": False,
        "assignments": [
            {
                "assignment_id": 11,
                "candidate_key": None,
                "staff_id": 7,
                "sequence": 1,
                "assigned_start_date": "2026-09-01",
                "assigned_end_date": "2026-09-01",
                "official_service_dates": ["2026-09-01"],
                "actual_hours": None,
                "lineage_source_assignment_ids": [],
            }
        ],
    }


def _assignment_plan_preview_payload(case_no="CASE-1"):
    payload = _assignment_plan_query_payload(case_no)
    return {
        **{key: value for key, value in payload.items() if key not in {"contracted_service_days", "service_hours_per_day", "service_started"}},
        "cancelled_assignment_ids": [],
        "preview_fingerprint": "a" * 64,
    }


class _Cursor:
    def __init__(self) -> None:
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def execute(self, sql, parameters) -> None:
        self.calls.append((sql, parameters))

    def fetchone(self):
        return {"total": 123}

    def fetchall(self):
        return []


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def test_numbered_review_repository_counts_and_pages_in_sql() -> None:
    cursor = _Cursor()
    query = LineReviewListQuery(
        statuses=(LineReviewStatus.PENDING,),
        review_types=(LineReviewType.STAFF_VERIFICATION,),
        page=3,
        page_size=25,
    )

    result = MySqlLineIdentityReviewRepository(_Connection(cursor)).list(query)

    assert len(cursor.calls) == 2
    count_sql, count_parameters = cursor.calls[0]
    page_sql, page_parameters = cursor.calls[1]
    assert count_sql.startswith("SELECT COUNT(*) AS total FROM line_review_requests WHERE ")
    assert "review_status IN (%s)" in count_sql
    assert "review_type IN (%s)" in count_sql
    assert count_parameters == ("pending", "staff_verification")
    assert page_sql.endswith("ORDER BY id DESC LIMIT %s OFFSET %s")
    assert page_parameters == ("pending", "staff_verification", 25, 50)
    assert result == LineReviewPage((), None, 3, 25, 123)


def test_mobile_review_route_returns_numbered_envelope_without_cursor(monkeypatch) -> None:
    captured = []
    application = SimpleNamespace(
        list=lambda query: captured.append(query) or LineReviewPage((), None, 2, 25, 123)
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "_mobile_admin_context",
        lambda *_: (SimpleNamespace(), SimpleNamespace()),
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "get_line_identity_review_application",
        lambda: application,
    )
    payload = line_mobile_admin._ReviewListRequest.model_validate(
        {
            "line_id_token": "verified-token",
            "review_status": "pending",
            "review_type": None,
            "page": 2,
            "page_size": 25,
        }
    )

    response = line_mobile_admin.identity_reviews(payload)

    assert captured == [
        LineReviewListQuery(
            statuses=(LineReviewStatus.PENDING,),
            review_types=(),
            page=2,
            page_size=25,
        )
    ]
    assert response.data.model_dump() == {
        "items": [],
        "page": 2,
        "page_size": 25,
        "total": 123,
    }


def test_mobile_scheduling_review_forwards_query_preview_apply_and_fresh_readback(monkeypatch) -> None:
    captured = {"queries": 0, "preview": [], "apply": []}
    receipt = object()

    class _Application:
        def query(self, case_no):
            captured["queries"] += 1
            assert case_no == "CASE-1"
            return object()

        def preview(self, request):
            captured["preview"].append(request)
            return object()

        def apply(self, request):
            captured["apply"].append(request)
            return receipt

    application = _Application()
    monkeypatch.setattr(line_mobile_admin, "_scheduling_mobile_actor", lambda *_: SimpleNamespace(actor_id="admin:7"))
    monkeypatch.setattr(line_mobile_admin, "_query_payload", lambda _: _assignment_plan_query_payload())
    monkeypatch.setattr(line_mobile_admin, "_scheduling_review_preview_payload", lambda _: _assignment_plan_preview_payload())
    monkeypatch.setattr(
        line_mobile_admin,
        "_materialize",
        lambda value: {
            "case_no": "CASE-1",
            "order_version": 2,
            "scheduling_generation": 5,
            "scheduling_version": 4,
            "client_finance_version": 6,
            "payroll_version": 7,
            "cancelled_assignment_ids": [],
            "created_assignment_keys": ["CASE-1:1"],
            "preview_fingerprint": "a" * 64,
        } if value is receipt else value,
    )

    query_response = line_mobile_admin.scheduling_review_query(
        line_mobile_admin._SchedulingReviewQueryRequest.model_validate(
            {"line_id_token": "verified-token", "case_no": "CASE-1"}
        ),
        application,
    )
    assert query_response.data.case_no == "CASE-1"

    segment = {
        "staff_id": 7,
        "assigned_start_date": "2026-09-01",
        "assigned_end_date": "2026-09-01",
        "official_service_dates": ["2026-09-01"],
    }
    preview_response = line_mobile_admin.scheduling_review_preview(
        line_mobile_admin._SchedulingReviewPreviewRequest.model_validate(
            {"line_id_token": "verified-token", "case_no": "CASE-1", "segments": [segment]}
        ),
        application,
    )
    assert preview_response.data.preview_fingerprint == "a" * 64
    assert "client_finance_impact" not in preview_response.data.model_dump()
    assert "payroll_impact" not in preview_response.data.model_dump()
    assert "orders_impact" not in preview_response.data.model_dump()
    assert captured["preview"][0].intent.segments[0].staff_id == 7

    apply_response = line_mobile_admin.scheduling_review_apply(
        line_mobile_admin._SchedulingReviewApplyRequest.model_validate(
            {
                "line_id_token": "verified-token",
                "case_no": "CASE-1",
                "segments": [segment],
                "expected_order_version": 2,
                "expected_scheduling_version": 3,
                "expected_client_finance_version": 5,
                "expected_payroll_version": 6,
                "preview_fingerprint": "a" * 64,
                "idempotency_key": "mobile-scheduling-review:case-1:1",
                "reason": "人工確認排班調整",
            }
        ),
        application,
    )
    assert len(captured["apply"]) == 1
    assert apply_response.data.receipt.case_no == "CASE-1"
    assert apply_response.data.readback.case_no == "CASE-1"
    assert captured["queries"] == 2


def test_mobile_scheduling_options_project_only_assignment_plan_ready_cases_staff_and_dates(monkeypatch) -> None:
    captured = []
    facts = SimpleNamespace(
        list_assignment_plan_case_options=lambda after_case_no, page_size: captured.append(
            (after_case_no, page_size)
        )
        or (
            ({"case_no": "CASE-1", "order_status": "訂單成立"},),
            "CASE-1",
        ),
        load_case_facts=lambda case_no: {
            "order": {"case_no": case_no, "status": "訂單成立"},
            "staff_rows": [
                {"id": 7, "name": "林月嫂"},
                {"id": 8, "name": "陳月嫂"},
            ],
            "confirmed_service_dates": [
                {"service_date": date(2026, 9, 1)},
                {"service_date": date(2026, 9, 3)},
            ],
        }
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "_scheduling_mobile_actor",
        lambda *_: SimpleNamespace(actor_id="admin:7"),
    )

    response = line_mobile_admin.scheduling_review_options(
        line_mobile_admin._SchedulingReviewOptionsRequest.model_validate(
            {
                "line_id_token": "verified-token",
                "case_no": "CASE-1",
                "after_case_no": "CASE-0",
                "page_size": 100,
            }
        ),
        facts,
    )

    assert captured == [("CASE-0", 100)]
    assert response.data.model_dump(mode="json") == {
        "case_options": [
            {"case_no": "CASE-1", "order_status": "訂單成立"},
        ],
        "next_cursor": "CASE-1",
        "selected_case_no": "CASE-1",
        "staff_options": [
            {"staff_id": 7, "staff_name": "林月嫂"},
            {"staff_id": 8, "staff_name": "陳月嫂"},
        ],
        "service_dates": ["2026-09-01", "2026-09-03"],
    }


def test_scheduling_mobile_auth_uses_verified_current_line_binding(monkeypatch) -> None:
    monkeypatch.setattr(
        line_mobile_admin,
        "get_liff_token_verifier",
        lambda: SimpleNamespace(
            verify=lambda _: SimpleNamespace(line_user_id=line_mobile_admin.LineUserId("U-admin"))
        ),
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "open_line_unit_of_work",
        lambda: nullcontext(SimpleNamespace(admins=SimpleNamespace(
            get_linked_admin=lambda _: SimpleNamespace(
                admin_user_id=7,
                display_name="Reviewer",
                role="line_agent",
            )
        ))),
    )
    actor = line_mobile_admin._scheduling_mobile_actor("verified-token")

    assert actor.actor_id == "admin:7"
    assert "line.review.decide" in actor.permission_scope


def test_mobile_admin_auth_rejects_missing_current_line_binding(monkeypatch) -> None:
    monkeypatch.setattr(
        line_mobile_admin,
        "get_liff_token_verifier",
        lambda: SimpleNamespace(
            verify=lambda _: SimpleNamespace(line_user_id=line_mobile_admin.LineUserId("U-admin"))
        ),
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "open_line_unit_of_work",
        lambda: nullcontext(SimpleNamespace(admins=SimpleNamespace(get_linked_admin=lambda _: None))),
    )

    with pytest.raises(HTTPException) as captured:
        line_mobile_admin._mobile_admin_context("verified-token")

    assert captured.value.status_code == 403
    assert captured.value.detail["error"]["code"] == "line_admin_binding_not_current"


def test_scheduling_mobile_auth_rejects_unbound_line_identity(monkeypatch) -> None:
    monkeypatch.setattr(
        line_mobile_admin,
        "get_liff_token_verifier",
        lambda: SimpleNamespace(
            verify=lambda _: SimpleNamespace(line_user_id=line_mobile_admin.LineUserId("U-admin"))
        ),
    )
    monkeypatch.setattr(
        line_mobile_admin,
        "open_line_unit_of_work",
        lambda: nullcontext(SimpleNamespace(admins=SimpleNamespace(get_linked_admin=lambda _: None))),
    )
    with pytest.raises(HTTPException) as captured:
        line_mobile_admin._scheduling_mobile_actor("verified-token")

    assert captured.value.status_code == 403


def test_canonical_review_numbered_route_is_additive(monkeypatch) -> None:
    captured = []
    application = SimpleNamespace(
        list=lambda query: captured.append(query) or LineReviewPage((), None, 2, 25, 123)
    )
    monkeypatch.setattr(
        line_identity,
        "get_line_identity_review_application",
        lambda: application,
    )

    response = line_identity.list_reviews_numbered(
        review_status=LineReviewStatus.PENDING,
        review_type=LineReviewType.STAFF_VERIFICATION,
        page=2,
        page_size=25,
        search="",
    )

    assert captured == [
        LineReviewListQuery(
            statuses=(LineReviewStatus.PENDING,),
            review_types=(LineReviewType.STAFF_VERIFICATION,),
            page=2,
            page_size=25,
        )
    ]
    assert response.data.model_dump() == {
        "items": [],
        "page": 2,
        "page_size": 25,
        "total": 123,
    }


def test_canonical_review_get_keeps_keyset_cursor_contract(monkeypatch) -> None:
    query = LineReviewListQuery(page_size=25, cursor="42")
    sql, parameters = _review_list_statement(query)
    assert "id < %s" in sql
    assert "OFFSET" not in sql
    assert parameters == (42, 26)

    application = SimpleNamespace(list=lambda _: LineReviewPage((), "17"))
    monkeypatch.setattr(
        line_identity,
        "get_line_identity_review_application",
        lambda: application,
    )
    response = line_identity.list_reviews(page_size=25, cursor="42")

    assert response.data.items == []
    assert response.data.next_cursor == "17"
