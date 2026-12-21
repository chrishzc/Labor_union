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


def test_writer_apply_funding_allows_unique_unpaid_controlled_leg_repair_only():
    from domains.payroll.installments import PayrollInstallment

    facts = _facts(
        ("split-partial", _PARTIAL, (_funding("client", 60000, _MANUAL), _funding("subsidy", 12000, _PARTIAL))),
    )

    class _ApplyFundingCursor:
        def __init__(self, effective_total: int) -> None:
            self.effective_total = effective_total
            self.writes = []

        def execute(self, sql, _params=()):
            assert "FROM staff_obligations o WHERE o.obligation_identity=%s" in sql

        def fetchone(self):
            return {"effective_total": self.effective_total}

        def executemany(self, sql, params):
            assert sql.startswith("INSERT INTO staff_obligation_installments")
            self.writes = list(params)

    # Disallowed unless explicitly opted in.
    disallowed_cursor = _ApplyFundingCursor(67200)
    with pytest.raises(SettlementReviewRequired, match="^staff_obligation_frozen$"):
        StaffObligationWriter(disallowed_cursor, facts).apply_funding(
            "split-partial", (PayrollInstallment("client", 55200, _OLD),),
        )
    assert disallowed_cursor.writes == []

    # Paid subsidy leg cannot be mutated even when allow_controlled_unpaid=True.
    paid_cursor = _ApplyFundingCursor(67200)
    with pytest.raises(SettlementReviewRequired, match="^staff_obligation_frozen$"):
        StaffObligationWriter(paid_cursor, facts).apply_funding(
            "split-partial", (PayrollInstallment("subsidy", 10000, _OLD),), allow_controlled_unpaid=True,
        )
    assert paid_cursor.writes == []

    # Controlled due date change is rejected.
    due_cursor = _ApplyFundingCursor(67200)
    with pytest.raises(SettlementReviewRequired, match="^staff_obligation_frozen$"):
        StaffObligationWriter(due_cursor, facts).apply_funding(
            "split-partial", (PayrollInstallment("client", 55200, _TARGET),), allow_controlled_unpaid=True,
        )
    assert due_cursor.writes == []

    # Sum conservation mismatch is rejected.
    mismatch_cursor = _ApplyFundingCursor(67201)
    with pytest.raises(SettlementReviewRequired, match="^staff_installment_total_mismatch$"):
        StaffObligationWriter(mismatch_cursor, facts).apply_funding(
            "split-partial", (PayrollInstallment("client", 55200, _OLD),), allow_controlled_unpaid=True,
        )
    assert mismatch_cursor.writes == []

    # Updating only the unpaid controlled leg while keeping due_date & total conservation succeeds.
    ok_cursor = _ApplyFundingCursor(67200)
    StaffObligationWriter(ok_cursor, facts).apply_funding(
        "split-partial", (PayrollInstallment("client", 55200, _OLD),), allow_controlled_unpaid=True,
    )
    assert ok_cursor.writes == [("split-partial", "client", 55200, _OLD)]


