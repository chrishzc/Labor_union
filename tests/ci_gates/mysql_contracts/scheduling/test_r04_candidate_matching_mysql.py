"""R-04 retires nominal service dates in the same committed native replacement UoW."""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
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
