"""R-04 retires nominal service dates in the same committed native replacement UoW."""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.scheduling.service_before_replacement import ReplacementRootIdentity, ReplacementRootKind, ReplacementScenario
from infrastructure.mysql.matching_successor_persistence_adapter import MatchingSuccessorPersistenceAdapter
from infrastructure.mysql.replacement_matching_query import candidate_matching_blocker
from infrastructure.mysql.segmented_availability_repository import MySqlSegmentedAvailabilityFactsRepository
from infrastructure.mysql.service_before_replacement_repository import MySqlServiceBeforeReplacementRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import CorrelationId
from subsystems.scheduling import candidate_contact_pool_workflow
from subsystems.scheduling.service_before_replacement_workflow import (
    ReplacementApplyStatus,
    ServiceBeforeReplacementQueryRequest,
    ServiceBeforeReplacementWorkflow,
)


# Reuse the guarded localhost-only fresh-schema fixture and canonical native
# replacement source fixture instead of having a second way of seeding lineage.
_DISPOSABLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"))
disposable_database = _DISPOSABLE["disposable_database"]


@pytest.fixture(scope="module")
def replacement_seed():
    return runpy.run_path(str(Path(__file__).resolve().parents[3] / (
        "domains/scheduling/subsystems/scheduling/modules/service-before-replacement/"
        "integration/test_service_before_replacement_mysql_adapter.py"
    )))


