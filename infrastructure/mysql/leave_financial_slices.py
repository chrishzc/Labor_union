"""Read and bind verified financial slices to immutable leave evidence.

No new fee or subsidy entitlement is inferred here. Initial slices are
derived from the existing date-adjustment receipt ledger; after a lawful
leave transition the persisted canonical leave outcome is the authority for
the new payee projection.
"""
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json

from domains.orders.financial_service_slices import (
    FinancialServiceSlice, validate_financial_service_slices,
)
from infrastructure.mysql.service_date_adjustment_repository import (
    _attributed_service_days, _load_formal_receipts, _receipts_wholly_reversed,
    load_payroll_service_dates,
)
from shared_kernel.fingerprints import fingerprint_payload

_ERROR = "leave_financial_slice_lineage_invalid"


def _object(value):
    if isinstance(value, (str, bytes)):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(_ERROR)
    return value


def _slice(row):
    if not isinstance(row, dict):
        raise ValueError(_ERROR)
    try:
        item = FinancialServiceSlice(
            source_assignment_identity=row["source_assignment_identity"],
            source_date=date.fromisoformat(row["source_date"]),
            source_day_hours=Decimal(row["source_day_hours"]),
            offset=Decimal(row["offset"]),
            hours=Decimal(row["hours"]),
            effective_date=date.fromisoformat(row["effective_date"]),
            effective_staff_id=row["effective_staff_id"],
            payee_assignment_identity=row["payee_assignment_identity"],
            payee_staff_id=row["payee_staff_id"],
            double_pay=row["double_pay"],
            source_staff_id=row["source_staff_id"],
        )
    except (ValueError, TypeError, ArithmeticError, KeyError) as error:
        raise ValueError(_ERROR) from error
    if item.canonical_payload() != row:
        raise ValueError(_ERROR)
    return item


def slice_snapshot(slices):
    validate_financial_service_slices(slices)
    return {"version": 1, "slices": [row.canonical_payload() for row in slices]}


def _parse_slices(payload):
    if (not isinstance(payload, dict) or type(payload.get("version")) is not int
            or payload["version"] not in (1, 2)
            or not isinstance(payload.get("slices"), list) or not payload["slices"]):
        raise ValueError(_ERROR)
    rows = tuple(_slice(row) for row in payload["slices"])
    validate_financial_service_slices(rows)
    if rows != tuple(sorted(rows, key=lambda row: (row.effective_date, row.source_date, row.offset))):
        raise ValueError(_ERROR)
    # Validate the whole envelope before exposing any slices to consumers.
    # v1 has no allowance authority; consumers may use it only under their
    # existing explicit zero-fee guard. v2 binds a complete original source map.
    from infrastructure.mysql.leave_financial_floor_fees import parse_original_assignment_floor_fees
    parse_original_assignment_floor_fees(payload, source_slices=rows)
    return rows


def resolve_slice_payees(slices, assignment_resolution):
    assignments = assignment_resolution.assignment_id_by_candidate_key
    rows = tuple(
        replace(row, payee_assignment_identity=f"assignment:{assignments[row.payee_assignment_identity]}")
        if row.payee_assignment_identity in assignments else row
        for row in slices
    )
    # Any unmapped payee must already be an explicit historical numeric
    # assignment identity, not an unbound prospective candidate key.
    for row in rows:
        prefix, _, identifier = row.payee_assignment_identity.partition(":")
        if prefix != "assignment" or not identifier.isdecimal() or int(identifier) <= 0:
            raise ValueError(_ERROR)
    validate_financial_service_slices(rows)
    return rows


