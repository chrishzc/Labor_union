"""Coverage/persistence readback for immutable unsigned matching-plan successors."""
from datetime import date, datetime, timedelta
from copy import deepcopy
from contextlib import nullcontext
import json

import pytest

from infrastructure.mysql.contract_full_preview_repository import _load_precontract_plan, FullContractPreviewError
from infrastructure.mysql.precontract_matching_plan_sync import (
    sync_precontract_matching_plan_on_order_dates_change as sync, query_precontract_matching_plan,
)


class Database:
    """Strict statement adapter; original versions are immutable in this fixture."""
    def __init__(self, *, multi=False, signing=False, accepted=False):
        self.order = dict(case_no="FAKE-655", status="洽談中", lifecycle_version=1, start_date=date(2027, 1, 4),
                          end_date=date(2027, 1, 7), actual_start_date=None, contract_signing_date=None,
                          service_days=4, custom_rest_dates="[]", service_type="連續服務")
        self.plans = [dict(id=7, version=1, status="accepted" if accepted else "proposed",
                           communication_version=2, start_date=date(2027, 1, 4), end_date=date(2027, 1, 5), is_active=1)]
        self.segments = [{"plan_id":7, "id":11, "staff_id":3, "assigned_start_date":date(2027, 1, 4),
                          "assigned_end_date":date(2027, 1, 5), "staff_name":"合成月嫂", "staff_phone":None}]
        if multi:
            self.segments.append({**self.segments[0], "id":12, "staff_id":4, "assigned_start_date":date(2027, 1, 5)})
        self.signing = signing
        self.accepted = accepted
        self.locks = [{"id":15,"plan_id":7,"status":"active","is_active":1}] if accepted else []
        self.events = []
        self.release_events = []
        self.confirmed = tuple(date(2027, 1, d) for d in range(4,8)) if accepted else None
        self.confirmed_at = datetime(2026, 12, 1)
        self.confirmation_invalidated = False
        self.profile_events = []
        self.lock_days = (date(2027, 1, 4),) if accepted else ()
        self.line_interactions = [{"plan_id":7, "interaction_status":"active"}]
        self.order_bounds_writes = 0
        self.lastrowid = 20
        self.rowcount = 1

    def cursor(self): return nullcontext(self)
    def fetchone(self): return self.current[0] if self.current else None
    def fetchall(self): return self.current

    def execute(self, sql, params):
        if sql.startswith("SELECT s.staff_id"):
            self.current = [{"staff_id":s["staff_id"]} for s in self.segments if any(
                p["id"]==s["plan_id"] and p["is_active"]==1 for p in self.plans)]
        elif sql.startswith("SELECT id FROM staff"):
            self.current = [{"id":staff_id} for staff_id in params]
        elif sql.startswith("SELECT o.case_no"):
            self.current = [self.order]
        elif sql.startswith("SELECT id FROM case_staff_assignments"):
            self.current = []
        elif sql.startswith(("SELECT id,version,status", "SELECT id FROM caregiver_matching_plans", "SELECT plan.id,plan.status FROM caregiver_matching_plans")):
            self.current = [p.copy() for p in self.plans if p["is_active"] == 1]
        elif sql.startswith(("SELECT id,staff_id,assigned_start_date", "SELECT segment.id,segment.staff_id")):
            self.current = [s.copy() for s in self.segments if s["plan_id"]==params[0]]
        elif sql.startswith(("SELECT id FROM precontract_service_commitments","SELECT id FROM contract_external_signing_sessions","SELECT id FROM contract_signing_events")):
            self.current = [{"id":1}] if self.signing is True or (self.signing and self.signing in sql) else []
        elif sql.startswith("SELECT id FROM caregiver_availability_locks"):
            self.current = [row for row in self.locks if row["plan_id"]==params[0] and row["is_active"]==1]
        elif sql.startswith("SELECT id,confirmed_at_utc FROM confirmed_service_date_versions"):
            self.current = [{"id":17, "confirmed_at_utc":self.confirmed_at}] if self.confirmed is not None and not (self.confirmation_invalidated and "invalidated_at_utc IS NULL" in sql) else []
        elif sql.startswith("SELECT NULLIF(JSON_UNQUOTE(JSON_EXTRACT(e.before_values_json"):
            assert params[0] == self.order["case_no"]
            self.current = [
                {"before_mode":event["before_values_json"]["service_type"],
                 "after_mode":event["after_values_json"]["service_type"]}
                for event in sorted(self.profile_events, key=lambda event:event["resulting_version"])
                if event["created_at_utc"] > params[1]
                and "service_type" in event["before_values_json"]
                and "service_type" in event["after_values_json"]
            ]
        elif sql.startswith("SELECT id,version FROM confirmed_service_date_versions"):
            self.current = [{"id":17, "version":3}] if self.confirmed is not None and not (self.confirmation_invalidated and "invalidated_at_utc IS NULL" in sql) else []
        elif sql.startswith(("SELECT service_date FROM confirmed_service_date_days", "SELECT d.service_date")):
            self.current = [{"service_date":day} for day in self.confirmed or ()]
        elif sql.startswith("SELECT d.lock_date FROM caregiver_availability_lock_days"):
            self.current = [{"lock_date":day} for day in self.lock_days]
        elif sql.startswith("SELECT id,segment_id,response_type"):
            self.current = [{"id":31,"segment_id":None,"response_type":"customer_decision","response_value":"accepted"}] if self.accepted else []
        elif sql.startswith("SELECT id FROM caregiver_matching_plan_events"):
            self.current = []
        elif sql.startswith("SELECT MAX(version)"):
            self.current = [{"max_version":max(p["version"] for p in self.plans)}]
        elif sql.startswith("UPDATE caregiver_matching_plans"):
            self.plans[0].update(status="superseded",is_active=None)
        elif sql.startswith("UPDATE matching_line_interactions"):
            for row in self.line_interactions:
                if row["plan_id"] == params[0] and row["interaction_status"] == "active":
                    row["interaction_status"] = "revoked"
        elif sql.startswith("UPDATE orders SET start_date"):
            self.rowcount = int((self.order["start_date"], self.order["end_date"]) != params[:2])
            self.order.update(start_date=params[0],end_date=params[1])
            self.order_bounds_writes += self.rowcount
        elif sql.startswith(("SELECT aggregate_version FROM client_finance_accounts",
                             "SELECT deposit_due_date,first_payment_due_date,second_payment_due_date",
                             "SELECT id FROM order_lifecycle_state_events")):
            self.current = []
        elif sql.startswith("INSERT INTO caregiver_matching_plans"):
            _, version, status, start, end, _ = params
            self.lastrowid += 1
            self.plans.append(dict(id=self.lastrowid,version=version,status=status,is_active=1,communication_version=0,start_date=start,end_date=end))
        elif sql.startswith("INSERT INTO caregiver_matching_plan_segments"):
            plan, staff, start, end = params
            self.lastrowid += 1
            self.segments.append({"plan_id":plan,"id":self.lastrowid,"staff_id":staff,"assigned_start_date":start,"assigned_end_date":end,
                                  "staff_name":"合成月嫂","staff_phone":None})
        elif sql.startswith("INSERT INTO caregiver_matching_plan_events"):
            self.events.append(json.loads(params[-1]))
        elif sql.startswith("UPDATE caregiver_availability_lock"):
            pass
        elif sql.startswith("INSERT INTO caregiver_availability_lock_events"):
            self.release_events.append(json.loads(params[-1]))
        elif sql.startswith("INSERT INTO caregiver_availability_lock"):
            pass
        else:
            raise AssertionError(sql)


