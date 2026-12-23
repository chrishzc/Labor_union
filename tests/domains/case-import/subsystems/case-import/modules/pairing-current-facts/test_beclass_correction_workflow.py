"""Case Import-owned correction contract preserving imported originals."""

import json
from contextlib import AbstractContextManager
from decimal import Decimal

import pytest

from domains.case_import.beclass_correction import BeClassCorrectionError
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.case_import.order_information import ORDER_INFORMATION_KEYS, project_order_information
from domains.case_import.registration_details import REGISTRATION_DETAIL_FIELDS, project_registration_details, mask_beclass_values
from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.case_import.beclass_correction_workflow import (
    BeClassBirthCountCorrectionMode,
    BeClassCorrectionBlocked,
    BeClassCorrectionConflict,
    BeClassCorrectionSnapshot,
    BeClassCorrectionWorkflow,
    allows_manual_beclass_source,
    beclass_birth_count_correction_mode,
)
from subsystems.client_finance.pricing_configuration import (
    CasePricingFacts,
    HistoricalBirthCorrectionPreview,
    HistoricalRepricingPlan,
)


class _Uow(AbstractContextManager):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        pass


def test_registration_details_projection_and_private_outputs():
    number = chr(65) + "123456789"
    values = project_registration_details({"身分證字號": number.lower(), "三節假日是否願意支付雙倍薪水": "否"})
    assert values == {"id_number": number, "holiday_double_pay": "否", "ingredient_purchase": None}
    assert mask_beclass_values(values) == {"id_number": "**********", "holiday_double_pay": "否", "ingredient_purchase": None}
    assert project_registration_details({"身分證字號": "invalid", "三節假日是否願意支付雙倍薪水": "unknown"}) == {"id_number": None, "holiday_double_pay": None, "ingredient_purchase": None}


@pytest.mark.parametrize("holiday_double_pay", ["是", "否", None])
def test_registration_corrections_share_version_preserve_source_and_do_not_sync_finance(holiday_double_pay):
    repository = _Repository()
    number = chr(65) + "123456789"
    repository.original["id_number"] = number
    source_answer = "否" if holiday_double_pay == "是" else "是"
    repository.original["holiday_double_pay"] = source_answer
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    current = workflow.query("CASE-001")
    assert current.effective["holiday_double_pay"] == source_answer
    changes = {"id_number": None, "holiday_double_pay": holiday_double_pay}
    preview = workflow.preview("CASE-001", changes, ExpectedVersion(0))
    receipt = workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint,
        IdempotencyKey("registration-details"), ActorContext("tester"), "", CorrelationId("registration-details"))
    assert receipt.readback.effective["id_number"] is None
    assert receipt.readback.effective["holiday_double_pay"] == holiday_double_pay
    assert workflow.query("CASE-001").effective["holiday_double_pay"] == holiday_double_pay
    assert repository.corrections["holiday_double_pay"] == holiday_double_pay
    assert repository.version == 1
    assert repository.original["id_number"] == number
    assert repository.original["holiday_double_pay"] == source_answer
    assert sync.calls == [] and sync.snapshot_sync_calls == []
    assert workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint,
        IdempotencyKey("registration-details"), ActorContext("tester"), "", CorrelationId("registration-details")).replayed


@pytest.mark.parametrize(("changes", "code"), [
    ({"id_number": "invalid"}, "id_number_invalid"),
    ({"id_number": 123}, "id_number_invalid"),
    ({"holiday_double_pay": "maybe"}, "holiday_double_pay_invalid"),
    ({"holiday_double_pay": True}, "holiday_double_pay_invalid"),
    ({"obsolete_field": "legacy"}, "beclass_field_not_allowed"),
])
def test_registration_correction_rejects_invalid_values(changes, code):
    repository = _Repository()
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    with pytest.raises(BeClassCorrectionError) as error:
        workflow.preview("CASE-001", changes, ExpectedVersion(0))
    assert error.value.code == code
    assert repository.version == 0
    assert not (repository.corrections or repository.claims or repository.receipts)
    assert sync.calls == [] and sync.snapshot_sync_calls == []


