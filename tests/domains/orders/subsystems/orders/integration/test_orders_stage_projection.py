"""
File: test_orders_stage_projection.py
Description: 驗證 Orders 七階段投影的 owner lineage、partial availability、游標及 bounded SQL。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from api.schemas.orders_core_stage_projection import OrderCoreStageTimelinePageView
from domains.orders.lifecycle import OrderLifecycleScope, OrderLifecycleStatus
from infrastructure.mysql.historical_orders_stage_projection_repository import (
    MySqlHistoricalAwareOrdersStageProjectionRepository,
)
from infrastructure.mysql.orders_stage_projection_repository import MySqlOrdersStageProjectionRepository, _PAGE_SQL
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from subsystems.orders.core_stage_filter_query import CoreStageProjectionFilterQuery, query_core_stage_page
from subsystems.orders.stage_projection_query import OrderStageProjectionContractError, OrderStageProjectionQueryService, StageProjectionQuery, _current_step


NOW = datetime(2026, 8, 21, 8, 0, 0)
BUSINESS_CLOCK = FixedBusinessClock(datetime(2026, 8, 21, 18, 0, tzinfo=TAIPEI_TIME_ZONE))


def test_established_order_stays_on_step_nine_after_dates_are_confirmed() -> None:
    completed_steps = tuple(SimpleNamespace(ordinal=index, status="completed") for index in range(1, 12))

    assert _current_step(OrderLifecycleStatus.ESTABLISHED, completed_steps, None) == 9
    assert _current_step(OrderLifecycleStatus.IN_SERVICE, completed_steps, None) == 11


def test_service_completion_projection_reads_the_canonical_orders_receipt() -> None:
    assert "o.status AS lifecycle_status" in _PAGE_SQL
    assert "scheduling_service_before_replacement_successors" in _PAGE_SQL
    assert "replacement.replacement_generation_id = scheduling.effective_generation_id" in _PAGE_SQL
    assert "GROUP BY case_no" in _PAGE_SQL
    assert "replacement_current.id>=replacement.replacement_generation_id" in _PAGE_SQL
    assert "FROM order_auto_completion_apply_receipts" in _PAGE_SQL
    assert "orders-auto-completion-receipt:" in _PAGE_SQL
    assert "'orders_historical_restart_arrangement'" in _PAGE_SQL
    assert "service_lock.client_settlement_fingerprint AS service_completion_identity" not in _PAGE_SQL


def test_historical_binding_projection_is_scoped_to_the_current_effective_generation() -> None:
    assert "receipt.resulting_generation_id = aggregate.effective_generation_id" in _PAGE_SQL
    assert "'orders_historical_precision_restart'" in _PAGE_SQL
    assert "'historical_restart_service_dates'" in _PAGE_SQL
    assert "WHERE trigger_event = 'orders_historical_precision_restart'" not in _PAGE_SQL


def test_staff_settlement_reads_staff_payables_projection_not_obligation_status() -> None:
    assert "LEFT JOIN staff_payable_projections projection" in _PAGE_SQL
    assert "COALESCE(projection.status, 'payable') <> 'completed'" in _PAGE_SQL


def _row(case_no: str = "CASE-001") -> dict[str, object]:
    return {
        "case_no": case_no,
        "lifecycle_status": OrderLifecycleStatus.DISCUSSION.value,
        "replacement_resume_step": None,
        "order_version": 7,
        "order_updated_at": NOW,
        "import_receipt_id": 1,
        "import_created_at": NOW,
        "bootstrap_event_id": None,
        "bootstrap_created_at": None,
        "imported_terms_complete": 1,
        "intake_start_date_missing": 0,
        "intake_service_days_missing": 0,
        "intake_service_time_missing": 0,
        "intake_floor_fee_missing": 0,
        "historical_binding_receipt_id": None,
        "historical_binding_at": None,
        "historical_bound_staff_count": 0,
        "terms_event_id": 2,
        "terms_version": 2,
        "terms_created_at": NOW,
        "candidate_pool_id": 1,
        "candidate_pool_created_at": NOW,
        "candidate_pool_candidate_count": 1,
        "candidate_pool_contacted_count": 1,
        "candidate_pool_contacted_at": NOW,
        "candidate_pool_replied_count": 1,
        "candidate_pool_willing_count": 1,
        "candidate_pool_replied_at": NOW,
        "matching_plan_id": 3,
        "matching_plan_version": 1,
        "matching_plan_status": "accepted",
        "matching_created_at": NOW,
        "matching_customer_decision": "accepted",
        "matching_customer_decision_at": NOW,
        "matching_unwilling_count": 0,
        "waiting_deposit_lock_id": None,
        "waiting_deposit_lock_created_at": None,
        "willingness_contact_attempt_count": 2,
        "willingness_count": 2,
        "willingness_replied_count": 2,
        "willingness_accepted_count": 1,
        "willingness_contacted_at": NOW,
        "willingness_replied_at": NOW,
        "resume_attempt_count": 1,
        "resume_sent_count": 1,
        "resume_sent_at": NOW,
        "matching_segment_count": 1,
        "staff_contract_document_count": 1,
        "staff_contract_sent_count": 1,
        "staff_contract_sent_at": NOW,
        "staff_contract_signed_count": 1,
        "staff_contract_signed_at": NOW,
        "client_contract_sent_count": 1,
        "client_contract_sent_at": NOW,
        "client_contract_signed_count": 1,
        "client_contract_signed_at": NOW,
        "external_signing_session_id": "ces_" + "1" * 32,
        "external_signing_status_version": 2,
        "external_signing_handoff_at": NOW,
        "final_contract_document_id": "cfd_" + "2" * 32,
        "final_contract_completed_at": NOW,
        "contract_event_id": 4,
        "contract_created_at": NOW,
        "finance_version": 5,
        "deposit_obligation_count": 1,
        "deposit_open_count": 0,
        "deposit_updated_at": NOW,
        "deposit_gate_override_active": False,
        "deposit_gate_override_at": None,
        "confirmed_version_id": 6,
        "confirmed_version": 2,
        "confirmed_at": NOW,
        "scheduling_version": 8,
        "assignment_count": 2,
        "assignment_active_count": 0,
        "assignment_completed_count": 2,
        "assignment_updated_at": NOW,
        "assignment_first_service_date": date(2026, 8, 1),
        "assignment_last_service_date": date(2026, 8, 20),
        "service_start_seconds": 9 * 60 * 60,
        "service_end_seconds": 17 * 60 * 60,
        "service_end_day_offset": 0,
        "service_completion_identity": "a" * 64,
        "service_completed_at": NOW,
        "client_obligation_count": 2,
        "client_open_count": 0,
        "client_open_refund_count": 0,
        "client_updated_at": NOW,
        "staff_obligation_count": 2,
        "staff_open_count": 0,
        "staff_payables_version": 9,
        "staff_updated_at": NOW,
    }


class _Repository:
    def __init__(self, rows: tuple[dict[str, object], ...]) -> None:
        self.rows = rows

    def fetch_page(
        self, *, after_case_no: str | None, page_size: int,
        lifecycle_scope: OrderLifecycleScope,
        case_nos: tuple[str, ...] | None = None,
        lifecycle_statuses: frozenset[OrderLifecycleStatus] | None = None,
    ):
        del after_case_no, page_size, lifecycle_scope
        return tuple(
            row for row in self.rows
            if (case_nos is None or row["case_no"] in case_nos)
            and (lifecycle_statuses is None or row["lifecycle_status"] in lifecycle_statuses)
        )


def test_workbench_excludes_irrelevant_rows_before_the_operational_projection() -> None:
    service = OrderStageProjectionQueryService(_Repository((
        _row("CASE-ACTIVE"),
        {"case_no": "CASE-CANCELLED", "lifecycle_status": OrderLifecycleStatus.CANCELLED.value},
    )), BUSINESS_CLOCK)

    active = query_core_stage_page(
        service, CoreStageProjectionFilterQuery(50, workbench_scope="in_progress")
    )
    assert tuple(item.case_no for item in active.items) == ("CASE-ACTIVE",)
    with pytest.raises(OrderStageProjectionContractError, match="row fields are not canonical"):
        query_core_stage_page(service, CoreStageProjectionFilterQuery(50, workbench_scope="cancelled"))


@pytest.mark.parametrize("client_open,staff_open,expected_scope", [
    (1, 1, "in_progress"),
    (0, 1, "in_progress"),
    (1, 0, "in_progress"),
    (0, 0, "completed"),
])
def test_established_unserved_routing_uses_both_settlement_owners(client_open, staff_open, expected_scope) -> None:
    row = _row()
    row.update(
        lifecycle_status=OrderLifecycleStatus.ESTABLISHED_UNSERVED.value,
        service_completion_identity="superseded-service-completion",
        client_obligation_count=client_open,
        client_open_count=client_open,
        staff_obligation_count=staff_open,
        staff_open_count=staff_open,
    )
    service = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK)
    for scope in ("in_progress", "completed", "cancelled"):
        page = query_core_stage_page(service, CoreStageProjectionFilterQuery(page_size=50, workbench_scope=scope))
        if scope != expected_scope:
            assert page.items == ()
            continue
        item, = page.items
        assert OrderCoreStageTimelinePageView.model_validate(page, from_attributes=True).items[0].lifecycle_status == "成立後未服務"
        assert item.lifecycle_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED
        assert item.current_core_stage_code is None
        assert item.core_stages[9].available_read_actions == ()
        completion, client, staff = item.core_stages[10:]
        assert completion.status == "unavailable"
        assert client.status == ("blocked" if client_open else "completed")
        assert staff.status == ("blocked" if staff_open else "completed")


def test_projection_keeps_seven_stages_eleven_steps_and_three_settlement_owners() -> None:
    page = OrderStageProjectionQueryService(_Repository((_row(),)), BUSINESS_CLOCK).query(StageProjectionQuery(50))
    item = page.items[0]
    assert len(item.stages) == 7
    assert len(item.sop_steps) == 11
    assert [part.code for part in item.stages[-1].settlement] == ["service_completion", "client_settlement", "staff_payout"]
    assert item.stages[-1].status == "completed"
    assert item.current_stage_code == "settlement_payout"
    assert [step.status for step in item.sop_steps] == ["completed"] * 11
    assert page.stage_counts["settlement_payout"] == 1


def test_date_only_service_period_remains_available_until_last_service_day_ends() -> None:
    row = _row()
    row.update(
        assignment_first_service_date=date(2026, 8, 20),
        assignment_last_service_date=date(2026, 8, 21),
        service_start_seconds=None,
        service_end_seconds=None,
        service_end_day_offset=None,
    )

    item = OrderStageProjectionQueryService(
        _Repository((row,)), BUSINESS_CLOCK
    ).query(StageProjectionQuery(50)).items[0]

    assert item.stages[5].status == "in_progress"


def test_missing_owner_fact_is_local_unavailable_and_never_copies_prior_stage() -> None:
    row = _row()
    row.update({"confirmed_version_id": None, "confirmed_version": None, "confirmed_at": None, "client_obligation_count": 0, "client_updated_at": None})
    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(StageProjectionQuery(50)).items[0]
    assert item.stages[4].status == "unavailable"
    assert item.stages[6].status == "in_progress"
    assert item.stages[6].settlement[1].status == "unavailable"
    assert item.stages[3].status == "completed"


def test_terms_changed_after_contract_requires_explicit_contract_reconfirmation() -> None:
    row = _row("TERMS-CHANGED-AFTER-CONTRACT")
    row["contract_created_at"] = datetime(2026, 8, 21, 7, 59)
    row["terms_created_at"] = datetime(2026, 8, 21, 8, 1)

    item = OrderStageProjectionQueryService(
        _Repository((row,)), BUSINESS_CLOCK
    ).query(StageProjectionQuery(50)).items[0]

    contract_stage = item.stages[3]
    assert contract_stage.status == "blocked"
    assert tuple(blocker.code for blocker in contract_stage.blockers) == (
        "contract_terms_changed_reconfirmation_required",
    )


def test_imported_complete_terms_finish_step_one_without_a_terms_change_event() -> None:
    row = _row("HCM-IMPORTED-STEP3")
    row.update({"terms_event_id": None, "terms_version": None, "terms_created_at": None})

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.sop_steps[0].status == "completed"
    assert item.sop_steps[2].status == "completed"


def test_architecture_bootstrap_is_a_canonical_intake_lineage() -> None:
    row = _row("BOOTSTRAPPED-STEP1")
    row.update({
        "import_receipt_id": None,
        "import_created_at": None,
        "bootstrap_event_id": 30,
        "bootstrap_created_at": NOW,
        "terms_event_id": None,
        "terms_version": None,
        "terms_created_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[0].status == "completed"
    assert item.sop_steps[0].status == "completed"


def test_matching_pool_step_completes_from_candidate_pool_fact_before_customer_acceptance() -> None:
    row = _row("MATCHING-POOL-COMPLETED")
    row["matching_plan_status"] = "proposed"
    row["matching_customer_decision"] = "pending"
    row["willingness_count"] = 1
    row["willingness_replied_count"] = 1
    row["willingness_accepted_count"] = 1

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "in_progress"
    assert item.sop_steps[1].status == "completed"
    assert item.sop_steps[2].status == "completed"
    assert item.sop_steps[3].status == "completed"


def test_customer_decision_event_completes_matching_and_review_without_mutating_plan_status() -> None:
    row = _row("MATCHING-CUSTOMER-DECISION")
    row["matching_plan_status"] = "proposed"
    row["matching_customer_decision"] = "accepted"
    row["resume_sent_count"] = 0
    row["resume_sent_at"] = None

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "completed"
    assert item.stages[2].status == "completed"
    assert item.sop_steps[4].status == "completed"
    assert item.sop_steps[2].label == "發送訂單資訊詢問月嫂意願（LINE 或人工確認）"


def test_historical_restart_binding_satisfies_candidate_and_recommendation_steps() -> None:
    row = _row("HISTORICAL-RESTART-BOUND")
    row.update({
        "historical_binding_receipt_id": 41,
        "historical_binding_at": NOW,
        "historical_bound_staff_count": 1,
        "candidate_pool_id": None,
        "candidate_pool_created_at": None,
        "candidate_pool_candidate_count": 0,
        "candidate_pool_contacted_count": 0,
        "candidate_pool_contacted_at": None,
        "candidate_pool_replied_count": 0,
        "candidate_pool_willing_count": 0,
        "candidate_pool_replied_at": None,
        "matching_plan_id": None,
        "matching_plan_version": None,
        "matching_plan_status": None,
        "matching_created_at": None,
        "matching_customer_decision": None,
        "matching_customer_decision_at": None,
        "willingness_contact_attempt_count": 0,
        "willingness_count": 0,
        "willingness_replied_count": 0,
        "willingness_accepted_count": 0,
        "willingness_contacted_at": None,
        "willingness_replied_at": None,
        "resume_attempt_count": 0,
        "resume_sent_count": 0,
        "resume_sent_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "completed"
    assert item.stages[2].status == "completed"
    assert [step.status for step in item.sop_steps[1:5]] == ["completed"] * 4
    assert item.sop_steps[1].occurred_at == NOW


def test_stale_historical_binding_does_not_skip_fresh_matching_after_reopen() -> None:
    row = _row("HISTORICAL-REOPEN-FRESH-MATCHING")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.ESTABLISHED.value,
        "replacement_resume_step": "step_2",
        "historical_binding_receipt_id": None,
        "historical_binding_at": None,
        "historical_bound_staff_count": 1,
        "candidate_pool_id": None,
        "candidate_pool_created_at": None,
        "candidate_pool_candidate_count": 0,
        "candidate_pool_contacted_count": 0,
        "candidate_pool_contacted_at": None,
        "candidate_pool_replied_count": 0,
        "candidate_pool_willing_count": 0,
        "candidate_pool_replied_at": None,
        "matching_plan_id": None,
        "matching_plan_version": None,
        "matching_plan_status": None,
        "matching_created_at": None,
        "matching_customer_decision": None,
        "matching_customer_decision_at": None,
        "willingness_contact_attempt_count": 0,
        "willingness_count": 0,
        "willingness_replied_count": 0,
        "willingness_accepted_count": 0,
        "willingness_contacted_at": None,
        "willingness_replied_at": None,
        "resume_attempt_count": 0,
        "resume_sent_count": 0,
        "resume_sent_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.current_step_ordinal == 2
    assert [step.status for step in item.sop_steps[1:5]] != ["completed"] * 4


def test_accepted_plan_completes_client_review_without_resume_delivery() -> None:
    row = _row("MATCHING-ACCEPTED-PLAN")
    row.update({
        "matching_plan_status": "accepted",
        "matching_customer_decision": None,
        "resume_sent_count": 0,
        "resume_sent_at": None,
        "staff_contract_document_count": 0,
        "staff_contract_sent_count": 0,
        "staff_contract_signed_count": 0,
        "external_signing_session_id": None,
        "external_signing_status_version": None,
        "external_signing_handoff_at": None,
        "final_contract_document_id": None,
        "final_contract_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[2].status == "completed"
    assert item.sop_steps[4].status == "completed"
    assert item.sop_steps[5].status == "not_started"
    assert item.current_step_ordinal == 6


def test_customer_decline_keeps_the_case_queryable_at_the_recommendation_repair_step():
    from subsystems.orders.core_stage_projection_query import project_core_stage_timeline
    row = _row('CUSTOMER-DECLINED')
    row.update(matching_plan_status='proposed', matching_customer_decision='declined',
               waiting_deposit_lock_id=None)
    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]
    assert item.stages[2].status == 'blocked'
    assert item.sop_steps[4].status == 'blocked'
    assert '客戶已拒絕' in item.stages[2].blockers[0].message
    assert '更換月嫂' in item.stages[2].blockers[0].message
    core = project_core_stage_timeline(item)
    assert core.current_core_stage_code == 'formal_recommendation'
    assert core.core_stages[4].blockers[0].code == 'recommendation_customer_declined'


def test_contact_requested_is_a_valid_owner_decision_for_stage_query():
    row = _row('CUSTOMER-CONTACT-REQUESTED')
    row.update(matching_plan_status='proposed', matching_customer_decision='contact_requested')
    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]
    assert item.stages[2].status == 'in_progress'


def test_active_waiting_deposit_lock_directly_advances_to_contract_documents() -> None:
    row = _row("ACTIVE-WAITING-DEPOSIT-LOCK")
    row.update({
        "waiting_deposit_lock_id": 7,
        "waiting_deposit_lock_created_at": NOW,
        "matching_plan_status": "proposed",
        "matching_customer_decision": "pending",
        "matching_customer_decision_at": None,
        "resume_sent_count": 0,
        "resume_sent_at": None,
        "staff_contract_document_count": 0,
        "staff_contract_sent_count": 0,
        "staff_contract_signed_count": 0,
        "client_contract_sent_count": 0,
        "client_contract_signed_count": 0,
        "external_signing_session_id": None,
        "external_signing_status_version": None,
        "external_signing_handoff_at": None,
        "final_contract_document_id": None,
        "final_contract_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "completed"
    assert item.stages[2].status == "completed"
    assert item.stages[2].source.identity == "caregiver-availability-lock:7"
    assert item.sop_steps[4].status == "completed"
    assert item.current_stage_code == "contract_deposit"
    assert item.current_step_ordinal == 6


def test_candidate_pool_steps_do_not_require_a_formal_matching_plan() -> None:
    row = _row("CANDIDATE-POOL-BEFORE-PLAN")
    row.update({
        "matching_plan_id": None,
        "matching_plan_version": None,
        "matching_plan_status": None,
        "matching_created_at": None,
        "candidate_pool_id": 31,
        "candidate_pool_candidate_count": 2,
        "candidate_pool_contacted_count": 2,
        "candidate_pool_contacted_at": NOW,
        "candidate_pool_replied_count": 2,
        "candidate_pool_replied_at": NOW,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "in_progress"
    assert item.stages[1].source.identity == "candidate-contact-pool:31"
    assert [step.status for step in item.sop_steps[1:4]] == ["completed"] * 3


def test_line_delivery_step_never_completes_without_contact_timestamp_or_willing_reply() -> None:
    row = _row("LINE-DELIVERY-TIMESTAMP-MISSING")
    row.update({
        "candidate_pool_willing_count": 0,
        "matching_segment_count": 1,
        "willingness_count": 1,
        "willingness_replied_count": 1,
        "willingness_accepted_count": 1,
        "willingness_contacted_at": None,
        "candidate_pool_contacted_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.sop_steps[2].status == "in_progress"
    assert item.sop_steps[2].occurred_at is None


@pytest.mark.parametrize('fields,labels', [
    (('intake_start_date_missing',), '服務開始日'),
    (('intake_service_days_missing',), '服務天數'),
    (('intake_service_time_missing',), '服務時間'),
    (('intake_floor_fee_missing',), '樓層加給'),
    (('intake_start_date_missing','intake_service_days_missing'), '服務開始日、服務天數'),
])
def test_imported_terms_missing_any_required_root_fact_keep_step_one_in_progress(fields, labels) -> None:
    row = _row("HCM-INCOMPLETE-TERMS")
    row.update({
        "imported_terms_complete": 0,
        "terms_event_id": None,
        "terms_version": None,
        "terms_created_at": None,
    })
    row.update({field: 1 for field in fields})

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.sop_steps[0].status == "in_progress"
    assert item.sop_steps[0].blockers[0].message == f"缺少欄位：{labels}。"


def test_preassignment_confirmed_dates_are_not_mislabeled_as_actual_start() -> None:
    """事前精算可先確認日期，但不代表已建立正式指派或開始服務。"""
    row = _row("PREASSIGNMENT-DATES")
    row.update({
        "assignment_count": 0,
        "assignment_active_count": 0,
        "assignment_completed_count": 0,
        "assignment_updated_at": None,
        "assignment_first_service_date": None,
        "assignment_last_service_date": None,
        "scheduling_version": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.sop_steps[8].status == "completed"
    assert item.sop_steps[8].label == "協調服務日期與排班"
    assert item.sop_steps[9].status == "unavailable"


def test_cancelled_order_has_no_active_stage_or_current_step() -> None:
    row = _row("CANCELLED-001")
    row["lifecycle_status"] = OrderLifecycleStatus.CANCELLED.value

    page = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    )
    item = page.items[0]

    assert item.lifecycle_status is OrderLifecycleStatus.CANCELLED
    assert item.current_stage_code is None
    assert item.current_step_ordinal is None
    assert sum(page.stage_counts.values()) == 0


def test_in_service_lifecycle_cannot_be_dragged_back_by_intake_gap() -> None:
    row = _row("IN-SERVICE-WITH-OLD-GAP")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.IN_SERVICE.value,
        "imported_terms_complete": 0,
        "intake_start_date_missing": 1,
        "terms_event_id": None,
        "terms_version": None,
        "terms_created_at": None,
        "assignment_last_service_date": date(2026, 8, 30),
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[0].status == "in_progress"
    assert item.stages[5].status == "in_progress"
    assert item.current_stage_code == "active_service"
    assert item.current_step_ordinal == 10


def test_active_service_owner_fact_does_not_advance_an_established_lifecycle() -> None:
    row = _row("ACTIVE-SERVICE-STALE-LIFECYCLE")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.ESTABLISHED.value,
        "assignment_last_service_date": date(2026, 8, 30),
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[5].status == "in_progress"
    assert item.current_stage_code == "date_confirmation"
    assert item.current_step_ordinal == 9


def test_established_order_ignores_old_matching_gap_without_replacement_lineage() -> None:
    row = _row("ESTABLISHED-WITH-OLD-MATCHING-GAP")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.ESTABLISHED.value,
        "matching_plan_id": None,
        "matching_plan_version": None,
        "matching_plan_status": None,
        "matching_created_at": None,
        "candidate_pool_id": None,
        "candidate_pool_created_at": None,
        "candidate_pool_candidate_count": 0,
        "candidate_pool_contacted_count": 0,
        "candidate_pool_contacted_at": None,
        "candidate_pool_replied_count": 0,
        "candidate_pool_willing_count": 0,
        "candidate_pool_replied_at": None,
        "assignment_count": 0,
        "assignment_updated_at": None,
        "assignment_first_service_date": None,
        "assignment_last_service_date": None,
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[1].status == "unavailable"
    assert item.current_step_ordinal >= 6
    assert item.current_stage_code != "matching_willingness"


def test_service_before_replacement_resume_step_is_the_only_established_reentry() -> None:
    row = _row("ESTABLISHED-REPLACEMENT")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.ESTABLISHED.value,
        "replacement_resume_step": "step_3",
        "candidate_pool_contacted_count": 0,
        "candidate_pool_replied_count": 0,
        "candidate_pool_willing_count": 0,
        "candidate_pool_contacted_at": None,
        "assignment_count": 0,
        "assignment_updated_at": None,
        "assignment_first_service_date": None,
        "assignment_last_service_date": None,
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.current_stage_code == "matching_willingness"
    assert item.current_step_ordinal == 3


def test_historical_service_completion_stays_in_settlement_despite_old_gaps() -> None:
    row = _row("HISTORICAL-COMPLETED-WITH-OLD-GAP")
    row.update({
        "lifecycle_status": OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value,
        "imported_terms_complete": 0,
        "intake_start_date_missing": 1,
        "terms_event_id": None,
        "terms_version": None,
        "terms_created_at": None,
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[0].status == "in_progress"
    assert item.current_stage_code == "settlement_payout"
    assert item.current_step_ordinal == 11


def test_rootless_historical_order_is_isolated_without_guessing_a_business_stage() -> None:
    row = _row("LEGACY-ROOTLESS-001")
    for field in (
        "import_receipt_id", "import_created_at", "terms_event_id", "terms_version",
        "terms_created_at", "candidate_pool_id", "candidate_pool_created_at",
        "candidate_pool_contacted_at", "candidate_pool_replied_at", "matching_plan_id", "matching_plan_version",
        "matching_plan_status", "matching_created_at", "matching_customer_decision",
        "matching_customer_decision_at", "willingness_contacted_at",
        "waiting_deposit_lock_id", "waiting_deposit_lock_created_at",
        "willingness_replied_at", "resume_sent_at", "staff_contract_sent_at",
        "staff_contract_signed_at", "client_contract_sent_at", "client_contract_signed_at",
        "external_signing_session_id", "external_signing_status_version", "external_signing_handoff_at",
        "final_contract_document_id", "final_contract_completed_at",
        "contract_event_id", "contract_created_at", "finance_version", "deposit_updated_at",
        "confirmed_version_id", "confirmed_version", "confirmed_at", "scheduling_version",
        "assignment_updated_at", "assignment_first_service_date", "assignment_last_service_date",
        "service_start_seconds", "service_end_seconds", "service_end_day_offset",
        "service_completion_identity", "service_completed_at", "client_updated_at",
        "staff_payables_version", "staff_updated_at",
    ):
        row[field] = None
    for field in (
        "willingness_contact_attempt_count", "willingness_count", "willingness_replied_count",
        "willingness_accepted_count", "candidate_pool_candidate_count", "candidate_pool_contacted_count",
        "candidate_pool_replied_count", "candidate_pool_willing_count", "resume_attempt_count", "resume_sent_count",
        "matching_segment_count", "staff_contract_document_count", "staff_contract_sent_count", "staff_contract_signed_count",
        "client_contract_sent_count", "client_contract_signed_count", "deposit_obligation_count",
        "deposit_open_count", "assignment_count", "assignment_active_count",
        "assignment_completed_count", "client_obligation_count", "client_open_count", "client_open_refund_count",
        "staff_obligation_count", "staff_open_count",
    ):
        row[field] = 0

    page = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    )
    item = page.items[0]

    assert {stage.status for stage in item.stages} == {"unavailable"}
    assert item.current_stage_code is None
    assert sum(page.stage_counts.values()) == 0


def test_mysql_aggregate_decimals_and_blocked_settlement_keep_typed_owner() -> None:
    row = _row()
    for field in (
        "willingness_contact_attempt_count",
        "willingness_count",
        "willingness_replied_count",
        "willingness_accepted_count",
        "resume_attempt_count",
        "resume_sent_count",
        "matching_segment_count",
        "staff_contract_sent_count",
        "staff_contract_signed_count",
        "client_contract_sent_count",
        "client_contract_signed_count",
        "deposit_obligation_count",
        "deposit_open_count",
        "assignment_count",
        "assignment_active_count",
        "assignment_completed_count",
        "client_obligation_count",
        "client_open_count",
        "client_open_refund_count",
        "staff_obligation_count",
        "staff_open_count",
    ):
        row[field] = Decimal(row[field])
    row["client_open_count"] = Decimal(1)
    row["staff_open_count"] = Decimal(1)

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[-1].status == "blocked"
    assert [(notice.code, notice.message) for notice in item.stages[-1].blockers] == [
        ("client_settlement_not_complete", "本案有客戶款項尚未結清"),
        ("staff_payout_not_complete", "本案有月嫂款項尚未結清，請核對應付明細"),
    ]


def test_service_stage_uses_official_service_completion_not_stale_assignment_status() -> None:
    row = _row()
    row.update({"assignment_active_count": 2, "assignment_completed_count": 0})

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[5].status == "completed"
    assert item.sop_steps[9].status == "completed"


def test_completed_service_advances_to_settlement_even_when_settlement_roots_are_unavailable() -> None:
    row = _row()
    row.update({
        "service_completion_identity": None,
        "service_completed_at": None,
        "client_obligation_count": 0,
        "client_updated_at": None,
        "staff_obligation_count": 0,
        "staff_updated_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[5].status == "completed"
    assert item.stages[6].status == "unavailable"
    assert item.current_stage_code == "settlement_payout"


def test_out_of_order_service_dates_do_not_skip_the_missing_matching_stage() -> None:
    row = _row("116990823")
    row.update({
        "matching_plan_id": None,
        "matching_plan_version": None,
        "matching_plan_status": None,
        "matching_created_at": None,
        "candidate_pool_id": None,
        "candidate_pool_created_at": None,
        "candidate_pool_candidate_count": 0,
        "candidate_pool_contacted_count": 0,
        "candidate_pool_contacted_at": None,
        "candidate_pool_replied_count": 0,
        "candidate_pool_willing_count": 0,
        "candidate_pool_replied_at": None,
        "willingness_contact_attempt_count": 0,
        "willingness_count": 0,
        "willingness_replied_count": 0,
        "willingness_accepted_count": 0,
        "willingness_contacted_at": None,
        "willingness_replied_at": None,
        "resume_attempt_count": 0,
        "resume_sent_count": 0,
        "resume_sent_at": None,
        "matching_segment_count": 0,
        "staff_contract_sent_count": 0,
        "staff_contract_document_count": 0,
        "staff_contract_sent_at": None,
        "staff_contract_signed_count": 0,
        "staff_contract_signed_at": None,
        "client_contract_sent_count": 0,
        "client_contract_sent_at": None,
        "client_contract_signed_count": 0,
        "client_contract_signed_at": None,
        "contract_event_id": None,
        "contract_created_at": None,
        "deposit_obligation_count": 0,
        "deposit_open_count": 0,
        "deposit_updated_at": None,
        "assignment_count": 0,
        "assignment_active_count": 0,
        "assignment_completed_count": 0,
        "assignment_updated_at": None,
        "assignment_first_service_date": None,
        "assignment_last_service_date": None,
        "service_completion_identity": None,
        "service_completed_at": None,
        "client_obligation_count": 0,
        "client_open_count": 0,
        "client_open_refund_count": 0,
        "client_updated_at": None,
        "staff_obligation_count": 0,
        "staff_open_count": 0,
        "staff_updated_at": None,
    })

    item = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0]

    assert item.stages[0].status == "completed"
    assert item.stages[1].status == "unavailable"
    assert item.stages[4].status == "completed"
    assert item.current_stage_code == "matching_willingness"


def test_page_order_validation_uses_mysql_case_insensitive_cursor_order() -> None:
    mysql_order = (_row("WP85-single-001"), _row("WP85-UI-001"))

    page = OrderStageProjectionQueryService(
        _Repository(mysql_order), BUSINESS_CLOCK
    ).query(StageProjectionQuery(50))

    assert tuple(item.case_no for item in page.items) == (
        "WP85-single-001",
        "WP85-UI-001",
    )
    with pytest.raises(OrderStageProjectionContractError, match="duplicate or unordered"):
        OrderStageProjectionQueryService(
            _Repository(tuple(reversed(mysql_order))), BUSINESS_CLOCK
        ).query(StageProjectionQuery(50))


def test_external_signing_steps_use_handoff_and_final_document_owner_facts() -> None:
    row = _row()
    row.update({
        "candidate_pool_willing_count": 0,
        "willingness_replied_count": 1,
        "matching_segment_count": 2,
        "candidate_pool_candidate_count": 2,
        "candidate_pool_contacted_count": 2,
        "candidate_pool_replied_count": 1,
        "resume_attempt_count": 0,
        "resume_sent_count": 0,
        "staff_contract_document_count": 0,
        "staff_contract_sent_count": 0,
        "staff_contract_sent_at": None,
        "staff_contract_signed_count": 0,
        "staff_contract_signed_at": None,
        "external_signing_session_id": None,
        "external_signing_status_version": None,
        "external_signing_handoff_at": None,
        "final_contract_document_id": None,
        "final_contract_completed_at": None,
    })

    steps = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0].sop_steps

    assert steps[2].status == "completed"
    assert steps[3].status == "in_progress"
    assert steps[4].status == "completed"
    assert steps[5].status == "not_started"
    assert steps[6].status == "not_started"
    assert steps[7].status == "unavailable"


def test_generated_contract_is_in_progress_until_external_handoff_is_recorded() -> None:
    row = _row()
    row.update({
        "staff_contract_signed_count": 0,
        "staff_contract_signed_at": None,
        "client_contract_signed_count": 0,
        "client_contract_signed_at": None,
        "contract_event_id": None,
        "contract_created_at": None,
        "external_signing_session_id": None,
        "external_signing_status_version": None,
        "external_signing_handoff_at": None,
        "final_contract_document_id": None,
        "final_contract_completed_at": None,
    })

    steps = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0].sop_steps

    assert steps[5].status == "in_progress"
    assert steps[6].status == "not_started"


@pytest.mark.parametrize("handoff_recorded", (False, True))
@pytest.mark.parametrize("deposit_open", (0, 1))
def test_final_pdf_completes_signing_without_individual_report_events(handoff_recorded: bool, deposit_open: int) -> None:
    row = _row()
    row.update({
        "staff_contract_sent_count": 0,
        "staff_contract_sent_at": None,
        "client_contract_sent_count": 0,
        "client_contract_sent_at": None,
        "staff_contract_signed_count": 0,
        "staff_contract_signed_at": None,
        "client_contract_signed_count": 0,
        "client_contract_signed_at": None,
        "external_signing_session_id": "ces_" + "1" * 32 if handoff_recorded else None,
        "external_signing_status_version": 2 if handoff_recorded else None,
        "external_signing_handoff_at": NOW if handoff_recorded else None,
        "deposit_open_count": deposit_open,
    })

    steps = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
        StageProjectionQuery(50)
    ).items[0].sop_steps

    assert steps[5].status == "completed"
    assert steps[5].label == "建立契約並送交外部簽署平台"
    assert steps[6].status == "completed"
    assert steps[6].label == "雙方完成外部簽署並回收最終 PDF"
    assert steps[7].status == ("blocked" if deposit_open else "completed")
    assert _current_step(OrderLifecycleStatus.DISCUSSION, steps, None) == (8 if deposit_open else 11)


@pytest.mark.parametrize(
    "updates",
    (
        {"matching_segment_count": 1, "staff_contract_signed_count": 2},
        {"matching_segment_count": 1, "staff_contract_document_count": 2},
        {"client_contract_signed_count": 2},
    ),
)
def test_contract_step_counts_still_fail_closed_when_manual_evidence_exceeds_scope(
    updates: dict[str, int],
) -> None:
    row = _row()
    row.update(updates)

    with pytest.raises(OrderStageProjectionContractError, match="SOP owner fact counts are inconsistent"):
        OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(
            StageProjectionQuery(50)
        )


@pytest.mark.parametrize("mutation", [lambda row: row.pop("finance_version"), lambda row: row.update({"order_version": -1})])
def test_repository_contract_fails_closed_on_shape_or_version_drift(mutation) -> None:
    row = _row()
    mutation(row)
    with pytest.raises(OrderStageProjectionContractError):
        OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK).query(StageProjectionQuery(50))


class _Cursor:
    def __init__(self) -> None:
        self.sql = ""
        self.params: tuple[object, ...] = ()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, params: tuple[object, ...]) -> None:
        self.sql = sql
        self.params = params

    def fetchall(self):
        return []


class _Connection:
    def __init__(self) -> None:
        self.last_cursor = _Cursor()

    def cursor(self):
        return self.last_cursor


def test_mysql_repository_uses_one_bounded_select_and_never_commits() -> None:
    connection = _Connection()
    rows = MySqlOrdersStageProjectionRepository(connection).fetch_page(after_case_no="CASE-009", page_size=50)
    assert rows == ()
    assert connection.last_cursor.params == (
        "CASE-009",
        "all",
        "訂單完成",
        "歷史訂單－帳務完成",
        51,
        51,
    )
    assert connection.last_cursor.sql.count("SELECT") >= 1
    assert "staff_schedule" in connection.last_cursor.sql
    assert "caregiver_candidate_contact_pools" in connection.last_cursor.sql
    assert "caregiver_candidate_contact_events" in connection.last_cursor.sql
    assert "service_start_time" in connection.last_cursor.sql
    assert "matching_notification_intents" in connection.last_cursor.sql
    assert "matching_response_events" in connection.last_cursor.sql
    assert "'manually_confirmed'" in connection.last_cursor.sql
    assert "COUNT(DISTINCT event.segment_id) = COUNT(DISTINCT segment.id)" in connection.last_cursor.sql
    assert "contract_signing_events" in connection.last_cursor.sql
    assert "signing.matching_plan_id = plan.id" in connection.last_cursor.sql
    assert "final_contract.external_signing_session_id = external_session.id" in connection.last_cursor.sql
    assert "GROUP BY document.case_no" not in connection.last_cursor.sql
    for required_terms_clause in (
        "o.start_date IS NOT NULL",
        "o.service_days > 0",
        "o.service_hours_per_day > 0",
        "o.floor_fee IS NOT NULL",
        "o.service_start_time IS NOT NULL",
        "o.service_end_time IS NOT NULL",
        "o.service_end_day_offset IN (0, 1)",
    ):
        assert required_terms_clause in connection.last_cursor.sql
    assert "AS imported_terms_complete" in connection.last_cursor.sql
    assert "FROM case_architecture_bootstrap_events" in connection.last_cursor.sql
    assert "LIMIT %s" in connection.last_cursor.sql
    assert not hasattr(connection, "commit")


def test_historical_projection_pages_exact_cases_and_statuses_before_fact_joins() -> None:
    connection = _Connection()
    repository = MySqlHistoricalAwareOrdersStageProjectionRepository(connection)

    repository.fetch_page(
        after_case_no="CASE-001",
        page_size=2,
        case_nos=("CASE-002", "CASE-003"),
        lifecycle_statuses=frozenset({OrderLifecycleStatus.COMPLETED}),
    )

    sql = connection.last_cursor.sql
    candidates, facts = sql.split("projection_plans AS", 1)
    assert "o.case_no IN (%s, %s)" in candidates
    assert "o.status IN (%s)" in candidates
    assert "ORDER BY o.case_no\n LIMIT %s" in candidates
    assert "FROM page_client_obligations co GROUP BY co.case_no" in facts
    assert "JOIN projection_plans plan ON plan.id = fact.plan_id" in facts
    assert connection.last_cursor.params == (
        "CASE-001", "all", "訂單完成", "歷史訂單－帳務完成",
        "CASE-002", "CASE-003", "訂單完成", 3, 3,
    )


def test_historical_unfinished_applies_its_limit_after_settlement_filters() -> None:
    connection = _Connection()
    repository = MySqlHistoricalAwareOrdersStageProjectionRepository(connection)

    repository.fetch_page(after_case_no=None, page_size=2, lifecycle_scope=OrderLifecycleScope.UNFINISHED)

    sql = connection.last_cursor.sql
    assert sql.count("LIMIT %s") == 1
    assert sql.index("OR COALESCE(staff_fact.staff_open_count, 0) > 0") < sql.index("LIMIT %s")
    assert connection.last_cursor.params == (
        "", "unfinished", "訂單完成", "歷史訂單－帳務完成", "訂單完成", 3,
    )


def test_in_service_without_completion_receipt_marks_completion_pending_not_missing() -> None:
    in_service_row = _row()
    in_service_row.update({
        "lifecycle_status": "服務中",
        "service_completion_identity": None,
        "service_completed_at": None,
    })
    completed_row = _row("CASE-COMPLETED-MISSING")
    completed_row.update({
        "lifecycle_status": "訂單完成",
        "service_completion_identity": None,
        "service_completed_at": None,
    })

    items = OrderStageProjectionQueryService(
        _Repository((in_service_row, completed_row)),
        BUSINESS_CLOCK,
    ).query(StageProjectionQuery(50)).items

    in_service_completion = items[0].stages[6].settlement[0]
    assert in_service_completion.status == "not_started"
    assert in_service_completion.availability_reason is None

    completed_missing = items[1].stages[6].settlement[0]
    assert completed_missing.status == "unavailable"
    assert completed_missing.availability_reason == "service_completion_projection_missing"


def test_desktop_only_uses_confirmed_staff_due_for_the_same_case() -> None:
    from inspect import signature

    from api.dependencies.orders_stage_projection import (
        get_desktop_orders_stage_projection_application,
        get_orders_stage_projection_application,
    )
    from api.routes.line_mobile_admin import order_statuses
    from api.routes.orders_core_stage_projection import get_order_core_stage_timelines

    assert signature(get_order_core_stage_timelines).parameters["application"].default.dependency is (
        get_desktop_orders_stage_projection_application
    )
    assert signature(order_statuses).parameters["application"].default.dependency is (
        get_orders_stage_projection_application
    )
    row = _row("SYNTH-DUE")
    row.update(client_open_count=0, staff_obligation_count=1, staff_open_count=1)
    seen = []
    line = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK)
    line_status = line.query(StageProjectionQuery(50)).items[0].stages[-1]
    assert line_status.settlement[-1].status == "blocked"
    assert "已逾期" not in line_status.blockers[-1].message
    for evidence, expected in (
        ("not_due", "in_progress"), ("overdue", "blocked"), ("review", "blocked"),
        ("not_scheduled", "blocked"), ("clear", "blocked"),
    ):
        def read(cases, today):
            seen.append((cases, today))
            return {"SYNTH-DUE": evidence}

        desktop = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK, read_staff_due=read)
        stage = desktop.query(StageProjectionQuery(50)).items[0].stages[-1]
        assert stage.settlement[-1].status == expected
        assert any("已逾期" in notice.message for notice in stage.blockers) is (evidence == "overdue")
    assert seen == [(("SYNTH-DUE",), BUSINESS_CLOCK.today())] * 5



def test_desktop_owner_read_uses_request_scoped_read_only_snapshot(monkeypatch):
    from api.dependencies import orders_stage_projection as dependency
    from contextlib import nullcontext
    from types import SimpleNamespace

    calls = []
    connection = SimpleNamespace(
        cursor=lambda: nullcontext(SimpleNamespace(execute=calls.append)),
        rollback=lambda: calls.append("rollback"),
        close=lambda: calls.append("close"),
    )
    monkeypatch.setattr(dependency, "get_connection", lambda: connection)
    def build(conn, *, desktop_staff_due=False):
        assert conn is connection and desktop_staff_due
        calls.append("build")
        return object()
    monkeypatch.setattr(dependency, "build_orders_stage_projection_application", build)
    view = dependency.get_desktop_orders_stage_projection_application()
    next(view)
    calls.append("read page and owner")
    view.close()
    assert calls == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        "build", "read page and owner", "rollback", "close",
    ]


def test_staff_payout_not_due_warnings_and_core_stage_routing():
    from infrastructure.mysql.staff_case_due_evidence_repository import StaffCaseDueSummary
    from subsystems.orders.core_stage_projection_query import project_core_stage_page

    base_row = _row("SYNTH-SCHEME1")
    base_row.update(lifecycle_status=OrderLifecycleStatus.COMPLETED.value, client_open_count=0, staff_obligation_count=1, staff_open_count=1)

    svc = OrderStageProjectionQueryService(
        _Repository((base_row,)),
        BUSINESS_CLOCK,
        read_staff_due=lambda cases, today: {
            "SYNTH-SCHEME1": StaffCaseDueSummary("not_due", subsidy_only_pending=True, earliest_due_date=date(2027, 1, 15)),
        },
    )
    core_page = project_core_stage_page(svc.query(StageProjectionQuery(50)))
    staff_core = next(s for s in core_page.items[0].core_stages if s.code == "staff_payout")
    assert staff_core.status == "in_progress"
    assert staff_core.substatus_code == "staff_settlement_in_progress"
    assert staff_core.blockers == ()
    assert [(w.code, w.message) for w in staff_core.warnings] == [
        ("staff_payout_subsidy_pending", "待補助款核銷（預計 2027-01-15）"),
    ]

    svc_no_date = OrderStageProjectionQueryService(
        _Repository((base_row,)),
        BUSINESS_CLOCK,
        read_staff_due=lambda cases, today: {
            "SYNTH-SCHEME1": StaffCaseDueSummary("not_due", subsidy_only_pending=True, earliest_due_date=None),
        },
    )
    staff_core_no_date = next(
        s for s in project_core_stage_page(svc_no_date.query(StageProjectionQuery(50))).items[0].core_stages
        if s.code == "staff_payout"
    )
    assert [(w.code, w.message) for w in staff_core_no_date.warnings] == [
        ("staff_payout_subsidy_pending", "待補助款核銷"),
    ]

    svc_client = OrderStageProjectionQueryService(
        _Repository((base_row,)),
        BUSINESS_CLOCK,
        read_staff_due=lambda cases, today: {
            "SYNTH-SCHEME1": StaffCaseDueSummary("not_due", subsidy_only_pending=False, earliest_due_date=date(2027, 1, 15)),
        },
    )
    staff_core_client = next(
        s for s in project_core_stage_page(svc_client.query(StageProjectionQuery(50))).items[0].core_stages
        if s.code == "staff_payout"
    )
    assert staff_core_client.status == "in_progress"
    assert staff_core_client.blockers == ()
    assert [(w.code, w.message) for w in staff_core_client.warnings] == [
        ("staff_payout_not_due", "月嫂款尚未到期（預計 2027-01-15）"),
    ]

    settled_row = _row("SYNTH-SCHEME2")
    settled_row.update(lifecycle_status=OrderLifecycleStatus.COMPLETED.value, client_open_count=0, staff_obligation_count=1, staff_open_count=0)
    svc_settled = OrderStageProjectionQueryService(_Repository((settled_row,)), BUSINESS_CLOCK)
    staff_core_settled = next(
        s for s in project_core_stage_page(svc_settled.query(StageProjectionQuery(50))).items[0].core_stages
        if s.code == "staff_payout"
    )
    assert staff_core_settled.status == "completed"
    assert staff_core_settled.blockers == ()
    assert staff_core_settled.warnings == ()

    svc_overdue = OrderStageProjectionQueryService(
        _Repository((base_row,)),
        BUSINESS_CLOCK,
        read_staff_due=lambda cases, today: {"SYNTH-SCHEME1": StaffCaseDueSummary("overdue")},
    )
    staff_core_overdue = next(
        s for s in project_core_stage_page(svc_overdue.query(StageProjectionQuery(50))).items[0].core_stages
        if s.code == "staff_payout"
    )
    assert staff_core_overdue.status == "blocked"
    assert staff_core_overdue.warnings == ()
    assert any("已逾期" in b.message for b in staff_core_overdue.blockers)

@pytest.mark.parametrize("open_count,refund_count,code,message,substatus", [
    (1, 1, "client_refund_pending", "本案有客戶退款待出款", "client_refund_pending"),
    (2, 1, "client_settlement_not_complete", "本案尚有客戶應收款與待退款未結清", "client_balance_open"),
    (1, 0, "client_settlement_not_complete", "本案有客戶款項尚未結清", "client_balance_open"),
])
def test_client_settlement_notice_projects_refund_receivable_and_mixed_counts(
    open_count, refund_count, code, message, substatus,
):
    row = _row("CASE-SYNTHETIC")
    row.update(lifecycle_status=OrderLifecycleStatus.COMPLETED.value,
               client_open_count=open_count, client_open_refund_count=refund_count)
    service = OrderStageProjectionQueryService(_Repository((row,)), BUSINESS_CLOCK)
    item = service.query(StageProjectionQuery(50)).items[0]
    settlement = item.stages[-1]
    assert settlement.settlement[1].status == "blocked"
    assert [(n.code, n.message) for n in settlement.blockers] == [(code, message)]
    page = query_core_stage_page(service, CoreStageProjectionFilterQuery(50, workbench_scope="in_progress", stage="client_settlement"))
    assert page.stage_counts["client_settlement"] == 1
    assert page.substatus_counts[substatus] == 1
    assert page.items[0].current_core_stage_ordinal == 12
    core = page.items[0].core_stages[11]
    assert core.substatus_code == substatus
    assert [(n.code, n.message) for n in core.blockers] == [(code, message)]
    filtered = query_core_stage_page(service, CoreStageProjectionFilterQuery(
        50, workbench_scope="in_progress", stage="client_settlement", substatus_code=substatus,
    ))
    assert [item.case_no for item in filtered.items] == ["CASE-SYNTHETIC"]
    assert OrderCoreStageTimelinePageView.model_validate(filtered, from_attributes=True).items[0].core_stages[11].substatus_code == substatus
