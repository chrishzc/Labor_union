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
