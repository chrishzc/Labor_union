"""SQL literals corresponding to the fixed Client Finance allocation kinds."""

from domains.client_finance.ledger_entry_types import (
    CLIENT_ALLOCATION_INCREASE_TYPES,
    CLIENT_ALLOCATION_REVERSAL_TYPES,
    CLIENT_REFUND_PAYOUT_REVERSAL_TYPES,
    CLIENT_REFUND_PAYOUT_TYPES,
    CLIENT_SUBSIDY_PAYOUT_TYPES,
)

ALLOCATION_ENTRY_TYPES_SQL = ",".join(
    f"'{kind}'" for kind in (*CLIENT_ALLOCATION_INCREASE_TYPES, *CLIENT_ALLOCATION_REVERSAL_TYPES)
)
ALLOCATION_REVERSAL_TYPES_SQL = ",".join(f"'{kind}'" for kind in CLIENT_ALLOCATION_REVERSAL_TYPES)
SUBSIDY_PAYOUT_TYPES_SQL = ",".join(f"'{kind}'" for kind in CLIENT_SUBSIDY_PAYOUT_TYPES)
REFUND_PAYOUT_HISTORY_TYPES_SQL = ",".join(
    f"'{kind}'" for kind in (*CLIENT_REFUND_PAYOUT_TYPES, *CLIENT_REFUND_PAYOUT_REVERSAL_TYPES)
)


def valid_allocation_entry_sql(entry: str, original: str) -> str:
    """Qualified aliases are internal query literals, never input."""
    from domains.client_finance.ledger_entry_types import CLIENT_ALLOCATION_REVERSAL_PAIRS

    positives = ",".join(f"'{kind}'" for kind in CLIENT_ALLOCATION_INCREASE_TYPES)
    pairs = ",".join(f"('{undo}','{posted}')" for undo, posted in CLIENT_ALLOCATION_REVERSAL_PAIRS)
    return (
        f"({entry}.entry_type IN ({positives}) OR "
        f"({original}.case_no={entry}.case_no "
        f"AND ({entry}.entry_type,{original}.entry_type) IN ({pairs})))"
    )
