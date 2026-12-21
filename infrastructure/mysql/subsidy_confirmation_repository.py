"""Bank subsidy Preview/Apply composition using the original money owners.

Preview projects a proposed refund or Payroll funding schedule without writes.
The caller's existing Finance Import UoW owns confirmation, establishment and
settlement. Bank confirmations use a reserved key in the existing plan event
owner; public manual commands cannot claim that source namespace.
"""
from dataclasses import dataclass, replace
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, cast

from pymysql.cursors import Cursor, DictCursor

from domains.finance_import.planning import (
    FinanceClassificationType, FinanceImportDisposition, STAFF_FUNDING_SEGMENT_CLIENT_EVIDENCE,
    STAFF_FUNDING_SEGMENT_SUBSIDY_EVIDENCE, StaffSubsidyCaseCandidate, SubsidyConfirmationPreflight,
)
from domains.finance_import.transaction_classifier import TAISHIN_CLIENT_SUBSIDY_SHARED_NAME_REASON
from domains.payroll.installments import (
    PayrollInstallment, allocate_primary_staff_subsidy, confirmed_subsidy_installments,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.finance_import.accounting_workspace import CaseAccounting, SubsidyPlanPreview, SubsidyPlanStaffInstallments
from subsystems.finance_import.query import StaffSubsidyManualReviewQualification, StaffSubsidyReviewTarget
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion


def qualify_staff_subsidy_manual_review(
    connection: Any, row: Mapping[str, Any], target: Mapping[str, Any] | None,
) -> StaffSubsidyManualReviewQualification:
    from domains.finance_import.cancellation_code import sinopac_memo_case_suffixes
    from domains.finance_import.transaction_classifier import _is_same_month
    from infrastructure.mysql.finance_import_repository import paired_bank_case
    from infrastructure.mysql.staff_payout_repository import _verify_taishin_memo_recipients
    from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account_suffix

    if (row.get('transaction_status') != 'pending' or row.get('disposition') == 'blocked'
            or row.get('format_id') != 'taishin' or row.get('direction') != 'outgoing'
            or row.get('classification_type') not in {'staff_payout', 'staff_salary', 'staff_legacy_subsidy'}
            or row.get('is_manual_supplement')):
        return StaffSubsidyManualReviewQualification()
    if row.get('transaction_date') is None:
        return StaffSubsidyManualReviewQualification(unavailable_reason='bank_transaction_date_missing')
    try:
        with connection.cursor() as cursor:
            row_id = int(row['row_id'])
            paired = paired_bank_case(cursor, row_id) if row.get('event_reason') == 'manual_bank_case_pairing' else None
            verified, = _verify_taishin_memo_recipients(
                cursor, ({**row, 'id': row_id, 'manually_paired': paired is not None},), False,
            )
            staff_id = verified.get('taishin_memo_staff_id')
            if staff_id is None or (target and target.get('staff_id') not in (None, staff_id)):
                raise ValueError('staff_memo_recipient_unconfirmed')
            cases = _staff_subsidy_related_cases(cursor, staff_id)
            suffixes = sinopac_memo_case_suffixes(row.get('memo'))
            if suffixes:
                if len(suffixes) != 1:
                    raise ValueError('staff_memo_case_mismatch')
                resolved = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)))
                if resolved.get('result') != 'resolved' or resolved.get('case_no') not in cases:
                    raise ValueError('staff_memo_case_mismatch')
                cases = (resolved['case_no'],)
            if paired:
                cases = tuple(case for case in cases if case == paired[0])
        candidates, missing_due_date = _staff_subsidy_payable_candidates(connection, staff_id, cases, manual_review=True)
    except ValueError as error:
        return StaffSubsidyManualReviewQualification(unavailable_reason=str(error))
    if len({entry.case_no for entry in candidates}) < 2:
        candidates = tuple(entry for entry in candidates if not entry.combined_only)
    if not candidates:
        reason = 'due_date_missing' if missing_due_date else 'no_open_items'
        return StaffSubsidyManualReviewQualification(unavailable_reason=reason)
    transaction_date = _as_date(row['transaction_date'])
    candidates = sorted(candidates, key=lambda entry: (
        not _is_same_month(transaction_date, entry.due_date), abs((entry.due_date - transaction_date).days),
        entry.case_no, entry.identity,
    ))
    identities = tuple(dict.fromkeys(entry.identity for entry in candidates))
    if len(identities) == 1 and _is_same_month(transaction_date, candidates[0].due_date):
        return StaffSubsidyManualReviewQualification()
    cases = tuple(dict.fromkeys(entry.case_no for entry in candidates))
    cross_month = tuple(
        StaffSubsidyCaseCandidate(entry.case_no, entry.due_date.isoformat(), entry.remaining_ntd)
        for entry in candidates
    ) if not any(_is_same_month(transaction_date, entry.due_date) for entry in candidates) else ()
    return StaffSubsidyManualReviewQualification(
        allowed=True, target=StaffSubsidyReviewTarget(cases[0], identities, staff_id, cases),
        cross_month_candidates=cross_month,
    )


def _staff_subsidy_related_cases(cursor, staff_id):
    cursor.execute("SELECT case_no FROM orders WHERE staff_id=%s UNION "
        "SELECT case_no FROM case_staff_assignments WHERE staff_id=%s AND status IN ('planned','active','completed') UNION "
        "SELECT case_no FROM staff_obligations WHERE staff_id=%s AND direction='payable_to_staff' AND status<>'cancelled'",
        (staff_id, staff_id, staff_id))
    return tuple(sorted({row['case_no'] for row in cursor.fetchall()}))


@dataclass(frozen=True, slots=True)
class _StaffSubsidyPayableCandidate:
    case_no: str
    identity: str
    due_date: date
    remaining_ntd: int
    combined_only: bool = False


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _staff_subsidy_payable_candidates(connection, staff_id, cases, *, manual_review=False):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace, query_subsidy_payable_handoff
    from infrastructure.mysql.staff_payout_repository import _funding_settlements, _query_obligation_rows

    with connection.cursor() as cursor:
        eligible = _query_obligation_rows(cursor, staff_id)
    open_identities = {}
    for row in eligible:
        if row['balance_ntd'] > 0 and row['payout_status'] in {'payable', 'partially_paid'}:
            open_identities.setdefault(row['case_no'], set()).add(row['obligation_identity'])
    candidates: list[_StaffSubsidyPayableCandidate] = []
    missing_due_date = False
    workspace = build_accounting_workspace(connection)
    for case_no in cases:
        if case_no not in open_identities:
            continue
        case = workspace.query(case_no)
        if case.subsidy_plan.selected_scheme not in (None, 'split') or not case.subsidy_ntd:
            continue
        staff_identities = open_identities[case_no]
        staff_items = [item for item in case.staff_items if item.identity in staff_identities and item.remaining_ntd > 0]
        unsplit = {item.identity for item in staff_items if not item.funding_portions}
        # A new plan in explicit multi-selection must pass the stricter manual
        # handoff (including customer self-pay), not the bank auto-match gate.
        combined_only = bool(manual_review and unsplit and case.subsidy_plan.selected_scheme is None)
        handoff = query_subsidy_payable_handoff(connection, case_no, proposed_scheme='split', bank_candidate=not combined_only)
        if not handoff.service_completed or handoff.staff_subsidy_reason:
            continue
        portions = [(item.identity, portion.due_date, portion.remaining_ntd) for item in staff_items
                    for portion in item.funding_portions if portion.funding_kind == 'subsidy']
        if unsplit:
            preview = preview_manual_subsidy_plan(connection, case_no, 'split', case.subsidy_plan.version,
                                                  bank_candidate=not combined_only)
            missing_due_date |= preview.blocker == 'subsidy_service_end_missing'
            if not preview.blocker:
                with connection.cursor() as cursor:
                    for item in preview.payables:
                        if item.recipient == 'staff:subsidy' and item.identity in unsplit:
                            paid, _ = _funding_settlements(cursor, item.identity)
                            portions.append((item.identity, item.due_date, item.amount_ntd - paid['subsidy']))
        for identity, due, amount in portions:
            if amount is None or amount <= 0:
                continue
            if due is None:
                missing_due_date = True
                continue
            candidates.append(_StaffSubsidyPayableCandidate(case_no, identity, _as_date(due), amount, combined_only and identity in unsplit))
    return tuple(candidates), missing_due_date


