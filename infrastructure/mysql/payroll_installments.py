"""Current installment projection derived from canonical Payroll obligations."""

from domains.payroll.installments import ObsoleteSubsidyPortion, PayrollInstallment, payroll_installments, rebalance_unpaid_installments
from infrastructure.mysql.accounting_due_date import effective_end_date_sql, select_effective_end_date, staff_payout_evidence_sql
from infrastructure.mysql.staff_payable_refresh_writer import (
    retire_verified_obsolete_staff_subsidy,
    update_established_staff_funding_dates,
    write_complete_staff_funding_projection,
    write_rebalanced_staff_funding_projection,
)


def query_subsidy_completion_date(cursor, case_no, *, for_update=False):
    """Read the completion date used by subsidy confirmation after its lifecycle check."""
    cursor.execute(
        f"SELECT {effective_end_date_sql()} AS completed_on FROM orders o WHERE o.case_no=%s"
        + (" FOR UPDATE" if for_update else ""),
        (case_no,),
    )
    row = cursor.fetchone()
    return row["completed_on"] if row else None


_HAS_INSTALLMENT_PAYOUT = (
    "(EXISTS(SELECT 1 FROM staff_payout_obligation_links l WHERE l.obligation_identity=o.obligation_identity)"
    " OR EXISTS(SELECT 1 FROM historical_staff_payout_obligation_links l WHERE l.obligation_identity=o.obligation_identity)"
    " OR EXISTS(SELECT 1 FROM historical_staff_payout_projections p WHERE p.obligation_identity=o.obligation_identity))"
)


def _unpaid_installment_source(cursor, identity, *, for_update, allow_manual=False):
    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        "SELECT o.status,o.payout_history_exists,c.settlement_base_ntd,c.amount_mode,"
        f"{_HAS_INSTALLMENT_PAYOUT} AS has_payout "
        "FROM staff_obligations o LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity "
        "WHERE o.obligation_identity=%s AND o.obligation_kind='service_pay'" + suffix, (identity,))
    root = cursor.fetchone()
    if (not root or root["status"] != "open" or root["payout_history_exists"]
            or root["has_payout"] or (not allow_manual and root.get("amount_mode") == "manual")
            or root["settlement_base_ntd"] is not None):
        return ()
    cursor.execute("SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
                   "WHERE obligation_identity=%s ORDER BY funding_kind" + suffix, (identity,))
    return tuple(PayrollInstallment(row["funding_kind"], int(row["amount_ntd"]), row["due_date"])
                 for row in cursor.fetchall())


def validate_unpaid_installments_for_amount(
    cursor, identity, old_total_ntd, new_total_ntd, *, for_update=False, allow_manual=False,
) -> tuple[PayrollInstallment, ...]:
    portions = _unpaid_installment_source(cursor, identity, for_update=for_update, allow_manual=allow_manual)
    return rebalance_unpaid_installments(portions, old_total_ntd, new_total_ntd) if portions else ()


def sync_unpaid_installments_for_amount(cursor, identity, old_total_ntd, new_total_ntd, *, for_update=True, allow_manual=False):
    portions = validate_unpaid_installments_for_amount(
        cursor, identity, old_total_ntd, new_total_ntd, for_update=for_update, allow_manual=allow_manual,
    )
    if not portions:
        return False
    write_rebalanced_staff_funding_projection(cursor, identity, portions, replacement_total=new_total_ntd)
    return True


