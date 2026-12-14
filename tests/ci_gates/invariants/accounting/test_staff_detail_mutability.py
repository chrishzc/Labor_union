"""Payroll §3.2: protect the reconciled detail; do not freeze the rest of the case."""

from __future__ import annotations

from datetime import date

import pytest

from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability


class _OwnerLedger:
    """Return independent root, cash, control and funding facts to the adapter."""

    def __init__(self, *, root_closed=False, manual=False, paid=0, history=None):
        self.root_closed = root_closed
        self.manual = manual
        self.paid = paid
        self.history = history

    def execute(self, statement, args):
        case_no, = args
        rows = []
        if "finance_case_accounting_markers" in statement:
            rows = [{"found": 1}] if self.root_closed else []
        elif "SELECT obligation_identity,payout_history_exists FROM staff_obligations" in statement:
            rows = [{"obligation_identity": identity, "payout_history_exists": identity == "A" and self.history == "flag"}
                    for identity in ("A", "B")]
        elif "root.assignment_id" in statement:
            rows = [
                {"obligation_identity": "A", "paid": self.paid,
                 "payout_link_count": 2 if self.history in ("taishin", "unknown", "successor") else bool(self.paid),
                 "historical_payment_exists": self.history == "historical"},
                {"obligation_identity": "B", "paid": 0, "payout_link_count": 0,
                 "historical_payment_exists": False},
            ]
        elif "GROUP BY o.obligation_identity" in statement:
            rows = [{"obligation_identity": "A", "paid": self.paid}, {"obligation_identity": "B", "paid": 0}]
        elif "original_bank.format_id" in statement:
            if case_no == "A" and (self.paid or self.history in ("taishin", "unknown")):
                rows = [{"format_id": None if self.history == "unknown" else "taishin",
                         "settled_ntd": self.paid, "link_count": 2 if self.history else 1}]
        elif "FROM payroll_amount_controls c" in statement:
            if case_no == "A" and self.manual:
                rows = [{"amount_mode": "manual", "settlement_base_ntd": None}]
        elif "FROM staff_obligation_installments" in statement:
            rows = [
                {"funding_kind": "client", "amount_ntd": 6000, "due_date": date(2026, 9, 15)},
                {"funding_kind": "subsidy", "amount_ntd": 3000, "due_date": date(2026, 10, 15)},
            ]
        else:
            raise AssertionError(statement)
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(("cash", "manual", "root_closed", "reason"), [
    (0, False, False, None),
    (3000, False, False, "payroll_detail_reconciled"),
    (0, True, False, "payroll_amount_controlled"),
    (3000, True, True, "payroll_root_accounting_closed"),
])
def test_case_detail_does_not_inherit_other_caregivers_cash_or_controls(cash, manual, root_closed, reason):
    """A planned subsidy has no freeze power; paid, manually controlled and Root facts do."""
    state = classify_staff_obligation_mutability(
        _OwnerLedger(root_closed=root_closed, manual=manual, paid=cash), "CASE", lock=True,
    )

    assert state.decision("A").reason_code == reason
    assert state.decision("A").paid_ntd == cash
    assert state.decision("B").mutable is not root_closed
    assert state.decision("not-yet-established").mutable is not root_closed
    portions = {p.funding_kind: p.decision for p in state.installments["A"]}
    assert portions["client"].mutable is not (root_closed or manual)
    assert portions["subsidy"].reason_code == reason

@pytest.mark.parametrize(("evidence", "unaffected_portion_can_change"), [
    ("taishin", True),
    ("unknown", False),
    ("successor", False),
    ("historical", False),
    ("flag", False),
])
def test_zero_net_does_not_erase_protected_payout_evidence(evidence, unaffected_portion_can_change):
    """Payroll §3.2: a reversal does not make posted evidence editable."""
    state = classify_staff_obligation_mutability(_OwnerLedger(history=evidence), "CASE", lock=True)
    assert not state.decision("A").mutable
    assert state.decision("A").paid_ntd == 0
    assert state.decision("B").mutable
    portions = {part.funding_kind: part.decision for part in state.installments["A"]}
    assert not portions["subsidy"].mutable
    assert portions["client"].mutable is unaffected_portion_can_change
