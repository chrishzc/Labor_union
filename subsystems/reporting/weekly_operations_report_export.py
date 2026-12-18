"""
File: weekly_operations_report_export.py
Description: 將營運週報輸出為完全對齊 Excel 模板的三分頁 XLSX。
"""

from __future__ import annotations

from io import BytesIO

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from domains.orders.lifecycle import OrderLifecycleStatus
from subsystems.reporting.weekly_operations_report_query import (
    WeeklyCaseRow,
    WeeklyCaseTotals,
    WeeklyOperationsReport,
    WeeklySubsidyRow,
)


SHEET_NAMES = ("週報案件受理總表", "補助案件統計表", "每周服務中說明")
_CASE_LAST_COLUMN = 26
_CASE_CANCEL_REASON_COLUMN = 25

_HEADER_FILL = PatternFill(fill_type="solid", fgColor="D9EAF7")
_YELLOW_FILL = PatternFill(fill_type="solid", fgColor="FFFF00")
_METRIC_FILL = PatternFill(fill_type="solid", fgColor="FEC2FB")
_BORDER_THIN = Border(
    left=Side(style="thin", color="D0D0D0"),
    right=Side(style="thin", color="D0D0D0"),
    top=Side(style="thin", color="D0D0D0"),
    bottom=Side(style="thin", color="D0D0D0"),
)
_SERVICE_BORDER = Border(
    left=Side(style="thin", color="4B4B4B"),
    right=Side(style="thin", color="4B4B4B"),
    top=Side(style="thin", color="4B4B4B"),
    bottom=Side(style="thin", color="4B4B4B"),
)

SERVICE_HEADERS = (
    "週數", "序號", "市府案號", "雇主", "服務人員", "每週起始日",
    "每週結束日", "服務時數", "每周工作日數", "每周工時", "結案",
)