def _staff_subsidy_month_cases(connection, transaction_date, staff_id, cases):
    from domains.finance_import.transaction_classifier import _is_same_month
    portions, missing_due_date = _staff_subsidy_payable_candidates(connection, staff_id, cases)
    monthly: dict[str, list[_StaffSubsidyPayableCandidate]] = {}
    for portion in portions:
        if _is_same_month(transaction_date, portion.due_date):
            monthly.setdefault(portion.case_no, []).append(portion)
    return tuple(
        StaffSubsidyCaseCandidate(case_no, min(item.due_date for item in group).isoformat(),
                                  sum(item.remaining_ntd for item in group))
        for case_no, group in monthly.items()
    ), missing_due_date


def match_client_subsidy_month(connection, cursor, transaction_date, client_ids, *, lock=False):
    from domains.finance_import.transaction_classifier import _is_same_month
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState, query_subsidy_payable_handoff

    from infrastructure.mysql.client_difference_repository import query_subsidy_return_obligations

    if transaction_date is None:
        raise ValueError('bank_transaction_date_missing')
    placeholders = ','.join(['%s'] * len(client_ids))
    cursor.execute(f'SELECT case_no FROM orders WHERE client_id IN ({placeholders}) ORDER BY case_no'
                   + (' FOR UPDATE' if lock else ''), client_ids)
    cases = tuple(row['case_no'] for row in cursor.fetchall())
    state = MySqlAccountingWorkspaceState(connection)
    matches = []
    missing_due_date = False
    for case_no in cases:
        plan = state.subsidy_plan(case_no, for_update=lock)
        if state.arrangement(case_no, for_update=lock).direct_confirmed or plan.selected_scheme not in (None, 'advance'):
            continue
        refunds = query_subsidy_return_obligations(cursor, case_no, lock=lock)
        if refunds:
            dates = [row['due_date'] for row in refunds
                     if row['open_by_root'] and row['status'] == 'open' and row['amount_due_ntd'] > 0]
            if not dates:
                continue
            handoff = query_subsidy_payable_handoff(connection, case_no, proposed_scheme='advance', bank_candidate=True)
            if not handoff.service_completed or handoff.client_subsidy_reason:
                continue
        else:
            preview = preview_manual_subsidy_plan(connection, case_no, 'advance', plan.version, for_update=lock, bank_candidate=True)
            missing_due_date |= preview.blocker == 'subsidy_service_end_missing'
            dates = [preview.refund_plan.due_date] if not preview.blocker and preview.refund_plan else []
        missing_due_date |= None in dates
        if any(_is_same_month(transaction_date, due_date) for due_date in dates):
            matches.append(case_no)
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError('client_subsidy_multiple_same_month_cases')
    raise ValueError('due_date_missing' if missing_due_date else 'outgoing_client_refund_month_no_match')


def _bank_case(connection, row, candidate, *, for_update=False):
    from domains.finance_import.cancellation_code import sinopac_memo_case_suffixes
    from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account_suffix
    from infrastructure.mysql.finance_import_owning_domain_composite import _single_prefixed_identity
    from infrastructure.mysql.finance_import_repository import paired_bank_case
    with connection.cursor() as cursor:
        if any(item.startswith("bank-paired-case:") for item in candidate.evidence):
            paired = paired_bank_case(cursor, row["id"])
            if paired is None or paired[1] not in candidate.target_identities:
                raise ValueError("bank_case_pairing_unavailable")
            return paired[0]
        if candidate.classification_type is FinanceClassificationType.CLIENT_SUBSIDY_RETURN:
            from infrastructure.mysql.client_refund_reversal_repository import _verify_taishin_subsidy_cases
            verified, = _verify_taishin_subsidy_cases(
                cursor, ({**row, 'effective_classification_type': 'client_subsidy_return'},), lock=for_update,
                require_resolved=True, connection=connection,
            )
            case_no = verified['taishin_memo_case_no']
            cursor.execute('SELECT client_id FROM orders WHERE case_no=%s', (case_no,))
            owner = cursor.fetchone()
            if owner is None or f"client:{owner['client_id']}" not in candidate.target_identities:
                raise ValueError('client_subsidy_memo_case_mismatch')
            return case_no
        suffixes = sinopac_memo_case_suffixes(row.get('memo'))
        resolved = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes))) if len(suffixes) == 1 else None
        if suffixes and (resolved is None or resolved['result'] != 'resolved'):
            raise ValueError('subsidy_case_not_unique')
        staff_id = _single_prefixed_identity(candidate, 'staff:')
        from infrastructure.mysql.staff_payout_repository import _verify_taishin_memo_recipients
        verified = _verify_taishin_memo_recipients(cursor, (row,), False)
        if staff_id is None or verified[0].get('taishin_memo_staff_id') != staff_id:
            raise ValueError('staff_memo_recipient_unconfirmed')
        cases = _staff_subsidy_related_cases(cursor, staff_id)
        if resolved is not None:
            if resolved['case_no'] not in cases or candidate.selected_staff_subsidy_case:
                raise ValueError('staff_memo_case_mismatch')
            return resolved['case_no']
        if for_update:
            from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
            state = MySqlAccountingWorkspaceState(connection)
            for case_no in cases:
                state.lock_arrangement_case(case_no)
    if row['transaction_date'] is None:
        return (), False
    return _staff_subsidy_month_cases(connection, row['transaction_date'], staff_id, cases)


