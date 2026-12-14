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


def current_stage_receipt_total(cursor, case_no, obligation_identity, settlement_identity, *, suffix):
    """Return notification evidence only while the exact stage receipt remains current."""
    cursor.execute(
        "SELECT l.id,l.entry_type,l.reconciliation_reference,l.reversal_of_entry_id,x.amount_ntd "
        "FROM client_ledger_obligation_allocations x JOIN client_ledger_entries l ON l.id=x.ledger_entry_id "
        "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
        "WHERE x.obligation_identity=%s AND l.case_no=%s AND l.entry_type IN ('receipt','refund','reversal','refund_reversal') "
        f"AND {valid_allocation_entry_sql('l', 'base')} ORDER BY l.id" + suffix,
        (obligation_identity, case_no),
    )
    ledger = cursor.fetchall()
    receipts = [row for row in ledger if row["entry_type"] == "receipt"
                and row["reconciliation_reference"] == settlement_identity]
    if not receipts:
        return None
    ids = tuple(row["id"] for row in receipts)
    # Historic reversals may refer to the receipt without a second allocation.
    # That invalidates its notification, but is not authority to invent a split.
    cursor.execute(
        "SELECT id FROM client_ledger_entries WHERE reversal_of_entry_id IN ("
        + ",".join("%s" for _ in ids) + ") AND case_no=%s AND entry_type='reversal' LIMIT 1" + suffix,
        (*ids, case_no),
    )
    if cursor.fetchone() is not None:
        return None
    received = sum(int(row["amount_ntd"]) for row in receipts)
    net = sum(
        int(row["amount_ntd"]) * (-1 if row["entry_type"] in ("refund", "reversal") else 1)
        for row in ledger
    )
    return received, net
