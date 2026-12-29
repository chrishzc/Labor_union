"""Spec 02A §3.2: ordinary release/cancellation preserve signing and interaction history."""

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
from subsystems.scheduling import availability_lock_release_workflow as release
from subsystems.scheduling import matching_communication_workflow as communication

_SHARED = runpy.run_path(str(Path(__file__).with_name("test_matching_lifecycle_guards_mysql.py")))
disposable_database = _SHARED["disposable_database"]
_seed = _SHARED["_seed"]
_insert_day = _SHARED["_insert_day"]
_ACTOR = "synthetic-ordinary-cancel"


@pytest.fixture
def configured_database(disposable_database, monkeypatch):
    monkeypatch.setattr(release, "get_connection", lambda: pymysql.connect(**disposable_database))
    monkeypatch.setattr(communication, "get_connection", lambda: pymysql.connect(**disposable_database))
    monkeypatch.setattr(release, "get_unreceived_deposit_confirmation",
                        lambda connection, case: MySqlClientReceiptReconciliationRepository(connection).query_unreceived_deposit(case))
    return disposable_database


def _seed_case(connection, *, accepted):
    with connection.cursor() as cursor:
        case, plan, segment, staff, lock = _seed(cursor, status="proposed", with_lock=accepted)
        if accepted:
            for offset in range(1, 5):
                _insert_day(cursor, lock, segment, staff, date(2027, 6, 28) + timedelta(days=offset))
            cursor.execute("UPDATE caregiver_matching_plans SET status='accepted' WHERE id=%s", (plan,))
        cursor.execute("SELECT communication_version FROM caregiver_matching_plans WHERE id=%s", (plan,))
        version = cursor.fetchone()["communication_version"]
    connection.commit()
    return case, plan, segment, staff, lock, version


def _insert_protection(cursor, case, plan, segment, protection):
    if protection == "commitment":
        cursor.execute(
            "INSERT INTO precontract_service_commitments(case_no,matching_plan_id,commitment_key,plan_snapshot_sha256,created_by) "
            "VALUES (%s,%s,%s,%s,%s)", (case, plan, uuid4().hex, "a"*64, _ACTOR),
        )
    elif protection in {"external_signing", "superseded_session"}:
        cursor.execute(
            "INSERT INTO contract_external_signing_sessions(external_signing_session_id,case_no,matching_plan_id,"
            "current_document_set_sha256,session_state,activated_by_actor) VALUES (%s,%s,%s,%s,%s,%s)",
            ("ces_"+uuid4().hex, case, plan, "a"*64,
             "superseded" if protection == "superseded_session" else "staff_reporting", _ACTOR),
        )
    else:
        cursor.execute("INSERT INTO media_assets(category,storage_key,mime_type,file_size,sha256) VALUES ('contract',%s,'application/pdf',1,%s)", (uuid4().hex, "a"*64))
        asset = cursor.lastrowid
        target = uuid4().hex
        cursor.execute(
            "INSERT INTO contract_document_versions(case_no,document_scope,document_role,matching_plan_id,matching_segment_id,"
            "document_target_key,media_asset_id,version_number,created_by,template_key,template_sha256,mapping_sha256,facts_snapshot_sha256)"
            " VALUES (%s,'staff_segment','template_generated',%s,%s,%s,%s,1,%s,'template',%s,%s,%s)",
            (case, plan, segment, target, asset, _ACTOR, "a"*64, "a"*64, "a"*64),
        )
        generated = cursor.lastrowid
        cursor.execute(
            "INSERT INTO contract_document_versions(case_no,document_scope,document_role,matching_plan_id,matching_segment_id,"
            "document_target_key,media_asset_id,version_number,created_by,source_document_version_id)"
            " VALUES (%s,'staff_segment','signed_return',%s,%s,%s,%s,2,%s,%s)",
            (case, plan, segment, target, asset, _ACTOR, generated),
        )
        cursor.execute(
            "INSERT INTO contract_signing_events(case_no,document_version_id,matching_plan_id,matching_segment_id,event_type,event_key,actor,payload)"
            " VALUES (%s,%s,%s,%s,'signed_received',%s,%s,JSON_OBJECT())",
            (case, cursor.lastrowid, plan, segment, uuid4().hex, _ACTOR),
        )