def resolve_subsidy_confirmation(connection, candidate, *, for_update=False):
    """Return None for other bank flows, otherwise the complete zero-write plan."""
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace, MySqlAccountingWorkspaceState, query_subsidy_payable_handoff,
    )
    from infrastructure.mysql.finance_import_owning_domain_composite import (
        _row_id, _resolve_client_subsidy_return, _resolve_staff_payout,
    )
    if candidate.classification_type not in {FinanceClassificationType.CLIENT_SUBSIDY_RETURN, FinanceClassificationType.STAFF_PAYOUT}:
        return None
    with connection.cursor() as cursor:
        cursor.execute('SELECT id,format_id,direction,memo,transaction_date,currency FROM finance_import_rows WHERE id=%s', (_row_id(candidate.row_identity),))
        source = cursor.fetchone()
    if not source or source['format_id'] != 'taishin' or source['direction'] != 'outgoing':
        return None
    pending = replace(candidate, disposition=FinanceImportDisposition.BUSINESS_PENDING, available_actions=('resolve_owning_domain_target',))
    try:
        matched = _bank_case(connection, source, candidate, for_update=for_update)
        if isinstance(matched, str):
            case_no = matched
        else:
            cases, missing_due_date = matched
            pending = replace(pending, staff_subsidy_cases=cases)
            selected = candidate.selected_staff_subsidy_case
            if selected is not None:
                if not any(item.case_no == selected for item in cases):
                    raise ValueError('staff_subsidy_case_selection_invalid')
                case_no = selected
            elif len(cases) == 1:
                case_no = cases[0].case_no
            elif cases:
                raise ValueError('staff_subsidy_multiple_same_month_cases')
            else:
                if source['transaction_date'] is None:
                    raise ValueError('bank_transaction_date_missing')
                raise ValueError('due_date_missing' if missing_due_date else 'outgoing_staff_payout_month_no_match')
        scheme = 'advance' if candidate.classification_type is FinanceClassificationType.CLIENT_SUBSIDY_RETURN else 'split'
        state = MySqlAccountingWorkspaceState(connection)
        if for_update:
            state.lock_arrangement_case(case_no)
            with connection.cursor() as cursor:
                for table in ('client_finance_accounts','payroll_case_accounts','scheduling_aggregates',
                              'government_subsidy_amount_controls','historical_service_day_projections'):
                    cursor.execute(f'SELECT case_no FROM {table} WHERE case_no=%s FOR UPDATE', (case_no,))
                    cursor.fetchall()
        plan = state.subsidy_plan(case_no, for_update=for_update)
        if scheme == 'advance':
            pending = replace(pending, verified_subsidy_case_no=case_no)
        if state.arrangement(case_no, for_update=for_update).direct_confirmed:
            raise ValueError("subsidy_direct_arrangement_active")
        if plan.selected_scheme is None:
            raise ValueError("subsidy_scheme_selection_required")
        if plan.selected_scheme != scheme:
            raise ValueError('subsidy_confirmation_plan_conflict')
        case = build_accounting_workspace(connection).query(case_no, for_update=for_update)
        if scheme == 'split' and '補助' not in (source.get('memo') or '') and not (
                case.subsidy_ntd is not None and case.subsidy_ntd > 0 and case.staff_receivable_ntd is not None):
            raise ValueError('staff_subsidy_purpose_unconfirmed')
        handoff = query_subsidy_payable_handoff(connection, case_no, proposed_scheme=scheme, bank_candidate=True)
        preflight = SubsidyConfirmationPreflight(case_no, scheme, plan.version, case.subsidy_ntd, case.scheme_case_total_ntd,
            candidate.target_identities[0] if len(candidate.target_identities) == 1 else '')
        pending = replace(pending, subsidy_preflight=preflight)
        if case.subsidy_ntd == 0:
            raise ValueError('subsidy_amount_not_positive')
        if not handoff.service_completed:
            raise ValueError('subsidy_service_not_completed')
        reason = handoff.client_subsidy_reason if scheme == 'advance' else handoff.staff_subsidy_reason
        if reason:
            raise ValueError(reason)
        if source['transaction_date'] is None:
            raise ValueError('bank_transaction_date_missing')
        if source.get('currency') is not None and str(source['currency']).upper() not in {'TWD','NTD'}:
            raise ValueError('bank_currency_not_twd')
        with connection.cursor() as cursor:
            frozen = _subsidy_plan_freeze_state(cast(DictCursor, cursor), case_no, None, lock=for_update)
        if scheme == 'advance':
            from infrastructure.mysql.client_difference_repository import query_subsidy_return_obligations

            with connection.cursor() as cursor:
                refunds = query_subsidy_return_obligations(cursor, case_no, include_cancelled=True, lock=for_update)
                if len(refunds) > 1:
                    raise ValueError('subsidy_return_lineage_ambiguous')
                existing = refunds and refunds[0]['status'] != 'cancelled'
                cancelled = refunds[0] if refunds and not existing else None
                requires_review = frozen or cancelled is not None
                may_establish_only_refund = (
                    not existing and requires_review and case.subsidy_ntd is not None and case.subsidy_ntd > 0
                    and _has_verified_advance_cash(case)
                    and _only_self_pay_funding(cast(DictCursor, cursor), case_no, lock=for_update, require_paid=frozen)
                )
            if not existing and _has_positive_staff_subsidy_portions(case):
                raise ValueError('subsidy_confirmation_plan_conflict')
            if not existing and (not requires_review or may_establish_only_refund):
                if requires_review:
                    pending = replace(pending, subsidy_preflight=replace(
                        preflight, requires_single_row_confirmation=True,
                    ))
                return _preview_new_refund(connection, pending, source, case, cancelled=cancelled)
            ready = _resolve_client_subsidy_return(connection, pending)
        else:
            with connection.cursor() as cursor:
                cursor.execute("SELECT o.obligation_identity,EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) has_installments "
                    "FROM staff_obligations o WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled'", (case_no,))
                roots = tuple(cursor.fetchall())
            if len(roots) == 1 and not roots[0]['has_installments'] and not frozen:
                return _preview_staff_split(connection, pending, source, case, roots[0]['obligation_identity'])
            ready = _resolve_staff_payout(connection, pending)
        if plan.selected_scheme == scheme and ready.disposition is FinanceImportDisposition.CREATE:
            ready = replace(ready, subsidy_preflight=replace(ready.subsidy_preflight, existing_confirmed_payable=True))
        return _annotate(ready, case)
    except ValueError as error:
        preflight = pending.subsidy_preflight
        return replace(pending, pending_reason=str(error),
            subsidy_preflight=replace(preflight, blocker=str(error)) if preflight else None)


def _annotate(candidate, case, owner_fingerprint=None):
    preflight = candidate.subsidy_preflight
    if preflight.proposed_refund is not None:
        preflight = replace(preflight, payable_amount_ntd=preflight.proposed_refund.amount.amount,
            payable_due_date=preflight.proposed_refund.due_date.isoformat())
    elif not preflight.staff_confirm_split and candidate.disposition is FinanceImportDisposition.CREATE and not preflight.confirmation_only:
        selected = [item for item in (*case.client_items,*case.staff_items) if item.identity in candidate.target_identities]
        if preflight.scheme == 'split':
            portions = [p for item in selected for p in item.funding_portions if p.funding_kind == 'subsidy']
            if portions and all(p.remaining_ntd is not None for p in portions):
                dates = {p.due_date for p in portions}
                preflight = replace(preflight, payable_amount_ntd=sum(p.remaining_ntd for p in portions),
                    payable_due_date=next(iter(dates)).isoformat() if len(dates)==1 and None not in dates else None)
        elif selected:
            dates = {p.due_date for p in selected}
            preflight = replace(preflight, payable_amount_ntd=sum(p.remaining_ntd for p in selected),
                payable_due_date=next(iter(dates)) if len(dates)==1 else None)
    if candidate.disposition is FinanceImportDisposition.BUSINESS_PENDING and candidate.pending_reason:
        preflight = replace(preflight, blocker=candidate.pending_reason)
    candidate = replace(candidate, subsidy_preflight=preflight)
    return replace(candidate, decision_facts_fingerprint=fingerprint_payload({
        'row': candidate.row_identity, 'canonical_version': candidate.canonical_fact_version,
        'classification': candidate.classification_type.value,
        'case': preflight.case_no, 'plan_version': preflight.plan_version,
        'subsidy': case.subsidy_ntd, 'total': case.scheme_case_total_ntd,
        'customer_due': case.customer_amount_ntd, 'customer_paid': case.customer_paid_ntd,
        'staff': [(item.identity, item.version, item.expected_ntd, item.actual_ntd, item.due_date) for item in case.staff_items],
        'client': [(item.identity, item.version, item.expected_ntd, item.actual_ntd, item.due_date) for item in case.client_items],
        'owner': owner_fingerprint,
    }))


