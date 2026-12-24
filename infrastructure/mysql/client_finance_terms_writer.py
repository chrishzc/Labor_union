"""MySQL writer for typed Client Finance impact inside Orders Terms Apply."""

from __future__ import annotations

import json
from dataclasses import asdict, replace

from domains.client_finance.obligation_planning import (
    ClientObligationAction,
    ClientObligationActionKind,
    refund_due_date,
)
from domains.client_finance.reconciliation import PaymentStage
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter
from infrastructure.mysql.client_ledger_allocation_sql import (
    ALLOCATION_REVERSAL_TYPES_SQL,
    SUBSIDY_PAYOUT_TYPES_SQL,
)
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.orders.terms_workflow import (
    ClientFinanceImpactPersistenceCommand,
)
def persist_client_finance_terms_impact(
    cursor, command, *, synchronize_government: bool = True, synchronize_payment_terms: bool = True,
) -> None:
    terms_changed = synchronize_payment_terms and bool(_persist_payment_terms(cursor, command))
    from infrastructure.mysql.client_difference_repository import (
        _stage_snapshot, persist_controlled_client_amount, reconcile_completed_case_refund,
    )
    cancellation = getattr(command.candidate, "cancellation_settlement", None)
    completed_end = None if cancellation else getattr(command, "completion_correction_end_date", None)
    projected_end = None if cancellation else getattr(command, "projected_recalculation_end_date", None)
    formal_end = completed_end or projected_end
    defer_new_refunds = completed_end is None and projected_end is not None
    full_subsidy_settlement = getattr(command.candidate, "full_subsidy_cash_settlement", None)
    defer_refund = formal_end is not None or (
        not cancellation and (full_subsidy_settlement is not None
                              or getattr(command, "defer_refund_until_completion", False))
    )
    before_effective, frozen_identities = (
        _stage_snapshot(cursor, command.candidate.case_no) if formal_end is not None else ({}, set())
    )
    actions = command.candidate.actions
    if not cancellation and not defer_refund:
        actions = _refund_actions_with_effective_end(cursor, command.candidate.case_no, actions)
    refund_dates = {
        action.payment_stage: action.after_due_date for action in actions
        if action.action is ClientObligationActionKind.CREATE_REFUND
    }
    results = {} if cancellation else {
        stage.payment_stage: persist_controlled_client_amount(
            cursor, command, stage.payment_stage.value, stage.amount.amount, stage.due_date,
            create_linked_refund=stage.payment_stage in refund_dates,
            projected_refund_due_date=refund_dates.get(stage.payment_stage),
            defer_case_refund=defer_refund,
        )
        for stage in command.candidate.stage_plans
    }
    controlled={stage for stage,result in results.items() if result[0]}
    controlled_changed=any(result[1] for result in results.values())
    for ordinal, action in enumerate(actions, start=1):
        if action.payment_stage in controlled:
            continue
        if action.action is ClientObligationActionKind.UNCHANGED:
            continue
        if (
            defer_refund
            and action.action is ClientObligationActionKind.CREATE_REFUND
            and action.payment_stage.value in {'deposit', 'first', 'second'}
        ):
            continue
        event_id = _append_obligation_event(cursor, command, action, ordinal)
        _persist_projection(cursor, command, action, event_id)
        if cancellation and action.action is ClientObligationActionKind.CREATE_REFUND:
            from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
            _insert_refund_recipient_snapshot(
                cursor, action.obligation_identity, command.candidate.case_no,
                "amount_correction", require_complete=False,
            )
    if formal_end is not None:
        split = getattr(command.candidate, "split_shortening_coverage_target", None)
        split_self_pay = split[2] if split is not None else getattr(command.candidate, "early_end_split_self_pay_ntd", None)
        non_split = getattr(command.candidate, "early_end_non_split_payable_ntd", None)
        if full_subsidy_settlement is not None:
            split_self_pay = non_split = None
        reconcile_completed_case_refund(
            cursor, command.candidate.case_no, before_effective=before_effective,
            frozen_identities=frozen_identities, key=command.idempotency_key.value,
            actor=command.actor.actor_id, reason=command.reason,
            version=command.candidate.resulting_account_version,
            formal_end_date=formal_end, require_amount_change=full_subsidy_settlement is None,
            force_zero_client_payable=full_subsidy_settlement is not None,
            verified_split_self_pay_ntd=split_self_pay,
            **({"verified_non_split_payable_ntd": non_split} if non_split is not None else {}),
            **({"defer_new_refunds": True} if defer_new_refunds else {}),
        )
    changed = False
    if getattr(command.candidate, "subsidy_return_plan", None) is not None:
        changed = persist_subsidy_return_plan(cursor, command)
    # Terminal subsidy replay has no stage/terms mutation. An already-current
    # controlled result must not emit the same outbox intent again.
    if not command.candidate.actions and not (controlled_changed or terms_changed or changed or cancellation):
        return
    _advance_account_version(cursor, command)
    if cancellation:
        _save_cancellation_settlement(cursor, command, cancellation)
    _append_outbox(cursor, command)
    if cancellation is None and synchronize_government:
        from infrastructure.mysql.government_period_difference_repository import synchronize_government_case_amount
        synchronize_government_case_amount(cursor,command.candidate.case_no,command.idempotency_key.value,command.actor.actor_id,command.reason)
    # Cancellation borrows this writer before Orders saves its terminal facts.
    # The Orders writer synchronizes Government once those final facts exist.


