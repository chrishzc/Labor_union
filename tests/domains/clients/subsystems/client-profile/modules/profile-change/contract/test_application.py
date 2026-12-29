"""Owner-local contract tests for administrative Client profile maintenance."""

from contextlib import AbstractContextManager

import pytest

from domains.clients.profile import ClientProfileValidationError, validate_changes


def test_admin_due_date_and_reject_reason_validation():
    assert validate_changes({'due_month': '2026-10-15', 'reject_reason': '  服務地區不符  '}) == {
        'due_month': '2026-10-15', 'reject_reason': '服務地區不符',
    }
    for invalid in ('2026-02-30', '2026/10/15', 'not-a-date'):
        with pytest.raises(ClientProfileValidationError, match='profile_due_month_invalid'):
            validate_changes({'due_month': invalid})


@pytest.mark.parametrize('service_type', ['連續服務', '週休1日', '每週依需求排班，含週末服務'])
def test_admin_service_type_repair_uses_existing_profile_writer(service_type):
    repository = _Repository()
    repository.profile.update(phone=None, service_type=None)
    application = _application(repository)
    changes = {'phone': '0912345678', 'service_type': service_type}
    preview = application.preview_admin('CASE-001', changes, ExpectedVersion(0))
    assert preview.requested == {'phone': '0912345678', 'service_type': service_type}
    receipt = application.apply_admin('CASE-001', changes, ExpectedVersion(0), ActorContext('admin:9'),
                                      '修正進件欄位', preview.preview_fingerprint, IdempotencyKey('hcm-profile-repair'),
                                      CorrelationId('hcm-profile-repair'))
    assert receipt.readback.values['phone'] == '0912345678'
    assert receipt.readback.values['service_type'] == service_type
    assert application.query_admin('CASE-001').values['service_type'] == service_type


def test_service_type_free_text_respects_existing_storage_capacity():
    assert validate_changes({'service_type': '  週休1日  '}) == {'service_type': '週休1日'}
    assert validate_changes({'service_type': '字' * 100}) == {'service_type': '字' * 100}
    with pytest.raises(ClientProfileValidationError, match='profile_value_too_long:service_type'):
        validate_changes({'service_type': '字' * 101})
    with pytest.raises(ClientProfileValidationError, match='profile_value_cannot_be_empty:service_type'):
        validate_changes({'service_type': '   '})
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.client_profile.application import ClientProfileApplication
from subsystems.client_profile.contracts import (
    ClientProfileRequestConflictError,
    ClientProfileStaleError,
)


@pytest.mark.parametrize("phone,expected", [
    ("0912-345-678", "0912345678"),
    ("(02) 2345-6789", "0223456789"),
    ("03-2345678", "032345678"),
    ("+886-2-2345-6789", "0223456789"),
])
def test_mobile_and_landline_use_existing_profile_preview_apply_readback(phone, expected):
    repository = _Repository()
    application = _application(repository)
    changes = {"phone": phone}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    assert preview.requested == {"phone": expected}
    receipt = application.apply_admin(
        "CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "更新聯絡電話",
        preview.preview_fingerprint, IdempotencyKey("phone-format"), CorrelationId("phone-format"),
    )
    assert receipt.readback.values["phone"] == expected
    assert application.query_admin("CASE-001").values["phone"] == expected


@pytest.mark.parametrize("phone", ["123", "02234567", "09123456789", "0912abc345678", "02-23456789#123"])
def test_phone_validation_rejects_invalid_values_without_discarding_letters_or_extensions(phone):
    with pytest.raises(ClientProfileValidationError):
        validate_changes({"phone": phone})


