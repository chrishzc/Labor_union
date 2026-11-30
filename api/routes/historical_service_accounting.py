"""Authenticated Q/P/A API for historical service-day accounting."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path

from api.dependencies.admin_auth import require_system_admin
from api.dependencies.historical_service_accounting import (
    get_historical_service_accounting_workflow,
    get_historical_precision_restart_workflow,
)
from api.schemas.base import BaseResponse
from api.schemas.historical_service_accounting import (
    HistoricalServiceAccountingApplyBody,
    HistoricalServiceAccountingPreviewBody,
    HistoricalServiceAccountingPreviewView,
    HistoricalServiceAccountingQueryView,
    HistoricalServiceAccountingReceiptView,
    HistoricalPrecisionRestartApplyBody,
    HistoricalPrecisionRestartPreviewBody,
    HistoricalPrecisionRestartPreviewView,
    HistoricalPrecisionRestartQueryView,
    HistoricalPrecisionRestartReceiptView,
)
from domains.orders.historical_precision_restart import HistoricalPrecisionRestartIntent
from domains.orders.historical_service_accounting import HistoricalActualServiceDaysInput, HistoricalAssignmentServiceFact
from domains.orders.lifecycle import OrderLifecycleStatus
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.pricing_configuration import PricingConflict
from subsystems.orders.historical_service_accounting_workflow import (
    ApplyHistoricalServiceAccounting,
    ConfirmHistoricalServiceDaysIntent,
    HistoricalServiceAccountingError,
    HistoricalAttributionIntent,
    HistoricalOrderActualStartDateFacts,
    HistoricalServiceFactsCorrectionCandidate,
    HistoricalStaffServiceDates,
)
from api.schemas.historical_service_accounting import HistoricalAttributionApplyBody, HistoricalAttributionPreviewBody
from subsystems.orders.historical_precision_restart_workflow import (
    ApplyHistoricalPrecisionRestart,
    HistoricalPrecisionRestartError,
)


router = APIRouter(
    prefix="/api/v1/orders/{case_no}/historical-service-accounting",
    tags=["Orders Historical Accounting"],
)
_CorrelationHeader = Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)]
_IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)]


def _attribution_intent(case_no: str, body: HistoricalAttributionPreviewBody) -> HistoricalAttributionIntent:
    return HistoricalAttributionIntent(case_no.strip(), tuple(
        (item.staff_id, item.actual_service_days) for item in body.caregivers
    ), body.evidence.strip(), tuple(HistoricalAssignmentServiceFact(
        item.assignment_identity.strip(), item.staff_id, item.actual_start_date, item.actual_end_date,
        item.service_start_time, item.service_end_time, item.service_hours_per_day, item.service_end_day_offset,
    ) for item in body.service_facts), tuple(
        HistoricalStaffServiceDates(item.staff_id, tuple(item.service_dates)) for item in body.service_dates_by_staff
    ) if body.service_dates_by_staff is not None else None, body.order_actual_start_date)


@router.post("/attribution/preview")
def preview_historical_attribution(
    body: HistoricalAttributionPreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: _CorrelationHeader = "historical-attribution-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_service_accounting_workflow),
):
    del principal
    def preview():
        result = workflow.preview_attribution(_attribution_intent(case_no, body))
        plan = result.volume_repricing
        comparison = result.comparison
        start_date_change = result.order_actual_start_date_change
        if isinstance(comparison, HistoricalOrderActualStartDateFacts):
            assert start_date_change is not None
            return {
                "preview_fingerprint": result.fingerprint.value, "reopen_accounting": result.reopen,
                "order_actual_start_date_change": start_date_change.payload(), "accounting_pending": [],
                "client_delta_ntd": 0, "subsidy_delta_ntd": 0,
                "service_facts": [], "caregivers": [], "paid_obligations": [], "manual_amounts": [], "funding": [],
            }
        if isinstance(comparison, HistoricalServiceFactsCorrectionCandidate):
            periods = comparison.service_facts
            days = {item.staff_id: item.actual_service_days for item in comparison.facts.assignments}
        else:
            periods = tuple(item.service_fact for item in comparison.service_days.allocations if item.service_fact is not None)
            days = {item.staff_id: item.actual_service_days for item in comparison.service_days.allocations}
        pending = result.accounting_pending
        client_pending = any(code in {
            "historical_pricing_original_installments_ambiguous",
            "historical_pricing_original_installments_required",
            "historical_pricing_client_amount_unresolved",
            "historical_pricing_total_service_hours_required",
        } for code in pending)
        subsidy_pending = any(code in {
            "case_pricing_settled_subsidy_correction_required",
            "historical_pricing_original_subsidy_return_ambiguous",
            "historical_pricing_original_subsidy_return_required",
            "historical_pricing_subsidy_amount_unresolved",
            "historical_pricing_total_service_hours_required",
        } for code in pending)
        return {
            "preview_fingerprint": result.fingerprint.value, "reopen_accounting": result.reopen,
            **({"order_actual_start_date_change": start_date_change.payload()} if start_date_change else {}),
            **({"official_service_dates": [
                HistoricalStaffServiceDates(item.staff_id, item.service_dates).payload()
                for item in result.formal_schedule.assignments
            ]} if result.formal_schedule is not None else {}),
            "accounting_pending": result.accounting_pending,
            "client_delta_ntd": None if client_pending else plan.client_delta if plan else 0,
            "subsidy_delta_ntd": None if subsidy_pending else plan.subsidy_delta if plan else 0,
            "service_facts": [{
                "assignment_identity": item.assignment_identity,
                "before": next((value.service_fact.canonical_payload() if value.service_fact else None
                                for value in result.comparison.facts.assignments
                                if value.assignment_identity == item.assignment_identity), None),
                "after": item.canonical_payload(),
            } for item in periods],
            "caregivers": ([{
                "staff_id": item.staff_id,
                "actual_service_days": days[item.staff_id],
                "entitlement_ntd": item.after_amount,
                "previous_entitlement_ntd": item.before_amount,
                "delta_ntd": item.delta,
            } for item in result.volume_repricing.persons] if result.volume_repricing else [{
                "staff_id": item.staff_id, "actual_service_days": item.actual_service_days,
                "entitlement_ntd": item.total_payable.amount,
            } for item in (comparison.payroll.assignments
                           if not isinstance(comparison, HistoricalServiceFactsCorrectionCandidate) else ())]),
            "paid_obligations": [{
                "staff_id": item.staff_id, "paid_ntd": item.paid_net_amount.amount,
                "remaining_payable_ntd": max(0, item.revised_entitlement.amount - item.paid_net_amount.amount),
                "new_recovery_ntd": item.recovery_increase.amount,
            } for item in (result.payroll.frozen_settlements if result.payroll else ())],
            "manual_amounts": [{
                "staff_id": staff_id, "previous_calculated_ntd": calculated, "manual_ntd": effective,
            } for _, staff_id, calculated, effective in result.manual_amounts],
            "funding": [{
                "staff_id": staff_id, "funding_kind": kind, "entitlement_ntd": amount,
                "settled_ntd": paid, "due_date": due_date,
            } for staff_id, kind, amount, paid, due_date in result.funding],
        }
    return _call(preview, "已預覽歷史服務歸屬更正", CorrelationId(correlation_id))


@router.post("/attribution/apply")
def apply_historical_attribution(
    body: HistoricalAttributionApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_service_accounting_workflow),
):
    correlation = CorrelationId(correlation_id)
    def apply():
        receipt = workflow.apply_attribution(
            _attribution_intent(case_no, body), PreviewFingerprint(body.preview_fingerprint),
            actor=ActorContext(str(principal.username or "").strip()), reason=body.reason.strip(),
            key=IdempotencyKey(idempotency_key), correlation=correlation,
            adopt_calculated_amounts=body.adopt_calculated_amounts,
        )
        return {
            **_receipt_view(receipt), "accounting_pending": receipt.accounting_pending,
            **({"order_actual_start_date": receipt.order_actual_start_date.isoformat()}
               if receipt.order_actual_start_date is not None else {}),
        }
    return _call(apply, "已更正歷史服務歸屬", correlation)


@router.get("", response_model=BaseResponse[HistoricalServiceAccountingQueryView], response_model_exclude_unset=True)
def query_historical_service_accounting(
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_service_accounting_workflow),
):
    del principal
    correlation = CorrelationId(f"historical-service-accounting-query:{case_no}")
    return _call(lambda: _query_view(workflow.query(case_no.strip())), "成功取得歷史服務帳務資料", correlation)


@router.post(
    "/preview", response_model=BaseResponse[HistoricalServiceAccountingPreviewView], response_model_exclude_unset=True,
)
def preview_historical_service_accounting(
    body: HistoricalServiceAccountingPreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: _CorrelationHeader = "historical-service-accounting-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_service_accounting_workflow),
):
    del principal
    correlation = CorrelationId(correlation_id)
    return _call(lambda: _preview_view(workflow.preview(_intent(case_no, body))), "歷史服務帳務 Preview 已完成", correlation)


@router.post("/apply", response_model=BaseResponse[HistoricalServiceAccountingReceiptView])
def apply_historical_service_accounting(
    body: HistoricalServiceAccountingApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_service_accounting_workflow),
):
    correlation = CorrelationId(correlation_id)
    request = ApplyHistoricalServiceAccounting(
        _intent(case_no, body),
        body.expected_lifecycle_version,
        body.expected_historical_day_revision,
        body.expected_client_finance_version,
        body.expected_payroll_version,
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(idempotency_key),
        ActorContext(str(principal.username or "").strip()),
        body.reason.strip(),
        correlation,
    )
    return _call(lambda: _receipt_view(workflow.apply(request)), "歷史服務帳務 Apply 已完成", correlation)


@router.get("/precision-restart", response_model=BaseResponse[HistoricalPrecisionRestartQueryView])
def query_historical_precision_restart(
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_precision_restart_workflow),
):
    del principal
    correlation = CorrelationId(f"historical-precision-restart-query:{case_no}")
    return _call(lambda: _precision_query_view(workflow.query(case_no.strip())), "成功取得重啟正常流程條件", correlation)


@router.post("/precision-restart/preview", response_model=BaseResponse[HistoricalPrecisionRestartPreviewView])
def preview_historical_precision_restart(
    body: HistoricalPrecisionRestartPreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: _CorrelationHeader = "historical-precision-restart-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_precision_restart_workflow),
):
    del principal
    correlation = CorrelationId(correlation_id)
    return _call(lambda: _precision_preview_view(workflow.preview(_precision_intent(case_no, body))), "重啟正常流程 Preview 已完成", correlation)


@router.post("/precision-restart/apply", response_model=BaseResponse[HistoricalPrecisionRestartReceiptView])
def apply_historical_precision_restart(
    body: HistoricalPrecisionRestartApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: _IdempotencyHeader = ...,
    correlation_id: _CorrelationHeader = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    workflow=Depends(get_historical_precision_restart_workflow),
):
    correlation = CorrelationId(correlation_id)
    request = ApplyHistoricalPrecisionRestart(
        _precision_intent(case_no, body), body.expected_order_version, body.expected_scheduling_version,
        body.expected_historical_day_revision, body.expected_confirmed_service_date_version,
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(idempotency_key), ActorContext(str(principal.username or "").strip()),
        body.reason.strip(), correlation,
    )
    return _call(lambda: _precision_receipt_view(workflow.apply(request)), "重啟正常流程 Apply 已完成", correlation)


def _intent(case_no, body):
    return ConfirmHistoricalServiceDaysIntent(
        case_no.strip(),
        tuple(
            HistoricalActualServiceDaysInput(
                item.assignment_identity.strip(), item.staff_id, item.actual_service_days
            )
            for item in body.caregivers
        ),
    )


def _precision_intent(case_no, body):
    del body
    return HistoricalPrecisionRestartIntent(case_no.strip())


def _precision_query_view(preview):
    facts = preview.domain.facts
    return {
        "case_no": facts.case_no, "lifecycle_status": facts.lifecycle_status.value,
        "order_version": facts.order_version, "scheduling_version": facts.scheduling_version,
        "client_finance_version": facts.client_finance_version, "payroll_version": facts.payroll_version,
        "historical_day_revision": facts.historical_day_revision,
        "confirmed_service_date_version": facts.confirmed_service_date_version,
        "planned_start_date": facts.planned_start_date, "actual_start_date": facts.actual_start_date,
        "contracted_service_days": facts.contracted_service_days,
        "assignments": [{"assignment_identity": item.assignment_identity, "staff_id": item.staff_id, "staff_name": item.staff_name} for item in facts.assignments],
        "blockers": list(preview.domain.blockers),
    }


def _precision_preview_view(preview):
    value = _precision_query_view(preview)
    value.update({
        "target_status": preview.domain.target_status.value,
        "actual_end_date": preview.domain.actual_end_date,
        "official_service_dates": [],
        "client_finance_resulting_version": preview.domain.facts.client_finance_version,
        "payroll_resulting_version": preview.domain.facts.payroll_version,
        "preview_fingerprint": preview.fingerprint.value,
    })
    return value


def _precision_receipt_view(receipt):
    return {**{name: getattr(receipt, name) for name in (
        "case_no", "lifecycle_status", "order_version", "scheduling_version", "scheduling_generation",
        "client_finance_version", "payroll_version", "historical_day_revision", "replayed",
    )}, "preview_fingerprint": receipt.preview_fingerprint.value}


def _query_view(facts):
    schedule = facts.formal_schedule
    period = schedule.period if (
        schedule and schedule.can_replace and facts.lifecycle_status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED
    ) else None
    return {
        **({"accounting_pending": list(facts.accounting_pending)} if facts.accounting_pending else {}),
        **({"schedule_period": {"start_date": period[0], "end_date": period[1]}} if period else {}),
        **({"official_service_dates": [item.payload() for item in schedule.current_dates]}
           if schedule and schedule.current_dates else {}),
        "case_no": facts.case_no,
        "lifecycle_status": facts.lifecycle_status.value,
        "lifecycle_version": facts.lifecycle_version,
        "order_actual_start_date": facts.order_actual_start_date,
        "can_correct_order_actual_start_date": facts.can_correct_order_actual_start_date,
        "adoption_receipt_id": facts.adoption_receipt_id,
        "adoption_source_identity": facts.adoption_source_identity,
        "historical_day_revision": facts.historical_day_revision,
        "client_finance_version": facts.client_finance_version,
        "payroll_version": facts.payroll_version,
        "contracted_service_days": facts.contracted_service_days,
        "service_hours_per_day": facts.service_hours_per_day,
        "contractual_floor_fee_ntd": facts.contractual_floor_fee.amount,
        "client_identity_status": facts.client_identity_status,
        "assignments": [
            {
                "assignment_identity": item.assignment_identity,
                "staff_id": item.staff_id,
                "staff_name": item.staff_name,
                "policy_version": item.rate_snapshot.policy_version,
                "policy_kind": item.rate_snapshot.policy_kind.value,
                "hourly_rate_ntd": item.rate_snapshot.hourly_rate.amount,
                "actual_service_days": item.actual_service_days,
                "actual_service_hours": str(item.actual_service_hours) if item.actual_service_hours is not None else None,
                "adopted_start_date": item.adopted_start_date,
                "adopted_end_date": item.adopted_end_date,
                "service_fact": item.service_fact.canonical_payload() if item.service_fact else None,
            }
            for item in facts.assignments
        ],
    }


def _preview_view(candidate):
    facts = _query_view(candidate.facts)
    facts.setdefault("accounting_pending", [])
    return {
        "facts": facts,
        "total_actual_service_days": candidate.service_days.total_actual_service_days,
        "total_actual_service_hours": str(candidate.service_days.total_actual_service_hours),
        "historical_floor_fee_ntd": candidate.service_days.historical_floor_fee_ntd,
        "historical_double_pay_days": candidate.service_days.historical_double_pay_days,
        "historical_double_pay_hours": str(candidate.service_days.historical_double_pay_hours),
        "allocations": [
            {
                "assignment_identity": item.assignment_identity,
                "staff_id": item.staff_id,
                "actual_service_days": item.actual_service_days,
                "actual_service_hours": str(item.actual_service_hours),
                "floor_fee_ntd": item.floor_fee_ntd,
            }
            for item in candidate.service_days.allocations
        ],
        "payroll_assignments": [
            {
                "assignment_identity": item.assignment_identity,
                "staff_id": item.staff_id,
                "actual_service_days": item.actual_service_days,
                "actual_hours": item.actual_hours,
                "double_pay_hours": item.double_pay_hours,
                "hourly_rate_ntd": item.hourly_rate.amount,
                "service_salary_ntd": item.service_salary.amount,
                "floor_fee_allocated_ntd": item.floor_fee_allocated.amount,
                "effective_adjustments_ntd": item.effective_adjustments.amount,
                "total_payable_ntd": item.total_payable.amount,
            }
            for item in candidate.payroll.assignments
        ],
        "staff_obligation_amount_ntd": candidate.payroll.total_payable.amount,
        "client_obligation_amount_ntd": candidate.client_finance.total_receivable.amount,
        "client_service_receivable_ntd": candidate.client_finance.service_receivable.amount,
        "client_subsidy_hours": candidate.client_finance.subsidy_hours,
        "client_self_pay_service_hours": candidate.client_finance.self_pay_service_hours,
        "preview_fingerprint": candidate.fingerprint.value,
    }


def _receipt_view(receipt):
    return {
        "case_no": receipt.case_no,
        "resulting_historical_day_revision": receipt.resulting_historical_day_revision,
        "resulting_client_finance_version": receipt.resulting_client_finance_version,
        "resulting_payroll_version": receipt.resulting_payroll_version,
        "total_actual_service_days": receipt.total_actual_service_days,
        "client_obligation_amount_ntd": receipt.client_obligation_amount_ntd,
        "staff_obligation_amount_ntd": receipt.staff_obligation_amount_ntd,
        "preview_fingerprint": receipt.preview_fingerprint.value,
        "replayed": receipt.replayed,
    }


def _call(command, message, correlation):
    try:
        return BaseResponse(success=True, data=command(), message=message, error=None)
    except (HistoricalServiceAccountingError, HistoricalPrecisionRestartError) as error:
        _raise(error.error)
    except PricingConflict as error:
        _raise(TypedError(ErrorCategory.CONFLICT, error.code, "案件或帳務已變動或來源待核對，請重新預覽。", correlation))
    except ValueError as error:
        code = str(error) or "historical_actual_service_days_invalid"
        if code == "historical_attribution_idempotency_conflict":
            _raise(TypedError(ErrorCategory.IDEMPOTENCY_MISMATCH, code, "操作識別已用於不同內容。", correlation))
        if code == "historical_attribution_preview_stale":
            _raise(TypedError(ErrorCategory.CONFLICT, code, "案件或帳務已變動，請重新預覽。", correlation))
        if code == "historical_formal_schedule_generation_conflict":
            _raise(TypedError(ErrorCategory.CONFLICT, code, "正式班表已變動或由其他流程建立，請重新查詢。", correlation))
        if code == "historical_formal_schedule_occupancy_conflict":
            _raise(TypedError(ErrorCategory.CONFLICT, code, "選取的日期與月嫂檔期重疊，請核對月曆後重新預覽。", correlation))
        attribution_blockers = {
            "historical_completed_service_assignment_mismatch": "所選月嫂與本案已採納的指派不符，請重新查詢。",
            "historical_attribution_formal_workflow_required": "本案已採用多人服務天數，請從「調整各月嫂服務天數」辦理。",
            "historical_attribution_manual_confirmation_required": "請確認採用拆分後的新計算金額。",
            "historical_attribution_paid_manual_review_required": "已有付款的人工金額需先核對原款項及差額歸屬。",
            "historical_attribution_actual_payout_evidence_missing": "原款項只有歷史結清紀錄，缺少可核對的出款與應付核銷連結。請補齊實付證據後重做預覽。",
            "historical_attribution_source_payout_evidence_missing": "缺少可核對的自備款或補助款核銷來源，請先核對原出款與分期。",
            "historical_attribution_source_payout_conflict": "原來源已核銷額超過拆分後同來源應付，須先核對該來源的差額。",
            "historical_attribution_funding_review_required": "本案應付來源或付款日期尚待核對。",
            "handover_historical_payment_review_required": "本案原付款只有歷史結清證據，請先核對可證實的實付。",
            "historical_attribution_total_days_changed": "各月嫂天數合計須等於本案已採用的服務天數。",
            "historical_formal_schedule_status_blocked": "請從歷史服務完成案件建立或更正正式班表。",
            "historical_formal_schedule_period_missing": "本案缺少可核對的實際服務起訖，請先核對歷史服務資料。",
            "historical_formal_schedule_service_time_missing": "本案缺少正式排班所需的服務時段，請先核對服務條件。",
            "historical_formal_schedule_service_time_conflict": "既有歷史服務時段或時數與正式班表不符，請先核對服務資料。",
            "historical_formal_schedule_service_facts_separate": "請先完成實際服務資料更正，再預覽正式班表。",
            "historical_formal_schedule_dates_required": "本案已有正式班表，請在多月嫂排班日曆調整各人的服務日期。",
            "historical_formal_schedule_duplicate_date": "同一天只能分配給一位月嫂，請核對重複的服務日期。",
            "historical_formal_schedule_assignment_mismatch": "各人的服務日期筆數須與其天數一致，請核對月嫂與分配日期。",
            "historical_formal_schedule_dates_outside_period": "服務日期超出已確認的服務期間，請核對日期證據。",
            "historical_formal_schedule_future_date": "已完工案件的服務日期不可晚於今天，請核對日期證據。",
            "historical_order_actual_start_date_status_blocked": "請從歷史服務完成案件更正整單實際起日。",
            "historical_order_actual_start_date_formal_schedule_exists": "本案已有正式班表，請從排班日曆更正實際服務日期。",
            "historical_order_actual_start_date_after_completion": "整單實際起日不可晚於原完工日期，請核對日期證據。",
            "historical_order_actual_start_date_future": "整單實際起日不可晚於今天，請核對日期證據。",
        }
        if code in attribution_blockers:
            _raise(TypedError(ErrorCategory.DOMAIN_BLOCKED, code, attribution_blockers[code], correlation,
                              domain_blockers=(code,)))
        if code in {
            "historical_client_payment_terms_missing",
            "historical_payroll_rate_policy_missing",
        }:
            _raise(
                TypedError(
                    ErrorCategory.DOMAIN_BLOCKED,
                    code,
                    "歷史服務帳務缺少正式計價前置資料。",
                    correlation,
                    domain_blockers=(code,),
                )
            )
        status = 404 if code == "historical_order_not_found" else 422
        category = ErrorCategory.NOT_FOUND if status == 404 else ErrorCategory.VALIDATION
        _raise(TypedError(category, code, "歷史服務帳務資料未通過驗證。", correlation))
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={"error": {"category": "internal", "code": "transaction_failed", "message": "歷史服務帳務交易失敗。", "correlation_id": correlation.value}},
        ) from error


def _raise(error):
    status = {
        ErrorCategory.VALIDATION: 422,
        ErrorCategory.FORBIDDEN: 403,
        ErrorCategory.NOT_FOUND: 404,
        ErrorCategory.DOMAIN_BLOCKED: 409,
        ErrorCategory.CONFLICT: 409,
        ErrorCategory.IDEMPOTENCY_MISMATCH: 409,
        ErrorCategory.UNAVAILABLE: 503,
        ErrorCategory.INTERNAL: 500,
    }[error.category]
    raise HTTPException(status_code=status, detail={"error": _typed_payload(error)})


def _typed_payload(error):
    return {
        "category": error.category.value,
        "code": error.code,
        "message": error.message,
        "field_errors": [],
        "domain_blockers": list(error.domain_blockers),
        "retryable": error.retryable,
        "correlation_id": error.correlation_id.value,
        "current_version": None if error.current_version is None else error.current_version.value,
    }


__all__ = ["router"]
