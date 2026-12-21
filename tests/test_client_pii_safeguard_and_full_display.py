from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Response

from api.routes.client_registry import _beclass_field_capabilities, _raise_owner_error
from api.routes.registration_applications import _view, application_detail, pending_applications
from domains.case_import.beclass_correction import (
    BECLASS_CORRECTION_FIELDS,
    BeClassCorrectionError,
    normalize_beclass_changes,
)
from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
from infrastructure.mysql.order_information_repository import _client_verification_profile
from subsystems.line.case_information_query import (
    ClientVerificationProfile,
    CustomerCaseInformation,
    load_case_information_card,
)
from subsystems.line.service_start_messages import customer_case_information_card


def _collect_texts(node: object) -> list[str]:
    texts: list[str] = []
    if isinstance(node, dict):
        text = node.get("text")
        if isinstance(text, str):
            texts.append(text)
        for value in node.values():
            texts.extend(_collect_texts(value))
    elif isinstance(node, list):
        for item in node:
            texts.extend(_collect_texts(item))
    return texts


def test_customer_case_information_card_keeps_two_bubbles_and_prepends_unmasked_verification():
    section_one = SimpleNamespace(title="服務約定", items=(("服務天數", "26 天"),))
    section_two = SimpleNamespace(title="膳食與照護", items=(("飲食習慣", "清淡"),))
    verification = ClientVerificationProfile(
        client_name="林小美",
        birth_date="1992-08-15",
        id_number="J223456789",
        refund_bank_code="004",
        refund_account_no="00012345678901",
    )

    flex = customer_case_information_card(
        "116000010",
        "王月嫂",
        (section_one,),
        (section_two,),
        client_name="林小美",
        bank_account_info=None,
        contract_completed=True,
        client_verification=verification,
    )

    bubbles = flex["contents"]["contents"]
    assert len(bubbles) == 2

    card1_texts = _collect_texts(bubbles[0]["body"])
    assert "產婦登記資料核對" in card1_texts
    assert card1_texts.index("產婦登記資料核對") < card1_texts.index("服務約定")
    assert "林小美" in card1_texts
    assert "1992-08-15" in card1_texts
    assert "J223456789" in card1_texts
    assert "004" in card1_texts
    assert "00012345678901" in card1_texts
    assert any("退款帳戶須為媽媽本人" in t and "通知工會更正" in t for t in card1_texts)

    card2_texts = _collect_texts(bubbles[1]["body"])
    assert "J223456789" not in card2_texts
    assert "00012345678901" not in card2_texts


def test_customer_case_information_card_fallbacks_missing_fields_and_isolates_group_or_staff():
    section_one = SimpleNamespace(title="服務約定", items=(("服務天數", "26 天"),))
    section_two = SimpleNamespace(title="膳食與照護", items=(("飲食習慣", "清淡"),))
    empty_verification = ClientVerificationProfile(
        client_name="林小美",
        birth_date=None,
        id_number=None,
        refund_bank_code=None,
        refund_account_no=None,
    )

    with_missing = customer_case_information_card(
        "116000010",
        "王月嫂",
        (section_one,),
        (section_two,),
        client_name="林小美",
        bank_account_info=None,
        client_verification=empty_verification,
    )
    missing_texts = _collect_texts(with_missing["contents"]["contents"][0]["body"])
    assert missing_texts.count("未填寫") == 4

    # Without client_verification (e.g. group helper / non-customer), block is omitted completely
    group_flex = customer_case_information_card(
        "116000010",
        "王月嫂",
        (section_one,),
        (section_two,),
        client_name="林小美",
        bank_account_info=None,
    )
    group_texts = _collect_texts(group_flex)
    assert "產婦登記資料核對" not in group_texts
    assert "退款帳戶須為媽媽本人" not in " ".join(group_texts)


