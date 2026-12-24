"""The exact still-open stage reserved for a confirmed split subsidy."""

def _awaiting_split_shortening_coverage(alias: str = "o") -> str:
    return (
        "EXISTS (SELECT 1 FROM order_terms_apply_receipts terms "
        f"WHERE terms.case_no={alias}.case_no AND terms.id=(SELECT MAX(recent.id) "
        f"FROM order_terms_apply_receipts recent WHERE recent.case_no={alias}.case_no) "
        "AND JSON_UNQUOTE(JSON_EXTRACT(terms.result_snapshot,'$.split_shortening_coverage_target.obligation_identity'))"
        f"={alias}.obligation_identity "
        "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(terms.result_snapshot,'$.split_shortening_coverage_target.remaining_ntd')) AS SIGNED)"
        f"={alias}.amount_due_ntd "
        f"AND (SELECT plan.scheme FROM finance_case_subsidy_plan_events plan WHERE plan.case_no={alias}.case_no "
        "ORDER BY version DESC LIMIT 1)='split')"
    )


def payment_not_awaiting_split_shortening_coverage(alias: str = "o") -> str:
    return "NOT " + _awaiting_split_shortening_coverage(alias)


def load_current_split_shortening_refund_basis(cursor, case_no: str) -> tuple[str, int] | None:
    """Use the existing accepted Terms receipt; matching current stage is required."""
    cursor.execute(
        "SELECT terms.idempotency_key,terms.result_snapshot FROM order_terms_apply_receipts terms "
        "JOIN client_obligations o ON o.case_no=terms.case_no "
        "AND o.obligation_identity=JSON_UNQUOTE(JSON_EXTRACT(terms.result_snapshot,"
        "'$.split_shortening_coverage_target.obligation_identity')) "
        "WHERE terms.case_no=%s AND o.status='open' AND o.amount_due_ntd>0 AND "
        + _awaiting_split_shortening_coverage()
        + " AND NOT EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no=terms.case_no)"
        " ORDER BY terms.id DESC LIMIT 1 FOR UPDATE",
        (case_no,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    import json
    body = row["result_snapshot"]
    snapshot = json.loads(body) if isinstance(body, (str, bytes)) else body
    net = snapshot["split_shortening_coverage_target"]["self_pay_ntd"]
    return (str(row["idempotency_key"]), net) if type(net) is int and net > 0 else None


def load_current_early_end_split_refund_basis(
    cursor, case_no: str, *, started_service: bool = False,
) -> tuple[bool, tuple[str, int] | tuple[str, int, str | None] | None]:
    """Resolve the deferred split receipt against the exact current owner facts.

    The first result reports that the new-format receipt is present (even if
    invalid): callers must not fall back to an older narrow stage proof when
    any of its current binding facts no longer match.
    """
    from collections.abc import Mapping
    from datetime import date
    import json

    from domains.client_finance.obligation_planning import early_end_split_customer_self_pay_ntd
    from domains.orders.lifecycle import OrderLifecycleStatus
    from infrastructure.mysql.accounting_freeze import has_client_manual_override, has_root_accounting_marker
    from infrastructure.mysql.client_difference_repository import _stage_snapshot
    from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from infrastructure.mysql.order_terms_read_model import (
        _select_assignments, _select_generation, _select_schedules, select_order, select_scheduling_aggregate,
    )
    from infrastructure.mysql.pricing_configuration_repository import (
        find_service_shortening_pricing_basis, load_case_pricing,
    )

    cursor.execute(
        "SELECT id,case_no,idempotency_key,order_version,scheduling_version,scheduling_generation,"
        "lifecycle_status,result_snapshot FROM order_terms_apply_receipts "
        "WHERE case_no=%s ORDER BY id DESC LIMIT 1 FOR UPDATE", (case_no,),
    )
    receipt = cursor.fetchone()
    if receipt is None:
        return False, None
    try:
        body = receipt["result_snapshot"]
        snapshot = json.loads(body) if isinstance(body, (str, bytes)) else body
        if not isinstance(snapshot, Mapping):
            return True, None
        if started_service:
            if "started_service_refund_basis" not in snapshot:
                return False, None
            if (snapshot.get("started_service_accounting_reconciled") is not True
                    or snapshot.get("started_service_refund_deferred") is not True):
                return True, None
            started_basis = snapshot["started_service_refund_basis"]
            fields = {"payable_ntd", "subsidy_ntd", "gross_ntd", "formal_end_date", "scheme", "scheme_version",
                      "official_service_day_count"}
            if (not isinstance(started_basis, Mapping) or set(started_basis) != fields
                    or started_basis["scheme"] not in (None, "split", "advance", "direct")
                    or type(started_basis["official_service_day_count"]) is not int
                    or started_basis["official_service_day_count"] != snapshot.get("official_service_day_count")
                    or type(started_basis["scheme_version"]) is not int
                    or started_basis["scheme_version"] < 0
                    or (started_basis["scheme"] is None) != (started_basis["scheme_version"] == 0)
                    or any(type(started_basis[key]) is not int or started_basis[key] < 0
                           for key in ("gross_ntd", "payable_ntd"))
                    or not isinstance(started_basis["formal_end_date"], str)
                    or (started_basis["subsidy_ntd"] is not None and
                        (type(started_basis["subsidy_ntd"]) is not int or started_basis["subsidy_ntd"] < 0))):
                return True, None
            basis = dict(started_basis, self_pay_ntd=started_basis["payable_ntd"])
        elif "early_end_split_basis" not in snapshot:
            return False, None
        if not started_service:
            basis = snapshot["early_end_split_basis"]
        fields = {"self_pay_ntd", "subsidy_ntd", "gross_ntd", "formal_end_date", "scheme_version"}
        if not started_service and (snapshot.get("early_end_accounting_reconciled") is not True
                or not isinstance(basis, Mapping) or set(basis) != fields
                or any(type(basis[key]) is not int or basis[key] < 0 for key in fields - {"formal_end_date"})
                or basis["scheme_version"] == 0
                or not isinstance(basis["formal_end_date"], str)):
            return True, None
        formal_end = date.fromisoformat(basis["formal_end_date"])
        if formal_end.isoformat() != basis["formal_end_date"]:
            return True, None
        # The stored JSON and its durable receipt columns must identify the
        # same Terms transaction; a stale generation is never a payout basis.
        bound_fields = ("case_no", "order_version", "scheduling_version", "scheduling_generation", "lifecycle_status")
        if (receipt["case_no"] != case_no or any(snapshot.get(key) != receipt[key] for key in bound_fields)
                or any(type(snapshot.get(key)) is not int for key in (
                    "order_version", "scheduling_version", "scheduling_generation",
                ))
                or receipt["lifecycle_status"] != OrderLifecycleStatus.IN_SERVICE
                or not isinstance(receipt["idempotency_key"], str) or not receipt["idempotency_key"]
                or type(snapshot.get("official_service_day_count")) is not int
                or snapshot["official_service_day_count"] <= 0):
            return True, None
        if (has_root_accounting_marker(cursor, case_no, lock=True)
                or has_client_manual_override(cursor, case_no, lock=True)):
            return True, None
        order = select_order(cursor, case_no, lock=True)
        if (order["status"] != OrderLifecycleStatus.COMPLETED
                or order["lifecycle_version"] <= receipt["order_version"]
                or order["service_days"] != snapshot["official_service_day_count"]
                or _formal_date(order["actual_end_date"]) != formal_end):
            return True, None
        if not started_service:
            shortening = find_service_shortening_pricing_basis(cursor, order, lock=True)
            if (shortening is None or shortening.receipt_id != receipt["id"]
                    or shortening.scheduling_version != receipt["scheduling_version"]):
                return True, None
        schedule = select_scheduling_aggregate(cursor, case_no, lock=True)
        generation = _select_generation(cursor, schedule, lock=True)
        if (generation is None or schedule["aggregate_version"] != receipt["scheduling_version"]
                or generation["generation_number"] != receipt["scheduling_generation"]):
            return True, None
        assignments = {row["id"] for row in _select_assignments(cursor, generation, lock=True)}
        work = tuple(row for row in _select_schedules(cursor, generation, lock=True) if row["is_work_day"])
        observed = tuple(_formal_date(row["work_date"]) for row in work)
        dates = {day for day in observed if day is not None}
        if (not work or len(work) != len(dates)
                or len(work) != snapshot["official_service_day_count"]
                or any(row["assignment_id"] not in assignments for row in work)
                or max(dates) != formal_end):
            return True, None
        cursor.execute(
            "SELECT scheme,version FROM finance_case_subsidy_plan_events "
            "WHERE case_no=%s ORDER BY version DESC LIMIT 1 FOR UPDATE", (case_no,),
        )
        plan = cursor.fetchone()
        scheme = started_basis["scheme"] if started_service else "split"
        if scheme is None:
            if plan is not None:
                return True, None
        elif not plan or plan["scheme"] != scheme or plan["version"] != basis["scheme_version"]:
            return True, None
        stages, _ = _stage_snapshot(cursor, case_no)
        if not stages or sum(stages.values()) != basis["gross_ntd"]:
            return True, None
        subsidy = query_case_subsidy_amount(cursor.connection, case_no, lock=True).amount_ntd
        if subsidy != basis["subsidy_ntd"] or (subsidy is not None and type(subsidy) is not int):
            return True, None
        pricing = load_case_pricing(cursor, order, lock=True)
        if pricing is None:
            return True, None
        # Social pricing stages already exclude the subsidy, while ordinary
        # citizen split stages are gross. Re-derive the self-pay from the
        # current immutable case policy and verified stage/subsidy facts.
        if scheme == "split":
            if subsidy is None:
                return True, None
            expected_self_pay = early_end_split_customer_self_pay_ntd(pricing.rule, basis["gross_ntd"], subsidy)
        else:
            expected_self_pay = basis["gross_ntd"]
        if expected_self_pay != basis["self_pay_ntd"]:
            return True, None
        cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
        if cash is None or not cash.can_settle:
            return True, None
        if started_service:
            # A reconciled extension/repricing does not prove an early end.
            # Permit only a real remaining overpayment on the bound amount.
            if cash.net_received_ntd - cash.net_general_refunded_ntd - cash.open_general_refund_ntd <= expected_self_pay:
                return True, None
            return True, (receipt["idempotency_key"], expected_self_pay, scheme)
        return True, (receipt["idempotency_key"], basis["self_pay_ntd"])
    except (KeyError, TypeError, ValueError):
        # Invalid/stale business evidence is not permission to write a refund.
        # Database transport/transaction failures still propagate to rollback.
        return True, None


def _formal_date(value):
    from datetime import date

    if type(value) is date:
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    return None