@pytest.mark.parametrize(("value", "expected"), [
    *((str(n), str(n)) for n in range(1, 10)),
    (1, "1"), (9, "9"), (" 3 ", "3"), (None, None), ("", None), ("  ", None),
])
def test_birth_order_correction_preserves_original_and_does_not_reprice(value, expected):
    repository = _Repository()
    repository.original["birth_order"] = "10"
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    changes = {"birth_order": value}
    preview = workflow.preview("CASE-001", changes, ExpectedVersion(0))
    assert preview.before == {"birth_order": "10"}
    assert preview.after == {"birth_order": expected}
    assert preview.historical_pricing is None
    receipt = workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint,
        IdempotencyKey("birth-order"), ActorContext("tester"), "", CorrelationId("birth-order"))
    assert receipt.changed_fields == ("birth_order",)
    assert receipt.readback.effective["birth_order"] == expected
    assert repository.corrections["birth_order"] == expected
    assert workflow.query("CASE-001").effective["birth_order"] == expected
    assert repository.original["birth_order"] == "10"
    assert repository.version == 1
    assert sync.calls == [] and sync.snapshot_sync_calls == []


@pytest.mark.parametrize("value", ["0", "10", "abc", True, False, 0, 10, -1, 1.5, 2.0, "1.5", "01", []])
def test_birth_order_correction_rejects_noncanonical_values(value):
    repository = _Repository()
    workflow = BeClassCorrectionWorkflow(repository, _Uow)
    with pytest.raises(BeClassCorrectionError) as error:
        workflow.preview("CASE-001", {"birth_order": value}, ExpectedVersion(0))
    assert error.value.code == "beclass_birth_order_invalid"
    assert error.value.field == "birth_order"
    assert repository.version == 0
    assert not (repository.corrections or repository.claims or repository.receipts)


@pytest.mark.parametrize("value", ["1", "9", None])
def test_birth_order_http_preview_apply_preserves_explicit_null(value):
    from api.routes.client_registry import preview_beclass_correction, apply_beclass_correction
    from api.schemas.client_registry import BeClassCorrectionPreviewRequest, BeClassCorrectionApplyRequest
    from fastapi import Request
    from subsystems.access.authentication_session import AdminPrincipal

    repository = _Repository()
    repository.original["birth_order"] = "2"
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    workflow = BeClassCorrectionWorkflow(repository, _Uow, _FinancialSync())
    principal = AdminPrincipal(9, "admin", "Admin", "system_admin")
    changes = {"birth_order": value}
    body = BeClassCorrectionPreviewRequest.model_validate({"changes": changes, "expected_version": 0})
    preview = preview_beclass_correction(Request({"type": "http", "state": {"correlation_id": "birth-order"}}),
        body, "CASE-001", principal, workflow).data
    assert preview.before == {"birth_order": "2"}
    assert preview.after == changes
    receipt = apply_beclass_correction(BeClassCorrectionApplyRequest.model_validate({
        "changes": changes, "expected_version": 0, "preview_fingerprint": preview.preview_fingerprint,
    }), "CASE-001", "birth-order-http", "birth-order-http", principal, workflow).data
    assert receipt.changed_fields == ("birth_order",)
    assert receipt.readback["birth_order"] == value


@pytest.mark.parametrize("value", ["0", "10", "abc", True, 1])
def test_birth_order_http_changeset_rejects_values_outside_literal_contract(value):
    from api.schemas.client_registry import BeClassChangeSet
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BeClassChangeSet.model_validate({"birth_order": value})


class _Repository:
    def __init__(self, *, manual=False):
        self.original = {"name": "原始姓名", "phone": "0911111111"}
        self.corrections = {}
        self.version = 0
        self.manual = manual
        self.claims = {}
        self.receipts = {}
        self.birth_count_correction_mode = BeClassBirthCountCorrectionMode.STANDARD

    def load(self, case_no, *, for_update):
        if case_no != "CASE-001":
            return None
        return {"beclass_record_id": None if self.manual and self.version == 0 else 12, "case_no": case_no, "aggregate_version": self.version, "original": dict(self.original), "corrections": dict(self.corrections), "source_kind": "admin_manual" if self.manual else "imported", "birth_count_correction_mode": self.birth_count_correction_mode}

    def claim(self, *, key, command_fingerprint, **_):
        previous = self.claims.setdefault(key.value, command_fingerprint.value)
        if previous != command_fingerprint.value:
            raise ValueError("idempotency_mismatch")

    def load_receipt(self, key, *, for_update):
        return self.receipts.get(key.value)

    def persist(self, *, snapshot, after, **_):
        self.corrections = dict(after)
        self.version = snapshot.version + 1
        return 12, self.version, 91

    def save_receipt(self, *, key, command_fingerprint, result, **_):
        self.receipts[key.value] = {"request_fingerprint": command_fingerprint.value, "result": dict(result)}