def test_stale_plan_aligns_once_without_mutating_history_and_preview_resolves_new_id():
    db = Database()
    original = deepcopy(db.segments[0])
    assert query_precontract_matching_plan(db, db.order["case_no"]).status == "stale"
    with pytest.raises(FullContractPreviewError, match="預期服務日期"):
        _load_precontract_plan(db, db.order["case_no"], db.order)
    result = sync(db, db.order["case_no"], actor="合成管理員")
    assert result.status == "synced"
    assert result.plan_version == 2 and result.matching_segment_id != original["id"]
    assert db.segments[0] == original
    assert db.plans[0]["status"] == "superseded" and db.plans[0]["is_active"] is None
    projection = _load_precontract_plan(db, db.order["case_no"], db.order)
    assert {segment["id"] for segment, _ in projection["allocations"]} == {result.matching_segment_id}
    assert len(projection["allocations"]) == 4
    assert db.events[0]["successor_segment_id"] == result.matching_segment_id
    assert sync(db, db.order["case_no"], actor="合成管理員").status == "unchanged"
    assert len(db.plans) == 2


@pytest.mark.parametrize("kwargs", [{"multi":True}, {"signing":"precontract_service_commitments"},
                                   {"signing":"contract_external_signing_sessions"}, {"signing":"contract_signing_events"}])