def test_admin_email_repair_uses_profile_version_receipt():
    repository = _Repository()
    repository.profile["email"] = None
    application = _application(repository)
    changes = {"email": "  corrected@example.com  "}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    assert preview.before == {"email": ""}
    assert preview.requested == {"email": "corrected@example.com"}
    receipt = application.apply_admin(
        "CASE-001", changes, ExpectedVersion(0), ActorContext("admin:9"),
        "補登 HCM email", preview.preview_fingerprint, IdempotencyKey("hcm-email-repair"),
        CorrelationId("hcm-email-repair"),
    )
    assert receipt.readback.values["email"] == "corrected@example.com"
    assert receipt.resulting_version == 1
    for invalid in ("wrong", "a b@example.com", "user@domain"):
        with pytest.raises(ClientProfileValidationError, match="profile_email_invalid"):
            application.preview_admin("CASE-001", {"email": invalid}, ExpectedVersion(1))


@pytest.mark.parametrize("value", ["初生兒", "單胞胎", "雙胞胎"])
def test_legacy_baby_info_is_readable_but_not_a_profile_mutation(value):
    repository = _Repository()
    application = _application(repository)
    assert application.query_admin("CASE-001").values["baby_info"] == "初生兒"
    with pytest.raises(ClientProfileValidationError, match="profile_field_not_allowed:baby_info"):
        application.preview_admin("CASE-001", {"baby_info": value}, ExpectedVersion(0))
    assert repository.profile["baby_info"] == "初生兒"
    assert repository.profile["client_profile_version"] == 0


class _Uow(AbstractContextManager):
    def __init__(self, repository):
        self.client_profiles = repository
        self.commit_count = 0
        self.rollback_count = 0

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        if exception_type is not None:
            self.rollback_count += 1
        return False

    def commit(self):
        self.commit_count += 1


class _Repository:
    def load_email_fill_target(self, case_no, *, for_update=False):
        row = self.load_profile_by_case_no(case_no, for_update=for_update)
        return None if row is None else {field: row.get(field) for field in ("client_id", "client_profile_version", "email")}
    def __init__(self):
        self.profile = {
            "client_id": 7, "client_profile_version": 0, "name": "王小明", "gender": "女",
            "phone": "0912345678", "city": "新竹市", "district": "東區", "address": "新竹市東區一號",
            "residence_type": "電梯大樓", "delivery_type": "自然產", "baby_info": "初生兒", "notes": "無",
        }
        self.admin_receipts = {}
        self.admin_claims = {}

    def has_active_candidate_contacts(self, case_no):
        return False

    def load_profile(self, client_id, *, for_update=False):
        return dict(self.profile) if client_id == 7 else None

    def load_profile_by_case_no(self, case_no, *, for_update=False):
        return dict(self.profile) if case_no == "CASE-001" else None

    def claim_admin_command(self, **kwargs):
        key = kwargs["idempotency_key"]
        fingerprint = kwargs["command_fingerprint"]
        if key in self.admin_claims and self.admin_claims[key] != fingerprint:
            raise ValueError("idempotency_mismatch")
        self.admin_claims[key] = fingerprint

    def find_admin_receipt(self, key, *, for_update=False):
        return self.admin_receipts.get(key)

    def apply_admin_change(self, **kwargs):
        assert kwargs["expected_version"] == self.profile["client_profile_version"]
        self.profile.update(kwargs["requested"])
        self.profile["client_profile_version"] += 1
        return self.profile["client_profile_version"]

    def save_admin_receipt(self, **kwargs):
        self.admin_receipts[kwargs["idempotency_key"]] = {
            "actor_id": kwargs["actor_id"], "reason": kwargs["reason"],
            "command_fingerprint": kwargs["command_fingerprint"],
            "preview_fingerprint": kwargs["preview_fingerprint"],
            "result": dict(kwargs["result"]),
        }


@pytest.mark.parametrize("existing", [None, "", "  "])
def test_hcm_fill_changes_only_empty_email_and_version_without_owning_a_commit(existing):
    repository = _Repository()
    repository.profile["email"] = existing
    before = dict(repository.profile)
    application = ClientProfileApplication(lambda: (_ for _ in ()).throw(AssertionError("no nested UoW")))
    assert application.fill_hcm_email_in_current_uow(repository, "CASE-001", "  hcm@example.com  ",
        source_identity="synthetic-workbook:row:1", actor=ActorContext("import-client-hcm"),
        correlation_id=CorrelationId("synthetic-fill")) is True
    assert repository.profile == {**before, "email": "hcm@example.com", "client_profile_version": 1}
    assert len(repository.admin_receipts) == 1
    assert next(iter(repository.admin_receipts.values()))["result"]["changed_fields"] == ["email"]
    assert application.fill_hcm_email_in_current_uow(repository, "CASE-001", "another@example.com",
        source_identity="another-workbook:row:1", actor=ActorContext("import-client-hcm"),
        correlation_id=CorrelationId("synthetic-fill-again")) is False
    assert repository.profile == {**before, "email": "hcm@example.com", "client_profile_version": 1}