def _preview_new_refund(connection, candidate, source, case, *, cancelled=None):
    from domains.client_finance.obligation_planning import confirmed_subsidy_return_plan
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType, ClientRefundPurpose
    from infrastructure.mysql.client_refund_reversal_repository import MySqlClientRefundReversalRepository
    from subsystems.client_finance.client_refund_reversal_workflow import ClientRefundReversalSelection, ClientRefundReversalWorkflow, ClientRefundReversalError
    from infrastructure.mysql.finance_import_owning_domain_composite import BorrowedTransactionUnitOfWork, _is_same_month
    with connection.cursor() as cursor:
        cursor.execute('SELECT COALESCE(actual_end_date,end_date) completed_on FROM orders WHERE case_no=%s', (case.case_no,))
        order = cursor.fetchone()
    if not order or order['completed_on'] is None:
        raise ValueError('subsidy_service_end_missing')
    proposed = confirmed_subsidy_return_plan(case.case_no, MoneyNTD(case.subsidy_ntd), order['completed_on'])
    if cancelled is not None:
        proposed = replace(proposed, obligation_identity=cancelled['obligation_identity'])
    preflight = replace(candidate.subsidy_preflight, proposed_refund=proposed)
    candidate = replace(candidate, subsidy_preflight=preflight)
    if not _is_same_month(source['transaction_date'], proposed.due_date):
        return replace(candidate, pending_reason='outgoing_client_refund_month_no_match', subsidy_preflight=replace(preflight, blocker='outgoing_client_refund_month_no_match'))
    if not 0 <= proposed.amount.amount - candidate.amount.amount <= 100:
        return replace(candidate, pending_reason='outgoing_client_refund_amount_mismatch', subsidy_preflight=replace(preflight, blocker='outgoing_client_refund_amount_mismatch'))
    selection = ClientRefundReversalSelection(case.case_no, ClientFinanceCorrectionType.REFUND,
        ClientRefundPurpose.SUBSIDY_RETURN, bank_fact_identities=(str(source['id']),), obligation_identities=(proposed.obligation_identity,))
    workflow = ClientRefundReversalWorkflow(MySqlClientRefundReversalRepository(connection,
        preview_refund_classification='client_subsidy_return', proposed_subsidy_return=proposed), BorrowedTransactionUnitOfWork)
    try:
        preview = workflow.preview(selection, CorrelationId('subsidy-preflight:' + str(source['id'])))
    except ClientRefundReversalError as error:
        if error.error.category.value != 'domain_blocked':
            from subsystems.finance_import.import_workflow import FinanceImportWorkflowError
            raise FinanceImportWorkflowError(error.error) from error
        return replace(candidate, pending_reason=error.error.code,
            subsidy_preflight=replace(preflight, blocker=error.error.code))
    ready = replace(candidate, disposition=FinanceImportDisposition.CREATE,
        target_identities=(proposed.obligation_identity,), available_actions=('reconcile',), pending_reason=None)
    owner_fingerprint = preview.fingerprint.value
    if cancelled is not None:
        owner_fingerprint = fingerprint_payload({
            'refund_preview': owner_fingerprint, 'cancelled_event': cancelled['current_event_id'],
        }).value
    return _annotate(ready, case, owner_fingerprint)


def _preview_staff_split(connection, candidate, source, case, identity):
    from domains.staff_payables.reconciliation import (
        StaffPayoutEventType,
        is_within_staff_payout_transfer_fee_limit,
    )
    from infrastructure.mysql.staff_payout_repository import MySqlStaffPayoutRepository
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutSelection, StaffPayoutReconciliationWorkflow, StaffPayoutReconciliationError, StaffSubsidySplit
    from infrastructure.mysql.finance_import_owning_domain_composite import BorrowedTransactionUnitOfWork, _is_same_month
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (str(source['id']),), (identity,), confirm_subsidy_split=True)
    try:
        preview = StaffPayoutReconciliationWorkflow(MySqlStaffPayoutRepository(connection), BorrowedTransactionUnitOfWork).preview(
            selection, CorrelationId('subsidy-preflight:' + str(source['id'])))
    except StaffPayoutReconciliationError as error:
        if error.error.category.value not in {'domain_blocked', 'conflict'}:
            from subsystems.finance_import.import_workflow import FinanceImportWorkflowError
            raise FinanceImportWorkflowError(error.error) from error
        raise ValueError(error.error.code) from error
    split = cast(StaffSubsidySplit, preview.subsidy_split)
    due = next(p.due_date for p in split.installments if p.funding_kind == 'subsidy')
    if not _is_same_month(source['transaction_date'], due):
        raise ValueError('outgoing_staff_payout_month_no_match')
    if not is_within_staff_payout_transfer_fee_limit(split.subsidy_remaining_ntd, candidate.amount.amount):
        raise ValueError('staff_payout_amount_mismatch')
    ready = replace(candidate, disposition=FinanceImportDisposition.CREATE, target_identities=(identity,),
        available_actions=('reconcile',), pending_reason=None,
        evidence=tuple(sorted({
            *(item for item in candidate.evidence if item != STAFF_FUNDING_SEGMENT_CLIENT_EVIDENCE),
            STAFF_FUNDING_SEGMENT_SUBSIDY_EVIDENCE,
        })),
        subsidy_preflight=replace(candidate.subsidy_preflight, staff_confirm_split=True,
            payable_amount_ntd=split.subsidy_remaining_ntd, payable_due_date=due.isoformat() if due else None))
    return _annotate(ready, case, preview.fingerprint.value)


def apply_subsidy_confirmation(connection, candidate, context):
    """Use a previously fresh-read plan under the original outer UoW; never commit."""
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    preflight = candidate.subsidy_preflight
    state = MySqlAccountingWorkspaceState(connection)
    state.lock_arrangement_case(preflight.case_no)
    with connection.cursor() as cursor:
        for table in ('client_finance_accounts', 'payroll_case_accounts'):
            cursor.execute(f'SELECT case_no FROM {table} WHERE case_no=%s FOR UPDATE', (preflight.case_no,))
            cursor.fetchall()
    # Apply rebuilt and compared the complete plan while holding these owner
    # locks. Do not compare the original whole-case snapshot again after a
    # preceding row's legitimate confirmation/establishment/settlement.
    current = state.subsidy_plan(preflight.case_no, for_update=True)
    if current.version != preflight.plan_version and current.selected_scheme != preflight.scheme:
        raise ValueError('subsidy_confirmation_version_changed')
    if state.arrangement(preflight.case_no, for_update=True).direct_confirmed:
        raise ValueError('subsidy_direct_arrangement_active')
    if preflight.proposed_refund is not None:
        persist_confirmed_refund(connection, preflight.case_no, preflight.proposed_refund,
            context.actor, context.idempotency_key, context.correlation_id, candidate.row_identity)


