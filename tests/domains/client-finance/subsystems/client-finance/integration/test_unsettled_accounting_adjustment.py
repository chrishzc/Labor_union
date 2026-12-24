from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
import json

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms, ExistingClientStageObligation,
)
from domains.client_finance.reconciliation import PaymentStage
from domains.payroll.calculation import OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms, rate_snapshot
from infrastructure.mysql import unsettled_accounting_adjustment as adjustment
from infrastructure.mysql.client_obligation_writer import ClientObligationMutability
from infrastructure.mysql.accounting_freeze import (
    StaffInstallmentMutability, StaffObligationMutability, staff_detail_mutability,
)
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientAccountingTransaction
from subsystems.client_finance.pricing_configuration import PricingConflict
from subsystems.payroll.rebuild_workflow import ExistingStaffObligation, PayrollRebuildFacts


CASE = "synthetic-current-two-caregivers"
START = date(2026, 11, 25)
DUE = date(2027, 1, 15)
DAYS = tuple(START + timedelta(days=i) for i in (0, 1, 2, 3, 5, 6, 7, 9))


class _Connection:
    """Transactional harness. Calculation and orchestration use the production services."""
    def __init__(self):
        self.receipts = {}
        self.latest_terms_receipt = None
        self.connection = self
        self.log = []
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self, *args):
        return self

    def execute(self, sql, params):
        if "SELECT scheme,version" in sql:
            self.row = self.scheme
        elif "SELECT result_snapshot,order_version,scheduling_version,lifecycle_status FROM order_terms_apply_receipts" in sql:
            self.row = self.latest_terms_receipt
        elif "SELECT 1 FROM finance_case_accounting_markers" in sql:
            self.row = {"marker": 1} if self.accounting_closed else None
        elif "AS effective_total FROM staff_obligations o" in sql:
            current = self.persisted_staff.get(params[0])
            self.row = {"effective_total": current} if current is not None else None
        elif "INSERT INTO staff_obligation_installments" in sql:
            identity, kind, value, due = params
            self.funding_writes[(identity, kind)] = (value, due)
        elif "SELECT c.amount_mode" in sql:
            self.row = self.controls.get(params[0])
        elif "SELECT actor,request_fingerprint,result_snapshot" in sql:
            self.row = self.receipts.get(params[0])
        elif "INSERT INTO admin_command_receipts" in sql:
            key, digest, _, actor, _, payload = params
            self.receipts[key] = dict(actor=actor, request_fingerprint=digest, result_snapshot=payload)
        else:
            raise AssertionError(sql)
        self.log.append(("query", sql))

    def executemany(self, sql, rows):
        for row in rows:
            self.execute(sql, row)

    def fetchone(self):
        return self.row

    def begin(self):
        self.log.append(("begin",))

    def rollback(self):
        self.log.append(("rollback",))

    def commit(self):
        self.log.append(("commit",))


@pytest.fixture
def situation(monkeypatch):
    conn = _Connection()
    conn.controls = {}
    conn.accounting_closed = False
    conn.prior_roots = ()
    conn.scheme = {"scheme": "advance", "version": 4}
    conn.order = {"case_no": CASE, "status": "訂單完成", "lifecycle_version": 27}
    conn.shortening = SimpleNamespace(receipt_id=41, scheduling_version=10)
    conn.cash_evidence = None
    conn.legacy_freeze_receipt = False
    conn.holiday = None
    conn.holiday_default = 1
    conn.payroll_paid = 0
    conn.funding = ()
    conn.funding_writes = {}
    conn.scheduling_generation = None
    conn.split_subsidy_ntd = 12000
    conn.legacy_evidence = None
    conn.changed = []
    conn.persisted_staff = {}
    dates = tuple(ClientChargeDay(day, False) for day in DAYS)
    deposit = ExistingClientStageObligation("deposit", PaymentStage.DEPOSIT, MoneyNTD(12000), MoneyNTD(12000),
                                            START, True, MoneyNTD(12000))
    first = ExistingClientStageObligation("first", PaymentStage.FIRST, MoneyNTD(24000), MoneyNTD(2000),
                                          START, True, MoneyNTD(2000))
    conn.finance = ClientFinanceTermsFacts(CASE, 55, 8, MoneyNTD(0), dates,
                                          ClientPaymentTerms(5, MoneyNTD(300), START, START, None), (deposit, first))
    staff = tuple(OfficialAssignmentServiceFacts(f"assignment:{i}", i, DAYS[index:index+4])
                  for i, index in ((1, 0), (2, 4)))
    roots = tuple(ExistingStaffObligation(f"assignment:{i}", f"staff:{i}", MoneyNTD(value), False, DUE)
                  for i, value in ((1, 16800), (2, 19200)))
    conn.payroll = PayrollRebuildFacts(
        CASE, 9, staff,
        tuple(rate_snapshot(assignment.assignment_identity, "fixture", PayrollPolicyKind.CITIZEN)
              for assignment in staff), PayrollTerms(8, 8, MoneyNTD(0)), (), roots, DUE,
    )
    conn.items_extra = {}
    conn.client_protection = {}
    monkeypatch.setattr(adjustment, "classify_client_obligation_mutability", lambda *_a, **_kw:
        ClientObligationMutability(conn.accounting_closed, {
            row.obligation_identity: conn.client_protection.get(row.obligation_identity)
            for row in conn.finance.existing_obligations
        }))

    def items(*args, **kw):
        result = tuple(ClientAccountingItem(
            root.obligation_identity, "receivable", root.payment_stage.value, "fixture",
            root.contracted_amount.amount, root.net_receipt_amount.amount, root.formal_history_exists, "1", None,
            settled=(root.net_receipt_amount == root.contracted_amount), **conn.items_extra.get(root.obligation_identity, {}),
        ) for root in conn.finance.existing_obligations)
        ledger = tuple(ClientAccountingTransaction(
            "posted:" + item.identity, item.identity, START.isoformat(), "receipt", item.actual_ntd, "fixture",
        ) for item in result if item.actual_ntd)
        return result, ledger

    monkeypatch.setattr(adjustment, "select_order", lambda *_args, **_kw: conn.order)
    monkeypatch.setattr(adjustment, "select_scheduling_aggregate", lambda *_args, **_kw: {
        "aggregate_version": 10, "effective_generation_id": conn.scheduling_generation,
    })
    monkeypatch.setattr(adjustment, "find_formal_payroll_generation", lambda *_args, **_kw: conn.scheduling_generation)
    monkeypatch.setattr(adjustment, "preflight_staff_ids", lambda *_args: (1, 2))
    monkeypatch.setattr(adjustment, "lock_staff_mutexes", lambda *_args: None)
    monkeypatch.setattr(adjustment, "is_holiday_pricing_excluded", lambda *_args, **_kw: False)
    monkeypatch.setattr(adjustment, "find_service_shortening_pricing_basis", lambda *_args, **_kw: conn.shortening)
    monkeypatch.setattr(adjustment, "_needs_legacy_shortening_reconciliation", lambda *_a, **_k: conn.legacy_freeze_receipt, raising=False)
    monkeypatch.setattr(adjustment, "load_full_subsidy_client_cash", lambda *_args: {CASE: conn.cash_evidence} if conn.cash_evidence else {}, raising=False)
    monkeypatch.setattr(adjustment, "load_frozen_holiday_case_total", lambda *_args, **_kw: conn.holiday)
    monkeypatch.setattr(adjustment, "load_calculable_client_finance_facts", lambda *_args, **_kw: (conn.finance, None))
    monkeypatch.setattr(adjustment, "query_case_accounting", items)
    monkeypatch.setattr(adjustment, "lock_service_pay_owners", lambda *_args, **_kw: conn.prior_roots, raising=False)
    def mutable_details(*_args, **_kwargs):
        evidence = conn.legacy_evidence
        if evidence is None:
            evidence = {
                "staff:1": {"staff_id": 1, "status": "open", "paid": conn.payroll_paid},
                "staff:2": {"staff_id": 2, "status": "open", "paid": 0},
            }
        evidence = {**evidence, **{
            identity: {"status": "open", "paid": 0}
            for identity in conn.persisted_staff if identity not in evidence
        }}
        decisions = {identity: staff_detail_mutability(
            root_closed=conn.accounting_closed, controlled=identity in conn.controls, paid_ntd=int(row["paid"]),
        ) for identity, row in evidence.items()}
        funding = {"staff:1": tuple(StaffInstallmentMutability(
            portion.funding_kind, portion.amount, portion.due_date, decisions["staff:1"],
        ) for portion in conn.funding)} if conn.funding else {}
        return StaffObligationMutability(conn.accounting_closed, decisions, funding, evidence)

    monkeypatch.setattr(adjustment, "classify_staff_obligation_mutability", mutable_details)
    from infrastructure.mysql import government_subsidy_period_repository as government
    monkeypatch.setattr(government, "query_case_subsidy_amount",
                        lambda *_a, **_k: SimpleNamespace(amount_ntd=conn.split_subsidy_ntd))
    monkeypatch.setattr(adjustment, "query_subsidy_completion_date", lambda *_a, **_k: DAYS[-1])
    monkeypatch.setattr(adjustment, "_holiday_default_facts",
                        lambda *_args, **_kw: ((DAYS[-1].isoformat(), conn.holiday_default),))
    monkeypatch.setattr(adjustment, "MySqlPayrollRebuildRepository", lambda *_a, **_k: SimpleNamespace(
        load=lambda *_a, **_k: conn.payroll, resolve_handover_obligations=lambda facts, **_k: facts,
    ))
    monkeypatch.setattr(adjustment, "persist_client_finance_terms_impact",
                        lambda _cursor, command, **options: conn.changed.append(("client", command, options)))
    def persist_payroll(_case, preview, **options):
        conn.changed.append(("payroll", preview, options))
        conn.persisted_staff.update(
            (row.obligation_identity, row.after_amount.amount) for row in preview.actions
        )

    monkeypatch.setattr(adjustment, "PayrollRebuildWorkflow", lambda *_args: SimpleNamespace(
        persist_source_preview=persist_payroll,
    ))
    return conn, adjustment.MySqlUnsettledAccountingAdjustment(conn)


