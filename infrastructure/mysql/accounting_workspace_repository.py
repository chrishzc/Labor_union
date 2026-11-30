"""Application acknowledgements, arrangement history and case markers; no money mutations."""
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pymysql.err import IntegrityError
from domains.finance_import.statement_archive import ArrangementEvent, CaseArrangement, SubsidyPlanEvent, CaseSubsidyPlan, ReconciledSubsidyEvidence

from subsystems.finance_import.accounting_workspace import CaseBankMemo, HistoricalAccountingMarker, HistoricalAccountingAmount, AccountingConflict
from domains.finance_import.cancellation_code import extract_sinopac_memo_case_suffix
from subsystems.finance_import.case_list_query import CaseListAccounting
from subsystems.client_finance.virtual_account_resolution import resolve_case_virtual_account, resolve_client_virtual_account_suffix


def build_accounting_workspace(connection, *, include_staff_availability: bool = True):
    """One composition for the case page, payable export and original owner writers."""
    from functools import partial
    from infrastructure.mysql.case_staff_accounting_repository import (
        query_case_staff_accounting, query_case_staff_accounting_availability,
    )
    from infrastructure.mysql.client_payments_query_repository import query_cancellation_accounting, query_case_accounting, query_case_payment_terms
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from infrastructure.mysql.subsidy_confirmation_repository import preview_manual_subsidy_plan, apply_manual_subsidy_plan
    from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total
    state = MySqlAccountingWorkspaceState(connection)
    return AccountingWorkspace(state, partial(query_case_accounting, connection),
        partial(query_case_staff_accounting, connection), MySqlMonthlyAccountingSource(connection).case_bank_facts,
        lambda case_no: query_case_subsidy_amount(connection, case_no).amount_ntd,
        partial(query_case_payment_terms, connection), plan=state.subsidy_plan,
        cancellation=partial(query_cancellation_accounting, connection),
        bank_memos=partial(query_case_bank_memos, connection),
        subsidy_plan_preview=partial(preview_manual_subsidy_plan, connection),
        subsidy_plan_apply=partial(apply_manual_subsidy_plan, connection),
        case_total=partial(query_case_pricing_total, connection),
        subsidy_evidence=partial(query_reconciled_subsidy_evidence, connection),
        subsidy_detail=partial(query_case_subsidy_amount, connection),
        staff_availability=(partial(query_case_staff_accounting_availability, connection)
                            if include_staff_availability else None))


def query_case_list_accounting_batch(
    connection, case_statuses: dict[str, str],
) -> dict[str, CaseListAccounting | None]:
    """Compute list facts from the same sources and rules as the case drawer."""
    from infrastructure.mysql.case_staff_accounting_repository import (
        query_case_staff_expected_totals_batch,
        query_unserved_staff_display_totals_batch,
    )
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_client_accounting_batch,
        query_current_collection_terms_batch,
        query_historical_collection_terms_batch,
    )
    from infrastructure.mysql.current_case_pricing_totals import query_current_case_pricing_totals
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amounts
    from infrastructure.mysql.pricing_configuration_repository import query_historical_case_pricing_totals
    from subsystems.finance_import.accounting_workspace import (
        project_collection_money_summary,
        project_collection_scheme_summary,
    )

    if len(case_statuses) > 100:
        raise ValueError("case_list_accounting_batch_too_large")
    if not case_statuses:
        return {}
    current = tuple(number for number, status in case_statuses.items() if not status.startswith("歷史"))
    historical = tuple(number for number, status in case_statuses.items() if status.startswith("歷史"))
    terms_by_case = (query_current_collection_terms_batch(connection, current)
                     | query_historical_collection_terms_batch(connection, historical))
    cases = tuple(case_no for case_no, terms in terms_by_case.items() if terms is not None)
    result: dict[str, CaseListAccounting | None] = dict.fromkeys(case_statuses)
    if not cases:
        return result
    gross = query_current_case_pricing_totals(connection, tuple(case_no for case_no in current if case_no in cases))
    gross.update({case_no: source.total_ntd for case_no, source in
                  query_historical_case_pricing_totals(
                      connection, tuple(case_no for case_no in historical if case_no in cases),
                  ).items()})
    client = query_case_client_accounting_batch(connection, cases)
    staff = query_case_staff_expected_totals_batch(connection, cases)
    unserved = query_unserved_staff_display_totals_batch(
        connection, tuple(case_no for case_no in cases if case_statuses[case_no] == "成立後未服務"),
    )
    subsidies = query_case_subsidy_amounts(connection, cases)
    events = MySqlAccountingWorkspaceState(connection).subsidy_plans_and_arrangements_batch(cases)
    evidence = query_reconciled_subsidy_evidence_batch(connection, cases)
    for case_no in cases:
        terms = terms_by_case[case_no]
        if terms is None:
            continue
        items, transactions = client[case_no]
        money = project_collection_money_summary(
            terms, items, has_client_cash=any(row.amount_ntd for row in transactions),
            staff_total=staff[case_no], gross_total=gross[case_no], subsidy=subsidies[case_no].amount_ntd,
        )
        plan, arrangement = events[case_no]
        scheme = project_collection_scheme_summary(
            money, gross[case_no], evidence[case_no], plan, direct=arrangement.direct_confirmed,
        )
        result[case_no] = CaseListAccounting(unserved.get(case_no, gross[case_no]), money.progress, scheme.ongoing_completed)
    return result