def persist_confirmed_refund(connection, case_no, plan, actor, key, correlation, source, *, advance_version=True):
    from hashlib import sha256
    from domains.client_finance.obligation_planning import ClientFinanceTermsCandidate, ClientSettlementProjection
    from infrastructure.mysql.client_finance_terms_writer import persist_client_finance_terms_impact, persist_subsidy_return_plan
    from subsystems.orders.terms_workflow import ClientFinanceImpactPersistenceCommand
    with connection.cursor() as cursor:
        cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (case_no,))
        account = cursor.fetchone()
        if account is None:
            raise ValueError('client_finance_bootstrap_required')
        fingerprint = fingerprint_payload({'case':case_no,'amount':plan.amount.amount,'due':plan.due_date.isoformat()})
        candidate = ClientFinanceTermsCandidate(case_no, int(account['aggregate_version']), int(account['aggregate_version'])+int(advance_version),
            (), (), ClientSettlementProjection(False,False,fingerprint), (), fingerprint, subsidy_return_plan=plan)
        command = ClientFinanceImpactPersistenceCommand(candidate,
            IdempotencyKey('confirmed-subsidy:' + sha256((key.value + ':' + case_no).encode()).hexdigest()),
            actor, '依已確認補助來源承接客戶退款', correlation, 'subsidy-confirmation', source)
        if advance_version:
            persist_client_finance_terms_impact(cursor, command)
        else:
            persist_subsidy_return_plan(cursor, command)


def _preview_unpaid_primary_installments(
    cursor: DictCursor,
    roots: tuple[Mapping[str, Any], ...],
    case: CaseAccounting,
    completed_on: date,
    items: dict[str, StaffAccountingItem],
    schedules: dict[str, tuple[StaffFundingPortion, ...]],
    *,
    for_update: bool,
) -> tuple[tuple[SubsidyPlanStaffInstallments, ...], str | None]:
    from infrastructure.mysql.payroll_installments import is_unpaid_client_only_installment

    cursor.execute(
        "SELECT p.obligation_identity,p.staff_id,"
        "(SELECT COUNT(DISTINCT d.work_date) FROM staff_schedule d "
        "WHERE d.case_no=p.case_no AND d.staff_id=p.staff_id AND d.assignment_id=p.assignment_id "
        "AND d.effective_marker=1 AND d.is_work_day=1) AS service_days,"
        "(SELECT SUM(COALESCE(d.service_hours_override,o.service_hours_per_day)) FROM staff_schedule d "
        "WHERE d.case_no=p.case_no AND d.staff_id=p.staff_id AND d.assignment_id=p.assignment_id "
        "AND d.effective_marker=1 AND d.is_work_day=1) AS service_hours "
        "FROM staff_obligations p JOIN orders o ON o.case_no=p.case_no "
        "WHERE p.case_no=%s AND p.obligation_kind='service_pay' AND p.status='open'",
        (case.case_no,),
    )
    by_identity = {str(row["obligation_identity"]): row for row in cursor.fetchall()}
    if set(items) != set(by_identity) or any(item.settled or item.expected_ntd <= 0 for item in items.values()):
        return (), "staff_subsidy_primary_service_missing"
    totals: dict[int, int] = {}
    measures: dict[int, tuple[Decimal, int]] = {}
    for identity, item in items.items():
        row = by_identity[identity]
        staff = int(row["staff_id"])
        hours, days = measures.get(staff, (Decimal(0), 0))
        count, duration = row["service_days"], row["service_hours"]
        if not count or not duration:
            return (), "staff_subsidy_primary_service_missing"
        measures[staff] = (hours + Decimal(str(duration)), days + int(count))
        totals[staff] = totals.get(staff, 0) + item.expected_ntd
        if schedules[identity] and not is_unpaid_client_only_installment(
            cursor, identity, item.expected_ntd, for_update=for_update,
        ):
            return (), "staff_installment_funding_unconfirmed"
    try:
        allocations = allocate_primary_staff_subsidy(int(case.subsidy_ntd or 0), measures, totals)
    except ValueError as error:
        return (), str(error)
    result = []
    for root in roots:
        identity = str(root["obligation_identity"])
        staff = int(by_identity[identity]["staff_id"])
        total = items[identity].expected_ntd
        share = min(total, allocations[staff])
        allocations[staff] -= share
        portions = confirmed_subsidy_installments(total, share, root["due_date"], completed_on)
        result.append(SubsidyPlanStaffInstallments(identity, portions, bool(schedules[identity])))
    return tuple(result), None


def _preview_multi_staff_installments(
    cursor: Cursor,
    roots: tuple[Mapping[str, Any], ...],
    case: CaseAccounting,
    completed_on: date,
    *,
    for_update: bool,
    bank_candidate: bool,
) -> tuple[tuple[SubsidyPlanStaffInstallments, ...], str | None]:
    from infrastructure.mysql.payroll_installments import is_unpaid_client_only_installment
    from infrastructure.mysql.staff_payout_repository import query_staff_funding_portions

    missing_allocation = '請先核對各月嫂應付並指定各自的補助分攤，使分攤合計等於本案補助額'
    items = {item.identity: item for item in case.staff_items if item.direction == 'payable' and item.summary_included}
    identities = {str(root['obligation_identity']) for root in roots}
    if identities != items.keys() or sum(item.expected_ntd for item in items.values()) != case.staff_receivable_ntd:
        return (), missing_allocation

    plans = []
    fully_funded = case.full_subsidy and case.subsidy_ntd == case.staff_receivable_ntd
    schedules = {
        identity: query_staff_funding_portions(
            cursor, identity, lock=for_update, settled_total=item.actual_ntd, amount_total=item.expected_ntd,
        )
        for identity, item in items.items()
    }
    if any(portion.remaining_ntd is None for schedule in schedules.values() for portion in schedule):
        return (), 'staff_installment_funding_unconfirmed'
    if (not bank_candidate and not fully_funded and case.subsidy_ntd and case.subsidy_ntd > 0
            and all(not item.has_payment and item.actual_ntd == 0 for item in items.values())
            and not any(p.funding_kind == 'subsidy' and p.amount_ntd > 0
                        for schedule in schedules.values() for p in schedule)):
        return _preview_unpaid_primary_installments(
            cast(DictCursor, cursor), roots, case, completed_on, items, schedules, for_update=for_update,
        )
    for root in roots:
        identity = str(root['obligation_identity'])
        item = items[identity]
        existing = schedules[identity]
        replace_client_only = (
            fully_funded and bool(existing) and not bank_candidate
            and is_unpaid_client_only_installment(cursor, identity, item.expected_ntd, for_update=for_update)
        )
        if replace_client_only or (fully_funded and not existing and not item.has_payment and item.actual_ntd == 0):
            portions = confirmed_subsidy_installments(item.expected_ntd, item.expected_ntd, root['due_date'], completed_on)
        elif existing:
            portions = tuple(PayrollInstallment(p.funding_kind, p.amount_ntd, p.due_date) for p in existing)
        else:
            return (), missing_allocation
        plans.append(SubsidyPlanStaffInstallments(identity, portions, replace_client_only))

    if sum(p.amount for plan in plans for p in plan.portions if p.funding_kind == 'subsidy') != case.subsidy_ntd:
        return (), missing_allocation
    return tuple(plans), None


