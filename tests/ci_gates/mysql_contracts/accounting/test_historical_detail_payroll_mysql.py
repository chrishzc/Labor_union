"""Historical payroll repair must preserve each posted fact, not freeze the whole case."""
from argparse import Namespace
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability
from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff
from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route
from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository
from infrastructure.mysql.open_staff_payable_refresh import refresh_open_staff_payables
from infrastructure.mysql.unsettled_accounting_adjustment import MySqlUnsettledAccountingAdjustment
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from subsystems.client_finance.pricing_configuration import PricingConflict

_CASE_PREFIX = "11599048"
_DUE = date(2026, 9, 15)
_BEFORE = 7200
_PER_STAFF = 4800
_CASE_SUBSIDY = 4 * 4 * 300
_ACTOR = "synthetic-detail-payroll"


@pytest.fixture(scope="module")
def historical_seed():
    # Reuse the existing synthetic adoption lineage and effective-schedule fixture.
    source = Path(__file__).resolve().parents[3] / (
        "domains/staff-payables/subsystems/staff-payables/integration/"
        "test_historical_payroll_reconciliation_decoupling_mysql.py"
    )
    return runpy.run_path(str(source))["_seed_historical_case"]


@pytest.fixture(scope="module")
def disposable_database():
    host = os.environ.get("DB_HOST")
    assert os.environ.get("APP_ENV") == "test"
    assert host in {"localhost", "127.0.0.1"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    name = f"lu_test_payroll_detail_{uuid4().hex[:12]}"
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    bootstrap(Namespace(**server, database=name, confirm_database=name))
    try:
        yield {**config, "database": name, "cursorclass": pymysql.cursors.DictCursor}
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")


@pytest.fixture()
def case_connection(disposable_database):
    # The scenarios each use a different generated case number in the disposable schema.
    with closing(pymysql.connect(**disposable_database)) as connection:
        yield connection


def _seed_case(connection, seed_historical_case, mode):
    modes = (
        "open", "refresh", "paid", "paid_refresh", "manual", "root", "payout_race", "reversed",
        "unfunded_first", "completed_backfill", "completed_backfill_paid", "legacy_work_date_pointer",
    )
    case_no = str(int(_CASE_PREFIX) * 10 + modes.index(mode))
    start = date(2026, 8, 3)
    with connection.cursor() as cursor:
        _, staff = seed_historical_case(
            cursor, case_no=case_no, client_name="Synthetic payroll adjustment",
            service_days=4, start_day=start, end_day=start + timedelta(days=3),
            staff_specs=(
                {"name": "Synthetic caregiver A", "identity_card": "F123456789", "with_bank_account": False,
                 "schedule_days": 2, "end_date": start + timedelta(days=1)},
                {"name": "Synthetic caregiver B", "identity_card": "F223456789", "with_bank_account": False,
                 "schedule_days": 2, "start_date": start + timedelta(days=2)},
            ),
        )
        a, b = staff
        if mode != "legacy_work_date_pointer":
            cursor.execute(
                "UPDATE case_staff_assignments a JOIN scheduling_aggregates s ON s.case_no=a.case_no "
                "SET a.generation_id=s.effective_generation_id WHERE a.case_no=%s", (case_no,),
            )
        cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (_DUE, case_no))
        rates = {"covered": 300, "excess": 300}
        cursor.execute(
            "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
            "VALUES(%s,1,%s,%s,'synthetic hourly policy',UTC_TIMESTAMP(6))",
            (case_no, json.dumps({"identity_name": "一般市民", "rule": "citizen", "subsidy_hours": 40,
                                  "daily_subsidy_hours": 4, "client": rates, "payroll": rates}), _ACTOR),
        )
        cursor.execute(
            "UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s",
            (cursor.lastrowid, case_no),
        )
        cursor.execute(
            "INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
            "VALUES(%s,1,'split',%s,%s)", (case_no, _ACTOR, f"{case_no}:split"),
        )
        identity = f"staff-obligation:assignment:{a['assignment_id']}"
        if mode in {"completed_backfill", "legacy_work_date_pointer"}:
            connection.commit()
            return case_no, identity, a, b
        if mode == "unfunded_first":
            cursor.execute(
                "INSERT INTO government_subsidy_amount_controls"
                "(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,2026,'manual',%s,6000)",
                (case_no, _CASE_SUBSIDY),
            )
            connection.commit()
            return case_no, identity, a, b
        cursor.execute(
            "INSERT INTO staff_obligation_events("
            "obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,"
            "resulting_payroll_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',"
            "0,%s,%s,%s,0,1,%s,%s,'older payroll')",
            (identity, a["assignment_id"], case_no, a["staff_id"], _BEFORE, _DUE,
             sha256(identity.encode()).hexdigest(), f"{case_no}:establish", _ACTOR),
        )
        cursor.execute(
            "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
            "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,%s,'open',%s,1)",
            (identity, a["assignment_id"], case_no, a["staff_id"], _BEFORE, _DUE, cursor.lastrowid),
        )
        cursor.executemany(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES(%s,%s,%s,%s)",
            ((identity, "client", 3600, _DUE), (identity, "subsidy", 3600, _DUE)),
        )
        if mode in {"paid", "paid_refresh", "completed_backfill_paid"}:
            _post_original_payout(cursor, identity, a["staff_id"], case_no)
        elif mode == "manual":
            cursor.execute(
                "INSERT INTO payroll_amount_controls "
                "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                "VALUES(%s,%s,'manual',%s,%s)", (identity, case_no, _BEFORE, _BEFORE),
            )
        elif mode == "root":
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers "
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES(%s,'synthetic close','root','{}','{\"amounts\":[]}',%s)",
                (case_no, f"{case_no}:root"),
            )
    connection.commit()
    return case_no, identity, a, b