def export_weekly_operations_report(report: WeeklyOperationsReport) -> bytes:
    workbook = Workbook()

    # 1. 週報案件受理總表
    ws_case = workbook.active
    ws_case.title = SHEET_NAMES[0]
    _build_case_sheet(ws_case, report)

    # 2. 補助案件統計表
    ws_subsidy = workbook.create_sheet(SHEET_NAMES[1])
    _build_subsidy_sheet(ws_subsidy, report)

    # 3. 每周服務中說明
    ws_service = workbook.create_sheet(SHEET_NAMES[2])
    _build_service_sheet(ws_service, report)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _build_case_sheet(ws, report: WeeklyOperationsReport) -> None:
    # R1: 報表期間註記
    ws.append(("報表期間", report.period_label))
    ws.cell(row=1, column=1).font = Font(bold=True)
    ws.cell(row=1, column=2).font = Font(bold=True)

    # R2: 表頭第一層
    h1 = [
        "平台序號", "年度月份", None, "週報週數", "申請人",
        "推廣次數", "詢問人次", "平台案件申請數",
        "市民案件審核", None,
        "社福案件審核", None,
        "原住民案件審核", None,
        "申請案件狀況", None, None, None,
        "服務天數", "每日服務時數", "預計服務開始日期", "預計服務結束日期", "服務狀況", "區域", "取消原因", "備註",
    ]
    ws.append(h1)

    # R3: 表頭第二層
    h2 = [
        None, None, None, None, None,
        None, None, None,
        "一般市民符合", "一般市民不符合",
        "補助市民符合", "補助市民不符合",
        "原住民符合", "原住民不符合",
        "訂單成立", "洽談中", "取消", "審核不符合",
        None, None, None, None, None, None, None, None,
    ]
    ws.append(h2)

    # 合併雙層表頭單元格
    for col_letter in ["A", "D", "E", "F", "G", "H",
                       *(get_column_letter(c) for c in range(19, _CASE_LAST_COLUMN + 1))]:
        ws.merge_cells(f"{col_letter}2:{col_letter}3")
    ws.merge_cells("B2:C3")
    ws.merge_cells("I2:J2")
    ws.merge_cells("K2:L2")
    ws.merge_cells("M2:N2")
    ws.merge_cells("O2:R2")

    # 樣式表頭
    for r in (2, 3):
        for c in range(1, _CASE_LAST_COLUMN + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = Font(bold=True)
            cell.fill = _HEADER_FILL
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = _BORDER_THIN

    # 年度累計固定在表頭下方；週資料與欄位維持既有格式。
    for total in report.annual_totals:
        _append_case_totals(ws, total)
    monthly_totals = {(total.year, total.month): total for total in report.monthly_subtotals}
    rows_by_week: dict[object, list[WeeklyCaseRow]] = {}
    undated_rows: list[WeeklyCaseRow] = []
    for row in report.case_rows:
        if row.week_start_date is None:
            undated_rows.append(row)
        else:
            rows_by_week.setdefault(row.week_start_date, []).append(row)

    groups = [
        (metric.week_start_date, f"{metric.week_start_date.isoformat()} ~ {metric.week_end_date.isoformat()}", metric, rows_by_week.pop(metric.week_start_date, []))
        for metric in report.weekly_metrics
    ]
    groups.extend(
        (week_start, rows[0].week_label, None, rows)
        for week_start, rows in sorted(rows_by_week.items())
    )
    groups.sort(key=lambda group: group[0])
    if undated_rows:
        groups.append((None, "日期未登錄", None, undated_rows))

    for group_index, (week_start, label, metric, actual_rows) in enumerate(groups):
        start_row = ws.max_row + 1
        promo_val = metric.promotion_count if metric is not None else None
        inq_val = metric.inquiry_count if metric is not None else None
        group_rows: list[WeeklyCaseRow | None] = actual_rows or [None]

        for idx, row in enumerate(group_rows):
            p_cell_val = (promo_val if promo_val is not None else "未登錄") if idx == 0 else None
            i_cell_val = (inq_val if inq_val is not None else "未登錄") if idx == 0 else None
            w_cell_val = label if idx == 0 else ""

            ws.append([
                row.serial_number if row else "",
                row.month_label if row else "",
                (row.application_date_roc or (row.application_date.isoformat() if row.application_date else "")) if row else "",
                w_cell_val,
                row.applicant_name if row else "",
                p_cell_val, i_cell_val, 1 if row else "",
                row.general_eligible or "" if row else "", row.general_ineligible or "" if row else "",
                row.subsidized_eligible or "" if row else "", row.subsidized_ineligible or "" if row else "",
                row.indigenous_eligible or "" if row else "", row.indigenous_ineligible or "" if row else "",
                row.order_established or "" if row else "",
                row.negotiating or "" if row else "",
                row.cancelled or "" if row else "",
                row.review_rejected or "" if row else "",
                row.service_days if row and row.service_days is not None else "",
                row.service_hours_per_day if row and row.service_hours_per_day is not None else "",
                row.planned_start_date.isoformat() if row and row.planned_start_date else "",
                row.planned_end_date.isoformat() if row and row.planned_end_date else "",
                row.service_status if row else "",
                (row.district or "") if row else "",
                row.cancel_reason if row else None,
                "",  # 備註欄保持空白供工會自行操作
            ])
            curr_r = ws.max_row
            for c in range(1, _CASE_LAST_COLUMN + 1):
                cell = ws.cell(row=curr_r, column=c)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = _BORDER_THIN
                if c in (6, 7):
                    cell.fill = _METRIC_FILL
                    if idx == 0:
                        cell.font = Font(bold=True)
            if row and row.cancel_reason is not None:
                reason_cell = ws.cell(row=curr_r, column=_CASE_CANCEL_REASON_COLUMN)
                reason_cell.data_type = "s"  # 以文字儲存使用者輸入，避免 Excel 將它當成公式。
                reason_cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        end_row = ws.max_row
        if end_row > start_row:
            ws.merge_cells(f"D{start_row}:D{end_row}")
            ws.merge_cells(f"F{start_row}:F{end_row}")
            ws.merge_cells(f"G{start_row}:G{end_row}")
            ws.cell(row=start_row, column=4).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(row=start_row, column=6).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(row=start_row, column=7).alignment = Alignment(horizontal="center", vertical="center")

        # 小計必須在該月最後一組週資料及其合併儲存格之後。
        if week_start is not None:
            month_key = (week_start.year, week_start.month)
            next_week = groups[group_index + 1][0] if group_index + 1 < len(groups) else None
            if next_week is None or (next_week.year, next_week.month) != month_key:
                _append_case_totals(ws, monthly_totals[month_key])

    ws.freeze_panes = f"A{4 + len(report.annual_totals)}"
    _auto_fit_columns(ws, min_col=1, max_col=_CASE_LAST_COLUMN)
    ws.column_dimensions[get_column_letter(_CASE_CANCEL_REASON_COLUMN)].width = 32


def _append_case_totals(ws, total: WeeklyCaseTotals) -> None:
    label = (
        f"{total.year - 1911}年度累計" if total.month is None
        else f"{total.year - 1911}年{total.month}月小計"
    )
    ws.append([
        label, None, None, None, None,
        total.promotion_count if total.promotion_count is not None else "未完整登錄",
        total.inquiry_count if total.inquiry_count is not None else "未完整登錄",
        total.application_count,
        total.general_eligible_count, total.general_ineligible_count,
        total.subsidized_eligible_count, total.subsidized_ineligible_count,
        total.indigenous_eligible_count, total.indigenous_ineligible_count,
        total.order_established_count, total.negotiating_count, total.cancelled_count,
        total.review_rejected_count,
    ])
    row_number = ws.max_row
    ws.merge_cells(start_row=row_number, start_column=1, end_row=row_number, end_column=5)
    ws.cell(row=row_number, column=1).comment = Comment(
        f"案件統計期間：{total.start_date}～{total.end_date}。"
        "整週按星期一歸月／年；推廣與詢問每週僅計一次，任一週未登錄時合計標示未完整登錄。"
        "HCM 審核不符合優先列入審核不符合，每案最多計入一個狀況欄。訂單成立含服務中與完成。",
        "系統",
    )
    for column in range(1, _CASE_LAST_COLUMN + 1):
        cell = ws.cell(row=row_number, column=column)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="262626")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER_THIN