def _has_positive_staff_subsidy_portions(case: CaseAccounting) -> bool:
    return any(portion.funding_kind == 'subsidy' and portion.amount_ntd > 0
               for item in case.staff_items for portion in item.funding_portions)


def _has_verified_advance_cash(
    case: CaseAccounting, *, proven_general_refund_ntd: int | None = None,
) -> bool:
    evidence = case.reconciled_subsidy_evidence
    return bool(
        case.historical_marker is None and evidence is not None and not evidence.ambiguous
        and not (evidence.staff_payouts or evidence.customer_refunds)
        and case.scheme_case_total_ntd is not None
        and case.scheme_case_total_ntd > 0
        and (
            evidence.customer_received == case.scheme_case_total_ntd
            or (
                evidence.customer_received > case.scheme_case_total_ntd
                and proven_general_refund_ntd == evidence.customer_received - case.scheme_case_total_ntd
            )
        )
    )


def _only_self_pay_funding(
    cursor: DictCursor, case_no: str, *, lock: bool, require_paid: bool = True,
) -> bool:
    from infrastructure.mysql.accounting_freeze import has_only_verified_self_pay_funding

    return has_only_verified_self_pay_funding(cursor, case_no, lock=lock, require_paid=require_paid)


def _subsidy_plan_freeze_state(
    cursor: DictCursor,
    case_no: str,
    handoff_reason: str | None,
    *,
    lock: bool,
    previous_scheme: str | None = None,
    scheme: str | None = None,
) -> bool:
    from infrastructure.mysql.accounting_freeze import (
        is_case_accounting_intervened,
        is_subsidy_plan_accounting_frozen,
    )

    if is_subsidy_plan_accounting_frozen(cursor, case_no, lock=lock):
        return True
    switching_existing_scheme = previous_scheme is not None and scheme is not None and previous_scheme != scheme
    return (handoff_reason is not None or switching_existing_scheme) and is_case_accounting_intervened(
        cursor, case_no, lock=lock,
    )