def _refund_actions_with_effective_end(cursor, case_no, actions):
    if not any(action.action is ClientObligationActionKind.CREATE_REFUND for action in actions):
        return actions
    from infrastructure.mysql.accounting_due_date import effective_end_date_sql

    cursor.execute(
        f"SELECT o.actual_end_date,{effective_end_date_sql('o')} AS service_end FROM orders o WHERE o.case_no=%s",
        (case_no,),
    )
    row = cursor.fetchone()
    if not row or row["service_end"] is None:
        return actions
    due = refund_due_date(row["service_end"])
    # The candidate carries the new schedule, which may not have been
    # persisted yet. An already-recorded actual end remains authoritative.
    return tuple(
        replace(action, after_due_date=due)
        if action.action is ClientObligationActionKind.CREATE_REFUND
        and (row["actual_end_date"] is not None or action.after_due_date is None)
        else action for action in actions
    )


def _save_cancellation_settlement(cursor, command, settlement):
    snapshot = asdict(settlement)
    snapshot["processed_on"] = settlement.processed_on.isoformat()
    snapshot["cancellation_event_id"] = command.source_event_id
    cursor.execute("SELECT COALESCE(MAX(id),0) AS entry_id FROM client_ledger_entries WHERE case_no=%s",
                   (command.candidate.case_no,))
    snapshot["cash_entry_id"] = int(cursor.fetchone()["entry_id"])
    snapshot["obligation_identity"] = command.candidate.cancellation_obligation_identity
    if command.candidate.cancellation_cash_difference_requires_review:
        snapshot["cash_difference_requires_review"] = True
    cursor.execute(
        "INSERT INTO client_finance_apply_receipts "
        "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,resulting_account_version,result_snapshot) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (_child_identity(command, "cancellation-receipt", 1), command.candidate.fingerprint.value,
         command.candidate.fingerprint.value, command.candidate.case_no, command.candidate.resulting_account_version,
         _canonical_json({"cancellation_settlement": snapshot})),
    )


