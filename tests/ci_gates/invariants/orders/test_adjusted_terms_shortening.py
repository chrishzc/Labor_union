"""Actual Terms preview/apply retains whole original pricing days across split/merge."""
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms
from domains.client_finance.ordered_service_pricing import ServicePricingPlan, ServicePricingPlanChoice
from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule, HourlyRates
from domains.orders.financial_service_slices import FinancialServiceSlice
from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.generation import EffectiveAssignmentSegment, SchedulingGenerationFacts, AssignmentIdentityResolution
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import TermsWorkflowFacts, OrderTermsWorkflow, OrderedPricingChange, OrderTermsApplyRequest, CommandClaimState
from subsystems.payroll.terms_impact import PayrollTermsSourceFacts, SourceAssignmentPayrollTerms
from infrastructure.mysql.scheduling_replacement_writer import _scheduling_result_payload
from infrastructure.mysql.terms_financial_slices import validate_terms_slice_command

SELF = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, D(0), HourlyRates(0,350), HourlyRates(0,320))
SUB = CasePricingTerms("一般市民", IdentityRule.CITIZEN, D(40), HourlyRates(300,350), HourlyRates(300,300), daily_subsidy_hours=D(4))
CASE = "SYNTH-F6-TERMS"
START = date(2027, 1, 1)


def fixture(reverse, kind, *, adjusted_last=False, floor_fee=0):
    base = 8 if kind == "split" else 4
    first_count = 1 if adjusted_last else 2
    first, second = (SUB, SELF) if reverse else (SELF, SUB)
    plans = (ServicePricingPlan(first_count,D(base),first), ServicePricingPlan(4-first_count,D(base),second))
    shorter = (plans[0], replace(plans[1], service_days=3-first_count))
    source_days = tuple(START+timedelta(days=i*2) for i in range(4))
    # First plan is adjusted; all of it is retained in the new prefix.
    slices = []
    split_index = 2 if adjusted_last else 0
    merge_index = 2 if adjusted_last else 1
    for i, day in enumerate(source_days):
        if kind=="split" and i==split_index:
            parts=((day,D(0),D(4)),(day+timedelta(days=1),D(4),D(4)))
        elif kind=="merge" and i==merge_index:
            parts=((source_days[merge_index-1],D(0),D(4)),)
        else:
            parts=((day,D(0),D(base)),)
        for target, offset, hours in parts:
            assignment = 1 if i<first_count else 2
            staff = 6+assignment
            identity = f"assignment:{assignment}"
            slices.append(FinancialServiceSlice(identity,day,D(base),offset,hours,target,staff,identity,staff,False,staff))
    slices = tuple(sorted(slices,key=lambda p:(p.effective_date,p.source_date,p.offset)))
    hours = {}
    owners = {}
    for part in slices:
        hours[part.effective_date] = hours.get(part.effective_date,D(0))+part.hours
        owners[part.effective_date] = part.effective_staff_id
    days = tuple(sorted(hours))
    keep = days[:-1]
    segments = []
    for assignment in (1,2):
        staff=6+assignment
        group=tuple(day for day in days if owners[day]==staff)
        overrides=tuple((day,int(hours[day])) for day in group if hours[day]!=base)
        segments.append(EffectiveAssignmentSegment(assignment,staff,assignment,len(group),group[0],group[-1],group,overrides,date_adjusted=True))
    terms = OrderTerms(START,4,base,MoneyNTD(floor_fee),ServiceTimeTerms(time(8),time(8+base),0),ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(p) for p in plans))
    proposed = replace(terms,service_days=3,service_day_quotas=tuple(p.quota for p in shorter),ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(p) for p in shorter))
    finance = ClientFinanceTermsSourceFacts(CASE,4,ClientPaymentTerms(0,MoneyNTD(300),START,START,days[-1]),(),(),identity_status=SUB.identity_name,pricing=SUB,ordered_pricing_plans=shorter,effective_start_date=START,financial_service_slices=slices)
    payroll = PayrollTermsSourceFacts(CASE,5,tuple(SourceAssignmentPayrollTerms(i,6+i,"p1",PayrollPolicyKind.CITIZEN,hourly_rate=MoneyNTD(300)) for i in (1,2)),(),days[-1],ordered_pricing_plans=shorter,pricing_entitlement=SUB,financial_service_slices=slices)
    facts=TermsWorkflowFacts(OrderAggregateFacts(CASE,2,terms,False,SUB.identity_name),SchedulingGenerationFacts(CASE,3,1,tuple(segments),True),days,days[-1],finance,payroll,OrderLifecycleRootFacts(CASE,OrderLifecycleStatus.IN_SERVICE,True,START,True,False,False),confirmed_service_date_version=1,confirmed_service_dates=days,accounting_frozen=True,early_end_reconciliation_allowed=True,prepared_order_terms=proposed,ordered_pricing_change=OrderedPricingChange(1,SUB,shorter))
    groups=tuple((segment.assignment_id,tuple(d for d in keep if d in segment.official_service_dates)) for segment in segments)
    options=dict(replacement_service_dates=keep,replacement_allocations=tuple((key,len(selected)) for key,selected in groups),replacement_assignment_dates=groups,allow_started_service_change=True)
    return facts, proposed, options


