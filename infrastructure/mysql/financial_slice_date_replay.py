"""Replay only same-generation Step5 receipts after a trusted financial slice snapshot."""
from dataclasses import replace
from decimal import Decimal

from domains.orders.financial_service_slices import validate_financial_service_slices
from domains.orders.service_day_quota import assign_service_day_quotas
from infrastructure.mysql.service_date_adjustment_repository import _load_receipts, _parse_snapshot, _snapshot_days

_ERROR = "service_date_adjustment_financial_slice_lineage_invalid"


def subsequent_adjustment_receipts(cursor, case_no, generation_id, snapshot_version, *, suffix):
    # A generation is not replaced by Step5. Bound receipt replay by its
    # creation version and the next generation (if the caller reads history).
    cursor.execute(
        "SELECT g.resulting_aggregate_version AS start_version,a.aggregate_version,"
        "(SELECT MIN(n.resulting_aggregate_version) FROM scheduling_generations n "
        "WHERE n.case_no=g.case_no AND n.generation_number>g.generation_number) AS next_version "
        "FROM scheduling_generations g JOIN scheduling_aggregates a ON a.case_no=g.case_no "
        "WHERE g.case_no=%s AND g.id=%s" + suffix, (case_no, generation_id),
    )
    bound = cursor.fetchone()
    if not bound or int(bound["start_version"]) != snapshot_version:
        raise ValueError(_ERROR)
    ceiling = min(int(bound["aggregate_version"]),
                  int(bound["next_version"]) - 1 if bound["next_version"] is not None
                  else int(bound["aggregate_version"]))
    if ceiling < snapshot_version:
        raise ValueError(_ERROR)
    result = []
    previous_version = snapshot_version
    for receipt in _load_receipts(cursor, case_no, suffix):
        version = _parse_snapshot(receipt["result_snapshot"]).get("scheduling_version")
        if type(version) is not int:
            raise ValueError(_ERROR)
        if snapshot_version < version <= ceiling:
            if version != previous_version + 1:
                raise ValueError(_ERROR)
            result.append(receipt)
            previous_version = version
    return tuple(result)


def _ordered(rows):
    return tuple(sorted(rows, key=lambda row: (row.effective_date, row.source_date, row.offset)))


def _financial_signature(rows):
    # Exact reversal restores effective attribution without changing the
    # financial identity, offsets or recipient. Ignore only physical fields.
    return tuple(sorted((row.source_date, row.offset, row.hours, row.source_assignment_identity,
                         row.source_staff_id, row.source_day_hours,
                         row.payee_assignment_identity, row.payee_staff_id) for row in rows))


def replay_slice_date_adjustments(slices, receipts):
    validate_financial_service_slices(slices)
    ledger = {}
    for row in slices:
        ledger.setdefault(row.effective_date, []).append(row)
    operations = {}
    reversed_ids = set()
    for receipt in receipts:
        identifier = int(receipt["id"])
        snapshot = _parse_snapshot(receipt["result_snapshot"])
        removed = _snapshot_days(snapshot["removed"])
        inserted = _snapshot_days(snapshot["inserted"])
        if (identifier in operations or not removed or not inserted
                or len({day.service_date for day in removed}) != len(removed)
                or len({day.service_date for day in inserted}) != len(inserted)):
            raise ValueError(_ERROR)
        source = []
        for day in removed:
            parts = ledger.pop(day.service_date, None)
            if not parts or any(row.effective_staff_id != day.staff_id for row in parts):
                raise ValueError(_ERROR)
            if day.hours_override is not None and sum(row.hours for row in parts) != day.hours_override:
                raise ValueError(_ERROR)
            source.extend(parts)
        reverse_id = receipt["reverse_receipt_id"]
        if reverse_id is not None:
            original = operations.get(int(reverse_id))
            if original is None or int(reverse_id) in reversed_ids or (removed, inserted) != (original[1], original[0]):
                raise ValueError(_ERROR)
            # A legacy source token may have been split by this same operation.
            # Compare exact candidate output, not just total hours.
            if _financial_signature(source) != _financial_signature(original[3]):
                raise ValueError(_ERROR)
            replacements = original[2]
            reversed_ids.add(int(reverse_id))
        elif len(removed) == 2 and len(inserted) == 1:
            if any(sum(row.hours for row in source if row.effective_date == day.service_date) != 4 for day in removed) or inserted[0].hours_override != 8:
                raise ValueError(_ERROR)
            target = inserted[0]
            replacements = tuple(replace(row, effective_date=target.service_date, effective_staff_id=target.staff_id) for row in source)
        elif len(removed) == 1 and len(inserted) == 2:
            # Existing Step5 semantics: split a proven single 8h source, or
            # contiguous pieces of that same source. Independent 4h sources
            # may be merged and exactly restored, not arbitrarily redistributed.
            if (sum(row.hours for row in source) != 8 or any(day.hours_override != 4 for day in inserted)
                    or len({(row.source_date,row.source_assignment_identity) for row in source}) != 1):
                raise ValueError(_ERROR)
            source_order = sorted(source, key=lambda row: row.offset)
            if any(left.offset + left.hours != right.offset for left,right in zip(source_order,source_order[1:])):
                raise ValueError(_ERROR)
            replacements_list = []
            consumed = Decimal(0)
            for row in source_order:
                left = row.hours
                offset = row.offset
                while left:
                    target = inserted[int(consumed // 4)]
                    count = min(left, 4 - consumed % 4)
                    replacements_list.append(replace(row, offset=offset, hours=count,
                        effective_date=target.service_date, effective_staff_id=target.staff_id))
                    offset += count
                    consumed += count
                    left -= count
            replacements = tuple(replacements_list)
        else:
            raise ValueError(_ERROR)
        if any(day.service_date in ledger for day in inserted):
            raise ValueError(_ERROR)
        for row in replacements:
            ledger.setdefault(row.effective_date, []).append(row)
        operations[identifier] = (removed, inserted, tuple(source), tuple(replacements))
    rows = _ordered(row for parts in ledger.values() for row in parts)
    validate_financial_service_slices(rows)
    return rows


def load_replayed_slices(cursor, case_no, generation_id, snapshot_version, slices, *, suffix):
    receipts = subsequent_adjustment_receipts(cursor, case_no, generation_id, snapshot_version, suffix=suffix)
    if not receipts:
        return slices
    result = replay_slice_date_adjustments(slices, receipts)
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    enabled = {row.holiday_date for row in MySqlSchedulingHolidayQuery(cursor.connection).query(
        min(row.effective_date for row in result), max(row.effective_date for row in result),
        lock=bool(suffix)).holidays if row.is_double_pay_default}
    return tuple(replace(row, double_pay=row.effective_date in enabled) for row in result)


def slice_quota_maps(slices, quotas, *, confirmed_shortening):
    # Source-date quotas are the immutable unit; payee and effective dates
    # can move independently.
    source = validate_financial_service_slices(slices)
    allocation = assign_service_day_quotas(quotas, tuple(sorted(source)), confirmed_shortening=confirmed_shortening)
    indices = {row.occurred_on: row.quota_index for row in allocation}
    nominal = {}
    plans = {}
    for row in slices:
        nominal[row.effective_date] = nominal.get(row.effective_date, Decimal(0)) + row.hours
        plans.setdefault(row.effective_date, set()).add(indices[row.source_date])
    return tuple(sorted(nominal.items())), tuple(sorted((day,tuple(sorted(values))) for day,values in plans.items()))