def test_load_case_information_card_only_includes_verification_when_explicitly_opted_in():
    class _Repo:
        def load_customer_case_information(self, case_no: str):
            return CustomerCaseInformation(
                staff_name="王月嫂",
                client_name="林小美",
                information_one=(SimpleNamespace(title="服務約定", items=(("天數", "26"),)),),
                information_two=(SimpleNamespace(title="其他", items=(("備註", "無"),)),),
                client_verification=ClientVerificationProfile(
                    "林小美", "1992-08-15", "J223456789", "004", "00012345678901"
                ),
            )

    uow = SimpleNamespace(order_information=_Repo(), deposit_notifications=None)

    # Default (group chat / non-customer DM) must NOT include client verification PII
    group_card = load_case_information_card(uow, "116000010")
    group_serialized = json.dumps(group_card, ensure_ascii=False)
    assert "產婦登記資料核對" not in group_serialized
    assert "J223456789" not in group_serialized
    assert "00012345678901" not in group_serialized
    assert "1992-08-15" not in group_serialized

    # Bound customer 1-on-1 DM explicitly requests include_client_verification=True
    customer_card = load_case_information_card(uow, "116000010", include_client_verification=True)
    customer_serialized = json.dumps(customer_card, ensure_ascii=False)
    assert "產婦登記資料核對" in customer_serialized
    assert "J223456789" in customer_serialized
    assert "00012345678901" in customer_serialized
    assert "1992-08-15" in customer_serialized


def test_order_information_client_verification_profile_applies_corrections_overlay():
    case_row = {
        "client_name": "林小美",
        "_case_import_birth_date": "1990-01-01",
        "_case_import_refund_bank_code": "004",
        "_case_import_refund_account_no": "00001111222233",
        "_case_import_payload": json.dumps({"身分證字號": "J200000001"}, ensure_ascii=False),
        "_case_import_corrections": json.dumps(
            {
                "birth_date": "1991-02-03",
                "id_number": "J299999999",
                "refund_bank_code": "812",
                "refund_account_no": "00009999888877",
            },
            ensure_ascii=False,
        ),
    }
    profile = _client_verification_profile(case_row)
    assert profile == ClientVerificationProfile(
        client_name="林小美",
        birth_date="1991-02-03",
        id_number="J299999999",
        refund_bank_code="812",
        refund_account_no="00009999888877",
    )


def test_registration_applications_returns_unmasked_refund_account_with_no_store(monkeypatch):
    now = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
    snapshot = SimpleNamespace(
        registration_id=10,
        version=1,
        status="pending",
        submitted_at_utc=now,
        expires_at_utc=now,
        registration_kind="subsidy",
        case_no=None,
        approved_at_utc=None,
        candidate=SimpleNamespace(
            client_payload={"name": "林小美", "phone": "0912345678"},
            beclass_payload={
                "birth_date": "1992-08-15",
                "refund_bank_code": "004",
                "refund_account_no": "00012345678901",
                "survey_details": {
                    "身分證字號": "J223456789",
                    "補助款退款銀行代碼": "004",
                    "補助款退款銀行帳號": "00012345678901",
                },
            },
        ),
    )

    view = _view(snapshot)
    field_map = {f.label: f.value for f in view.fields}
    assert field_map["refund_bank_code"] == "004"
    assert field_map["refund_account_no"] == "00012345678901"
    assert field_map["補助款退款銀行帳號"] == "00012345678901"
    assert field_map["生日"] == "1992-08-15"

    monkeypatch.setattr(
        "api.routes.registration_applications._lookup_existing_matches",
        lambda _items: {},
    )

    class _FakeApp:
        def pending_registrations(self, *, after_id: int, limit: int):
            return [snapshot]

        def registration_application(self, registration_id: int):
            return snapshot

    list_resp = Response()
    list_result = pending_applications(
        response=list_resp, after_id=0, limit=50, principal=None, application=_FakeApp()
    )
    assert list_resp.headers["Cache-Control"] == "no-store"
    list_fields = {f.label: f.value for f in list_result.data[0].fields}
    assert list_fields["refund_account_no"] == "00012345678901"

    detail_resp = Response()
    detail_result = application_detail(
        registration_id=10, response=detail_resp, principal=None, application=_FakeApp()
    )
    assert detail_resp.headers["Cache-Control"] == "no-store"
    detail_fields = {f.label: f.value for f in detail_result.data.fields}
    assert detail_fields["refund_account_no"] == "00012345678901"