@pytest.mark.parametrize("existing,source", [("manual@example.com", "new@example.com"),
    ("manual@example.com", "invalid"), (None, None), (None, "  ")])
def test_hcm_fill_skips_nonempty_target_or_empty_source_without_receipts(existing, source):
    repository = _Repository()
    repository.profile["email"] = existing
    before = dict(repository.profile)
    assert ClientProfileApplication.fill_hcm_email_in_current_uow(repository, "CASE-001", source,
        source_identity="synthetic-workbook:row:1", actor=ActorContext("import-client-hcm"),
        correlation_id=CorrelationId("synthetic-no-fill")) is False
    assert repository.profile == before
    assert not repository.admin_receipts and not repository.admin_claims


def test_hcm_fill_rejects_invalid_source_and_maps_version_conflict(monkeypatch):
    repository = _Repository()
    repository.profile["email"] = None
    arguments = dict(source_identity="synthetic-workbook:row:1", actor=ActorContext("import-client-hcm"),
                     correlation_id=CorrelationId("synthetic-conflict"))
    with pytest.raises(ClientProfileValidationError, match="profile_email_invalid"):
        ClientProfileApplication.fill_hcm_email_in_current_uow(repository, "CASE-001", "invalid", **arguments)
    monkeypatch.setattr(repository, "apply_admin_change", lambda **_: (_ for _ in ()).throw(RuntimeError("client_profile_version_stale")))
    with pytest.raises(ClientProfileStaleError, match="client_profile_version_stale"):
        ClientProfileApplication.fill_hcm_email_in_current_uow(repository, "CASE-001", "hcm@example.com", **arguments)
    assert repository.profile["email"] is None and not repository.admin_receipts


def _application(repository):
    return ClientProfileApplication(
        lambda: _Uow(repository),
    )


@pytest.mark.parametrize("field,value", [
    ("name", "合成測試姓名"), ("phone", "0999000000"),
    ("address", "合成測試地址"), ("notes", "合成測試註記"),
])
def test_admin_can_save_one_profile_field_when_every_other_profile_field_is_missing(field, value):
    repository = _Repository()
    for profile_field in ("name", "gender", "phone", "city", "address", "residence_type", "delivery_type", "baby_info", "notes"):
        repository.profile[profile_field] = None
    application = _application(repository)
    preview = application.preview_admin("CASE-001", {field: value}, ExpectedVersion(0))
    application.apply_admin("CASE-001", {field: value}, ExpectedVersion(0), ActorContext("admin"),
        "補正單一主檔欄位", preview.preview_fingerprint, IdempotencyKey(f"profile-partial-{field}"), CorrelationId("profile-partial"))
    assert application.query_admin("CASE-001").values[field] == value
    assert all(repository.profile[other] is None for other in
        ("name", "gender", "phone", "city", "address", "residence_type", "delivery_type", "baby_info", "notes") if other != field)


@pytest.mark.parametrize("field,value", [
    ("name", "合成測試姓名"), ("phone", "0999000000"),
    ("address", "合成測試地址"), ("notes", "合成測試註記"),
])
def test_admin_can_save_one_profile_field_when_every_other_profile_field_is_missing(field, value):
    repository = _Repository()
    for profile_field in ("name", "gender", "phone", "city", "address", "residence_type", "delivery_type", "baby_info", "notes"):
        repository.profile[profile_field] = None
    application = _application(repository)
    preview = application.preview_admin("CASE-001", {field: value}, ExpectedVersion(0))
    application.apply_admin("CASE-001", {field: value}, ExpectedVersion(0), ActorContext("admin"),
        "補正單一主檔欄位", preview.preview_fingerprint, IdempotencyKey(f"profile-partial-{field}"), CorrelationId("profile-partial"))
    assert application.query_admin("CASE-001").values[field] == value
    assert all(repository.profile[other] is None for other in
        ("name", "gender", "phone", "city", "address", "residence_type", "delivery_type", "baby_info", "notes") if other != field)


