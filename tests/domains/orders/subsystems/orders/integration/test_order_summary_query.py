"""
File: test_order_summary_query.py
Description: 驗證訂單摘要讀模型、游標與待補件欄位空值契約。
"""

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from domains.orders.lifecycle import OrderLifecycleScope
from infrastructure.mysql.order_summary_query_repository import _ORDER_SUMMARY_PAGE_SQL
from subsystems.orders.summary_query import (
    OrderSummaryContractError,
    OrderSummaryQueryRequest,
    OrderSummaryQueryService,
)


def _row(case_no: str = "CASE-1") -> dict[str, object]:
    return {
        "case_no": case_no,
        "client_name": "Client",
        "order_status": "ACTIVE",
        "staff_name": None,
        "identity_status": "verified",
        "start_date": date(2026, 1, 1),
        "end_date": date(2026, 1, 2),
        "actual_start_date": None,
        "actual_end_date": None,
        "service_days": 2,
        "total_employer_self_pay_payable": Decimal("1200"),
    }


def _service(rows: object) -> OrderSummaryQueryService:
    return OrderSummaryQueryService(
        SimpleNamespace(fetch_page=lambda **_arguments: rows)
    )


def test_unfinished_scope_excludes_normal_and_historical_accounting_completion() -> None:
    assert "o.status NOT IN (%s, %s)" in _ORDER_SUMMARY_PAGE_SQL


def test_query_returns_canonical_page_and_stable_etag() -> None:
    request = OrderSummaryQueryRequest(page_size=1, after_case_no=None)
    page = _service((_row("CASE-1"), _row("CASE-2"))).query(request)

    assert [item.case_no for item in page.items] == ["CASE-1"]
    assert page.next_cursor == "CASE-1"
    assert page.etag == "77ff6591a030269e0f595550548cfdb1ef1b86b0ed2e25fba2ecdf193060964a"


def test_query_passes_case_or_client_search_text_to_repository() -> None:
    captured = {}
    service = OrderSummaryQueryService(
        SimpleNamespace(fetch_page=lambda **arguments: captured.update(arguments) or (_row(),))
    )

    service.query(OrderSummaryQueryRequest(50, None, "陳小姐"))

    assert captured["query_text"] == "陳小姐"
    assert captured["lifecycle_scope"] is OrderLifecycleScope.ALL


def test_mysql_repository_strips_hc_prefix_for_case_number_matching() -> None:
    from infrastructure.mysql.order_summary_query_repository import MySqlOrderSummaryQueryRepository
    captured_params = []

    class DummyCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _sql, params):
            captured_params.append(params)

        def fetchall(self):
            return ()

    class DummyConnection:
        def cursor(self):
            return DummyCursor()

    repo = MySqlOrderSummaryQueryRepository(DummyConnection())
    repo.fetch_page(after_case_no=None, page_size=10, query_text="HC115000003")
    assert len(captured_params) == 1
    params = captured_params[0]
    assert "115000003" in params
    assert "HC115000003" in params


@pytest.mark.parametrize("search", ["E019", "陳月嫂"])
def test_finance_summary_search_includes_formal_staff_identity(search):
    from infrastructure.mysql.order_summary_query_repository import MySqlOrderSummaryQueryRepository

    from unittest.mock import MagicMock

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = ()
    repo = MySqlOrderSummaryQueryRepository(connection, search_staff=True)
    repo.fetch_page(after_case_no=None, page_size=50, query_text=search)
    sql, params = cursor.execute.call_args.args
    assert "LOCATE(%s, CONCAT_WS(' ', person.union_no, person.name))" in sql
    assert "JOIN caregiver_matching_plan_segments" in sql
    assert "FROM staff_obligations obligation" in sql
    assert params[8:11] == (search, search, search)
    assert sql.count("%s") == len(params)


def test_query_passes_unfinished_lifecycle_scope_to_repository() -> None:
    captured = {}
    service = OrderSummaryQueryService(
        SimpleNamespace(fetch_page=lambda **arguments: captured.update(arguments) or (_row(),))
    )

    service.query(OrderSummaryQueryRequest(50, None, None, OrderLifecycleScope.UNFINISHED))

    assert captured["lifecycle_scope"] is OrderLifecycleScope.UNFINISHED


def test_query_rejects_non_tuple_repository_page() -> None:
    with pytest.raises(OrderSummaryContractError, match="must be a tuple"):
        _service([_row()]).query(OrderSummaryQueryRequest(1, None))


def test_query_rejects_duplicate_case_numbers() -> None:
    with pytest.raises(OrderSummaryContractError, match="duplicate case numbers"):
        _service((_row("CASE-1"), _row("CASE-1"))).query(
            OrderSummaryQueryRequest(2, None)
        )


def test_query_rejects_datetime_for_date_projection() -> None:
    row = _row()
    row["start_date"] = datetime(2026, 1, 1)

    with pytest.raises(OrderSummaryContractError, match="start_date must be a date"):
        _service((row,)).query(OrderSummaryQueryRequest(1, None))


def test_query_preserves_legacy_rows_with_unknown_identity_or_planned_end() -> None:
    row = _row()
    row["identity_status"] = None
    row["end_date"] = None

    page = _service((row,)).query(OrderSummaryQueryRequest(1, None))

    assert page.items[0].identity_status is None
    assert page.items[0].end_date is None


def test_query_preserves_pending_case_without_planned_terms() -> None:
    row = _row()
    row.update({
        "order_status": "待補件",
        "start_date": None,
        "end_date": None,
        "service_days": None,
        "total_employer_self_pay_payable": None,
    })

    page = _service((row,)).query(OrderSummaryQueryRequest(1, None))

    item = page.items[0]
    assert item.order_status == "待補件"
    assert item.start_date is None
    assert item.service_days is None
    assert item.total_employer_self_pay_payable is None


