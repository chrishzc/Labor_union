"""Read and snapshot persistence for historical service-day comparisons."""

from datetime import date, time
from dataclasses import replace
from decimal import Decimal
from contextlib import contextmanager
import json
import pytest

from domains.orders.historical_service_accounting import HistoricalActualServiceDaysInput
from domains.orders.historical_service_accounting import HistoricalAssignmentServiceFact
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.terms import ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind, rate_snapshot
from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.orders.historical_service_accounting_workflow import (
    ApplyHistoricalServiceAccounting,
    ConfirmHistoricalServiceDaysIntent,
    HistoricalFormalScheduleFacts,
    HistoricalServiceAccountingAssignmentFacts,
    HistoricalServiceAccountingFacts,
    HistoricalServiceAccountingBaseline,
    HistoricalServiceFactsCorrectionCandidate,
    HistoricalStaffServiceDates,
    _candidate,
    HistoricalAttributionIntent, HistoricalServiceAccountingWorkflow,
)
from subsystems.client_finance.pricing_configuration import HistoricalRepricingPlan
from subsystems.client_finance.pricing_configuration import HistoricalPersonPricing


class _LoadCursor:
    def __init__(self):
        self.statements = []
        self._one = None
        self._all = ()

    def execute(self, statement, parameters):
        normalized = " ".join(statement.split())
        self.statements.append((normalized, parameters))
        if "FROM orders o JOIN clients c" in statement:
            self._one = {
                "case_no": "CASE-19",
                "status": OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value,
                "lifecycle_version": 3,
                "service_days": 40,
                "service_hours_per_day": 9,
                "floor_fee": 4_000,
                "identity_status": "一般市民",
                "client_finance_version": 2,
                "payroll_version": 4,
                "adoption_receipt_id": 19,
                "source_event_identity": "historical-source:19",
                "historical_day_revision": 1,
                "client_policy_version": "client-policy:case-19",
                "client_hourly_rate_ntd": 275,
                "completed_on": date(2026, 4, 20),
                "staff_payment_due_date": None,
            }
        elif "FROM historical_order_pairing_evidence evidence" in statement:
            self._all = ({
                "assignment_id": 19,
                "staff_id": 3,
                "staff_name": "月嫂甲",
                "payroll_policy_version": "policy:1",
                "payroll_policy_kind": PayrollPolicyKind.CITIZEN.value,
                "payroll_hourly_rate_ntd": 300,
            },)
        elif "FROM payroll_adjustment_allocations" in statement:
            self._all = ({"assignment_id": 19, "amount_ntd": 150},)

    def fetchone(self):
        value, self._one = self._one, None
        return value

    def fetchall(self):
        value, self._all = self._all, ()
        return value

    def close(self):
        return None


class _LoadConnection:
    def __init__(self):
        self.cursor_instance = _LoadCursor()

    def cursor(self):
        return self.cursor_instance


def _candidate_and_request():
    facts = HistoricalServiceAccountingFacts(
        case_no="CASE-19",
        lifecycle_status=OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        lifecycle_version=3,
        adoption_receipt_id=19,
        adoption_source_identity="historical-source:19",
        historical_day_revision=0,
        client_finance_version=2,
        payroll_version=4,
        contracted_service_days=40,
        service_hours_per_day=9,
        contractual_floor_fee=MoneyNTD(4_000),
        client_identity_status="一般市民",
        assignments=(
            HistoricalServiceAccountingAssignmentFacts(
                "assignment:19",
                3,
                "月嫂甲",
                rate_snapshot(
                    "assignment:19", "policy:1", PayrollPolicyKind.CITIZEN
                ),
                MoneyNTD(0),
            ),
        ),
        client_policy_version="client-policy:case-19",
        client_hourly_rate=MoneyNTD(300),
        completed_on=date(2026, 4, 20),
        staff_payment_due_date=None,
    )
    intent = ConfirmHistoricalServiceDaysIntent(
        "CASE-19",
        (HistoricalActualServiceDaysInput("assignment:19", 3, 3),),
    )
    candidate = _candidate(facts, intent)
    request = ApplyHistoricalServiceAccounting(
        intent,
        3,
        0,
        2,
        4,
        candidate.fingerprint,
        IdempotencyKey("historical-days:19:revision:1"),
        ActorContext("operator"),
        "確認舊系統實際服務天數",
        CorrelationId("historical-days:19:revision:1"),
    )
    return candidate, request


def test_load_uses_case_client_terms_and_assignment_owned_payroll_facts():
    connection = _LoadConnection()

    facts = MySqlHistoricalServiceAccountingRepository(connection).load(
        "CASE-19", for_update=True
    )

    assert facts.client_policy_version == "client-policy:case-19"
    assert facts.client_hourly_rate == MoneyNTD(275)
    assert facts.assignments[0].rate_snapshot.hourly_rate == MoneyNTD(300)
    assert facts.assignments[0].effective_adjustment == MoneyNTD(150)
    statements = tuple(statement for statement, _ in connection.cursor_instance.statements)
    assert any("JOIN client_payment_terms client_terms" in statement for statement in statements)
    assert any("LEFT JOIN assignment_payroll_rate_snapshots rate" in statement for statement in statements)
    assert any("JOIN case_payroll_rate_policy_snapshots case_rate" in statement for statement in statements)
    assert any("FROM payroll_adjustment_allocations" in statement for statement in statements)
    assert all(statement.endswith("FOR UPDATE") for statement in statements)


