"""Immutable leave financial source readback on the disposable native schema.

The fixture persists the same case/generation/batch/scheduling receipt/outcome
chain the application owns. Negative cases insert malformed initial evidence;
they never bypass the production immutability triggers to alter history.
"""
from contextlib import closing
from datetime import date,timedelta
from decimal import Decimal
import json
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.orders.financial_service_slices import FinancialServiceSlice
from infrastructure.mysql.leave_financial_slices import load_leave_financial_slices,slice_snapshot
from shared_kernel.fingerprints import fingerprint_payload

D = Decimal
disposable_database = runpy.run_path(str(Path(__file__).resolve().parents[1] /
    "accounting/test_historical_detail_payroll_mysql.py"))["disposable_database"]


def _seed_receipt(cursor,mode):
    case = "SYNTH-SLICE-" + uuid4().hex[:12]
    batch = case+":leave"
    a,b,c = (date(2027,4,1)+timedelta(days=i) for i in range(3))
    command,preview = "a"*64,"b"*64
    cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                   "VALUES(%s,'Synthetic receipt','一般市民','連續服務')",(case,))
    client = cursor.lastrowid
    cursor.execute("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                   "service_days,service_hours_per_day,floor_fee,service_start_time,service_end_time,service_end_day_offset) "
                   "VALUES(%s,%s,'服務中',2,%s,%s,2,13,%s,'08:00:00','21:00:00',0)",
                   (case,client,a,c,1200 if mode in {"valid_v2","bad_floor_map"} else 0))
    cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic original','active')")
    original_staff = cursor.lastrowid
    cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic substitute','active')")
    substitute_staff = cursor.lastrowid
    cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                   "status,effective_marker,created_by,change_reason,cancelled_at) "
                   "VALUES(%s,1,1,'cancelled',NULL,'synthetic','fixture',CURRENT_TIMESTAMP)",(case,))
    old_generation = cursor.lastrowid
    cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                   "status,effective_marker,created_by,change_reason) "
                   "VALUES(%s,2,2,'effective',1,'synthetic','fixture')",(case,))
    generation = cursor.lastrowid
    cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,"
                   "effective_generation_id) VALUES(%s,2,2,%s)",(case,generation))
    def assignment(gen,staff,seq,first,last,status):
        cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                       "assignment_sequence,assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                       "VALUES(%s,%s,%s,%s,%s,%s,%s,0,%s)",
                       (case,gen,f"{case}:{gen}:{seq}",staff,seq,first,last,status))
        return cursor.lastrowid
    original = assignment(old_generation,original_staff,1,a,c,"replaced")
    retained = assignment(generation,original_staff,1,a,b,"active")
    substitute = assignment(generation,substitute_staff,2,c,c,"planned")
    def schedule(gen,staff,assignment_id,day,marker,hours):
        cursor.execute("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                       "is_work_day,is_double_pay,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,%s,1,0,%s,%s)",
                       (case,staff,assignment_id,gen,day,marker,hours))
        return cursor.lastrowid
    # The historical source ledger remains available even after the old
    # generation is replaced. The 8h source row precedes the split halves.
    schedule(old_generation,original_staff,original,a,None,None)
    schedule(old_generation,original_staff,original,b,None,4 if mode=="wrong_origin_hours" else 8)
    original_schedule = schedule(old_generation,original_staff,original,c,None,4)
    schedule(generation,original_staff,retained,a,1,None)
    schedule(generation,original_staff,retained,b,1,4)
    schedule(generation,substitute_staff,substitute,c,1,8 if mode=="wrong_quantity" else 4)
    source_key = f"assignment:{original}"
    source_b_key, source_b_staff, source_b_date = source_key, original_staff, b
    if mode=="wrong_origin_date":
        source_b_date = b-timedelta(days=7)
    elif mode=="wrong_origin_staff":
        # An actual historical assignment belonging to another staff member
        # exists in this case; it has no historical work row on the claimed
        # source date. Matching assignment/staff IDs alone cannot prove origin.
        other_origin = assignment(old_generation,substitute_staff,2,c,c,"replaced")
        schedule(old_generation,substitute_staff,other_origin,c,None,8)
        source_b_key,source_b_staff = f"assignment:{other_origin}",substitute_staff
    old_payee = f"assignment:{retained}"
    new_payee = f"assignment:{substitute}"
    # Last slice's payee must point to the new assignment with matching staff.
    forged_payee = source_key if mode=="wrong_payee" else new_payee
    slices = (
        FinancialServiceSlice(source_key,a,D(13),D(0),D(13),a,original_staff,old_payee,original_staff,False,original_staff),
        FinancialServiceSlice(source_b_key,source_b_date,D(8),D(0),D(4),b,original_staff,old_payee,original_staff,False,source_b_staff),
        FinancialServiceSlice(source_b_key,source_b_date,D(8),D(4),D(4),c,substitute_staff,forged_payee,substitute_staff,True,source_b_staff),
    )
    cursor.execute("INSERT INTO scheduling_rebuild_events(case_no,previous_generation_id,new_generation_id,"
                   "expected_order_version,expected_scheduling_version,resulting_scheduling_version,preview_fingerprint,"
                   "idempotency_key,actor,reason,correlation_id) VALUES(%s,%s,%s,1,1,2,%s,%s,'synthetic','fixture',%s)",
                   (case,old_generation,generation,preview,batch,batch))
    rebuild = cursor.lastrowid
    cursor.execute("INSERT INTO scheduling_command_receipts(idempotency_key,command_family,command_fingerprint,"
                   "preview_fingerprint,case_no,expected_scheduling_version,resulting_scheduling_version,"
                   "resulting_generation_id,rebuild_event_id,correlation_id,result_snapshot) "
                   "VALUES(%s,'scheduling_leave_substitution',%s,%s,%s,1,2,%s,%s,%s,%s)",
                   (batch,command,preview,case,generation,rebuild,batch,json.dumps({
                       "case_no":case,"generation_number":2,"scheduling_version":2,
                       "assignment_ids":{f"{case}:{generation}:1":retained,f"{case}:{generation}:2":substitute},
                   })))
    receipt = cursor.lastrowid
    item_count = 2 if mode in {"duplicate_projection","misplaced_projection"} else 1
    cursor.execute("INSERT INTO scheduling_leave_substitution_batches(batch_key,case_no,original_assignment_id,"
                   "command_fingerprint,preview_fingerprint,request_fingerprint,item_count,actor,reason,request_snapshot,correlation_id) "
                   "VALUES(%s,%s,%s,%s,%s,%s,%s,'synthetic','fixture',%s,%s)",
                   (batch,case,original,command,preview,"c"*64,item_count,json.dumps({}),batch))
    outcome = {
        "original_assignment_id":original,"original_schedule_id":original_schedule,
        "original_staff_id":original_staff,"original_work_date":c.isoformat(),
        "resulting_assignment_id":substitute,"resulting_staff_id":substitute_staff,
        "resulting_service_date":c.isoformat(),
    }
    if mode not in {"legacy","misplaced_projection"}:
        outcome["financial_service_slices"] = slice_snapshot(slices)
        if mode in {"valid_v2","bad_floor_map"}:
            outcome["financial_service_slices"]["version"] = 2
            outcome["financial_service_slices"]["original_assignment_floor_fees"] = [
                [source_key if mode == "valid_v2" else f"assignment:{substitute}",1200]]
    result_hash = fingerprint_payload(outcome).value
    if mode=="wrong_hash":
        result_hash = "0"*64
    cursor.execute("INSERT INTO scheduling_leave_substitution_outcomes(batch_key,item_index,event_key,"
                   "original_assignment_id,original_schedule_id,original_staff_id,original_work_date,resolution_type,"
                   "leave_occupancy_date,resulting_assignment_id,resulting_staff_id,resulting_service_date,"
                   "result_fingerprint,outcome_snapshot) VALUES(%s,0,%s,%s,%s,%s,%s,'substitute',%s,%s,%s,%s,%s,%s)",
                   (batch,batch+":0",original,original_schedule,original_staff,c,c,substitute,substitute_staff,c,
                    result_hash,json.dumps(outcome)))
    outcome_id = cursor.lastrowid
    outcome_ids = [outcome_id+1] if mode=="wrong_outcome" else [outcome_id]
    if item_count == 2:
        second_outcome = {**outcome,"financial_service_slices":slice_snapshot(slices)}
        cursor.execute("INSERT INTO scheduling_leave_substitution_outcomes(batch_key,item_index,event_key,"
                       "original_assignment_id,original_schedule_id,original_staff_id,original_work_date,resolution_type,"
                       "leave_occupancy_date,resulting_assignment_id,resulting_staff_id,resulting_service_date,"
                       "result_fingerprint,outcome_snapshot) VALUES(%s,1,%s,%s,%s,%s,%s,'substitute',%s,%s,%s,%s,%s,%s)",
                       (batch,batch+":1",original,original_schedule,original_staff,c,c,substitute,substitute_staff,c,
                        fingerprint_payload(second_outcome).value,json.dumps(second_outcome)))
        outcome_ids.append(cursor.lastrowid)
    cursor.execute("INSERT INTO scheduling_leave_substitution_receipts(batch_key,command_fingerprint,preview_fingerprint,"
                   "case_no,expected_order_version,resulting_order_version,expected_scheduling_version,resulting_scheduling_version,"
                   "resulting_generation_number,expected_client_finance_version,resulting_client_finance_version,"
                   "expected_payroll_version,resulting_payroll_version,scheduling_receipt_id,outcome_event_ids,result_snapshot,correlation_id) "
                   "VALUES(%s,%s,%s,%s,1,2,1,2,2,1,2,1,2,%s,%s,%s,%s)",
                   (batch,command,preview,case,receipt,json.dumps(outcome_ids),json.dumps({
                       "case_no":case,"preview_fingerprint":preview,"outcome_event_ids":outcome_ids,
                   }),batch))
    return case,old_generation,generation,slices