class _FinancialSync:
    def __init__(self):
        self.calls = []
        self.snapshot_sync_calls = []

    def apply(self, **kwargs):
        self.calls.append(kwargs)

    def sync_refund_recipient_snapshots(self, **kwargs):
        self.snapshot_sync_calls.append(kwargs)


def test_beclass_correction_preserves_original_and_replays_exactly_once():
    repository = _Repository()
    workflow = BeClassCorrectionWorkflow(repository, _Uow)
    preview = workflow.preview("CASE-001", {"phone": "0922222222"}, ExpectedVersion(0))
    receipt = workflow.apply("CASE-001", {"phone": "0922222222"}, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("beclass-1"), ActorContext("admin:9"), "依原表單核對", CorrelationId("beclass-corr-1"))
    assert receipt.resulting_version == 1
    assert receipt.readback.original["phone"] == "0911111111"
    assert receipt.readback.effective["phone"] == "0922222222"
    assert workflow.apply("CASE-001", {"phone": "0922222222"}, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("beclass-1"), ActorContext("admin:9"), "依原表單核對", CorrelationId("beclass-corr-1")).replayed
    with pytest.raises(BeClassCorrectionConflict, match="stale_version"):
        workflow.preview("CASE-001", {"phone": "0933333333"}, ExpectedVersion(0))


def test_beclass_correction_accepts_only_canonical_multi_birth_count():
    repository = _Repository()
    repository.original["multi_birth_count"] = None
    workflow = BeClassCorrectionWorkflow(repository, _Uow)

    preview = workflow.preview(
        "CASE-001", {"multi_birth_count": "雙胞胎"}, ExpectedVersion(0)
    )

    assert preview.before == {"multi_birth_count": None}
    assert preview.after == {"multi_birth_count": "雙胞胎"}
    for invalid_answer, expected_error in (
        ("第二胎", "beclass_multi_birth_count_invalid"),
        ("雙胞胎(+150時薪)", "beclass_value_too_long:multi_birth_count"),
    ):
        with pytest.raises(ValueError, match=expected_error):
            workflow.preview(
                "CASE-001", {"multi_birth_count": invalid_answer}, ExpectedVersion(0)
            )
    with pytest.raises(ValueError, match="beclass_value_cannot_be_empty"):
        workflow.preview(
            "CASE-001", {"multi_birth_count": None}, ExpectedVersion(0)
        )


def test_legacy_twin_survey_answer_projects_to_canonical_value_without_rewriting_source():
    survey = {"特殊計費:胎數": " 雙胞胎(+150時薪) "}

    for payload in (survey, json.dumps(survey, ensure_ascii=False)):
        projection = project_order_information(payload)

        assert projection.values["multi_birth_count"] == "雙胞胎"
        assert "multi_birth_count" not in projection.issues
    assert survey == {"特殊計費:胎數": " 雙胞胎(+150時薪) "}


@pytest.mark.parametrize(
    ("other_answer", "expected_value", "expected_issue"),
    [("雙胞胎", "雙胞胎", None), ("單胞胎", None, "ambiguous")],
)
def test_legacy_twin_survey_answer_is_normalized_before_comparing_aliases(
    other_answer, expected_value, expected_issue
):
    projection = project_order_information({
        "特殊計費:胎數": "雙胞胎(+150時薪)",
        "特殊計費：胎數": other_answer,
    })

    assert projection.values["multi_birth_count"] == expected_value
    assert projection.issues.get("multi_birth_count") == expected_issue


@pytest.mark.parametrize("answer", ["未知", "雙胞胎(+100時薪)", "第二胎"])
def test_unknown_multi_birth_survey_answers_stay_invalid(answer):
    projection = project_order_information({"特殊計費:胎數": answer})

    assert projection.values["multi_birth_count"] is None
    assert projection.issues["multi_birth_count"] == "invalid"


def test_manual_beclass_can_be_created_without_an_imported_record():
    repository = _Repository(manual=True)
    repository.original = {"name": None, "phone": None, "multi_birth_count": None}
    financial_sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, financial_sync)
    preview = workflow.preview(
        "CASE-001",
        {"name": "歷史客戶", "multi_birth_count": "雙胞胎"},
        ExpectedVersion(0),
    )

    receipt = workflow.apply(
        "CASE-001",
        {"name": "歷史客戶", "multi_birth_count": "雙胞胎"},
        ExpectedVersion(0),
        preview.preview_fingerprint,
        IdempotencyKey("manual-beclass-1"),
        ActorContext("admin:9"),
        "歷史案件後台補登",
        CorrelationId("manual-beclass-corr-1"),
    )

    assert receipt.beclass_record_id == 12
    assert receipt.readback.source_kind == "admin_manual"
    assert receipt.readback.effective["multi_birth_count"] == "雙胞胎"
    assert financial_sync.calls[0]["correction_event_id"] == 91


