"""Automatic payable eligibility follows source facts, never a manual posting stage."""
from dataclasses import replace
from datetime import date, timedelta
import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms, ExistingClientStageObligation,
    automatic_subsidy_return_plan, build_client_finance_terms_candidate,
    confirmed_zero_payment_stages,
)
from domains.client_finance.reconciliation import PaymentStage
from shared_kernel.money import MoneyNTD


def facts(*, paid=True):
    result = ClientFinanceTermsFacts('AUTO-1', 4, 8, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026,9,1)+timedelta(days=i),False) for i in range(30)),
        ClientPaymentTerms(5,MoneyNTD(300),date(2026,8,20),date(2026,9,1),date(2026,9,16)),())
    plan=build_client_finance_terms_candidate(result,'source:1')
    return replace(result, existing_obligations=tuple(ExistingClientStageObligation(
        f'AUTO-1:{stage.payment_stage.value}',stage.payment_stage,stage.amount,
        stage.amount if paid else MoneyNTD(0),stage.due_date,paid) for stage in plan.stage_plans))


def test_service_terms_automatically_determine_subsidy_return():
    plan=automatic_subsidy_return_plan(replace(facts(),subsidy_return_confirmed=True,confirmed_subsidy_amount=MoneyNTD(12000)),identity_status='一般市民',
        completed_on=date(2026,9,30),existing_return_count=0)
    assert plan.amount==MoneyNTD(12000)
    assert plan.obligation_identity=='client-subsidy-return:AUTO-1:terminal'


