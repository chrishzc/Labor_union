"""Contract tests for typed tpl_info_01/tpl_info_02 projections."""

from __future__ import annotations

from datetime import date, timedelta
import json

import pytest

from subsystems.orders.order_information import (
    build_case_information,
    build_candidate_information,
    build_formal_information_sections,
    OrderInformationOwnerSnapshot,
    OrderInformationQueryService,
    OrderInformationTemplate,
)
from subsystems.line.service_start_messages import case_information_card
from subsystems.line.table_image_contracts import candidate_information_document, information_document


@pytest.mark.parametrize("audience", ["customer", "staff"])
@pytest.mark.parametrize(("facts", "issues", "expected"), [
    ({}, {}, ("無", "無")),
    ({"special_holidays": "", "notes": "  "}, {}, ("無", "無")),
    ({}, {"special_holidays": "missing", "notes": "missing"}, ("無", "無")),
    ({"special_holidays": "2027-02-04", "notes": "請先聯絡"}, {}, ("2027-02-04", "請先聯絡")),
])
def test_other_agreement_values_in_order_preview_and_line_card(audience, facts, issues, expected):
    sections = (
        build_formal_information_sections(1, facts, issues)
        if audience == "customer"
        else build_candidate_information(
            "CASE-1", 9, 1, {**facts, "staff_name": "測試月嫂"}, issues, "recipient-a"
        ).line_sections
    )
    other = dict(next(section.rows for section in sections if section.title == "其他約定"))
    labels = ("特殊休假日", "注意事項")
    assert tuple(other[label] for label in labels) == expected

    def flex_rows(node):
        if not isinstance(node, dict):
            return
        children = node.get("contents", ())
        if node.get("layout") == "horizontal" and len(children) == 2:
            if all(child.get("type") == "text" for child in children):
                yield tuple(child["text"] for child in children)
        for child in children:
            yield from flex_rows(child)

    message = case_information_card("CASE-1", "測試月嫂", sections)
    rendered = dict(flex_rows(message["contents"]["body"]))
    assert tuple(rendered[label] for label in labels) == expected


def test_candidate_information_works_without_assignment_or_beclass_and_binds_content():
    facts = {"case_no": "INQUIRY-1", "staff_name": "測試月嫂", "assigned_start_date": date(2026, 10, 1),
             "assigned_end_date": date(2026, 10, 5), "service_hours_per_day": 8,
             "address": "測試市範例路 1 號", "client_name": "測試客戶", "phone": "0900000000",
             "requires_cooking": False, "service_time": "09:00–17:00", "total_salary": None,
             "deposit_amount": 12000, "deposit_due_date": date(2026, 9, 20),
             "first_payment_amount": 36000, "first_payment_due_date": date(2026, 10, 1),
             "second_payment_amount": 0, "second_payment_due_date": None,
             "floor_fee": 0, "floor_fee_due_date": None,
             "total_employer_self_pay_payable": 48000}
    first = build_candidate_information("INQUIRY-1", 9, 1, facts, {}, "recipient-a")
    second = build_candidate_information("INQUIRY-1", 9, 2, facts, {}, "recipient-a")
    assert "預計服務開始日期：2026-10-01" in first.text
    assert "預估總薪資：待確認" in first.text
    assert "預計發薪日" not in first.text
    assert "每日服務時數：8" in first.text
    assert "下廚需求：不需要下廚" in first.text
    assert "訂金金額" not in first.text
    assert "食材準備參考" in second.text
    sections = {section.title: dict(section.rows) for section in first.line_sections}
    first_rows = sections["服務約定"]
    assert [label for label, _ in first.line_sections[0].rows[:9]] == [
        "預計服務開始日",
        "預計服務結束日",
        "每日服務時段",
        "每日服務時數",
        "服務方式",
        "希望服務天數",
        "服務地址",
        "下廚需求",
        "胎數",
    ]
    assert first_rows["每日服務時數"] == "8"
    assert first_rows["服務地址"] == facts["address"]
    shared = build_case_information("INQUIRY-1", 1, facts, {})
    assert shared.line_sections == first.line_sections
    assert "服務地址：測試市範例路 1 號" in first.text
    assert facts["client_name"] not in first.text and facts["phone"] not in first.text
    assert facts["address"] not in {value for section in second.line_sections for _, value in section.rows}
    changed = {**facts, "address": "測試市範例路 2 號"}
    assert shared.content_fingerprint != build_case_information("INQUIRY-1", 1, changed, {}).content_fingerprint
    assert first.preview_fingerprint != build_candidate_information("INQUIRY-1", 9, 1, changed, {}, "recipient-a").preview_fingerprint
    assert first_rows["下廚需求"] == "不需要下廚"
    assert '客戶付款約定' not in sections
    assert sections['月嫂薪資']['薪資單價'] == '待確認'
    assert sections['月嫂薪資']['預估總薪資'] == '待確認'
    assert all(label not in {"客戶名稱", "聯絡電話", "服務地址"} for section in second.line_sections for label, _ in section.rows)
    assert first.preview_fingerprint != second.preview_fingerprint
    assert first.preview_fingerprint != build_candidate_information("INQUIRY-1", 10, 1, facts, {}, "recipient-a").preview_fingerprint
    assert first.preview_fingerprint != build_candidate_information("INQUIRY-1", 9, 1, facts, {}, "recipient-b").preview_fingerprint
    assert first.preview_fingerprint == build_candidate_information("INQUIRY-1", 9, 1, {**facts, "total_salary": 48000}, {}, "recipient-a").preview_fingerprint
    assert first.preview_fingerprint != build_candidate_information("INQUIRY-1", 9, 1, {**facts, "staff_salary_total": "預估 NT$ 48,000"}, {}, "recipient-a").preview_fingerprint
