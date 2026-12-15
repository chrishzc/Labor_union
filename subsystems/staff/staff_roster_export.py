"""Typed full-database staff-roster XLSX export."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from domains.staff.case_preference_manual import holiday_display_label
from subsystems.client_profile.client_roster_export import calculate_age, taipei_today
from subsystems.client_profile.order_accounting_export import XLSX_MEDIA_TYPE


STAFF_ROSTER_HEADERS = (
    "公會編號",
    "姓名",
    "任職狀態",
    "身分證字號",
    "出生年月日",
    "年齡",
    "報名時間",
    "行動電話",
    "市話",
    "分機",
    "Email",
    "郵遞區號",
    "縣市",
    "地址",
    "學歷",
    "緊急聯絡人",
    "緊急聯絡電話",
    "主要銀行＋分行代碼",
    "主要銀行帳號",
    "可服務地區",
    "可服務時段",
    "烹飪專長",
    "休假方式",
    "可接胎數類型",
    "同時可照顧寶寶數",
    "假日配合度",
    "交通工具",
    "證照／證書摘要",
    "行政備註",
)


@dataclass(frozen=True, slots=True)
class StaffRelationEntry:
    value: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class StaffRosterExportRow:
    staff_id: int
    union_no: str | None
    name: str
    lifecycle_state: str
    identity_card: str | None
    birthday: date | str | None
    registered_at: datetime | date | str | None
    phone: str | None
    tel: str | None
    tel_ext: str | None
    email: str | None
    zip_code: str | None
    city: str | None
    address: str | None
    education: str | None
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    primary_bank_code: str | None
    primary_branch_code: str | None
    primary_account_no: str | None
    service_regions: tuple[StaffRelationEntry, ...] = ()
    service_periods: tuple[StaffRelationEntry, ...] = ()
    cooking_skills: tuple[StaffRelationEntry, ...] = ()
    rest_schedule: tuple[StaffRelationEntry, ...] = ()
    baby_types: tuple[StaffRelationEntry, ...] = ()
    care_babies: int | None = None
    holiday_availability: tuple[StaffRelationEntry, ...] = ()
    transportation: tuple[StaffRelationEntry, ...] = ()
    certifications: tuple[str, ...] = ()
    has_massage_cert: bool = False
    admin_notes: str | None = None


class StaffRosterExportRepository(Protocol):
    def query_all_staff_roster_rows(self) -> tuple[StaffRosterExportRow, ...]: ...


class StaffRosterExportApplication:
    """Full-database staff-roster XLSX export application."""

    def __init__(
        self,
        repository: StaffRosterExportRepository,
        *,
        today_provider: Callable[[], date] | None = None,
    ) -> None:
        self._repository = repository
        self._today_provider = today_provider or taipei_today

    def export(self) -> bytes:
        rows = self._repository.query_all_staff_roster_rows()
        return build_staff_roster_workbook(rows, as_of=self._today_provider())


def build_staff_roster_workbook(
    rows: Sequence[StaffRosterExportRow],
    *,
    as_of: date | None = None,
) -> bytes:
    """Build the fixed 2-sheet staff-roster workbook ('在職月嫂' & '退役月嫂')."""
    target_date = as_of or taipei_today()
    active_rows = sorted(
        (row for row in rows if row.lifecycle_state != "retired"),
        key=_sort_key,
    )
    retired_rows = sorted(
        (row for row in rows if row.lifecycle_state == "retired"),
        key=_sort_key,
    )

    workbook = Workbook()
    _populate_staff_worksheet(workbook.active, "在職月嫂", active_rows, target_date)
    _populate_staff_worksheet(workbook.create_sheet(title="退役月嫂"), "退役月嫂", retired_rows, target_date)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _sort_key(row: StaffRosterExportRow) -> tuple[bool, str, int]:
    return (row.union_no is None, row.union_no or "", row.staff_id)


def _populate_staff_worksheet(
    worksheet,
    title: str,
    rows: Sequence[StaffRosterExportRow],
    as_of: date,
) -> None:
    worksheet.title = title
    worksheet.append(STAFF_ROSTER_HEADERS)
    for row in rows:
        birthday = _normalize_date(row.birthday)
        age = calculate_age(birthday, as_of)
        registered_at = _normalize_timestamp(row.registered_at)
        bank_prefix = f"{row.primary_bank_code or ''}{row.primary_branch_code or ''}" or None
        status_label = "退役" if row.lifecycle_state == "retired" else "在職"
        worksheet.append((
            row.union_no,
            row.name,
            status_label,
            row.identity_card,
            birthday,
            age,
            registered_at,
            row.phone,
            row.tel,
            row.tel_ext,
            row.email,
            row.zip_code,
            row.city,
            row.address,
            row.education,
            row.emergency_contact_name,
            row.emergency_contact_phone,
            bank_prefix,
            row.primary_account_no,
            _format_relations(row.service_regions),
            _format_relations(row.service_periods),
            _format_relations(row.cooking_skills),
            _format_relations(row.rest_schedule),
            _format_relations(row.baby_types),
            row.care_babies,
            _format_relations(row.holiday_availability, label_fn=holiday_display_label),
            _format_relations(row.transportation),
            _format_certifications(row.certifications, row.has_massage_cert),
            row.admin_notes,
        ))

    header_fill = PatternFill(fill_type="solid", fgColor="FCE7D6")
    for cell in worksheet[1]:
        cell.font = Font(bold=True, color="7C2D12")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    worksheet.freeze_panes = "C2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_view.showGridLines = False
    worksheet.row_dimensions[1].height = 32

    text_columns = (1, 4, 8, 9, 10, 12, 17, 18, 19)
    for row_number in range(2, worksheet.max_row + 1):
        for column in text_columns:
            worksheet.cell(row=row_number, column=column).number_format = "@"
        worksheet.cell(row=row_number, column=5).number_format = "yyyy-mm-dd"
        worksheet.cell(row=row_number, column=6).number_format = "0"
        worksheet.cell(row=row_number, column=7).number_format = "yyyy-mm-dd hh:mm:ss"
        worksheet.cell(row=row_number, column=25).number_format = "#,##0"

    widths = (
        14, 14, 10, 16, 14, 8, 20, 15, 15, 10,
        24, 10, 10, 32, 12, 14, 16, 20, 22, 24,
        24, 18, 18, 16, 16, 20, 16, 28, 28,
    )
    for column, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(column)].width = width

    # DB text is data, including values beginning with '=', '+', '-', '@'. Never create formulas.
    for cells in worksheet.iter_rows():
        for cell in cells:
            if isinstance(cell.value, str):
                cell.data_type = "s"


def _format_relations(
    items: Sequence[StaffRelationEntry],
    *,
    label_fn: Callable[[str], str] | None = None,
) -> str | None:
    parts: list[str] = []
    for item in items:
        label = label_fn(item.value) if label_fn else item.value
        text = f"{label}（{item.detail}）" if item.detail else label
        if text:
            parts.append(text)
    return "、".join(parts) or None


def _format_certifications(certifications: Sequence[str], has_massage_cert: bool) -> str | None:
    items = [item.strip() for item in certifications if item and item.strip()]
    if has_massage_cert and not any("按摩" in item for item in items):
        items.append("嬰幼兒按摩證書")
    return "、".join(items) or None


def _normalize_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if type(value) is date:
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _normalize_timestamp(value: datetime | date | str | None) -> datetime | date | str | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            try:
                tz = ZoneInfo("Asia/Taipei")
            except ZoneInfoNotFoundError:
                tz = timezone(timedelta(hours=8))
            return value.astimezone(tz).replace(tzinfo=None)
        return value
    return value


__all__ = [
    "STAFF_ROSTER_HEADERS",
    "StaffRelationEntry",
    "StaffRosterExportApplication",
    "StaffRosterExportRepository",
    "StaffRosterExportRow",
    "XLSX_MEDIA_TYPE",
    "build_staff_roster_workbook",
]
