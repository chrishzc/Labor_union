"""Regression tests for rate snapshot persistence across LeaveSubstitution, AssignmentPlan, and ActualStart."""

from __future__ import annotations

from datetime import date, datetime, time
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domains.orders.actual_start import (
    ActualStartReconfirmationFacts,
    ActualStartReconfirmationState,
)
from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from domains.scheduling.generation import (
    AssignmentCandidate,
    AssignmentIdentityResolution,
    EffectiveAssignmentSegment,
    SchedulingGenerationCandidate,
    SchedulingGenerationFacts,
)
from infrastructure.mysql.assignment_plan_impact_ports import (
    MySqlPayrollAssignmentImpactPort,
)
from infrastructure.mysql.leave_substitution_impact_ports import (
    MySqlPayrollLeaveImpactPort,
)
from infrastructure.mysql.order_actual_start_repository import (
    MySqlOrderActualStartRepository,
)
from infrastructure.mysql.payroll_terms_writer import (
    load_actual_start_source_rate_snapshots,
    persist_actual_start_rate_snapshot_carry,
    persist_missing_generation_rate_snapshots,
    resolve_actual_start_rate_snapshots,
)
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.money import MoneyNTD
from subsystems.orders.actual_start_workflow import (
    ActualStartApplyRequest,
    ActualStartWorkflow,
    ActualStartWorkflowContext,
)
from subsystems.orders.terms_workflow import (
    CommandClaimState,
    SchedulingReplacementCommand,
    SchedulingReplacementResult,
    TermsWorkflowFacts,
)
from subsystems.scheduling.assignment_plan_impacts import (
    AssignmentPlanDomainImpact,
    FrozenPayrollAssignmentPayload,
)
from subsystems.scheduling.assignment_plan_workflow import (
    AssignmentPlanPersistenceContext,
)


class _SqliteMySqlCursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cursor: sqlite3.Cursor | None = None

    def __enter__(self) -> _SqliteMySqlCursor:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def execute(self, sql: str, args: tuple[object, ...] = ()) -> None:
        normalized = sql.replace(" FOR UPDATE", "").replace("%s", "?")
        self._cursor = self._conn.execute(normalized, args)

    def executemany(self, sql: str, rows: object) -> None:
        normalized = sql.replace(" FOR UPDATE", "").replace("%s", "?")
        self._cursor = self._conn.executemany(normalized, list(rows))

    def fetchone(self) -> dict[str, object] | None:
        assert self._cursor is not None
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> tuple[dict[str, object], ...]:
        assert self._cursor is not None
        return tuple(dict(row) for row in self._cursor.fetchall())