def test_native_r04_clears_dates_and_opens_candidate_matching_in_mysql(disposable_database, replacement_seed, monkeypatch):
    case = "R04-" + uuid4().hex[:20]
    day = date(2026, 8, 31)
    service_day = date(2026, 9, 1)
    clock = FixedBusinessClock(datetime(2026, 8, 31, 12, tzinfo=TAIPEI_TIME_ZONE))
    monkeypatch.setattr("infrastructure.mysql.replacement_matching_query.SystemBusinessClock", lambda: clock)
    with closing(pymysql.connect(**disposable_database)) as connection:
        source, prior_event = replacement_seed["_seed_prerequisites"](connection, case)
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='訂單成立',start_date=%s,end_date=%s,actual_start_date=%s,"
                "service_days=1,service_hours_per_day=8,service_start_time='08:00:00',"
                "service_end_time='16:00:00',service_end_day_offset=0 WHERE case_no=%s",
                (service_day, service_day, service_day, case),
            )
            cursor.execute("UPDATE clients SET service_type='連續服務' WHERE case_no=%s", (case,))
            cursor.execute("SELECT effective_generation_id FROM scheduling_aggregates WHERE case_no=%s", (case,))
            generation_id = cursor.fetchone()["effective_generation_id"]
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic former R04 caregiver')")
            former_staff = cursor.lastrowid
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,generation_id,"
                "assigned_start_date,assigned_end_date,status) VALUES(%s,%s,1,%s,%s,%s,'planned')",
                (case, former_staff, generation_id, service_day, service_day),
            )
            assignment_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,effective_marker) "
                "VALUES(%s,%s,%s,%s,%s,1,1)",
                (case, former_staff, assignment_id, generation_id, service_day),
            )
            schedule_id = cursor.lastrowid
            # Keep the active recommendation, lock and LINE interaction
            # alongside the zero-actual-service official assignment.
            plan_id, lock_id = _seed_matching_plan(
                cursor, case, former_staff, service_day, status="accepted", with_lock=True,
            )
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic new R04 candidate')")
            new_staff = cursor.lastrowid
            assert candidate_matching_blocker(cursor, case, as_of_date=day) == "candidate_matching_assignment_present"
            assert candidate_matching_blocker(cursor, case, as_of_date=service_day) == "candidate_matching_service_started"
            # Also ensure the native replacement removes the stale nominal end,
            # which independently blocks candidate matching before replacement.
            cursor.execute("UPDATE orders SET actual_end_date=%s WHERE case_no=%s", (service_day, case))
            assert candidate_matching_blocker(cursor, case, as_of_date=day) == "candidate_matching_service_started"
        connection.commit()

        facts = replace(
            replacement_seed["_facts"](case, prior_event),
            scenario=ReplacementScenario.R04,
            current_roots=(
                ReplacementRootIdentity(ReplacementRootKind.EFFECTIVE_GENERATION, f"generation:{generation_id}", case),
                ReplacementRootIdentity(ReplacementRootKind.ASSIGNMENT, f"assignment:{assignment_id}", case),
                ReplacementRootIdentity(ReplacementRootKind.OFFICIAL_SCHEDULE, f"schedule:{schedule_id}", case),
            ),
        )
        workflow = ServiceBeforeReplacementWorkflow(
            MySqlServiceBeforeReplacementRepository(
                connection, MatchingSuccessorPersistenceAdapter(connection),
                facts_loader=lambda _request, *, for_update: facts,
                matching_source_loader=lambda _request, *, for_update: source,
            ),
            lambda: MySqlUnitOfWork(connection),
        )
        preview = workflow.preview(ServiceBeforeReplacementQueryRequest(
            case, ReplacementScenario.R04, CorrelationId(f"correlation:{case}")
        ))
        command = replace(replacement_seed["_command"](case, preview.fingerprint, prior_event), scenario=ReplacementScenario.R04)
        applied = workflow.apply(command)
        replayed = workflow.apply(command)
        assert applied.status is ReplacementApplyStatus.APPLIED
        assert replayed.status is ReplacementApplyStatus.REPLAYED
        assert applied.receipt == replayed.receipt

    # Independent connection sees the update, rather than the uncommitted
    # in-memory candidate, and the original optimistic version increments once.
    with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
        cursor.execute(
            "SELECT status,lifecycle_version,actual_start_date,actual_end_date,start_date,end_date FROM orders WHERE case_no=%s",
            (case,),
        )
        assert cursor.fetchone() == {
            "status": "訂單成立", "lifecycle_version": 1,
            "actual_start_date": None, "actual_end_date": None,
            "start_date": service_day, "end_date": service_day,
        }
        cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan_id,))
        assert cursor.fetchone() == {"status": "superseded", "is_active": None}
        cursor.execute("SELECT status,is_active,released_by FROM caregiver_availability_locks WHERE id=%s", (lock_id,))
        retired_lock = cursor.fetchone()
        assert retired_lock["status"] == "released" and retired_lock["is_active"] is None
        assert retired_lock["released_by"] == command.actor.actor_id
        cursor.execute("SELECT active_marker,released_by FROM caregiver_availability_lock_days WHERE lock_id=%s", (lock_id,))
        assert tuple(cursor.fetchall()) == ({"active_marker": None, "released_by": command.actor.actor_id},)
        cursor.execute("SELECT event_type FROM caregiver_availability_lock_events WHERE lock_id=%s ORDER BY id", (lock_id,))
        assert tuple(row["event_type"] for row in cursor.fetchall()) == ("lock_acquired", "lock_released")
        assert _interaction_statuses(cursor, plan_id) == {"revoked", "consumed"}
        assert candidate_matching_blocker(cursor, case, as_of_date=day) is None
        cursor.execute("SELECT status,effective_marker FROM scheduling_generations WHERE id=%s", (generation_id,))
        assert cursor.fetchone() == {"status": "cancelled", "effective_marker": None}
        # Saving new planned dates may create another empty effective generation.
        # Preserve the actual immutable R-04 receipt and use the same generation
        # transition shape as the Scheduling writer.
        cursor.execute("SELECT effective_generation_id,generation_counter,aggregate_version FROM scheduling_aggregates WHERE case_no=%s", (case,))
        prior = cursor.fetchone()
        next_counter = prior["generation_counter"] + 1
        next_version = prior["aggregate_version"] + 1
        cursor.execute(
            "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,status,effective_marker,created_by,change_reason) "
            "VALUES(%s,%s,%s,'preparing',NULL,'synthetic','planned dates saved')",
            (case, next_counter, next_version),
        )
        next_generation = cursor.lastrowid
        cursor.execute("UPDATE scheduling_generations SET status='cancelled',effective_marker=NULL,cancelled_at=CURRENT_TIMESTAMP WHERE id=%s", (prior["effective_generation_id"],))
        cursor.execute("UPDATE scheduling_generations SET status='effective',effective_marker=1 WHERE id=%s", (next_generation,))
        cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=%s,generation_counter=%s,effective_generation_id=%s WHERE case_no=%s",
                       (next_version, next_counter, next_generation, case))
        readback.commit()
        assert candidate_matching_blocker(cursor, case, as_of_date=day) is None

    # The candidate availability read path uses the same actual SQL gate.
    availability_facts = MySqlSegmentedAvailabilityFactsRepository(
        lambda: pymysql.connect(**disposable_database), candidate_inquiry=True,
    ).load_case_facts(case)
    assert availability_facts["order"]["case_no"] == case
    assert new_staff in {row["id"] for row in availability_facts["staff_rows"]}

    # Exercise the actual candidate add transaction; isolate only the separate
    # coverage computation (the availability repository above is independently read).
    monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: pymysql.connect(**disposable_database))
    monkeypatch.setattr(candidate_contact_pool_workflow, "_require_current_candidate", lambda _case, staff, start, end: {
        "staff_id": staff, "case_period_start": start, "case_period_end": end,
        "required_service_dates": [start], "supported_service_dates": [start], "source_scheduling_version": next_version,
    })
    candidate_contact_pool_workflow.add_candidates(
        case, [{"staff_id": new_staff, "start_date": service_day.isoformat(), "end_date": service_day.isoformat()}],
        "synthetic operator", "r04:new-candidate",
    )
    with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
        cursor.execute(
            "SELECT entry.staff_id FROM caregiver_candidate_contact_entries entry "
            "JOIN caregiver_candidate_contact_pools pool ON pool.id=entry.pool_id "
            "WHERE pool.case_no=%s AND entry.active_marker=1",
            (case,),
        )
        assert tuple(cursor.fetchall()) == ({"staff_id": new_staff},)


