"""Owner-local contracts for Staff profile and bank-account mutations."""

from contextlib import AbstractContextManager
from copy import deepcopy
import inspect
import re
from uuid import UUID

import pytest
from fastapi import HTTPException
from pymysql.err import IntegrityError, OperationalError

from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from api.routes.staff_registry_mutation import _raise_staff_error
from infrastructure.mysql.staff_profile_mutation_repository import MySqlStaffProfileMutationRepository
from subsystems.staff.profile_workflow import StaffProfileSnapshot
from infrastructure.mysql.staff_bank_account_repository import MySqlStaffBankAccountRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.staff.bank_account_workflow import StaffBankAccountConflict, StaffBankAccountWorkflow
from subsystems.staff.profile_change_approval import (
    StaffProfileChange, StaffProfileChangeApproval, VersionedChange, restore_staff_profile_change
)
from subsystems.staff.profile_workflow import StaffProfileMutationConflict, StaffProfileMutationWorkflow


class _Uow(AbstractContextManager):
    def __init__(self):
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        self.commits += 1


class _ProfileRepository:
    def __init__(self):
        self.row = {"staff_id": 7, "staff_profile_version": 0, "name": "王小美", "identity_card": "A223456789"}
        self.claims = {}
        self.receipts = {}

    def load(self, staff_id, *, for_update):
        return dict(self.row) if staff_id == 7 else None

    def union_number_owner(self, union_no):
        if union_no == "A001":
            return 44
        return 7 if self.row.get("union_no") == union_no else None

    def claim(self, *, staff_id, key, command_fingerprint, correlation_id):
        previous = self.claims.setdefault(key.value, command_fingerprint.value)
        if previous != command_fingerprint.value:
            raise ValueError("idempotency_mismatch")

    def load_receipt(self, key, *, for_update):
        return self.receipts.get(key.value)

    def persist(self, *, snapshot, changes, **_):
        self.row.update(changes)
        self.row["staff_profile_version"] = snapshot.version + 1
        return snapshot.version + 1

    def save_receipt(self, *, key, command_fingerprint, result, **_):
        self.receipts[key.value] = {"request_fingerprint": command_fingerprint.value, "result": dict(result), "reason": _.get("reason"), "actor": _.get("actor")}


class _BankRepository:
    def __init__(self):
        self.row = {
            "staff_id": 7,
            "aggregate_version": 0,
            "accounts": ({"id": 3, "bank_code": "812", "branch_code": "0012", "account_no": "123456789012", "is_primary": 1, "is_active": 1},),
        }
        self.receipts = {}
        self.claims = {}
        self.persist_count = 0

    def load(self, staff_id, *, for_update):
        return self.row if staff_id == 7 else None

    def account_owner(self, account_no, *, for_update):
        if account_no == "999999999999":
            return 44
        return next((item["id"] for item in self.row["accounts"] if item["account_no"] == account_no), None)

    def claim(self, *, key, command_fingerprint, **_):
        previous = self.claims.setdefault(key.value, command_fingerprint.value)
        if previous != command_fingerprint.value:
            raise ValueError("idempotency_mismatch")

    def load_receipt(self, key, *, for_update):
        return self.receipts.get(key.value)

    def persist(self, *, snapshot, command, candidate, **_):
        self.persist_count += 1
        account_id = 4 if command.operation == "add" else int(command.account_id)
        accounts = []
        for item in candidate.accounts:
            values = vars(item) if hasattr(item, "__dict__") else {name: getattr(item, name) for name in item.__slots__}
            values = dict(values)
            original_id = values.pop("account_id")
            values["id"] = account_id if original_id == 0 else original_id
            accounts.append(values)
        self.row = {"staff_id": 7, "aggregate_version": snapshot.version + 1, "accounts": tuple(accounts)}
        return account_id, snapshot.version + 1

    def save_receipt(self, *, key, command_fingerprint, result, **_):
        self.receipts[key.value] = {"request_fingerprint": command_fingerprint.value, "result": dict(result)}


def _identity():
    return ActorContext("admin:9", ("data_browser.write",)), CorrelationId("registry-corr-1")