class Repo:
    def __init__(self,facts):
        self.facts=facts
        self.saved=None
        self.snapshot=None
        self.commands=[]
    def load_for_preview(self,*args,**kwargs): return self.facts
    def load_for_apply(self,*args,**kwargs): return self.facts
    def preflight_impacted_staff_ids(self,*args): return (7,8)
    def claim_command(self,*args): return CommandClaimState.MATCHED if self.saved else CommandClaimState.CREATED
    def find_receipt(self,*args,**kwargs): return self.saved
    def append_terms_event(self,*args): return 10
    def replace_scheduling_generation(self,command):
        validate_terms_slice_command(command)
        resolved = {item.candidate_key: i for i,item in enumerate(command.candidate.assignments,101)}
        self.snapshot = _scheduling_result_payload(command,resolved)
        self.commands.append("scheduling")
        return SimpleNamespace(scheduling_receipt_id=20,assignment_resolution=AssignmentIdentityResolution(resolved))
    def persist_lifecycle_impact(self,*args): self.commands.append("lifecycle"); return 30
    def update_order_terms(self,command): self.commands.append("order"); assert command.terms.service_days==3
    def persist_ordered_pricing_change(self,*args): self.commands.append("pricing")
    def replace_confirmed_service_dates(self,candidate,*args,**kwargs):
        self.commands.append("confirmed")
        assert candidate.contracted_service_days==3
        assert len(candidate.effective_staff_hours)==len(candidate.service_dates)
        assert tuple(day for day,_,_ in candidate.effective_staff_hours)==candidate.service_dates
        assert any(hours in (4,8) for _,_,hours in candidate.effective_staff_hours)
    def persist_client_finance_impact(self,command):
        self.commands.append("client")
        self.client_command=command
        assert self.snapshot is not None
    def persist_payroll_impact(self,command): self.commands.append("payroll"); assert command.early_end_unpaid_only
    def save_receipt(self,command): self.saved=command.stored_receipt; self.commands.append("receipt")


class Uow:
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def commit(self): pass


def workflow(repo):
    return OrderTermsWorkflow(repo,Uow,FixedBusinessClock(datetime(2027,1,6,12,tzinfo=TAIPEI_TIME_ZONE)))


@pytest.mark.parametrize("reverse", [False,True])
@pytest.mark.parametrize("kind", ["split","merge"])
def test_adjusted_shortening_preview_apply_replay_keeps_original_cap_units(reverse,kind):
    facts,proposed,options=fixture(reverse,kind)
    repo=Repo(facts)
    work=workflow(repo)
    preview=work.preview(CASE,proposed,**options)
    assert preview.early_end_accounting_reconciled and preview.adjusted_shortening
    expected_hours=3*(8 if kind=="split" else 4)
    assert sum(item.actual_hours for item in preview.scheduling.assignments)==expected_hours
    assert sum(item.actual_hours for item in preview.payroll_impact.payroll.assignments)==expected_hours
    # After merge subsidy first: two original 4h dates deserve two separate 4h caps;
    # the physical 8h day must not erase the second cap.
    covered = 4*(2 if reverse else 1)
    gross = (expected_hours-covered)*350+covered*300
    assert sum(stage.amount.amount for stage in preview.client_finance_impact.stage_plans)==gross
    request=OrderTermsApplyRequest(CASE,proposed,ExpectedVersion(2),ExpectedVersion(3),ExpectedVersion(4),ExpectedVersion(5),
        preview.fingerprint,IdempotencyKey("synthetic-adjusted"),ActorContext("test"),"提前結束",CorrelationId("synthetic-adjusted"),**options)
    receipt=work.apply(request)
    assert receipt.official_service_hours==expected_hours
    assert receipt.official_service_day_count==len(options["replacement_service_dates"])
    assert repo.commands==["scheduling","lifecycle","order","pricing","confirmed","client","payroll","receipt"]
    snap=repo.snapshot["terms_financial_slices"]["retained"]["slices"]
    assert sum(D(part["hours"]) for part in snap)==expected_hours
    assert {part["payee_assignment_identity"] for part in snap}=={"assignment:101","assignment:102"}
    assert work.apply(request)==receipt
    assert repo.commands.count("client")==repo.commands.count("payroll")==1