@pytest.mark.parametrize("scheme", ["advance", "direct"])
def test_approved_shortening_adjusts_remaining_current_principal_without_reposting_cash(situation, scheme):
    conn, service = situation
    conn.scheme["scheme"] = scheme
    result = service.query(CASE)
    assert result.status == "ready"
    assert result.reason_code == "protected_accounting_difference"
    assert (result.client_before_ntd, result.client_after_ntd) == (36000, 19200)
    assert (result.payroll_before_ntd, result.payroll_after_ntd) == (36000, 19200)
    assert (result.client_paid_ntd, result.payroll_paid_ntd) == (14000, 0)
    assert [(row.payment_stage, row.paid_ntd, row.remaining_before_ntd, row.remaining_after_ntd)
            for row in result.client_rows] == [("deposit", 12000, 0, 0), ("first", 2000, 22000, 5200)]
    assert [(row.staff_id, row.before_ntd, row.after_ntd, row.paid_ntd) for row in result.payroll_rows] == [
        (1, 16800, 9600, 0), (2, 19200, 9600, 0),
    ]
    assert conn.changed == []
    assert not conn.receipts
    assert ("commit",) not in conn.log

    receipt = service.apply(CASE, result.preview_fingerprint, "approved adjustment", "clerk", "confirmation-key")
    assert receipt.status == "not_needed"
    assert receipt.client_before_ntd == receipt.client_after_ntd == 19200
    assert receipt.client_paid_ntd == 14000
    assert ("commit",) in conn.log
    (client, cmd, client_options), (payroll, preview, payroll_options) = conn.changed
    assert client == "client" and payroll == "payroll"
    action, = cmd.candidate.actions
    assert (action.obligation_identity, action.action.value, action.after_amount.amount) == ("first", "replace_open", 7200)
    assert action.after_due_date == START
    assert cmd.candidate.subsidy_return_plan is None
    assert client_options == {"synchronize_government": False, "synchronize_payment_terms": False}
    assert [(a.obligation_identity, a.action.value, a.after_amount.amount, a.due_date) for a in preview.actions] == [
        ("staff:1", "replace_unpaid", 9600, DUE), ("staff:2", "replace_unpaid", 9600, DUE),
    ]
    assert payroll_options["reason"] == "approved adjustment"
    assert payroll_options["synchronize_funding"] is False
    assert payroll_options["synchronize_due_date"] is False
    assert service.apply(CASE, result.preview_fingerprint, "approved adjustment", "clerk", "confirmation-key") == receipt
    assert len(conn.changed) == 2
    with pytest.raises(PricingConflict, match="pricing_idempotency_conflict"):
        service.apply(CASE, result.preview_fingerprint, "different reason", "clerk", "confirmation-key")
    assert len(conn.changed) == 2