@pytest.mark.parametrize(
    "status",
    [OrderLifecycleStatus.HISTORICAL_UNSERVED, OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED],
)
def test_actual_start_preview_handles_an_unknown_actual_end_date(status):
    class ActualStartCursor(_LoadCursor):
        def execute(self, statement, parameters):
            assert "o.actual_end_date AS completed_on" in statement
            super().execute(statement, parameters)
            self._one = {
                "status": status.value,
                "lifecycle_version": 3,
                "adoption_receipt_id": 19,
                "actual_start_date": None,
                "completed_on": None,
                "schedule_generation_id": None,
                "historical_day_revision": 1,
                "client_finance_version": 2,
                "payroll_version": 4,
            }

    def no_write():
        raise AssertionError("Preview must run without opening a write transaction")

    connection = _LoadConnection()
    connection.cursor_instance = ActualStartCursor()
    workflow = HistoricalServiceAccountingWorkflow(MySqlHistoricalServiceAccountingRepository(connection), no_write)
    proposed = date(2020, 4, 4)
    intent = HistoricalAttributionIntent("CASE-19", (), "首次服務紀錄", order_actual_start_date=proposed)

    if status is OrderLifecycleStatus.HISTORICAL_UNSERVED:
        with pytest.raises(ValueError, match="^historical_order_actual_start_date_status_blocked$"):
            workflow.preview_attribution(intent)
    else:
        preview = workflow.preview_attribution(intent)
        assert preview.order_actual_start_date_change is not None
        assert preview.order_actual_start_date_change.after == proposed


def test_persist_writes_only_service_day_revision_and_comparison_snapshot():
    class RecordingCursor:
        lastrowid = 41

        def __init__(self):
            self.writes = []

        def execute(self, statement, parameters):
            self.writes.append((statement, parameters))

        executemany = execute

        def close(self):
            pass

    connection = _LoadConnection()
    connection.cursor_instance = RecordingCursor()
    candidate, request = _candidate_and_request()

    receipt = MySqlHistoricalServiceAccountingRepository(connection).persist(request, candidate)

    assert receipt.resulting_historical_day_revision == 1
    assert receipt.resulting_client_finance_version == 2
    assert receipt.resulting_payroll_version == 4
    assert receipt.client_obligation_amount_ntd == 8400
    assert receipt.staff_obligation_amount_ntd == 8400
    assert [statement.split()[2] for statement, _ in connection.cursor_instance.writes] == [
        "historical_service_day_events",
        "historical_service_day_items",
        "historical_service_day_projections",
        "historical_service_accounting_outbox",
    ]


def _completed_period():
    return HistoricalAssignmentServiceFact(
        "assignment:19", 3, date(2026, 3, 1), date(2026, 4, 20), time(8), time(16), Decimal("8"),
    )


def test_completed_fact_uses_confirmed_hours_without_deriving_days_from_dates():
    candidate, _ = _candidate_and_request()
    second = replace(candidate.facts.assignments[0], assignment_identity="assignment:20", staff_id=4,
                     rate_snapshot=replace(candidate.facts.assignments[0].rate_snapshot, assignment_identity="assignment:20"),
                     actual_service_days=2, actual_service_hours=Decimal("15"),
                     service_fact=replace(_completed_period(), assignment_identity="assignment:20",
                                          staff_id=4, service_hours_per_day=Decimal("7.5")))
    facts = replace(candidate.facts, assignments=(candidate.facts.assignments[0], second))
    intent = ConfirmHistoricalServiceDaysIntent(facts.case_no, (
        HistoricalActualServiceDaysInput("assignment:19", 3, 3),
        HistoricalActualServiceDaysInput("assignment:20", 4, 2),
    ), (_completed_period(),))
    revised = _candidate(facts, intent, attribution=True)
    assert revised.service_days.total_actual_service_days == 5
    assert revised.service_days.total_actual_service_hours == Decimal("39")
    assert [item.actual_service_hours for item in revised.service_days.allocations] == [Decimal("24"), Decimal("15")]
    assert [item.actual_hours for item in revised.payroll.assignments] == [24, 15]
    assert revised.service_days.allocations[1].service_fact == second.service_fact
    assert revised.facts.assignments[1] == second
    assert revised.client_finance.actual_service_hours == 39
    assert revised.facts.completed_on == candidate.facts.completed_on
    assert revised.facts.assignments[0].rate_snapshot == candidate.facts.assignments[0].rate_snapshot


@pytest.mark.parametrize("changes", [
    {"service_hours_per_day": Decimal("NaN")}, {"service_hours_per_day": Decimal("0")},
    {"service_hours_per_day": Decimal("8.25")}, {"actual_end_date": date(2026, 2, 1)},
    {"service_end_time": time(7)},
])
def test_completed_fact_rejects_invalid_dates_hours_or_same_day_shift(changes):
    with pytest.raises(ValueError):
        replace(_completed_period(), **changes)


def test_completed_fact_preview_has_no_writes_and_stale_apply_has_no_partial_writes():
    candidate, request = _candidate_and_request()
    facts = replace(candidate.facts, assignments=(replace(candidate.facts.assignments[0],
                    actual_service_days=3, actual_service_hours=Decimal("27")),))

    class Repository:
        writes = 0

        def load(self, case_no, *, for_update):
            return self.facts

        def preview_service_volume(self, case_no, before, after, *, for_update):
            assert before == {"assignment:19": Decimal("27")}
            assert after == {"assignment:19": Decimal("24")}
            return HistoricalRepricingPlan(case_no, 2, None, (), (), pending=("original_payout_missing",))

        def lock_attribution_order(self, case_no):
            pass

        def find_receipt(self, key):
            return None

        def persist_attribution(self, *args, **kwargs):
            self.writes += 1

    repository = Repository()
    repository.facts = facts

    @contextmanager
    def unit():
        yield object()

    workflow = HistoricalServiceAccountingWorkflow(repository, unit)
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),), "逐人服務證據", (_completed_period(),))
    preview = workflow.preview_attribution(intent)
    assert preview.accounting_pending == ("original_payout_missing",)
    assert repository.writes == 0
    repository.facts = replace(facts, lifecycle_version=facts.lifecycle_version + 1)
    with pytest.raises(ValueError, match="historical_attribution_preview_stale"):
        workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
                                   key=request.idempotency_key, correlation=request.correlation_id)
    assert repository.writes == 0