@pytest.mark.parametrize("kind", ["split","merge"])
def test_adjusted_shortening_keeps_original_guards(kind):
    facts,proposed,options=fixture(False,kind)
    unfrozen=replace(facts,early_end_reconciliation_allowed=False)
    with pytest.raises(ValueError,match="pricing_service_plan_accounting_frozen"):
        workflow(Repo(unfrozen)).preview(CASE,proposed,**options)
    # Missing verified source cannot waive original physical count check.
    if kind=="split":
        no_proof=replace(facts,client_finance=replace(facts.client_finance,financial_service_slices=()),
                         payroll=replace(facts.payroll,financial_service_slices=()))
        with pytest.raises(ValueError,match="service date count must equal contracted service days"):
            workflow(Repo(no_proof)).preview(CASE,proposed,**options)
    else:
        # Partial original day and cross-plan proof cannot be fabricated.
        broken=tuple(facts.client_finance.financial_service_slices[1:])
        invalid=replace(facts,client_finance=replace(facts.client_finance,financial_service_slices=broken),
                        payroll=replace(facts.payroll,financial_service_slices=broken))
        with pytest.raises(ValueError):
            workflow(Repo(invalid)).preview(CASE,proposed,**options)


def test_terms_slice_readback_consumes_exact_generation_and_fails_closed_on_shift_mismatch():
    from copy import deepcopy
    from infrastructure.mysql.terms_financial_slices import load_terms_financial_slices, load_terms_financial_floor_fees
    facts,proposed,options=fixture(True,"merge",floor_fee=101)
    repo=Repo(facts)
    work=workflow(repo)
    preview=work.preview(CASE,proposed,**options)
    work.apply(OrderTermsApplyRequest(CASE,proposed,ExpectedVersion(2),ExpectedVersion(3),ExpectedVersion(4),ExpectedVersion(5),
        preview.fingerprint,IdempotencyKey("synthetic-readback"),ActorContext("test"),"提前結束",CorrelationId("synthetic-readback"),**options))
    physical = [
        {"assignment_id": i, "staff_id": item.staff_id, "work_date": day,
         "service_hours_override": dict(item.service_hours_overrides).get(day)}
        for i,item in enumerate(preview.scheduling.assignments,101) for day in item.service_dates
    ]
    identity_rows = [{"id":1,"staff_id":7},{"id":2,"staff_id":8},{"id":101,"staff_id":7},{"id":102,"staff_id":8}]
    class Cursor:
        def __init__(self, rows):
            self.rows=list(rows)
            self.calls=[]
        def execute(self, sql, params):
            self.calls.append((sql,params))
        def fetchall(self):
            return self.rows.pop(0)
        def fetchone(self):
            return self.rows.pop(0)
    receipt = [{"result_snapshot":repo.snapshot,"resulting_scheduling_version":4,"generation_number":2}]
    historical = [
        {"assignment_id": int(identity.split(":")[1]), "staff_id": staff, "work_date": day,
         "service_hours_override": None}
        for identity, staff, day in sorted({
            (part.source_assignment_identity, part.source_staff_id, part.source_date)
            for part in preview.adjusted_shortening.slices
        })
    ]
    bound={"start_version":4,"aggregate_version":4,"next_version":None}
    cursor=Cursor([receipt,bound,[],physical,identity_rows,historical])
    loaded=load_terms_financial_slices(cursor,CASE,777,lock=True)
    assert sum(p.hours for p in loaded)==12
    fees = load_terms_financial_floor_fees(Cursor([receipt,bound,[],physical,identity_rows,historical]),CASE,777,lock=True)
    assert fees == (("assignment:1",MoneyNTD(67)),("assignment:2",MoneyNTD(34)))
    forged = deepcopy(receipt)
    forged[0]["result_snapshot"]["terms_financial_slices"]["retained"]["original_assignment_floor_fees"] = [["assignment:1",50],["assignment:2",51]]
    with pytest.raises(ValueError,match="terms_financial_slice_lineage_invalid"):
        load_terms_financial_floor_fees(Cursor([forged]),CASE,777,lock=False)
    assert all(sql.endswith(" FOR UPDATE") for sql,_ in cursor.calls)
    assert cursor.calls[0][1]==(CASE,777)
    broken=[{**physical[0],"service_hours_override":4},*physical[1:]]
    with pytest.raises(ValueError,match="leave_financial_slice_lineage_invalid"):
        load_terms_financial_slices(Cursor([receipt,bound,[],broken]),CASE,777,lock=False)
    with pytest.raises(ValueError,match="leave_financial_slice_lineage_invalid"):
        load_terms_financial_slices(Cursor([receipt,bound,[],physical,identity_rows,historical[1:]]),CASE,777,lock=False)



