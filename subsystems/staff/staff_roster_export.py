"""Read-only, full Staff roster XLSX projection."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from typing import Protocol

from openpyxl import Workbook

from domains.staff.retirement import StaffLifecycleState
from subsystems.registry_excel import age_in_years, format_sheet, taipei_today
from subsystems.staff.qualification_master_query import StaffRosterServiceProfile, StaffServiceProfileItem


HEADERS = (
    "公會編號", "姓名", "任職狀態", "身分證字號", "出生年月日", "年齡", "報名時間",
    "行動電話", "市話", "分機", "Email", "郵遞區號", "縣市", "地址", "學歷",
    "緊急聯絡人", "緊急聯絡電話", "主要銀行＋分行代碼", "主要銀行帳號", "可服務地區",
    "可服務時段", "烹飪專長", "休假方式", "可接胎數類型", "同時可照顧寶寶數",
    "假日配合度", "交通工具", "證照／證書摘要", "行政備註",
)
_TEXT_COLUMNS = (1, 4, 8, 9, 10, 12, 17, 18, 19)
_WIDTHS = (15, 16, 12, 16, 14, 8, 22, 17, 17, 9, 28, 11, 14, 36, 22, 16, 18, 23, 22,
           28, 30, 26, 26, 23, 21, 25, 23, 34, 36)


@dataclass(frozen=True, slots=True)
class StaffRosterExportRow:
    name: str
    lifecycle_state: StaffLifecycleState
    service_profile: StaffRosterServiceProfile
    union_no: str | None = None
    identity_card: str | None = None
    birthday: date | None = None
    registered_at: datetime | None = None
    phone: str | None = None
    tel: str | None = None
    tel_ext: str | None = None
    email: str | None = None
    zip_code: str | None = None
    city: str | None = None
    address: str | None = None
    education: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    bank_and_branch_code: str | None = None
    account_no: str | None = None
    certifications: tuple[str, ...] = ()
    has_massage_cert: bool = False
    admin_notes: str | None = None


class StaffRosterExportRepository(Protocol):
    def fetch_export_rows(self) -> Iterable[StaffRosterExportRow]: ...


class StaffRosterExportApplication:
    def __init__(self, repository: StaffRosterExportRepository) -> None:
        self._repository = repository

    def export(self) -> bytes:
        return build_staff_roster_workbook(self._repository.fetch_export_rows(), today=taipei_today())


def _joined(items: tuple[StaffServiceProfileItem, ...]) -> str | None:
    return "、".join(f"{item.value}（{item.detail}）" if item.detail else item.value for item in items) or None


def build_staff_roster_workbook(rows: Iterable[StaffRosterExportRow], *, today: date) -> bytes:
    workbook = Workbook()
    active = workbook.active
    active.title = "在職月嫂"
    retired = workbook.create_sheet("退役月嫂")
    for sheet in (active, retired):
        sheet.append(HEADERS)
    for row in rows:
        profile = row.service_profile
        certificates = row.certifications + (("嬰幼兒按摩證書",) if row.has_massage_cert else ())
        is_retired = row.lifecycle_state == StaffLifecycleState.RETIRED
        sheet = retired if is_retired else active
        sheet.append((
            row.union_no, row.name, "退役" if is_retired else "在職", row.identity_card, row.birthday,
            age_in_years(row.birthday, today), row.registered_at, row.phone, row.tel, row.tel_ext,
            row.email, row.zip_code, row.city, row.address, row.education, row.emergency_contact_name,
            row.emergency_contact_phone, row.bank_and_branch_code, row.account_no,
            _joined(profile.service_regions), _joined(profile.service_time_slots), _joined(profile.cooking_skills),
            _joined(profile.weekly_rest), _joined(profile.baby_types), profile.care_babies,
            _joined(profile.holiday_availability), _joined(profile.transportation),
            "、".join(dict.fromkeys(certificates)) or None, row.admin_notes,
        ))
    for sheet in (active, retired):
        format_sheet(sheet, text_columns=_TEXT_COLUMNS, date_columns=(5,), datetime_columns=(7,), widths=_WIDTHS)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
