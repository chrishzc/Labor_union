"""Refresh unsettled amounts and projections without rewriting settlement facts."""

from __future__ import annotations

import logging
from datetime import datetime
from dataclasses import dataclass
from typing import Protocol

from shared_kernel.business_time import current_business_instant

_logger = logging.getLogger(__name__)
_SETTLEMENT_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class CaseRefreshResult:
    root_settled: bool = False
    orders: int = 0
    staff_obligations: int = 0
    installments: int = 0
    refunds: int = 0
    rebalanced_installments: int = 0
    synced_projections: int = 0
    settlement_blocked: bool = False
    recomputed_principal: int = 0
    created_subsidy_refunds: int = 0
    retired_subsidy_installments: int = 0
    created_subsidy_coverage_receipts: int = 0

    @property
    def changed(self) -> bool:
        return any((self.orders, self.staff_obligations, self.installments, self.refunds,
                    self.rebalanced_installments, self.synced_projections, self.recomputed_principal,
                    self.created_subsidy_refunds, self.retired_subsidy_installments,
                    self.created_subsidy_coverage_receipts))


class CaseRefreshFailed(Exception):
    """A case did not finish; the repository has already rolled it back."""


class CaseSettlementReadFailed(Exception):
    """Repairs may have committed even when the post-refresh ledger cannot be read."""


@dataclass(frozen=True)
class RefreshedCaseSettlement:
    case_no: str
    ongoing_completed: bool | None
    ongoing_blocking_reasons: tuple[str, ...] = ()


class OpenAccountingRefreshPort(Protocol):
    def count_root_or_settled(self) -> int: ...
    def candidates(self, after: str, limit: int) -> tuple[str, ...]: ...
    def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult: ...
    def read_settlement_states(self, case_nos: tuple[str, ...]) -> tuple[RefreshedCaseSettlement, ...]: ...


@dataclass(frozen=True)
class OpenAccountingRefreshResult:
    scanned_open_cases: int
    updated_cases: int
    skipped_root_settled_cases: int
    updated_order_due_dates: int
    updated_staff_obligations: int
    updated_installments: int
    updated_refunds: int
    failed_cases: int
    rebalanced_installments: int = 0
    synced_projections: int = 0
    blocked_settlement_cases: tuple[str, ...] = ()
    skipped_root_or_settled_cases: int = 0
    as_of: datetime | None = None
    recomputed_principal_cases: int = 0
    created_subsidy_refunds: int = 0
    retired_subsidy_installments: int = 0
    created_subsidy_coverage_receipts: int = 0
    settlement_states: tuple[RefreshedCaseSettlement, ...] = ()
    settlement_states_omitted: int = 0


def refresh_open_accounting(
    repository: OpenAccountingRefreshPort, *, actor: str, batch_size: int = 100,
) -> OpenAccountingRefreshResult:
    if batch_size < 1:
        raise ValueError("accounting_refresh_invalid_batch_size")
    as_of = current_business_instant()
    skipped_at_start = repository.count_root_or_settled()
    scanned = updated = skipped = orders = obligations = installments = refunds = failed = 0
    rebalanced = projections = recomputed = new_refunds = retired = 0
    coverage_receipts = 0
    blocked: list[str] = []
    affected_count = 0
    sample: list[str] = []
    after = ""
    while candidates := repository.candidates(after, batch_size):
        for case_no in candidates:
            scanned += 1
            try:
                result = repository.refresh_case(case_no, actor=actor)
            except CaseRefreshFailed:
                failed += 1
                _logger.warning("Open accounting refresh failed: case_no=%s", case_no, exc_info=True)
                continue
            skipped += int(result.root_settled)
            if result.changed or result.settlement_blocked:
                affected_count += 1
                if len(sample) < _SETTLEMENT_SAMPLE_LIMIT:
                    sample.append(case_no)
            if result.settlement_blocked:
                blocked.append(case_no)
            updated += int(result.changed)
            recomputed += result.recomputed_principal
            new_refunds += result.created_subsidy_refunds
            retired += result.retired_subsidy_installments
            coverage_receipts += result.created_subsidy_coverage_receipts
            rebalanced += result.rebalanced_installments
            projections += result.synced_projections
            orders += result.orders
            obligations += result.staff_obligations
            installments += result.installments
            refunds += result.refunds
        after = candidates[-1]
    try:
        settlement_states = repository.read_settlement_states(tuple(sample)) if sample else ()
    except CaseSettlementReadFailed:
        # The read is a report, not part of the already committed repairs.
        _logger.warning("Cannot read post-refresh accounting settlement states", exc_info=True)
        settlement_states = tuple(RefreshedCaseSettlement(case_no, None, ("case_list_accounting_unavailable",))
                                  for case_no in sample)
    return OpenAccountingRefreshResult(
        scanned, updated, skipped, orders, obligations, installments, refunds, failed,
        rebalanced, projections, tuple(blocked), skipped_at_start, as_of,
        recomputed_principal_cases=recomputed, created_subsidy_refunds=new_refunds, retired_subsidy_installments=retired,
        created_subsidy_coverage_receipts=coverage_receipts,
        settlement_states=settlement_states, settlement_states_omitted=affected_count - len(sample),
    )
