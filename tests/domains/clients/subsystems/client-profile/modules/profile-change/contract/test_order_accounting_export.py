"""Client registry order-accounting workbook contract."""

from datetime import date
from io import BytesIO

from fastapi import Request
from openpyxl import load_workbook
import pytest


@pytest.fixture(autouse=True)
def subsidy_amount_source(monkeypatch):
    from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate
    monkeypatch.setattr('infrastructure.mysql.government_subsidy_period_repository.query_case_subsidy_amount',
        lambda *_args,**_kwargs:SubsidyReceivableEstimate(36000,None))

from api.routes.client_registry import export_client_registry_order_accounting
from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_profile.order_accounting_export import (
    ClientRegistryOrderAccountingExportApplication,
    HEADERS,
    OrderAccountingExportQuery,
    OrderAccountingExportRow,
    XLSX_MEDIA_TYPE,
)


def _row() -> OrderAccountingExportRow:
    return OrderAccountingExportRow(
        seq_num=7,
        case_no="00115000001",
        name="王小明",
        identity_status="一般市民",
        service_time="09:00-17:00 8小時",
        due_month="2026/10",
        hcm_service_start_date="2026/10/01",
        multi_birth_count="雙胞胎",
        order_status="訂單成立",
        imported_virtual_accounts=("009978160011500001", "009978160011500009"),
        built_in_virtual_account="99781699115001",
        service_days=26,
        service_hours_per_day=8,
        service_hours=208,
        requires_cooking=False,
        floor_fee_ntd=1200,
        service_unit_price_ntd=450,
        customer_payable_total_ntd=93600,
        deposit_amount_ntd=18000,
        first_payment_amount_ntd=75600,
        second_payment_amount_ntd=0,
        received_total_ntd=18000,
        customer_balance_ntd=75600,
        subsidy_return_amount_ntd=36000,
        subsidy_amount_ntd=36000,
        planned_start_date=date(2026, 10, 1),
        planned_end_date=date(2026, 10, 31),
        actual_start_date=None,
        actual_end_date=None,
        deposit_due_date=date(2026, 9, 20),
        first_payment_due_date=date(2026, 10, 1),
        second_payment_due_date=date(2026, 10, 31),
        deposit_settled_on=date(2026, 9, 18),
        subsidy_return_due_date=date(2026, 12, 15),
        subsidy_return_status="open",
        staff_payment_due_date=date(2026, 11, 10),
        claim_application_year=None,
        claim_application_month=None,
    )


class _Repository:
    selection = None

    def query_order_accounting_rows(self, selection):
        self.selection = selection
        return (_row(),)


class _Cursor:
    def __init__(self, rows, imported_rows=()):
        self.rows = rows
        self.imported_rows = imported_rows
        self.current = None
        self.statement = None
        self.parameters = None
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, parameters):
        self.statement = " ".join(statement.split())
        self.parameters = parameters
        self.statements.append((self.statement, parameters))
        self.current = self.imported_rows if "client_legacy_virtual_accounts" in statement else self.rows

    def fetchall(self):
        return self.current


class _Connection:
    def __init__(self, rows, imported_rows=()):
        self.cursor_instance = _Cursor(rows, imported_rows)

    def cursor(self):
        return self.cursor_instance