def _seed_matching_plan(cursor, case, staff_id, day, *, status="proposed", with_lock=False):
    cursor.execute(
        "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
        "VALUES(%s,1,%s,1,%s,%s,'synthetic')", (case, status, day, day),
    )
    plan_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
        "VALUES(%s,1,%s,%s,%s)", (plan_id, staff_id, day, day),
    )
    segment_id = cursor.lastrowid
    _seed_interactions(cursor, plan_id)
    lock_id = None
    if with_lock:
        cursor.execute(
            "INSERT INTO caregiver_availability_locks(plan_id,status,is_active,created_by) "
            "VALUES(%s,'active',1,'synthetic')", (plan_id,),
        )
        lock_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO caregiver_availability_lock_days(lock_id,segment_id,staff_id,lock_date,active_marker) "
            "VALUES(%s,%s,%s,%s,1)", (lock_id, segment_id, staff_id, day),
        )
        from subsystems.scheduling.availability_lock_helpers import (
            build_acquired_event_payload, normalize_plan_snapshot,
        )
        event_key = f"seed-lock:{case}"
        snapshot = normalize_plan_snapshot(case, plan_id, {
            "id": plan_id, "case_no": case, "status": "proposed", "is_active": 1,
            "start_date": day, "end_date": day,
        }, [{
            "id": segment_id, "plan_id": plan_id, "segment_order": 1, "staff_id": staff_id,
            "assigned_start_date": day, "assigned_end_date": day,
        }])
        payload = build_acquired_event_payload({
            "case_no": case, "plan_id": plan_id, "lock_id": lock_id, "event_key": event_key,
            "actor": "synthetic",
        }, snapshot)
        cursor.execute(
            "INSERT INTO caregiver_availability_lock_events(lock_id,event_type,event_key,actor,payload) "
            "VALUES(%s,'lock_acquired',%s,'synthetic',%s)",
            (lock_id, event_key, json.dumps(payload)),
        )
    return plan_id, lock_id


def _seed_interactions(cursor, plan_id):
    for status in ("active", "consumed"):
        cursor.execute(
            "INSERT INTO matching_line_interactions(token_hash,plan_id,action_scope,recipient_line_user_id,"
            "interaction_status,expires_at_utc,consumed_by_line_user_id,consumed_at_utc) "
            "VALUES(%s,%s,'customer_decision','synthetic',%s,'2030-01-01',%s,%s)",
            (sha256(f"{plan_id}:{status}".encode()).hexdigest(), plan_id, status,
             "synthetic" if status == "consumed" else None,
             "2026-08-01" if status == "consumed" else None),
        )


def _interaction_statuses(cursor, plan_id):
    cursor.execute("SELECT interaction_status FROM matching_line_interactions WHERE plan_id=%s", (plan_id,))
    return {row["interaction_status"] for row in cursor.fetchall()}