@pytest.mark.parametrize("boundary", ["subsidy_coverage", "partial_cash_exceeds_new", "paid_payroll", "manual_payroll"])
def test_protection_blocks_an_affected_principal_and_both_writers(situation, boundary):
    conn, service = situation
    if boundary == "subsidy_coverage":
        conn.items_extra["first"] = {"subsidy_covered_ntd": 7500}
    elif boundary == "partial_cash_exceeds_new":
        deposit, first = conn.finance.existing_obligations
        conn.finance = replace(conn.finance, existing_obligations=(
            deposit, replace(first, net_settled_amount=MoneyNTD(10000), net_receipt_amount=MoneyNTD(10000)),
        ))
    elif boundary == "paid_payroll":
        first, second = conn.payroll.existing_obligations
        conn.payroll_paid = 1
        conn.payroll = replace(conn.payroll, existing_obligations=(replace(first, payout_history_exists=True), second))
    else:
        conn.controls["staff:1"] = {"amount_mode": "manual", "settlement_base_ntd": None}
    result = service.query(CASE)
    if boundary in {"paid_payroll", "manual_payroll"}:
        assert result.status == "ready"
        assert result.payroll_rows[0].action == "protected"
        assert result.payroll_rows[1].action == "adjust_unpaid"
        service.apply(CASE, result.preview_fingerprint, "retain the protected staff detail", "clerk", "detail")
        _, persisted, _ = next(item for item in conn.changed if item[0] == "payroll")
        assert [action.obligation_identity for action in persisted.actions] == ["staff:2"]
        return
    assert result.status == "blocked"
    assert result.reason_code == "protected_principal_requires_review"
    assert result.preview_fingerprint is None
    assert not conn.changed and not conn.receipts


def test_stale_preview_cannot_apply_after_another_source_changes(situation):
    conn, service = situation
    result = service.query(CASE)
    conn.order["lifecycle_version"] += 1
    with pytest.raises(PricingConflict, match="unsettled_adjustment_stale"):
        service.apply(CASE, result.preview_fingerprint, "stale fixture", "clerk", "stale-key")
    assert not conn.changed and not conn.receipts
    assert ("commit",) not in conn.log


def test_only_deposit_holiday_shows_pending_delta_without_posting_or_unfreezing(situation):
    conn, service = situation
    conn.shortening = None
    conn.holiday = 19200
    conn.scheme = None
    deposit, first = conn.finance.existing_obligations
    first = replace(first, contracted_amount=MoneyNTD(7200), net_settled_amount=MoneyNTD(0),
                    net_receipt_amount=MoneyNTD(0), formal_history_exists=False)
    conn.finance = replace(conn.finance, existing_obligations=(deposit, first), charge_days=tuple(
        replace(day, is_double_pay=True) if day.service_date == DAYS[-1] else day for day in conn.finance.charge_days
    ))
    first_assignment, last_assignment = conn.payroll.service_facts
    conn.payroll = replace(conn.payroll,
                           service_facts=(first_assignment, replace(last_assignment, double_pay_dates=(DAYS[-1],))),
                           existing_obligations=tuple(replace(root, amount_due=MoneyNTD(9600))
                                                      for root in conn.payroll.existing_obligations))
    result = service.query(CASE)
    assert result.status == "ready"
    assert result.reason_code == "holiday_difference_pending"
    assert (result.client_before_ntd, result.client_after_ntd, result.client_paid_ntd) == (19200, 21600, 12000)
    assert (result.payroll_before_ntd, result.payroll_after_ntd, result.payroll_paid_ntd) == (19200, 21600, 0)
    assert not conn.changed and not conn.receipts
    assert ("commit",) not in conn.log
    conn.finance = replace(conn.finance, existing_obligations=(
        deposit, replace(first, net_settled_amount=MoneyNTD(5), net_receipt_amount=MoneyNTD(5), formal_history_exists=True),
    ))
    blocked = service.query(CASE)
    assert (blocked.status, blocked.reason_code) == ("blocked", "protected_principal_requires_review")
    conn.finance = replace(conn.finance, existing_obligations=(deposit, first))
    conn.holiday_default = 0
    with pytest.raises(PricingConflict, match="unsettled_adjustment_stale"):
        service.apply(CASE, result.preview_fingerprint, "approved holiday adjustment", "clerk", "holiday-key")
    assert not conn.receipts
    conn.holiday_default = 1
    applied = service.apply(CASE, result.preview_fingerprint, "approved holiday adjustment", "clerk", "holiday-key")
    assert applied.client_after_ntd == 21600
    row, = conn.receipts.values()
    snapshot = json.loads(row["result_snapshot"])
    assert snapshot["frozen_schedule_version"] == 10
    assert snapshot["holiday_default_facts"] == [[DAYS[-1].isoformat(), 1]]
    assert snapshot["case_results"] == [{"case_no": CASE, "case_total_amount": 21600}]


def test_unresolvable_split_amount_and_missing_specific_input_stay_typed(situation):
    conn, service = situation
    conn.scheme["scheme"] = "split"
    conn.split_subsidy_ntd = 999_999
    blocked = service.query(CASE)
    assert (blocked.status, blocked.reason_code) == ("blocked", "payroll_funding_requires_review")
    assert not conn.changed
    conn.scheme["scheme"] = "advance"
    conn.finance = None
    result = service.query(CASE)
    assert (result.status, result.reason_code) == ("blocked", "case_pricing_service_facts_required")



def test_authenticated_http_preview_apply_returns_rows_and_rejects_missing_key(situation):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.accounting_pricing import get_pricing_application
    from api.dependencies.admin_auth import require_system_admin
    from api.routes.accounting_pricing import router
    from subsystems.access.authentication_session import AdminPrincipal

    conn, _ = situation
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: AdminPrincipal(1, "clerk", "Fixture", "system_admin")
    app.dependency_overrides[get_pricing_application] = lambda: SimpleNamespace(
        repository=SimpleNamespace(connection=conn),
    )
    url = f"/api/v1/accounting-pricing/cases/{CASE}/unsettled-adjustment"
    with TestClient(app) as caller:
        response = caller.get(url)
        assert response.status_code == 200
        review = response.json()["data"]
        assert [row["staff_id"] for row in review["payroll_rows"]] == [1, 2]
        assert review["client_rows"][1]["remaining_after_ntd"] == 5200
        assert review["client_rows"][1]["action"] == "adjust_unpaid"
        body = {"preview_fingerprint": review["preview_fingerprint"], "reason": "approved at review"}
        assert caller.post(f"{url}/apply", json=body).status_code == 422
        applied = caller.post(f"{url}/apply", json=body, headers={"Idempotency-Key": "new-http-request"})
        assert applied.status_code == 200
        assert applied.json()["data"]["status"] == "not_needed"
        assert len(conn.changed) == 2



def _staff_handover_fixture(conn):
    conn.shortening = None
    conn.scheme = None
    all_days = tuple(START + timedelta(days=i) for i in range(30))
    owners = tuple(OfficialAssignmentServiceFacts(f"assignment:{i}", i, days)
                   for i, days in ((1, all_days[:28]), (2, all_days[28:29]), (3, all_days[29:])))
    conn.payroll = replace(
        conn.payroll, service_facts=owners,
        rate_snapshots=tuple(rate_snapshot(item.assignment_identity, "fixture", PayrollPolicyKind.CITIZEN)
                             for item in owners),
        terms=PayrollTerms(30, 8, MoneyNTD(0)),
        existing_obligations=(ExistingStaffObligation("assignment:1", "staff:1", MoneyNTD(72000), False, DUE),),
    )


