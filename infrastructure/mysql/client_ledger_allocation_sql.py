"""SQL literals corresponding to the fixed Client Finance allocation kinds."""

from domains.client_finance.ledger_entry_types import (
    CLIENT_ALLOCATION_INCREASE_TYPES,
    CLIENT_ALLOCATION_REVERSAL_TYPES,
)

ALLOCATION_ENTRY_TYPES_SQL = ",".join(
    f"'{kind}'" for kind in (*CLIENT_ALLOCATION_INCREASE_TYPES, *CLIENT_ALLOCATION_REVERSAL_TYPES)
)
ALLOCATION_REVERSAL_TYPES_SQL = ",".join(f"'{kind}'" for kind in CLIENT_ALLOCATION_REVERSAL_TYPES)
