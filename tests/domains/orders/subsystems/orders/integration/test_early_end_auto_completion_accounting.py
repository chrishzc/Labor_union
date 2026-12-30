"""Early service end: completion preserves settled facts and reconciles open detail."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
from infrastructure.mysql import (
    accounting_freeze, automatic_client_accounting, client_difference_repository,
    client_payments_query_repository, full_subsidy_client_cash,
    order_auto_completion_repository, payroll_rebuild_repository,
    pricing_configuration_repository, split_shortening_coverage_sql,
    unsettled_accounting_adjustment,
)
from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
from subsystems.payroll.rebuild_workflow import CompletedPayrollBackfillResult


@pytest.mark.parametrize(
    "scheme, shortened, frozen, root_closed, manual, unsupported, overage, expected",
    [
        (None, True, True, False, False, False, False, True),
        ("advance", True, True, False, False, False, False, True),
        ("direct", True, True, False, False, False, False, True),
        ("advance", False, True, False, False, False, False, False),
        ("advance", False, True, False, False, False, True, True),
        ("advance", True, True, True, False, False, False, False),
        ("advance", True, True, False, True, False, False, False),
        ("advance", True, True, False, False, True, False, False),
        ("split", True, True, False, False, False, False, False),
    ],
)
def test_intervened_completion_early_end_refund_uses_only_safe_canonical_path(
    monkeypatch, scheme, shortened, frozen, root_closed, manual, unsupported, overage, expected,
):
    case_no = "SYNTHETIC"
    cursor = Mock()
    cursor.fetchone.return_value = {"scheme": scheme} if scheme else None
    monkeypatch.setattr(accounting_freeze, "has_root_accounting_marker", lambda *a, **k: root_closed)
    monkeypatch.setattr(accounting_freeze, "has_client_manual_override", lambda *a, **k: manual)
    monkeypatch.setattr(accounting_freeze, "is_subsidy_plan_accounting_frozen", lambda *a, **k: frozen)
    monkeypatch.setattr(split_shortening_coverage_sql, "load_current_split_shortening_refund_basis", lambda *a: None)
    monkeypatch.setattr(split_shortening_coverage_sql, "load_current_early_end_split_refund_basis",
                        lambda *a, **k: (False, None))
    # A safe shortening need not be identical to the old estimate. Use only
    # canonical, already-projected obligations for the actual reconciliation.
    monkeypatch.setattr(automatic_client_accounting, "select_order", lambda *a, **k: {"status": "訂單完成"})
    monkeypatch.setattr(automatic_client_accounting, "completed_service_shortening",
                        lambda *a: shortened, raising=False)
    monkeypatch.setattr(client_payments_query_repository, "query_case_payment_terms",
                        lambda *a: ClientCasePaymentTerms(full_subsidy_eligibility=False))
    cash = FullSubsidyClientCash(0, 15000, 0, 0, False, unsupported)
    monkeypatch.setattr(full_subsidy_client_cash, "load_full_subsidy_client_cash", lambda *a: {case_no: cash})
    monkeypatch.setattr(client_difference_repository, "_stage_snapshot", lambda *a: ({"stage": 18000}, set()))
    monkeypatch.setattr(client_difference_repository, "query_completed_refund_payable",
                        lambda *a, **k: client_difference_repository.CompletedRefundPayable(12000 if overage else 18000))
    reconcile = Mock()
    monkeypatch.setattr(client_difference_repository, "reconcile_refund_at_service_completion", reconcile)
    automatic_client_accounting.synchronize_client_refund_at_completion(
        cursor, case_no, key="completion", actor="synthetic", reason="shortened", accounting_intervened=True,
    )
    if expected:
        reconcile.assert_called_once_with(
            cursor, case_no, key="completion", actor="synthetic", reason="shortened",
            force_zero_client_payable=False,
        )
    else:
        reconcile.assert_not_called()


@pytest.mark.parametrize("root_closed", [False, True])
def test_shortened_completion_reuses_only_checked_unpaid_adjustment(monkeypatch, root_closed):
    cursor = Mock()
    cursor.__enter__ = Mock(return_value=cursor)
    cursor.__exit__ = Mock(return_value=False)
    connection = Mock()
    connection.cursor.return_value = cursor
    monkeypatch.setattr(accounting_freeze, "has_root_accounting_marker", lambda *a, **k: root_closed)
    monkeypatch.setattr(order_auto_completion_repository, "_is_accounting_intervened", lambda *a: True)
    monkeypatch.setattr(automatic_client_accounting, "completed_service_shortening", lambda *a: True, raising=False)
    refresh = Mock(return_value=True)
    monkeypatch.setattr(unsettled_accounting_adjustment, "MySqlUnsettledAccountingAdjustment",
                        lambda *a: SimpleNamespace(refresh_in_transaction=refresh))
    fill = Mock(return_value=CompletedPayrollBackfillResult("unchanged"))
    monkeypatch.setattr(payroll_rebuild_repository, "fill_completed_payroll_gaps", fill)
    broad_rebuild = Mock()
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository", broad_rebuild)
    refund = Mock()
    subsidy = Mock()
    monkeypatch.setattr(automatic_client_accounting, "synchronize_client_refund_at_completion", refund)
    monkeypatch.setattr(automatic_client_accounting, "synchronize_terminal_subsidy_outcomes", subsidy)
    request = SimpleNamespace(
        case_no="SYNTHETIC", actor=SimpleNamespace(actor_id="synthetic"),
        idempotency_key=SimpleNamespace(value="completion"), correlation_id="correlation", reason="shortened",
    )
    order_auto_completion_repository.MySqlOrderAutoCompletionRepository(connection).synchronize_completion_accounting(request, 77)
    broad_rebuild.assert_not_called()
    if root_closed:
        refresh.assert_not_called()
        fill.assert_not_called()
        refund.assert_not_called()
        subsidy.assert_not_called()
    else:
        refresh.assert_called_once_with(
            cursor, request.case_no, actor=request.actor.actor_id, refresh_client=False,
            payroll_only=True, staff_review_reasons=[],
        )
        fill.assert_called_once()
        refund.assert_called_once()
        subsidy.assert_called_once()
        assert subsidy.call_args.kwargs["defer_unestablished_full_subsidy_split"] is True


@pytest.mark.parametrize("actual, planned, receipt, expected", [
    (date(2026, 8, 10), date(2026, 8, 20), None, True),
    (date(2026, 8, 10), date(2026, 8, 10), object(), True),
    (date(2026, 8, 10), date(2026, 8, 10), None, False),
])
def test_completed_shortening_uses_actual_or_formal_receipt(monkeypatch, actual, planned, receipt, expected):
    monkeypatch.setattr(automatic_client_accounting, "select_order", lambda *a, **k: {
        "case_no": "SYNTHETIC", "status": "訂單完成", "actual_end_date": actual, "end_date": planned,
    })
    monkeypatch.setattr(pricing_configuration_repository, "find_service_shortening_pricing_basis",
                        lambda *a, **k: receipt)
    assert automatic_client_accounting.completed_service_shortening(Mock(), "SYNTHETIC") is expected


@pytest.mark.parametrize("scheme, protection, missing_payable, shortened, paid, prior_refunded, expected_refund", [
    (None, None, False, True, 10000, 0, 4000),
    ("advance", None, False, True, 10000, 0, 4000),
    (None, None, True, True, 10000, 0, 4000),
    ("advance", None, True, True, 10000, 0, 4000),
    (None, None, True, True, 10000, 1000, 3000),
    (None, None, True, False, 10000, 0, 0),
    (None, None, True, True, 6000, 0, 0),
    (None, "root", True, True, 10000, 0, 0),
    ("advance", "manual", True, True, 10000, 0, 0),
    ("advance", "unsupported", True, True, 10000, 0, 0),
])
def test_early_completion_refund_persists_once_and_keeps_cash(
    monkeypatch, scheme, protection, missing_payable, shortened, paid, prior_refunded, expected_refund,
):
    """Run the real guarded refund writer on an isolated SQL ledger, not a mocked refund call."""
    from pathlib import Path
    import runpy

    from infrastructure.mysql import client_receipt_reconciliation_repository

    fixture = Path(__file__).resolve().parents[5] / "test_early_end_reconciliation_and_split_guards.py"
    helpers = runpy.run_path(str(fixture))
    db = helpers["_create_sqlite_db"]()
    # Translate only the small MySQL JSON/GREATEST dialect gap for this SQL fixture.
    db.create_function("GREATEST", -1, max)
    db.create_function("JSON_UNQUOTE", 1, lambda value: value)
    db.execute("ALTER TABLE client_receipt_overage_dispositions ADD COLUMN case_no TEXT")
    db.execute("CREATE TABLE client_over_refund_recoveries(case_no TEXT)")
    case_no = "SYNTHETIC-END"
    try:
        db.execute("INSERT INTO clients(id,case_no,identity_status) VALUES (1,?,?)",
                   (case_no, "非市民" if scheme is None else "補助市民"))
        db.execute(
            "INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,service_days,service_hours_per_day) "
            "VALUES(?,1, '訂單完成','2026-11-01','2026-11-10',?,10,8)",
            (case_no, "2026-11-20" if shortened else "2026-11-10"),
        )
        db.execute("INSERT INTO client_finance_accounts VALUES (?,?)", (case_no, 1))
        if scheme is not None:
            db.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme) VALUES(?,1,?)",
                       (case_no, scheme))
        deposit = helpers["_seed_stage"](db, case_no, "deposit", 6000, 6000)
        helpers["_seed_stage"](db, case_no, "first", 6000, paid,
                               amount_mode="manual" if protection == "manual" else None)
        if prior_refunded:
            refund_id = "client-correction:prior-refund"
            event = db.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,source_obligation_identity,"
                "expected_account_version,idempotency_key,actor,reason) "
                "VALUES(?,?,'refund','payable_to_client','established',0,?,'2026-11-15',?,?,0,?,'synthetic','posted')",
                (refund_id, case_no, prior_refunded, refund_id, deposit, refund_id),
            )
            db.execute(
                "INSERT INTO client_obligations VALUES(?,?,'refund','payable_to_client',?,0,'2026-11-15','settled',?,1)",
                (refund_id, case_no, deposit, event.lastrowid),
            )
            ledger = db.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd) VALUES(?,'refund',?)",
                (case_no, prior_refunded),
            )
            db.execute(
                "INSERT INTO client_ledger_obligation_allocations(obligation_identity,ledger_entry_id,amount_ntd) VALUES(?,?,?)",
                (refund_id, ledger.lastrowid, prior_refunded),
            )
        if protection == "root":
            db.execute("INSERT INTO finance_case_accounting_markers VALUES (?)", (case_no,))
        if protection == "unsupported":
            db.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd) VALUES (?,'fee',1)", (case_no,))
        db.commit()

        # Pricing and recipient metadata have their own contract tests. The
        # actual account guards, history query, refund principal write, ledger
        # and outbox/version changes are exercised here.
        monkeypatch.setattr(client_payments_query_repository, "query_case_payment_terms",
                            lambda *a: ClientCasePaymentTerms(full_subsidy_eligibility=False))
        monkeypatch.setattr(client_difference_repository, "query_completed_refund_payable",
                            lambda *a, **k: None if missing_payable else client_difference_repository.CompletedRefundPayable(12000))
        monkeypatch.setattr(pricing_configuration_repository, "find_service_shortening_pricing_basis",
                            lambda *a, **k: None)
        monkeypatch.setattr(accounting_freeze, "is_subsidy_plan_accounting_frozen", lambda *a, **k: True)
        monkeypatch.setattr(split_shortening_coverage_sql, "load_current_early_end_split_refund_basis",
                            lambda *a, **k: (False, None))
        monkeypatch.setattr(client_receipt_reconciliation_repository, "_insert_refund_recipient_snapshot",
                            lambda *a, **k: None)
        adapter = helpers["_SqliteAdapter"](db)

        def snapshot(table):
            return tuple(tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())

        cash_before = snapshot("client_ledger_entries")
        allocation_before = snapshot("client_ledger_obligation_allocations")
        original_obligations = snapshot("client_obligations")
        original_controls = snapshot("client_finance_amount_controls")
        original_scheme = snapshot("finance_case_subsidy_plan_events")

        def complete(key):
            with adapter.cursor() as cursor:
                automatic_client_accounting.synchronize_client_refund_at_completion(
                    cursor, case_no, key=key, actor="synthetic", reason="shortened",
                    accounting_intervened=True,
                )
            db.commit()

        complete("completion")
        refunds = db.execute(
            "SELECT amount_due_ntd,status FROM client_obligations WHERE case_no=? AND obligation_type='refund' AND status='open'",
            (case_no,),
        ).fetchall()
        if expected_refund:
            assert [tuple(row) for row in refunds] == [(expected_refund, "open")]
            assert db.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=?", (case_no,)).fetchone()[0] == 2
        else:
            assert not refunds
            assert snapshot("client_obligations") == original_obligations
        assert snapshot("client_ledger_entries") == cash_before
        assert snapshot("client_ledger_obligation_allocations") == allocation_before
        assert snapshot("client_finance_amount_controls") == original_controls
        assert all(row in snapshot("client_obligations") for row in original_obligations)
        assert snapshot("finance_case_subsidy_plan_events") == original_scheme
        persisted = tuple(snapshot(table) for table in ("client_obligations", "client_obligation_events",
                                                        "client_finance_accounts", "client_finance_outbox"))
        complete("completion")
        complete("different-replay-key")
        assert persisted == tuple(snapshot(table) for table in ("client_obligations", "client_obligation_events",
                                                               "client_finance_accounts", "client_finance_outbox"))
    finally:
        db.close()


@pytest.mark.parametrize("started_service", [False, True])
@pytest.mark.parametrize("rule, stale", [
    *[("citizen", stale) for stale in [
        None, "receipt", "scheme", "scheme_version", "generation", "schedule_version", "days", "end",
        "gross", "subsidy", "pricing", "root", "manual", "unsupported",
    ]],
    ("social", None),
    ("citizen", "no_surplus"),
])
def test_deferred_split_uses_only_the_current_verified_receipt_and_replays(monkeypatch, rule, stale, started_service):
    """Verify the stored receipt and current formal sources before real SQL refund writing."""
    from pathlib import Path
    import json
    import runpy

    from domains.client_finance.pricing_policy import IdentityRule
    from infrastructure.mysql import client_receipt_reconciliation_repository, government_subsidy_period_repository

    fixture = Path(__file__).resolve().parents[5] / "test_early_end_reconciliation_and_split_guards.py"
    helpers = runpy.run_path(str(fixture))
    db = helpers["_create_sqlite_db"]()
    db.create_function("GREATEST", -1, max)
    db.create_function("JSON_UNQUOTE", 1, lambda value: value)
    db.executescript("""
        ALTER TABLE client_receipt_overage_dispositions ADD COLUMN case_no TEXT;
        CREATE TABLE client_over_refund_recoveries(case_no TEXT);
        CREATE TABLE order_terms_apply_receipts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, case_no TEXT, idempotency_key TEXT, order_version INT,
            scheduling_version INT, scheduling_generation INT, lifecycle_status TEXT, result_snapshot TEXT
        );
        CREATE TABLE scheduling_aggregates(case_no TEXT, aggregate_version INT, generation_counter INT, effective_generation_id INT);
        CREATE TABLE scheduling_generations(id INT, case_no TEXT, generation_number INT, status TEXT);
        CREATE TABLE case_staff_assignments(
            id INT, generation_id INT, staff_id INT, assignment_sequence INT, assigned_start_date TEXT,
            assigned_end_date TEXT, status TEXT
        );
        ALTER TABLE staff_schedule ADD COLUMN id INT;
        ALTER TABLE staff_schedule ADD COLUMN generation_id INT;
        ALTER TABLE staff_schedule ADD COLUMN assignment_id INT;
        ALTER TABLE staff_schedule ADD COLUMN service_hours_override INT;
        CREATE TABLE synthetic_government_subsidy(amount_ntd INT);
    """)
    case_no = "SYNTHETIC-SPLIT"
    basis = {
        "self_pay_ntd": 8000 if rule == "citizen" else 12000, "subsidy_ntd": 4000, "gross_ntd": 12000,
        "formal_end_date": "2026-11-10", "scheme_version": 1,
    }
    snapshot = {
        "case_no": case_no, "order_version": 5, "scheduling_version": 3, "scheduling_generation": 2,
        "lifecycle_status": "服務中", "official_service_day_count": 2,
        "early_end_accounting_reconciled": True, "early_end_split_basis": basis,
    }
    if started_service:
        snapshot.pop("early_end_accounting_reconciled")
        snapshot.pop("early_end_split_basis")
        snapshot.update(started_service_accounting_reconciled=True, started_service_refund_deferred=True,
                        started_service_refund_basis={
                            "payable_ntd": basis["self_pay_ntd"], "gross_ntd": basis["gross_ntd"],
                            "subsidy_ntd": basis["subsidy_ntd"], "formal_end_date": basis["formal_end_date"],
                            "scheme": "split", "scheme_version": basis["scheme_version"], "official_service_day_count": 2,
                        })
        # The old test's stale duplicate has no distinct authoritative source
        # other than shortening id. New-format latest receipt must instead
        # have a coherent version binding; invalidate that in the duplicate.
        if stale == "receipt":
            snapshot["order_version"] = 4
    try:
        db.execute("INSERT INTO clients(id,case_no,identity_status) VALUES(1,?,'補助市民')", (case_no,))
        db.execute(
            "INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,service_days,"
            "service_hours_per_day,lifecycle_version) VALUES(?,1,'訂單完成','2026-11-01','2026-11-10',"
            "'2026-11-10',2,8,6)", (case_no,),
        )
        db.execute("INSERT INTO client_finance_accounts VALUES(?,1)", (case_no,))
        helpers["_seed_stage"](db, case_no, "deposit", 6000, 6000)
        helpers["_seed_stage"](db, case_no, "first", 6000, 2000 if stale == "no_surplus" else 4000 if rule == "citizen" else 8000)
        db.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme) VALUES(?,1,'split')", (case_no,))
        receipt = db.execute(
            "INSERT INTO order_terms_apply_receipts(case_no,idempotency_key,order_version,scheduling_version,"
            "scheduling_generation,lifecycle_status,result_snapshot) VALUES(?,'shorten',5,3,2,'服務中',?)",
            (case_no, json.dumps(snapshot, ensure_ascii=False)),
        )
        receipt_id = receipt.lastrowid
        db.execute("INSERT INTO scheduling_aggregates VALUES(?,3,2,10)", (case_no,))
        db.execute("INSERT INTO scheduling_generations VALUES(10,?,2,'effective')", (case_no,))
        db.execute("INSERT INTO case_staff_assignments VALUES(11,10,12,1,'2026-11-01','2026-11-10','planned')")
        db.executemany(
            "INSERT INTO staff_schedule(case_no,work_date,effective_marker,is_work_day,id,generation_id,assignment_id) "
            "VALUES(?,?,1,1,?,10,11)", ((case_no, "2026-11-01", 1), (case_no, "2026-11-10", 2)),
        )
        db.execute("INSERT INTO synthetic_government_subsidy VALUES(4000)")
        if stale == "receipt":
            db.execute(
                "INSERT INTO order_terms_apply_receipts(case_no,idempotency_key,order_version,scheduling_version,"
                "scheduling_generation,lifecycle_status,result_snapshot) VALUES(?,'different',5,3,2,'服務中',?)",
                (case_no, json.dumps(snapshot, ensure_ascii=False)),
            )
        elif stale in {"scheme", "scheme_version"}:
            db.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme) VALUES(?,2,?)",
                       (case_no, "advance" if stale == "scheme" else "split"))
        elif stale == "generation":
            db.execute("UPDATE scheduling_generations SET generation_number=3")
        elif stale == "schedule_version":
            db.execute("UPDATE scheduling_aggregates SET aggregate_version=4")
        elif stale == "days":
            db.execute("UPDATE orders SET service_days=3 WHERE case_no=?", (case_no,))
        elif stale == "end":
            db.execute("UPDATE orders SET actual_end_date='2026-11-09' WHERE case_no=?", (case_no,))
        elif stale == "gross":
            db.execute("UPDATE client_obligation_events SET after_amount_ntd=6100 WHERE obligation_type='first'")
        elif stale == "subsidy":
            db.execute("UPDATE synthetic_government_subsidy SET amount_ntd=3000")
        elif stale == "root":
            db.execute("INSERT INTO finance_case_accounting_markers VALUES(?)", (case_no,))
        elif stale == "manual":
            db.execute("INSERT INTO client_finance_amount_controls VALUES(?,?,'manual',6000,6000)",
                       (f"client:{case_no}:first", case_no))
        elif stale == "unsupported":
            db.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd) VALUES(?,'fee',1)", (case_no,))
        db.commit()

        # MySQL-specific shortening source SQL and government projection have
        # their own contracts. This fixture fixes those readbacks; the receipt,
        # scheme/version, effective schedule, staged gross, ledger, write,
        # version and replay checks run on real SQL rows.
        monkeypatch.setattr(pricing_configuration_repository, "find_service_shortening_pricing_basis",
                            lambda *a, **k: None if started_service else pricing_configuration_repository.ServiceShorteningPricingBasis(receipt_id, 3))
        monkeypatch.setattr(pricing_configuration_repository, "load_case_pricing", lambda *a, **k: SimpleNamespace(
            rule=IdentityRule.SOCIAL if stale == "pricing" else IdentityRule(rule),
        ))
        monkeypatch.setattr(government_subsidy_period_repository, "query_case_subsidy_amount", lambda *a, **k: SimpleNamespace(
            amount_ntd=db.execute("SELECT amount_ntd FROM synthetic_government_subsidy").fetchone()[0],
        ))
        monkeypatch.setattr(client_payments_query_repository, "query_case_payment_terms",
                            lambda *a: ClientCasePaymentTerms(full_subsidy_eligibility=False))
        monkeypatch.setattr(client_difference_repository, "query_completed_refund_payable", lambda *a, **k: None)
        monkeypatch.setattr(client_receipt_reconciliation_repository, "_insert_refund_recipient_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(accounting_freeze, "is_subsidy_plan_accounting_frozen", lambda *a, **k: True)
        legacy = Mock(side_effect=AssertionError("new receipt must never use the legacy proof"))
        monkeypatch.setattr(split_shortening_coverage_sql, "load_current_split_shortening_refund_basis", legacy)
        adapter = helpers["_SqliteAdapter"](db)

        def rows(table):
            return tuple(tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())

        old_ledger = rows("client_ledger_entries")
        old_allocations = rows("client_ledger_obligation_allocations")
        old_scheme = rows("finance_case_subsidy_plan_events")
        old_stages = rows("client_obligations")
        with adapter.cursor() as cursor:
            expected_basis = (("shorten", basis["self_pay_ntd"], "split") if started_service
                              else ("shorten", basis["self_pay_ntd"]))
            assert split_shortening_coverage_sql.load_current_early_end_split_refund_basis(
                cursor, case_no, started_service=started_service,
            ) == (True, expected_basis if stale is None or (stale == "no_surplus" and not started_service) else None)

        def complete(key):
            with adapter.cursor() as cursor:
                result = automatic_client_accounting.synchronize_client_refund_at_completion(
                    cursor, case_no, key=key, actor="synthetic", reason="shortened split", accounting_intervened=True,
                )
            db.commit()
            return result

        assert complete("completion") is (stale is None)
        refunds = db.execute("SELECT amount_due_ntd FROM client_obligations WHERE obligation_type='refund' AND status='open'").fetchall()
        assert [tuple(row) for row in refunds] == ([(2000,)] if stale is None else [])
        assert all(row in rows("client_obligations") for row in old_stages)
        assert rows("client_ledger_entries") == old_ledger
        assert rows("client_ledger_obligation_allocations") == old_allocations
        assert rows("finance_case_subsidy_plan_events") == old_scheme
        persisted = tuple(rows(name) for name in ("client_obligations", "client_obligation_events",
                                                  "client_finance_accounts", "client_finance_outbox"))
        assert complete("completion") is False
        assert complete("another-completion") is False
        assert persisted == tuple(rows(name) for name in ("client_obligations", "client_obligation_events",
                                                          "client_finance_accounts", "client_finance_outbox"))
        legacy.assert_not_called()
    finally:
        db.close()


@pytest.mark.parametrize("pending,scheme", [(True, "split"), (False, "split"), (True, "advance")])
def test_terminal_early_end_assigns_only_established_full_subsidy_split(monkeypatch, pending, scheme):
    from infrastructure.mysql import accounting_workspace_repository, payroll_installments, subsidy_confirmation_repository
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    cursor = Mock()
    monkeypatch.setattr(automatic_client_accounting, "select_order", lambda *_a, **_k: {"status": "訂單完成"})
    monkeypatch.setattr(accounting_workspace_repository.MySqlAccountingWorkspaceState, "subsidy_plan",
                        lambda *_a, **_k: SimpleNamespace(selected_scheme=scheme, version=1))
    funding_pending = Mock(return_value=pending)
    monkeypatch.setattr(payroll_installments, "early_end_full_subsidy_funding_pending", funding_pending)
    preview = Mock(return_value=SimpleNamespace(blocker=None, confirmation_only=False,
                                                  installments=("split",), refund_plan=None))
    persist = Mock()
    monkeypatch.setattr(subsidy_confirmation_repository, "preview_manual_subsidy_plan", preview)
    monkeypatch.setattr(subsidy_confirmation_repository, "persist_previewed_staff_installments", persist)
    automatic_client_accounting.synchronize_terminal_subsidy_outcomes(
        cursor, "SYNTHETIC", actor=ActorContext("test"), key=IdempotencyKey("test"),
        correlation_id=CorrelationId("test"), source_family="service-completion", source_id=1,
        defer_unestablished_full_subsidy_split=True,
    )
    if scheme == "split":
        funding_pending.assert_called_once_with(cursor, "SYNTHETIC")
        if pending:
            preview.assert_not_called()
            persist.assert_not_called()
        else:
            preview.assert_called_once()
            persist.assert_called_once()
    else:
        funding_pending.assert_not_called()
        preview.assert_called_once()
        persist.assert_not_called()
