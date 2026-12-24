"""Borrow existing owner writers inside the caller's transaction; never commit or send."""
from pymysql.cursors import DictCursor

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.client_finance.obligation_planning import (
    ClientObligationActionKind, build_client_finance_terms_candidate,
)
from infrastructure.mysql.client_finance_terms_writer import (
    persist_client_finance_terms_impact,
)
from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts, select_order
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.orders.terms_workflow import ClientFinanceImpactPersistenceCommand



def completed_service_shortening(cursor: DictCursor, case_no: str) -> bool:
    """Use the formal completion date or the last accepted shortening receipt."""
    from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis

    order = select_order(cursor, case_no, lock=True)
    if order["status"] != OrderLifecycleStatus.COMPLETED:
        return False
    actual = order.get("actual_end_date")
    planned = order.get("end_date")
    if actual is not None and planned is not None and actual < planned:
        return True
    return find_service_shortening_pricing_basis(cursor, order, lock=True) is not None


def _supported_completion_refund(cursor: DictCursor, case_no: str) -> tuple[bool, int | None]:
    """Return permission and, only for a definite early-end overage, a bounded gross basis."""
    from infrastructure.mysql.client_difference_repository import (
        _stage_snapshot, query_completed_refund_payable,
    )
    from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash

    if select_order(cursor, case_no, lock=True)["status"] != OrderLifecycleStatus.COMPLETED:
        return False, None
    cursor.execute(
        "SELECT scheme FROM finance_case_subsidy_plan_events "
        "WHERE case_no=%s ORDER BY version DESC LIMIT 1 FOR UPDATE", (case_no,),
    )
    plan = cursor.fetchone()
    if plan is not None and plan["scheme"] not in {"advance", "direct"}:
        return False, None
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
    if (cash is None or cash.unsupported_history or cash.net_received_ntd <= 0
            or not 0 <= cash.net_general_refunded_ntd <= cash.net_received_ntd):
        return False, None
    stages, _ = _stage_snapshot(cursor, case_no)
    if not stages:
        return False, None
    gross = sum(stages.values())
    unrefunded_cash = cash.net_received_ntd - cash.net_general_refunded_ntd - cash.open_general_refund_ntd
    payable = query_completed_refund_payable(cursor, case_no, gross, lock=True)
    if completed_service_shortening(cursor, case_no):
        # Under a missing or conflicted scheme, the gross service receivable
        # is the conservative upper bound on the client's service charge.
        # Only a still-unrefunded surplus above that bound may be reconciled.
        # This does not select a subsidy scheme or touch subsidy-return/funding
        # rows; ordinary late receipts must still resolve their canonical scheme.
        if payable is None and unrefunded_cash > gross:
            return True, gross
        return True, None
    # Without a formal shortening, retain the verified canonical payable
    # as the basis; a missing or ambiguous subsidy scheme is still unresolved.
    return (
        payable is not None and not payable.uses_split_self_pay and unrefunded_cash > payable.amount_ntd,
        None,
    )


