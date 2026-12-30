"""Contract tests for full-database client-roster XLSX export."""

from __future__ import annotations

from dataclasses import fields
from datetime import date, datetime
from io import BytesIO
import json
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest

from api.dependencies.admin_auth import require_admin
from api.dependencies.client_registry import get_client_registry_roster_export_application
from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes.client_registry import router
from infrastructure.mysql import client_registry_query_repository as adapter
from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_profile.client_roster_export import (
    ClientPersonalInfoExportRow,
    ClientRegistryRosterExportApplication,
    ClientRosterExportData,
    PERSONAL_INFO_HEADERS,
    XLSX_MEDIA_TYPE,
    build_client_roster_workbook,
    calculate_age,
)
from subsystems.client_profile.order_accounting_export import (
    HEADERS as ORDER_HEADERS,
    OrderAccountingExportRow,
)


def _order_row(case_no: str, name: str | None = "王小明") -> OrderAccountingExportRow:
    values = {field.name: None for field in fields(OrderAccountingExportRow)}
    values.update(
        seq_num=1,
        case_no=case_no,
        name=name,
        identity_status="一般市民",
        order_status="服務中",
        imported_virtual_accounts=("009978160011500001",),
        built_in_virtual_account="99781699115001",
        service_days=26,
        service_hours_per_day=8,
        service_hours=208,
        requires_cooking=True,
        customer_payable_total_ntd=93600,
        planned_start_date=date(2026, 10, 1),
    )
    return OrderAccountingExportRow(**values)


def _personal_row(case_no: str, **overrides) -> ClientPersonalInfoExportRow:
    defaults = dict(
        case_no=case_no,
        name="王小明",
        order_status="服務中",
        assigned_staff_names=("林月嫂", "陳月嫂"),
        gender="女",
        birth_date=date(1990, 6, 15),
        phone="0912345678",
        tel="035551234",
        ext="007",
        email="client@example.test",
        zip_code="300",
        city="新竹市",
        district="東區",
        address="光復路一段 1 號",
        identity_status="一般市民",
        residence_type="電梯大樓",
        delivery_type="自然產",
        multi_birth_count="單胞胎",
        baby_info="男寶",
        due_month="2026/10",
        service_start_date="2026/10/01",
        desired_service_days=26,
        service_time="09:00-17:00 8小時",
        service_type="週休2日",
        requires_cooking=True,
        refund_bank_code="0120034",
        refund_account_no="000123456789",
        created_at=datetime(2026, 9, 1, 10, 30, 0),
        notes="不要加酒",
        admin_notes="行政確認",
    )
    defaults.update(overrides)
    return ClientPersonalInfoExportRow(**defaults)


class _Cursor:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement: str, parameters=()):
        self._result = self._connection.execute(statement.replace("%s", "?"), parameters)

    def fetchall(self):
        return tuple(dict(row) for row in self._result.fetchall())

    def fetchone(self):
        row = self._result.fetchone()
        return dict(row) if row is not None else None


class _Connection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def cursor(self):
        return _Cursor(self._connection)


def test_calculate_age_taipei_boundary():
    as_of = date(2026, 6, 15)
    assert calculate_age(date(1990, 6, 14), as_of) == 36
    assert calculate_age(date(1990, 6, 15), as_of) == 36
    assert calculate_age(date(1990, 6, 16), as_of) == 35
    assert calculate_age(None, as_of) is None