def unestablished_split_funding_deferred(cursor, case_no, scheme_version, *, order_version, scheduling_version, lock):
    """Carry only an exact current Terms hold until an explicit plan revision."""
    import json

    if type(scheme_version) is not int or scheme_version <= 0:
        return False
    cursor.execute(
        "SELECT result_snapshot,order_version,scheduling_version,lifecycle_status FROM order_terms_apply_receipts "
        "WHERE case_no=%s ORDER BY id DESC LIMIT 1" + (" FOR UPDATE" if lock else ""), (case_no,),
    )
    row = cursor.fetchone()
    if (not row or row["lifecycle_status"] != "服務中"
            or int(row["order_version"]) != int(order_version)
            or int(row["scheduling_version"]) != int(scheduling_version)):
        return False
    try:
        snapshot = row["result_snapshot"]
        if isinstance(snapshot, (str, bytes)):
            snapshot = json.loads(snapshot)
        deferred = snapshot.get("unestablished_split_funding_deferred")
        early_end = snapshot.get("early_end_accounting_reconciled") is True
        started = snapshot.get("started_service_accounting_reconciled") is True
        basis = snapshot.get("early_end_split_basis") if early_end else snapshot.get("started_service_refund_basis")
        return bool(
            isinstance(deferred, dict) and set(deferred) == {"scheme_version"}
            and isinstance(basis, dict) and type(basis.get("scheme_version")) is int
            and basis["scheme_version"] == scheme_version
            and (early_end != started) and (early_end or basis.get("scheme") == "split")
            and type(deferred["scheme_version"]) is int
            and deferred["scheme_version"] == scheme_version
        )
    except (TypeError, ValueError, AttributeError):
        return False


def early_end_full_subsidy_funding_pending(cursor, case_no, *, mutability=None, lock=True, full_subsidy=None):
    """Read the canonical full-subsidy eligibility and established funding, not scheme labels."""
    from domains.payroll.installments import defer_unestablished_full_subsidy_funding
    from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    if mutability is None:
        mutability = classify_staff_obligation_mutability(cursor, case_no, lock=lock)
    subsidy_amounts = tuple(
        part.amount_ntd for parts in mutability.installments.values() for part in parts
        if part.funding_kind == "subsidy"
    )
    if any(amount > 0 for amount in subsidy_amounts):
        return False
    if full_subsidy is None:
        full_subsidy = query_case_payment_terms(cursor.connection, case_no).full_subsidy_eligibility
    return defer_unestablished_full_subsidy_funding(full_subsidy is True, subsidy_amounts)


def has_confirmed_payroll_split(cursor, case_no):
    cursor.execute("SELECT scheme FROM finance_case_subsidy_plan_events "
                   "WHERE case_no=%s ORDER BY version DESC LIMIT 1", (case_no,))
    row = cursor.fetchone()
    return bool(row and row["scheme"] == "split")


def carry_rebalanced_installments(cursor, identity, portions):
    """Write a checked unpaid schedule to its one-to-one successor obligation."""
    write_complete_staff_funding_projection(cursor, identity, portions)


def is_unpaid_client_only_installment(cursor, identity, total, *, for_update=False):
    cursor.execute(
        f"SELECT o.payout_history_exists, {_HAS_INSTALLMENT_PAYOUT} AS has_payout "
        "FROM staff_obligations o WHERE o.obligation_identity=%s "
        "AND o.obligation_kind='service_pay' AND o.status='open'"
        + (" FOR UPDATE" if for_update else ""), (identity,))
    root = cursor.fetchone()
    if not root or root['payout_history_exists'] or root['has_payout']:
        return False
    cursor.execute(
        "SELECT funding_kind,amount_ntd FROM staff_obligation_installments WHERE obligation_identity=%s"
        + (" FOR UPDATE" if for_update else ""), (identity,))
    expected = {row['funding_kind']: int(row['amount_ntd']) for row in cursor.fetchall()}
    return expected in ({'client': total}, {'client': total, 'subsidy': 0})


def establish_confirmed_subsidy_installments(cursor, identity, portions, *, replace_unpaid_client_only=False):
    """Apply the previewed split without changing paid or previously split funding."""
    if replace_unpaid_client_only and not is_unpaid_client_only_installment(
            cursor, identity, sum(p.amount for p in portions), for_update=True):
        raise ValueError('staff_subsidy_split_schedule_changed')
    cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments '
        'WHERE obligation_identity=%s FOR UPDATE', (identity,))
    existing = tuple(cursor.fetchall())
    expected = {(p.funding_kind, p.amount, p.due_date) for p in portions}
    if existing and not replace_unpaid_client_only:
        if {(r['funding_kind'], int(r['amount_ntd']), r['due_date']) for r in existing} != expected:
            raise ValueError('staff_subsidy_split_schedule_changed')
        return
    write_complete_staff_funding_projection(
        cursor, identity, portions, replace=replace_unpaid_client_only,
    )