def test_unsafe_plan_is_never_rewritten(kwargs):
    db = Database(**kwargs)
    before = deepcopy(db.plans)
    result = sync(db, db.order["case_no"], actor="合成管理員")
    assert result.status == "manual_required" and result.can_align is False
    assert result.reason_code == ("multi_caregiver_or_missing_segments" if kwargs.get("multi") else "signing_or_commitment_locked")
    assert db.plans == before and not db.events


@pytest.mark.parametrize("conflicted", [False,True])
@pytest.mark.parametrize("deposit_amount", [0, 2400, None])
def test_accepted_plan_checks_conflicts_and_reuses_lock_writers(monkeypatch, conflicted, deposit_amount):
    from subsystems.scheduling import availability_lock_acquisition_workflow as acquire
    from subsystems.scheduling import availability_lock_release_workflow as release
    db = Database(accepted=True)
    monkeypatch.setattr(release, "_load_lock_rows_for_update", lambda c,l: (
        db.locks[0], [{"id":16,"segment_id":11,"staff_id":3,"lock_date":date(2027,1,4),
                      "active_marker":1,"released_by":None,"released_at":None}]))
    from domains.client_finance.reconciliation import UnreceivedDepositConfirmation
    deposit = ({"allocated_net_amount_ntd": deposit_amount} if deposit_amount is not None
               else UnreceivedDepositConfirmation(db.order["case_no"], 1, ("synthetic-deposit",), (), ()))
    monkeypatch.setattr(release,"_load_deposit_settlement_projection",lambda *a,**kw: deposit)
    monkeypatch.setattr(acquire,"_occupancy_conflicts",lambda c,s,*,ignored_lock_id:
                        [{"source_type":"schedule","lock_date":"2027-01-07"}] if conflicted else [])
    calls=[]
    monkeypatch.setattr(release,"_persist_released_lock_rows",lambda *a: calls.append(("release",a[1])))
    monkeypatch.setattr(acquire,"_persist_acquired_lock",lambda c,r,s,*,advance_plan: calls.append(("reserve",r["plan_id"],s["lock_rows"])))
    result = sync(db, db.order["case_no"], actor="合成管理員")
    if conflicted:
        assert result.status == "conflict" and not calls and len(db.plans)==1
        assert result.reason_code == "caregiver_schedule_conflict"
    else:
        assert result.status == "synced" and db.plans[-1]["status"]=="accepted"
        assert calls[0] == ("release",15)
        assert calls[1][1] == result.plan_id
        assert {r["segment_id"] for r in calls[1][2]} == {result.matching_segment_id}
        assert len(calls[1][2]) == 4
        assert db.events[0]["prior_response_ids"] == [31]
        assert db.release_events[0].get("deposit_preserved_on_date_sync", False) is (deposit_amount != 0)
        assert "finance_confirmation" not in db.release_events[0]
        if deposit_amount != 0:
            assert release._release_blockers(db.order, deposit, db.plans[-1], db.locks[0]) == [
                "deposit_receipt_unconfirmed" if deposit_amount is None else "deposit_not_zero"]