def test_export_keeps_fixed_hcm_columns_and_native_excel_value_types():
    repository = _Repository()
    content = ClientRegistryOrderAccountingExportApplication(repository).export(
        OrderAccountingExportQuery(
            query=" 王 ",
            multi_birth_count="雙胞胎",
            order_status="訂單成立",
            requires_cooking=False,
            sort_by="service_days",
            sort_order="desc",
        )
    )

    assert repository.selection == OrderAccountingExportQuery(
        query="王",
        multi_birth_count="雙胞胎",
        order_status="訂單成立",
        requires_cooking=False,
        sort_by="service_days",
        sort_order="desc",
    )
    worksheet = load_workbook(BytesIO(content))["訂單帳務"]
    assert tuple(cell.value for cell in worksheet[1]) == HEADERS
    assert tuple(cell.value for cell in worksheet[1][:8]) == (
        "項次", "案件編號", "姓名", "身分資格", "服務時間",
        "預產期／預計服務開始月份", "預計服務日期", "胎數",
    )
    assert worksheet["B2"].value == "00115000001"
    assert worksheet["B2"].number_format == "@"
    assert worksheet["H2"].value == "雙胞胎"
    assert worksheet["J2"].value == "009978160011500001\n009978160011500009"
    assert worksheet["J2"].number_format == "@"
    assert worksheet["K2"].value == "99781699115001"
    assert worksheet["K2"].number_format == "@"
    assert worksheet["O2"].value == "否"
    assert worksheet["R2"].value == 93600
    assert worksheet["R2"].data_type == "n"
    assert worksheet["X2"].value == 36000
    assert worksheet["Y2"].value.date() == date(2026, 10, 1)
    assert worksheet["AG2"].value.date() == date(2026, 12, 15)
    assert worksheet["AI2"].value.date() == date(2026, 11, 10)
    assert worksheet.auto_filter.ref == "A1:AL2"
    assert worksheet.freeze_panes == "A2"


def test_export_route_returns_authenticated_xlsx_download():
    response = export_client_registry_order_accounting(
        request=Request({"type": "http"}),
        query=None,
        multi_birth_count=None,
        order_status=None,
        requires_cooking=None,
        sort_by=None,
        sort_order=None,
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryOrderAccountingExportApplication(_Repository()),
    )

    assert response.media_type == XLSX_MEDIA_TYPE
    assert response.headers["content-disposition"] == 'attachment; filename="client-order-accounting.xlsx"'
    assert bytes(response.body).startswith(b"PK")


def test_mysql_export_uses_one_unbounded_base_join_and_current_finance_projection(monkeypatch):
    connection = _Connection(({
        "seq_num": 7,
        "case_no": "115000001",
        "name": "王小明",
        "identity_status": "一般市民",
        "service_time": "09:00-17:00 8小時",
        "due_month": "2026/10",
        "service_start_date": "2026/10/01",
        "multi_birth_count": "雙胞胎",
        "order_status": "訂單成立",
        "service_days": 26,
        "service_hours_per_day": 8,
        "requires_cooking": False,
        "floor_fee": 0,
        "planned_start_date": date(2026, 10, 1),
        "planned_end_date": date(2026, 10, 31),
        "actual_start_date": None,
        "actual_end_date": None,
        "staff_payment_due_date": None,
        "deposit_due_date": date(2026, 9, 20),
        "first_payment_due_date": date(2026, 10, 1),
        "second_payment_due_date": date(2026, 10, 31),
        "deposit_settled_on": date(2026, 9, 18),
    },), (
        {"case_no": "115000001", "virtual_account": "009978160011500001"},
        {"case_no": "115000001", "virtual_account": "009978160011500009"},
    ))
    finance = {
        "service_hours": 208,
        "service_unit_price_ntd": 450,
        "customer_payable_total_ntd": 93600,
        "deposit_amount_ntd": 18000,
        "first_payment_amount_ntd": 75600,
        "second_payment_amount_ntd": 0,
        "received_total_ntd": 18000,
        "customer_balance_ntd": 75600,
        "subsidy_return_amount_ntd": None,
        "subsidy_return_due_date": None,
        "subsidy_return_status": None,
    }
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository._finance_values",
        lambda _connection, case_no: ("ready", None, finance) if case_no == "115000001" else None,
    )

    rows = MySqlClientRegistryQueryRepository(
        connection,
        subsidy_projection_loader=lambda case_nos, _connection: {
                "115000001": {
                    "市府訂單號碼": "115000001",
                "補助款金額": 36000,
                "服務結束": date(2026, 10, 31),
            }
        },
    ).query_order_accounting_rows(
        OrderAccountingExportQuery(
            query="王",
            multi_birth_count="雙胞胎",
            order_status="訂單成立",
            requires_cooking=False,
            sort_by="service_days",
            sort_order="desc",
        )
    )

    statement, parameters = connection.cursor_instance.statements[0]
    assert "FROM orders o JOIN clients c ON c.id=o.client_id" in statement
    assert "LEFT JOIN client_payment_terms terms" in statement
    assert "LEFT JOIN client_deposit_settlement_projection deposit_projection" in statement
    assert "client_obligations" not in statement
    assert "staff_obligations" not in statement
    assert "o.staff_payment_due_date" in statement
    assert " LIMIT " not in statement
    assert "ORDER BY o.service_days DESC, o.case_no ASC" in statement
    assert parameters == ("%王%", "雙胞胎", "訂單成立", False)
    imported_statement, imported_parameters = connection.cursor_instance.statements[1]
    assert "FROM client_legacy_virtual_accounts" in imported_statement
    assert imported_parameters == ("115000001",)
    assert len(rows) == 1
    assert rows[0].imported_virtual_accounts == (
        "009978160011500001", "009978160011500009",
    )
    assert rows[0].built_in_virtual_account is None
    assert rows[0].multi_birth_count == "雙胞胎"
    assert rows[0].customer_payable_total_ntd == 93600
    assert rows[0].subsidy_amount_ntd == 36000
    assert rows[0].subsidy_return_amount_ntd is None
    assert rows[0].subsidy_return_due_date is None
    assert rows[0].subsidy_return_status is None
    assert rows[0].staff_payment_due_date is None
    assert rows[0].estimated_staff_payment_due_date == date(2026, 11, 15)
    assert (rows[0].claim_application_year, rows[0].claim_application_month) == (2027, 1)


