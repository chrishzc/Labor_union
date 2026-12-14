"""
File: staff_payout_repository.py
Description: 讀取 MySQL Staff Payables 根事實並原子保存 payout、recovery、receipt 與 outbox。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import unicodedata
import re
from typing import Any, Iterator, Literal, Mapping, Sequence, cast

from pymysql.cursors import DictCursor
from pymysql.err import IntegrityError, OperationalError
from domains.finance_import.transaction_classifier import extract_name_from_row_text

from domains.staff_payables.reconciliation import (
    BankTransactionDirection,
    OutgoingBankFact,
    StaffPayableFacts,
    StaffPayableStatus,
    StaffPayoutCandidate,
    StaffPayoutDifferenceMode,
    StaffPayoutEvent,
    StaffPayoutEventType,
    StaffPayoutReopenFact,
    StaffPrimaryBankAccount,
)
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount, effective_staff_obligation_balance,
    selectable_staff_obligation, staff_obligation_funding_not_held,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.case_accounting_query import StaffFundingPortion
from subsystems.staff_payables.payout_reconciliation import (
    StaffPayoutApplyRequest,
    StaffPayoutReceipt,
    StaffPayoutReconciliationFacts,
    StaffPayoutRepositoryUnavailable,
    StaffPayoutSelection,
    StaffSubsidyConfirmation,
    StaffSubsidySplit,
    StaffSubsidySplitAmountConflict,
    StoredStaffPayoutReceipt,
)

_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213, 3572})
_PAYOUT_CLASSIFICATIONS = frozenset(
    {"staff_payout", "staff_salary", "staff_legacy_subsidy"}
)
_SINOPAC_PAYOUT_FORMATS = frozenset({"sinopac", "legacy"})
_SUBSIDY_PAYOUT_FORMATS = _SINOPAC_PAYOUT_FORMATS | {"taishin"}
_RETURN_CLASSIFICATIONS = frozenset({"staff_payout_return", "staff_salary_return", "non_business_review"})
_RETURN_IDENTITY = re.compile(r"^return:row:(\d+):source:(\d+)$")
_REVERSAL_IDENTITY = re.compile(
    r"^reversal:source:(\d+):on:(\d{4}-\d{2}-\d{2})$"
)
_JAVASCRIPT_SAFE_VERSION_HEX_DIGITS = 13


@dataclass(frozen=True, slots=True)
class _EventPersistenceMetadata:
    occurred_on: date
    bank_account_identity_hash: str
    finance_import_row_id: int | None
    reversal_of_event_id: int | None


@dataclass(frozen=True, slots=True)
class _ReopenReference:
    event_type: StaffPayoutEventType
    source_event_id: int
    finance_import_row_id: int | None
    occurred_on: date | None


class StaffPayoutMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            _raise_if_transient(error)
            raise

    def commit(self) -> None:
        try:
            super().commit()
        except OperationalError as error:
            _raise_if_transient(error)
            raise


class MySqlStaffPayoutRepository:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._request: StaffPayoutApplyRequest | None = None
        self._event_metadata: dict[str, _EventPersistenceMetadata] = {}
        self._event_ids: dict[str, int] = {}
        self._reopen_coverage_cases: tuple[str, ...] = ()

    def bind_apply_request(self, request: StaffPayoutApplyRequest) -> None:
        self._request = request

    def clear_apply_request(self) -> None:
        self._request = None
        self._event_metadata.clear()
        self._event_ids.clear()
        self._reopen_coverage_cases = ()

    def save_subsidy_split(self, split):
        request = self._require_request()
        from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
        from infrastructure.mysql.payroll_installments import establish_confirmed_subsidy_installments
        with _mysql_cursor(self._connection) as cursor:
            if split.establish_installments:
                establish_confirmed_subsidy_installments(cursor, split.obligation_identity, split.installments)
        if not split.plan_already_split:
            with _mysql_cursor(self._connection) as cursor:
                cursor.execute('SELECT format_id FROM finance_import_rows WHERE id=%s',
                    (int(request.selection.bank_fact_identities[0]),))
                bank = cursor.fetchone()
            if bank and bank['format_id'] in _SINOPAC_PAYOUT_FORMATS:
                MySqlAccountingWorkspaceState(self._connection).append_subsidy_plan(
                    split.case_no, split.plan_version + 1, 'split', request.actor.actor_id,
                    request.idempotency_key.value)
            elif bank and bank['format_id'] == 'taishin' and split.confirm_plan:
                # Combined selection is an operator confirmation, not inference on import.
                operation_key = 'taishin-combined:' + hashlib.sha256(
                    f'{request.idempotency_key.value}:{split.case_no}'.encode(),
                ).hexdigest()
                MySqlAccountingWorkspaceState(self._connection).append_subsidy_plan(
                    split.case_no, split.plan_version + 1, 'split', request.actor.actor_id, operation_key,
                )

    def save_subsidy_confirmation(self, confirmation: StaffSubsidyConfirmation) -> None:
        from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
        from infrastructure.mysql.subsidy_confirmation_repository import persist_confirmed_refund

        request = self._require_request()
        if not confirmation.already_confirmed:
            MySqlAccountingWorkspaceState(self._connection).append_subsidy_plan(
                confirmation.case_no, confirmation.plan_version + 1, confirmation.scheme,
                request.actor.actor_id, request.idempotency_key.value,
            )
        if confirmation.refund_plan is not None:
            persist_confirmed_refund(
                self._connection, confirmation.case_no, confirmation.refund_plan,
                request.actor, request.idempotency_key, request.correlation_id,
                request.selection.bank_fact_identities[0],
            )

    def load(self, selection, *, for_update):
        with _mysql_cursor(self._connection) as cursor:
            return self._load_facts(cursor, selection, for_update)

    def find_receipt(self, key):
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def append_events(self, candidate) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            for ordinal, event in enumerate(_candidate_events(candidate), start=1):
                metadata = self._metadata_for_event(event)
                event_id = _insert_event(cursor, request, event, metadata, ordinal)
                self._event_ids[event.identity] = event_id

    def append_obligation_links(self, candidate) -> None:
        with _mysql_cursor(self._connection) as cursor:
            ordinals: dict[str, int] = {}
            for link in candidate.obligation_links:
                ordinal = ordinals.get(link.event_identity, 0) + 1
                ordinals[link.event_identity] = ordinal
                _insert_link(cursor, self._event_ids, link, ordinal)

    def append_overpayment_recovery(self, candidate) -> None:
        if not isinstance(candidate, StaffPayoutCandidate) or candidate.recovery is None:
            return
        recovery = candidate.recovery
        source_bank_fact_identities = _canonical_recovery_source_bank_fact_identities(
            recovery.source_bank_fact_identities
        )
        source_event_ids = tuple(
            self._event_ids[event.identity]
            for event in candidate.events
        )
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _RECOVERY_INSERT_SQL,
                (
                    recovery.identity,
                    recovery.staff_id,
                    recovery.original_amount.amount,
                    recovery.original_amount.amount,
                    _canonical_json(source_bank_fact_identities),
                    _canonical_json(source_event_ids),
                    _canonical_json(recovery.source_obligation_identities),
                    self._require_request().actor.actor_id,
                    self._require_request().reason,
                ),
            )

    def update_payable_projection(
        self,
        selection,
        resulting_version,
        resulting_status,
    ) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            rows = _projection_rows(cursor, selection.obligation_identities)
            _validate_projection_rows(rows, resulting_status, request.selection.difference_mode)
            for row in rows:
                _upsert_projection(cursor, row, resulting_version)
            _advance_account_version(cursor, request, resulting_version)

    def append_outbox(self, candidate) -> None:
        request = self._require_request()
        difference_identity = self._persist_difference_source(candidate, request)
        payload = _outbox_payload(candidate, request, difference_identity)
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _OUTBOX_INSERT_SQL,
                (
                    candidate.staff_id,
                    _outbox_intent_key(request.idempotency_key),
                    "payable_projection_refresh",
                    _canonical_json(payload),
                ),
            )

    def _persist_difference_source(self, candidate, request) -> str | None:
        if request.selection.difference_mode is None:
            return None
        if not isinstance(candidate, StaffPayoutCandidate):
            raise RuntimeError("staff_payout_difference_candidate_missing")
        identity = _payout_difference_identity(request.idempotency_key)
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                "INSERT INTO staff_payout_difference_sources (payout_difference_identity,staff_id,difference_mode,bank_total_ntd,obligation_total_ntd,recovery_identity,resulting_staff_payables_version,source_bank_facts_version,idempotency_key,actor,reason,correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (identity, candidate.staff_id, request.selection.difference_mode.value,
                 candidate.bank_total.amount, candidate.obligation_total.amount,
                 None if candidate.recovery is None else candidate.recovery.identity,
                 request.expected_staff_payables_version.value + 1,
                 request.expected_bank_facts_version.value, request.idempotency_key.value,
                 request.actor.actor_id, request.reason, request.correlation_id.value),
            )
            for ordinal, identity_value in enumerate(request.selection.bank_fact_identities, start=1):
                cursor.execute("INSERT INTO staff_payout_difference_source_bank_rows (payout_difference_identity,finance_import_row_id,ordinal) VALUES (%s,%s,%s)", (identity, int(identity_value), ordinal))
            for ordinal, obligation_identity in enumerate(request.selection.obligation_identities, start=1):
                cursor.execute("INSERT INTO staff_payout_difference_source_obligations (payout_difference_identity,obligation_identity,ordinal) VALUES (%s,%s,%s)", (identity, obligation_identity, ordinal))
        return identity

    def save_receipt(self, key, stored_receipt) -> None:
        receipt = stored_receipt.receipt
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _RECEIPT_INSERT_SQL,
                (
                    key.value,
                    stored_receipt.command_fingerprint.value,
                    receipt.preview_fingerprint.value,
                    receipt.staff_id,
                    _canonical_json(_receipt_payload(receipt)),
                ),
            )

        request = self._require_request()
        if receipt.event_type is StaffPayoutEventType.PAYOUT and len(request.selection.bank_fact_identities) == 1:
            row_id = int(request.selection.bank_fact_identities[0])
            with _mysql_cursor(self._connection) as raw_cursor:
                cursor = cast(DictCursor, raw_cursor)
                cursor.execute(
                    "SELECT DISTINCT o.case_no FROM staff_payout_events e "
                    "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
                    "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                    "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
                    "WHERE e.finance_import_row_id=%s AND b.format_id='taishin' AND b.direction='outgoing' AND COALESCE(b.summary,'')<>'人工補登'",
                    (row_id,),
                )
                cases = tuple(cursor.fetchall())
            if cases:
                from infrastructure.mysql.client_subsidy_obligation_writer import (
                    SubsidyCoverageLockContention, attempt_subsidy_coverage,
                )
                for case in sorted(cases, key=lambda item: item['case_no']):
                    try:
                        attempt_subsidy_coverage(
                            self._connection, case_no=case['case_no'], actor=request.actor.actor_id,
                            reason=request.reason,
                        )
                    except SubsidyCoverageLockContention as error:
                        raise StaffPayoutRepositoryUnavailable(
                            "subsidy coverage lock contention requires exact retry"
                        ) from error
        if receipt.event_type in {StaffPayoutEventType.REVERSAL, StaffPayoutEventType.RETURN}:
            self._reverse_subsidy_coverage_for_reopen(request)

    def _reverse_subsidy_coverage_for_reopen(self, request: StaffPayoutApplyRequest) -> None:
        reference = _parse_reopen_reference(request.selection)
        if reference.source_event_id <= 0:
            return
        new_event_id = self._event_ids.get(request.selection.reopen_fact_identity or "")
        source_event_identity = (
            f"staff-payout-event:{new_event_id}" if new_event_id else request.selection.reopen_fact_identity
        )
        if not source_event_identity:
            return
        with _mysql_cursor(self._connection) as raw_cursor:
            cursor = cast(DictCursor, raw_cursor)
            cursor.execute(
                "SELECT links.id AS allocation_id,obligations.case_no "
                "FROM staff_payout_obligation_links links "
                "JOIN staff_obligations obligations ON obligations.obligation_identity=links.obligation_identity "
                "JOIN staff_payout_events events ON events.id=links.payout_event_id "
                "JOIN finance_import_rows bank ON bank.id=events.finance_import_row_id "
                "WHERE links.payout_event_id=%s AND events.event_type='payout' "
                "AND bank.format_id='taishin' AND bank.direction='outgoing' "
                "ORDER BY obligations.case_no,links.id FOR UPDATE",
                (reference.source_event_id,),
            )
            rows = tuple(cursor.fetchall())
            targets: list[tuple[str, int]] = []
            for row in rows:
                case_no = str(row["case_no"])
                if case_no not in self._reopen_coverage_cases:
                    raise StaffPayoutRepositoryUnavailable(
                        "staff payout coverage lock order unavailable"
                    )
                cursor.execute(
                    "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                    (case_no,),
                )
                if cursor.fetchone() is not None:
                    targets.append((case_no, int(row["allocation_id"])))
        if not targets:
            return
        from infrastructure.mysql.client_subsidy_obligation_writer import reverse_subsidy_coverage_for_source

        for case_no, allocation_id in targets:
            reverse_subsidy_coverage_for_source(
                self._connection, case_no=case_no, source_kind="staff_allocation",
                source_id=allocation_id, source_event_identity=source_event_identity,
                actor=request.actor.actor_id,
                reason=request.reason or "Original staff payout reversed",
            )

    def query_staff_payables(self, staff_id: int) -> dict[str, object]:
        with _mysql_cursor(self._connection) as cursor:
            account_version = _read_account_version(cursor, staff_id, lock=False)
            obligations = _query_obligation_rows(cursor, staff_id)
            events = _query_event_rows(cursor, staff_id)
        return {
            "staff_id": staff_id,
            "staff_payables_version": account_version,
            "obligations": obligations,
            "events": events,
        }

    def query_payout_difference_source(self, identity: str) -> dict[str, object]:
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute("SELECT payout_difference_identity,staff_id,difference_mode,bank_total_ntd,obligation_total_ntd,recovery_identity,resulting_staff_payables_version,source_bank_facts_version FROM staff_payout_difference_sources WHERE payout_difference_identity=%s", (identity,))
            source = cursor.fetchone()
            if source is None:
                raise ValueError("staff_payout_difference_source_not_found")
            cursor.execute("SELECT finance_import_row_id FROM staff_payout_difference_source_bank_rows WHERE payout_difference_identity=%s ORDER BY ordinal", (identity,))
            bank_rows = [int(row["finance_import_row_id"]) for row in cursor.fetchall()]
            cursor.execute("SELECT obligation_identity FROM staff_payout_difference_source_obligations WHERE payout_difference_identity=%s ORDER BY ordinal", (identity,))
            obligations = [str(row["obligation_identity"]) for row in cursor.fetchall()]
        return {**source, "finance_import_row_ids": bank_rows, "obligation_identities": obligations}

    # Kept cohesive so every Apply follows one visible, stable MySQL lock order.
    def _load_facts(self, cursor, selection, for_update):
        obligation_rows = _load_obligation_rows(
            cursor,
            selection.obligation_identities,
            lock=False,
        )
        staff_id = _intended_staff_id(obligation_rows)
        bank_ids = selection.bank_fact_identities if selection.event_type is StaffPayoutEventType.PAYOUT else ()
        taishin = False
        if len(bank_ids) == 1:
            cursor.execute('SELECT format_id FROM finance_import_rows WHERE id=%s', (int(bank_ids[0]),))
            source = cursor.fetchone()
            taishin = bool(source and source['format_id'] == 'taishin')
        explicit_scheme = getattr(selection, 'confirm_subsidy_scheme', None)
        confirms_scheme = selection.confirm_subsidy_split or explicit_scheme is not None
        if confirms_scheme and len(obligation_rows) != 1:
            raise ValueError('staff_payout_subsidy_scheme_selection_invalid' if explicit_scheme
                             else 'staff_subsidy_split_selection_invalid')
        if taishin and len({row.get('staff_id', staff_id) for row in obligation_rows}) > 1:
            raise ValueError('cross_staff_allocation_forbidden')
        if for_update and (confirms_scheme or taishin):
            for case_no in sorted({row['case_no'] for row in obligation_rows}):
                for table in ('orders', 'client_finance_accounts', 'payroll_case_accounts',
                              'government_subsidy_amount_controls'):
                    cursor.execute(f'SELECT case_no FROM {table} WHERE case_no=%s FOR UPDATE', (case_no,))
                    cursor.fetchall()
        taishin_reopen_cases = (
            _formal_taishin_reopen_cases(cursor, selection)
            if for_update and selection.event_type is not StaffPayoutEventType.PAYOUT
            else ()
        )
        if taishin_reopen_cases:
            for case_no in taishin_reopen_cases:
                cursor.execute('SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE', (case_no,))
                cursor.fetchall()
            for case_no in taishin_reopen_cases:
                cursor.execute('SELECT case_no FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (case_no,))
                cursor.fetchone()
            self._reopen_coverage_cases = taishin_reopen_cases
        account_version = (
            _load_account_version(cursor, staff_id, lock=for_update, nowait=bool(taishin_reopen_cases))
            if obligation_rows
            else 0
        )
        if taishin_reopen_cases:
            # Taishin reopen already holds Orders/Client; do not wait behind Staff-first batch locks.
            obligation_rows = _load_obligation_rows(
                cursor,
                selection.obligation_identities,
                lock=True,
                nowait=True,
            )
            bank_rows = _load_selected_bank_rows(cursor, selection, for_update)
        else:
            bank_rows = _load_selected_bank_rows(cursor, selection, for_update)
            if for_update:
                obligation_rows = _load_obligation_rows(
                    cursor,
                    selection.obligation_identities,
                    lock=True,
                )
        return self._assemble_facts(
            cursor,
            selection,
            staff_id,
            account_version,
            bank_rows,
            obligation_rows,
            for_update,
        )

    # Kept cohesive so versions and typed facts come from the same locked snapshot.
    def _assemble_facts(
        self,
        cursor,
        selection,
        staff_id,
        account_version,
        bank_rows,
        obligation_rows,
        lock,
    ):
        is_taishin = selection.event_type is StaffPayoutEventType.PAYOUT and any(
            row.get('format_id') == 'taishin' for row in bank_rows
        )
        if is_taishin and (len(bank_rows) != 1
                           or (len(obligation_rows) > 1 and selection.difference_mode is not None)):
            raise ValueError('staff_subsidy_split_selection_invalid')
        if is_taishin and len({row.get('staff_id', staff_id) for row in obligation_rows}) > 1:
            raise ValueError('cross_staff_allocation_forbidden')
        taishin_combined = is_taishin and len({row['case_no'] for row in obligation_rows}) > 1
        if selection.confirm_taishin_combined and not (
            taishin_combined and bank_rows[0].get('direction') == 'outgoing'
        ):
            raise ValueError('staff_subsidy_split_selection_invalid')
        if selection.event_type is StaffPayoutEventType.PAYOUT:
            if any(row.get("root_obligation_open") == 0 for row in obligation_rows):
                raise ValueError("staff_obligation_root_settled")
            if selection.confirm_subsidy_scheme is not None and any(
                row.get("format_id") not in _SINOPAC_PAYOUT_FORMATS or row.get("direction") != "outgoing"
                for row in bank_rows
            ):
                raise ValueError("staff_payout_subsidy_scheme_bank_source_unconfirmed")
            if any(row.get("funding_not_held") == 0 for row in obligation_rows):
                raise ValueError("staff_installment_funding_unconfirmed")
            for row in bank_rows:
                if row.get("transaction_date") is None:
                    raise ValueError("bank_transaction_date_missing")
                if not _is_twd(row.get("currency")):
                    raise ValueError("bank_currency_not_twd")
            from infrastructure.mysql.manual_supplement_evidence import manual_source_matches
            cases = {row.get("case_no") for row in obligation_rows}
            if any(row.get("manually_paired") and row.get("format_id") in _SINOPAC_PAYOUT_FORMATS for row in bank_rows):
                from infrastructure.mysql.finance_import_repository import paired_bank_case
                for row in bank_rows:
                    if row.get("manually_paired") and row.get("format_id") in _SINOPAC_PAYOUT_FORMATS:
                        paired = paired_bank_case(cursor, row["id"])
                        if paired is None or cases != {paired[0]} or paired[1] != f"staff:{staff_id}":
                            raise ValueError("bank_case_pairing_unavailable")
            bank_rows = tuple({**row, "manual_confirmed_staff_id": staff_id}
                if len(cases) == 1 and None not in cases and manual_source_matches(cursor, row, case_no=next(iter(cases)),
                    direction="staff_salary", obligations=selection.obligation_identities) else row
                for row in bank_rows)
            if any(row.get('format_id') == 'taishin' and row.get('manual_confirmed_staff_id') is None
                   for row in bank_rows):
                from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
                state = MySqlAccountingWorkspaceState(self._connection)
                if any(state.arrangement(case_no, for_update=lock).direct_confirmed for case_no in cases):
                    raise ValueError('subsidy_direct_arrangement_active')
            bank_rows = _verify_sinopac_payout_targets(cursor, bank_rows, staff_id=staff_id, expected_cases=cases)
            bank_rows = _verify_taishin_memo_recipients(cursor, bank_rows, lock, expected_cases=cases)
        bank_accounts = _load_bank_accounts(cursor, bank_rows, lock)
        events = _load_obligation_events(
            cursor,
            selection.obligation_identities,
            lock,
        )
        obligations = _obligation_facts(obligation_rows, events)
        explicit_scheme = getattr(selection, 'confirm_subsidy_scheme', None)
        subsidy_confirmation = (
            self._prepare_subsidy_confirmation(explicit_scheme, bank_rows, obligation_rows, lock=lock)
            if explicit_scheme is not None else None
        )
        if selection.event_type is StaffPayoutEventType.PAYOUT:
            unchecked_schemes = {
                row["case_no"]: row["subsidy_plan_scheme"] for row in obligation_rows
                if "subsidy_plan_scheme" in row and row["subsidy_plan_scheme"] != "split"
            }
            if is_taishin and bank_rows[0].get('manual_confirmed_staff_id') is None:
                if any(scheme in ('advance', 'direct') for scheme in unchecked_schemes.values()):
                    raise ValueError('staff_subsidy_split_plan_conflict')
            if unchecked_schemes:
                from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

                sinopac_full = (
                    not getattr(selection, "confirm_subsidy_split", False)
                    and _sinopac_full_settlement_allowed(cursor, bank_rows, obligation_rows, obligations)
                )
                for case_no, scheme in sorted(unchecked_schemes.items()):
                    terms = query_case_payment_terms(self._connection, case_no)
                    if terms.full_subsidy_eligibility is True or (terms.funding and terms.funding.full_subsidy):
                        if scheme == "direct" or explicit_scheme == "direct":
                            raise ValueError("subsidy_direct_arrangement_active")
                        if scheme is None and (sinopac_full or selection.confirm_taishin_combined):
                            continue
                        raise ValueError("full_subsidy_scheme_required")
        subsidy_splits: list[StaffSubsidySplit] = []
        if selection.confirm_subsidy_split:
            split = self._prepare_subsidy_split(cursor, bank_rows, obligation_rows, obligations, lock)
            remaining = split.subsidy_remaining_ntd if is_taishin else split.client_remaining_ntd
            obligations = (replace(obligations[0], installment_limit=MoneyNTD(remaining)),)
            subsidy_splits.append(split)
        elif is_taishin and bank_rows[0].get('manual_confirmed_staff_id') is None:
            obligations, subsidy_splits = self._taishin_subsidy_limits(
                cursor, bank_rows, obligation_rows, obligations, lock, confirm_combined=selection.confirm_taishin_combined,
            )
        elif selection.event_type is StaffPayoutEventType.PAYOUT and bank_rows:
            sinopac_full = _sinopac_full_settlement_allowed(cursor, bank_rows, obligation_rows, obligations)
            sinopac_partial = (
                selection.difference_mode is StaffPayoutDifferenceMode.UNDERPAYMENT
                and explicit_scheme is None
                and any(row.get("requires_funding_split") and not row.get("has_installments")
                        for row in obligation_rows)
                and _sinopac_unsplit_underpayment_allowed(
                    self._connection, cursor, bank_rows, obligation_rows, obligations, lock=lock,
                )
            )
            limits = {}
            for row in obligation_rows:
                if not row.get("has_installments"):
                    if row.get('requires_funding_split') and not (sinopac_full or sinopac_partial):
                        raise ValueError('staff_installment_funding_unconfirmed')
                    continue
                formats = {source['format_id'] for source in bank_rows}
                if len(formats) != 1 or not formats <= _SUBSIDY_PAYOUT_FORMATS:
                    raise ValueError('staff_installment_funding_ambiguous')
                funding = 'client' if formats <= _SINOPAC_PAYOUT_FORMATS else 'subsidy'
                payable = next(item for item in obligations if item.obligation_identity == row['obligation_identity'])
                limits[payable.obligation_identity] = _remaining_funding_amount(cursor, payable, funding, lock)
            if limits:
                obligations = tuple(replace(item, installment_limit=MoneyNTD(limits[item.obligation_identity]))
                    if item.obligation_identity in limits else item for item in obligations)
        blockers = _load_blocking_anomalies(cursor, bank_rows)
        bank_facts = (
            self._outgoing_bank_facts(bank_rows, staff_id, blockers)
            if selection.event_type is StaffPayoutEventType.PAYOUT
            else ()
        )
        reopen_fact = self._reopen_fact(
            cursor,
            selection,
            bank_rows,
            obligations,
            bank_accounts,
            _global_blockers(blockers),
            lock,
        )
        return StaffPayoutReconciliationFacts(
            account_version,
            _bank_facts_version(bank_rows, reopen_fact),
            bank_facts,
            bank_accounts,
            obligations,
            reopen_fact,
            _global_blockers(blockers),
            tuple(subsidy_splits),
            subsidy_confirmation,
        )

    def _prepare_subsidy_confirmation(
        self, scheme: Literal['advance', 'direct'], bank_rows, obligation_rows, *, lock: bool,
    ) -> StaffSubsidyConfirmation:
        from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
        from infrastructure.mysql.subsidy_confirmation_repository import preview_manual_subsidy_plan

        if len(bank_rows) != 1 or len(obligation_rows) != 1 or not obligation_rows[0].get('case_no'):
            raise ValueError('staff_payout_subsidy_scheme_selection_invalid')

        case_no = str(obligation_rows[0]['case_no'])
        state = MySqlAccountingWorkspaceState(self._connection)
        plan = state.subsidy_plan(case_no, for_update=lock)
        if plan.selected_scheme not in (None, scheme):
            raise ValueError('staff_payout_subsidy_scheme_conflict')
        if state.arrangement(case_no, for_update=lock).direct_confirmed and scheme != 'direct':
            raise ValueError('subsidy_direct_arrangement_active')

        preview = preview_manual_subsidy_plan(self._connection, case_no, scheme, plan.version, for_update=lock)
        if preview.blocker:
            raise ValueError(preview.blocker)
        reason = preview.manual_adjustment_reminder
        if reason is None and preview.confirmation_only:
            reason = '服務尚未正式結束，本次只確認補助方案。'
        return StaffSubsidyConfirmation(
            case_no, scheme, plan.version, preview.fingerprint, preview.subsidy_ntd,
            preview.confirmation_only, plan.selected_scheme == scheme,
            preview.refund_plan if scheme == 'advance' else None, reason,
        )

    def _taishin_subsidy_limits(self, cursor, bank_rows, obligation_rows, obligations, lock, *, confirm_combined):
        limits: dict[str, int] = {}
        splits: list[StaffSubsidySplit] = []
        by_identity = {item.obligation_identity: item for item in obligations}
        combined = len({row['case_no'] for row in obligation_rows}) > 1
        for row in sorted(obligation_rows, key=lambda item: (item['case_no'], item['obligation_identity'])):
            identity = row['obligation_identity']
            payable = by_identity[identity]
            if row.get('has_installments') and (
                len(obligation_rows) > 1 or _has_approved_attribution_funding(cursor, row['case_no'], identity)
            ):
                _verify_no_customer_subsidy_refund(cursor, row['case_no'])
                if combined:
                    self._verify_subsidy_handoff(row['case_no'], bank_candidate=True)
                remaining = _remaining_funding_amount(cursor, payable, 'subsidy', lock)
            else:
                if combined and not confirm_combined:
                    raise ValueError('staff_installment_funding_unconfirmed')
                split = self._prepare_subsidy_split(cursor, bank_rows, (row,), (payable,), lock, combined=confirm_combined)
                splits.append(split)
                remaining = split.subsidy_remaining_ntd
            if remaining <= 0:
                raise ValueError('staff_obligation_not_exactly_settled')
            limits[identity] = remaining
        return tuple(replace(item, installment_limit=MoneyNTD(limits[item.obligation_identity]))
                     for item in obligations), splits

    def _verify_subsidy_handoff(self, case_no: str, *, bank_candidate: bool) -> None:
        from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff
        handoff = query_subsidy_payable_handoff(
            self._connection, case_no, proposed_scheme='split', bank_candidate=bank_candidate,
        )
        if handoff.staff_subsidy_reason:
            raise ValueError(handoff.staff_subsidy_reason)

    def _prepare_subsidy_split(self, cursor, bank_rows, obligation_rows, obligations, lock, *, combined=False):
        from domains.payroll.installments import confirmed_subsidy_installments, PayrollInstallment
        from domains.staff_payables.reconciliation import project_staff_payable
        from infrastructure.mysql.accounting_workspace_repository import (
            build_accounting_workspace, MySqlAccountingWorkspaceState, proven_split_customer_self_pay_ntd,
        )
        from infrastructure.mysql.payroll_installments import query_subsidy_completion_date
        from subsystems.staff_payables.payout_reconciliation import StaffSubsidySplit
        if len(obligation_rows) != 1 or len(bank_rows) != 1:
            raise ValueError('staff_subsidy_split_selection_invalid')
        if (bank_rows[0].get('format_id') not in _SUBSIDY_PAYOUT_FORMATS
                or bank_rows[0].get('direction') != 'outgoing'):
            raise ValueError('staff_subsidy_split_bank_source_unconfirmed')
        root, payable = obligation_rows[0], obligations[0]
        case_no = root['case_no']
        plan = MySqlAccountingWorkspaceState(self._connection).subsidy_plan(case_no)
        if plan.selected_scheme not in (None, 'split'):
            raise ValueError('staff_subsidy_split_plan_conflict')
        case = build_accounting_workspace(self._connection).query(case_no)
        if bank_rows[0]['format_id'] == 'taishin':
            confirms_new_plan = combined and plan.selected_scheme is None
            if confirms_new_plan:
                from infrastructure.mysql.accounting_freeze import is_subsidy_plan_accounting_frozen

                if is_subsidy_plan_accounting_frozen(cursor, case_no, lock=lock):
                    raise ValueError('staff_installment_funding_unconfirmed')
            self._verify_subsidy_handoff(case_no, bank_candidate=not confirms_new_plan)
        total, subsidy = case.staff_receivable_ntd, case.subsidy_ntd
        if subsidy is None:
            raise ValueError('staff_subsidy_split_amount_missing')
        if total is None or total != payable.amount_due.amount:
            raise StaffSubsidySplitAmountConflict('staff_subsidy_split_total_mismatch')
        valid_subsidy = 0 <= subsidy <= total if bank_rows[0]['format_id'] == 'taishin' else 0 <= subsidy < total
        if not valid_subsidy:
            raise StaffSubsidySplitAmountConflict('staff_subsidy_split_subsidy_out_of_range')
        if case.scheme_conflict:
            raise StaffSubsidySplitAmountConflict('staff_subsidy_split_scheme_evidence_conflict')
        if bank_rows[0]['format_id'] in _SINOPAC_PAYOUT_FORMATS and (
            case.customer_paid_ntd is not None and case.customer_paid_ntd > total - subsidy
        ):
            corrected_cash = (proven_split_customer_self_pay_ntd(self._connection, case)
                              if plan.selected_scheme == 'split' else None)
            if corrected_cash is None or corrected_cash > total - subsidy:
                raise StaffSubsidySplitAmountConflict('staff_subsidy_split_customer_self_pay_exceeded')
        _verify_no_customer_subsidy_refund(cursor, case_no)
        existing = query_staff_funding_portions(cursor, root['obligation_identity'], lock=lock,
            settled_total=project_staff_payable(payable).net_paid.amount, amount_total=total)
        if existing:
            if any(p.remaining_ntd is None for p in existing) or sum(p.amount_ntd for p in existing if p.funding_kind == 'subsidy') != subsidy:
                raise ValueError('staff_installment_funding_unconfirmed')
            installments = tuple(PayrollInstallment(p.funding_kind, p.amount_ntd, p.due_date) for p in existing)
            remaining = {p.funding_kind: p.remaining_ntd for p in existing}
        else:
            completed_on = query_subsidy_completion_date(cursor, case_no)
            if completed_on is None:
                raise ValueError('staff_subsidy_split_service_end_missing')
            installments = confirmed_subsidy_installments(total, subsidy, root.get('due_date'), completed_on)
            paid, unconfirmed = _funding_settlements(cursor, root['obligation_identity'])
            if unconfirmed or sum(paid.values()) != project_staff_payable(payable).net_paid.amount:
                raise ValueError('staff_installment_funding_unconfirmed')
            if any(paid[p.funding_kind] > p.amount or paid[p.funding_kind] < 0 for p in installments):
                raise StaffSubsidySplitAmountConflict('staff_subsidy_split_prior_allocation_mismatch')
            remaining = {p.funding_kind: p.amount - paid[p.funding_kind] for p in installments}
        actual = next(item.actual_ntd for item in case.staff_items if item.identity == root['obligation_identity'])
        if actual != project_staff_payable(payable).net_paid.amount:
            raise ValueError('staff_installment_funding_unconfirmed')
        return StaffSubsidySplit(case_no, root['obligation_identity'], plan.version, plan.selected_scheme == 'split',
            total, subsidy, remaining.get('client', 0), remaining.get('subsidy', 0), not existing, installments,
            confirm_plan=combined and not existing and plan.selected_scheme is None)

    def _outgoing_bank_facts(self, bank_rows, staff_id, blockers):
        facts = tuple(
            _outgoing_bank_fact(row, staff_id, blockers.get(int(row["id"]), ()))
            for row in bank_rows
        )
        for fact, row in zip(facts, bank_rows, strict=True):
            self._event_metadata[fact.identity] = _bank_event_metadata(row)
        return facts

    # Kept cohesive so source validation and persisted event metadata cannot drift.
    def _reopen_fact(
        self,
        cursor,
        selection,
        bank_rows,
        obligations,
        bank_accounts,
        blockers,
        lock,
    ):
        if selection.event_type is StaffPayoutEventType.PAYOUT:
            return None
        reference = _parse_reopen_reference(selection)
        source, links = _load_source_payout(cursor, reference, lock)
        reopen = _build_reopen_fact(
            selection,
            reference,
            source,
            links,
            bank_rows,
            obligations,
            bank_accounts,
            blockers,
        )
        self._event_metadata[reopen.identity] = _reopen_event_metadata(
            reference,
            source,
            bank_rows,
        )
        return reopen

    def _metadata_for_event(self, event):
        identity = event.finance_import_fact_identity or event.identity
        metadata = self._event_metadata.get(identity)
        if metadata is None:
            raise RuntimeError("staff payout event metadata is missing")
        return metadata

    def _require_request(self) -> StaffPayoutApplyRequest:
        if self._request is None:
            raise RuntimeError("staff payout Apply request is not bound")
        return self._request


def build_return_reopen_identity(
    finance_import_row_id: int,
    source_payout_event_id: int,
) -> str:
    return f"return:row:{finance_import_row_id}:source:{source_payout_event_id}"


def build_reversal_reopen_identity(
    source_payout_event_id: int,
    occurred_on: date,
) -> str:
    return f"reversal:source:{source_payout_event_id}:on:{occurred_on.isoformat()}"


@contextmanager
def _mysql_cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except OperationalError as error:
        _raise_if_transient(error)
        raise
    except IntegrityError as error:
        if int(error.args[0]) == 1062:
            raise StaffPayoutRepositoryUnavailable(
                "concurrent staff payout write requires exact retry"
            ) from error
        raise


def _raise_if_transient(error: OperationalError) -> None:
    mysql_code = int(error.args[0]) if error.args else 0
    if mysql_code in _RETRYABLE_MYSQL_CODES:
        raise StaffPayoutRepositoryUnavailable(
            "staff payout MySQL transaction is temporarily unavailable"
        ) from error


def _load_account_version(cursor, staff_id, *, lock, nowait=False):
    if not lock:
        return _read_account_version(cursor, staff_id, lock=False)
    if nowait:
        cursor.execute(
            "SELECT aggregate_version FROM staff_payable_accounts "
            "WHERE staff_id=%s FOR UPDATE NOWAIT",
            (staff_id,),
        )
        row = cursor.fetchone()
        if row is not None:
            return int(row["aggregate_version"])
    cursor.execute(
        "INSERT IGNORE INTO staff_payable_accounts "
        "(staff_id,aggregate_version) VALUES (%s,0)",
        (staff_id,),
    )
    return _read_account_version(cursor, staff_id, lock=True, nowait=nowait)


def _read_account_version(cursor, staff_id, *, lock, nowait=False):
    suffix = " FOR UPDATE NOWAIT" if lock and nowait else " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT aggregate_version FROM staff_payable_accounts "
        f"WHERE staff_id=%s{suffix}",
        (staff_id,),
    )
    row = cursor.fetchone()
    return 0 if row is None else int(row["aggregate_version"])


def _sinopac_full_settlement_allowed(cursor, bank_rows, obligation_rows, obligations) -> bool:
    """Allow Sinopac full payout when no installments or Taishin subsidy payouts exist."""
    return _sinopac_unsplit_settlement_allowed(cursor, bank_rows, obligation_rows, obligations)


def _sinopac_unsplit_settlement_allowed(cursor, bank_rows, obligation_rows, obligations, *, partial=False) -> bool:
    if not bank_rows or not obligation_rows:
        return False
    if any(row.get("format_id") not in _SINOPAC_PAYOUT_FORMATS for row in bank_rows):
        return False
    if any(row.get("has_installments") or row.get("funding_not_held") == 0 for row in obligation_rows):
        return False
    bank_total = 0
    for row in bank_rows:
        amount, valid = _integer_money(row.get("debit"))
        if not valid or amount.amount <= 0:
            return False
        bank_total += amount.amount
    from domains.staff_payables.reconciliation import project_staff_payable
    remaining_total = sum(project_staff_payable(item).balance.amount for item in obligations)
    if partial:
        if not 0 < bank_total < remaining_total:
            return False
    elif not 0 < bank_total <= remaining_total <= bank_total + 100:
        return False
    for row in obligation_rows:
        paid, unconfirmed = _funding_settlements(cursor, row["obligation_identity"])
        if unconfirmed or paid["subsidy"] > 0:
            return False
    return True


def _sinopac_unsplit_underpayment_allowed(
    connection, cursor, bank_rows, obligation_rows, obligations, *, lock: bool,
) -> bool:
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    if any(row.get("direction") != "outgoing" for row in bank_rows):
        return False
    if any(row.get("subsidy_plan_scheme") == "direct" or not row.get("case_no") for row in obligation_rows):
        return False
    if not _sinopac_unsplit_settlement_allowed(cursor, bank_rows, obligation_rows, obligations, partial=True):
        return False
    state = MySqlAccountingWorkspaceState(connection)
    for case_no in sorted({row["case_no"] for row in obligation_rows}):
        terms = query_case_payment_terms(connection, case_no)
        if (terms.full_subsidy_eligibility is not False
                or (terms.funding is not None and terms.funding.full_subsidy)
                or state.arrangement(case_no, for_update=lock).direct_confirmed):
            return False
    return True


def _formal_taishin_reopen_cases(cursor, selection) -> tuple[str, ...]:
    reference = _parse_reopen_reference(selection)
    if reference.source_event_id <= 0 or not selection.obligation_identities:
        return ()
    placeholders = _placeholders(selection.obligation_identities)
    cursor.execute(
        "SELECT DISTINCT obligations.case_no "
        "FROM staff_payout_events events "
        "JOIN finance_import_rows bank ON bank.id=events.finance_import_row_id "
        "JOIN staff_payout_obligation_links links ON links.payout_event_id=events.id "
        "JOIN staff_obligations obligations ON obligations.obligation_identity=links.obligation_identity "
        "WHERE events.id=%s AND events.event_type='payout' "
        "AND bank.format_id='taishin' AND bank.direction='outgoing' "
        f"AND links.obligation_identity IN ({placeholders}) "
        "ORDER BY obligations.case_no",
        (reference.source_event_id, *selection.obligation_identities),
    )
    return tuple(str(row["case_no"]) for row in cursor.fetchall() if row.get("case_no"))


def _load_obligation_rows(cursor, identities, *, lock, nowait=False):
    placeholders = _placeholders(identities)
    suffix = " FOR UPDATE NOWAIT" if lock and nowait else " FOR UPDATE" if lock else ""
    current_plan = (
        "SELECT plan.scheme FROM finance_case_subsidy_plan_events plan WHERE plan.case_no=obligations.case_no "
        "ORDER BY plan.version DESC LIMIT 1" + suffix
    )
    cursor.execute(
        "SELECT obligations.obligation_identity,obligations.staff_id,obligations.case_no,obligations.due_date,"
        + staff_obligation_funding_not_held() + " AS funding_not_held,"
        f"{root_obligation_is_open_sql('obligations.case_no', 'obligations.obligation_identity')} AS root_obligation_open,"
        f"COALESCE(({current_plan}),'')='split' AS requires_funding_split,"
        f"({current_plan}) AS subsidy_plan_scheme,"
        + effective_staff_obligation_amount() + " AS amount_due_ntd,EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=obligations.obligation_identity) AS has_installments "
        "FROM staff_obligations obligations "
        f"WHERE obligations.obligation_identity IN ({placeholders}) "
        "AND obligations.direction='payable_to_staff' AND obligations.status='open' "
        "AND " + selectable_staff_obligation() + " "
        f"ORDER BY obligations.staff_id,obligations.obligation_identity{suffix}",
        identities,
    )
    return tuple(cursor.fetchall())


def _intended_staff_id(obligation_rows) -> int:
    if not obligation_rows:
        return 1
    return int(obligation_rows[0]["staff_id"])


# Kept as one query so authoritative classification and payout claim cannot drift.
def _load_selected_bank_rows(cursor, selection, lock):
    row_ids = _selected_finance_row_ids(selection)
    if not row_ids:
        return ()
    placeholders = _placeholders(row_ids)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT fir.id,fir.dedup_fingerprint,fir.transaction_date,fir.format_id,fir.bank_references,fir.memo,"
        "fir.debit,fir.credit,fir.direction,fir.currency,"
        "fir.resolved_counterparty_account,fir.classification_type,"
        "fir.matched_identity_ids,"
        "classification.classification_type AS authoritative_classification_type,"
        "classification.target_identities AS authoritative_target_identities,"
        "fir.reconciliation_status,fir.warnings,spe.id AS payout_event_id,"
        "EXISTS(SELECT 1 FROM finance_import_classification_events pairing WHERE pairing.finance_import_row_id=fir.id "
        "AND pairing.reason='manual_bank_case_pairing') AS manually_paired "
        "FROM finance_import_rows fir "
        "LEFT JOIN finance_import_classification_events classification "
        "ON classification.id=("
        "SELECT MAX(latest.id) FROM finance_import_classification_events latest "
        "WHERE latest.finance_import_row_id=fir.id) "
        "LEFT JOIN staff_payout_events spe ON spe.finance_import_row_id=fir.id "
        f"WHERE fir.id IN ({placeholders}) ORDER BY fir.id{suffix}",
        row_ids,
    )
    return tuple(
        {**row, "resolved_counterparty_account": _payout_source_account(row)}
        for row in cursor.fetchall()
    )


def _verify_sinopac_payout_targets(cursor, bank_rows, *, staff_id: int, expected_cases: set[str | None]):
    from domains.finance_import.cancellation_code import sinopac_memo_case_suffixes
    from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account_suffix

    non_null_cases = {case_no for case_no in expected_cases if case_no}
    for row in bank_rows:
        if row.get("format_id") not in _SINOPAC_PAYOUT_FORMATS:
            continue
        if row.get("manual_confirmed_staff_id") == staff_id:
            continue
        if _classification_type(row) in _PAYOUT_CLASSIFICATIONS:
            row_staff_ids = _parse_staff_identities(row.get("authoritative_target_identities"))
            if not row_staff_ids:
                row_staff_ids = _parse_staff_identities(row.get("matched_identity_ids"))
            if row_staff_ids and staff_id not in row_staff_ids:
                raise ValueError("cross_staff_allocation_forbidden")
        suffixes = sinopac_memo_case_suffixes(row.get("memo"))
        if suffixes and non_null_cases:
            matched_cases: set[str] = set()
            for suffix in suffixes:
                resolved = resolve_client_virtual_account_suffix(cursor, suffix, include_candidates=True)
                if resolved.get("reason") == "case_not_found":
                    continue
                if resolved.get("result") == "resolved":
                    case_no = resolved.get("case_no")
                    if case_no not in non_null_cases:
                        raise ValueError("staff_memo_case_mismatch")
                    matched_cases.add(str(case_no))
                    continue
                candidates = set(resolved.get("candidate_cases") or ())
                overlap = candidates & non_null_cases
                if not overlap:
                    raise ValueError("staff_memo_case_mismatch")
                matched_cases.update(overlap)
            if len(matched_cases) > 1:
                raise ValueError("staff_memo_case_mismatch")
    return bank_rows


def _parse_staff_identities(raw: object) -> set[int]:
    if raw is None:
        return set()
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, (list, tuple)):
        return set()
    staff_ids: set[int] = set()
    for item in parsed:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0:
            staff_ids.add(item)
        elif isinstance(item, str) and item.startswith("staff:") and item[6:].isdigit():
            staff_ids.add(int(item[6:]))
    return staff_ids


def _verify_taishin_memo_recipients(
    cursor: Any,
    bank_rows: tuple[dict[str, Any], ...],
    lock: bool,
    *,
    expected_cases: set[str | None] | None = None,
) -> tuple[dict[str, Any], ...]:
    if not any(row.get("format_id") == "taishin" and row.get("manual_confirmed_staff_id") is None for row in bank_rows):
        return bank_rows
    cursor.execute("SELECT id,name FROM staff WHERE name IS NOT NULL AND name<>'' ORDER BY id" + (" FOR UPDATE" if lock else ""))
    names = {}
    for person in cursor.fetchall():
        name = unicodedata.normalize("NFKC", str(person["name"])).strip()
        names.setdefault(name, []).append(int(person["id"]))
    name_order = sorted(names, key=len, reverse=True)
    verified = []
    for row in bank_rows:
        if row.get("format_id") != "taishin" or row.get("manual_confirmed_staff_id") is not None:
            verified.append(row)
            continue
        name = extract_name_from_row_text({"memo": row.get("memo")}, name_order)
        matches = names.get(name, ())
        from infrastructure.mysql.finance_import_repository import paired_bank_case
        paired = paired_bank_case(cursor, row["id"]) if row.get("manually_paired") else None
        memo_case_no = None
        if expected_cases is not None:
            from domains.finance_import.cancellation_code import sinopac_memo_case_suffixes
            from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account_suffix
            suffixes = sinopac_memo_case_suffixes(row.get("memo"))
            if suffixes:
                if len(suffixes) != 1:
                    raise ValueError("staff_memo_case_mismatch")
                resolved = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)))
                memo_case_no = resolved.get("case_no")
                if resolved.get("result") != "resolved" or expected_cases != {memo_case_no}:
                    raise ValueError("staff_memo_case_mismatch")
        if paired:
            case_no, recipient = paired
            if (not recipient.startswith("staff:") or int(recipient[6:]) not in matches
                    or (expected_cases is not None and expected_cases != {case_no})):
                raise ValueError("staff_memo_case_mismatch")
            verified.append({**row, "taishin_memo_staff_id": int(recipient[6:]),
                "taishin_memo_case_no": memo_case_no})
            continue
        if len(matches) != 1:
            raise ValueError("staff_memo_recipient_unconfirmed")
        verified.append({**row, "taishin_memo_staff_id": matches[0],
            "taishin_memo_case_no": memo_case_no})
    return tuple(verified)


def _has_approved_attribution_funding(cursor, case_no: str, obligation_identity: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM order_lifecycle_state_events WHERE case_no=%s "
        "AND trigger_event='official_service_attribution_funding_confirmed' "
        "AND JSON_SEARCH(facts_snapshot,'one',%s,NULL,'$.approved_funding[*][0]') IS NOT NULL LIMIT 1",
        (case_no, obligation_identity),
    )
    return cursor.fetchone() is not None


def _verify_no_customer_subsidy_refund(cursor, case_no: str) -> None:
    cursor.execute(
        "SELECT 1 FROM client_obligations WHERE case_no=%s "
        "AND obligation_type='subsidy_return' AND status<>'cancelled' AND amount_due_ntd>0 LIMIT 1",
        (case_no,),
    )
    if cursor.fetchone():
        raise ValueError('staff_subsidy_split_refund_conflict')


def _remaining_funding_amount(cursor, payable: StaffPayableFacts, funding: str, lock: bool) -> int:
    from domains.staff_payables.reconciliation import project_staff_payable
    portions = query_staff_funding_portions(
        cursor, payable.obligation_identity, lock=lock,
        settled_total=project_staff_payable(payable).net_paid.amount, amount_total=payable.amount_due.amount,
    )
    if any(portion.remaining_ntd is None for portion in portions):
        raise ValueError('staff_installment_funding_unconfirmed')
    return sum(portion.remaining_ntd for portion in portions
               if portion.funding_kind == funding and portion.remaining_ntd is not None)


def _payout_source_account(row):
    if row.get("direction") == "outgoing" and row.get("format_id") in _SINOPAC_PAYOUT_FORMATS:
        return None
    return row.get("resolved_counterparty_account")


def _selected_finance_row_ids(selection) -> tuple[int, ...]:
    if selection.event_type is StaffPayoutEventType.PAYOUT:
        return tuple(_positive_row_id(value) for value in selection.bank_fact_identities)
    reference = _parse_reopen_reference(selection)
    if reference.finance_import_row_id is None:
        return ()
    return (reference.finance_import_row_id,)


def _positive_row_id(value: str) -> int:
    try:
        row_id = int(value)
    except ValueError:
        return -1
    return row_id if row_id > 0 else -1


def _canonical_recovery_source_bank_fact_identities(
    identities: tuple[str, ...],
) -> tuple[str, ...]:
    """Translate legacy payout row ids to the persisted Finance Import identity."""
    canonical: list[str] = []
    for identity in identities:
        if not isinstance(identity, str):
            raise ValueError("staff_overpayment_recovery_source_bank_fact_invalid")
        raw_id = identity.removeprefix("finance-import-row:")
        if not re.fullmatch(r"[0-9]+", raw_id):
            raise ValueError("staff_overpayment_recovery_source_bank_fact_invalid")
        row_id = int(raw_id)
        if row_id <= 0:
            raise ValueError("staff_overpayment_recovery_source_bank_fact_invalid")
        canonical.append(f"finance-import-row:{row_id}")
    if not canonical or len(canonical) != len(set(canonical)):
        raise ValueError("staff_overpayment_recovery_source_bank_fact_invalid")
    return tuple(canonical)


# Kept cohesive because the ordered SQL result is the bank-ownership fact boundary.
def _load_bank_accounts(cursor, bank_rows, lock):
    identities = tuple(
        sorted(
            {
                str(row["resolved_counterparty_account"])
                for row in bank_rows
                if row.get("resolved_counterparty_account")
            }
        )
    )
    if not identities:
        return ()
    placeholders = _placeholders(identities)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT account_no,staff_id,is_primary FROM staff_bank_accounts "
        f"WHERE account_no IN ({placeholders}) "
        f"ORDER BY account_no,staff_id,id{suffix}",
        identities,
    )
    return tuple(
        StaffPrimaryBankAccount(
            str(row["account_no"]),
            int(row["staff_id"]),
            primary=bool(row["is_primary"]),
        )
        for row in cursor.fetchall()
    )


def _load_obligation_events(cursor, identities, lock):
    placeholders = _placeholders(identities)
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT links.obligation_identity,events.id,events.event_type,"
        "links.allocated_amount_ntd,events.reversal_of_event_id "
        "FROM staff_payout_obligation_links links "
        "JOIN staff_payout_events events ON events.id=links.payout_event_id "
        f"WHERE links.obligation_identity IN ({placeholders}) "
        f"ORDER BY links.obligation_identity,events.id{suffix}",
        identities,
    )
    grouped: dict[str, list[StaffPayoutEvent]] = {}
    for row in cursor.fetchall():
        grouped.setdefault(str(row["obligation_identity"]), []).append(
            _existing_event(row)
        )
    return grouped


def _existing_event(row) -> StaffPayoutEvent:
    source = row.get("reversal_of_event_id")
    return StaffPayoutEvent(
        str(row["id"]),
        StaffPayoutEventType(str(row["event_type"])),
        MoneyNTD(int(row["allocated_amount_ntd"])),
        None if source is None else str(source),
    )


def _obligation_facts(obligation_rows, events):
    return tuple(
        StaffPayableFacts(
            str(row["obligation_identity"]),
            int(row["staff_id"]),
            MoneyNTD(int(row["amount_due_ntd"])),
            tuple(events.get(str(row["obligation_identity"]), ())),
        )
        for row in obligation_rows
    )


# Kept cohesive because alert joins and blocker canonicalization form one fact loader.
def _load_blocking_anomalies(cursor, bank_rows):
    row_ids = tuple(int(row["id"]) for row in bank_rows)
    if not row_ids:
        return {}
    placeholders = _placeholders(row_ids)
    cursor.execute(
        "SELECT occurrence.finance_import_row_id,current_alert.definition_code "
        "FROM finance_anomaly_occurrences occurrence "
        "JOIN anomaly_current_alerts current_alert "
        "ON current_alert.definition_code=occurrence.definition_code "
        "AND current_alert.source_identity=occurrence.source_event_identity "
        f"WHERE occurrence.finance_import_row_id IN ({placeholders}) "
        "AND current_alert.predicate_active=1 "
        "AND current_alert.workflow_status<>'resolved' "
        "ORDER BY occurrence.finance_import_row_id,current_alert.definition_code",
        row_ids,
    )
    blockers: dict[int, list[str]] = {}
    for row in cursor.fetchall():
        blockers.setdefault(int(row["finance_import_row_id"]), []).append(
            str(row["definition_code"])
        )
    return {key: tuple(sorted(set(values))) for key, values in blockers.items()}


def _global_blockers(blockers) -> tuple[str, ...]:
    return tuple(sorted({code for values in blockers.values() for code in values}))


def _outgoing_bank_fact(row, staff_id, anomaly_codes):
    amount, amount_valid = _integer_money(row.get("debit"))
    eligible = _payout_row_is_eligible(row, amount_valid)
    direction = _bank_direction(row.get("direction"))
    return OutgoingBankFact(
        str(row["id"]),
        staff_id,
        amount,
        _optional_text(row.get("resolved_counterparty_account")),
        direction,
        str(row["dedup_fingerprint"]),
        eligible,
        anomaly_codes,
        taishin_memo_staff_id=row.get("taishin_memo_staff_id"),
        manual_confirmed_staff_id=row.get("manual_confirmed_staff_id"),
        is_sinopac_payout=row.get("format_id") in _SINOPAC_PAYOUT_FORMATS,
    )


def _payout_row_is_eligible(row, amount_valid) -> bool:
    return (
        amount_valid
        and row.get("direction") == "outgoing"
        and _is_zero_or_none(row.get("credit"))
        and _classification_type(row) in _PAYOUT_CLASSIFICATIONS
        and row.get("reconciliation_status") == "pending"
        and row.get("transaction_date") is not None
        and row.get("payout_event_id") is None
        and _is_twd(row.get("currency"))
    )


def _bank_direction(value) -> BankTransactionDirection:
    if value == "outgoing":
        return BankTransactionDirection.OUTGOING
    return BankTransactionDirection.INCOMING


def _classification_type(row):
    return (
        row.get("authoritative_classification_type")
        or row.get("classification_type")
    )


def _integer_money(value) -> tuple[MoneyNTD, bool]:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return MoneyNTD(1), False
    integral = amount == amount.to_integral_value()
    if not integral or amount <= 0:
        return MoneyNTD(1), False
    return MoneyNTD(int(amount)), True


def _is_zero_or_none(value) -> bool:
    if value is None:
        return True
    try:
        return Decimal(str(value)) == 0
    except (InvalidOperation, ValueError):
        return False


def _is_twd(value) -> bool:
    return value is None or str(value).upper() in {"TWD", "NTD"}


def _parse_reopen_reference(selection) -> _ReopenReference:
    identity = selection.reopen_fact_identity or ""
    if selection.event_type is StaffPayoutEventType.RETURN:
        return _parse_return_reference(identity)
    return _parse_reversal_reference(identity)


def _parse_return_reference(identity) -> _ReopenReference:
    match = _RETURN_IDENTITY.fullmatch(identity)
    if match is None:
        return _ReopenReference(StaffPayoutEventType.RETURN, -1, -1, None)
    return _ReopenReference(
        StaffPayoutEventType.RETURN,
        int(match.group(2)),
        int(match.group(1)),
        None,
    )


def _parse_reversal_reference(identity) -> _ReopenReference:
    match = _REVERSAL_IDENTITY.fullmatch(identity)
    if match is None:
        return _ReopenReference(StaffPayoutEventType.REVERSAL, -1, None, None)
    try:
        occurred_on = date.fromisoformat(match.group(2))
    except ValueError:
        occurred_on = None
    return _ReopenReference(
        StaffPayoutEventType.REVERSAL,
        int(match.group(1)),
        None,
        occurred_on,
    )


def _load_source_payout(cursor, reference, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,staff_id,event_type,amount_ntd,occurred_on,"
        "bank_account_identity_hash,reversal_of_event_id "
        f"FROM staff_payout_events WHERE id=%s{suffix}",
        (reference.source_event_id,),
    )
    source = cursor.fetchone()
    cursor.execute(
        "SELECT obligation_identity,allocated_amount_ntd "
        "FROM staff_payout_obligation_links WHERE payout_event_id=%s "
        f"ORDER BY obligation_identity{suffix}",
        (reference.source_event_id,),
    )
    return source, tuple(cursor.fetchall())


# Kept cohesive so all return and reversal validity contributes to one success flag.
def _build_reopen_fact(
    selection,
    reference,
    source,
    links,
    bank_rows,
    obligations,
    bank_accounts,
    blockers,
):
    staff_id = _source_staff_id(source, obligations)
    source_amount = _source_link_total(links, obligations)
    amount, bank_valid = _reopen_amount(reference, bank_rows, source_amount)
    source_valid = _source_payout_is_valid(source, links, selection)
    source_bank_amount = (
        MoneyNTD(int(source["amount_ntd"]))
        if source is not None and source_valid and selection.event_type is StaffPayoutEventType.RETURN else None
    )
    account_valid = _return_account_is_valid(
        reference,
        bank_rows,
        bank_accounts,
        staff_id,
    )
    return StaffPayoutReopenFact(
        selection.reopen_fact_identity or "invalid-reopen-reference",
        selection.event_type,
        staff_id,
        amount,
        str(reference.source_event_id),
        succeeded=source_valid and bank_valid and account_valid and not blockers,
        blocking_anomalies=blockers,
        source_bank_amount=source_bank_amount,
    )


def _source_staff_id(source, obligations) -> int:
    if source is not None:
        return int(source["staff_id"])
    if obligations:
        return obligations[0].staff_id
    return 1


def _source_link_total(links, obligations) -> MoneyNTD:
    if links:
        return MoneyNTD(sum(int(row["allocated_amount_ntd"]) for row in links))
    if obligations:
        return MoneyNTD(sum(item.amount_due.amount for item in obligations))
    return MoneyNTD(1)


def _reopen_amount(reference, bank_rows, source_amount):
    if reference.event_type is StaffPayoutEventType.REVERSAL:
        return source_amount, reference.occurred_on is not None
    if len(bank_rows) != 1:
        return MoneyNTD(1), False
    amount, amount_valid = _integer_money(bank_rows[0].get("credit"))
    return amount, amount_valid and _return_row_is_eligible(bank_rows[0])


def _return_row_is_eligible(row) -> bool:
    return (
        row.get("direction") == "incoming"
        and _is_zero_or_none(row.get("debit"))
        and row.get("classification_type") in _RETURN_CLASSIFICATIONS
        and row.get("reconciliation_status") == "pending"
        and row.get("transaction_date") is not None
        and row.get("payout_event_id") is None
        and _is_twd(row.get("currency"))
    )


def _source_payout_is_valid(source, links, selection) -> bool:
    if source is None or source.get("event_type") != "payout":
        return False
    if source.get("reversal_of_event_id") is not None:
        return False
    linked = tuple(sorted(str(row["obligation_identity"]) for row in links))
    return linked == selection.obligation_identities


def _return_account_is_valid(
    reference,
    bank_rows,
    bank_accounts,
    staff_id,
) -> bool:
    if reference.event_type is StaffPayoutEventType.REVERSAL:
        return True
    if len(bank_rows) != 1:
        return False
    identity = _optional_text(bank_rows[0].get("resolved_counterparty_account"))
    owners = tuple(
        account.owner_staff_id
        for account in bank_accounts
        if account.identity == identity and account.primary and account.active
    )
    return len(owners) == 1 and owners[0] == staff_id


def _bank_event_metadata(row) -> _EventPersistenceMetadata:
    identity = _optional_text(row.get("resolved_counterparty_account")) or ""
    occurred_on = row.get("transaction_date")
    if not isinstance(occurred_on, date):
        occurred_on = date.min
    return _EventPersistenceMetadata(
        occurred_on,
        _account_identity_hash(identity),
        int(row["id"]),
        None,
    )


def _reopen_event_metadata(reference, source, bank_rows):
    if reference.event_type is StaffPayoutEventType.RETURN and bank_rows:
        row = bank_rows[0]
        identity = _optional_text(row.get("resolved_counterparty_account")) or ""
        return _EventPersistenceMetadata(
            row.get("transaction_date") or date.min,
            _account_identity_hash(identity),
            int(row["id"]),
            reference.source_event_id,
        )
    source_hash = "" if source is None else str(source["bank_account_identity_hash"])
    return _EventPersistenceMetadata(
        reference.occurred_on or date.min,
        source_hash or _account_identity_hash("missing"),
        None,
        reference.source_event_id,
    )


def _account_identity_hash(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _bank_facts_version(bank_rows, reopen_fact) -> int:
    payload = {
        "rows": tuple(_bank_version_row(row) for row in bank_rows),
        "reopen": None if reopen_fact is None else _reopen_version_row(reopen_fact),
    }
    digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    return int(digest[:_JAVASCRIPT_SAFE_VERSION_HEX_DIGITS], 16)


def _bank_version_row(row) -> dict[str, object]:
    return {
        "id": int(row["id"]),
        "dedup_fingerprint": str(row["dedup_fingerprint"]),
        "transaction_date": _date_text(row.get("transaction_date")),
        "debit": _decimal_text(row.get("debit")),
        "credit": _decimal_text(row.get("credit")),
        "direction": str(row.get("direction")),
        "currency": _optional_text(row.get("currency")),
        "account": _optional_text(row.get("resolved_counterparty_account")),
        "classification_type": str(row.get("classification_type")),
        "reconciliation_status": str(row.get("reconciliation_status")),
        "payout_event_id": _optional_int(row.get("payout_event_id")),
    }


def _reopen_version_row(reopen_fact) -> dict[str, object]:
    return {
        "identity": reopen_fact.identity,
        "event_type": reopen_fact.event_type.value,
        "staff_id": reopen_fact.staff_id,
        "amount_ntd": reopen_fact.amount.amount,
        "source": reopen_fact.source_payout_event_identity,
        "succeeded": reopen_fact.succeeded,
    }


def _candidate_events(candidate):
    if isinstance(candidate, StaffPayoutCandidate):
        return candidate.events
    return (candidate.event,)


# Kept cohesive so event insertion and generated-identity validation stay atomic.
def _insert_event(cursor, request, event, metadata, ordinal) -> int:
    cursor.execute(
        _EVENT_INSERT_SQL,
        (
            event.staff_id,
            metadata.finance_import_row_id,
            event.event_type.value,
            event.amount.amount,
            metadata.occurred_on,
            metadata.bank_account_identity_hash,
            metadata.reversal_of_event_id,
            event.identity,
            _event_idempotency_key(request.idempotency_key, ordinal),
            request.actor.actor_id,
            request.reason,
        ),
    )
    event_id = int(cursor.lastrowid or 0)
    if event_id <= 0:
        raise RuntimeError("staff payout event identity was not generated")
    return event_id


def _insert_link(cursor, event_ids, link, ordinal) -> None:
    event_id = event_ids.get(link.event_identity)
    if event_id is None:
        raise RuntimeError("staff payout event link target is missing")
    cursor.execute(
        _LINK_INSERT_SQL,
        (
            event_id,
            link.obligation_identity,
            link.allocated_amount.amount,
            ordinal,
        ),
    )


def _projection_rows(cursor, obligation_identities):
    placeholders = _placeholders(obligation_identities)
    cursor.execute(
        "SELECT obligations.obligation_identity,obligations.staff_id,"
        + effective_staff_obligation_amount() + " AS obligation_amount_ntd,"
        "SUM(CASE WHEN events.event_type='payout' "
        "THEN links.allocated_amount_ntd "
        "ELSE -links.allocated_amount_ntd END) AS net_paid_ntd,"
        "MAX(events.id) AS current_event_id "
        "FROM staff_obligations obligations "
        "JOIN staff_payout_obligation_links links "
        "ON links.obligation_identity=obligations.obligation_identity "
        "JOIN staff_payout_events events ON events.id=links.payout_event_id "
        f"WHERE obligations.obligation_identity IN ({placeholders}) "
        "GROUP BY obligations.obligation_identity,obligations.staff_id,"
        "obligations.amount_due_ntd,obligations.case_no ORDER BY obligations.obligation_identity",
        obligation_identities,
    )
    return tuple(cursor.fetchall())


def _validate_projection_rows(rows, expected_status, difference_mode) -> None:
    if not rows:
        raise RuntimeError("staff payable projection rows are missing")
    statuses = tuple(_projection_status(row) for row in rows)
    if difference_mode is StaffPayoutDifferenceMode.UNDERPAYMENT:
        if all(
            status in (StaffPayableStatus.PAYABLE, StaffPayableStatus.PARTIALLY_PAID, StaffPayableStatus.COMPLETED)
            for status in statuses
        ):
            return
        raise RuntimeError("staff payable underpayment projection invariant failed")
    if difference_mode is StaffPayoutDifferenceMode.OVERPAYMENT:
        if all(status is StaffPayableStatus.COMPLETED for status in statuses):
            return
        raise RuntimeError("staff payable overpayment projection invariant failed")
    if expected_status is StaffPayableStatus.PARTIALLY_PAID and (
        StaffPayableStatus.PARTIALLY_PAID in statuses
        and all(status in (
            StaffPayableStatus.PAYABLE, StaffPayableStatus.PARTIALLY_PAID, StaffPayableStatus.COMPLETED,
        ) for status in statuses)
    ):
        return
    if any(status is not expected_status for status in statuses):
        raise RuntimeError("staff payable exact-zero projection invariant failed")


def _projection_status(row) -> StaffPayableStatus:
    obligation = int(row["obligation_amount_ntd"])
    net_paid = int(row["net_paid_ntd"])
    if net_paid == obligation:
        return StaffPayableStatus.COMPLETED
    if net_paid == 0:
        return StaffPayableStatus.PAYABLE
    if net_paid < 0 or net_paid > obligation:
        return StaffPayableStatus.ANOMALY
    return StaffPayableStatus.PARTIALLY_PAID


def _upsert_projection(cursor, row, version) -> None:
    obligation = int(row["obligation_amount_ntd"])
    net_paid = int(row["net_paid_ntd"])
    status = _projection_status(row)
    cursor.execute(
        _PROJECTION_UPSERT_SQL,
        (
            str(row["obligation_identity"]),
            int(row["staff_id"]),
            obligation,
            net_paid,
            obligation - net_paid,
            status.value,
            version,
            int(row["current_event_id"]),
        ),
    )


def _advance_account_version(cursor, request, resulting_version) -> None:
    cursor.execute(
        "UPDATE staff_payable_accounts SET aggregate_version=%s "
        "WHERE staff_id=%s AND aggregate_version=%s",
        (
            resulting_version,
            _candidate_staff_id_from_request_context(cursor, request),
            request.expected_staff_payables_version.value,
        ),
    )
    if int(cursor.rowcount) != 1:
        raise RuntimeError("staff payable aggregate version compare-and-swap failed")


def _candidate_staff_id_from_request_context(cursor, request) -> int:
    identities = request.selection.obligation_identities
    placeholders = _placeholders(identities)
    cursor.execute(
        "SELECT MIN(staff_id) AS staff_id FROM staff_obligations "
        f"WHERE obligation_identity IN ({placeholders})",
        identities,
    )
    row = cursor.fetchone()
    return int(row["staff_id"])


def _outbox_payload(candidate, request, payout_difference_identity=None) -> dict[str, object]:
    return {
        "staff_id": candidate.staff_id,
        "event_type": request.selection.event_type.value,
        "obligation_identities": request.selection.obligation_identities,
        "resulting_status": candidate.resulting_status.value,
        "difference_mode": None if request.selection.difference_mode is None else request.selection.difference_mode.value,
        "payout_difference_identity": payout_difference_identity,
        "finance_import_row_identities": tuple(
            event.finance_import_fact_identity
            for event in _candidate_events(candidate)
            if event.finance_import_fact_identity is not None
        ),
        "recovery_identity": None if not isinstance(candidate, StaffPayoutCandidate) or candidate.recovery is None else candidate.recovery.identity,
        "resulting_staff_payables_version": request.expected_staff_payables_version.value + 1,
        "expected_bank_facts_version": request.expected_bank_facts_version.value,
        "correlation_id": request.correlation_id.value,
    }


def _outbox_intent_key(key: IdempotencyKey) -> str:
    digest = hashlib.sha256(key.value.encode("utf-8")).hexdigest()
    return f"staff-payable-refresh:{digest}"


def _payout_difference_identity(key: IdempotencyKey) -> str:
    digest = hashlib.sha256(key.value.encode("utf-8")).hexdigest()
    return f"staff-payout-difference:{digest}"


def _event_idempotency_key(key, ordinal) -> str:
    digest = hashlib.sha256(f"{key.value}:{ordinal}".encode("utf-8")).hexdigest()
    return f"staff-payout-event:{digest}"


def _receipt_payload(receipt) -> dict[str, object]:
    return {
        "event_type": receipt.event_type.value,
        "staff_id": receipt.staff_id,
        "staff_payables_version": receipt.staff_payables_version,
        "bank_facts_version": receipt.bank_facts_version,
        "resulting_status": receipt.resulting_status.value,
        "event_count": receipt.event_count,
        "obligation_link_count": receipt.obligation_link_count,
        "preview_fingerprint": receipt.preview_fingerprint.value,
        "difference_mode": None if receipt.difference_mode is None else receipt.difference_mode.value,
        "recovery_identity": receipt.recovery_identity,
        "recovery_amount_ntd": receipt.recovery_amount_ntd,
    }


def _stored_receipt(row) -> StoredStaffPayoutReceipt:
    payload = _json_object(row["result_snapshot"])
    receipt = StaffPayoutReceipt(
        StaffPayoutEventType(str(payload["event_type"])),
        int(payload["staff_id"]),
        int(payload["staff_payables_version"]),
        int(payload["bank_facts_version"]),
        StaffPayableStatus(str(payload["resulting_status"])),
        int(payload["event_count"]),
        int(payload["obligation_link_count"]),
        PreviewFingerprint(str(payload["preview_fingerprint"])),
        None if payload.get("difference_mode") is None else StaffPayoutDifferenceMode(str(payload["difference_mode"])),
        payload.get("recovery_identity"),
        int(payload.get("recovery_amount_ntd", 0)),
    )
    if receipt.preview_fingerprint.value != str(row["preview_fingerprint"]):
        raise RuntimeError("staff payout receipt preview fingerprint mismatch")
    return StoredStaffPayoutReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


def _funding_settlements(cursor, identity):
    return project_staff_funding_settlements(_funding_settlement_rows(cursor, identity))


def _funding_settlement_rows(cursor, identity):
    cursor.execute(
        'SELECT COALESCE(b.format_id,original_bank.format_id) AS format_id,COUNT(*) AS link_count,'
        "SUM(CASE WHEN e.event_type='payout' THEN l.allocated_amount_ntd ELSE -l.allocated_amount_ntd END) AS settled_ntd "
        'FROM staff_payout_obligation_links l JOIN staff_payout_events e ON e.id=l.payout_event_id '
        'LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id '
        'LEFT JOIN staff_payout_events original ON original.id=e.reversal_of_event_id '
        'LEFT JOIN finance_import_rows original_bank ON original_bank.id=original.finance_import_row_id '
        'WHERE l.obligation_identity=%s GROUP BY COALESCE(b.format_id,original_bank.format_id)', (identity,))
    return cursor.fetchall()


def staff_funding_kind_for_bank(format_id: str | None) -> Literal["client", "subsidy"] | None:
    if format_id in _SINOPAC_PAYOUT_FORMATS:
        return "client"
    return "subsidy" if format_id == "taishin" else None


def project_staff_funding_settlements(rows):
    paid = {'client': 0, 'subsidy': 0}
    unconfirmed = False
    for row in rows:
        kind = staff_funding_kind_for_bank(row['format_id'])
        if kind is None and int(row['settled_ntd']) != 0:
            unconfirmed = True
        if kind:
            paid[kind] += int(row['settled_ntd'])
    return paid, unconfirmed


def query_staff_funding_portions(cursor, identity, *, lock=False, settled_total=None, amount_total=None):
    """Project original funding schedules against committed settlement links by bank.

    A link includes a confirmed transfer fee; bank cash alone cannot measure the
    amount discharged. Unknown historical funding is never assigned by order.
    """
    cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments '
        'WHERE obligation_identity=%s ORDER BY funding_kind' + (' FOR UPDATE' if lock else ''), (identity,))
    installments = tuple(cursor.fetchall())
    if not installments:
        return ()
    paid, unconfirmed = _funding_settlements(cursor, identity)
    return project_staff_funding_portions(
        installments, paid, unconfirmed, settled_total=settled_total, amount_total=amount_total,
    )


def project_staff_funding_portions(
    installments: Sequence[Mapping[str, Any]],
    paid: Mapping[str, int],
    unconfirmed: bool,
    *,
    settled_total: int | None = None,
    amount_total: int | None = None,
):
    funding = tuple(
        (str(row['funding_kind']), int(row['amount_ntd']), row['due_date'], paid[str(row['funding_kind'])])
        for row in installments
    )
    inconsistent = (
        unconfirmed
        or any(settled < 0 or settled > amount for _, amount, _, settled in funding)
        or (settled_total is not None and sum(settled for _, _, _, settled in funding) != settled_total)
        or (amount_total is not None and sum(amount for _, amount, _, _ in funding) != amount_total)
    )
    return tuple(
        StaffFundingPortion(
            kind, amount, due_date, None if inconsistent else settled,
            None if inconsistent else max(0, amount - settled),
        )
        for kind, amount, due_date, settled in funding
    )


def earliest_unpaid_installment_due_date(portions: Sequence[StaffFundingPortion]) -> date | None:
    unpaid_dates = []
    for portion in portions:
        if portion.remaining_ntd is None:
            return None
        if portion.remaining_ntd <= 0:
            continue
        if portion.due_date is None:
            return None
        unpaid_dates.append(portion.due_date)
    return min(unpaid_dates, default=None)


def _query_obligation_rows(cursor, staff_id):
    cursor.execute(
        "SELECT obligations.obligation_identity,obligations.case_no,"
        "EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=obligations.obligation_identity) AS has_installments,"
        + effective_staff_obligation_amount() + " AS amount_due_ntd,"
        "obligations.due_date AS due_date,"
        "COALESCE(projection.net_paid_ntd,0) AS net_paid_ntd,"
        + effective_staff_obligation_balance() + " AS balance_ntd,"
        "COALESCE(projection.status,'payable') AS payout_status "
        "FROM staff_obligations obligations "
        "LEFT JOIN staff_payable_projections projection "
        "ON projection.obligation_identity=obligations.obligation_identity "
        "WHERE obligations.staff_id=%s "
        "AND obligations.direction='payable_to_staff' "
        "AND " + selectable_staff_obligation() + " "
        "AND obligations.status<>'cancelled' "
        "AND " + staff_obligation_funding_not_held() + " "
        "AND obligations.amount_due_ntd>0 "
        "ORDER BY obligations.due_date,obligations.obligation_identity",
        (staff_id,),
    )
    rows = tuple(_materialize_query_row(row) for row in cursor.fetchall())
    from dataclasses import asdict
    result = []
    for row in rows:
        portions = query_staff_funding_portions(cursor, row['obligation_identity'],
            settled_total=int(row['net_paid_ntd']), amount_total=int(row['amount_due_ntd'])) if row.get('has_installments') else ()
        item = {k: v for k, v in row.items() if k != 'has_installments'}
        item['funding_portions'] = [{**asdict(p), 'due_date': _date_text(p.due_date)} for p in portions]
        installment_due_date = earliest_unpaid_installment_due_date(portions)
        if installment_due_date is not None:
            item['due_date'] = _date_text(installment_due_date)
        result.append(item)
    return tuple(result)


def _query_event_rows(cursor, staff_id):
    cursor.execute(
        "SELECT id,event_type,amount_ntd,occurred_on,"
        "finance_import_row_id,reversal_of_event_id,reconciliation_reference "
        "FROM staff_payout_events WHERE staff_id=%s ORDER BY occurred_on,id",
        (staff_id,),
    )
    return tuple(_materialize_query_row(row) for row in cursor.fetchall())


def _materialize_query_row(row) -> dict[str, object]:
    return {
        str(key): _json_scalar(value)
        for key, value in row.items()
    }


def _canonical_json(payload) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _json_object(value) -> Mapping[str, object]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, Mapping):
        raise RuntimeError("staff payout JSON snapshot must be an object")
    return parsed


def _json_scalar(value):
    if isinstance(value, (date, Decimal)):
        return str(value)
    return value


def _date_text(value) -> str | None:
    return value.isoformat() if isinstance(value, date) else None


def _decimal_text(value) -> str | None:
    return None if value is None else str(value)


def _optional_text(value) -> str | None:
    return None if value is None else str(value)


def _optional_int(value) -> int | None:
    return None if value is None else int(value)


def _placeholders(values) -> str:
    if not values:
        return "NULL"
    return ",".join("%s" for _ in values)


_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,preview_fingerprint,result_snapshot "
    "FROM staff_payables_apply_receipts WHERE idempotency_key=%s FOR UPDATE"
)
_EVENT_INSERT_SQL = (
    "INSERT INTO staff_payout_events "
    "(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
    "bank_account_identity_hash,reversal_of_event_id,"
    "reconciliation_reference,idempotency_key,actor,reason) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_LINK_INSERT_SQL = (
    "INSERT INTO staff_payout_obligation_links "
    "(payout_event_id,obligation_identity,allocated_amount_ntd,"
    "allocation_ordinal) VALUES (%s,%s,%s,%s)"
)
_PROJECTION_UPSERT_SQL = (
    "INSERT INTO staff_payable_projections "
    "(obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,"
    "balance_ntd,status,aggregate_version,current_event_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON DUPLICATE KEY UPDATE "
    "staff_id=VALUES(staff_id),"
    "obligation_amount_ntd=VALUES(obligation_amount_ntd),"
    "net_paid_ntd=VALUES(net_paid_ntd),"
    "balance_ntd=VALUES(balance_ntd),status=VALUES(status),"
    "aggregate_version=VALUES(aggregate_version),"
    "current_event_id=VALUES(current_event_id)"
)
_OUTBOX_INSERT_SQL = (
    "INSERT INTO staff_payables_outbox "
    "(staff_id,intent_key,intent_type,payload_snapshot) "
    "VALUES (%s,%s,%s,%s)"
)
_RECEIPT_INSERT_SQL = (
    "INSERT INTO staff_payables_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,"
    "staff_id,result_snapshot) VALUES (%s,%s,%s,%s,%s)"
)
_RECOVERY_INSERT_SQL = (
    "INSERT INTO staff_overpayment_recoveries "
    "(recovery_identity,staff_id,original_amount_ntd,remaining_amount_ntd,"
    "source_bank_fact_identities,source_payout_event_ids,source_obligation_identities,"
    "actor,reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
__all__ = [
    "MySqlStaffPayoutRepository",
    "StaffPayoutMySqlUnitOfWork",
    "build_return_reopen_identity",
    "build_reversal_reopen_identity",
]