def test_zero_service_terminated_sync_preserves_account_without_recreating_registered_charges(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import infrastructure.mysql.automatic_client_accounting as writer
    import infrastructure.mysql.government_period_difference_repository as government
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

    cursor = SimpleNamespace(execute=Mock(), fetchone=lambda: {"aggregate_version": 7})
    monkeypatch.setattr(writer, "select_order", lambda *_args, **_kwargs: {
        "case_no": "AUTO-1", "status": "成立後未服務", "service_days": 30,
    })
    load_normal_terms = Mock(side_effect=AssertionError("must not recalculate registered services"))
    synchronize_government = Mock(side_effect=AssertionError("zero-service must not create subsidy"))
    synchronize_subsidy = Mock()
    monkeypatch.setattr(writer, "synchronize_terminal_subsidy_outcomes", synchronize_subsidy)
    monkeypatch.setattr(writer, "load_calculable_client_finance_facts", load_normal_terms)
    monkeypatch.setattr(government, "synchronize_government_case_amount", synchronize_government)
    assert writer.synchronize_client_charges(
        cursor, "AUTO-1", actor=ActorContext("test:zero-service"), key=IdempotencyKey("zero-service-sync"),
        correlation_id=CorrelationId("zero-service-sync"), source_family="case-update", source_id=1,
    ) == 7
    load_normal_terms.assert_not_called()
    synchronize_government.assert_not_called()
    synchronize_subsidy.assert_called_once()
    assert cursor.execute.call_count == 1


def test_calculation_does_not_wait_for_collection_or_a_manual_creation_stage():
    common=dict(identity_status='一般市民',completed_on=date(2026,9,30),existing_return_count=0)
    assert automatic_subsidy_return_plan(facts(paid=False),**common) is None
    assert automatic_subsidy_return_plan(replace(facts(paid=False),subsidy_return_confirmed=True,confirmed_subsidy_amount=MoneyNTD(12000)),**common).amount==MoneyNTD(12000)
    assert automatic_subsidy_return_plan(facts(),**{**common,'completed_on':None}) is None
    assert automatic_subsidy_return_plan(facts(),**{**common,'existing_return_count':1}) is None
    assert automatic_subsidy_return_plan(facts(),**{**common,'identity_status':'非市民'}) is None
    assert automatic_subsidy_return_plan(facts(),**{**common,'identity_status':None}) is None


def test_canonical_identity_caps_and_social_welfare_self_pay_excess():
    from decimal import Decimal
    from domains.client_finance.subsidy_coverage import derive_subsidy_coverage
    assert derive_subsidy_coverage('一般市民',Decimal(240),Decimal(0)).subsidy_hours==40
    assert derive_subsidy_coverage('補助市民',Decimal(240),Decimal(0)).subsidy_hours==120
    source=replace(facts(paid=False),existing_obligations=(),identity_status='補助市民')
    candidate=build_client_finance_terms_candidate(source,'social:terms')
    assert sum(stage.amount.amount for stage in candidate.stage_plans)==36000
    assert candidate.subsidy_return_plan is None


def test_zero_deposit_subsidized_case_fills_first_installment_before_second():
    source = facts(paid=False)
    start = source.charge_days[0].service_date
    for days, amounts in ((20, [0, 14000, 0]), (35, [0, 42000, 14000])):
        case = replace(
            source, identity_status="補助市民", existing_obligations=(),
            payment_terms=replace(source.payment_terms, deposit_service_days=0,
                                  client_hourly_rate=MoneyNTD(350)),
            charge_days=tuple(ClientChargeDay(start + timedelta(days=i), False) for i in range(days)),
        )
        candidate = build_client_finance_terms_candidate(case, f"subsidized-installments:{days}")
        assert [stage.amount.amount for stage in candidate.stage_plans] == amounts
        assert candidate.stage_plans[-1].due_date == (start + timedelta(days=15) if amounts[-1] else None)


def test_zero_stage_proof_excludes_positive_missing_and_conflicting_obligations():
    source = facts(paid=False)
    short_case = replace(source, charge_days=source.charge_days[:10], existing_obligations=())
    assert confirmed_zero_payment_stages(short_case) == {PaymentStage.SECOND}

    recorded_deposit = replace(source.existing_obligations[0], contracted_amount=MoneyNTD(100))
    assert not confirmed_zero_payment_stages(replace(short_case, existing_obligations=(recorded_deposit,)))


@pytest.mark.parametrize("settlement", (None, "unsettled", "skipped", "settled"))
def test_first_schedule_deposit_gate_only_accepts_settled_payment(settlement, monkeypatch):
    from unittest.mock import Mock
    import infrastructure.mysql.client_payments_query_repository as query
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms

    cursor = Mock()
    cursor.fetchone.return_value = None if settlement is None else {"settlement_state": settlement}
    zero_terms = Mock(return_value=ClientCasePaymentTerms())
    monkeypatch.setattr(query, "_query_current_case_payment_terms", zero_terms)

    assert query.first_schedule_deposit_satisfied(cursor, {"case_no": "AUTO-1"}, lock=True) is (settlement == "settled")
    assert cursor.execute.call_args.args[0].endswith(" FOR UPDATE")
    assert zero_terms.call_count == (0 if settlement == "settled" else 1)


@pytest.mark.parametrize("identity,hours,deposit_days,floor_fee,expected", (
    ("補助市民", 12, 5, 500, True), ("原住民", 12, 5, 500, True),
    ("原住民", 13, 5, 500, False), ("原住民", 13, 0, 0, True),
))
def test_first_schedule_deposit_gate_uses_formal_zero_amount(identity, hours, deposit_days, floor_fee, expected, monkeypatch):
    from decimal import Decimal
    from unittest.mock import Mock
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    import infrastructure.mysql.client_payments_query_repository as query
    import infrastructure.mysql.order_terms_read_model as reader

    pricing = CasePricingTerms(identity, IdentityRule.SOCIAL, Decimal(12), HourlyRates(300, 350), HourlyRates(300, 350))
    source = replace(facts(paid=False), service_hours_per_day=1, identity_status=identity,
        pricing=pricing, floor_fee=MoneyNTD(floor_fee), existing_obligations=(),
        payment_terms=replace(facts().payment_terms, deposit_service_days=deposit_days),
        charge_days=tuple(ClientChargeDay(date(2026, 9, 1) + timedelta(days=i), False) for i in range(hours)))
    order = {"case_no": "AUTO-1", "status": "訂單成立", "actual_end_date": None,
        "end_date": date(2026, 9, hours), "start_date": date(2026, 9, 1), "service_days": hours,
        "service_hours_per_day": 1, "floor_fee": floor_fee, "client_identity_status": identity,
        "pricing_policy_id": 2, "pricing_override_event_id": None}
    cursor = Mock()
    cursor.fetchone.side_effect = (None, {"1": 1})
    load = Mock(return_value=(source, None))
    monkeypatch.setattr(reader, "load_calculable_client_finance_facts", load)

    assert query.first_schedule_deposit_satisfied(cursor, order, lock=True) is expected
    assert all(call.args[0].endswith(" FOR UPDATE") for call in cursor.execute.call_args_list)
    load.assert_called_once_with(cursor, order, lock=True, allow_planned=True)


def test_first_schedule_deposit_gate_does_not_infer_exemption_from_missing_terms(monkeypatch):
    from unittest.mock import Mock
    import infrastructure.mysql.client_payments_query_repository as query
    import infrastructure.mysql.order_terms_read_model as reader

    order = {"case_no": "AUTO-1", "status": "訂單成立", "actual_end_date": None,
        "end_date": date(2026, 9, 20), "start_date": date(2026, 9, 1), "service_days": 20,
        "service_hours_per_day": 4, "floor_fee": 0, "client_identity_status": "原住民",
        "pricing_policy_id": 2, "pricing_override_event_id": None, "deposit_gate_override_active": True}
    cursor = Mock()
    cursor.fetchone.return_value = None
    load = Mock()
    monkeypatch.setattr(reader, "load_calculable_client_finance_facts", load)

    assert not query.first_schedule_deposit_satisfied(cursor, order, lock=False)
    load.assert_not_called()

    order["pricing_policy_id"] = None
    cursor.reset_mock()
    cursor.fetchone.return_value = None
    assert not query.first_schedule_deposit_satisfied(cursor, order, lock=False)
    assert cursor.execute.call_count == 1
    load.assert_not_called()


def test_pending_terms_candidate_contains_current_refund_and_tracks_end_date():
    source=replace(facts(paid=False),identity_status='一般市民',existing_obligations=(),existing_subsidy_return_count=1,subsidy_return_confirmed=True,confirmed_subsidy_amount=MoneyNTD(12000))
    candidate=build_client_finance_terms_candidate(source,'auto:pending')
    assert candidate.subsidy_return_plan.amount==MoneyNTD(12000)
    assert candidate.subsidy_return_plan.due_date==date(2026,11,15)
    moved=replace(source,charge_days=tuple(replace(day,service_date=day.service_date+timedelta(days=31)) for day in source.charge_days))
    assert build_client_finance_terms_candidate(moved,'auto:moved').subsidy_return_plan.due_date==date(2026,12,15)


def test_full_subsidy_without_customer_funding_never_creates_customer_refund():
    source=replace(facts(),charge_days=facts().charge_days[:15],client_service_charge_waived=True)
    assert automatic_subsidy_return_plan(source,identity_status='低收入戶',
        completed_on=date(2026,9,15),existing_return_count=0) is None


def test_full_subsidy_rule_uses_effective_limit_and_includes_the_fee_without_customer_collection():
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    for identity in ('補助市民', '原住民'):
        pricing = CasePricingTerms(identity, IdentityRule.SOCIAL, Decimal(12), HourlyRates(300,350), HourlyRates(300,350))
        for hours in (11, 12, 13):
            source = replace(facts(paid=False), service_hours_per_day=1,
                charge_days=tuple(ClientChargeDay(date(2026,9,1)+timedelta(days=i),False) for i in range(hours)),
                identity_status=identity, pricing=pricing, floor_fee=MoneyNTD(500), existing_obligations=())
            candidate = build_client_finance_terms_candidate(source, f'full:{identity}:{hours}')
            assert sum(stage.amount.amount for stage in candidate.stage_plans) == (0 if hours <= 12 else 850)
            assert candidate.subsidy_return_plan is None


def test_legacy_bound_citizen_terms_preserve_customer_collection():
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule, PricingPolicy

    rates = HourlyRates(300, 300)
    policy = PricingPolicy(date(2026, 10, 29), (
        CasePricingTerms("補助市民", IdentityRule.CITIZEN, Decimal(40), rates, rates),
        CasePricingTerms("社福", IdentityRule.SOCIAL, Decimal(120), rates, rates),
        CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), rates, rates),
    ), rates, rates)
    original = facts(paid=False)
    source = replace(original, identity_status="補助市民", pricing=policy.for_case("補助市民"),
                     floor_fee=MoneyNTD(1000), charge_days=original.charge_days[:5], existing_obligations=())

    candidate = build_client_finance_terms_candidate(source, "legacy-citizen-terms")
    assert [stage.amount.amount for stage in candidate.stage_plans] == [13000, 0, 0]
    assert source.pricing.identity_name == "補助市民"