def test_plan_partial_split_installment_update_rules(monkeypatch):
    from domains.payroll.amount_correction import PayrollAmountConflict
    from domains.payroll.installments import PayrollInstallment
    from infrastructure.mysql import payroll_amount_correction_repository as repo

    class _FakeCursor:
        def __init__(self, root_row):
            self._row = root_row

        def execute(self, _sql, _params=()):
            pass

        def fetchone(self):
            return self._row

    unverified = StaffDetailMutability("payroll_funding_owner_unverified", 12000)
    monkeypatch.setattr(
        "infrastructure.mysql.accounting_freeze.classify_staff_obligation_mutability",
        lambda *_a, **_k: _facts(
            ("ok-partial", _PARTIAL, (_funding("client", 60000, _MUTABLE), _funding("subsidy", 12000, _PARTIAL))),
            ("controlled-partial", _PARTIAL, (_funding("client", 55200, _MANUAL), _funding("subsidy", 12000, _PARTIAL))),
            ("unverified-partial", _PARTIAL, (_funding("client", 60000, unverified), _funding("subsidy", 12000, unverified))),
            ("two-adjustable", _MANUAL, (_funding("client", 60000, _MANUAL), _funding("subsidy", 12000, _MUTABLE))),
        ),
    )

    cur = _FakeCursor({"obligation_identity": "ok-partial", "paid": 12000, "settlement_base_ntd": None})
    mutability, updates = repo._plan_partial_split_installment_update(cur, "synthetic", "ok-partial", 72000, 67200)
    assert mutability.decision("ok-partial") == _PARTIAL
    assert updates == (PayrollInstallment("client", 55200, _OLD),)

    cur_ctrl = _FakeCursor({"obligation_identity": "controlled-partial", "paid": 12000, "settlement_base_ntd": None})
    _, ctrl_updates = repo._plan_partial_split_installment_update(cur_ctrl, "synthetic", "controlled-partial", 67200, 66000)
    assert ctrl_updates == (PayrollInstallment("client", 54000, _OLD),)

    # Frozen obligation (already fully paid or settlement_base_ntd set) falls through to difference separation.
    frozen_cur = _FakeCursor({"obligation_identity": "ok-partial", "paid": 72000, "settlement_base_ntd": None})
    assert repo._plan_partial_split_installment_update(frozen_cur, "synthetic", "ok-partial", 72000, 67200) is None

    # Fails closed when below paid/fixed portion, when 0 adjustable legs, or when >1 adjustable legs.
    with pytest.raises(PayrollAmountConflict, match="^staff_subsidy_split_amount_conflict$"):
        repo._plan_partial_split_installment_update(cur, "synthetic", "ok-partial", 72000, 11000)

    unverified_cur = _FakeCursor({"obligation_identity": "unverified-partial", "paid": 12000, "settlement_base_ntd": None})
    with pytest.raises(PayrollAmountConflict, match="^staff_subsidy_split_amount_conflict$"):
        repo._plan_partial_split_installment_update(unverified_cur, "synthetic", "unverified-partial", 72000, 67200)

    two_cur = _FakeCursor({"obligation_identity": "two-adjustable", "paid": 0, "settlement_base_ntd": None})
    with pytest.raises(PayrollAmountConflict, match="^staff_subsidy_split_amount_conflict$"):
        repo._plan_partial_split_installment_update(two_cur, "synthetic", "two-adjustable", 72000, 67200)


def test_refresh_skips_fully_settled_completed_root_even_with_repairable_funding_row(monkeypatch):
    """Completed roots with effective_total == paid_ntd and balance_ntd == 0 must not raise review error."""
    settled_principal = StaffDetailMutability("payroll_detail_reconciled", 14400)
    facts = _facts(
        ("settled-with-repairable-leg", settled_principal, (
            _funding("client", 14400, _MANUAL),
        )),
        ("settled-with-mutable-leg", StaffDetailMutability("payroll_detail_reconciled", 18000), (
            _funding("client", 18000, _MUTABLE),
        )),
    )
    roots = (
        {
            "obligation_identity": "settled-with-repairable-leg",
            "due_date": _OLD,
            "effective_total": 14400,
            "funding_not_held": True,
            "projected_status": "completed",
            "balance_ntd": 0,
        },
        {
            "obligation_identity": "settled-with-mutable-leg",
            "due_date": _OLD,
            "effective_total": 18000,
            "funding_not_held": True,
            "projected_status": "completed",
            "balance_ntd": 0,
        },
    )
    monkeypatch.setattr(refresh, "lock_staff_payable_refresh_roots", lambda *_: (roots, facts))
    cursor = RecordingCursor()
    assert refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=True) == (0, 0, 0, 0, 0)
    assert refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=False) == (0, 0, 0, 0, 0)
    assert cursor.writes == []


@pytest.mark.parametrize(
    ("effective_total", "paid_ntd", "projected_status", "balance_ntd"),
    [
        (14000, 14400, "completed", 0),
        (14400, 14400, "recovery_required", 0),
        (14400, 14400, "anomaly", 0),
    ],
)
def test_refresh_still_blocks_overpayment_and_anomalous_projected_status(
    monkeypatch, effective_total, paid_ntd, projected_status, balance_ntd,
):
    """True overpayment (effective_total < net_paid) or recovery_required/anomaly must still be blocked."""
    principal = StaffDetailMutability("payroll_detail_reconciled", paid_ntd)
    facts = _facts(("blocked", principal, (_funding("client", paid_ntd, principal), _funding("subsidy", 0, _MANUAL))))
    root = {
        "obligation_identity": "blocked",
        "due_date": _OLD,
        "effective_total": effective_total,
        "funding_not_held": True,
        "projected_status": projected_status,
        "balance_ntd": balance_ntd,
    }
    monkeypatch.setattr(refresh, "lock_staff_payable_refresh_roots", lambda *_: ((root,), facts))
    cursor = RecordingCursor()
    with pytest.raises(SettlementReviewRequired, match="^staff_settlement_review_required$"):
        refresh.refresh_open_staff_payables(cursor, _ORDER, _END, _TARGET, dry_run=False)
    assert cursor.writes == []
