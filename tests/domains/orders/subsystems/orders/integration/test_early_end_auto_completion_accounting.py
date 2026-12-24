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
        db.execute(
            "INSERT INTO orders(case_no,status,actual_start_date,actual_end_date,end_date,service_days,service_hours_per_day) "
            "VALUES(?, '訂單完成','2026-11-01','2026-11-10',?,10,8)",
            (case_no, "2026-11-20" if shortened else "2026-11-10"),
        )
        db.execute("INSERT INTO clients(case_no,identity_status) VALUES (?,?)",
                   (case_no, "非市民" if scheme is None else "補助市民"))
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
