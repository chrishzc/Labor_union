"""Contract tests for full-database staff-roster XLSX export."""

from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.dependencies.admin_auth import require_registry_reader
from api.dependencies.staff_roster_export import get_staff_roster_export_application
from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes.staff import router
from infrastructure.mysql.staff_roster_export_repository import MySqlStaffRosterExportRepository
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.staff.staff_roster_export import (
    STAFF_ROSTER_HEADERS,
    StaffRelationEntry,
    StaffRosterExportApplication,
    StaffRosterExportRow,
    XLSX_MEDIA_TYPE,
    build_staff_roster_workbook,
)


def _staff_row(staff_id: int, **overrides) -> StaffRosterExportRow:
    defaults = dict(
        staff_id=staff_id,
        union_no=f"A{staff_id:03d}",
        name=f"月嫂{staff_id}",
        lifecycle_state="active",
        identity_card="A123456789",
        birthday=date(1985, 6, 15),
        registered_at=datetime(2025, 1, 2, 8, 30, 0),
        phone="0912345678",
        tel="035551234",
        tel_ext="05",
        email="staff@example.test",
        zip_code="300",
        city="新竹市",
        address="北區光華街 1 號",
        education="大學",
        emergency_contact_name="王先生",
        emergency_contact_phone="0987654321",
        primary_bank_code="812",
        primary_branch_code="0012",
        primary_account_no="001234567890",
        service_regions=(StaffRelationEntry("東區"), StaffRelationEntry("北區", "限市區")),
        service_periods=(StaffRelationEntry("8小時(09:00-17:30)"),),
        cooking_skills=(StaffRelationEntry("葷食"), StaffRelationEntry("其他", "藥膳")),
        rest_schedule=(StaffRelationEntry("週休二日"),),
        baby_types=(StaffRelationEntry("單胞胎"), StaffRelationEntry("雙胞胎")),
        care_babies=2,
        holiday_availability=(StaffRelationEntry("年節農曆過年初一"), StaffRelationEntry("中秋節")),
        transportation=(StaffRelationEntry("機車"),),
        certifications=("保母證照", "月子照顧結業"),
        has_massage_cert=True,
        admin_notes="行政備註",
    )
    defaults.update(overrides)
    return StaffRosterExportRow(**defaults)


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


class _Connection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def cursor(self):
        return _Cursor(self._connection)


def test_workbook_splits_active_and_retired_preserves_empty_sheet_and_guards_formulas():
    rows = (
        _staff_row(1, union_no="A002", name="=1+1", admin_notes="+EXEC", birthday=date(1985, 6, 16)),
        _staff_row(2, union_no="A001", name="王小美", lifecycle_state="active", birthday=date(1985, 6, 15)),
        _staff_row(3, union_no="R001", name="退休人員", lifecycle_state="retired", birthday=None, has_massage_cert=False, certifications=()),
    )
    content = build_staff_roster_workbook(rows, as_of=date(2026, 6, 15))
    wb = load_workbook(BytesIO(content))

    assert wb.sheetnames == ["在職月嫂", "退役月嫂"]
    active = wb["在職月嫂"]
    retired = wb["退役月嫂"]
    assert tuple(cell.value for cell in active[1]) == STAFF_ROSTER_HEADERS
    assert tuple(cell.value for cell in retired[1]) == STAFF_ROSTER_HEADERS
    assert active["A1"].value == retired["A1"].value == "工會編號"
    assert len(STAFF_ROSTER_HEADERS) == 29

    # Sorted by union_no ascending
    assert [active["A2"].value, active["A3"].value] == ["A001", "A002"]
    assert active["C2"].value == "在職"
    assert active["D2"].value == "A123456789"
    assert active["E2"].value.date() == date(1985, 6, 15)
    assert active["E2"].number_format == "yyyy-mm-dd"
    assert active["F2"].value == 41
    assert active["F3"].value == 40
    assert active["G2"].number_format == "yyyy-mm-dd hh:mm:ss"
    assert active["R2"].value == "8120012"
    assert active["S2"].value == "001234567890"
    assert active["T2"].value == "東區、北區（限市區）"
    assert active["V2"].value == "葷食、其他（藥膳）"
    assert active["Y2"].value == 2
    assert active["Z2"].value == "農曆春節、中秋"
    assert active["AB2"].value == "保母證照、月子照顧結業、嬰幼兒按摩證書"
    assert active["B3"].value == "=1+1"
    assert active["B3"].data_type == "s"

    assert retired.max_row == 2
    assert retired["A2"].value == "R001"
    assert retired["C2"].value == "退役"
    assert retired["F2"].value is None
    assert retired["AB2"].value is None

    for col in (1, 4, 8, 9, 10, 12, 17, 18, 19):
        assert active.cell(row=2, column=col).number_format == "@"

    for sheet in (active, retired):
        assert sheet.freeze_panes
        assert sheet.auto_filter.ref
        assert not any(cell.data_type == "f" for row in sheet for cell in row)

    # Empty retired sheet still preserves headers without error
    only_active_wb = load_workbook(BytesIO(build_staff_roster_workbook((_staff_row(1),), as_of=date(2026, 6, 15))))
    assert only_active_wb.sheetnames == ["在職月嫂", "退役月嫂"]
    assert only_active_wb["退役月嫂"].max_row == 1
    assert tuple(cell.value for cell in only_active_wb["退役月嫂"][1]) == STAFF_ROSTER_HEADERS


