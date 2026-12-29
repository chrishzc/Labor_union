"""Disposable native Step5 source and Terms generation/confirmation write readback.

The actual Terms Preview/Apply monetary workflow is independently exercised in
invariants/orders/test_adjusted_terms_shortening.py. Here the new immutable
slice receipt and both physical writers run on the actual MySQL schema.
"""
from contextlib import closing
from dataclasses import replace
from datetime import date, time, timedelta
from decimal import Decimal as D
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import uuid4

import pymysql
import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan, ServicePricingPlanChoice
from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule, HourlyRates
from domains.orders.service_date_confirmation import AdjustedConfirmedServiceDateCandidate
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from domains.orders.terms_adjusted_shortening import build_adjusted_shortening
from domains.payroll.calculation import allocate_original_floor_fee
from domains.scheduling.generation import EffectiveAssignmentSegment, SchedulingGenerationFacts
from domains.scheduling.leave_substitution import OfficialScheduleFact
from domains.scheduling.service_date_adjustment import AdjustmentTarget
from infrastructure.mysql.leave_financial_slices import load_initial_ordered_leave_slices
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from infrastructure.mysql.scheduling_replacement_writer import persist_scheduling_replacement
from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
from infrastructure.mysql.service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
from infrastructure.mysql.terms_financial_slices import load_terms_financial_slices
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import SchedulingReplacementCommand
from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentIntent, ServiceDateAdjustmentWorkflow