def test_native_new_recommendation_revokes_only_replaced_cards(disposable_database, replacement_seed, monkeypatch):
    from subsystems.scheduling import matching_plan_workflow
    from infrastructure.mysql.matching_notification_repository import MySqlMatchingNotificationRepository
    case = "REC-" + uuid4().hex[:20]
    day = date(2026, 9, 1)
    with closing(pymysql.connect(**disposable_database)) as connection:
        replacement_seed["_seed_prerequisites"](connection, case)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET status='洽談中',start_date=%s,end_date=%s WHERE case_no=%s", (day, day, case))
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic old proposed caregiver')")
            original_staff = cursor.lastrowid
            old_plan, _ = _seed_matching_plan(cursor, case, original_staff, day)
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic new proposed caregiver')")
            new_staff = cursor.lastrowid
        connection.commit()
    segments = [{"staff_id": new_staff, "assigned_start_date": day.isoformat(), "assigned_end_date": day.isoformat()}]
    monkeypatch.setattr(matching_plan_workflow, "get_connection", lambda: pymysql.connect(**disposable_database))
    # The recommendation transaction and SQL are real; isolate the unrelated
    # availability search so this case only varies the replaced recommendation.
    monkeypatch.setattr(matching_plan_workflow, "search_segmented_caregiver_availability", lambda **kwargs: {
        "feasibility": "complete", "conflicts": [],
        "complete_combinations": [[
            {"segment_index": index, "staff_id": segment["staff_id"],
             "start_date": segment["assigned_start_date"], "end_date": segment["assigned_end_date"]}
            for index, segment in enumerate(segments)
        ]],
    })
    args = (case, segments, "synthetic", "2026-08-31")
    result = matching_plan_workflow.create_matching_plan_version(*args, facts_port=None, event_key=f"rec:{case}:1")
    assert result["result"] == "created"
    new_plan = result["plan_id"]
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (old_plan,))
        assert cursor.fetchone() == {"status": "superseded", "is_active": None}
        assert _interaction_statuses(cursor, old_plan) == {"revoked", "consumed"}
        _seed_interactions(cursor, new_plan)
        connection.commit()
    replay = matching_plan_workflow.create_matching_plan_version(*args, facts_port=None, event_key=f"rec:{case}:1")
    assert replay["replayed"] and replay["plan_id"] == new_plan
    same = matching_plan_workflow.create_matching_plan_version(*args, facts_port=None, event_key=f"rec:{case}:2")
    assert same["result"] == "existing" and same["plan_id"] == new_plan
    # Controlled reopening is another supersede writer and must revoke the
    # now-obsolete card as well, without modifying the consumed evidence.
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        assert _interaction_statuses(cursor, new_plan) == {"active", "consumed"}
        MySqlMatchingNotificationRepository(connection).retire_for_controlled_reopen(
            case, actor_id="synthetic", cancellation_event_id=1, reopen_event_id=new_plan,
        )
        connection.commit()
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        assert _interaction_statuses(cursor, new_plan) == {"revoked", "consumed"}


@pytest.fixture(scope="module")
def date_seed():
    return runpy.run_path(str(Path(__file__).resolve().parents[3] / (
        "domains/orders/subsystems/orders/integration/test_service_date_confirmation_disposable_mysql.py"
    )))