def _persist_payment_terms(cursor, command):
    second = next((stage for stage in command.candidate.stage_plans
                   if stage.payment_stage is PaymentStage.SECOND), None)
    terms = command.candidate.payment_terms
    if second is None and terms is None:
        return
    cursor.execute(
        "SELECT policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id "
        "FROM client_payment_terms WHERE case_no=%s FOR UPDATE",
        (command.candidate.case_no,),
    )
    current = cursor.fetchone()
    if current is None:
        raise ValueError("client_finance_bootstrap_required")
    if terms is not None:
        second_due_date = terms.second_payment_due_date
    else:
        assert second is not None
        second_due_date = second.due_date
    values = {
        "client_hourly_rate_ntd": terms.client_hourly_rate.amount if terms is not None else current["client_hourly_rate_ntd"],
        "deposit_service_days": terms.deposit_service_days if terms is not None else current["deposit_service_days"],
        "deposit_due_date": terms.deposit_due_date if terms is not None else current["deposit_due_date"],
        "first_payment_due_date": terms.first_payment_due_date if terms is not None else current["first_payment_due_date"],
        "second_payment_due_date": second_due_date,
    }
    if all(current[name] == value for name, value in values.items()):
        return
    cursor.execute(
        "INSERT INTO client_payment_terms_events "
        "(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,"
        "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (command.candidate.case_no, current["policy_version"],
         values["client_hourly_rate_ntd"], values["deposit_service_days"],
         values["deposit_due_date"], values["first_payment_due_date"], values["second_payment_due_date"],
         command.candidate.expected_account_version,
         f"{command.source_event_family}:{command.source_event_id}:payment-terms",
         _child_identity(command, "payment_terms", 1), command.actor.actor_id, command.reason),
    )
    event_id = int(cursor.lastrowid)
    cursor.execute(
        "UPDATE client_payment_terms SET second_payment_due_date=%s,first_payment_due_date=%s,"
        "deposit_due_date=%s,client_hourly_rate_ntd=%s,deposit_service_days=%s,current_event_id=%s "
        "WHERE case_no=%s AND current_event_id=%s",
        (values["second_payment_due_date"], values["first_payment_due_date"], values["deposit_due_date"],
         values["client_hourly_rate_ntd"], values["deposit_service_days"], event_id,
         command.candidate.case_no, current["current_event_id"]),
    )
    if cursor.rowcount != 1:
        raise ValueError("client_finance_payment_terms_conflict")
    return True


def _append_obligation_event(cursor, command, action, ordinal):
    cursor.execute(_EVENT_INSERT_SQL, _event_values(command, action, ordinal))
    return int(cursor.lastrowid)


def persist_subsidy_return_plan(cursor, command):
    plan = command.candidate.subsidy_return_plan
    from infrastructure.mysql.client_difference_repository import persist_controlled_client_amount
    handled,changed=persist_controlled_client_amount(cursor,command,'subsidy_return',plan.amount.amount,plan.due_date)
    cursor.execute('SELECT o.obligation_identity,o.amount_due_ntd,o.due_date,e.after_amount_ntd '
        'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        "WHERE o.case_no=%s AND o.obligation_type='subsidy_return' ORDER BY o.obligation_identity FOR UPDATE",
        (command.candidate.case_no,))
    existing = tuple(cursor.fetchall())
    if len(existing) > 1:
        raise ValueError('subsidy_return_lineage_ambiguous')
    current = existing[0] if existing else None
    identity = current['obligation_identity'] if current else plan.obligation_identity
    from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
    snapshot_changed = (_insert_refund_recipient_snapshot(cursor, identity, command.candidate.case_no,
        'subsidy_return_supplement', require_complete=False) if current and int(current['amount_due_ntd']) > 0 and plan.amount.amount > 0 else False)
    if handled:
        return changed or snapshot_changed
    cursor.execute(
        f"SELECT COALESCE(SUM(CASE WHEN ledger.entry_type IN ({SUBSIDY_PAYOUT_TYPES_SQL}) "
        f"THEN allocation.amount_ntd WHEN ledger.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
        "THEN -allocation.amount_ntd ELSE 0 END),0) paid "
        "FROM client_ledger_obligation_allocations allocation JOIN client_ledger_entries ledger "
        "ON ledger.id=allocation.ledger_entry_id WHERE allocation.obligation_identity=%s",
        (identity,),
    )
    paid = int(cursor.fetchone()['paid'])
    cursor.execute('SELECT COALESCE(SUM(CASE WHEN ledger.entry_type=\'receipt\' THEN allocation.amount_ntd '
        'WHEN ledger.entry_type=\'reversal\' THEN -allocation.amount_ntd ELSE 0 END),0) recovered '
        'FROM client_ledger_obligation_allocations allocation JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id '
        'WHERE allocation.obligation_identity=%s',(identity+':difference',))
    recovered=int(cursor.fetchone()['recovered'])
    remaining = max(0, plan.amount.amount - paid + recovered)
    if current and int(current['after_amount_ntd']) == plan.amount.amount and current['due_date'] == plan.due_date:
        return snapshot_changed
    ordinal = len(command.candidate.actions) + 1
    cursor.execute(
        _EVENT_INSERT_SQL,
        (
            identity,
            command.candidate.case_no,
            "subsidy_return",
            "payable_to_client",
            "recalculated" if current else "established",
            int(current['after_amount_ntd']) if current else 0,
            plan.amount.amount,
            current['due_date'] if current else None,
            plan.due_date,
            _source_event_identity(command, ordinal),
            None,
            command.candidate.expected_account_version,
            _child_identity(command, "event", ordinal),
            command.actor.actor_id,
            command.reason,
        ),
    )
    event_id = int(cursor.lastrowid)
    if current:
        ClientObligationWriter(cursor).replace_terms_detail((remaining,plan.due_date,'open' if remaining else 'cancelled' if plan.amount.amount==0 and paid==0 else 'settled',
            event_id,command.candidate.resulting_account_version,identity,command.candidate.case_no))
        # Preserve actual cash; an over-refund is a receivable difference, never a rewritten payment.
        _persist_subsidy_overrefund(cursor,command,identity,max(0,paid-plan.amount.amount),plan.due_date,ordinal+1)
        return True
    ClientObligationWriter(cursor).establish_terms_detail(
        (
            plan.obligation_identity,
            command.candidate.case_no,
            "subsidy_return",
            "payable_to_client",
            None,
            remaining,
            plan.due_date,
            "open",
            event_id,
            command.candidate.resulting_account_version,
        ),
    )
    if remaining > 0:
        _insert_refund_recipient_snapshot(cursor, plan.obligation_identity, command.candidate.case_no,
            'subsidy_return', require_complete=False)
    return True


