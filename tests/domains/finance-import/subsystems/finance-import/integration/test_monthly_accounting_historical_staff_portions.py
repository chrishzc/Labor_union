from dataclasses import replace
from datetime import date

import pytest

from subsystems.finance_import.accounting_workspace import AccountingBankFact, CaseAccounting
from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery, _project_items
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion


_CASE = "SYNTH-CASE"
_ITEM = StaffAccountingItem(
    "SYNTH-FORMAL", "payable", "synthetic", "synthetic", 1000, 200, True, "v1", "2026-12-15",
    funding_portions=(
        StaffFundingPortion("client", 600, date(2026, 11, 15), 200, 400),
        StaffFundingPortion("subsidy", 400, date(2026, 12, 15), 0, 400),
    ),
)
_CASE_ACCOUNTING = CaseAccounting(_CASE, "synthetic", None, None, 1000, 200, 0, (), (_ITEM,), (), ())


class _Source:
    def __init__(self, marked):
        self.marked = marked

    def case_categories(self):
        return {_CASE: "subsidy"}

    def historical_markers(self):
        return (_CASE,) if self.marked else ()

    def reporting_cases(self, start, end):
        return (_CASE,)

    def prior_receivable_cases(self, before):
        return ()

    def bank_facts(self, start, end):
        return (AccountingBankFact("synth-bank", "2026-11-15", "out", 200, (_CASE,), cash_flow="PS"),)

    def recognitions(self, start, end):
        return ()


@pytest.mark.parametrize("marked", (False, True))
def test_historical_close_preserves_each_formal_funding_due_month_without_inventing_cash(marked):
    case = replace(_CASE_ACCOUNTING, staff_items=(replace(_ITEM, root_settled_ntd=800 if marked else 0),))
    report = MonthlyAccountingQuery(_Source(marked), lambda _: case).query(
        "2026-11", "2026-12", "all", today=date(2026, 12, 18),
    )
    nov, dec = report.rows
    nov_item, = nov.items
    dec_item, = dec.items
    assert [item.identity for item in (nov_item, dec_item)] == [
        "SYNTH-FORMAL:portion:client", "SYNTH-FORMAL:portion:subsidy",
    ]
    assert [item.due_date for item in (nov_item, dec_item)] == ["2026-11-15", "2026-12-15"]
    assert [(i.expected_ntd, i.actual_ntd, i.noncash_ntd, i.remaining_ntd) for i in (nov_item, dec_item)] == (
        [(600, 200, 400, 0), (400, 0, 400, 0)] if marked else [(600, 200, 0, 400), (400, 0, 0, 400)]
    )
    assert len(nov.bank_facts) == (0 if marked else 1)
    assert not dec.bank_facts
    if marked:
        assert all(row.sinopac_out_ntd == row.taishin_out_ntd == 0 for row in report.rows)


@pytest.mark.parametrize(("marked", "root_amount", "stale", "expected_remaining"), [
    (True, 800, True, 0),
    (True, 300, False, 500),
    (False, 800, False, 0),
])
def test_historical_close_does_not_invent_a_split_without_matching_root_evidence(
    marked, root_amount, stale, expected_remaining,
):
    portions = _ITEM.funding_portions
    if stale:
        portions = (replace(portions[0], remaining_ntd=399), portions[1])
    item = replace(_ITEM, root_settled_ntd=root_amount, funding_portions=portions)
    row, = _project_items(_CASE_ACCOUNTING, item, category="subsidy", historically_marked=marked)
    assert (row.identity, row.expected_ntd, row.actual_ntd, row.noncash_ntd, row.remaining_ntd, row.payout_account) == (
        "SYNTH-FORMAL", 1000, 200, root_amount, expected_remaining, None,
    )

def test_historical_close_keeps_single_client_portion_monthly_identity():
    due = date(2026, 12, 15)
    obligation = replace(
        _ITEM, identity="staff-obligation:assignment:1",
        expected_ntd=15360, actual_ntd=0,
        funding_portions=(StaffFundingPortion("client", 15360, due, 0, 15360),),
    )
    def report(marked):
        item = replace(obligation, root_settled_ntd=15360 if marked else 0)
        case = replace(_CASE_ACCOUNTING, staff_items=(item,))
        row, = MonthlyAccountingQuery(_Source(marked), lambda _: case).query(
            "2026-12", "2026-12", "all", today=date(2026, 12, 18),
        ).rows
        projected, = row.items
        return projected

    before, after = report(False), report(True)
    assert before.identity == after.identity == "staff-obligation:assignment:1:portion:client"
    assert before.due_date == after.due_date == due.isoformat()
    assert (after.expected_ntd, after.actual_ntd, after.noncash_ntd, after.remaining_ntd) == (15360, 0, 15360, 0)