from infrastructure.mysql.order_information_repository import (
    MySqlOrderInformationRepository,
)
from domains.case_import.order_information import project_order_information


class _Repository:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot
        self.calls = []

    def load_owner_snapshot(self, case_no, assignment_id=None):
        self.calls.append((case_no, assignment_id))
        if self.snapshot is None or self.snapshot.case_no != case_no:
            return None
        if assignment_id is not None and self.snapshot.assignment_id != assignment_id:
            return None
        return self.snapshot


def _snapshot():
    return OrderInformationOwnerSnapshot(
        case_no="CASE-1",
        assignment_id=7,
        facts={
            "case_no": "CASE-1",
            "staff_name": "月嫂甲",
            "client_name": "客戶甲",
            "assigned_start_date": date(2026, 9, 1),
            "assigned_end_date": date(2026, 9, 20),
            "service_days": 20,
            "service_hours_per_day": 10,
            "requires_cooking": True,
            "service_time": "08:00–18:00",
            "address": "新竹市",
            "phone": "0900000000",
            "total_salary": 48000,
            "salary_payment_date": date(2026, 10, 5),
            "special_holidays": "2026-09-07、2026-09-14",
            "notes": "請注意寶寶作息",
            "dietary_habits": "葷食",
            "vegetarian_preference": "可以",
            "alcohol_ratio": "半酒",
            "cooking_oil_type": "苦茶油",
            "maternal_allergy": "無",
            "special_care_notes": "依需求照顧",
            "meal_preferences": "清淡",
            "cooking_tools": "電鍋",
            "bath_water_prep": "中藥包煮沸",
            "breastfeeding_method": "母乳",
            "multi_birth_count": "單胞胎",
            "stair_floor_fee_mode": "電梯",
            "parking_space_provided": "有",
            "other_babies_present": "無",
        },
        owner_fingerprints={"orders": "a" * 64, "scheduling": "b" * 64},
    )


def test_info_01_uses_exact_typed_owner_values_and_no_legacy_execution_dates():
    repository = _Repository(_snapshot())
    result = OrderInformationQueryService(repository).preview(
        OrderInformationTemplate.INFO_01, "CASE-1", 7
    )

    assert result.can_render is True
    assert result.blockers == ()
    assert result.warnings == ()
    values = {field.field_id: field.value for field in result.fields}
    assert values["f_104_c4"] == date(2026, 9, 1)
    assert values["f_105_c5"] == date(2026, 9, 20)
    assert "f_110_ca" not in values
    assert "f_111_cb" not in values
    assert values["f_114_ce"] == "2026-09-07、2026-09-14"
    assert repository.calls == [("CASE-1", 7)]


def test_info_02_uses_case_import_typed_projection_without_raw_passthrough():
    result = OrderInformationQueryService(_Repository(_snapshot())).query(
        "tpl_info_02", "CASE-1", 7
    )

    assert result.can_render is True
    assert result.blockers == ()
    assert result.warnings == ()
    assert all("survey_details" not in blocker for blocker in result.blockers)
    field = next(item for item in result.fields if item.field_id == "f_206_e6")
    assert field.owner == "case_import"
    assert field.source == "case_import.order_information.dietary_habits"
    assert field.value == "葷食"


