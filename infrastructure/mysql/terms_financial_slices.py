"""Verified retained original service-day source for a Terms generation."""
from decimal import Decimal

from domains.orders.financial_service_slices import validate_financial_service_slices
from domains.orders.service_day_quota import quota_daily_hours
from infrastructure.mysql.leave_financial_slices import (
    _object, _parse_slices, _verify_effective_slices, load_leave_financial_slices,
    resolve_slice_payees, slice_snapshot,
)
from domains.scheduling.generation import AssignmentIdentityResolution
from shared_kernel.validation import require_sha256_hex
from shared_kernel.money import MoneyNTD
from domains.payroll.calculation import allocate_original_floor_fee

_ERROR = "terms_financial_slice_lineage_invalid"


def validate_terms_slice_command(command):
    slices = command.financial_service_slices
    if not slices or command.command_family != "orders_terms_rebuild" or not command.financial_source_fingerprint:
        raise ValueError(_ERROR)
    require_sha256_hex(command.financial_source_fingerprint, "financial source fingerprint")
    source = validate_financial_service_slices(slices)
    if (not isinstance(command.financial_floor_fee, MoneyNTD)
            or command.original_assignment_floor_fees != allocate_original_floor_fee(command.financial_floor_fee, slices)):
        raise ValueError(_ERROR)
    if tuple(rows[0].source_day_hours for rows in source.values()) != quota_daily_hours(command.service_day_quotas):
        raise ValueError(_ERROR)
    expected = {}
    for item in command.candidate.assignments:
        for day, hours in item.nominal_service_hours_by_date:
            if day in expected:
                raise ValueError(_ERROR)
            expected[day] = (item.candidate_key, item.staff_id, hours)
    actual = {}
    for part in slices:
        identity = (part.payee_assignment_identity, part.payee_staff_id)
        if part.payee_staff_id != part.effective_staff_id or part.effective_date not in expected or identity != expected[part.effective_date][:2]:
            raise ValueError(_ERROR)
        actual[part.effective_date] = actual.get(part.effective_date, Decimal(0)) + part.hours
    if actual != {day: row[2] for day, row in expected.items()}:
        raise ValueError(_ERROR)


def terms_slice_snapshot(command, assignment_ids):
    validate_terms_slice_command(command)
    slices = resolve_slice_payees(command.financial_service_slices, AssignmentIdentityResolution(assignment_ids))
    from infrastructure.mysql.leave_financial_floor_fees import floor_fee_snapshot
    retained = slice_snapshot(slices)
    retained["version"] = 2
    retained["original_assignment_floor_fees"] = floor_fee_snapshot(slices, command.original_assignment_floor_fees)
    return {"source_fingerprint": command.financial_source_fingerprint, "retained": retained,
            "retained_floor_fee_ntd": command.financial_floor_fee.amount}


def _load_terms_financial_basis(cursor, case_no, generation_id, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT s.result_snapshot,s.resulting_scheduling_version,g.generation_number "
        "FROM scheduling_command_receipts s JOIN scheduling_generations g ON g.id=s.resulting_generation_id "
        "AND g.case_no=s.case_no WHERE s.case_no=%s AND s.resulting_generation_id=%s "
        "AND s.command_family='orders_terms_rebuild'"
        + suffix, (case_no, generation_id),
    )
    rows = tuple(cursor.fetchall())
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError(_ERROR)
    row = rows[0]
    payload = _object(row["result_snapshot"])
    entry = payload.get("terms_financial_slices")
    if entry is None:
        return None
    if (payload.get("case_no") != case_no or payload.get("scheduling_version") != row["resulting_scheduling_version"]
            or payload.get("generation_number") != row["generation_number"]
            or not isinstance(entry, dict) or set(entry) not in ({"source_fingerprint", "retained"},
                {"source_fingerprint", "retained", "retained_floor_fee_ntd"})
            or not isinstance(entry["source_fingerprint"], str) or not entry["source_fingerprint"]):
        raise ValueError(_ERROR)
    require_sha256_hex(entry["source_fingerprint"], "financial source fingerprint")
    retained_payload = entry["retained"]
    if not isinstance(retained_payload, dict):
        raise ValueError(_ERROR)
    slices = _parse_slices({"version": 1, "slices": retained_payload.get("slices")})
    from infrastructure.mysql.leave_financial_floor_fees import parse_original_assignment_floor_fees
    floor_fees = parse_original_assignment_floor_fees(entry["retained"], source_slices=slices)
    if retained_payload.get("version") == 2:
        total = entry.get("retained_floor_fee_ntd")
        if type(total) is not int or total < 0 or sum(amount.amount for _, amount in floor_fees) != total:
            raise ValueError(_ERROR)
        if floor_fees != allocate_original_floor_fee(MoneyNTD(total), slices):
            raise ValueError(_ERROR)
    elif "retained_floor_fee_ntd" in entry:
        raise ValueError(_ERROR)
    allowed_payees = {f"assignment:{int(identifier)}" for identifier in payload["assignment_ids"].values()}
    if any(part.payee_assignment_identity not in allowed_payees for part in slices):
        raise ValueError(_ERROR)
    from infrastructure.mysql.financial_slice_date_replay import load_replayed_slices
    slices = load_replayed_slices(cursor, case_no, generation_id, int(row["resulting_scheduling_version"]), slices, suffix=suffix)
    _verify_effective_slices(cursor, case_no, generation_id, slices, suffix=suffix)
    return slices, floor_fees


def load_terms_financial_slices(cursor, case_no, generation_id, *, lock):
    basis = _load_terms_financial_basis(cursor, case_no, generation_id, lock=lock)
    return basis[0] if basis is not None else None


def load_terms_financial_floor_fees(cursor, case_no, generation_id, *, lock):
    basis = _load_terms_financial_basis(cursor, case_no, generation_id, lock=lock)
    return basis[1] if basis is not None else None


def load_current_financial_floor_fees(cursor, case_no, generation_id, *, lock):
    from infrastructure.mysql.leave_financial_floor_fees import load_leave_financial_floor_fees
    leave = load_leave_financial_floor_fees(cursor, case_no, generation_id, lock=lock)
    if leave is not None:
        return leave
    return load_terms_financial_floor_fees(cursor, case_no, generation_id, lock=lock)


def load_current_financial_slices(cursor, case_no, generation_id, *, lock):
    leave = load_leave_financial_slices(cursor, case_no, generation_id, lock=lock)
    if leave is not None:
        return leave
    return load_terms_financial_slices(cursor, case_no, generation_id, lock=lock)
