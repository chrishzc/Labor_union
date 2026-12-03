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
    receipts: list[VerifiedCoverageReceipt] = []
    after_key = None
    try:
        while True:
            page = repository.list_for_case(case_no, after_key=after_key, limit=100, lock=lock)
            for receipt in page.receipts:
                payload = receipt.payload
                receipts.append(VerifiedCoverageReceipt(
                    payload.case_no, receipt.id, payload.payout_allocation_id,
                    payload.government_period_receipt_id,
                    tuple((target.obligation_identity, MoneyNTD(target.amount_ntd)) for target in payload.targets),
                    payload.reversal.original_receipt_id if payload.reversal else None,
                ))
            if page.next_key is None:
                break
            after_key = page.next_key
    except SubsidyCoverageReceiptConflict:
        return BalanceReconciliationNeeded(ReconciliationReason.INVALID_COVERAGE_LINEAGE)
    return project_obligation_balances(case_no, obligations, tuple(receipts))
