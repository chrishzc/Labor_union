"""Full client registry export; one case and one position in both sheets."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from io import BytesIO
from typing import Protocol

from openpyxl import Workbook

from subsystems.client_profile.order_accounting_export import (
    OrderAccountingExportQuery,
    OrderAccountingExportRow,
    populate_order_accounting_sheet,
)
from subsystems.registry_excel import age_in_years, format_sheet, taipei_today

PERSONAL_HEADERS = (
    "案件編號", "姓名", "目前訂單狀態", "服務月嫂", "性別", "出生年月日", "年齡",
    "行動電話", "市話", "分機", "Email", "郵遞區號", "縣市", "行政區", "地址",
    "身分資格", "居住型態", "生產方式", "胎數", "寶寶資訊", "預產期／預計服務開始月份",
    "預計服務日期", "希望服務天數", "服務時間", "服務方式", "是否需要下廚",
    "補助款退款銀行＋分行代號", "補助款退款銀行帳號", "報名時間（建檔）", "備註", "行政備註",
)


class ClientRosterExportRepository(Protocol):
    def query_order_accounting_rows(self, selection: OrderAccountingExportQuery) -> tuple[OrderAccountingExportRow, ...]: ...
    def query_roster_personal_rows(self) -> Mapping[str, Mapping[str, object]]: ...


class ClientRosterExportApplication:
    def __init__(self, repository: ClientRosterExportRepository) -> None:
        self._repository = repository

    def export(self) -> bytes:
        today = taipei_today()
        orders = self._repository.query_order_accounting_rows(OrderAccountingExportQuery())
        personal = self._repository.query_roster_personal_rows()
        return build_client_roster_workbook(orders, personal, today=today)


def _date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip().replace("/", "-"))
        except ValueError:
            pass
    return None


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def build_client_roster_workbook(
    orders: Sequence[OrderAccountingExportRow],
    personal: Mapping[str, Mapping[str, object]],
    *,
    today: date,
) -> bytes:
    case_nos = {row.case_no for row in orders}
    if len(case_nos) != len(orders) or case_nos != personal.keys():
        raise ValueError("client_registry_roster_cases_out_of_sync")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "個人資料"
    sheet.append(PERSONAL_HEADERS)
    for order in orders:
        case = order.case_no
        row = personal[case]
        birth = _date(row.get("birth_date"))
        cooking = order.requires_cooking
        sheet.append((
            case, row.get("name"), order.order_status, row.get("staff_names"), row.get("gender"),
            birth, age_in_years(birth, today), _text(row.get("phone")), _text(row.get("tel")),
            _text(row.get("ext")), row.get("email"), _text(row.get("zip_code")), row.get("city"),
            row.get("district"), row.get("address"), row.get("identity_status"), row.get("residence_type"),
            row.get("delivery_type"), row.get("multi_birth_count"), row.get("baby_info"), row.get("due_month"),
            _date(row.get("service_start_date")) or row.get("service_start_date"),
            row.get("service_days"), row.get("service_time"), row.get("service_type"),
            None if cooking is None else ("是" if cooking else "否"),
            _text(row.get("refund_bank_code")), _text(row.get("refund_account_no")),
            row.get("created_at"), row.get("notes"), row.get("admin_notes"),
        ))
    format_sheet(
        sheet, text_columns=(1, 8, 9, 10, 12, 27, 28), date_columns=(6, 22), datetime_columns=(29,),
        widths=(16, 16, 20, 22, 10, 16, 9, 16, 16, 9, 28, 12, 12, 12, 32, 16, 16, 16, 12, 20, 24,
                18, 16, 18, 16, 16, 25, 24, 24, 28, 28),
    )
    populate_order_accounting_sheet(workbook.create_sheet("訂單資訊"), orders)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
