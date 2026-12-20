"""Application acknowledgements, arrangement history and case markers; no money mutations."""
import json
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any
from pymysql.err import IntegrityError
from domains.finance_import.statement_archive import ArrangementEvent, CaseArrangement, SubsidyPlanEvent, CaseSubsidyPlan, ReconciledSubsidyEvidence
from domains.orders.lifecycle import OrderLifecycleStatus

from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from infrastructure.mysql.client_ledger_allocation_sql import ALLOCATION_REVERSAL_TYPES_SQL, valid_allocation_entry_sql
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.finance_import.accounting_workspace import CaseBankMemo, HistoricalAccountingMarker, HistoricalAccountingAmount, AccountingConflict, StoredSubsidyPlanCommand, SubsidyPlanPreview
from domains.finance_import.cancellation_code import extract_sinopac_memo_case_suffix
from subsystems.client_finance.virtual_account_resolution import resolve_case_virtual_account, resolve_client_virtual_account_suffix


_SUBSIDY_PLAN_RECEIPT_FAMILY = "finance_subsidy_plan/v1"
_CASE_MARKER_SQL = (
    "SELECT case_no,reason,actor,created_at,accounting_snapshot "
    "FROM finance_case_accounting_markers WHERE case_no"
)


def _historical_marker_from_row(row: dict[str, Any]) -> HistoricalAccountingMarker:
    snapshot = row["accounting_snapshot"]
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    return HistoricalAccountingMarker(
        row["case_no"], row["reason"], row["actor"], str(row["created_at"]),
        tuple(HistoricalAccountingAmount(**item) for item in snapshot["amounts"]),
        line_settlement_recorded=snapshot.get("line_settlement_recorded") is True,
    )


def build_accounting_workspace(connection, *, include_staff_availability: bool = True):
    """One composition for the case page, payable export and original owner writers."""
    from functools import partial
    from infrastructure.mysql.staff_case_settlement_repository import query_staff_case_settlement
    from infrastructure.mysql.case_staff_accounting_repository import (
        query_case_staff_accounting, query_case_staff_accounting_availability,
    )
    from infrastructure.mysql.client_payments_query_repository import query_cancellation_accounting, query_case_accounting, query_case_payment_terms
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from infrastructure.mysql.subsidy_confirmation_repository import preview_manual_subsidy_plan, apply_manual_subsidy_plan
    from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total
    from infrastructure.mysql.client_subsidy_obligation_writer import query_subsidy_coverage_pending_reason
    state = MySqlAccountingWorkspaceState(connection)
    return AccountingWorkspace(state, partial(query_case_accounting, connection),
        partial(query_case_staff_accounting, connection), MySqlMonthlyAccountingSource(connection).case_bank_facts,
        lambda case_no: query_case_subsidy_amount(connection, case_no).amount_ntd,
        partial(query_case_payment_terms, connection), plan=state.subsidy_plan,
        cancellation=partial(query_cancellation_accounting, connection),
        bank_memos=partial(query_case_bank_memos, connection),
        subsidy_plan_preview=partial(preview_manual_subsidy_plan, connection, allow_unpaid_refund_adjustment=True),
        subsidy_plan_apply=partial(apply_manual_subsidy_plan, connection),
        case_total=partial(query_case_pricing_total, connection),
        subsidy_evidence=partial(query_reconciled_subsidy_evidence, connection),
        subsidy_coverage_pending_reason=partial(query_subsidy_coverage_pending_reason, connection),
        subsidy_detail=partial(query_case_subsidy_amount, connection),
        order_status_allows_accounting_close=state.order_status_allows_accounting_close,
        staff_settlement=partial(query_staff_case_settlement, connection),
        staff_availability=(partial(query_case_staff_accounting_availability, connection)
                            if include_staff_availability else None),
        proven_correction_refund=partial(_proven_correction_refund_ntd, connection))


def query_reconciled_subsidy_evidence(
    connection, case_no: str, *, for_update: bool = False, include_government: bool = True,
    nowait: bool = False,
) -> ReconciledSubsidyEvidence:
    from subsystems.finance_import.query import BANK_CASE_PROOFS_SQL

    lock = (' FOR UPDATE NOWAIT' if nowait else ' FOR UPDATE') if for_update else ''
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.id,e.amount_ntd,e.finance_import_row_id,e.entry_type,"
            "r.id reversal_id,r.amount_ntd reversed_ntd,b.format_id,b.direction "
            "FROM client_ledger_entries e LEFT JOIN client_ledger_entries r "
            "ON r.reversal_of_entry_id=e.id AND r.case_no=e.case_no "
            "AND r.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal','subsidy_advance_reversal') "
            "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "WHERE e.case_no=%s AND (e.entry_type='receipt' OR "
            "(e.entry_type IN ('subsidy_return','subsidy_advance') "
            "AND b.format_id='taishin' AND b.direction='outgoing')) "
            "AND e.reversal_of_entry_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM client_over_refund_recovery_events adjustment "
            "WHERE adjustment.receipt_ledger_entry_id=e.id AND adjustment.event_type='collected') "
            "ORDER BY e.id,r.id" + lock, (case_no,),
        )
        ledger = cursor.fetchall()
        cursor.execute(
            "SELECT DISTINCT e.id,e.finance_import_row_id,l.id AS allocation_id,l.allocated_amount_ntd,"
            "b.reconciliation_status, EXISTS (SELECT 1 FROM staff_obligation_installments i "
            "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') AS has_subsidy_installment "
            "FROM staff_obligations o "
            "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
            "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
            "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "WHERE o.case_no=%s AND e.event_type='payout' "
            "AND b.format_id='taishin' AND b.direction='outgoing' "
            "AND COALESCE(b.summary,'')<>'人工補登' "
            "AND NOT EXISTS (SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
            "AND r.event_type IN ('return','reversal')) ORDER BY e.id" + lock, (case_no,),
        )
        staff = tuple(cursor.fetchall())
        government_received = False
        if include_government:
            cursor.execute(
                "SELECT e.id FROM government_subsidy_period_members m "
                "JOIN government_subsidy_period_entries e ON e.id=m.receipt_id "
                "WHERE m.case_no=%s AND e.reversal_of_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries r WHERE r.reversal_of_id=e.id) "
                "LIMIT 1" + lock, (case_no,),
            )
            government_received = cursor.fetchone() is not None
            if not government_received:
                cursor.execute(
                    "SELECT i.id FROM government_subsidy_transactions t "
                    "JOIN government_subsidy_allocations a ON a.transaction_id=t.id "
                    "JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id "
                    "WHERE i.case_no=%s AND t.transaction_status='succeeded' "
                    "AND a.allocation_type IN ('receipt','reversal') "
                    "GROUP BY i.id HAVING SUM(CASE WHEN a.allocation_type='receipt' "
                    "THEN a.allocated_amount ELSE -a.allocated_amount END)>0 LIMIT 1" + lock, (case_no,),
                )
                government_received = cursor.fetchone() is not None

        entries = {}
        reversed_amounts: dict[int, int] = {}
        for row in ledger:
            identity = int(row['id'])
            entries[identity] = row
            reversed_amounts[identity] = reversed_amounts.get(identity, 0) + int(row['reversed_ntd'] or 0)
        receipts = []
        refunds = []
        staff_payouts = [f"bank:{item['finance_import_row_id']}" for item in staff
                         if item.get("has_subsidy_installment", True)]
        bank_ids = {int(item['finance_import_row_id']) for item in staff}
        ambiguous = False
        for identity, row in entries.items():
            net = int(row['amount_ntd']) - reversed_amounts[identity]
            if net < 0:
                ambiguous = True
            if net <= 0:
                continue
            bank_id = row['finance_import_row_id']
            if bank_id is not None:
                bank_ids.add(int(bank_id))
            if row['entry_type'] == 'receipt':
                if bank_id is not None and row['direction'] != 'incoming':
                    ambiguous = True
                receipts.append((f'client:{identity}', net))
            else:
                refunds.append(f'bank:{bank_id}')
        if bank_ids:
            marks = ','.join(['%s'] * len(bank_ids))
            cursor.execute(
                "SELECT row_id FROM (" + BANK_CASE_PROOFS_SQL + ") proofs "
                f"WHERE row_id IN ({marks}) AND case_no<>%s LIMIT 1" + lock,
                (*sorted(bank_ids), case_no),
            )
            ambiguous |= cursor.fetchone() is not None
        if receipts:
            receipt_ids = tuple(int(identity.split(':')[1]) for identity, _ in receipts)
            marks = ','.join(['%s'] * len(receipt_ids))
            cursor.execute(
                "SELECT o.case_no FROM client_ledger_obligation_allocations a "
                "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
                f"WHERE a.ledger_entry_id IN ({marks}) AND o.case_no<>%s LIMIT 1" + lock,
                (*receipt_ids, case_no),
            )
            ambiguous |= cursor.fetchone() is not None
    return ReconciledSubsidyEvidence(
        tuple(receipts), tuple(dict.fromkeys(staff_payouts)), tuple(dict.fromkeys(refunds)),
        government_received, ambiguous, _staff_subsidy_paid_amount(staff),
    )