def load_leave_financial_slices(cursor, case_no, generation_id, *, lock):
    """Exact generation readback; legacy leave receipts carry no slices."""
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT r.batch_key,r.command_fingerprint,r.preview_fingerprint,r.outcome_event_ids,"
        "r.resulting_scheduling_version,r.resulting_generation_number,r.result_snapshot,"
        "s.command_fingerprint AS scheduling_command_fingerprint,"
        "s.preview_fingerprint AS scheduling_preview_fingerprint,"
        "s.resulting_scheduling_version AS scheduling_result_version,s.result_snapshot AS scheduling_result_snapshot,"
        "b.command_fingerprint AS batch_command_fingerprint,b.preview_fingerprint AS batch_preview_fingerprint,b.item_count "
        "FROM scheduling_leave_substitution_receipts r "
        "JOIN scheduling_command_receipts s ON s.id=r.scheduling_receipt_id AND s.case_no=r.case_no "
        "JOIN scheduling_leave_substitution_batches b ON b.batch_key=r.batch_key AND b.case_no=r.case_no "
        "WHERE r.case_no=%s AND s.resulting_generation_id=%s AND s.command_family='scheduling_leave_substitution'"
        + suffix, (case_no, generation_id),
    )
    receipts = tuple(cursor.fetchall())
    if not receipts:
        return None
    if len(receipts) != 1:
        raise ValueError(_ERROR)
    receipt = receipts[0]
    cursor.execute(
        "SELECT id,item_index,outcome_snapshot,result_fingerprint,original_assignment_id,"
        "original_schedule_id,original_staff_id,original_work_date,resulting_assignment_id,"
        "resulting_staff_id,resulting_service_date FROM scheduling_leave_substitution_outcomes "
        "WHERE batch_key=%s ORDER BY item_index" + suffix, (receipt["batch_key"],),
    )
    outcomes = tuple(cursor.fetchall())
    if not outcomes:
        raise ValueError(_ERROR)
    snapshots = tuple(_object(row["outcome_snapshot"]) for row in outcomes)
    first = snapshots[0]
    evidence_indices = tuple(index for index, row in enumerate(snapshots) if "financial_service_slices" in row)
    if not evidence_indices:
        return None
    if evidence_indices != (0,):
        raise ValueError(_ERROR)
    command = receipt["command_fingerprint"]
    preview = receipt["preview_fingerprint"]
    ids = receipt["outcome_event_ids"]
    if isinstance(ids, (str, bytes)):
        ids = json.loads(ids)
    schedule = _object(receipt["scheduling_result_snapshot"])
    saved = _object(receipt["result_snapshot"])
    if (command != receipt["batch_command_fingerprint"] or command != receipt["scheduling_command_fingerprint"]
            or preview != receipt["batch_preview_fingerprint"] or preview != receipt["scheduling_preview_fingerprint"]
            or receipt["resulting_scheduling_version"] != receipt["scheduling_result_version"]
            or schedule.get("case_no") != case_no or schedule.get("generation_number") != receipt["resulting_generation_number"]
            or schedule.get("scheduling_version") != receipt["resulting_scheduling_version"]
            or saved.get("case_no") != case_no or saved.get("preview_fingerprint") != preview
            or saved.get("outcome_event_ids") != ids or tuple(ids) != tuple(int(row["id"]) for row in outcomes)
            or len(outcomes) != int(receipt["item_count"])):
        raise ValueError(_ERROR)
    for index, outcome in enumerate(outcomes):
        snap = snapshots[index]
        if (int(outcome["item_index"]) != index
                or fingerprint_payload(snap).value != outcome["result_fingerprint"]
                or (index > 0 and "financial_service_slices" in snap)):
            raise ValueError(_ERROR)
        for key in ("original_assignment_id", "original_schedule_id", "original_staff_id",
                    "resulting_assignment_id", "resulting_staff_id"):
            if snap.get(key) != int(outcome[key]):
                raise ValueError(_ERROR)
        if (snap.get("original_work_date") != outcome["original_work_date"].isoformat()
                or snap.get("resulting_service_date") != outcome["resulting_service_date"].isoformat()):
            raise ValueError(_ERROR)
    slices = _parse_slices(first["financial_service_slices"])
    from infrastructure.mysql.financial_slice_date_replay import load_replayed_slices
    slices = load_replayed_slices(cursor, case_no, generation_id, int(receipt["resulting_scheduling_version"]), slices, suffix=suffix)
    _verify_effective_slices(cursor, case_no, generation_id, slices, suffix=suffix)
    return slices


