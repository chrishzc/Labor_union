"""Presentation shared by roster XLSX exports."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def taipei_today() -> date:
    return datetime.now(ZoneInfo("Asia/Taipei")).date()


def age_in_years(born: date | None, today: date) -> int | None:
    if born is None or born > today:
        return None
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def format_sheet(worksheet, *, text_columns=(), date_columns=(), datetime_columns=(), widths=()):
    for row in worksheet.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
            if cell.row == 1:
                cell.font = Font(bold=True, color="7C2D12")
                cell.fill = PatternFill(fill_type="solid", fgColor="FCE7D6")
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            elif cell.column in text_columns:
                cell.number_format = "@"
            elif cell.column in date_columns:
                cell.number_format = "yyyy-mm-dd"
            elif cell.column in datetime_columns:
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_view.showGridLines = False
    worksheet.row_dimensions[1].height = 32
    for column, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(column)].width = width