def query_reconciled_subsidy_evidence_batch(
    connection, case_nos: tuple[str, ...], *, include_government: bool = True,
) -> dict[str, ReconciledSubsidyEvidence]:
    """Batch-load reconciled subsidy evidence for monthly accounting without per-case N+1 SQL."""
    from collections import defaultdict
    from subsystems.finance_import.query import BANK_CASE_PROOFS_SQL

    unique_cases = tuple(dict.fromkeys(case_nos))
    if not unique_cases:
        return {}

    results: dict[str, ReconciledSubsidyEvidence] = {}
    chunk_size = 200
    with connection.cursor() as cursor:
        for offset in range(0, len(unique_cases), chunk_size):
            chunk = unique_cases[offset:offset + chunk_size]
            marks = ",".join("%s" for _ in chunk)
            cursor.execute(
                "SELECT e.case_no,e.id,e.amount_ntd,e.finance_import_row_id,e.entry_type,"
                "r.id reversal_id,r.amount_ntd reversed_ntd,b.format_id,b.direction "
                "FROM client_ledger_entries e LEFT JOIN client_ledger_entries r "
                "ON r.reversal_of_entry_id=e.id AND r.case_no=e.case_no "
                "AND r.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal','subsidy_advance_reversal') "
                "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
                f"WHERE e.case_no IN ({marks}) AND (e.entry_type='receipt' OR "
                "(e.entry_type IN ('subsidy_return','subsidy_advance') "
                "AND b.format_id='taishin' AND b.direction='outgoing')) "
                "AND e.reversal_of_entry_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM client_over_refund_recovery_events adjustment "
                "WHERE adjustment.receipt_ledger_entry_id=e.id AND adjustment.event_type='collected') "
                "ORDER BY e.case_no,e.id,r.id",
                chunk,
            )
            ledger_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in cursor.fetchall():
                ledger_by_case[str(row["case_no"])].append(row)

            cursor.execute(
                "SELECT DISTINCT o.case_no,e.id,e.finance_import_row_id,l.id AS allocation_id,l.allocated_amount_ntd,"
                "b.reconciliation_status, EXISTS (SELECT 1 FROM staff_obligation_installments i "
                "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') AS has_subsidy_installment "
                "FROM staff_obligations o "
                "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
                "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
                "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
                f"WHERE o.case_no IN ({marks}) AND e.event_type='payout' "
                "AND b.format_id='taishin' AND b.direction='outgoing' "
                "AND COALESCE(b.summary,'')<>'人工補登' "
                "AND NOT EXISTS (SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
                "AND r.event_type IN ('return','reversal')) ORDER BY o.case_no,e.id",
                chunk,
            )
            staff_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in cursor.fetchall():
                staff_by_case[str(row["case_no"])].append(row)

            gov_cases: set[str] = set()
            if include_government:
                cursor.execute(
                    "SELECT DISTINCT m.case_no FROM government_subsidy_period_members m "
                    "JOIN government_subsidy_period_entries e ON e.id=m.receipt_id "
                    f"WHERE m.case_no IN ({marks}) AND e.reversal_of_id IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries r WHERE r.reversal_of_id=e.id)",
                    chunk,
                )
                gov_cases.update(str(row["case_no"]) for row in cursor.fetchall())
                remaining = tuple(c for c in chunk if c not in gov_cases)
                if remaining:
                    rem_marks = ",".join("%s" for _ in remaining)
                    cursor.execute(
                        "SELECT DISTINCT i.case_no, i.id FROM government_subsidy_transactions t "
                        "JOIN government_subsidy_allocations a ON a.transaction_id=t.id "
                        "JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id "
                        f"WHERE i.case_no IN ({rem_marks}) AND t.transaction_status='succeeded' "
                        "AND a.allocation_type IN ('receipt','reversal') "
                        "GROUP BY i.case_no, i.id HAVING SUM(CASE WHEN a.allocation_type='receipt' "
                        "THEN a.allocated_amount ELSE -a.allocated_amount END)>0",
                        remaining,
                    )
                    gov_cases.update(str(row["case_no"]) for row in cursor.fetchall())

            per_case_receipts: dict[str, list[tuple[str, int]]] = {}
            per_case_refunds: dict[str, list[str]] = {}
            per_case_staff_payouts: dict[str, list[str]] = {}
            per_case_ambiguous: dict[str, bool] = {}
            bank_owners: dict[int, set[str]] = defaultdict(set)
            receipt_owners: dict[int, str] = {}

            for case_no in chunk:
                ledger = ledger_by_case.get(case_no, [])
                staff = tuple(staff_by_case.get(case_no, []))
                entries: dict[int, dict[str, Any]] = {}
                reversed_amounts: dict[int, int] = {}
                for row in ledger:
                    identity = int(row["id"])
                    entries[identity] = row
                    reversed_amounts[identity] = reversed_amounts.get(identity, 0) + int(row["reversed_ntd"] or 0)
                receipts: list[tuple[str, int]] = []
                refunds: list[str] = []
                staff_payouts = [
                    f"bank:{item['finance_import_row_id']}"
                    for item in staff
                    if item.get("has_subsidy_installment", True)
                ]
                for item in staff:
                    bank_owners[int(item["finance_import_row_id"])].add(case_no)
                ambiguous = False
                for identity, row in entries.items():
                    net = int(row["amount_ntd"]) - reversed_amounts[identity]
                    if net < 0:
                        ambiguous = True
                    if net <= 0:
                        continue
                    bank_id = row["finance_import_row_id"]
                    if bank_id is not None:
                        bank_owners[int(bank_id)].add(case_no)
                    if row["entry_type"] == "receipt":
                        if bank_id is not None and row["direction"] != "incoming":
                            ambiguous = True
                        receipts.append((f"client:{identity}", net))
                        receipt_owners[identity] = case_no
                    else:
                        refunds.append(f"bank:{bank_id}")
                per_case_receipts[case_no] = receipts
                per_case_refunds[case_no] = refunds
                per_case_staff_payouts[case_no] = staff_payouts
                per_case_ambiguous[case_no] = ambiguous

            if bank_owners:
                all_bank_ids = tuple(sorted(bank_owners))
                for b_off in range(0, len(all_bank_ids), chunk_size):
                    b_chunk = all_bank_ids[b_off:b_off + chunk_size]
                    b_marks = ",".join("%s" for _ in b_chunk)
                    cursor.execute(
                        "SELECT DISTINCT row_id, case_no FROM (" + BANK_CASE_PROOFS_SQL + ") proofs "
                        f"WHERE row_id IN ({b_marks})",
                        b_chunk,
                    )
                    for row in cursor.fetchall():
                        proof_case = row.get("case_no")
                        if proof_case is None:
                            continue
                        for owner in bank_owners[int(row["row_id"])]:
                            if proof_case != owner:
                                per_case_ambiguous[owner] = True

            if receipt_owners:
                all_receipt_ids = tuple(sorted(receipt_owners))
                for r_off in range(0, len(all_receipt_ids), chunk_size):
                    r_chunk = all_receipt_ids[r_off:r_off + chunk_size]
                    r_marks = ",".join("%s" for _ in r_chunk)
                    cursor.execute(
                        "SELECT DISTINCT a.ledger_entry_id, o.case_no "
                        "FROM client_ledger_obligation_allocations a "
                        "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
                        f"WHERE a.ledger_entry_id IN ({r_marks})",
                        r_chunk,
                    )
                    for row in cursor.fetchall():
                        owner = receipt_owners[int(row["ledger_entry_id"])]
                        if row.get("case_no") is not None and row["case_no"] != owner:
                            per_case_ambiguous[owner] = True

            for case_no in chunk:
                staff = tuple(staff_by_case.get(case_no, []))
                results[case_no] = ReconciledSubsidyEvidence(
                    tuple(per_case_receipts[case_no]),
                    tuple(dict.fromkeys(per_case_staff_payouts[case_no])),
                    tuple(dict.fromkeys(per_case_refunds[case_no])),
                    case_no in gov_cases,
                    per_case_ambiguous[case_no],
                    _staff_subsidy_paid_amount(staff),
                )
    return results