def test_birth_date_is_editable_validated_and_persisted_to_beclass_records():
    assert "birth_date" in BECLASS_CORRECTION_FIELDS

    # Valid ISO date passes
    assert normalize_beclass_changes({"birth_date": "1993-05-18"}) == {"birth_date": "1993-05-18"}
    assert normalize_beclass_changes({"birth_date": ""}) == {"birth_date": None}

    # Invalid format or impossible date fails
    with pytest.raises(BeClassCorrectionError, match="birth_date"):
        normalize_beclass_changes({"birth_date": "1993/05/18"})
    with pytest.raises(BeClassCorrectionError, match="birth_date"):
        normalize_beclass_changes({"birth_date": "1993-02-30"})

    # Future date fails
    with pytest.raises(BeClassCorrectionError, match="birth_date"):
        normalize_beclass_changes({"birth_date": "2099-01-01"})

    # Capability check: birth_date is editable (not readonly)
    detail = SimpleNamespace(
        beclass=SimpleNamespace(
            status="ready",
            record_id=99,
            source_kind="imported",
            version=1,
            values={"birth_date": "1993-05-18", "refund_account_no": "00012345678901"},
            full_refund_account_visible=True,
            birth_count_correction_mode=None,
        ),
        order_status="洽談中",
    )
    caps = _beclass_field_capabilities(detail)
    assert caps["birth_date"]["editable"] is True
    assert caps["birth_date"]["reason"] is None

    # Persist updates beclass_records.birth_date so contract preview reads updated value
    class _Cursor:
        rowcount = 1
        lastrowid = 99

        def __init__(self):
            self.statements: list[tuple[str, tuple]] = []

        def execute(self, sql, params=None):
            self.statements.append((sql, tuple(params or ())))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    cursor = _Cursor()
    conn = SimpleNamespace(cursor=lambda: cursor)
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

    MySqlBeClassCorrectionRepository(conn).persist(
        snapshot=SimpleNamespace(
            beclass_record_id=99,
            case_no="116000010",
            version=1,
            original={"birth_date": "1993-05-18"},
            corrections={},
            effective={"birth_date": "1993-05-18"},
            source_kind="imported",
        ),
        after={"birth_date": "1994-06-20"},
        actor=ActorContext(actor_id="admin-1", permission_scope=("admin",)),
        reason="產婦本人更正生日",
        key=IdempotencyKey("idem-birth-date-1"),
        correlation_id=CorrelationId("corr-birth-date-1"),
    )
    update_birth_sql = [s for s in cursor.statements if "UPDATE beclass_records SET birth_date=%s" in s[0]]
    assert len(update_birth_sql) == 1
    assert update_birth_sql[0][1] == ("1994-06-20", 99)


def test_liff_register_html_contains_maternal_safeguards_and_confirmation_modal():
    html = Path("line/static/register.html").read_text(encoding="utf-8")
    assert "mother-notice-box" in html
    assert "產婦（媽媽）本人姓名" in html
    assert "產婦（媽媽）身分證字號" in html
    assert "產婦（媽媽）出生年月日" in html
    assert "產婦（媽媽）本人銀行帳號" in html
    assert "依政府補助規定，須為產婦（媽媽）本人帳戶，不可填寫配偶或家人帳戶" in html
    assert 'id="motherConfirmModal"' in html
    assert "確認皆為產婦本人資料，送出" in html
    assert "返回修改" in html
    assert "openMotherConfirmModal(" in html
    assert "executeRegistrationSubmission(" in html


def test_raise_owner_error_maps_birth_date_validation_messages():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as invalid_exc:
        _raise_owner_error(BeClassCorrectionError("beclass_birth_date_invalid", "birth_date"), "corr-1", "fallback")
    assert invalid_exc.value.status_code == 422
    assert "YYYY-MM-DD" in invalid_exc.value.detail["error"]["message"]

    with pytest.raises(HTTPException) as future_exc:
        _raise_owner_error(BeClassCorrectionError("beclass_birth_date_in_future", "birth_date"), "corr-2", "fallback")
    assert future_exc.value.status_code == 422
    assert "不可晚於今日" in future_exc.value.detail["error"]["message"]