def test_profile_validation_is_closed_and_accepts_free_text_city():
    assert validate_changes({"name": " 王小美 ", "city": " 東區 "}) == {"city": "東區", "name": "王小美"}
    assert validate_changes({"city": "區" * 20}) == {"city": "區" * 20}
    with pytest.raises(ClientProfileValidationError):
        validate_changes({"line_user_id": "other"})
    with pytest.raises(ClientProfileValidationError):
        validate_changes({"phone": "123"})
    for value, code in (("   ", "profile_value_cannot_be_empty"),
                        (None, "profile_value_must_be_text"),
                        ("區" * 21, "profile_value_too_long")):
        with pytest.raises(ClientProfileValidationError) as raised:
            validate_changes({"city": value})
        assert raised.value.code == code


def test_admin_notes_can_be_edited_and_cleared():
    repository = _Repository()
    repository.profile["admin_notes"] = "原行政註記"
    application = _application(repository)
    for version, value, expected in ((0, "更新行政註記", "更新行政註記"), (1, None, "")):
        changes = {"admin_notes": value}
        preview = application.preview_admin("CASE-001", changes, ExpectedVersion(version))
        application.apply_admin(
            "CASE-001", changes, ExpectedVersion(version), ActorContext("admin"),
            "", preview.preview_fingerprint, IdempotencyKey(f"admin-notes-{version}"),
            CorrelationId(f"admin-notes-{version}"),
        )
        assert application.query_admin("CASE-001").values["admin_notes"] == expected


def test_contract_notes_can_be_edited_and_cleared():
    repository = _Repository()
    repository.profile["notes"] = "A"
    application = _application(repository)
    for version, value, expected in ((0, "B", "B"), (1, None, "")):
        changes = {"notes": value}
        preview = application.preview_admin("CASE-001", changes, ExpectedVersion(version))
        receipt = application.apply_admin(
            "CASE-001", changes, ExpectedVersion(version), ActorContext("admin"),
            "第五步契約備註", preview.preview_fingerprint,
            IdempotencyKey(f"contract-notes-{version}"),
            CorrelationId(f"contract-notes-{version}"),
        )
        assert receipt.readback.values["notes"] == expected
        assert application.query_admin("CASE-001").values["notes"] == expected


@pytest.mark.parametrize("identity", ["補助市民", "原住民"])
def test_identity_reclassification_rechecks_service_start_and_reprices(identity, monkeypatch):
    repository = _Repository()
    repository.profile.update(identity_status=identity, order_status="訂單成立", actual_start_date=None)
    calls = []
    monkeypatch.setattr(repository, "prepare_identity_change",
        lambda case, client_id, *, target, lock: calls.append(lock) or "pricing", raising=False)
    monkeypatch.setattr(repository, "apply_identity_pricing",
        lambda pricing, **kwargs: calls.append(pricing), raising=False)
    application = _application(repository)
    changes = {"identity_status": "一般市民"}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    repository.profile["actual_start_date"] = "2026-11-11"
    with pytest.raises(ClientProfileRequestConflictError, match="profile_identity_change_unavailable"):
        application.apply_admin(
            "CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("started"), CorrelationId("started"),
        )
    assert repository.profile["identity_status"] == identity
    assert calls == [False]
    repository.profile["actual_start_date"] = None
    application.apply_admin(
        "CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
        preview.preview_fingerprint, IdempotencyKey("unstarted"), CorrelationId("unstarted"),
    )
    assert repository.profile["identity_status"] == "一般市民"
    assert calls == [False, True, "pricing"]


