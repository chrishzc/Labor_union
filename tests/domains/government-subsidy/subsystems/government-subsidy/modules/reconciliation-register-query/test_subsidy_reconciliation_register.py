"""
File: test_subsidy_reconciliation_register.py
Description: 驗證政府補助季度、年度核銷與營運報表三軌分區之唯讀公式契約。
"""
import sqlite3
from datetime import date
from decimal import Decimal
from io import BytesIO
import pytest

from openpyxl import load_workbook

from domains.government_subsidy.claim_schedule import project_claim_schedule
from subsystems.government_subsidy import reconciliation_register_query as register


def test_invalid_effective_schedule_is_unknown_and_cannot_be_exported_as_payable_subsidy():
    source = {"case_no":"SYNTHETIC", "identity_status":"一般市民", "order_status":"服務中",
              "service_days":6, "service_hours_per_day":8, "payroll_hourly_rate_ntd":300,
              "actual_start_date":date(2026,10,19), "actual_end_date":date(2026,10,24)}
    assert register.project_receivable_estimate(source).amount_ntd == 7200
    invalid = {**source,"scheduling_source_invalid":1}
    estimate = register.project_receivable_estimate(invalid)
    assert estimate.amount_ntd is None
    assert estimate.unavailable_reason == "scheduling_effective_generation_invalid"
    with pytest.raises(ValueError,match="scheduling_effective_generation_invalid"):
        register._to_register_row(invalid)


def test_receivable_estimate_reuses_caps_and_frozen_rates_and_never_fills_unknowns_with_zero():
    general = {"identity_status": "一般市民", "order_status": "服務中", "service_days": 20, "service_hours_per_day": 8, "payroll_hourly_rate_ntd": 300}
    assert register.project_receivable_estimate(general).amount_ntd == 12000
    assert register.project_receivable_estimate({**general, "identity_status": "補助市民", "payroll_hourly_rate_ntd": 350}).amount_ntd == 42000
    assert register.project_receivable_estimate({**general, "service_days": 1}).amount_ntd == 1200
    assert register.project_receivable_estimate({**general, "survey_details": {"特殊計費:胎數": "雙胞胎"}}).amount_ntd == 18000
    for key, value, reason in [("payroll_hourly_rate_ntd", None, "rate_snapshot_missing"), ("service_days", None, "service_volume_pending"), ("service_hours_per_day", 0, "service_volume_pending"), ("identity_status", None, "eligibility_pending")]:
        estimate = register.project_receivable_estimate({**general, key: value})
        assert estimate.amount_ntd is None and estimate.unavailable_reason == reason


def test_claim_schedule_uses_service_quarter_and_crosses_year_without_fabricating_a_day():
    assert project_claim_schedule(date(2026, 7, 1)) == (3, 2026, 10)
    assert project_claim_schedule(date(2026, 9, 30)) == (3, 2026, 10)
    assert project_claim_schedule(date(2026, 12, 31)) == (4, 2027, 1)
    assert project_claim_schedule(None) is None


def test_register_partitions_legacy_identity_by_bound_rule_without_changing_cap_or_amount():
    source = {"case_no":"OLD", "identity_status":"補助市民", "order_status":"訂單成立",
              "service_days":20, "service_hours_per_day":8, "payroll_hourly_rate_ntd":300,
              "actual_start_date":date(2026,10,1), "actual_end_date":date(2026,10,20),
              "pricing_active":1, "pricing_rule":"citizen", "pricing_subsidy_hours":"40", "pricing_payroll_covered":300}
    row = register._to_register_row(source)
    assert (row['補助資格'], row['補助時數'], row['補助款金額']) == ('一般市民', Decimal(40), Decimal(12000))
    assert register._partition_rows([row]) == ([row], [])
    row = register._to_register_row({**source, 'identity_status':'社福', 'pricing_rule':'social', 'pricing_subsidy_hours':'120', 'pricing_payroll_covered':350})
    assert (row['補助資格'], row['補助時數'], row['補助款金額']) == ('補助市民', Decimal(120), Decimal(42000))
    assert register._partition_rows([row]) == ([], [row])


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params):
        self.executed.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows):
        self.cursor_instance = FakeCursor(rows)
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def _order_row(**overrides):
    row = {
        "case_no": "115000002", "identity_status": "一般市民",
        "actual_start_date": date(2026, 3, 1), "actual_end_date": date(2026, 3, 20),
        "service_days": 20, "service_hours_per_day": Decimal("8"),
        "order_status": "訂單完成",
        "employer_name": "王小明", "employer_address": "台北市中正區",
        "staff_name": "月嫂甲", "survey_details": {"身分證字號": "A123456789"},
        "payroll_hourly_rate_ntd": Decimal("300"),
    }
    row.update(overrides)
    if "payroll_hourly_rate_ntd" not in overrides and row["identity_status"] == "補助市民":
        row["payroll_hourly_rate_ntd"] = Decimal("350")
    return row


def test_established_unserved_is_zero_without_registered_volume_or_missing_rate_fallback():
    source = _order_row(
        order_status="成立後未服務", service_days=30,
        historical_actual_service_hours=240, official_service_days=10,
        payroll_hourly_rate_ntd=None,
    )
    assert register.project_receivable_estimate(source) == register.SubsidyReceivableEstimate(0, None)
    assert register.project_receivable_estimate({"order_status": "成立後未服務"}) == register.SubsidyReceivableEstimate(0, None)
    assert register._service_volume(source, Decimal(8), Decimal(30)) == (Decimal(0), 0)
    assert register._to_register_row(source) is None
    assert "成立後未服務" not in register.ESTABLISHED_ORDER_STATUSES


def test_quarterly_register_includes_established_orders_without_claim_batch():
    connection = FakeConnection([
        _order_row(
            order_status="歷史訂單－服務完成",
        ),
        _order_row(
            case_no="115000001", identity_status="補助市民",
            actual_start_date=date(2025, 12, 1), actual_end_date=date(2026, 1, 1),
            employer_name="陳小美", employer_address="新北市板橋區",
            staff_name="月嫂乙", survey_details='{"身分證字號": "B223456789"}',
            service_days=15, service_hours_per_day=Decimal("8"),
        ),
        _order_row(case_no="115000099", actual_end_date=date(2026, 4, 1)),
    ])
    result = register.build_quarterly_subsidy_register(2026, 1, lambda: connection)

    assert [row["\u5e02\u5e9c\u8a02\u55ae\u865f\u78bc"] for row in result["general_citizen_rows"]] == ["115000002"]
    assert [row["\u5e02\u5e9c\u8a02\u55ae\u865f\u78bc"] for row in result["subsidized_citizen_rows"]] == ["115000001"]
    assert result["general_citizen_rows"][0]["補助天數"] == Decimal("10.00")
    assert result["general_citizen_rows"][0]["補助款金額"] == Decimal("12000")
    assert result["general_citizen_rows"][0]["服務人員"] == "月嫂甲"
    assert result["general_citizen_rows"][0]["身分證字號"] == "A123456789"
    assert result["subsidized_citizen_rows"][0]["\u7c3d\u9818"] == ""
    assert connection.closed is True
    assert "INSERT" not in connection.cursor_instance.executed[0][0].upper()
    assert "c.identity_status" in connection.cursor_instance.executed[0][0]
    assert "clients.identity_status" not in connection.cursor_instance.executed[0][0]
    assert "JOIN clients c ON c.id = o.client_id" in connection.cursor_instance.executed[0][0]
    assert "c.case_no = o.case_no" not in connection.cursor_instance.executed[0][0]
    assert "subsidy_claim_batches" not in connection.cursor_instance.executed[0][0]
    assert "LEFT JOIN case_payroll_rate_policy_snapshots" in connection.cursor_instance.executed[0][0]
    assert "LEFT JOIN historical_service_day_projections" in connection.cursor_instance.executed[0][0]
    assert "o.status IN (%s, %s, %s, %s, %s, %s, %s, %s)" in connection.cursor_instance.executed[0][0]
    from infrastructure.mysql.accounting_due_date import effective_end_date_sql

    end_sql = effective_end_date_sql("o")
    sql = connection.cursor_instance.executed[0][0]
    assert f"{end_sql} AS actual_end_date" in sql
    assert f"{end_sql} >= %s" in sql and f"{end_sql} < %s" in sql
    assert connection.cursor_instance.executed[0][1] == (
        "訂單成立", "服務中", "訂單完成", "訂單取消",
        "歷史訂單－未服務", "歷史訂單－服務中",
        "歷史訂單－服務完成", "歷史訂單－帳務完成",
        "一般市民", "補助市民",
        date(2026, 1, 1), date(2026, 4, 1),
    )

    workbook = load_workbook(BytesIO(result["xlsx_bytes"]))
    worksheet = workbook["\u5206\u5b63\u6838\u92b7"]
    assert worksheet.cell(row=1, column=1).value == "一般市民"
    assert worksheet.cell(row=2, column=15).value == "\u7c3d\u9818"
    assert worksheet.cell(row=3, column=7).number_format == "0.00"
    assert worksheet.cell(row=5, column=1).value == "補助市民"


def test_annual_summary_uses_established_orders_and_repairs_legacy_key():
    legacy_key = "\u8eab\u5206\u8b49\u5b57\u865f".encode("utf-8").decode("latin1")
    connection = FakeConnection([
        _order_row(
            case_no="115000010", actual_start_date="2026-07-01",
            actual_end_date="2026-07-20", employer_name="林太太",
            employer_address="桃園市", staff_name="月嫂丙",
            survey_details={legacy_key: "C123456789"},
            order_status="歷史訂單－帳務完成",
        ),
    ])

    result = register.build_annual_subsidy_summary(2026, lambda: connection)
    row = result["general_citizen_rows"][0]
    assert row["\u8eab\u5206\u8b49\u5b57\u865f"] == "C123456789"
    assert result["subsidized_citizen_rows"] == []
    assert connection.cursor_instance.executed[0][1][:8] == register.ESTABLISHED_ORDER_STATUSES
    assert connection.cursor_instance.executed[0][1][-2:] == (
        date(2026, 1, 1), date(2027, 1, 1),
    )

    workbook = load_workbook(BytesIO(result["xlsx_bytes"]))
    worksheet = workbook["\u5e74\u5ea6\u7e3d\u8868"]
    values = [cell.value for cell in worksheet["A"]]
    assert "補助市民" not in values
    assert worksheet.max_column == 10