def preview_manual_subsidy_plan(
    connection: Any, case_no: str, scheme: str, version: int, *,
    for_update: bool = False, bank_candidate: bool = False, require_effective_scheme: bool = False,
    allow_unpaid_refund_adjustment: bool = False,
) -> SubsidyPlanPreview:
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace, query_proven_general_refund_ntd, query_subsidy_payable_handoff
    from subsystems.finance_import.accounting_workspace import SubsidyPlanPayable, has_pending_subsidy_return
    from domains.client_finance.obligation_planning import confirmed_subsidy_return_plan
    from infrastructure.mysql.payroll_installments import is_unpaid_client_only_installment, query_subsidy_completion_date
    from infrastructure.mysql.staff_payout_repository import _funding_settlements
    if for_update and scheme == "split":
        from infrastructure.mysql.client_subsidy_obligation_writer import lock_subsidy_coverage_account

        with connection.cursor() as cursor:
            lock_subsidy_coverage_account(cursor, case_no)
    case = build_accounting_workspace(connection).query(case_no, for_update=for_update)
    progress = getattr(case, "collection_progress", None)
    if progress is not None and progress.no_subsidy_required:
        blocker = "subsidy_plan_not_required"
        return SubsidyPlanPreview(
            case_no, scheme, version, case.subsidy_ntd, case.staff_receivable_ntd, True,
            (), blocker, fingerprint_payload({
                "case": case_no, "scheme": scheme, "version": version, "subsidy": case.subsidy_ntd, "blocker": blocker,
            }),
        )
    from domains.finance_import.statement_archive import proves_historical_full_customer_advance

    evidence = getattr(case, 'reconciled_subsidy_evidence', None)
    historical_paid_advance = (
        scheme == 'advance' and getattr(case, 'historical_stages', False) and evidence is not None
        and proves_historical_full_customer_advance(
            case.scheme_case_total_ntd, case.subsidy_ntd, case.customer_amount_ntd, evidence,
        )
    )
    full_subsidy = getattr(case, 'full_subsidy_eligibility', None) is True and not historical_paid_advance
    has_staff_subsidy_portions = _has_positive_staff_subsidy_portions(case)
    from infrastructure.mysql.payroll_installments import preview_obsolete_subsidy_portions

    handoff = query_subsidy_payable_handoff(connection, case_no, proposed_scheme=scheme, bank_candidate=bank_candidate)
    previous_scheme = getattr(getattr(case, 'subsidy_plan', None), 'selected_scheme', None)
    obsolete_portions = ()
    if (scheme in {'advance', 'direct'} and previous_scheme in {'split', scheme}
            and handoff.service_completed and not bank_candidate and not require_effective_scheme
            and has_staff_subsidy_portions and not full_subsidy
            and not (evidence and (evidence.ambiguous or evidence.staff_payouts or evidence.customer_refunds))):
        stale = preview_obsolete_subsidy_portions(case)
        if stale:
            with connection.cursor() as cursor:
                if _only_self_pay_funding(cast(DictCursor, cursor), case_no, lock=for_update, require_paid=False):
                    actuals = {item.identity: item.actual_ntd for item in case.staff_items}
                    for portion in stale:
                        paid, unconfirmed = _funding_settlements(cursor, portion.identity)
                        if unconfirmed or paid['subsidy'] != 0 or paid['client'] != actuals[portion.identity]:
                            break
                    else:
                        obsolete_portions = stale
    has_subsidy_cash_conflict = (has_staff_subsidy_portions and not obsolete_portions) or bool(
        evidence is not None
        and (evidence.government_received or evidence.staff_payouts or evidence.customer_refunds)
    )
    if require_effective_scheme and case.historical_marker is not None:
        blocker = 'historical_accounting_already_marked'
    elif require_effective_scheme and case.scheme != scheme:
        blocker = 'subsidy_confirmation_evidence_changed'
    elif full_subsidy and scheme == 'advance':
        blocker = 'full_subsidy_advance_not_allowed'
    elif full_subsidy and (
        not case.full_subsidy
        or ((cash := getattr(case, 'full_subsidy_client_cash', None)) is not None and not cash.reconciled)
    ):
        blocker = 'full_subsidy_scheme_source_conflict'
    elif scheme == 'direct':
        if full_subsidy and (
            has_subsidy_cash_conflict
            or any(item.actual_ntd > 0 for item in case.staff_items)
        ):
            blocker = 'full_subsidy_direct_not_ready'
        elif has_subsidy_cash_conflict:
            blocker = 'direct_arrangement_subsidy_cash_conflict'
        elif has_pending_subsidy_return(case):
            blocker = 'direct_arrangement_pending_subsidy_return'
        else:
            blocker = None
    elif scheme == 'advance' and has_staff_subsidy_portions and not obsolete_portions:
        blocker = 'subsidy_confirmation_plan_conflict'
    else:
        blocker = None
    payables, refund = (), None
    installments: tuple[SubsidyPlanStaffInstallments, ...] = ()
    only = not handoff.service_completed
    manual_reminder: str | None = None
    isolated_refund = False
    cancelled_event_id: int | None = None
    refund_adjustment_event_id: int | None = None
    original_unpaid_refund_ntd: int | None = None
    with connection.cursor() as cursor:
        completed_on = query_subsidy_completion_date(cursor, case_no, for_update=for_update)
        handoff_reason = (
            handoff.client_subsidy_reason
            if scheme == 'advance'
            else handoff.staff_subsidy_reason
            if scheme == 'split'
            else None
        )
        zero_subsidy_review = getattr(case, "scheme_pending_reason", None) == "zero_subsidy_funding_conflict"
        # A wholly unpaid, already-established advance refund may be reduced to
        # zero by its existing owner. Do not turn other zero-subsidy anomalies
        # into new scheme events or make previously issued cash look unpaid.
        can_reduce_to_zero = (
            zero_subsidy_review and case.subsidy_ntd == 0
            and not (evidence and evidence.government_received)
            and not any(item.subsidy_covered_ntd > 0 for item in case.client_items)
        )
        if (allow_unpaid_refund_adjustment and scheme == previous_scheme == 'advance'
                and not blocker and not only and not getattr(case, 'historical_stages', False)
                and getattr(case, 'historical_marker', None) is None
                and not getattr(getattr(case, 'arrangement', None), 'direct_confirmed', False)
                and ((case.scheme == 'advance' and not case.scheme_conflict) or can_reduce_to_zero)
                and case.subsidy_pending_reason is None
                and not has_staff_subsidy_portions
                and not any((getattr(case, 'cash_by_flow', None) or {}).get(flow, 0) > 0 for flow in ('PT', 'RT'))
                and not (evidence and (evidence.staff_payouts or evidence.customer_refunds or evidence.ambiguous))
                and case.subsidy_ntd is not None and case.scheme_case_total_ntd is not None
                and 0 <= case.subsidy_ntd <= case.scheme_case_total_ntd
                and (case.funding is None or case.staff_receivable_ntd is None
                     or case.funding.total_ntd == case.staff_receivable_ntd)
                # The only permitted exception to new-refund handoff is a known
                # advance still backed by at least the corrected gross receipts.
                # This covers a genuine post-shortening historical cash excess,
                # without using a stale plan to authorize a new subsidy payout.
                and (not handoff_reason or (evidence and evidence.customer_received >= case.scheme_case_total_ntd))
                and not bank_candidate and not require_effective_scheme):
            from infrastructure.mysql.client_difference_repository import query_unpaid_subsidy_return_adjustment

            existing = query_unpaid_subsidy_return_adjustment(
                cursor, case_no, case.subsidy_ntd, for_update=for_update,
            )
            if existing is not None:
                payables = (SubsidyPlanPayable(existing['obligation_identity'], 'client', case.subsidy_ntd,
                                              existing['due_date'].isoformat()),)
                refund_adjustment_event_id = int(existing['current_event_id'])
                original_unpaid_refund_ntd = int(existing['nominal'])
        if zero_subsidy_review and refund_adjustment_event_id is None:
            blocker = blocker or "zero_subsidy_funding_conflict"
        if refund_adjustment_event_id is None and not blocker and not bank_candidate and _subsidy_plan_freeze_state(
            cast(DictCursor, cursor), case_no, handoff_reason, lock=for_update,
            previous_scheme=previous_scheme, scheme=scheme,
        ):
            only = True
            manual_reminder = ACCOUNTING_FREEZE_REMINDER
            proven_general_refund_ntd = (
                query_proven_general_refund_ntd(connection, case_no)
                if (scheme == 'advance' and evidence is not None
                    and case.scheme_case_total_ntd is not None
                    and evidence.customer_received > case.scheme_case_total_ntd)
                else None
            )
            if (scheme == 'advance' and handoff.service_completed and handoff_reason is None
                    and case.subsidy_ntd is not None and case.subsidy_ntd > 0
                    and not has_pending_subsidy_return(case)
                    and (not has_staff_subsidy_portions or bool(obsolete_portions))
                    and _has_verified_advance_cash(case, proven_general_refund_ntd=proven_general_refund_ntd)
                    and _only_self_pay_funding(cast(DictCursor, cursor), case_no, lock=for_update)):
                only = False
                isolated_refund = True
        subsidy_ntd = case.subsidy_ntd
        staff_total_ntd = case.staff_receivable_ntd
        if (refund_adjustment_event_id is None and not blocker and not only
                and scheme != 'direct' and subsidy_ntd != 0):
            blocker = handoff.client_subsidy_reason if scheme == 'advance' else handoff.staff_subsidy_reason
            if not blocker and completed_on is None:
                blocker = 'subsidy_service_end_missing'
            if not blocker and scheme == 'advance' and getattr(case, 'historical_marker', None) is not None:
                blocker = 'historical_accounting_already_marked'
            if subsidy_ntd is None:
                blocker = blocker or '案件總額或正式補助金額來源待確認。'
            elif not blocker and completed_on is not None and scheme == 'advance':
                from infrastructure.mysql.client_difference_repository import (
                    query_subsidy_return_obligations,
                    query_subsidy_return_settlement_state,
                )

                refunds = query_subsidy_return_obligations(cursor, case_no, include_cancelled=True, lock=for_update)
                if len(refunds) > 1:
                    blocker = 'subsidy_return_lineage_ambiguous'
                elif not refunds or refunds[0]['status'] == 'cancelled':
                    if refunds and not _only_self_pay_funding(
                            cast(DictCursor, cursor), case_no, lock=for_update, require_paid=False):
                        blocker = 'subsidy_advance_settlement_ambiguous'
                    else:
                        refund = confirmed_subsidy_return_plan(case_no, MoneyNTD(subsidy_ntd), completed_on)
                        if refunds:
                            refund = replace(refund, obligation_identity=refunds[0]['obligation_identity'])
                            cancelled_event_id = int(refunds[0]['current_event_id'])
                        payables = (SubsidyPlanPayable(
                            refund.obligation_identity, 'client', refund.amount.amount, refund.due_date.isoformat(),
                        ),)
                elif (
                    refunds[0]['status'] == 'open'
                    and int(refunds[0]['amount_due_ntd']) != int(subsidy_ntd)
                    and not case.scheme_conflict
                    and not full_subsidy
                    and not case.full_subsidy
                    and int(subsidy_ntd) > 0
                ):
                    cursor.execute("SELECT status FROM orders WHERE case_no=%s", (case_no,))
                    order_row = cursor.fetchone()
                    if order_row and order_row['status'] != '訂單取消':
                        identity = refunds[0]['obligation_identity']
                        settlement = query_subsidy_return_settlement_state(cursor, identity)
                        if (
                            settlement['paid'] == 0
                            and settlement['recovered'] == 0
                            and settlement['noncash'] == 0
                            and settlement['amount_mode'] != 'manual'
                        ):
                            refund = replace(
                                confirmed_subsidy_return_plan(case_no, MoneyNTD(subsidy_ntd), completed_on),
                                obligation_identity=identity,
                            )
                            payables = (SubsidyPlanPayable(
                                refund.obligation_identity, 'client', refund.amount.amount, refund.due_date.isoformat(),
                            ),)
            elif not blocker and scheme == 'split' and staff_total_ntd is None:
                blocker = 'staff_subsidy_split_selection_invalid'
            elif not blocker and completed_on is not None and scheme == 'split' and staff_total_ntd is not None:
                cursor.execute("SELECT o.obligation_identity,o.due_date,EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) has_installments "
                    "FROM staff_obligations o WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled' "
                    "ORDER BY o.obligation_identity" + (" FOR UPDATE" if for_update else ""), (case_no,))
                roots = tuple(cursor.fetchall())
                replace_unpaid_client_only = bool(
                    not bank_candidate and len(roots) == 1 and roots[0]['has_installments']
                    and is_unpaid_client_only_installment(
                        cursor, roots[0]['obligation_identity'], staff_total_ntd,
                        for_update=for_update))
                if len(roots) == 1 and (not roots[0]['has_installments'] or replace_unpaid_client_only):
                    staff_identity = roots[0]['obligation_identity']
                    portions = confirmed_subsidy_installments(staff_total_ntd, subsidy_ntd,
                        roots[0]['due_date'], completed_on)
                    paid, unconfirmed = _funding_settlements(cursor, staff_identity)
                    actual = sum(item.actual_ntd for item in case.staff_items if item.identity == staff_identity)
                    if unconfirmed or sum(paid.values()) != actual or any(paid[p.funding_kind] > p.amount for p in portions):
                        blocker = 'staff_installment_funding_unconfirmed'
                    else:
                        installments = (SubsidyPlanStaffInstallments(staff_identity, portions, replace_unpaid_client_only),)
                elif len(roots) > 1:
                    installments, blocker = _preview_multi_staff_installments(
                        cursor, roots, case, completed_on, for_update=for_update, bank_candidate=bank_candidate,
                    )
                elif not roots:
                    blocker = 'staff_subsidy_split_selection_invalid'
                payables = tuple(
                    SubsidyPlanPayable(plan.identity, 'staff:' + p.funding_kind,
                        p.amount, p.due_date.isoformat() if p.due_date else None)
                    for plan in installments for p in plan.portions
                )
    fingerprint_source = {'case':case_no,'scheme':scheme,'version':version,
        'S':case.subsidy_ntd,'T':case.staff_receivable_ntd,'only':only,
        'payables':[(p.identity,p.recipient,p.amount_ntd,p.due_date) for p in payables],
        'sources':[(p.identity,p.version,p.expected_ntd,p.actual_ntd,p.due_date) for p in (*case.client_items,*case.staff_items)],
        'blocker':blocker,
        'replace_unpaid_client_only':[plan.identity for plan in installments if plan.replace_unpaid_client_only]}
    if refund_adjustment_event_id is not None:
        fingerprint_source['refund_adjustment_event_id'] = refund_adjustment_event_id
        fingerprint_source['original_unpaid_refund_ntd'] = original_unpaid_refund_ntd
    if blocker or not handoff.service_completed or (scheme == 'advance' and handoff_reason is not None):
        obsolete_portions = ()
    if obsolete_portions:
        fingerprint_source['obsolete_staff_subsidy_portions'] = [
            (p.identity, p.amount_ntd, p.due_date.isoformat() if p.due_date is not None else None)
            for p in obsolete_portions
        ]
    if cancelled_event_id is not None:
        fingerprint_source['cancelled_refund_event_id'] = cancelled_event_id
    if isolated_refund:
        fingerprint_source['isolated_refund'] = True
    if manual_reminder is not None:
        fingerprint_source['manual_adjustment_reminder'] = manual_reminder
    fingerprint = fingerprint_payload(fingerprint_source)
    return SubsidyPlanPreview(case_no,scheme,version,case.subsidy_ntd,case.staff_receivable_ntd,only,
        payables,blocker,fingerprint,refund,installments,
        manual_adjustment_reminder=manual_reminder, refund_adjustment_event_id=refund_adjustment_event_id,
        original_unpaid_refund_ntd=original_unpaid_refund_ntd, isolated_refund=isolated_refund,
        obsolete_staff_subsidy_portions=obsolete_portions)


