"""Pure staff-side evidence for case settlement, separate from payroll writes."""
from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class StaffSettlementLine:
    identity: str
    assignment_id: int
    staff_id: int
    expected_ntd: int
    actual_ntd: int
    recognized_ntd: int = 0
    funding_unverified: bool = False
    service_principal: bool = True
    disposed_overpayment_ntd: int = 0


@dataclass(frozen=True)
class StaffSettlementFacts:
    lines: tuple[StaffSettlementLine, ...]
    required_assignments: tuple[tuple[int, int, tuple[int, ...]], ...] = ()
    roster_known: bool = False
    recovery_open: bool = False
    order_status: str | None = None


def staff_settlement_blockers(facts: StaffSettlementFacts) -> tuple[str, ...]:
    pending: set[str] = set()
    if not facts.roster_known:
        pending.add("staff_payroll_unverified")
    work_by_root: dict[str, int] = defaultdict(int)
    for assignment_id, staff_id, ancestry in facts.required_assignments:
        matches = tuple(line for line in facts.lines
                        if line.service_principal and line.staff_id == staff_id
                        and line.assignment_id in (assignment_id, *ancestry))
        if not matches:
            pending.add("staff_payroll_missing")
        elif len(matches) != 1:
            pending.add("staff_payroll_unverified")
        else:
            work_by_root[matches[0].identity] += 1
    if any(uses > 1 for uses in work_by_root.values()):
        pending.add("staff_payroll_unverified")
    for row in facts.lines:
        if row.funding_unverified or min(row.expected_ntd, row.actual_ntd, row.recognized_ntd) < 0:
            pending.add("staff_payroll_unverified")
        if row.actual_ntd - row.disposed_overpayment_ntd > row.expected_ntd:
            pending.add("staff_payroll_overpayment")
        if row.actual_ntd + row.recognized_ntd < row.expected_ntd:
            pending.add("staff_payroll_pending")
    if facts.recovery_open:
        pending.add("staff_payroll_overpayment")
    return tuple(sorted(pending))
