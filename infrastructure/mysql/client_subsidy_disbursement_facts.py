"""Read formal G, P台 and R台 evidence without applying a settlement."""

from dataclasses import dataclass

from domains.client_finance.subsidy_funded_settlement import GovernmentFunding, PayoutAllocation


@dataclass(frozen=True, slots=True)
class SubsidyDisbursementFacts:
    government: GovernmentFunding | None
    government_pending: str | None
    staff_payouts: tuple[PayoutAllocation, ...]
    customer_refunds: tuple[PayoutAllocation, ...]
    conflicting_evidence: bool


def read_subsidy_disbursement_facts(cursor, case_no: str) -> SubsidyDisbursementFacts:
    """Use the caller's consistent transaction; this reader does not lock or write."""
    government, pending = _government_funding(cursor, case_no)
    staff, staff_conflict = _allocations(cursor, case_no, _STAFF_SQL)
    refunds, refund_conflict = _allocations(cursor, case_no, _REFUND_SQL)
    return SubsidyDisbursementFacts(government, pending, staff, refunds, staff_conflict or refund_conflict)


def _government_funding(cursor, case_no):
    cursor.execute(
        "SELECT entry.id, member.amount_ntd AS member_amount, entry.amount_ntd, "
        "bank.credit, bank.debit, bank.direction, bank.reconciliation_status, bank.summary, "
        "(SELECT SUM(m.amount_ntd) FROM government_subsidy_period_members m WHERE m.receipt_id=entry.id) frozen_total "
        "FROM government_subsidy_period_members member "
        "JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id "
        "JOIN finance_import_rows bank ON bank.id=entry.finance_import_row_id "
        "WHERE member.case_no=%s AND entry.reversal_of_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries r WHERE r.reversal_of_id=entry.id) "
        "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_operations op WHERE op.bank_entry_id=entry.id)",
        (case_no,),
    )
    roots = tuple(cursor.fetchall())
    if len(roots) != 1:
        return None, 'government_period_missing' if not roots else 'government_period_ambiguous'
    root, = roots
    if not _matches_bank(root, 'incoming') or root['member_amount'] <= 0:
        return None, 'government_period_bank_unverified'
    cursor.execute(
        "SELECT balance_identity, balance_kind, direction FROM government_subsidy_period_balances "
        "WHERE root_receipt_id=%s AND (balance_kind='original' OR case_no=%s)",
        (root['id'], case_no),
    )
    balances = tuple(cursor.fetchall())
    originals = [b for b in balances if b['balance_kind'] == 'original']
    if len(originals) != 1 or originals[0]['direction'] != 'receivable':
        return None, 'government_original_balance_unverified'
    if len(balances) != 1:
        return None, 'government_member_correction_unverified'

    cursor.execute(
        "SELECT op.action, op.amount_ntd, entry.id, entry.amount_ntd AS entry_amount, "
        "entry.reversal_of_id, bank.credit, bank.debit, bank.direction, bank.reconciliation_status, bank.summary, "
        "EXISTS (SELECT 1 FROM government_subsidy_period_entries r WHERE r.reversal_of_id=entry.id) reversed "
        "FROM government_subsidy_period_operations op "
        "LEFT JOIN government_subsidy_period_entries entry ON entry.id=op.bank_entry_id "
        "LEFT JOIN finance_import_rows bank ON bank.id=entry.finance_import_row_id "
        "WHERE op.balance_identity=%s ORDER BY op.id",
        (originals[0]['balance_identity'],),
    )
    net = root['amount_ntd']
    counted = {root['id']}
    for row in cursor.fetchall():
        if row['action'] in {'loss', 'absorb_overpayment', 'correction'} and row['id'] is None:
            continue
        if row['action'] == 'receipt' and row['id'] is None and row['amount_ntd'] == root['amount_ntd']:
            # Initial command points at the balance, not a second receipt entry.
            continue
        direction = {'receipt': 'incoming', 'refund': 'outgoing'}.get(row['action'])
        if (direction is None or row['id'] is None or row['id'] in counted
                or row['entry_amount'] != row['amount_ntd'] or row['reversal_of_id'] is not None
                or row['reversed'] or not _matches_bank(row, direction)):
            return None, 'government_period_bank_unverified'
        counted.add(row['id'])
        net += row['amount_ntd'] if direction == 'incoming' else -row['amount_ntd']
    if net != root['frozen_total']:
        return None, 'government_period_cash_not_exact'
    return GovernmentFunding(case_no, str(root['id']), int(root['member_amount'])), None


def _matches_bank(row, direction):
    amount, opposite = ('credit', 'debit') if direction == 'incoming' else ('debit', 'credit')
    return (row['reconciliation_status'] == 'reconciled' and row['direction'] == direction
            and row['summary'] != '人工補登' and row[amount] == row['amount_ntd'] and not row[opposite])