def _post_original_payout(cursor, identity, staff_id, case_no):
    cursor.execute(
        "INSERT INTO staff_payout_events("
        "staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
        "reconciliation_reference,idempotency_key,actor,reason) "
        "VALUES(%s,NULL,'payout',%s,%s,%s,%s,%s,%s,'formal payout fixture')",
        (staff_id, _BEFORE, _DUE, sha256(identity.encode()).hexdigest(), f"{case_no}:wire", f"{case_no}:paid", _ACTOR),
    )
    payout = cursor.lastrowid
    cursor.execute(
        "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
        "allocation_ordinal) VALUES(%s,%s,%s,1)", (payout, identity, _BEFORE),
    )
    cursor.execute(
        "INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,"
        "net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id) "
        "VALUES(%s,%s,%s,%s,0,'completed',1,%s)", (identity, staff_id, _BEFORE, _BEFORE, payout),
    )
    cursor.execute("UPDATE staff_obligations SET payout_history_exists=1 WHERE obligation_identity=%s", (identity,))
    return payout


def _readback(config, case_no, original_identity):
    # Read committed rows on a new connection, not the writer's cached preview.
    with closing(pymysql.connect(**config)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT assignment_id,obligation_identity,amount_due_ntd,due_date,current_event_id,payroll_version,status "
            "FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay' AND status<>'cancelled' "
            "ORDER BY assignment_id", (case_no,),
        )
        obligations = {row["assignment_id"]: row for row in cursor.fetchall()}
        cursor.execute(
            "SELECT i.obligation_identity,i.funding_kind,i.amount_ntd,i.due_date "
            "FROM staff_obligation_installments i JOIN staff_obligations o "
            "ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s AND o.status<>'cancelled' "
            "ORDER BY i.obligation_identity,i.funding_kind", (case_no,),
        )
        installments = tuple(cursor.fetchall())
        cursor.execute(
            "SELECT l.*,e.amount_ntd,e.event_type,e.reconciliation_reference "
            "FROM staff_payout_obligation_links l JOIN staff_payout_events e ON e.id=l.payout_event_id "
            "WHERE l.obligation_identity=%s ORDER BY l.id", (original_identity,),
        )
        cash = tuple(cursor.fetchall())
        cursor.execute(
            "SELECT id,event_type,before_amount_ntd,after_amount_ntd FROM staff_obligation_events "
            "WHERE obligation_identity=%s ORDER BY id", (original_identity,),
        )
        events = tuple(cursor.fetchall())
    return obligations, installments, cash, events



