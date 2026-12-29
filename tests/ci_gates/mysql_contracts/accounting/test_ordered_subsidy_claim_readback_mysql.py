"""Read historical claims and the active Government period source with real MySQL."""
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
from infrastructure.mysql.government_subsidy_repository import MySqlGovernmentSubsidyRepository
from infrastructure.mysql.ordered_government_subsidy_source import load_ordered_subsidy_source
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload

_DISPOSABLE = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
disposable_database = _DISPOSABLE["disposable_database"]


def _seed(cursor, reverse, *, revision=1):
    case = "SYNTH-GOV-" + uuid4().hex[:12]
    start = date(2026, 12, 10)
    dates = tuple(start + timedelta(days=i) for i in range(44))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    subsidy = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                              HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), subsidy))
    if reverse:
        plans = tuple(reversed(plans))
    cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                   "VALUES(%s,'Synthetic subsidy','補助市民','連續服務')", (case,))
    client = cursor.lastrowid
    cursor.execute("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                   "actual_start_date,actual_end_date,service_days,service_hours_per_day,requires_cooking,"
                   "floor_fee,service_start_time,service_end_time,service_end_day_offset) "
                   "VALUES(%s,%s,'訂單完成',1,%s,%s,%s,%s,44,%s,0,0,'08:00:00',%s,0)",
                   (case, client, start, dates[-1], start, dates[-1], plans[0].daily_hours,
                    "16:00:00" if reverse else "21:00:00"))
    _append_case_pricing_event(cursor, case, 0, ordered_plans_payload(subsidy, plans),
                              "synthetic", "Historical readback fixture", terms_order_version=1)
    cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                   "status,effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'synthetic','fixture')",
                   (case,))
    generation = cursor.lastrowid
    cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) "
                   "VALUES(%s,1,1,%s)", (case, generation))

    offset = 0
    for sequence, plan in enumerate(plans, start=1):
        plan_dates = dates[offset:offset + plan.service_days]
        offset += plan.service_days
        cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic subsidy caregiver','active')")
        staff = cursor.lastrowid
        cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,"
                       "assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,%s,%s,%s,'completed')",
                       (case, generation, staff, sequence, plan_dates[0], plan_dates[-1]))
        assignment = cursor.lastrowid
        cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                           "is_work_day,effective_marker) VALUES(%s,%s,%s,%s,%s,1,1)",
                           [(case, staff, assignment, generation, day) for day in plan_dates])
        if plan.terms.rule is IdentityRule.SOCIAL:
            eligible_assignment, eligible_staff, eligible_end = assignment, staff, plan_dates[-1]
    # Imported evidence only: no retired claim-create or approval application
    # is reopened. Frozen claimed volume is 120h, not first-plan duration.
    year, quarter = eligible_end.year, (eligible_end.month - 1) // 3 + 1
    cursor.execute("INSERT INTO subsidy_claim_batches(application_year,quarter,revision,status,requested_amount,"
                   "approved_amount,paid_amount,submitted_at,approved_at) "
                   "VALUES(%s,%s,%s,'approved',36000,36000,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                   (year, quarter, revision))
    batch = cursor.lastrowid
    cursor.execute("INSERT INTO subsidy_claim_batch_items(batch_id,case_no,assignment_id,staff_id,claimed_hours,"
                   "unit_price,requested_amount,approved_amount) VALUES(%s,%s,%s,%s,120,300,36000,36000)",
                   (batch, case, eligible_assignment, eligible_staff))
    cursor.execute("INSERT INTO government_subsidy_batch_accounts(batch_id,aggregate_version,requested_total_ntd,"
                   "approved_total_ntd,net_allocated_ntd,outstanding_ntd,status) "
                   "VALUES(%s,1,36000,36000,0,36000,'approved')", (batch,))
    return case, generation, eligible_assignment, eligible_staff, eligible_end, dates[-1], batch


def _source(cursor, case):
    cursor.execute("SELECT * FROM orders WHERE case_no=%s", (case,))
    return load_ordered_subsidy_source(cursor, cursor.fetchone())


@pytest.mark.parametrize("reverse", [False, True])
def test_existing_segmented_claim_and_period_readback_follow_financial_basis(disposable_database, reverse):
    with closing(pymysql.connect(**disposable_database)) as conn:
        with conn.cursor() as cursor:
            case, gen, assignment, staff, eligible_end, original_end, batch = _seed(cursor, reverse)
            source = _source(cursor, case)
            assert source.projection.service_end == eligible_end
            assert source.projection.covered_hours == 120
            assert source.projection.amount_ntd == 36000
        conn.commit()
        repository = MySqlGovernmentSubsidyRepository(conn)
        frozen = repository.load_batch(batch, lock=False)
        assert repository.load_batch(batch, lock=True) == frozen
        assert frozen.items[0].assignment_id == assignment
        assert frozen.items[0].claimed_hours == 120
        assert frozen.items[0].requested_amount_ntd.amount == 36000
        conn.commit()

        target = date(2027, 4, 2)
        original = {"service_date": eligible_end.isoformat(), "staff_id": staff, "hours_override": None}
        split = [{"service_date": day.isoformat(), "staff_id": staff, "hours_override": 4}
                 for day in (eligible_end, target)]
        with conn.cursor() as cursor:
            cursor.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE generation_id=%s AND work_date=%s",
                           (gen, eligible_end))
            cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                               "is_work_day,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,%s,1,1,4)",
                               [(case, staff, assignment, gen, day) for day in (eligible_end, target)])
            cursor.execute("UPDATE orders SET actual_end_date=%s WHERE case_no=%s", (target, case))
            cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=2 WHERE case_no=%s", (case,))
            cursor.execute("INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,"
                           "actor_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s)",
                           (case, case + ":split", "a"*64, json.dumps({
                               "removed": [original], "inserted": split,
                               "scheduling_version": 2, "confirmed_version": None,
                           })))
            split_id = cursor.lastrowid
            during = _source(cursor, case)
            assert during.projection == source.projection
            assert during.assignment_projection(assignment) == source.assignment_projection(assignment)
        conn.commit()
        assert repository.load_batch(batch, lock=True) == frozen
        period_ends = MySqlGovernmentSubsidyPeriodRepository(conn).candidate_end_dates(target)
        assert eligible_end in period_ends and target not in period_ends
        conn.commit()

        with conn.cursor() as cursor:
            cursor.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE generation_id=%s "
                           "AND work_date IN(%s,%s) AND service_hours_override=4",
                           (gen, eligible_end, target))
            cursor.execute("UPDATE staff_schedule SET effective_marker=1 WHERE generation_id=%s "
                           "AND work_date=%s AND service_hours_override IS NULL", (gen, eligible_end))
            cursor.execute("UPDATE orders SET actual_end_date=%s WHERE case_no=%s", (original_end, case))
            cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=3 WHERE case_no=%s", (case,))
            cursor.execute("INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,"
                           "actor_id,reverse_receipt_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s,%s)",
                           (case, case + ":reverse", "b"*64, split_id, json.dumps({
                               "removed": split, "inserted": [original],
                               "scheduling_version": 3, "confirmed_version": None,
                           })))
            assert _source(cursor, case).projection == source.projection
        conn.commit()
        assert repository.load_batch(batch, lock=False) == frozen