def test_workbook_structure_headers_formats_and_formula_guard():
    data = ClientRosterExportData(
        personal_rows=(
            _personal_row(
                "00115000001",
                name="=1+1",
                address="+CMD",
                notes="-1+1",
                admin_notes="@SUM(A1)",
            ),
            _personal_row("00115000002", birth_date=None, requires_cooking=False, assigned_staff_names=()),
        ),
        order_accounting_rows=(
            _order_row("00115000001", name="=1+1"),
            _order_row("00115000002", name="李小華"),
        ),
    )
    content = build_client_roster_workbook(data, as_of=date(2026, 6, 15))
    wb = load_workbook(BytesIO(content))

    assert wb.sheetnames == ["個人資料", "訂單資訊"]
    personal = wb["個人資料"]
    order_info = wb["訂單資訊"]
    assert tuple(cell.value for cell in personal[1]) == PERSONAL_INFO_HEADERS
    assert len(PERSONAL_INFO_HEADERS) == 32
    assert PERSONAL_INFO_HEADERS[-1] == "身分證字號"
    assert personal["AF2"].number_format == "@"
    assert personal["AF3"].value is None
    assert tuple(cell.value for cell in order_info[1]) == ORDER_HEADERS
    assert len(ORDER_HEADERS) == 38

    personal_cases = [personal.cell(row=r, column=1).value for r in range(2, personal.max_row + 1)]
    order_cases = [order_info.cell(row=r, column=2).value for r in range(2, order_info.max_row + 1)]
    assert personal_cases == order_cases == ["00115000001", "00115000002"]

    assert personal["B2"].value == "=1+1"
    assert personal["B2"].data_type == "s"
    assert personal["D2"].value == "林月嫂、陳月嫂"
    assert personal["F2"].value.date() == date(1990, 6, 15)
    assert personal["F2"].number_format == "yyyy-mm-dd"
    assert personal["G2"].value == 36
    assert personal["G2"].data_type == "n"
    assert personal["G3"].value is None
    assert personal["Z2"].value == "是"
    assert personal["Z3"].value == "否"
    assert personal["AA2"].value == "0120034"
    assert personal["AB2"].value == "000123456789"
    assert personal["AC2"].number_format == "yyyy-mm-dd hh:mm:ss"

    for col in (1, 8, 9, 10, 12, 27, 28):
        assert personal.cell(row=2, column=col).number_format == "@"

    for sheet in (personal, order_info):
        assert sheet.freeze_panes
        assert sheet.auto_filter.ref
        assert not any(cell.data_type == "f" for row in sheet for cell in row)