def test_subsidized_citizen_over_120_hours_with_float_hours_per_day_computes_without_type_error():
    from datetime import timedelta
    from domains.client_finance.obligation_planning import (
        ClientChargeDay,
        ClientFinanceTermsFacts,
        ClientPaymentTerms,
        build_client_finance_terms_candidate,
    )
    from shared_kernel.money import MoneyNTD

    start = date(2026, 10, 1)
    facts = ClientFinanceTermsFacts(
        case_no="115000099",
        account_version=1,
        service_hours_per_day=7.5,
        floor_fee=MoneyNTD(0),
        charge_days=tuple(
            ClientChargeDay(service_date=start + timedelta(days=offset), is_double_pay=False)
            for offset in range(20)
        ),
        payment_terms=ClientPaymentTerms(
            deposit_service_days=1,
            client_hourly_rate=MoneyNTD(400),
            deposit_due_date=date(2026, 9, 20),
            first_payment_due_date=date(2026, 10, 1),
            second_payment_due_date=date(2026, 10, 31),
        ),
        existing_obligations=(),
        identity_status="補助市民",
    )

    candidate = build_client_finance_terms_candidate(facts, "client-registry:115000099")
    assert sum(plan.amount.amount for plan in candidate.stage_plans) == 12000


def test_mysql_export_isolates_incomplete_subsidy_cases_and_handles_indigenous_and_cancelled_zero_payable(monkeypatch):
    def base_row(case_no: str, identity_status: str, order_status: str) -> dict[str, object]:
        return {
            "seq_num": 1,
            "case_no": case_no,
            "name": "測試客戶",
            "identity_status": identity_status,
            "service_time": "09:00-17:00 8小時",
            "due_month": "2026/10",
            "service_start_date": "2026/10/01",
            "multi_birth_count": "單胞胎",
            "order_status": order_status,
            "service_days": 10,
            "service_hours_per_day": 8,
            "requires_cooking": False,
            "floor_fee": 0,
            "planned_start_date": date(2026, 10, 1),
            "planned_end_date": date(2026, 10, 10),
            "actual_start_date": None,
            "actual_end_date": None,
            "staff_payment_due_date": None,
            "deposit_due_date": date(2026, 9, 20),
            "first_payment_due_date": date(2026, 10, 1),
            "second_payment_due_date": date(2026, 10, 10),
            "deposit_settled_on": None,
        }

    connection = _Connection((
        base_row("115000001", "原住民", "服務完成"),
        base_row("115000002", "一般市民", "訂單取消"),
        base_row("115000003", "補助市民", "成立後未服務"),
    ))
    zero_finance = {
        "service_hours": 80,
        "service_unit_price_ntd": 450,
        "customer_payable_total_ntd": 0,
        "deposit_amount_ntd": 0,
        "first_payment_amount_ntd": 0,
        "second_payment_amount_ntd": 0,
        "received_total_ntd": 0,
        "customer_balance_ntd": 0,
        "subsidy_return_amount_ntd": None,
        "subsidy_return_due_date": None,
        "subsidy_return_status": None,
    }
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository._finance_values",
        lambda _connection, _case_no: ("ready", None, zero_finance),
    )

    def loader(case_nos, _connection):
        if "115000002" in case_nos:
            raise ValueError("pricing_policy_source_missing")
        return {
            case_no: {"市府訂單號碼": case_no, "服務結束": date(2026, 10, 10)}
            for case_no in case_nos
        }

    rows = MySqlClientRegistryQueryRepository(
        connection,
        subsidy_projection_loader=loader,
    ).query_order_accounting_rows(OrderAccountingExportQuery())

    by_case = {row.case_no: row for row in rows}
    assert set(by_case) == {"115000001", "115000002", "115000003"}
    assert by_case["115000001"].estimated_staff_payment_due_date == date(2026, 12, 15)
    assert by_case["115000002"].estimated_staff_payment_due_date is None
    assert by_case["115000003"].estimated_staff_payment_due_date is None