@pytest.mark.parametrize("status", [
    OrderLifecycleStatus.HISTORICAL_IN_SERVICE, OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    OrderLifecycleStatus.CANCELLED,
])
def test_completed_fact_does_not_expand_other_lifecycle_states(status):
    candidate, _ = _candidate_and_request()
    facts = replace(candidate.facts, lifecycle_status=status)

    class Repository:
        def load(self, *args, **kwargs):
            return facts

    workflow = HistoricalServiceAccountingWorkflow(Repository(), lambda: None)
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),), "逐人服務證據", (_completed_period(),))
    with pytest.raises(ValueError, match="historical_completed_service_correction_status_invalid"):
        workflow.preview_attribution(intent)


def test_completed_fact_preserves_every_adopted_day_and_assignment_identity():
    candidate, _ = _candidate_and_request()
    facts = replace(candidate.facts, assignments=(replace(candidate.facts.assignments[0],
                    actual_service_days=3, actual_service_hours=Decimal("27")),))

    class Repository:
        def load(self, case_no, *, for_update):
            return facts

    workflow = HistoricalServiceAccountingWorkflow(Repository(), lambda: None)
    with pytest.raises(ValueError, match="historical_completed_service_days_must_be_preserved"):
        workflow.preview_attribution(HistoricalAttributionIntent(
            facts.case_no, ((3, 4),), "逐人服務證據", (_completed_period(),)))
    with pytest.raises(ValueError, match="historical_completed_service_assignment_mismatch"):
        workflow.preview_attribution(HistoricalAttributionIntent(
            facts.case_no, ((3, 3),), "逐人服務證據",
            (replace(_completed_period(), staff_id=4),)))


def test_completed_fact_apply_saves_financial_plan_once_and_replay_is_original_receipt():
    candidate, request = _candidate_and_request()
    facts = replace(candidate.facts, assignments=(replace(candidate.facts.assignments[0],
                    actual_service_days=3, actual_service_hours=Decimal("27")),))
    calls = []

    class Repository:
        stored = None

        def load(self, case_no, *, for_update):
            calls.append(("load", for_update))
            return facts

        def preview_service_volume(self, case_no, before, after, *, for_update):
            calls.append(("financial_preview", for_update))
            return HistoricalRepricingPlan(case_no, 2, 4, (), (), pending=("missing_client_source",))

        def lock_attribution_order(self, case_no):
            calls.append(("lock", case_no))

        def find_receipt(self, key):
            return self.stored

        def persist_attribution(self, intent, preview, command, **kwargs):
            from subsystems.orders.historical_service_accounting_workflow import (
                HistoricalServiceAccountingReceipt, StoredHistoricalServiceAccountingReceipt,
            )
            assert preview.payroll is None
            assert preview.volume_repricing is not None
            assert preview.accounting_pending == ("missing_client_source",)
            receipt = HistoricalServiceAccountingReceipt(
                facts.case_no, 1, 2, 4, 3, 8400, 8400, preview.fingerprint,
                accounting_pending=preview.accounting_pending,
            )
            self.stored = StoredHistoricalServiceAccountingReceipt(command, receipt)
            calls.append(("persist", intent.service_facts))
            return receipt

    class Unit:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def commit(self):
            calls.append(("commit",))

    repository = Repository()
    workflow = HistoricalServiceAccountingWorkflow(repository, Unit)
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),), "逐人服務證據", (_completed_period(),))
    preview = workflow.preview_attribution(intent)
    assert not any(item[0] in {"persist", "commit"} for item in calls)
    receipt = workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
                                         key=request.idempotency_key, correlation=request.correlation_id)
    replay = workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
                                        key=request.idempotency_key, correlation=request.correlation_id)
    assert receipt.accounting_pending == replay.accounting_pending == ("missing_client_source",)
    assert replay.replayed is True
    assert sum(item[0] == "persist" for item in calls) == 1
    assert sum(item[0] == "commit" for item in calls) == 1
    assert ("load", True) in calls and ("financial_preview", True) in calls


def _partial_completed_facts():
    candidate, request = _candidate_and_request()
    known = replace(candidate.facts.assignments[0], actual_service_days=3, actual_service_hours=Decimal("27"))
    unknown = replace(known, assignment_identity="assignment:20", staff_id=4, staff_name="月嫂乙",
                      rate_snapshot=replace(known.rate_snapshot, assignment_identity="assignment:20"),
                      actual_service_days=None, actual_service_hours=None)
    return replace(candidate.facts, historical_day_revision=1, assignments=(known, unknown),
                   service_baseline=HistoricalServiceAccountingBaseline(41, 40, Decimal("360"), 4000, 99000, 108000)), request


def test_historical_formal_schedule_uses_only_selected_dates_and_rejects_duplicate_dates():
    facts, _ = _partial_completed_facts()
    first, second = facts.assignments
    facts = replace(
        facts,
        assignments=(first, replace(second, actual_service_days=2, actual_service_hours=Decimal("18"))),
        formal_schedule=HistoricalFormalScheduleFacts(
            date(2026, 4, 1), date(2026, 4, 20), ServiceTimeTerms(time(8), time(17), 0), 4, 3, (), (), True,
        ),
        order_actual_start_date=date(2026, 4, 1),
    )

    class Repository:
        def load_attribution(
            self, case_no, staff_ids, *, for_update, initial_completed_on=None,
        ):
            assert case_no == facts.case_no
            assert staff_ids == (3, 4)
            return facts, None, 5, {}, (), (), (), ("historical_attribution_actual_payout_evidence_missing",), None

        def validate_formal_schedule(self, schedule, schedule_facts, *, for_update):
            assert schedule_facts == facts.formal_schedule
            assert not for_update

    first_dates = (date(2026, 4, 2), date(2026, 4, 4), date(2026, 4, 5))
    second_dates = (date(2026, 4, 7), date(2026, 4, 9))
    intent = HistoricalAttributionIntent(
        facts.case_no, ((3, 3), (4, 2)), "逐人服務紀錄", service_dates_by_staff=(
            HistoricalStaffServiceDates(4, second_dates[::-1]),
            HistoricalStaffServiceDates(3, first_dates[::-1]),
        ),
    )
    workflow = HistoricalServiceAccountingWorkflow(Repository(), lambda: None)
    result = workflow.preview_attribution(intent)
    assert result.formal_schedule is not None
    assert result.formal_schedule.expected_aggregate_version == 4
    assert result.formal_schedule.generation_number == 4
    assert result.formal_schedule.buffers == ()
    assert result.order_actual_start_date_change.payload() == {"before": "2026-04-01", "after": "2026-04-02"}
    assert [(item.staff_id, item.service_dates, item.double_pay_dates) for item in result.formal_schedule.assignments] == [
        (3, first_dates, ()), (4, second_dates, ()),
    ]
    with pytest.raises(ValueError, match="historical_formal_schedule_duplicate_date"):
        workflow.preview_attribution(replace(intent, service_dates_by_staff=(
            HistoricalStaffServiceDates(3, first_dates),
            HistoricalStaffServiceDates(4, (first_dates[0], second_dates[1])),
        )))


