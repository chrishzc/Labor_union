"""Read same-case client cash and active balances for full subsidy settlement."""

from typing import Any

from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
from infrastructure.mysql.client_ledger_allocation_sql import ALLOCATION_ENTRY_TYPES_SQL, ALLOCATION_REVERSAL_TYPES_SQL

# Aliases o and e denote the refund obligation and its current event.
# close_refund preserves nominal principal but records neither cash nor noncash.
REFUND_WAIVED_PRINCIPAL_SQL = f"""
    GREATEST(0, e.after_amount_ntd - o.amount_due_ntd
        - COALESCE((
            SELECT SUM(CASE
                WHEN l.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL})
                THEN -a.amount_ntd ELSE a.amount_ntd END)
            FROM client_ledger_obligation_allocations a
            JOIN client_ledger_entries l ON l.id=a.ledger_entry_id
            WHERE a.obligation_identity=o.obligation_identity
            AND l.entry_type IN ({ALLOCATION_ENTRY_TYPES_SQL})
        ), 0)
        - COALESCE((
            SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n
            WHERE n.target_identity=o.obligation_identity
        ), 0))
"""


def load_full_subsidy_client_cash(
    cursor: Any, case_nos: tuple[str, ...],
) -> dict[str, FullSubsidyClientCash]:
    if not case_nos:
        return {}
    marks = ",".join("%s" for _ in case_nos)
    cursor.execute(
        f"""
        WITH cash AS (
            SELECT l.case_no,
                SUM(CASE WHEN l.entry_type='receipt' THEN l.amount_ntd
                    WHEN l.entry_type='reversal' AND original.entry_type='receipt'
                    THEN -l.amount_ntd ELSE 0 END) AS net_received,
                SUM(CASE WHEN l.entry_type='refund' THEN COALESCE(allocation.allocated, l.amount_ntd)
                    WHEN l.entry_type IN ('reversal','refund_reversal') AND original.entry_type='refund'
                    THEN -COALESCE(allocation.allocated, l.amount_ntd) ELSE 0 END) AS net_refunded,
                SUM(CASE WHEN l.entry_type IN ('subsidy_return','subsidy_advance') THEN l.amount_ntd
                    WHEN l.entry_type IN ('reversal','subsidy_return_reversal','subsidy_advance_reversal')
                    AND original.entry_type IN ('subsidy_return','subsidy_advance')
                    THEN -l.amount_ntd ELSE 0 END) AS subsidy_cash,
                SUM(CASE WHEN l.entry_type='receipt'
                    THEN l.amount_ntd-COALESCE(allocation.allocated,0)
                    WHEN l.entry_type='reversal' AND original.entry_type='receipt'
                    THEN COALESCE(allocation.allocated,0)-l.amount_ntd ELSE 0 END) AS unallocated_receipt,
                MAX(l.entry_type IN ('adjustment','fee','noncash')
                    OR (l.reversal_of_entry_id IS NOT NULL AND original.id IS NULL)) AS unexplained_cash
            FROM client_ledger_entries l
            LEFT JOIN client_ledger_entries original
                ON original.id=l.reversal_of_entry_id AND original.case_no=l.case_no
            LEFT JOIN (
                SELECT a.ledger_entry_id, SUM(a.amount_ntd) AS allocated
                FROM client_ledger_obligation_allocations a
                JOIN client_ledger_entries e ON e.id=a.ledger_entry_id
                WHERE e.case_no IN ({marks})
                GROUP BY a.ledger_entry_id
            ) allocation ON allocation.ledger_entry_id=l.id
            WHERE l.case_no IN ({marks})
            GROUP BY l.case_no
        ), obligations AS (
            SELECT o.case_no,
                SUM(CASE WHEN o.status='open' AND o.direction='receivable_from_client'
                    THEN o.amount_due_ntd ELSE 0 END) AS unpaid,
                SUM(CASE WHEN o.status='open' AND o.direction='payable_to_client'
                    AND o.obligation_type='refund' THEN o.amount_due_ntd ELSE 0 END) AS open_refund,
                MAX(o.obligation_type='subsidy_return') AS subsidy_return,
                (SUM(o.status='open' AND o.direction='payable_to_client' AND o.obligation_type='refund') > 1
                    OR MAX(COALESCE(control.amount_mode='manual',0)
                    OR (o.obligation_type IN ('adjustment','refund') AND (
                        original_stage.obligation_type IS NULL
                        OR original_stage.obligation_type NOT IN ('deposit','first','second')
                        OR (o.obligation_type='adjustment'
                            AND o.obligation_identity NOT LIKE 'client-correction:%%')
                    ))
                    OR EXISTS (SELECT 1 FROM client_finance_noncash_events n
                        WHERE n.target_identity=o.obligation_identity))) AS unsupported_obligation
            FROM client_obligations o
            LEFT JOIN client_obligations original_stage
                ON original_stage.obligation_identity=o.source_obligation_identity AND original_stage.case_no=o.case_no
            LEFT JOIN client_finance_amount_controls control ON control.obligation_identity=o.obligation_identity
            WHERE o.case_no IN ({marks}) AND o.status<>'cancelled'
            GROUP BY o.case_no
        )
        SELECT a.case_no,
            COALESCE(obligations.unpaid,0) AS unpaid,
            COALESCE(cash.net_received,0) AS net_received,
            COALESCE(obligations.open_refund,0) AS open_refund,
            COALESCE(cash.net_refunded,0) AS net_refunded,
            (COALESCE(obligations.subsidy_return,0) OR COALESCE(cash.subsidy_cash,0)<>0) AS subsidy_conflict,
            (COALESCE(obligations.unsupported_obligation,0)
                OR COALESCE(cash.unexplained_cash,0) OR COALESCE(cash.unallocated_receipt,0)<>0
                OR EXISTS (
                    SELECT 1 FROM client_obligations o
                    JOIN client_obligation_events e ON e.id=o.current_event_id
                    WHERE o.case_no=a.case_no AND o.obligation_type='refund'
                    AND o.status IN ('open','settled','cancelled')
                    AND {REFUND_WAIVED_PRINCIPAL_SQL}>0
                )
                OR EXISTS (SELECT 1 FROM client_over_refund_recoveries r WHERE r.case_no=a.case_no)
                OR EXISTS (SELECT 1 FROM client_receipt_overage_dispositions d WHERE d.case_no=a.case_no)
            ) AS unsupported_history
        FROM client_finance_accounts a
        LEFT JOIN cash ON cash.case_no=a.case_no
        LEFT JOIN obligations ON obligations.case_no=a.case_no
        WHERE a.case_no IN ({marks})
        """,
        case_nos * 4,
    )
    return {
        str(row["case_no"]): FullSubsidyClientCash(
            int(row["unpaid"]), int(row["net_received"]), int(row["open_refund"]),
            int(row["net_refunded"]), bool(row["subsidy_conflict"]), bool(row["unsupported_history"]),
        )
        for row in cursor.fetchall()
    }