def test_eligibility_alone_does_not_create_a_customer_refund():
    source=replace(facts(), identity_status='一般市民', existing_obligations=())
    assert build_client_finance_terms_candidate(source,'no-confirmed-payee').subsidy_return_plan is None


def test_confirmed_customer_refund_uses_government_owner_amount_not_client_identity_rate():
    source=replace(facts(),identity_status='補助市民',subsidy_return_confirmed=True,confirmed_subsidy_amount=MoneyNTD(9876))
    result=automatic_subsidy_return_plan(source,identity_status='補助市民',completed_on=date(2026,9,30),existing_return_count=0)
    assert result.amount == MoneyNTD(9876)


def test_full_subsidy_keeps_formed_dates_and_blocks_automatic_conversion_of_paid_history():
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms,HourlyRates,IdentityRule
    source=replace(facts(), identity_status='原住民',service_hours_per_day=1,charge_days=facts().charge_days[:12],
        pricing=CasePricingTerms('原住民',IdentityRule.SOCIAL,Decimal(12),HourlyRates(300,350),HourlyRates(300,350)))
    result=build_client_finance_terms_candidate(source,'protected-full')
    assert result.blockers == ('full_subsidy_existing_financial_history_conflict',)
    assert [stage.due_date for stage in result.stage_plans] == [item.due_date for item in source.existing_obligations]
    assert all(item.net_settled_amount == item.contracted_amount for item in source.existing_obligations)