@pytest.mark.parametrize("duplicate_funding", [False, True])
def test_formal_dates_continue_through_repository_funding_review(monkeypatch, duplicate_funding):
    from types import SimpleNamespace
    from infrastructure.mysql import historical_service_accounting_repository as mysql
    from subsystems.payroll import historical_baseline_obligation_sync as baseline
    from subsystems.payroll.terms_impact import (
        CasePayrollPolicyTerms, ExistingStaffObligationTermsFact,
        StaffObligationDirection, StaffObligationKind,
    )

    candidate, request = _candidate_and_request()
    due_date = date(2026, 5, 15)
    facts = replace(candidate.facts, contracted_service_days=5,
        staff_payment_due_date=due_date if duplicate_funding else None,
        formal_schedule=HistoricalFormalScheduleFacts(
            date(2026, 4, 1), date(2026, 4, 20), ServiceTimeTerms(time(8), time(17), 0), 4, 3, (), (), True,
        ))
    obligation = ExistingStaffObligationTermsFact(
        "original:19", 19, 3, StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(300), MoneyNTD(300), MoneyNTD(0), False, due_date,
    )
    obligations = (obligation, replace(obligation, obligation_identity="original:20")) if duplicate_funding else ()

    class Cursor(_LoadCursor):
        def execute(self, statement, parameters):
            assert statement.lstrip().startswith("SELECT")
            self.statements.append((statement, parameters))
            self._one, self._all = None, ()
            if "FROM staff WHERE" in statement:
                self._all = ({"id": 3, "name": "月嫂甲"}, {"id": 4, "name": "月嫂乙"})
            elif "FROM payroll_case_accounts" in statement:
                self._one = {"aggregate_version": 4}
            elif " AS has_history" in statement:
                self._one = {"has_history": 0}
            elif " AS entitlement " in statement:
                self._one = {"entitlement": 300}
            elif "FROM historical_service_day_projections" in statement:
                self._one = {"total_actual_service_days": 5}

    connection = _LoadConnection()
    connection.cursor_instance = Cursor()
    repository = MySqlHistoricalServiceAccountingRepository(connection)
    monkeypatch.setattr(repository, "load", lambda case_no, *, for_update: facts)
    monkeypatch.setattr(mysql, "select_current_assignments", lambda *args: ({"id": 19, "staff_id": 3},))
    monkeypatch.setattr(mysql, "select_order", lambda *args, **kwargs: {
        "staff_payment_due_date": facts.staff_payment_due_date,
    })
    monkeypatch.setattr(mysql, "_select_staff_obligations", lambda *args: obligations)
    monkeypatch.setattr(mysql, "_staff_obligation", lambda row: row)
    monkeypatch.setattr(mysql, "_select_case_payroll_policy", lambda *args, **kwargs:
        CasePayrollPolicyTerms("policy:1", PayrollPolicyKind.CITIZEN, MoneyNTD(300)))
    monkeypatch.setattr(mysql, "query_staff_funding_portions", lambda *args, **kwargs:
        (SimpleNamespace(settled_ntd=0),))
    funding_conflict = True
    monkeypatch.setattr(baseline, "_funding_schedule", lambda *args:
        baseline.HistoricalFundingSchedule(
            due_date=due_date,
            pending_reason="historical_payroll_funding_conflict" if funding_conflict else None,
        ))
    validations = []
    monkeypatch.setattr(repository, "validate_formal_schedule", lambda *args, **kwargs: validations.append(True))
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3), (4, 2)), "逐人服務紀錄",
        service_dates_by_staff=(
            HistoricalStaffServiceDates(3, (date(2026, 4, 2), date(2026, 4, 4), date(2026, 4, 5))),
            HistoricalStaffServiceDates(4, (date(2026, 4, 7), date(2026, 4, 9))),
        ))
    workflow = HistoricalServiceAccountingWorkflow(repository, lambda: None)
    preview = workflow.preview_attribution(intent)
    assert preview.accounting_pending == ()
    assert preview.formal_schedule is not None
    # An effective schedule is priced in the shared detail path. The old
    # amount-only Payroll impact is deliberately not used for this entry.
    assert preview.payroll is None
    assert [person.total_payable.amount for person in preview.comparison.payroll.assignments] == [10500, 7000]
    assert validations == [True]

    from subsystems.orders.historical_service_accounting_workflow import (
        HistoricalServiceAccountingReceipt, StoredHistoricalServiceAccountingReceipt,
    )
    stored = []
    commits = []

    def persist_attribution(intent, pending_preview, command, **kwargs):
        assert pending_preview.formal_schedule == preview.formal_schedule
        assert pending_preview.payroll is None
        receipt = HistoricalServiceAccountingReceipt(facts.case_no, 1, 2, 4, 5,
            pending_preview.comparison.client_finance.total_receivable.amount,
            pending_preview.comparison.payroll.total_payable.amount, pending_preview.fingerprint,
            accounting_pending=pending_preview.accounting_pending)
        stored.append(StoredHistoricalServiceAccountingReceipt(command, receipt))
        return receipt

    class Unit:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def commit(self):
            commits.append(True)

    monkeypatch.setattr(mysql, "lock_staff_mutexes", lambda *args: None)
    monkeypatch.setattr(repository, "lock_attribution_order", lambda case_no: None)
    monkeypatch.setattr(repository, "lock_formal_schedule_for_apply", lambda case_no: None)
    monkeypatch.setattr(repository, "find_receipt", lambda key: stored[0] if stored else None)
    monkeypatch.setattr(repository, "persist_attribution", persist_attribution)
    workflow = HistoricalServiceAccountingWorkflow(repository, Unit)
    applied = workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
        key=request.idempotency_key, correlation=request.correlation_id)
    replay = workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
        key=request.idempotency_key, correlation=request.correlation_id)
    assert applied.accounting_pending == replay.accounting_pending == preview.accounting_pending
    assert replay.replayed is True
    assert len(stored) == len(commits) == 1
    with pytest.raises(ValueError, match="^historical_attribution_funding_review_required$"):
        workflow.preview_attribution(replace(intent, service_dates_by_staff=None))

    if not duplicate_funding:
        funding_conflict = False
        facts = replace(facts, staff_payment_due_date=due_date)
        resolved = workflow.preview_attribution(intent)
        assert resolved.accounting_pending == ()
        assert resolved.payroll is None
        assert resolved.formal_schedule == preview.formal_schedule
        assert resolved.fingerprint != preview.fingerprint


