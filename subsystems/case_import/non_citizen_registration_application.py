"""
File: non_citizen_registration_application.py
Description: 非市民需求申請之案件意圖投影、重複檢查與歷史非市民案件手動建案。
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Mapping

from domains.case_import.beclass_correction import VALID_MULTI_BIRTH_COUNTS, normalize_beclass_changes
from domains.case_import.order_information import ORDER_INFORMATION_KEYS, order_information_survey
from domains.case_import.client_import_validation import EMAIL_PATTERN
from domains.case_import.cooking_requirement import normalize_cooking_requirement
from domains.case_import.non_citizen_registration import validate_non_citizen_service_time
from domains.case_import.provisional_registration import ProvisionalRegistrationCandidate
from domains.case_import.refund_account import normalize_refund_field
from domains.case_import.registration_details import HOLIDAY_DOUBLE_PAY_SURVEY_FIELD, normalize_holiday_double_pay
from domains.clients.profile import CLIENT_PHONE_PATTERN, normalize_client_phone
from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from infrastructure.mysql.case_import_repository import (
    CaseImportMySqlUnitOfWork,
    MySqlCaseImportRepository,
)
from infrastructure.mysql.non_citizen_case_number_repository import allocate_non_citizen_case_number
from shared_kernel.clock import TAIPEI_TIME_ZONE
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.case_import.case_import_workflow import (
    ApplyCaseImport,
    CaseImportWorkflow,
)
from subsystems.case_import.hcm_adapter import (
    build_hcm_case_import_intent,
    calculate_hcm_service_end_date,
)
from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account

def non_citizen_case_intent(
    candidate: ProvisionalRegistrationCandidate,
    case_no: str,
    approved_at: datetime,
    registration_id: int,
    holidays: set[date],
):
    # Reuse the existing field-to-owner projection, not the HCM file intake.
    record = {key: value for key, value in candidate.client_payload.items() if key != "line_user_id"}
    record.update(
        case_no=case_no,
        created_at=approved_at.astimezone(TAIPEI_TIME_ZONE).replace(tzinfo=None),
        service_start_date=date.fromisoformat(record["service_start_date"]),
    )
    end = calculate_hcm_service_end_date(
        record["service_start_date"],
        record["service_days"],
        record["service_type"],
        holidays,
    )
    return build_hcm_case_import_intent(
        record,
        end,
        requires_cooking=normalize_cooking_requirement(candidate.beclass_payload["survey_details"]),
        provisional_registration_id=registration_id,
        pricing_identity_rule="non_citizen",
    )


class ManualNonCitizenIdempotencyConflict(Exception):
    pass


_MANUAL_COMMAND_FAMILY = "manual_non_citizen_creation/v1"


def create_manual_non_citizen_case(
    connection,
    payload: Mapping[str, Any],
    actor: str,
) -> dict[str, Any]:
    """Create once, serializing keyed requests before the annual sequence changes."""
    key = payload.get("idempotency_key")
    if key is None:
        return _create_manual_non_citizen_case(connection, payload, actor)
    request_payload = {k: v for k, v in payload.items() if k != "idempotency_key"}
    fingerprint = hashlib.sha256(json.dumps(
        {"actor": actor, "payload": request_payload}, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()
    key = "manual-non-citizen-request:" + hashlib.sha256(str(key).encode()).hexdigest()
    receipts = AdminCommandRepository(connection)
    with CaseImportMySqlUnitOfWork(connection) as uow:
        state = receipts.claim_receipt(_MANUAL_COMMAND_FAMILY, key, fingerprint)
        if state == "conflict":
            raise ManualNonCitizenIdempotencyConflict()
        if state == "replay":
            stored = receipts.load_receipt(_MANUAL_COMMAND_FAMILY, key)
            if not stored or stored["request_fingerprint"] != fingerprint:
                raise RuntimeError("manual_non_citizen_receipt_incomplete")
            result = stored["result_snapshot"]
            result = json.loads(result) if isinstance(result, (str, bytes)) else result
        else:
            result = _create_manual_non_citizen_case(connection, request_payload, actor, current_uow=True)
            receipts.save_receipt(
                _MANUAL_COMMAND_FAMILY, key, fingerprint, fingerprint, actor,
                "後台手動新增非市民新案",
                {field: result[field] for field in ("case_no", "virtual_account", "client_id")},
            )
        uow.commit()
    return {**result, "message": f"非市民新案「{result['case_no']}」建立成功。"}


def _create_manual_non_citizen_case(
    connection, payload: Mapping[str, Any], actor: str, *, current_uow=False,
) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("請輸入客戶姓名。")

    phone_raw = str(payload.get("phone") or "").strip()
    if not phone_raw:
        raise ValueError("請輸入連絡電話。")
    phone = normalize_client_phone(phone_raw)
    if not CLIENT_PHONE_PATTERN.fullmatch(phone):
        raise ValueError("連絡電話格式不正確（需為有效手機號碼 09xxxxxxxx 或市話）。")

    service_start_raw = payload.get("service_start_date")
    if not service_start_raw:
        raise ValueError("請輸入預計服務開始日。")
    service_start_date = (
        date.fromisoformat(str(service_start_raw))
        if not isinstance(service_start_raw, date)
        else service_start_raw
    )

    service_days_raw = payload.get("service_days")
    if service_days_raw is None or isinstance(service_days_raw, bool):
        raise ValueError("請輸入服務天數。")
    try:
        service_days = int(service_days_raw)
        if service_days <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("服務天數必須為大於 0 的整數。")

    service_time = str(payload.get("service_time") or "").strip()
    validate_non_citizen_service_time(service_time)

    multi_birth_count = str(payload.get("baby_info") or "").strip()
    if multi_birth_count not in VALID_MULTI_BIRTH_COUNTS:
        raise ValueError("胎數須選擇單胞胎或雙胞胎。")

    email = str(payload.get("email") or "").strip()
    if not email:
        raise ValueError("請輸入電子郵件。")
    if len(email) > 100 or not EMAIL_PATTERN.fullmatch(email):
        raise ValueError("電子郵件格式不正確。")

    try:
        refund_bank_code = normalize_refund_field(payload.get("refund_bank_code"), bank=True)
    except ValueError as exc:
        raise ValueError("退款銀行代號須為 7 碼數字。") from exc
    if refund_bank_code is None:
        raise ValueError("請輸入退款銀行代號。")
    try:
        refund_account_no = normalize_refund_field(payload.get("refund_account_no"), bank=False)
    except ValueError as exc:
        raise ValueError("退款銀行帳號須為 1 至 50 碼數字。") from exc
    if refund_account_no is None:
        raise ValueError("請輸入退款銀行帳號。")
    try:
        holiday_double_pay = normalize_holiday_double_pay(payload.get("holiday_double_pay"))
    except ValueError:
        raise ValueError("三節假日雙薪意願須選擇是、否或未填。") from None

    copied_details = payload.get("beclass_details") or {}
    allowed_copy_fields = {"tel", "ext", "zip_code", "admin_notes", *ORDER_INFORMATION_KEYS}
    if not isinstance(copied_details, Mapping) or set(copied_details) - allowed_copy_fields:
        raise ValueError("BeClass 複製欄位不正確。")
    copied_details = {key: value for key, value in copied_details.items() if key != "multi_birth_count"}
    copied_details = normalize_beclass_changes(copied_details) if copied_details else {}

    created_at_utc = datetime.now(timezone.utc)
    with (nullcontext() if current_uow else CaseImportMySqlUnitOfWork(connection)) as uow:
        case_no = allocate_non_citizen_case_number(connection, created_at_utc)
        va = build_client_virtual_account(case_no)
        with connection.cursor() as cursor:
            cursor.execute("SELECT holiday_date FROM holidays")
            holidays = {
                row["holiday_date"] if isinstance(row, dict) else row[0]
                for row in cursor.fetchall()
            }

            service_type = str(payload.get("service_type") or "連續服務").strip()
            service_end_raw = payload.get("service_end_date")
            if service_end_raw:
                service_end_date = (
                    date.fromisoformat(str(service_end_raw))
                    if not isinstance(service_end_raw, date)
                    else service_end_raw
                )
            else:
                calculated_end = calculate_hcm_service_end_date(
                    service_start_date, service_days, service_type, holidays
                )
                service_end_date = calculated_end or (service_start_date + timedelta(days=service_days - 1))

            requires_cooking = bool(payload.get("requires_cooking", False))
            created_at = created_at_utc.astimezone(TAIPEI_TIME_ZONE).replace(tzinfo=None)

            # Like registration approval, birth date belongs to the BeClass record.
            birth_date = str(payload.get("birth_date") or "").strip() or None
            due_month = str(payload.get("due_month") or service_start_date.strftime("%Y-%m")).strip()

            record = {
                "case_no": case_no,
                "name": name,
                "phone": phone,
                "gender": str(payload.get("gender") or "女").strip(),
                "identity_status": "非市民",
                "service_start_date": service_start_date,
                "service_days": service_days,
                "service_time": service_time,
                "service_type": service_type,
                "delivery_type": str(payload.get("delivery_type") or "自然產").strip(),
                "residence_type": str(payload.get("residence_type") or "電梯大樓").strip(),
                "baby_info": multi_birth_count,
                "city": str(payload.get("city") or "").strip(),
                "address": str(payload.get("address") or "").strip(),
                "due_month": due_month,
                "email": email,
                "line_id": str(payload.get("line_id") or "").strip(),
                "notes": str(payload.get("notes") or "").strip(),
                "admin_notes": str(payload.get("admin_notes") or "手動新增非市民新案").strip(),
                "created_at": created_at,
            }

            intent = build_hcm_case_import_intent(
                record,
                planned_end_date=service_end_date,
                requires_cooking=requires_cooking,
                provisional_registration_id=None,
                pricing_identity_rule="non_citizen",
                multi_birth_count=multi_birth_count,
            )

            workflow = CaseImportWorkflow(MySqlCaseImportRepository(connection), lambda: None)
            correlation = CorrelationId(f"manual-non-citizen:{case_no}")
            preview = workflow.preview(intent, correlation)
            receipt = workflow.apply_in_current_uow(ApplyCaseImport(
                intent=intent,
                expected_import_version=ExpectedVersion(preview.import_version),
                preview_fingerprint=preview.fingerprint,
                idempotency_key=IdempotencyKey(f"manual-non-citizen:{case_no}"),
                actor=ActorContext(actor),
                reason="後台手動新增非市民新案",
                correlation_id=correlation,
            ))

            survey = {
                "特殊計費:胎數": multi_birth_count,
                "服務時間內是否有其他寶寶": "否",
                "是否需要下廚": "是" if requires_cooking else "否",
                "補助款退款:銀行代號+分行代號": refund_bank_code,
                "銀行帳號": refund_account_no,
                "_source": "manual_non_citizen_creation",
                "_created_at": created_at.isoformat(),
            }
            survey.update(order_information_survey(copied_details))
            if "other_babies_present" not in copied_details:
                survey["_manual_other_babies_default"] = True
            # The visible new-case form owns the final birth count.
            survey["特殊計費:胎數"] = multi_birth_count
            if holiday_double_pay is not None:
                survey[HOLIDAY_DOUBLE_PAY_SURVEY_FIELD] = holiday_double_pay
            cursor.execute(
                "INSERT INTO beclass_records (name, email, birth_date, phone, city, address, "
                "refund_bank_code, refund_account_no, created_at, query_no, bound_case_no, client_id, tel, ext, zip_code, admin_notes, survey_details) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(), %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    name, record["email"], birth_date, phone, record["city"], record["address"],
                    refund_bank_code, refund_account_no,
                    case_no, case_no, receipt.client_id,
                    *(copied_details.get(field) for field in ("tel", "ext", "zip_code", "admin_notes")),
                    json.dumps(survey, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                ),
            )

        if uow is not None:
            uow.commit()

    return {
        "case_no": case_no,
        "virtual_account": va,
        "client_id": receipt.client_id,
        "message": f"非市民新案「{case_no}」建立成功。",
    }
