"""Load one case's coverage once and project balances in the caller's transaction."""

from domains.client_finance.obligation_balance_projection import (
    BalanceReconciliationNeeded,
    ObligationBalance,
    ObligationBalanceFacts,
    ReconciliationReason,
    VerifiedCoverageReceipt,
    project_obligation_balances,
)
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    CoverageReceipts,
    MySqlClientSubsidyCoverageReceipts,
    SubsidyCoverageReceiptConflict,
)
from shared_kernel.money import MoneyNTD


def load_case_obligation_balances(
    repository: MySqlClientSubsidyCoverageReceipts,
    case_no: str,
    obligations: tuple[ObligationBalanceFacts, ...],
    *,
    lock: bool = False,
) -> tuple[ObligationBalance, ...] | BalanceReconciliationNeeded:
    """Caller owns a consistent case snapshot (or case lock for writes)."""
    try:
        receipts: CoverageReceipts = tuple(repository.iter_for_case(case_no, lock=lock))
    except SubsidyCoverageReceiptConflict as error:
        receipts = error
    return project_case_obligation_balances(case_no, obligations, receipts)


def project_case_obligation_balances(
    case_no: str,
    obligations: tuple[ObligationBalanceFacts, ...],
    receipts: CoverageReceipts,
) -> tuple[ObligationBalance, ...] | BalanceReconciliationNeeded:
    if isinstance(receipts, SubsidyCoverageReceiptConflict):
        return BalanceReconciliationNeeded(ReconciliationReason.INVALID_COVERAGE_LINEAGE)
    return project_obligation_balances(case_no, obligations, tuple(VerifiedCoverageReceipt(
        receipt.payload.case_no, receipt.id, receipt.payload.payout_allocation_id,
        tuple((target.obligation_identity, MoneyNTD(target.amount_ntd)) for target in receipt.payload.targets),
        receipt.payload.reversal.original_receipt_id if receipt.payload.reversal else None,
        government_receipt_id=receipt.payload.government_period_receipt_id,
    ) for receipt in receipts))
