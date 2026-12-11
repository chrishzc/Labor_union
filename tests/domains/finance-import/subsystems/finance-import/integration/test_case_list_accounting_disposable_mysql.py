"""Verify case-list degradation using a private, freshly bootstrapped MySQL schema."""

import os
import runpy
from collections.abc import Iterator
from datetime import date
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from api.dependencies.orders_stage_projection import (
    build_orders_stage_projection_application,
)
from infrastructure.mysql import pricing_configuration_repository
from infrastructure.mysql.case_list_accounting_repository import (
    query_case_list_accounting_batch,
)
from infrastructure.mysql.order_summary_query_repository import (
    MySqlOrderSummaryQueryRepository,
)
from subsystems.finance_import.case_list_query import (
    CaseListFilter,
    query_finance_case_list_page,
)
from subsystems.orders.summary_query import OrderSummaryQueryService

pytestmark = pytest.mark.skipif(os.getenv("CASE_LIST_ACCOUNTING_MYSQL") != "1", reason="requires isolated localhost MySQL")
_scenarios = runpy.run_path(
    str(Path(__file__).resolve().parents[4] / "orders/subsystems/orders/integration/historical_accounting_scenarios.py"),
)


@pytest.fixture(scope="module")
def database() -> Iterator[Any]:
    with _scenarios["scenario_database"]() as connection:
        yield connection


@pytest.mark.parametrize(("number", "fault"), [
    ("115980731", "coverage"),
    ("115980732", "marker"),
    ("115980733", "pricing"),
    ("115980734", "legacy_evidence"),
])
def test_case_list_keeps_case_when_accounting_needs_review(database, monkeypatch, caplog, number, fault):
    # The normal fixture includes real customer receipts and staff payouts.
    original = _scenarios["create_historical_scenario"](database, number, legacy_identity=True)
    initial_cash = _scenarios["cash_snapshot"](database, original)
    assert initial_cash["client_cash"] and initial_cash["staff_cash"]
    with database.cursor() as cursor:
        if fault == "coverage":
            key = f"subsidy-coverage:v1:{sha256(number.encode()).hexdigest()}:875:apply"
            cursor.execute(
                "INSERT INTO client_finance_apply_receipts "
                "(case_no,idempotency_key,command_fingerprint,preview_fingerprint,resulting_account_version,result_snapshot) "
                "VALUES(%s,%s,%s,%s,2,'{}')", (number, key, "1" * 64, "2" * 64),
            )
        elif fault == "marker":
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers"
                "(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) "
                "VALUES(%s,'synthetic old marker','synthetic','{}',%s,'{}')",
                (number, number + "-marker"),
            )
        elif fault == "pricing":
            def missing_pricing(*_args, **_kwargs):
                raise LookupError("synthetic_case_list_pricing_error")

            monkeypatch.setattr(pricing_configuration_repository, "_historical_pricing_total", missing_pricing)
    database.commit()

    with database.cursor() as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
    try:
        source = query_case_list_accounting_batch(database, {number: "歷史訂單－服務完成"})[number]
        assert source is not None
        accounting = source.accounting
        assert not accounting.historical_marked
        if fault != "legacy_evidence":
            assert not accounting.ongoing_completed
            assert accounting.accounting_pending_reasons
            assert number in caplog.text
            if fault in {"coverage", "pricing"}:
                assert accounting.case_total_ntd is None
            if fault == "coverage":
                assert accounting.collection_progress is None
        else:
            assert accounting.collection_progress is not None
            assert accounting.case_total_ntd == 72000
        page = query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database)).query,
            build_orders_stage_projection_application(database).query,
            partial(query_case_list_accounting_batch, database),
            CaseListFilter("ongoing", None, "all", date(2026, 12, 8)),
            query_text=number, after_case_no=None, page_size=20,
        )
        assert page.total_count == 1
        (entry,) = page.items
        assert entry.order.case_no == number
        assert entry.accounting == accounting
        assert entry.accounting_read_failed is (fault != "legacy_evidence")
        assert page.unresolved_accounting_count == int(fault != "legacy_evidence")
        assert _scenarios["cash_snapshot"](database, original) == initial_cash
    finally:
        database.rollback()


def test_first_ongoing_page_identifies_accounting_anomaly_on_second_page(database):
    first_case, failed_case = "115980741", "115980742"
    for number in (first_case, failed_case):
        _scenarios["create_historical_scenario"](database, number, legacy_identity=True)

    with database.cursor() as cursor:
        cursor.execute(
            "INSERT INTO finance_case_accounting_markers"
            "(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) "
            "VALUES(%s,'synthetic old marker','synthetic','{}',%s,'{}')",
            (failed_case, failed_case + "-marker"),
        )
    database.commit()

    filters = CaseListFilter("ongoing", None, "all", date(2026, 12, 8))

    def read_page(after_case_no):
        return query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database)).query,
            build_orders_stage_projection_application(database).query,
            partial(query_case_list_accounting_batch, database),
            filters, query_text="11598074", after_case_no=after_case_no, page_size=1,
        )

    with database.cursor() as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
    try:
        first = read_page(None)
        assert first.total_count == 2
        assert first.next_cursor == first_case
        assert tuple(entry.order.case_no for entry in first.items) == (first_case,)
        assert not first.items[0].accounting_read_failed
        assert first.unresolved_accounting_count == 1
        assert first.unresolved_accounting_case_nos == (failed_case,)

        second = read_page(first.next_cursor)
        assert tuple(entry.order.case_no for entry in second.items) == (failed_case,)
        assert second.items[0].accounting_read_failed
        assert second.unresolved_accounting_case_nos == (failed_case,)
    finally:
        database.rollback()