def persist_previewed_staff_installments(cursor: Cursor, preview: SubsidyPlanPreview) -> None:
    from infrastructure.mysql.payroll_installments import establish_confirmed_subsidy_installments

    for plan in preview.installments:
        establish_confirmed_subsidy_installments(
            cursor, plan.identity, plan.portions, replace_unpaid_client_only=plan.replace_unpaid_client_only,
        )


def apply_manual_subsidy_plan(connection: Any, preview: SubsidyPlanPreview, actor: str, key: str) -> None:
    from shared_kernel.identities import ActorContext
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady

    if preview.blocker in {"subsidy_plan_not_required", "zero_subsidy_funding_conflict"}:
        raise ArrangementNotReady(preview.blocker)
    if preview.refund_adjustment_event_id is not None:
        from infrastructure.mysql.client_difference_repository import correct_unpaid_subsidy_return

        payable, = preview.payables
        with connection.cursor() as cursor:
            correct_unpaid_subsidy_return(
                cursor, preview.case_no, payable.identity, payable.amount_ntd,
                preview.refund_adjustment_event_id, key, actor,
            )
        return
    if not preview.blocker and preview.obsolete_staff_subsidy_portions:
        from infrastructure.mysql.payroll_installments import retire_obsolete_subsidy_portions

        with connection.cursor() as cursor:
            retire_obsolete_subsidy_portions(cursor, preview.obsolete_staff_subsidy_portions)
    if not preview.blocker and not preview.confirmation_only:
        if preview.refund_plan is not None:
            source = f'{preview.case_no}:manual-plan:{preview.plan_version + 1}'
            persist_confirmed_refund(connection, preview.case_no, preview.refund_plan,
                ActorContext(actor), IdempotencyKey(key), CorrelationId('subsidy-plan:' + preview.case_no), source)
        if preview.installments:
            with connection.cursor() as cursor:
                persist_previewed_staff_installments(cursor, preview)
    if preview.isolated_refund or preview.obsolete_staff_subsidy_portions:
        return
    if not preview.confirmation_only:
        from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion

        with connection.cursor() as cursor:
            reconcile_refund_at_service_completion(cursor, preview.case_no, key='subsidy-plan:' + key,
                actor=actor, reason='正式確認補助方案後重算一般退款')
    from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

    if not preview.blocker:
        with connection.cursor() as cursor:
            sync_unpaid_case_due_dates(cursor, preview.case_no, completed=True, actor=actor)

        if preview.scheme == "split":
            _apply_confirmed_split_coverage(connection, preview.case_no, actor)


def _apply_confirmed_split_coverage(connection: Any, case_no: str, actor: str) -> None:
    from infrastructure.mysql.client_subsidy_obligation_writer import (
        SubsidyCoverageLockContention, attempt_subsidy_coverage, lock_subsidy_coverage_account,
    )
    from subsystems.finance_import.accounting_workspace import AccountingConflict

    with connection.cursor() as cursor:
        if not lock_subsidy_coverage_account(cursor, case_no):
            return
    try:
        attempt_subsidy_coverage(connection, case_no=case_no, actor=actor, reason="confirmed_split_subsidy_plan")
    except SubsidyCoverageLockContention as error:
        raise AccountingConflict("subsidy_coverage_retry_required") from error