def test_operations_report_annual_rows_select_current_and_prior_year_carry_in_without_claim_batch():
    connection = FakeConnection([
        _order_row(
            case_no="115000001",
            actual_end_date=date(2026, 3, 20),
        ),
        _order_row(
            case_no="115000002",
            identity_status="補助市民",
            actual_end_date=date(2027, 1, 15),
        ),
        _order_row(
            case_no="114000003",
            actual_start_date=date(2025, 12, 20),
            actual_end_date=date(2026, 5, 10),
            order_status="歷史訂單－服務完成",
        ),
        _order_row(
            case_no="114000004",
            actual_end_date=date(2025, 12, 20),
        ),
        _order_row(
            case_no="113000005",
            actual_end_date=date(2026, 5, 10),
            payroll_hourly_rate_ntd=None,
        ),
        _order_row(
            case_no="115100006",
            actual_end_date=date(2026, 5, 10),
        ),
    ])

    result = register.build_operations_report_annual_subsidy_rows(
        2026,
        lambda: connection,
    )

    general_rows = result["general_citizen_rows"]
    assert [row["市府訂單號碼"] for row in general_rows] == ["114000003", "115000001"]
    assert [row["核銷月份"] for row in general_rows] == ["2026年第二季", "2026年第一季"]
    assert general_rows[0]["核銷狀態"] == "結案"
    subsidized_rows = result["subsidized_citizen_rows"]
    assert [row["市府訂單號碼"] for row in subsidized_rows] == ["115000002"]
    assert subsidized_rows[0]["核銷月份"] == "2027年第一季"
    sql, params = connection.cursor_instance.executed[0]
    assert "subsidy_claim_batches" not in sql
    assert "current_revision" not in sql
    assert "o.status IN (%s, %s, %s, %s, %s, %s, %s, %s, %s)" in sql
    assert params == (
        "訂單成立",
        "服務中",
        "訂單完成",
        "訂單取消",
        "歷史訂單－未服務",
        "歷史訂單－服務中",
        "歷史訂單－服務完成",
        "歷史訂單－帳務完成",
        "成立後未服務",
        "一般市民",
        "補助市民",
    )


def test_operations_report_counts_established_unserved_once_with_zero_subsidy_without_claim():
    unserved = _order_row(
        case_no="115000010", order_status="成立後未服務", identity_status="補助市民",
        service_days=30, official_service_days=0,
        payroll_hourly_rate_ntd=None, pricing_active=1, pricing_rule="social",
        pricing_subsidy_hours=None,
    )
    prior_year = {**unserved, "case_no": "114000011", "actual_end_date": date(2026, 10, 1)}
    excluded = [
        {**unserved, "case_no": "115000012", "order_status": "訂單取消"},
        {**unserved, "case_no": "115000013", "identity_status": "非市民"},
        {**unserved, "case_no": "114000014", "actual_end_date": date(2025, 12, 31)},
        {**unserved, "case_no": "115000016", "actual_end_date": None},
        _order_row(
            case_no="115000017", order_status="歷史訂單－未服務",
            historical_actual_service_hours=0, historical_actual_service_days=0,
        ),
    ]
    completed = _order_row(case_no="115000015")
    sources = [unserved, unserved.copy(), prior_year, completed, *excluded]
    conn = FakeConnection(sources)
    result = register.build_operations_report_annual_subsidy_rows(2026, lambda: conn)
    assert register.build_operations_report_annual_subsidy_rows(2026, lambda: FakeConnection(sources)) == result
    rows = result["subsidized_citizen_rows"]
    assert [row["市府訂單號碼"] for row in rows] == ["114000011", "115000010"]
    assert [row["核銷月份"] for row in rows] == ["2026年第四季", "2026年第一季"]
    assert all(row["核銷狀態"] == "成立後未服務" for row in rows)
    assert all(row[key] == 0 for row in rows for key in (
        "補助時數", "補助天數", "服務天數", "補助款金額", "單價",
    ))
    general, = result["general_citizen_rows"]
    assert (general["市府訂單號碼"], general["補助款金額"]) == ("115000015", Decimal(12000))
    assert result["indigenous_citizen_rows"] == []
    assert "成立後未服務" in conn.cursor_instance.executed[0][1]

    quarterly_conn = FakeConnection([unserved, completed])
    annual_conn = FakeConnection([unserved, completed])
    quarterly = register.build_quarterly_subsidy_register(2026, 1, lambda: quarterly_conn)
    annual = register.build_annual_subsidy_summary(2026, lambda: annual_conn)
    for formal_report, connection in ((quarterly, quarterly_conn), (annual, annual_conn)):
        assert formal_report["subsidized_citizen_rows"] == []
        assert [row["市府訂單號碼"] for row in formal_report["general_citizen_rows"]] == ["115000015"]
        assert "成立後未服務" not in connection.cursor_instance.executed[0][1]

    by_case = FakeConnection([unserved, completed])
    assert tuple(register.build_operations_report_subsidy_rows_by_case(
        ("115000010", "115000015"), by_case,
    )) == ("115000015",)
    assert "成立後未服務" not in by_case.cursor_instance.executed[0][1]


def test_operations_report_annual_rows_exclude_cancelled_orders_before_subsidy_calculation():
    connection = FakeConnection([
        _order_row(case_no="115000001", order_status="訂單成立"),
        _order_row(
            case_no="115000002",
            order_status="訂單取消",
            payroll_hourly_rate_ntd=None,
        ),
        _order_row(
            case_no="115000003",
            order_status="訂單取消",
            official_service_days=5,
        ),
    ])

    result = register.build_operations_report_annual_subsidy_rows(2026, lambda: connection)

    assert [row["市府訂單號碼"] for row in result["general_citizen_rows"]] == ["115000001"]
    assert result["general_citizen_rows"][0]["補助款金額"] == Decimal("12000")
    assert result["subsidized_citizen_rows"] == []
    assert result["indigenous_citizen_rows"] == []


def test_operations_report_reconciliation_period_uses_service_end_quarter():
    assert register._operations_reconciliation_period(date(2026, 3, 31)) == (2026, "2026年第一季")
    assert register._operations_reconciliation_period(date(2026, 4, 1)) == (2026, "2026年第二季")
    assert register._operations_reconciliation_period(date(2026, 7, 1)) == (2026, "2026年第三季")
    assert register._operations_reconciliation_period(date(2026, 10, 1)) == (2026, "2026年第四季")
    assert register._operations_reconciliation_period(date(2027, 1, 1)) == (2027, "2027年第一季")


def test_invalid_quarter_is_rejected_before_database_access(monkeypatch):
    try:
        register.build_quarterly_subsidy_register(
            2026,
            5,
            lambda: (_ for _ in ()).throw(AssertionError("database must not be opened")),
        )
    except ValueError as exc:
        assert "quarter" in str(exc)
    else:
        raise AssertionError("invalid quarter must be rejected")


def test_register_caps_subsidy_hours_at_case_total_service_hours():
    row = register._to_register_row({
        "case_no": "115000011", "identity_status": "一般市民",
        "actual_start_date": date(2026, 1, 1), "actual_end_date": date(2026, 1, 3),
        "service_days": 3, "service_hours_per_day": 9,
        "payroll_hourly_rate_ntd": Decimal("300"),
        "employer_name": "王小明", "employer_address": "台北市", "staff_name": "月嫂甲",
        "survey_details": {},
    })

    assert row["補助時數"] == Decimal("12")
    assert row["補助款金額"] == Decimal("3600")


def test_cancelled_order_uses_only_confirmed_official_service_hours():
    row = register._to_register_row({
        "case_no": "115000012", "identity_status": "一般市民",
        "order_status": "訂單取消",
        "actual_start_date": date(2026, 1, 1), "actual_end_date": date(2026, 1, 4),
        "service_days": 20, "service_hours_per_day": Decimal("8"),
        "official_service_days": 4,
        "payroll_hourly_rate_ntd": Decimal("450"),
        "beclass_effective_values": '{"multi_birth_count":"雙胞胎"}',
        "employer_name": "王小明", "employer_address": "新竹市東區", "staff_name": "月嫂甲",
        "survey_details": {},
    })

    assert row["服務天數"] == 4
    assert row["補助時數"] == Decimal("16")
    assert row["補助款金額"] == Decimal("7200")


def test_register_uses_case_payroll_snapshot_as_subsidy_unit_price():
    row = register._to_register_row({
        "case_no": "I288-TEST-20260911", "identity_status": "一般市民",
        "actual_start_date": date(2026, 9, 8), "actual_end_date": date(2026, 9, 11),
        "service_days": 5, "service_hours_per_day": Decimal("8"),
        "payroll_hourly_rate_ntd": Decimal("450"),
        "employer_name": "廖婉蓉", "employer_address": "", "staff_name": "測試服務員",
        "survey_details": {"特殊計費:胎數": "雙胞胎"},
    })

    assert row["補助時數"] == Decimal("20")
    assert row["單價"] == Decimal("450")


def test_register_uses_effective_twin_correction_for_historical_unit_price():
    row = register._to_register_row({
        "case_no": "HISTORICAL-TWIN", "identity_status": "一般市民",
        "actual_start_date": date(2026, 9, 8), "actual_end_date": date(2026, 9, 11),
        "service_days": 5, "service_hours_per_day": Decimal("8"),
        "payroll_hourly_rate_ntd": Decimal("300"),
        "employer_name": "歷史客戶", "employer_address": "", "staff_name": "測試服務員",
        "survey_details": {},
        "beclass_effective_values": '{"multi_birth_count":"雙胞胎"}',
    })

    assert row["補助時數"] == Decimal("20")
    assert row["單價"] == Decimal("450")
    assert row["補助款金額"] == Decimal("9000")


def test_historical_register_uses_confirmed_actual_service_volume():
    row = register._to_register_row(_order_row(
        order_status="歷史訂單－服務完成",
        service_days=30,
        service_hours_per_day=Decimal("4"),
        historical_actual_service_days=4,
        historical_actual_service_hours=16,
    ))

    assert row["補助時數"] == Decimal("16")
    assert row["補助天數"] == Decimal("4.00")
    assert row["服務天數"] == 4
    assert row["補助款金額"] == Decimal("4800")