def preview_obsolete_subsidy_portions(case) -> tuple[ObsoleteSubsidyPortion, ...]:
    """Retire only a surplus subsidy projection; retain the surviving principal."""
    obsolete = []
    for item in case.staff_items:
        by_kind = {p.funding_kind: p for p in item.funding_portions}
        subsidy = by_kind.get("subsidy")
        if subsidy is None or subsidy.amount_ntd <= 0:
            continue
        client = by_kind.get("client")
        if (item.direction != "payable" or not item.summary_included
                or client is None or client.amount_ntd != item.expected_ntd
                or item.noncash_ntd != 0 or item.unallocated_surplus_ntd != 0
                or not 0 <= item.actual_ntd <= item.expected_ntd):
            # Do not leave a mixed plan by cleaning only some of the roots.
            return ()
        obsolete.append(ObsoleteSubsidyPortion(item.identity, subsidy.amount_ntd, subsidy.due_date))
    return tuple(obsolete)


def retire_obsolete_subsidy_portions(cursor, portions: tuple[ObsoleteSubsidyPortion, ...]) -> None:
    """Apply the checked preview without rewriting its client segment or any cash event."""
    for portion in portions:
        retire_verified_obsolete_staff_subsidy(cursor, portion)


def payment_date_projection(portions):
    dated = tuple((kind, amount, due) for kind, amount, due in portions if amount > 0)
    if not dated or any(due is None for _, _, due in dated):
        return None
    if len({due for _, _, due in dated}) == 1:
        return dated[0][2]
    return "；".join(f"{'客戶負擔' if kind == 'client' else '直接補助'} {amount:,} 元：{due.isoformat()}" for kind, amount, due in dated)


def hourly_rate_projection(pricing):
    if pricing.payroll.covered == pricing.payroll.excess or pricing.subsidy_hours == 0:
        return pricing.payroll.excess
    return f"補助內 {pricing.payroll.covered} 元／時；用盡後 {pricing.payroll.excess} 元／時"