def _seed_waiting_only(connection, case, day, date_seed, *, projected, stale=False, with_lock=True):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE orders SET status='洽談中',start_date=%s,end_date=%s,actual_start_date=NULL,"
            "actual_end_date=NULL,service_days=1,service_hours_per_day=8,service_start_time='08:00:00',"
            "service_end_time='16:00:00',service_end_day_offset=0 WHERE case_no=%s",
            (day, day, case),
        )
        cursor.execute("UPDATE clients SET service_type='連續服務' WHERE case_no=%s", (case,))
        cursor.execute(
            "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
            "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) "
            "SELECT o.case_no,1,o.lifecycle_version,COALESCE(a.aggregate_version,0),1,%s,1,'synthetic' "
            "FROM orders o LEFT JOIN scheduling_aggregates a ON a.case_no=o.case_no WHERE o.case_no=%s",
            (sha256(case.encode()).hexdigest(), case),
        )
        version_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES(%s,1,%s)",
            (version_id, day),
        )
        cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic waiting caregiver','active')")
        old_staff = cursor.lastrowid
        plan_id, lock_id = _seed_matching_plan(
            cursor, case, old_staff, day - timedelta(days=1) if stale else day,
            status="accepted", with_lock=True,
        )
        if not with_lock:
            # The historic release completed before the late receipt was
            # allocated. The plan is again proposed; there is no live lock.
            from subsystems.scheduling.availability_lock_release_workflow import _persist_released_lock_rows
            _persist_released_lock_rows(cursor, lock_id, plan_id, "synthetic", 1)
            cursor.execute("UPDATE caregiver_matching_plans SET status='proposed' WHERE id=%s", (plan_id,))
            cursor.execute(
                "INSERT INTO caregiver_availability_lock_events(lock_id,event_type,event_key,actor,payload) "
                "VALUES(%s,'lock_released',%s,'synthetic',JSON_OBJECT())",
                (lock_id, f"seed-release:{case}"),
            )
        cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,1)", (case,))
        date_seed["_seed_sync_deposit"](cursor, case, day, projected=projected)
        cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic successor waiting caregiver','active')")
        next_staff = cursor.lastrowid
    connection.commit()
    return plan_id, lock_id, next_staff


def _waiting_finance_snapshot(cursor, case):
    results = []
    for table in (
        "client_finance_accounts", "client_obligation_events", "client_obligations",
        "client_ledger_entries", "client_deposit_settlement_projection",
    ):
        cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s", (case,))
        results.append(tuple(cursor.fetchall()))
    cursor.execute(
        "SELECT a.* FROM client_ledger_obligation_allocations a INNER JOIN client_ledger_entries e "
        "ON e.id=a.ledger_entry_id WHERE e.case_no=%s", (case,),
    )
    results.append(tuple(cursor.fetchall()))
    return tuple(results)


def _assert_waiting_replaced(cursor, case, plan, lock, finance, day):
    cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
    assert cursor.fetchone() == {"status": "superseded", "is_active": None}
    if lock is not None:
        cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
        assert cursor.fetchone() == {"status": "released", "is_active": None}
        cursor.execute("SELECT active_marker FROM caregiver_availability_lock_days WHERE lock_id=%s", (lock,))
        assert tuple(cursor.fetchall()) == ({"active_marker": None},)
        cursor.execute("SELECT event_type FROM caregiver_availability_lock_events WHERE lock_id=%s ORDER BY id", (lock,))
        assert tuple(row["event_type"] for row in cursor.fetchall()) == ("lock_acquired", "lock_released")
    cursor.execute("SELECT event_type FROM caregiver_matching_plan_events WHERE plan_id=%s AND event_type='plan_cancelled'", (plan,))
    assert len(cursor.fetchall()) == 1
    assert _interaction_statuses(cursor, plan) == {"revoked", "consumed"}
    assert _waiting_finance_snapshot(cursor, case) == finance
    cursor.execute("SELECT id FROM case_staff_assignments WHERE case_no=%s", (case,))
    assert not cursor.fetchall()
    assert candidate_matching_blocker(cursor, case, as_of_date=day) is None