def _reconcile_subsidy_evidence_rows(
    ledger: list[dict], staff: tuple[dict, ...] | list[dict], government_received: bool,
) -> tuple[ReconciledSubsidyEvidence, set[int]]:
    """Apply the existing single-case ledger, reversal, and direction rules."""
    entries: dict[int, dict] = {}
    reversed_amounts: dict[int, int] = {}
    for row in ledger:
        identity = int(row["id"])
        entries[identity] = row
        reversed_amounts[identity] = reversed_amounts.get(identity, 0) + int(row["reversed_ntd"] or 0)
    receipts: list[tuple[str, int]] = []
    refunds: list[str] = []
    staff_payouts = [f"bank:{item['finance_import_row_id']}" for item in staff]
    bank_ids = {int(item["finance_import_row_id"]) for item in staff}
    ambiguous = False
    for identity, row in entries.items():
        net = int(row["amount_ntd"]) - reversed_amounts[identity]
        if net < 0:
            ambiguous = True
        if net <= 0:
            continue
        bank_id = row["finance_import_row_id"]
        if bank_id is not None:
            bank_ids.add(int(bank_id))
        if row["entry_type"] == "receipt":
            if bank_id is not None and row["direction"] != "incoming":
                ambiguous = True
            receipts.append((f"client:{identity}", net))
        else:
            refunds.append(f"bank:{bank_id}")
    return ReconciledSubsidyEvidence(
        tuple(receipts), tuple(dict.fromkeys(staff_payouts)), tuple(dict.fromkeys(refunds)),
        government_received, ambiguous,
    ), bank_ids


