"""File: client_refund_reversal_repository.py
Description: 客戶退款、沖正與超額追償的 MySQL 原子持久化與 outbox。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import unicodedata
from typing import Iterator, Mapping

from pymysql.err import IntegrityError, OperationalError

from domains.client_finance.client_refund_reversal import (
    ClientFinanceCorrectionType,
    ClientLedgerAllocationFact,
    ClientRefundBankFact,
    ClientRefundObligation,
    ClientRefundPurpose,
    ClientRefundReturnBankFact,
    ClientReversalTarget,
    is_deposit_only_receipt,
)
from domains.client_finance.deposit_lifecycle import (
    DepositLifecycleEvent, DepositLifecycleFacts, decide_deposit_lifecycle_impact,
)
from infrastructure.mysql.client_receipt_reconciliation_repository import _effective_receipt_allocations
from domains.finance_import.cancellation_code import extract_sinopac_account_reference, sinopac_memo_case_suffixes
from domains.finance_import.transaction_classifier import (
    ORDINARY_REFUND_MEMO_MARKERS, extract_name_from_row_text,
)
from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account_suffix
from subsystems.finance_import.identity_maps import load_client_name_identities, resolve_client_memo_case
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.money import MoneyNTD
from domains.client_finance.subsidy_advance import SubsidyPayoutFundingFacts
from subsystems.client_finance.client_refund_reversal_workflow import (
    ClientRefundReversalApplyRequest,
    ClientRefundReversalFacts,
    ClientRefundReversalReceipt,
    ClientRefundReversalStorageError,
    StoredClientRefundReversalReceipt,
)

_RETRYABLE_MYSQL_CODES = frozenset({1062, 1205, 1213})


class ClientRefundReversalMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            _raise_storage_error(error)

    def commit(self) -> None:
        try:
            super().commit()
        except OperationalError as error:
            _raise_storage_error(error)


class MySqlClientRefundReversalRepository:
    def __init__(self, connection, *, preview_refund_classification: str | None = None,
                 proposed_subsidy_return=None) -> None:
        if preview_refund_classification not in {None, "client_refund", "client_subsidy_return"}:
            raise ValueError("invalid_refund_preview_classification")
        self._connection = connection
        self._preview_refund_classification = preview_refund_classification
        self._proposed_subsidy_return = proposed_subsidy_return
        self._request: ClientRefundReversalApplyRequest | None = None
        self._entry_ids: dict[str, int] = {}
        self._refund_row_metadata: dict[str, tuple[int, date]] = {}
        self.refund_account_matches: bool | None = None
        self._composite_deposit: _CompositeDepositReversal | None = None

    def bind_apply_request(self, request) -> None:
        self._request = request

    def clear_apply_request(self) -> None:
        self._request = None
        self._entry_ids.clear()
        self._refund_row_metadata.clear()
        self._composite_deposit = None

    def load(self, selection, *, for_update):
        if for_update and (self._preview_refund_classification is not None or self._proposed_subsidy_return is not None):
            raise ValueError("preview_only_repository")
        self.refund_account_matches = None
        self._composite_deposit = None
        with _mysql_cursor(self._connection) as cursor:
            if not _case_exists(cursor, selection.case_no):
                raise ValueError("client_finance_case_not_found")
            receipt_reversal = False
            if for_update and selection.correction_type is ClientFinanceCorrectionType.REVERSAL:
                target_ids = tuple(_positive_row_id(item) for item in selection.reversal_target_identities)
                receipt_reversal = any(
                    row["entry_type"] == "receipt"
                    for row in _source_ledger_rows(cursor, target_ids, selection.case_no, lock=False)
                )
            if for_update and (
                receipt_reversal or selection.refund_purpose in {
                    ClientRefundPurpose.SUBSIDY_RETURN, ClientRefundPurpose.SUBSIDY_ADVANCE,
                }
            ):
                cursor.execute('SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE', (selection.case_no,))
                cursor.fetchone()
            version = _load_account_version(
                cursor,
                selection.case_no,
                lock=for_update,
            )
            if selection.correction_type in {
                ClientFinanceCorrectionType.REFUND,
                ClientFinanceCorrectionType.REFUND_OVERAGE,
            }:
                facts = self._load_refund(cursor, selection, for_update)
            elif selection.correction_type is ClientFinanceCorrectionType.REFUND_RETURN:
                facts = self._load_refund_return(cursor, selection, for_update)
            else:
                facts = self._load_reversal(cursor, selection, for_update)
        return ClientRefundReversalFacts(version, **facts)

    def find_receipt(self, key):
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def append_ledger_entries(self, candidate) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            for ordinal, entry in enumerate(candidate.entries, start=1):
                entry_id = _insert_ledger_entry(cursor, request, candidate, entry, ordinal)
                self._entry_ids[entry.identity] = entry_id
                self._claim_refund_row(cursor, candidate, entry)

    def append_allocations(self, candidate) -> None:
        ordinals: dict[str, int] = {}
        with _mysql_cursor(self._connection) as cursor:
            for allocation in candidate.allocations:
                ordinal = ordinals.get(allocation.entry_identity, 0) + 1
                ordinals[allocation.entry_identity] = ordinal
                _insert_allocation(cursor, self._entry_ids, allocation, ordinal)

    def update_projection(self, candidate, resulting_version) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            totals = _persisted_allocation_totals(cursor, candidate)
            if candidate.correction_type in {
                ClientFinanceCorrectionType.REFUND,
                ClientFinanceCorrectionType.REFUND_OVERAGE,
            }:
                _settle_refund_obligations(cursor, candidate, totals, resulting_version)
                _persist_underpayment_source(
                    cursor, request, candidate, resulting_version, self._refund_row_metadata
                )
            elif candidate.reversal_entry_type in {"refund", "subsidy_return", "subsidy_advance"}:
                _reopen_payable_obligations(cursor, candidate, totals, resulting_version)
            elif self._composite_deposit is not None:
                _reopen_composite_receivables(cursor, request, candidate, totals, resulting_version)
                _reverse_composite_deposit_projection(
                    cursor, request, candidate, self._composite_deposit,
                    self._entry_ids, totals, resulting_version,
                )
            else:
                _reopen_receivable_obligations(cursor, candidate, totals, resulting_version)
            _advance_account_version(cursor, request, resulting_version)
        coverage_source_reversed = (
            candidate.correction_type is ClientFinanceCorrectionType.REVERSAL
            and candidate.reversal_entry_type in {"receipt", "refund"}
        ) or (
            candidate.correction_type is ClientFinanceCorrectionType.REFUND_RETURN
            and candidate.reversal_entry_type == "refund"
        )
        if coverage_source_reversed:
            from infrastructure.mysql.client_subsidy_obligation_writer import reverse_subsidy_coverage_for_source

            for entry in candidate.entries:
                reverse_subsidy_coverage_for_source(
                    self._connection, case_no=candidate.case_no,
                    source_kind="customer_receipt" if candidate.reversal_entry_type == "receipt" else "general_refund",
                    source_id=_positive_row_id(entry.reversal_of_entry_identity),
                    source_event_identity=f"client-ledger:{self._entry_ids[entry.identity]}",
                    actor=request.actor.actor_id, reason=request.reason,
                    account_version_already_advanced=True,
                )

    def establish_over_refund_recovery(self, candidate, resulting_version) -> None:
        if candidate.correction_type is not ClientFinanceCorrectionType.REFUND_OVERAGE:
            return
        merged_subsidy = bool(candidate.entries) and all(entry.entry_type in {'subsidy_return','subsidy_advance'} for entry in candidate.entries)
        if len(candidate.entries) != 1 or not candidate.affected_obligations or (len(candidate.affected_obligations) != 1 and not merged_subsidy):
            raise RuntimeError("client_refund_overage_requires_one_bank_and_obligation")
        request = self._require_request()
        entry_identity = candidate.entries[0].identity
        ledger_entry_id = self._entry_ids.get(entry_identity)
        if ledger_entry_id is None:
            raise RuntimeError("client_refund_overage_ledger_missing")
        recovery_identity = _over_refund_recovery_identity(candidate.fingerprint.value)
        # Combined subsidy refunds retain the complete source set in the ledger's
        # allocations; this required FK anchors that same ledger to one source.
        refund_identity = sorted(candidate.affected_obligations)[0]
        bank_row_id, _ = self._refund_row_metadata[
            candidate.entries[0].finance_import_row_identity
        ]
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _OVER_REFUND_RECOVERY_INSERT_SQL,
                (
                    recovery_identity,
                    candidate.case_no,
                    bank_row_id,
                    ledger_entry_id,
                    refund_identity,
                    candidate.recovery_amount.amount,
                    _child_key(request, "over-refund-recovery", 1),
                    request.actor.actor_id,
                    request.reason,
                    resulting_version,
                ),
            )
            cursor.execute(
                _OVER_REFUND_RECOVERY_EVENT_INSERT_SQL,
                (
                    recovery_identity,
                    candidate.recovery_amount.amount,
                    _child_key(request, "over-refund-recovery-event", 1),
                    request.actor.actor_id,
                    request.reason,
                ),
            )

    def append_outbox(self, candidate, resulting_version) -> None:
        request = self._require_request()
        payload = {
            "case_no": candidate.case_no,
            "correction_type": candidate.correction_type.value,
            "correction_identity": candidate.fingerprint.value,
            "affected_obligations": candidate.affected_obligations,
            "resulting_account_version": resulting_version,
        }
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _OUTBOX_INSERT_SQL,
                (
                    candidate.case_no,
                    _child_key(request, "projection", 0),
                    _canonical_json(payload),
                ),
            )

    def save_receipt(self, key, stored_receipt) -> None:
        request = self._require_request()
        receipt = stored_receipt.receipt
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _RECEIPT_INSERT_SQL,
                (
                    key.value,
                    receipt.correction_type.value,
                    stored_receipt.command_fingerprint.value,
                    request.preview_fingerprint.value,
                    receipt.case_no,
                    receipt.account_version,
                    _canonical_json(_receipt_payload(receipt)),
                ),
            )

    def query(self, case_no: str):
        with _mysql_cursor(self._connection) as cursor:
            if not _case_exists(cursor, case_no):
                raise ValueError("client_finance_case_not_found")
            version = _read_account_version(cursor, case_no, lock=False)
            outgoing_rows = _query_candidate_outgoing_bank_rows(cursor)
            outgoing_rows = _verify_taishin_subsidy_cases(cursor, outgoing_rows, connection=self._connection)
            outgoing_rows = _verify_sinopac_refund_cases(cursor, outgoing_rows)
            refunds = _query_payable_obligations(
                cursor,
                case_no,
                ClientRefundPurpose.CUSTOMER_REFUND,
                read_account=any(row.get("format_id") == "legacy" and row.get("effective_classification_type") == "client_refund"
                                 for row in outgoing_rows),
            )
            subsidy_returns = _query_payable_obligations(
                cursor,
                case_no,
                ClientRefundPurpose.SUBSIDY_RETURN,
                read_account=any(row.get("format_id") == "legacy" and row.get("effective_classification_type") == "client_subsidy_return"
                                 for row in outgoing_rows),
            )
            targets = _query_reversal_targets(cursor, case_no, "receipt")
            refund_return_targets = _query_reversal_targets(cursor, case_no, "refund")
        return {
            "case_no": case_no,
            "account_version": version,
            "refund_obligations": _public_payable_obligations(refunds),
            "subsidy_return_obligations": _public_payable_obligations(subsidy_returns),
            "refund_bank_facts": _query_outgoing_bank_facts(
                outgoing_rows,
                refunds,
                ClientRefundPurpose.CUSTOMER_REFUND,
                case_no,
            ),
            "subsidy_return_bank_facts": _query_outgoing_bank_facts(
                outgoing_rows,
                subsidy_returns,
                ClientRefundPurpose.SUBSIDY_RETURN,
                case_no,
            ),
            "reversal_targets": targets,
            "refund_return_targets": refund_return_targets,
        }

    def _load_refund(self, cursor, selection, lock):
        bank_rows = _load_refund_bank_rows(
            cursor,
            selection.bank_fact_identities,
            lock,
        )
        if self._preview_refund_classification is not None:
            # Simulate only the explicit correction's classification; bank facts stay immutable.
            bank_rows = tuple({**row, "effective_classification_type": self._preview_refund_classification} for row in bank_rows)
        is_sinopac_refund = (selection.refund_purpose is ClientRefundPurpose.CUSTOMER_REFUND
                             and bool(bank_rows) and all(row.get("format_id") == "sinopac" for row in bank_rows))
        read_account = any(row.get("format_id") == "legacy" for row in bank_rows)
        obligation_rows = _load_refund_obligation_rows(cursor, selection, lock, read_account)
        proposed_rows = None
        if self._proposed_subsidy_return is not None:
            proposed = self._proposed_subsidy_return
            if (selection.refund_purpose not in {ClientRefundPurpose.SUBSIDY_RETURN, ClientRefundPurpose.SUBSIDY_ADVANCE}
                    or selection.obligation_identities != (proposed.obligation_identity,) or obligation_rows):
                raise ValueError('subsidy_proposed_target_conflict')
            cursor.execute('SELECT COALESCE(actual_end_date,end_date) service_end_date FROM orders WHERE case_no=%s', (selection.case_no,))
            service = cursor.fetchone()
            proposed_rows = ({'obligation_identity': proposed.obligation_identity, 'case_no': selection.case_no,
                'obligation_type': 'subsidy_return', 'amount_due_ntd': proposed.amount.amount,
                'due_date': proposed.due_date, 'bank_account': None,
                'service_end_date': service['service_end_date'] if service else None},)
            obligation_rows = proposed_rows
        from infrastructure.mysql.manual_supplement_evidence import manual_source_matches
        bank_rows = tuple({**row, "manual_confirmed_case_no": selection.case_no}
            if manual_source_matches(cursor, row, case_no=selection.case_no, direction="client_refund",
                                     obligations=selection.obligation_identities) else row for row in bank_rows)
        manual_verified = bool(bank_rows) and all(row.get("manual_confirmed_case_no") == selection.case_no for row in bank_rows)
        is_taishin_subsidy = (selection.refund_purpose in {ClientRefundPurpose.SUBSIDY_RETURN, ClientRefundPurpose.SUBSIDY_ADVANCE}
                              and bool(bank_rows) and all(row.get("format_id") == "taishin" for row in bank_rows))
        if is_taishin_subsidy:
            from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
            state = MySqlAccountingWorkspaceState(self._connection)
            if state.arrangement(selection.case_no, for_update=lock).direct_confirmed:
                raise ValueError('subsidy_direct_arrangement_active')
        if is_sinopac_refund or is_taishin_subsidy:
            for row in bank_rows:
                if row.get("transaction_date") is None:
                    raise ValueError("bank_transaction_date_missing")
                if not _is_twd(row.get("currency")):
                    raise ValueError("bank_currency_not_twd")
            if not obligation_rows:
                raise ValueError("outgoing_client_refund_no_open_obligation")
        if not manual_verified and selection.refund_purpose is ClientRefundPurpose.CUSTOMER_REFUND:
            bank_rows = _verify_sinopac_refund_cases(cursor, bank_rows, lock=lock)
            if any(row.get("format_id") == "sinopac" and row.get("manual_confirmed_case_no") != selection.case_no
                   and row.get("sinopac_refund_case_no") != selection.case_no for row in bank_rows):
                raise ValueError("client_refund_memo_case_mismatch")
        if not manual_verified and selection.refund_purpose in {ClientRefundPurpose.SUBSIDY_RETURN, ClientRefundPurpose.SUBSIDY_ADVANCE}:
            bank_rows = _verify_taishin_subsidy_cases(cursor, bank_rows, lock=lock,
                expected_case_no=selection.case_no, connection=self._connection)
            if any(row.get("format_id") == "taishin" and row.get("taishin_memo_case_no") != selection.case_no for row in bank_rows):
                raise ValueError("client_subsidy_memo_recipient_unconfirmed")
        memo_verified = bool(bank_rows) and all(
            selection.case_no in (row.get("manual_confirmed_case_no"), row.get("sinopac_refund_case_no"), row.get("taishin_memo_case_no"))
            for row in bank_rows)
        recipient_account = None if memo_verified else _single_refund_recipient_account(obligation_rows)
        if len(bank_rows) == 1 and not is_sinopac_refund:
            self.refund_account_matches = memo_verified or _refund_source_account(bank_rows[0]) == recipient_account
        self._refund_row_metadata = _refund_metadata(bank_rows)
        for row in bank_rows:
            if row.get("transaction_date") is None:
                raise ValueError("bank_transaction_date_missing")
            if not _is_twd(row.get("currency")):
                raise ValueError("bank_currency_not_twd")
            if row.get("format_id") != "sinopac" and not memo_verified and _refund_source_account(row) != recipient_account:
                raise ValueError("client_refund_recipient_account_mismatch")
        funding = {}
        if selection.refund_purpose in {ClientRefundPurpose.SUBSIDY_RETURN, ClientRefundPurpose.SUBSIDY_ADVANCE}:
            funding['subsidy_payout'] = _load_subsidy_payout_funding(cursor, selection, bank_rows, lock, proposed_rows=proposed_rows)
        return {
            **funding,
            "bank_facts": _refund_bank_facts(
                bank_rows,
                selection.case_no,
                selection.refund_purpose,
                recipient_account,
            ),
            "obligations": _refund_obligations(obligation_rows),
        }

    def _load_reversal(self, cursor, selection, lock):
        targets = _load_reversal_target_rows(cursor, selection, lock)
        if any(is_deposit_only_receipt(item) for item in targets):
            raise ValueError("deposit_receipt_requires_deposit_reversal_workflow")
        self._composite_deposit = _load_composite_deposit_reversal(cursor, selection.case_no, targets, lock)
        return {"reversal_targets": targets}

    def _load_refund_return(self, cursor, selection, lock):
        bank_rows = _load_refund_return_bank_rows(
            cursor,
            selection.bank_fact_identities,
            lock,
        )
        self._refund_row_metadata = _refund_metadata(bank_rows)
        return {
            "refund_return_bank_facts": _refund_return_bank_facts(
                bank_rows,
                selection.case_no,
            ),
            "reversal_targets": _load_reversal_target_rows(cursor, selection, lock),
        }

    def _claim_refund_row(self, cursor, candidate, entry) -> None:
        if candidate.correction_type not in {
            ClientFinanceCorrectionType.REFUND,
            ClientFinanceCorrectionType.REFUND_OVERAGE,
            ClientFinanceCorrectionType.REFUND_RETURN,
        }:
            return
        request = self._require_request()
        row_id, _ = self._refund_row_metadata[entry.finance_import_row_identity]
        reference_prefix = (
            "client-refund-return"
            if candidate.correction_type is ClientFinanceCorrectionType.REFUND_RETURN
            else ('client-subsidy-advance' if entry.entry_type == 'subsidy_advance'
                  else _reconciliation_prefix(request.selection.refund_purpose))
        )
        cursor.execute(
            "UPDATE finance_import_rows SET reconciliation_status='reconciled',"
            "reconciliation_reference=%s,reconciled_at=CURRENT_TIMESTAMP "
            "WHERE id=%s AND reconciliation_status='pending'",
            (f"{reference_prefix}:{candidate.fingerprint.value}", row_id),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("bank_fact_not_eligible")

    def _require_request(self):
        if self._request is None:
            raise RuntimeError("Client refund reversal request is not bound")
        return self._request


@contextmanager
def _mysql_cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except (OperationalError, IntegrityError) as error:
        _raise_storage_error(error)


def _raise_storage_error(error):
    code = int(error.args[0]) if error.args else 0
    raise ClientRefundReversalStorageError(
        "Client refund reversal MySQL write failed.",
        retryable=code in _RETRYABLE_MYSQL_CODES,
    ) from error


def _load_account_version(cursor, case_no, *, lock):
    if lock:
        cursor.execute(
            "INSERT IGNORE INTO client_finance_accounts "
            "(case_no,aggregate_version) VALUES (%s,0)",
            (case_no,),
        )
    return _read_account_version(cursor, case_no, lock=lock)


def _case_exists(cursor, case_no):
    cursor.execute("SELECT 1 AS present FROM orders WHERE case_no=%s", (case_no,))
    return cursor.fetchone() is not None


def _read_account_version(cursor, case_no, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT aggregate_version FROM client_finance_accounts "
        f"WHERE case_no=%s{suffix}",
        (case_no,),
    )
    row = cursor.fetchone()
    return 0 if row is None else int(row["aggregate_version"])


def _load_refund_bank_rows(cursor, identities, lock):
    # Manual/historical classification does not rewrite the original bank facts.
    row_ids = tuple(_positive_row_id(item) for item in identities)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT fir.id,fir.format_id,fir.transaction_date,fir.debit,fir.credit,fir.direction,"
        "fir.currency,fir.memo,fir.classification_reason,COALESCE(classification.classification_type,"
        "fir.classification_type) AS effective_classification_type,"
        "fir.reconciliation_status,fir.counterparty_account AS resolved_counterparty_account,"
        "fir.bank_references,ledger.id AS ledger_entry_id,"
        "EXISTS(SELECT 1 FROM staff_payout_events payout WHERE payout.finance_import_row_id=fir.id) AS staff_posted,"
        "EXISTS(SELECT 1 FROM finance_import_classification_events pairing WHERE pairing.finance_import_row_id=fir.id "
        "AND pairing.reason='manual_bank_case_pairing') AS manually_paired "
        "FROM finance_import_rows fir LEFT JOIN client_ledger_entries ledger "
        "ON ledger.finance_import_row_id=fir.id "
        "LEFT JOIN finance_import_classification_events classification "
        "ON classification.id=("
        "SELECT MAX(latest.id) FROM finance_import_classification_events latest "
        "WHERE latest.finance_import_row_id=fir.id) "
        f"WHERE fir.id IN ({_placeholders(row_ids)}) ORDER BY fir.id{suffix}",
        row_ids,
    )
    return tuple(cursor.fetchall())


def _load_refund_return_bank_rows(cursor, identities, lock):
    row_ids = tuple(_positive_row_id(item) for item in identities)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT fir.id,fir.transaction_date,fir.debit,fir.credit,fir.direction,"
        "fir.currency,COALESCE(classification.classification_type,"
        "fir.classification_type) AS effective_classification_type,"
        "fir.reconciliation_status,fir.bank_references,ledger.id AS ledger_entry_id "
        "FROM finance_import_rows fir LEFT JOIN client_ledger_entries ledger "
        "ON ledger.finance_import_row_id=fir.id "
        "LEFT JOIN finance_import_classification_events classification "
        "ON classification.id=(SELECT MAX(latest.id) "
        "FROM finance_import_classification_events latest "
        "WHERE latest.finance_import_row_id=fir.id) "
        f"WHERE fir.id IN ({_placeholders(row_ids)}) ORDER BY fir.id{suffix}",
        row_ids,
    )
    return tuple(cursor.fetchall())


def _load_subsidy_payout_funding(cursor, selection, bank_rows, lock, *, proposed_rows=None):
    suffix = ' FOR UPDATE' if lock else ''
    cursor.execute(
        'SELECT obligation.obligation_identity,obligation.amount_due_ntd,obligation.due_date,obligation.status,'
        'COALESCE(orders.actual_end_date,orders.end_date) service_end_date '
        'FROM client_obligations obligation JOIN orders ON orders.case_no=obligation.case_no '
        f"WHERE obligation.obligation_identity IN ({_placeholders(selection.obligation_identities)}) "
        "AND obligation.case_no=%s AND obligation.obligation_type='subsidy_return' "
        'ORDER BY obligation.obligation_identity' + suffix,
        (*selection.obligation_identities, selection.case_no))
    obligations = tuple(cursor.fetchall())
    if proposed_rows is not None:
        if obligations and (len(obligations) != 1 or obligations[0].get('status') != 'cancelled'
                            or obligations[0]['amount_due_ntd'] != 0):
            raise ValueError('subsidy_proposed_target_conflict')
        obligations = proposed_rows
    if tuple(row['obligation_identity'] for row in obligations) != selection.obligation_identities or not bank_rows:
        raise ValueError('subsidy_advance_settlement_ambiguous')
    amount = sum(_integer_money(row['amount_due_ntd']).amount for row in obligations)
    facts = []
    for paid_on in sorted({row['transaction_date'] for row in bank_rows}):
        cursor.execute('SELECT entry.id FROM government_subsidy_period_members member '
            'JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id '
            'WHERE member.case_no=%s AND entry.paid_on<=%s AND entry.reversal_of_id IS NULL '
            'AND NOT EXISTS(SELECT 1 FROM government_subsidy_period_entries reversal WHERE reversal.reversal_of_id=entry.id '
            'AND reversal.paid_on<=%s)' + suffix, (selection.case_no, paid_on, paid_on))
        covered = tuple(cursor.fetchall())
        if len(covered) > 1:
            raise ValueError('subsidy_advance_settlement_ambiguous')
        for obligation in obligations:
            if obligation['due_date'] is None:
                raise ValueError('due_date_missing')
            facts.append(SubsidyPayoutFundingFacts(
                obligation['service_end_date'], obligation['due_date'], paid_on,
                amount, amount if covered else 0, 0, 0, int(covered[0]['id']) if covered else 0))
    return tuple(facts)


def _load_refund_obligation_rows(cursor, selection, lock, read_account=False):
    obligation_types = _obligation_types_for_purpose(selection.refund_purpose)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT obligation.obligation_identity,obligation.case_no,obligation.obligation_type,"
        "obligation.amount_due_ntd" + (",snapshot.bank_account " if read_account else " ") +
        "FROM client_obligations obligation "
        + ("LEFT JOIN client_refund_recipient_snapshots snapshot "
           "ON snapshot.refund_obligation_identity=obligation.obligation_identity " if read_account else "") +
        f"WHERE obligation.obligation_identity IN ({_placeholders(selection.obligation_identities)}) "
        "AND obligation.case_no=%s AND obligation.direction='payable_to_client' AND obligation.status='open' "
        "AND obligation.amount_due_ntd>0 "
        f"AND obligation.obligation_type IN ({_placeholders(obligation_types)}) "
        f"AND {root_obligation_is_open_sql('obligation.case_no', 'obligation.obligation_identity')} "
        f"ORDER BY obligation.obligation_identity{suffix}",
        (*selection.obligation_identities, selection.case_no, *obligation_types),
    )
    return tuple(cursor.fetchall())


def _refund_metadata(rows):
    return {
        str(row["id"]): (int(row["id"]), row["transaction_date"])
        for row in rows
        if isinstance(row.get("transaction_date"), date)
    }


def _refund_bank_facts(rows, case_no, refund_purpose, recipient_account):
    expected_classification = _classification_for_purpose(refund_purpose)
    return tuple(
        ClientRefundBankFact(
            str(row["id"]),
            case_no,
            _integer_money(row.get("debit")),
            _date_text(row.get("transaction_date")),
            _refund_row_is_eligible(row, case_no, expected_classification, recipient_account),
        )
        for row in rows
        if _is_positive_integer_money(row.get("debit"))
    )


def _refund_return_bank_facts(rows, case_no):
    return tuple(
        ClientRefundReturnBankFact(
            str(row["id"]),
            case_no,
            _integer_money(row.get("credit")),
            _date_text(row.get("transaction_date")),
            _refund_return_row_is_eligible(row),
        )
        for row in rows
        if _is_positive_integer_money(row.get("credit"))
    )


def _refund_row_is_eligible(row, case_no, expected_classification, recipient_account):
    if row.get("manual_confirmed_case_no") == case_no:
        recipient_matches = True
    elif row.get("format_id") == "sinopac" and expected_classification == "client_refund":
        recipient_matches = row.get("sinopac_refund_case_no") == case_no
    elif row.get("format_id") == "taishin" and expected_classification == "client_subsidy_return":
        recipient_matches = row.get("taishin_memo_case_no") == case_no
    else:
        recipient_matches = bool(recipient_account) and _refund_source_account(row) == recipient_account
    return (
        row.get("direction") == "outgoing"
        and _is_zero_or_none(row.get("credit"))
        and row.get("effective_classification_type") == expected_classification
        and row.get("reconciliation_status") == "pending"
        and row.get("transaction_date") is not None
        and recipient_matches
        and row.get("ledger_entry_id") is None
        and not row.get("staff_posted")
        and _is_twd(row.get("currency"))
    )


def _refund_source_account(row):
    if row.get("format_id") == "legacy":
        references = _json_object(row.get("bank_references"))
        reference = extract_sinopac_account_reference(references.get("transaction_reference"))
        account = row.get("resolved_counterparty_account")
        if reference is not None and account not in (None, reference):
            return None
        return account or reference
    return row.get("resolved_counterparty_account")


def _verify_sinopac_refund_cases(cursor, rows, *, lock=False):
    from infrastructure.mysql.finance_import_repository import paired_bank_case

    names = None
    verified = []
    for row in rows:
        if row.get("format_id") != "sinopac" or row.get("effective_classification_type") != "client_refund":
            verified.append(row)
            continue
        memo = row.get("memo")
        if row.get("manually_paired"):
            paired = paired_bank_case(cursor, row["id"])
            case_no = None
            if paired:
                paired_case, paired_client = paired
                suffixes = sinopac_memo_case_suffixes(memo)
                resolution = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)), include_candidates=True) if len(suffixes) == 1 else {}
                cursor.execute("SELECT client_id FROM orders WHERE case_no=%s" + (" FOR UPDATE" if lock else ""), (paired_case,))
                order = cursor.fetchone()
                case_still_allowed = (
                    not suffixes
                    or resolution.get("case_no") == paired_case
                    or resolution.get("reason") == "case_not_found"
                    or paired_case in resolution.get("candidate_cases", ())
                )
                if order and paired_client == f"client:{order['client_id']}" and case_still_allowed:
                    case_no = paired_case
        else:
            if names is None:
                names = load_client_name_identities(cursor)
            case_no = resolve_client_memo_case(cursor, memo, names, lock=lock)
        verified.append({**row, "sinopac_refund_case_no": case_no})
    return tuple(verified)


def _verify_taishin_subsidy_cases(cursor, rows, *, lock=False, expected_case_no=None, require_resolved=False, connection=None):
    """Re-read memo identity, giving staff names priority."""
    if not any(row.get("format_id") == "taishin" and row.get("effective_classification_type") == "client_subsidy_return" for row in rows):
        return rows
    cursor.execute("SELECT name FROM staff WHERE name IS NOT NULL AND name<>''" + (" FOR UPDATE" if lock else ""))
    names = sorted({unicodedata.normalize("NFKC", str(row["name"])).strip() for row in cursor.fetchall()}, key=len, reverse=True)
    client_names = load_client_name_identities(cursor, lock=lock)
    verified = []
    for row in rows:
        if row.get("format_id") != "taishin" or row.get("effective_classification_type") != "client_subsidy_return":
            verified.append(row)
            continue
        memo = row.get("memo")
        staff_matched = extract_name_from_row_text({"memo": memo}, names) is not None
        if any(marker in unicodedata.normalize("NFKC", str(memo or "")) for marker in ORDINARY_REFUND_MEMO_MARKERS):
            verified.append({**row, "taishin_memo_case_no": None})
            continue
        case_no = None
        if not staff_matched:
            from infrastructure.mysql.finance_import_repository import paired_bank_case
            from infrastructure.mysql.subsidy_confirmation_repository import match_client_subsidy_month

            def match_month(active_cursor, client_ids):
                return match_client_subsidy_month(connection, active_cursor, row.get('transaction_date'), client_ids, lock=lock)

            try:
                paired = paired_bank_case(cursor, row["id"]) if row.get("manually_paired") else None
                if paired and paired[1].startswith("client:"):
                    name = extract_name_from_row_text({"memo": memo}, tuple(client_names))
                    if int(paired[1][7:]) in client_names.get(name, ()):
                        cursor.execute("SELECT client_id FROM orders WHERE case_no=%s" + (" FOR UPDATE" if lock else ""), (paired[0],))
                        owner = cursor.fetchone()
                        if owner and int(owner["client_id"]) == int(paired[1][7:]):
                            case_no = paired[0]
                else:
                    case_no = resolve_client_memo_case(cursor, memo, client_names, lock=lock,
                        match_month=match_month if connection is not None else None)
            except ValueError:
                if require_resolved or expected_case_no is not None:
                    raise
        if require_resolved or expected_case_no is not None:
            if staff_matched:
                raise ValueError("client_subsidy_memo_staff_matched")
            if case_no is None:
                raise ValueError("client_subsidy_memo_recipient_unconfirmed")
            if expected_case_no is not None and case_no != expected_case_no:
                raise ValueError("client_subsidy_memo_case_mismatch")
        verified.append({**row, "taishin_memo_case_no": case_no})
    return tuple(verified)


def _refund_return_row_is_eligible(row):
    return (
        row.get("direction") == "incoming"
        and _is_zero_or_none(row.get("debit"))
        and row.get("effective_classification_type") == "client_refund_return"
        and row.get("reconciliation_status") == "pending"
        and row.get("transaction_date") is not None
        and row.get("ledger_entry_id") is None
        and _is_twd(row.get("currency"))
    )


def _refund_obligations(rows):
    return tuple(
        ClientRefundObligation(
            str(row["obligation_identity"]),
            str(row["case_no"]),
            MoneyNTD(int(row["amount_due_ntd"])),
            str(row["obligation_type"]),
        )
        for row in rows
    )


def _single_refund_recipient_account(rows):
    if any(not str(row.get("bank_account") or "").strip() for row in rows):
        raise ValueError("client_refund_recipient_account_ambiguous")
    accounts = {str(row["bank_account"]).strip() for row in rows if row.get("bank_account")}
    if len(accounts) != 1:
        raise ValueError("client_refund_recipient_account_ambiguous")
    return accounts.pop()


def _load_reversal_target_rows(cursor, selection, lock):
    target_ids = tuple(_positive_row_id(item) for item in selection.reversal_target_identities)
    rows = _source_ledger_rows(cursor, target_ids, selection.case_no, lock)
    allocations = _source_allocations(cursor, target_ids, lock)
    reversed_amounts = _reversed_amounts(cursor, target_ids, lock)
    return tuple(
        _reversal_target(row, allocations, reversed_amounts, selection)
        for row in rows
    )


@dataclass(frozen=True, slots=True)
class _CompositeDepositReversal:
    obligation_identity: str
    contracted_amount: int
    reversed_amount: int
    settlement_identity: str
    projection_version: int
    latest_ledger_entry_id: int
    order_status: str
    actual_start_exists: bool


def _load_composite_deposit_reversal(cursor, case_no, targets, lock):
    deposits = tuple(a for t in targets if t.entry_type == "receipt"
                     for a in t.allocations if a.obligation_type == "deposit")
    if not deposits:
        return None
    suffix = " FOR UPDATE" if lock else ""
    identity = deposits[0].obligation_identity
    reversed_amount = sum(a.amount.amount for a in deposits)
    if any(a.obligation_identity != identity for a in deposits):
        raise ValueError("composite_deposit_reversal_requires_review")
    # An existing canonical settlement is required. Partial/legacy receipt
    # history without a settled projection cannot authorize a new one here.
    cursor.execute(
        "SELECT p.contracted_amount_ntd,p.allocated_net_amount_ntd,p.settlement_identity,"
        "p.projection_version,p.latest_ledger_entry_id,p.settlement_state,"
        "o.status AS deposit_status,o.amount_due_ntd,oe.after_amount_ntd AS nominal_amount,"
        "ord.status AS order_status,ord.actual_start_date "
        "FROM client_deposit_settlement_projection p "
        "JOIN client_obligations o ON o.case_no=p.case_no AND o.obligation_identity=p.deposit_obligation_identity "
        "JOIN client_obligation_events oe ON oe.id=o.current_event_id "
        "JOIN client_ledger_entries current_receipt ON current_receipt.id=p.latest_ledger_entry_id "
        "AND current_receipt.case_no=p.case_no AND current_receipt.entry_type='receipt' "
        "AND current_receipt.reconciliation_reference=p.settlement_identity "
        "JOIN orders ord ON ord.case_no=p.case_no "
        "WHERE p.case_no=%s AND p.deposit_obligation_identity=%s" + suffix,
        (case_no, identity),
    )
    row = cursor.fetchone()
    if row is None or row["settlement_state"] != "settled" or row["deposit_status"] != "settled":
        raise ValueError("composite_deposit_reversal_requires_review")
    contracted = int(row["contracted_amount_ntd"])
    cash = _effective_receipt_allocations(cursor, (identity,)).get(identity, 0)
    if (int(row["amount_due_ntd"]) != 0 or int(row["nominal_amount"]) != contracted
            or cash != contracted or int(row["allocated_net_amount_ntd"]) != cash
            or not 0 < reversed_amount <= contracted or not row["settlement_identity"]
            or not row["latest_ledger_entry_id"]):
        raise ValueError("composite_deposit_reversal_requires_review")
    return _CompositeDepositReversal(
        identity, contracted, reversed_amount, str(row["settlement_identity"]),
        int(row["projection_version"]), int(row["latest_ledger_entry_id"]),
        str(row["order_status"]), row["actual_start_date"] is not None,
    )


def _source_ledger_rows(cursor, target_ids, case_no, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,case_no,entry_type,amount_ntd,occurred_on FROM client_ledger_entries "
        f"WHERE id IN ({_placeholders(target_ids)}) AND case_no=%s "
        f"ORDER BY id{suffix}",
        (*target_ids, case_no),
    )
    return tuple(cursor.fetchall())


# Kept cohesive so target ownership and immutable allocation order share one read.
def _source_allocations(cursor, target_ids, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT allocation.ledger_entry_id,allocation.obligation_identity,"
        "allocation.amount_ntd,obligation.obligation_type FROM client_ledger_obligation_allocations allocation "
        "JOIN client_obligations obligation "
        "ON obligation.obligation_identity=allocation.obligation_identity "
        f"WHERE allocation.ledger_entry_id IN ({_placeholders(target_ids)}) "
        f"ORDER BY allocation.ledger_entry_id,allocation.allocation_ordinal{suffix}",
        target_ids,
    )
    grouped: dict[int, list[ClientLedgerAllocationFact]] = {}
    for row in cursor.fetchall():
        grouped.setdefault(int(row["ledger_entry_id"]), []).append(
            ClientLedgerAllocationFact(
                str(row["obligation_identity"]),
                MoneyNTD(int(row["amount_ntd"])),
                str(row["obligation_type"]),
            )
        )
    return grouped


def _reversed_amounts(cursor, target_ids, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT reversal_of_entry_id,SUM(amount_ntd) AS reversed_ntd "
        "FROM client_ledger_entries "
        f"WHERE reversal_of_entry_id IN ({_placeholders(target_ids)}) "
        f"GROUP BY reversal_of_entry_id{suffix}",
        target_ids,
    )
    return {
        int(row["reversal_of_entry_id"]): int(row["reversed_ntd"])
        for row in cursor.fetchall()
    }


def _reversal_target(row, allocations, reversed_amounts, selection):
    row_id = int(row["id"])
    return ClientReversalTarget(
        str(row_id),
        str(row["case_no"]),
        str(row["entry_type"]),
        MoneyNTD(int(row["amount_ntd"])),
        MoneyNTD(reversed_amounts.get(row_id, 0)),
        selection.reversal_occurred_on or _date_text(row["occurred_on"]),
        tuple(allocations.get(row_id, ())),
    )


# Kept cohesive so source identity, reversal lineage, and audit fields cannot drift.
def _insert_ledger_entry(cursor, request, candidate, entry, ordinal):
    bank_row_id = (
        None
        if entry.finance_import_row_identity is None
        else _positive_row_id(entry.finance_import_row_identity)
    )
    reversal_id = (
        None
        if entry.reversal_of_entry_identity is None
        else _positive_row_id(entry.reversal_of_entry_identity)
    )
    cursor.execute(
        _LEDGER_INSERT_SQL,
        (
            candidate.case_no,
            bank_row_id,
            entry.entry_type,
            entry.amount.amount,
            entry.occurred_on,
            candidate.fingerprint.value,
            reversal_id,
            _child_key(request, "ledger", ordinal),
            request.actor.actor_id,
            request.reason,
        ),
    )
    entry_id = int(cursor.lastrowid or 0)
    if entry_id <= 0:
        raise RuntimeError("Client correction ledger identity was not generated")
    return entry_id


def _insert_allocation(cursor, entry_ids, allocation, ordinal):
    entry_id = entry_ids.get(allocation.entry_identity)
    if entry_id is None:
        raise RuntimeError("Client correction allocation target is missing")
    cursor.execute(
        _ALLOCATION_INSERT_SQL,
        (
            entry_id,
            allocation.obligation_identity,
            allocation.amount.amount,
            ordinal,
        ),
    )


def _persisted_allocation_totals(cursor, candidate):
    identities = tuple(sorted(candidate.affected_obligations))
    cursor.execute(
        "SELECT allocation.obligation_identity,SUM(allocation.amount_ntd) total_ntd "
        "FROM client_ledger_obligation_allocations allocation "
        "JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id "
        f"WHERE allocation.obligation_identity IN ({_placeholders(identities)}) "
        "AND ledger.reconciliation_reference=%s "
        "GROUP BY allocation.obligation_identity",
        (*identities, candidate.fingerprint.value),
    )
    return {
        str(row["obligation_identity"]): int(row["total_ntd"])
        for row in cursor.fetchall()
    }


def _settle_refund_obligations(cursor, candidate, totals, version):
    for identity in candidate.affected_obligations:
        amount = totals.get(identity, 0)
        ClientObligationWriter(cursor).apply_refund_payment(
            (amount, amount, version, identity, candidate.case_no, amount),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("allocation_exceeds_obligation")


def _persist_underpayment_source(cursor, request, candidate, resulting_version, row_metadata):
    if not request.selection.allow_partial_refund_recovery:
        return
    remaining = _refund_remaining_total(cursor, candidate)
    if remaining <= 0:
        return
    identity = f"client-refund-underpayment:{candidate.fingerprint.value}"
    bank_total = sum(entry.amount.amount for entry in candidate.entries)
    cursor.execute(_UNDERPAYMENT_SOURCE_INSERT_SQL, (identity, candidate.case_no, bank_total, remaining, resulting_version, _child_key(request, "refund-underpayment", 1), request.actor.actor_id, request.reason))
    for ordinal, entry in enumerate(candidate.entries, start=1):
        row_id, _ = row_metadata[entry.finance_import_row_identity]
        cursor.execute(_UNDERPAYMENT_SOURCE_ROW_INSERT_SQL, (identity, row_id, ordinal))
    for obligation_identity, amount in _refund_remaining_amounts(cursor, candidate).items():
        cursor.execute(_UNDERPAYMENT_SOURCE_OBLIGATION_INSERT_SQL, (identity, obligation_identity, amount))


def _refund_remaining_amounts(cursor, candidate):
    identities = tuple(candidate.affected_obligations)
    cursor.execute(
        f"SELECT obligation_identity,amount_due_ntd FROM client_obligations WHERE obligation_identity IN ({_placeholders(identities)})",
        identities,
    )
    return {str(row["obligation_identity"]): int(row["amount_due_ntd"]) for row in cursor.fetchall() if int(row["amount_due_ntd"]) > 0}


def _refund_remaining_total(cursor, candidate):
    return sum(_refund_remaining_amounts(cursor, candidate).values())


def _reopen_composite_receivables(cursor, request, candidate, totals, version):
    """Reversal changes receipt balances, not the established nominal amounts."""
    for ordinal, identity in enumerate(candidate.affected_obligations, start=1):
        cursor.execute(
            "SELECT o.obligation_type,o.direction,o.status,o.amount_due_ntd,o.due_date,"
            "o.source_obligation_identity,e.after_amount_ntd AS nominal_amount "
            "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
            "WHERE o.case_no=%s AND o.obligation_identity=%s FOR UPDATE",
            (candidate.case_no, identity),
        )
        row = cursor.fetchone()
        delta = totals.get(identity, 0)
        if (not row or row["direction"] != "receivable_from_client"
                or row["status"] not in {"open", "settled"} or delta <= 0):
            raise ValueError("reversal_target_invalid")
        prior = int(row["amount_due_ntd"])
        nominal = int(row["nominal_amount"])
        if ((row["status"] == "settled" and prior != 0) or (row["status"] == "open" and prior <= 0)
                or prior + delta > nominal):
            raise ValueError("reversal_target_invalid")
        # Current event's after_amount is the nominal charge used by all
        # readers. Keep it intact even if other valid receipts remain.
        cursor.execute(
            "INSERT INTO client_obligation_events (obligation_identity,case_no,obligation_type,direction,"
            "event_type,before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
            "source_event_identity,source_obligation_identity,expected_account_version,idempotency_key,actor,reason) "
            "VALUES (%s,%s,%s,%s,'reversed',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (identity, candidate.case_no, row["obligation_type"], row["direction"], prior, nominal,
             row["due_date"], row["due_date"], f"client-reversal:{candidate.fingerprint.value}",
             row["source_obligation_identity"], request.expected_account_version.value,
             _child_key(request, "composite-reversal-obligation", ordinal), request.actor.actor_id, request.reason),
        )
        event_id = int(cursor.lastrowid or 0)
        if not event_id:
            raise RuntimeError("client_reversal_obligation_event_missing")
        ClientObligationWriter(cursor).replace_terms_detail(
            (prior + delta, row["due_date"], "open", event_id, version, identity, candidate.case_no),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("reversal_target_invalid")


def _reverse_composite_deposit_projection(cursor, request, candidate, deposit, entry_ids, totals, version):
    remaining_cash = _effective_receipt_allocations(cursor, (deposit.obligation_identity,)).get(
        deposit.obligation_identity, 0
    )
    if (totals.get(deposit.obligation_identity) != deposit.reversed_amount
            or remaining_cash != deposit.contracted_amount - deposit.reversed_amount):
        raise ValueError("composite_deposit_reversal_requires_review")
    reversal_id = max(entry_ids[a.entry_identity] for a in candidate.allocations
                      if a.obligation_identity == deposit.obligation_identity)
    cursor.execute(
        "UPDATE client_deposit_settlement_projection SET settlement_state='unsettled',"
        "allocated_net_amount_ntd=%s,settlement_identity=NULL,source_fingerprint=%s,"
        "projection_version=%s,latest_ledger_entry_id=%s "
        "WHERE case_no=%s AND deposit_obligation_identity=%s AND settlement_state='settled' "
        "AND settlement_identity=%s AND projection_version=%s AND latest_ledger_entry_id=%s",
        (remaining_cash, candidate.fingerprint.value, version, reversal_id, candidate.case_no,
         deposit.obligation_identity, deposit.settlement_identity, deposit.projection_version,
         deposit.latest_ledger_entry_id),
    )
    if int(cursor.rowcount) != 1:
        raise ValueError("composite_deposit_reversal_requires_review")
    impact = decide_deposit_lifecycle_impact(DepositLifecycleFacts(
        candidate.case_no, DepositLifecycleEvent.REVERSAL, False, None,
        deposit.actual_start_exists, deposit.order_status in {"服務中", "訂單完成"},
        deposit.order_status == "訂單完成", None,
    ))
    payload = {
        "case_no": candidate.case_no,
        "reversed_settlement_identity": deposit.settlement_identity,
        "reversal_occurred_on": candidate.entries[0].occurred_on,
        "resulting_account_version": version,
        "preserve_service_state": impact.preserve_service_state,
        "require_actual_start_reconfirmation": impact.require_actual_start_reconfirmation,
    }
    cursor.execute(
        "INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) "
        "VALUES (%s,%s,%s,%s)",
        (candidate.case_no, "orders_deposit_reversed", _child_key(request, "deposit-reversal", 0),
         _canonical_json(payload)),
    )
    if impact.anomaly_code is not None:
        cursor.execute(
            "INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) "
            "VALUES (%s,%s,%s,%s)",
            (candidate.case_no, "anomaly_review_required", _child_key(request, "deposit-reversal-anomaly", 0),
             _canonical_json({"case_no": candidate.case_no, "code": impact.anomaly_code})),
        )


def _reopen_receivable_obligations(cursor, candidate, totals, version):
    for identity in candidate.affected_obligations:
        amount = totals.get(identity, 0)
        ClientObligationWriter(cursor).reopen_receivable_after_reversal(
            (amount, version, identity, candidate.case_no),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("reversal_target_invalid")


def _reopen_payable_obligations(cursor, candidate, totals, version):
    for identity in candidate.affected_obligations:
        amount = totals.get(identity, 0)
        ClientObligationWriter(cursor).reopen_refund_after_reversal(
            (amount, version, identity, candidate.case_no),
        )
        if int(cursor.rowcount) != 1:
            raise RuntimeError("reversal_target_invalid")


def _advance_account_version(cursor, request, resulting_version):
    cursor.execute(
        "UPDATE client_finance_accounts SET aggregate_version=%s "
        "WHERE case_no=%s AND aggregate_version=%s",
        (
            resulting_version,
            request.selection.case_no,
            request.expected_account_version.value,
        ),
    )
    if int(cursor.rowcount) != 1:
        raise RuntimeError("client_finance_candidate_stale")


def _query_payable_obligations(cursor, case_no, refund_purpose, *, read_account=True):
    obligation_types = _obligation_types_for_purpose(refund_purpose)
    cursor.execute(
        "SELECT obligation.obligation_identity,obligation.obligation_type,"
        "obligation.amount_due_ntd,obligation.due_date" + (",snapshot.bank_account " if read_account else " ") +
        "FROM client_obligations obligation "
        + ("LEFT JOIN client_refund_recipient_snapshots snapshot "
           "ON snapshot.refund_obligation_identity=obligation.obligation_identity " if read_account else "") +
        "WHERE obligation.case_no=%s "
        "AND obligation.direction='payable_to_client' AND obligation.status='open' "
        f"AND obligation.obligation_type IN ({_placeholders(obligation_types)}) "
        "ORDER BY obligation.due_date,obligation.obligation_identity",
        (case_no, *obligation_types),
    )
    return tuple(dict(row) for row in cursor.fetchall())


def _public_payable_obligations(rows):
    return tuple(
        {
            "obligation_identity": str(row["obligation_identity"]),
            "obligation_type": str(row["obligation_type"]),
            "amount_due_ntd": int(row["amount_due_ntd"]),
            "due_date": row.get("due_date"),
        }
        for row in rows
    )


def _query_candidate_outgoing_bank_rows(cursor):
    cursor.execute(
        "SELECT fir.id,fir.format_id,fir.memo,fir.bank_references,fir.transaction_date,fir.debit,fir.credit,fir.direction,"
        "fir.currency,fir.reconciliation_status,fir.counterparty_account AS resolved_counterparty_account,"
        "COALESCE(classification.classification_type,fir.classification_type) "
        "AS effective_classification_type,ledger.id AS ledger_entry_id,"
        "EXISTS(SELECT 1 FROM staff_payout_events payout WHERE payout.finance_import_row_id=fir.id) AS staff_posted,"
        "EXISTS(SELECT 1 FROM finance_import_classification_events pairing WHERE pairing.finance_import_row_id=fir.id "
        "AND pairing.reason='manual_bank_case_pairing') AS manually_paired "
        "FROM finance_import_rows fir "
        "LEFT JOIN finance_import_classification_events classification "
        "ON classification.id=(SELECT MAX(latest.id) "
        "FROM finance_import_classification_events latest "
        "WHERE latest.finance_import_row_id=fir.id) "
        "LEFT JOIN client_ledger_entries ledger ON ledger.finance_import_row_id=fir.id "
        "WHERE fir.direction='outgoing' AND fir.reconciliation_status='pending' "
        "AND fir.debit>0 AND (fir.credit IS NULL OR fir.credit=0) "
        "AND (fir.currency IS NULL OR fir.currency IN ('TWD','NTD')) "
        "AND fir.transaction_date IS NOT NULL AND ledger.id IS NULL "
        "AND COALESCE(classification.classification_type,fir.classification_type) "
        "IN ('client_refund','client_subsidy_return') "
        "ORDER BY fir.transaction_date,fir.id"
    )
    return tuple(cursor.fetchall())


def _query_outgoing_bank_facts(rows, obligations, purpose, case_no):
    expected_classification = _classification_for_purpose(purpose)
    accounts_to_obligations: dict[str, list[str]] = {}
    for obligation in obligations:
        account = obligation.get("bank_account")
        if isinstance(account, str) and account.strip():
            accounts_to_obligations.setdefault(account.strip(), []).append(
                str(obligation["obligation_identity"])
            )
    facts = []
    for row in rows:
        account = None
        if row.get("format_id") == "sinopac" and expected_classification == "client_refund":
            targets = tuple(str(item["obligation_identity"]) for item in obligations) if row.get("sinopac_refund_case_no") == case_no else ()
        elif row.get("format_id") == "taishin" and expected_classification == "client_subsidy_return":
            targets = tuple(str(item["obligation_identity"]) for item in obligations) if row.get("taishin_memo_case_no") == case_no else ()
        else:
            account = _refund_source_account(row)
            targets = accounts_to_obligations.get(str(account).strip(), ())
        if (
            row.get("effective_classification_type") != expected_classification
            or not targets
            or not _refund_row_is_eligible(
                row,
                case_no,
                expected_classification,
                account,
            )
        ):
            continue
        facts.append(
            {
                "finance_import_row_id": int(row["id"]),
                "amount_ntd": _integer_money(row["debit"]).amount,
                "transaction_date": row["transaction_date"],
                "eligible_obligation_identities": tuple(sorted(targets)),
            }
        )
    return tuple(facts)


def _classification_for_purpose(refund_purpose):
    if refund_purpose in {
        ClientRefundPurpose.SUBSIDY_RETURN,
        ClientRefundPurpose.SUBSIDY_ADVANCE,
    }:
        return "client_subsidy_return"
    return "client_refund"


def _obligation_types_for_purpose(refund_purpose):
    if refund_purpose in {
        ClientRefundPurpose.SUBSIDY_RETURN,
        ClientRefundPurpose.SUBSIDY_ADVANCE,
    }:
        return ("subsidy_return",)
    return ("adjustment", "refund")


def _reconciliation_prefix(refund_purpose):
    if refund_purpose is ClientRefundPurpose.SUBSIDY_ADVANCE:
        return "client-subsidy-advance"
    if refund_purpose is ClientRefundPurpose.SUBSIDY_RETURN:
        return "client-subsidy-return"
    return "client-refund"


def _query_reversal_targets(cursor, case_no, entry_type):
    cursor.execute(
        "SELECT ledger.id,ledger.amount_ntd,ledger.occurred_on,"
        "COALESCE(SUM(reversal.amount_ntd),0) AS reversed_ntd "
        "FROM client_ledger_entries ledger "
        "LEFT JOIN client_ledger_entries reversal "
        "ON reversal.reversal_of_entry_id=ledger.id "
        "WHERE ledger.case_no=%s AND ledger.entry_type=%s "
        "AND (ledger.entry_type<>'receipt' OR NOT EXISTS("
        "SELECT 1 FROM client_ledger_obligation_allocations a JOIN client_obligations o "
        "ON o.obligation_identity=a.obligation_identity "
        "WHERE a.ledger_entry_id=ledger.id AND o.obligation_type='deposit') OR EXISTS("
        "SELECT 1 FROM client_ledger_obligation_allocations a JOIN client_obligations o "
        "ON o.obligation_identity=a.obligation_identity "
        "WHERE a.ledger_entry_id=ledger.id AND o.obligation_type<>'deposit')) "
        "GROUP BY ledger.id,ledger.amount_ntd,ledger.occurred_on "
        "HAVING reversed_ntd=0 ORDER BY ledger.occurred_on,ledger.id",
        (case_no, entry_type),
    )
    return tuple({**dict(row), "reversed_ntd": int(row["reversed_ntd"])} for row in cursor.fetchall())


def _receipt_payload(receipt):
    return {
        "case_no": receipt.case_no,
        "correction_type": receipt.correction_type.value,
        "account_version": receipt.account_version,
        "correction_identity": receipt.correction_identity.value,
        "ledger_entry_count": receipt.ledger_entry_count,
        "allocation_count": receipt.allocation_count,
        "affected_obligations": receipt.affected_obligations,
    }


def _over_refund_recovery_identity(correction_identity: str) -> str:
    return f"client-over-refund-recovery:{correction_identity[:48]}"


def _stored_receipt(row):
    payload = _json_object(row["result_snapshot"])
    receipt = ClientRefundReversalReceipt(
        str(payload["case_no"]),
        ClientFinanceCorrectionType(str(payload["correction_type"])),
        int(payload["account_version"]),
        PreviewFingerprint(str(payload["correction_identity"])),
        int(payload["ledger_entry_count"]),
        int(payload["allocation_count"]),
        tuple(str(item) for item in payload["affected_obligations"]),
    )
    return StoredClientRefundReversalReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


def _child_key(request, purpose, ordinal):
    value = f"{request.idempotency_key.value}:{purpose}:{ordinal}"
    return f"client-correction:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def _integer_money(value):
    amount = Decimal(str(value))
    if amount <= 0 or amount != amount.to_integral_value():
        raise ValueError("bank_fact_not_eligible")
    return MoneyNTD(int(amount))


def _is_positive_integer_money(value):
    try:
        _integer_money(value)
        return True
    except (InvalidOperation, ValueError, TypeError):
        return False


def _is_zero_or_none(value):
    try:
        return value is None or Decimal(str(value)) == 0
    except (InvalidOperation, ValueError, TypeError):
        return False


def _is_twd(value):
    return value is None or str(value).upper() in {"TWD", "NTD"}


def _json_object(value) -> Mapping[str, object]:
    parsed = json.loads(value) if isinstance(value, str) else value
    return parsed if isinstance(parsed, Mapping) else {}


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _positive_row_id(value):
    try:
        row_id = int(value)
    except (TypeError, ValueError):
        return -1
    return row_id if row_id > 0 else -1


def _date_text(value):
    return value.isoformat() if isinstance(value, date) else "0001-01-01"


def _placeholders(values):
    return ",".join("%s" for _ in values) if values else "NULL"


_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,result_snapshot "
    "FROM client_refund_reversal_apply_receipts "
    "WHERE idempotency_key=%s FOR UPDATE"
)
_LEDGER_INSERT_SQL = (
    "INSERT INTO client_ledger_entries "
    "(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
    "reconciliation_reference,reversal_of_entry_id,idempotency_key,actor,reason) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_OVER_REFUND_RECOVERY_INSERT_SQL = (
    "INSERT INTO client_over_refund_recoveries "
    "(recovery_identity,case_no,finance_import_row_id,refund_ledger_entry_id,"
    "refund_obligation_identity,amount_due_ntd,status,idempotency_key,actor,reason,projection_version) "
    "VALUES (%s,%s,%s,%s,%s,%s,'open',%s,%s,%s,%s)"
)
_OVER_REFUND_RECOVERY_EVENT_INSERT_SQL = (
    "INSERT INTO client_over_refund_recovery_events "
    "(recovery_identity,event_type,finance_import_row_id,receipt_ledger_entry_id,"
    "before_amount_ntd,after_amount_ntd,idempotency_key,actor,reason) "
    "VALUES (%s,'established',NULL,NULL,0,%s,%s,%s,%s)"
)
_ALLOCATION_INSERT_SQL = (
    "INSERT INTO client_ledger_obligation_allocations "
    "(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
    "VALUES (%s,%s,%s,%s)"
)
_OUTBOX_INSERT_SQL = (
    "INSERT INTO client_finance_outbox "
    "(case_no,intent_type,intent_key,payload_snapshot) "
    "VALUES (%s,'projection_refresh',%s,%s)"
)
_UNDERPAYMENT_SOURCE_INSERT_SQL = "INSERT INTO client_refund_underpayment_sources (underpayment_identity,case_no,bank_total_ntd,remaining_after_ntd,resulting_account_version,idempotency_key,actor,reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
_UNDERPAYMENT_SOURCE_ROW_INSERT_SQL = "INSERT INTO client_refund_underpayment_source_bank_rows (underpayment_identity,finance_import_row_id,ordinal) VALUES (%s,%s,%s)"
_UNDERPAYMENT_SOURCE_OBLIGATION_INSERT_SQL = "INSERT INTO client_refund_underpayment_source_obligations (underpayment_identity,refund_obligation_identity,remaining_after_ntd) VALUES (%s,%s,%s)"
_RECEIPT_INSERT_SQL = (
    "INSERT INTO client_refund_reversal_apply_receipts "
    "(idempotency_key,correction_type,command_fingerprint,preview_fingerprint,"
    "case_no,resulting_account_version,result_snapshot) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s)"
)

__all__ = [
    "ClientRefundReversalMySqlUnitOfWork",
    "MySqlClientRefundReversalRepository",
]