def _append_subsidy_partition_rows(ws, rows: list[WeeklySubsidyRow], identity_label: str) -> None:
    for idx, row in enumerate(rows, start=1):
        ws.append([
            idx,
            row.case_no,
            f"({row.application_roc_year if row.application_roc_year is not None else '—'}){identity_label}",
            idx,
            row.case_no,
            row.service_start.isoformat() if row.service_start else "",
            row.service_end.isoformat() if row.service_end else "",
            row.subsidy_hours,
            row.subsidy_days,
            row.notes or "",
            row.subsidy_amount_ntd,
            row.unit_price_ntd,
            row.reconciliation_status or "",
            row.claim_period_label or "",
            row.district or "",
            row.employer_name or "",
            "、".join(row.assigned_staff_names) if row.assigned_staff_names else (row.staff_name or ""),
        ])
        curr_r = ws.max_row
        for c in range(1, 18):
            cell = ws.cell(row=curr_r, column=c)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = _BORDER_THIN
        ws.cell(row=curr_r, column=2).number_format = "@"
        ws.cell(row=curr_r, column=5).number_format = "@"


def _append_subsidy_partition_section(
    ws,
    section_title: str,
    rows: list[WeeklySubsidyRow],
    identity_label: str,
) -> None:
    total_count = len(rows)
    ws.append([None, None, f"{section_title}: {total_count}案", None, None, f"{section_title}:", total_count, "案", "合計", None, None, None, "結案", "年度季度", "區域", "客戶姓名", "綁定的月嫂姓名"])
    sep_row = ws.max_row
    ws.merge_cells(f"I{sep_row}:J{sep_row}")
    for c in range(1, 18):
        cell = ws.cell(row=sep_row, column=c)
        cell.font = Font(bold=True)
        cell.fill = _YELLOW_FILL
        cell.border = _BORDER_THIN
    rows_start = ws.max_row + 1
    _append_subsidy_partition_rows(ws, rows, identity_label)
    rows_end = ws.max_row
    ws.cell(row=sep_row, column=11, value=f"=SUM(K{rows_start}:K{rows_end})" if rows_end >= rows_start else 0)