disposable_database = runpy.run_path(str(Path(__file__).resolve().parents[1] /
    "accounting/test_historical_detail_payroll_mysql.py"))["disposable_database"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", ["split","merge"])
def test_native_adjusted_terms_preserves_scoped_source_and_effective_rows(disposable_database, reverse, kind):
    case = "SYNTH-ADJ-TERMS-" + uuid4().hex[:12]
    start = date(2027, 5, 3)
    dates = tuple(start+timedelta(days=i*2) for i in range(4))
    base = 8 if kind=="split" else 4
    selfpay = CasePricingTerms("非市民",IdentityRule.NON_CITIZEN,D(0),HourlyRates(0,350),HourlyRates(0,320))
    subsidy = CasePricingTerms("一般市民",IdentityRule.CITIZEN,D(40),HourlyRates(300,350),HourlyRates(300,300),daily_subsidy_hours=D(4))
    plans=(ServicePricingPlan(2,D(base),selfpay),ServicePricingPlan(2,D(base),subsidy))
    if reverse:
        plans=plans[::-1]
    terms=OrderTerms(start,4,base,MoneyNTD(0),ServiceTimeTerms(time(8),time(8+base),0),
        ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(p) for p in plans))
    shorter=(plans[0],replace(plans[1],service_days=1))
    proposed=replace(terms,service_days=3,service_day_quotas=tuple(p.quota for p in shorter),
        ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(p) for p in shorter))
    with closing(pymysql.connect(**disposable_database)) as connection:
        ensure_nas_procedures(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                "VALUES(%s,'Synthetic adjusted Terms','一般市民','連續服務')",(case,))
            client=cursor.lastrowid
            cursor.execute("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                "service_days,service_hours_per_day,floor_fee,service_start_time,service_end_time,"
                "service_end_day_offset,actual_start_date,actual_end_date) VALUES(%s,%s,'服務中',0,%s,%s,4,%s,0,"
                "'08:00:00',%s,0,%s,%s)",(case,client,start,dates[-1],base,terms.service_time.end_time,start,dates[-1]))
            _append_case_pricing_event(cursor,case,0,ordered_plans_payload(subsidy,plans),"synthetic","bound quota",terms_order_version=0)
            cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic adjusted caregiver','active')")
            staff=cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                "status,effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'synthetic','fixture')",(case,))
            generation=cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id)"
                " VALUES(%s,1,1,%s)",(case,generation))
            cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                "assignment_sequence,assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                "VALUES(%s,%s,%s,%s,1,%s,%s,0,'active')",(case,generation,case+":a1",staff,start,dates[-1]))
            assignment=cursor.lastrowid
            cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                "is_work_day,is_double_pay,effective_marker) VALUES(%s,%s,%s,%s,%s,1,0,1)",
                [(case,staff,assignment,generation,day) for day in dates])
            cursor.executemany("INSERT INTO scheduling_effective_occupancy(staff_id,occupancy_date,generation_id,assignment_id,occupancy_type)"
                " VALUES(%s,%s,%s,%s,'assignment_interval')",
                [(staff,day,generation,assignment) for day in dates])
        connection.commit()
        step5=ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection),lambda:MySqlUnitOfWork(connection))
        intent=(ServiceDateAdjustmentIntent((dates[0],),(AdjustmentTarget(dates[0],staff),AdjustmentTarget(dates[0]+timedelta(days=1),staff)))
            if kind=="split" else ServiceDateAdjustmentIntent(dates[:2],(AdjustmentTarget(dates[0],staff),)))
        before=step5.query(case)
        quote=step5.preview(case,intent)
        adjustment=step5.apply(case,intent,versions=before.versions,preview_fingerprint=quote.fingerprint,key=case+":adjust",actor="synthetic")
        current=step5.query(case)
        with connection.cursor() as cursor:
            cursor.execute("SELECT id,work_date,service_hours_override FROM staff_schedule WHERE generation_id=%s "
                "AND effective_marker=1 AND is_work_day=1 ORDER BY work_date",(generation,))
            schedules=tuple(OfficialScheduleFact(row["id"],assignment,staff,row["work_date"],service_hours_override=row["service_hours_override"]) for row in cursor.fetchall())
            order=OrderAggregateFacts(case,current.order_version,terms,False,subsidy.identity_name)
            slices=load_initial_ordered_leave_slices(cursor,order,generation,schedules,lock=True)
            assert slices and sum(part.hours for part in slices)==4*base
            days=tuple(row.work_date for row in schedules)
            overrides=tuple((row.work_date,row.service_hours_override) for row in schedules if row.service_hours_override is not None)
            segment=EffectiveAssignmentSegment(assignment,staff,1,len(days),days[0],days[-1],days,overrides,date_adjusted=True)
            facts=SimpleNamespace(order=order,scheduling=SchedulingGenerationFacts(case,current.scheduling_version,1,(segment,),True))
            retained=days[:-1]
            def plan(selected):
                return build_adjusted_shortening(facts,proposed,selected,((assignment,len(selected)),),((assignment,selected),),slices)
            # Dropping the first source half or merged source day cannot become
            # a new financial three-day prefix.
            with pytest.raises(ValueError):
                plan(retained[1:])
            cursor.execute("SELECT COUNT(*) AS n FROM scheduling_command_receipts WHERE case_no=%s",(case,))
            before_count=cursor.fetchone()["n"]
            retained_plan=plan(retained)
            fingerprint=fingerprint_payload({"source":tuple(s.canonical_payload() for s in retained_plan.before_slices)})
            command=SchedulingReplacementCommand(retained_plan.scheduling,"orders_terms_rebuild",current.order_version,
                fingerprint,fingerprint,IdempotencyKey(case+":shorten"),ActorContext("synthetic"),"retain full source days",
                CorrelationId(case+":shorten"),service_time=proposed.service_time,actual_start_date=start,
                preserve_leave_occupancy=True,service_day_quotas=proposed.service_day_quotas,
                financial_service_slices=retained_plan.slices,financial_source_fingerprint=fingerprint.value,
                financial_floor_fee=MoneyNTD(0),original_assignment_floor_fees=allocate_original_floor_fee(MoneyNTD(0),retained_plan.slices))
            result=persist_scheduling_replacement(cursor,command)
            assert result.scheduling_version == current.scheduling_version+1
            cursor.execute("UPDATE orders SET service_days=3,end_date=%s,actual_end_date=%s,lifecycle_version=lifecycle_version+1 WHERE case_no=%s",
                (retained[-1],retained[-1],case))
            _append_case_pricing_event(cursor,case,1,ordered_plans_payload(subsidy,shorter),"synthetic","verified shorter quota",terms_order_version=current.order_version+1)
        candidate=AdjustedConfirmedServiceDateCandidate(case,current.order_version+1,result.scheduling_version,retained,3,
            adjustment.confirmed_version,retained_plan.slices,
            tuple((day,staff,dict(overrides).get(day)) for day in retained))
        MySqlServiceDateConfirmationRepository(connection).save(candidate,actor="synthetic",reason="fixture",
            idempotency_key=case+":shorten",command_fingerprint=fingerprint.value,sync_matching_plan=False,sync_client_due_dates=False)
        connection.commit()
    # Fresh transaction: actual immutable source receipt and confirmed rows.
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        actual=load_terms_financial_slices(cursor,case,result.generation_id,lock=False)
        assert actual and sum(part.hours for part in actual)==3*base
        assert tuple(sorted({part.effective_date for part in actual}))==retained
        assert len({part.source_date for part in actual})==3
        cursor.execute("SELECT v.service_day_count,d.service_date,d.staff_id,d.service_hours_override FROM confirmed_service_date_versions v "
            "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal",(case,))
        rows=cursor.fetchall()
        assert len(rows)==len(retained) and all(row["service_day_count"]==len(retained) and row["staff_id"]==staff for row in rows)
        assert tuple((row["service_date"],row["service_hours_override"]) for row in rows)==tuple((day,dict(overrides).get(day)) for day in retained)
        cursor.execute("SELECT COUNT(*) AS n FROM scheduling_command_receipts WHERE case_no=%s",(case,))
        assert cursor.fetchone()["n"]==before_count+1
        cursor.execute("SELECT COUNT(*) AS n FROM payroll_case_accounts WHERE case_no=%s",(case,))
        assert cursor.fetchone()["n"]==0