def _staff_subsidy_paid_amount(rows) -> int | None:
    amounts = tuple(row.get("allocated_amount_ntd") for row in rows if row.get("reconciliation_status") != "excluded")
    return sum(amount for amount in amounts if amount is not None) if (
        amounts and all(amount is not None and amount > 0 for amount in amounts)
    ) else None

def query_case_bank_memos(connection, case_no):
    """Read original Taishin notes under the canonical case account; no cash inference."""
    with connection.cursor() as cursor:
        account = resolve_case_virtual_account(cursor, case_no)
        if account['result'] != 'resolved' or not account['virtual_account']:
            return ()
        suffix = account['virtual_account'][-6:]
        resolution = resolve_client_virtual_account_suffix(cursor, suffix)
        if resolution['result'] != 'resolved' or resolution['case_no'] != case_no:
            return ()
        fullwidth = suffix.translate(str.maketrans('0123456789', '０１２３４５６７８９'))
        cursor.execute(
            "SELECT id,transaction_date,memo FROM finance_import_rows "
            "WHERE format_id='taishin' AND direction='outgoing' "
            "AND (memo LIKE %s OR memo LIKE %s) ORDER BY transaction_date,id",
            (f'%{suffix}%', f'%{fullwidth}%'),
        )
        rows = cursor.fetchall()
        result = []
        for row in rows:
            if extract_sinopac_memo_case_suffix(row['memo']) != suffix:
                continue
            occurred = row['transaction_date']
            result.append(CaseBankMemo(f"finance-import-row:{row['id']}",
                occurred.isoformat() if hasattr(occurred, 'isoformat') else str(occurred) if occurred else None,
                row['memo']))
        return tuple(result)


def _subsidy_plan_event(row: dict) -> SubsidyPlanEvent:
    namespace, _, source_key = str(row["operation_key"]).partition(":")
    source_id = source_key.partition(":")[0]
    source = {"bank-subsidy": "bank", "receipt-subsidy": "receipt"}.get(namespace, "manual")
    return SubsidyPlanEvent(
        int(row["version"]), row["scheme"], row["actor"],
        datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat(), source,
        f"finance-import-row:{source_id}" if source == "bank" else None,
        f"client:{source_id}" if source == "receipt" else None,
    )


def _arrangement_event(row: dict) -> ArrangementEvent:
    return ArrangementEvent(
        int(row["version"]), row["action"], row["reason"], row["actor"],
        datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat(),
    )