def _persist_subsidy_overrefund(cursor,command,source,amount,due,ordinal):
    identity = source + ':difference'
    cursor.execute('SELECT o.amount_due_ntd,e.after_amount_ntd FROM client_obligations o '
                   'JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s FOR UPDATE', (identity,))
    current = cursor.fetchone()
    if not current and not amount:
        return
    already_paid = int(current['after_amount_ntd']) - int(current['amount_due_ntd']) if current else 0
    amount=max(amount,already_paid)
    if current and int(current['after_amount_ntd']) == amount:
        return
    cursor.execute(_EVENT_INSERT_SQL,(identity,command.candidate.case_no,'adjustment','receivable_from_client',
        'recalculated' if current else 'established',int(current['after_amount_ntd']) if current else 0,amount,
        due if current else None,due,_source_event_identity(command,ordinal),source,
        command.candidate.expected_account_version,_child_identity(command,'event',ordinal),command.actor.actor_id,command.reason))
    event_id = int(cursor.lastrowid)
    if current:
        remaining = max(0,amount-already_paid)
        ClientObligationWriter(cursor).replace_terms_detail((remaining,due,'open' if remaining else 'settled',event_id,
            command.candidate.resulting_account_version,identity,command.candidate.case_no))
    else:
        ClientObligationWriter(cursor).establish_terms_detail((identity,command.candidate.case_no,'adjustment','receivable_from_client',
            source,amount,due,'open',event_id,command.candidate.resulting_account_version))


def _event_values(command, action, ordinal):
    before_amount, after_amount = _event_amounts(action)
    return (
        action.obligation_identity,
        command.candidate.case_no,
        _obligation_type(action),
        _direction(action),
        _event_type(action),
        before_amount,
        after_amount,
        action.before_due_date,
        action.after_due_date,
        _source_event_identity(command, ordinal),
        action.source_obligation_identity,
        command.candidate.expected_account_version,
        _child_identity(command, "event", ordinal),
        command.actor.actor_id,
        command.reason,
    )


def _event_amounts(action):
    if action.action in {
        ClientObligationActionKind.CREATE_ADJUSTMENT,
        ClientObligationActionKind.CREATE_REFUND,
    }:
        return 0, action.obligation_amount.amount
    return action.before_amount.amount, action.after_amount.amount