def test_multi_birth_count_is_locked_after_service_starts_but_other_fields_remain_editable():
    repository = _Repository()
    repository.original["multi_birth_count"] = "單胞胎"
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    workflow = BeClassCorrectionWorkflow(repository, _Uow, _FinancialSync())

    with pytest.raises(ValueError, match="beclass_multi_birth_count_locked_after_service_start"):
        workflow.preview(
            "CASE-001", {"multi_birth_count": "雙胞胎"}, ExpectedVersion(0)
        )

    preview = workflow.preview("CASE-001", {"phone": "0922222222"}, ExpectedVersion(0))
    assert preview.after == {"phone": "0922222222"}


@pytest.mark.parametrize(
    ("status", "locked"),
    [
        (OrderLifecycleStatus.IN_SERVICE, False),
        (OrderLifecycleStatus.COMPLETED, False),
        (OrderLifecycleStatus.CANCELLED, False),
        (OrderLifecycleStatus.HISTORICAL_IN_SERVICE, False),
        (OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED, False),
        (OrderLifecycleStatus.ESTABLISHED, True),
    ],
)
def test_birth_count_correction_rejects_ineligible_order_states(status, locked):
    repository = _Repository()
    repository.original["multi_birth_count"] = "單胞胎"
    repository.birth_count_correction_mode = beclass_birth_count_correction_mode(status, service_data_locked=locked)
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    with pytest.raises(BeClassCorrectionBlocked, match="beclass_multi_birth_count_locked_after_service_start"):
        workflow.preview("CASE-001", {"multi_birth_count": "雙胞胎"}, ExpectedVersion(0))
    assert repository.version == 0
    assert not (repository.corrections or repository.claims or repository.receipts or sync.calls)


@pytest.mark.parametrize("status", [OrderLifecycleStatus.HISTORICAL_UNSERVED, OrderLifecycleStatus.ESTABLISHED_UNSERVED])
def test_unserved_without_service_lock_uses_existing_birth_count_correction(status):
    repository = _Repository()
    repository.original["multi_birth_count"] = "單胞胎"
    repository.birth_count_correction_mode = beclass_birth_count_correction_mode(status, service_data_locked=False)
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    changes = {"multi_birth_count": "雙胞胎"}
    version = ExpectedVersion(0)
    preview = workflow.preview("CASE-001", changes, version)
    receipt = workflow.apply("CASE-001", changes, version, preview.preview_fingerprint, IdempotencyKey("unserved"),
                             ActorContext("tester"), "", CorrelationId("unserved"))
    assert preview.historical_pricing is None
    assert receipt.readback.effective["multi_birth_count"] == "雙胞胎"
    assert len(sync.calls) == 1


class _HistoricalFinancialSync(_FinancialSync):
    def __init__(self):
        super().__init__()
        self.finance_revision = 4
        self.historical_writes: list[tuple[str | None, str]] = []
        self.preview_locks: list[bool] = []

    def preview_historical(self, *, case_no: str, before_birth_count: str | None, after_birth_count: str,
                           for_update: bool) -> HistoricalBirthCorrectionPreview:
        self.preview_locks.append(for_update)
        terms = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(8), HourlyRates(300, 300), HourlyRates(300, 300))
        facts = CasePricingFacts(case_no, self.finance_revision, (1, 2, 3), terms, "policy", (), 0, historical=True)
        impact = HistoricalRepricingPlan(case_no, 2, 3, (), (), pending=("historical_pricing_original_payable_required",))
        return HistoricalBirthCorrectionPreview(
            fingerprint_payload({"revision": self.finance_revision, "from": before_birth_count, "to": after_birth_count}),
            impact, facts, terms, before_birth_count, after_birth_count,
        )

    def apply_historical(self, *, preview: HistoricalBirthCorrectionPreview, actor: ActorContext,
                         reason: str, idempotency_key: IdempotencyKey) -> None:
        self.historical_writes.append((preview.before_birth_count, preview.after_birth_count))