class MySqlAccountingWorkspaceState:
    def __init__(self, connection):
        self.connection = connection

    def case_client(self, case_no):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT c.name FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s", (case_no,))
            row = cursor.fetchone()
        if row is None:
            raise LookupError("accounting_case_not_found")
        return str(row["name"])

    def lock_arrangement_case(self, case_no):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            row = cursor.fetchone()
            if row is None or row["case_no"] != case_no:
                raise LookupError("accounting_case_not_found")

    def subsidy_plan(self, case_no, *, for_update=False):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT version,scheme,actor,operation_key,UNIX_TIMESTAMP(created_at) created_epoch "
                "FROM finance_case_subsidy_plan_events WHERE case_no=%s ORDER BY version"
                + (" FOR UPDATE" if for_update else ""), (case_no,))
            events = tuple(_subsidy_plan_event(row) for row in cursor.fetchall())
        return CaseSubsidyPlan(case_no, events[-1].version if events else 0, events)

    def case_list_plan_arrangement_batch(
        self, case_nos: tuple[str, ...],
    ) -> dict[str, tuple[CaseSubsidyPlan, CaseArrangement] | ValueError | LookupError]:
        if not case_nos:
            return {}
        marks = ",".join("%s" for _ in case_nos)
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT e.case_no,e.version,e.scheme,e.actor,e.operation_key,"
                "UNIX_TIMESTAMP(e.created_at) created_epoch FROM finance_case_subsidy_plan_events e "
                f"WHERE e.case_no IN ({marks}) AND e.version=(SELECT MAX(latest.version) "
                "FROM finance_case_subsidy_plan_events latest WHERE latest.case_no=e.case_no)",
                case_nos,
            )
            plans = {row["case_no"]: row for row in cursor.fetchall()}
            cursor.execute(
                "SELECT e.case_no,e.version,e.action,e.reason,e.actor,"
                "UNIX_TIMESTAMP(e.created_at) created_epoch FROM finance_case_arrangement_events e "
                f"WHERE e.case_no IN ({marks}) AND e.version=(SELECT MAX(latest.version) "
                "FROM finance_case_arrangement_events latest WHERE latest.case_no=e.case_no)",
                case_nos,
            )
            arrangements = {row["case_no"]: row for row in cursor.fetchall()}
        result: dict[str, tuple[CaseSubsidyPlan, CaseArrangement] | ValueError | LookupError] = {}
        for case_no in case_nos:
            try:
                plan = _subsidy_plan_event(plans[case_no]) if case_no in plans else None
                arrangement = _arrangement_event(arrangements[case_no]) if case_no in arrangements else None
                result[case_no] = (
                    CaseSubsidyPlan(case_no, plan.version, (plan,)) if plan else CaseSubsidyPlan(case_no),
                    CaseArrangement(case_no, arrangement.version, (arrangement,)) if arrangement else CaseArrangement(case_no),
                )
            except (LookupError, ValueError) as error:
                result[case_no] = error
        return result

    def subsidy_plan_command(self, key):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no,version,scheme,actor FROM finance_case_subsidy_plan_events WHERE operation_key=%s", (key,))
            row = cursor.fetchone()
        if row is None:
            return None
        receipt = AdminCommandRepository(self.connection).load_receipt(
            _SUBSIDY_PLAN_RECEIPT_FAMILY, sha256(key.encode()).hexdigest(),
        )
        reminder = json.loads(receipt["result_snapshot"])["manual_adjustment_reminder"] if receipt else None
        return StoredSubsidyPlanCommand(
            (row["case_no"], int(row["version"]) - 1, row["scheme"], row["actor"]), reminder,
        )

    def append_subsidy_plan(self, case_no, version, scheme, actor, key, *, bank_row_id=None, receipt_id=None,
                            preview: SubsidyPlanPreview | None = None):
        if key.startswith(("bank-subsidy:", "receipt-subsidy:")):
            raise ValueError("reserved_subsidy_confirmation_key")
        if bank_row_id is not None or receipt_id is not None:
            source_id = bank_row_id if bank_row_id is not None else receipt_id
            if type(source_id) is not int or source_id <= 0:
                raise ValueError("subsidy_confirmation_source_invalid")
            namespace = "bank-subsidy" if bank_row_id is not None else "receipt-subsidy"
            key = f"{namespace}:{source_id}:" + sha256(key.encode()).hexdigest()
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) VALUES (%s,%s,%s,%s,%s)", (case_no,version,scheme,actor,key))
            if preview is not None and (
                preview.manual_adjustment_reminder is not None or preview.obsolete_staff_subsidy_portions
            ):
                result_snapshot: dict[str, Any] = {"manual_adjustment_reminder": preview.manual_adjustment_reminder}
                if preview.obsolete_staff_subsidy_portions:
                    result_snapshot["retired_staff_subsidy_portions"] = [
                        {"obligation_identity": portion.identity, "amount_ntd": portion.amount_ntd,
                         "due_date": portion.due_date.isoformat() if portion.due_date is not None else None,
                         "reason": "superseded_unpaid_split_portion"}
                        for portion in preview.obsolete_staff_subsidy_portions
                    ]
                request_fingerprint = fingerprint_payload({
                    "case_no": case_no, "expected_version": version - 1, "scheme": scheme, "actor": actor,
                })
                AdminCommandRepository(self.connection).save_receipt(
                    _SUBSIDY_PLAN_RECEIPT_FAMILY, sha256(key.encode()).hexdigest(),
                    request_fingerprint.value, preview.fingerprint.value, actor, "Confirm subsidy plan",
                    result_snapshot,
                )
        except IntegrityError as error:
            if error.args[0] == 1062:
                raise AccountingConflict("subsidy_plan_version_changed") from None
            raise

    def arrangement(self, case_no, *, for_update=False):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT version,action,reason,actor,UNIX_TIMESTAMP(created_at) created_epoch FROM finance_case_arrangement_events WHERE case_no=%s ORDER BY version" + (" FOR UPDATE" if for_update else ""), (case_no,))
            events = tuple(_arrangement_event(row) for row in cursor.fetchall())
        return CaseArrangement(case_no, events[-1].version if events else 0, events)

    def arrangement_command(self, key):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no,version,action,reason,actor FROM finance_case_arrangement_events WHERE operation_key=%s", (key,))
            row = cursor.fetchone()
        return None if row is None else (row["case_no"], int(row["version"])-1, row["action"], row["reason"], row["actor"])

    def append_arrangement(self, case_no, version, action, reason, actor, key):
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("INSERT INTO finance_case_arrangement_events(case_no,version,action,reason,actor,operation_key) VALUES (%s,%s,%s,%s,%s,%s)",
                    (case_no, version, action, reason, actor, key))
        except IntegrityError as error:
            if error.args[0] == 1062:
                raise AccountingConflict("arrangement_version_changed") from None
            raise

    def marker(self, case_no: str) -> HistoricalAccountingMarker | None:
        with self.connection.cursor() as cursor:
            cursor.execute(_CASE_MARKER_SQL + "=%s", (case_no,))
            row = cursor.fetchone()
        return _historical_marker_from_row(row) if row is not None else None

    def case_list_markers_batch(
        self, case_nos: tuple[str, ...],
    ) -> dict[str, HistoricalAccountingMarker | LookupError | ValueError]:
        if not case_nos:
            return {}
        marks = ",".join("%s" for _ in case_nos)
        with self.connection.cursor() as cursor:
            cursor.execute(_CASE_MARKER_SQL + f" IN ({marks})", case_nos)
            rows = cursor.fetchall()
        markers: dict[str, HistoricalAccountingMarker | LookupError | ValueError] = {}
        for row in rows:
            try:
                markers[row["case_no"]] = _historical_marker_from_row(row)
            except (LookupError, ValueError) as error:
                markers[row["case_no"]] = error
            except TypeError as error:
                invalid = ValueError("historical_accounting_marker_invalid")
                invalid.__cause__ = error
                markers[row["case_no"]] = invalid
        return markers

    def order_status_allows_accounting_close(self, case_no: str, *, for_update: bool = False) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM orders WHERE case_no=%s" + (" FOR UPDATE" if for_update else ""),
                (case_no,),
            )
            row = cursor.fetchone()
        return row is not None and row["status"] in (
            OrderLifecycleStatus.CANCELLED,
            OrderLifecycleStatus.ESTABLISHED_UNSERVED,
        )

    def marker_command(self, key: str) -> tuple[str, str, str, dict[str, str]] | None:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no,reason,actor,source_versions FROM finance_case_accounting_markers WHERE operation_key=%s", (key,))
            row = cursor.fetchone()
        if row is None:
            return None
        versions = row["source_versions"]
        return row["case_no"], row["reason"], row["actor"], json.loads(versions) if isinstance(versions, str) else versions

    def mark(self, case_no, reason, actor, versions, key, amounts):
        with self.connection.cursor() as cursor:
            try:
                cursor.execute("INSERT INTO finance_case_accounting_markers(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) VALUES (%s,%s,%s,%s,%s,%s)", (case_no, reason, actor, json.dumps(versions, sort_keys=True), key, json.dumps({"amounts": [asdict(item) for item in amounts], "line_settlement_recorded": True}, sort_keys=True)))
            except IntegrityError as error:
                if error.args[0] == 1062:
                    raise AccountingConflict("historical_accounting_already_marked") from None
                raise

    def dismissed(self, case_no: str, *, for_update: bool = False) -> dict[tuple[str, str, int], tuple[str, str]]:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT item_identity,warning_kind,difference_ntd,actor,created_at FROM finance_accounting_dismissals WHERE case_no=%s OR item_identity LIKE 'staff-overpayment:%%'" + (" FOR UPDATE" if for_update else ""), (case_no,))
            rows = cursor.fetchall()
        return {(row["item_identity"], row["warning_kind"], int(row["difference_ntd"])): (row["actor"], str(row["created_at"])) for row in rows}

    def payment_cases(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no FROM client_ledger_entries UNION "
                "SELECT o.case_no FROM staff_payable_projections p JOIN staff_obligations o "
                "ON o.obligation_identity=p.obligation_identity ORDER BY case_no"
            )
            return tuple(row["case_no"] for row in cursor.fetchall())

    def dismiss(self, case_no, warning, actor):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_accounting_dismissals(case_no,item_identity,warning_kind,difference_ntd,source_version,actor) VALUES (%s,%s,%s,%s,%s,%s)",
                (case_no, warning.item_identity, warning.kind, warning.difference_ntd, warning.source_version, actor),
            )

    def begin(self):
        self.connection.begin()

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()


