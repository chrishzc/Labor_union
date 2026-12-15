"""Client Finance ledger history and allocation entry kinds."""

from typing import Literal, get_args

ClientLedgerEntryType = Literal[
    "receipt", "refund", "adjustment", "reversal",
    "subsidy_return", "subsidy_advance",
    "refund_reversal", "subsidy_return_reversal", "subsidy_advance_reversal",
]
CLIENT_LEDGER_ENTRY_TYPES = frozenset(get_args(ClientLedgerEntryType))
CLIENT_SUBSIDY_PAYOUT_TYPES = ("subsidy_return", "subsidy_advance")
CLIENT_REFUND_PAYOUT_TYPES = ("refund", *CLIENT_SUBSIDY_PAYOUT_TYPES)
CLIENT_REFUND_PAYOUT_REVERSAL_TYPES = (
    "refund_reversal", "subsidy_return_reversal", "subsidy_advance_reversal",
)
CLIENT_ALLOCATION_INCREASE_TYPES = ("receipt", *CLIENT_REFUND_PAYOUT_TYPES)
CLIENT_ALLOCATION_REVERSAL_TYPES = ("reversal", *CLIENT_REFUND_PAYOUT_REVERSAL_TYPES)
CLIENT_ALLOCATION_ENTRY_TYPES = frozenset((*CLIENT_ALLOCATION_INCREASE_TYPES, *CLIENT_ALLOCATION_REVERSAL_TYPES))

CLIENT_ALLOCATION_REVERSAL_PAIRS = (
    ("reversal", "receipt"),
    ("refund_reversal", "refund"),
    ("subsidy_return_reversal", "subsidy_return"),
    ("subsidy_advance_reversal", "subsidy_advance"),
)
