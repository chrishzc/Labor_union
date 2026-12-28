"""Replayable cross-owner scheduling transitions in a fresh disposable MySQL schema.

The generator chooses only actions supported by the current state. Each action
executes the owner workflow or its transactional Scheduling persistence port.
No production database, fake cursor, SQL-condition stub, or external notification
is used. The nominal-start action intentionally seeds the future-start state
seen in imported/established cases, without trying to start a service.
"""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import random
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from domains.scheduling.service_before_replacement import ReplacementScenario
from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
from infrastructure.mysql.contract_full_preview_repository import _load_precontract_plan
from infrastructure.mysql.matching_coordination_repository import MySqlMatchingCoordinationRepository
from infrastructure.mysql.matching_schedule_confirmation_repository import MySqlMatchingScheduleConfirmationRepository
from infrastructure.mysql.matching_successor_persistence_adapter import MatchingSuccessorPersistenceAdapter
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.order_cancellation_repository import MySqlOrderCancellationRepository
from infrastructure.mysql.order_reopen_repository import MySqlOrderReopenRepository
from infrastructure.mysql.orders_stage_projection_repository import MySqlOrdersStageProjectionRepository
from infrastructure.mysql.precontract_matching_plan_sync import query_precontract_matching_plan
from infrastructure.mysql.replacement_matching_query import candidate_matching_blocker
from infrastructure.mysql.scheduling_replacement_writer import persist_scheduling_replacement
from infrastructure.mysql.service_before_rematch_repository import MySqlServiceBeforeRematchRepository
from infrastructure.mysql.service_before_replacement_loader import MySqlServiceBeforeReplacementLoader
from infrastructure.mysql.service_before_replacement_repository import MySqlServiceBeforeReplacementRepository
from infrastructure.mysql.service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.contract_signing.full_contract_preview import FullContractPreviewError
from subsystems.orders.cancellation_workflow import OrderCancellationApplyRequest, OrderCancellationWorkflow
from subsystems.orders.reopen_workflow import OrderReopenApplyRequest, OrderReopenWorkflow
from subsystems.orders.service_before_rematch import RematchApply, ServiceBeforeRematch
from subsystems.orders.service_date_confirmation_workflow import ServiceDateConfirmationWorkflow
from subsystems.orders.stage_projection_query import OrderStageProjectionQueryService, StageProjectionQuery
from subsystems.orders.terms_workflow import SchedulingReplacementCommand
from subsystems.scheduling.service_before_replacement_workflow import (
    ApplyServiceBeforeReplacement, ReplacementApplyStatus, ServiceBeforeReplacementQueryRequest,
    ServiceBeforeReplacementWorkflow,
)


# A fixed future fixture keeps both the injected business clock and the
# database-backed projection's real Taipei clock on the unstarted side of
# the selected service dates. No wall-clock sleeps are needed for replay.
TODAY = date(2040, 8, 31)
CLOCK = FixedBusinessClock(datetime(2040, 8, 31, 12, tzinfo=TAIPEI_TIME_ZONE))
SERVICE_START = TODAY + timedelta(days=3)
ACTOR = ActorContext("synthetic-workflow-monkey")
SEEDS = (101, 202, 303, 404, 505, 606, 707, 808)
_DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(not _DATABASE, reason="requires an explicitly configured disposable lu_test_* MySQL database")

_TESTS = Path(__file__).resolve().parents[5]


@pytest.fixture(scope="module")
def fixture_sources():
    dates = runpy.run_path(str(_TESTS / "domains/orders/subsystems/orders/integration/test_service_date_confirmation_disposable_mysql.py"))
    replacement = runpy.run_path(str(_TESTS / "domains/scheduling/subsystems/scheduling/modules/service-before-replacement/integration/test_service_before_replacement_mysql_adapter.py"))
    return dates, replacement