def synchronize_client_refund_at_completion(
    cursor: DictCursor, case_no: str, *, key: str, actor: str, reason: str,
    accounting_intervened: bool = False,
) -> bool:
    from infrastructure.mysql.accounting_freeze import has_client_manual_override, has_root_accounting_marker
    from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    if (has_root_accounting_marker(cursor, case_no, lock=True)
            or has_client_manual_override(cursor, case_no, lock=True)):
        return False
    terms = query_case_payment_terms(cursor.connection, case_no)
    full_subsidy = terms.full_subsidy_eligibility is True
    verified_split: tuple[str, int] | None = None
    verified_gross: int | None = None
    if full_subsidy:
        cash = terms.full_subsidy_client_cash
        if cash is None or not cash.can_settle:
            return False
        settlement = cash.settlement
        if settlement.after_open_general_refund_ntd == settlement.before_open_general_refund_ntd:
            return False
    elif accounting_intervened:
        from infrastructure.mysql.accounting_freeze import is_subsidy_plan_accounting_frozen
        from infrastructure.mysql.split_shortening_coverage_sql import (
            load_current_early_end_split_refund_basis, load_current_split_shortening_refund_basis,
        )

        supported, verified_gross = _supported_completion_refund(cursor, case_no)
        if not supported:
            has_current_basis, verified_split = load_current_early_end_split_refund_basis(cursor, case_no)
            if has_current_basis:
                # A verified current split receipt owns the deferred refund,
                # independent of the broad historical freeze on protected payroll.
                # A stale new-format receipt must not fall through to legacy proof.
                if verified_split is None:
                    return False
            else:
                has_started_basis, started_basis = load_current_early_end_split_refund_basis(
                    cursor, case_no, started_service=True,
                )
                if has_started_basis:
                    if started_basis is None:
                        return False
                    terms_key, payable, scheme = started_basis
                    if scheme == "split":
                        return reconcile_refund_at_service_completion(
                            cursor, case_no, key=terms_key, actor=actor, reason=reason,
                            verified_split_self_pay_ntd=payable,
                        )
                    return reconcile_refund_at_service_completion(
                        cursor, case_no, key=terms_key, actor=actor, reason=reason,
                        verified_non_split_payable_ntd=payable,
                    )
                if is_subsidy_plan_accounting_frozen(cursor, case_no, lock=True):
                    return False
                verified_split = load_current_split_shortening_refund_basis(cursor, case_no)
                if verified_split is None:
                    return False
    if verified_split is not None:
        terms_key, self_pay = verified_split
        return reconcile_refund_at_service_completion(
            cursor, case_no, key=terms_key, actor=actor, reason=reason,
            verified_split_self_pay_ntd=self_pay,
        )
    if verified_gross is not None:
        return reconcile_refund_at_service_completion(
            cursor, case_no, key=key, actor=actor, reason=reason,
            verified_non_split_payable_ntd=verified_gross,
        )
    return reconcile_refund_at_service_completion(
        cursor, case_no, key=key, actor=actor, reason=reason,
        force_zero_client_payable=full_subsidy,
    )


def ensure_default_advance_subsidy_plan(cursor: DictCursor, case_no: str, *, facts) -> bool:
    """Idempotently seed scheme='advance' (version=1) for eligible ROC 116+ cases."""
    from domains.client_finance.subsidy_coverage import (
        SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX,
        SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR,
        is_default_advance_case_no,
        should_seed_default_advance_subsidy_plan,
    )
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

    if not is_default_advance_case_no(case_no):
        return False
    cursor.execute(
        "SELECT version FROM finance_case_subsidy_plan_events "
        "WHERE case_no=%s ORDER BY version DESC LIMIT 1 FOR UPDATE",
        (case_no,),
    )
    existing = cursor.fetchone()
    existing_version = int(existing["version"]) if existing is not None else 0
    if existing_version != 0:
        return False

    if facts.pricing is not None:
        full_subsidy = facts.pricing.is_full_subsidy(
            facts.total_charge_hours, floor_fee=facts.floor_fee.amount,
        )
    elif facts.identity_status is not None:
        full_subsidy = bool(facts.client_service_charge_waived)
    else:
        full_subsidy = None

    subsidy_estimate = query_case_subsidy_amount(cursor.connection, case_no, lock=False)
    if not should_seed_default_advance_subsidy_plan(
        case_no=case_no,
        identity_status=facts.identity_status,
        subsidy_ntd=subsidy_estimate.amount_ntd,
        full_subsidy=full_subsidy,
        existing_plan_version=existing_version,
    ):
        return False

    operation_key = f"{SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX}:{case_no}"
    cursor.execute(
        "INSERT IGNORE INTO finance_case_subsidy_plan_events "
        "(case_no,version,scheme,actor,operation_key) VALUES (%s,1,'advance',%s,%s)",
        (case_no, SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR, operation_key),
    )
    return bool(cursor.rowcount)


