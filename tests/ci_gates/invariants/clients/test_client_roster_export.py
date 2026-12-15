"""Roster export contract, spec 33 §4.1, with no real personal records."""

from dataclasses import fields
from datetime import date, datetime
from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.dependencies.admin_auth import require_registry_reader
from api.dependencies.client_registry import get_client_registry_roster_export_application
from api.routes.client_registry import router
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_profile.order_accounting_export import OrderAccountingExportQuery, OrderAccountingExportRow
from subsystems.client_profile.roster_export import ClientRosterExportApplication, build_client_roster_workbook

ROOT = "/api/v1/admin/registries/clients/export"


def order(case_no: str) -> OrderAccountingExportRow:
    data = dict.fromkeys(field.name for field in fields(OrderAccountingExportRow))
    return OrderAccountingExportRow(**{
        **data, "case_no": case_no, "name": "=synthetic", "imported_virtual_accounts": ("0000123",),
        "built_in_virtual_account": "0000456", "customer_payable_total_ntd": 120,
    })


def test_workbook_orders_personal_rows_by_unfiltered_accounting_rows():
    rows = {
        "001": {"name": "=synthetic", "phone": "00100000", "tel": "00200000", "ext": "03",
                "refund_bank_code": "0080001", "refund_account_no": "00000001234", "zip_code": "030",
                "birth_date": date(2000, 9, 11), "created_at": datetime(2021, 1, 2, 3, 4, 5),
                "address": "+synthetic", "notes": "-synthetic", "admin_notes": "@synthetic"},
        "002": {"name": "Person 2"},
    }
    content = build_client_roster_workbook((order("002"), order("001")), rows, today=date(2026, 9, 10))
    book = load_workbook(BytesIO(content))
    assert book.sheetnames == ["個人資料", "訂單資訊"]
    personal, accounting = book.worksheets
    assert personal.max_column == 31
    assert accounting.max_column == 38
    assert [personal[f"A{i}"].value for i in (2, 3)] == [accounting[f"B{i}"].value for i in (2, 3)] == ["002", "001"]
    assert personal["G2"].value is None
    assert personal["G3"].value == 25
    for cell, value in {"A3": "001", "H3": "00100000", "I3": "00200000", "J3": "03",
                        "L3": "030", "AA3": "0080001", "AB3": "00000001234"}.items():
        assert (personal[cell].value, personal[cell].number_format) == (value, "@")
    for cell in ("B3", "O3", "AD3", "AE3"):
        assert personal[cell].data_type == "s"
    assert accounting["C3"].data_type == "s"
    assert accounting["J3"].value == "0000123"
    assert accounting["J3"].number_format == "@"
    assert accounting["R3"].value == 120
    assert personal["F3"].number_format == "yyyy-mm-dd"
    assert personal["AC3"].number_format == "yyyy-mm-dd hh:mm:ss"
    assert personal.freeze_panes == accounting.freeze_panes == "A2"
    assert personal.auto_filter.ref == "A1:AE3"


def test_route_permission_no_store_and_never_filters_exports():
    class Repository:
        def query_order_accounting_rows(self, selection):
            assert selection == OrderAccountingExportQuery()
            return order("001"), order("002")

        def query_roster_personal_rows(self):
            return {"001": {"name": "Synthetic A"}, "002": {"name": "Synthetic B"}}

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_client_registry_roster_export_application] = lambda: ClientRosterExportApplication(Repository())
    with TestClient(app) as client:
        denied = client.get(f"{ROOT}/roster")
        assert denied.status_code in {401, 403}
        app.dependency_overrides[require_registry_reader] = lambda: AdminPrincipal(9, "fixture", "Fixture", "system_admin")
        response = client.get(f"{ROOT}/roster", params={"query": "not-these-two", "limit": 1})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"] == 'attachment; filename="client-roster.xlsx"'
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        book = load_workbook(BytesIO(response.content))
        assert [(sheet.title, sheet.max_row) for sheet in book] == [("個人資料", 3), ("訂單資訊", 3)]
        assert client.get(f"{ROOT}/order-accounting").status_code == 404
        assert client.get(f"{ROOT}/case-inspection").status_code == 404


def test_export_dependency_reads_both_sheets_in_a_single_read_only_snapshot(monkeypatch):
    from api.dependencies import client_registry
    from unittest.mock import MagicMock

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(client_registry, "get_connection", lambda: connection)
    generator = client_registry.get_client_registry_roster_export_application()
    try:
        assert isinstance(next(generator), ClientRosterExportApplication)
        assert [entry.args[0] for entry in cursor.execute.call_args_list] == [
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
            "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        ]
    finally:
        generator.close()
    connection.close.assert_called_once_with()
