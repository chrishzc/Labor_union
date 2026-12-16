"""Historical split closure is read-only and bypasses obsolete receipt readiness."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
from infrastructure.mysql import case_list_accounting_repository as list_read
from infrastructure.mysql import open_accounting_refresh_repository as refresh
from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
from subsystems.finance_import.accounting_workspace import AccountingWorkspace
from subsystems.finance_import.case_list_accounting import resolve_case_collection
from subsystems.finance_import.staff_case_settlement import StaffSettlementFacts, StaffSettlementLine


@pytest.mark.parametrize("historical", [True, False])
def test_list_projection_and_drawer_agree_even_when_strict_receipt_cannot_be_created(historical):
    case = "115000001"
    items = tuple(
        ClientAccountingItem(stage, "receivable", stage, "Synthetic", billed, paid, True, "1", None,
                             payment_stage=stage)
        for stage, billed, paid in (("deposit", 0, 0), ("first", 48000, 36000), ("second", 0, 0))
    )
    terms = ClientCasePaymentTerms(historical_stages=historical)
    plan = CaseSubsidyPlan(case, 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-09-01"),))
    evidence = ReconciledSubsidyEvidence((("client:20", 36000),))
    staff = StaffSettlementFacts((StaffSettlementLine("staff", 1, 1, 48000, 0, 48000),),
                                 ((1, 1, ()),), roster_known=True)
    strict_reason = "subsidy_coverage_stage_ambiguous"
    strict_reads = []
    collection = resolve_case_collection(
        items, terms, has_client_cash=True, staff_total=48000,
        subsidy=12000, gross_total=48000, evidence=evidence, arrangement=None,
        plan=plan, staff_settlement=staff,
    )
    projection = list_read._CaseListProjection(items, 48000, (), terms, 48000, collection)
    listed = projection.source(48000, projection.historical_mismatch(),
                               None if collection.historical_split_review else strict_reason,
                               None, None, False).accounting

    class State:
        def case_client(self, _): return "Synthetic"
        def dismissed(self, _, **kwargs): return {}

    def pending(case_no):
        strict_reads.append(case_no)
        return strict_reason

    drawer = AccountingWorkspace(
        State(), lambda *args, **kwargs: (items, ()), lambda *args, **kwargs: ((), ()),
        plan=lambda _: plan, case_total=lambda _: 48000, subsidy=lambda _: 12000,
        payment_terms=lambda _: terms, staff_settlement=lambda _: staff,
        subsidy_evidence=lambda *args, **kwargs: evidence, subsidy_coverage_pending_reason=pending,
    ).query(case)

    assert listed.ongoing_completed is drawer.ongoing_completed is historical
    assert listed.ongoing_blocking_reasons == drawer.ongoing_blocking_reasons
    assert strict_reads == ([] if historical else [case])


def test_refresh_does_not_write_or_report_review_for_closed_historical_split(monkeypatch):
    order_status = "歷史訂單－服務完成"
    events = []
    cursor = SimpleNamespace(
        execute=lambda statement, *_: events.append(statement),
        fetchone=iter(({"case_no": "A", "status": order_status}, None, {"saved_scheme": "split", "order_status": order_status})).__next__,
    )
    connection = SimpleNamespace(cursor=lambda *_: nullcontext(cursor))
    monkeypatch.setattr(refresh, "MySqlUnitOfWork", lambda _: nullcontext())
    monkeypatch.setattr(list_read, "query_case_list_accounting", lambda conn, case, status: (
        events.append((conn, case, status)) or SimpleNamespace(
            accounting_read_failed=False, accounting=SimpleNamespace(ongoing_completed=True),
        )
    ))
    result = refresh.MySqlOpenAccountingRefreshRepository(connection).refresh_case("A", actor="fixture")
    assert not result.changed
    assert not result.settlement_blocked
    assert len(events) == 4
    assert events[-1] == (connection, "A", order_status)