def test_sqlite_repository_chunks_batches_above_page_limit_and_loads_all_relations():
    sqlite_conn = sqlite3.connect(":memory:")
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_conn.executescript(
        """
        CREATE TABLE staff(
            id INTEGER PRIMARY KEY, union_no TEXT, name TEXT, registered_at TEXT,
            identity_card TEXT, phone TEXT, tel TEXT, tel_ext TEXT, email TEXT,
            birthday TEXT, city TEXT, zip_code TEXT, address TEXT, education TEXT,
            emergency_contact_name TEXT, emergency_contact_phone TEXT,
            admin_notes TEXT, care_babies INTEGER, has_massage_cert INTEGER
        );
        CREATE TABLE staff_lifecycle_states(staff_id INTEGER PRIMARY KEY, lifecycle_state TEXT);
        CREATE TABLE staff_bank_accounts(
            id INTEGER PRIMARY KEY, staff_id INTEGER, bank_code TEXT, branch_code TEXT,
            account_no TEXT, is_primary INTEGER, is_active INTEGER
        );
        CREATE TABLE staff_certifications(staff_id INTEGER, certification_type TEXT);
        CREATE TABLE staff_regions(staff_id INTEGER, region_name TEXT, custom_region_detail TEXT);
        CREATE TABLE staff_time_slots(staff_id INTEGER, slot_name TEXT, custom_slot_detail TEXT);
        CREATE TABLE staff_cooking_skills(staff_id INTEGER, skill_name TEXT, custom_skill_detail TEXT);
        CREATE TABLE staff_holiday_availability(staff_id INTEGER, holiday_name TEXT, custom_holiday_detail TEXT);
        CREATE TABLE staff_weekly_rest(staff_id INTEGER, rest_type TEXT, custom_rest_detail TEXT);
        CREATE TABLE staff_baby_types(staff_id INTEGER, baby_type TEXT, custom_baby_detail TEXT);
        CREATE TABLE staff_transportation(staff_id INTEGER, vehicle_type TEXT);
        """
    )

    # Insert 5 staff members and force batch_size=2 to prove multi-batch query works
    for sid in range(1, 6):
        sqlite_conn.execute(
            "INSERT INTO staff VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid, f"U{6 - sid:03d}", f"月嫂{sid}", "2026-01-01 09:00:00",
                f"A10000000{sid}", f"091000000{sid}", "035551111", str(sid),
                f"s{sid}@example.test", "1988-05-01", "新竹市", "300",
                f"地址{sid}", "專科", f"聯絡人{sid}", f"092000000{sid}",
                f"註記{sid}", sid % 2 + 1, 1 if sid == 1 else 0,
            ),
        )
    sqlite_conn.execute("INSERT INTO staff_lifecycle_states VALUES (4, 'retired')")
    sqlite_conn.execute("INSERT INTO staff_lifecycle_states VALUES (5, 'active')")
    sqlite_conn.executemany(
        "INSERT INTO staff_bank_accounts VALUES (?,?,?,?,?,?,?)",
        [
            (1, 1, "999", "9999", "999000", 1, 0),  # inactive primary should be skipped
            (2, 1, "004", "0001", "004000111", 0, 1),
            (3, 1, "812", "0012", "812000222", 1, 1),  # active primary wins
            (4, 4, "700", "0002", "700000333", 1, 1),
        ],
    )
    sqlite_conn.execute("INSERT INTO staff_certifications VALUES (1, '丙級保母')")
    sqlite_conn.execute("INSERT INTO staff_regions VALUES (1, '東區', NULL)")
    sqlite_conn.execute("INSERT INTO staff_time_slots VALUES (1, '8小時(09:00-17:30)', NULL)")
    sqlite_conn.execute("INSERT INTO staff_cooking_skills VALUES (1, '素食', NULL)")
    sqlite_conn.execute("INSERT INTO staff_holiday_availability VALUES (1, '端午節', NULL)")
    sqlite_conn.execute("INSERT INTO staff_weekly_rest VALUES (1, '週休一日', NULL)")
    sqlite_conn.execute("INSERT INTO staff_baby_types VALUES (1, '單胞胎', NULL)")
    sqlite_conn.execute("INSERT INTO staff_transportation VALUES (1, '汽車')")

    rows = MySqlStaffRosterExportRepository(_Connection(sqlite_conn), batch_size=2).query_all_staff_roster_rows()
    assert len(rows) == 5
    by_id = {row.staff_id: row for row in rows}
    assert by_id[1].primary_bank_code == "812"
    assert by_id[1].primary_branch_code == "0012"
    assert by_id[1].primary_account_no == "812000222"
    assert by_id[1].certifications == ("丙級保母",)
    assert by_id[1].has_massage_cert is True
    assert by_id[1].transportation[0].value == "汽車"
    assert by_id[2].lifecycle_state == "active"
    assert by_id[4].lifecycle_state == "retired"
    assert by_id[4].primary_account_no == "700000333"