def _build_subsidy_sheet(ws, report: WeeklyOperationsReport) -> None:
    roc_year = report.end_date.year - 1911

    by_kind: dict[str, list[WeeklySubsidyRow]] = {"general": [], "subsidized": [], "indigenous": []}
    for partition in report.subsidy_partitions:
        by_kind.setdefault(partition.citizen_kind, []).extend(partition.rows)
    general_rows = by_kind["general"]
    subsidized_rows = by_kind["subsidized"]
    indigenous_rows = by_kind["indigenous"]

    previous_gen_count, previous_gen_amount = _subsidy_year_totals(general_rows, roc_year - 1)
    current_gen_count, current_gen_amount = _subsidy_year_totals(general_rows, roc_year)
    previous_sub_count, previous_sub_amount = _subsidy_year_totals(subsidized_rows, roc_year - 1)
    current_sub_count, current_sub_amount = _subsidy_year_totals(subsidized_rows, roc_year)
    previous_ind_count, previous_ind_amount = _subsidy_year_totals(indigenous_rows, roc_year - 1)
    current_ind_count, current_ind_amount = _subsidy_year_totals(indigenous_rows, roc_year)

    # R1~R6: 三軌兩年度看板區
    ws.append([None, None, None, None, None, f"{roc_year - 1}市民總計:", previous_gen_count, "案", "合計", None, previous_gen_amount])
    ws.append([f"{roc_year}年度 服務補助案件暨經費 統計明細", None, None, None, None, f"{roc_year}市民總計:", current_gen_count, "案", "合計", None, current_gen_amount])
    ws.append([None, None, None, None, None, f"{roc_year - 1}社福總計:", previous_sub_count, "案", "合計", None, previous_sub_amount])
    ws.append([None, None, None, None, None, f"{roc_year}社福總計:", current_sub_count, "案", "合計", None, current_sub_amount])
    ws.append([None, None, None, None, None, f"{roc_year - 1}原住民總計:", previous_ind_count, "案", "合計", None, previous_ind_amount])
    ws.append([None, None, None, None, None, f"{roc_year}原住民總計:", current_ind_count, "案", "合計", None, current_ind_amount])

    ws.merge_cells("A2:E2")
    for row_number in range(1, 7):
        ws.merge_cells(f"I{row_number}:J{row_number}")
        ws.cell(row=row_number, column=11).font = Font(bold=True)

    ws.cell(row=2, column=1).font = Font(bold=True, size=14)
    ws.cell(row=2, column=1).alignment = Alignment(horizontal="center", vertical="center")

    # R7: 表頭
    headers = (
        "序號", "  ", " ", "年度接案", "訂單號碼",
        "起日", "訖日", "補助時數", "補助天數", "每日服務時數",
        "補助款金額", "單價", "結案", "年度季度", "區域",
        "客戶姓名", "綁定的月嫂姓名",
    )
    ws.append(headers)
    header_row = ws.max_row
    for c in range(1, 18):
        cell = ws.cell(row=header_row, column=c)
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = _BORDER_THIN

    _append_subsidy_partition_rows(ws, general_rows, "一般市民")
    _append_subsidy_partition_section(ws, "社福市民總計", subsidized_rows, "社福補助")
    ws.append([])
    _append_subsidy_partition_section(ws, "原住民總計", indigenous_rows, "原住民")

    ws.append([])
    ws.append(["季度金額統計"])
    summary_title_row = ws.max_row
    ws.cell(row=summary_title_row, column=1).font = Font(bold=True)
    quarter_rows = _subsidy_quarter_totals(
        general_rows + subsidized_rows + indigenous_rows, roc_year
    )
    quarter_start_row = summary_title_row + 1
    for reconciliation_year, quarter, amount in quarter_rows:
        ws.append([f"{reconciliation_year - 1911}年第{quarter}季"])
        summary_row = ws.max_row
        ws.merge_cells(f"A{summary_row}:J{summary_row}")
        ws.cell(row=summary_row, column=11, value=amount)
        for column in range(1, 12):
            cell = ws.cell(row=summary_row, column=column)
            cell.border = _BORDER_THIN
            cell.alignment = Alignment(horizontal="center", vertical="center")
    quarter_end_row = ws.max_row

    ws.append(["合計"])
    total_row = ws.max_row
    ws.merge_cells(f"A{total_row}:J{total_row}")
    total_value = f"=SUM(K{quarter_start_row}:K{quarter_end_row})" if quarter_rows else 0
    ws.cell(row=total_row, column=11, value=total_value)
    for column in range(1, 12):
        cell = ws.cell(row=total_row, column=column)
        cell.font = Font(bold=True)
        cell.border = _BORDER_THIN
        cell.alignment = Alignment(horizontal="center", vertical="center")

    ws.freeze_panes = "A8"
    _auto_fit_columns(ws, min_col=1, max_col=17)


def _subsidy_year_totals(
    rows: list[WeeklySubsidyRow],
    application_roc_year: int,
) -> tuple[int, int]:
    matched = [row for row in rows if row.application_roc_year == application_roc_year]
    return len(matched), sum(row.subsidy_amount_ntd for row in matched)


def _subsidy_quarter_totals(
    rows: list[WeeklySubsidyRow],
    report_roc_year: int,
) -> list[tuple[int, int, int]]:
    report_year = report_roc_year + 1911
    totals = {(report_year, quarter): 0 for quarter in range(1, 5)}
    for row in rows:
        if row.service_end is None:
            continue
        reconciliation_year = row.service_end.year
        quarter = (row.service_end.month - 1) // 3 + 1
        totals[(reconciliation_year, quarter)] = (
            totals.get((reconciliation_year, quarter), 0) + row.subsidy_amount_ntd
        )
    return [
        (reconciliation_year, quarter, amount)
        for (reconciliation_year, quarter), amount in sorted(totals.items())
    ]


