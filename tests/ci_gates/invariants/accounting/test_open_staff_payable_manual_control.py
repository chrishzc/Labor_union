from datetime import date

import pytest

from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql import open_staff_payable_refresh as refresh
from infrastructure.mysql.accounting_freeze import StaffDetailMutability, StaffInstallmentMutability, StaffObligationMutability
from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired, StaffObligationWriter

_OLD = date(2027, 1, 15)
_END = date(2027, 1, 31)
_TARGET = date(2027, 2, 15)
_ORDER = {"case_no": "synthetic-case", "staff_payment_due_date": _TARGET}
_MUTABLE = StaffDetailMutability()
_MANUAL = StaffDetailMutability("payroll_amount_controlled")
_PARTIAL = StaffDetailMutability("payroll_detail_reconciled", 5000)


class RecordingCursor:
    def __init__(self):
        self.writes = []

    def execute(self, sql, params):
        assert sql.startswith("UPDATE staff_")
        self.writes.append(params)


def _root(key, total=12000):
    return {"obligation_identity": key, "due_date": _OLD, "effective_total": total,
            "funding_not_held": True, "projected_status": None}


def _funding(kind, amount, decision=_MUTABLE):
    return StaffInstallmentMutability(kind, amount, _OLD, decision)


def _facts(*rows):
    return StaffObligationMutability(False, {key: decision for key, decision, _ in rows},
                                     {key: parts for key, _, parts in rows}, {})


@pytest.mark.parametrize("manual_amount", [12000, 12500])
def test_refresh_reconciles_unpaid_manual_funding_to_effective_amount_and_keeps_explicit_dates(monkeypatch, manual_amount):
    """Use the effective amount without replacing the manual decision or booked history."""
    facts = _facts(("manual", _MANUAL, (_funding("client", 12000, _MANUAL),)),
                   ("automatic", _MUTABLE, (_funding("client", 12000),)))
    monkeypatch.setattr(refresh, "lock_staff_payable_refresh_roots",
                        lambda *_: ((_root("manual", manual_amount), _root("automatic")), facts))
    cursor = RecordingCursor()
    expected = (0, 1, 1, int(manual_amount != 12000), 0)
    assert refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=True) == expected
    assert cursor.writes == []
    assert refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=False) == expected
    manual_writes = [] if manual_amount == 12000 else [(manual_amount, _OLD, "manual", "client")]
    assert cursor.writes == [*manual_writes, (_TARGET, "automatic"), (12000, _TARGET, "automatic", "client")]


def test_writer_cannot_apply_a_controlled_plan():
    facts = _facts(("manual", _MANUAL, (_funding("client", 12000, _MANUAL),)))
    cursor = RecordingCursor()
    writer = StaffObligationWriter(cursor, facts)
    for due_date, installments in [(_TARGET, []), (None, [(12000, _TARGET, "client")])]:
        with pytest.raises(SettlementReviewRequired, match="^staff_obligation_frozen$"):
            writer.maintain(_root("manual"), due_date=due_date, installments=installments)
    assert cursor.writes == []


def test_writer_rejects_a_plan_that_would_break_funding_conservation():
    facts = _facts(("automatic", _MUTABLE, (_funding("client", 12000),)))
    cursor = RecordingCursor()
    writer = StaffObligationWriter(cursor, facts)
    with pytest.raises(SettlementReviewRequired, match="^staff_installment_total_mismatch$"):
        writer.maintain(_root("automatic"), due_date=_TARGET, installments=[(11999, _TARGET, "client")])
    assert cursor.writes == []


def test_partial_payout_locks_its_linked_leg_not_the_other_unpaid_leg(monkeypatch):
    """Payroll §3.2: a linked bank payment protects the allocated leg, not a different one."""
    facts = _facts(("partial", _PARTIAL, (_funding("client", 8000, _PARTIAL), _funding("subsidy", 4000))))
    monkeypatch.setattr(refresh, "lock_staff_payable_refresh_roots", lambda *_: ((_root("partial"),), facts))
    cursor = RecordingCursor()
    assert refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=False) == (0, 0, 1, 0, 0)
    assert cursor.writes == [(4000, funding_due_date(_END, directly_subsidized=True), "partial", "subsidy")]


@pytest.mark.parametrize("principal", [11999, 12000])
def test_complete_funding_writer_uses_the_locked_principal(principal):
    """Payroll §2.1: reject a proposed split that doesn't conserve the stored principal."""
    from domains.payroll.installments import PayrollInstallment
    from infrastructure.mysql.staff_payable_refresh_writer import write_complete_staff_funding_projection

    class FundingCursor:
        writes = []

        def execute(self, sql, params):
            assert "FROM staff_obligations" in sql and "FOR UPDATE" in sql
            assert params == ("unpaid-root",)

        def fetchone(self):
            return {"effective_total": principal}

        def executemany(self, sql, params):
            assert sql.startswith("INSERT INTO staff_obligation_installments")
            self.writes = list(params)

    cursor = FundingCursor()
    desired = [PayrollInstallment("client", 8000, _OLD), PayrollInstallment("subsidy", 4000, _TARGET)]
    if principal == 11999:
        with pytest.raises(SettlementReviewRequired, match="^staff_installment_total_mismatch$"):
            write_complete_staff_funding_projection(cursor, "unpaid-root", desired, replace=True)
        assert cursor.writes == []
    else:
        write_complete_staff_funding_projection(cursor, "unpaid-root", desired, replace=True)
        assert cursor.writes == [("unpaid-root", "client", 8000, _OLD), ("unpaid-root", "subsidy", 4000, _TARGET)]