@pytest.mark.parametrize("mode",["valid","valid_v2","bad_floor_map","legacy","wrong_hash","wrong_outcome","wrong_quantity","wrong_payee",
    "duplicate_projection","misplaced_projection",
    "wrong_origin_date","wrong_origin_staff","wrong_origin_hours"])
def test_native_leave_receipt_financial_slice_readback(disposable_database,mode):
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            case,old_generation,generation,slices = _seed_receipt(cursor,mode)
        connection.commit()
    # Fresh connection proves immutable persisted receipt, not in-memory result.
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            assert load_leave_financial_slices(cursor,case,old_generation,lock=False) is None
            if mode in {"valid","valid_v2"}:
                assert load_leave_financial_slices(cursor,case,generation,lock=False) == slices
                assert load_leave_financial_slices(cursor,case,generation,lock=True) == slices
                from infrastructure.mysql.terms_financial_slices import load_current_financial_floor_fees
                from shared_kernel.money import MoneyNTD
                expected = ((slices[0].source_assignment_identity,MoneyNTD(1200)),) if mode == "valid_v2" else ()
                assert load_current_financial_floor_fees(cursor,case,generation,lock=True) == expected
            elif mode=="bad_floor_map":
                with pytest.raises(ValueError,match="leave_financial_floor_fee_lineage_invalid"):
                    load_leave_financial_slices(cursor,case,generation,lock=False)
            elif mode=="legacy":
                assert load_leave_financial_slices(cursor,case,generation,lock=False) is None
            else:
                with pytest.raises(ValueError,match="leave_financial_slice_lineage_invalid"):
                    load_leave_financial_slices(cursor,case,generation,lock=False)
            cursor.execute("SELECT COUNT(*) AS n FROM payroll_case_accounts WHERE case_no=%s",(case,))
            assert cursor.fetchone()["n"] == 0
        connection.rollback()


