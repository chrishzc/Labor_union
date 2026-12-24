"""Shared MySQL predicates for accounting history and manual intervention."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from pymysql.cursors import DictCursor

from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount
from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER


_CLIENT_MANUAL_OVERRIDE = (
    "SELECT 1 FROM client_finance_amount_controls c "
    "JOIN client_obligations o ON o.obligation_identity=c.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1"
)
_STAFF_MANUAL_OVERRIDE = (
    "SELECT 1 FROM payroll_amount_controls c "
    "JOIN staff_obligations o ON o.obligation_identity=c.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1"
)
_STAFF_PAYOUT_LINK = (
    "SELECT 1 FROM staff_payout_obligation_links l "
    "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
    "WHERE o.case_no=%s LIMIT 1"
)
_STAFF_PAYOUT_HISTORY = (
    "SELECT 1 FROM staff_obligations WHERE case_no=%s AND payout_history_exists=1 LIMIT 1"
)
_HISTORICAL_STAFF_PAYOUT = (
    "SELECT 1 FROM historical_staff_payout_events WHERE case_no=%s LIMIT 1"
)
_PAID_SUBSIDY_INSTALLMENT = (
    "SELECT 1 FROM staff_obligation_installments i "
    "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity "
    "LEFT JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND i.funding_kind='subsidy' AND i.amount_ntd>0 "
    "AND (o.payout_history_exists=1 OR l.obligation_identity IS NOT NULL) LIMIT 1"
)


def _case_has_fact(cursor: DictCursor, case_no: str, sql: str, *, lock: bool) -> bool:
    cursor.execute(sql + (" FOR UPDATE" if lock else ""), (case_no,))
    return cursor.fetchone() is not None


def has_client_manual_override(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _CLIENT_MANUAL_OVERRIDE, lock=lock)


def has_staff_manual_override(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _STAFF_MANUAL_OVERRIDE, lock=lock)


def staff_principal_control_predicate(alias: str) -> str:
    """Use only a trusted, static SQL alias supplied by the caller."""
    return f"({alias}.amount_mode='manual' OR {alias}.settlement_base_ntd IS NOT NULL)"


def has_staff_principal_control(cursor: DictCursor, obligation_identity: str, *, lock: bool) -> bool:
    """Re-read and lock controls for the exact obligation about to be changed."""
    return any(_staff_amount_control(cursor, obligation_identity, lock=lock))


def _staff_amount_control(cursor: DictCursor, identity: str, *, lock: bool) -> tuple[bool, bool]:
    cursor.execute(
        "SELECT c.amount_mode,c.settlement_base_ntd FROM payroll_amount_controls c "
        "WHERE c.obligation_identity=%s" + (" FOR UPDATE" if lock else ""),
        (identity,),
    )
    control = cursor.fetchone()
    return (control["amount_mode"] == "manual", control["settlement_base_ntd"] is not None) if control else (False, False)


@dataclass(frozen=True, slots=True)
class StaffDetailMutability:
    reason_code: str | None = None
    paid_ntd: int = 0

    @property
    def mutable(self) -> bool:
        return self.reason_code is None


@dataclass(frozen=True, slots=True)
class StaffInstallmentMutability:
    funding_kind: str
    amount_ntd: int
    due_date: date | None
    decision: StaffDetailMutability


@dataclass(frozen=True, slots=True)
class StaffObligationMutability:
    root_closed: bool
    obligations: dict[str, StaffDetailMutability]
    installments: dict[str, tuple[StaffInstallmentMutability, ...]]
    evidence: dict[str, dict]

    def decision(self, identity: str) -> StaffDetailMutability:
        existing = self.obligations.get(identity)
        if existing is not None:
            return existing
        return StaffDetailMutability("payroll_root_accounting_closed" if self.root_closed else None)


def staff_detail_mutability(
    *, root_closed: bool, controlled: bool, paid_ntd: int, posted_history: bool = False,
) -> StaffDetailMutability:
    """Decide mutability for one principal or funding segment, not its case."""
    reason = (
        "payroll_root_accounting_closed" if root_closed else
        "payroll_detail_reconciled" if paid_ntd != 0 or posted_history else
        "payroll_amount_controlled" if controlled else None
    )
    return StaffDetailMutability(reason, paid_ntd)


def has_root_accounting_marker(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(
        cursor, case_no, "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s", lock=lock,
    )


def classify_staff_obligation_mutability(cursor, case_no: str, *, lock: bool) -> StaffObligationMutability:
    """Read staff settlement decisions under the case's existing owner locks."""
    from infrastructure.mysql.staff_payout_repository import (
        _funding_settlement_rows, project_staff_funding_settlements, staff_funding_kind_for_bank,
    )

    suffix = " FOR UPDATE" if lock else ""
    root_closed = has_root_accounting_marker(cursor, case_no, lock=lock)
    cursor.execute(
        "SELECT obligation_identity,payout_history_exists FROM staff_obligations "
        "WHERE case_no=%s AND status<>'cancelled' ORDER BY obligation_identity" + suffix, (case_no,),
    )
    obligations = tuple(cursor.fetchall())
    evidence = _staff_payment_evidence(cursor, case_no)
    cursor.execute(
        "SELECT o.obligation_identity, COALESCE(SUM(CASE WHEN p.event_type='payout' "
        "THEN l.allocated_amount_ntd WHEN p.event_type IN ('return','reversal') "
        "THEN -l.allocated_amount_ntd ELSE 0 END),0) AS paid "
        "FROM staff_obligations o LEFT JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
        "LEFT JOIN staff_payout_events p ON p.id=l.payout_event_id WHERE o.case_no=%s "
        "AND o.status<>'cancelled' GROUP BY o.obligation_identity", (case_no,),
    )
    detail_paid = {row["obligation_identity"]: int(row["paid"]) for row in cursor.fetchall()}
    principals = {}
    installments = {}
    for obligation in obligations:
        identity = obligation["obligation_identity"]
        funding_rows = _funding_settlement_rows(cursor, identity)
        paid, unclassified = project_staff_funding_settlements(funding_rows)
        posted_kinds = {staff_funding_kind_for_bank(item["format_id"]) for item in funding_rows}
        direct_links = sum(int(item["link_count"]) for item in funding_rows)
        row = evidence.get(identity, {})
        linked_elsewhere = int(row.get("payout_link_count", 0)) > direct_links
        historical_payment = bool(row.get("historical_payment_exists"))
        unmatched_flag = (bool(obligation["payout_history_exists"]) or row.get("status") == "settled") and not direct_links
        total_paid = max(sum(paid.values()), detail_paid.get(identity, 0), int(row.get("paid", 0)))
        controlled, settlement_base = _staff_amount_control(cursor, identity, lock=lock)
        principal = staff_detail_mutability(
            root_closed=root_closed, controlled=controlled, paid_ntd=total_paid,
            posted_history=bool(direct_links or linked_elsewhere or historical_payment or unmatched_flag or settlement_base),
        )
        principals[identity] = principal

        cursor.execute(
            "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
            "WHERE obligation_identity=%s ORDER BY funding_kind" + suffix, (identity,),
        )
        portions = tuple(cursor.fetchall())
        unexplained = (
            unclassified or None in posted_kinds or linked_elsewhere or historical_payment
            or unmatched_flag or settlement_base or total_paid != sum(paid.values())
        )
        installments[identity] = tuple(
            StaffInstallmentMutability(
                part["funding_kind"], int(part["amount_ntd"]), part["due_date"],
                StaffDetailMutability("payroll_funding_owner_unverified", total_paid)
                if unexplained and principal.reason_code == "payroll_detail_reconciled" else
                staff_detail_mutability(
                    root_closed=root_closed, controlled=controlled,
                    paid_ntd=paid.get(part["funding_kind"], 0),
                    posted_history=part["funding_kind"] in posted_kinds,
                ),
            )
            for part in portions
        )
    return StaffObligationMutability(root_closed, principals, installments, evidence)