@pytest.fixture(scope="module")
def disposable_mysql(fixture_sources):
    dates, _ = fixture_sources
    name = f"lu_test_workflow_monkey_{uuid4().hex[:12]}"
    arguments = dates["_arguments"](name)
    assert arguments.host in {"localhost", "127.0.0.1"}
    assert _DATABASE.startswith("lu_test_")
    bootstrap(arguments)
    try:
        # Fresh schema assembly intentionally leaves runtime NAS routines
        # to the application bootstrap. Install those real procedures only
        # in our own isolated schema before any owner workflow invokes them.
        with closing(dates["_connect"](name)) as initialization:
            ensure_nas_procedures(initialization)
            initialization.commit()
        yield lambda: dates["_connect"](name)
    finally:
        # Only the schema created by this fixture is dropped.
        with closing(pymysql.connect(host=arguments.host, port=arguments.port,
                                     user=arguments.user, password=arguments.password,
                                     autocommit=True)) as admin, admin.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{name}`")


def _version(value):
    return None if value is None else ExpectedVersion(value)


class WorkflowScenario:
    def __init__(self, connection, case_no, seed, fixture_sources, *, lane):
        self.connection = connection
        self.case_no = case_no
        self.random = random.Random(seed)
        self.seed = seed
        self.trace = []
        self.step = 0
        self.r04_resume = None
        self.r04_available = lane == "r04"
        self.matching_authorized = lane not in {"rematch", "r04"}
        self.precontract_sync_count = 0
        self.matching_seed = None
        dates, replacement = fixture_sources
        if self.r04_available:
            # This is a persisted Matching prerequisite fixture, not a fake
            # R04 receipt. Every R04 generation, receipt and successor below
            # is produced by the real replacement workflow and repository.
            self.matching_seed, _ = replacement["_seed_prerequisites"](connection, case_no)
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE orders SET status='訂單成立',start_date=%s,end_date=%s,"
                    "service_days=1,service_hours_per_day=8,requires_cooking=0,floor_fee=0,"
                    "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                    "WHERE case_no=%s", (SERVICE_START, SERVICE_START, case_no),
                )
                cursor.execute("UPDATE clients SET service_type='連續服務',identity_status='一般市民' WHERE case_no=%s", (case_no,))
            connection.commit()
        else:
            dates["_seed_order"](connection, case_no, "訂單成立" if lane == "rematch" else "洽談中")
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orders SET start_date=%s,end_date=%s,staff_payment_due_date=%s WHERE case_no=%s",
                               (SERVICE_START, SERVICE_START + timedelta(days=1),
                                SERVICE_START + timedelta(days=15), case_no))
                if lane == "precontract":
                    # Aligned unsigned predecessor, using the same persisted
                    # plan/segment shape as the canonical precontract fixture.
                    cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic unsigned-plan caregiver','active')")
                    caregiver = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
                        "VALUES (%s,1,'proposed',1,%s,%s,'fixture')",
                        (case_no, SERVICE_START, SERVICE_START + timedelta(days=1)),
                    )
                    plan = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
                        "VALUES (%s,1,%s,%s,%s)", (plan, caregiver, SERVICE_START, SERVICE_START + timedelta(days=1)),
                    )
            connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic monkey caregiver','active')")
            self.staff_id = int(cursor.lastrowid)
        connection.commit()
        if lane == "rematch":
            # Establish a genuine non-null generation anchor before the
            # specified future-start/rematch/date-save interleaving.
            self.step = -1
            self._new_generation()

    def key(self, suffix):
        return f"monkey:{self.case_no.lower()}:{self.step}:{suffix}"

    def snapshot(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.status,o.lifecycle_version,o.actual_start_date,o.actual_end_date,o.start_date,o.end_date,"
                "COALESCE(g.aggregate_version,0) AS aggregate_version,"
                "COALESCE(g.generation_counter,0) AS generation_counter,g.effective_generation_id,"
                "control.state AS control_state,"
                "EXISTS(SELECT 1 FROM order_service_data_locks l WHERE l.case_no=o.case_no) AS service_lock,"
                "(SELECT COUNT(*) FROM case_staff_assignments a WHERE a.case_no=o.case_no "
                "AND a.generation_id=g.effective_generation_id AND a.status IN ('planned','active','completed')) AS assignment_count "
                "FROM orders o LEFT JOIN scheduling_aggregates g ON g.case_no=o.case_no "
                "LEFT JOIN order_lifecycle_control_state control ON control.case_no=o.case_no "
                "AND control.control_type='cancellation' AND control.control_key='order_cancelled' "
                "WHERE o.case_no=%s", (self.case_no,),
            )
            row = dict(cursor.fetchone())
            # MySQL COALESCE on an unsigned BIGINT can return Decimal.
            # Domain commands and durable receipt JSON require actual ints,
            # not strings/Decimals; refuse any nonintegral version.
            for field in ("aggregate_version", "generation_counter", "lifecycle_version",
                          "effective_generation_id", "assignment_count", "service_lock"):
                value = row[field]
                if value is not None:
                    normalized = int(value)
                    assert normalized == value and normalized >= 0, (field, value)
                    row[field] = normalized
            row["blocker"] = candidate_matching_blocker(cursor, self.case_no, as_of_date=TODAY)
        return row

    def _dates_workflow(self):
        return ServiceDateConfirmationWorkflow(
            MySqlServiceDateConfirmationRepository(self.connection),
            lambda: MySqlUnitOfWork(self.connection),
            MySqlMatchingScheduleConfirmationRepository(self.connection),
        )

    def _new_generation(self, *, assignments=()):
        """Invoke the existing owner writer for the adjacent schedule-prep action.

        Date confirmation normally keeps an unassigned generation unchanged;
        the bug needs the intervening actual empty-generation transition too.
        The explicit persistence call exercises the same generation/rebuild/
        receipt/aggregate writer as legitimate Orders terms rebuilds.
        """
        row = self.snapshot()
        key = self.key("generation")
        fingerprint = fingerprint_payload({
            "case": self.case_no, "version": row["aggregate_version"],
            "dates": [str(day) for item in assignments for day in item.service_dates],
        })
        candidate = SchedulingGenerationCandidate(
            self.case_no, row["generation_counter"] + 1, row["aggregate_version"],
            row["aggregate_version"] + 1, (), tuple(assignments), (),
        )
        with MySqlUnitOfWork(self.connection) as transaction, self.connection.cursor() as cursor:
            result = persist_scheduling_replacement(cursor, SchedulingReplacementCommand(
                candidate, "scheduling_assignment_plan" if assignments else "orders_terms_rebuild",
                row["lifecycle_version"], fingerprint, fingerprint, IdempotencyKey(key),
                ACTOR, "synthetic interleaved scheduling preparation", CorrelationId(key),
                business_today=TODAY,
            ))
            transaction.commit()
        assert result.scheduling_version == row["aggregate_version"] + 1
        return result

    def save_planned_service_dates(self):
        before = self.snapshot()
        assert before["assignment_count"] == 0
        # The actual date-confirmation writer preserves its own version
        # contract; record the adjacent empty generation before saving dates.
        generation = self._new_generation()
        workflow = self._dates_workflow()
        facts = workflow.query(self.case_no)
        assert facts.scheduling_version == generation.scheduling_version
        count = facts.contracted_service_days
        offset = self.random.randint(1, 3)
        # Shift the contiguous interval (the fixture uses 連續服務) so a live
        # unsigned plan must really align or return a specific stale warning.
        days = tuple(facts.selectable_dates[offset:offset + count])
        preview = workflow.preview(self.case_no, days)
        receipt = workflow.apply(
            self.case_no, days, expected_order_version=facts.order_version,
            expected_scheduling_version=facts.scheduling_version,
            preview_fingerprint=preview.candidate.fingerprint.value,
            actor=ACTOR.actor_id, reason="synthetic shifted dates", idempotency_key=self.key("dates"),
        )
        assert receipt.service_dates == days
        assert workflow.query(self.case_no).current_dates == days
        assert self.snapshot()["effective_generation_id"] > (before["effective_generation_id"] or 0)
        self._assert_precontract_alignment(days, receipt.matching_plan_sync)
        if receipt.matching_plan_sync is not None and receipt.matching_plan_sync.status == "synced":
            self.precontract_sync_count += 1

    def start_service_before_rematch(self):
        workflow = ServiceBeforeRematch(
            MySqlServiceBeforeRematchRepository(self.connection),
            lambda: MySqlUnitOfWork(self.connection), lambda: TODAY,
        )
        preview = workflow.preview(self.case_no)
        key = self.key("rematch")
        receipt, replayed = workflow.apply(RematchApply(
            self.case_no, preview.order_version, preview.fingerprint(),
            IdempotencyKey(key), ACTOR, CorrelationId(key),
        ))
        assert not replayed and receipt.file_cleanup == "complete"
        self.r04_resume = None
        self.r04_available = False
        self.matching_authorized = True

    def _matching_parent_source(self, request, *, for_update):
        # R04's Scheduling loader reads the real effective generation and
        # assignment/schedule rows. Its independent Matching input is read
        # from the persisted immutable prerequisite fixture here; the
        # production successor adapter revalidates snapshot, parent and event
        # under lock before writing the replacement, without mocked SQL.
        assert self.matching_seed is not None
        repo = MySqlMatchingCoordinationRepository(self.connection, CLOCK)
        snapshot = repo.load_current_snapshot(self.case_no, for_update=for_update)
        parent = repo.load_current_package(self.case_no, for_update=for_update)
        assert parent is not None
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT event_id FROM matching_coordination_events WHERE case_no=%s "
                "AND package_lineage_id=(SELECT id FROM matching_coordination_package_lineage WHERE package_id=%s) "
                "ORDER BY id DESC LIMIT 1" + (" FOR UPDATE" if for_update else ""),
                (self.case_no, parent.package_id),
            )
            event = cursor.fetchone()
        return {
            **self.matching_seed, "snapshot_id": snapshot.snapshot_id,
            "parent_package": parent, "source_event_identity": event["event_id"],
            "required_service_dates": [day.isoformat() for day in self._dates_workflow().query(self.case_no).current_dates]
                or self.matching_seed["required_service_dates"],
        }

    def apply_r04_replacement(self):
        # No substitute Scheduling facts: read the active generation and
        # formal schedule from the same borrowed connection.
        loader = MySqlServiceBeforeReplacementLoader(self.connection, None, CLOCK)
        workflow = ServiceBeforeReplacementWorkflow(
            MySqlServiceBeforeReplacementRepository(
                self.connection, MatchingSuccessorPersistenceAdapter(self.connection),
                facts_loader=loader.load_facts, matching_source_loader=self._matching_parent_source,
            ),
            lambda: MySqlUnitOfWork(self.connection),
        )
        key = self.key("r04")
        request = ServiceBeforeReplacementQueryRequest(
            self.case_no, ReplacementScenario.R04, CorrelationId(key),
            "synthetic caregiver replacement", ("fixture:zero-service",),
        )
        preview = workflow.preview(request)
        assert preview.can_apply, preview
        outcome = workflow.apply(ApplyServiceBeforeReplacement(
            self.case_no, ReplacementScenario.R04, ExpectedVersion(preview.expected_generation_version),
            ExpectedVersion(preview.expected_event_version), ExpectedVersion(preview.expected_aggregate_version),
            preview.prior_generation_identity, preview.prior_event_identity, preview.prior_aggregate_identity,
            preview.fingerprint, IdempotencyKey(key), ACTOR, request.reason, request.evidence,
            CorrelationId(key),
        ))
        assert outcome.status is ReplacementApplyStatus.APPLIED, outcome
        self.r04_resume = preview.resume_step.value
        self.r04_available = False
        self.matching_authorized = True
        # Reload the public continuation through the real loader, including
        # after any subsequent date save (I4).
        self._r04_loader = loader
        self._r04_request = request

    def cancel_and_reopen_order(self):
        # Actual reopen is supported for cancelled negotiation cases, not
        # established-unserved terminal cases. Never force a lifecycle status.
        cancellation = OrderCancellationWorkflow(
            MySqlOrderCancellationRepository(self.connection),
            lambda: MySqlUnitOfWork(self.connection), CLOCK,
        )
        preview = cancellation.preview(self.case_no, ())
        key = self.key("cancel")
        cancellation.apply(OrderCancellationApplyRequest(
            self.case_no, (), ExpectedVersion(preview.order_version), _version(preview.scheduling_version),
            _version(preview.client_finance_version), _version(preview.payroll_version),
            preview.fingerprint, IdempotencyKey(key), ACTOR, "synthetic cancellation", CorrelationId(key),
        ))
        cancelled = self.snapshot()
        self.trace[-1]["cancelled"] = cancelled
        assert cancelled["control_state"] == "active"
        assert cancelled["blocker"] == "candidate_contact_order_not_negotiating"
        assert self.query_stage_projection()["replacement_resume_step"] is None
        reopen = OrderReopenWorkflow(MySqlOrderReopenRepository(self.connection),
                                     lambda: MySqlUnitOfWork(self.connection), CLOCK)
        preview = reopen.preview(self.case_no)
        key = self.key("reopen")
        receipt = reopen.apply(OrderReopenApplyRequest(
            self.case_no, ExpectedVersion(cancelled["lifecycle_version"]),
            _version(preview.client_finance_version), _version(preview.payroll_version),
            preview.fingerprint, IdempotencyKey(key), ACTOR, "synthetic reopening", CorrelationId(key),
        ))
        assert receipt.lifecycle_status.value == "洽談中"
        self.matching_authorized = True
        self.r04_resume = None
        self.r04_available = False

    def create_planned_assignment(self):
        """Create the formal planned generation through the actual Scheduling writer."""
        facts = self._dates_workflow().query(self.case_no)
        days = facts.current_dates or facts.selectable_dates[:facts.contracted_service_days]
        assert days[0] > TODAY
        assignment = AssignmentCandidate(
            self.key("assignment"), None, self.staff_id, 1, days[0], days[-1],
            days, 8 * len(days),
        )
        self._new_generation(assignments=(assignment,))
        self.r04_resume = None

    def set_future_nominal_start_date(self):
        current = self.snapshot()
        with self.connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET actual_start_date=%s WHERE case_no=%s",
                           (current["start_date"], self.case_no))
        self.connection.commit()
        nominal = self.snapshot()["actual_start_date"]
        assert nominal > TODAY
        with self.connection.cursor() as cursor:
            # I3 is non-vacuous even if this seed never randomly selects a
            # standalone query action.
            assert candidate_matching_blocker(cursor, self.case_no, as_of_date=nominal) == "candidate_matching_service_started"

    def query_candidate_matching_blocker(self):
        # Also query the same DB facts on the nominal start date to prove
        # the inclusive Taipei cutoff remains strict.
        current = self.snapshot()
        if current["actual_start_date"]:
            with self.connection.cursor() as cursor:
                assert candidate_matching_blocker(cursor, self.case_no, as_of_date=current["actual_start_date"]) == "candidate_matching_service_started"
        return current["blocker"]

    def query_stage_projection(self):
        repository = MySqlOrdersStageProjectionRepository(self.connection)
        row, = repository.fetch_page(after_case_no=None, page_size=1, case_nos=(self.case_no,))
        return row

    def _assert_precontract_alignment(self, days, result):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT p.id,p.status,p.start_date,p.end_date,s.id AS segment_id,s.assigned_start_date,s.assigned_end_date "
                "FROM caregiver_matching_plans p JOIN caregiver_matching_plan_segments s ON s.plan_id=p.id "
                "WHERE p.case_no=%s AND p.is_active=1 AND p.status IN ('accepted','proposed') "
                "ORDER BY s.segment_order", (self.case_no,),
            )
            segments = tuple(cursor.fetchall())
            if not segments:
                return
            aligned = all(sum(s["assigned_start_date"] <= day <= s["assigned_end_date"] for s in segments) == 1 for day in days)
            status = query_precontract_matching_plan(cursor, self.case_no)
        if aligned:
            # Actually exercise contract's precontract target loader, not
            # solely the sync result that could have lied about its writes.
            plan = _load_precontract_plan(
                self.connection, self.case_no,
                MySqlContractContextRepository(self.connection).load_case_facts(self.case_no),
            )
            assert plan is not None
            assert {day for _, day in plan["allocations"]} == set(days)
        else:
            assert status is not None and status.status in {"stale", "manual_required", "conflict"}
            assert status.reason
            assert result is not None and result.status in {"manual_required", "conflict"}
            with pytest.raises(FullContractPreviewError) as error:
                _load_precontract_plan(
                    self.connection, self.case_no,
                    MySqlContractContextRepository(self.connection).load_case_facts(self.case_no),
                )
            assert error.value.code == "contract_preview_service_dates_stale"

    def legal_actions(self, current):
        actions = ["query_candidate_matching_blocker", "query_stage_projection"]
        if current["status"] in {"洽談中", "訂單成立"}:
            if not current["actual_start_date"]:
                actions.append("set_future_nominal_start_date")
            actions.append("start_service_before_rematch")
            if current["assignment_count"]:
                if self.r04_available:
                    actions.append("apply_r04_replacement")
            else:
                if current["actual_start_date"] is None:
                    actions.append("save_planned_service_dates")
                # The precontract sync is independently exercised before an
                # assignment can be created. No active service is generated.
                if current["blocker"] is None:
                    actions.append("create_planned_assignment")
                if current["status"] == "洽談中":
                    actions.append("cancel_and_reopen_order")
        return actions

    def assert_invariants(self, before, after):
        # Safety precedence matters only when guards overlap: actual service
        # beats cancellation, which beats assignment presence.
        started = bool(after["service_lock"] or after["actual_end_date"] or
                       (after["actual_start_date"] is not None and after["actual_start_date"] <= TODAY)
                       or after["status"] in {"服務中", "訂單完成"})
        if started:  # I3
            assert after["blocker"] == "candidate_matching_service_started"
        elif after["control_state"] == "active":
            assert after["blocker"] == "candidate_contact_order_not_negotiating"
        elif after["assignment_count"]:  # I2
            assert after["blocker"] == "candidate_matching_assignment_present"
        elif after["status"] in {"洽談中", "訂單成立"}:  # I1
            # Established lanes are initialized by real rematch or R04
            # before checking an unassigned successor. Do not mistake an
            # arbitrary initial established case for an authorized rematch.
            if self.matching_authorized:
                assert after["blocker"] is None
            else:
                assert after["blocker"] == "candidate_contact_order_not_negotiating"

        projection = self.query_stage_projection()
        self.trace[-1]["resume_step"] = projection["replacement_resume_step"]
        timeline, = OrderStageProjectionQueryService(
            MySqlOrdersStageProjectionRepository(self.connection), CLOCK,
        ).query(StageProjectionQuery(page_size=1, case_nos=(self.case_no,))).items
        self.trace[-1]["current_step"] = timeline.current_step_ordinal
        if (after["status"] == "訂單成立" and timeline.current_step_ordinal in {2, 3, 4}
                and timeline.replacement_resume_step_ordinal is not None):
            assert after["blocker"] is None, "I4: projected matching step contradicts matching guard"
        if projection["replacement_resume_step"] is not None:
            assert after["blocker"] is None, "I4: resume step falsely offers matching"
        if self.r04_resume is not None and not started and not after["assignment_count"]:
            assert projection["replacement_resume_step"] == self.r04_resume, "I4: R04 continuation dropped its resume step"
            assert self._r04_loader.load_facts(self._r04_request, for_update=False).successor_round is not None
        assert after["aggregate_version"] >= before["aggregate_version"], "I5: aggregate version regressed"
        assert (after["effective_generation_id"] or 0) >= (before["effective_generation_id"] or 0), "I5: effective generation regressed"
        facts = self._dates_workflow().query(self.case_no)
        if facts.current_dates and after["status"] == "洽談中" and not after["assignment_count"] and after["actual_start_date"] is None:
            with self.connection.cursor() as cursor:
                sync = query_precontract_matching_plan(cursor, self.case_no)
            if sync is not None:
                self._assert_precontract_alignment(facts.current_dates, sync)

    def run(self, actions, *, fill=True):
        count = self.random.randint(8, 12) if fill else len(actions)
        for index in range(count):
            self.step = index
            name = actions[index] if index < len(actions) else "choose_random_action"
            item = {"step": index, "action": name}
            self.trace.append(item)
            try:
                before = self.snapshot()
                item["before"] = before
                if index >= len(actions):
                    name = self.random.choice(self.legal_actions(before))
                    item["action"] = name
                getattr(self, name)()
                after = self.snapshot()
                item["after"] = after
                self.assert_invariants(before, after)
            except Exception as exc:
                self.connection.rollback()
                if "after" not in item:
                    try:
                        item["after"] = self.snapshot()
                    except Exception as readback_error:
                        item["after_error"] = str(readback_error)
                raise AssertionError(
                    f"seed={self.seed} taipei_today={TODAY} step={index} action={name}: {exc}; "
                    f"trace={json.dumps(self.trace, default=str, ensure_ascii=False)}"
                ) from exc


@pytest.mark.parametrize("seed", SEEDS)
def test_stateful_workflow_interleaving(disposable_mysql, fixture_sources, seed):
    # Directed starting paths guarantee the risky interleavings and all eight
    # actions occur across the fixed seed matrix, with a random legal suffix.
    # Each seed gets a fresh case, so the failure reproduces independently.
    if seed in {101, 404, 707}:
        lane = "rematch"
        prefix = ["set_future_nominal_start_date", "start_service_before_rematch", "save_planned_service_dates"]
    elif seed in {202, 505}:
        lane = "r04"
        prefix = ["create_planned_assignment", "set_future_nominal_start_date", "apply_r04_replacement", "save_planned_service_dates"]
    elif seed in {303, 606}:
        lane = "discussion"
        prefix = ["save_planned_service_dates", "cancel_and_reopen_order", "save_planned_service_dates"]
    else:
        lane = "precontract"
        prefix = ["save_planned_service_dates", "query_candidate_matching_blocker", "query_stage_projection"]
    with closing(disposable_mysql()) as connection:
        try:
            scenario = WorkflowScenario(connection, f"MONKEY-{seed}", seed, fixture_sources, lane=lane)
        except Exception as error:
            raise AssertionError(f"seed={seed} step=setup lane={lane} taipei_today={TODAY}: {error}") from error
        scenario.run(prefix)
        if lane == "precontract":
            assert scenario.precontract_sync_count >= 1, f"I6 was not exercised: {scenario.trace}"


def test_175_future_start_rematch_then_new_dates_generation(disposable_mysql, fixture_sources):
    with closing(disposable_mysql()) as connection:
        try:
            scenario = WorkflowScenario(connection, "MONKEY-175", 175, fixture_sources, lane="rematch")
        except Exception as error:
            raise AssertionError(f"seed=175 step=setup lane=rematch taipei_today={TODAY}: {error}") from error
        scenario.run([
            "set_future_nominal_start_date", "start_service_before_rematch",
            "save_planned_service_dates", "query_candidate_matching_blocker",
        ], fill=False)
        assert scenario.trace[-1]["after"]["blocker"] is None
        assert (scenario.trace[-1]["after"]["effective_generation_id"]
                > (scenario.trace[1]["after"]["effective_generation_id"] or 0))