def _build_service_sheet(ws, report: WeeklyOperationsReport) -> None:
    # R1: 標題
    ws.append(["服務總表-案件服務中說明(每周)"])
    ws.merge_cells("A1:K1")
    ws.cell(row=1, column=1).font = Font(bold=True, size=14)
    ws.cell(row=1, column=1).alignment = Alignment(horizontal="left", vertical="center")
    _configure_service_sheet(ws)

    if not report.service_rows:
        ws.append(SERVICE_HEADERS)
        for c in range(1, 12):
            cell = ws.cell(row=2, column=c)
            cell.font = Font(bold=True)
            cell.fill = PatternFill(fill_type="solid", fgColor="F4B6C2") if c == 11 else PatternFill()
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = _SERVICE_BORDER
        ws.row_dimensions[2].height = 30
        ws.freeze_panes = "A3"
        return

    # 依星期一至星期日分組
    groups: dict[str, list] = {}
    for r in report.service_rows:
        label = r.week_label
        groups.setdefault(label, []).append(r)

    for label, rows in groups.items():
        # 每一週區塊開始前插入同一組服務明細表頭。
        header_row_idx = ws.max_row + 1
        ws.append(SERVICE_HEADERS)
        for c in range(1, 12):
            cell = ws.cell(row=header_row_idx, column=c)
            cell.font = Font(bold=True)
            cell.fill = PatternFill(fill_type="solid", fgColor="F4B6C2") if c == 11 else PatternFill()
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = _SERVICE_BORDER
        ws.row_dimensions[header_row_idx].height = 30

        data_start_row = ws.max_row + 1
        for idx, r in enumerate(rows, start=1):
            p_start_str = _service_date(r.period_start_date) if r.period_start_date else ""
            p_end_str = _service_date(r.period_end_date) if r.period_end_date else ""
            ws.append([
                _service_week_number(r.period_start_date) if r.period_start_date else "",
                idx,
                r.case_no,
                r.client_name,
                r.staff_name,
                p_start_str,
                p_end_str,
                r.service_hours_per_day if r.service_hours_per_day is not None else "",
                r.weekly_work_days,
                r.weekly_hours if r.weekly_hours is not None else "",
                "結案" if r.completed else "",
            ])
            curr_r = ws.max_row
            for c in range(1, 12):
                cell = ws.cell(row=curr_r, column=c)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = _SERVICE_BORDER
            if r.service_hours_per_day is None:
                ws.cell(row=curr_r, column=8).comment = Comment(
                    "每日服務時數缺值，已保留服務日數；每周工時無法計算。",
                    "系統",
                )
            if r.data_quality_codes:
                quality_labels = {
                    "service_hours_per_day_missing": "每日服務時數缺值",
                    "service_period_missing": "正式服務期間缺值",
                }
                warning = "、".join(
                    quality_labels.get(code, code)
                    for code in r.data_quality_codes
                )
                ws.cell(row=curr_r, column=3).comment = Comment(
                    f"資料待補：{warning}。此列已保留可得明細。",
                    "系統",
                )

        data_end_row = ws.max_row
        if data_end_row >= data_start_row:
            if data_end_row > data_start_row:
                ws.merge_cells(f"A{data_start_row}:A{data_end_row}")
            ws.cell(row=data_start_row, column=1).alignment = Alignment(horizontal="center", vertical="center")

    ws.freeze_panes = "A3"


def _configure_service_sheet(ws) -> None:
    widths = (8, 8, 14, 14, 14, 14, 14, 12, 12, 12, 12)
    for column, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def _service_week_number(week_start_date) -> str:
    """Return the screenshot's month/week display label without changing week grouping."""
    return f"{week_start_date.month}-{((week_start_date.day - 1) // 7) + 1}"


def _service_date(value) -> str:
    return f"{value.year}/{value.month}/{value.day}"


def _auto_fit_columns(worksheet, min_col: int, max_col: int) -> None:
    for c in range(min_col, max_col + 1):
        col_letter = get_column_letter(c)
        worksheet.column_dimensions[col_letter].width = 15


__all__ = ["SHEET_NAMES", "SERVICE_HEADERS", "export_weekly_operations_report"]