def _add_interaction(cursor, plan, segment, status, scope):
    cursor.execute(
        "INSERT INTO matching_line_interactions(token_hash,plan_id,segment_id,action_scope,recipient_line_user_id,interaction_status,expires_at_utc)"
        " VALUES (%s,%s,%s,%s,'synthetic-line',%s,'2030-01-01')",
        (uuid4().hex*2, plan, segment if scope == "caregiver_willingness" else None, scope, status),
    )
    return cursor.lastrowid


def _cancel(case, plan, version, key):
    return communication.cancel_matching_plan(case, plan, key, _ACTOR, "synthetic cancellation", version)


def _release(case, plan, lock, preview, key):
    return release.release_caregiver_availability_lock(
        case, plan, lock, key, _ACTOR, "synthetic release",
        expected_preview_fingerprint=preview["preview_fingerprint"],
    )


@pytest.mark.parametrize("protection", ["signed_received", "external_signing", "commitment"])
@pytest.mark.parametrize("accepted", [False, True])
def test_actual_signing_or_commitment_blocks_ordinary_mutations(configured_database, protection, accepted):
    with closing(pymysql.connect(**configured_database)) as connection:
        case, plan, segment, _, lock, version = _seed_case(connection, accepted=accepted)
        initial = release.preview_caregiver_availability_lock_release(case, plan, lock) if accepted else None
        if initial:
            assert initial["apply_allowed"]
        with connection.cursor() as cursor:
            _insert_protection(cursor, case, plan, segment, protection)
            _add_interaction(cursor, plan, segment, "active", "customer_decision")
        connection.commit()
        if accepted:
            preview = release.preview_caregiver_availability_lock_release(case, plan, lock)
            assert not preview["apply_allowed"]
            assert "recommendation_signing_or_commitment_locked" in preview["blockers"]
            with pytest.raises(ValueError, match="recommendation_signing_or_commitment_locked"):
                _release(case, plan, lock, initial, uuid4().hex)
        with pytest.raises(ValueError, match="recommendation_signing_or_commitment_locked"):
            _cancel(case, plan, version, uuid4().hex)
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
            assert cursor.fetchone() == {"status": "accepted" if accepted else "proposed", "is_active": 1}
            cursor.execute("SELECT COUNT(*) AS active_count FROM matching_line_interactions WHERE plan_id=%s AND interaction_status='active'", (plan,))
            assert cursor.fetchone()["active_count"] == 1
            cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_matching_plan_events WHERE plan_id=%s AND event_type='plan_cancelled'", (plan,))
            assert cursor.fetchone()["event_count"] == 0
            if accepted:
                cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
                assert cursor.fetchone() == {"status": "active", "is_active": 1}
                cursor.execute("SELECT COUNT(*) AS active_count FROM caregiver_availability_lock_days WHERE lock_id=%s AND active_marker=1", (lock,))
                assert cursor.fetchone()["active_count"] == 5