def test_info_02_warns_only_for_missing_case_import_field_without_blocking_render():
    snapshot = _snapshot()
    facts = dict(snapshot.facts)
    facts["cooking_tools"] = None
    missing = OrderInformationOwnerSnapshot(
        snapshot.case_no,
        snapshot.assignment_id,
        facts,
        snapshot.owner_fingerprints,
    )
    result = OrderInformationQueryService(_Repository(missing)).query(
        "tpl_info_02", "CASE-1", 7
    )
    assert result.can_render is True
    assert result.blockers == ()
    assert "order_information_required_field_missing:f_213_ed" in result.warnings
    assert all("f_206_e6" not in warning for warning in result.warnings)


def test_staff_projection_requires_exact_assignment_target():
    repository = _Repository(_snapshot())
    service = OrderInformationQueryService(repository)

    with pytest.raises(ValueError) as error:
        service.query("tpl_info_01", "CASE-1", 8)

    assert str(error.value) == "找不到指定案件或服務人員指派。"


@pytest.mark.parametrize("template_id", ["tpl_info_01", "tpl_info_02"])
def test_templates_declare_typed_owner_and_requiredness_metadata(template_id):
    import json
    from pathlib import Path

    template = json.loads(
        (Path("db/templates") / f"{template_id}.json").read_text(encoding="utf-8")
    )
    assert template["fields"]
    for field in template["fields"]:
        assert field["owner"]
        assert field["requiredness"] in {"required", "conditional", "optional"}
        assert field["status"] in {"resolved", "unresolved"}
    assert all(
        "survey_details" not in str(field).lower() for field in template["fields"]
    )
    if template_id == "tpl_info_01":
        by_id = {field["id"]: field for field in template["fields"]}
        assert "f_110_ca" not in by_id
        assert "f_111_cb" not in by_id
        assert by_id["f_106_c6"]["source"] == "order.service_hours_per_day"
        assert by_id["f_109_c9"]["source"] == "order.requires_cooking"
        assert by_id["f_112_cc"]["db_key"] == "deposit_amount"
        assert by_id["f_113_cd"]["db_key"] == "deposit_due_date"
        assert by_id["f_116_cg"]["db_key"] == "first_payment_amount"
        assert by_id["f_117_ch"]["db_key"] == "first_payment_due_date"
        assert by_id["f_114_ce"]["source"] == "order.custom_rest_dates"
        assert by_id["f_115_cf"]["label"] == "注意事項備註"
    else:
        assert "f_204_e4" not in {field["id"] for field in template["fields"]}


class _Cursor:
    def __init__(self):
        self.rows = []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, statement, params):
        self.executed.append((statement, params))
        if "FROM orders" in statement:
            self.rows = [
                {
                    "case_no": "CASE-1",
                    "planned_start_date": date(2026, 9, 1),
                    "planned_end_date": date(2026, 9, 20),
                    "service_days": 20,
                    "service_hours_per_day": 10,
                    "requires_cooking": 1,
                    "service_start_time": timedelta(hours=8),
                    "service_end_time": timedelta(hours=18),
                    "service_end_day_offset": 0,
                    "floor_fee": 0,
                    "custom_rest_dates": '["2026-09-07"]',
                    "client_identity_status": "一般市民",
                    "client_hourly_rate_ntd": 300,
                    "payroll_hourly_rate_ntd": 300,
                    "client_name": "客戶甲",
                    "client_phone": "0900000000",
                    "client_address": "新竹市",
                    "client_notes": None,
                    "_case_import_payload": json.dumps(
                        {"月子餐點調理喜好/飲食習慣：": "葷食"},
                        ensure_ascii=False,
                    ),
                }
            ]
        elif "FROM caregiver_matching_plans plan" in statement:
            self.rows = [
                {
                    "assignment_id": 17,
                    "staff_id": 9,
                    "assigned_start_date": date(2026, 9, 1),
                    "assigned_end_date": date(2026, 9, 20),
                    "staff_name": "月嫂甲",
                }
            ]
        elif "FROM caregiver_candidate_contact_entries" in statement:
            self.rows = [
                {
                    "staff_name": "月嫂甲",
                    "line_user_id": "U" + "a" * 32,
                    "assigned_start_date": date(2026, 9, 1),
                    "assigned_end_date": date(2026, 9, 20),
                }
            ]
        elif "FROM case_staff_assignments" in statement:
            self.rows = [
                {
                    "assignment_id": 7,
                    "case_no": "CASE-1",
                    "staff_id": 9,
                    "assigned_start_date": date(2026, 9, 1),
                    "assigned_end_date": date(2026, 9, 20),
                    "hourly_rate": 2400,
                    "status": "active",
                    "staff_name": "月嫂甲",
                }
            ]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self):
        self.cursor_instance = _Cursor()

    def cursor(self):
        return self.cursor_instance