def synchronize_client_charges(cursor, case_no, *, actor, key, correlation_id, source_family, source_id):
    order = select_order(cursor, case_no, lock=True)
    from infrastructure.mysql.government_period_difference_repository import synchronize_government_case_amount
    if str(order['status']) != OrderLifecycleStatus.ESTABLISHED_UNSERVED.value:
        synchronize_government_case_amount(cursor,case_no,key.value,actor.actor_id,'案件資料更新後重新計算政府補助')
    if str(order["status"]).startswith("歷史") or str(order["status"]) in (
        OrderLifecycleStatus.CANCELLED.value, OrderLifecycleStatus.COMPLETED.value,
        OrderLifecycleStatus.ESTABLISHED_UNSERVED.value,
    ):
        # Historical/terminal amounts require their actual-service owner writer.
        synchronize_terminal_subsidy_outcomes(
            cursor, case_no, actor=actor, key=key, correlation_id=correlation_id,
            source_family=source_family, source_id=source_id,
        )
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
        account = cursor.fetchone()
        if account is None:
            raise ValueError("client_finance_bootstrap_required")
        return int(account["aggregate_version"])
    facts, _ = load_calculable_client_finance_facts(cursor, order, lock=True)
    if facts is None:
        raise ValueError("client_finance_bootstrap_required")
    ensure_default_advance_subsidy_plan(cursor, case_no, facts=facts)
    candidate = build_client_finance_terms_candidate(facts, f"{source_family}:{source_id}")
    if candidate.blockers:
        return facts.account_version  # Keep protected history; the case query exposes the conflict.
    if (all(action.action is ClientObligationActionKind.UNCHANGED for action in candidate.actions)
            and candidate.payment_terms == facts.payment_terms and candidate.subsidy_return_plan is None):
        return facts.account_version
    persist_client_finance_terms_impact(cursor, ClientFinanceImpactPersistenceCommand(
        candidate, key, actor, "系統依完整案件資料同步客戶應付", correlation_id, source_family, source_id,
    ))
    return candidate.resulting_account_version


def synchronize_terminal_subsidy_return(
    cursor: DictCursor,
    case_no: str,
    *,
    actor: ActorContext,
    key: IdempotencyKey,
    correlation_id: CorrelationId,
    source_family: str,
    source_id: int | str,
    advance_version: bool = True,
) -> None:
    """Keep the released subsidy-policy migration limited to refunds."""
    synchronize_terminal_subsidy_outcomes(
        cursor, case_no, actor=actor, key=key, correlation_id=correlation_id,
        source_family=source_family, source_id=source_id, advance_version=advance_version, allow_split=False,
    )


def synchronize_terminal_subsidy_outcomes(
    cursor: DictCursor,
    case_no: str,
    *,
    actor: ActorContext,
    key: IdempotencyKey,
    correlation_id: CorrelationId,
    source_family: str,
    source_id: int | str,
    advance_version: bool = True,
    allow_split: bool = True,
    defer_unestablished_full_subsidy_split: bool = False,
) -> None:
    order = select_order(cursor, case_no, lock=True)
    if str(order['status']) not in (
        OrderLifecycleStatus.COMPLETED.value,
        OrderLifecycleStatus.CANCELLED.value,
        OrderLifecycleStatus.ESTABLISHED_UNSERVED.value,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value,
    ):
        return
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.subsidy_confirmation_repository import (
        persist_confirmed_refund,
        persist_previewed_staff_installments,
        preview_manual_subsidy_plan,
    )

    current = MySqlAccountingWorkspaceState(cursor.connection).subsidy_plan(case_no, for_update=True)
    scheme = current.selected_scheme
    if scheme != 'advance' and not (allow_split and scheme == 'split'):
        return
    if scheme == 'split' and defer_unestablished_full_subsidy_split:
        from infrastructure.mysql.payroll_installments import early_end_full_subsidy_funding_pending

        if early_end_full_subsidy_funding_pending(cursor, case_no):
            return
    preview = preview_manual_subsidy_plan(
        cursor.connection, case_no, scheme, current.version, for_update=True, require_effective_scheme=True,
    )
    if preview.blocker or preview.confirmation_only:
        return
    if scheme == 'advance' and preview.refund_plan is not None:
        persist_confirmed_refund(
            cursor.connection, case_no, preview.refund_plan, actor, key,
            correlation_id, str(source_id), advance_version=advance_version,
        )
    elif scheme == 'split' and preview.installments:
        persist_previewed_staff_installments(cursor, preview)