@pytest.mark.parametrize("accepted", [False, True])
def test_unsigned_ordinary_cancel_retires_only_active_cards_and_replays(configured_database, accepted):
    with closing(pymysql.connect(**configured_database)) as connection:
        case, plan, segment, _, lock, version = _seed_case(connection, accepted=accepted)
        _, other_plan, other_segment, *_ = _seed_case(connection, accepted=False)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET contract_signing_date='2027-06-20' WHERE case_no=%s", (case,))
            _insert_protection(cursor, case, plan, segment, "superseded_session")
            expected = {
                _add_interaction(cursor, plan, segment, "active", "customer_decision"): "revoked",
                _add_interaction(cursor, plan, segment, "active", "caregiver_willingness"): "revoked",
                _add_interaction(cursor, plan, segment, "consumed", "customer_decision"): "consumed",
                _add_interaction(cursor, plan, segment, "expired", "caregiver_willingness"): "expired",
                _add_interaction(cursor, other_plan, other_segment, "active", "customer_decision"): "active",
            }
        connection.commit()
        if accepted:
            preview = release.preview_caregiver_availability_lock_release(case, plan, lock)
            assert preview["apply_allowed"]
            release_key = uuid4().hex
            assert _release(case, plan, lock, preview, release_key)["result"] == "created"
            assert _release(case, plan, lock, preview, release_key)["result"] == "existing"
        cancel_key = uuid4().hex
        first = _cancel(case, plan, version, cancel_key)
        assert first["status"] == "cancelled"
        assert _cancel(case, plan, version, cancel_key) == {"status": "idempotent_replay", "event_id": first["event_id"]}
        with pytest.raises(ValueError, match="active matching plan not found"):
            communication.get_active_matching_plan_state(case)
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
            assert cursor.fetchone() == {"status": "cancelled", "is_active": None}
            cursor.execute("SELECT id,interaction_status FROM matching_line_interactions WHERE plan_id IN (%s,%s)", (plan, other_plan))
            assert {row["id"]: row["interaction_status"] for row in cursor.fetchall()} == expected
            cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_matching_plan_events WHERE plan_id=%s AND event_type='plan_cancelled'", (plan,))
            assert cursor.fetchone()["event_count"] == 1
            if accepted:
                cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_availability_lock_events WHERE lock_id=%s AND event_type='lock_released'", (lock,))
                assert cursor.fetchone()["event_count"] == 1
                cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
                assert cursor.fetchone() == {"status": "released", "is_active": None}
                cursor.execute("SELECT COUNT(*) AS active_count FROM caregiver_availability_lock_days WHERE lock_id=%s AND active_marker=1", (lock,))
                assert cursor.fetchone()["active_count"] == 0


def _seed_late_deposit(cursor, case, *, allocated, projected):
    identity = case + ":deposit"
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES (%s,1)", (case,))
    cursor.execute(
        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason)"
        " VALUES (%s,%s,'deposit','receivable_from_client','established',0,1000,'2027-06-27',%s,0,%s,%s,'synthetic fixture')",
        (identity, case, uuid4().hex, uuid4().hex, _ACTOR),
    )
    cursor.execute(
        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,"
        "status,current_event_id,projection_version) VALUES (%s,%s,'deposit','receivable_from_client',%s,'2027-06-27',%s,%s,1)",
        (identity, case, 1000-allocated, "settled" if allocated == 1000 else "open", cursor.lastrowid),
    )
    ledger = None
    if allocated:
        cursor.execute(
            "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason)"
            " VALUES (%s,'receipt',%s,'2027-06-27',%s,%s,%s,'synthetic fixture')",
            (case, allocated, uuid4().hex, uuid4().hex, _ACTOR),
        )
        ledger = cursor.lastrowid
        cursor.execute(
            "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal)"
            " VALUES (%s,%s,%s,1)", (ledger, identity, allocated),
        )
    if projected:
        cursor.execute(
            "INSERT INTO client_deposit_settlement_projection(case_no,deposit_obligation_identity,settlement_state,"
            "contracted_amount_ntd,allocated_net_amount_ntd,settlement_identity,source_fingerprint,projection_version,latest_ledger_entry_id)"
            " VALUES (%s,%s,%s,1000,%s,%s,%s,1,%s)",
            (case, identity, "settled" if allocated == 1000 else "unsettled", allocated,
             "a"*64 if allocated == 1000 else None, "b"*64, ledger),
        )