def test_historical_birth_count_preview_confirms_and_replays_forward_and_reverse():
    repository = _Repository()
    repository.original["multi_birth_count"] = "單胞胎"
    repository.birth_count_correction_mode = beclass_birth_count_correction_mode(
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, service_data_locked=True,
    )
    sync = _HistoricalFinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    for version, before, after in ((0, "單胞胎", "雙胞胎"), (1, "雙胞胎", "單胞胎")):
        changes = {"multi_birth_count": after}
        key = IdempotencyKey(f"birth-change-{version}")
        preview = workflow.preview("CASE-001", changes, ExpectedVersion(version))
        assert preview.before == {"multi_birth_count": before}
        assert preview.after == changes
        assert preview.historical_pricing is not None
        assert len(sync.historical_writes) == len(repository.claims) == len(repository.receipts) == repository.version == version
        receipt = workflow.apply("CASE-001", changes, ExpectedVersion(version), preview.preview_fingerprint, key,
                                 ActorContext("tester"), "核對胎數", CorrelationId(key.value))
        replay = workflow.apply("CASE-001", changes, ExpectedVersion(version), preview.preview_fingerprint, key,
                                ActorContext("tester"), "核對胎數", CorrelationId(key.value))
        assert receipt.readback.effective["multi_birth_count"] == replay.readback.effective["multi_birth_count"] == after
        assert receipt.readback.original["multi_birth_count"] == "單胞胎"
        assert receipt.accounting_pending == replay.accounting_pending == preview.historical_pricing.impact.pending
        assert replay.replayed
    assert sync.preview_locks == [False, True, False, True]
    assert sync.historical_writes == [("單胞胎", "雙胞胎"), ("雙胞胎", "單胞胎")]
    assert not (sync.calls or sync.snapshot_sync_calls)


def test_historical_birth_count_rejects_combined_changes_and_stale_accounting():
    repository = _Repository()
    repository.original["multi_birth_count"] = "單胞胎"
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.HISTORICAL_SERVICE_COMPLETED
    sync = _HistoricalFinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    changes = {"multi_birth_count": "雙胞胎"}
    with pytest.raises(BeClassCorrectionBlocked, match="historical_birth_correction_requires_separate_command"):
        workflow.preview("CASE-001", {**changes, "id_number": None}, ExpectedVersion(0))
    assert not sync.preview_locks
    preview = workflow.preview("CASE-001", changes, ExpectedVersion(0))
    sync.finance_revision += 1
    with pytest.raises(BeClassCorrectionConflict, match="beclass_correction_stale_preview"):
        workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("stale"),
                       ActorContext("tester"), "", CorrelationId("stale"))
    assert repository.version == 0
    assert not (repository.corrections or repository.receipts or sync.historical_writes)


def test_every_canonical_order_status_allows_manual_beclass_source() -> None:
    assert all(
        allows_manual_beclass_source(status.value)
        for status in OrderLifecycleStatus
    )
    assert allows_manual_beclass_source("unknown-status") is False


def test_care_corrections_preserve_original_types_without_financial_effect():
    repository = _Repository()
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    repository.original.update({"dietary_habits": "原始飲食", "parking_space_provided": False, "alcohol_ratio": 0.5})
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    changes = {"dietary_habits": " 不吃花生 ", "stair_floor_fee_mode": "二樓服務", "other_babies_present": True}
    preview = workflow.preview("CASE-001", changes, ExpectedVersion(0))
    assert preview.before["dietary_habits"] == "原始飲食"
    assert repository.version == 0 and repository.corrections == {}
    receipt = workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("care-edit"), ActorContext("admin:9"), "協調結果", CorrelationId("care-edit"))
    assert receipt.readback.original["dietary_habits"] == "原始飲食"
    assert receipt.readback.effective["dietary_habits"] == "不吃花生"
    assert receipt.readback.effective["parking_space_provided"] is False
    assert receipt.readback.effective["alcohol_ratio"] == 0.5
    assert receipt.readback.effective["other_babies_present"] is True
    assert sync.calls == []
    assert workflow.apply("CASE-001", changes, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("care-edit"), ActorContext("admin:9"), "協調結果", CorrelationId("care-edit")).replayed
    with pytest.raises(BeClassCorrectionConflict):
        workflow.preview("CASE-001", {"phone": "0933333333"}, ExpectedVersion(0))


def test_effective_care_correction_clears_source_ambiguity_and_preserves_explicit_null():
    projection = project_order_information(None, {"dietary_habits": "已核對", "parking_space_provided": None, "other_babies_present": False})
    assert projection.values["dietary_habits"] == "已核對"
    assert projection.values["parking_space_provided"] is None
    assert projection.values["other_babies_present"] is False
    assert "dietary_habits" not in projection.issues
    assert "parking_space_provided" not in projection.issues
    assert projection.issues["maternal_allergy"] == "invalid_payload"


