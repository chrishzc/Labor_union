"""MONTHLY-01: due-detail and summary share the formal report cohort."""
from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.dependencies.finance_import import get_monthly_accounting_query
from api.routes.finance_statement_workspace import require_admin, router
from subsystems.finance_import.monthly_accounting import (
    MonthlyAccountingItem,
    MonthlyAccountingReport,
    MonthlyAccountingRow,
)


def _item(case, direction, due, expected, actual, other, remaining, account=None, union_no=None):
    return MonthlyAccountingItem(case, "=customer", case, direction, "+label", "@party", due,
                                 expected, actual, other, remaining, account, staff_union_no=union_no)


def _report():
    pay = _item("B", "payable", "2026-12-05", 100, 80, 20, 0, "sinopac", "002")
    pay2 = _item("A", "payable", "2026-12-05", 80, 20, 0, 60, "taishin", "001")
    receive = _item("-C", "receivable", "2026-12-04", 200, 30, 10, 160)
    receive2 = _item("D", "receivable", "2027-01-15", 90, 90, 0, 0)
    forecast = _item("FORECAST", "payable", "2026-12-06", 900, 0, 0, 900)
    undated = _item("UNDATED", "payable", None, 800, 0, 0, 800)
    row = MonthlyAccountingRow("2026-12", 200, 30, 160, 180, 100, 60, 30, 100,
                               (pay, receive, pay2), (), other_in_ntd=10, other_out_ntd=20,
                               forecast_items=(forecast,))
    row2 = MonthlyAccountingRow("2027-01", 90, 90, 0, 0, 0, 0, 90, 0, (receive2,), ())
    return MonthlyAccountingReport("2026-12", "2027-01", "all", "2027-01-01", (row, row2), (), 1,
                                   undated_payable_ntd=800, undated_items=(undated,))


def _download(report, **extra):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()

    class Application:
        def query(self, start, end, category):
            assert (start, end, category) == (report.start_month, report.end_month, report.category)
            return report

    app.dependency_overrides[get_monthly_accounting_query] = Application
    with TestClient(app) as client:
        response = client.get("/accounting/monthly/export", params={
            "start_month": report.start_month, "end_month": report.end_month,
            "category": report.category, **extra,
        })
    assert response.status_code == 200
    return load_workbook(BytesIO(response.content)), response


def test_due_export_exact_details_summary_exclusion_and_safe_text():
    book, response = _download(_report())
    assert book.sheetnames == ["應付明細（出）", "應收明細（入）", "月度摘要"]
    payable, receivable, summary = book.worksheets
    assert list(payable.values) == [
        ("到期月份", "預計付款日", "案件編號", "客戶姓名", "款項項目", "受款對象", "月嫂工會編號", "出款帳戶",
         "應付金額", "已核銷金額", "其他處理", "待付餘額", "核銷狀態"),
        ("2026-12", "2026-12-05", "A", "'=customer", "'+label", "'@party", "001", "台新", 80, 20, 0, 60, "未核銷"),
        ("2026-12", "2026-12-05", "B", "'=customer", "'+label", "'@party", "002", "永豐", 100, 80, 20, 0, "已核銷"),
        ("合計", None, None, None, None, None, None, None, 180, 100, 20, 60, None),
    ]
    assert list(receivable.values) == [
        ("到期月份", "應收日期", "案件編號", "客戶姓名", "款項項目", "繳款對象",
         "應收金額", "已核銷金額", "其他處理", "待收餘額", "核銷狀態"),
        ("2026-12", "2026-12-04", "'-C", "'=customer", "'+label", "'@party", 200, 30, 10, 160, "未核銷"),
        ("2027-01", "2027-01-15", "D", "'=customer", "'+label", "'@party", 90, 90, 0, 0, "已核銷"),
        ("合計", None, None, None, None, None, 290, 120, 10, 160, None),
    ]
    assert list(summary.values)[:4] == [
        ("月份", "應收", "已收", "收款其他處理", "待收", "應付", "已付", "付款其他處理", "待付", "應收減應付"),
        ("2026-12", 200, 30, 10, 160, 180, 100, 20, 60, 20),
        ("2027-01", 90, 90, 0, 0, 0, 0, 0, 0, 90),
        ("合計", 290, 120, 10, 160, 180, 100, 20, 60, 110),
    ]
    metadata = {row[0]: row[1] for row in list(summary.values)[5:] if row[0]}
    assert metadata["案件類別"] == "全部案件"
    assert "1 筆" in metadata["排除範圍"]
    assert "預估" in metadata["排除範圍"]
    assert payable.auto_filter.ref == "A1:M3"
    assert receivable.auto_filter.ref == "A1:K3"
    assert all(sheet.freeze_panes == "A2" for sheet in book.worksheets)
    for sheet, money_cell, total_cell in ((payable, "I2", "I4"), (receivable, "G2", "G4"), (summary, "B2", "B4")):
        assert sheet[money_cell].number_format == "#,##0"
        assert sheet[money_cell].alignment.horizontal == "right"
        assert sheet["A1"].font.bold and sheet[total_cell].font.bold
    assert payable["D2"].data_type == "s"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == 'attachment; filename="monthly-accounting-2026-12_2027-01.xlsx"'


def test_due_export_empty_details_and_large_numbers():
    large = 10**15 + 123
    item = _item("BIG", "receivable", "2026-12-04", large, 0, 0, large)
    row = MonthlyAccountingRow("2026-12", large, 0, large, 0, 0, 0, 0, 0, (item,), ())
    report = MonthlyAccountingReport("2026-12", "2026-12", "subsidy", "2026-12-01", (row,), (), 0)
    book, response = _download(report)
    assert response.headers["content-disposition"] == 'attachment; filename="monthly-accounting-2026-12.xlsx"'
    payable, receivable, summary = book.worksheets
    assert payable.auto_filter.ref == "A1:M1"
    assert list(payable.values)[-1] == ("合計", None, None, None, None, None, None, None, 0, 0, 0, 0, None)
    assert receivable["G2"].value == receivable["G3"].value == summary["B3"].value == str(large)


def test_cash_export_retains_original_contract():
    book, response = _download(_report(), basis="cash")
    assert book.sheetnames == ["實際收支", "已核銷六項", "統計口徑", "差額認列（確認月份）"]
    assert list(book.active.values)[-1] == ("合計", 120, 100, 20)
    assert response.headers["content-disposition"] == 'attachment; filename="monthly-accounting.xlsx"'