def persist_payroll_installments(
    cursor, case_no, candidate, identities=None, *, unchanged_paid=frozenset(), staff_ids=None, assignment_ids=None,
):
    tiered = tuple(item for item in candidate.assignments
                   if item.tiered_pricing and item.assignment_identity not in unchanged_paid
                   and (staff_ids is None or item.staff_id in staff_ids)
                   and (assignment_ids is None or int(item.assignment_identity.rsplit(":", 1)[-1]) in assignment_ids))
    if not tiered:
        return
    if any(item.covered_holiday_salary for item in tiered):
        from decimal import Decimal
        from domains.client_finance.subsidy_coverage import normalize_subsidy_policy_identity
        from infrastructure.mysql.order_terms_read_model import select_order
        from infrastructure.mysql.pricing_configuration_repository import load_case_pricing
        order = select_order(cursor, case_no, lock=True)
        pricing = load_case_pricing(cursor, order, lock=True)
        hours = sum((Decimal(str(item.actual_hours)) for item in candidate.assignments), Decimal(0))
        # In a mixed case, a small total hour count does not by itself mean
        # full subsidy; a self-pay plan deliberately contributes no coverage.
        ordered = order.get("ordered_service_plans")
        full_kwargs = ({"customer_self_pay_ntd": int(any(item.excess_salary for item in candidate.assignments))}
                       if ordered else {})
        funding_pending = (pricing.is_full_subsidy(hours, **full_kwargs) is True if pricing is not None else
            normalize_subsidy_policy_identity(str(order["client_identity_status"])) in {"補助市民", "原住民"})
        if funding_pending:
            return
    completed_on = select_effective_end_date(cursor, case_no)
    confirmed_split = has_confirmed_payroll_split(cursor, case_no)
    for item in tiered:
        assignment_id = int(item.assignment_identity.rsplit(":", 1)[-1]) if identities is None else identities[item.assignment_identity]
        cursor.execute(
            "SELECT p.obligation_identity,"
            f"{staff_payout_evidence_sql('p')} AS has_payout "
            "FROM staff_obligations p WHERE p.case_no=%s AND p.assignment_id=%s "
            "AND obligation_kind='service_pay' AND direction='payable_to_staff' AND status<>'cancelled' FOR UPDATE",
            (case_no, assignment_id),
        )
        roots = tuple(cursor.fetchall())
        if len(roots) != 1:
            if not roots and item.total_payable.amount == 0:
                continue
            raise ValueError("payroll_installment_root_ambiguous")
        identity = roots[0]["obligation_identity"]
        has_payout = bool(roots[0].get("has_payout"))
        cursor.execute('SELECT effective_ntd,settlement_base_ntd FROM payroll_amount_controls WHERE obligation_identity=%s',(identity,))
        control=cursor.fetchone()
        if has_payout or (control and control['settlement_base_ntd'] is not None):
            # Paid source schedules stay attached to their original evidence;
            # correction payables have their own identities and dates.
            continue
        effective = int(control['effective_ntd']) if control else None
        if confirmed_split:
            total = item.total_payable.amount if effective is None else effective
            # Existing confirmed funding was rebalanced by the amount writer, or
            # carried from the same unpaid owner. Do not derive it from tiering.
            portions = validate_unpaid_installments_for_amount(cursor, identity, total, total, for_update=True)
            if portions:
                if completed_on is not None:
                    from domains.payroll.tiered_rates import funding_due_date

                    update_established_staff_funding_dates(cursor, identity, tuple(
                        PayrollInstallment(part.funding_kind, part.amount, funding_due_date(
                            completed_on, directly_subsidized=part.funding_kind == "subsidy",
                        )) for part in portions
                    ))
                continue
        portions = {portion.funding_kind: portion for portion in payroll_installments(
            item, completed_on, effective_total=effective,
        )}
        write_complete_staff_funding_projection(
            cursor, identity, tuple(portions.get(kind, PayrollInstallment(kind, 0, None))
                                    for kind in ("client", "subsidy")),
            replace=True, preserve_off_cycle=True,
        )


def installment_export_sql(statement):
    """Select funding candidates; the payout owner's projection supplies balances."""
    from infrastructure.mysql.staff_payable_correction_sql import (
        effective_staff_obligation_amount, effective_staff_obligation_balance,
    )
    effective = effective_staff_obligation_amount()
    balance = effective_staff_obligation_balance()
    remaining = ("CASE WHEN installments.obligation_identity IS NULL THEN " + balance +
        " ELSE installments.amount_ntd END")
    amount = f"CASE WHEN installments.obligation_identity IS NULL THEN {effective} ELSE installments.amount_ntd END"
    due = "CASE WHEN installments.obligation_identity IS NULL THEN obligations.due_date ELSE installments.due_date END"
    # Replace complete select expressions before their component columns.
    select, separator, grouped = statement.partition('GROUP BY')
    select = select.replace(f"{effective} AS amount_due_ntd", f"{amount} AS amount_due_ntd", 1)
    select = select.replace("       obligations.due_date,", "       __INSTALLMENT_DUE__ AS due_date,", 1)
    statement = (select + separator + grouped).replace('obligations.due_date', due)
    statement = statement.replace('__INSTALLMENT_DUE__', due)
    statement = statement.replace(balance, remaining)
    statement = statement.replace("FROM staff_obligations obligations", "FROM staff_obligations obligations LEFT JOIN staff_obligation_installments installments ON installments.obligation_identity=obligations.obligation_identity AND installments.amount_ntd>0")
    statement = statement.replace("GROUP BY obligations.obligation_identity,", "GROUP BY installments.funding_kind,installments.amount_ntd,installments.due_date,obligations.obligation_identity,")
    statement = statement.replace("SELECT obligations.obligation_identity,", "SELECT installments.funding_kind AS installment_funding,"
        + f"MAX({effective}) AS funding_root_total,MAX(COALESCE(projection.net_paid_ntd,0)) AS funding_settled_total,"
        + "obligations.obligation_identity,", 1)
    return statement
