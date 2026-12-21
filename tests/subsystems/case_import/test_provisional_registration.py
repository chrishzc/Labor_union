"""
File: test_provisional_registration.py
Description: 驗證 LINE 客戶臨時登記之身分證格式、非市民必填與單雙胞胎閉鎖規則。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from domains.case_import.provisional_registration import (
    ProvisionalRegistrationDomainError,
    ProvisionalRegistrationIntent,
    build_provisional_registration_candidate,
)


def _intent(*, id_number: str | None) -> ProvisionalRegistrationIntent:
    return ProvisionalRegistrationIntent(
        line_user_id="U-id-format-smoke",
        name="測試申請人",
        phone="0912345678",
        expected_date="2026-10-01",
        service_days=1,
        address="測試地址",
        gender=None,
        email=None,
        birth_date=None,
        tel=None,
        ext=None,
        city=None,
        zip_code=None,
        id_number=id_number,
        liff_config_revision=None,
        survey_details={"代購食材": "自行準備", "特殊計費:胎數": "單胞胎"},
        passbook_image_id="pbk_test_001",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" o123456782 ", "O123456782"),
        ("ｏ１２３４５６７８２", "O123456782"),
        (None, None),
        ("   ", None),
    ],
)
def test_shared_candidate_normalizes_nonempty_ids_and_keeps_optional_empty_values(
    value: str | None,
    expected: str | None,
) -> None:
    candidate = build_provisional_registration_candidate(_intent(id_number=value))

    assert candidate.beclass_payload["survey_details"]["身分證字號"] == expected


def test_shared_candidate_does_not_add_checksum_or_second_digit_limits() -> None:
    candidate = build_provisional_registration_candidate(_intent(id_number="O000000000"))

    assert candidate.beclass_payload["survey_details"]["身分證字號"] == "O000000000"


def _non_citizen_intent(**changes):
    from dataclasses import replace
    values = dict(
        registration_kind="non_citizen", gender="女", email="synthetic@example.test",
        city="新竹縣", birth_date="1990-01-01", service_start_date="2026-11-01",
        service_time="08:30-16:30 (8小時)", residence_type="公寓", delivery_type="自然產",
        notes="無", line_id=None, service_type="連續服務", baby_info="單胞胎",
        survey_details={"代購食材": "自行準備", "特殊計費:胎數": "單胞胎", "服務時間內是否有其他寶寶": "無", "是否需要下廚": "需要下廚",
                        "補助款退款:銀行代號+分行代號": "0000000", "銀行帳號": "000000000000"},
    )
    values.update(changes)
    return replace(_intent(id_number=None), **values)


def test_non_citizen_candidate_keeps_merged_fields_and_refund_account_without_issuing_case():
    candidate = build_provisional_registration_candidate(_non_citizen_intent())
    assert candidate.registration_kind == "non_citizen"
    assert candidate.client_payload["identity_status"] == "非市民"
    assert candidate.client_payload["service_time"] == "08:30-16:30 (8小時)"
    assert candidate.beclass_payload["survey_details"]["銀行帳號"] == "000000000000"
    assert "case_no" not in candidate.client_payload
    assert build_provisional_registration_candidate(_intent(id_number=None)).registration_kind == "subsidy"


@pytest.mark.parametrize("non_citizen", [False, True])
def test_holiday_double_pay_preference_is_optional_and_only_kept_in_survey(non_citizen):
    intent = _non_citizen_intent() if non_citizen else _intent(id_number=None)
    key = "三節假日是否願意支付雙倍薪水"
    baseline = build_provisional_registration_candidate(intent)
    assert key not in baseline.beclass_payload["survey_details"]
    for answer in (None, "是", "否"):
        answered = replace(intent, survey_details={**intent.survey_details, key: answer})
        candidate = build_provisional_registration_candidate(answered)
        assert candidate.beclass_payload["survey_details"][key] == answer
        assert candidate.client_payload == baseline.client_payload

    invalid = replace(intent, survey_details={**intent.survey_details, key: "maybe"})
    with pytest.raises(ProvisionalRegistrationDomainError, match="三節假日雙薪意願"):
        build_provisional_registration_candidate(invalid)


@pytest.mark.parametrize("value", [2, 0, -2])
def test_birth_order_keeps_the_exact_integer_without_changing_pricing_facts(value):
    intent = _intent(id_number=None)
    baseline = build_provisional_registration_candidate(intent)
    with_answer = replace(intent, survey_details={**intent.survey_details, "第幾胎": value})
    candidate = build_provisional_registration_candidate(with_answer)
    assert "第幾胎" not in baseline.beclass_payload["survey_details"]
    assert candidate.beclass_payload["survey_details"]["第幾胎"] == value
    assert type(candidate.beclass_payload["survey_details"]["第幾胎"]) is int
    assert candidate.beclass_payload["survey_details"]["特殊計費:胎數"] == "單胞胎"
    assert candidate.client_payload == baseline.client_payload


@pytest.mark.parametrize("invalid", (True, 2.0, 1.5, "2", "abc", 9_007_199_254_740_992))
def test_birth_order_rejects_non_integer_or_unrepresentable_answers(invalid):
    intent = _intent(id_number=None)
    with_answer = replace(intent, survey_details={**intent.survey_details, "第幾胎": invalid})
    with pytest.raises(ProvisionalRegistrationDomainError, match="第幾胎請填整數"):
        build_provisional_registration_candidate(with_answer)


def test_birth_order_omits_empty_value():
    intent = _intent(id_number=None)
    blank = replace(intent, survey_details={**intent.survey_details, "第幾胎": None})
    baseline = build_provisional_registration_candidate(intent)
    assert build_provisional_registration_candidate(blank) == baseline


@pytest.mark.parametrize("service_time", [
    "08:30-12:30 (4小時)", "08:30-16:30 (8小時)", "09:00-17:00 (8小時)", "13:00-17:00 (4小時)",
])
def test_non_citizen_liff_accepts_each_fixed_service_time(service_time):
    candidate = build_provisional_registration_candidate(_non_citizen_intent(service_time=service_time))
    assert candidate.client_payload["service_time"] == service_time


@pytest.mark.parametrize("service_time", [
    "08:45-12:45 (4小時)", "09:15-17:15 (8小時)", "08:30-17:00 (8小時)", "08:30-12:30 (8小時)",
])
def test_non_citizen_liff_rejects_custom_service_times(service_time):
    with pytest.raises(ProvisionalRegistrationDomainError, match="四個服務時段"):
        build_provisional_registration_candidate(_non_citizen_intent(service_time=service_time))


@pytest.mark.parametrize("field", ["gender", "email", "city", "service_start_date", "service_time",
                                   "residence_type", "delivery_type", "service_type", "baby_info", "birth_date", "notes"])
def test_non_citizen_hcm_and_beclass_required_fields_are_enforced_by_owner(field):
    with pytest.raises(ProvisionalRegistrationDomainError):
        build_provisional_registration_candidate(_non_citizen_intent(**{field: None}))


@pytest.mark.parametrize("line_id_value", [None, "", "   "])
def test_non_citizen_allows_empty_line_id_while_preserving_db_column(line_id_value) -> None:
    candidate = build_provisional_registration_candidate(_non_citizen_intent(line_id=line_id_value))
    assert "line_id" not in candidate.client_payload


def test_non_citizen_keeps_valid_optional_line_id_and_rejects_oversized() -> None:
    candidate = build_provisional_registration_candidate(_non_citizen_intent(line_id=" @handle "))
    assert candidate.client_payload["line_id"] == "@handle"
    with pytest.raises(ProvisionalRegistrationDomainError, match="LINE ID is too long"):
        build_provisional_registration_candidate(_non_citizen_intent(line_id="x" * 51))


@pytest.mark.parametrize("residence_type", ["電梯大樓", "公寓", "透天", "其他", "大樓", "公寓大廈"])
def test_non_citizen_accepts_manual_form_and_existing_residence_types(residence_type):
    candidate = build_provisional_registration_candidate(_non_citizen_intent(residence_type=residence_type))
    assert candidate.client_payload["residence_type"] == residence_type


def test_non_citizen_refund_account_requires_digits_after_normalization():
    from dataclasses import replace
    intent = _non_citizen_intent()
    with pytest.raises(ProvisionalRegistrationDomainError, match="refund account number is required"):
        build_provisional_registration_candidate(
            replace(intent, survey_details={**intent.survey_details, "銀行帳號": " -- "})
        )


@pytest.mark.parametrize("field", ["服務時間內是否有其他寶寶", "是否需要下廚", "補助款退款:銀行代號+分行代號", "銀行帳號"])
def test_non_citizen_keeps_original_survey_required_fields(field):
    intent = _non_citizen_intent()
    survey = dict(intent.survey_details)
    survey.pop(field)
    from dataclasses import replace
    with pytest.raises(ProvisionalRegistrationDomainError):
        build_provisional_registration_candidate(replace(intent, survey_details=survey))


def test_non_citizen_accepts_the_existing_liff_cooking_question_name():
    from dataclasses import replace
    intent = _non_citizen_intent()
    survey = dict(intent.survey_details)
    survey['是否需要下廚：'] = survey.pop('是否需要下廚')
    assert build_provisional_registration_candidate(replace(intent, survey_details=survey)).registration_kind == 'non_citizen'


@pytest.mark.parametrize("kind", ["subsidy", "non_citizen"])
@pytest.mark.parametrize("bad_value", [None, "", "  ", "第一胎", "第二胎", "三胞胎", 1])
def test_registration_requires_closed_multi_birth_count_for_both_forms(kind: str, bad_value) -> None:
    from dataclasses import replace
    base = _non_citizen_intent() if kind == "non_citizen" else _intent(id_number=None)
    survey = dict(base.survey_details)
    if bad_value is None:
        survey.pop("特殊計費:胎數", None)
    else:
        survey["特殊計費:胎數"] = bad_value
    with pytest.raises(ProvisionalRegistrationDomainError, match="multi_birth_count"):
        build_provisional_registration_candidate(replace(base, survey_details=survey))


@pytest.mark.parametrize("kind", ["subsidy", "non_citizen"])
@pytest.mark.parametrize(("raw", "expected"), [("單胞胎", "單胞胎"), (" 雙胞胎 ", "雙胞胎")])
def test_registration_normalizes_valid_multi_birth_count_for_both_forms(kind: str, raw: str, expected: str) -> None:
    from dataclasses import replace
    from domains.bootstrap.case_architecture import is_twin_case
    from domains.case_import.order_information import project_order_information
    base = _non_citizen_intent(baby_info=expected) if kind == "non_citizen" else _intent(id_number=None)
    candidate = build_provisional_registration_candidate(
        replace(base, survey_details={**base.survey_details, "特殊計費:胎數": raw})
    )
    projected = project_order_information(candidate.beclass_payload["survey_details"])
    assert candidate.beclass_payload["survey_details"]["特殊計費:胎數"] == expected
    if kind == "non_citizen":
        assert candidate.client_payload["baby_info"] == expected
    assert projected.values["multi_birth_count"] == expected
    assert is_twin_case(projected.values["multi_birth_count"]) is (expected == "雙胞胎")


@pytest.mark.parametrize("bad_baby_info", ["合成測試寶寶", "第一胎", "雙胞胎"])
def test_non_citizen_rejects_free_text_or_mismatched_baby_info(bad_baby_info: str) -> None:
    intent = _non_citizen_intent(baby_info=bad_baby_info)
    with pytest.raises(ProvisionalRegistrationDomainError):
        build_provisional_registration_candidate(intent)


def test_registration_validation_is_not_misreported_as_expired_identity_flow():
    from fastapi import HTTPException
    from api.routes.line_identity import _translate_identity_errors
    def invalid():
        build_provisional_registration_candidate(_non_citizen_intent(service_time=None))
    with pytest.raises(HTTPException) as caught:
        _translate_identity_errors(invalid)
    assert caught.value.status_code == 422
    assert caught.value.detail['code'] == 'provisional_registration_invalid_root_facts'


def test_non_citizen_merged_snapshot_round_trips_before_approval():
    from infrastructure.mysql.provisional_registration_repository import _application_snapshot, _candidate_snapshot
    candidate = build_provisional_registration_candidate(_non_citizen_intent())
    snapshot = _application_snapshot(dict(
        id=42, application_version=1, application_payload=_candidate_snapshot(candidate),
        payload_fingerprint=candidate.payload_fingerprint.value, line_user_id=candidate.line_user_id,
        client_id=None, beclass_record_id=None, approved_by_actor=None,
    ))
    assert snapshot.candidate == candidate
    assert snapshot.case_no is None and snapshot.approved_at_utc is None


def test_non_citizen_number_uses_taipei_approval_year_and_annual_sequence():
    from datetime import datetime, timezone
    from domains.case_import.non_citizen_registration import non_citizen_case_number
    before = datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc)
    assert non_citizen_case_number(before, 1) == "A115001"
    assert non_citizen_case_number(before, 2) == "A115002"
    assert non_citizen_case_number(after, 1) == "A116001"


def test_non_citizen_intake_reuses_typed_case_import_with_approval_time():
    from datetime import datetime, timezone
    from subsystems.case_import.non_citizen_registration_application import non_citizen_case_intent
    candidate = build_provisional_registration_candidate(_non_citizen_intent())
    intent = non_citizen_case_intent(candidate, "A115001", datetime(2026, 10, 29, tzinfo=timezone.utc), 42, set())
    values = {item.name: item.value for item in intent.client_attributes}
    assert values["case_no"] == "A115001" and values["identity_status"] == "非市民"
    assert values["created_at"] == datetime(2026, 10, 29, 8)
    assert intent.order.requires_cooking is True and intent.provisional_registration_id == 42
    assert intent.bootstrap.client_payment_terms.deposit_service_days == 5


@pytest.mark.parametrize("value", ["O12345678", "O12345678X", "1234567890"])
def test_shared_candidate_rejects_nonempty_ids_outside_database_shape(value: str) -> None:
    with pytest.raises(ProvisionalRegistrationDomainError, match="id_number is invalid"):
        build_provisional_registration_candidate(_intent(id_number=value))


class _ApplicationConnection:
    """Transactional state oracle for registration; not a MySQL engine substitute."""
    def __init__(self):
        from copy import deepcopy
        self.copy = deepcopy
        self.record = None
        self.clients = []
        self.beclass = []
        self.statements = []
        self.fail_after_client = False
        self.commits = self.rollbacks = 0

    def cursor(self):
        connection = self
        class Cursor:
            rowcount = 0
            lastrowid = 0
            _return_none = False
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def execute(self, sql, args=()):
                connection.statements.append((sql, args))
                self.rowcount = 0
                self._return_none = sql.lstrip().upper().startswith("SELECT ") and "provisional_client_registrations" not in sql
                if sql.startswith("INSERT IGNORE INTO provisional_client_registrations"):
                    if connection.record is None:
                        self.rowcount = 1
                        connection.record = dict(id=5, line_user_id=args[0], payload_fingerprint=args[2],
                            application_payload=args[3], application_version=1, client_id=None,
                            beclass_record_id=None, approved_by_actor=None)
                elif sql.startswith("INSERT INTO clients"):
                    connection.clients.append(args)
                    self.lastrowid = 17
                elif sql.startswith("INSERT INTO beclass_records"):
                    if connection.fail_after_client:
                        raise RuntimeError("simulated downstream failure")
                    connection.beclass.append(args)
                    self.lastrowid = 23
                elif sql.startswith("UPDATE provisional_client_registrations SET client_id"):
                    assert connection.record["application_version"] == args[-1]
                    connection.record.update(client_id=args[0], beclass_record_id=args[1],
                        approved_by_actor=args[2], application_version=args[-1] + 1)
                    self.rowcount = 1
                elif not sql.startswith("SELECT "):
                    raise AssertionError(f"unexpected registration write: {sql}")
            def fetchone(self):
                return None if self._return_none else connection.copy(connection.record)
        return Cursor()

    def begin(self):
        self.before = self.copy((self.record, self.clients, self.beclass))
    def commit(self): self.commits += 1
    def rollback(self):
        self.record, self.clients, self.beclass = self.copy(self.before)
        self.rollbacks += 1


def _pending_repository(connection):
    from infrastructure.mysql.provisional_registration_repository import MySqlProvisionalRegistrationRepository
    return MySqlProvisionalRegistrationRepository(connection)


def test_demand_submission_and_replay_never_create_client_or_business_rows():
    connection = _ApplicationConnection()
    repository = _pending_repository(connection)
    candidate = build_provisional_registration_candidate(_intent(id_number=None))
    first = repository.apply(candidate)
    replay = repository.apply(candidate)
    assert first.client_id is None and first.beclass_record_id is None
    assert not first.replayed and replay.replayed
    assert not first.worker_wakeup_required and not replay.worker_wakeup_required
    assert connection.clients == connection.beclass == []
    assert connection.record["approved_by_actor"] is None
    assert not any(sql.startswith(("INSERT INTO clients", "INSERT INTO orders", "UPDATE clients"))
                   for sql, _ in connection.statements)


def test_approval_creates_roots_once_and_legacy_receipt_replay_is_preserved():
    connection = _ApplicationConnection()
    repository = _pending_repository(connection)
    candidate = build_provisional_registration_candidate(_intent(id_number=None))
    repository.apply(candidate)
    first = repository.approve(5, 1, "admin:7")
    replay = repository.approve(5, 1, "admin:8")
    assert first.client_id == replay.client_id == 17
    assert first.beclass_record_id == replay.beclass_record_id == 23
    assert not first.worker_wakeup_required
    assert replay.replayed and not replay.worker_wakeup_required
    assert not any("line_delivery_tasks" in sql for sql, _ in connection.statements)
    assert len(connection.clients) == len(connection.beclass) == 1
    assert connection.record["approved_by_actor"] == "admin:7"
    assert connection.record["application_version"] == 2
    # Pre-upgrade completed receipts have no saved application; external replay
    # must return their original root IDs without replacing any data.
    connection.record["application_payload"] = None
    legacy = repository.apply(candidate)
    assert legacy.client_id == 17 and legacy.replayed
    assert len(connection.clients) == 1


def test_stale_approval_and_tampered_snapshot_cannot_create_roots():
    from infrastructure.mysql.provisional_registration_repository import ProvisionalRegistrationStorageError
    from subsystems.case_import.provisional_registration_types import ProvisionalRegistrationConflictError
    connection = _ApplicationConnection()
    repository = _pending_repository(connection)
    repository.apply(build_provisional_registration_candidate(_intent(id_number=None)))
    with pytest.raises(ProvisionalRegistrationConflictError, match="stale"):
        repository.approve(5, 2, "admin:7")
    connection.record["application_payload"] = '{"client":{},"beclass":{}}'
    with pytest.raises(ProvisionalRegistrationStorageError, match="payload_mismatch"):
        repository.approve(5, 1, "admin:7")
    assert connection.clients == connection.beclass == []


def test_failure_after_client_insert_rolls_back_entire_approval():
    from infrastructure.mysql.provisional_registration_repository import ProvisionalRegistrationMySqlUnitOfWork
    connection = _ApplicationConnection()
    repository = _pending_repository(connection)
    repository.apply(build_provisional_registration_candidate(_intent(id_number=None)))
    connection.fail_after_client = True
    with pytest.raises(RuntimeError, match="downstream"):
        with ProvisionalRegistrationMySqlUnitOfWork(connection) as uow:
            repository.approve(5, 1, "admin:7")
            uow.commit()
    assert connection.clients == connection.beclass == []
    assert connection.record["client_id"] is None and connection.record["application_version"] == 1
    assert connection.rollbacks == 1 and connection.commits == 0


@pytest.mark.parametrize("non_citizen", [False, True])
@pytest.mark.parametrize("answer", ["需月嫂代購(實報實銷)", "自行準備"])
def test_ingredient_purchase_is_preserved_for_both_liff_forms(non_citizen, answer):
    intent = _non_citizen_intent() if non_citizen else _intent(id_number=None)
    candidate = build_provisional_registration_candidate(
        replace(intent, survey_details={**intent.survey_details, "代購食材": answer})
    )
    assert candidate.beclass_payload["survey_details"]["代購食材"] == answer


@pytest.mark.parametrize("non_citizen", [False, True])
@pytest.mark.parametrize("answer", [None, "", " ", "其他", True, ["自行準備"]])
def test_ingredient_purchase_rejects_missing_and_invalid_answers(non_citizen, answer):
    intent = _non_citizen_intent() if non_citizen else _intent(id_number=None)
    survey = {**intent.survey_details, "代購食材": answer}
    if answer is None:
        survey.pop("代購食材")
    with pytest.raises(ProvisionalRegistrationDomainError, match="代購食材"):
        build_provisional_registration_candidate(replace(intent, survey_details=survey))


def test_approve_writes_identity_status_and_created_at_and_links_client_id_on_beclass():
    connection = _ApplicationConnection()
    repository = _pending_repository(connection)
    candidate = build_provisional_registration_candidate(_intent(id_number=None))
    repository.apply(candidate)
    receipt = repository.approve(5, 1, "admin:7")

    assert receipt.client_id == 17
    assert receipt.beclass_record_id == 23
    client_sql, client_args = next((sql, args) for sql, args in connection.statements if sql.startswith("INSERT INTO clients"))
    assert "identity_status,created_at" in client_sql
    assert "UTC_TIMESTAMP()" in client_sql
    assert client_args[-1] == "一般市民"

    beclass_sql, beclass_args = next((sql, args) for sql, args in connection.statements if sql.startswith("INSERT INTO beclass_records"))
    assert "query_no,client_id,bound_case_no" in beclass_sql
    assert beclass_args[-4:-1] == (None, 17, None)


def test_approve_citizen_reuses_existing_formal_client_and_binds_beclass_without_orphan():
    from subsystems.case_import.provisional_registration_types import ProvisionalRegistrationConflictError

    class FormalMatchConnection(_ApplicationConnection):
        def __init__(self, *, existing_bound_beclass: int | None = None, identity_status: str = "一般市民", existing_line_uid: str | None = None):
            super().__init__()
            self.existing_bound_beclass = existing_bound_beclass
            self.existing_match = {
                "client_id": 289,
                "case_no": "115000216",
                "identity_status": identity_status,
                "line_user_id": existing_line_uid,
                "order_status": "洽談中",
            }

        def cursor(self):
            parent_cursor = super().cursor()
            conn = self

            class MatchCursor:
                def __init__(self):
                    self._last = None

                @property
                def rowcount(self):
                    return parent_cursor.rowcount

                @property
                def lastrowid(self):
                    return parent_cursor.lastrowid

                def __enter__(self):
                    parent_cursor.__enter__()
                    return self

                def __exit__(self, *args):
                    return parent_cursor.__exit__(*args)

                def execute(self, sql, args=()):
                    self._last = sql
                    parent_cursor.execute(sql, args)

                def fetchone(self):
                    if self._last and "FROM orders o JOIN clients c" in self._last:
                        return dict(conn.existing_match)
                    if self._last and "SELECT id FROM beclass_records WHERE bound_case_no=%s" in self._last:
                        return {"id": conn.existing_bound_beclass} if conn.existing_bound_beclass else None
                    return parent_cursor.fetchone()

            return MatchCursor()

    conn_clean = FormalMatchConnection(existing_bound_beclass=None, existing_line_uid=None)
    repo_clean = _pending_repository(conn_clean)
    repo_clean.apply(build_provisional_registration_candidate(_intent(id_number=None)))
    receipt = repo_clean.approve(5, 1, "admin:7")
    assert receipt.client_id == 289
    assert receipt.case_no == "115000216"
    assert receipt.reused_existing_client is True
    assert receipt.existing_client_line_user_id is None
    assert receipt.questionnaire_conflict is False
    assert conn_clean.clients == []
    beclass_args = conn_clean.beclass[0]
    assert beclass_args[-4:-1] == ("115000216", 289, "115000216")

    conn_conflict = FormalMatchConnection(existing_bound_beclass=99)
    repo_conflict = _pending_repository(conn_conflict)
    repo_conflict.apply(build_provisional_registration_candidate(_intent(id_number=None)))
    conflict_receipt = repo_conflict.approve(5, 1, "admin:7")
    assert conflict_receipt.questionnaire_conflict is True
    assert conflict_receipt.beclass_record_id == 23
    assert conn_conflict.beclass[0][-4:-1] == (None, 289, None)

    conn_nc = FormalMatchConnection(identity_status="一般市民")
    repo_nc = _pending_repository(conn_nc)
    repo_nc.apply(build_provisional_registration_candidate(_non_citizen_intent()))
    with pytest.raises(ProvisionalRegistrationConflictError, match="existing_citizen_case_conflict:115000216"):
        repo_nc.approve(5, 1, "admin:7")