def read_selected_bank_staff_payout(
    cursor, case_no: str, bank_row_id: int,
) -> PayoutAllocation | None:
    """Tie one net, same-case formal payout link to the selected bank row.

    Staff Payables persists the event/link, not a reconciliation_status update.
    Its event is the owner proof; do not require an unrelated transport flag.
    """
    rows, conflict = _allocations(cursor, case_no, _SELECTED_STAFF_SQL, (bank_row_id,))
    return rows[0] if len(rows) == 1 and not conflict else None


def _allocations(cursor, case_no, sql, extra_params=()):
    cursor.execute(sql, (case_no, case_no, *extra_params))
    results = []
    conflict = False
    for row in cursor.fetchall():
        # Other-bank payouts are not evidence. A payout with missing bank
        # provenance cannot be certified as being from either funding source.
        if (row['format_id'] is not None and row['format_id'] != 'taishin') or row['manual_source']:
            continue
        if (row['format_id'] is None or row['direction'] != 'outgoing'
                or not row['recipient_valid']
                or row['invalid_reversal'] or row['allocated'] < row['reversed']):
            conflict = True
            continue
        net = row['allocated'] - row['reversed']
        if net:
            results.append(PayoutAllocation(case_no, str(row['id']), int(net)))
    return tuple(results), conflict


_STAFF_BASE_SQL = """
SELECT link.id, link.allocated_amount_ntd allocated, bank.format_id, bank.direction,
       (COALESCE(bank.summary,'')='人工補登'
        OR COALESCE(JSON_UNQUOTE(JSON_EXTRACT(bank.bank_references, '$.source')),'')='manual_supplement') manual_source,
       (e.staff_id=o.staff_id AND o.case_no=%s
        AND o.direction='payable_to_staff' AND o.obligation_kind='service_pay'
        AND o.status<>'cancelled'
        AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links ex
         JOIN staff_obligations eo ON eo.obligation_identity=ex.obligation_identity
         WHERE ex.payout_event_id=e.id AND (eo.staff_id<>e.staff_id OR eo.case_no<>o.case_no))) recipient_valid,
       (SELECT COALESCE(SUM(rl.allocated_amount_ntd),0)
        FROM staff_payout_events r JOIN staff_payout_obligation_links rl ON rl.payout_event_id=r.id
        WHERE r.reversal_of_event_id=e.id AND rl.obligation_identity=link.obligation_identity) reversed,
       EXISTS (SELECT 1 FROM staff_payout_events r
        WHERE r.reversal_of_event_id=e.id AND (r.staff_id<>e.staff_id OR NOT EXISTS
         (SELECT 1 FROM staff_payout_obligation_links rl WHERE rl.payout_event_id=r.id))) invalid_reversal
FROM staff_obligations o
JOIN staff_payout_obligation_links link ON link.obligation_identity=o.obligation_identity
JOIN staff_payout_events e ON e.id=link.payout_event_id
LEFT JOIN finance_import_rows bank ON bank.id=e.finance_import_row_id
WHERE o.case_no=%s AND e.event_type='payout' AND e.reversal_of_event_id IS NULL
"""

_STAFF_SQL = _STAFF_BASE_SQL + "ORDER BY link.id"
_SELECTED_STAFF_SQL = (
    _STAFF_BASE_SQL + "AND bank.id=%s ORDER BY link.id"
)

_REFUND_SQL = """
SELECT allocation.id, allocation.amount_ntd allocated, bank.format_id, bank.direction,
       (COALESCE(bank.summary,'')='人工補登'
        OR COALESCE(JSON_UNQUOTE(JSON_EXTRACT(bank.bank_references, '$.source')),'')='manual_supplement') manual_source,
       (e.case_no=%s AND o.direction='payable_to_client' AND o.status<>'cancelled'
        AND bank.reconciliation_status='reconciled') recipient_valid,
       (SELECT COALESCE(SUM(ra.amount_ntd),0) FROM client_ledger_entries r
        JOIN client_ledger_obligation_allocations ra ON ra.ledger_entry_id=r.id
        WHERE r.reversal_of_entry_id=e.id AND ra.obligation_identity=allocation.obligation_identity) reversed,
       EXISTS (SELECT 1 FROM client_ledger_entries r
        WHERE r.reversal_of_entry_id=e.id AND (r.case_no<>e.case_no OR r.entry_type<>'subsidy_return_reversal'
         OR NOT EXISTS (SELECT 1 FROM client_ledger_obligation_allocations ra
                        WHERE ra.ledger_entry_id=r.id))) invalid_reversal
FROM client_obligations o
JOIN client_ledger_obligation_allocations allocation ON allocation.obligation_identity=o.obligation_identity
JOIN client_ledger_entries e ON e.id=allocation.ledger_entry_id
LEFT JOIN finance_import_rows bank ON bank.id=e.finance_import_row_id
WHERE o.case_no=%s AND o.obligation_type='subsidy_return'
  AND e.entry_type='subsidy_return' AND e.reversal_of_entry_id IS NULL
ORDER BY allocation.id
"""