@pytest.mark.parametrize(("survey", "corrections", "expected"), [
    ({"代購食材": "需月嫂代購(實報實銷)"}, {}, "需月嫂代購(實報實銷)"),
    ({"代購食材": "自行準備"}, {}, "自行準備"),
    ({"代購食材": "需月嫂代購(實報實銷)"}, {"ingredient_purchase": "自行準備"}, "自行準備"),
    ({"代購食材": "需月嫂代購(實報實銷)"}, {"ingredient_purchase": None}, "待確認"),
    ({}, {}, "待確認"),
    ({"代購食材": "未知選項"}, {}, "待確認"),
])
def test_ingredient_purchase_is_shared_by_both_matching_previews_and_table_documents(
    survey: dict[str, str], corrections: dict[str, str | None], expected: str,
) -> None:
    class SurveyCursor(_Cursor):
        def execute(self, statement: str, params: tuple[object, ...]) -> None:
            super().execute(statement, params)
            if "FROM orders" in statement:
                self.rows[0].update(
                    _case_import_payload=json.dumps(survey, ensure_ascii=False),
                    _case_import_corrections=json.dumps(corrections, ensure_ascii=False),
                )

    connection = _Connection()
    connection.cursor_instance = SurveyCursor()
    repository = MySqlOrderInformationRepository(connection)
    common_preview = repository.preview_case_information("CASE-1", 2)
    candidate = repository.preview_candidate_information("CASE-1", 17, 2)
    customer = repository.preview_matching_plan_information("CASE-1", 51, 2)

    label = "代購食材"
    group = "飲食與照護需求"
    assert dict(next(section.rows for section in common_preview.line_sections if section.title == group))[label] == expected
    assert f"{label}：{expected}" in candidate.text
    assert f"{label}：{expected}" in customer[0]["text"]
    candidate_table = candidate_information_document(
        "CASE-1", 2, tuple((section.title, section.rows) for section in candidate.line_sections),
    )
    customer_table = information_document("訂單資訊－2", "CASE-1", customer, info_type=2)
    for table in (candidate_table, customer_table):
        rows = next(section.rows for section in table.sections if section.title == group)
        assert dict(rows)[label] == expected


def test_mysql_adapter_projects_case_import_source_before_returning_owner_snapshot():
    snapshot = MySqlOrderInformationRepository(_Connection()).load_owner_snapshot(
        "CASE-1", 7
    )

    assert snapshot is not None
    assert snapshot.facts["dietary_habits"] == "葷食"
    assert snapshot.facts["requires_cooking"] is True
    assert snapshot.facts["service_time"] == "08:00–18:00"
    assert "_case_import_payload" not in snapshot.facts
    assert snapshot.field_issues == {}
    assert "case_import" in snapshot.owner_fingerprints


def test_order_information_http_view_serializes_the_typed_query_fingerprint():
    from api.routes.orders import _order_information_endpoint
    result = _order_information_endpoint(
        lambda: OrderInformationQueryService(MySqlOrderInformationRepository(_Connection())).query("tpl_info_01", "CASE-1", 7),
        "order-information-query",
    ).model_dump(mode="json")
    assert result["success"] is True
    assert len(result["data"]["preview_fingerprint"]) == 64


@pytest.mark.parametrize('info_type', [1, 2])
def test_formal_plan_information_does_not_require_unused_payroll_sources(monkeypatch, info_type):
    from infrastructure.mysql import order_information_repository as adapter

    original_execute = _Cursor.execute

    def without_rates(cursor, statement, params):
        original_execute(cursor, statement, params)
        if "FROM orders" in statement and cursor.rows:
            cursor.rows[0].update(payroll_hourly_rate_ntd=None, client_hourly_rate_ntd=None)

    monkeypatch.setattr(_Cursor, 'execute', without_rates)
    monkeypatch.setattr(adapter, '_matching_plan_payroll_estimates',
                        lambda *_args: pytest.fail('unused payroll calculation must not gate customer information'))
    rows = MySqlOrderInformationRepository(_Connection()).preview_matching_plan_information('CASE-1', 51, info_type)
    assert len(rows) == 1
    assert f'訂單資訊－{info_type}' in rows[0]['text']
    assert '總薪資' not in rows[0]['text']
    assert '預計發薪日' not in rows[0]['text']