@pytest.mark.parametrize("reverse,shortened,covered", [(False, 29, 40), (True, 14, 112)])
def test_ordered_subsidy_period_readback_requires_matching_shortening_receipt(disposable_database, reverse, shortened, covered):
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

    with closing(pymysql.connect(**disposable_database)) as conn:
        with conn.cursor() as cursor:
            case, gen, _, _, _, _, _ = _seed(cursor, reverse, revision=2)
            # Imported synthetic post-change facts; the production selector
            # must still reject the shorter schedule until its real-shaped
            # owner receipt proves the current service_days.
            end = date(2026, 12, 10) + timedelta(days=shortened - 1)
            cursor.execute("UPDATE orders SET service_days=%s,actual_end_date=%s,lifecycle_version=2 "
                           "WHERE case_no=%s", (shortened, end, case))
            cursor.execute("UPDATE staff_schedule SET effective_marker=NULL WHERE generation_id=%s "
                           "AND work_date>%s", (gen, end))
            cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=2 WHERE case_no=%s", (case,))
            with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
                _source(cursor, case)
            cursor.execute("INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,"
                           "after_status,actor,business_date,expected_version,idempotency_key,facts_snapshot) "
                           "VALUES(%s,'synthetic_terms','服務中','訂單完成','synthetic',%s,1,%s,'{}')",
                           (case, end, case + ":life"))
            lifecycle = cursor.lastrowid
            cursor.execute("INSERT INTO order_terms_change_events(case_no,expected_order_version,"
                           "resulting_order_version,preview_fingerprint,idempotency_key,actor,reason,"
                           "correlation_id,before_terms,after_terms) "
                           "VALUES(%s,1,2,%s,%s,'synthetic','fixture',%s,%s,%s)",
                           (case, "a"*64, case + ":terms", case, json.dumps({"service_days": 44}),
                            json.dumps({"service_days": shortened})))
            event = cursor.lastrowid
            cursor.execute("INSERT INTO order_terms_apply_receipts(idempotency_key,command_fingerprint,"
                           "preview_fingerprint,case_no,order_terms_event_id,lifecycle_event_id,"
                           "order_version,scheduling_version,scheduling_generation,lifecycle_status,"
                           "service_data_lock_formed,correlation_id,result_snapshot) "
                           "VALUES(%s,%s,%s,%s,%s,%s,2,2,1,'訂單完成',0,%s,'{}')",
                           (case + ":receipt", "b"*64, "a"*64, case, event, lifecycle, case))
            projected = _source(cursor, case).projection
            assert projected.covered_hours == covered
            assert projected.service_end == end
        conn.commit()
        assert query_case_subsidy_amount(conn, case).amount_ntd == covered * 300
        assert end in MySqlGovernmentSubsidyPeriodRepository(conn).candidate_end_dates(end)