@pytest.mark.parametrize("city", ["東區", "新竹市香山區", "123"])
def test_admin_can_preview_apply_and_read_back_free_text_city(city):
    repository = _Repository()
    application = _application(repository)
    preview = application.preview_admin("CASE-001", {"city": city}, ExpectedVersion(0))
    assert preview.requested == {"city": city}
    assert repository.profile["city"] == "新竹市"
    receipt = application.apply_admin(
        "CASE-001", {"city": city}, ExpectedVersion(0), ActorContext("admin"),
        "補正行政區", preview.preview_fingerprint,
        IdempotencyKey("profile-city"), CorrelationId("profile-city"),
    )
    assert receipt.readback.values["city"] == city
    assert application.query_admin("CASE-001").values["city"] == city


def test_admin_can_save_due_date_and_reason():
    repository = _Repository()
    repository.profile.update({'due_month': None, 'reject_reason': None})
    application = _application(repository)
    changes = {'due_month': '2026-10-15', 'reject_reason': '服務地區不符'}
    preview = application.preview_admin('CASE-001', changes, ExpectedVersion(0))
    assert preview.before == {'due_month': '', 'reject_reason': ''}
    assert repository.profile['due_month'] is None
    actor = ActorContext('admin:9', ('data_browser.write',))
    receipt = application.apply_admin('CASE-001', changes, ExpectedVersion(0), actor, '補齊匯入資料',
                                      preview.preview_fingerprint, IdempotencyKey('admin-missing-fields'),
                                      CorrelationId('admin-missing-fields-corr'))
    assert all(receipt.readback.values[field] == value for field, value in changes.items())
    assert all(application.query_admin('CASE-001').values[field] == value for field, value in changes.items())


@pytest.mark.parametrize("note", ["", "   ", "人工核對"])
def test_admin_profile_change_uses_case_identity_and_exact_idempotent_replay(note):
    repository = _Repository()
    application = _application(repository)
    preview = application.preview_admin(
        "CASE-001", {"name": "王小美"}, ExpectedVersion(0)
    )
    actor = ActorContext("admin:9", ("data_browser.write",))
    receipt = application.apply_admin(
        "CASE-001", {"name": "王小美"}, ExpectedVersion(0), actor, note,
        preview.preview_fingerprint, IdempotencyKey("admin-profile-1"), CorrelationId("admin-profile-corr-1"),
    )
    assert receipt.resulting_version == 1
    assert receipt.readback.values["name"] == "王小美"
    replay = application.apply_admin(
        "CASE-001", {"name": "王小美"}, ExpectedVersion(0), actor, note,
        preview.preview_fingerprint, IdempotencyKey("admin-profile-1"), CorrelationId("admin-profile-corr-1"),
    )
    assert replay.replayed is True
    assert repository.admin_receipts["admin-profile-1"]["reason"] == note.strip()
    assert repository.admin_receipts["admin-profile-1"]["actor_id"] == actor.actor_id
    assert repository.profile["client_profile_version"] == 1
    with pytest.raises((ClientProfileRequestConflictError, ValueError)):
        application.apply_admin(
            "CASE-001", {"name": "另一人"}, ExpectedVersion(0), actor, note,
            preview.preview_fingerprint, IdempotencyKey("admin-profile-1"), CorrelationId("admin-profile-corr-2"),
        )


def test_admin_notes_are_optional_without_relaxing_profile_field_limits():
    from pydantic import ValidationError
    from api.schemas.client_registry import ClientProfileAdminApplyRequest
    body = dict(changes={'name': '王小美'}, expected_version=0, preview_fingerprint='a' * 64)
    assert ClientProfileAdminApplyRequest(**body).reason == ''
    assert ClientProfileAdminApplyRequest(**body, reason='').reason == ''
    with pytest.raises(ValidationError):
        ClientProfileAdminApplyRequest(**body, reason='字' * 501)