def query_reconciled_subsidy_evidence(
    connection, case_no: str, *, for_update: bool = False,
) -> ReconciledSubsidyEvidence:
    from subsystems.finance_import.query import BANK_CASE_PROOFS_SQL

    lock = ' FOR UPDATE' if for_update else ''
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
            "SELECT DISTINCT e.id,e.finance_import_row_id FROM staff_obligations o "
            "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
            "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
            "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "WHERE o.case_no=%s AND e.event_type='payout' "
            "AND b.format_id='taishin' AND b.direction='outgoing' "
            "AND COALESCE(b.summary,'')<>'人工補登' "
            "AND EXISTS (SELECT 1 FROM staff_obligation_installments i "
            "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') "
            "AND NOT EXISTS (SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
            "AND r.event_type IN ('return','reversal')) ORDER BY e.id" + lock, (case_no,),
        )
        staff = tuple(cursor.fetchall())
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

        evidence, bank_ids = _reconcile_subsidy_evidence_rows(ledger, staff, government_received)
        ambiguous = evidence.ambiguous
        if bank_ids:
            marks = ','.join(['%s'] * len(bank_ids))
            cursor.execute(
                "SELECT row_id FROM (" + BANK_CASE_PROOFS_SQL + ") proofs "
                f"WHERE row_id IN ({marks}) AND case_no<>%s LIMIT 1" + lock,
                (*sorted(bank_ids), case_no),
            )
            ambiguous |= cursor.fetchone() is not None
        if evidence.receipts:
            receipt_ids = tuple(int(identity.split(':')[1]) for identity, _ in evidence.receipts)
            marks = ','.join(['%s'] * len(receipt_ids))
            cursor.execute(
                "SELECT o.case_no FROM client_ledger_obligation_allocations a "
                "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
                f"WHERE a.ledger_entry_id IN ({marks}) AND o.case_no<>%s LIMIT 1" + lock,
                (*receipt_ids, case_no),
            )
            ambiguous |= cursor.fetchone() is not None
    return ReconciledSubsidyEvidence(
        evidence.receipts, evidence.staff_payouts, evidence.customer_refunds,
        evidence.government_received, ambiguous,
    )


SUBSIDY_EVIDENCE_BATCH_LIMIT = 100
SUBSIDY_EVIDENCE_ID_QUERY_LIMIT = 1000


