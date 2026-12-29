from datetime import date
from decimal import Decimal as D
import pytest

from domains.orders.financial_service_slices import FinancialServiceSlice
from infrastructure.mysql.financial_slice_date_replay import replay_slice_date_adjustments

a,b,c,d,e = [date(2027,4,i) for i in range(1,6)]
parts = (
    FinancialServiceSlice("assignment:1",a,D(13),D(0),D(13),a,11,"assignment:2",11,False,11),
    FinancialServiceSlice("assignment:1",b,D(8),D(0),D(4),b,11,"assignment:2",11,False,11),
    FinancialServiceSlice("assignment:1",b,D(8),D(4),D(4),c,12,"assignment:3",12,False,11),
)

def receipt(identifier,removed,inserted,reverse=None):
    def row(value):
        day,staff,hours=value
        return {"service_date":day.isoformat(),"staff_id":staff,"hours_override":hours}
    return {"id":identifier,"reverse_receipt_id":reverse,"result_snapshot":{
        "removed":[row(value) for value in removed],"inserted":[row(value) for value in inserted]}}

merge=receipt(1,[(b,11,4),(c,12,4)],[(d,12,8)])
restore=receipt(2,[(d,12,8)],[(b,11,4),(c,12,4)],1)

def test_same_plan_merge_reverse_keeps_source_and_payee():
    result=replay_slice_date_adjustments(parts,(merge,))
    assert [row.effective_date for row in result]==[a,d,d]
    assert [row.payee_staff_id for row in result]==[11,11,12]
    assert [row.offset for row in result]==[D(0),D(0),D(4)]
    assert replay_slice_date_adjustments(parts,(merge,restore))==parts

def test_fresh_split_after_merge_preserves_contiguous_source_payees():
    split=receipt(2,[(d,12,8)],[(d,12,4),(e,11,4)])
    result=replay_slice_date_adjustments(parts,(merge,split))
    assert [(row.effective_date,row.offset,row.payee_staff_id) for row in result]==[(a,D(0),11),(d,D(0),11),(e,D(4),12)]

@pytest.mark.parametrize("invalid",[
    receipt(2,[(d,11,8)],[(b,11,4),(c,12,4)],1),
    receipt(2,[(d,12,8)],[(b,12,4),(c,12,4)],1),
    receipt(2,[(d,12,8)],[(b,11,4),(c,12,4)],9),
    receipt(2,[(d,12,8)],[(d,12,8),(e,11,4)]),
])
def test_reject_tampered_or_wrong_snapshot_restore(invalid):
    with pytest.raises(ValueError,match="service_date_adjustment_financial_slice_lineage_invalid"):
        replay_slice_date_adjustments(parts,(merge,invalid))

def test_receipt_versions_are_bound_to_the_generation():
    from infrastructure.mysql.financial_slice_date_replay import subsequent_adjustment_receipts
    class Cursor:
        def __init__(self, rows):
            self.rows=rows
        def execute(self, sql, params):
            pass
        def fetchone(self):
            return {"start_version":2,"aggregate_version":10,"next_version":5}
        def fetchall(self):
            return self.rows
    def with_version(row,version):
        return {**row,"result_snapshot":{**row["result_snapshot"],"scheduling_version":version}}
    earlier=with_version(merge,1)
    valid=with_version(merge,3)
    reversal=with_version(restore,4)
    later=with_version(merge,6)
    assert subsequent_adjustment_receipts(Cursor([earlier,valid,reversal,later]),"SYNTH",22,2,suffix="")== (valid,reversal)
    with pytest.raises(ValueError,match="service_date_adjustment_financial_slice_lineage_invalid"):
        subsequent_adjustment_receipts(Cursor([earlier,reversal,later]),"SYNTH",22,2,suffix="")
    with pytest.raises(ValueError,match="service_date_adjustment_financial_slice_lineage_invalid"):
        subsequent_adjustment_receipts(Cursor([valid,valid]),"SYNTH",22,2,suffix="")


def test_version2_envelope_preserves_original_floor_map_across_merge_and_restore():
    from infrastructure.mysql.leave_financial_slices import _parse_slices, slice_snapshot
    from infrastructure.mysql.leave_financial_floor_fees import (
        floor_fee_snapshot, parse_original_assignment_floor_fees,
    )
    from shared_kernel.money import MoneyNTD

    original_map = (("assignment:1", MoneyNTD(1200)),)
    legacy = slice_snapshot(parts)
    assert _parse_slices(legacy) == parts
    assert parse_original_assignment_floor_fees(legacy, source_slices=parts) == ()
    envelope = {**legacy, "version": 2,
                "original_assignment_floor_fees": floor_fee_snapshot(parts, original_map)}
    read = _parse_slices(envelope)
    merged = replay_slice_date_adjustments(read, (merge,))
    assert parse_original_assignment_floor_fees(envelope, source_slices=merged) == original_map
    restored = replay_slice_date_adjustments(read, (merge, restore))
    assert parse_original_assignment_floor_fees(envelope, source_slices=restored) == original_map
    assert envelope["original_assignment_floor_fees"] == [["assignment:1", 1200]]


@pytest.mark.parametrize("bad_map", [
    [], [["assignment:3", 1200]], [["assignment:1", -1]],
    [["assignment:1", 1200], ["assignment:1", 0]], [["assignment:1", True]],
])
def test_version2_envelope_rejects_invalid_floor_map_before_readback(bad_map):
    from infrastructure.mysql.leave_financial_slices import _parse_slices, slice_snapshot
    envelope = {**slice_snapshot(parts), "version": 2, "original_assignment_floor_fees": bad_map}
    with pytest.raises(ValueError, match="leave_financial_floor_fee_lineage_invalid"):
        _parse_slices(envelope)
