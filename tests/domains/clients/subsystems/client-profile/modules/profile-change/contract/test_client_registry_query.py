"""Case-centered Client registry read-composition contract."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import Request, Response


@pytest.fixture(autouse=True)
def subsidy_amount_source(monkeypatch):
    from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate
    monkeypatch.setattr('infrastructure.mysql.government_subsidy_period_repository.query_case_subsidy_amount',
        lambda *_args,**_kwargs:SubsidyReceivableEstimate(None,'subsidy_source_pending'))

from api.routes.client_registry import (
    get_client_registry,
    get_client_registry_change_history,
    list_client_registry,
    preview_beclass_correction,
)
from api.schemas.client_registry import BeClassCorrectionPreviewRequest, ClientBeClassValuesView
from domains.client_finance.obligation_planning import (
    ClientChargeDay,
    ClientFinanceTermsFacts,
    ClientPaymentTerms,
)
from infrastructure.mysql.client_registry_query_repository import (
    MySqlClientRegistryQueryRepository,
    _client_service_received_total,
    _finance_values,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.money import MoneyNTD
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.case_import.beclass_correction_workflow import BeClassBirthCountCorrectionMode
from subsystems.client_finance.pricing_configuration import HistoricalPersonPricing, HistoricalRepricingPlan
from subsystems.client_profile.registry_query import (
    ClientRegistryContractError,
    ClientRegistryQueryApplication,
)


def _http_request() -> Request:
    return Request({"type": "http", "state": {"correlation_id": "registry-query-test"}})


class _Repository:
    def list_page(self, *, query, multi_birth_count, order_status, requires_cooking, sort_by, sort_order, limit, after, offset):
        assert (query, multi_birth_count, order_status, requires_cooking, sort_by, sort_order, limit, after, offset) == ("王小明", None, None, None, None, None, 25, None, 0)
        return (({"client_id": 7, "case_no": "CASE-001", "name": "王小明", "phone": "0912345678", "city": "新竹市", "multi_birth_count": "雙胞胎", "service_days": 26, "requires_cooking": True, "planned_start_date": None, "order_status": "洽談中"},), "CASE-001", 25)

    def load_detail(self, case_no):
        return {
            "case_no": case_no, "client_id": 7, "client_profile_version": 2,
            "client_values": {
                "name": "王小明", "gender": None, "phone": "0912345678",
                "city": "新竹市", "address": None, "residence_type": None,
                "delivery_type": None, "baby_info": None, "notes": None,
            },
            "beclass_status": "ready", "beclass_record_id": 12,
            "beclass_source_kind": "imported", "beclass_version": 3,
            "beclass_values": {"name": "王小明", "phone": "0922222222", "multi_birth_count": "雙胞胎", "birth_order": "2"},
            "beclass_birth_count_correction_mode": BeClassBirthCountCorrectionMode.LOCKED,
            "order_information_values": {
                "multi_birth_count": "雙胞胎", "dietary_habits": "不吃牛肉",
            },
            "order_information_issues": {},
        }

    def load_change_history(self, case_no):
        assert case_no == "CASE-001"
        return (
            {"event_type": "order_terms", "label": "訂單條件變更", "reason": "調整服務地址", "actor": "admin-1", "occurred_at": datetime(2026, 9, 20, 8)},
            {"event_type": "actual_start", "label": "實際開始日確認", "reason": "確認實際開始日：2026-09-22", "actor": "admin-2", "occurred_at": datetime(2026, 9, 22, 9, 30)},
            {"event_type": "service_before_replacement", "label": "服務前更換月嫂", "reason": "客戶要求更換", "actor": "admin-3", "occurred_at": datetime(2026, 10, 13, 8)},
        )


def test_registry_list_and_detail_keep_case_identity_and_owner_versions():
    application = ClientRegistryQueryApplication(_Repository())
    page = application.list(query=" 王小明 ", limit=25, after=None)
    assert page.next_cursor == "CASE-001"
    assert page.items[0].multi_birth_count == "雙胞胎"
    assert page.items[0].service_days == 26
    assert page.items[0].requires_cooking is True
    detail = application.query("CASE-001")
    assert detail.client.version == 2
    assert detail.beclass.version == 3
    assert detail.beclass.source_kind == "imported"
    assert detail.beclass.values["phone"] == "0922222222"
    assert detail.order_information.values["multi_birth_count"] == "雙胞胎"


@pytest.mark.parametrize("service_type", ["週休2日", None])
def test_registry_preserves_saved_service_type_in_list_and_detail(service_type):
    class _ServiceTypeRepository(_Repository):
        def list_page(self, **kwargs):
            rows, cursor, offset = super().list_page(**kwargs)
            return tuple({**row, "service_type": service_type} for row in rows), cursor, offset

        def load_detail(self, case_no):
            return {**super().load_detail(case_no), "service_type": service_type}

    application = ClientRegistryQueryApplication(_ServiceTypeRepository())
    page = application.list(query="王小明", limit=25, after=None)
    detail = application.query("CASE-001")
    assert page.items[0].service_type == detail.service_type == service_type


def test_registry_change_history_keeps_repository_order_and_assigns_visible_steps():
    history = ClientRegistryQueryApplication(_Repository()).history(" CASE-001 ")

    assert [(item.sequence, item.label, item.reason) for item in history] == [
        (1, "訂單條件變更", "調整服務地址"),
        (2, "實際開始日確認", "確認實際開始日：2026-09-22"),
        (3, "服務前更換月嫂", "客戶要求更換"),
    ]


def test_registry_change_history_route_exposes_saved_reasons_with_utc_timestamps():
    response = get_client_registry_change_history(
        request=_http_request(),
        case_no="CASE-001",
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryQueryApplication(_Repository()),
    )

    assert response.data[0].sequence == 1
    assert response.data[0].reason == "調整服務地址"
    assert response.data[0].occurred_at.isoformat() == "2026-09-20T08:00:00+00:00"
    assert response.data[-1].event_type == "service_before_replacement"
    assert response.data[-1].actor == "admin-3"
    assert response.data[-1].reason == "客戶要求更換"


def test_mysql_registry_change_history_reads_primary_events_without_derived_duplicates():
    connection = _SqlConnection([({
        "event_type": "actual_start", "label": "實際開始日確認", "reason": "確認日期",
        "actor": "admin", "occurred_at": datetime(2026, 9, 22, 9, 30),
    },)])

    rows = MySqlClientRegistryQueryRepository(connection).load_change_history("CASE-001")

    statement, parameters = connection.cursor_instance.statements[0]
    assert rows[0]["reason"] == "確認日期"
    assert "FROM order_actual_start_events" in statement
    assert "FROM order_terms_change_events" in statement
    assert "FROM confirmed_service_date_versions" in statement
    assert "client_finance" not in statement and "payroll" not in statement
    assert "FROM case_import_hcm_correction_events" in statement
    assert "review.skip_missing_reject_reason" in statement
    assert "FROM scheduling_service_before_replacement_events" in statement
    assert "e.replacement_reason,e.actor_id,e.created_at" in statement
    assert parameters == ("CASE-001",) * 9


def test_registry_list_route_preserves_optional_false_and_returns_roster_fields():
    class _RouteRepository:
        captured = None

        def list_page(self, **kwargs):
            self.captured = kwargs
            return (({
                "client_id": 7, "case_no": "115000001", "imported_virtual_accounts": ("009978160011500001",), "built_in_virtual_account": "99781699115001", "name": "王小明", "phone": "0912345678", "city": "新竹市", "district": "東區",
                "multi_birth_count": None, "service_days": 26, "requires_cooking": False,
                "planned_start_date": None, "order_status": "洽談中",
            },), None, None)

    repository = _RouteRepository()
    http_response = Response()
    response = list_client_registry(
        request=_http_request(),
        response=http_response,
        query=None, multi_birth_count="雙胞胎", order_status="洽談中", requires_cooking=False,
        sort_by="case_no", sort_order="asc", limit=25, after=None, offset=0,
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryQueryApplication(repository),
    )
    assert http_response.headers["Cache-Control"] == "no-store"

    assert repository.captured == {
        "query": None, "multi_birth_count": "雙胞胎", "order_status": "洽談中", "requires_cooking": False,
        "sort_by": "case_no", "sort_order": "asc", "limit": 25, "after": None, "offset": 0,
    }
    assert response.data.items[0].model_dump() == {
        "identity_status": None,
        "client_id": 7, "case_no": "115000001", "imported_virtual_accounts": ("009978160011500001",), "built_in_virtual_account": "99781699115001", "effective_virtual_account": None, "name": "王小明", "phone": "0912345678", "city": "新竹市", "district": "東區",
        "multi_birth_count": None, "service_days": 26, "requires_cooking": False,
        "planned_start_date": None, "order_status": "洽談中",
        "staff_payment_due_date": None,
        "service_type": None,
        "client_obligation_dates": (),
        "staff_obligation_dates": (),
        "estimated_self_funded_staff_due_date": None,
        "estimated_subsidy_payment_date": None,
        "claim_application_year": None,
        "claim_application_month": None,
        "birth_date": None,
        "refund_bank_code": None,
        "refund_account_no": None,
    }
    assert response.data.next_offset is None


def test_registry_rejects_cursor_not_matching_last_visible_case():
    class _BadRepository(_Repository):
        def list_page(self, **_):
            return (({"client_id": 7, "case_no": "CASE-001"},), "CASE-999", None)

    with pytest.raises(ClientRegistryContractError, match="cursor_invalid"):
        ClientRegistryQueryApplication(_BadRepository()).list(query=None, limit=25, after=None)


def test_registry_passes_combined_filters_and_discards_unsafe_custom_sort_cursor():
    class _CaptureRepository:
        captured = None

        def list_page(self, **kwargs):
            self.captured = kwargs
            return (({
                "client_id": 7, "case_no": "CASE-001", "name": "王小明", "phone": "0912345678", "city": "新竹市",
                "multi_birth_count": "雙胞胎", "service_days": 26, "requires_cooking": True,
                "planned_start_date": None, "order_status": "洽談中",
            },), "CASE-001", 25)

    repository = _CaptureRepository()
    page = ClientRegistryQueryApplication(repository).list(
        query=" 王 ", multi_birth_count="雙胞胎", order_status="洽談中", requires_cooking=True,
        sort_by="service_days", sort_order="desc", limit=25, after=None,
    )

    assert repository.captured == {
        "query": "王", "multi_birth_count": "雙胞胎", "order_status": "洽談中", "requires_cooking": True,
        "sort_by": "service_days", "sort_order": "desc", "limit": 25, "after": None, "offset": 0,
    }
    assert page.next_cursor is None
    assert page.next_offset == 25


def test_registry_rejects_invalid_sort_before_it_reaches_repository_and_custom_sort_cursor():
    class _NoCallRepository:
        def list_page(self, **_):
            raise AssertionError("repository must not receive invalid sort")

    application = ClientRegistryQueryApplication(_NoCallRepository())
    with pytest.raises(ValueError, match="sort_by_invalid"):
        application.list(query=None, sort_by="not_sql", limit=25, after=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cursor_sort_unsupported"):
        application.list(query=None, sort_by="service_days", sort_order="desc", limit=25, after="CASE-001")
    with pytest.raises(ValueError, match="pagination_ambiguous"):
        application.list(query=None, limit=25, after="CASE-001", offset=25)


@pytest.mark.parametrize('virtual_account', ['SYNTHETIC-VA', None])
@pytest.mark.parametrize('historical_completed', [False, True])
def test_registry_http_composition_identifies_each_field_owner_and_editability(virtual_account,historical_completed):
    class _FinanceRepository(_Repository):
        def load_detail(self, case_no):
            return {**super().load_detail(case_no),
                "beclass_birth_count_correction_mode": BeClassBirthCountCorrectionMode.HISTORICAL_SERVICE_COMPLETED
                if historical_completed else BeClassBirthCountCorrectionMode.LOCKED, 'finance_status': 'ready', 'finance_values': {
                'virtual_account': virtual_account, 'service_unit_price_ntd': 300,
                'service_hours': 160, 'customer_payable_total_ntd': 48000,
                'deposit_amount_ntd': 12000, 'first_payment_amount_ntd': 24000,
                'second_payment_amount_ntd': 12000, 'received_total_ntd': 0,
                'customer_balance_ntd': 48000,
            }}
    terms = SimpleNamespace(
        order=SimpleNamespace(
            case_no="CASE-001", version=4, service_data_locked=False, historical_service_completed=historical_completed,
            historical_terms_correction_available=historical_completed,
            terms=SimpleNamespace(canonical_payload=lambda: {
                "planned_start_date": "2026-10-01", "service_days": 20,
                "service_hours_per_day": 8, "requires_cooking": None,
                "floor_fee_ntd": 0,
                "service_time": {"start_time": None, "end_time": None, "end_day_offset": None},
            }),
        ),
        scheduling_version=5, scheduling_generation=2,
        client_finance_version=6, payroll_version=7,
        historical_accounting_pending=(),
    )
    response = get_client_registry(
        request=_http_request(),
        response=Response(),
        case_no="CASE-001",
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryQueryApplication(_FinanceRepository()),
        order_terms=SimpleNamespace(query_registry=lambda _case_no: terms),
    )
    payload = response.data.model_dump()
    assert payload['order_terms']['data']['floor_fee_correction_available'] is historical_completed
    assert payload['finance']['values']['virtual_account'] == virtual_account
    assert payload['finance']['values']['customer_payable_total_ntd'] == 48000
    assert payload["client"]["field_capabilities"]["phone"] == {
        "owner": "client_profile", "editable": True, "reason": None, "options": None,
    }
    assert payload["client"]["field_capabilities"]["gender"]["options"] == ("女", "男")
    assert payload["client"]["field_capabilities"]["city"] == {
        "owner": "client_profile", "editable": True, "reason": None, "options": None,
    }
    assert "baby_info" in payload["client"]["values"]
    assert payload["client"]["field_capabilities"]["baby_info"] == {
        "owner": "client_profile", "editable": False, "reason": "read_only_source", "options": None,
    }
    assert payload["beclass"]["field_capabilities"]["phone"]["owner"] == "client_beclass"
    assert payload["beclass"]["field_capabilities"]["birth_order"] == {
        "owner": "client_beclass", "editable": True, "reason": None, "options": None,
    }
    assert payload["beclass"]["field_capabilities"]["multi_birth_count"]["options"] == ("單胞胎", "雙胞胎")
    assert payload["beclass"]["birth_count_correction_mode"] == (
        "historical_service_completed" if historical_completed else "locked"
    )
    assert payload["beclass"]["field_capabilities"]["multi_birth_count"]["editable"] is historical_completed
    assert payload["beclass"]["field_capabilities"]["multi_birth_count"]["reason"] == (
        None if historical_completed else "multi_birth_count_locked_after_service_start"
    )
    assert payload["order_information"]["values"]["multi_birth_count"] == "雙胞胎"
    assert payload["order_terms"]["field_capabilities"]["planned_start_date"]["owner"] == "order_terms"


def test_registry_historical_birth_preview_serializes_person_amounts_and_pending():
    plan = HistoricalRepricingPlan(
        "CASE-001", 4, 5, (), (),
        persons=(HistoricalPersonPricing("assignment:81", 1, "合成月嫂", Decimal(8), 2400, 3600, 1200),),
        pending=("historical_pricing_original_payable_required:assignment:81",),
    )
    changes = {"multi_birth_count": "雙胞胎"}
    preview = SimpleNamespace(
        current_version=3,
        before={"multi_birth_count": "單胞胎"}, after=changes,
        preview_fingerprint=PreviewFingerprint("a" * 64),
        historical_pricing=SimpleNamespace(impact=plan),
    )

    response = preview_beclass_correction(
        request=_http_request(),
        body=BeClassCorrectionPreviewRequest.model_validate({"changes": changes, "expected_version": 3}),
        case_no="CASE-001",
        principal=AdminPrincipal(9, "registry-writer", "Registry Writer", "system_admin"),
        workflow=SimpleNamespace(preview=lambda *_: preview),
    )
    payload = response.data.model_dump(mode="json")

    assert payload["before"] == {"multi_birth_count": "單胞胎"}
    assert payload["after"] == changes
    assert payload["historical_impact"]["persons"][0]["delta"] == 1200
    assert payload["historical_impact"]["pending"] == list(plan.pending)


@pytest.mark.parametrize("value", ["初生兒", "單胞胎", "雙胞胎"])
def test_registry_profile_request_rejects_legacy_baby_info(value):
    from pydantic import ValidationError
    from api.schemas.client_registry import ClientProfileAdminPreviewRequest

    with pytest.raises(ValidationError) as error:
        ClientProfileAdminPreviewRequest.model_validate({
            "changes": {"baby_info": value}, "expected_version": 0,
        })
    assert error.value.errors()[0]["loc"] == ("changes", "baby_info")
    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_registry_http_composition_allows_preassignment_terms_without_downstream_roots():
    terms = SimpleNamespace(
        order=SimpleNamespace(
            case_no="CASE-001", version=4, service_data_locked=False, historical_service_completed=False,
            historical_terms_correction_available=False,
            terms=SimpleNamespace(canonical_payload=lambda: {
                "planned_start_date": "2026-10-01", "service_days": 20,
                "service_hours_per_day": 8, "requires_cooking": None,
                "floor_fee_ntd": 0,
                "service_time": {"start_time": None, "end_time": None, "end_day_offset": None},
            }),
        ),
        scheduling_version=5, scheduling_generation=2,
        client_finance_version=None, payroll_version=None,
        historical_accounting_pending=(),
    )

    response = get_client_registry(
        request=_http_request(),
        response=Response(),
        case_no="CASE-001",
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryQueryApplication(_Repository()),
        order_terms=SimpleNamespace(query_registry=lambda _case_no: terms),
    )

    payload = response.data.model_dump()["order_terms"]
    assert payload["status"] == "ready"
    assert payload["data"]["client_finance_version"] is None
    assert payload["data"]["payroll_version"] is None


class _SqlCursor:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.statements = []
        self.current = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, parameters):
        self.statements.append((" ".join(statement.split()), parameters))
        self.current = next(self.responses)

    def fetchone(self):
        return self.current

    def fetchall(self):
        return self.current


class _SqlConnection:
    def __init__(self, responses):
        self.cursor_instance = _SqlCursor(responses)

    def cursor(self):
        return self.cursor_instance


def test_general_skip_history_search_wildcard_survives_mysql_parameter_binding():
    connection = _SqlConnection([()])
    MySqlClientRegistryQueryRepository(connection).load_change_history('SYNTH-1')
    statement, parameters = connection.cursor_instance.statements[0]
    rendered = statement % tuple("'" + parameter + "'" for parameter in parameters)
    assert "JSON_SEARCH(e.adopted_field_paths,'one','review.skip_field:%')" in rendered
    assert 'review.skip_missing_reject_reason' in rendered


@pytest.mark.parametrize("may_edit,include,visible", [
    (True, True, True), (True, False, False), (False, True, True), (False, False, False),
])
def test_registry_refund_account_visible_to_authorized_readers_with_no_store(monkeypatch, may_edit, include, visible):
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository._finance_values",
        lambda *_: ("not_ready", "client_finance_bootstrap_required", None),
    )
    connection = _SqlConnection([
        {"client_id": 7, "case_no": "SYNTH-REFUND", "order_status": "洽談中", "name": "合成測試"},
        ({"beclass_record_id": 12, "record_origin": "imported", "refund_bank_code": "0001234",
          "refund_account_no": "000000001111"},),
        {"aggregate_version": 3, "effective_values_json": '{"refund_account_no":"000000009876"}'},
    ])
    capabilities = {"data_browser.read"}
    if may_edit:
        capabilities.add("data_browser.write")
    principal = AdminPrincipal(None, "synthetic", "合成測試", "operator", capabilities=frozenset(capabilities))
    response = Response()

    def unavailable_terms(_):
        raise ValueError("order_terms_incomplete")

    result = get_client_registry(
        request=_http_request(),
        response=response, case_no="SYNTH-REFUND", principal=principal, include_refund_account=include,
        application=ClientRegistryQueryApplication(MySqlClientRegistryQueryRepository(connection)),
        order_terms=SimpleNamespace(query_registry=unavailable_terms),
    ).data.beclass

    assert result.full_refund_account_visible is visible
    assert result.values.refund_account_no == ("000000009876" if visible else "****9876")
    assert response.headers.get("Cache-Control") == "no-store"


@pytest.mark.parametrize("overlay,expected", [({}, "是"), ({"holiday_double_pay": "否"}, "否"), ({"holiday_double_pay": None}, None)])
def test_registration_identity_is_full_only_on_single_detail_and_overlay_null_does_not_fall_back(monkeypatch, overlay, expected):
    import json
    monkeypatch.setattr('infrastructure.mysql.client_registry_query_repository._finance_values',
        lambda *_: ('not_ready', 'client_finance_bootstrap_required', None))
    number = chr(65) + '123456789'
    connection = _SqlConnection([
        {'client_id': 7, 'case_no': 'CASE-IDENTITY', 'order_status': '洽談中', 'name': '合成客戶'},
        ({'beclass_record_id': 12, 'record_origin': 'imported', 'survey_details': json.dumps({'身分證字號': number, '三節假日是否願意支付雙倍薪水': '是'})},),
        {'aggregate_version': 3, 'effective_values_json': json.dumps(overlay)},
    ])
    principal = AdminPrincipal(None, 'synthetic', '合成測試', 'operator', capabilities=frozenset({'data_browser.read'}))
    def unavailable(_):
        raise ValueError('order_terms_incomplete')
    response = Response()
    result = get_client_registry(request=_http_request(), response=response, case_no='CASE-IDENTITY', principal=principal,
        include_refund_account=False,
        application=ClientRegistryQueryApplication(MySqlClientRegistryQueryRepository(connection)),
        order_terms=SimpleNamespace(query_registry=unavailable)).data
    assert result.beclass.values.id_number == number
    assert result.beclass.values.holiday_double_pay == expected
    assert response.headers['Cache-Control'] == 'no-store'
    assert 'id_number' not in type(result.client.values).model_fields


@pytest.mark.parametrize(("birth_order_correction", "birth_order_expected"), [
    ({}, "2"), ({"birth_order": "9"}, "9"), ({"birth_order": None}, None),
])
def test_mysql_registry_uses_order_client_owner_and_bound_beclass_case_identity(birth_order_correction, birth_order_expected):
    import json

    connection = _SqlConnection([
        {
            "client_id": 7, "case_no": "CASE-001", "order_status": "歷史訂單－服務完成", "client_profile_version": 2,
            "name": "王小明", "gender": None, "phone": "0912345678", "email": "hcm@example.com", "city": "新竹市",
            "address": None, "residence_type": None, "delivery_type": None,
            "baby_info": None, "notes": None,
        },
        ({"beclass_record_id": 12, "record_origin": "imported", "survey_details": '{"特殊計費:胎數":"雙胞胎","餐點喜忌備註":"不吃牛肉","第幾胎":2}', "name": "原始姓名", "email": None, "phone": "0911111111", "tel": None, "ext": None, "city": None, "zip_code": None, "address": None, "admin_notes": None},),
        {"aggregate_version": 3, "effective_values_json": json.dumps({
            "phone": "0922222222", "email": "beclass-effective@example.com",
            "multi_birth_count": "單胞胎", **birth_order_correction,
        })},
    ])

    detail = MySqlClientRegistryQueryRepository(connection).load_detail("CASE-001")

    statements = [statement for statement, _ in connection.cursor_instance.statements]
    assert "JOIN clients c ON c.id=o.client_id" in statements[0]
    assert "c.service_type" in statements[0]
    assert "c.email" in statements[0]
    assert detail["client_values"]["email"] == "hcm@example.com"
    assert detail["beclass_values"]["email"] == "beclass-effective@example.com"
    assert "WHERE o.case_no=%s" in statements[0]
    assert "WHERE bound_case_no=%s" in statements[1]
    assert "query_no" not in " ".join(statements)
    assert detail["beclass_values"]["phone"] == "0922222222"
    assert detail["beclass_values"]["multi_birth_count"] == "單胞胎"
    assert detail["order_information_values"]["multi_birth_count"] == "單胞胎"
    assert detail["order_information_values"]["meal_preferences"] == "不吃牛肉"
    assert ClientBeClassValuesView.model_validate(detail["beclass_values"]).birth_order == birth_order_expected
    assert detail["beclass_values"]["birth_order"] == birth_order_expected
    assert "birth_order" not in detail["client_values"]
    assert "birth_order" not in detail["order_information_values"]


@pytest.mark.parametrize("service_type", [None, "週休2日", "每週依需求排班，含週末服務"])
def test_mysql_detail_to_http_exposes_service_type_for_direct_intake_repair(monkeypatch, service_type):
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository._finance_values",
        lambda *_: ("not_ready", "client_finance_bootstrap_required", None),
    )
    connection = _SqlConnection([
        {"client_id": 7, "case_no": "SYNTH-REPAIR", "order_status": "待補件",
         "client_profile_version": 2, "name": "合成測試客戶", "email": "hcm@example.com", "service_type": service_type},
        (),
    ])

    def unavailable_terms(_case_no):
        raise ValueError("order_terms_incomplete")

    response = get_client_registry(
        request=_http_request(),
        response=Response(),
        case_no="SYNTH-REPAIR",
        principal=AdminPrincipal(9, "registry-reader", "Registry Reader", "system_admin"),
        application=ClientRegistryQueryApplication(MySqlClientRegistryQueryRepository(connection)),
        order_terms=SimpleNamespace(query_registry=unavailable_terms),
    )
    profile = response.data.model_dump()["client"]
    assert profile["values"]["email"] == "hcm@example.com"
    assert profile["field_capabilities"]["email"]["owner"] == "client_profile"
    assert profile["field_capabilities"]["email"]["editable"] is True
    assert profile["values"]["service_type"] == service_type
    assert profile["field_capabilities"]["service_type"] == {
        "owner": "client_profile", "editable": True, "reason": None,
        "options": None,
    }


def test_mysql_registry_exposes_blank_editable_values_for_historical_case_without_beclass():
    connection = _SqlConnection([
        {
            "client_id": 7, "case_no": "CASE-HISTORY",
            "order_status": "歷史訂單－帳務完成", "client_profile_version": 0,
            "name": "歷史客戶", "gender": None, "phone": "0912345678",
            "city": None, "address": None, "residence_type": None,
            "delivery_type": None, "baby_info": None, "notes": None,
        },
        (),
    ])

    detail = MySqlClientRegistryQueryRepository(connection).load_detail("CASE-HISTORY")

    assert detail["beclass_status"] == "ready"
    assert detail["beclass_record_id"] is None
    assert detail["beclass_source_kind"] == "admin_manual"
    assert detail["beclass_version"] == 0
    assert detail["beclass_values"]["name"] is None
    assert detail["order_information_issues"] == {}


def test_mysql_registry_list_preserves_filters_and_batches_visible_page_dates():
    connection = _SqlConnection([(
        {"client_id": 7, "case_no": "115000001", "name": "王小明", "phone": "0912345678", "city": "新竹市", "district": "東區", "address": "東區中央路1號", "multi_birth_count": "雙胞胎", "service_days": 26, "requires_cooking": True, "planned_start_date": None, "order_status": "洽談中"},
        {"client_id": 8, "case_no": "115000002", "name": "林小華", "phone": "0922345678", "city": "新竹市", "address": None, "multi_birth_count": None, "service_days": 20, "requires_cooking": False, "planned_start_date": None, "order_status": "洽談中"},
        {"client_id": 9, "case_no": "115000003", "service_days": 10},
    ), (
        {"case_no": "115000001", "virtual_account": "009978160011500001"},
        {"case_no": "115000001", "virtual_account": "009978160011500009"},
    ), (
        {"case_no": "115000001", "obligation_identity": "client-deposit", "obligation_type": "deposit", "due_date": None},
    ), (
        {"case_no": "115000002", "obligation_identity": "staff-service", "obligation_kind": "service_pay", "due_date": None,
         "installment_identity": None, "installment_due_date": None, "staff_id": 8, "staff_name": None},
    ), ()])

    rows, next_cursor, next_offset = MySqlClientRegistryQueryRepository(connection).list_page(
        query="王", multi_birth_count="雙胞胎", order_status="洽談中", requires_cooking=True,
        sort_by="service_days", sort_order="desc", limit=2, after=None, offset=100,
    )

    statement, parameters = connection.cursor_instance.statements[0]
    assert len(connection.cursor_instance.statements) == 5
    assert "AS multi_birth_count" in statement and "o.service_days,o.requires_cooking" in statement
    assert "c.city,c.district,c.address" in statement
    assert "$.multi_birth_count" in statement and "特殊計費:胎數" in statement
    assert "o.status = %s" in statement and "o.requires_cooking = %s" in statement
    assert "ORDER BY o.service_days DESC, o.case_no ASC" in statement
    assert parameters == ("%王%", "雙胞胎", "洽談中", True, 3, 100)
    assert rows[0]["case_no"] == "115000001"
    assert rows[0]["imported_virtual_accounts"] == (
        "009978160011500001", "009978160011500009",
    )
    assert rows[0]["built_in_virtual_account"] is None
    assert rows[1]["imported_virtual_accounts"] == ()
    assert rows[0]["district"] == "東區"
    assert rows[1]["district"] is None
    assert next_cursor == "115000002"
    assert next_offset == 102
    assert [row["case_no"] for row in rows] == ["115000001", "115000002"]

    imported_statement, imported_parameters = connection.cursor_instance.statements[1]
    client_statement, client_parameters = connection.cursor_instance.statements[2]
    staff_statement, staff_parameters = connection.cursor_instance.statements[3]
    assert "FROM client_legacy_virtual_accounts" in imported_statement
    assert "case_no IN (%s,%s)" in imported_statement
    assert "FROM client_obligations" in client_statement
    assert "case_no IN (%s,%s)" in client_statement
    assert "FROM staff_obligations obligations" in staff_statement
    assert "obligations.case_no IN (%s,%s)" in staff_statement
    # The look-ahead row is not visible and must not trigger accounting reads.
    assert imported_parameters == client_parameters == staff_parameters == ("115000001", "115000002")
    assert all(statement.startswith("SELECT ") for statement, _ in connection.cursor_instance.statements)
    assert rows[0]["client_obligation_dates"] == [
        {"obligation_identity": "client-deposit", "obligation_type": "deposit", "due_date": None},
    ]
    assert rows[0]["staff_obligation_dates"] == []
    assert rows[1]["client_obligation_dates"] == []
    assert rows[1]["staff_obligation_dates"] == [
        {"obligation_identity": "staff-service", "obligation_kind": "service_pay", "due_date": None, "staff_id": 8, "staff_name": None},
    ]


def test_registry_list_and_filter_use_clients_district_column(monkeypatch):
    import sqlite3
    from infrastructure.mysql import client_registry_query_repository as adapter
    from subsystems.client_profile.registry_filters import RegistryColumnFilter

    sqlite_conn = sqlite3.connect(":memory:")
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_conn.create_function("JSON_VALID", 1, lambda value: int(value is not None))
    sqlite_conn.create_function("JSON_EXTRACT", 2, lambda *_: None)
    sqlite_conn.create_function("JSON_UNQUOTE", 1, lambda value: value)
    sqlite_conn.executescript("""
        CREATE TABLE clients(id INTEGER,name TEXT,phone TEXT,city TEXT,district TEXT,address TEXT,service_type TEXT,identity_status TEXT);
        CREATE TABLE orders(case_no TEXT,client_id INTEGER,service_days INTEGER,requires_cooking INTEGER,start_date TEXT,status TEXT,staff_payment_due_date TEXT,actual_end_date TEXT,end_date TEXT);
        CREATE TABLE staff_schedule(case_no TEXT,work_date TEXT,effective_marker INTEGER,is_work_day INTEGER);
        CREATE TABLE beclass_records(id INTEGER,bound_case_no TEXT,survey_details TEXT,birth_date DATE,refund_bank_code TEXT,refund_account_no TEXT);
        CREATE TABLE beclass_record_correction_states(beclass_record_id INTEGER,effective_values_json TEXT);
    """)
    sqlite_conn.executemany(
        "INSERT INTO clients VALUES(?,?,?,?,?,?,?,?)",
        [
            (1, "市民甲", "0911111111", "新竹市", "東區", "中央路1號", "連續服務", "一般市民"),
            (2, "非市民乙", "0922222222", "台南市", None, "東區中華東路1號", "連續服務", "非市民"),
        ],
    )
    sqlite_conn.executemany(
        "INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?)",
        [
            ("CASE-CITIZEN", 1, 26, 1, "2026-10-01", "服務中", None, None, None),
            ("CASE-NONCITIZEN", 2, 26, 1, "2026-10-01", "服務中", None, None, None),
        ],
    )
    monkeypatch.setattr(adapter, "_load_imported_virtual_accounts", lambda _cursor, cases: {c: () for c in cases})
    monkeypatch.setattr(adapter, "_load_obligation_dates", lambda _cursor, cases: {c: {"client_obligation_dates": [], "staff_obligation_dates": []} for c in cases})

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._result = None
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def execute(self, statement, parameters):
            self._result = self._conn.execute(statement.replace("%s", "?"), parameters)
        def fetchall(self):
            return tuple(dict(row) for row in self._result.fetchall())

    class _Conn:
        def cursor(self):
            return _Cursor(sqlite_conn)

    try:
        app = ClientRegistryQueryApplication(MySqlClientRegistryQueryRepository(_Conn()))
        all_rows = app.list(query=None, limit=25, after=None)
        assert {item.case_no: item.district for item in all_rows.items} == {
            "CASE-CITIZEN": "東區",
            "CASE-NONCITIZEN": None,
        }
        filtered = app.list(query=None, limit=25, after=None, column_filters=(RegistryColumnFilter("district", "in", ("東區",)),))
        assert [item.case_no for item in filtered.items] == ["CASE-CITIZEN"]
    finally:
        sqlite_conn.close()


def test_mysql_registry_list_keeps_null_distinct_from_explicit_cooking_filter():
    connection = _SqlConnection([()])

    MySqlClientRegistryQueryRepository(connection).list_page(
        query=None, multi_birth_count=None, order_status=None, requires_cooking=False,
        sort_by="case_no", sort_order="asc", limit=25, after=None, offset=0,
    )

    statement, parameters = connection.cursor_instance.statements[0]
    assert "o.requires_cooking = %s" in statement
    assert parameters == (False, 26, 0)


def test_client_receipt_summary_includes_adjustment_allocations_and_net_reversals():
    cursor = _SqlCursor(({"received_total_ntd": 70000},))

    received_total = _client_service_received_total(cursor, "CASE-001")

    statement, parameters = cursor.statements[0]
    assert received_total == 70000
    assert "obligation.direction='receivable_from_client'" in statement
    assert "obligation.obligation_type IN ('deposit','first','second','adjustment')" in statement
    assert "WHEN 'refund' THEN -allocation.amount_ntd" in statement
    assert "WHEN 'reversal' THEN -allocation.amount_ntd" in statement
    assert parameters == ("CASE-001",)


@pytest.mark.parametrize("status", ["洽談中", "訂單完成", "訂單取消", "歷史訂單－服務完成"])
def test_registry_balance_uses_paid_adjustment_allocation(monkeypatch, status):
    case_no = "114000999"
    start = date(2026, 10, 1)
    facts = ClientFinanceTermsFacts(
        case_no=case_no,
        account_version=4,
        service_hours_per_day=10,
        floor_fee=MoneyNTD(0),
        charge_days=tuple(
            ClientChargeDay(start + timedelta(days=offset), False)
            for offset in range(20)
        ),
        payment_terms=ClientPaymentTerms(
            deposit_service_days=5,
            client_hourly_rate=MoneyNTD(350),
            deposit_due_date=date(2026, 9, 20),
            first_payment_due_date=date(2026, 10, 1),
            second_payment_due_date=date(2026, 10, 15),
        ),
        existing_obligations=(),
    )
    connection = _SqlConnection(
        [
            {"case_no": case_no, "status": status},
            {"received_total_ntd": 70000},
            (),
            (),
            ({"virtual_account": "99781699114999"},),
            ({"case_no": case_no},),
        ]
    )
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_calculable_client_finance_facts",
        lambda _cursor, _order, lock: (facts, None),
    )
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_contract_client_finance_facts",
        lambda _cursor, _order, lock, **kwargs: facts,
    )
    if status != "洽談中":
        def no_planned_facts(*args, **kwargs):
            raise AssertionError("Terminal and historical queries must retain actual-service facts")
        monkeypatch.setattr(
            "infrastructure.mysql.client_registry_query_repository.load_calculable_client_finance_facts",
            no_planned_facts,
        )

    status, code, values = _finance_values(connection, case_no)

    assert (status, code) == ("ready", None)
    assert values["customer_payable_total_ntd"] == 70000
    assert values["received_total_ntd"] == 70000
    assert values["customer_balance_ntd"] == 0
    assert values["virtual_account"] == "99781699114999"


@pytest.mark.parametrize(("start_date", "service_days", "code"), [
    (None, 8, "order_terms_start_date_required"),
    (date(2026, 10, 1), None, "order_terms_service_days_required"),
])
def test_registry_finance_reports_missing_planned_terms_without_failing_detail(
    monkeypatch, start_date, service_days, code,
):
    from infrastructure.mysql import order_terms_read_model

    order = {
        "case_no": "CASE-001", "status": "待補件",
        "start_date": start_date, "service_days": service_days,
    }
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.select_order",
        lambda *_args, **_kwargs: order,
    )
    monkeypatch.setattr(order_terms_read_model, "select_scheduling_aggregate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(order_terms_read_model, "_select_generation", lambda *_args: None)
    monkeypatch.setattr(order_terms_read_model, "_select_schedules", lambda *_args: ())
    monkeypatch.setattr(order_terms_read_model, "_contract_charge_days", lambda *_args: ())
    monkeypatch.setattr(order_terms_read_model, "_select_confirmed_service_dates", lambda *_args: (None, ()))

    assert _finance_values(_SqlConnection([]), "CASE-001") == ("not_ready", code, None)


def test_registry_finance_prices_unassigned_non_citizen_planned_days(monkeypatch):
    facts = ClientFinanceTermsFacts(
        case_no="A115001", account_version=0, service_hours_per_day=8,
        floor_fee=MoneyNTD(0),
        charge_days=tuple(ClientChargeDay(date(2026, 11, 16) + timedelta(days=i), False) for i in range(10)),
        payment_terms=ClientPaymentTerms(
            deposit_service_days=5, client_hourly_rate=MoneyNTD(330),
            deposit_due_date=date(2026, 11, 1), first_payment_due_date=date(2026, 11, 16),
            second_payment_due_date=None,
        ), existing_obligations=(), identity_status="非市民",
    )
    connection = _SqlConnection([
        {"case_no": "A115001"}, {"received_total_ntd": 0}, (), (), (),
        ({"case_no": "A115001"},),
    ])
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_calculable_client_finance_facts",
        lambda _cursor, _order, lock: (facts, None),
    )

    status, code, values = _finance_values(connection, "A115001")

    assert (status, code) == ("ready", None)
    assert values["service_hours"] == 80
    assert values["customer_payable_total_ntd"] == values["customer_balance_ntd"] == 26400
    assert values["deposit_amount_ntd"] == values["first_payment_amount_ntd"] == 13200
    assert values["second_payment_amount_ntd"] == 0
    assert values["received_total_ntd"] == 0
    assert values["virtual_account"] == "99781699115501"
    assert all(sql.startswith("SELECT ") for sql, _ in connection.cursor_instance.statements)


@pytest.mark.parametrize("effective,received,remaining,reduction,charge", [
    (15000, 0, 15000, 0, 15000), (15000, 1000, 14000, 0, 15000),
    (16400, 1000, 15300, 0, 16400), (None, 0, 16100, 100, 16300),
    (15000, 0, 14700, 100, 14900),
])
def test_registry_finance_preserves_effective_amount_and_stored_remaining(monkeypatch, effective, received, remaining, reduction, charge):
    facts = ClientFinanceTermsFacts(
        "CASE-MANUAL", 4, 8, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026, 10, day), False) for day in range(1, 6)),
        ClientPaymentTerms(5, MoneyNTD(410), date(2026, 9, 20), date(2026, 10, 1), None), (),
    )
    connection = _SqlConnection([
        {"case_no": "CASE-MANUAL", "status": "洽談中"},
        {"received_total_ntd": received}, (),
        ({"obligation_type": "deposit", "direction": "receivable_from_client",
          "amount_due_ntd": remaining, "effective_ntd": effective, "service_reduction_ntd": reduction},),
        (),
    ])
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_calculable_client_finance_facts",
        lambda _cursor, _order, lock: (facts, None),
    )
    status, code, values = _finance_values(connection, "CASE-MANUAL")
    assert (status, code) == ("ready", None)
    assert values["customer_payable_total_ntd"] == values["deposit_amount_ntd"] == charge
    assert values["customer_balance_ntd"] == remaining
    assert values["received_total_ntd"] == received
    assert all(sql.startswith("SELECT ") for sql, _ in connection.cursor_instance.statements)


def test_registry_finance_handles_historical_order_with_zero_charge_days(monkeypatch):
    case_no = "114000999"
    facts = ClientFinanceTermsFacts(
        case_no=case_no,
        account_version=1,
        service_hours_per_day=10,
        floor_fee=MoneyNTD(0),
        charge_days=(),
        payment_terms=ClientPaymentTerms(
            deposit_service_days=3,
            client_hourly_rate=MoneyNTD(350),
            deposit_due_date=date(2026, 9, 20),
            first_payment_due_date=date(2026, 10, 1),
            second_payment_due_date=None,
        ),
        existing_obligations=(),
        identity_status="非市民",
    )
    connection = _SqlConnection(
        [
            {"case_no": case_no, "status": "歷史訂單－服務完成", "service_days": 20, "service_hours_per_day": 10, "floor_fee": 0},
            {"received_total_ntd": 70000},
            (),
            (),
            [
                {
                    "obligation_identity": f"historical-service:{case_no}:revision:1:client:receivable_from_client",
                    "obligation_type": "adjustment",
                    "direction": "receivable_from_client",
                    "amount_due_ntd": 70000,
                    "status": "settled",
                }
            ],
            {"total_actual_service_days": 20, "total_actual_service_hours": 200.0},
            ({"virtual_account": "99781699114999"},),
            ({"case_no": case_no},),
        ]
    )
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_contract_client_finance_facts",
        lambda _cursor, _order, lock, **kwargs: facts,
    )

    status, code, values = _finance_values(connection, case_no)

    assert (status, code) == ("ready", None)
    assert values["customer_payable_total_ntd"] == 70000
    assert values["received_total_ntd"] == 70000
    assert values["customer_balance_ntd"] == 0
    assert values["service_hours"] == 200.0
    assert values["deposit_amount_ntd"] == 0
    assert values["first_payment_amount_ntd"] == 0
    assert values["second_payment_amount_ntd"] == 0
    assert values["virtual_account"] == "99781699114999"


@pytest.mark.parametrize("original_paid", [0, 6000])
def test_registry_historical_social_deposit_includes_floor_fee_once(monkeypatch, original_paid):
    case_no = "CASE-SOCIAL"
    floor_fee = 1200
    deposit_identity = "original-deposit" if original_paid else f"historical-floor-fee-deposit:{case_no}:2"
    remaining = 0 if original_paid else floor_fee
    deposit = {
        "obligation_identity": deposit_identity, "obligation_type": "deposit",
        "direction": "receivable_from_client", "amount_due_ntd": remaining,
        "status": "settled" if original_paid else "open",
    }
    linked = ({
        "obligation_identity": "fee-correction", "obligation_type": "adjustment",
        "source_obligation_identity": deposit_identity, "direction": "receivable_from_client",
        "amount_due_ntd": floor_fee, "status": "open",
    },) if original_paid else ()
    current_deposit = {**deposit, "nominal_ntd": original_paid or floor_fee,
                       "effective_ntd": original_paid + floor_fee, "service_reduction_ntd": 0}
    facts = ClientFinanceTermsFacts(
        case_no, 2, 8, MoneyNTD(floor_fee), (),
        ClientPaymentTerms(0, MoneyNTD(350), date(2025, 1, 1), date(2025, 1, 2), None),
        (), identity_status="補助市民",
    )
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_contract_client_finance_facts",
        lambda _cursor, _order, *, lock, historical_registry: facts,
    )
    connection = _SqlConnection([
        {"case_no": case_no, "status": "歷史訂單－帳務完成", "service_days": 10},
        {"received_total_ntd": original_paid}, (), (current_deposit,), (deposit, *linked),
        None, (),
    ])

    status, code, values = _finance_values(connection, case_no)

    assert (status, code) == ("ready", None)
    assert values["deposit_amount_ntd"] == values["customer_payable_total_ntd"] == original_paid + floor_fee
    assert values["received_total_ntd"] == original_paid
    assert values["customer_balance_ntd"] == floor_fee


def test_registry_finance_handles_historical_unserved_order_projection(monkeypatch):
    case_no = "114000888"
    facts = ClientFinanceTermsFacts(
        case_no=case_no,
        account_version=1,
        service_hours_per_day=8,
        floor_fee=MoneyNTD(0),
        charge_days=(),
        payment_terms=ClientPaymentTerms(
            deposit_service_days=3,
            client_hourly_rate=MoneyNTD(350),
            deposit_due_date=date(2026, 9, 20),
            first_payment_due_date=date(2026, 10, 1),
            second_payment_due_date=None,
        ),
        existing_obligations=(),
        identity_status="非市民",
    )
    connection = _SqlConnection(
        [
            {"case_no": case_no, "status": "歷史訂單－未服務", "service_days": 10, "service_hours_per_day": 8, "floor_fee": 0},
            {"received_total_ntd": 0},
            (),
            (),
            [],
            None,
            ({"virtual_account": "99781699114888"},),
            ({"case_no": case_no},),
        ]
    )
    monkeypatch.setattr(
        "infrastructure.mysql.client_registry_query_repository.load_contract_client_finance_facts",
        lambda _cursor, _order, lock: facts,
    )

    status, code, values = _finance_values(connection, case_no)

    assert (status, code) == ("ready", None)
    assert values["customer_payable_total_ntd"] == 28000
    assert values["received_total_ntd"] == 0
    assert values["customer_balance_ntd"] == 28000
    assert values["service_hours"] == 80.0
    assert values["deposit_amount_ntd"] == 0
    assert values["virtual_account"] == "99781699114888"


@pytest.mark.parametrize('note', ['', '   ', '補齊聯絡資料'])
def test_change_history_preserves_optional_note_without_losing_actor_and_time(note):
    class Repository(_Repository):
        def load_change_history(self, case_no):
            return ({'event_type': 'client_profile', 'label': '客戶資料更新', 'reason': note,
                     'actor': 'admin-1', 'occurred_at': datetime(2026, 10, 17, 8)},)
    response = get_client_registry_change_history(request=_http_request(), case_no='CASE-001',
        principal=AdminPrincipal(9, 'registry-reader', 'Registry Reader', 'system_admin'),
        application=ClientRegistryQueryApplication(Repository()))
    assert response.data[0].reason == note.strip()
    assert response.data[0].actor == 'admin-1'
    assert response.data[0].occurred_at.isoformat() == '2026-10-17T08:00:00+00:00'



def test_registry_detail_composes_fresh_case_import_query_and_propagates_failure():
    from domains.case_import.import_field_issues import current_hcm_field_issue
    issue = current_hcm_field_issue("email", "hcm_field_invalid:email")
    class CurrentIssues:
        issues = (issue,)
        def query_case(self, case_no):
            assert case_no == "CASE-001"
            return self.issues
    current = CurrentIssues()
    application = ClientRegistryQueryApplication(_Repository(), current)
    assert application.query("CASE-001").import_field_issues == (issue,)
    current.issues = ()
    assert application.query("CASE-001").import_field_issues == ()
    def unavailable(case_no):
        raise RuntimeError("import owner unavailable")
    current.query_case = unavailable
    with pytest.raises(RuntimeError, match="import owner unavailable"):
        application.query("CASE-001")


def test_client_profile_district_derives_on_address_change_and_rejects_non_citizen():
    from domains.clients.profile import ClientProfileValidationError
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.client_profile.application import ClientProfileApplication

    class _FakeRepo:
        def __init__(self, row):
            self.row = dict(row)
            self.receipts = {}

        def load_profile(self, client_id, *, for_update=False):
            return dict(self.row)

        def load_profile_by_case_no(self, case_no, *, for_update=False):
            return dict(self.row)

        def claim_admin_command(self, **_kwargs):
            return None

        def find_admin_receipt(self, key, *, for_update=False):
            return self.receipts.get(key)

        def apply_admin_change(self, *, expected_version, requested, **_kwargs):
            self.row.update(requested)
            self.row["client_profile_version"] = expected_version + 1
            return expected_version + 1

        def save_admin_receipt(self, *, idempotency_key, command_fingerprint, preview_fingerprint, result, **_kwargs):
            self.receipts[idempotency_key] = {
                "command_fingerprint": command_fingerprint,
                "preview_fingerprint": preview_fingerprint,
                "result": result,
            }

    class _FakeUoW:
        def __init__(self, repo):
            self.client_profiles = repo

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def commit(self):
            return None

    repo = _FakeRepo({
        "client_id": 7,
        "case_no": "CASE-001",
        "client_profile_version": 1,
        "name": "王小明",
        "gender": "女",
        "phone": "0912345678",
        "email": "a@example.com",
        "city": "新竹市",
        "district": "東區",
        "address": "新竹市東區中央路1號",
        "residence_type": "公寓",
        "delivery_type": "自然產",
        "baby_info": "",
        "notes": "",
        "due_month": "2026-10-01",
        "reject_reason": "",
        "service_type": "週休2日",
        "admin_notes": "",
        "identity_status": "一般市民",
    })
    app = ClientProfileApplication(lambda: _FakeUoW(repo))
    preview = app.preview_admin("CASE-001", {"address": "新竹市北區中正路2號"}, ExpectedVersion(1))
    assert preview.requested == {"address": "新竹市北區中正路2號", "district": "北區"}
    receipt = app.apply_admin(
        "CASE-001",
        {"address": "新竹市北區中正路2號"},
        ExpectedVersion(1),
        ActorContext("admin-1", ("system_admin",)),
        "搬家",
        preview.preview_fingerprint,
        IdempotencyKey("k-1"),
        CorrelationId("c-1"),
    )
    assert receipt.changed_fields == ("address", "district")
    assert repo.row["district"] == "北區"

    preview_unknown = app.preview_admin("CASE-001", {"address": "中央路1號3樓"}, ExpectedVersion(2))
    assert preview_unknown.requested == {"address": "中央路1號3樓"}
    app.apply_admin(
        "CASE-001",
        {"address": "中央路1號3樓"},
        ExpectedVersion(2),
        ActorContext("admin-1", ("system_admin",)),
        "補樓層",
        preview_unknown.preview_fingerprint,
        IdempotencyKey("k-2"),
        CorrelationId("c-2"),
    )
    assert repo.row["district"] == "北區"

    preview_clear = app.preview_admin("CASE-001", {"district": ""}, ExpectedVersion(3))
    assert preview_clear.requested == {"district": ""}
    app.apply_admin(
        "CASE-001",
        {"district": ""},
        ExpectedVersion(3),
        ActorContext("admin-1", ("system_admin",)),
        "手動清空",
        preview_clear.preview_fingerprint,
        IdempotencyKey("k-3"),
        CorrelationId("c-3"),
    )
    assert repo.row["district"] == ""

    preview_manual = app.preview_admin("CASE-001", {"district": "香山"}, ExpectedVersion(4))
    assert preview_manual.requested == {"district": "香山"}

    repo.row["identity_status"] = "非市民"
    with pytest.raises(ClientProfileValidationError, match="profile_district_non_citizen_not_allowed"):
        app.preview_admin("CASE-001", {"district": "東區"}, ExpectedVersion(4))


@pytest.mark.parametrize(
    ("correction", "expected"),
    [(None, "雙胞胎"), ("", "雙胞胎"), (" \t\r\n\u3000", "雙胞胎"),
     ("單胞胎", "單胞胎"), ("null", None), ("不是胎數", None)],
)
def test_registry_birth_count_sql_distinguishes_unset_and_invalid_corrections(correction, expected):
    import json
    import sqlite3
    from contextlib import closing

    from infrastructure.mysql.effective_case_service_rate import BIRTH_COUNT_SQL

    # Model the MySQL JSON functions used by the query; the blank predicate
    # itself must run using SQLite's real built-in string functions.
    def extract(value, path):
        key = path.removeprefix("$.").strip('"')
        source = json.loads(value)
        return json.dumps(source[key], ensure_ascii=False) if key in source else None

    def json_type(value):
        return "NULL" if value == "null" else "STRING" if value is not None else None

    with closing(sqlite3.connect(":memory:")) as connection:
        connection.create_function("JSON_EXTRACT", 2, extract)
        connection.create_function("JSON_TYPE", 1, json_type)
        connection.create_function("JSON_UNQUOTE", 1, lambda value: json.loads(value) if value is not None else None)
        result = connection.execute(
            f"SELECT {BIRTH_COUNT_SQL} FROM (SELECT ? AS effective_values_json) bcs "
            "CROSS JOIN (SELECT ? AS survey_details) br",
            (json.dumps({"multi_birth_count": correction}), json.dumps({"特殊計費:胎數": "雙胞胎"})),
        ).fetchone()
    assert result == (expected,)


@pytest.mark.parametrize(
    ("correction", "expected"),
    [(None, "雙胞胎"), ("", "雙胞胎"), (" \t\u3000 ", "雙胞胎"), ("單胞胎", "單胞胎"), ("三胞胎", "三胞胎")],
)
def test_mysql_registry_detail_preserves_survey_birth_count_when_correction_is_unset(correction, expected):
    import json

    connection = _SqlConnection([
        {
            "client_id": 7, "case_no": "CASE-001", "order_status": "訂單成立", "client_profile_version": 2,
            "name": "王小明", "gender": None, "phone": "0912345678", "email": "hcm@example.com", "city": "新竹市",
            "address": None, "residence_type": None, "delivery_type": None,
            "baby_info": None, "notes": None,
        },
        ({"beclass_record_id": 12, "record_origin": "admin_manual", "survey_details": '{"特殊計費:胎數":"雙胞胎"}', "name": "王小明", "email": None, "phone": "0912345678", "tel": None, "ext": None, "city": None, "zip_code": None, "address": None, "admin_notes": None},),
        {"aggregate_version": 1, "effective_values_json": json.dumps({"multi_birth_count": correction})},
    ])

    detail = MySqlClientRegistryQueryRepository(connection).load_detail("CASE-001")

    assert detail["beclass_values"]["multi_birth_count"] == expected
    assert detail["order_information_values"]["multi_birth_count"] == expected


def test_approved_pending_case_citizens_endpoint_returns_clients_without_case_no():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import require_registry_reader
    from api.dependencies.client_registry import get_client_registry_query_application
    from api.routes.client_registry import router as client_registry_router

    repo = SimpleNamespace(
        list_approved_pending_case_citizens=lambda *, query, limit, offset: {
            "items": ({
                "client_id": 291,
                "registration_id": 44,
                "name": "待建案市民",
                "phone": "0911222333",
                "identity_status": "一般市民",
                "created_at": datetime(2026, 12, 16, 5, 0),
                "approved_at": datetime(2026, 12, 16, 5, 0),
                "has_questionnaire": True,
                "line_bound": True,
            },),
            "total": 1,
            "next_offset": None,
        }
    )
    app = FastAPI()
    app.include_router(client_registry_router)
    app.dependency_overrides[require_registry_reader] = lambda: AdminPrincipal(1, "admin", "Admin", "system_admin")
    app.dependency_overrides[get_client_registry_query_application] = lambda: ClientRegistryQueryApplication(repo)

    with TestClient(app) as client:
        res = client.get("/api/v1/admin/registries/clients/approved-pending-case")
    assert res.status_code == 200
    body = res.json()["data"]
    assert body["total"] == 1
    assert body["items"][0]["client_id"] == 291
    assert body["items"][0]["has_questionnaire"] is True


@pytest.mark.parametrize("reverse,override,terminal,fallback", [
    (False, False, False, False), (True, False, False, False),
    (False, True, True, False), (True, True, True, True),
])
def test_registry_ordered_service_total_follows_the_finance_owner(monkeypatch, reverse, override, terminal, fallback):
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
        HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 350), HourlyRates(0, 320))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay),
             ServicePricingPlan(20, Decimal(8), entitlement))
    if reverse:
        plans = plans[::-1]
    nominal = [plan.daily_hours for plan in plans for _ in range(plan.service_days)]
    case_no = "SYNTH-REGISTRY"
    start = date(2027, 5, 3)
    # Fallback is the preserved pre-existing obligation path after formal
    # shortening has made the agreed deposit day count larger than actual days.
    if fallback:
        nominal = nominal[:18]
    override_index = nominal.index(8) if override else -1
    facts = ClientFinanceTermsFacts(
        case_no, 1, plans[0].daily_hours, MoneyNTD(0),
        tuple(ClientChargeDay(start + timedelta(days=i), False,
              service_hours=Decimal(4) if i == override_index else None)
              for i in range(len(nominal))),
        ClientPaymentTerms(20 if fallback else 5, MoneyNTD(350),
            date(2027, 4, 1), start, date(2027, 5, 15)),
        (), identity_status="補助市民", pricing=entitlement,
        ordered_pricing_plans=plans, confirmed_plan_shortening=fallback,
    )
    responses = [
        {"case_no": case_no, "status": "訂單完成" if terminal else "洽談中"},
        {"received_total_ntd": 0}, (), (),
    ]
    if fallback:
        responses.append(())
    responses.append(())
    connection = _SqlConnection(responses)
    module = "infrastructure.mysql.client_registry_query_repository."
    def unexpected(*a, **kw):
        raise AssertionError("wrong lifecycle fact selector")
    monkeypatch.setattr(module + "load_contract_client_finance_facts", (lambda *a, **kw: facts) if terminal else unexpected)
    monkeypatch.setattr(module + "load_calculable_client_finance_facts", unexpected if terminal else lambda *a, **kw: (facts, None))
    monkeypatch.setattr(module + "_case_virtual_account", lambda *a, **kw: None)

    status, code, values = _finance_values(connection, case_no)

    assert (status, code) == ("ready", None)
    assert values["service_hours"] == sum(nominal) - (4 if override else 0)
    assert values["service_hours"] == facts.total_charge_hours
