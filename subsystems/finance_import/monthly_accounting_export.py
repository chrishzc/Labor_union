"""Build the due-basis workbook from the same formal cohorts as the month report."""
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from subsystems.finance_import.monthly_accounting import MonthlyAccountingReport


def _excel_ntd(amount: int | None) -> int | str | None:
    # Excel stores at most 15 significant decimal digits in a numeric cell.
    return str(amount) if amount is not None and abs(amount) >= 10**15 else amount


def _excel_text(value: str) -> str:
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


_SUMMARY_HEADER = ("月份", "應收", "已收", "收款其他處理", "待收", "應付", "已付", "付款其他處理", "待付", "應收減應付")
_COMMON_HEADER = ("到期月份",)
_PAYABLE_HEADER = (*_COMMON_HEADER, "預計付款日", "案件編號", "客戶姓名", "款項項目", "受款對象",
                   "月嫂工會編號", "出款帳戶", "應付金額", "已核銷金額", "其他處理", "待付餘額", "核銷狀態")
_RECEIVABLE_HEADER = (*_COMMON_HEADER, "應收日期", "案件編號", "客戶姓名", "款項項目", "繳款對象",
                      "應收金額", "已核銷金額", "其他處理", "待收餘額", "核銷狀態")


def _style_table(sheet: Worksheet, widths: tuple[int, ...], first_money_column: int,
                 last_money_column: int, *, filter_details: bool = False) -> None:
    total_row = sheet.max_row
    sheet.freeze_panes = "A2"
    if filter_details:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(widths))}{total_row - 1}"
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row_number in (1, total_row):
        for cell in sheet[row_number]:
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="E2EDF5")
    for row in sheet.iter_rows(min_row=2, max_row=total_row,
                               min_col=first_money_column, max_col=last_money_column):
        for cell in row:
            cell.number_format = "#,##0"
            cell.alignment = Alignment(horizontal="right")


def _append_detail(sheet: Worksheet, report: MonthlyAccountingReport, *, payable: bool) -> None:
    direction = "payable" if payable else "receivable"
    sheet.append(_PAYABLE_HEADER if payable else _RECEIVABLE_HEADER)
    entries = sorted(
        ((row.month, item) for row in report.rows for item in row.items if item.direction == direction),
        key=lambda entry: (entry[0], entry[1].due_date or "", entry[1].case_no, entry[1].label, entry[1].party),
    )
    totals = [0] * 4
    for month, item in entries:
        text = [month, item.due_date or "", item.case_no, item.client_name, item.label, item.party]
        if payable:
            text.extend([item.staff_union_no or "", {"sinopac": "永豐", "taishin": "台新"}.get(item.payout_account or "", "")])
        amounts = [item.expected_ntd, item.actual_ntd, item.noncash_ntd, item.remaining_ntd]
        totals = [left + right for left, right in zip(totals, amounts)]
        sheet.append([*map(_excel_text, text), *map(_excel_ntd, amounts),
                      "已核銷" if item.remaining_ntd == 0 else "未核銷"])
    first_money = 9 if payable else 7
    sheet.append(["合計", *([None] * (first_money - 2)), *map(_excel_ntd, totals)])
    widths = (14, 16, 18, 22, 32, 24, 18, 14, 22, 22, 22, 22, 14) if payable else (
        14, 16, 18, 22, 32, 24, 22, 22, 22, 22, 14)
    _style_table(sheet, widths, first_money, first_money + 3, filter_details=True)


def build_due_monthly_accounting_workbook(report: MonthlyAccountingReport) -> Workbook:
    """Export only formal due-date items without querying or modifying accounting facts."""
    book = Workbook()
    payable = book.active
    assert isinstance(payable, Worksheet)
    payable.title = "應付明細（出）"
    _append_detail(payable, report, payable=True)
    _append_detail(book.create_sheet("應收明細（入）"), report, payable=False)

    summary = book.create_sheet("月度摘要")
    summary.append(_SUMMARY_HEADER)
    totals = [0] * 9
    for row in report.rows:
        values = [row.expected_in_ntd, row.received_ntd, row.other_in_ntd, row.remaining_in_ntd,
                  row.expected_out_ntd, row.paid_ntd, row.other_out_ntd, row.remaining_out_ntd,
                  row.expected_in_ntd - row.expected_out_ntd]
        summary.append([_excel_text(row.month), *map(_excel_ntd, values)])
        totals = [left + right for left, right in zip(totals, values)]
    summary.append(["合計", *map(_excel_ntd, totals)])
    _style_table(summary, (20, 22, 22, 22, 22, 22, 22, 22, 22, 22), 2, 10)
    summary.append([])
    for title, value in (
        ("起始月份", report.start_month),
        ("結束月份", report.end_month),
        ("案件類別", {"subsidy": "補助案件", "non_citizen": "非市民案件", "all": "全部案件"}[report.category]),
        ("資料截至", report.as_of),
        ("核銷判定", "待收付餘額為 0 顯示「已核銷」；餘額大於 0 顯示「未核銷」"),
        ("排除範圍", f"預估待付與未定撥款日待付（{report.undated_item_count} 筆）不計入正式應付明細。"),
        ("歷史人工核銷", f"{len(report.excluded_cases)} 案；不計歷史應收及銀行收付，保留正式應付"),
    ):
        summary.append([title, _excel_text(value)])
        row_number = summary.max_row
        summary.merge_cells(start_row=row_number, start_column=2, end_row=row_number, end_column=10)
        summary.cell(row_number, 1).font = Font(bold=True)
    return book