def test_sqlite_repository_enforces_single_beclass_binding_unmasked_pii_and_staff_join(monkeypatch):
    sqlite_conn = sqlite3.connect(":memory:")
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_conn.executescript(
        """
        CREATE TABLE clients(
            id INTEGER PRIMARY KEY, seq_num INTEGER, case_no TEXT, created_at TEXT,
            name TEXT, gender TEXT, phone TEXT, email TEXT, city TEXT, district TEXT, address TEXT,
            identity_status TEXT, service_time TEXT, due_month TEXT, service_start_date TEXT,
            notes TEXT, service_days INTEGER, residence_type TEXT, delivery_type TEXT,
            service_type TEXT, baby_info TEXT, admin_notes TEXT
        );
        CREATE TABLE orders(
            case_no TEXT PRIMARY KEY, client_id INTEGER, status TEXT,
            service_days INTEGER, service_hours_per_day REAL, requires_cooking INTEGER,
            floor_fee REAL, start_date TEXT, end_date TEXT, actual_start_date TEXT,
            actual_end_date TEXT, staff_payment_due_date TEXT
        );
        CREATE TABLE staff(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE scheduling_aggregates(
            case_no TEXT PRIMARY KEY, effective_generation_id INTEGER
        );
        CREATE TABLE case_staff_assignments(
            id INTEGER PRIMARY KEY, case_no TEXT, generation_id INTEGER, staff_id INTEGER,
            assignment_sequence INTEGER, status TEXT
        );
        CREATE TABLE historical_order_adoption_receipts(
            id INTEGER PRIMARY KEY, case_no TEXT, outcome TEXT
        );
        CREATE TABLE historical_order_pairing_evidence(
            id INTEGER PRIMARY KEY, receipt_id INTEGER, staff_id INTEGER,
            caregiver_ordinal INTEGER, resolution TEXT
        );
        CREATE TABLE beclass_records(
            id INTEGER PRIMARY KEY, bound_case_no TEXT, name TEXT, email TEXT,
            birth_date TEXT, phone TEXT, tel TEXT, ext TEXT, city TEXT, zip_code TEXT,
            address TEXT, refund_bank_code TEXT, refund_account_no TEXT,
            survey_details TEXT, admin_notes TEXT
        );
        CREATE TABLE beclass_record_correction_states(
            beclass_record_id INTEGER PRIMARY KEY, effective_values_json TEXT
        );
        """
    )

    sqlite_conn.executemany(
        "INSERT INTO clients VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, 1, "CASE-1", "2026-09-01 08:00:00", "單綁王", "女", "0911111111", "a@test", "新竹市", "東區", "中華路1號",
             "一般市民", "09:00-17:00", "2026/10", "2026/10/01", "備註A", 20, "電梯大樓", "自然產", "週休2日", "女寶", "主檔註記"),
            (2, 2, "CASE-2", "2026-09-02 09:00:00", "未綁李", "女", "0922222222", "b@test", "新竹縣", None, "縣政路2號",
             "補助市民", "09:00-17:00", "2026/11", "2026/11/01", None, 15, "透天", "剖腹產", "連續服務", "男寶", None),
            (3, 3, "CASE-3", "2026-09-03 10:00:00", "重複陳", "女", "0933333333", "c@test", "新竹市", "北區", "北大路3號",
             "一般市民", "09:00-17:00", "2026/12", "2026/12/01", None, 26, "公寓", "自然產", "週休2日", "雙寶", None),
            (4, 4, "CASE-4", "2026-09-04 10:00:00", "歷史林", "女", "0944444444", "d@test", "新竹市", "香山", "中華路4號",
             "一般市民", "09:00-17:00", "2025/05", "2025/05/01", None, 26, "透天", "自然產", "週休2日", "男寶", None),
        ],
    )
    sqlite_conn.executemany(
        "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("CASE-1", 1, "服務中", 20, 8, 1, 0, "2026-10-01", "2026-10-25", None, None, None),
            ("CASE-2", 2, "訂單成立", 15, 8, 0, 0, "2026-11-01", "2026-11-18", None, None, None),
            ("CASE-3", 3, "訂單成立", 26, 8, 1, 0, "2026-12-01", "2026-12-30", None, None, None),
            ("CASE-4", 4, "歷史訂單－服務完成", 26, 8, 1, 0, "2025-05-01", "2025-05-30", None, None, None),
        ],
    )
    sqlite_conn.executemany(
        "INSERT INTO staff VALUES (?,?)",
        [(10, "月嫂甲"), (11, "月嫂乙"), (12, "已替換月嫂"), (13, "已取消月嫂"), (14, "舊世代月嫂"), (15, "歷史月嫂")],
    )
    sqlite_conn.execute("INSERT INTO scheduling_aggregates VALUES (?,?)", ("CASE-1", 2))
    sqlite_conn.executemany(
        "INSERT INTO case_staff_assignments VALUES (?,?,?,?,?,?)",
        [
            (1, "CASE-1", 1, 14, 1, "active"),
            (2, "CASE-1", 2, 12, 1, "replaced"),
            (3, "CASE-1", 2, 10, 2, "active"),
            (4, "CASE-1", 2, 11, 3, "planned"),
            (5, "CASE-1", 2, 10, 4, "completed"),
            (6, "CASE-1", 2, 13, 5, "cancelled"),
        ],
    )
    sqlite_conn.executemany(
        "INSERT INTO historical_order_adoption_receipts VALUES (?,?,?)",
        [(1, "CASE-4", "adopted"), (2, "CASE-4", "adopted"), (3, "CASE-4", "rejected")],
    )
    sqlite_conn.executemany(
        "INSERT INTO historical_order_pairing_evidence VALUES (?,?,?,?,?)",
        [(1, 1, 14, 1, "evidence_only"), (2, 2, 15, 1, "evidence_only"), (3, 3, 14, 1, "evidence_only")],
    )
    sqlite_conn.executemany(
        "INSERT INTO beclass_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                101, "CASE-1", "單綁王", "beclass@test", "1992-03-10", "0911111111", "035550000", "88",
                "新竹市", "300", "中華路1號", "0040001", "999888777666",
                json.dumps({"特殊計費:胎數": "單胞胎", "身分證字號": "Z000000001"}, ensure_ascii=False), "BeClass原始註記",
            ),
            (
                201, "CASE-3", "重複陳", "dup1@test", "1991-01-01", "0933333333", "035551111", "11",
                "新竹市", "300", "北大路3號", "8120001", "111111111111",
                json.dumps({"特殊計費:胎數": "雙胞胎", "身分證字號": "Z000000004"}, ensure_ascii=False), "重複1",
            ),
            (
                202, "CASE-3", "重複陳", "dup2@test", "1991-02-02", "0933333333", "035552222", "22",
                "新竹市", "300", "北大路3號", "8120002", "222222222222",
                json.dumps({"特殊計費:胎數": "單胞胎", "身分證字號": "Z000000005"}, ensure_ascii=False), "重複2",
            ),
            (301, "CASE-4", "歷史林", None, None, None, None, None,
             None, None, None, None, None,
             json.dumps({"身分證字號": "ｚ００００００００３"}, ensure_ascii=False), None),
        ],
    )
    sqlite_conn.execute(
        "INSERT INTO beclass_record_correction_states VALUES (?,?)",
        (
            101,
            json.dumps(
                {
                    "id_number": "Z000000002",
                    "birth_date": "1980-01-01",  # corrected birth_date overrides beclass_records.birth_date
                    "tel": "035559999",
                    "refund_account_no": "000111222333",
                    "multi_birth_count": "雙胞胎",
                    "admin_notes": "更正後BeClass註記",
                },
                ensure_ascii=False,
            ),
        ),
    )

    repo = MySqlClientRegistryQueryRepository(_Connection(sqlite_conn))
    monkeypatch.setattr(
        repo,
        "query_order_accounting_rows",
        lambda _selection: (
            _order_row("CASE-1", "單綁王"),
            _order_row("CASE-2", "未綁李"),
            _order_row("CASE-3", "重複陳"),
            _order_row("CASE-4", "歷史林"),
        ),
    )

    data = repo.query_client_roster_export()
    assert [row.case_no for row in data.personal_rows] == ["CASE-1", "CASE-2", "CASE-3", "CASE-4"]
    assert [row.case_no for row in data.order_accounting_rows] == ["CASE-1", "CASE-2", "CASE-3", "CASE-4"]

    c1, c2, c3, c4 = data.personal_rows
    assert c1.assigned_staff_names == ("月嫂甲", "月嫂乙")
    assert c4.assigned_staff_names == ("歷史月嫂",)
    assert c1.id_number == "Z000000002"
    assert c4.id_number == "Z000000003"
    assert c2.id_number is None
    assert c3.id_number is None
    assert c1.birth_date == "1980-01-01"
    assert c1.tel == "035559999"
    assert c1.ext == "88"
    assert c1.zip_code == "300"
    assert c1.refund_bank_code == "0040001"
    assert c1.refund_account_no == "000111222333"
    assert c1.multi_birth_count == "雙胞胎"
    assert c1.admin_notes == "主檔註記\n更正後BeClass註記"

    assert c2.assigned_staff_names == ()
    assert c2.birth_date is None
    assert c2.tel is None
    assert c2.refund_bank_code is None
    assert c2.refund_account_no is None
    assert c2.multi_birth_count is None

    # Duplicate binding must NOT duplicate rows and BeClass-exclusive fields stay empty.
    assert c3.birth_date is None
    assert c3.tel is None
    assert c3.ext is None
    assert c3.zip_code is None
    assert c3.refund_bank_code is None
    assert c3.refund_account_no is None
    assert c3.multi_birth_count is None

    content = build_client_roster_workbook(data, as_of=date(2026, 6, 15))
    wb = load_workbook(BytesIO(content))
    assert wb["個人資料"].max_row == 5
    assert wb["訂單資訊"].max_row == 5
    assert wb["個人資料"]["G2"].value == 46
    assert wb["個人資料"]["G4"].value is None
    assert wb["個人資料"]["AB2"].value == "000111222333"
    assert wb["個人資料"]["D5"].value == "歷史月嫂"
    personal = wb["個人資料"]
    assert personal["AF2"].value == "Z000000002"
    assert personal["AF2"].data_type == "s"
    assert personal["AF2"].number_format == "@"
    assert personal["AF3"].value is None
    assert personal["AF4"].value is None
    assert personal["AF5"].value == "Z000000003"

    # Clearing the effective field must not resurrect the raw survey. Invalid raw
    # values are blank rather than guessed or interpreted as spreadsheet formulas.
    sqlite_conn.execute("UPDATE beclass_record_correction_states SET effective_values_json=? WHERE beclass_record_id=101", (json.dumps({"id_number": None}),))
    sqlite_conn.execute("UPDATE beclass_records SET survey_details=? WHERE id=301", (json.dumps({"身分證字號": "=1+1"}),))
    cleared = repo.query_client_roster_export()
    assert cleared.personal_rows[0].id_number is None
    assert cleared.personal_rows[3].id_number is None
    cleared_sheet = load_workbook(BytesIO(build_client_roster_workbook(cleared)))["個人資料"]
    assert cleared_sheet["AF2"].value is None
    assert cleared_sheet["AF5"].value is None