@pytest.mark.parametrize('entrypoint', ['outcomes', 'return'])
@pytest.mark.parametrize('terminal_status', ['訂單完成', '成立後未服務'])
def test_manual_handoff_writer_waits_for_formal_end_and_never_rewrites_an_existing_payable(monkeypatch, terminal_status, entrypoint):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import infrastructure.mysql.automatic_client_accounting as writer
    import infrastructure.mysql.accounting_workspace_repository as workspace
    import infrastructure.mysql.subsidy_confirmation_repository as confirmation
    from domains.staff_payables.subsidy_handoff import SubsidyPayableHandoff
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

    order = {"status": "服務中", "completed_on": date(2026, 11, 12)}
    selected_scheme = "advance"
    existing_refunds = []
    reads = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            assert params == ("AUTO-1",)
            reads.append(sql)

        def fetchone(self):
            assert "COALESCE(actual_end_date,end_date)" in reads[-1].replace(" ", "")
            return order

        def fetchall(self):
            assert "obligation_type='subsidy_return'" in reads[-1]
            return existing_refunds

    connection = SimpleNamespace(cursor=Cursor)
    caller = SimpleNamespace(connection=connection)
    synchronize = (
        writer.synchronize_terminal_subsidy_outcomes if entrypoint == 'outcomes'
        else writer.synchronize_terminal_subsidy_return
    )
    persist = Mock()
    monkeypatch.setattr(writer,'select_order',lambda *_a,**_k:order)
    def load_subsidy_plan(_state, case_no, *, for_update):
        assert case_no == "AUTO-1"
        assert for_update
        return SimpleNamespace(selected_scheme=selected_scheme, version=1)

    monkeypatch.setattr(workspace.MySqlAccountingWorkspaceState, "subsidy_plan", load_subsidy_plan)
    monkeypatch.setattr(workspace, "build_accounting_workspace",
                        lambda _: SimpleNamespace(query=lambda *_, **__: SimpleNamespace(
                            subsidy_ntd=12000, staff_receivable_ntd=30000, client_items=(), staff_items=(),
                            full_subsidy_eligibility=False, full_subsidy=False, reconciled_subsidy_evidence=None,
                            historical_marker=None, scheme=selected_scheme,
                            subsidy_plan=SimpleNamespace(selected_scheme=selected_scheme),
                        )))
    monkeypatch.setattr(confirmation, "_subsidy_plan_freeze_state", lambda *_a, **_k: False)
    monkeypatch.setattr(workspace, "query_subsidy_payable_handoff",
                        lambda *_, **__: SubsidyPayableHandoff("advance", True, True, 12000, False))
    monkeypatch.setattr(confirmation, "persist_confirmed_refund", persist)
    options=dict(actor=ActorContext('test:handoff'),key=IdempotencyKey('handoff:test'),
        correlation_id=CorrelationId('handoff:test'),source_family='service-completion',source_id=1)
    synchronize(caller,'AUTO-1',**options)
    assert not reads
    persist.assert_not_called()

    order['status']=terminal_status
    synchronize(caller,'AUTO-1',**options)
    persist.assert_called_once()
    refund = persist.call_args.args[2]
    assert refund.amount == MoneyNTD(12000)
    assert refund.due_date == date(2027, 1, 15)

    existing_refunds.append({"obligation_identity": refund.obligation_identity, "status": "open"})
    synchronize(caller,'AUTO-1',**options)
    persist.assert_called_once()

    existing_refunds.clear()
    selected_scheme = "direct"
    synchronize(caller,'AUTO-1',**options)
    persist.assert_called_once()