@pytest.mark.parametrize("changes", [{"holiday_pricing_terms": "協調結果"}, {"stair_floor_fee_mode": 300}, {"meal_preferences": ["牛肉"]}, {"alcohol_ratio": float("nan")}])
def test_care_correction_rejects_non_text_agreements_and_non_scalar_answers(changes):
    workflow = BeClassCorrectionWorkflow(_Repository(), _Uow)
    with pytest.raises(ValueError):
        workflow.preview("CASE-001", changes, ExpectedVersion(0))


class _SqlCursor:
    def __init__(self, responses=None):
        self.responses = iter(responses or [
            {"case_no": "CASE-001", "status": "歷史訂單－服務完成", "actual_start_date": None, "service_data_locked": True},
            ({"beclass_record_id": 12, "case_no": "CASE-001", "record_origin": "imported", "name": "原始姓名", "email": None, "phone": "0911111111", "tel": None, "ext": None, "city": None, "zip_code": None, "address": None, "admin_notes": None},),
            {"aggregate_version": 3, "effective_values_json": '{"phone":"0922222222"}'},
        ])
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
    def __init__(self, responses=None):
        self.cursor_instance = _SqlCursor(responses)

    def cursor(self):
        return self.cursor_instance


def test_beclass_mysql_correction_locks_unique_bound_case_not_import_query_number():
    connection = _SqlConnection()

    snapshot = MySqlBeClassCorrectionRepository(connection).load("CASE-001", for_update=True)

    statements = [statement for statement, _ in connection.cursor_instance.statements]
    assert "FROM orders WHERE case_no=%s FOR UPDATE" in statements[0]
    assert "WHERE bound_case_no=%s" in statements[1]
    assert "ORDER BY id LIMIT 2 FOR UPDATE" in statements[1]
    assert "query_no" not in " ".join(statements)
    assert snapshot["corrections"] == {"phone": "0922222222"}
    assert snapshot["birth_count_correction_mode"] is BeClassBirthCountCorrectionMode.HISTORICAL_SERVICE_COMPLETED


@pytest.mark.parametrize("corrections", [{}, {"birth_order": "9"}, {"birth_order": None}])
def test_beclass_mysql_correction_loads_birth_order_from_original_survey_and_keeps_effective_correction(corrections):
    connection = _SqlConnection([
        {"case_no": "CASE-001", "status": "服務中"},
        ({"beclass_record_id": 12, "case_no": "CASE-001", "record_origin": "imported",
          "survey_details": '{"第幾胎":10}'},),
        {"aggregate_version": 3, "effective_values_json": json.dumps(corrections)},
    ])
    repository = MySqlBeClassCorrectionRepository(connection)
    snapshot = repository.load("CASE-001", for_update=False)
    assert snapshot["original"]["birth_order"] == "10"
    assert snapshot["corrections"] == corrections


@pytest.mark.parametrize("birth_order", ["9", None])
def test_beclass_mysql_persist_birth_order_only_in_effective_state_and_history(birth_order):
    class Cursor:
        lastrowid = 91
        def __init__(self):
            self.statements = []
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def execute(self, statement, parameters):
            self.statements.append((" ".join(statement.split()), parameters))

    cursor = Cursor()
    class Connection:
        def cursor(self):
            return cursor

    repository = MySqlBeClassCorrectionRepository(Connection())
    snapshot = BeClassCorrectionSnapshot(
        12, "CASE-001", 3, {"birth_order": "2"}, {"birth_order": "2"}, "imported",
    )
    assert repository.persist(snapshot=snapshot, after={"birth_order": birth_order},
        actor=ActorContext("tester"), reason="", key=IdempotencyKey("birth-order"),
        correlation_id=CorrelationId("birth-order")) == (12, 4, 91)
    assert len(cursor.statements) == 2
    state_statement, state = cursor.statements[0]
    event_statement, event = cursor.statements[1]
    assert "INSERT INTO beclass_record_correction_states" in state_statement
    assert "INSERT INTO beclass_record_correction_events" in event_statement
    assert json.loads(state[2])["birth_order"] == birth_order
    assert json.loads(event[-2])["birth_order"] == "2"
    assert json.loads(event[-1])["birth_order"] == birth_order