def query_subsidy_payable_handoff(
    connection, case_no, *, proposed_scheme=None, payroll_candidate_total=None,
    complete_payroll_total: int | None = None, bank_candidate=False,
    preloaded_case=None, preloaded_order_row=None,
):
    """Borrow current Orders, owner money facts and the last saved plan; query only."""
    from domains.finance_import.statement_archive import proves_historical_full_customer_advance
    from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff
    if preloaded_order_row is not None:
        row = preloaded_order_row
    else:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.status,EXISTS(SELECT 1 FROM client_obligations b "
                "WHERE b.case_no=o.case_no AND b.obligation_type='subsidy_return' "
                "AND b.direction='payable_to_client' AND b.status='open' AND b.amount_due_ntd>0) "
                "AS has_customer_subsidy_payable FROM orders o WHERE o.case_no=%s", (case_no,))
            row = cursor.fetchone()
    if row is None:
        raise LookupError('accounting_case_not_found')
    case = (
        preloaded_case
        if preloaded_case is not None
        else build_accounting_workspace(connection, include_staff_availability=False).query(case_no)
    )
    funding = case.funding
    status = str(row['status'])
    staff_total = complete_payroll_total if complete_payroll_total is not None else case.staff_receivable_ntd
    if staff_total is None:
        staff_total = payroll_candidate_total
    total = case.scheme_case_total_ntd if case.scheme_case_total_ntd is not None else staff_total
    cash = case.cash_by_flow
    funding_conflict = funding is not None and staff_total is not None and funding.total_ntd != staff_total
    # Client funding excludes any holiday premium, but the difference alone
    # does not prove its cause. Only classify a reconciled full-subsidy case
    # whose approved Orders and formal payroll totals match as unallocated.
    unallocated_service_funding = bool(
        funding is not None and staff_total is not None and staff_total > funding.total_ntd > 0
        and case.full_subsidy and not case.historical_stages and not case.scheme_conflict
        and case.customer_amount_ntd == 0 and not row["has_customer_subsidy_payable"]
        and case.subsidy_ntd == funding.total_ntd
        and case.scheme_case_total_ntd == case.staff_receivable_ntd == staff_total
        and case.unallocated_service_difference_ntd == staff_total - funding.total_ntd
    )
    evidence = case.reconciled_subsidy_evidence
    customer_paid = evidence.customer_received if evidence is not None else None
    staff = tuple(item for item in case.staff_items if item.direction == 'payable' and item.summary_included)
    saved_advance = bool(bank_candidate and proposed_scheme == 'advance'
                         and case.subsidy_plan is not None
                         and case.subsidy_plan.selected_scheme == 'advance'
                         and not case.scheme_conflict)
    handoff_customer_amount = case.customer_amount_ntd
    settled_original_stages = (
        status == '訂單完成' and not case.historical_stages and not case.full_subsidy
        and total is not None and customer_paid is not None and customer_paid > total
        and handoff_customer_amount == customer_paid
        and (progress := case.collection_progress) is not None
        and progress.sources_complete and progress.stage == 'scheme'
    )
    candidate_has_correction = (
        bank_candidate and proposed_scheme == 'advance' and saved_advance
        and bool(row['has_customer_subsidy_payable']) and evidence is not None and not evidence.ambiguous
        and total is not None and customer_paid is not None and customer_paid > total
        and (handoff_customer_amount in (None, total) or settled_original_stages)
    )
    corrected_split_self_pay = None
    if (not bank_candidate and proposed_scheme == 'split' and not case.full_subsidy
            and evidence is not None and not evidence.ambiguous and total is not None
            and case.subsidy_ntd is not None and 0 < case.subsidy_ntd < total
            and case.customer_amount_ntd == total and customer_paid is not None
            and total - case.subsidy_ntd < customer_paid < total
            and status in {'訂單完成', '歷史訂單－服務完成', '歷史訂單－帳務完成'}
            and _has_current_shortened_service_receipt(connection, case_no)):
        corrected_split_self_pay = total - case.subsidy_ntd
    proof = _load_existing_advance_correction(connection, case_no) if candidate_has_correction else (0, None, None, None, None)
    if (candidate_has_correction and settled_original_stages
            and total is not None and customer_paid is not None
            and proof[4] == customer_paid - total):
        # The UI retains the original frozen installments. Only the proved
        # Terms refund reconciles that nominal amount to this handoff's net
        # billing. The actual receipt and the refund liability stay separate.
        handoff_customer_amount = total
    confirmed_scheme = case.scheme if case.scheme in {"split", "advance", "direct"} else None
    historical_paid_advance = (
        (proposed_scheme or confirmed_scheme) == 'advance' and case.historical_stages
        and evidence is not None and proves_historical_full_customer_advance(
            total, case.subsidy_ntd, case.customer_amount_ntd, evidence,
        )
    )
    full_subsidy_eligibility = False if historical_paid_advance else case.full_subsidy_eligibility
    if (confirmed_scheme == "split" and proposed_scheme in (None, "split")
            and status in {"訂單完成", "訂單取消", "歷史訂單－服務完成"}):
        split_cash = proven_split_customer_self_pay_ntd(connection, case)
        if split_cash is not None:
            customer_paid = split_cash
    if proposed_scheme is not None and not (bank_candidate and full_subsidy_eligibility is True):
        confirmed_scheme = proposed_scheme
    proven_general_refund_ntd: int | None = None
    untouched_advance_subsidy_liability = False
    if (not bank_candidate and confirmed_scheme == 'advance'
            and status == '訂單完成' and not case.historical_stages and not case.full_subsidy
            and evidence is not None and not evidence.ambiguous
            and total is not None and customer_paid is not None and customer_paid > total
            and (advance_progress := case.collection_progress) is not None
            and advance_progress.sources_complete and advance_progress.stage == 'scheme'
            and handoff_customer_amount is not None):
        correction_refund_ntd, proven_general_refund_ntd = _proven_advance_refunds(connection, case_no)
        if handoff_customer_amount - correction_refund_ntd == total:
            handoff_customer_amount = total
    # A receipt overage reconciles the customer's advance, not the separate subsidy
    # liability. On the bank path independently prove that liability was not touched.
    if (candidate_has_correction and confirmed_scheme == 'advance'
            and status == '訂單完成' and not case.historical_stages and not case.full_subsidy
            and total is not None and customer_paid is not None
            and case.subsidy_ntd is not None and case.subsidy_ntd > 0
            and proof[4] != customer_paid - total
            and (bank_progress := case.collection_progress) is not None
            and bank_progress.sources_complete and bank_progress.stage == 'scheme'
            and (handoff_customer_amount == total or settled_original_stages)
            and _has_untouched_advance_subsidy_liability(connection, case_no, case.subsidy_ntd)):
        _, proved_refund = _proven_advance_refunds(connection, case_no)
        if proved_refund == customer_paid - total:
            proven_general_refund_ntd = proved_refund
            untouched_advance_subsidy_liability = True
            handoff_customer_amount = total
    return decide_subsidy_handoff(SubsidyHandoffFacts(
        confirmed_scheme,
        case.scheme, case.scheme_conflict, status, total,
        case.subsidy_ntd, handoff_customer_amount, customer_paid,
        sum(item.actual_ntd for item in staff) if staff else None,
        None if cash is None else cash['PT'], None if cash is None else cash['RT'],
        None if cash is None else cash['G'], bool(row['has_customer_subsidy_payable']),
        full_subsidy_eligibility,
        funding_conflict and not unallocated_service_funding,
        'bank' if proposed_scheme is not None else case.subsidy_plan.confirmation_source if case.subsidy_plan else None,
        bank_candidate, bool(case.arrangement and case.arrangement.direct_confirmed),
        saved_advance, *proof, bool(evidence is not None and evidence.ambiguous),
        corrected_split_self_pay, case.full_subsidy_client_cash,
        unallocated_service_funding=unallocated_service_funding,
        proven_general_refund_ntd=proven_general_refund_ntd,
        untouched_advance_subsidy_liability=untouched_advance_subsidy_liability))