@pytest.mark.parametrize("excess_rate", [20, 200], ids=["overallocated", "fits-each-caregiver"])
def test_confirmed_split_replacement_never_allocates_more_subsidy_than_a_caregiver_earned(monkeypatch, excess_rate):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql import historical_service_accounting_repository as mysql
    from infrastructure.mysql import pricing_configuration_repository as pricing
    from domains.payroll.installments import confirmed_subsidy_installments
    from subsystems.orders.historical_service_accounting_workflow import (
        HistoricalServiceAccountingReceipt,
    )
    from subsystems.payroll import historical_baseline_obligation_sync as baseline
    from subsystems.payroll.terms_impact import (
        CasePayrollPolicyTerms, ExistingStaffObligationTermsFact, PayrollTermsSourceFacts,
        StaffObligationDirection, StaffObligationKind,
    )

    candidate, request = _candidate_and_request()
    completed_on = date(2026, 4, 20)
    staff_due = date(2026, 5, 15)
    # A real case-pricing override allows a different, positive excess rate.
    # The first assignment consumes the 40 covered hours; the second works
    # only at the excess rate. Give it the most hours in the capacity counterexample.
    hourly = HourlyRates(300, excess_rate)
    policy = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40), hourly, hourly)
    policy.validate_subsidy_rates()
    total = 12000 + 120 * excess_rate
    old = ExistingStaffObligationTermsFact(
        "original:19", 19, 3, StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(total), MoneyNTD(total), MoneyNTD(0), False, staff_due,
    )
    facts = replace(
        candidate.facts, contracted_service_days=20, service_hours_per_day=8,
        contractual_floor_fee=MoneyNTD(0), completed_on=completed_on, staff_payment_due_date=staff_due,
        formal_schedule=HistoricalFormalScheduleFacts(
            date(2026, 4, 1), completed_on, ServiceTimeTerms(time(9), time(17), 0), 4, 3, (), (), True,
        ),
    )
    source = PayrollTermsSourceFacts(
        facts.case_no, 4, (), (old,), staff_due,
        CasePayrollPolicyTerms("policy:1", PayrollPolicyKind.CITIZEN, MoneyNTD(300)),
    )
    funding = baseline.HistoricalFundingSchedule(staff_due,
        confirmed_subsidy_installments(total, 12000, staff_due, completed_on))
    mysql_owner = MySqlHistoricalServiceAccountingRepository(_LoadConnection())
    monkeypatch.setattr(mysql, "select_order", lambda *args, **kwargs: {"pricing_override_event_id": 19})
    monkeypatch.setattr(pricing, "load_case_pricing", lambda *args, **kwargs: policy)
    monkeypatch.setattr(baseline, "_funding_schedule", lambda *args: funding)
    financial_writes = []
    calendar_writes = []

    class Repository:
        price_initial_historical_attribution = mysql_owner.price_initial_historical_attribution

        def load_attribution(self, case_no, staff_ids, *, for_update, initial_completed_on):
            assert (case_no, staff_ids, initial_completed_on) == (facts.case_no, (3, 4), completed_on)
            return facts, source, 20, {4: "月嫂乙"}, (), (), (), (), funding

        def validate_formal_schedule(self, schedule, schedule_facts, *, for_update):
            assert schedule_facts == facts.formal_schedule

        def lock_attribution_order(self, case_no):
            assert case_no == facts.case_no

        def lock_formal_schedule_for_apply(self, case_no):
            assert case_no == facts.case_no

        def find_receipt(self, key):
            return None

        def persist_attribution(self, _intent, preview, _command, **kwargs):
            calendar_writes.append(preview.formal_schedule)
            if preview.payroll is not None:
                financial_writes.append(preview.payroll)
            return HistoricalServiceAccountingReceipt(
                facts.case_no, 1, 2, 4, 5,
                preview.comparison.client_finance.total_receivable.amount,
                preview.comparison.payroll.total_payable.amount, preview.fingerprint,
                accounting_pending=preview.accounting_pending,
            )

    class Unit:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def commit(self):
            pass

    workflow = HistoricalServiceAccountingWorkflow(Repository(), Unit)
    first_days = 9 if excess_rate == 20 else 10
    intent = HistoricalAttributionIntent(
        facts.case_no, ((3, first_days), (4, 20 - first_days)), "逐日紀錄與已核定費率",
        service_dates_by_staff=(
            HistoricalStaffServiceDates(3, tuple(date(2026, 4, day) for day in range(1, first_days + 1))),
            HistoricalStaffServiceDates(4, tuple(date(2026, 4, day) for day in range(first_days + 1, 21))),
        ),
    )
    preview = workflow.preview_attribution(intent)
    assert {item.staff_id: item.total_payable.amount for item in preview.comparison.payroll.assignments} == {
        3: 12000 + (8 * first_days - 40) * excess_rate, 4: 8 * (20 - first_days) * excess_rate,
    }
    assert not financial_writes and not calendar_writes
    applied = workflow.apply_attribution(intent, preview.fingerprint, actor=request.actor, reason=request.reason,
                                         key=request.idempotency_key, correlation=request.correlation_id)
    assert calendar_writes == [preview.formal_schedule]
    assert source.existing_obligations == (old,)
    if excess_rate == 20:
        assert preview.payroll is None
        assert applied.accounting_pending == ("historical_attribution_funding_review_required",)
        assert financial_writes == []
    else:
        assert applied.accounting_pending == ()
        assert preview.payroll is not None
        assert financial_writes == [preview.payroll]
        assert [(staff, amount) for staff, kind, amount, _, _ in preview.funding
                if kind == "subsidy" and amount] == [(3, 12000)]


