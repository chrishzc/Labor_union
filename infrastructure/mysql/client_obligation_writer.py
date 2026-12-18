"""Client Finance obligation writes under the caller's case/account lock."""

from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class ClientObligationMutability:
    root_closed: bool
    reasons: Mapping[str, str | None]

    def permits_repricing(self, identity: str) -> bool:
        return not self.root_closed and identity in self.reasons and self.reasons[identity] is None


def classify_client_obligation_mutability(
    cursor: Any, case_no: str, *, lock: bool,
) -> ClientObligationMutability:
    """Read evidence for this exact detail; an equal reversal does not erase history."""
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s LIMIT 1" + suffix,
        (case_no,),
    )
    root_closed = cursor.fetchone() is not None
    cursor.execute(
        "SELECT o.obligation_identity,o.status,c.amount_mode, "
        "EXISTS(SELECT 1 FROM client_ledger_obligation_allocations a "
        "WHERE a.obligation_identity=o.obligation_identity "
        "OR a.obligation_identity=CONCAT(o.obligation_identity,':difference')) AS cash_history, "
        "EXISTS(SELECT 1 FROM historical_client_payment_obligation_links h "
        "WHERE h.obligation_identity=o.obligation_identity) AS historical_history, "
        "EXISTS(SELECT 1 FROM client_finance_noncash_events n "
        "WHERE n.case_no=o.case_no AND n.target_identity=o.obligation_identity) AS noncash_history, "
        "EXISTS(SELECT 1 FROM client_finance_apply_receipts r "
        "WHERE r.case_no=o.case_no "
        "AND JSON_UNQUOTE(JSON_EXTRACT(r.result_snapshot,'$.operation')) IN ("
        "'subsidy_coverage_apply.v1','subsidy_coverage_apply.v2','subsidy_coverage_apply.v3',"
        "'subsidy_coverage_reverse.v1','subsidy_coverage_reverse.v2','subsidy_coverage_reverse.v3') "
        "AND JSON_CONTAINS(JSON_EXTRACT(r.result_snapshot,'$.targets'), "
        "JSON_OBJECT('obligation_identity',o.obligation_identity))) AS subsidy_history, "
        "(o.obligation_identity LIKE 'client-correction:%%' OR EXISTS(SELECT 1 FROM client_obligations d "
        "WHERE d.case_no=o.case_no AND d.source_obligation_identity=o.obligation_identity "
        "AND d.obligation_identity LIKE 'client-correction:%%')) AS linked_correction "
        "FROM client_obligations o LEFT JOIN client_finance_amount_controls c "
        "ON c.obligation_identity=o.obligation_identity "
        "WHERE o.case_no=%s ORDER BY o.obligation_identity" + suffix,
        (case_no,),
    )
    reasons = {}
    for row in cursor.fetchall():
        reason = None
        if row["status"] != "open":
            reason = "detail_not_open"
        elif row["historical_history"]:
            reason = "posted_historical_history"
        elif row["noncash_history"]:
            reason = "posted_noncash"
        elif row["subsidy_history"]:
            reason = "posted_subsidy_coverage"
        elif row["linked_correction"]:
            reason = "separate_correction"
        elif row["amount_mode"] == "manual":
            reason = "manual_amount"
        elif row["cash_history"]:
            reason = "posted_cash_history"
        reasons[row["obligation_identity"]] = reason
    return ClientObligationMutability(root_closed, MappingProxyType(reasons))