@pytest.mark.parametrize("lane", ["no_generation", "empty_generation", "released_then_paid"])
@pytest.mark.parametrize("projected", [False, True])
def test_native_rematch_waiting_deposit_without_m3_package(
    disposable_database, date_seed, projected, lane, monkeypatch,
):
    """Production rematch owns ordinary waiting recommendations with or without generation."""
    from api.dependencies.service_before_replacement import build_service_before_replacement_application
    from api.routes import service_before_replacement as routes
    from infrastructure.mysql.service_before_replacement_loader import ServiceBeforeReplacementSourceUnavailable
    from shared_kernel.identities import ActorContext, IdempotencyKey
    from subsystems.orders.service_before_rematch import RematchApply, ServiceBeforeRematch, ServiceBeforeRematchError

    generation = lane == "empty_generation"
    with_lock = lane != "released_then_paid"
    case = "REMATCH-WAIT-" + uuid4().hex[:14]
    today = date(2026, 8, 31)
    day = date(2026, 9, 1)
    actor = ActorContext("synthetic operator", ("scheduling.replace",))
    with closing(pymysql.connect(**disposable_database)) as connection:
        if generation:
            from infrastructure.mysql.nas_mutations import ensure_nas_procedures
            ensure_nas_procedures(connection)
        date_seed["_seed_order"](connection, case, "洽談中")
        if generation:
            from domains.scheduling.generation import SchedulingGenerationCandidate
            from infrastructure.mysql.scheduling_replacement_writer import persist_scheduling_replacement
            from shared_kernel.fingerprints import fingerprint_payload
            from subsystems.orders.terms_workflow import SchedulingReplacementCommand
            fp = fingerprint_payload({"case": case, "version": 0})
            with MySqlUnitOfWork(connection) as transaction, connection.cursor() as cursor:
                persist_scheduling_replacement(cursor, SchedulingReplacementCommand(
                    SchedulingGenerationCandidate(case, 1, 0, 1, (), (), ()), "orders_terms_rebuild",
                    1, fp, fp, IdempotencyKey(f"gen:{case.lower()}"), actor, "synthetic empty generation",
                    CorrelationId(case), business_today=today,
                ))
                transaction.commit()
        plan, lock, successor = _seed_waiting_only(connection, case, day, date_seed, projected=projected, stale=projected, with_lock=with_lock)
        with connection.cursor() as cursor:
            finance = _waiting_finance_snapshot(cursor, case)
            cursor.execute("SELECT id FROM matching_coordination_package_lineage WHERE case_no=%s", (case,))
            assert not cursor.fetchall()
        generic = build_service_before_replacement_application(connection)
        request = ServiceBeforeReplacementQueryRequest(case, ReplacementScenario.R04, CorrelationId(case))
        with pytest.raises(ServiceBeforeReplacementSourceUnavailable, match="replacement_waiting_requires_rematch"):
            generic.query(request)
        with pytest.raises(ServiceBeforeReplacementSourceUnavailable, match="replacement_waiting_requires_rematch"):
            generic.preview(request)

    # Exercise the same request-scoped composition as the production API.
    monkeypatch.setattr(routes, "get_connection", lambda: pymysql.connect(**disposable_database))
    with closing(routes._rematch_application()) as entry:
        workflow, _repository = next(entry)
        preview = workflow.preview(case, require_unsigned=True)
        assert (preview.scheduling_generation_id is not None) == generation
        assert preview.signed_document_count == 0
        key = f"rematch:{case.lower()}"
        command = RematchApply(case, preview.order_version, preview.fingerprint(), IdempotencyKey(key), actor, CorrelationId(key), require_unsigned=True)
        receipt, replayed = workflow.apply(command)
        assert not replayed and receipt.file_cleanup == "complete"
        assert workflow.apply(command) == (receipt, True)
        assert workflow.result(case, command.idempotency_key) == receipt
        with pytest.raises(ServiceBeforeRematchError, match="service_before_rematch_case_not_found"):
            workflow.preview(case + "-other")

    with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
        _assert_waiting_replaced(cursor, case, plan, lock, finance, today)
        cursor.execute(
            "SELECT id FROM order_lifecycle_state_events WHERE case_no=%s AND trigger_event='service_before_rematch_started'",
            (case,),
        )
        assert len(cursor.fetchall()) == 1
        cursor.execute("SELECT rematch_event_id FROM contract_signback_purge_operations WHERE case_no=%s", (case,))
        assert not cursor.fetchall()
        cursor.execute("SELECT effective_generation_id FROM scheduling_aggregates WHERE case_no=%s", (case,))
        current_generation = cursor.fetchone()["effective_generation_id"]
        assert (current_generation is not None) == generation
        cursor.execute("SELECT id FROM matching_coordination_package_lineage WHERE case_no=%s", (case,))
        assert not cursor.fetchall()

    # Exercise the real candidate-add writer after the rematch; the coverage
    # result is the separate query adapter boundary, not the eligibility SQL.
    monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: pymysql.connect(**disposable_database))
    monkeypatch.setattr(candidate_contact_pool_workflow, "_require_current_candidate", lambda _case, staff, start, end: {
        "staff_id": staff, "case_period_start": start, "case_period_end": end,
        "required_service_dates": [start], "supported_service_dates": [start], "source_scheduling_version": 2 if generation else 0,
    })
    candidate_contact_pool_workflow.add_candidates(
        case, [{"staff_id": successor, "start_date": day.isoformat(), "end_date": day.isoformat()}],
        actor.actor_id, f"rematch-new:{case.lower()}",
    )
    with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
        cursor.execute(
            "SELECT entry.staff_id FROM caregiver_candidate_contact_entries entry "
            "JOIN caregiver_candidate_contact_pools pool ON pool.id=entry.pool_id "
            "WHERE pool.case_no=%s AND entry.active_marker=1", (case,),
        )
        assert tuple(cursor.fetchall()) == ({"staff_id": successor},)