@pytest.mark.parametrize(("allocated", "projected", "blocker"), [
    (1000, True, "deposit_not_zero"),
    (300, True, "deposit_not_zero"),
    (1000, False, "deposit_receipt_unconfirmed"),
    (0, True, None),
])
def test_real_finance_arriving_between_release_and_cancel_is_rechecked(configured_database, allocated, projected, blocker):
    with closing(pymysql.connect(**configured_database)) as connection:
        case, plan, segment, _, lock, version = _seed_case(connection, accepted=True)
        preview = release.preview_caregiver_availability_lock_release(case, plan, lock)
        assert preview["apply_allowed"]
        assert _release(case, plan, lock, preview, uuid4().hex)["result"] == "created"
        with connection.cursor() as cursor:
            card = _add_interaction(cursor, plan, segment, "active", "customer_decision")
            _seed_late_deposit(cursor, case, allocated=allocated, projected=projected)
        connection.commit()
        key = uuid4().hex
        if blocker:
            with pytest.raises(ValueError, match=blocker):
                _cancel(case, plan, version, key)
        else:
            assert _cancel(case, plan, version, key)["status"] == "cancelled"
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
            assert cursor.fetchone() == {"status": "proposed" if blocker else "cancelled", "is_active": 1 if blocker else None}
            cursor.execute("SELECT interaction_status FROM matching_line_interactions WHERE id=%s", (card,))
            assert cursor.fetchone()["interaction_status"] == ("active" if blocker else "revoked")
            cursor.execute("SELECT SUM(amount_ntd) AS total FROM client_ledger_entries WHERE case_no=%s", (case,))
            assert (cursor.fetchone()["total"] or 0) == allocated
            cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_matching_plan_events WHERE plan_id=%s AND event_type='plan_cancelled'", (plan,))
            assert cursor.fetchone()["event_count"] == (0 if blocker else 1)


def _acquire_sparse_confirmed_lock(connection, *, outside_old_header=True):
    """Use the real acquisition snapshot/date binding and lock-event writer."""
    from subsystems.scheduling import availability_lock_acquisition_workflow as acquisition

    case, plan, segment, staff, _, version = _seed_case(connection, accepted=False)
    confirmed = (date(2027, 6, 28), date(2027, 6, 30), date(2027, 7, 3) if outside_old_header else date(2027, 7, 2))
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET service_days=3,end_date=%s WHERE case_no=%s", (confirmed[-1], case))
        cursor.execute(
            "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
            "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id)"
            " VALUES (%s,1,1,0,3,%s,1,%s)", (case, "a"*64, _ACTOR),
        )
        confirmed_version = cursor.lastrowid
        cursor.executemany(
            "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES (%s,%s,%s)",
            [(confirmed_version, i, day) for i, day in enumerate(confirmed, 1)],
        )
        order, plan_row, segments = acquisition._lock_snapshot(cursor, case, plan)
        snapshot = acquisition._canonical_snapshot(case, plan, order, plan_row, segments)
        bound = acquisition._with_current_confirmed_service_dates(cursor, case, snapshot, for_update=True)
        assert snapshot["case_end_date"] == "2027-07-02"
        assert bound["case_end_date"] == confirmed[-1].isoformat()
        assert [row["lock_date"] for row in bound["lock_rows"]] == [d.isoformat() for d in confirmed]
        receipt = acquisition._persist_acquired_lock(
            cursor, dict(case_no=case, plan_id=plan, event_key=uuid4().hex, actor=_ACTOR), bound,
        )
    connection.commit()
    return case, plan, segment, staff, receipt["lock_id"], version, bound