@pytest.mark.parametrize("bank_version_conflict", [False, True])
def test_reviewed_profile_and_bank_changes_commit_together(bank_version_conflict):
    profile_repository, bank_repository = _ProfileRepository(), _BankRepository()

    class Connection:
        commits = 0
        rollbacks = 0

        def begin(self):
            self.before = deepcopy((vars(profile_repository), vars(bank_repository)))

        def commit(self):
            self.commits += 1

        def rollback(self):
            self.rollbacks += 1
            profile_repository.__dict__.update(self.before[0])
            bank_repository.__dict__.update(self.before[1])

    connection = Connection()
    factory = lambda: MySqlUnitOfWork(connection)
    profile = StaffProfileMutationWorkflow(profile_repository, factory)
    bank = StaffBankAccountWorkflow(bank_repository, factory)
    contact_change = {"phone": "0911222333"}
    bank_change = {
        "operation": "replace", "account_id": 3, "bank_code": "812",
        "branch_code": "0012", "account_no": "123456789013",
    }
    version = ExpectedVersion(0)
    change = StaffProfileChange(
        7,
        profile=VersionedChange(contact_change, version, profile.preview(7, contact_change, version).preview_fingerprint),
        bank=VersionedChange(bank_change, version, bank.preview(7, bank_change, version).preview_fingerprint),
    )
    approval = StaffProfileChangeApproval(factory, profile, bank, None, None, None)
    operation_id = UUID("01234567-89ab-cdef-0123-456789abcdef")
    actor, _ = _identity()
    if bank_version_conflict:
        bank_repository.row["aggregate_version"] = 1
        with pytest.raises(StaffBankAccountConflict, match="staff_bank_stale_version"):
            approval.apply(change, operation_id, actor, "")
        assert connection.commits == 0
        assert connection.rollbacks == 1
        assert profile_repository.row["staff_profile_version"] == 0
        assert profile_repository.receipts == {}
        assert bank_repository.receipts == {}
    else:
        approval.apply(change, operation_id, actor, "")
        assert connection.commits == 1
        assert connection.rollbacks == 0
        assert profile_repository.row["staff_profile_version"] == 1
        assert bank_repository.row["aggregate_version"] == 1
        approval.apply(change, operation_id, actor, "")
        assert profile_repository.row["staff_profile_version"] == 1
        assert bank_repository.persist_count == 1


def test_reviewed_bank_add_when_no_existing_account_commits_successfully():
    profile_repository, bank_repository = _ProfileRepository(), _BankRepository()
    bank_repository.row["accounts"] = ()

    class Connection:
        commits = 0
        rollbacks = 0

        def begin(self):
            self.before = deepcopy((vars(profile_repository), vars(bank_repository)))

        def commit(self):
            self.commits += 1

        def rollback(self):
            self.rollbacks += 1
            profile_repository.__dict__.update(self.before[0])
            bank_repository.__dict__.update(self.before[1])

    connection = Connection()
    factory = lambda: MySqlUnitOfWork(connection)
    profile = StaffProfileMutationWorkflow(profile_repository, factory)
    bank = StaffBankAccountWorkflow(bank_repository, factory)
    approval = StaffProfileChangeApproval(factory, profile, bank, None, None, None)

    proposed = {"bank": {"bank_code": "812", "branch_code": "0012", "account_no": "123456789013"}}
    basis = {"bank": 0}
    prepared, review = approval.prepare(7, proposed, basis)

    assert prepared["bank"]["proposed"] == {
        "bank_code": "812",
        "branch_code": "0012",
        "account_no": "123456789013",
        "operation": "add",
        "is_primary": True,
    }
    assert review["bank"]["before"] is None
    assert review["bank"]["after"]["bank_code"] == "812"
    assert review["bank"]["after"]["account_last4"] == "9013"

    change = restore_staff_profile_change(7, prepared)
    operation_id = UUID("01234567-89ab-cdef-0123-456789abcdef")
    actor, _ = _identity()

    approval.apply(change, operation_id, actor, "初次新增收款帳戶")
    assert connection.commits == 1
    assert connection.rollbacks == 0
    assert bank_repository.persist_count == 1
    assert bank_repository.row["aggregate_version"] == 1
    assert len(bank_repository.row["accounts"]) == 1
    account = bank_repository.row["accounts"][0]
    assert account["bank_code"] == "812"
    assert account["account_no"] == "123456789013"
    assert account["is_primary"] is True