def test_staff_export_route_auth_headers_and_error(monkeypatch):
    monkeypatch.setenv("ACCESS_CONTROL_PROFILE", "production")

    class _Repo:
        def query_all_staff_roster_rows(self):
            return (_staff_row(1),)

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    app.dependency_overrides[get_staff_roster_export_application] = lambda: (
        StaffRosterExportApplication(_Repo(), today_provider=lambda: date(2026, 6, 15))
    )
    client = TestClient(app)

    assert client.get("/api/v1/staff/export/roster").status_code == 401

    app.dependency_overrides[require_registry_reader] = lambda: AdminPrincipal(
        9, "staff-reader", "Staff Reader", "system_admin"
    )
    response = client.get("/api/v1/staff/export/roster")
    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    assert response.headers["content-disposition"] == 'attachment; filename="staff-roster.xlsx"'
    assert response.headers["cache-control"] == "no-store"
    assert load_workbook(BytesIO(response.content)).sheetnames == ["在職月嫂", "退役月嫂"]

    class _FailingRepo:
        def query_all_staff_roster_rows(self):
            raise RuntimeError("db down")

    app.dependency_overrides[get_staff_roster_export_application] = lambda: (
        StaffRosterExportApplication(_FailingRepo())
    )
    failing = client.get("/api/v1/staff/export/roster")
    assert failing.status_code == 500
    assert failing.json()["detail"]["error"]["code"] == "staff_roster_export_internal_error"