def test_refresh_does_not_modify_manual_payable_or_its_installments(
    case_connection, disposable_database, historical_seed, monkeypatch,
):
    """Payroll §3.2: protected dates survive while the unprotected peer moves."""
    with monkeypatch.context() as scoped:
        scoped.setitem(globals(), "_CASE_PREFIX", "11599049")
        case_no, manual, a, b = _seed_case(case_connection, historical_seed, "manual")
    automatic = f"staff-obligation:assignment:{b['assignment_id']}"
    end = date(2026, 9, 30)
    target = date(2026, 10, 15)
    with case_connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO staff_obligation_events("
            "obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,"
            "resulting_payroll_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',"
            "0,%s,%s,%s,0,1,%s,%s,'synthetic automatic payable')",
            (automatic, b["assignment_id"], case_no, b["staff_id"], _BEFORE, _DUE,
             sha256(automatic.encode()).hexdigest(), f"{case_no}:establish-peer", _ACTOR),
        )
        cursor.execute(
            "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
            "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,%s,'open',%s,1)",
            (automatic, b["assignment_id"], case_no, b["staff_id"], _BEFORE, _DUE, cursor.lastrowid),
        )
        cursor.execute(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES(%s,'client',%s,%s)", (automatic, _BEFORE, _DUE),
        )
        cursor.execute(
            "SELECT amount_mode,settlement_base_ntd FROM payroll_amount_controls WHERE obligation_identity=%s",
            (manual,),
        )
        assert cursor.fetchone() == {"amount_mode": "manual", "settlement_base_ntd": None}
    case_connection.commit()
    before_roots, before_legs, before_cash, before_events = _readback(disposable_database, case_no, manual)

    with case_connection.cursor() as cursor:
        cursor.execute("SELECT * FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
        result = refresh_open_staff_payables(cursor, cursor.fetchone(), end, target, dry_run=False)
    case_connection.commit()

    roots, legs, cash, events = _readback(disposable_database, case_no, manual)
    assert roots[a["assignment_id"]] == before_roots[a["assignment_id"]]
    assert roots[b["assignment_id"]] == {**before_roots[b["assignment_id"]], "due_date": target}
    assert legs == tuple(
        leg if leg["obligation_identity"] == manual else {**leg, "due_date": target} for leg in before_legs
    )
    assert (cash, events) == (before_cash, before_events)
    assert result == (1, 1, 1, 0, 0)


@pytest.mark.parametrize("mode", ("open", "refresh", "paid", "paid_refresh", "manual"))
def test_historical_formal_schedule_updates_only_mutable_payables(
    case_connection, disposable_database, historical_seed, mode,
):
    case_no, original_identity, a, b = _seed_case(case_connection, historical_seed, mode)
    before = _readback(disposable_database, case_no, original_identity)
    assert set(before[0]) == {a["assignment_id"]}
    assert before[0][a["assignment_id"]]["amount_due_ntd"] == _BEFORE
    paid = mode in {"paid", "paid_refresh"}
    assert bool(before[2]) is paid

    adjustment = MySqlUnsettledAccountingAdjustment(case_connection)
    preview = adjustment.query(case_no)
    assert preview.status == "ready", preview
    assert preview.reason_code != "historical_payroll_source_requires_review", preview
    assert preview.preview_fingerprint, preview
    assert _readback(disposable_database, case_no, original_identity) == before
    by_staff = {row.staff_id: row for row in preview.payroll_rows}
    assert set(by_staff) == {a["staff_id"], b["staff_id"]}
    existing, missing = by_staff[a["staff_id"]], by_staff[b["staff_id"]]
    assert (missing.assignment_id, missing.service_days, missing.service_hours) == (b["assignment_id"], 2, 16)
    assert (missing.before_ntd, missing.after_ntd, missing.delta_ntd, missing.action) == (
        0, _PER_STAFF, _PER_STAFF, "create_missing",
    )
    assert (existing.assignment_id, existing.service_days, existing.service_hours) == (a["assignment_id"], 2, 16)
    assert (existing.before_ntd, existing.after_ntd, existing.delta_ntd) == (
        _BEFORE, _PER_STAFF, _PER_STAFF - _BEFORE,
    )
    protected = paid or mode == "manual"
    assert existing.action == ("protected" if protected else "adjust_unpaid")
    assert existing.paid_ntd == (_BEFORE if paid else 0)

    if mode in {"refresh", "paid_refresh"}:
        store = MySqlOpenAccountingRefreshRepository(case_connection)
        assert case_no in store.candidates(after=case_no[:-1], limit=100)
        result = store.refresh_case(case_no, actor=_ACTOR)
        assert result.recomputed_principal == 1, result
        assert result.settlement_blocked is paid, result
    else:
        adjustment.apply(case_no, preview.preview_fingerprint, "reconcile scheduled payroll", _ACTOR, case_no)

    obligations, installments, cash, events = _readback(disposable_database, case_no, original_identity)
    assert set(obligations) == {a["assignment_id"], b["assignment_id"]}
    assert obligations[a["assignment_id"]]["obligation_identity"] == original_identity
    assert obligations[a["assignment_id"]]["amount_due_ntd"] == (_BEFORE if protected else _PER_STAFF)
    assert obligations[b["assignment_id"]]["amount_due_ntd"] == _PER_STAFF
    assert cash == before[2]
    if protected:
        assert obligations[a["assignment_id"]] == before[0][a["assignment_id"]]
        assert tuple(row for row in installments if row["obligation_identity"] == original_identity) == before[1]
        assert events == before[3]
    # Four scheduled days × the daily four-hour subsidy limit × NT$300.
    assert sum(row["amount_ntd"] for row in installments if row["funding_kind"] == "subsidy") == _CASE_SUBSIDY
    for root in obligations.values():
        portions = tuple(row for row in installments if row["obligation_identity"] == root["obligation_identity"])
        assert portions, root
        assert sum(row["amount_ntd"] for row in portions) == root["amount_due_ntd"]
        assert all(row["due_date"] is not None for row in portions)

    after = _readback(disposable_database, case_no, original_identity)
    repeated = adjustment.query(case_no)
    assert repeated.status != "ready", repeated
    assert _readback(disposable_database, case_no, original_identity) == after


def test_historical_root_close_never_recalculates_or_builds_payroll(
    case_connection, disposable_database, historical_seed,
):
    case_no, original_identity, _, _ = _seed_case(case_connection, historical_seed, "root")
    before = _readback(disposable_database, case_no, original_identity)
    preview = MySqlUnsettledAccountingAdjustment(case_connection).query(case_no)
    assert preview.status != "ready" and preview.preview_fingerprint is None, preview
    repo = MySqlOpenAccountingRefreshRepository(case_connection)
    assert case_no not in repo.candidates(after="", limit=100)
    result = repo.refresh_case(case_no, actor=_ACTOR)
    assert not result.changed, result
    assert _readback(disposable_database, case_no, original_identity) == before


def test_payout_between_preview_and_apply_invalidates_the_unpaid_plan(
    case_connection, disposable_database, historical_seed,
):
    case_no, original_identity, a, _ = _seed_case(case_connection, historical_seed, "payout_race")
    adjustment = MySqlUnsettledAccountingAdjustment(case_connection)
    preview = adjustment.query(case_no)
    assert preview.status == "ready" and preview.preview_fingerprint, preview

    with closing(pymysql.connect(**disposable_database)) as writer, writer.cursor() as cursor:
        _post_original_payout(cursor, original_identity, a["staff_id"], case_no)
        writer.commit()
    paid = _readback(disposable_database, case_no, original_identity)
    assert len(paid[2]) == 1 and paid[2][0]["allocated_amount_ntd"] == _BEFORE
    with pytest.raises(PricingConflict, match="unsettled_adjustment_stale"):
        adjustment.apply(case_no, preview.preview_fingerprint, "stale unpaid plan", _ACTOR, case_no)
    assert _readback(disposable_database, case_no, original_identity) == paid

def test_fully_reversed_payout_preserves_original_obligation_and_unattributed_funding(
    case_connection, disposable_database, historical_seed,
):
    """Payroll §3.2: zero net after reversal is not an unposted obligation."""
    case_no, identity, a, b = _seed_case(case_connection, historical_seed, "reversed")
    with case_connection.cursor() as cursor:
        original = _post_original_payout(cursor, identity, a["staff_id"], case_no)
        cursor.execute(
            "INSERT INTO staff_payout_events("
            "staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,reversal_of_event_id,"
            "reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,'reversal',%s,%s,%s,%s,%s,%s,%s,'full reversal of synthetic payout')",
            (a["staff_id"], _BEFORE, _DUE + timedelta(days=1), sha256(identity.encode()).hexdigest(),
             original, f"{case_no}:reversal", f"{case_no}:reverse", _ACTOR),
        )
        reversal_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
            "allocation_ordinal) VALUES(%s,%s,%s,1)", (reversal_id, identity, _BEFORE),
        )
        cursor.execute(
            "UPDATE staff_payable_projections SET net_paid_ntd=0,balance_ntd=%s,status='payable',"
            "aggregate_version=2,current_event_id=%s WHERE obligation_identity=%s",
            (_BEFORE, reversal_id, identity),
        )
    case_connection.commit()
    before = _readback(disposable_database, case_no, identity)
    assert [row["event_type"] for row in before[2]] == ["payout", "reversal"]

    with closing(pymysql.connect(**disposable_database)) as independent, independent.cursor() as cursor:
        decision = classify_staff_obligation_mutability(cursor, case_no, lock=False)

    assert decision.decision(identity).paid_ntd == 0
    assert not decision.decision(identity).mutable
    assert len(decision.installments[identity]) == 2
    assert all(not part.decision.mutable for part in decision.installments[identity])
    assert decision.decision(f"staff-obligation:assignment:{b['assignment_id']}").mutable
    assert _readback(disposable_database, case_no, identity) == before

