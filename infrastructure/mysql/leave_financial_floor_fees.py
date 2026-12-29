"""Verified original-assignment floor allowance for slice-backed leave.

A financial source's floor allocation is fixed before the first owner change.
The modern scheduling assignment row's legacy floor_fee_allocated column is
not authority (the scheduling writer initializes it to zero). Replay the
canonical Payroll allocation of the verified *original* date/override facts
once, then carry exactly that map through immutable operation evidence.
"""
from decimal import Decimal

from domains.orders.financial_service_slices import validate_financial_service_slices
from shared_kernel.money import MoneyNTD


_ERROR = "leave_financial_floor_fee_lineage_invalid"


def floor_fee_snapshot(slices, fees):
    source_ids = {row.source_assignment_identity for row in slices}
    if (tuple(sorted(fees, key=lambda row: row[0])) != fees
            or len(dict(fees)) != len(fees)
            or {identity for identity, _ in fees} != source_ids
            or any(not isinstance(value, MoneyNTD) or value.amount < 0 for _, value in fees)):
        raise ValueError(_ERROR)
    return [[identity, value.amount] for identity, value in fees]


def parse_original_assignment_floor_fees(payload, *, source_slices):
    if not isinstance(payload, dict) or type(payload.get("version")) is not int:
        raise ValueError(_ERROR)
    if payload.get("version") == 1 and set(payload) == {"version", "slices"}:
        # Legacy zero-fee evidence has no immutable nonzero allocation map.
        return ()
    if payload.get("version") != 2 or set(payload) != {
        "version", "slices", "original_assignment_floor_fees",
    }:
        raise ValueError(_ERROR)
    values = payload["original_assignment_floor_fees"]
    if not isinstance(values, list):
        raise ValueError(_ERROR)
    rows = []
    for value in values:
        if (not isinstance(value, list) or len(value) != 2 or not isinstance(value[0], str)
                or type(value[1]) is not int or value[1] < 0):
            raise ValueError(_ERROR)
        rows.append((value[0], MoneyNTD(value[1])))
    result = tuple(rows)
    if floor_fee_snapshot(source_slices, result) != values:
        raise ValueError(_ERROR)
    return result


def load_leave_financial_floor_fees(cursor, case_no, generation_id, *, lock):
    """Read map from the already verified exact-generation leave receipt."""
    from infrastructure.mysql.leave_financial_slices import load_leave_financial_slices, _object
    slices = load_leave_financial_slices(cursor, case_no, generation_id, lock=lock)
    if slices is None:
        return None
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT o.outcome_snapshot,o.result_fingerprint FROM scheduling_leave_substitution_receipts r "
        "JOIN scheduling_command_receipts s ON s.id=r.scheduling_receipt_id AND s.case_no=r.case_no "
        "JOIN scheduling_leave_substitution_outcomes o ON o.batch_key=r.batch_key AND o.item_index=0 "
        "WHERE r.case_no=%s AND s.resulting_generation_id=%s AND s.command_family='scheduling_leave_substitution'"
        + suffix, (case_no, generation_id),
    )
    rows = tuple(cursor.fetchall())
    if len(rows) != 1:
        raise ValueError(_ERROR)
    from shared_kernel.fingerprints import fingerprint_payload
    snapshot = _object(rows[0]["outcome_snapshot"])
    if fingerprint_payload(snapshot).value != rows[0]["result_fingerprint"]:
        raise ValueError(_ERROR)
    return parse_original_assignment_floor_fees(snapshot.get("financial_service_slices"), source_slices=slices)


def _original_facts(financial, slices):
    """Recover old source-day override flags, not flags of new physical rows."""
    from domains.payroll.calculation import OfficialAssignmentServiceFacts
    by_source_date = validate_financial_service_slices(slices)
    if len(financial) != len(by_source_date) or {row["work_date"] for row in financial} != set(by_source_date):
        raise ValueError(_ERROR)
    groups = {}
    actual = {}
    for row in financial:
        day = row["work_date"]
        origin = by_source_date[day][0]
        identity = row.get("financial_assignment_identity", f"assignment:{int(row['assignment_id'])}")
        if identity != origin.source_assignment_identity:
            raise ValueError(_ERROR)
        group = groups.setdefault(identity, {"staff": origin.source_staff_id, "days": [], "overrides": []})
        if group["staff"] != origin.source_staff_id:
            raise ValueError(_ERROR)
        group["days"].append(day)
        override = row.get("service_hours_override")
        if override is not None:
            if type(override) is not int or Decimal(override) != origin.source_day_hours:
                raise ValueError(_ERROR)
            group["overrides"].append((day, override))
        actual[day] = origin.source_day_hours
    facts = tuple(
        OfficialAssignmentServiceFacts(
            identity, group["staff"], tuple(sorted(group["days"])),
            financial_assignment_identity=identity,
            service_hours_overrides=tuple(sorted(group["overrides"])),
        ) for identity, group in sorted(groups.items())
    )
    return facts, actual


def load_initial_ordered_leave_financial_basis(cursor, order, generation_id, schedules, *, lock):
    """Bind the first verified source-day allocation or reuse existing evidence."""
    from infrastructure.mysql.leave_financial_slices import load_initial_ordered_leave_slices
    from infrastructure.mysql.terms_financial_slices import (
        load_current_financial_floor_fees, load_current_financial_slices,
    )
    # An adjusted Terms generation already owns the narrowed original source
    # prefix and its integral allowance map. Read both from the same verified
    # current receipt before trying the first Step5-only source replay.
    # Neither common reader invokes this initial allocator.
    slices = load_current_financial_slices(cursor, order.case_no, generation_id, lock=lock)
    if slices is not None:
        existing = load_current_financial_floor_fees(cursor, order.case_no, generation_id, lock=lock)
        if existing is None:
            raise ValueError(_ERROR)
        if not existing:
            if not order.terms.floor_fee.is_zero:
                raise ValueError(_ERROR)
            existing = tuple((identity, MoneyNTD(0)) for identity in
                             sorted({row.source_assignment_identity for row in slices}))
        floor_fee_snapshot(slices, existing)
        if sum(value.amount for _, value in existing) > order.terms.floor_fee.amount:
            raise ValueError(_ERROR)
        return slices, existing
    slices = load_initial_ordered_leave_slices(cursor, order, generation_id, schedules, lock=lock)
    if slices is None:
        return None, ()
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s AND generation_id=%s "
        "AND status IN ('planned','active','completed') ORDER BY id" + suffix,
        (order.case_no, generation_id),
    )
    assignments = tuple(cursor.fetchall())
    from infrastructure.mysql.service_date_adjustment_repository import load_payroll_service_dates
    financial = load_payroll_service_dates(
        cursor, generation_id, assignments, order.terms.service_days, lock=lock, include_service_hours=True,
    )
    facts, actual = _original_facts(financial, slices)
    from domains.payroll.calculation import original_assignment_floor_fee_allocations_from_volume
    fees = original_assignment_floor_fee_allocations_from_volume(
        facts,
        contracted_service_days=order.terms.service_days,
        contracted_service_hours=order.terms.agreed_service_hours,
        floor_fee=order.terms.floor_fee,
        actual_hours_by_date=actual,
    )
    floor_fee_snapshot(slices, fees)
    return slices, fees