def test_same_total_handover_shows_original_reduction_and_two_new_payables_in_one_write(situation):
    conn, service = situation
    _staff_handover_fixture(conn)
    preview = service.query(CASE)
    assert (preview.status, preview.reason_code) == ("ready", "payroll_entitlement_mismatch")
    assert (preview.payroll_before_ntd, preview.payroll_after_ntd) == (72000, 72000)
    assert [(row.staff_id, row.service_days, row.service_hours, row.before_ntd, row.after_ntd, row.delta_ntd, row.action)
            for row in preview.payroll_rows] == [
        (1, 28, 224, 72000, 67200, -4800, "adjust_unpaid"),
        (2, 1, 8, 0, 2400, 2400, "create_missing"),
        (3, 1, 8, 0, 2400, 2400, "create_missing"),
    ]
    assert not conn.changed
    service.apply(CASE, preview.preview_fingerprint, "confirm three linked amounts", "clerk", "three-person-key")
    (owner, persisted, _), = conn.changed
    assert owner == "payroll"
    assert [(action.action.value, action.after_amount.amount) for action in persisted.actions] == [
        ("replace_unpaid", 67200), ("create", 2400), ("create", 2400),
    ]
    assert ("commit",) in conn.log


def test_formal_historical_handover_holds_cancelled_lineage_without_blocking_other_staff(situation):
    """PAYROLL-DETAIL-FREEZE-01: preserve the original cancelled lineage and repair independently valid staff."""
    conn, service = situation
    _staff_handover_fixture(conn)
    conn.order["status"] = "歷史訂單－服務完成"
    conn.scheduling_generation = 8
    conn.prior_roots = (SimpleNamespace(assignment_id=2, staff_id=2, cancelled=True),)
    preview = service.query(CASE)
    assert (preview.status, preview.reason_code) == ("ready", "payroll_backfill_original_obligation_conflict")
    assert [(row.staff_id, row.action) for row in preview.payroll_rows] == [
        (1, "adjust_unpaid"), (2, "protected"), (3, "create_missing"),
    ]
    assert not conn.changed
    result = service.apply(CASE, preview.preview_fingerprint, "repair valid roots only", "clerk", "historical-repair")
    assert result.reason_code == "payroll_backfill_original_obligation_conflict"
    _, persisted, _ = conn.changed[0]
    assert [(action.assignment_identity, action.after_amount.amount) for action in persisted.actions] == [
        ("assignment:1", 67200), ("assignment:3", 2400),
    ]


@pytest.mark.parametrize("reason", ["paid", "cancelled_original", "split", "no_due_date", "case_closed"])
def test_handover_does_not_create_only_missing_rows_if_original_cannot_be_aligned(situation, reason):
    conn, service = situation
    _staff_handover_fixture(conn)
    if reason == "paid":
        conn.payroll_paid = 12340
        original, = conn.payroll.existing_obligations
        conn.payroll = replace(conn.payroll, existing_obligations=(replace(original, payout_history_exists=True),))
        expected = "protected_principal_requires_review"
    elif reason == "cancelled_original":
        conn.prior_roots = (SimpleNamespace(assignment_id=2, staff_id=2, cancelled=True),)
        expected = "payroll_backfill_original_obligation_conflict"
    elif reason == "split":
        conn.scheme = {"scheme": "split", "version": 1}
        conn.split_subsidy_ntd = 999_999
        expected = "payroll_funding_requires_review"
    elif reason == "case_closed":
        conn.accounting_closed = True
        expected = "protected_principal_requires_review"
    else:
        conn.payroll = replace(conn.payroll, staff_payment_due_date=None)
        expected = "payroll_completion_due_date_basis_missing"
    preview = service.query(CASE)
    if reason == "paid":
        assert (preview.status, preview.reason_code) == ("ready", "payroll_frozen_difference_requires_review")
        assert preview.payroll_rows[1].after_ntd == 2400
        row = preview.payroll_rows[0]
        assert row.paid_ntd == 12340 and row.delta_ntd == -4800 and row.action == "protected"
        assert row.remaining_after_ntd is None
        service.apply(CASE, preview.preview_fingerprint, "build only the unposted staff obligations", "clerk", "mixed")
        _, persisted, _ = conn.changed[0]
        assert [item.action.value for item in persisted.actions] == ["create", "create"]
        return
    assert (preview.status, preview.reason_code) == ("blocked", expected)
    if not conn.accounting_closed:
        assert preview.payroll_rows[1].after_ntd == 2400
    assert not conn.changed and not conn.receipts


@pytest.mark.parametrize("scenario", ["all_missing", "mixed", "missing_due"])
def test_historical_controlled_path_requires_all_original_adopted_assignments_and_valid_funding(
    scenario, situation, monkeypatch,
):
    conn, service = situation
    conn.order["status"] = "歷史訂單－服務完成"
    conn.scheme = None
    conn.prior_roots = ()
    rows = [
        dict(action="created", assignment_id=1, staff_id=1, obligation_identity="staff-obligation:assignment:1",
             service_days=8, service_hours=64, proposed_ntd=19200, due_date=DUE.isoformat()),
        dict(action="created", assignment_id=2, staff_id=2, obligation_identity="staff-obligation:assignment:2",
             service_days=12, service_hours=96, proposed_ntd=28800, due_date=DUE.isoformat()),
    ]
    evidence = {}
    if scenario == "mixed":
        conn.prior_roots = (SimpleNamespace(assignment_id=1, staff_id=1, cancelled=False),)
        evidence = {"staff:1": {"assignment_id": 1, "staff_id": 1, "obligation_identity": "staff:1",
                                "amount_due_ntd": 30000, "paid": 12000, "status": "open"}}
        rows[0].update(action="skipped", reason="already_synced", obligation_identity="staff:1")
    if scenario == "missing_due":
        rows[0].update(due_date=None, pending_reason="historical_payroll_funding_source_missing")
    calls = []

    def historical(_conn, case_no, *, dry_run=False, actor=None, _include_review_sources=False):
        assert case_no == CASE and _include_review_sources
        calls.append((dry_run, actor))
        return {"action": "created", "items": rows}

    monkeypatch.setattr(adjustment, "synchronize_historical_payroll", historical)
    conn.legacy_evidence = evidence
    preview = service.query(CASE)
    assert calls == [(True, None)]
    assert not conn.changed and not conn.receipts
    if scenario != "all_missing":
        assert (preview.status, preview.reason_code) == ("blocked", "historical_payroll_source_requires_review")
        if scenario == "mixed":
            original, missing = preview.payroll_rows
            assert (original.before_ntd, original.after_ntd, original.paid_ntd) == (30000, None, 12000)
            assert missing.after_ntd == 28800
        return
    assert preview.status == "ready"
    assert (preview.payroll_before_ntd, preview.payroll_after_ntd) == (0, 48000)
    assert [(row.staff_id, row.service_days, row.service_hours, row.action) for row in preview.payroll_rows] == [
        (1, 8, 64, "create_missing"), (2, 12, 96, "create_missing"),
    ]
    service.apply(CASE, preview.preview_fingerprint, "approve historical statements", "clerk", "historical-key")
    assert [dry_run for dry_run, _actor in calls] == [True, True, False]
    assert calls[-1][1].actor_id == "clerk"
    assert ("commit",) in conn.log


