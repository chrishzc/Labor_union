"""Facts for reviewing one export month without creating a workbook or payment."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BlockedSettlementCase:
    case_no: str
    reason: str


@dataclass(frozen=True, slots=True)
class UnselectedSubsidyCase:
    case_no: str
    client_name: str
    identity_status: str
    full_subsidy: bool
    case_total_ntd: int
    client_paid_ntd: int
    client_unpaid_ntd: int
    subsidy_ntd: int
    staff_names: tuple[str, ...]
    plan_version: int


@dataclass(frozen=True, slots=True)
class AccountsPayablePreflight:
    needs_refresh_count: int = 0
    refresh_breakdown: str = ""
    blocked_settlement_cases: tuple[BlockedSettlementCase, ...] = ()
    unselected_scheme_cases: tuple[UnselectedSubsidyCase, ...] = ()