@pytest.mark.parametrize("tamper", [False, True])
def test_sparse_acquired_workdays_bound_to_original_receipt(configured_database, tamper):
    with closing(pymysql.connect(**configured_database)) as connection:
        case, plan, segment, staff, lock, _, bound = _acquire_sparse_confirmed_lock(connection)
        with connection.cursor() as cursor:
            # A subsequent planned date update must not change the existing
            # original acquisition evidence used when releasing this lock.
            cursor.execute("UPDATE confirmed_service_date_versions SET is_current=NULL,invalidated_at_utc=UTC_TIMESTAMP() WHERE case_no=%s", (case,))
            cursor.execute("UPDATE orders SET service_days=4,end_date='2027-07-05' WHERE case_no=%s", (case,))
            if tamper:
                _insert_day(cursor, lock, segment, staff, "2027-07-01")
        connection.commit()
        if tamper:
            with pytest.raises(ValueError, match="acquired lock rows must match"):
                release.preview_caregiver_availability_lock_release(case, plan, lock)
            with pytest.raises(ValueError, match="acquired lock rows must match"):
                release.release_caregiver_availability_lock(case, plan, lock, uuid4().hex, _ACTOR, "tamper")
        else:
            preview = release.preview_caregiver_availability_lock_release(case, plan, lock)
            assert preview["apply_allowed"] and preview["service_day_count"] == 3
            key = uuid4().hex
            receipt = _release(case, plan, lock, preview, key)
            assert receipt["lock_rows"] == bound["lock_rows"]
            # A lost response can safely replay the same successful release
            # even when a new deposit arrives before the caller resumes.
            with connection.cursor() as cursor:
                _seed_late_deposit(cursor, case, allocated=1000, projected=True)
            connection.commit()
            replay = _release(case, plan, lock, preview, key)
            assert replay["result"] == "existing"
            assert replay["lock_rows"] == receipt["lock_rows"]
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
            assert cursor.fetchone() == ({"status": "active", "is_active": 1} if tamper else {"status": "released", "is_active": None})
            cursor.execute("SELECT COUNT(*) AS active_count FROM caregiver_availability_lock_days WHERE lock_id=%s AND active_marker=1", (lock,))
            assert cursor.fetchone()["active_count"] == (4 if tamper else 0)
            cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_availability_lock_events WHERE lock_id=%s AND event_type='lock_released'", (lock,))
            assert cursor.fetchone()["event_count"] == (0 if tamper else 1)


def test_sparse_acquired_paid_case_reports_deposit_blocker_without_releasing(configured_database):
    with closing(pymysql.connect(**configured_database)) as connection:
        case, plan, _, _, lock, _, _ = _acquire_sparse_confirmed_lock(connection)
        with connection.cursor() as cursor:
            _seed_late_deposit(cursor, case, allocated=1000, projected=True)
        connection.commit()
        preview = release.preview_caregiver_availability_lock_release(case, plan, lock)
        assert not preview["apply_allowed"]
        assert preview["blockers"] == ["deposit_not_zero"] and preview["service_day_count"] == 3
        with pytest.raises(ValueError, match="existing deposit net amount must be zero"):
            _release(case, plan, lock, preview, uuid4().hex)
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
            assert cursor.fetchone() == {"status": "active", "is_active": 1}
            cursor.execute("SELECT COUNT(*) AS active_count FROM caregiver_availability_lock_days WHERE lock_id=%s AND active_marker=1", (lock,))
            assert cursor.fetchone()["active_count"] == 3


def _rematch_finance_snapshot(cursor, case):
    result = []
    for table in ("client_finance_accounts", "client_obligations", "client_obligation_events",
                  "client_ledger_entries", "client_deposit_settlement_projection"):
        cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s", (case,))
        result.append(tuple(cursor.fetchall()))
    cursor.execute(
        "SELECT a.* FROM client_ledger_obligation_allocations a JOIN client_ledger_entries e "
        "ON e.id=a.ledger_entry_id WHERE e.case_no=%s", (case,),
    )
    return (*result, tuple(cursor.fetchall()))