@pytest.mark.parametrize("conflict", [None, "overpaid_client", "root_closed"])
def test_bulk_refresh_reuses_single_case_unpaid_principal_writer(situation, monkeypatch, conflict):
    """#582 / spec 22A: only current unpaid principal, never cash or original IDs."""
    from types import MethodType
    from infrastructure.mysql import open_accounting_refresh_repository as refresh
    from subsystems.finance_import.open_accounting_refresh import refresh_open_accounting

    conn, _service = situation
    conn.accounting_closed = conflict == "root_closed"
    if conflict == "overpaid_client":
        first = conn.finance.existing_obligations[1]
        conn.finance = replace(conn.finance, existing_obligations=(
            conn.finance.existing_obligations[0], replace(
                first, net_receipt_amount=MoneyNTD(8000), net_settled_amount=MoneyNTD(8000),
            ),
        ))
    opening_cash = tuple(row.net_receipt_amount for row in conn.finance.existing_obligations)
    opening_ids = tuple(row.obligation_identity for row in conn.finance.existing_obligations)
    paid_flags = {
    }
    for symbol, value in paid_flags.items():
        monkeypatch.setattr(adjustment, symbol, lambda *_a, value=value, **_k: value)

    original_execute = conn.execute

    def execute(self, sql, params=()):
        if "SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE" in sql:
            self.row = {"case_no": CASE}
        elif "AS client_open" in sql:
            self.row = {"client_open": 1, "staff_open": 1, "stale_at_start": 0}
        else:
            original_execute(sql, params)

    monkeypatch.setattr(conn, "execute", MethodType(execute, conn))
    due_dates = []
    monkeypatch.setattr(refresh, "root_accounting_is_closed", lambda *_a: conn.accounting_closed)
    monkeypatch.setattr(refresh, "_require_early_end_refund_covered", lambda *_a: None)
    monkeypatch.setattr(refresh, "_sync_confirmed_subsidy_plan", lambda *_a, **_k: refresh._FundingRefresh())
    monkeypatch.setattr(refresh, "sync_unpaid_case_due_dates", lambda *_a, **_k: (
        due_dates.append(CASE) or SimpleNamespace(orders=0, staff_obligations=0, installments=0,
                                                   refunds=0, rebalanced_installments=0, synced_projections=0)
    ))

    def persist_client(_cursor, command, **options):
        assert options == {"synchronize_government": False, "synchronize_payment_terms": False}
        amounts = {row.obligation_identity: row.after_amount for row in command.candidate.actions}
        conn.finance = replace(conn.finance, existing_obligations=tuple(
            replace(row, contracted_amount=amounts.get(row.obligation_identity, row.contracted_amount))
            for row in conn.finance.existing_obligations
        ))

    def persist_staff(_case_no, preview, **options):
        assert options["synchronize_funding"] is False
        amounts = {row.obligation_identity: row.after_amount for row in preview.actions}
        conn.payroll = replace(conn.payroll, existing_obligations=tuple(
            replace(row, amount_due=amounts.get(row.obligation_identity, row.amount_due))
            for row in conn.payroll.existing_obligations
        ))

    monkeypatch.setattr(adjustment, "persist_client_finance_terms_impact", persist_client)
    monkeypatch.setattr(adjustment, "PayrollRebuildWorkflow", lambda *_a: SimpleNamespace(
        persist_source_preview=persist_staff,
    ))
    repository = refresh.MySqlOpenAccountingRefreshRepository(conn)
    monkeypatch.setattr(repository, "count_root_or_settled", lambda: int(conn.accounting_closed))
    monkeypatch.setattr(repository, "candidates", lambda after, _limit: (CASE,) if not after else ())
    # This test owns only the write transaction; post-commit projection has its own contract.
    monkeypatch.setattr(repository, "read_settlement_states", lambda _cases: ())
    result = refresh_open_accounting(repository, actor="bulk-refresh")
    assert result.failed_cases == 0
    assert result.blocked_settlement_cases == ((CASE,) if conflict == "overpaid_client" else ())
    assert result.skipped_root_settled_cases == int(conflict == "root_closed")
    assert result.recomputed_principal_cases == int(conflict is None)
    assert result.updated_cases == int(conflict is None)
    expected = 36_000 if conflict else 19_200
    assert sum(row.contracted_amount.amount for row in conn.finance.existing_obligations) == expected
    assert sum(row.amount_due.amount for row in conn.payroll.existing_obligations) == expected
    assert tuple(row.obligation_identity for row in conn.finance.existing_obligations) == opening_ids
    assert tuple(row.net_receipt_amount for row in conn.finance.existing_obligations) == opening_cash
    assert len(conn.receipts) == int(conflict is None)
    assert conn.log.count(("begin",)) == 1
    assert conn.log.count(("commit",)) == int(conflict is None)
    assert conn.log.count(("rollback",)) == int(conflict is not None)
    assert due_dates == ([CASE] if conflict is None else [])
    if conflict is None:
        repeat = refresh_open_accounting(repository, actor="another-admin")
        assert repeat.updated_cases == repeat.recomputed_principal_cases == 0
        assert len(conn.receipts) == 1


@pytest.mark.parametrize("posted_subsidy", [False, True], ids=["all-unpaid", "paid-a-kept"])
def test_formal_historical_split_reconciles_each_payroll_detail(situation, posted_subsidy):
    """Payroll §3.2: effective schedule prices both people without rewriting the paid owner."""
    from domains.payroll.installments import PayrollInstallment

    conn, planner = situation
    conn.order["status"] = "歷史訂單－服務完成"
    conn.scheduling_generation = 7
    conn.scheme = {"scheme": "split", "version": 4}
    conn.split_subsidy_ntd = 7200
    conn.funding = (PayrollInstallment("client", 9600, DUE), PayrollInstallment("subsidy", 7200, DUE))
    conn.payroll_paid = 7200 if posted_subsidy else 0
    conn.payroll = replace(conn.payroll, existing_obligations=conn.payroll.existing_obligations[:1])

    preview = planner.query(CASE)
    assert preview.status == "ready"
    assert [row.action for row in preview.payroll_rows] == [
        "protected" if posted_subsidy else "adjust_unpaid", "create_missing",
    ]
    if posted_subsidy:
        assert preview.reason_code == "payroll_frozen_difference_requires_review"
    assert [(row.before_ntd, row.after_ntd) for row in preview.payroll_rows] == [(16800, 9600), (0, 9600)]
    assert not conn.changed
    applied = planner.apply(CASE, preview.preview_fingerprint, "verify official schedule", "clerk", "official-split")
    (owner, writer, _), = conn.changed
    assert owner == "payroll"
    assert [action.obligation_identity for action in writer.actions] == (
        ["staff-obligation:assignment:2"] if posted_subsidy else ["staff:1", "staff-obligation:assignment:2"]
    )
    assert conn.funding_writes[("staff-obligation:assignment:2", "client")][0] == 9600
    assert conn.funding_writes[("staff-obligation:assignment:2", "subsidy")][0] == 0
    if posted_subsidy:
        assert not [kind for identity, kind in conn.funding_writes if identity == "staff:1"]
        row = applied.payroll_rows[0]
        assert (row.action, row.before_ntd, row.after_ntd, row.paid_ntd) == ("protected", 16800, 9600, 7200)
    else:
        assert conn.funding_writes[("staff:1", "client")][0] == 2400