@pytest.mark.parametrize("lane,guard", [
    ("no_generation", "service_lock"),
    ("empty_generation", "in_service"),
    ("released_then_paid", "cancellation"),
])
def test_native_waiting_rematch_refuses_protected_case(disposable_database, date_seed, lane, guard, monkeypatch):
    """An old preview cannot bypass independent lifecycle/service protection."""
    from api.routes import service_before_replacement as routes
    from subsystems.orders.service_before_rematch import RematchApply, ServiceBeforeRematchError
    from shared_kernel.identities import ActorContext, IdempotencyKey
    from domains.scheduling.generation import SchedulingGenerationCandidate
    from infrastructure.mysql.scheduling_replacement_writer import persist_scheduling_replacement
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.orders.terms_workflow import SchedulingReplacementCommand

    case = "REMATCH-PROTECT-" + uuid4().hex[:12]
    day = date(2026, 9, 1)
    today = date(2026, 8, 31)
    actor = ActorContext("synthetic operator")
    with closing(pymysql.connect(**disposable_database)) as connection:
        date_seed["_seed_order"](connection, case, "洽談中")
        if lane == "empty_generation":
            fp = fingerprint_payload({"case": case, "version": 0})
            with MySqlUnitOfWork(connection) as transaction, connection.cursor() as cursor:
                persist_scheduling_replacement(cursor, SchedulingReplacementCommand(
                    SchedulingGenerationCandidate(case, 1, 0, 1, (), (), ()), "orders_terms_rebuild",
                    1, fp, fp, IdempotencyKey(f"gen:{case.lower()}"), actor,
                    "synthetic empty generation", CorrelationId(case), business_today=today,
                ))
                transaction.commit()
        plan, lock, _ = _seed_waiting_only(
            connection, case, day, date_seed, projected=True, with_lock=lane != "released_then_paid",
        )
        with connection.cursor() as cursor:
            finance = _waiting_finance_snapshot(cursor, case)
    monkeypatch.setattr(routes, "get_connection", lambda: pymysql.connect(**disposable_database))
    with closing(routes._rematch_application()) as entry:
        workflow, _ = next(entry)
        preview = workflow.preview(case, require_unsigned=True)
        command = RematchApply(case, preview.order_version, preview.fingerprint(), IdempotencyKey(f"protect:{case.lower()}"),
                               actor, CorrelationId(case), require_unsigned=True)

    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        if guard == "in_service":
            cursor.execute("UPDATE orders SET status='服務中' WHERE case_no=%s", (case,))
            expected = "service_before_rematch_in_service"
        elif guard == "service_lock":
            cursor.execute(
                "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,"
                "actor,business_date,expected_version,idempotency_key,facts_snapshot) "
                "VALUES(%s,'actual_start_confirmed','洽談中','洽談中','synthetic',%s,1,%s,JSON_OBJECT())",
                (case, today, f"start:{case}"),
            )
            cursor.execute(
                "INSERT INTO order_service_data_locks(case_no,lifecycle_event_id,client_settlement_fingerprint,created_by) "
                "VALUES(%s,%s,%s,'synthetic')", (case, cursor.lastrowid, sha256(case.encode()).hexdigest()),
            )
            expected = "service_before_rematch_in_service"
        else:
            cursor.execute(
                "INSERT INTO order_lifecycle_control_events(case_no,control_type,control_key,scope,action,"
                "actor,reason,expected_version,idempotency_key,payload_hash,payload_snapshot) "
                "VALUES(%s,'cancellation','order_cancelled','order','activate','synthetic','fixture',1,%s,SHA2('{}',256),JSON_OBJECT())",
                (case, f"control:{case}"),
            )
            cursor.execute(
                "INSERT INTO order_lifecycle_control_state(case_no,control_type,control_key,scope,state,"
                "current_event_id,reason,changed_by) VALUES(%s,'cancellation','order_cancelled','order','active',%s,'fixture','synthetic')",
                (case, cursor.lastrowid),
            )
            expected = "service_before_rematch_case_closed"
        connection.commit()

    with closing(routes._rematch_application()) as entry:
        workflow, _ = next(entry)
        with pytest.raises(ServiceBeforeRematchError, match=expected):
            workflow.preview(case, require_unsigned=True)
        with pytest.raises(ServiceBeforeRematchError, match=expected):
            workflow.apply(command)
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        assert _waiting_finance_snapshot(cursor, case) == finance
        cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
        assert cursor.fetchone() == {"status": "proposed" if lane == "released_then_paid" else "accepted", "is_active": 1}
        cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
        assert cursor.fetchone() == ({"status": "released", "is_active": None} if lane == "released_then_paid"
                                     else {"status": "active", "is_active": 1})
        assert _interaction_statuses(cursor, plan) == {"active", "consumed"}