def test_formal_plan_information_one_excludes_staff_payroll_terms(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import order_information_repository as adapter

    monkeypatch.setattr(
        adapter.MySqlFullContractProjectionRepository,
        "load_client_projection",
        lambda self, case_no: SimpleNamespace(facts={
            "deposit_amount": 12000, "deposit_due_date": date(2026, 9, 20),
            "first_payment_amount": 48000, "first_payment_due_date": date(2026, 10, 1),
            "second_payment_amount": 0, "second_payment_due_date": None,
            "floor_fee": 0, "total_employer_self_pay_payable": 60000,
        }),
    )
    rows = MySqlOrderInformationRepository(_Connection()).preview_matching_plan_information(
        "CASE-1", 51, 1
    )

    assert len(rows) == 1
    assert "總薪資" not in rows[0]["text"]
    assert "預計發薪日" not in rows[0]["text"]
    assert "訂金金額：NT$ 12,000" in rows[0]["text"]
    assert "第一期金額：NT$ 48,000" in rows[0]["text"]
    assert "客戶應付總額：NT$ 60,000" in rows[0]["text"]
    assert "預計訂金繳款日：2026-09-20" in rows[0]["text"]


def test_contract_payment_preview_reuses_information_one_projection_amounts(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import order_information_repository as adapter

    monkeypatch.setattr(
        adapter.MySqlFullContractProjectionRepository,
        "load_client_projection",
        lambda self, case_no: SimpleNamespace(facts={
            "deposit_amount": 13000, "deposit_due_date": date(2026, 9, 20),
            "first_payment_amount": 45000, "first_payment_due_date": date(2026, 10, 1),
            "second_payment_amount": 3000, "second_payment_due_date": date(2026, 10, 20),
            "floor_fee": 1000, "total_employer_self_pay_payable": 61000,
        }),
    )
    repository = MySqlOrderInformationRepository(_Connection())

    assert repository.contract_payment_preview("CASE-1") == {
        "deposit_amount_ntd": 13000,
        "first_payment_amount_ntd": 45000,
        "second_payment_amount_ntd": 3000,
        "floor_fee_ntd": 1000,
        "total_amount_ntd": 61000,
    }
    rows = repository.preview_matching_plan_information("CASE-1", 51, 1)
    assert "訂金金額：NT$ 13,000" in rows[0]["text"]
    assert "第一期金額：NT$ 45,000" in rows[0]["text"]
    assert "第二期金額：NT$ 3,000" in rows[0]["text"]
    assert "客戶應付總額：NT$ 61,000" in rows[0]["text"]


def test_candidate_information_one_displays_staff_salary_and_never_client_payment_terms():
    preview = MySqlOrderInformationRepository(_Connection()).preview_candidate_information(
        "CASE-1", 91, 1
    )

    assert any(section.title == '月嫂薪資' for section in preview.line_sections)
    assert '預估總薪資' in preview.text and '薪資單價' in preview.text
    assert '客戶付款約定' not in preview.text and '訂金金額' not in preview.text


def test_staff_estimate_uses_payroll_rate_independently_of_client_money(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import order_information_repository as adapter
    original_execute = _Cursor.execute
    def staff_rate(cursor, statement, params):
        original_execute(cursor, statement, params)
        if 'FROM orders' in statement and cursor.rows:
            cursor.rows[0].update(payroll_hourly_rate_ntd=450, client_hourly_rate_ntd=999)
    monkeypatch.setattr(_Cursor, 'execute', staff_rate)
    monkeypatch.setattr(adapter.MySqlFullContractProjectionRepository, 'load_client_projection',
        lambda *args, **kwargs: SimpleNamespace(facts={'total_employer_self_pay_payable': 999999}))
    preview = MySqlOrderInformationRepository(_Connection()).preview_candidate_information('CASE-1', 91, 1)
    salary = dict(next(section.rows for section in preview.line_sections if section.title == '月嫂薪資'))
    assert salary['薪資單價'] == 'NT$ 450／時'
    assert salary['預估總薪資'] == '預估 NT$ 90,000'
    assert salary['預計付款日'] == '預估 2026-10-15'
    assert '999,999' not in preview.text and '訂金金額' not in preview.text


class _TrialCursor(_Cursor):
    confirmed_dates = (
        date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3),
        date(2026, 9, 4), date(2026, 9, 5),
    )
    double_pay_dates = (date(2026, 9, 4),)

    def execute(self, statement, params):
        super().execute(statement, params)
        if "FROM orders" in statement and self.rows:
            self.rows[0].update(
                service_days=5,
                service_hours_per_day=8,
                floor_fee=1000,
                planned_start_date=date(2026, 9, 1),
                planned_end_date=date(2026, 9, 5),
            )
        elif "FROM caregiver_matching_plans plan" in statement:
            self.rows = [
                {
                    "assignment_id": 17,
                    "staff_id": 9,
                    "assigned_start_date": date(2026, 9, 1),
                    "assigned_end_date": date(2026, 9, 3),
                    "staff_name": "月嫂甲",
                },
                {
                    "assignment_id": 18,
                    "staff_id": 10,
                    "assigned_start_date": date(2026, 9, 4),
                    "assigned_end_date": date(2026, 9, 5),
                    "staff_name": "月嫂乙",
                },
            ]
        elif "confirmed_service_date_versions" in statement:
            self.rows = [{"service_date": day} for day in self.confirmed_dates]
        elif "FROM holidays" in statement:
            self.rows = [{"holiday_date": day, "holiday_name": "測試節日"} for day in self.double_pay_dates]


def test_candidate_trial_uses_confirmed_dates_double_pay_and_floor_fee_without_writes():
    connection = _Connection()
    connection.cursor_instance = _TrialCursor()
    preview = MySqlOrderInformationRepository(connection).preview_candidate_information(
        "CASE-1", 91, 1
    )
    salary = dict(next(section.rows for section in preview.line_sections if section.title == '月嫂薪資'))
    assert salary['預估總薪資'] == '預估 NT$ 15,400'
    assert all(sql.lstrip().startswith("SELECT") for sql, _ in connection.cursor_instance.executed)


def test_saved_segment_trial_uses_own_dates_double_pay_and_floor_share():
    connection = _Connection()
    connection.cursor_instance = _TrialCursor()
    trial = MySqlOrderInformationRepository(connection).preview_caregiver_segment_trial(
        "CASE-1", 51, 18
    )
    assert trial['staff_salary_total'] == '預估 NT$ 7,600'
    assert trial['responsible_day_count'] == 2
    assert trial['double_pay_dates'] == (date(2026, 9, 4),)
    assert all(sql.lstrip().startswith("SELECT") for sql, _ in connection.cursor_instance.executed)


def test_saved_segment_trial_rejects_inconsistent_segment_allocation():
    class MissingDateCursor(_TrialCursor):
        confirmed_dates = _TrialCursor.confirmed_dates[:-1]

    connection = _Connection()
    connection.cursor_instance = MissingDateCursor()
    with pytest.raises(ValueError, match="caregiver_segment_trial_segment_mismatch"):
        MySqlOrderInformationRepository(connection).preview_caregiver_segment_trial(
            "CASE-1", 51, 18
        )


class _HalfHourTrialCursor(_TrialCursor):
    confirmed_dates = (date(2026, 9, 1), date(2026, 9, 2))
    double_pay_dates = ()

    def execute(self, statement, params):
        super().execute(statement, params)
        if "FROM orders" in statement and self.rows:
            self.rows[0].update(
                service_days=len(self.confirmed_dates),
                service_hours_per_day=1.5,
                floor_fee=0,
                payroll_hourly_rate_ntd=301,
                planned_end_date=self.confirmed_dates[-1],
            )


def test_candidate_trial_accumulates_half_hours_to_whole_ntd_boundary():
    connection = _Connection()
    connection.cursor_instance = _HalfHourTrialCursor()
    preview = MySqlOrderInformationRepository(connection).preview_candidate_information(
        "CASE-1", 91, 1
    )
    salary = dict(next(section.rows for section in preview.line_sections if section.title == '月嫂薪資'))
    assert salary['預估總薪資'] == '預估 NT$ 903'


def test_candidate_trial_rejects_final_non_whole_ntd_without_rounding():
    class OneDayCursor(_HalfHourTrialCursor):
        confirmed_dates = (date(2026, 9, 1),)

    connection = _Connection()
    connection.cursor_instance = OneDayCursor()
    with pytest.raises(ValueError, match="payroll_tiered_amount_must_be_whole_ntd"):
        MySqlOrderInformationRepository(connection).preview_candidate_information(
            "CASE-1", 91, 1
        )


@pytest.mark.parametrize("start,end", [
    (date(2026, 11, 10), date(2026, 12, 9)),
    (date(2026, 11, 20), date(2026, 12, 19)),
    (date(2026, 11, 20), date(2026, 12, 9)),
])
def test_candidate_preview_uses_current_order_period_not_initial_contact_period(start, end):
    class Cursor(_Cursor):
        def execute(self, statement, params):
            super().execute(statement, params)
            if "FROM orders" in statement:
                self.rows[0].update(planned_start_date=start, planned_end_date=end)

    connection = _Connection()
    connection.cursor_instance = Cursor()
    preview = MySqlOrderInformationRepository(connection).preview_candidate_information("CASE-1", 17, 1)
    assert f"預計服務開始日期：{start}" in preview.text
    assert f"預計服務結束日期：{end}" in preview.text
    assert all(sql.lstrip().startswith("SELECT") for sql, _ in connection.cursor_instance.executed)


def test_candidate_explicit_recontact_period_is_preserved():
    preview = MySqlOrderInformationRepository(_Connection()).preview_candidate_information(
        "CASE-1", 17, 1, service_period=(date(2026, 10, 1), date(2026, 10, 15)),
    )
    assert "預計服務結束日期：2026-10-15" in preview.text


def test_case_import_projection_keeps_missing_and_ambiguous_answers_field_local():
    result = project_order_information(
        {
            "月子餐點調理喜好/飲食習慣:": "葷食",
            "月子餐點調理喜好/飲食習慣：": "素食",
            "餐點喜忌備註": "清淡",
        }
    )

    assert result.values["dietary_habits"] is None
    assert result.issues["dietary_habits"] == "ambiguous"
    assert result.values["meal_preferences"] == "清淡"
    assert result.values["cooking_tools"] is None


def test_order_information_applies_care_corrections_and_omits_retired_bonus_text():
    from infrastructure.mysql.order_information_repository import _facts
    facts, issues = _facts({
        "_case_import_payload": {"月子餐點調理喜好/飲食習慣": "舊飲食", "特殊計費:甲方同意需另支付當日薪資1倍予乙方。": "舊約定"},
        "_case_import_corrections": {"dietary_habits": "不吃花生", "holiday_pricing_terms": "客戶與月嫂協調獎金", "parking_space_provided": False},
    }, {})
    assert facts["dietary_habits"] == "不吃花生"
    assert "holiday_pricing_terms" not in facts
    assert facts["parking_space_provided"] is False
    assert "dietary_habits" not in issues
    assert "holiday_pricing_terms" not in issues


class _SavedPreviewDatesCursor(_Cursor):
    # Four actual service days in each of the first seven weeks, then two.
    saved = tuple(
        date(2027, 1, 25) + timedelta(weeks=week, days=day)
        for week in range(8)
        for day in (range(4) if week < 7 else (0, 3))
    )

    def __init__(self, *, confirmed=True, assigned=False):
        super().__init__()
        self.confirmed = confirmed
        self.assigned = assigned

    def execute(self, statement, params):
        super().execute(statement, params)
        if statement.startswith("SELECT start_date FROM orders"):
            self.rows = [{"start_date": date(2027, 1, 24)}]
        elif "FROM orders" in statement:
            self.rows[0].update(
                planned_start_date=date(2027, 1, 24),
                planned_end_date=date(2027, 3, 22),
                service_days=30,
            )
        elif "FROM confirmed_service_date_versions" in statement:
            self.rows = [{"service_date": day} for day in self.saved] if self.confirmed else []
        elif "FROM case_staff_assignments" in statement:
            if self.assigned:
                self.rows[0].update(
                    assigned_start_date=date(2027, 1, 26), assigned_end_date=date(2027, 3, 16),
                )
            else:
                self.rows = []


def _displayed_period(sections):
    rows = dict(row for section in sections for row in section.rows)
    return rows.get("預計服務開始日"), rows.get("預計服務結束日")


@pytest.mark.parametrize("audience", ["case", "candidate", "customer"])
@pytest.mark.parametrize(("confirmed", "start", "end"), [
    (True, "2027-01-25", "2027-03-18"),
    (False, "2027-01-24", "2027-03-22"),
])
def test_order_previews_use_saved_service_days_not_stale_order_dates(audience, confirmed, start, end):
    connection = _Connection()
    connection.cursor_instance = _SavedPreviewDatesCursor(confirmed=confirmed)
    repository = MySqlOrderInformationRepository(connection)

    if audience == "customer":
        customer = repository.load_customer_case_information("CASE-1")
        assert customer is not None
        info_one, info_two = customer.information_one, customer.information_two
    elif audience == "case":
        info_one = repository.preview_case_information("CASE-1", 1).line_sections
        case_info_two = repository.preview_case_information("CASE-1", 2)
        assert case_info_two.start_date == date.fromisoformat(start)
        info_two = case_info_two.line_sections
    else:
        info_one = repository.preview_candidate_information("CASE-1", 17, 1).line_sections
        info_two = repository.preview_candidate_information("CASE-1", 17, 2).line_sections

    assert _displayed_period(info_one) == (start, end)
    assert _displayed_period(info_two) == (None, None)
    assert all(sql.lstrip().startswith("SELECT") for sql, _ in connection.cursor_instance.executed)


def test_weekly_service_sheet_groups_by_calendar_week_without_using_its_end_as_service_end(monkeypatch):
    from subsystems.scheduling import candidate_contact_pool_workflow

    connection = _Connection()
    connection.cursor_instance = _SavedPreviewDatesCursor()
    monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: connection)

    weekly = candidate_contact_pool_workflow.preview_case_information("CASE-1", 3)
    assert weekly.start_date == date(2027, 1, 25)
    assert weekly.send_allowed
    assert len(weekly.line_sections[0].rows) == 8
    assert weekly.line_sections[0].rows[-1] == (
        "2027-03-15 ～ 2027-03-21", "每日 10 小時 · 2 天 · 共 20 小時",
    )
    candidate = MySqlOrderInformationRepository(connection).preview_candidate_information("CASE-1", 17, 3)
    assert candidate.line_sections == weekly.line_sections


def test_saved_dates_do_not_override_formal_assignment_or_explicit_candidate_period():
    connection = _Connection()
    connection.cursor_instance = _SavedPreviewDatesCursor(assigned=True)
    repository = MySqlOrderInformationRepository(connection)
    customer = repository.load_customer_case_information("CASE-1")
    assert customer is not None
    assert _displayed_period(customer.information_one) == ("2027-01-26", "2027-03-16")
    candidate = repository.preview_candidate_information(
        "CASE-1", 17, 1, service_period=(date(2027, 2, 1), date(2027, 3, 17)),
    )
    assert _displayed_period(candidate.line_sections) == ("2027-02-01", "2027-03-17")


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_information_staff_payroll_and_customer_amount_separation(reverse):
    from decimal import Decimal
    from infrastructure.mysql import order_information_repository as adapter
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                                HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(3, Decimal(24), selfpay), ServicePricingPlan(4, Decimal(8), eligible))
    if reverse:
        plans = plans[::-1]
    dates = tuple(date(2027, 5, 26) + timedelta(days=i) for i in range(7))
    case = {"case_no": "CASE-ORDERED", "service_days": 7, "service_hours_per_day": 24,
            "client_identity_status": "補助市民", "floor_fee": 0,
            "_pricing": eligible, "_ordered_pricing_plans": plans,
            "payroll_hourly_rate_ntd": 300, "client_name": "測試客戶"}
    facts, issues = adapter._facts(case, {"staff_name": "測試月嫂", "assigned_start_date": dates[0], "assigned_end_date": dates[-1]})
    facts["total_employer_self_pay_payable"] = 25200
    facts["deposit_amount"] = 25200
    # Should not be forwarded to either candidate or ordinary customer sheet;
    # virtual account display remains guarded at its existing caller.
    facts["client_virtual_account"] = "80700000000000"
    adapter._merge_caregiver_estimate(case, facts, service_dates=dates)
    assert facts["staff_salary_total"] == "預估 NT$ 32,640"
    assert facts["service_time"] == (
        "第1段 4天×8小時；第2段 3天×24小時" if reverse else "第1段 3天×24小時；第2段 4天×8小時")
    staff = build_candidate_information("CASE-ORDERED", 91, 1, facts, issues, None)
    assert "32,640" in staff.text and "第1段" in staff.text and "第2段" in staff.text
    assert "25,200" not in staff.text and "80700000000000" not in staff.text
    client = build_formal_information_sections(1, facts, issues)
    rendered = str(tuple(section.rows for section in client))
    assert "25,200" in rendered and "32,640" not in rendered and "80700000000000" not in rendered
    missing = {}
    adapter._merge_caregiver_estimate(case, missing)
    assert "staff_salary_total" not in missing