@pytest.mark.parametrize("selected_staff", [3, 4])
@pytest.mark.parametrize("with_baseline", [False, True])
def test_partial_completed_facts_preview_keeps_unknown_sibling_and_dates_separate_from_days(selected_staff, with_baseline):
    facts, _ = _partial_completed_facts()
    if not with_baseline:
        facts = replace(facts, historical_day_revision=0, service_baseline=None)
    selected = replace(_completed_period(), assignment_identity=f"assignment:{19 if selected_staff == 3 else 20}",
                       staff_id=selected_staff)

    class Repository:
        def load(self, case_no, *, for_update):
            return facts

        def preview_service_volume(self, case_no, before, after, *, for_update):
            assert not for_update
            assert before == {"assignment:19": Decimal("27")}
            assert after == {"assignment:19": Decimal("24" if selected_staff == 3 else "27")}
            return HistoricalRepricingPlan(case_no, 2, 4, (), (), persons=(
                HistoricalPersonPricing("assignment:19", 3, "月嫂甲", after["assignment:19"], 8100,
                                        7200 if selected_staff == 3 else 8100, -900 if selected_staff == 3 else 0),
                HistoricalPersonPricing("assignment:20", 4, "月嫂乙", None, None, None, None),
            ), pending=("historical_pricing_total_service_hours_required",))

    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),) if selected_staff == 3 else (), "逐人服務證據", (selected,))
    result = HistoricalServiceAccountingWorkflow(Repository(), lambda: None).preview_attribution(intent)
    assert isinstance(result.comparison, HistoricalServiceFactsCorrectionCandidate)
    assert result.comparison.service_facts == (selected,)
    assert result.comparison.facts.assignments == facts.assignments
    assert result.comparison.facts.assignments[1].actual_service_days is None
    assert result.comparison.facts.assignments[1].actual_service_hours is None
    assert result.volume_repricing.persons[1].after_amount is None
    assert "historical_completed_service_volume_unresolved:assignment:20" in result.accounting_pending
    assert result.comparison.facts.service_baseline == facts.service_baseline


def test_query_canonicalizes_assignment_identities_without_swapping_service_or_payroll_facts():
    first_period = replace(_completed_period(), assignment_identity="assignment:9")
    second_period = replace(
        _completed_period(), assignment_identity="assignment:10", staff_id=4,
        actual_start_date=date(2026, 4, 1),
    )

    class Cursor(_LoadCursor):
        def execute(self, statement, parameters):
            super().execute(statement, parameters)
            if "FROM orders o JOIN clients c" in statement:
                self._one["day_result_snapshot"] = {
                    "service_facts": [first_period.canonical_payload(), second_period.canonical_payload()],
                }
            elif "FROM historical_order_pairing_evidence evidence" in statement:
                initial = self._all[0]
                self._all = (
                    {**initial, "assignment_id": 9, "actual_service_days": 3, "actual_service_hours": Decimal("24")},
                    {**initial, "assignment_id": 10, "staff_id": 4, "staff_name": "月嫂乙",
                     "payroll_policy_version": "policy:2",
                     "payroll_policy_kind": PayrollPolicyKind.SUBSIDIZED_CITIZEN.value,
                     "payroll_hourly_rate_ntd": 350,
                     "actual_service_days": 2, "actual_service_hours": Decimal("16")},
                )
            elif "FROM payroll_adjustment_allocations" in statement:
                self._all = ({"assignment_id": 9, "amount_ntd": 150}, {"assignment_id": 10, "amount_ntd": 200})

    connection = _LoadConnection()
    connection.cursor_instance = Cursor()
    workflow = HistoricalServiceAccountingWorkflow(
        MySqlHistoricalServiceAccountingRepository(connection), lambda: None,
    )

    facts = workflow.query("CASE-19")

    assert tuple(item.assignment_identity for item in facts.assignments) == ("assignment:10", "assignment:9")
    assignment_ten, assignment_nine = facts.assignments
    assert (assignment_ten.staff_id, assignment_ten.staff_name) == (4, "月嫂乙")
    assert assignment_ten.rate_snapshot == rate_snapshot(
        "assignment:10", "policy:2", PayrollPolicyKind.SUBSIDIZED_CITIZEN,
    )
    assert assignment_ten.rate_snapshot.hourly_rate == MoneyNTD(350)
    assert assignment_ten.effective_adjustment == MoneyNTD(200)
    assert (assignment_ten.actual_service_days, assignment_ten.actual_service_hours) == (2, Decimal("16"))
    assert assignment_ten.service_fact == second_period
    assert (assignment_nine.staff_id, assignment_nine.staff_name) == (3, "月嫂甲")
    assert assignment_nine.rate_snapshot == rate_snapshot(
        "assignment:9", "policy:1", PayrollPolicyKind.CITIZEN,
    )
    assert assignment_nine.rate_snapshot.hourly_rate == MoneyNTD(300)
    assert assignment_nine.effective_adjustment == MoneyNTD(150)
    assert (assignment_nine.actual_service_days, assignment_nine.actual_service_hours) == (3, Decimal("24"))
    assert assignment_nine.service_fact == first_period