@pytest.mark.parametrize("protection", ["commitment", "external_session", "assignment"])
def test_native_unsigned_rematch_preview_cannot_purge_new_protection(disposable_database, date_seed, protection, monkeypatch):
    """An approval for recommendation retirement cannot become a signing purge."""
    from api.routes import service_before_replacement as routes
    from shared_kernel.identities import ActorContext, IdempotencyKey
    from subsystems.orders.service_before_rematch import RematchApply, ServiceBeforeRematchError

    case = "UNSIGNED-RACE-" + uuid4().hex[:12]
    day = date(2026, 9, 1)
    actor = ActorContext("synthetic operator")
    with closing(pymysql.connect(**disposable_database)) as connection:
        date_seed["_seed_order"](connection, case, "洽談中")
        plan, lock, next_staff = _seed_waiting_only(connection, case, day, date_seed, projected=True)
        with connection.cursor() as cursor:
            finance = _waiting_finance_snapshot(cursor, case)
    monkeypatch.setattr(routes, "get_connection", lambda: pymysql.connect(**disposable_database))
    with closing(routes._rematch_application()) as entry:
        workflow, _ = next(entry)
        preview = workflow.preview(case, require_unsigned=True)
        command = RematchApply(
            case, preview.order_version, preview.fingerprint(), IdempotencyKey(f"unsigned:{case.lower()}"),
            actor, CorrelationId(case), require_unsigned=True,
        )
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        if protection == "commitment":
            cursor.execute(
                "INSERT INTO precontract_service_commitments(case_no,matching_plan_id,commitment_key,"
                "plan_snapshot_sha256,created_by) VALUES(%s,%s,%s,%s,'synthetic')",
                (case, plan, f"commitment:{case}", sha256(case.encode()).hexdigest()),
            )
            expected = "service_before_rematch_signing_protected"
        elif protection == "external_session":
            cursor.execute(
                "INSERT INTO contract_external_signing_sessions(external_signing_session_id,case_no,matching_plan_id,"
                "current_document_set_sha256,activated_by_actor) VALUES(%s,%s,%s,%s,'synthetic')",
                ("ces_" + uuid4().hex, case, plan, sha256(case.encode()).hexdigest()),
            )
            expected = "service_before_rematch_signing_protected"
        else:
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) "
                "VALUES(%s,%s,1,%s,%s,'planned')",
                (case, next_staff, day, day),
            )
            expected = "service_before_rematch_assignment_present"
        connection.commit()
    with closing(routes._rematch_application()) as entry:
        workflow, _ = next(entry)
        with pytest.raises(ServiceBeforeRematchError, match=expected):
            workflow.preview(case, require_unsigned=True)
        with pytest.raises(ServiceBeforeRematchError, match=expected):
            workflow.apply(command)
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        assert _waiting_finance_snapshot(cursor, case) == finance
        cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
        assert cursor.fetchone() == {"status": "accepted", "is_active": 1}
        cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
        assert cursor.fetchone() == {"status": "active", "is_active": 1}
        assert _interaction_statuses(cursor, plan) == {"active", "consumed"}
        cursor.execute("SELECT id FROM order_lifecycle_state_events WHERE case_no=%s AND trigger_event='service_before_rematch_started'", (case,))
        assert not cursor.fetchall()
        cursor.execute("SELECT rematch_event_id FROM contract_signback_purge_operations WHERE case_no=%s", (case,))
        assert not cursor.fetchall()