def test_version_conflict_prevents_mutation():
    db = Database()
    with pytest.raises(ValueError,match="version_conflict"):
        sync(db, db.order["case_no"], actor="admin", expected_order_version=0, expected_plan_id=7, expected_plan_version=1)
    assert len(db.plans)==1


def test_stale_prelocked_staff_scope_requires_retry_before_any_write():
    db = Database()
    before = deepcopy(db.plans)
    with pytest.raises(ValueError, match="matching_plan_sync_staff_conflict"):
        sync(db, db.order["case_no"], actor="fixture", prelocked_staff_ids=(99,))
    assert db.plans == before and not db.events


def test_accepted_successor_stage_stays_ready_without_fabricating_current_responses():
    from subsystems.orders.stage_projection_query import _matching_stage, _client_review_stage
    from infrastructure.mysql.matching_notification_repository import _contact_state
    row = {"historical_binding_receipt_id":None,"historical_bound_staff_count":0,
           "matching_plan_id":21,"matching_plan_version":2,"matching_plan_status":"accepted",
           "matching_customer_decision":None,"matching_customer_decision_at":None,"waiting_deposit_lock_id":23,
           "waiting_deposit_lock_created_at":None,"candidate_pool_id":None,"candidate_pool_candidate_count":0,
           "willingness_count":0,"willingness_replied_count":0,"willingness_accepted_count":0,
           "matching_created_at":None,"resume_sent_count":0,"matching_unwilling_count":0,
           "resume_sent_at":None,"willingness_replied_at":None}
    assert _matching_stage(row,"FAKE-655").status == "completed"
    assert _client_review_stage(row,"FAKE-655").status == "completed"
    plan = {"case_no":"FAKE-655","id":21,"communication_version":0,"status":"accepted","is_active":1,"order_status":"洽談中"}
    segment = {"segment_id":22,"segment_order":1,"staff_id":3,"staff_name":"合成月嫂",
               "assigned_start_date":"2027-01-04","assigned_end_date":"2027-01-07"}
    history = {"prior_plan_id":7,"prior_segment_id":11,"prior_customer_decision":"accepted",
               "prior_caregiver_willingness":"willing","responses":{},"legacy_willingness_event_id":None}
    state = _contact_state(plan,[segment],[],[],history=history)
    assert state.prior_matching_confirmation["prior_customer_decision"]=="accepted"
    assert state.prior_matching_confirmation["prior_caregiver_willingness"]=="willing"
    assert state.customer_decision.value=="pending" and not state.all_willing


def test_proposed_shortening_must_make_successor_with_exact_bounds_and_noop_replay():
    db = Database()
    db.order.update(service_days=2,end_date=date(2027,1,5))
    db.plans[0]["end_date"] = date(2027,1,7)
    db.segments[0]["assigned_end_date"] = date(2027,1,7)
    original = deepcopy(db.segments[0])
    assert query_precontract_matching_plan(db, db.order["case_no"]).status == "stale"
    with pytest.raises(FullContractPreviewError) as error:
        _load_precontract_plan(db, db.order["case_no"], db.order)
    assert error.value.code == "contract_preview_service_dates_stale"
    result = sync(db, db.order["case_no"], actor="fixture")
    assert result.status == "synced"
    assert db.segments[0] == original
    assert db.segments[-1]["assigned_end_date"] == db.order["end_date"] == date(2027,1,5)
    assert db.line_interactions[0]["interaction_status"] == "revoked"
    assert db.order_bounds_writes == 0  # bounds already matched, no needless date/finance sync
    assert sync(db, db.order["case_no"], actor="fixture").status == "unchanged"
    assert db.order_bounds_writes == 0 and len(db.plans) == 2