def test_partial_completed_query_reads_confirmed_dates_without_inventing_sibling_volume():
    period = replace(_completed_period(), assignment_identity="assignment:20", staff_id=4)

    class Cursor(_LoadCursor):
        def execute(self, statement, parameters):
            super().execute(statement, parameters)
            if "FROM orders o JOIN clients c" in statement:
                self._one = {**self._one, "day_event_id": 41, "day_total_actual_service_days": 40,
                    "day_total_actual_service_hours": Decimal("360"), "day_historical_floor_fee_ntd": 4000,
                    "day_client_obligation_amount_ntd": 99000, "day_staff_obligation_amount_ntd": 108000,
                    "day_result_snapshot": {"service_facts": [period.canonical_payload()],
                        "accounting_pending": ["historical_completed_service_volume_unresolved:assignment:20"]}}
            elif "FROM historical_order_pairing_evidence evidence" in statement:
                first = {**self._all[0], "actual_service_days": 3, "actual_service_hours": Decimal("27")}
                self._all = (first, {**first, "assignment_id": 20, "staff_id": 4, "staff_name": "月嫂乙",
                                    "actual_service_days": None, "actual_service_hours": None})

    connection = _LoadConnection()
    connection.cursor_instance = Cursor()
    facts = MySqlHistoricalServiceAccountingRepository(connection).load("CASE-19", for_update=False)
    assert facts.assignments[0].actual_service_days == 3
    assert facts.assignments[0].actual_service_hours == Decimal("27")
    assert facts.assignments[1].service_fact == period
    assert facts.assignments[1].actual_service_days is None
    assert facts.assignments[1].actual_service_hours is None
    assert facts.service_baseline.event_id == 41
    assert facts.accounting_pending == ("historical_completed_service_volume_unresolved:assignment:20",)


def test_partial_completed_persistence_copies_existing_items_without_materializing_unknown_person(monkeypatch):
    facts, request = _partial_completed_facts()
    plan = HistoricalRepricingPlan(facts.case_no, 2, 4, (), (), persons=(
        HistoricalPersonPricing("assignment:19", 3, "月嫂甲", Decimal("24"), 8100, 7200, -900),
    ), pending=(
        "historical_completed_service_volume_unresolved:assignment:20",))
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.orders.historical_service_accounting_workflow import HistoricalAttributionPreview
    fingerprint = fingerprint_payload({"test": "partial-service"})
    candidate = HistoricalServiceFactsCorrectionCandidate(facts, (_completed_period(),), fingerprint)
    preview = HistoricalAttributionPreview(candidate, None, fingerprint, False,
                                          accounting_pending=plan.pending, volume_repricing=plan)
    financial_calls = []
    monkeypatch.setattr("infrastructure.mysql.pricing_configuration_repository.persist_historical_repricing",
                        lambda *args: financial_calls.append(args))

    class Cursor:
        lastrowid = 42

        def __init__(self):
            self.writes = []

        def execute(self, statement, parameters):
            self.writes.append((statement, parameters))

        def close(self):
            pass

    connection = _LoadConnection()
    connection.cursor_instance = Cursor()
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),), "逐人服務證據", (_completed_period(),))
    receipt = MySqlHistoricalServiceAccountingRepository(connection).persist_attribution(
        intent, preview, fingerprint, actor=request.actor, reason=request.reason,
        key=request.idempotency_key, correlation=request.correlation_id)
    writes = connection.cursor_instance.writes
    snapshot = json.loads(writes[0][1][-1])
    assert len(financial_calls) == 1
    assert snapshot["comparison_baseline_event_id"] == 41
    assert snapshot["comparison_amounts_basis"] == "preserved_incomplete_attribution_baseline"
    assert snapshot["service_facts"] == [_completed_period().canonical_payload()]
    assert snapshot["accounting_pending"] == list(plan.pending)
    assert snapshot["financial_correction"]["persons"][0]["hours"] == "24"
    assert receipt.total_actual_service_days == 40
    assert writes[0][1][5:10] == (40, Decimal("360"), 4000, 99000, 108000)
    assert "SELECT %s,assignment_id" in writes[1][0]
    assert "THEN %s*actual_service_days" in writes[1][0]
    assert writes[1][1] == (42, 19, 3, Decimal("8"), 41)
    assert len(writes) == 3
    assert all("UPDATE historical_service_day_items" not in statement for statement, _ in writes)
    assert all("historical_service_accounting_outbox" not in statement for statement, _ in writes)
    assert all("UPDATE orders" not in statement and "case_staff_assignments" not in statement for statement, _ in writes)


def test_partial_completed_correction_replays_once_and_rejects_stale_without_writes():
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.orders.historical_service_accounting_workflow import (
        HistoricalServiceAccountingReceipt, StoredHistoricalServiceAccountingReceipt,
    )
    facts, request = _partial_completed_facts()

    class Repository:
        stored = None
        writes = 0
        current = facts

        def load(self, case_no, *, for_update):
            return self.current

        def preview_service_volume(self, case_no, before, after, *, for_update):
            return HistoricalRepricingPlan(case_no, 2, 4, (), (),
                pending=("historical_pricing_total_service_hours_required",))

        def lock_attribution_order(self, case_no):
            pass

        def find_receipt(self, key):
            return self.stored

        def persist_attribution(self, intent, preview, command, **kwargs):
            self.writes += 1
            receipt = HistoricalServiceAccountingReceipt(facts.case_no, 2, 2, 4, 40, 99000, 108000,
                                                         preview.fingerprint, accounting_pending=preview.accounting_pending)
            self.stored = StoredHistoricalServiceAccountingReceipt(command, receipt)
            return receipt

    class Unit:
        commits = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def commit(self):
            self.commits += 1

    repository, unit = Repository(), Unit()
    workflow = HistoricalServiceAccountingWorkflow(repository, lambda: unit)
    intent = HistoricalAttributionIntent(facts.case_no, ((3, 3),), "逐人服務證據", (_completed_period(),))
    preview = workflow.preview_attribution(intent)
    kwargs = dict(actor=request.actor, reason=request.reason, key=request.idempotency_key, correlation=request.correlation_id)
    repository.current = replace(facts, lifecycle_version=facts.lifecycle_version + 1)
    with pytest.raises(ValueError, match="historical_attribution_preview_stale"):
        workflow.apply_attribution(intent, preview.fingerprint, **kwargs)
    assert repository.writes == unit.commits == 0
    repository.current = facts
    first = workflow.apply_attribution(intent, preview.fingerprint, **kwargs)
    replay = workflow.apply_attribution(intent, preview.fingerprint, **kwargs)
    assert first.accounting_pending == replay.accounting_pending
    assert replay.replayed
    assert repository.writes == unit.commits == 1
    with pytest.raises(ValueError, match="historical_attribution_idempotency_conflict"):
        workflow.apply_attribution(intent, fingerprint_payload({"test": "different-preview"}), **kwargs)
    assert repository.writes == 1