def _has_untouched_advance_subsidy_liability(connection, case_no: str, subsidy_ntd: int) -> bool:
    """Prove the original liability and reject all settlement or revision history."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS verified_subsidy_returns FROM client_obligations b "
            "JOIN client_obligation_events e ON e.id=b.current_event_id "
            "AND e.case_no=b.case_no AND e.obligation_identity=b.obligation_identity "
            "AND e.obligation_type=b.obligation_type AND e.direction=b.direction "
            "WHERE b.case_no=%s AND b.obligation_type='subsidy_return' "
            "AND b.direction='payable_to_client' AND b.status='open' AND b.amount_due_ntd=%s "
            "AND e.event_type='established' AND e.before_amount_ntd=0 AND e.after_amount_ntd=b.amount_due_ntd "
            "AND NOT EXISTS(SELECT 1 FROM client_obligations other WHERE other.case_no=b.case_no "
            "AND other.obligation_type='subsidy_return' AND other.obligation_identity<>b.obligation_identity) "
            "AND NOT EXISTS(SELECT 1 FROM client_obligation_events history "
            "WHERE history.obligation_identity=b.obligation_identity AND history.id<>e.id) "
            "AND NOT EXISTS(SELECT 1 FROM client_ledger_obligation_allocations allocation "
            "WHERE allocation.obligation_identity=b.obligation_identity) "
            "AND NOT EXISTS(SELECT 1 FROM client_finance_noncash_events noncash "
            "WHERE noncash.target_identity=b.obligation_identity) "
            "AND NOT EXISTS(SELECT 1 FROM finance_case_accounting_markers marker WHERE marker.case_no=b.case_no)",
            (case_no, subsidy_ntd),
        )
        row = cursor.fetchone()
    return bool(row and row["verified_subsidy_returns"] == 1)


def _has_current_shortened_service_receipt(connection, case_no):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.before_terms,e.after_terms,o.service_days FROM order_terms_apply_receipts r "
            "JOIN order_terms_change_events e ON e.id=r.order_terms_event_id AND e.case_no=r.case_no "
            "JOIN orders o ON o.case_no=r.case_no "
            "WHERE r.case_no=%s ORDER BY r.id DESC LIMIT 1", (case_no,))
        row = cursor.fetchone()
    if not row:
        return False
    before, after = (json.loads(value) if isinstance(value, str) else value
                     for value in (row['before_terms'], row['after_terms']))
    return (
        isinstance(before.get('service_days'), int)
        and isinstance(after.get('service_days'), int)
        and before['service_days'] > after['service_days'] == row['service_days']
    )


def _load_existing_advance_correction(connection, case_no):
    """Read the original open subsidy liability only on the correction path."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM client_obligations b WHERE b.case_no=o.case_no "
            "AND b.obligation_type='subsidy_return' AND b.direction='payable_to_client' "
            "AND b.status='open' AND b.amount_due_ntd>0) AS open_subsidy_return_count,"
            "(SELECT SUM(b.amount_due_ntd) FROM client_obligations b WHERE b.case_no=o.case_no "
            "AND b.obligation_type='subsidy_return' AND b.direction='payable_to_client' "
            "AND b.status='open' AND b.amount_due_ntd>0) AS open_subsidy_return_remaining,"
            f"(SELECT COALESCE(SUM(CASE WHEN l.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
            "THEN -a.amount_ntd ELSE a.amount_ntd END),0) FROM client_ledger_obligation_allocations a "
            "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
            "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
            "JOIN client_obligations b ON b.obligation_identity=a.obligation_identity "
            "WHERE b.case_no=o.case_no AND b.obligation_type='subsidy_return' "
            "AND b.direction='payable_to_client' AND b.status='open' "
            f"AND l.case_no=b.case_no AND {valid_allocation_entry_sql('l', 'base')}) AS open_subsidy_return_paid,"
            "(SELECT COALESCE(SUM(n.amount_ntd),0) FROM client_finance_noncash_events n "
            "JOIN client_obligations b ON b.obligation_identity=n.target_identity "
            "WHERE b.case_no=o.case_no AND b.obligation_type='subsidy_return' "
            "AND b.direction='payable_to_client' AND b.status='open') AS open_subsidy_return_noncash "
            "FROM orders o WHERE o.case_no=%s", (case_no,))
        row = cursor.fetchone()
    if not row or int(row['open_subsidy_return_count'] or 0) != 1:
        return 0, None, None, None, None
    remaining = int(row['open_subsidy_return_remaining'])
    paid = int(row['open_subsidy_return_paid'] or 0)
    total = remaining + paid + int(row['open_subsidy_return_noncash'] or 0)
    return 1, total, remaining, paid, _proven_correction_refund_ntd(connection, case_no)


