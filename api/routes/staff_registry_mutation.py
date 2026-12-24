"""Owner-routed Staff Profile and Bank Account mutation endpoints."""

from __future__ import annotations

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pymysql.err import IntegrityError, OperationalError, ProgrammingError

from api.dependencies.admin_auth import admin_actor_context, require_registry_writer
from api.dependencies.staff_registry_mutation import (
    get_staff_bank_account_workflow,
    get_staff_profile_mutation_workflow,
)
from api.error_contracts import internal_query_error, typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.staff_registry_mutation import (
    StaffBankAccountApplyRequest,
    StaffBankAccountPreviewRequest,
    StaffBankAccountPreviewView,
    StaffBankAccountReceiptView,
    StaffProfileMutationApplyRequest,
    StaffProfileMutationPreviewRequest,
    StaffProfileMutationPreviewView,
    StaffProfileMutationReceiptView,
)
from domains.staff.bank_account import StaffBankAccountValidationError
from domains.staff.profile import StaffProfileValidationError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.staff.bank_account_workflow import (
    StaffBankAccountConflict,
    StaffBankAccountNotFound,
    StaffBankAccountWorkflow,
)
from subsystems.staff.profile_workflow import (
    StaffProfileMutationConflict,
    StaffProfileMutationNotFound,
    StaffProfileMutationWorkflow,
)


router = APIRouter(prefix="/api/v1/staff", tags=["Staff Registry Mutations"])


@router.post("/{staff_id}/profile/preview", response_model=BaseResponse[StaffProfileMutationPreviewView])
def preview_staff_profile(
    body: StaffProfileMutationPreviewRequest,
    staff_id: int = Path(..., ge=1),
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: StaffProfileMutationWorkflow = Depends(get_staff_profile_mutation_workflow),
):
    del principal
    correlation = uuid4().hex
    try:
        preview = workflow.preview(
            staff_id,
            body.changes.model_dump(exclude_unset=True, mode="json"),
            ExpectedVersion(body.expected_version),
        )
        return BaseResponse(data=StaffProfileMutationPreviewView(
            staff_id=preview.staff_id,
            current_version=preview.current_version,
            before=dict(preview.before),
            after=dict(preview.after),
            preview_fingerprint=preview.preview_fingerprint.value,
        ), message="成功產生月嫂資料變更預覽")
    except Exception as error:
        _raise_staff_error(error, correlation, "月嫂資料變更無法預覽。")


@router.post("/{staff_id}/profile/apply", response_model=BaseResponse[StaffProfileMutationReceiptView])
def apply_staff_profile(
    body: StaffProfileMutationApplyRequest,
    staff_id: int = Path(..., ge=1),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: StaffProfileMutationWorkflow = Depends(get_staff_profile_mutation_workflow),
):
    try:
        receipt = workflow.apply(
            staff_id,
            body.changes.model_dump(exclude_unset=True, mode="json"),
            ExpectedVersion(body.expected_version),
            PreviewFingerprint(body.preview_fingerprint),
            IdempotencyKey(idempotency_key),
            admin_actor_context(principal),
            body.reason,
            CorrelationId(correlation_id),
        )
        return BaseResponse(data=StaffProfileMutationReceiptView(
            staff_id=receipt.staff_id,
            resulting_version=receipt.resulting_version,
            changed_fields=receipt.changed_fields,
            preview_fingerprint=receipt.preview_fingerprint.value,
            idempotency_key=receipt.idempotency_key.value,
            replayed=receipt.replayed,
            readback=dict(receipt.readback.values),
        ), message="月嫂個人資料已更新")
    except Exception as error:
        _raise_staff_error(error, correlation_id, "月嫂資料更新失敗。")


@router.post("/{staff_id}/bank-accounts/preview", response_model=BaseResponse[StaffBankAccountPreviewView])
def preview_staff_bank_account(
    body: StaffBankAccountPreviewRequest,
    staff_id: int = Path(..., ge=1),
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: StaffBankAccountWorkflow = Depends(get_staff_bank_account_workflow),
):
    del principal
    correlation = uuid4().hex
    try:
        preview = workflow.preview(
            staff_id,
            body.command.model_dump(exclude_none=True),
            ExpectedVersion(body.expected_version),
        )
        return BaseResponse(data=StaffBankAccountPreviewView(
            staff_id=preview.staff_id,
            current_version=preview.current_version,
            operation=preview.operation,
            before=preview.before,
            after=preview.after,
            preview_fingerprint=preview.preview_fingerprint.value,
        ), message="成功產生銀行帳戶變更預覽")
    except Exception as error:
        _raise_staff_error(error, correlation, "銀行帳戶變更無法預覽。")