def test_route_requires_auth_returns_headers_and_removes_legacy_exports(monkeypatch):
    monkeypatch.setenv("ACCESS_CONTROL_PROFILE", "production")

    class _Repo:
        def query_client_roster_export(self):
            return ClientRosterExportData(
                personal_rows=(_personal_row("00115000001", id_number="Z000000002"),),
                order_accounting_rows=(_order_row("00115000001"),),
            )

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    app.dependency_overrides[get_client_registry_roster_export_application] = lambda: (
        ClientRegistryRosterExportApplication(_Repo(), today_provider=lambda: date(2026, 6, 15))
    )
    client = TestClient(app)

    assert client.get("/api/v1/admin/registries/clients/export/roster").status_code == 401

    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
        8, "no-registry", "No Registry", "unknown-role"
    )
    assert client.get("/api/v1/admin/registries/clients/export/roster").status_code == 403

    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
        9, "registry-reader", "Registry Reader", "system_admin"
    )
    response = client.get("/api/v1/admin/registries/clients/export/roster")
    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    assert response.headers["content-disposition"] == 'attachment; filename="client-roster.xlsx"'
    assert response.headers["cache-control"] == "no-store"
    wb = load_workbook(BytesIO(response.content))
    assert wb.sheetnames == ["個人資料", "訂單資訊"]

    assert wb["個人資料"]["AF1"].value == "身分證字號"
    assert wb["個人資料"]["AF2"].value == "Z000000002"
    assert wb["個人資料"]["AF2"].data_type == "s"
    # Old endpoints removed
    assert client.get("/api/v1/admin/registries/clients/export/order-accounting").status_code == 404
    assert client.get("/api/v1/admin/registries/clients/export/case-inspection").status_code == 404

    class _FailingRepo:
        def query_client_roster_export(self):
            raise RuntimeError("db down")

    app.dependency_overrides[get_client_registry_roster_export_application] = lambda: (
        ClientRegistryRosterExportApplication(_FailingRepo())
    )
    failing = client.get("/api/v1/admin/registries/clients/export/roster")
    assert failing.status_code == 500
    assert failing.json()["detail"]["error"]["code"] == "client_registry_roster_export_internal_error"
