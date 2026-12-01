"""Read the original deposit without treating terminal zero service as an exemption."""

from domains.client_finance.reconciliation import PaymentStage
from domains.orders.lifecycle import OrderLifecycleStatus


def query_precontract_deposit_amount(cursor, case_no: str) -> int | None:
    """Read the immutable amount recorded by the original signing commitment."""
    cursor.execute(
        "SELECT e.after_amount_ntd FROM client_obligation_events e "
        "JOIN precontract_service_commitments c ON c.case_no=e.case_no "
        "AND e.source_event_identity=CONCAT('precontract-commitment:',c.id,':client-finance:1') "
        "WHERE e.case_no=%s AND e.obligation_type='deposit' AND e.event_type='established' "
        "AND e.direction='receivable_from_client' ORDER BY e.id LIMIT 1",
        (case_no,),
    )
    row = cursor.fetchone()
    return int(row["after_amount_ntd"]) if row is not None else None


def confirm_zero_deposit_before_cancellation(cursor, order, *, lock: bool) -> bool:
    """Only a live, formally established order can prove a missing zero obligation."""
    if order["status"] != OrderLifecycleStatus.ESTABLISHED:
        return False
    cursor.execute(
        "SELECT 1 FROM client_obligation_events WHERE case_no=%s AND obligation_type='deposit' "
        "AND direction='receivable_from_client' LIMIT 1",
        (str(order["case_no"]),),
    )
    if cursor.fetchone() is not None:
        return False
    from infrastructure.mysql.client_payments_query_repository import _query_current_case_payment_terms

    return PaymentStage.DEPOSIT in _query_current_case_payment_terms(cursor, order, lock=lock).zero_stages


def query_signing_deposit_amount(cursor, case_no: str) -> int | None:
    """Read the deposit amount effective when this case's contract was signed.

    Source priority for the original deposit is: (1) the precontract signing
    commitment amount, read separately; (2) this fallback, used only when
    signing reused an intake-established obligation and left no precontract
    event. The contract-completion receipt for the same case and the order's
    recorded contract identity supplies the signing account-version boundary:
    the last formal deposit event written before that version is the amount
    effective at signing. Later corrections, the cancellation's own zeroing,
    current prices, and bank receipts are all outside the boundary. A latest
    signing-time amount of zero is not itself proof of a formal exemption, so
    it yields no amount here and the caller still checks the cancellation's
    formal-zero snapshot; no event means no evidence.
    """
    cursor.execute(
        "SELECT e.after_amount_ntd FROM client_obligation_events e "
        "JOIN orders o ON o.case_no=e.case_no "
        "JOIN order_contract_completion_apply_receipts r ON r.case_no=e.case_no "
        "AND r.contract_identity=o.contract_identity "
        "WHERE e.case_no=%s AND e.obligation_identity=CONCAT('client-obligation:',%s,':deposit') "
        "AND e.obligation_type='deposit' AND e.direction='receivable_from_client' "
        "AND e.expected_account_version<JSON_EXTRACT(r.result_snapshot,'$.client_finance_version') "
        "ORDER BY e.expected_account_version DESC,e.id DESC LIMIT 1",
        (case_no, case_no),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    amount = int(row["after_amount_ntd"])
    return amount if amount > 0 else None


def query_original_terminal_deposit(cursor, case_no: str, cancellation_event_id: int) -> int | None:
    """Positive signing facts are retained; the cancellation records only proven zero."""
    amount = query_precontract_deposit_amount(cursor, case_no)
    if amount is not None:
        return amount
    amount = query_signing_deposit_amount(cursor, case_no)
    if amount is not None:
        return amount
    cursor.execute(
        "SELECT JSON_EXTRACT(l.facts_snapshot,'$.original_deposit_is_formal_zero') AS formal_zero "
        "FROM order_cancellation_apply_receipts r "
        "JOIN order_lifecycle_state_events l ON l.case_no=r.case_no AND l.id=r.lifecycle_event_id "
        "WHERE r.case_no=%s AND r.cancellation_event_id=%s AND r.official_service_day_count=0 "
        "AND l.after_status='成立後未服務'",
        (case_no, cancellation_event_id),
    )
    row = cursor.fetchone()
    return 0 if row is not None and (row["formal_zero"] is True or row["formal_zero"] in ("true", b"true")) else None
