"""Bounded staff-owner due evidence; never changes settlement or case access."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Literal

from infrastructure.mysql.staff_case_settlement_repository import _ROOTS, _RECOVERIES, _line
from infrastructure.mysql.staff_payout_repository import (
    _FUNDING_BANK_FORMAT,
    _FUNDING_SETTLEMENT_COLUMNS,
    _FUNDING_SETTLEMENT_SOURCE,
    project_staff_funding_portions,
    project_staff_funding_settlements,
)

DueEvidence = Literal["clear", "overdue", "not_due", "not_scheduled", "review"]


@dataclass(frozen=True, slots=True)
class StaffCaseDueSummary:
    evidence: DueEvidence
    subsidy_only_pending: bool = False
    earliest_due_date: date | None = None


def read_staff_case_due_evidence(connection, case_nos: tuple[str, ...], *, today: date) -> dict[str, DueEvidence]:
    """Read one authorized page; callers supply the same Taipei business date.

    Scope is up to 200 case keys, with three fixed read roundtrips when nonempty.
    Missing/untrusted owner evidence is not proof of overdue or timely payment.
    The caller must provide a single consistent read snapshot for the page.
    """
    return {
        case: summary.evidence
        for case, summary in read_staff_case_due_details(connection, case_nos, today=today).items()
    }


def read_staff_case_due_details(
    connection,
    case_nos: tuple[str, ...],
    *,
    today: date,
) -> dict[str, StaffCaseDueSummary]:
    """Read bounded due evidence plus unpaid funding-segment summary for desktop projections."""
    if (type(today) is not date or len(case_nos) > 200 or len(set(case_nos)) != len(case_nos)
            or any(type(case) is not str or not case.strip() or len(case) > 50 for case in case_nos)):
        raise ValueError("invalid staff due evidence page")
    if not case_nos:
        return {}
    marks = ",".join(["%s"] * len(case_nos))
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT root.*, EXISTS(SELECT 1 FROM (" + _RECOVERIES.format(cases=marks) +
            ") recovery WHERE recovery.case_no=root.case_no) AS recovery_open FROM (" +
            _ROOTS.format(cases=marks) + ") root", case_nos * 2,
        )
        roots = _group(cursor.fetchall(), "case_no")
        cursor.execute(
            "SELECT i.obligation_identity,i.funding_kind,i.amount_ntd,i.due_date "
            "FROM staff_obligation_installments i JOIN staff_obligations o "
            "ON o.obligation_identity=i.obligation_identity WHERE o.case_no IN (" + marks + ")",
            case_nos,
        )
        portions = _group(cursor.fetchall(), "obligation_identity")
        cursor.execute(
            "SELECT l.obligation_identity," + _FUNDING_SETTLEMENT_COLUMNS + _FUNDING_SETTLEMENT_SOURCE
            + "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
            + f"WHERE o.case_no IN ({marks}) GROUP BY l.obligation_identity,{_FUNDING_BANK_FORMAT}",
            case_nos,
        )
        settlements = _group(cursor.fetchall(), "obligation_identity")
    return {case: _classify_detail(roots[case], portions, settlements, today) for case in case_nos}


def _group(rows, field):
    result = defaultdict(list)
    for row in rows:
        result[row[field]].append(row)
    return result


def _classify(roots, installments, settlements, today) -> DueEvidence:
    return _classify_detail(roots, installments, settlements, today).evidence


def _classify_detail(roots, installments, settlements, today) -> StaffCaseDueSummary:
    if not roots:
        return StaffCaseDueSummary("review")
    seen = set()
    states: set[DueEvidence] = set()
    open_kinds: set[str] = set()
    open_due_dates: list[date] = []
    for row in roots:
        key = row["obligation_identity"]
        line = _line(row)
        if (key in seen or row["recovery_open"] or line.funding_unverified
                or row["payout_status"] in {"recovery_required", "anomaly"}
                or min(line.actual_ntd, line.expected_ntd, line.recognized_ntd) < 0
                or line.actual_ntd - line.disposed_overpayment_ntd > line.expected_ntd):
            return StaffCaseDueSummary("review")
        seen.add(key)
        settled = line.actual_ntd + line.recognized_ntd >= line.expected_ntd
        if row["payout_status"] == "completed" and not settled:
            return StaffCaseDueSummary("review")
        if settled:
            continue
        if row["confirmation_kind"] is not None:
            return StaffCaseDueSummary("review")
        if row["has_installments"]:
            splits = installments[key]
            kinds = [piece["funding_kind"] for piece in splits]
            if not kinds or len(set(kinds)) != len(kinds) or set(kinds) - {"client", "subsidy"}:
                return StaffCaseDueSummary("review")
            paid, unknown = project_staff_funding_settlements(settlements[key])
            balances = tuple((part.remaining_ntd, part.due_date, part.funding_kind) for part in
                             project_staff_funding_portions(splits, paid, unknown,
                                 settled_total=line.actual_ntd, amount_total=line.expected_ntd))
        else:
            balances = ((line.expected_ntd - line.actual_ntd, row["due_date"], "client"),)
        for amount, due_date, funding_kind in balances:
            if amount is None or (due_date is not None and type(due_date) is not date):
                return StaffCaseDueSummary("review")
            if amount > 0:
                states.add("not_scheduled" if due_date is None else "overdue" if due_date < today else "not_due")
                open_kinds.add(funding_kind)
                if due_date is not None:
                    open_due_dates.append(due_date)
    evidence: DueEvidence = next((state for state in ("overdue", "not_scheduled", "not_due") if state in states), "clear")
    if evidence != "not_due":
        return StaffCaseDueSummary(evidence)
    return StaffCaseDueSummary(
        evidence=evidence,
        subsidy_only_pending=(open_kinds == {"subsidy"}),
        earliest_due_date=min(open_due_dates) if open_due_dates else None,
    )