def test_formal_first_payroll_can_be_saved_without_guessing_split_source(
    case_connection, disposable_database, historical_seed,
):
    """Payroll §3.2: no prior payable and each caregiver is below the partial subsidy."""
    case_no, identity, a, b = _seed_case(case_connection, historical_seed, "unfunded_first")
    before = _readback(disposable_database, case_no, identity)
    assert before == ({}, (), (), ())
    assert query_case_subsidy_amount(case_connection, case_no).amount_ntd == 6000
    adjustment = MySqlUnsettledAccountingAdjustment(case_connection)
    preview = adjustment.query(case_no)
    assert preview.status == "ready", preview
    assert preview.reason_code == "payroll_funding_requires_review"
    assert preview.preview_fingerprint is not None
    assert {row.staff_id: (row.action, row.after_ntd) for row in preview.payroll_rows} == {
        a["staff_id"]: ("create_missing", _PER_STAFF),
        b["staff_id"]: ("create_missing", _PER_STAFF),
    }
    assert _readback(disposable_database, case_no, identity) == before

    adjustment.apply(case_no, preview.preview_fingerprint, "establish payroll only", _ACTOR, case_no)

    obligations, installments, cash, _ = _readback(disposable_database, case_no, identity)
    assert {key: value["amount_due_ntd"] for key, value in obligations.items()} == {
        a["assignment_id"]: _PER_STAFF, b["assignment_id"]: _PER_STAFF,
    }
    assert not installments and not cash
    with closing(pymysql.connect(**disposable_database)) as independent:
        handoff = query_subsidy_payable_handoff(independent, case_no)
    assert handoff.confirmed and handoff.scheme == "split" and not handoff.full_subsidy
    for obligation in obligations.values():
        export = _staff_payment_route(
            {"export_amount_ntd": obligation["amount_due_ntd"], "installment_funding": None}, handoff,
        )
        assert export["payout_status"] == "anomaly"
        assert export["funding_reason"]