def test_beclass_mysql_correction_exposes_empty_manual_source_for_historical_order():
    connection = _SqlConnection([
        {"case_no": "CASE-HISTORY", "status": "歷史訂單－帳務完成"},
        (),
    ])

    snapshot = MySqlBeClassCorrectionRepository(connection).load(
        "CASE-HISTORY", for_update=False
    )

    assert snapshot == {
        "beclass_record_id": None,
        "case_no": "CASE-HISTORY",
        "aggregate_version": 0,
        "original": {
            "name": None, "email": None, "phone": None, "tel": None,
            "ext": None, "city": None, "zip_code": None, "address": None,
            "birth_date": None, "admin_notes": None, "refund_bank_code": None, "refund_account_no": None, "requires_cooking": None, "birth_order": None, **{field: None for field in (*ORDER_INFORMATION_KEYS, *REGISTRATION_DETAIL_FIELDS)},
        },
        "corrections": {},
        "source_kind": "admin_manual",
        "birth_count_correction_mode": BeClassBirthCountCorrectionMode.LOCKED,
    }


def test_beclass_mysql_correction_exposes_empty_manual_source_for_current_order():
    connection = _SqlConnection([
        {"case_no": "CASE-CURRENT", "status": "洽談中"},
        (),
    ])

    assert MySqlBeClassCorrectionRepository(connection).load(
        "CASE-CURRENT", for_update=False
    ) == {
        "beclass_record_id": None,
        "case_no": "CASE-CURRENT",
        "aggregate_version": 0,
        "original": {
            "name": None, "email": None, "phone": None, "tel": None,
            "ext": None, "city": None, "zip_code": None, "address": None,
            "birth_date": None, "admin_notes": None, "refund_bank_code": None, "refund_account_no": None, "requires_cooking": None, "birth_order": None, **{field: None for field in (*ORDER_INFORMATION_KEYS, *REGISTRATION_DETAIL_FIELDS)},
        },
        "corrections": {},
        "source_kind": "admin_manual",
        "birth_count_correction_mode": BeClassBirthCountCorrectionMode.STANDARD,
    }


def test_beclass_mysql_correction_creates_a_marked_manual_container_on_first_apply():
    class _PersistCursor:
        lastrowid = 44

        def __init__(self):
            self.statements = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, statement, parameters):
            self.statements.append((" ".join(statement.split()), parameters))

    class _PersistConnection:
        def __init__(self):
            self.cursor_instance = _PersistCursor()

        def cursor(self):
            return self.cursor_instance

    connection = _PersistConnection()
    snapshot = BeClassCorrectionSnapshot(
        None,
        "CASE-HISTORY",
        0,
        {"name": None},
        {"name": None},
        "admin_manual",
    )

    result = MySqlBeClassCorrectionRepository(connection).persist(
        snapshot=snapshot,
        after={"name": "歷史客戶"},
        actor=ActorContext("admin:9"),
        reason="歷史案件後台補登",
        key=IdempotencyKey("manual-beclass-1"),
        correlation_id=CorrelationId("manual-beclass-corr-1"),
    )

    assert result == (44, 1, 44)
    first_statement, first_parameters = connection.cursor_instance.statements[0]
    assert "INSERT INTO beclass_records (bound_case_no,record_origin)" in first_statement
    assert "'admin_manual'" in first_statement
    assert first_parameters == ("CASE-HISTORY",)
    assert connection.cursor_instance.statements[1][1][0] == 44
    assert connection.cursor_instance.statements[2][1][0] == 44


def test_beclass_correction_triggers_refund_snapshot_sync_when_account_fields_touched():
    repository = _Repository()
    financial_sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, financial_sync)

    # 1. 僅修改電話時，不觸發退款快照同步
    preview_phone = workflow.preview("CASE-001", {"phone": "0911222333"}, ExpectedVersion(0))
    workflow.apply(
        "CASE-001",
        {"phone": "0911222333"},
        ExpectedVersion(0),
        preview_phone.preview_fingerprint,
        IdempotencyKey("beclass-phone-sync-1"),
        ActorContext("admin:9"),
        "更新電話",
        CorrelationId("corr-phone"),
    )
    assert len(financial_sync.snapshot_sync_calls) == 0

    # 2. 補登退款帳號時，自動連動觸發退款快照同步
    preview_refund = workflow.preview(
        "CASE-001",
        {"refund_bank_code": "0040012", "refund_account_no": "123456789012"},
        ExpectedVersion(1),
    )
    workflow.apply(
        "CASE-001",
        {"refund_bank_code": "0040012", "refund_account_no": "123456789012"},
        ExpectedVersion(1),
        preview_refund.preview_fingerprint,
        IdempotencyKey("beclass-refund-sync-1"),
        ActorContext("admin:9"),
        "補登退款帳戶",
        CorrelationId("corr-refund"),
    )
    assert len(financial_sync.snapshot_sync_calls) == 1
    assert financial_sync.snapshot_sync_calls[0] == {"case_no": "CASE-001"}