def has_staff_payout_history(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Include historical evidence and links even if the balance was reversed."""
    return any(_case_has_fact(cursor, case_no, sql, lock=lock) for sql in (
        _STAFF_PAYOUT_LINK, _STAFF_PAYOUT_HISTORY, _HISTORICAL_STAFF_PAYOUT,
    ))


def has_paid_subsidy_installment(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _PAID_SUBSIDY_INSTALLMENT, lock=lock)


def is_case_accounting_intervened(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Protect the full case after either side receives payment or a manual override."""
    from infrastructure.mysql.holiday_repricing import (
        load_frozen_holiday_amounts,
        load_frozen_holiday_case_total,
    )

    return (
        load_frozen_holiday_amounts(cursor, case_no, lock=lock) is not None
        or load_frozen_holiday_case_total(cursor, case_no) is not None
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or has_client_manual_override(cursor, case_no, lock=lock)
        or has_paid_subsidy_installment(cursor, case_no, lock=lock)
    )


def is_staff_payroll_accounting_frozen(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Protect staff payroll without treating customer cash or overrides as staff history."""
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total

    return (
        has_staff_payout_history(cursor, case_no, lock=lock)
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or load_frozen_holiday_case_total(cursor, case_no) is not None
    )


def _subsidy_plan_hard_freeze(cursor: DictCursor, case_no: str, *, lock: bool) -> bool:
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total

    return (
        load_frozen_holiday_case_total(cursor, case_no) is not None
        or _case_has_fact(
            cursor, case_no,
            "SELECT 1 FROM order_terms_apply_receipts terms "
            "WHERE terms.case_no=%s AND JSON_EXTRACT(terms.result_snapshot,'$.accounting_freeze_reminder') IS NOT NULL "
            "AND NOT JSON_CONTAINS_PATH(terms.result_snapshot,'one','$.split_shortening_coverage_target') "
            "AND NOT (COALESCE(JSON_TYPE(JSON_EXTRACT(terms.result_snapshot,'$.early_end_accounting_reconciled')),'NULL')='BOOLEAN' "
            "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(terms.result_snapshot,'$.early_end_accounting_reconciled')),'false')='true') "
            "AND NOT (COALESCE(JSON_TYPE(JSON_EXTRACT(terms.result_snapshot,'$.started_service_accounting_reconciled')),'NULL')='BOOLEAN' "
            "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(terms.result_snapshot,'$.started_service_accounting_reconciled')),'false')='true') "
            "AND NOT EXISTS(SELECT 1 FROM admin_command_receipts repair "
            "WHERE repair.command_family='unsettled-accounting-adjustment/v1' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.case_no'))=terms.case_no "
            "AND JSON_TYPE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.order_terms_receipt_id'))='INTEGER' "
            "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.order_terms_receipt_id')) AS UNSIGNED)=terms.id "
            "AND JSON_UNQUOTE(JSON_EXTRACT(repair.result_snapshot,'$.early_end_reconciliation.status')) "
            "IN ('settled','deferred_until_completion')) "
            "LIMIT 1",
            lock=lock,
        )
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or has_client_manual_override(cursor, case_no, lock=lock)
    )


def is_subsidy_plan_accounting_frozen(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Retain the broad freeze for rewriting any existing payroll or plan."""
    return (
        _subsidy_plan_hard_freeze(cursor, case_no, lock=lock)
        or _case_has_fact(cursor, case_no, _STAFF_PAYOUT_LINK, lock=lock)
        or _case_has_fact(cursor, case_no, _HISTORICAL_STAFF_PAYOUT, lock=lock)
        or _case_has_fact(
            cursor, case_no,
            "SELECT 1 FROM staff_obligations "
            "WHERE case_no=%s AND status<>'cancelled' AND payout_history_exists=1 LIMIT 1",
            lock=lock,
        )
    )


_STAFF_SELF_PAY_BANK_EVIDENCE = (
    "FROM staff_payout_obligation_links l "
    "JOIN staff_payout_events e ON e.id=l.payout_event_id "
    "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
)

# A legacy import is not itself a bank identity. Require a formal ordinary staff
# payout classification, same root allocation, and no conflicting purpose.
_LEGACY_SELF_PAY = (
    "b.format_id='legacy' AND b.classification_type IN ('staff_payout','staff_salary') "
    "AND o.status<>'cancelled' AND o.direction='payable_to_staff' "
    "AND o.obligation_kind='service_pay' "
    "AND LOWER(CONCAT_WS(' ',b.source_bank_account,b.summary,b.memo,b.classification_reason)) "
    "NOT REGEXP 'taishin|staff_legacy_subsidy|台新|臺新|補助|p台|r台' "
    "AND NOT EXISTS (SELECT 1 FROM finance_import_classification_events origin "
    "WHERE origin.finance_import_row_id=b.id "
    "AND LOWER(CONCAT_WS(' ',origin.reason,origin.evidence)) "
    "REGEXP 'taishin|staff_legacy_subsidy|台新|臺新|補助|p台|r台') "
    # A transfer fee may make the bank cash less than the credited amount, never more.
    "AND e.amount_ntd <= (SELECT SUM(credited.allocated_amount_ntd) "
    "FROM staff_payout_obligation_links credited WHERE credited.payout_event_id=e.id) "
    "AND (SELECT SUM(paid.allocated_amount_ntd) FROM staff_payout_obligation_links paid "
    "JOIN staff_payout_events paid_event ON paid_event.id=paid.payout_event_id "
    "WHERE paid.obligation_identity=o.obligation_identity AND paid_event.event_type='payout') "
    f"<= {effective_staff_obligation_amount('o')}"
)

_CONFIRMED_SELF_PAY = (
    "e.event_type='payout' AND e.staff_id=o.staff_id AND (b.format_id='sinopac' OR ("
    + _LEGACY_SELF_PAY + ")) "
    "AND b.direction='outgoing' AND b.reconciliation_status<>'excluded' "
    "AND COALESCE(b.summary,'')<>'人工補登' "
    "AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links other "
    "JOIN staff_obligations other_owner ON other_owner.obligation_identity=other.obligation_identity "
    "WHERE other.payout_event_id=e.id AND other_owner.case_no<>o.case_no)"
)


def has_settled_subsidy_return(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Include prior subsidy events even when a later reversal netted them to zero."""
    return _case_has_fact(
        cursor, case_no,
        "SELECT 1 FROM client_ledger_entries WHERE case_no=%s AND "
        "entry_type IN ('subsidy_return','subsidy_advance','subsidy_return_reversal',"
        "'subsidy_advance_reversal') LIMIT 1",
        lock=lock,
    )


def has_self_pay_staff_payout(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(
        cursor, case_no,
        "SELECT 1 " + _STAFF_SELF_PAY_BANK_EVIDENCE
        + " JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND (" + _CONFIRMED_SELF_PAY + ") LIMIT 1",
        lock=lock,
    )


def has_only_verified_self_pay_funding(
    cursor: DictCursor, case_no: str, *, lock: bool, require_paid: bool,
) -> bool:
    """Certify no protected subsidy lineage; do not infer never paid from a zero net."""
    if _subsidy_plan_hard_freeze(cursor, case_no, lock=lock):
        return False
    blockers = (
        "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s LIMIT 1",
        _HISTORICAL_STAFF_PAYOUT,
        "SELECT 1 FROM historical_staff_payout_projections p JOIN staff_obligations o "
        "ON o.obligation_identity=p.obligation_identity WHERE o.case_no=%s LIMIT 1",
        "SELECT 1 FROM historical_staff_payout_obligation_links l JOIN staff_obligations o "
        "ON o.obligation_identity=l.obligation_identity WHERE o.case_no=%s LIMIT 1",
        "SELECT 1 " + _STAFF_SELF_PAY_BANK_EVIDENCE
        + " JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE o.case_no=%s AND NOT COALESCE((" + _CONFIRMED_SELF_PAY + "), FALSE) LIMIT 1",
        "SELECT 1 FROM staff_obligations o WHERE o.case_no=%s AND o.payout_history_exists=1 "
        "AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links l "
        "WHERE l.obligation_identity=o.obligation_identity) LIMIT 1",
    )
    if has_settled_subsidy_return(cursor, case_no, lock=lock):
        return False
    if any(_case_has_fact(cursor, case_no, sql, lock=lock) for sql in blockers):
        return False
    return not require_paid or has_self_pay_staff_payout(cursor, case_no, lock=lock)

def _staff_payment_evidence(cursor, case_no):
    cursor.execute(
        "SELECT root.obligation_identity,root.assignment_id,root.staff_id,"
        "CASE WHEN MAX(historical.confirmation_kind) IS NOT NULL THEN 'settled' ELSE root.status END AS status,"
        f"ANY_VALUE({effective_staff_obligation_amount('root')}) AS amount_due_ntd,"
        "COALESCE(SUM(CASE WHEN p.event_type='payout' THEN l.allocated_amount_ntd "
        "WHEN p.event_type IN ('return','reversal') THEN -l.allocated_amount_ntd ELSE 0 END),0) "
        "+ COALESCE(MAX(CASE WHEN historical.confirmation_kind='paid' THEN historical.amount_snapshot_ntd END),0) AS paid,"
        "COUNT(l.payout_event_id) AS payout_link_count,"
        "MAX(historical.confirmation_kind IS NOT NULL OR EXISTS (SELECT 1 FROM historical_staff_payout_obligation_links h "
        "WHERE h.obligation_identity=obligation.obligation_identity)) AS historical_payment_exists "
        "FROM staff_obligations root LEFT JOIN historical_staff_payout_projections historical "
        "ON historical.obligation_identity=root.obligation_identity "
        "AND historical.obligation_payroll_version=root.payroll_version "
        f"AND historical.amount_snapshot_ntd={effective_staff_obligation_amount('root')} "
        "LEFT JOIN staff_obligations obligation "
        "ON obligation.case_no=root.case_no AND (obligation.obligation_identity=root.obligation_identity "
        "OR obligation.source_obligation_identity=root.obligation_identity) "
        "LEFT JOIN staff_payout_obligation_links l ON l.obligation_identity=obligation.obligation_identity "
        "LEFT JOIN staff_payout_events p ON p.id=l.payout_event_id "
        "WHERE root.case_no=%s AND root.obligation_kind='service_pay' AND root.status<>'cancelled' "
        "GROUP BY root.obligation_identity,root.assignment_id,root.staff_id,root.status", (case_no,),
    )
    return {row["obligation_identity"]: row for row in cursor.fetchall()}


__all__ = [
    "ACCOUNTING_FREEZE_REMINDER",
    "classify_staff_obligation_mutability",
    "has_client_manual_override",
    "has_paid_subsidy_installment",
    "has_staff_manual_override",
    "has_staff_principal_control",
    "staff_principal_control_predicate",
    "has_only_verified_self_pay_funding",
    "has_staff_payout_history",
    "has_self_pay_staff_payout",
    "has_settled_subsidy_return",
    "is_case_accounting_intervened",
    "is_staff_payroll_accounting_frozen",
    "is_subsidy_plan_accounting_frozen",
]