def test_already_posted_subsidy_above_revised_subsidy_never_blocks_unpaid_sibling(situation):
    """Do not unpost or move the original amount just to make the new plan balance."""
    from domains.payroll.installments import PayrollInstallment

    conn, planner = situation
    conn.order["status"] = "歷史訂單－服務完成"
    conn.scheduling_generation = 7
    conn.scheme = {"scheme": "split", "version": 4}
    conn.split_subsidy_ntd = 4800
    conn.funding = (PayrollInstallment("client", 9600, DUE), PayrollInstallment("subsidy", 7200, DUE))
    conn.payroll_paid = 7200
    conn.payroll = replace(conn.payroll, existing_obligations=conn.payroll.existing_obligations[:1])

    preview = planner.query(CASE)
    assert preview.status == "ready"
    assert preview.payroll_rows[0].action == "protected"
    assert preview.payroll_rows[1].action == "create_missing"
    applied = planner.apply(CASE, preview.preview_fingerprint, "preserve posted funding", "clerk", "split-surplus")
    assert applied.reason_code == "payroll_frozen_difference_requires_review"
    _, writer, _ = conn.changed[0]
    assert [action.obligation_identity for action in writer.actions] == ["staff-obligation:assignment:2"]
    assert all(identity != "staff:1" for identity, _ in conn.funding_writes)
    assert conn.funding_writes[("staff-obligation:assignment:2", "subsidy")][0] == 0
    assert conn.funding_writes[("staff-obligation:assignment:2", "client")][0] == 9600


def test_unresolved_split_capacity_holds_funding_without_blocking_confirmed_client_only_detail(situation):
    from domains.payroll.installments import PayrollInstallment

    conn, planner = situation
    conn.order["status"] = "歷史訂單－服務完成"
    conn.scheduling_generation = 7
    conn.scheme = {"scheme": "split", "version": 4}
    conn.split_subsidy_ntd = 12000
    conn.funding = (PayrollInstallment("client", 16800, DUE), PayrollInstallment("subsidy", 0, DUE))

    preview = planner.query(CASE)
    assert preview.status == "ready"
    assert preview.reason_code == "payroll_funding_requires_review"
    assert [row.action for row in preview.payroll_rows] == ["adjust_unpaid", "protected"]
    planner.apply(CASE, preview.preview_fingerprint, "keep unresolved subsidy open", "clerk", "split-capacity")
    _, writer, _ = conn.changed[0]
    assert [action.obligation_identity for action in writer.actions] == ["staff:1"]
    assert conn.funding_writes[("staff:1", "client")][0] == 9600


def test_current_payroll_correction_uses_verified_same_staff_lineage(situation, monkeypatch):
    """Payroll §3.2/3.4: a replacement generation does not create a second root for the same work."""
    conn, service = situation
    first, second = conn.payroll.existing_obligations
    previous = replace(first, assignment_identity="assignment:91")
    conn.payroll = replace(conn.payroll, existing_obligations=(previous, second))
    calls = []

    def match_lineage(facts, *, for_update, keep_unmatched):
        assert keep_unmatched
        assert facts.existing_obligations[0] == previous
        calls.append(for_update)
        return replace(facts, existing_obligations=(first, second))

    monkeypatch.setattr(adjustment, "MySqlPayrollRebuildRepository", lambda *_a, **_k: SimpleNamespace(
        load=lambda *_a, **_k: conn.payroll, resolve_handover_obligations=match_lineage,
    ))
    view = service.query(CASE)
    assert view.status == "ready"
    assert [(r.obligation_identity, r.assignment_id, r.action) for r in view.payroll_rows] == [
        ("staff:1", 1, "adjust_unpaid"), ("staff:2", 2, "adjust_unpaid"),
    ]
    service.apply(CASE, view.preview_fingerprint, "one principal per caregiver", "clerk", "lineage-check")
    _, payroll, _ = next(item for item in conn.changed if item[0] == "payroll")
    assert [(a.obligation_identity, a.action.value) for a in payroll.actions] == [
        ("staff:1", "replace_unpaid"), ("staff:2", "replace_unpaid"),
    ]
    assert calls == [False, True]


@pytest.mark.parametrize("ambiguous", [True, False])
def test_current_payroll_correction_holds_ambiguous_formal_lineage(situation, monkeypatch, ambiguous):
    """Payroll §3.2: multiple plausible owners must not produce a write-capable preview."""
    conn, service = situation

    def resolve(facts, **_kwargs):
        if ambiguous:
            raise ValueError("payroll_handover_settlement_required")
        first, second = facts.existing_obligations
        return replace(facts, existing_obligations=(first, replace(second, assignment_identity=first.assignment_identity)))

    monkeypatch.setattr(adjustment, "MySqlPayrollRebuildRepository", lambda *_a, **_k: SimpleNamespace(
        load=lambda *_a, **_k: conn.payroll, resolve_handover_obligations=resolve,
    ))
    view = service.query(CASE)
    assert (view.status, view.reason_code) == ("blocked", "payroll_backfill_original_obligation_conflict")
    assert view.preview_fingerprint is None
    assert not conn.changed