def test_staff_profile_preview_apply_and_replay_are_versioned():
    repository = _ProfileRepository()
    workflow = StaffProfileMutationWorkflow(repository, _Uow)
    preview = workflow.preview(7, {"phone": " 0911222333 "}, ExpectedVersion(0))
    actor, correlation = _identity()
    receipt = workflow.apply(7, {"phone": "0911222333"}, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-profile-1"), actor, "人工核對", correlation)
    assert receipt.resulting_version == 1
    assert receipt.readback.values["phone"] == "0911222333"
    replay = workflow.apply(7, {"phone": "0911222333"}, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-profile-1"), actor, "人工核對", correlation)
    assert replay.replayed is True
    with pytest.raises(StaffProfileMutationConflict, match="stale_version"):
        workflow.preview(7, {"phone": "0911000000"}, ExpectedVersion(0))


def test_union_number_preserves_text_and_rejects_only_exact_duplicates():
    repository = _ProfileRepository()
    workflow = StaffProfileMutationWorkflow(repository, _Uow)
    with pytest.raises(StaffProfileMutationConflict, match="staff_union_no_collision"):
        workflow.preview(7, {"union_no": "A001"}, ExpectedVersion(0))
    assert repository.row["staff_profile_version"] == 0
    actor, correlation = _identity()
    for version, value in enumerate(("a001", "001", None)):
        preview = workflow.preview(7, {"union_no": value}, ExpectedVersion(version))
        receipt = workflow.apply(7, {"union_no": value}, ExpectedVersion(version), preview.preview_fingerprint,
                                 IdempotencyKey(f"union-number-{version}"), actor, "公會編號核對", correlation)
        assert receipt.readback.values["union_no"] == value
        assert receipt.readback.staff_id == 7
    with pytest.raises(ValueError, match="value_too_long"):
        workflow.preview(7, {"union_no": "x" * 51}, ExpectedVersion(3))


def test_union_number_rechecks_collision_after_preview():
    repository = _ProfileRepository()
    workflow = StaffProfileMutationWorkflow(repository, _Uow)
    preview = workflow.preview(7, {"union_no": "B002"}, ExpectedVersion(0))
    repository.union_number_owner = lambda _: 44
    actor, correlation = _identity()
    with pytest.raises(StaffProfileMutationConflict, match="staff_union_no_collision"):
        workflow.apply(7, {"union_no": "B002"}, ExpectedVersion(0), preview.preview_fingerprint,
                       IdempotencyKey("union-number-race"), actor, "公會編號核對", correlation)
    assert repository.row["staff_profile_version"] == 0
    assert repository.receipts == {}


@pytest.mark.parametrize('database_error,code', [
    (IntegrityError(1062, "Duplicate entry 'A001' for key 'staff.uq_staff_union_no'"), 'staff_union_no_collision'),
    (OperationalError(1213, 'Deadlock found'), 'staff_profile_concurrent_conflict'),
])
def test_union_number_unique_race_and_deadlock_return_typed_conflicts(database_error, code):
    class Cursor(AbstractContextManager):
        def __exit__(self, *_):
            return False
        def execute(self, *_):
            raise database_error
    class Connection:
        def cursor(self):
            return Cursor()
    repository = MySqlStaffProfileMutationRepository(Connection())
    actor, correlation = _identity()
    with pytest.raises(StaffProfileMutationConflict) as captured:
        repository.persist(snapshot=StaffProfileSnapshot(7, 0, {'union_no':None}), changes={'union_no':'A001'},
                           actor=actor, reason='編號核對', key=IdempotencyKey('number-race'), correlation_id=correlation)
    assert str(captured.value) == code
    with pytest.raises(HTTPException) as http_error:
        _raise_staff_error(captured.value, correlation.value, '儲存失敗')
    assert http_error.value.status_code == 409
    assert http_error.value.detail['error']['code'] == code
    if code == 'staff_union_no_collision':
        assert http_error.value.detail['error']['message'] == '此工會編號已被使用，請輸入其他編號。'


def test_staff_bank_preview_never_exposes_full_account_and_collision_fails_closed():
    repository = _BankRepository()
    workflow = StaffBankAccountWorkflow(repository, _Uow)
    command = {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": "987654321098"}
    preview = workflow.preview(7, command, ExpectedVersion(0))
    assert preview.after["account_last4"] == "1098"
    assert "987654321098" not in repr(preview)
    actor, correlation = _identity()
    receipt = workflow.apply(7, command, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-bank-1"), actor, "新增備用帳戶", correlation)
    assert receipt.resulting_version == 1
    assert workflow.apply(7, command, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-bank-1"), actor, "新增備用帳戶", correlation).replayed
    assert repository.persist_count == 1
    with pytest.raises(StaffBankAccountConflict, match="collision"):
        workflow.preview(7, {**command, "account_no": "999999999999"}, ExpectedVersion(1))


def test_staff_bank_replace_primary_switch_and_deactivation_are_supported():
    repository = _BankRepository()
    repository.row["accounts"] = (
        repository.row["accounts"][0],
        {
            "id": 4,
            "bank_code": "004",
            "branch_code": "0001",
            "account_no": "987654321098",
            "is_primary": 0,
            "is_active": 1,
        },
    )
    workflow = StaffBankAccountWorkflow(repository, _Uow)

    replacement = workflow.preview(
        7,
        {
            "operation": "replace",
            "account_id": 3,
            "bank_code": "822",
            "branch_code": "0022",
            "account_no": "111122223333",
        },
        ExpectedVersion(0),
    )
    primary_switch = workflow.preview(
        7,
        {"operation": "set_primary", "account_id": 4},
        ExpectedVersion(0),
    )
    deactivation = workflow.preview(
        7,
        {
            "operation": "deactivate",
            "account_id": 3,
            "successor_account_id": 4,
        },
        ExpectedVersion(0),
    )

    assert replacement.after == {
        "account_id": 3,
        "bank_code": "822",
        "branch_code": "0022",
        "account_last4": "3333",
        "is_primary": True,
        "is_active": True,
    }
    assert primary_switch.after["is_primary"] is True
    assert deactivation.after["is_active"] is False
    assert deactivation.after["is_primary"] is False


def test_staff_bank_readback_failure_keeps_committed_receipt_for_safe_replay():
    class _ReadbackFailureRepository(_BankRepository):
        fail_readback = True

        def load(self, staff_id, *, for_update):
            if self.fail_readback and not for_update and self.receipts:
                raise RuntimeError("readback_unavailable")
            return super().load(staff_id, for_update=for_update)

    repository = _ReadbackFailureRepository()
    unit_of_work = _Uow()
    workflow = StaffBankAccountWorkflow(repository, lambda: unit_of_work)
    command = {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": "987654321098"}
    preview = workflow.preview(7, command, ExpectedVersion(0))
    actor, correlation = _identity()

    with pytest.raises(RuntimeError, match="readback_unavailable"):
        workflow.apply(7, command, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-bank-readback"), actor, "新增備用帳戶", correlation)

    assert unit_of_work.commits == 1
    assert repository.persist_count == 1
    assert "staff-bank-readback" in repository.receipts
    repository.fail_readback = False
    replay = workflow.apply(7, command, ExpectedVersion(0), preview.preview_fingerprint, IdempotencyKey("staff-bank-readback"), actor, "新增備用帳戶", correlation)
    assert replay.replayed is True
    assert repository.persist_count == 1


def test_staff_bank_persistence_never_rewrites_payment_or_ledger_tables():
    source = inspect.getsource(MySqlStaffBankAccountRepository.persist)
    written_tables = {
        match.group(1)
        for match in re.finditer(
            r"(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+([a-z_]+)",
            source,
            re.IGNORECASE,
        )
    }

    assert written_tables == {
        "staff_bank_accounts",
        "staff_bank_account_events",
        "staff_bank_account_states",
    }


@pytest.mark.parametrize("note", ["", "   ", "工會補充備註"])
def test_profile_optional_notes_preserve_actor_and_replay(note):
    repository = _ProfileRepository()
    workflow = StaffProfileMutationWorkflow(repository, _Uow)
    actor, correlation = _identity()
    preview = workflow.preview(7, {"education": "大學"}, ExpectedVersion(0))
    key = IdempotencyKey("profile-optional-notes")
    args = (7, {"education": "大學"}, ExpectedVersion(0), preview.preview_fingerprint, key, actor, note, correlation)
    first = workflow.apply(*args)
    assert first.readback.values["education"] == "大學"
    assert repository.receipts[key.value]["reason"] == note.strip()
    assert repository.receipts[key.value]["actor"] == actor
    assert workflow.apply(*args).replayed
    assert repository.row["staff_profile_version"] == 1
    with pytest.raises((StaffProfileMutationConflict, ValueError), match="idempotency_mismatch"):
        workflow.apply(7, {"education": "大學"}, ExpectedVersion(0), preview.preview_fingerprint,
                       key, actor, "不同備註", correlation)


def test_profile_and_bank_api_notes_can_be_omitted_with_length_limits():
    from api.schemas.staff_registry_mutation import StaffProfileMutationApplyRequest, StaffBankAccountApplyRequest
    from pydantic import ValidationError
    body = {"changes": {"education": "大學"}, "expected_version": 0, "preview_fingerprint": "a" * 64}
    assert StaffProfileMutationApplyRequest.model_validate(body).reason == ""
    assert StaffProfileMutationApplyRequest.model_validate({**body, "reason": ""}).reason == ""
    with pytest.raises(ValidationError):
        StaffProfileMutationApplyRequest.model_validate({**body, "reason": "x" * 501})
    bank = {"command": {"operation": "set_primary", "account_id": 3}, "expected_version": 0, "preview_fingerprint": "a" * 64}
    assert StaffBankAccountApplyRequest.model_validate(bank).reason == ""
    with pytest.raises(ValidationError):
        StaffBankAccountApplyRequest.model_validate({**bank, "reason": "x" * 501})


@pytest.mark.parametrize(("error_type", "code", "status", "expected"), [
    (StaffBankAccountConflict, "staff_bank_account_collision", 409, "此帳號已存在於系統"),
    (StaffBankAccountConflict, "staff_bank_account_limit", 409, "20 筆"),
    (StaffBankAccountConflict, "staff_bank_primary_successor_required", 409, "接替"),
    (StaffBankAccountConflict, "staff_bank_stale_version", 409, "重新查詢"),
    (StaffBankAccountConflict, "staff_bank_inactive_cannot_be_primary", 409, "已停用"),
])
def test_staff_bank_business_error_message_is_specific(error_type, code, status, expected):
    with pytest.raises(HTTPException) as captured:
        _raise_staff_error(error_type(code), "synthetic-correlation", "銀行帳戶變更無法預覽。")
    assert captured.value.status_code == status
    error = captured.value.detail["error"]
    assert error["code"] == code
    assert expected in error["message"]


@pytest.mark.parametrize(("code", "expected"), [
    ("staff_bank_code_invalid", "3 碼"),
    ("staff_bank_branch_code_invalid", "4 碼"),
    ("staff_bank_account_no_invalid", "6～20 碼"),
    ("staff_bank_account_fields_required", "必填"),
])
def test_staff_bank_validation_error_message_is_specific(code, expected):
    from domains.staff.bank_account import StaffBankAccountValidationError
    with pytest.raises(HTTPException) as captured:
        _raise_staff_error(StaffBankAccountValidationError(code), "synthetic-correlation", "銀行帳戶變更無法預覽。")
    assert captured.value.status_code == 422
    error = captured.value.detail["error"]
    assert error["code"] == code
    assert expected in error["message"]


def test_bank_preview_collision_reports_reason_without_revealing_account_or_writing():
    from api.routes.staff_registry_mutation import preview_staff_bank_account
    from api.schemas.staff_registry_mutation import StaffBankAccountPreviewRequest
    repository = _BankRepository()
    workflow = StaffBankAccountWorkflow(repository, _Uow)
    number = "999999999999"
    body = StaffBankAccountPreviewRequest.model_validate({
        "command": {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": number},
        "expected_version": 0,
    })
    with pytest.raises(HTTPException) as captured:
        preview_staff_bank_account(body, staff_id=7, principal=None, workflow=workflow)
    assert captured.value.status_code == 409
    error = captured.value.detail["error"]
    assert error["code"] == "staff_bank_account_collision"
    assert "此帳號已存在於系統" in error["message"]
    assert "已停用" in error["message"]
    assert number not in str(captured.value.detail)
    assert repository.persist_count == 0


def test_bank_deactivation_preview_reports_missing_successor_without_writing():
    from api.routes.staff_registry_mutation import preview_staff_bank_account
    from api.schemas.staff_registry_mutation import StaffBankAccountPreviewRequest
    repository = _BankRepository()
    workflow = StaffBankAccountWorkflow(repository, _Uow)
    body = StaffBankAccountPreviewRequest.model_validate({
        "command": {"operation": "deactivate", "account_id": 3},
        "expected_version": 0,
    })
    with pytest.raises(HTTPException) as captured:
        preview_staff_bank_account(body, staff_id=7, principal=None, workflow=workflow)
    assert captured.value.status_code == 409
    assert captured.value.detail["error"]["code"] == "staff_bank_primary_successor_required"
    assert "接替" in captured.value.detail["error"]["message"]
    assert repository.persist_count == 0


@pytest.mark.parametrize(("initial_flags", "command", "expected_primary", "expected_active"), [
    ((1, 0, 0), {"operation": "deactivate", "account_id": 5}, 3, {3, 6}),
    ((1, 0, 0), {"operation": "deactivate", "account_id": 5, "successor_account_id": 6}, 6, {3, 6}),
    ((0, 0, 0), {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": "777777777777"}, 4, {3, 4, 5, 6}),
    ((1, 1, 0), {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": "777777777777", "is_primary": True}, 4, {3, 4, 5, 6}),
    ((1, 0, 0), {"operation": "add", "bank_code": "004", "branch_code": "0001", "account_no": "777777777777"}, 3, {3, 4, 5, 6}),
])
def test_bank_primary_state_preview_apply_readback(initial_flags, command, expected_primary, expected_active):
    repository = _BankRepository()
    repository.row["accounts"] = tuple(
        {"id": account_id, "bank_code": "004", "branch_code": "0001",
         "account_no": str(account_id) * 12, "is_primary": primary, "is_active": 1}
        for account_id, primary in zip((3, 5, 6), initial_flags)
    )
    workflow = StaffBankAccountWorkflow(repository, _Uow)
    preview = workflow.preview(7, command, ExpectedVersion(0))
    actor, correlation = _identity()
    receipt = workflow.apply(7, command, ExpectedVersion(0), preview.preview_fingerprint,
                             IdempotencyKey("synthetic-primary-state"), actor, "", correlation)
    assert receipt.resulting_version == 1
    assert {x.account_id for x in receipt.readback.accounts if x.is_active} == expected_active
    assert [x.account_id for x in receipt.readback.accounts if x.is_primary] == [expected_primary]

@pytest.mark.parametrize("explicit", [None, False])
def test_add_does_not_silently_choose_primary_when_legacy_has_two(explicit):
    repository = _BankRepository()
    repository.row["accounts"] = tuple(
        {"id": account_id, "bank_code": "004", "branch_code": "0001",
         "account_no": str(account_id) * 12, "is_primary": 1, "is_active": 1}
        for account_id in (3, 5)
    )
    before = deepcopy(repository.row)
    command = {"operation": "add", "bank_code": "004", "branch_code": "0001",
               "account_no": "777777777777"}
    if explicit is not None:
        command["is_primary"] = explicit
    workflow = StaffBankAccountWorkflow(repository, _Uow)
    with pytest.raises(StaffBankAccountConflict, match="staff_bank_single_primary_required"):
        workflow.preview(7, command, ExpectedVersion(0))
    assert repository.row == before
    assert repository.persist_count == 0