@pytest.mark.parametrize("holiday", [date(2027, 6, 9), date(2027, 2, 1)])
def test_confirmed_holiday_calendar_is_shared_even_when_order_end_has_drifted(holiday):
    db = Database()
    start = holiday - timedelta(days=5)
    expected = tuple(day for i in range(40)
                     if (day := start + timedelta(days=i)).weekday() != 6 and day != holiday)[:20]
    db.order.update(start_date=expected[0],service_days=20,end_date=expected[-1]-timedelta(days=1),
                    service_type="休周日",custom_rest_dates=None)
    db.confirmed = expected
    db.plans[0].update(start_date=expected[0],end_date=db.order["end_date"])
    db.segments[0].update(assigned_start_date=expected[0],assigned_end_date=db.order["end_date"])
    query = query_precontract_matching_plan(db, db.order["case_no"])
    assert query.status == "stale"
    assert query.expected_service_dates == tuple(map(str,expected))
    assert str(holiday) not in query.expected_service_dates
    result = sync(db,db.order["case_no"],actor="fixture")
    assert result.status == "synced"
    assert db.order["end_date"] == expected[-1]
    assert tuple(day for _,day in _load_precontract_plan(db,db.order["case_no"],db.order)["allocations"]) == expected
    assert query_precontract_matching_plan(db,db.order["case_no"]).status == "unchanged"


def test_accepted_with_invalid_confirmation_is_manual_even_if_bounds_and_locks_match_formula():
    db = Database(accepted=True)
    db.plans[0]["end_date"] = db.segments[0]["assigned_end_date"] = db.order["end_date"]
    db.lock_days = tuple(date(2027,1,d) for d in range(4,8))
    db.confirmed = tuple(date(2027,1,d) for d in range(5,9))
    before = deepcopy((db.plans,db.segments,db.locks,db.events))
    assert query_precontract_matching_plan(db,db.order["case_no"]).status == "manual_required"
    result = sync(db,db.order["case_no"],actor="fixture")
    assert result.status == "manual_required" and not result.can_align
    with pytest.raises(FullContractPreviewError) as error:
        _load_precontract_plan(db,db.order["case_no"],db.order)
    assert error.value.code == "contract_preview_service_dates_stale"
    assert (db.plans,db.segments,db.locks,db.events) == before


def test_accepted_aligned_exact_without_confirmation_preserves_legacy_read_only_behavior():
    db = Database(accepted=True)
    db.plans[0]["end_date"] = db.segments[0]["assigned_end_date"] = db.order["end_date"]
    db.lock_days = tuple(date(2027,1,d) for d in range(4,8))
    db.confirmed = None
    assert query_precontract_matching_plan(db,db.order["case_no"]).status == "unchanged"
    assert sync(db,db.order["case_no"],actor="fixture").status == "unchanged"
    assert db.order_bounds_writes == 0
    assert len(_load_precontract_plan(db,db.order["case_no"],db.order)["allocations"]) == 4


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("protected", [None, "signed", "commitment"])
def test_rest_mode_conflict_persists_without_mutation_and_explicit_reconfirmation_clears(accepted, protected):
    db = Database(accepted=accepted)
    old = tuple(date(2027, 1, 8) + timedelta(days=i) for i in range(4))
    suggested = (old[0], old[1], old[3], old[3]+timedelta(days=1))
    db.order.update(start_date=old[0], end_date=old[-1], service_type="休周日")
    db.plans[0].update(start_date=old[0], end_date=old[-1])
    db.segments[0].update(assigned_start_date=old[0], assigned_end_date=old[-1])
    db.confirmed = old
    db.lock_days = old if accepted else ()
    db.profile_events = [
        dict(created_at_utc=datetime(2026,12,2), resulting_version=2,
             before_values_json={"service_type":"連續服務"},
             after_values_json={"service_type":"休周日"}),
        # A later edit of another field is not a new rest-mode event.
        dict(created_at_utc=datetime(2026,12,3), resulting_version=3,
             before_values_json={"notes":"old"},after_values_json={"notes":"new"}),
    ]
    if protected == "signed":
        db.order["contract_signing_date"] = date(2026,12,4)
    elif protected == "commitment":
        db.signing = True
    before = deepcopy((db.order,db.plans,db.segments,db.locks,
                       db.confirmed,db.profile_events,db.line_interactions))
    for result in (
        query_precontract_matching_plan(db,db.order["case_no"]),
        sync(db,db.order["case_no"],actor="fixture",prefer_confirmed_dates=False),
        query_precontract_matching_plan(db,db.order["case_no"],lock=True),
    ):
        assert result.status == "manual_required" and not result.can_align
        assert result.requires_date_reconfirmation is (protected != "commitment")
        assert result.reason_code == ("signing_or_commitment_locked" if protected == "commitment" else "confirmed_dates_mismatch")
        assert result.expected_service_dates == tuple(map(str,suggested))
    with pytest.raises(FullContractPreviewError) as error:
        _load_precontract_plan(db,db.order["case_no"],db.order)
    assert error.value.code == "contract_preview_service_dates_stale"
    assert (db.order,db.plans,db.segments,db.locks,db.confirmed,
            db.profile_events,db.line_interactions) == before
    assert not db.events and db.order_bounds_writes == 0
    if protected != "commitment":
        # The operator may intentionally retain the old exact dates; only a
        # genuinely later confirmed version, never merely querying, clears it.
        db.confirmed_at = datetime(2026,12,4)
        current = query_precontract_matching_plan(db,db.order["case_no"])
        assert current.status == "unchanged" and not current.requires_date_reconfirmation
        assert current.expected_service_dates == tuple(map(str,old))
        assert sync(db,db.order["case_no"],actor="fixture").status == "unchanged"
        assert tuple(day for _,day in _load_precontract_plan(db,db.order["case_no"],db.order)["allocations"]) == old
        assert len(db.plans) == 1 and db.order_bounds_writes == 0