def test_order_accounting_workbook_forces_string_data_type_on_formula_prefix_text():
    from dataclasses import replace
    from subsystems.client_profile.order_accounting_export import build_order_accounting_workbook

    row = replace(_row(), case_no="=CASE1", name="=SUM(A1:A2)")
    content = build_order_accounting_workbook((row,))
    worksheet = load_workbook(BytesIO(content))["訂單帳務"]
    assert worksheet["B2"].value == "=CASE1"
    assert worksheet["B2"].data_type == "s"
    assert worksheet["C2"].value == "=SUM(A1:A2)"
    assert worksheet["C2"].data_type == "s"


def test_registry_export_routes_distinguish_input_422_from_repository_500():
    from fastapi import Request, FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import require_registry_reader
    from api.dependencies.client_registry import (
        get_client_registry_case_inspection_export_application,
        get_client_registry_order_accounting_export_application,
    )
    from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
    from api.routes import client_registry

    class _FailingOrderRepo:
        def query_order_accounting_rows(self, _selection):
            raise ValueError("zero client payable requires a full subsidy order")

    class _FailingInspectionRepo:
        def query_case_inspection(self, _selection):
            raise ValueError("pricing_policy_source_missing")

    from subsystems.client_profile.case_inspection_export import (
        ClientRegistryCaseInspectionExportApplication,
    )

    app = FastAPI()
    app.include_router(client_registry.router)
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    app.dependency_overrides[require_registry_reader] = lambda: AdminPrincipal(
        9, "registry-reader", "Registry Reader", "system_admin"
    )
    app.dependency_overrides[get_client_registry_order_accounting_export_application] = (
        lambda: ClientRegistryOrderAccountingExportApplication(_FailingOrderRepo())
    )
    app.dependency_overrides[get_client_registry_case_inspection_export_application] = (
        lambda: ClientRegistryCaseInspectionExportApplication(_FailingInspectionRepo())
    )
    client = TestClient(app)

    bad_filter = client.get(
        "/api/v1/admin/registries/clients/export/order-accounting",
        params={"column_filters": "not-json"},
    )
    assert bad_filter.status_code == 422
    assert bad_filter.json()["detail"]["error"]["code"] == "client_registry_column_filters_invalid"

    repo_fail_order = client.get("/api/v1/admin/registries/clients/export/order-accounting")
    assert repo_fail_order.status_code == 500
    assert (
        repo_fail_order.json()["detail"]["error"]["code"]
        == "client_registry_order_accounting_export_internal_error"
    )

    bad_inspection_filter = client.get(
        "/api/v1/admin/registries/clients/export/case-inspection",
        params={"column_filters": "not-json"},
    )
    assert bad_inspection_filter.status_code == 422
    assert bad_inspection_filter.json()["detail"]["error"]["code"] == "client_registry_column_filters_invalid"

    repo_fail_inspection = client.get("/api/v1/admin/registries/clients/export/case-inspection")
    assert repo_fail_inspection.status_code == 500
    assert (
        repo_fail_inspection.json()["detail"]["error"]["code"]
        == "client_registry_case_inspection_export_internal_error"
    )