@pytest.mark.parametrize("kind", ["split","merge"])
@pytest.mark.parametrize("at_day_end", [False,True])
def test_retained_coordinated_final_day_does_not_refund_at_inferred_shift_time(kind,at_day_end):
    facts,proposed,options=fixture(False,kind,adjusted_last=True)
    repo=Repo(facts)
    final=options["replacement_service_dates"][-1]
    moment=datetime.combine(final,time.max if at_day_end else time(18),TAIPEI_TIME_ZONE)
    work=OrderTermsWorkflow(repo,Uow,FixedBusinessClock(moment))
    preview=work.preview(CASE,proposed,**options)
    assert preview.lifecycle_impact.completion_instant==datetime.combine(final,time.max,TAIPEI_TIME_ZONE)
    assert preview.lifecycle_impact.after_status is OrderLifecycleStatus.IN_SERVICE
    request=OrderTermsApplyRequest(CASE,proposed,ExpectedVersion(2),ExpectedVersion(3),ExpectedVersion(4),ExpectedVersion(5),
        preview.fingerprint,IdempotencyKey("synthetic-final"),ActorContext("test"),"提前結束",CorrelationId("synthetic-final"),**options)
    work.apply(request)
    assert repo.client_command.defer_refund_until_completion is (not at_day_end)
    assert repo.client_command.completion_correction_end_date==(final if at_day_end else None)


def test_adjusted_terms_floor_fee_retained_original_day_distribution_not_physical_or_old_shares():
    from types import SimpleNamespace
    from subsystems.payroll.terms_impact import ExistingStaffObligationTermsFact, StaffObligationDirection, StaffObligationKind

    facts,proposed,options=fixture(False,"merge",floor_fee=101)
    # First assignment's two source days occupy a single merged physical day;
    # second assignment retains a single source day. A 1:1 physical ratio is wrong.
    # Existing paid second assignment must stay immutable despite the new share.
    paid = ExistingStaffObligationTermsFact("paid-staff",2,8,StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF,MoneyNTD(2000),MoneyNTD(0),MoneyNTD(2000),True,START)
    facts=replace(facts,payroll=replace(facts.payroll,
        existing_obligations=(paid,),
        original_assignment_floor_fees=(("assignment:1",MoneyNTD(51)),("assignment:2",MoneyNTD(50)))),
        protected_payroll_obligation_ids=frozenset({"paid-staff"}))
    repo=Repo(facts)
    work=workflow(repo)
    preview=work.preview(CASE,proposed,**options)
    assert preview.payroll_impact.payroll.earned_floor_fee==MoneyNTD(101)
    assert [row.floor_fee_allocated.amount for row in preview.payroll_impact.payroll.assignments]==[67,34]
    assert preview.adjusted_shortening.original_assignment_floor_fees == (
        ("assignment:1",MoneyNTD(67)),("assignment:2",MoneyNTD(34)))
    assert preview.payroll_impact.early_end_protected_assignment_keys
    request=OrderTermsApplyRequest(CASE,proposed,ExpectedVersion(2),ExpectedVersion(3),ExpectedVersion(4),ExpectedVersion(5),
        preview.fingerprint,IdempotencyKey("synthetic-floor"),ActorContext("test"),"提前結束",CorrelationId("synthetic-floor"),**options)
    work.apply(request)
    retained=repo.snapshot["terms_financial_slices"]["retained"]
    assert retained["version"]==2
    assert retained["original_assignment_floor_fees"]==[["assignment:1",67],["assignment:2",34]]
    assert repo.snapshot["terms_financial_slices"]["retained_floor_fee_ntd"]==101