@pytest.mark.parametrize("protected_kind", ["posted", "reversed", "manual"])
def test_client_adjustment_preserves_protected_stage_in_preview_apply_and_replay(situation, monkeypatch, protected_kind):
    """DIFF-CORRECT-01: a reversed original and an independent unpaid stage are separate details."""
    conn, service = situation
    from domains.client_finance.obligation_planning import ClientObligationActionKind

    deposit, first = conn.finance.existing_obligations
    original_paid = 12000 if protected_kind == "posted" else 0
    old = replace(
        deposit, obligation_identity="first-protected", payment_stage=PaymentStage.FIRST,
        contracted_amount=MoneyNTD(12000), net_receipt_amount=MoneyNTD(original_paid),
        net_settled_amount=MoneyNTD(original_paid),
        manual_amount=MoneyNTD(12000) if protected_kind == "manual" else None,
    )
    peer = replace(
        first, obligation_identity="second-unpaid", payment_stage=PaymentStage.SECOND,
        contracted_amount=MoneyNTD(12000), net_receipt_amount=MoneyNTD(0),
        net_settled_amount=MoneyNTD(0), formal_history_exists=False,
    )
    finance = replace(conn.finance, existing_obligations=(old, peer))
    stages = tuple(SimpleNamespace(
        payment_stage=row.payment_stage, amount=MoneyNTD(row.contracted_amount.amount - 1000), due_date=START,
    ) for row in (old, peer))
    actions = tuple(SimpleNamespace(
        action=ClientObligationActionKind.REPLACE_OPEN, payment_stage=stage.payment_stage,
        obligation_identity=row.obligation_identity, after_amount=stage.amount,
    ) for stage, row in zip(stages, (old, peer), strict=True))
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Candidate:
        stage_plans: tuple
        actions: tuple
        payment_terms: object = None
        blockers: tuple = ()

    # Reuse actual immutable dataclasses when assembling the filtered apply plan.
    @dataclass(frozen=True)
    class Change:
        action: object
        payment_stage: object
        obligation_identity: str
        after_amount: MoneyNTD
        after_due_date: date | None = None

    @dataclass(frozen=True)
    class Stage:
        payment_stage: object
        amount: MoneyNTD
        due_date: date

    candidate = Candidate(
        tuple(Stage(**vars(stage)) for stage in stages),
        tuple(Change(**vars(action)) for action in actions),
    )
    monkeypatch.setattr(adjustment, 'build_client_finance_terms_candidate', lambda *_: candidate)
    applied, view = adjustment._client_plan(
        finance, "unpaid-refresh", {row.payment_stage: row for row in (old, peer)},
        {row.obligation_identity: ClientAccountingItem(
            row.obligation_identity, "receivable", "stage", "synthetic",
            row.contracted_amount.amount, row.net_settled_amount.amount, False, "1", None,
        ) for row in (old, peer)}, (), adjustment.UnsettledAdjustmentView("not_needed"),
        ClientObligationMutability(False, {
            old.obligation_identity: "amount_controlled" if protected_kind == "manual" else "posted_cash_history",
            peer.obligation_identity: None,
        }),
    )
    assert [change.obligation_identity for change in applied.actions] == [peer.obligation_identity]
    assert [stage.payment_stage for stage in applied.stage_plans] == [peer.payment_stage]
    assert (view.client_before_ntd, view.client_after_ntd) == (24000, 23000)
    protected, editable = view.client_rows
    assert (protected.before_ntd, protected.after_ntd, protected.action) == (12000, 11000, "protected")
    assert protected.remaining_after_ntd is None
    assert (editable.action, editable.remaining_after_ntd) == ("adjust_unpaid", 11000)

    key, fingerprint, reason, actor = "mixed-stages", "a" * 64, "checked against formal receipt", "clerk"
    preview = replace(view, status="ready", preview_fingerprint=fingerprint)
    monkeypatch.setattr(service, "_plan", lambda *_args, **_kwargs: adjustment._Plan(preview, client=applied))
    result = service.apply(CASE, fingerprint, reason, actor, key)
    assert result.client_rows[0] == protected
    assert (result.client_rows[1].before_ntd, result.client_rows[1].action) == (11000, "unchanged")
    assert service.apply(CASE, fingerprint, reason, actor, key) == result

    receipt = next(iter(conn.receipts.values()))
    legacy = json.loads(receipt["result_snapshot"])
    for row in legacy["adjustment"]["client_rows"]:
        row.pop("action")
    receipt["result_snapshot"] = json.dumps(legacy)
    replay = service.apply(CASE, fingerprint, reason, actor, key)
    assert [row.action for row in replay.client_rows] == ["unchanged", "unchanged"]
    assert len(conn.changed) == 1


@pytest.mark.parametrize("scheme", [None, "split", "advance"])
@pytest.mark.parametrize("completed", [True, False])
def test_verified_shortening_accepts_cash_overage_and_reuses_owner_writer(situation, scheme, completed):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash

    conn, service = situation
    conn.scheme = None if scheme is None else {"scheme": scheme, "version": 4}
    conn.split_subsidy_ntd = 8_000
    conn.order["status"] = "訂單完成" if completed else "服務中"
    if completed:
        conn.order["actual_end_date"] = DAYS[-1]
    conn.cash_evidence = FullSubsidyClientCash(14_000,22_000,0,0,False)
    deposit, first = conn.finance.existing_obligations
    conn.finance = replace(conn.finance, existing_obligations=(
        deposit, replace(first, net_settled_amount=MoneyNTD(10000), net_receipt_amount=MoneyNTD(10000)),
    ))
    before = conn.finance.existing_obligations
    preview = service.query(CASE)
    assert preview.status == "ready"
    assert (preview.client_before_ntd, preview.client_after_ntd, preview.client_paid_ntd) == (36000,19200,22000)
    assert preview.client_rows[1].remaining_after_ntd == 0
    result = service.apply(CASE, preview.preview_fingerprint, "shortening repair", "clerk", "verified-key")
    assert conn.finance.existing_obligations == before
    _, command, options = next(item for item in conn.changed if item[0] == "client")
    assert command.completion_correction_end_date == (DAYS[-1] if completed else None)
    assert command.defer_refund_until_completion is not completed
    assert options == {"synchronize_government": True, "synchronize_payment_terms": False}
    assert command.candidate.stage_plans[0].amount.amount == 7200
    assert command.candidate.actions[0].action.value == "create_refund"
    assert [action.after_amount.amount for action in next(item for item in conn.changed if item[0] == "payroll")[1].actions] == [9600,9600]
    former_writes = len(conn.changed)
    assert service.apply(CASE, preview.preview_fingerprint, "shortening repair", "clerk", "verified-key") == result
    assert len(conn.changed) == former_writes


@pytest.mark.parametrize("boundary", ["manual", "unsupported", "root", "coverage"])
def test_verified_shortening_still_rejects_protected_client_history(situation, boundary):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash

    conn, service = situation
    conn.scheme = None
    conn.cash_evidence = FullSubsidyClientCash(22000,14000,0,0,False, boundary == "unsupported")
    if boundary == "manual":
        deposit, first = conn.finance.existing_obligations
        conn.finance = replace(conn.finance, existing_obligations=(deposit, replace(first, manual_amount=MoneyNTD(24000))))
    elif boundary == "root":
        conn.accounting_closed = True
    elif boundary == "coverage":
        conn.items_extra["first"] = {"subsidy_covered_ntd": 100}
    preview = service.query(CASE)
    assert preview.status == "blocked"
    assert not conn.changed and not conn.receipts