def test_recorded_signing_date_is_not_a_signed_contract_lock():
    db = Database()
    db.order["contract_signing_date"] = date(2026, 12, 4)
    view = query_precontract_matching_plan(db, db.order["case_no"])
    assert view.status == "stale" and view.can_align
    assert view.reason_code == "dates_out_of_sync"
    result = sync(db, db.order["case_no"], actor="合成管理員")
    assert result.status == "synced" and result.plan_version == 2
    assert db.order["contract_signing_date"] == date(2026, 12, 4)


def test_unconfirmed_missing_projection_allowed_only_for_atomic_alignment():
    from domains.client_finance.reconciliation import UnreceivedDepositConfirmation
    from subsystems.scheduling import availability_lock_release_workflow as release
    confirmation = UnreceivedDepositConfirmation("FAKE-655", 1, ("synthetic-deposit",), (), ())

    class NoProjection:
        def execute(self, sql, params):
            assert "client_deposit_settlement_projection" in sql

        def fetchone(self):
            return None

    kwargs = {"confirmation_loader": lambda connection, case: confirmation}
    with pytest.raises(ValueError, match="unreceived deposit not confirmed"):
        release._load_deposit_settlement_projection(NoProjection(), "FAKE-655", None, **kwargs)
    assert release._load_deposit_settlement_projection(
        NoProjection(), "FAKE-655", None, allow_unconfirmed_missing=True, **kwargs,
    ) == confirmation


@pytest.mark.parametrize("guard,reason_code", [
    ("wrong_staff", "lock_or_plan_inconsistent"),
    ("missing_confirmation", "confirmed_dates_mismatch"),
    ("missing_acceptance", "lock_or_plan_inconsistent"),
    ("inactive_lock", "lock_or_plan_inconsistent"),
])
def test_paid_alignment_never_bypasses_non_deposit_guards(monkeypatch, guard, reason_code):
    from subsystems.scheduling import availability_lock_acquisition_workflow as acquire
    from subsystems.scheduling import availability_lock_release_workflow as release

    db = Database(accepted=True)
    if guard == "missing_confirmation":
        db.confirmed = None
    if guard == "missing_acceptance":
        db.accepted = False
    lock_header = {**db.locks[0], "status": "released" if guard == "inactive_lock" else "active"}
    monkeypatch.setattr(release, "_load_lock_rows_for_update", lambda c, l: (
        lock_header, [{"id": 16, "segment_id": 11, "staff_id": 99 if guard == "wrong_staff" else 3,
                       "lock_date": date(2027, 1, 4), "active_marker": 1, "released_by": None,
                       "released_at": None}]))
    monkeypatch.setattr(release, "_load_deposit_settlement_projection",
                        lambda *a, **kw: {"allocated_net_amount_ntd": 2400})
    monkeypatch.setattr(acquire, "_occupancy_conflicts", lambda *a, **kw: [])
    monkeypatch.setattr(release, "_persist_released_lock_rows", lambda *a: pytest.fail("must not release"))
    monkeypatch.setattr(acquire, "_persist_acquired_lock", lambda *a, **kw: pytest.fail("must not acquire"))
    before = deepcopy((db.plans, db.segments, db.locks))
    result = sync(db, db.order["case_no"], actor="fixture")
    assert result.status == "manual_required" and not result.can_align
    assert result.reason_code == reason_code
    assert (db.plans, db.segments, db.locks) == before
    assert not db.events and not db.release_events