@pytest.mark.parametrize("mode", ("completed_backfill", "completed_backfill_paid"))
def test_historical_completed_backfill_reads_formal_service_without_rewriting_existing_pay(
    case_connection, disposable_database, historical_seed, mode,
):
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll.historical_baseline_obligation_sync import (
        synchronize_missing_completed_payroll,
    )

    case_no, identity, a, b = _seed_case(case_connection, historical_seed, mode)
    before = _readback(disposable_database, case_no, identity)
    command = {
        "actor": ActorContext(_ACTOR), "key": IdempotencyKey(f"{case_no}:completed-backfill"),
        "correlation_id": CorrelationId(f"{case_no}:completed-backfill"), "record_durable_result": True,
    }
    result = synchronize_missing_completed_payroll(case_connection, case_no, **command)
    case_connection.commit()
    after = _readback(disposable_database, case_no, identity)
    if mode == "completed_backfill_paid":
        assert result.action == "skipped"
        assert result.reason == "payroll_backfill_original_obligation_conflict"
        assert after == before
    else:
        assert result.action == "created"
        assert result.created_assignment_ids == (a["assignment_id"], b["assignment_id"])
        assert [row["amount_due_ntd"] for row in after[0].values()] == [_PER_STAFF, _PER_STAFF]
        assert not after[1]
        assert synchronize_missing_completed_payroll(case_connection, case_no, **command) == result
        assert _readback(disposable_database, case_no, identity) == after