@pytest.mark.parametrize("before,after", [(None, True), (True, False), (False, None)])
def test_locked_beclass_cooking_edit_records_history_without_finance_sync(before, after):
    repository = _Repository()
    repository.original["requires_cooking"] = before
    repository.birth_count_correction_mode = BeClassBirthCountCorrectionMode.LOCKED
    sync = _FinancialSync()
    workflow = BeClassCorrectionWorkflow(repository, _Uow, sync)
    changes = {"requires_cooking": after}
    from api.routes.client_registry import preview_beclass_correction, apply_beclass_correction
    from api.schemas.client_registry import BeClassCorrectionPreviewRequest, BeClassCorrectionApplyRequest
    from fastapi import Request
    from subsystems.access.authentication_session import AdminPrincipal

    principal = AdminPrincipal(9, "admin", "Admin", "system_admin")
    body = BeClassCorrectionPreviewRequest.model_validate({"changes": changes, "expected_version": 0})
    response = preview_beclass_correction(Request({"type": "http", "state": {"correlation_id": "cooking-edit"}}),
        body, "CASE-001", principal, workflow)
    assert response.data.before == {"requires_cooking": before}
    assert response.data.after == changes
    preview = workflow.preview("CASE-001", changes, ExpectedVersion(0))
    assert preview.before == {"requires_cooking": before}
    assert preview.after == changes and preview.historical_pricing is None
    receipt = apply_beclass_correction(BeClassCorrectionApplyRequest.model_validate({"changes": changes, "expected_version": 0, "preview_fingerprint": preview.preview_fingerprint.value}), "CASE-001", "cooking-edit", "cooking-edit", principal, workflow).data
    assert receipt.readback["requires_cooking"] is after
    assert sync.calls == [] and sync.snapshot_sync_calls == []
    assert receipt.changed_fields == ("requires_cooking",)


def test_beclass_cooking_projection_ignores_stale_correction_state():
    connection = _SqlConnection([
        {"case_no": "CASE-001", "status": "服務中", "requires_cooking": 0},
        ({"beclass_record_id": 12, "case_no": "CASE-001", "record_origin": "imported"},),
        {"aggregate_version": 3, "effective_values_json": '{"requires_cooking":true}'},
    ])
    snapshot = MySqlBeClassCorrectionRepository(connection).load("CASE-001", for_update=True)
    assert snapshot["original"]["requires_cooking"] is False
    assert "requires_cooking" not in snapshot["corrections"]


def test_beclass_cooking_mysql_persist_only_updates_order_cooking_and_history():
    class Cursor:
        rowcount = 1
        lastrowid = 44
        def __init__(self):
            self.statements = []
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
        def fetchone(self):
            return {"case_no": "CASE-001", "lifecycle_version": 5, "requires_cooking": 1,
                    "service_data_locked": True}
    cursor = Cursor()
    class Connection:
        def cursor(self):
            return cursor
    repository = MySqlBeClassCorrectionRepository(Connection())
    snapshot = BeClassCorrectionSnapshot(12, "CASE-001", 3,
        {"requires_cooking": True}, {"requires_cooking": True},
        birth_count_correction_mode=BeClassBirthCountCorrectionMode.LOCKED)
    repository.persist(snapshot=snapshot, after={"requires_cooking": False},
        actor=ActorContext("tester"), reason="", key=IdempotencyKey("cooking-edit"),
        correlation_id=CorrelationId("cooking-edit"))
    updates = [(sql, params) for sql, params in cursor.statements if sql.startswith("UPDATE orders")]
    assert len(updates) == 1 and updates[0][1] == (False, "CASE-001", 5)
    assert "requires_cooking=%s,lifecycle_version=lifecycle_version+1" in updates[0][0]
    state = next(params for sql, params in cursor.statements if "INSERT INTO beclass_record_correction_states" in sql)
    assert "requires_cooking" not in json.loads(state[2])
    event = next(params for sql, params in cursor.statements if "INSERT INTO beclass_record_correction_events" in sql)
    assert json.loads(event[-2])["requires_cooking"] is True
    assert json.loads(event[-1])["requires_cooking"] is False
    assert not any("finance" in sql or "payroll" in sql or "scheduling" in sql for sql, _ in cursor.statements)