@pytest.mark.parametrize("mode",["valid","valid_v2"])
def test_step5_after_leave_keeps_existing_payee_and_source_offsets(disposable_database,mode):
    from domains.scheduling.service_date_adjustment import (
        AdjustmentTarget, ServiceDay, plan_service_date_adjustment,
    )
    from infrastructure.mysql.service_date_adjustment_repository import _write_formal
    from subsystems.scheduling.service_date_adjustment import service_day_payload
    from infrastructure.mysql.terms_financial_slices import load_current_financial_slices, load_current_financial_floor_fees
    from shared_kernel.money import MoneyNTD

    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            case,_,generation,slices = _seed_receipt(cursor,mode)
            floor = ((slices[0].source_assignment_identity,MoneyNTD(1200)),) if mode == "valid_v2" else ()
            assert load_current_financial_floor_fees(cursor,case,generation,lock=True) == floor
            a,b,c = [part.effective_date for part in slices]
            d = c + timedelta(days=1)
            original = (ServiceDay(a,slices[0].effective_staff_id,None),
                        ServiceDay(b,slices[1].effective_staff_id,4),
                        ServiceDay(c,slices[2].effective_staff_id,4))
            change = plan_service_date_adjustment(original,D(13),(b,c),
                (AdjustmentTarget(d,slices[2].effective_staff_id),))
            def save(change,version,reverse=None):
                _write_formal(cursor,case,generation,change,restore=reverse is not None)
                cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=%s WHERE case_no=%s",
                               (version,case))
                snapshot = {"removed":[service_day_payload(day) for day in change.removed],
                            "inserted":[service_day_payload(day) for day in change.inserted],
                            "scheduling_version":version,"confirmed_version":None}
                cursor.execute("INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,"
                               "actor_id,reverse_receipt_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s,%s)",
                               (case,case+":"+str(version),"d"*64,reverse,json.dumps(snapshot)))
                return cursor.lastrowid
            first = save(change,3)
            moved = load_current_financial_slices(cursor,case,generation,lock=True)
            assert [part.effective_date for part in moved] == [a,d,d]
            def identity(parts):
                return [(part.source_date,part.source_assignment_identity,part.offset,part.hours,
                         part.payee_assignment_identity,part.payee_staff_id) for part in parts]
            assert identity(moved) == identity(slices)
            assert load_current_financial_floor_fees(cursor,case,generation,lock=True) == floor
            assert {part.effective_staff_id for part in moved if part.effective_date==d} == {slices[2].effective_staff_id}
            reverse = plan_service_date_adjustment(change.days,D(13),(d,),(),reverse=change)
            save(reverse,4,first)
            restored = load_current_financial_slices(cursor,case,generation,lock=True)
            assert [part.effective_date for part in restored] == [a,b,c]
            assert identity(restored) == identity(slices)
            assert load_current_financial_floor_fees(cursor,case,generation,lock=True) == floor
        connection.commit()