def test_historical_dates_only_pointer_uses_the_same_legacy_source_for_read_and_backfill(
    case_connection, disposable_database, historical_seed, monkeypatch,
):
    from infrastructure.mysql.case_staff_accounting_repository import (
        query_case_staff_accounting_availability,
    )
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll import historical_baseline_obligation_sync as sync

    case_no, identity, a, b = _seed_case(case_connection, historical_seed, "legacy_work_date_pointer")
    before = _readback(disposable_database, case_no, identity)
    with case_connection.cursor() as cursor:
        cursor.execute("SELECT effective_generation_id FROM scheduling_aggregates WHERE case_no=%s", (case_no,))
        assert cursor.fetchone()["effective_generation_id"] is not None

    sources = query_case_staff_accounting_availability(case_connection, case_no)
    assert {row.assignment_id for row in sources} == {a["assignment_id"], b["assignment_id"]}
    assert all(row.service_days is None for row in sources)

    legacy = []

    def observe_legacy(_connection, number, **kwargs):
        legacy.append(number)
        return {"action": "skipped", "reason": "historical_payroll_service_basis_missing"}

    def observe_legacy_preview(_repository, _cursor, order, *, lock):
        legacy.append(order["case_no"])
        return legacy_preview

    legacy_preview = object()
    monkeypatch.setattr(sync, "synchronize_historical_payroll", observe_legacy)
    monkeypatch.setattr(MySqlUnsettledAccountingAdjustment, "_historical_plan", observe_legacy_preview)
    with case_connection.cursor() as cursor:
        cursor.execute("SELECT * FROM orders WHERE case_no=%s", (case_no,))
        order = cursor.fetchone()
        assert MySqlUnsettledAccountingAdjustment(case_connection)._plan_for_order(
            cursor, order, lock=False,
        ) is legacy_preview
    result = sync.synchronize_missing_completed_payroll(
        case_connection, case_no, actor=ActorContext(_ACTOR),
        key=IdempotencyKey(f"{case_no}:dates-only"), correlation_id=CorrelationId(f"{case_no}:dates-only"),
    )
    assert legacy == [case_no, case_no]
    assert result.action == "skipped"
    assert _readback(disposable_database, case_no, identity) == before
