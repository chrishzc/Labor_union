"""Public typed API contract for official date correction."""

from datetime import date, datetime, timezone
from dataclasses import replace
from types import SimpleNamespace
import pytest
from fastapi import HTTPException

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from api.dependencies.admin_auth import require_system_admin
from api.dependencies.official_service_date_correction import (
    get_official_service_date_correction_workflow,
)
from api.routes.official_service_date_correction import (
    AttributionBatchApplyBody, AttributionBatchPreviewBody, AttributionApplyBody,
    AttributionPreviewBody, _call, router,
)
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.orders.official_service_date_correction_workflow import (
    AttributionDayMove,
    OfficialAssignmentDates,
    OfficialDateFacts,
    OfficialDateHistoryRecord,
    OfficialDateMonetaryImpactBlocked,
    OfficialServiceDateCorrectionWorkflow,
    ServiceAttributionChange,
    SubstituteRequestLink,
)


def test_repository_ignores_legacy_pay_marker_but_keeps_payroll_adjustment_blocker(monkeypatch):
    from unittest.mock import MagicMock
    from infrastructure.mysql import official_service_date_correction_repository as repository

    day = date(2026, 9, 19)
    monkeypatch.setattr(repository, "is_case_accounting_intervened", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(repository, "select_order", lambda *_args, **_kwargs: {
        "lifecycle_version": 1, "status": "訂單完成", "actual_start_date": day,
        "service_data_locked": True, "service_days": 1, "service_hours_per_day": 8,
    })
    monkeypatch.setattr(repository, "select_scheduling_aggregate", lambda *_args, **_kwargs: {
        "effective_generation_id": 11, "aggregate_version": 1,
    })
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [
        [{"id": 13, "staff_id": 7, "assignment_sequence": 1, "status": "completed",
          "floor_fee_allocated": 0, "staff_name": "月嫂"}],
        [{"assignment_id": 13, "staff_id": 7, "work_date": day,
          "is_work_day": True, "is_double_pay": True}],
    ]
    cursor.fetchone.side_effect = [
        {"generation_number": 1}, {"actual_end_date": day}, {"total": 1},
        {"total": 1}, {"total": 0}, None, None,
    ]

    facts = repository.MySqlOfficialServiceDateCorrectionRepository(connection).load("CASE-1")

    assert facts.monetary_blockers == ("payroll_adjustments",)
    statements = " ".join(call.args[0] for call in cursor.execute.call_args_list)
    assert "is_double_pay" not in statements
    assert "payroll_special_pay_events" not in statements


class _Workflow:
    def query(self, case_no):
        return OfficialDateFacts(
            case_no, 1, "訂單完成", date(2026, 9, 19), date(2026, 9, 20),
            True, 2, 8, 1, 11, 1,
            (OfficialAssignmentDates(13, 7, 1, "completed",
                                     (date(2026, 9, 19), date(2026, 9, 20)), "王月嫂"),),
        )

    def preview(self, *_args):
        raise ValueError("official_date_version_conflict")

    def apply(self, *_args, **_kwargs):
        raise RuntimeError("scheduling_version_conflict")


@pytest.mark.parametrize(("status", "rowcount", "error"), [
    ("訂單完成", 1, None),
    ("服務中", 1, "official_date_completed_assignment_required"),
    ("訂單完成", 0, "official_date_version_conflict"),
])
@pytest.mark.parametrize("frozen", [False, True])
def test_date_only_repository_requires_completed_order_and_projected_row(
    status, rowcount, error, frozen, monkeypatch,
):
    from unittest.mock import MagicMock, Mock
    import json
    from domains.scheduling.generation import AssignmentIdentityResolution
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from infrastructure.mysql import official_service_date_correction_repository as repository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.orders.official_service_date_correction_workflow import OfficialDateSelection, _candidate, _preview
    from subsystems.orders.terms_workflow import SchedulingReplacementCommand, SchedulingReplacementResult

    facts = replace(_Workflow().query("CASE-1"), accounting_frozen=frozen)
    corrected_end = date(2026, 9, 21)
    preview = _preview(facts, (OfficialDateSelection(13, (date(2026, 9, 19), corrected_end)),))
    candidate = _candidate(preview)
    command = SchedulingReplacementCommand(
        candidate, "orders_official_service_date_correction", facts.order_version,
        preview.fingerprint, preview.fingerprint, IdempotencyKey("date-change"),
        ActorContext("admin"), "confirm date correction", CorrelationId("date-change"),
    )
    result = SchedulingReplacementResult(
        12, 2, 21, 31, AssignmentIdentityResolution({candidate.assignments[0].candidate_key: 14}),
    )
    replace_generation = Mock(return_value=result)
    monkeypatch.setattr(repository, "persist_scheduling_replacement", replace_generation)
    monkeypatch.setattr(repository, "persist_actual_start_rate_snapshot_carry", Mock())
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {"status": status, "lifecycle_version": facts.order_version}
    cursor.rowcount = rowcount
    writer = repository.MySqlOfficialServiceDateCorrectionRepository(connection)

    if error:
        with pytest.raises(ValueError, match=error), MySqlUnitOfWork(connection):
            writer.replace_and_record(command, preview)
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
    else:
        with MySqlUnitOfWork(connection) as transaction:
            receipt = writer.replace_and_record(command, preview)
            transaction.commit()
        connection.commit.assert_called_once()
        assert receipt.order_version == 2
        assert receipt.effective_dates[0].service_dates[-1] == corrected_end
        reminder = ACCOUNTING_FREEZE_REMINDER if frozen else None
        assert receipt.accounting_freeze_reminder == reminder
        (event,) = [call.args[1] for call in cursor.execute.call_args_list
                    if call.args[0].startswith("INSERT INTO order_lifecycle_state_events ")]
        assert json.loads(event[-1]).get("accounting_freeze_reminder") == reminder

    order_updates = [call.args[1] for call in cursor.execute.call_args_list
                     if call.args[0].startswith("UPDATE orders ")]
    if status == "服務中":
        replace_generation.assert_not_called()
        assert order_updates == []
    else:
        replace_generation.assert_called_once_with(cursor, command)
        assert order_updates == [(date(2026, 9, 19), corrected_end, 2, "CASE-1", 1)]


def _client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: SimpleNamespace(username="admin")
    app.dependency_overrides[get_official_service_date_correction_workflow] = _Workflow
    return TestClient(app)


def test_batch_attribution_previews_and_commits_one_generation_for_four_staff(monkeypatch):
    from unittest.mock import MagicMock
    from subsystems.orders import official_service_date_correction_workflow as module
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts

    days = tuple(date(2026, 9, day) for day in range(14, 20))
    facts = replace(_Workflow().query("ISSUE-346"), service_days=6, actual_start_date=days[0],
                    actual_end_date=days[-1], assignments=tuple(
                        OfficialAssignmentDates(13 + i, 7 + i, i + 1, "completed", days[i * 2:i * 2 + 2])
                        for i in range(3)
                    ))
    payroll = SimpleNamespace(blockers=(), actions=(), fingerprint=fingerprint_payload({"payroll": 1}),
                              payroll=SimpleNamespace(assignments=()))
    monkeypatch.setattr(module, "build_payroll_handover_impact", lambda *_args, **_kwargs: payroll)
    monkeypatch.setattr(module, "_scope_attribution_payroll", lambda value, _affected: value)
    repository = MagicMock()
    terms = SimpleNamespace(
        payroll=PayrollTermsSourceFacts(facts.case_no, 0, (), (), date(2026, 10, 15)),
        order=SimpleNamespace(terms=None),
    )
    repository.load_attribution.return_value = facts, terms, (), (), module.AttributionFundingFacts()
    repository.replay_attribution.return_value = None
    unit_of_work = MagicMock()
    workflow = OfficialServiceDateCorrectionWorkflow(repository, unit_of_work)
    change = ServiceAttributionChange(0, 0, (), "confirmed", moves=(
        AttributionDayMove(13, 10, days[1], days[1]),
        AttributionDayMove(14, 10, days[3], days[3]),
    ))

    preview = workflow.preview_attribution(facts.case_no, change)
    assert {item.staff_id: item.service_dates for item in preview.scheduling.assignments} == {
        7: (days[0],), 8: (days[2],), 9: days[4:], 10: (days[1], days[3]),
    }
    repository.persist_attribution.assert_not_called()
    kwargs = dict(expected_order_version=1, expected_scheduling_version=1,
                  preview_fingerprint=preview.fingerprint.value, actor="admin",
                  reason="confirmed", idempotency_key="batch-1", correlation_id="correlation-1")
    with pytest.raises(ValueError, match="official_date_preview_stale"):
        workflow.apply_attribution(facts.case_no, replace(change, moves=change.moves[:1]), **kwargs)
    repository.persist_attribution.assert_not_called()
    receipt = workflow.apply_attribution(facts.case_no, change, **kwargs)
    repository.persist_attribution.assert_called_once()
    unit_of_work.return_value.__enter__.return_value.commit.assert_called_once()
    repository.replay_attribution.return_value = receipt
    assert workflow.apply_attribution(facts.case_no, change, **kwargs) == receipt
    repository.persist_attribution.assert_called_once()


@pytest.mark.parametrize("selected,replacement,expected_due", [
    (date(2026, 11, 30), date(2026, 12, 1), date(2027, 1, 15)),
    (date(2026, 11, 29), date(2026, 11, 28), date(2026, 12, 15)),
])
def test_attribution_preview_recalculates_staff_payment_due_date_from_new_service_end(
        monkeypatch, selected, replacement, expected_due):
    from unittest.mock import MagicMock
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from shared_kernel.money import MoneyNTD
    from subsystems.orders import official_service_date_correction_workflow as module
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts

    captured = {}
    payroll = SimpleNamespace(blockers=(), actions=(), fingerprint=fingerprint_payload({"payroll": 1}),
                              payroll=SimpleNamespace(assignments=()))

    def capture(payroll_facts, *_args, **_kwargs):
        captured["due_date"] = payroll_facts.staff_payment_due_date
        return payroll

    monkeypatch.setattr(module, "build_payroll_handover_impact", capture)
    monkeypatch.setattr(module, "_scope_attribution_payroll", lambda value, _affected: value)
    days = (date(2026, 11, 27), date(2026, 11, 29), date(2026, 11, 30))
    facts = replace(_Workflow().query("ISSUE-492"), service_days=3, actual_start_date=days[0],
                    actual_end_date=days[-1], assignments=(
                        OfficialAssignmentDates(13, 7, 1, "completed", days),))
    payroll_facts = PayrollTermsSourceFacts("ISSUE-492", 1, (), (), date(2026, 12, 15))
    terms = SimpleNamespace(
        payroll=payroll_facts,
        order=SimpleNamespace(terms=OrderTerms(days[0], 2, 8, MoneyNTD(0), ServiceTimeTerms(None, None, None))),
    )
    repository = MagicMock()
    repository.load_attribution.return_value = facts, terms, (), (), module.AttributionFundingFacts()
    workflow = OfficialServiceDateCorrectionWorkflow(repository, MagicMock())
    change = ServiceAttributionChange(13, 7, (selected,), "confirmed", replacement_dates=(replacement,))

    workflow.preview_attribution(facts.case_no, change)

    assert captured["due_date"] == expected_due


@pytest.mark.parametrize("selected,replacement,initial_double,enabled_holidays,expected_double", [
    ((date(2026, 11, 29),), (date(2026, 11, 26),), (), (date(2026, 11, 26),), (date(2026, 11, 26),)),
    ((date(2026, 11, 29),), (date(2026, 11, 26),), (date(2026, 11, 29),), (), ()),
    ((date(2026, 11, 29),), (date(2026, 11, 26),), (), (), ()),
])
def test_attribution_preview_determines_double_pay_from_enabled_holidays(
        monkeypatch, selected, replacement, initial_double, enabled_holidays, expected_double):
    from unittest.mock import MagicMock
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from shared_kernel.money import MoneyNTD
    from subsystems.orders import official_service_date_correction_workflow as module
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts

    payroll = SimpleNamespace(blockers=(), actions=(), fingerprint=fingerprint_payload({"payroll": 1}),
                              payroll=SimpleNamespace(assignments=()))
    monkeypatch.setattr(module, "build_payroll_handover_impact", lambda *_args, **_kwargs: payroll)
    monkeypatch.setattr(module, "_scope_attribution_payroll", lambda value, _affected: value)
    days = (date(2026, 11, 27), date(2026, 11, 29), date(2026, 11, 30))
    facts = replace(_Workflow().query("ISSUE-492"), service_days=3, actual_start_date=days[0],
                    actual_end_date=days[-1], assignments=(
                        OfficialAssignmentDates(13, 7, 1, "completed", days, double_pay_dates=initial_double),))
    payroll_facts = PayrollTermsSourceFacts("ISSUE-492", 1, (), (), date(2026, 12, 15),
                                            double_pay_dates=enabled_holidays)
    terms = SimpleNamespace(
        payroll=payroll_facts,
        order=SimpleNamespace(terms=OrderTerms(days[0], 2, 8, MoneyNTD(0), ServiceTimeTerms(None, None, None))),
    )
    repository = MagicMock()
    repository.load_attribution.return_value = facts, terms, (), (), module.AttributionFundingFacts()
    workflow = OfficialServiceDateCorrectionWorkflow(repository, MagicMock())
    change = ServiceAttributionChange(13, 7, selected, "confirmed", replacement_dates=replacement)

    preview = workflow.preview_attribution(facts.case_no, change)

    assert preview.scheduling.assignments[0].double_pay_dates == expected_double
    assert preview.accounting_freeze_reminder is None


def test_attribution_preview_sets_freeze_reminder_for_intervened_date_replacement(monkeypatch):
    from unittest.mock import MagicMock
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.money import MoneyNTD
    from subsystems.orders import official_service_date_correction_workflow as module
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts

    payroll = SimpleNamespace(blockers=(), actions=(), fingerprint=fingerprint_payload({"payroll": 1}),
                              payroll=SimpleNamespace(assignments=()), frozen_settlements=())
    monkeypatch.setattr(module, "build_payroll_handover_impact", lambda *_args, **_kwargs: payroll)
    monkeypatch.setattr(module, "_scope_attribution_payroll", lambda value, _affected: value)
    days = (date(2026, 11, 27), date(2026, 11, 29), date(2026, 11, 30))
    facts = replace(_Workflow().query("ISSUE-492"), service_days=3, actual_start_date=days[0],
                    actual_end_date=days[-1], assignments=(
                        OfficialAssignmentDates(13, 7, 1, "completed", days),))
    payroll_facts = PayrollTermsSourceFacts("ISSUE-492", 1, (), (), date(2026, 12, 15),
                                            double_pay_dates=(date(2026, 11, 26),))
    terms = SimpleNamespace(
        payroll=payroll_facts,
        order=SimpleNamespace(terms=OrderTerms(days[0], 2, 8, MoneyNTD(0), ServiceTimeTerms(None, None, None))),
        accounting_frozen=True,
    )
    repository = MagicMock()
    repository.load_attribution.return_value = facts, terms, (), (), module.AttributionFundingFacts(pending_event_id=9)
    workflow = OfficialServiceDateCorrectionWorkflow(repository, MagicMock())
    change = ServiceAttributionChange(13, 7, (days[1],), "confirmed", replacement_dates=(date(2026, 11, 26),))

    preview = workflow.preview_attribution(facts.case_no, change)

    assert preview.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    assert preview.scheduling.assignments[0].double_pay_dates == (date(2026, 11, 26),)
    assert preview.funding_review_staff == ()
    assert preview.manual_amounts == ()


@pytest.mark.parametrize("reason_kind", ["same_date_intervened", "manual_split"])
def test_attribution_preview_downgrades_manual_split_and_intervened_reassignment_without_funding_review(monkeypatch, reason_kind):
    from unittest.mock import MagicMock
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.money import MoneyNTD
    from subsystems.orders import official_service_date_correction_workflow as module
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts

    payroll = SimpleNamespace(blockers=(), actions=(), fingerprint=fingerprint_payload({"payroll": 1}),
                              payroll=SimpleNamespace(assignments=()), frozen_settlements=())
    monkeypatch.setattr(module, "build_payroll_handover_impact", lambda *_args, **_kwargs: payroll)
    monkeypatch.setattr(module, "_scope_attribution_payroll", lambda value, _affected: value)
    days = (date(2026, 11, 27), date(2026, 11, 28))
    facts = replace(_Workflow().query("ISSUE-492"), service_days=2, actual_start_date=days[0],
                    actual_end_date=days[-1], assignments=(
                        OfficialAssignmentDates(13, 7, 1, "completed", days),))
    payroll_facts = PayrollTermsSourceFacts("ISSUE-492", 1, (), (), date(2026, 12, 15))
    terms = SimpleNamespace(
        payroll=payroll_facts,
        order=SimpleNamespace(terms=OrderTerms(days[0], 2, 8, MoneyNTD(0), ServiceTimeTerms(None, None, None))),
        accounting_frozen=(reason_kind == "same_date_intervened"),
    )
    funding = module.AttributionFundingFacts(
        pending_event_id=9,
        sources=(module.AttributionFundingSource(
            identity="13:pay", staff_id=7, assignment_id=13,
            kind="client", amount=5000, settled=None, due_date=date(2026, 12, 15),
        ),)
        if reason_kind == "manual_split" else (),
    )
    repository = MagicMock()
    repository.load_attribution.return_value = facts, terms, (), (), funding
    workflow = OfficialServiceDateCorrectionWorkflow(repository, MagicMock())
    change = ServiceAttributionChange(13, 8, (days[1],), "confirmed")

    preview = workflow.preview_attribution(facts.case_no, change)

    assert preview.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    assert preview.funding_review_staff == ()
    assert preview.funding_review_roots == ()
    assert preview.manual_amounts == ()
    assert preview.funding == ()


def test_batch_request_contract_accepts_moves_and_rejects_mixed_request():
    body = {"scope": "served", "evidence": "confirmed", "moves": [
        {"source_assignment_id": 13, "staff_id": 8, "source_date": "2026-09-19",
         "replacement_date": "2026-09-19", "target_assignment_id": 14},
    ]}
    preview = TypeAdapter(AttributionPreviewBody | AttributionBatchPreviewBody)
    apply = TypeAdapter(AttributionApplyBody | AttributionBatchApplyBody)
    expected = (AttributionDayMove(13, 8, date(2026, 9, 19), date(2026, 9, 19), 14),)
    assert preview.validate_python(body).change().moves == expected
    assert apply.validate_python({**body, "reason": "confirmed", "expected_order_version": 1,
                                  "expected_scheduling_version": 1, "preview_fingerprint": "a" * 64}).change().moves == expected
    with pytest.raises(ValidationError):
        preview.validate_python({**body, "staff_id": 8})
    with pytest.raises(ValidationError):
        preview.validate_python({**body, "substitute_request_id": 41})
    linked = {**body, "scope": "upcoming", "substitute_request_id": 41, "expected_substitute_request_version": 3}
    assert preview.validate_python(linked).change().substitute == SubstituteRequestLink(41, 3)


@pytest.fixture
def linked_attribution_body():
    return {
        "scope": "upcoming", "evidence": "月嫂已同意當日代班",
        "substitute_request_id": 41, "expected_substitute_request_version": 3,
        "moves": [{"source_assignment_id": 13, "staff_id": 8, "source_date": "2026-11-18",
                   "replacement_date": "2026-11-18"}],
    }


def test_attribution_apply_accepts_empty_or_omitted_reason_and_keeps_length_limit():
    body = {"scope": "served", "evidence": "confirmed", "moves": [
        {"source_assignment_id": 13, "staff_id": 8, "source_date": "2026-09-19",
         "replacement_date": "2026-09-19", "target_assignment_id": 14},
    ]}
    apply = TypeAdapter(AttributionApplyBody | AttributionBatchApplyBody)
    common = {"expected_order_version": 1, "expected_scheduling_version": 1, "preview_fingerprint": "a" * 64}
    assert apply.validate_python({**body, **common}).reason == ""
    assert apply.validate_python({**body, "reason": "  ", **common}).reason == "  "
    assert apply.validate_python({**body, "reason": "已核對", **common}).reason == "已核對"
    with pytest.raises(ValidationError):
        apply.validate_python({**body, "reason": "x" * 501, **common})


def test_retired_linked_attribution_rejects_new_preview_and_apply(linked_attribution_body):
    from unittest.mock import MagicMock

    repository = MagicMock()
    repository.replay_attribution.return_value = None
    units = MagicMock()
    workflow = OfficialServiceDateCorrectionWorkflow(repository, units)
    client = _client()
    client.app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: workflow
    url = "/api/v1/orders/ISSUE-346/service-attribution"

    preview = client.post(f"{url}/preview", json=linked_attribution_body)
    assert not repository.mock_calls
    units.assert_not_called()

    apply = client.post(
        f"{url}/apply",
        headers={"Idempotency-Key": "new-linked-command", "X-Correlation-ID": "linked-attribution"},
        json={**linked_attribution_body, "reason": "臨時代班", "expected_order_version": 1,
              "expected_scheduling_version": 1, "preview_fingerprint": "a" * 64},
    )
    for response in (preview, apply):
        assert response.status_code == 410
        error = response.json()["detail"]["error"]
        assert error["code"] == "service_attribution_substitute_request_retired"
        assert "原案件的多月嫂排班" in error["message"]
    assert repository.replay_attribution.called
    assert set(call[0] for call in repository.mock_calls) == {"replay_attribution"}
    units.return_value.__enter__.return_value.commit.assert_not_called()


def test_retired_linked_attribution_replays_original_receipt_read_only(linked_attribution_body):
    from unittest.mock import MagicMock
    from infrastructure.mysql.official_service_date_correction_repository import (
        MySqlOfficialServiceDateCorrectionRepository,
    )

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    preview_fingerprint = "a" * 64
    command_fingerprint = fingerprint_payload({
        "case_no": "ISSUE-346", "scope": "upcoming", "substitute": (41, 3),
        "moves": ((13, "2026-11-18", 8, "2026-11-18", None),),
        "evidence": "月嫂已同意當日代班", "reason": "臨時代班", "actor": "admin",
        "order_version": 1, "scheduling_version": 1, "preview": preview_fingerprint,
    })
    receipt = {
        "command_family": "orders_service_attribution", "command_fingerprint": command_fingerprint.value,
        "preview_fingerprint": preview_fingerprint, "case_no": "ISSUE-346",
        "resulting_scheduling_version": 2, "resulting_generation_id": 12,
    }
    cursor.fetchone.side_effect = [receipt, {"expected_version": 1, "facts_snapshot": "{}"}, receipt]
    cursor.fetchall.return_value = [{"assignment_id": 14, "work_date": date(2026, 11, 18)}]
    units = MagicMock()
    workflow = OfficialServiceDateCorrectionWorkflow(MySqlOfficialServiceDateCorrectionRepository(connection), units)
    client = _client()
    client.app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: workflow
    headers = {"Idempotency-Key": "original-linked-command", "X-Correlation-ID": "linked-attribution"}
    body = {**linked_attribution_body, "reason": "臨時代班", "expected_order_version": 1,
            "expected_scheduling_version": 1, "preview_fingerprint": preview_fingerprint}

    response = client.post("/api/v1/orders/ISSUE-346/service-attribution/apply", headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()["data"] == {
        "case_no": "ISSUE-346", "order_version": 2, "scheduling_version": 2, "generation_id": 12,
        "effective_assignments": [{"assignment_id": 14, "service_dates": ["2026-11-18"]}],
        "preview_fingerprint": preview_fingerprint, "funding_review_pending": False,
    }

    wrong_case = client.post("/api/v1/orders/WRONG-CASE/service-attribution/apply", headers=headers, json=body)
    assert wrong_case.status_code == 409
    assert wrong_case.json()["detail"]["error"]["code"] == "official_date_idempotency_mismatch"
    assert cursor.execute.call_args_list[0].args[1] == (headers["Idempotency-Key"],)
    assert all(call.args[0].startswith("SELECT ") for call in cursor.execute.call_args_list)
    units.assert_not_called()


@pytest.mark.parametrize("lock", [False, True], ids=["preview", "apply"])
def test_attribution_rejects_retired_staff_even_when_staff_status_is_active(monkeypatch, lock):
    from unittest.mock import MagicMock
    from infrastructure.mysql import official_service_date_correction_repository as module

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [None] * (2 if lock else 1) + [{"status": "active", "lifecycle_state": "retired"}]
    repository = module.MySqlOfficialServiceDateCorrectionRepository(connection)
    monkeypatch.setattr(repository, "load", lambda *_args, **_kwargs: _Workflow().query("ISSUE-346"))
    monkeypatch.setattr(module, "preflight_staff_ids", lambda *_args: (7,))
    monkeypatch.setattr(module, "load_preview_facts", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "load_locked_facts", lambda *_args: None)
    day = date(2026, 9, 19)
    change = ServiceAttributionChange(0, 0, (), "confirmed", moves=(AttributionDayMove(13, 8, day, day),))

    with pytest.raises(ValueError, match="service_attribution_retired_staff_blocked"):
        repository.load_attribution("ISSUE-346", change, lock=lock)

    statement = cursor.execute.call_args.args[0]
    assert "staff_lifecycle_states" in statement
    assert statement.endswith("FOR UPDATE") is lock


def test_query_exposes_effective_assignment_dates_and_lock():
    response = _client().get("/api/v1/orders/ISSUE-346/official-service-dates")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["generation_id"] == 11
    assert data["service_data_locked"] is True
    assert data["assignments"][0]["service_dates"] == ["2026-09-19", "2026-09-20"]
    assert data["monetary_blockers"] == []


def test_query_exposes_original_completion_and_full_correction_reason_without_raw_snapshot():
    client = _client()
    facts = replace(_Workflow().query("ISSUE-346"), history=(
        OfficialDateHistoryRecord(45, "original_completion", datetime(2026, 9, 20, tzinfo=timezone.utc),
                                  "fixture", (), (date(2026, 9, 19), date(2026, 9, 20))),
        OfficialDateHistoryRecord(48, "service_date_corrected", datetime(2026, 9, 21, tzinfo=timezone.utc),
                                  "admin", (date(2026, 9, 19), date(2026, 9, 20)),
                                  (date(2026, 9, 19), date(2026, 9, 21)), "更正誤登日期；保留原完工與帳務。"),
    ))
    client.app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: SimpleNamespace(query=lambda _case: facts)
    records = client.get("/api/v1/orders/ISSUE-346/official-service-dates").json()["data"]["history"]
    assert [record["event_id"] for record in records] == [45, 48]
    assert records[0]["after_dates"] == ["2026-09-19", "2026-09-20"]
    assert records[1]["reason"] == "更正誤登日期；保留原完工與帳務。"
    assert records[1]["after_dates"] == ["2026-09-19", "2026-09-21"]
    assert records[1]["recorded_at"].endswith("Z")
    assert "facts_snapshot" not in records[1]


@pytest.mark.parametrize("code,reason,target", [
    ("payroll_adjustments", "已有薪資調整分攤", "payroll"),
    ("subsidy_return", "已有補助退還義務", "subsidy"),
    ("source_rate_snapshot_missing_or_ambiguous", "薪資快照缺漏或不唯一", "case_profile"),
    ("floor_fee", "原排班已分配樓層費", "case_profile"),
])
def test_query_and_fresh_preview_explain_the_actual_monetary_blocker(code, reason, target):
    client = _client()
    facts = replace(_Workflow().query("ISSUE-346"), monetary_change_blocker=True, monetary_blockers=(code,))
    client.app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: SimpleNamespace(query=lambda _case: facts)
    data = client.get("/api/v1/orders/ISSUE-346/official-service-dates").json()["data"]
    assert data["monetary_blockers"][0]["code"] == code
    assert reason in data["monetary_blockers"][0]["message"]
    assert data["monetary_blockers"][0]["repair_target"] == target
    def blocked():
        raise OfficialDateMonetaryImpactBlocked((code,))
    with pytest.raises(HTTPException) as caught:
        _call(blocked)
    assert caught.value.status_code == 409
    assert reason in caught.value.detail["error"]["message"]


def test_stale_preview_and_writer_version_conflict_are_typed():
    assignments = [{"assignment_id": 13, "service_dates": ["2026-09-19", "2026-09-21"]}]
    client = _client()
    preview = client.post(
        "/api/v1/orders/ISSUE-346/official-service-dates/preview",
        json={"assignments": assignments},
    )
    assert preview.status_code == 409
    assert preview.json()["detail"]["error"]["category"] == "conflict"
    apply = client.post(
        "/api/v1/orders/ISSUE-346/official-service-dates/apply",
        headers={"Idempotency-Key": "test-issue346", "X-Correlation-ID": "test-issue346"},
        json={"assignments": assignments, "expected_order_version": 1,
              "expected_scheduling_version": 1, "preview_fingerprint": "a" * 64,
              "reason": "date correction"},
    )
    assert apply.status_code == 409
    assert apply.json()["detail"]["error"]["code"] == "scheduling_version_conflict"


@pytest.mark.parametrize('code,reason', [
    ('official_date_no_change', '與目前正式服務日期相同'),
    ('official_date_dates_not_canonical', '不能重複或留白'),
    ('official_date_service_days_changed', '天數與原紀錄不一致'),
    ('official_date_actual_start_change_unsupported', '不能改變實際開始日'),
    ('official_date_future_completed_service_blocked', '不能晚於今天'),
    ('official_date_occupancy_conflict', '其他案件的正式排班衝突'),
    ('official_date_version_conflict', '已被更新'),
])
def test_date_blockers_explain_the_cause_and_next_action(code, reason):
    def blocked():
        raise ValueError(code)
    with pytest.raises(HTTPException) as caught:
        _call(blocked)
    error = caught.value.detail['error']
    assert error['code'] == code
    assert reason in error['message']
    assert '請' in error['message']


def test_official_date_correction_moves_half_day_without_changing_mixed_hours():
    from dataclasses import replace

    from subsystems.orders.official_service_date_correction_workflow import (
        OfficialDateSelection, _candidate, _preview,
    )

    days = tuple(date(2026, 9, day) for day in range(1, 18))
    replacement = date(2026, 9, 18)
    assignment = OfficialAssignmentDates(
        13, 7, 1, "completed", days,
        service_hours_overrides=tuple((day, 4) for day in days[-4:]),
    )
    facts = replace(
        _Workflow().query("CASE-MIXED"), service_days=15, hours_per_day=8,
        actual_start_date=days[0], actual_end_date=days[-1], assignments=(assignment,),
    )
    selected = (*days[:-1], replacement)
    candidate = _candidate(_preview(facts, (OfficialDateSelection(13, selected),)))
    item, = candidate.assignments
    assert item.actual_hours == 120
    assert item.service_dates == selected
    assert dict(item.service_hours_overrides) == {day: 4 for day in (*days[-4:-1], replacement)}


def test_attribution_apply_keeps_leave_conflict_and_explains_the_defer_entry():
    def blocked(*_args, **_kwargs):
        raise ValueError("actual_start_leave_outcome_conflict")

    with _client() as client:
        client.app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: SimpleNamespace(
            apply_attribution=blocked,
        )
        response = client.post(
            "/api/v1/orders/ISSUE-346/service-attribution/apply",
            headers={"Idempotency-Key": "confirmed-leave", "X-Correlation-ID": "test-confirmed-leave"},
            json={
                "scope": "upcoming", "evidence": "延期", "moves": [{
                    "source_assignment_id": 13, "source_date": "2026-12-21",
                    "staff_id": 7, "replacement_date": "2026-12-22",
                }],
                "expected_order_version": 1, "expected_scheduling_version": 1,
                "preview_fingerprint": "a" * 64,
            },
        )
    assert response.status_code == 409
    error = response.json()["detail"]["error"]
    assert error["category"] == "conflict"
    assert error["code"] == "actual_start_leave_outcome_conflict"
    assert "既有請假或代班的補班日" in error["message"]
    assert "雙方合意延期" in error["message"]