def test_historical_register_uses_original_service_volume_before_identity_cap():
    general = register._to_register_row(_order_row(
        order_status="歷史訂單－服務完成",
        service_days=4,
        service_hours_per_day=Decimal("4"),
    ))
    subsidized = register._to_register_row(_order_row(
        order_status="歷史訂單－服務完成",
        identity_status="補助市民",
        service_days=4,
        service_hours_per_day=Decimal("4"),
    ))

    assert general["補助時數"] == subsidized["補助時數"] == Decimal("16")
    assert general["補助款金額"] == Decimal("4800")
    assert subsidized["補助款金額"] == Decimal("5600")


def test_twin_register_uses_450_even_when_legacy_case_snapshot_is_300():
    row = register._to_register_row(_order_row(
        survey_details={"特殊計費:胎數": "雙胞胎"},
        payroll_hourly_rate_ntd=Decimal("300"),
    ))

    assert row["單價"] == Decimal("450")
    assert row["補助款金額"] == Decimal("18000")


def test_register_rejects_missing_payroll_snapshot_instead_of_using_identity_price():
    try:
        register._to_register_row({
            "case_no": "115000012", "identity_status": "一般市民",
            "actual_start_date": date(2026, 1, 1), "actual_end_date": date(2026, 1, 3),
            "service_days": 3, "service_hours_per_day": 9,
        })
    except ValueError as exc:
        assert str(exc) == "government_subsidy_payroll_rate_snapshot_missing"
    else:
        raise AssertionError("missing Payroll snapshot must fail closed")


def test_incomplete_order_without_payroll_snapshot_is_not_a_report_candidate():
    assert register._to_register_row(_order_row(
        actual_start_date=None,
        payroll_hourly_rate_ntd=None,
    )) is None


def test_order_accounting_projection_reuses_operations_report_amount_by_case(monkeypatch):
    monkeypatch.setattr(
        register,
        "_select_established_cases",
        lambda connection, period_start, period_end, statuses: [
            _order_row(case_no="115000001"),
            _order_row(case_no="115000002"),
        ],
    )

    result = register.build_operations_report_subsidy_rows_by_case(
        ("115000002",),
        object(),
    )

    assert tuple(result) == ("115000002",)
    assert result["115000002"]["補助款金額"] == Decimal("12000")
    assert result["115000002"]["服務結束"] == date(2026, 3, 20)


def test_combined_subsidy_register_has_both_quarterly_and_annual_sheets():
    connection = FakeConnection([
        _order_row(case_no="115000001", employer_name="陳小姐", staff_name="王月嫂"),
    ])

    result = register.build_combined_subsidy_register(2026, 1, lambda: connection)
    assert result["application_year"] == 2026
    assert result["quarter"] == 1
    workbook = load_workbook(BytesIO(result["xlsx_bytes"]))
    assert workbook.sheetnames == ["季核銷", "年度總表"]
    quarter_ws = workbook["季核銷"]
    annual_ws = workbook["年度總表"]
    assert quarter_ws.max_row >= 3
    assert annual_ws.max_row >= 3
    assert "hc_case_no" not in result["quarterly_general_rows"][0]
    assert "115000001" in [str(c.value) for row in quarter_ws.iter_rows() for c in row if c.value]


def test_operations_report_splits_indigenous_partition_with_80h_350_defaults():
    for alias in ("原住民", "原民", "原住民市民"):
        est = register.project_receivable_estimate({
            "identity_status": alias, "order_status": "服務中",
            "service_days": 20, "service_hours_per_day": 8, "payroll_hourly_rate_ntd": 350,
        })
        assert est.amount_ntd == 28000 and est.unavailable_reason is None
    connection = FakeConnection([
        _order_row(case_no="115000001", identity_status="一般市民", payroll_hourly_rate_ntd=Decimal("300")),
        _order_row(case_no="115000002", identity_status="補助市民", payroll_hourly_rate_ntd=Decimal("350")),
        _order_row(case_no="115000003", identity_status="原民", payroll_hourly_rate_ntd=Decimal("350")),
    ])
    result = register.build_operations_report_annual_subsidy_rows(2026, lambda: connection)
    assert [row["市府訂單號碼"] for row in result["general_citizen_rows"]] == ["115000001"]
    assert [row["市府訂單號碼"] for row in result["subsidized_citizen_rows"]] == ["115000002"]
    assert [row["市府訂單號碼"] for row in result["indigenous_citizen_rows"]] == ["115000003"]
    assert result["indigenous_citizen_rows"][0]["補助資格"] == "原住民"
    assert result["indigenous_citizen_rows"][0]["補助時數"] == Decimal("80")
    assert result["indigenous_citizen_rows"][0]["補助款金額"] == Decimal("28000")


@pytest.mark.parametrize(
    ("identity_status", "service_days", "daily_hours", "unit_price", "expected_hours", "expected_amount", "expected_days"),
    [
        ("一般市民", 15, Decimal("8"), Decimal("300"), Decimal("40"), Decimal("12000"), Decimal("10.00")),
        ("一般市民", 7, Decimal("8"), Decimal("300"), Decimal("28"), Decimal("8400"), Decimal("7.00")),
        ("一般市民", 10, Decimal("4"), Decimal("300"), Decimal("40"), Decimal("12000"), Decimal("10.00")),
        ("補助市民", 15, Decimal("8"), Decimal("350"), Decimal("120"), Decimal("42000"), Decimal("15.00")),
        ("原住民", 10, Decimal("8"), Decimal("350"), Decimal("80"), Decimal("28000"), Decimal("10.00")),
    ],
)
def test_register_daily_subsidy_hours_cap_acceptance_cases(
    identity_status, service_days, daily_hours, unit_price, expected_hours, expected_amount, expected_days,
):
    row = register._to_register_row(_order_row(
        case_no=f"CAP-{identity_status}-{service_days}",
        identity_status=identity_status,
        service_days=service_days,
        service_hours_per_day=daily_hours,
        payroll_hourly_rate_ntd=unit_price,
    ))
    assert row is not None
    assert row["補助時數"] == expected_hours
    assert row["補助款金額"] == expected_amount
    assert row["補助天數"] == expected_days