def query_reconciled_subsidy_evidence_batch(
    connection, case_numbers: tuple[str, ...] | list[str],
) -> dict[str, ReconciledSubsidyEvidence]:
    """Read subsidy evidence for bounded case groups.

    Empty evidence is returned for every requested case with no matching rows.
    Each case group uses four base queries plus ceil(unique bank IDs / 1000)
    bank-owner queries and ceil(unique receipt IDs / 1000) receipt-owner queries.
    Query errors propagate to the caller. Ownership checks intentionally include
    all cases in a chunk so evidence attached to another case remains ambiguous.
    """
    from subsystems.finance_import.query import BANK_CASE_PROOFS_SQL

    requested = tuple(dict.fromkeys(case_numbers))
    if not requested:
        return {}
    result: dict[str, ReconciledSubsidyEvidence] = {}
    for start in range(0, len(requested), SUBSIDY_EVIDENCE_BATCH_LIMIT):
        cases = requested[start:start + SUBSIDY_EVIDENCE_BATCH_LIMIT]
        marks = ",".join(["%s"] * len(cases))
        ledger_by_case: dict[str, list[dict]] = {case: [] for case in cases}
        staff_by_case: dict[str, list[dict]] = {case: [] for case in cases}
        government_by_case: dict[str, bool] = {case: False for case in cases}
        ambiguous_by_case: dict[str, bool] = {case: False for case in cases}
        facts_by_case: dict[str, tuple[ReconciledSubsidyEvidence, set[int]]] = {}
        with connection.cursor() as cursor:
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
                "ORDER BY e.case_no,e.id,r.id", cases,
            )
            for row in cursor.fetchall():
                ledger_by_case[row["case_no"]].append(row)
            cursor.execute(
                "SELECT DISTINCT o.case_no,e.id,e.finance_import_row_id FROM staff_obligations o "
                "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
                "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
                "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
                f"WHERE o.case_no IN ({marks}) AND e.event_type='payout' "
                "AND b.format_id='taishin' AND b.direction='outgoing' "
                "AND COALESCE(b.summary,'')<>'人工補登' "
                "AND EXISTS (SELECT 1 FROM staff_obligation_installments i "
                "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') "
                "AND NOT EXISTS (SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
                "AND r.event_type IN ('return','reversal')) ORDER BY o.case_no,e.id", cases,
            )
            for row in cursor.fetchall():
                staff_by_case[row["case_no"]].append(row)
            cursor.execute(
                "SELECT m.case_no,e.id FROM government_subsidy_period_members m "
                "JOIN government_subsidy_period_entries e ON e.id=m.receipt_id "
                f"WHERE m.case_no IN ({marks}) AND e.reversal_of_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries r WHERE r.reversal_of_id=e.id)",
                cases,
            )
            for row in cursor.fetchall():
                government_by_case[row["case_no"]] = True
            cursor.execute(
                "SELECT i.case_no FROM government_subsidy_transactions t "
                "JOIN government_subsidy_allocations a ON a.transaction_id=t.id "
                "JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id "
                f"WHERE i.case_no IN ({marks}) AND t.transaction_status='succeeded' "
                "AND a.allocation_type IN ('receipt','reversal') "
                "GROUP BY i.case_no,i.id HAVING SUM(CASE WHEN a.allocation_type='receipt' "
                "THEN a.allocated_amount ELSE -a.allocated_amount END)>0", cases,
            )
            for row in cursor.fetchall():
                government_by_case[row["case_no"]] = True

            receipt_ids_by_case: dict[str, set[int]] = {case: set() for case in cases}
            bank_ids_by_case: dict[str, set[int]] = {case: set() for case in cases}
            for case in cases:
                facts_by_case[case] = _reconcile_subsidy_evidence_rows(
                    ledger_by_case[case], staff_by_case[case], government_by_case[case],
                )
                evidence, bank_ids_by_case[case] = facts_by_case[case]
                receipt_ids_by_case[case] = {
                    int(identity.split(":")[1]) for identity, _ in evidence.receipts
                }
            all_bank_ids = sorted({item for values in bank_ids_by_case.values() for item in values})
            proof_owners: dict[int, set[str]] = {}
            for start_id in range(0, len(all_bank_ids), SUBSIDY_EVIDENCE_ID_QUERY_LIMIT):
                bank_ids = all_bank_ids[start_id:start_id + SUBSIDY_EVIDENCE_ID_QUERY_LIMIT]
                bank_marks = ",".join(["%s"] * len(bank_ids))
                cursor.execute(
                    "SELECT row_id,case_no FROM (" + BANK_CASE_PROOFS_SQL + ") proofs "
                    f"WHERE row_id IN ({bank_marks})", tuple(bank_ids),
                )
                for row in cursor.fetchall():
                    proof_owners.setdefault(int(row["row_id"]), set()).add(str(row["case_no"]))
            for case, ids in bank_ids_by_case.items():
                if any(owner != case for bank_id in ids for owner in proof_owners.get(bank_id, set())):
                    ambiguous_by_case[case] = True

            all_receipt_ids = sorted({item for values in receipt_ids_by_case.values() for item in values})
            allocation_owners: dict[int, set[str]] = {}
            for start_id in range(0, len(all_receipt_ids), SUBSIDY_EVIDENCE_ID_QUERY_LIMIT):
                receipt_ids = all_receipt_ids[start_id:start_id + SUBSIDY_EVIDENCE_ID_QUERY_LIMIT]
                receipt_marks = ",".join(["%s"] * len(receipt_ids))
                cursor.execute(
                    "SELECT a.ledger_entry_id,o.case_no FROM client_ledger_obligation_allocations a "
                    "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
                    f"WHERE a.ledger_entry_id IN ({receipt_marks})", tuple(receipt_ids),
                )
                for row in cursor.fetchall():
                    allocation_owners.setdefault(int(row["ledger_entry_id"]), set()).add(str(row["case_no"]))
            for case, rows in ledger_by_case.items():
                if any(row["entry_type"] == "receipt" and any(
                    owner != case for owner in allocation_owners.get(int(row["id"]), set())
                ) for row in rows):
                    ambiguous_by_case[case] = True

        for case in cases:
            evidence, _ = facts_by_case[case]
            result[case] = ReconciledSubsidyEvidence(
                evidence.receipts, evidence.staff_payouts, evidence.customer_refunds,
                evidence.government_received, evidence.ambiguous or ambiguous_by_case[case],
            )
    return result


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