@pytest.mark.parametrize("mode", ["original_sparse", "tampered_within_header", "missing_acquired_receipt", "legacy_full"])
def test_paid_waiting_rematch_validates_original_acquired_workdays(configured_database, monkeypatch, mode):
    from api.routes import service_before_replacement as routes
    from infrastructure.mysql.service_before_rematch_scheduling import ServiceBeforeRematchSchedulingConflict
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.orders.service_before_rematch import RematchApply

    with closing(pymysql.connect(**configured_database)) as connection:
        if mode == "legacy_full":
            case, plan, segment, staff, lock, _ = _seed_case(connection, accepted=True)
            expected_active = 5
        elif mode == "missing_acquired_receipt":
            # A sparse legacy lock has no persisted original day evidence.
            case, plan, segment, staff, lock, _ = _seed_case(connection, accepted=False)
            with connection.cursor() as cursor:
                lock = _SHARED["_insert_lock"](cursor, plan)
                _insert_day(cursor, lock, segment, staff, "2027-06-28")
                _insert_day(cursor, lock, segment, staff, "2027-06-30")
                cursor.execute("UPDATE caregiver_matching_plans SET status='accepted' WHERE id=%s", (plan,))
            connection.commit()
            expected_active = 2
        else:
            case, plan, segment, staff, lock, _, bound = _acquire_sparse_confirmed_lock(
                connection, outside_old_header=mode == "original_sparse",
            )
            expected_active = len(bound["lock_rows"])
            if mode == "tampered_within_header":
                with connection.cursor() as cursor:
                    _insert_day(cursor, lock, segment, staff, "2027-07-01")
                connection.commit()
                expected_active += 1
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter) VALUES (%s,0,0)", (case,))
            _seed_late_deposit(cursor, case, allocated=1000, projected=True)
            card = _add_interaction(cursor, plan, segment, "active", "customer_decision")
            finance_before = _rematch_finance_snapshot(cursor, case)
        connection.commit()

    # The real rematch application owns this paid-waiting lane.
    monkeypatch.setattr(routes, "get_connection", lambda: pymysql.connect(**configured_database))
    with closing(routes._rematch_application()) as entry:
        workflow, _ = next(entry)
        if mode in {"original_sparse", "legacy_full"}:
            preview = workflow.preview(case, require_unsigned=True)
            key = "rematch:" + case.lower()
            command = RematchApply(
                case, preview.order_version, preview.fingerprint(), IdempotencyKey(key),
                ActorContext(_ACTOR, ("scheduling.replace",)), CorrelationId(key), require_unsigned=True,
            )
            receipt, replayed = workflow.apply(command)
            assert not replayed and workflow.apply(command) == (receipt, True)
        else:
            with pytest.raises(ServiceBeforeRematchSchedulingConflict, match="service_before_rematch_waiting_lock_day_drift"):
                workflow.preview(case, require_unsigned=True)

    with closing(pymysql.connect(**configured_database)) as readback, readback.cursor() as cursor:
        success = mode in {"original_sparse", "legacy_full"}
        cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (lock,))
        assert cursor.fetchone() == ({"status": "released", "is_active": None} if success else {"status": "active", "is_active": 1})
        cursor.execute("SELECT COUNT(*) AS active_count FROM caregiver_availability_lock_days WHERE lock_id=%s AND active_marker=1", (lock,))
        assert cursor.fetchone()["active_count"] == (0 if success else expected_active)
        cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s", (plan,))
        assert cursor.fetchone() == ({"status": "superseded", "is_active": None} if success else {"status": "accepted", "is_active": 1})
        cursor.execute("SELECT interaction_status FROM matching_line_interactions WHERE id=%s", (card,))
        assert cursor.fetchone()["interaction_status"] == ("revoked" if success else "active")
        assert _rematch_finance_snapshot(cursor, case) == finance_before
        cursor.execute("SELECT COUNT(*) AS event_count FROM caregiver_availability_lock_events WHERE lock_id=%s AND event_type='lock_released'", (lock,))
        assert cursor.fetchone()["event_count"] == int(success)
        cursor.execute("SELECT COUNT(*) AS event_count FROM order_lifecycle_state_events WHERE case_no=%s AND trigger_event='service_before_rematch_started'", (case,))
        assert cursor.fetchone()["event_count"] == int(success)