def test_auto_completion_payroll_only_skips_protected_client_history(situation):
    conn, service = situation
    conn.finance = None
    conn.payroll_paid = 100
    first, second = conn.payroll.existing_obligations
    conn.payroll = replace(conn.payroll, existing_obligations=(replace(first, payout_history_exists=True), second))
    reasons = []
    assert service.refresh_in_transaction(conn, CASE, actor="completion", refresh_client=False,
                                          payroll_only=True, staff_review_reasons=reasons)
    assert reasons == ["payroll_frozen_difference_requires_review"]
    _, preview, _ = next(item for item in conn.changed if item[0] == "payroll")
    assert [action.obligation_identity for action in preview.actions] == ["staff:2"]
    assert not any(item[0] == "client" for item in conn.changed)


def test_verified_shortening_effective_control_and_cancelled_stage_do_not_reprice_on_replay(situation):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash

    conn, service = situation
    conn.scheme = None
    conn.cash_evidence = FullSubsidyClientCash(0,22000,2800,0,False)
    deposit, first = conn.finance.existing_obligations
    # Nominal remains >= immutable allocation, while the automatic effective
    # amount was already corrected by the owner transaction.
    first = replace(first, contracted_amount=MoneyNTD(10000), automatic_amount=MoneyNTD(7200),
                    net_settled_amount=MoneyNTD(10000), net_receipt_amount=MoneyNTD(10000))
    conn.finance = replace(conn.finance, existing_obligations=(deposit, first))
    conn.payroll = replace(conn.payroll, existing_obligations=tuple(
        replace(root, amount_due=MoneyNTD(9600)) for root in conn.payroll.existing_obligations))
    result = service.query(CASE)
    assert result.status == "not_needed"
    assert result.client_after_ntd == result.client_before_ntd == 19200
    assert not conn.changed


@pytest.mark.parametrize("completed", [True, False])
def test_legacy_shortening_marker_is_written_only_after_owner_reconciliation(situation, completed, monkeypatch):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
    from infrastructure.mysql import open_accounting_refresh_repository as refresh

    conn, service = situation
    conn.scheme = None
    conn.legacy_freeze_receipt = True
    conn.cash_evidence = FullSubsidyClientCash(22000,14000,0,0,False)
    conn.order["status"] = "訂單完成" if completed else "服務中"
    if completed:
        conn.order["actual_end_date"] = DAYS[-1]

    def require_refund(*_):
        # This guard runs after both persisted commands, not preview.
        assert {item[0] for item in conn.changed} == {"client", "payroll"}

    monkeypatch.setattr(refresh, "_require_early_end_refund_covered", require_refund)
    preview = service.query(CASE)
    assert preview.status == "ready" and not conn.receipts
    service.apply(CASE, preview.preview_fingerprint, "verified legacy correction", "admin", "legacy-key")
    receipt, = conn.receipts.values()
    marker = json.loads(receipt["result_snapshot"])["early_end_reconciliation"]
    assert marker == {"case_no":CASE, "order_terms_receipt_id":41,
                      "status":"settled" if completed else "deferred_until_completion"}
    assert type(marker["order_terms_receipt_id"]) is int


def test_legacy_marker_is_not_written_when_completed_refund_remains_unresolved(situation, monkeypatch):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
    from infrastructure.mysql import open_accounting_refresh_repository as refresh

    conn, service = situation
    conn.scheme = None
    conn.legacy_freeze_receipt = True
    conn.order["actual_end_date"] = DAYS[-1]
    conn.cash_evidence = FullSubsidyClientCash(22000,14000,0,0,False)
    def require_refund(*_):
        raise refresh.SettlementReviewRequired("client_early_end_refund_missing")
    monkeypatch.setattr(refresh, "_require_early_end_refund_covered", require_refund)
    monkeypatch.setattr(refresh, "_can_repair_completed_shortening_refund", lambda *_a: False, raising=False)
    preview = service.query(CASE)
    assert preview.status == "ready"
    service.apply(CASE, preview.preview_fingerprint, "verified partial correction", "admin", "legacy-key")
    receipt, = conn.receipts.values()
    assert "early_end_reconciliation" not in json.loads(receipt["result_snapshot"])


@pytest.mark.parametrize("covered_stage,subsidy,allowed", [
    ("deposit", 8000, True),      # unchanged covered stage, other stage repriced
    ("first", 8000, False),       # affected covered principal cannot be rewritten
    ("deposit", 1000, False),     # corrected government entitlement can't support posted coverage
])
def test_verified_split_preserves_existing_coverage_without_forcing_unpaid_review(situation, covered_stage, subsidy, allowed):
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash

    conn, service = situation
    conn.scheme = {"scheme": "split", "version": 4}
    conn.split_subsidy_ntd = subsidy
    conn.cash_evidence = FullSubsidyClientCash(22000,12000,0,0,False)
    deposit, first = conn.finance.existing_obligations
    conn.finance = replace(conn.finance, existing_obligations=(
        replace(deposit, net_settled_amount=MoneyNTD(10000), net_receipt_amount=MoneyNTD(10000)),
        first,
    ))
    conn.items_extra[covered_stage] = {"subsidy_covered_ntd": 2000}
    conn.client_protection[covered_stage] = "posted_subsidy_coverage"
    preview = service.query(CASE)
    assert preview.status == ("ready" if allowed else "blocked")
    if not allowed:
        assert preview.reason_code == "protected_principal_requires_review"
        assert not conn.changed
        return
    covered = next(row for row in preview.client_rows if row.payment_stage == "deposit")
    assert (covered.before_ntd,covered.after_ntd,covered.remaining_before_ntd,covered.remaining_after_ntd) == (
        12000,12000,0,0)
    service.apply(CASE, preview.preview_fingerprint, "preserve paid coverage", "admin", "covered-key")
    _, cmd, _ = next(item for item in conn.changed if item[0] == "client")
    assert [stage.payment_stage.value for stage in cmd.candidate.stage_plans] == ["first"]
    assert [item.payment_stage.value for item in cmd.candidate.actions] == ["first"]
    assert conn.items_extra[covered_stage]["subsidy_covered_ntd"] == 2000


def test_in_service_restored_partial_keeps_exact_prior_split_funding_hold(situation):
    conn, service = situation
    conn.order["status"] = "服務中"
    conn.scheme = {"scheme": "split", "version": 4}
    conn.shortening = None
    conn.latest_terms_receipt = {
        "order_version": 27, "scheduling_version": 10, "lifecycle_status": "服務中",
        "result_snapshot": {"started_service_accounting_reconciled": True,
                            "started_service_refund_basis": {"scheme": "split", "scheme_version": 4},
                            "unestablished_split_funding_deferred": {"scheme_version": 4}},
    }
    preview = service.query(CASE)
    assert preview.status == "ready"
    service.apply(CASE, preview.preview_fingerprint, "hold unestablished funding", "clerk", "pending-split")
    assert [action.after_amount.amount for action in next(item for item in conn.changed if item[0] == "payroll")[1].actions] == [9600,9600]
    assert conn.funding_writes == {}