def _long_holiday_calendar(accepted=True):
    db = Database(accepted=accepted)
    start, end, holiday = date(2027,5,3), date(2027,6,23), date(2027,6,9)
    confirmed = tuple(day for i in range((end-start).days+1)
                      if (day := start+timedelta(days=i)).weekday() != 6 and day != holiday)
    assert len(confirmed) == 44
    db.order.update(start_date=start,end_date=end,service_days=44,
                    service_type="休周日",custom_rest_dates=None)
    db.plans[0].update(start_date=start,end_date=end)
    db.segments[0].update(assigned_start_date=start,assigned_end_date=end)
    db.confirmed = confirmed
    db.lock_days = confirmed if accepted else ()
    return db, confirmed


def test_already_aligned_44_day_holiday_calendar_is_unchanged_in_query_sync_and_preview():
    db, expected = _long_holiday_calendar()
    before = deepcopy((db.order,db.plans,db.segments,db.locks,db.lock_days))
    query = query_precontract_matching_plan(db,db.order["case_no"])
    assert query.status == "unchanged" and not query.can_align
    assert query.expected_service_dates == tuple(map(str,expected))
    result = sync(db,db.order["case_no"],actor="fixture")
    assert result.status == "unchanged" and not result.can_align
    projected = _load_precontract_plan(db,db.order["case_no"],db.order)
    assert tuple(day for _,day in projected["allocations"]) == expected
    assert (db.order,db.plans,db.segments,db.locks,db.lock_days) == before
    assert not db.events and not db.order_bounds_writes


@pytest.mark.parametrize("invalid", ["invalidated", "duplicate", "out_of_order", "wrong_type", "wrong_count", "changed_start"])
def test_invalid_confirmed_days_cannot_override_formula_or_authorize_accepted_plan(invalid):
    from infrastructure.mysql.contract_full_preview_repository import (
        _expected_service_dates, resolve_authoritative_precontract_service_dates,
    )
    db, confirmed = _long_holiday_calendar()
    if invalid == "invalidated":
        db.confirmation_invalidated = True
    elif invalid == "duplicate":
        db.confirmed = (*confirmed[:-1], confirmed[-2])
    elif invalid == "out_of_order":
        db.confirmed = (*confirmed[:-2], confirmed[-1], confirmed[-2])
    elif invalid == "wrong_type":
        db.confirmed = (*confirmed[:-1], str(confirmed[-1]))
    elif invalid == "wrong_count":
        db.confirmed = confirmed[:-1]
    else:
        db.order["start_date"] += timedelta(days=1)
    assert resolve_authoritative_precontract_service_dates(db,db.order) == _expected_service_dates(db.order)
    assert query_precontract_matching_plan(db,db.order["case_no"]).status == "manual_required"
    assert sync(db,db.order["case_no"],actor="fixture").status == "manual_required"
    with pytest.raises(FullContractPreviewError) as error:
        _load_precontract_plan(db,db.order["case_no"],db.order)
    assert error.value.code == "contract_preview_service_dates_stale"
    assert not db.events and not db.order_bounds_writes