def _upgrade_case_pricing(revision=0):
    from datetime import date, timedelta
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from subsystems.client_finance.pricing_configuration import CasePricingFacts, PricingServiceDay

    rate = HourlyRates(300, 300)
    social_rate = HourlyRates(350, 300)
    citizen = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40), rate, rate, 5)
    social = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), social_rate, social_rate, 0)
    days = tuple(PricingServiceDay(date(2027, 1, 1) + timedelta(days=i), Decimal(8)) for i in range(20))
    return CasePricingFacts("CASE-001", revision, (0, 0, 0, 0), citizen, "policy", days, 0), social


def test_general_citizen_upgrade_previews_pricing_then_applies_once(monkeypatch):
    from api.schemas.client_registry import ClientProfileChangeSet
    assert ClientProfileChangeSet(identity_status="補助市民").identity_status == "補助市民"
    repository = _Repository()
    repository.profile.update(identity_status="一般市民", order_status="訂單成立", actual_start_date=None)
    calls = []
    prepared = _upgrade_case_pricing()
    monkeypatch.setattr(repository, "prepare_identity_change",
        lambda case, client_id, *, target, lock: calls.append((target, lock)) or prepared, raising=False)
    monkeypatch.setattr(repository, "apply_identity_pricing",
        lambda pricing, **kwargs: calls.append(("apply", pricing)), raising=False)
    application = _application(repository)
    changes = {"identity_status": "補助市民"}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    assert repository.profile["identity_status"] == "一般市民"
    assert preview.identity_pricing_impact == {
        "before": {"client_amount": 48000, "staff_total_amount": 48000, "subsidy_amount": 12000},
        "after": {"client_amount": 12000, "staff_total_amount": 54000, "subsidy_amount": 42000},
    }
    args = ("CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("upgrade"), CorrelationId("upgrade"))
    result = application.apply_admin(*args)
    assert result.readback.values["identity_status"] == "補助市民"
    assert repository.admin_receipts["upgrade"]["reason"] == "管理員已確認補助市民資格"
    assert application.apply_admin(*args).replayed
    assert calls == [("補助市民", False), ("補助市民", True), ("apply", prepared)]


@pytest.mark.parametrize("identity,status,start,end", [
    ("非市民", "洽談中", None, None),
    ("原住民", "洽談中", None, None),
    ("補助市民", "洽談中", None, None),
    ("一般市民", "服務中", None, None),
    ("一般市民", "訂單完成", None, None),
    ("一般市民", "歷史訂單－未服務", None, None),
    ("一般市民", "歷史訂單－帳務完成", None, None),
    ("一般市民", "訂單成立", "2027-01-01", None),
    ("一般市民", "訂單成立", None, "2027-01-01"),
])
def test_subsidy_upgrade_rejects_ineligible_source_and_service_states(identity, status, start, end):
    repository = _Repository()
    repository.profile.update(identity_status=identity, order_status=status, actual_start_date=start, actual_end_date=end)
    with pytest.raises(ClientProfileRequestConflictError, match="profile_identity_change_unavailable"):
        _application(repository).preview_admin("CASE-001", {"identity_status": "補助市民"}, ExpectedVersion(0))
    assert repository.profile["identity_status"] == identity


@pytest.mark.parametrize("deny", [
    "profile_identity_shared_client_conflict",
    "profile_identity_bound_subsidy_policy_required",
    "case_pricing_settled_subsidy_correction_required",
    "profile_identity_settled_financial_history",
])
def test_subsidy_upgrade_rechecks_repository_guards_in_apply(deny, monkeypatch):
    repository = _Repository()
    repository.profile.update(identity_status="一般市民", order_status="訂單成立", actual_start_date=None)
    def prepare(case, client_id, *, target, lock):
        if lock:
            raise ValueError(deny)
        return _upgrade_case_pricing()
    monkeypatch.setattr(repository, "prepare_identity_change", prepare, raising=False)
    application = _application(repository)
    changes = {"identity_status": "補助市民"}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    with pytest.raises(ValueError, match=deny):
        application.apply_admin("CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("denied-upgrade"), CorrelationId("denied-upgrade"))
    assert repository.profile["identity_status"] == "一般市民"
    assert not repository.admin_receipts


def test_subsidy_upgrade_rejects_stale_pricing_preview(monkeypatch):
    repository = _Repository()
    repository.profile.update(identity_status="一般市民", order_status="訂單成立", actual_start_date=None)
    monkeypatch.setattr(repository, "prepare_identity_change",
        lambda case, client_id, *, target, lock: _upgrade_case_pricing(int(lock)), raising=False)
    application = _application(repository)
    changes = {"identity_status": "補助市民"}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    with pytest.raises(ClientProfileRequestConflictError, match="profile_preview_fingerprint_mismatch"):
        application.apply_admin("CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("stale-pricing"), CorrelationId("stale-pricing"))
    assert repository.profile["identity_status"] == "一般市民"
    assert not repository.admin_receipts


@pytest.mark.parametrize("target", ["一般市民", "補助市民"])
@pytest.mark.parametrize("lock", [False, True])
def test_identity_prepare_rejects_ordered_plan_snapshot_before_scalar_pricing(target, lock, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from infrastructure.mysql.client_profile_repository import MySqlClientProfileRepository
    from infrastructure.mysql import order_terms_read_model

    cursor = SimpleNamespace(execute=lambda *_: None, fetchall=lambda: [{"case_no": "CASE-001"}])
    repository = MySqlClientProfileRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    calls = []

    def select_order(_, case_no, *, lock):
        calls.append((case_no, lock))
        return {"case_no": case_no, "pricing_override_event_id": 1, "ordered_service_plans": (object(), object())}

    monkeypatch.setattr(order_terms_read_model, "select_order", select_order)
    with pytest.raises(ClientProfileRequestConflictError, match="profile_identity_segmented_plans_require_update"):
        repository.prepare_identity_change("CASE-001", 7, target=target, lock=lock)
    assert calls == [("CASE-001", lock)]


@pytest.mark.parametrize("source,target", [("一般市民", "補助市民"), ("補助市民", "一般市民")])
def test_identity_preview_active_candidate_warning_and_late_candidate_recheck(source, target, monkeypatch):
    repository = _Repository()
    repository.profile.update(identity_status=source, order_status="訂單成立", actual_start_date=None)
    active = False
    calls = []
    monkeypatch.setattr(repository, "prepare_identity_change",
        lambda case, client_id, *, target, lock: _upgrade_case_pricing(), raising=False)
    monkeypatch.setattr(repository, "apply_identity_pricing",
        lambda *args, **kwargs: calls.append("write"), raising=False)
    monkeypatch.setattr(repository, "has_active_candidate_contacts", lambda case: active, raising=False)
    application = _application(repository)
    changes = {"identity_status": target}
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    assert preview.candidate_recontact_required is False
    active = True
    with pytest.raises(ClientProfileRequestConflictError, match="profile_preview_fingerprint_mismatch"):
        application.apply_admin("CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("late-contact"), CorrelationId("late-contact"))
    assert repository.profile["identity_status"] == source
    assert not calls and not repository.admin_receipts
    preview = application.preview_admin("CASE-001", changes, ExpectedVersion(0))
    assert preview.candidate_recontact_required is True
    args = ("CASE-001", changes, ExpectedVersion(0), ActorContext("admin"), "",
            preview.preview_fingerprint, IdempotencyKey("confirmed"), CorrelationId("confirmed"))
    assert application.apply_admin(*args).readback.values["identity_status"] == target
    assert application.apply_admin(*args).replayed
    assert calls == ["write"]


def test_candidate_contact_warning_reads_active_or_selected_not_withdrawn():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from infrastructure.mysql.client_profile_repository import MySqlClientProfileRepository

    statements = []
    rows = [None, {"id": 1}]
    cursor = SimpleNamespace(execute=lambda *args: statements.append(args), fetchone=lambda: rows.pop(0))
    repository = MySqlClientProfileRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    assert not repository.has_active_candidate_contacts("CASE-001")
    assert repository.has_active_candidate_contacts("CASE-001")
    assert all("e.active_marker=1" in sql and "e.status IN ('active','selected')" in sql
               and args == ("CASE-001",) for sql, args in statements)