def _verify_effective_slices(cursor, case_no, generation_id, slices, *, suffix):
    cursor.execute(
        "SELECT a.id AS assignment_id,s.staff_id,s.work_date,s.service_hours_override "
        "FROM staff_schedule s JOIN case_staff_assignments a ON a.id=s.assignment_id "
        "AND a.generation_id=s.generation_id AND a.case_no=s.case_no AND a.staff_id=s.staff_id "
        "WHERE s.case_no=%s AND s.generation_id=%s AND s.effective_marker=1 AND s.is_work_day=1 "
        "AND a.status IN ('planned','active','completed') ORDER BY s.work_date" + suffix,
        (case_no, generation_id),
    )
    effective = tuple(cursor.fetchall())
    totals = {}
    staff_by_day = {}
    for row in slices:
        totals[row.effective_date] = totals.get(row.effective_date, Decimal(0)) + row.hours
        staff_by_day[row.effective_date] = row.effective_staff_id
    if (len(effective) != len(totals) or set(totals) != {row["work_date"] for row in effective}
            or any(staff_by_day[row["work_date"]] != int(row["staff_id"])
                   or (row["service_hours_override"] is not None
                       and totals[row["work_date"]] != Decimal(row["service_hours_override"]))
                   for row in effective)):
        raise ValueError(_ERROR)
    identities = {}
    for row in slices:
        for identity, staff in ((row.source_assignment_identity, row.source_staff_id),
                                (row.payee_assignment_identity, row.payee_staff_id)):
            prefix, _, number = identity.partition(":")
            if prefix != "assignment" or not number.isdecimal() or int(number) <= 0:
                raise ValueError(_ERROR)
            identifier = int(number)
            if identities.setdefault(identifier, staff) != staff:
                raise ValueError(_ERROR)
    cursor.execute(
        "SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s AND id IN ("
        + ",".join("%s" for _ in identities) + ")" + suffix,
        (case_no, *identities),
    )
    if {int(row["id"]): int(row["staff_id"]) for row in cursor.fetchall()} != identities:
        raise ValueError(_ERROR)
    origins = {int(row.source_assignment_identity.split(":", 1)[1]) for row in slices}
    cursor.execute(
        "SELECT assignment_id,staff_id,work_date,service_hours_override FROM staff_schedule "
        "WHERE case_no=%s AND assignment_id IN (" + ",".join("%s" for _ in origins)
        + ") AND is_work_day=1" + suffix,
        (case_no, *sorted(origins)),
    )
    historical = {}
    for row in cursor.fetchall():
        key = (int(row["assignment_id"]), int(row["staff_id"]), row["work_date"])
        historical.setdefault(key, set()).add(row["service_hours_override"])
    for day_rows in validate_financial_service_slices(slices).values():
        row = day_rows[0]
        source = (int(row.source_assignment_identity.split(":", 1)[1]), row.source_staff_id, row.source_date)
        marks = historical.get(source)
        if not marks or not any(value is None or Decimal(value) == row.source_day_hours for value in marks):
            raise ValueError(_ERROR)


def load_initial_ordered_leave_slices(cursor, order, generation_id, schedules, *, lock):
    """Read original date-adjustment tokens before the first owner-changing leave."""
    existing = load_leave_financial_slices(cursor, order.case_no, generation_id, lock=lock)
    if existing is not None:
        return existing
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute("SELECT id,version,scheduling_version FROM confirmed_service_date_versions "
                   "WHERE case_no=%s AND is_current=1" + suffix, (order.case_no,))
    receipts = _load_formal_receipts(cursor, order.case_no, cursor.fetchone(), suffix)
    if not receipts or _receipts_wholly_reversed(receipts):
        return None
    cursor.execute(
        "SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s AND generation_id=%s "
        "AND status IN ('planned','active','completed') ORDER BY id" + suffix,
        (order.case_no, generation_id),
    )
    assignments = tuple(cursor.fetchall())
    staff = {int(row["id"]): int(row["staff_id"]) for row in assignments}
    terms = order.terms
    financial = load_payroll_service_dates(
        cursor, generation_id, assignments, terms.service_days,
        lock=lock, include_service_hours=True,
    )
    effective = tuple({"assignment_id": row.assignment_id, "staff_id": row.staff_id,
                       "work_date": row.work_date, "service_hours_override": row.service_hours_override}
                      for row in schedules)
    ledger = _attributed_service_days(
        financial, effective, staff, receipts, Decimal(str(terms.service_hours_per_day)),
        service_day_quotas=terms.service_day_quotas,
    )
    by_date = {row.work_date: row for row in schedules}
    totals = {}
    for row in ledger.values():
        for token in row.tokens:
            totals[token.financial_row] = totals.get(token.financial_row, Decimal(0)) + token.hours
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    calendar = MySqlSchedulingHolidayQuery(cursor.connection).query(min(by_date), max(by_date), lock=lock)
    enabled = {row.holiday_date for row in calendar.holidays if row.is_double_pay_default}
    result = []
    for day, attributed in sorted(ledger.items()):
        for token in attributed.tokens:
            source = financial[token.financial_row]
            owner = by_date[day]
            source_id = int(source["assignment_id"])
            result.append(FinancialServiceSlice(
                source.get("financial_assignment_identity", f"assignment:{source_id}"),
                source["work_date"], totals[token.financial_row], token.offset, token.hours,
                day, owner.staff_id, f"assignment:{source_id}", staff[source_id],
                day in enabled, staff[source_id],
            ))
    rows = tuple(sorted(result, key=lambda row: (row.effective_date, row.source_date, row.offset)))
    validate_financial_service_slices(rows)
    return rows
