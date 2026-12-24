"""Candidate formal-date readback: actual isolated MySQL owner; no mutation command."""

from __future__ import annotations

from datetime import date

import pytest

from scripts.bootstrap_disposable_mysql_schema import bootstrap
from tests.domains.orders.subsystems.orders.integration.test_service_date_confirmation_disposable_mysql import (
    DATABASE, _arguments, _connect, _owner_snapshot, _seed_order, _workflow,
)

pytestmark = pytest.mark.skipif(
    not DATABASE, reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


@pytest.mark.parametrize(
    ("status", "assignment_status", "started", "suffix"),
    [
        ("訂單成立", "planned", False, "before"),
        ("服務中", "active", True, "started"),
    ],
)
def test_candidate_formal_dates_remain_readonly_and_separate_from_planned_confirmation(
    status, assignment_status, started, suffix,
):
    from api.routes.order_terms import _query_payload
    from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository

    database = f"{DATABASE}_candidate_formal_{suffix}"
    bootstrap(_arguments(database))
    case_no = f"CANDIDATE-FORMAL-{suffix}"
    dates = (date(2026, 9, 3), date(2026, 9, 4))
    connection = _connect(database)
    try:
        _seed_order(connection, case_no, status)
        with connection.cursor() as cursor:
            if started:
                cursor.execute(
                    "UPDATE orders SET actual_start_date=%s WHERE case_no=%s",
                    (dates[0], case_no),
                )
            cursor.execute(
                "INSERT INTO staff(name,status) VALUES (%s,'active')",
                (f"{case_no} caregiver",),
            )
            staff_id = int(cursor.lastrowid)
            cursor.execute(
                "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                "status,effective_marker,created_by,change_reason) VALUES (%s,1,1,'effective',1,'fixture','formal fixture')",
                (case_no,),
            )
            generation_id = int(cursor.lastrowid)
            cursor.execute(
                "UPDATE scheduling_aggregates SET aggregate_version=1,generation_counter=1,"
                "effective_generation_id=%s WHERE case_no=%s",
                (generation_id, case_no),
            )
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                "assignment_sequence,assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                "VALUES (%s,%s,%s,%s,1,%s,%s,0,%s)",
                (case_no, generation_id, f"{case_no}-assignment", staff_id, dates[0], dates[-1], assignment_status),
            )
            assignment_id = int(cursor.lastrowid)
            for day in dates:
                cursor.execute(
                    "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,"
                    "work_date,is_work_day,is_double_pay,effective_marker) VALUES (%s,%s,%s,%s,%s,1,0,1)",
                    (case_no, staff_id, assignment_id, generation_id, day),
                )
        connection.commit()
        before = _owner_snapshot(connection, case_no)
        assert before["versions"] == before["days"] == before["receipts"] == ()
        assert before["generations"] == ((1, "effective", 1),)
        assert before["schedule"] == tuple((day, 1, 1) for day in dates)
    finally:
        connection.close()

    # These are the owner queries the candidate date view already uses. They
    # must expose persisted formal workdays without inventing planned dates.
    for _ in range(2):
        connection = _connect(database)
        try:
            facts = _workflow(connection).query(case_no)
            terms = MySqlOrderTermsRepository(connection).load_for_query(case_no)
            payload = _query_payload(terms)
            assert payload["scheduling_generation"] == 1
            assert payload["confirmed_service_dates"] == []
            assert payload["assignments"] == [{
                "assignment_id": assignment_id,
                "staff_id": staff_id,
                "service_days": len(dates),
                "service_dates": list(dates),
            }]
            assert facts.current_version is None
            assert facts.current_dates == ()
            assert facts.effective_service_dates == dates
            assert _owner_snapshot(connection, case_no) == before
        finally:
            connection.close()