def proven_split_customer_self_pay_ntd(connection, case) -> int | None:
    """A saved split can net verified Terms refunds, not arbitrary liabilities.

    This is a payout eligibility reading only. Coverage writer separately
    requires an actual, unreversed original bank refund before crediting a bill.
    """
    evidence = case.reconciled_subsidy_evidence
    if (case.scheme != "split" or case.scheme_conflict or evidence is None
            or evidence.ambiguous or evidence.customer_refunds or not evidence.receipts
            or case.subsidy_plan is None or case.subsidy_plan.selected_scheme != "split"):
        return None
    pending_or_paid = _proven_correction_refund_ntd(connection, case.case_no)
    if pending_or_paid is None or not 0 < pending_or_paid <= evidence.customer_received:
        return None
    return evidence.customer_received - pending_or_paid


def _proven_overage_refund_ntd(connection, case_no: str) -> int:
    """Use same-case immutable dispositions, with remaining + net-paid conservation."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.obligation_identity,o.amount_due_ntd,o.status,d.overage_amount_ntd,"
            "(SELECT COALESCE(SUM(CASE WHEN l.entry_type='refund' THEN a.amount_ntd "
            "WHEN l.entry_type IN ('reversal','refund_reversal') AND prior.entry_type='refund' "
            "AND prior.case_no=l.case_no THEN -a.amount_ntd ELSE 0 END),0) "
            "FROM client_ledger_obligation_allocations a "
            "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
            "LEFT JOIN client_ledger_entries prior ON prior.id=l.reversal_of_entry_id "
            "WHERE l.case_no=o.case_no AND a.obligation_identity=o.obligation_identity) AS net_paid_ntd "
            "FROM client_receipt_overage_dispositions d "
            "JOIN client_obligations o ON o.obligation_identity=d.refund_obligation_identity "
            "JOIN client_ledger_entries received ON received.id=d.receipt_ledger_entry_id "
            "AND received.case_no=d.case_no AND received.entry_type='receipt' "
            "WHERE d.case_no=%s AND o.case_no=d.case_no AND o.obligation_type='refund' "
            "AND o.source_obligation_identity=d.receivable_obligation_identity "
            "AND o.direction='payable_to_client' AND o.status IN ('open','settled')",
            (case_no,),
        )
        rows = tuple(cursor.fetchall())
    total = 0
    for item in rows:
        remaining = int(item['amount_due_ntd'])
        net_paid = int(item['net_paid_ntd'])
        original = int(item['overage_amount_ntd'])
        if (original <= 0 or min(remaining, net_paid) < 0
                or (item['status'] == 'settled') != (remaining == 0)
                or remaining + net_paid != original):
            return 0  # A contradictory proved row may not establish the case total.
        total += original
    return total


def _proven_advance_refunds(connection, case_no: str) -> tuple[int, int | None]:
    """Return correction and total only for a proven receipt-overage case."""
    overage = _proven_overage_refund_ntd(connection, case_no)
    if overage <= 0:
        return 0, None
    correction = _proven_correction_refund_ntd(connection, case_no) or 0
    return correction, correction + overage


def query_proven_general_refund_ntd(connection, case_no: str) -> int | None:
    return _proven_advance_refunds(connection, case_no)[1]


def _proven_correction_refund_ntd(connection, case_no):
    """Total of general refunds proven to come from a formal system correction.

    A refund counts only when:
    - it is a same-case ``client-correction:<sha256>`` general refund sourcing
      a same-case ``('deposit', 'first', 'second')`` stage,
    - it is not a receipt-overage disposition,
    - its establishment event in ``client_obligation_events`` records
      ``event_type='established'`` with the exact canonical parent-and-child event hash,
    - and its identity cryptographically matches a formal same-case correction
      source (``order_terms_apply_receipts``, ``order_auto_completion_apply_receipts``,
      ``order_contract_completion_apply_receipts``, ``finance_case_subsidy_plan_events``,
      ``client_finance_amount_changes`` + ``client_finance_amount_controls``, or
      same-case receipt reconciliation / late-service-end ledger receipts).
    Amount coincidence alone, cross-case sources, or arbitrary manual refunds
    are never counted.
    """
    def merged_identity(key: str) -> str:
        return 'client-correction:' + sha256(f'{case_no}:{key}:merged-refund'.encode()).hexdigest()

    def single_identity(source_identity: str, key: str) -> str:
        return 'client-correction:' + sha256(f'{source_identity}:{key}'.encode()).hexdigest()

    def event_identity(key: str, child: str) -> str:
        return 'client-amount:' + sha256(f'{key}:{child}'.encode()).hexdigest()

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.obligation_identity,o.amount_due_ntd,o.status,o.source_obligation_identity,"
            "e.idempotency_key AS establishment_key FROM client_obligations o "
            "JOIN client_obligations source ON source.obligation_identity=o.source_obligation_identity "
            "JOIN client_obligation_events e ON e.case_no=o.case_no AND e.obligation_identity=o.obligation_identity "
            "AND e.obligation_type='refund' AND e.direction='payable_to_client' "
            "AND e.source_obligation_identity=o.source_obligation_identity "
            "AND e.event_type='established' AND e.before_amount_ntd=0 AND e.after_amount_ntd>0 "
            "AND e.idempotency_key LIKE 'client-amount:%%' "
            "WHERE o.case_no=%s AND o.obligation_identity LIKE 'client-correction:%%' "
            "AND o.obligation_type='refund' AND o.direction='payable_to_client' "
            "AND source.case_no=%s AND source.obligation_type IN ('deposit','first','second') "
            "AND NOT EXISTS(SELECT 1 FROM client_receipt_overage_dispositions d "
            "WHERE d.refund_obligation_identity=o.obligation_identity)",
            (case_no, case_no),
        )
        candidates = cursor.fetchall()
        if not candidates:
            return None
        merged_keys: set[str] = set()
        single_keys: set[tuple[str, str]] = set()
        for table in (
            "order_terms_apply_receipts",
            "order_auto_completion_apply_receipts",
            "order_contract_completion_apply_receipts",
        ):
            cursor.execute(f"SELECT idempotency_key FROM {table} WHERE case_no=%s", (case_no,))
            merged_keys.update(str(item['idempotency_key']) for item in cursor.fetchall())
        cursor.execute(
            "SELECT operation_key FROM finance_case_subsidy_plan_events WHERE case_no=%s", (case_no,))
        merged_keys.update('subsidy-plan:' + str(item['operation_key']) for item in cursor.fetchall())
        cursor.execute(
            "SELECT a.obligation_identity,a.operation_key FROM client_finance_amount_changes a "
            "JOIN client_finance_amount_controls c ON c.obligation_identity=a.obligation_identity "
            "AND c.case_no=%s "
            "JOIN client_obligations s ON s.obligation_identity=a.obligation_identity "
            "AND s.case_no=%s AND s.obligation_type IN ('deposit','first','second')",
            (case_no, case_no),
        )
        single_keys.update((str(item['obligation_identity']), str(item['operation_key']))
                           for item in cursor.fetchall())
        cursor.execute(
            "SELECT id,reconciliation_reference,finance_import_row_id FROM client_ledger_entries "
            "WHERE case_no=%s AND entry_type='receipt'", (case_no,),
        )
        ledger = {int(item['id']): item for item in cursor.fetchall()}
        if ledger:
            references = {item['reconciliation_reference'] for item in ledger.values()}
            cursor.execute(
                "SELECT result_snapshot FROM client_finance_apply_receipts WHERE case_no=%s", (case_no,),
            )
            for item in cursor.fetchall():
                snapshot = item['result_snapshot']
                if isinstance(snapshot, str):
                    try:
                        snapshot = json.loads(snapshot)
                    except ValueError:
                        continue
                if not isinstance(snapshot, dict):
                    continue
                if (
                    snapshot.get('case_no') == case_no
                    and snapshot.get('status') in ('exact', 'partial', 'overage')
                    and isinstance(identity := snapshot.get('settlement_identity'), str)
                    and identity in references
                ):
                    merged_keys.add(identity)
                late = snapshot.get('late_service_end_receipt')
                if isinstance(late, dict) and type(entry_id := late.get('ledger_entry_id')) is int:
                    entry = ledger.get(entry_id)
                    bank_row_id = late.get('bank_row_id')
                    if (
                        entry is not None and type(bank_row_id) is int
                        and bank_row_id == entry['finance_import_row_id']
                        and 'cancellation_event_id' in late and late['cancellation_event_id'] is None
                    ):
                        merged_keys.add(f'late-service-end:{entry_id}')
        merged_proofs = set()
        for key in merged_keys:
            child = merged_identity(key)
            merged_proofs.add((child, event_identity(key, child)))
        single_proofs = set()
        for source, key in single_keys:
            child = single_identity(source, key)
            single_proofs.add((child, event_identity(key, child), source))
        # Dedupe immutable evidence; historical adjustments can have several events.
        rows = {
            item['obligation_identity']: item
            for item in candidates
            if (item['obligation_identity'], item['establishment_key']) in merged_proofs
            or (item['obligation_identity'], item['establishment_key'],
                item['source_obligation_identity']) in single_proofs
        }
        if not rows:
            return None
        total = sum(int(item['amount_due_ntd']) for item in rows.values() if item['status'] == 'open')
        placeholders = ','.join(['%s'] * len(rows))
        cursor.execute(
            "SELECT COALESCE(SUM(CASE WHEN l.entry_type='refund' THEN a.amount_ntd "
            "WHEN l.entry_type IN ('reversal','refund_reversal') "
            "AND original.case_no=l.case_no AND original.entry_type='refund' "
            "AND EXISTS(SELECT 1 FROM client_ledger_obligation_allocations original_allocation "
            "WHERE original_allocation.ledger_entry_id=original.id "
            "AND original_allocation.obligation_identity=a.obligation_identity) "
            "THEN -a.amount_ntd ELSE 0 END),0) amount "
            "FROM client_ledger_obligation_allocations a "
            "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
            "LEFT JOIN client_ledger_entries original ON original.id=l.reversal_of_entry_id "
            f"WHERE l.case_no=%s AND a.obligation_identity IN ({placeholders})",
            (case_no, *rows))
        return total + int(cursor.fetchone()['amount'])