class ClientObligationWriter:
    def __init__(self, cursor: Any):
        self.cursor = cursor

    def replace_refund_due_date(self, identity: str, due: date, event_id: int, prior_event_id: int) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET due_date=%s,current_event_id=%s "
            "WHERE obligation_identity=%s AND status='open' AND current_event_id=%s",
            (due, event_id, identity, prior_event_id),
        )
        if self.cursor.rowcount != 1:
            raise RuntimeError("client_refund_due_date_conflict")

    def replace_deposit_due_date(self, identity: str, due: date, event_id: int, prior_event_id: int) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET due_date=%s,current_event_id=%s,projection_version=projection_version+1 "
            "WHERE obligation_identity=%s AND current_event_id=%s",
            (due, event_id, identity, prior_event_id),
        )
        if self.cursor.rowcount != 1:
            raise RuntimeError("client_obligation_conflict")

    def replace_unpaid_subsidy_return(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET '
            'amount_due_ntd=%s,status=%s,current_event_id=%s,projection_version=%s WHERE case_no=%s AND '
            'obligation_identity=%s AND current_event_id=%s',
            parameters,
        )

    def establish_service_refund(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO '
            'client_obligations(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES(%s,%s,'refund','payable_to_client',%s,%s,%s,'open',%s,%s)",
            parameters,
        )

    def establish_service_receivable(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO '
            'client_obligations(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES(%s,%s,'adjustment','receivable_from_client',%s,%s,%s,'open',%s,%s)",
            parameters,
        )

    def replace_adjusted_detail(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET '
            'amount_due_ntd=%s,status=%s,current_event_id=%s,projection_version=%s WHERE obligation_identity=%s',
            parameters,
        )

    def establish_correction_detail(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO '
            'client_obligations(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES(%s,%s,%s,%s,%s,%s,%s,'open',%s,%s)",
            parameters,
        )

    def replace_due_date_and_version(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET due_date=%s,current_event_id=%s,projection_version=%s WHERE '
            'obligation_identity=%s',
            parameters,
        )

    def replace_open_refund_amount(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET '
            "amount_due_ntd=%s,status='open',current_event_id=%s,projection_version=%s WHERE "
            'obligation_identity=%s',
            parameters,
        )

    def establish_historical_deposit(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO '
            'client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES(%s,%s,'deposit',%s,%s,%s,'open',%s,%s)",
            parameters,
        )

    def reopen_deposit_after_reversal(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET '
            "amount_due_ntd=%s,status='open',projection_version=%s,current_event_id=%s WHERE "
            "obligation_identity=%s AND case_no=%s AND status='settled' AND amount_due_ntd=0",
            parameters,
        )

    def establish_terms_detail(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO client_obligations '
            '(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            parameters,
        )

    def replace_terms_detail(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET '
            'amount_due_ntd=%s,due_date=%s,status=%s,current_event_id=%s,projection_version=%s WHERE '
            'obligation_identity=%s AND case_no=%s',
            parameters,
        )

    def apply_partial_receipt(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET amount_due_ntd=%s,status=%s,projection_version=%s WHERE '
            "obligation_identity=%s AND case_no=%s AND status='open' AND amount_due_ntd=%s",
            parameters,
        )

    def apply_full_receipt(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET amount_due_ntd=0,status='settled',projection_version=%s WHERE "
            "obligation_identity=%s AND case_no=%s AND status='open' AND amount_due_ntd=%s",
            parameters,
        )

    def establish_overage_refund(self, parameters: tuple[Any, ...], *, due_date: date | None = None) -> None:
        self.cursor.execute(
            'INSERT INTO client_obligations '
            '(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES (%s,%s,'refund','payable_to_client',%s,%s,%s,'open',%s,%s)",
            (*parameters[:4], due_date, *parameters[4:]),
        )

    def apply_refund_payment(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET status=CASE WHEN amount_due_ntd-%s=0 THEN 'settled' ELSE 'open' "
            'END,amount_due_ntd=amount_due_ntd-%s,projection_version=%s WHERE obligation_identity=%s AND '
            "case_no=%s AND direction='payable_to_client' AND status='open' AND amount_due_ntd>=%s",
            parameters,
        )

    def reopen_receivable_after_reversal(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET amount_due_ntd=amount_due_ntd+%s,status='open',projection_version=%s "
            "WHERE obligation_identity=%s AND case_no=%s AND direction='receivable_from_client' AND "
            "((status='settled' AND amount_due_ntd=0) OR (status='open' AND amount_due_ntd>0))",
            parameters,
        )

    def reopen_refund_after_reversal(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            "UPDATE client_obligations SET amount_due_ntd=amount_due_ntd+%s,status='open',projection_version=%s "
            "WHERE obligation_identity=%s AND case_no=%s AND direction='payable_to_client' AND status IN "
            "('open','settled')",
            parameters,
        )

    def apply_terminal_receipt(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET amount_due_ntd=%s,status=%s,projection_version=%s WHERE case_no=%s '
            "AND obligation_identity=%s AND status='open' AND current_event_id=%s AND amount_due_ntd=%s",
            parameters,
        )

    def establish_terminal_refund(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO client_obligations '
            '(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES (%s,%s,'refund','payable_to_client',%s,%s,%s,'open',%s,%s)",
            parameters,
        )

    def apply_verified_subsidy_coverage(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'UPDATE client_obligations SET amount_due_ntd=%s,status=%s,projection_version=%s WHERE case_no=%s '
            'AND obligation_identity=%s AND projection_version=%s',
            parameters,
        )

    def establish_financial_adjustment(self, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            'INSERT INTO client_obligations '
            '(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) '
            "VALUES (%s,%s,'adjustment',%s,NULL,%s,NULL,'open',%s,%s)",
            parameters,
        )