def _source_event_identity(command, ordinal):
    return (
        f"{command.source_event_family}:{command.source_event_id}:"
        f"client-finance:{ordinal}"
    )


def _obligation_type(action):
    if action.action is ClientObligationActionKind.CREATE_ADJUSTMENT:
        return "adjustment"
    if action.action is ClientObligationActionKind.CREATE_REFUND:
        return "refund"
    return action.payment_stage.value


def _direction(action):
    if action.action is ClientObligationActionKind.CREATE_REFUND or action.payment_stage is PaymentStage.REFUND:
        return "payable_to_client"
    return "receivable_from_client"


def _event_type(action):
    if action.action is ClientObligationActionKind.CREATE_STAGE:
        return "established"
    if action.action in {
        ClientObligationActionKind.REPLACE_OPEN,
        ClientObligationActionKind.CANCEL_OPEN,
    }:
        return "recalculated"
    return "adjusted"


def _persist_projection(cursor, command, action, event_id):
    if action.action in {
        ClientObligationActionKind.CREATE_STAGE,
        ClientObligationActionKind.CREATE_ADJUSTMENT,
        ClientObligationActionKind.CREATE_REFUND,
    }:
        _insert_projection(cursor, command, action, event_id)
        return
    _update_projection(cursor, command, action, event_id)


def _insert_projection(cursor, command, action, event_id):
    ClientObligationWriter(cursor).establish_terms_detail(
        (
            action.obligation_identity,
            command.candidate.case_no,
            _obligation_type(action),
            _direction(action),
            action.source_obligation_identity,
            action.obligation_amount.amount,
            action.after_due_date,
            "open",
            event_id,
            command.candidate.resulting_account_version,
        ),
    )


def _update_projection(cursor, command, action, event_id):
    # Remaining projections exclude actual money already allocated. A source
    # change following a partial receipt must never charge the paid part twice.
    if action.payment_stage in {PaymentStage.REFUND, PaymentStage.ADJUSTMENT} and command.candidate.cancellation_settlement:
        # A historical cancellation balance was planned from its locked current
        # projection. Its unconsumed amount excludes already paired cash.
        remaining = action.obligation_amount.amount
    else:
        from infrastructure.mysql.client_difference_repository import _cash, _noncash
        remaining = max(0, action.after_amount.amount - _cash(cursor, action.obligation_identity) - _noncash(cursor, action.obligation_identity))
    status = "cancelled" if action.after_amount.is_zero else "open" if remaining else "settled"
    ClientObligationWriter(cursor).replace_terms_detail(
        (
            remaining,
            action.after_due_date,
            status,
            event_id,
            command.candidate.resulting_account_version,
            action.obligation_identity,
            command.candidate.case_no,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("client_obligation_not_found")


def _advance_account_version(cursor, command):
    cursor.execute(
        "UPDATE client_finance_accounts SET aggregate_version=%s "
        "WHERE case_no=%s AND aggregate_version=%s",
        (
            command.candidate.resulting_account_version,
            command.candidate.case_no,
            command.candidate.expected_account_version,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("client_finance_candidate_stale")


def _append_outbox(cursor, command):
    payload = {
        "account_version": command.candidate.resulting_account_version,
        "case_no": command.candidate.case_no,
        "impact_fingerprint": command.candidate.fingerprint.value,
    }
    cursor.execute(
        "INSERT INTO client_finance_outbox "
        "(case_no,intent_type,intent_key,payload_snapshot) "
        "VALUES (%s,'projection_refresh',%s,%s)",
        (
            command.candidate.case_no,
            _child_identity(command, "outbox", 1),
            _canonical_json(payload),
        ),
    )


def _child_identity(command, purpose, ordinal):
    return "child:" + fingerprint_payload(
        {
            "outer_key": command.idempotency_key.value,
            "domain": "client_finance",
            "purpose": purpose,
            "ordinal": ordinal,
        }
    ).value


def _canonical_json(payload):
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


_EVENT_INSERT_SQL = (
    "INSERT INTO client_obligation_events "
    "(obligation_identity,case_no,obligation_type,direction,event_type,"
    "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
    "source_event_identity,source_obligation_identity,"
    "expected_account_version,idempotency_key,actor,reason) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
