"""R-04 retires nominal service dates in the same committed native replacement UoW."""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from hashlib import sha256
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
        cursor.execute(
            "INSERT INTO caregiver_availability_lock_events(lock_id,event_type,event_key,actor,payload) "
            "VALUES(%s,'lock_acquired',%s,'synthetic',JSON_OBJECT())", (lock_id, f"seed-lock:{case}"),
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