def test_released_policy_migration_entrypoint_does_not_preview_or_write_split(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from infrastructure.mysql import accounting_workspace_repository, automatic_client_accounting, subsidy_confirmation_repository
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

    preview = Mock(return_value=SimpleNamespace(blocker=None, confirmation_only=False, installments=('split',)))
    persist = Mock()
    monkeypatch.setattr(automatic_client_accounting, 'select_order', lambda *_a, **_kw: {'status': '訂單完成'})
    monkeypatch.setattr(
        accounting_workspace_repository.MySqlAccountingWorkspaceState, 'subsidy_plan',
        lambda *_a, **_kw: SimpleNamespace(selected_scheme='split', version=1),
    )
    monkeypatch.setattr(subsidy_confirmation_repository, 'preview_manual_subsidy_plan', preview)
    monkeypatch.setattr(subsidy_confirmation_repository, 'persist_previewed_staff_installments', persist)
    cursor = Mock()
    context = dict(actor=ActorContext('test:migration'), key=IdempotencyKey('migration:test'),
                   correlation_id=CorrelationId('migration:test'), source_family='migration', source_id='AUTO-1')

    automatic_client_accounting.synchronize_terminal_subsidy_return(cursor, 'AUTO-1', **context)
    preview.assert_not_called()
    persist.assert_not_called()

    automatic_client_accounting.synchronize_terminal_subsidy_outcomes(cursor, 'AUTO-1', **context)
    preview.assert_called_once_with(cursor.connection, 'AUTO-1', 'split', 1,
                                    for_update=True, require_effective_scheme=True)
    persist.assert_called_once_with(cursor, preview.return_value)
