"""Typed full-database client-roster XLSX export."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from subsystems.client_profile.order_accounting_export import (
    OrderAccountingExportRow,
    XLSX_MEDIA_TYPE,
    populate_order_accounting_worksheet,
)


PERSONAL_INFO_HEADERS = (
    "案件編號",
    "姓名",
    "目前訂單狀態",
    "服務月嫂",
    "性別",
    "出生年月日",
    "年齡",
    "行動電話",
    "市話",
    "分機",
    "Email",
    "郵遞區號",
    "縣市",
    "行政區",
    "地址",
    "身分資格",
    "居住型態",
    "生產方式",
    "胎數",
    "寶寶資訊",
    "預產期／預計服務開始月份",
    "預計服務日期",
    "希望服務天數",
    "服務時間",
    "服務方式",
    "是否需要下廚",
    "補助款退款銀行＋分行代號",
    "補助款退款銀行帳號",
    "報名時間（建檔）",
    "備註",
    "行政備註",
    "身分證字號",
)


def taipei_today() -> date:
    """Return today's date in Asia/Taipei, falling back to fixed UTC+8."""
    try:
        tz = ZoneInfo("Asia/Taipei")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=8))
    return datetime.now(tz).date()


def calculate_age(birth_date: date | datetime | str | None, as_of: date) -> int | None:
    """Calculate completed years of age as of ``as_of``; return None when missing or invalid."""
    normalized = _normalize_date(birth_date)
    if normalized is None:
        return None
    years = as_of.year - normalized.year - ((as_of.month, as_of.day) < (normalized.month, normalized.day))
    return years if years >= 0 else None


@dataclass(frozen=True, slots=True)
class ClientPersonalInfoExportRow:
    case_no: str
    name: str | None
    order_status: str | None
    assigned_staff_names: tuple[str, ...]
    gender: str | None
    birth_date: date | str | None
    phone: str | None
    tel: str | None
    ext: str | None
    email: str | None
    zip_code: str | None
    city: str | None
    district: str | None
    address: str | None
    identity_status: str | None
    residence_type: str | None
    delivery_type: str | None
    multi_birth_count: str | None
    baby_info: str | None
    due_month: str | None
    service_start_date: str | None
    desired_service_days: int | None
    service_time: str | None
    service_type: str | None
    requires_cooking: bool | None
    refund_bank_code: str | None
    refund_account_no: str | None
    created_at: datetime | date | str | None
    notes: str | None
    admin_notes: str | None
    id_number: str | None = None


@dataclass(frozen=True, slots=True)
class ClientRosterExportData:
    personal_rows: tuple[ClientPersonalInfoExportRow, ...]
    order_accounting_rows: tuple[OrderAccountingExportRow, ...]


class ClientRosterExportRepository(Protocol):
    def query_client_roster_export(self) -> ClientRosterExportData: ...


class ClientRegistryRosterExportApplication:
    """Full-database client-roster XLSX export application."""

    def __init__(
        self,
        repository: ClientRosterExportRepository,
        *,
        today_provider: Callable[[], date] | None = None,
    ) -> None:
        self._repository = repository
        self._today_provider = today_provider or taipei_today

    def export(self) -> bytes:
        data = self._repository.query_client_roster_export()
        return build_client_roster_workbook(data, as_of=self._today_provider())


def build_client_roster_workbook(
    data: ClientRosterExportData,
    *,
    as_of: date | None = None,
) -> bytes:
    """Build the fixed 2-sheet client-roster workbook ('個人資料' & '訂單資訊')."""
    target_date = as_of or taipei_today()
    workbook = Workbook()
    personal_ws = workbook.active
    _populate_personal_info_worksheet(personal_ws, data.personal_rows, target_date)

    order_ws = workbook.create_sheet(title="訂單資訊")
    populate_order_accounting_worksheet(order_ws, data.order_accounting_rows, title="訂單資訊")

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _populate_personal_info_worksheet(
    worksheet,
    rows: tuple[ClientPersonalInfoExportRow, ...],
    as_of: date,
) -> None:
    worksheet.title = "個人資料"
    worksheet.append(PERSONAL_INFO_HEADERS)
    for row in rows:
        birth_date = _normalize_date(row.birth_date)
        age = calculate_age(birth_date, as_of)
        created_at = _normalize_timestamp(row.created_at)
        assigned_staff = "、".join(name for name in row.assigned_staff_names if name) or None
        worksheet.append((
            row.case_no,
            row.name,
            row.order_status,
            assigned_staff,
            row.gender,
            birth_date,
            age,
            row.phone,
            row.tel,
            row.ext,
            row.email,
            row.zip_code,
            row.city,
            row.district,
            row.address,
            row.identity_status,
            row.residence_type,
            row.delivery_type,
            row.multi_birth_count,
            row.baby_info,
            row.due_month,
            row.service_start_date,
            row.desired_service_days,
            row.service_time,
            row.service_type,
            _yes_no(row.requires_cooking),
            row.refund_bank_code,
            row.refund_account_no,
            created_at,
            row.notes,
            row.admin_notes,
            row.id_number,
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

    text_columns = (1, 8, 9, 10, 12, 27, 28, 32)
    for row_number in range(2, worksheet.max_row + 1):
        for column in text_columns:
            worksheet.cell(row=row_number, column=column).number_format = "@"
        worksheet.cell(row=row_number, column=6).number_format = "yyyy-mm-dd"
        worksheet.cell(row=row_number, column=7).number_format = "0"
        worksheet.cell(row=row_number, column=23).number_format = "#,##0"
        worksheet.cell(row=row_number, column=29).number_format = "yyyy-mm-dd hh:mm:ss"

    widths = (
        16, 14, 16, 18, 8, 14, 8, 15, 15, 10, 24, 10, 10, 10, 32,
        14, 12, 12, 10, 18, 22, 16, 13, 18, 14, 13, 22, 22, 20, 28, 28, 16,
    )
    for column, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(column)].width = width

    # DB text is data, including values beginning with '=', '+', '-', '@'. Never create formulas.
    for cells in worksheet.iter_rows():
        for cell in cells:
            if isinstance(cell.value, str):
                cell.data_type = "s"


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


def _yes_no(value: bool | None) -> str | None:
    if value is None:
        return None
    return "是" if value else "否"


__all__ = [
    "ClientPersonalInfoExportRow",
    "ClientRegistryRosterExportApplication",
    "ClientRosterExportData",
    "ClientRosterExportRepository",
    "PERSONAL_INFO_HEADERS",
    "XLSX_MEDIA_TYPE",
    "build_client_roster_workbook",
    "calculate_age",
    "taipei_today",
]