@router.post("/{staff_id}/bank-accounts/apply", response_model=BaseResponse[StaffBankAccountReceiptView])
def apply_staff_bank_account(
    body: StaffBankAccountApplyRequest,
    staff_id: int = Path(..., ge=1),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: StaffBankAccountWorkflow = Depends(get_staff_bank_account_workflow),
):
    try:
        receipt = workflow.apply(
            staff_id,
            body.command.model_dump(exclude_none=True),
            ExpectedVersion(body.expected_version),
            PreviewFingerprint(body.preview_fingerprint),
            IdempotencyKey(idempotency_key),
            admin_actor_context(principal),
            body.reason,
            CorrelationId(correlation_id),
        )
        return BaseResponse(data=StaffBankAccountReceiptView(
            staff_id=receipt.staff_id,
            account_id=receipt.account_id,
            operation=receipt.operation,
            resulting_version=receipt.resulting_version,
            preview_fingerprint=receipt.preview_fingerprint.value,
            idempotency_key=receipt.idempotency_key.value,
            replayed=receipt.replayed,
            readback=tuple({
                "account_id": account.account_id,
                "bank_code": account.bank_code or None,
                "branch_code": account.branch_code or None,
                "account_last4": account.account_no[-4:] if account.account_no else None,
                "is_primary": account.is_primary,
                "is_active": account.is_active,
            } for account in receipt.readback.accounts),
        ), message="銀行帳戶已更新")
    except Exception as error:
        _raise_staff_error(error, correlation_id, "銀行帳戶更新失敗。")


_BANK_ERROR_MESSAGES = {
    "staff_bank_account_collision": "此帳號已存在於系統（包含已停用帳戶），請核對銀行帳戶後選擇更換或其他帳號。",
    "staff_bank_stale_version": "銀行帳戶資料已變更，請重新查詢後再試。",
    "staff_bank_stale_preview": "銀行帳戶變更預覽已失效，請重新查詢後再試。",
    "staff_bank_account_not_found": "找不到選取的銀行帳戶，請重新查詢。",
    "staff_bank_account_limit": "銀行帳戶已達 20 筆上限（含已停用帳戶），無法新增。",
    "staff_bank_inactive_cannot_be_primary": "已停用帳戶不能設定為主要帳戶。",
    "staff_bank_account_already_inactive": "此銀行帳戶已停用，不需再次停用。",
    "staff_bank_successor_invalid": "接替帳戶不存在或已停用，請選擇有效帳戶。",
    "staff_bank_primary_successor_required": "停用主要帳戶前，請指定另一個啟用帳戶接替。",
    "staff_bank_active_account_required": "至少需保留一個啟用帳戶，無法停用最後一個帳戶。",
    "staff_bank_single_primary_required": "變更後無法維持唯一啟用的主要帳戶，請核對主要帳戶設定。",
    "staff_bank_inactive_primary_invalid": "已停用帳戶不能是主要帳戶，請核對設定。",
    "staff_bank_command_invalid": "銀行帳戶變更資料格式不正確。",
    "staff_bank_command_field_not_allowed": "銀行帳戶變更包含不支援的欄位。",
    "staff_bank_operation_invalid": "請選擇有效的銀行帳戶異動動作。",
    "staff_bank_account_id_invalid": "選取的帳戶識別不正確，請重新選擇。",
    "staff_bank_successor_account_id_invalid": "接替帳戶識別不正確，請重新選擇。",
    "staff_bank_code_invalid": "銀行代碼須為 3 碼數字。",
    "staff_bank_branch_code_invalid": "分行代碼須為 4 碼數字。",
    "staff_bank_account_no_invalid": "銀行帳號須為 6～20 碼純數字。",
    "staff_bank_primary_invalid": "主要帳戶設定格式不正確，請重新選擇。",
    "staff_bank_account_fields_required": "銀行代碼、分行代碼及完整帳號為必填欄位。",
    "staff_bank_add_account_id_forbidden": "新增帳戶不應指定既有帳戶，請確認異動動作。",
    "staff_bank_account_id_required": "請先選擇要異動的銀行帳戶。",
    "staff_bank_account_fields_not_allowed": "此異動動作不接受銀行代碼、分行代碼、帳號或主要帳戶欄位。",
    "staff_bank_successor_not_allowed": "只有停用帳戶時可指定接替帳戶。",
    "staff_bank_successor_must_differ": "接替帳戶不能與停用帳戶相同。",
}


def _raise_staff_error(error: Exception, correlation: str, message: str) -> None:
    code = str(error) or "staff_registry_mutation_failed"
    if isinstance(error, (StaffBankAccountConflict, StaffBankAccountNotFound, StaffBankAccountValidationError)):
        message = _BANK_ERROR_MESSAGES.get(code, message)
    if code == "staff_union_no_collision":
        message = "此工會編號已被使用，請輸入其他編號。"
    elif code == "staff_profile_concurrent_conflict":
        message = "資料同時被變更，請重新查詢後再試。"
    if isinstance(error, (StaffProfileMutationNotFound, StaffBankAccountNotFound)):
        status, category = 404, "not_found"
    elif isinstance(error, (StaffProfileMutationConflict, StaffBankAccountConflict)) or "stale" in code or "idempotency" in code or "collision" in code:
        status = 409
        category = "idempotency_mismatch" if "idempotency" in code else "conflict"
    elif isinstance(error, (StaffProfileValidationError, StaffBankAccountValidationError, ValueError)):
        status, category = 422, "validation"
    elif isinstance(error, IntegrityError):
        status, category, code = 409, "conflict", "staff_registry_unique_conflict"
    elif isinstance(error, (OperationalError, ProgrammingError)):
        raise internal_query_error("staff_registry_database_error", message, correlation) from error
    elif isinstance(error, HTTPException):
        raise error
    else:
        raise internal_query_error("staff_registry_mutation_internal_error", message, correlation) from error
    raise typed_http_error(status, category, code, message, correlation) from error


__all__ = ["router"]