def test_query_keeps_import_review_case_visible_when_client_name_is_missing() -> None:
    row = _row("113000012")
    row["client_name"] = None

    page = _service((row,)).query(OrderSummaryQueryRequest(1, None))

    assert page.items[0].client_name == "待補姓名（113000012）"


def test_query_normalizes_legacy_zero_days_without_a_planned_start() -> None:
    row = _row()
    row.update({"start_date": None, "end_date": None, "service_days": 0})

    page = _service((row,)).query(OrderSummaryQueryRequest(1, None))

    assert page.items[0].service_days is None


def test_query_rejects_zero_days_when_a_planned_start_exists() -> None:
    row = _row()
    row["service_days"] = 0

    with pytest.raises(OrderSummaryContractError, match="service_days must be a positive integer"):
        _service((row,)).query(OrderSummaryQueryRequest(1, None))


@pytest.mark.parametrize("page_size", [0, 201])
def test_request_rejects_invalid_page_size(page_size: int) -> None:
    with pytest.raises(ValueError):
        OrderSummaryQueryRequest(page_size, None)


def test_request_rejects_blank_search_text() -> None:
    with pytest.raises(ValueError):
        OrderSummaryQueryRequest(50, None, "   ")


def test_staff_display_label_is_separate_from_name_and_participates_in_etag() -> None:
    row = {**_row(), "staff_name": "同名月嫂", "staff_display_label": "A002 同名月嫂"}
    request = OrderSummaryQueryRequest(page_size=10, after_case_no=None)
    first = _service((row,)).query(request)
    changed = _service(({**row, "staff_display_label": "A010 同名月嫂"},)).query(request)
    assert first.items[0].staff_name == "同名月嫂"
    assert first.items[0].staff_display_label == "A002 同名月嫂"
    assert first.etag != changed.etag


@pytest.mark.parametrize("field", ["scheduled_staff_display_label", "recommended_staff_display_label"])
def test_workbench_staff_labels_are_separate_from_historical_summary_and_participate_in_etag(
    field: str,
) -> None:
    row = {**_row(), "staff_display_label": "A002 歷史月嫂"}
    request = OrderSummaryQueryRequest(page_size=10, after_case_no=None)
    first = _service((row,)).query(request)
    staff_label = "A010 目前月嫂、A020 接班月嫂"
    changed = _service(({**row, field: staff_label},)).query(request)

    assert getattr(first.items[0], field) is None
    assert changed.items[0].staff_display_label == first.items[0].staff_display_label
    assert getattr(changed.items[0], field) == staff_label
    assert changed.etag != first.etag


@pytest.mark.parametrize("case_nos", [(), (" ",), ("same", "same"), ("case",) * 101])
def test_summary_rejects_invalid_or_unbounded_case_nos(case_nos: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="case_no"):
        OrderSummaryQueryRequest(20, None, case_nos=case_nos)


def test_summary_preserves_completed_row_for_requested_case() -> None:
    captured = {}
    row = {**_row("CASE-DUE"), "order_status": "訂單完成", "scheduled_staff_display_label": "A003 王月嫂"}
    service = OrderSummaryQueryService(
        SimpleNamespace(fetch_page=lambda **arguments: captured.update(arguments) or (row,))
    )
    page = service.query(OrderSummaryQueryRequest(1, None, case_nos=("CASE-DUE",)))
    assert captured["case_nos"] == ("CASE-DUE",)
    assert captured["lifecycle_scope"] is OrderLifecycleScope.ALL
    assert page.items[0].order_status == "訂單完成"
    assert page.items[0].scheduled_staff_display_label == "A003 王月嫂"
    assert page.next_cursor is None


def test_summary_rejects_result_outside_requested_case_numbers() -> None:
    with pytest.raises(OrderSummaryContractError, match="unrequested case number"):
        _service((_row("CASE-OTHER"),)).query(OrderSummaryQueryRequest(1, None, case_nos=("CASE-DUE",)))


def test_mysql_summary_binds_exact_case_numbers_in_one_query() -> None:
    from infrastructure.mysql.order_summary_query_repository import MySqlOrderSummaryQueryRepository

    captured = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            captured.append((sql, params))

        def fetchall(self):
            return ()

    repo = MySqlOrderSummaryQueryRepository(SimpleNamespace(cursor=Cursor))
    repo.fetch_page(after_case_no=None, page_size=2, query_text=None, case_nos=("CASE-1", "CASE-2"))
    sql, params = captured[0]
    assert len(captured) == 1
    assert "AND o.case_no IN (%s, %s)" in sql
    assert params[-3:] == ("CASE-1", "CASE-2", 3)
    assert "CASE-1" not in sql


def test_summaries_route_deserializes_exact_case_numbers_and_rejects_invalid() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.order_summary import OrderSummaryApplication, get_order_summary_application
    from api.routes.orders import router

    captured = []
    row = {**_row("CASE-DUE"), "order_status": "訂單完成"}

    def fetch(**arguments):
        captured.append(arguments)
        return (row,)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: None
    app.dependency_overrides[get_order_summary_application] = lambda: OrderSummaryApplication(
        OrderSummaryQueryService(SimpleNamespace(fetch_page=fetch))
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/orders/summaries", params={"case_nos": '["CASE-DUE"]'})
        assert response.status_code == 200
        assert [item["case_no"] for item in response.json()["data"]["items"]] == ["CASE-DUE"]
        assert captured[0]["case_nos"] == ("CASE-DUE",)
        for invalid in ('[]', '[1]', '{"case_no":"CASE-DUE"}'):
            rejected = client.get("/api/v1/orders/summaries", params={"case_nos": invalid})
            assert rejected.status_code == 422
        assert len(captured) == 1