class MySqlAccountingWorkspaceState:
    def __init__(self, connection):
        self.connection = connection

    def subsidy_plans_and_arrangements_batch(
        self, case_numbers: tuple[str, ...] | list[str],
    ) -> dict[str, tuple[CaseSubsidyPlan, CaseArrangement]]:
        """Read canonical subsidy plans and arrangements for bounded case groups."""
        requested = tuple(dict.fromkeys(case_numbers))
        result = {
            case_no: (CaseSubsidyPlan(case_no), CaseArrangement(case_no))
            for case_no in requested
        }
        for offset in range(0, len(requested), SUBSIDY_EVIDENCE_BATCH_LIMIT):
            cases = requested[offset:offset + SUBSIDY_EVIDENCE_BATCH_LIMIT]
            placeholders = ",".join(["%s"] * len(cases))
            plans: dict[str, list[SubsidyPlanEvent]] = {case_no: [] for case_no in cases}
            arrangements: dict[str, list[ArrangementEvent]] = {case_no: [] for case_no in cases}
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT case_no,version,scheme,actor,operation_key,UNIX_TIMESTAMP(created_at) created_epoch "
                    "FROM finance_case_subsidy_plan_events "
                    f"WHERE case_no IN ({placeholders}) ORDER BY case_no,version",
                    cases,
                )
                for row in cursor.fetchall():
                    case_no = row["case_no"]
                    namespace, _, source_key = str(row["operation_key"]).partition(":")
                    source_id = source_key.partition(":")[0]
                    source = {"bank-subsidy": "bank", "receipt-subsidy": "receipt"}.get(namespace, "manual")
                    plans[case_no].append(SubsidyPlanEvent(
                        int(row["version"]), row["scheme"], row["actor"],
                        datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat(), source,
                        f"finance-import-row:{source_id}" if source == "bank" else None,
                        f"client:{source_id}" if source == "receipt" else None,
                    ))
                cursor.execute(
                    "SELECT case_no,version,action,reason,actor,UNIX_TIMESTAMP(created_at) created_epoch "
                    "FROM finance_case_arrangement_events "
                    f"WHERE case_no IN ({placeholders}) ORDER BY case_no,version",
                    cases,
                )
                for row in cursor.fetchall():
                    arrangements[row["case_no"]].append(ArrangementEvent(
                        int(row["version"]), row["action"], row["reason"], row["actor"],
                        datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat(),
                    ))
            for case_no in cases:
                plan_events = tuple(plans[case_no])
                arrangement_events = tuple(arrangements[case_no])
                result[case_no] = (
                    CaseSubsidyPlan(case_no, plan_events[-1].version if plan_events else 0, plan_events),
                    CaseArrangement(
                        case_no, arrangement_events[-1].version if arrangement_events else 0, arrangement_events,
                    ),
                )
        return result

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
            events = []
            for row in cursor.fetchall():
                namespace, _, source_key = str(row["operation_key"]).partition(':')
                source_id = source_key.partition(':')[0]
                source = {"bank-subsidy": "bank", "receipt-subsidy": "receipt"}.get(namespace, "manual")
                events.append(SubsidyPlanEvent(int(row["version"]), row["scheme"], row["actor"],
                    datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat(), source,
                    f"finance-import-row:{source_id}" if source == "bank" else None,
                    f"client:{source_id}" if source == "receipt" else None))
        return CaseSubsidyPlan(case_no, events[-1].version if events else 0, tuple(events))

    def subsidy_plan_command(self, key):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no,version,scheme,actor FROM finance_case_subsidy_plan_events WHERE operation_key=%s", (key,))
            row = cursor.fetchone()
        return None if row is None else (row["case_no"], int(row["version"])-1, row["scheme"], row["actor"])

    def append_subsidy_plan(self, case_no, version, scheme, actor, key, *, bank_row_id=None, receipt_id=None):
        if key.startswith(("bank-subsidy:", "receipt-subsidy:")):
            raise ValueError("reserved_subsidy_confirmation_key")
        if bank_row_id is not None or receipt_id is not None:
            from hashlib import sha256
            source_id = bank_row_id if bank_row_id is not None else receipt_id
            if type(source_id) is not int or source_id <= 0:
                raise ValueError("subsidy_confirmation_source_invalid")
            namespace = "bank-subsidy" if bank_row_id is not None else "receipt-subsidy"
            key = f"{namespace}:{source_id}:" + sha256(key.encode()).hexdigest()
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) VALUES (%s,%s,%s,%s,%s)", (case_no,version,scheme,actor,key))
        except IntegrityError as error:
            if error.args[0] == 1062:
                raise AccountingConflict("subsidy_plan_version_changed") from None
            raise

    def arrangement(self, case_no, *, for_update=False):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT version,action,reason,actor,UNIX_TIMESTAMP(created_at) created_epoch FROM finance_case_arrangement_events WHERE case_no=%s ORDER BY version" + (" FOR UPDATE" if for_update else ""), (case_no,))
            events = tuple(ArrangementEvent(int(row["version"]), row["action"], row["reason"], row["actor"], datetime.fromtimestamp(int(row["created_epoch"]), timezone.utc).isoformat()) for row in cursor.fetchall())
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

    def marker(self, case_no):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no,reason,actor,created_at,accounting_snapshot FROM finance_case_accounting_markers WHERE case_no=%s", (case_no,))
            row = cursor.fetchone()
        if row is None:
            return None
        snapshot = row["accounting_snapshot"]
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        return HistoricalAccountingMarker(row["case_no"], row["reason"], row["actor"], str(row["created_at"]), tuple(HistoricalAccountingAmount(**item) for item in snapshot["amounts"]))

    def marker_command(self, key):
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
                cursor.execute("INSERT INTO finance_case_accounting_markers(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) VALUES (%s,%s,%s,%s,%s,%s)", (case_no, reason, actor, json.dumps(versions, sort_keys=True), key, json.dumps({"amounts": [asdict(item) for item in amounts]}, sort_keys=True)))
            except IntegrityError as error:
                if error.args[0] == 1062:
                    raise AccountingConflict("historical_accounting_already_marked") from None
                raise

    def dismissed(self, case_no, *, for_update=False):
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
):
    """Borrow current Orders, owner money facts and the last saved plan; query only."""
    from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.status,EXISTS(SELECT 1 FROM client_obligations b "
            "WHERE b.case_no=o.case_no AND b.obligation_type='subsidy_return' "
            "AND b.direction='payable_to_client' AND b.status='open' AND b.amount_due_ntd>0) "
            "AS has_customer_subsidy_payable FROM orders o WHERE o.case_no=%s", (case_no,))
        row = cursor.fetchone()
    if row is None:
        raise LookupError('accounting_case_not_found')
    case = build_accounting_workspace(connection, include_staff_availability=False).query(case_no)
    funding = case.funding
    status = str(row['status'])
    staff_total = complete_payroll_total if complete_payroll_total is not None else case.staff_receivable_ntd
    if staff_total is None:
        staff_total = payroll_candidate_total
    total = case.scheme_case_total_ntd if case.scheme_case_total_ntd is not None else staff_total
    cash = case.cash_by_flow
    funding_conflict = funding is not None and staff_total is not None and funding.total_ntd != staff_total
    evidence = case.reconciled_subsidy_evidence
    customer_paid = evidence.customer_received if evidence is not None else None
    staff = tuple(item for item in case.staff_items if item.direction == 'payable' and item.summary_included)
    return decide_subsidy_handoff(SubsidyHandoffFacts(
        proposed_scheme if proposed_scheme is not None else case.scheme if case.scheme in {"split", "advance", "direct"} and not case.full_subsidy else None,
        case.scheme, case.scheme_conflict, status, total,
        case.subsidy_ntd, case.customer_amount_ntd, customer_paid,
        sum(item.actual_ntd for item in staff) if staff else None,
        None if cash is None else cash['PT'], None if cash is None else cash['RT'],
        None if cash is None else cash['G'], bool(row['has_customer_subsidy_payable']),
        funding.full_subsidy if funding is not None else False,
        funding_conflict,
        'bank' if proposed_scheme is not None else case.subsidy_plan.confirmation_source if case.subsidy_plan else None,
        bank_candidate, bool(case.arrangement and case.arrangement.direct_confirmed)))
