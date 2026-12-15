"""Formal registry §4.2: full protected XLSX, unchanged field types and two cohorts."""

from datetime import date, datetime
from io import BytesIO
from unittest.mock import MagicMock, call

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.dependencies import staff_roster_export as dependencies
from api.dependencies.admin_auth import require_registry_reader
from api.dependencies.staff_roster_export import get_staff_roster_export_application
from api.routes.staff import router
from domains.staff.retirement import StaffLifecycleState
from subsystems.staff import staff_roster_export
from subsystems.staff.qualification_master_query import StaffRosterServiceProfile, StaffServiceProfileItem
from subsystems.staff.staff_roster_export import StaffRosterExportApplication, StaffRosterExportRow


_HEADERS = (
    "公會編號", "姓名", "任職狀態", "身分證字號", "出生年月日", "年齡", "報名時間", "行動電話", "市話", "分機",
    "Email", "郵遞區號", "縣市", "地址", "學歷", "緊急聯絡人", "緊急聯絡電話", "主要銀行＋分行代碼", "主要銀行帳號",
    "可服務地區", "可服務時段", "烹飪專長", "休假方式", "可接胎數類型", "同時可照顧寶寶數",
    "假日配合度", "交通工具", "證照／證書摘要", "行政備註",
)
_PROFILE = StaffRosterServiceProfile(
    care_babies=2, service_regions=(StaffServiceProfileItem("甲區"), StaffServiceProfileItem("乙區", "補充")),
    service_time_slots=(StaffServiceProfileItem("8小時"),), transportation=(StaffServiceProfileItem("大眾運輸"),),
    holiday_availability=(StaffServiceProfileItem("中秋"),), weekly_rest=(StaffServiceProfileItem("週休一日"),),
    baby_types=(StaffServiceProfileItem("雙胞胎"),), cooking_skills=(StaffServiceProfileItem("素食"),),
)
_ROW = StaffRosterExportRow(
    name="=合成姓名", lifecycle_state=StaffLifecycleState.ACTIVE, service_profile=_PROFILE, union_no="0007",
    identity_card="0000000000", birthday=date(2000, 12, 15), registered_at=datetime(2026, 1, 2, 3, 4, 5),
    phone="00112233", tel="000324", tel_ext="007", email="@example.test", zip_code="001",
    city="合成縣", address="-合成地址", education="合成學歷", emergency_contact_name="+合成聯絡人",
    emergency_contact_phone="00440101", bank_and_branch_code="0040001", account_no="00001234",
    certifications=("合成證照甲", "合成證照乙"), has_massage_cert=True, admin_notes="=1+1",
)


class _Source:
    calls = 0

    def fetch_export_rows(self):
        self.calls += 1
        return (_ROW,)


def _api(source):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_staff_roster_export_application] = lambda: StaffRosterExportApplication(source)
    return app


def test_staff_workbook_from_authorized_route_ignores_page_and_search(monkeypatch):
    monkeypatch.setattr(staff_roster_export, "taipei_today", lambda: date(2026, 12, 14))
    source = _Source()
    app = _api(source)
    app.dependency_overrides[require_registry_reader] = object
    response = TestClient(app).get("/api/v1/staff/export/roster?page_size=1&query=absent&lifecycle_state=retired")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert response.headers["content-disposition"] == 'attachment; filename="staff-roster.xlsx"'
    assert response.headers["cache-control"] == "no-store"
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["在職月嫂", "退役月嫂"]
    active, retired = workbook.worksheets
    assert list(retired.values) == [_HEADERS]
    assert list(active.values)[0] == _HEADERS
    assert active.freeze_panes == "A2" and active.auto_filter.ref == "A1:AC2"
    assert active["E2"].number_format == "yyyy-mm-dd"
    assert active["G2"].number_format == "yyyy-mm-dd hh:mm:ss"
    assert active["F2"].value == 25 and active["F2"].data_type == "n"
    for cell, raw in {"A2": "0007", "D2": "0000000000", "H2": "00112233", "I2": "000324", "J2": "007",
                      "L2": "001", "Q2": "00440101", "R2": "0040001", "S2": "00001234"}.items():
        assert active[cell].value == raw and active[cell].number_format == "@"
    for cell, raw in {"B2": "=合成姓名", "K2": "@example.test", "N2": "-合成地址", "P2": "+合成聯絡人", "AC2": "=1+1"}.items():
        assert active[cell].value == raw and active[cell].data_type == "s"
    assert list(active.values)[1][19:28] == (
        "甲區、乙區（補充）", "8小時", "素食", "週休一日", "雙胞胎", 2, "中秋", "大眾運輸", "合成證照甲、合成證照乙、嬰幼兒按摩證書",
    )
    assert source.calls == 1


def test_staff_export_permission_rejects_without_reading_records():
    source = _Source()
    app = _api(source)

    def denied():
        raise HTTPException(status_code=403, detail="denied")

    app.dependency_overrides[require_registry_reader] = denied
    response = TestClient(app).get("/api/v1/staff/export/roster")
    assert response.status_code == 403
    assert source.calls == 0
    assert "attachment" not in response.headers.get("content-disposition", "")



def test_staff_export_dependency_opens_read_only_snapshot_and_releases_lease(monkeypatch):
    connection = MagicMock()
    monkeypatch.setattr(dependencies, "get_connection", lambda: connection)
    lease = dependencies.get_staff_roster_export_application()
    try:
        assert isinstance(next(lease), StaffRosterExportApplication)
        cursor = connection.cursor.return_value.__enter__.return_value
        assert cursor.execute.call_args_list == [
            call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"),
            call("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"),
        ]
        connection.close.assert_not_called()
    finally:
        lease.close()
    connection.close.assert_called_once_with()
    connection.commit.assert_not_called()