def test_government_candidate_end_dates_keep_status_filter_and_follow_formal_calendar():
    from contextlib import closing, contextmanager
    import sqlite3
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository

    class Connection:
        def __init__(self, db):
            self.db = db

        @contextmanager
        def cursor(self):
            with closing(self.db.cursor()) as cursor:
                class Adapter:
                    def execute(self, statement, args):
                        cursor.execute(statement.replace("%s", "?").replace(
                            'AS service_end_date', 'AS "service_end_date [DATE]"'
                        ), args)

                    def fetchall(self):
                        return cursor.fetchall()

                yield Adapter()

    with closing(sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_COLNAMES)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE orders (case_no TEXT, status TEXT, actual_end_date DATE, end_date DATE, pricing_override_event_id INT, pricing_policy_id INT, service_days INT);
            CREATE TABLE staff_schedule (case_no TEXT, work_date DATE, effective_marker INTEGER, is_work_day INTEGER);
            INSERT INTO orders (case_no,status,actual_end_date,end_date) VALUES
                ('actual', '訂單完成', '2026-08-31', '2026-09-20'),
                ('schedule', '服務中', NULL, '2026-08-31'),
                ('agreed', '訂單成立', NULL, '2026-09-02'),
                ('excluded', '成立後未服務', NULL, '2026-09-03');
            INSERT INTO staff_schedule VALUES
                ('actual', '2026-09-10', 1, 1),
                ('schedule', '2026-09-01', 1, 1),
                ('schedule', '2026-09-15', 0, 1),
                ('schedule', '2026-09-16', 1, 0),
                ('excluded', '2026-09-04', 1, 1);
        """)
        owner = MySqlGovernmentSubsidyPeriodRepository(Connection(db))
        assert owner.candidate_end_dates(date(2026, 8, 31)) == (date(2026, 8, 31),)
        assert owner.candidate_end_dates(date(2026, 9, 30)) == (
            date(2026, 8, 31), date(2026, 9, 1), date(2026, 9, 2),
        )


class _SqliteReportConnection:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = lambda cursor, row: {
            column[0]: date.fromisoformat(value) if value and column[0] in {"actual_end_date", "service_end_date"} else value
            for column, value in zip(cursor.description, row, strict=True)
        }

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, params):
        self.result = self.connection.execute(
            sql.replace("%s", "?").replace("JSON_ARRAYAGG", "json_group_array"), tuple(value.isoformat() if isinstance(value, date) else value for value in params),
        )

    def fetchone(self):
        return self.result.fetchone()

    def fetchall(self):
        return self.result.fetchall()

    def close(self):
        pass  # Combined reports reopen the same isolated source for both periods.


@pytest.fixture
def report_source(monkeypatch):
    source = _SqliteReportConnection()
    source.connection.executescript("""
        CREATE TABLE orders (case_no TEXT, status TEXT, client_id INT, staff_id INT,
            actual_start_date TEXT, actual_end_date TEXT, start_date TEXT, end_date TEXT,
            service_days INT, service_hours_per_day INT, floor_fee INT, pricing_override_event_id INT, pricing_policy_id INT);
        CREATE TABLE clients (id INT, case_no TEXT, identity_status TEXT, name TEXT, district TEXT, address TEXT);
        CREATE TABLE staff (id INT, name TEXT, union_no TEXT);
        CREATE TABLE scheduling_aggregates (case_no TEXT, effective_generation_id INT);
        CREATE TABLE scheduling_generations (id INT, case_no TEXT, status TEXT, effective_marker INT);
        CREATE TABLE staff_schedule (case_no TEXT, assignment_id INT, generation_id INT, effective_marker INT,
            is_work_day INT, work_date TEXT,
            service_hours_override INT CHECK (service_hours_override IN (4, 8)));
        CREATE TABLE case_staff_assignments (id INT, case_no TEXT, staff_id INT, status TEXT,
            assignment_sequence INT, generation_id INT);
        CREATE TABLE beclass_records (id INT, bound_case_no TEXT, query_no TEXT, survey_details TEXT);
        CREATE TABLE beclass_record_correction_states (beclass_record_id INT, effective_values_json TEXT);
        CREATE TABLE case_payroll_rate_policy_snapshots (case_no TEXT, hourly_rate_ntd INT);
        CREATE TABLE historical_service_day_projections (case_no TEXT, current_event_id INT,
            total_actual_service_days INT, total_actual_service_hours INT);
        CREATE TABLE historical_service_day_events (id INT, case_no TEXT, historical_floor_fee_ntd INT);
        CREATE TABLE historical_order_adoption_receipts (id INT, case_no TEXT, outcome TEXT);
        CREATE TABLE historical_order_pairing_evidence (id INT, receipt_id INT, caregiver_ordinal INT,
            staff_id INT, resolution TEXT);
        INSERT INTO staff VALUES (1,'指派月嫂','E012'),(2,'已取消月嫂','E099'),(3,'缺編號月嫂',NULL),
            (4,'較舊指派','E013');
        INSERT INTO orders (case_no,status,client_id,staff_id,actual_start_date,actual_end_date,start_date,end_date,service_days,service_hours_per_day,floor_fee) VALUES
            ('115000001','訂單完成',1,NULL,'2026-01-01','2026-01-10',NULL,NULL,10,4,0),
            ('115000002','訂單完成',2,3,'2026-01-01','2026-01-10',NULL,NULL,10,4,0);
        INSERT INTO clients VALUES (1,'115000001','一般市民','客戶甲','東區',''),
            (2,'115000002','一般市民','客戶乙','東區','');
        INSERT INTO case_staff_assignments VALUES
            (1,'115000001',4,'completed',2,NULL), (2,'115000001',1,'completed',2,NULL),
            (3,'115000001',2,'cancelled',3,NULL), (4,'115000002',1,'completed',1,NULL);
        INSERT INTO case_payroll_rate_policy_snapshots VALUES ('115000001',300), ('115000002',300);
    """)
    # Only the unrelated pricing inputs are substituted; all staff selection,
    # filters and report builders run their production SQL and Python.
    monkeypatch.setattr(register, "CASE_PRICING_FACTS_SQL", """
        SELECT case_no, 0 AS pricing_active, NULL AS pricing_rule, NULL AS pricing_subsidy_hours,
            NULL AS pricing_daily_subsidy_hours, 0 AS pricing_override_active,
            NULL AS pricing_payroll_covered, NULL AS pricing_twins_payroll_covered FROM orders
    """)
    monkeypatch.setattr(register, "_CASE_PAYROLL_RATE_SQL", "payroll_policy.hourly_rate_ntd")
    yield lambda: source
    source.connection.close()


def test_subsidy_registers_keep_number_and_name_from_same_caregiver(report_source):
    quarterly = register.build_quarterly_subsidy_register(2026, 1, report_source)
    annual = register.build_annual_subsidy_summary(2026, report_source)
    combined = register.build_combined_subsidy_register(2026, 1, report_source)
    completed = register.build_year_to_date_subsidy_rows(2026, date(2026, 1, 31), report_source)
    for rows in (
        quarterly["general_citizen_rows"], annual["general_citizen_rows"],
        combined["quarterly_general_rows"], combined["annual_general_rows"], completed["general_citizen_rows"],
    ):
        assert all("公會編號" not in row for row in rows)
        assert [(row["服務人員"], row["工會編號"]) for row in rows] == [
            ("指派月嫂", "E012"), ("缺編號月嫂", None),
        ]


@pytest.mark.parametrize("stored_case_no", ["115000099", None])
def test_subsidy_register_uses_canonical_client_id_for_repeat_customer(report_source, stored_case_no):
    source = report_source()
    # Both established orders reference the same client. The profile case number
    # is only a legacy reference and must not select or exclude either order.
    source.connection.execute("UPDATE orders SET client_id=1 WHERE case_no='115000002'")
    source.connection.execute("UPDATE clients SET case_no=? WHERE id=1", (stored_case_no,))
    quarterly = register.build_quarterly_subsidy_register(2026, 1, report_source)
    annual = register.build_annual_subsidy_summary(2026, report_source)
    for rows in (quarterly["general_citizen_rows"], annual["general_citizen_rows"]):
        assert [(row["市府訂單號碼"], row["雇主"], row["補助款金額"]) for row in rows] == [
            ("115000001", "客戶甲", Decimal(12000)),
            ("115000002", "客戶甲", Decimal(12000)),
        ]

    # A coincidentally matching clients.case_no must NOT authorize an order
    # with a dangling client_id (the fixture has another client whose case_no
    # equals the order's).
    source.connection.execute("UPDATE orders SET client_id=99 WHERE case_no='115000002'")
    rows = register.build_quarterly_subsidy_register(2026, 1, report_source)["general_citizen_rows"]
    assert [row["市府訂單號碼"] for row in rows] == ["115000001"]


@pytest.mark.parametrize("status", ["訂單完成", "訂單取消"])
def test_reconciliation_applies_daily_cap_to_actual_nonuniform_hours(status):
    source = _order_row(order_status=status, service_days=2, service_hours_per_day=8,
                        official_service_days=2,
                        official_daily_service_hours='[["2026-03-01",3],["2026-03-02",5]]')
    # Formula-only fixture: 3 + min(5,4) = 7. An aggregate cap alone would pay for 8 hours.
    assert register.project_receivable_estimate(source).amount_ntd == 2100
    row = register._to_register_row(source)
    assert (row["服務天數"], row["補助時數"], row["補助款金額"]) == (2, Decimal(7), Decimal(2100))


def test_case_and_period_estimates_accept_formal_twins_without_snapshot_only():
    from infrastructure.mysql.government_subsidy_period_repository import _project_case_subsidy

    twin = _order_row(order_status="歷史訂單－服務完成", service_days=2, service_hours_per_day=4,
                      beclass_effective_values='{"multi_birth_count":"雙胞胎"}',
                      payroll_hourly_rate_ntd=None)
    assert _project_case_subsidy([twin]).amount_ntd == 3600
    assert register.project_receivable_estimate(twin).amount_ntd == 3600
    assert register._to_register_row(twin)["補助款金額"] == Decimal(3600)
    singleton = {**twin, "beclass_effective_values": '{"multi_birth_count":"單胞胎"}',
                 "survey_details": {"特殊計費:胎數": "雙胞胎"}}
    assert _project_case_subsidy([singleton]).unavailable_reason == "rate_snapshot_missing"
    assert register.project_receivable_estimate(singleton).unavailable_reason == "rate_snapshot_missing"
    assert _project_case_subsidy([{**twin, "payroll_hourly_rate_ntd": 450}]).amount_ntd == 3600


@pytest.mark.parametrize(
    ("identity", "agreed_hours", "first_override", "expected_ntd"),
    [("一般市民", 3, None, 2100), ("補助市民", 8, 4, 3600)],
)
def test_register_and_period_load_effective_daily_hours_for_normal_and_cancelled_orders(
    report_source, identity, agreed_hours, first_override, expected_ntd,
):
    from domains.government_subsidy.period_reconciliation import SubsidyPeriod
    from infrastructure.mysql.government_subsidy_period_repository import (
        MySqlGovernmentSubsidyPeriodRepository, query_case_subsidy_amount,
    )

    conn = report_source()
    conn.connection.executescript("""
        UPDATE orders SET service_days=2;
        UPDATE orders SET status='訂單取消' WHERE case_no='115000002';
        UPDATE case_staff_assignments SET generation_id=1 WHERE id=2;
        UPDATE case_staff_assignments SET generation_id=2 WHERE id=4;
        INSERT INTO scheduling_aggregates VALUES ('115000001',1),('115000002',2);
        INSERT INTO scheduling_generations VALUES
            (1,'115000001','effective',1),(2,'115000002','effective',1);
        INSERT INTO staff_schedule VALUES
            ('115000001',2,1,1,1,'2026-01-01',NULL),
            ('115000001',2,1,1,1,'2026-01-02',8),
            ('115000001',2,1,0,1,'2026-01-03',8),
            ('115000001',2,1,1,0,'2026-01-04',NULL),
            ('115000002',4,2,1,1,'2026-01-01',NULL),
            ('115000002',4,2,1,1,'2026-01-02',8);
    """)
    conn.connection.execute("UPDATE clients SET identity_status=?", (identity,))
    conn.connection.execute("UPDATE orders SET service_hours_per_day=?", (agreed_hours,))
    conn.connection.execute("UPDATE staff_schedule SET service_hours_override=? WHERE work_date='2026-01-01'", (first_override,))
    # Two legal SQL controls: default 3 plus capped 8 at 4h/day (7*300),
    # or explicit 4 + 8 hours on an 8h/day policy (12*300).
    for sources in (
        register._select_established_cases(conn, date(2026, 1, 1), date(2026, 4, 1)),
        register._fetch_completed_cases(report_source),
    ):
        assert [s["case_no"] for s in sources] == ["115000001", "115000002"]
        assert [register.project_receivable_estimate(s).amount_ntd for s in sources] == [expected_ntd] * 2
        assert [register._to_register_row(s)["補助款金額"] for s in sources] == [Decimal(expected_ntd)] * 2

    conn.connection.executescript("""
        CREATE TABLE government_subsidy_period_years (period_year INT, aggregate_version INT);
        CREATE TABLE government_subsidy_amount_controls (case_no TEXT, amount_mode TEXT, effective_ntd INT);
        CREATE TABLE government_subsidy_period_entries (id INT, reversal_of_id INT, period_unit TEXT,
            period_year INT, period_index INT, period_start TEXT, period_end TEXT, amount_ntd INT, paid_on TEXT);
        CREATE TABLE government_subsidy_period_operations (bank_entry_id INT);
        CREATE TABLE government_subsidy_period_members (case_no TEXT, receipt_id INT, service_end_date TEXT);
        CREATE TABLE government_subsidy_amount_changes (id INT, case_no TEXT);
        CREATE TABLE client_ledger_entries (id INT, reversal_of_entry_id INT, case_no TEXT,
            amount_ntd INT, occurred_on TEXT, entry_type TEXT);
        CREATE TABLE subsidy_claim_batch_items (id INT, case_no TEXT);
        CREATE TABLE government_subsidy_allocations (claim_item_id INT, allocation_type TEXT, allocated_amount INT);
        INSERT INTO orders (case_no,status,client_id,staff_id,actual_start_date,actual_end_date,start_date,end_date,service_days,service_hours_per_day,floor_fee) VALUES
            ('115000003','歷史訂單－服務完成',3,NULL,'2026-01-01','2026-01-02',NULL,NULL,2,4,0),
            ('115000004','訂單完成',4,NULL,'2026-01-01','2026-01-02',NULL,NULL,2,8,0);
        INSERT INTO clients VALUES
            (3,'115000003','一般市民','歷史雙胞胎','東區',''),(4,'115000004','一般市民','均勻對照','東區','');
        INSERT INTO beclass_records VALUES (3,'115000003','115000003','{}');
        INSERT INTO beclass_record_correction_states VALUES (3,'{"multi_birth_count":"雙胞胎"}');
        INSERT INTO case_payroll_rate_policy_snapshots VALUES ('115000004',300);
    """)
    expected_cases = {"115000001": expected_ntd, "115000002": expected_ntd, "115000003": 3600, "115000004": 2400}
    for case_no, amount in expected_cases.items():
        assert query_case_subsidy_amount(conn, case_no).amount_ntd == amount
    period = MySqlGovernmentSubsidyPeriodRepository(conn).query(SubsidyPeriod("month", 2026, 1))
    assert {line.case_no: line.amount_ntd for line in period.lines} == expected_cases
    assert period.total_ntd == sum(expected_cases.values())


def test_operations_report_bound_staff_names_cover_formal_historical_and_fallback_cases(report_source):
    conn = report_source()
    conn.connection.executescript("""
        INSERT INTO staff VALUES
            (10, '歷史月嫂甲', 'H001'),
            (11, '歷史月嫂乙', 'H002'),
            (12, '舊版歷史月嫂', 'H003'),
            (13, '直綁月嫂', 'H004');
        INSERT INTO clients VALUES
            (3, '115000003', '一般市民', '歷史客戶甲', '東區', ''),
            (4, '115000004', '一般市民', '歷史客戶乙', '東區', ''),
            (5, '115000005', '一般市民', '無月嫂客戶', '東區', '');
        INSERT INTO orders (case_no,status,client_id,staff_id,actual_start_date,actual_end_date,start_date,end_date,service_days,service_hours_per_day,floor_fee) VALUES
            ('115000003', '歷史訂單－服務完成', 3, NULL, '2026-01-01', '2026-01-10', NULL, NULL, 10, 4, 0),
            ('115000004', '歷史訂單－帳務完成', 4, 13, '2026-01-01', '2026-01-10', NULL, NULL, 10, 4, 0),
            ('115000005', '訂單成立', 5, NULL, '2026-01-01', '2026-01-10', NULL, NULL, 10, 4, 0);
        INSERT INTO case_payroll_rate_policy_snapshots VALUES
            ('115000003', 300), ('115000004', 300), ('115000005', 300);
        -- 115000003: 無正式排班，但最新 adopted receipt 有兩位 evidence_only 月嫂（應忽略舊 receipt 與 staff_missing）
        INSERT INTO historical_order_adoption_receipts VALUES
            (1, '115000003', 'adopted'),
            (2, '115000003', 'adopted'),
            (3, '115000003', 'rejected');
        INSERT INTO historical_order_pairing_evidence VALUES
            (1, 1, 1, 12, 'evidence_only'),
            (2, 2, 2, 11, 'evidence_only'),
            (3, 2, 1, 10, 'evidence_only'),
            (4, 2, 3, NULL, 'staff_missing'),
            (5, 3, 1, 12, 'evidence_only');
    """)

    rows = {
        row["市府訂單號碼"]: row
        for row in register.build_operations_report_annual_subsidy_rows(2026, report_source)["general_citizen_rows"]
    }
    # 115000001: 正式排班 2 位（排除 cancelled），依 assignment_sequence, id 排序
    assert rows["115000001"]["綁定月嫂列表"] == ("較舊指派", "指派月嫂")
    # 115000003: 無正式排班的歷史已完成案件，取最新 adopted receipt 的兩位月嫂且依 caregiver_ordinal 排序
    assert rows["115000003"]["綁定月嫂列表"] == ("歷史月嫂甲", "歷史月嫂乙")
    # 115000004: 無排班也無 pairing evidence，回退 orders.staff_id
    assert rows["115000004"]["綁定月嫂列表"] == ("直綁月嫂",)
    # 115000005: 尚未綁定月嫂
    assert rows["115000005"]["綁定月嫂列表"] == ()


def _ordered_report_fixture(report_source, *, reverse=False, self_pay_only=False, two_rates=False, subsidy_cap=8):
    """Persist the real event payload and raw effective work rows in the SQL adapter."""
    from dataclasses import replace
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
    import json

    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(subsidy_cap),
        HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 350), HourlyRates(0, 320))
    plans = (ServicePricingPlan(2, Decimal(24), self_pay),
             ServicePricingPlan(2, Decimal(8), entitlement))
    if reverse:
        plans = tuple(reversed(plans))
    if self_pay_only:
        plans = (ServicePricingPlan(4, Decimal(24), self_pay),)
    if two_rates:
        entitlement = replace(entitlement, subsidy_hours=Decimal(16))
        plans = (ServicePricingPlan(2, Decimal(24), self_pay),
                 ServicePricingPlan(1, Decimal(8), entitlement),
                 ServicePricingPlan(1, Decimal(8), replace(entitlement,
                        client=HourlyRates(350, 350), payroll=HourlyRates(350, 320))))
    conn = report_source()
    conn.connection.executescript("""
        CREATE TABLE case_pricing_events (id INT, case_no TEXT, pricing_json TEXT);
        ALTER TABLE scheduling_generations ADD COLUMN generation_number INT;
        CREATE TABLE assignment_payroll_rate_snapshots (assignment_id INT,hourly_rate_ntd INT);
        CREATE TABLE scheduling_leave_substitution_receipts (batch_key TEXT,case_no TEXT,
            command_fingerprint TEXT,preview_fingerprint TEXT,outcome_event_ids TEXT,
            resulting_scheduling_version INT,resulting_generation_number INT,result_snapshot TEXT,
            scheduling_receipt_id INT);
        CREATE TABLE scheduling_leave_substitution_batches (batch_key TEXT,case_no TEXT,
            command_fingerprint TEXT,preview_fingerprint TEXT,item_count INT);
        CREATE TABLE scheduling_command_receipts (id INT,case_no TEXT,command_family TEXT,
            resulting_scheduling_version INT,rebuild_event_id INT,resulting_generation_id INT,
            command_fingerprint TEXT,preview_fingerprint TEXT,result_snapshot TEXT);
        ALTER TABLE staff_schedule ADD COLUMN id INT;
        UPDATE orders SET actual_start_date='2026-12-30',actual_end_date='2027-01-03',
            service_days=4,service_hours_per_day=24,pricing_override_event_id=101 WHERE case_no='115000001';
        UPDATE clients SET identity_status='補助市民' WHERE case_no='115000001';
        UPDATE case_staff_assignments SET generation_id=1 WHERE id=2;
        INSERT INTO scheduling_aggregates VALUES ('115000001',1);
        INSERT INTO scheduling_generations VALUES (1,'115000001','effective',1,1);
        INSERT INTO assignment_payroll_rate_snapshots VALUES (2,300);
        INSERT INTO staff_schedule (case_no,assignment_id,generation_id,effective_marker,is_work_day,work_date,service_hours_override,id)
            VALUES ('115000001',2,1,1,1,'2026-12-30',NULL,1),('115000001',2,1,1,1,'2026-12-31',NULL,2),
            ('115000001',2,1,1,1,'2027-01-02',NULL,3),('115000001',2,1,1,1,'2027-01-03',NULL,4);
    """)
    conn.connection.execute("INSERT INTO case_pricing_events VALUES (101,'115000001',?)",
        (json.dumps(ordered_plans_payload(entitlement, plans)),))
    return conn


@pytest.mark.parametrize(("reverse", "year", "quarter", "first", "last"), [
    (False, 2027, 1, date(2027, 1, 2), date(2027, 1, 3)),
    (True, 2026, 4, date(2026, 12, 30), date(2026, 12, 31)),
])
def test_ordered_report_actual_subsidy_segment_controls_volume_and_period(report_source, reverse, year, quarter, first, last):
    conn = _ordered_report_fixture(report_source, reverse=reverse)
    row = register._select_established_cases(conn, None, None, case_no="115000001")[0]
    assert register.project_receivable_estimate(row).amount_ntd == 2400
    report = register._to_register_row(row)
    # Only 8h are covered; entitlement is exhausted on the first subsidy day.
    # The second eligible day must still be the last service/period date.
    assert (report["服務開始"], report["服務結束"], report["服務天數"], report["每日服務時數"]) == (first, last, 2, Decimal(8))
    assert (report["補助時數"], report["補助天數"], report["補助款金額"], report["單價"]) == (
        Decimal(8), Decimal(1), Decimal(2400), Decimal(300)
    )
    period_start = date(year, (quarter-1)*3+1, 1)
    period_end = date(year+1, 1, 1) if quarter == 4 else date(year, quarter*3+1, 1)
    assert row["ordered_subsidy_source"].projection.claim_schedule == project_claim_schedule(last)
    assert any(item["case_no"] == "115000001" for item in register._select_established_cases(conn, period_start, period_end))
    other_start, other_end = (date(2027,1,1),date(2027,4,1)) if reverse else (date(2026,10,1),date(2027,1,1))
    assert not any(item["case_no"] == "115000001" for item in register._select_established_cases(conn, other_start, other_end))
    # Both the XLSX and its row input are the shared period projection.
    quarterly = register.build_quarterly_subsidy_register(year, quarter, report_source)
    annual = register.build_annual_subsidy_summary(year, report_source)
    assert quarterly["subsidized_citizen_rows"][0]["服務結束"] == last
    assert annual["subsidized_citizen_rows"][0]["補助款金額"] == 2400
    assert not register.build_annual_subsidy_summary(2027 if reverse else 2026, report_source)["subsidized_citizen_rows"]


def test_ordered_all_self_pay_has_no_subsidy_period_row(report_source):
    conn = _ordered_report_fixture(report_source, self_pay_only=True)
    source = register._select_established_cases(conn, None, None, case_no="115000001")[0]
    assert register.project_receivable_estimate(source).amount_ntd == 0
    assert source["actual_end_date"] is None
    assert register._to_register_row(source) is None
    assert not register.build_annual_subsidy_summary(2027, report_source)["subsidized_citizen_rows"]


@pytest.mark.parametrize(("reverse", "year", "quarter"), [(True, 2026, 4), (False, 2027, 1)])
def test_ordered_claim_planning_reads_all_case_days_and_only_claims_last_eligible_quarter(report_source, reverse, year, quarter):
    from domains.government_subsidy.claims import ClaimPlanningIntent, ClaimPlanningFacts, build_claim_planning_candidate
    from domains.government_subsidy.ledger import ClaimBatchIdentity
    from infrastructure.mysql.government_subsidy_repository import _load_claim_planning_sources

    conn = _ordered_report_fixture(report_source, reverse=reverse)
    intent = ClaimPlanningIntent(ClaimBatchIdentity(year, quarter, 1))
    sources = _load_claim_planning_sources(conn, intent, False)
    candidate = build_claim_planning_candidate(ClaimPlanningFacts(intent, sources))
    assert len(candidate.items) == 1
    assert candidate.items[0].claimed_hours == 8
    assert candidate.items[0].unit_price_ntd.amount == 300
    assert candidate.requested_total_ntd.amount == 2400
    other = ClaimPlanningIntent(ClaimBatchIdentity(2027, 1, 1) if reverse else ClaimBatchIdentity(2026, 4, 1))
    with pytest.raises(ValueError, match="government_subsidy_claim_facts_invalid"):
        _load_claim_planning_sources(conn, other, False)


def test_ordered_multiple_rates_never_blend_a_claim_item(report_source):
    from domains.government_subsidy.claims import ClaimPlanningIntent
    from domains.government_subsidy.ledger import ClaimBatchIdentity
    from infrastructure.mysql.government_subsidy_repository import _load_claim_planning_sources

    conn = _ordered_report_fixture(report_source, two_rates=True)
    source = register._select_established_cases(conn, None, None, case_no="115000001")[0]
    assert register.project_receivable_estimate(source).amount_ntd == 5200
    with pytest.raises(ValueError, match="government_subsidy_ordered_unit_price_ambiguous"):
        register._to_register_row(source)
    with pytest.raises(ValueError, match="government_subsidy_ordered_unit_price_ambiguous"):
        _load_claim_planning_sources(conn, ClaimPlanningIntent(ClaimBatchIdentity(2027,1,1)), False)


def test_ordered_period_keeps_manual_and_legacy_paid_guard_in_eligible_month(report_source):
    from domains.government_subsidy.period_reconciliation import SubsidyPeriod
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository

    conn = _ordered_report_fixture(report_source, reverse=True)
    conn.connection.executescript("""
        CREATE TABLE government_subsidy_period_years (period_year INT, aggregate_version INT);
        CREATE TABLE government_subsidy_amount_controls (case_no TEXT, amount_mode TEXT, effective_ntd INT);
        CREATE TABLE government_subsidy_period_entries (id INT, reversal_of_id INT, period_unit TEXT,
            period_year INT, period_index INT, period_start TEXT, period_end TEXT, amount_ntd INT, paid_on TEXT);
        CREATE TABLE government_subsidy_period_operations (bank_entry_id INT);
        CREATE TABLE government_subsidy_period_members (case_no TEXT, receipt_id INT, service_end_date TEXT);
        CREATE TABLE government_subsidy_amount_changes (id INT, case_no TEXT);
        CREATE TABLE client_ledger_entries (id INT, reversal_of_entry_id INT, case_no TEXT,
            amount_ntd INT, occurred_on TEXT, entry_type TEXT);
        CREATE TABLE subsidy_claim_batch_items (id INT, case_no TEXT);
        CREATE TABLE government_subsidy_allocations (claim_item_id INT, allocation_type TEXT, allocated_amount INT);
        INSERT INTO government_subsidy_amount_controls VALUES ('115000001','manual',2000);
        INSERT INTO subsidy_claim_batch_items VALUES (1,'115000001');
        INSERT INTO government_subsidy_allocations VALUES (1,'receipt',2000);
    """)
    owner = MySqlGovernmentSubsidyPeriodRepository(conn)
    december = owner.query(SubsidyPeriod("month", 2026, 12))
    january = owner.query(SubsidyPeriod("month", 2027, 1))
    assert [(line.case_no,line.service_end_date,line.amount_ntd) for line in december.lines] == [
        ("115000001",date(2026,12,31),2000)
    ]
    assert december.blocked_cases == ("115000001",)
    assert not december.can_reconcile
    assert "115000001" not in {line.case_no for line in january.lines}
    assert "115000001" not in january.blocked_cases
    assert date(2026,12,31) in owner.candidate_end_dates(date(2026,12,31))
    assert date(2027,1,3) not in owner.candidate_end_dates(date(2027,1,4))


def test_ordered_submitted_report_preserves_claim_amount_and_submission_date(report_source):
    conn = _ordered_report_fixture(report_source, reverse=True)
    conn.connection.executescript("""
        ALTER TABLE case_staff_assignments ADD COLUMN assigned_start_date TEXT;
        ALTER TABLE case_staff_assignments ADD COLUMN assigned_end_date TEXT;
        CREATE TABLE subsidy_claim_batches (id INT,application_year INT,quarter INT,status TEXT,submitted_at TEXT,revision INT);
        CREATE TABLE subsidy_claim_batch_items (id INT,batch_id INT,case_no TEXT,assignment_id INT,staff_id INT,
            claimed_hours INT,unit_price INT,requested_amount INT);
        INSERT INTO subsidy_claim_batches VALUES (1,2026,4,'paid','2027-01-05',1);
        INSERT INTO subsidy_claim_batch_items VALUES (1,1,'115000001',2,1,8,300,2400);
    """)
    rows = register.build_claim_submission_period_subsidy_rows(date(2027,1,1),date(2027,1,31),report_source)
    claim = rows["subsidized_citizen_rows"][0]
    assert claim["工會編號"] == "E012"
    assert "公會編號" not in claim
    assert (claim["服務開始"],claim["服務結束"],claim["服務天數"],claim["補助時數"],
            claim["補助天數"],claim["補助款金額"],claim["核銷月份"],claim["核銷狀態"]) == (
        date(2026,12,30),date(2026,12,31),2,8,1,2400,"2027-01","已撥款")
    # A changed calculation is not allowed to masquerade as the frozen claim.
    conn.connection.execute("UPDATE subsidy_claim_batch_items SET requested_amount=2100")
    with pytest.raises(ValueError, match="government_subsidy_ordered_claim_snapshot_mismatch"):
        register.build_claim_submission_period_subsidy_rows(date(2027,1,1),date(2027,1,31),report_source)
    assert conn.connection.execute("SELECT requested_amount FROM subsidy_claim_batch_items").fetchone()["requested_amount"] == 2100


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_subsidy_date_only_split_preserves_financial_period_and_amount(report_source, reverse):
    import json
    from infrastructure.mysql.ordered_government_subsidy_source import load_ordered_subsidy_source

    conn = _ordered_report_fixture(report_source, reverse=reverse)
    db = conn.connection
    # Source receipt represents the exact date-only change, not extra service
    # or a new pricing plan. The new split date crosses a reporting boundary.
    db.row_factory = lambda cursor, row: {
        column[0]: date.fromisoformat(value) if value and column[0] in {
            "actual_end_date", "service_end_date", "work_date",
        } else value for column, value in zip(cursor.description, row, strict=True)
    }
    db.create_function("JSON_CONTAINS_PATH", 3,
                       lambda snapshot, mode, path: int(path.removeprefix("$.") in json.loads(snapshot)))
    db.executescript("""
        CREATE TABLE order_actual_start_apply_receipts (scheduling_command_receipt_id INT,case_no TEXT,
            result_snapshot TEXT);
        CREATE TABLE scheduling_rebuild_lineage (new_assignment_id INT,old_assignment_identity TEXT,
            rebuild_event_id INT,lineage_ordinal INT);
        CREATE TABLE confirmed_service_date_versions (id INT,case_no TEXT,version INT,scheduling_version INT,
            is_current INT);
        CREATE TABLE service_date_adjustment_receipts (id INT,case_no TEXT,reverse_receipt_id INT,result_snapshot TEXT);
    """)
    order_row = db.execute("SELECT * FROM orders WHERE case_no='115000001'").fetchone()
    before = load_ordered_subsidy_source(conn, order_row)
    source_date = "2026-12-31" if reverse else "2027-01-03"
    target_date = "2027-01-01" if reverse else "2027-04-02"
    # Reverse restores the original row; do not erase the immutable history.
    original = {"service_date": source_date, "staff_id": 1, "hours_override": None}
    targets = [{"service_date": day, "staff_id": 1, "hours_override": 4}
               for day in sorted((source_date, target_date))]
    db.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE work_date=?", (source_date,))
    for index, day in enumerate((source_date, target_date), start=10):
        db.execute("INSERT INTO staff_schedule(case_no,assignment_id,generation_id,effective_marker,is_work_day,"
                   "work_date,service_hours_override,id) VALUES('115000001',2,1,1,1,?,4,?)", (day, index))
    snapshot = {"removed": [original], "inserted": targets, "scheduling_version": 2, "confirmed_version": None}
    db.execute("INSERT INTO service_date_adjustment_receipts VALUES(1,'115000001',NULL,?)", (json.dumps(snapshot),))
    during = load_ordered_subsidy_source(conn, order_row)
    assert during.projection == before.projection
    assert during.assignment_projection(2) == before.assignment_projection(2)
    assert during.subsidy_days == before.subsidy_days
    row = register._select_established_cases(conn, None, None, case_no="115000001")[0]
    assert register.project_receivable_estimate(row).amount_ntd == 2400

    # A bogus receipt, despite the same number of result rows, cannot
    # authenticate a changed subsidy source.
    corrupt = {**snapshot, "removed": [{**original, "staff_id": 999}]}
    db.execute("UPDATE service_date_adjustment_receipts SET result_snapshot=? WHERE id=1", (json.dumps(corrupt),))
    with pytest.raises(ValueError, match="holiday_service_attribution_ambiguous"):
        load_ordered_subsidy_source(conn, order_row)
    db.execute("UPDATE service_date_adjustment_receipts SET result_snapshot=? WHERE id=1", (json.dumps(snapshot),))

    db.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE id>=10")
    db.execute("UPDATE staff_schedule SET effective_marker=1 WHERE work_date=? AND service_hours_override IS NULL",
               (source_date,))
    db.execute("INSERT INTO service_date_adjustment_receipts VALUES(2,'115000001',1,?)",
               (json.dumps({"removed": targets, "inserted": [original], "scheduling_version": 3,
                            "confirmed_version": None}),))
    restored = load_ordered_subsidy_source(conn, order_row)
    assert restored.projection == before.projection
    assert restored.assignment_projection(2) == before.assignment_projection(2)


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_subsidy_shortening_requires_current_terms_receipt_and_preserves_split_basis(report_source, reverse):
    import json
    from infrastructure.mysql.ordered_government_subsidy_source import load_ordered_subsidy_source

    conn = _ordered_report_fixture(report_source, reverse=reverse, subsidy_cap=16)
    db = conn.connection
    db.row_factory = lambda cursor, row: {
        column[0]: date.fromisoformat(value) if value and column[0] in {
            "actual_end_date", "service_end_date", "work_date",
        } else value for column, value in zip(cursor.description, row, strict=True)
    }
    db.create_function("JSON_CONTAINS_PATH", 3,
                       lambda snapshot, mode, path: int(path.removeprefix("$.") in json.loads(snapshot)))
    db.create_function("JSON_UNQUOTE", 1, lambda value: value)
    execute = conn.execute
    # SQLite allows the aliases in WHERE, not HAVING without aggregation.
    conn.execute = lambda statement, params: execute(
        statement.replace("HAVING before_days<>after_days", "AND before_days<>after_days"), params,
    )
    db.executescript("""
        CREATE TABLE order_terms_apply_receipts (id INT,case_no TEXT,order_terms_event_id INT,
            lifecycle_status TEXT,scheduling_version INT,order_version INT);
        CREATE TABLE order_terms_change_events (id INT,case_no TEXT,before_terms TEXT,after_terms TEXT);
        CREATE TABLE order_actual_start_apply_receipts (scheduling_command_receipt_id INT,case_no TEXT,
            result_snapshot TEXT);
        CREATE TABLE scheduling_rebuild_lineage (new_assignment_id INT,old_assignment_identity TEXT,
            rebuild_event_id INT,lineage_ordinal INT);
        CREATE TABLE confirmed_service_date_versions (id INT,case_no TEXT,version INT,scheduling_version INT,
            is_current INT);
        CREATE TABLE service_date_adjustment_receipts (id INT,case_no TEXT,reverse_receipt_id INT,result_snapshot TEXT);
        UPDATE orders SET status='服務中',service_days=3,actual_end_date='2027-01-02' WHERE case_no='115000001';
        UPDATE scheduling_generations SET status='cancelled',effective_marker=NULL WHERE id=1;
        INSERT INTO scheduling_generations VALUES (2,'115000001','effective',1,2);
        UPDATE scheduling_aggregates SET effective_generation_id=2 WHERE case_no='115000001';
        UPDATE case_staff_assignments SET generation_id=2 WHERE id=2;
        UPDATE staff_schedule SET effective_marker=NULL WHERE work_date='2027-01-03';
        UPDATE staff_schedule SET generation_id=2 WHERE effective_marker=1;
    """)
    def read():
        # Exercise the real report projection (alias order_status, not status).
        return register._select_established_cases(conn, None, None, case_no="115000001")[0]

    assert read()["ordered_subsidy_error"] == "pricing_service_plan_days_mismatch"
    # A shorter declared service volume without the receipt is invalid even
    # when the calendar still holds the full original quota.
    db.execute("UPDATE staff_schedule SET effective_marker=1,generation_id=2 WHERE work_date='2027-01-03'")
    assert read()["ordered_subsidy_error"] == "pricing_service_plan_days_mismatch"
    db.execute("UPDATE staff_schedule SET effective_marker=NULL,generation_id=1 WHERE work_date='2027-01-03'")
    db.execute("INSERT INTO order_terms_change_events VALUES(1,'115000001',?,?)",
               (json.dumps({"service_days": 4}), json.dumps({"service_days": 3})))
    db.execute("INSERT INTO order_terms_apply_receipts VALUES(1,'115000001',1,'服務中',2,1)")
    row = read()
    before = row["ordered_subsidy_source"]
    assert before.projection.covered_hours == (16 if reverse else 8)
    assert before.projection.service_end == (date(2026, 12, 31) if reverse else date(2027, 1, 2))
    assert register.project_receivable_estimate(row).amount_ntd == (4800 if reverse else 2400)

    # Receipt is not a blanket authorization to accept any incomplete schedule.
    db.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE work_date='2027-01-02'")
    assert read()["ordered_subsidy_error"] == "pricing_service_plan_days_mismatch"
    db.execute("UPDATE staff_schedule SET effective_marker=1 WHERE work_date='2027-01-02'")
    db.execute("UPDATE order_terms_change_events SET after_terms=? WHERE id=1", (json.dumps({"service_days": 2}),))
    assert read()["ordered_subsidy_error"] == "pricing_service_plan_days_mismatch"
    db.execute("UPDATE order_terms_change_events SET after_terms=? WHERE id=1", (json.dumps({"service_days": 3}),))

    source_date = "2026-12-31" if reverse else "2027-01-02"
    target_date = "2027-04-02"
    original = {"service_date": source_date, "staff_id": 1, "hours_override": None}
    split = [{"service_date": day, "staff_id": 1, "hours_override": 4} for day in (source_date, target_date)]
    db.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE work_date=?", (source_date,))
    for index, day in enumerate((source_date, target_date), start=10):
        db.execute("INSERT INTO staff_schedule(case_no,assignment_id,generation_id,effective_marker,is_work_day,"
                   "work_date,service_hours_override,id) VALUES('115000001',2,2,1,1,?,4,?)", (day, index))
    db.execute("INSERT INTO service_date_adjustment_receipts VALUES(1,'115000001',NULL,?)",
               (json.dumps({"removed": [original], "inserted": split,
                            "scheduling_version": 3, "confirmed_version": None}),))
    during = read()["ordered_subsidy_source"]
    assert during.projection == before.projection
    assert during.assignment_projection(2) == before.assignment_projection(2)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("transfer_offset", [0, 4])
@pytest.mark.parametrize("receipt_family", ["leave_v1", "leave_v2", "terms"])
def test_ordered_subsidy_verified_leave_slices_retain_original_cap_and_period(
    report_source, reverse, transfer_offset, receipt_family, monkeypatch,
):
    """Read exact immutable ledger via production SQL, not physical date sort."""
    import json
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.orders.financial_service_slices import FinancialServiceSlice
    from infrastructure.mysql.leave_financial_slices import slice_snapshot
    from infrastructure.mysql.ordered_government_subsidy_source import load_ordered_subsidy_source
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
    from domains.payroll.calculation import build_case_payroll_candidate, rate_snapshot, PayrollPolicyKind
    from domains.client_finance.obligation_planning import financial_slice_charge_days, ClientFinanceTermsFacts, ClientPaymentTerms
    from shared_kernel.money import MoneyNTD
    from shared_kernel.fingerprints import fingerprint_payload

    conn = _ordered_report_fixture(report_source, reverse=reverse)
    db = conn.connection
    db.row_factory = lambda cursor, row: {
        column[0]: date.fromisoformat(value) if value and column[0] in {
            "actual_end_date", "service_end_date", "work_date", "original_work_date", "resulting_service_date",
        } else value for column, value in zip(cursor.description, row, strict=True)
    }
    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(40),
        HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(4))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 350), HourlyRates(0, 320))
    plans = (ServicePricingPlan(2, Decimal(24), self_pay),
             ServicePricingPlan(2, Decimal(8), entitlement))
    if reverse:
        plans = plans[::-1]
    db.execute("UPDATE case_pricing_events SET pricing_json=?", (json.dumps(ordered_plans_payload(entitlement, plans)),))
    order = db.execute("SELECT * FROM orders WHERE case_no='115000001'").fetchone()
    before = load_ordered_subsidy_source(conn, order)
    assert before.projection.covered_hours == 8
    dates = (date(2026,12,30), date(2026,12,31), date(2027,1,2), date(2027,1,3))
    source = dates[1 if reverse else 3]
    physical = date(2027,4,2)
    slices = []
    for index, day in enumerate(dates):
        hours = Decimal(8 if ((index < 2) == reverse) else 24)
        if day != source:
            slices.append(FinancialServiceSlice("assignment:6", day, hours, Decimal(0), hours,
                day, 1, "assignment:2", 1, False, 1))
            continue
        for offset in (0, 4):
            transferred = offset == transfer_offset
            effective_date = physical if transferred else source
            slices.append(FinancialServiceSlice("assignment:6", day, hours, Decimal(offset), Decimal(4),
                effective_date, 2 if transferred else 1, "assignment:5" if transferred else "assignment:2",
                2 if transferred else 1, False, 1))
    slices = tuple(sorted(slices, key=lambda part: (part.effective_date, part.source_date, part.offset)))
    db.create_function("JSON_CONTAINS_PATH", 3,
                       lambda snapshot, mode, path: int(path.removeprefix("$.") in json.loads(snapshot)))
    db.executescript("""
        ALTER TABLE scheduling_generations ADD COLUMN resulting_aggregate_version INT;
        UPDATE scheduling_generations SET resulting_aggregate_version=3 WHERE id=1;
        ALTER TABLE scheduling_aggregates ADD COLUMN aggregate_version INT;
        UPDATE scheduling_aggregates SET aggregate_version=3 WHERE case_no='115000001';
        CREATE TABLE confirmed_service_date_versions (id INT,case_no TEXT,version INT,scheduling_version INT,is_current INT);
        CREATE TABLE service_date_adjustment_receipts (id INT,case_no TEXT,reverse_receipt_id INT,result_snapshot TEXT);
        CREATE TABLE order_actual_start_apply_receipts (scheduling_command_receipt_id INT,case_no TEXT,result_snapshot TEXT);
        ALTER TABLE staff_schedule ADD COLUMN staff_id INT;
        UPDATE staff_schedule SET staff_id=1;
        INSERT INTO case_staff_assignments VALUES (5,'115000001',2,'completed',3,1);
        INSERT INTO case_staff_assignments VALUES (6,'115000001',1,'replaced',2,0);
        INSERT INTO staff_schedule
          (case_no,assignment_id,generation_id,effective_marker,is_work_day,work_date,service_hours_override,id,staff_id)
          SELECT case_no,6,0,NULL,1,work_date,NULL,id+20,staff_id FROM staff_schedule WHERE generation_id=1;
        CREATE TABLE scheduling_leave_substitution_outcomes (id INT,batch_key TEXT,item_index INT,
            outcome_snapshot TEXT,result_fingerprint TEXT,original_assignment_id INT,
            original_schedule_id INT,original_staff_id INT,original_work_date TEXT,
            resulting_assignment_id INT,resulting_staff_id INT,resulting_service_date TEXT);
    """)
    db.execute("UPDATE staff_schedule SET service_hours_override=4 WHERE generation_id=1 AND work_date=?", (source.isoformat(),))
    db.execute("""INSERT INTO staff_schedule
        (case_no,assignment_id,generation_id,effective_marker,is_work_day,work_date,service_hours_override,id,staff_id)
        VALUES ('115000001',5,1,1,1,?,4,5,2)""", (physical.isoformat(),))
    snapshot = {
        "original_assignment_id": 2, "original_schedule_id": 4, "original_staff_id": 1,
        "original_work_date": source.isoformat(), "resulting_assignment_id": 5,
        "resulting_staff_id": 2, "resulting_service_date": physical.isoformat(),
        "financial_service_slices": slice_snapshot(slices),
    }
    db.execute("INSERT INTO scheduling_leave_substitution_outcomes VALUES(1,'fake-batch',0,?,?,2,4,1,?,5,2,?)",
        (json.dumps(snapshot), fingerprint_payload(snapshot).value, source.isoformat(), physical.isoformat()))
    db.execute("""INSERT INTO scheduling_command_receipts
        (id,case_no,command_family,resulting_scheduling_version,resulting_generation_id,command_fingerprint,
         preview_fingerprint,result_snapshot) VALUES(1,'115000001','scheduling_leave_substitution',3,1,'cmd','preview',?)""",
        (json.dumps({"case_no":"115000001","generation_number":1,"scheduling_version":3}),))
    db.execute("INSERT INTO scheduling_leave_substitution_batches VALUES('fake-batch','115000001','cmd','preview',1)")
    db.execute("INSERT INTO scheduling_leave_substitution_receipts VALUES('fake-batch','115000001','cmd','preview','[1]',3,1,?,1)",
        (json.dumps({"case_no":"115000001","preview_fingerprint":"preview","outcome_event_ids":[1]}),))

    floor_fee = 0
    if receipt_family == "leave_v2":
        from infrastructure.mysql.leave_financial_floor_fees import floor_fee_snapshot
        floor_fee = 200
        retained = slice_snapshot(slices)
        retained["version"] = 2
        retained["original_assignment_floor_fees"] = floor_fee_snapshot(
            slices, (("assignment:6", MoneyNTD(floor_fee)),))
        snapshot["financial_service_slices"] = retained
        db.execute("UPDATE scheduling_leave_substitution_outcomes SET outcome_snapshot=?,result_fingerprint=?",
            (json.dumps(snapshot), fingerprint_payload(snapshot).value))
    elif receipt_family == "terms":
        from infrastructure.mysql.leave_financial_floor_fees import floor_fee_snapshot
        floor_fee = 200
        # Same canonical source after a Terms owner transition, including its
        # verified original-assignment floor allocation envelope.
        retained = slice_snapshot(slices)
        retained["version"] = 2
        retained["original_assignment_floor_fees"] = floor_fee_snapshot(
            slices, (("assignment:6", MoneyNTD(floor_fee)),))
        payload = {"case_no": "115000001", "generation_number": 1, "scheduling_version": 3,
            "assignment_ids": {"a": 2, "b": 5}, "terms_financial_slices": {
                "source_fingerprint": "a" * 64, "retained": retained, "retained_floor_fee_ntd": floor_fee}}
        db.execute("DELETE FROM scheduling_leave_substitution_receipts")
        db.execute("UPDATE scheduling_command_receipts SET command_family='orders_terms_rebuild',result_snapshot=?",
            (json.dumps(payload),))
    after = load_ordered_subsidy_source(conn, order)
    assert after.projection == before.projection
    # Transfer the covered half or excess half of one original cap unit.
    transferred_projection, _ = after.assignment_projection(5)
    assert transferred_projection.covered_hours == (4 if transfer_offset == 0 else 0)
    assert transferred_projection.service_end == source
    assert transferred_projection.amount_ntd == (1200 if transfer_offset == 0 else 0)
    assert after.assignment_projection(2)[0].amount_ntd + transferred_projection.amount_ntd == before.projection.amount_ntd
    assert len(financial_slice_charge_days(slices)) == 4
    assert sum(day.service_hours for day in financial_slice_charge_days(slices)) == 64
    # A later holiday policy toggle affects only actual physical work, while
    # original source day and offsets continue to own the subsidy cap.
    from infrastructure.mysql.order_terms_read_model import project_financial_slice_holidays
    projected = project_financial_slice_holidays(slices, (physical,))
    charge_days = financial_slice_charge_days(projected)
    source_charge = next(day for day in charge_days if day.service_date == source)
    assert source_charge.holiday_hour_segments == ((Decimal(transfer_offset), Decimal(4)),)
    assert not any(part.double_pay for part in slices)  # receipt not rewritten
    assert not any(day.holiday_hours for day in financial_slice_charge_days(
        project_financial_slice_holidays(projected, ())))
    client = ClientFinanceTermsFacts("SYNTH", 1, 24, MoneyNTD(0), charge_days,
        ClientPaymentTerms(0, MoneyNTD(350), dates[0], dates[0], None), (),
        pricing=entitlement, ordered_pricing_plans=plans)
    assert sum(row.covered_hours for row in client.ordered_allocations) == 8
    # Same ledger is accepted by rebuilt payroll; no physical-day cap reset.
    assignments = ({"id": 2, "staff_id": 1}, {"id": 5, "staff_id": 2})
    from infrastructure.mysql.payroll_rebuild_repository import _financial_slice_schedules, _service_facts, _schedule_index, _payroll_terms
    schedules = _financial_slice_schedules(slices, assignments)
    facts = _service_facts(assignments, _schedule_index(assignments, schedules))
    from infrastructure.mysql.terms_financial_slices import load_current_financial_floor_fees
    floor_fees = load_current_financial_floor_fees(conn, "115000001", 1, lock=False)
    assert floor_fees == ((("assignment:6", MoneyNTD(200)),) if floor_fee else ())
    payroll_terms = _payroll_terms({"service_days": 4, "service_hours_per_day": 24, "floor_fee": floor_fee,
        "ordered_pricing_plans": plans, "financial_service_slices": slices,
        "original_assignment_floor_fees": floor_fees}, entitlement)
    payroll = build_case_payroll_candidate(facts, tuple(rate_snapshot(
        item.assignment_identity, "v1", PayrollPolicyKind.SUBSIDIZED_CITIZEN) for item in facts), payroll_terms)
    transferred = next(item for item in payroll.assignments if item.staff_id == 2)
    assert transferred.actual_hours == 4
    assert transferred.covered_salary == (1200 if transfer_offset == 0 else 0)
    assert transferred.excess_salary == (0 if transfer_offset == 0 else 1280)
    assert transferred.floor_fee_allocated == MoneyNTD(25 if floor_fee else 0)
    assert sum(item.floor_fee_allocated.amount for item in payroll.assignments) == floor_fee
    if floor_fee:
        # Real rebuild entry must carry the same immutable map rather than
        # collecting it from current schedule/day counts or mutable payables.
        from infrastructure.mysql import payroll_rebuild_repository as rebuild
        from infrastructure.mysql import order_terms_read_model as terms_read
        from infrastructure.mysql import pricing_configuration_repository as pricing
        root = {**order, "case_no": "115000001", "effective_generation_id": 1,
            "aggregate_version": 4, "order_status": "訂單完成", "floor_fee": floor_fee,
            "staff_payment_due_date": date(2027,8,15), "client_identity_status": "補助市民"}
        monkeypatch.setattr(rebuild, "_load_root", lambda *a, **k: root)
        monkeypatch.setattr(rebuild, "_load_assignments", lambda *a, **k: assignments)
        monkeypatch.setattr(pricing, "find_service_shortening_pricing_basis", lambda *a, **k: None)
        monkeypatch.setattr(pricing, "load_case_ordered_service_plans", lambda *a, **k: plans)
        monkeypatch.setattr(pricing, "load_case_pricing", lambda *a, **k: entitlement)
        monkeypatch.setattr(terms_read, "is_holiday_pricing_excluded", lambda *a, **k: True)
        monkeypatch.setattr(rebuild, "_load_rates", lambda *a, **k: tuple({
            "assignment_id": row["id"], "policy_version": "v1", "policy_kind": "subsidized_citizen",
            "hourly_rate_ntd": 350,
        } for row in assignments))
        monkeypatch.setattr(rebuild, "_apply_explicit_case_rate", lambda _c, _case, rows, _lock: rows)
        monkeypatch.setattr(rebuild, "_load_adjustments", lambda *a, **k: ())
        monkeypatch.setattr(rebuild, "_load_obligations", lambda *a, **k: ())
        actual_rebuild = rebuild.MySqlPayrollRebuildRepository(conn).load("115000001", for_update=False)
        assert actual_rebuild.terms.original_assignment_floor_fees == floor_fees
        assert actual_rebuild.terms.financial_service_slices == slices
        actual = build_case_payroll_candidate(
            actual_rebuild.service_facts, actual_rebuild.rate_snapshots, actual_rebuild.terms)
        assert next(item for item in actual.assignments if item.staff_id == 2).floor_fee_allocated == MoneyNTD(25)
    with pytest.raises(ValueError, match="payroll_handover_settlement_required"):
        _financial_slice_schedules(slices, ({"id": 2, "staff_id": 1}, {"id": 6, "staff_id": 2}))