def test_persist_applies_day_count_repricing_once_and_skips_when_financial_plan_passed(monkeypatch):
    from infrastructure.mysql import pricing_configuration_repository
    from subsystems.client_finance.pricing_configuration import HistoricalAmountUpdate

    class RecordingCursor:
        lastrowid = 55

        def __init__(self):
            self.writes = []

        def execute(self, statement, parameters):
            self.writes.append((statement, parameters))

        executemany = execute

        def close(self):
            pass

    calls = []

    def fake_repricing(connection, plan, actor, reason, key):
        calls.append((plan.case_no, actor, reason, key))

    monkeypatch.setattr(pricing_configuration_repository, "persist_historical_repricing", fake_repricing)
    candidate, request = _candidate_and_request()
    plan = HistoricalRepricingPlan(
        "CASE-19", 2, 4,
        (HistoricalAmountUpdate("obl:1", 8400, 8400, 12000, 12000, "automatic"),),
        (HistoricalAmountUpdate("staff:1", 8400, 8400, 12000, 12000, "automatic"),),
        pending=("sample_pending",),
    )
    connection = _LoadConnection()
    connection.cursor_instance = RecordingCursor()
    receipt = MySqlHistoricalServiceAccountingRepository(connection).persist(
        request, replace(candidate, volume_repricing=plan),
    )
    assert calls == [("CASE-19", "operator", "確認舊系統實際服務天數", "historical-days:19:revision:1")]
    assert receipt.resulting_client_finance_version == 3
    assert receipt.resulting_payroll_version == 5
    assert receipt.accounting_pending == ("sample_pending",)
    snapshot = json.loads(connection.cursor_instance.writes[0][1][-1])
    assert snapshot["accounting_pending"] == ["sample_pending"]
    assert "financial_correction" in snapshot

    calls.clear()
    attribution_receipt = MySqlHistoricalServiceAccountingRepository(connection).persist(
        request, replace(candidate, volume_repricing=plan), financial_plan=plan,
    )
    assert calls == []
    assert attribution_receipt.resulting_client_finance_version == 2
    assert attribution_receipt.resulting_payroll_version == 4


def test_historical_formal_handover_keeps_the_confirmed_rate_on_each_new_assignment(monkeypatch):
    from types import SimpleNamespace as Fact

    from domains.payroll.calculation import PayrollPolicyKind
    from domains.scheduling.generation import AssignmentCandidate
    from infrastructure.mysql import historical_service_accounting_repository as mysql
    from shared_kernel.money import MoneyNTD

    class Cursor:
        snapshots = ()

        def executemany(self, sql, values):
            assert sql.startswith("INSERT INTO assignment_payroll_rate_snapshots ")
            self.snapshots = tuple(values)

    old_by_staff = {7: 14, 8: 15}
    assignments = tuple(
        AssignmentCandidate(
            candidate_key=str(staff_id), source_assignment_id=None, staff_id=staff_id, sequence=i,
            assigned_start_date=dates[0], assigned_end_date=dates[-1], service_dates=dates,
            actual_hours=8 * len(dates),
        )
        for i, (staff_id, dates) in enumerate((
            (7, tuple(date(2026, 9, day) for day in range(1, 4))),
            (8, tuple(date(2026, 9, day) for day in range(4, 9))),
        ), start=1)
    )
    from domains.scheduling.generation import SchedulingGenerationCandidate
    from shared_kernel.fingerprints import fingerprint_payload

    schedule = SchedulingGenerationCandidate(
        case_no="CASE-1", expected_aggregate_version=1, resulting_aggregate_version=2, generation_number=2,
        cancelled_assignment_ids=(), assignments=assignments, buffers=(),
    )
    facts = Fact(
        case_no="CASE-1", lifecycle_version=2, completed_on=date(2026, 9, 8),
        formal_schedule=Fact(service_time=None),
        assignments=(
            Fact(staff_id=7, rate_snapshot=Fact(policy_version="v1", policy_kind=PayrollPolicyKind.CITIZEN, hourly_rate=MoneyNTD(300))),
            Fact(staff_id=8, rate_snapshot=Fact(policy_version="v2", policy_kind=PayrollPolicyKind.TWINS, hourly_rate=MoneyNTD(450))),
        ),
    )
    fingerprint = fingerprint_payload({"case": "CASE-1"})
    preview = Fact(
        comparison=Fact(facts=facts), formal_schedule=schedule,
        order_actual_start_date_change=Fact(before=date(2026, 9, 1), after=date(2026, 9, 1)),
        fingerprint=fingerprint,
    )

    def replace_schedule(cursor, request):
        assert [row.lineage_source_assignment_ids for row in request.candidate.assignments] == [(14,), (15,)]
        return Fact(assignment_resolution=Fact(assignment_id_by_candidate_key={"7": 21, "8": 22}))

    monkeypatch.setattr(mysql, "persist_scheduling_replacement", replace_schedule)
    cursor = Cursor()
    mysql.MySqlHistoricalServiceAccountingRepository(None)._persist_formal_schedule(
        cursor, preview, old_by_staff, fingerprint,
        ActorContext("synthetic"), "formal handover", IdempotencyKey("formal-handover"), CorrelationId("formal-handover"),
    )

    assert cursor.snapshots == (
        (21, "v1", "citizen", 300, "carried-from:14"),
        (22, "v2", "twins", 450, "carried-from:15"),
    )