class _SqliteMySqlConnection:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE clients (
                id INTEGER PRIMARY KEY,
                identity_status TEXT NOT NULL
            );
            CREATE TABLE orders (
                case_no TEXT PRIMARY KEY,
                client_id INTEGER NOT NULL,
                start_date TEXT NOT NULL
            );
            CREATE TABLE beclass_records (
                id INTEGER PRIMARY KEY,
                bound_case_no TEXT
            );
            CREATE TABLE beclass_record_correction_states (
                beclass_record_id INTEGER PRIMARY KEY,
                effective_values_json TEXT
            );
            CREATE TABLE case_payroll_rate_policy_snapshots (
                case_no TEXT PRIMARY KEY,
                policy_version INTEGER NOT NULL,
                policy_kind TEXT NOT NULL,
                hourly_rate_ntd INTEGER NOT NULL,
                source_identity_status TEXT NOT NULL
            );
            CREATE TABLE case_staff_assignments (
                id INTEGER PRIMARY KEY,
                case_no TEXT NOT NULL,
                generation_id INTEGER NOT NULL,
                candidate_key TEXT,
                staff_id INTEGER NOT NULL,
                assignment_sequence INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE scheduling_rebuild_lineage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rebuild_event_id INTEGER NOT NULL,
                old_assignment_identity TEXT NOT NULL,
                new_assignment_id INTEGER NOT NULL,
                new_generation_id INTEGER NOT NULL,
                lineage_ordinal INTEGER NOT NULL
            );
            CREATE TABLE assignment_payroll_rate_snapshots (
                assignment_id INTEGER PRIMARY KEY,
                policy_version INTEGER NOT NULL,
                policy_kind TEXT NOT NULL,
                hourly_rate_ntd INTEGER NOT NULL,
                source_identity_status TEXT NOT NULL
            );
            """
        )

    def cursor(self) -> _SqliteMySqlCursor:
        return _SqliteMySqlCursor(self.conn)


def _seed_case(
    db: _SqliteMySqlConnection,
    *,
    case_no: str,
    policy_version: int = 7,
    policy_kind: str = "municipal",
    hourly_rate_ntd: int = 400,
    seed_case_policy: bool = True,
) -> None:
    db.conn.execute("INSERT INTO clients (id, identity_status) VALUES (1, '一般身份')")
    db.conn.execute(
        "INSERT INTO orders (case_no, client_id, start_date) VALUES (?, 1, '2027-01-18')",
        (case_no,),
    )
    if seed_case_policy:
        db.conn.execute(
            "INSERT INTO case_payroll_rate_policy_snapshots "
            "(case_no, policy_version, policy_kind, hourly_rate_ntd, source_identity_status) "
            "VALUES (?, ?, ?, ?, 'municipal')",
            (case_no, policy_version, policy_kind, hourly_rate_ntd),
        )


def _actual_start_workflow_over_sqlite(
    db: _SqliteMySqlConnection,
    *,
    case_no: str,
    generation_number: int,
    segments: tuple[EffectiveAssignmentSegment, ...],
) -> ActualStartWorkflow:
    all_dates = tuple(sorted(day for seg in segments for day in seg.official_service_dates))
    terms = OrderTerms(
        planned_start_date=all_dates[0],
        service_days=len(all_dates),
        service_hours_per_day=8,
        floor_fee=MoneyNTD(3000),
        service_time=ServiceTimeTerms(time(9, 0), time(17, 0), 0),
    )
    facts = TermsWorkflowFacts(
        order=OrderAggregateFacts(case_no, 1, terms, False, "municipal"),
        scheduling=SchedulingGenerationFacts(
            case_no=case_no,
            aggregate_version=generation_number,
            generation_number=generation_number,
            segments=segments,
            service_started=False,
        ),
        planned_service_dates=all_dates,
        planned_end_date=all_dates[-1],
        client_finance=SimpleNamespace(
            case_no=case_no,
            account_version=1,
            existing_obligations=(),
            deposit_gate_override_active=False,
            open_nonstage_obligation_count=0,
            payment_terms=SimpleNamespace(deposit_service_days=0),
        ),
        payroll=SimpleNamespace(payroll_version=0),
        lifecycle=OrderLifecycleRootFacts(
            case_no,
            OrderLifecycleStatus.ESTABLISHED,
            True,
            None,
            True,
            False,
            False,
        ),
    )
    context = ActualStartWorkflowContext(
        facts,
        ActualStartReconfirmationFacts(
            ActualStartReconfirmationState.NOT_REQUIRED, None, None, True
        ),
    )
    mysql_repo = MySqlOrderActualStartRepository(db)
    repository = Mock()
    repository.load_for_preview.return_value = context
    repository.load_for_apply.return_value = context
    repository.preflight_impacted_staff_ids.return_value = tuple(
        sorted({seg.staff_id for seg in segments})
    )
    repository.calculate_progressive_service_dates.side_effect = (
        lambda _case_no, new_date, segs, **_kwargs: (
            tuple(
                date.fromordinal(new_date.toordinal() + idx)
                for idx in range(sum(len(item.service_dates) for item in segs))
            ),
            "cal-v1",
        )
    )
    repository.validate_replacement_rate_snapshots = (
        mysql_repo.validate_replacement_rate_snapshots
    )
    repository.validate_replacement_availability.return_value = None
    repository.claim_actual_start_command.return_value = CommandClaimState.CREATED
    repository.find_actual_start_receipt.return_value = None
    repository.append_actual_start_event.return_value = 701
    repository.persist_lifecycle_impact.return_value = 702
    repository.replace_scheduling_generation.return_value = SchedulingReplacementResult(
        generation_id=generation_number + 1,
        scheduling_version=generation_number + 1,
        rebuild_event_id=703,
        scheduling_receipt_id=704,
        assignment_resolution=AssignmentIdentityResolution(
            {
                f"{case_no}:g{generation_number + 1}:a{idx}": 900 + idx
                for idx in range(1, len(segments) + 1)
            }
        ),
    )
    uow = Mock()
    uow.__enter__ = Mock(return_value=uow)
    uow.__exit__ = Mock(return_value=False)
    return ActualStartWorkflow(
        repository,
        lambda: uow,
        FixedBusinessClock(datetime(2027, 1, 10, 10, tzinfo=TAIPEI_TIME_ZONE)),
    )


def test_leave_substitution_noop_payroll_persists_snapshots_before_actual_start() -> None:
    db = _SqliteMySqlConnection()
    case_no = "115000121"
    _seed_case(db, case_no=case_no, policy_version=7, policy_kind="municipal", hourly_rate_ntd=400)
    db.conn.execute(
        "INSERT INTO case_staff_assignments "
        "(id, case_no, generation_id, candidate_key, staff_id, assignment_sequence, status) "
        "VALUES (11, ?, 1, '115000121:g1:a1', 10, 1, 'replaced')",
        (case_no,),
    )
    db.conn.execute(
        "INSERT INTO assignment_payroll_rate_snapshots "
        "(assignment_id, policy_version, policy_kind, hourly_rate_ntd, source_identity_status) "
        "VALUES (11, 5, 'municipal', 380, 'case-policy')"
    )
    db.conn.execute(
        "INSERT INTO case_staff_assignments "
        "(id, case_no, generation_id, candidate_key, staff_id, assignment_sequence, status) "
        "VALUES (21, ?, 2, '115000121:g2:a1', 10, 1, 'planned'), "
        "       (22, ?, 2, '115000121:g2:a2', 20, 2, 'planned')",
        (case_no, case_no),
    )
    db.conn.execute(
        "INSERT INTO scheduling_rebuild_lineage "
        "(rebuild_event_id, old_assignment_identity, new_assignment_id, new_generation_id, lineage_ordinal) "
        "VALUES (501, 'assignment:11', 21, 2, 1), (501, 'assignment:11', 22, 2, 2)"
    )

    fingerprint = fingerprint_payload({"case": case_no})
    noop_impact = AssignmentPlanDomainImpact(0, 0, fingerprint, (), None)
    context = AssignmentPlanPersistenceContext(
        IdempotencyKey("leave-noop-1"),
        ActorContext("admin"),
        "defer and substitute",
        CorrelationId("corr-leave-noop-1"),
        fingerprint,
        fingerprint,
        1,
        (),
    )
    scheduling_result = SchedulingReplacementResult(
        generation_id=2,
        scheduling_version=2,
        rebuild_event_id=501,
        scheduling_receipt_id=502,
        assignment_resolution=AssignmentIdentityResolution(
            {f"{case_no}:g2:a1": 21, f"{case_no}:g2:a2": 22}
        ),
    )

    MySqlPayrollLeaveImpactPort(db).persist_leave_substitution(
        noop_impact, context, scheduling_result
    )

    rows = {
        row["assignment_id"]: dict(row)
        for row in db.conn.execute(
            "SELECT * FROM assignment_payroll_rate_snapshots WHERE assignment_id IN (21, 22)"
        )
    }
    assert set(rows) == {21, 22}
    assert rows[21]["hourly_rate_ntd"] == 380
    assert rows[21]["source_identity_status"] == "carried-from:11"
    assert rows[22]["hourly_rate_ntd"] == 400
    assert rows[22]["source_identity_status"] == "case-policy"

    segments = (
        EffectiveAssignmentSegment(
            21, 10, 1, 2, date(2027, 1, 18), date(2027, 1, 19),
            (date(2027, 1, 18), date(2027, 1, 19)),
        ),
        EffectiveAssignmentSegment(
            22, 20, 2, 1, date(2027, 1, 20), date(2027, 1, 20),
            (date(2027, 1, 20),),
        ),
    )
    workflow = _actual_start_workflow_over_sqlite(
        db, case_no=case_no, generation_number=2, segments=segments
    )
    preview = workflow.preview(case_no, date(2027, 1, 25))
    assert preview.can_apply is True
    assert preview.fingerprint is not None

    receipt = workflow.apply(
        ActualStartApplyRequest(
            case_no,
            date(2027, 1, 25),
            ExpectedVersion(1),
            ExpectedVersion(2),
            preview.fingerprint,
            IdempotencyKey("actual-start-after-leave-1"),
            ActorContext("admin"),
            "confirm start",
            CorrelationId("corr-actual-start-1"),
        )
    )
    assert receipt.official_service_day_count == 3


def test_assignment_plan_noop_payroll_persists_snapshots_before_actual_start() -> None:
    db = _SqliteMySqlConnection()
    case_no = "115000118"
    _seed_case(db, case_no=case_no, policy_version=8, policy_kind="standard", hourly_rate_ntd=420)
    db.conn.execute(
        "INSERT INTO case_staff_assignments "
        "(id, case_no, generation_id, candidate_key, staff_id, assignment_sequence, status) "
        "VALUES (31, ?, 1, '115000118:g1:a1', 10, 1, 'planned')",
        (case_no,),
    )

    fingerprint = fingerprint_payload({"case": case_no})
    noop_impact = AssignmentPlanDomainImpact(0, 0, fingerprint, (), None)
    context = AssignmentPlanPersistenceContext(
        IdempotencyKey("assign-noop-1"),
        ActorContext("admin"),
        "initial assignment",
        CorrelationId("corr-assign-noop-1"),
        fingerprint,
        fingerprint,
        1,
        (),
    )
    scheduling_result = SchedulingReplacementResult(
        generation_id=1,
        scheduling_version=1,
        rebuild_event_id=601,
        scheduling_receipt_id=602,
        assignment_resolution=AssignmentIdentityResolution(
            {f"{case_no}:g1:a1": 31}
        ),
    )

    MySqlPayrollAssignmentImpactPort(db).persist_assignment_plan(
        noop_impact, context, scheduling_result
    )

    row = dict(
        db.conn.execute(
            "SELECT * FROM assignment_payroll_rate_snapshots WHERE assignment_id = 31"
        ).fetchone()
    )
    assert row["policy_version"] == 8
    assert row["hourly_rate_ntd"] == 420
    assert row["source_identity_status"] == "case-policy"

    segments = (
        EffectiveAssignmentSegment(
            31, 10, 1, 2, date(2027, 1, 18), date(2027, 1, 19),
            (date(2027, 1, 18), date(2027, 1, 19)),
        ),
    )
    workflow = _actual_start_workflow_over_sqlite(
        db, case_no=case_no, generation_number=1, segments=segments
    )
    preview = workflow.preview(case_no, date(2027, 1, 25))
    assert preview.can_apply is True
    assert preview.fingerprint is not None

    receipt = workflow.apply(
        ActualStartApplyRequest(
            case_no,
            date(2027, 1, 25),
            ExpectedVersion(1),
            ExpectedVersion(1),
            preview.fingerprint,
            IdempotencyKey("actual-start-after-assign-1"),
            ActorContext("admin"),
            "confirm start",
            CorrelationId("corr-actual-start-2"),
        )
    )
    assert receipt.official_service_day_count == 2


def test_resolve_actual_start_rate_snapshots_falls_back_to_case_policy_and_rejects_when_missing() -> None:
    db = _SqliteMySqlConnection()
    case_no = "CASE-FALLBACK"
    _seed_case(db, case_no=case_no, policy_version=9, policy_kind="municipal", hourly_rate_ntd=450)
    assignment = AssignmentCandidate(
        candidate_key=f"{case_no}:g2:a1",
        source_assignment_id=41,
        staff_id=10,
        sequence=1,
        assigned_start_date=date(2027, 1, 25),
        assigned_end_date=date(2027, 1, 26),
        service_dates=(date(2027, 1, 25), date(2027, 1, 26)),
        actual_hours=16,
    )

    with db.cursor() as cursor:
        resolved = resolve_actual_start_rate_snapshots(
            cursor, (assignment,), lock=False, case_no=case_no
        )
        assert resolved[assignment.candidate_key][0]["hourly_rate_ntd"] == 450
        assert resolved[assignment.candidate_key][1] == "case-policy"

        loaded = load_actual_start_source_rate_snapshots(
            cursor, (assignment,), lock=False, case_no=case_no
        )
        assert loaded[41]["hourly_rate_ntd"] == 450

        command = SchedulingReplacementCommand(
            candidate=SchedulingGenerationCandidate(
                case_no=case_no,
                generation_number=2,
                expected_aggregate_version=1,
                resulting_aggregate_version=2,
                cancelled_assignment_ids=(41,),
                assignments=(assignment,),
                buffers=(),
            ),
            command_family="orders_actual_start_rebuild",
            expected_order_version=1,
            command_fingerprint=PreviewFingerprint("a" * 64),
            preview_fingerprint=PreviewFingerprint("b" * 64),
            idempotency_key=IdempotencyKey("carry-fallback-1"),
            actor=ActorContext("admin"),
            reason="carry fallback",
            correlation_id=CorrelationId("corr-carry-fallback"),
        )
        result = SimpleNamespace(
            assignment_resolution=AssignmentIdentityResolution(
                {assignment.candidate_key: 401}
            )
        )
        persist_actual_start_rate_snapshot_carry(cursor, command, result)

    saved = dict(
        db.conn.execute(
            "SELECT * FROM assignment_payroll_rate_snapshots WHERE assignment_id = 401"
        ).fetchone()
    )
    assert saved["hourly_rate_ntd"] == 450
    assert saved["source_identity_status"] == "case-policy"

    db_missing = _SqliteMySqlConnection()
    _seed_case(db_missing, case_no="CASE-MISSING", seed_case_policy=False)
    missing_assignment = AssignmentCandidate(
        candidate_key="CASE-MISSING:g2:a1",
        source_assignment_id=51,
        staff_id=10,
        sequence=1,
        assigned_start_date=date(2027, 1, 25),
        assigned_end_date=date(2027, 1, 25),
        service_dates=(date(2027, 1, 25),),
        actual_hours=8,
    )
    with db_missing.cursor() as cursor:
        with pytest.raises(ValueError, match="actual_start_rate_snapshot_missing_or_ambiguous"):
            resolve_actual_start_rate_snapshots(
                cursor, (missing_assignment,), lock=False, case_no="CASE-MISSING"
            )


def test_persist_missing_generation_rate_snapshots_parses_prefixed_lineage_without_case_policy() -> None:
    db = _SqliteMySqlConnection()
    case_no = "G05-PREFIX"
    _seed_case(db, case_no=case_no, seed_case_policy=False)
    db.conn.execute(
        "INSERT INTO case_staff_assignments "
        "(id, case_no, generation_id, candidate_key, staff_id, assignment_sequence, status) "
        "VALUES (2, ?, 1, 'G05-PREFIX:g1:a1', 10, 1, 'replaced'), "
        "       (3, ?, 2, 'G05-PREFIX:g2:a1', 10, 1, 'planned')",
        (case_no, case_no),
    )
    db.conn.execute(
        "INSERT INTO assignment_payroll_rate_snapshots "
        "(assignment_id, policy_version, policy_kind, hourly_rate_ntd, source_identity_status) "
        "VALUES (2, 1, 'citizen', 350, '一般市民')"
    )
    db.conn.execute(
        "INSERT INTO scheduling_rebuild_lineage "
        "(rebuild_event_id, old_assignment_identity, new_assignment_id, new_generation_id, lineage_ordinal) "
        "VALUES (701, 'assignment:2', 3, 2, 1)"
    )

    with db.cursor() as cursor:
        inserted = persist_missing_generation_rate_snapshots(cursor, 2)

    assert inserted == 1
    saved = dict(
        db.conn.execute(
            "SELECT * FROM assignment_payroll_rate_snapshots WHERE assignment_id = 3"
        ).fetchone()
    )
    assert saved["policy_version"] == 1
    assert saved["hourly_rate_ntd"] == 350
    assert saved["source_identity_status"] == "carried-from:2"


def test_frozen_payroll_impact_skips_missing_snapshot_persistence() -> None:
    db = _SqliteMySqlConnection()
    case_no = "G05-FROZEN"
    _seed_case(db, case_no=case_no, seed_case_policy=False)
    db.conn.execute(
        "INSERT INTO case_staff_assignments "
        "(id, case_no, generation_id, candidate_key, staff_id, assignment_sequence, status) "
        "VALUES (10, ?, 2, 'G05-FROZEN:g2:a1', 20, 1, 'planned')",
        (case_no,),
    )
    fingerprint = fingerprint_payload({"mode": "accounting_frozen", "case": case_no})
    frozen_impact = AssignmentPlanDomainImpact(
        1, 1, fingerprint, (), FrozenPayrollAssignmentPayload()
    )
    context = AssignmentPlanPersistenceContext(
        IdempotencyKey("frozen-noop-1"),
        ActorContext("admin"),
        "frozen leave substitute",
        CorrelationId("corr-frozen-noop-1"),
        fingerprint,
        fingerprint,
        1,
        (),
    )
    scheduling_result = SchedulingReplacementResult(
        generation_id=2,
        scheduling_version=2,
        rebuild_event_id=801,
        scheduling_receipt_id=802,
        assignment_resolution=AssignmentIdentityResolution({f"{case_no}:g2:a1": 10}),
    )

    MySqlPayrollLeaveImpactPort(db).persist_leave_substitution(
        frozen_impact, context, scheduling_result
    )
    MySqlPayrollAssignmentImpactPort(db).persist_assignment_plan(
        frozen_impact, context, scheduling_result
    )

    rows = db.conn.execute(
        "SELECT * FROM assignment_payroll_rate_snapshots WHERE assignment_id = 10"
    ).fetchall()
    assert rows == []
