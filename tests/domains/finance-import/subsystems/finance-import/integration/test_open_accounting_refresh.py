from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import AdminPrincipal, require_admin
from api.routes.open_accounting_refresh import (
    get_open_accounting_refresh_repository,
    router,
)
from subsystems.finance_import.open_accounting_refresh import (
    CaseRefreshFailed,
    CaseRefreshResult,
    CaseSettlementReadFailed,
    RefreshedCaseSettlement,
    refresh_open_accounting,
)


class Repository:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pages: list[str] = []
        self.reported: list[tuple[str, ...]] = []

    def count_root_or_settled(self) -> int:
        return 3

    def candidates(self, after: str, limit: int) -> tuple[str, ...]:
        self.pages.append(after)
        return tuple(case for case in ("A", "B", "C", "D") if case > after)[:limit]

    def read_settlement_states(self, case_nos: tuple[str, ...]) -> tuple[RefreshedCaseSettlement, ...]:
        assert self.pages[-1] == "D"  # report after the final keyset page
        self.reported.append(case_nos)
        return tuple(RefreshedCaseSettlement(case_no, False, ("staff_payroll_pending",)) for case_no in case_nos)

    def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
        self.calls.append((case_no, actor))
        if case_no == "B":
            raise CaseRefreshFailed(case_no)
        if case_no == "C":
            return CaseRefreshResult(root_settled=True)
        if case_no == "D":
            return CaseRefreshResult(orders=1, staff_obligations=2, installments=2, refunds=1)
        return CaseRefreshResult()


def test_keyset_batch_continues_after_failed_case_and_counts_only_changes(caplog):
    repo = Repository()
    result = refresh_open_accounting(repo, actor="test-admin", batch_size=2)

    assert repo.pages == ["", "B", "D"]
    assert repo.calls == [(case, "test-admin") for case in "ABCD"]
    assert result.scanned_open_cases == 4
    assert result.updated_cases == result.skipped_root_settled_cases == result.failed_cases == 1
    assert result.updated_order_due_dates == result.updated_refunds == 1
    assert result.updated_staff_obligations == result.updated_installments == 2
    assert "case_no=B" in caplog.text
    assert repo.reported == [("D",)]
    assert result.settlement_states == (RefreshedCaseSettlement("D", False, ("staff_payroll_pending",)),)


def test_production_route_requires_finance_write_permission_and_returns_no_store_results():
    app = FastAPI()
    app.include_router(router)
    repo = Repository()
    app.dependency_overrides[get_open_accounting_refresh_repository] = lambda: repo
    path = "/api/v1/finance/accounting/refresh-open"
    with TestClient(app) as client:
        app.dependency_overrides[require_admin] = lambda: AdminPrincipal(None, "read-only", "Test", "viewer")
        assert client.post(path).status_code == 403
        assert repo.calls == []
        app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
            None, "planner", "Test", "viewer", capabilities=frozenset({"system.administration"}),
        )
        response = client.post(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["success"] is True
        data = response.json()["data"]
        assert data.pop("as_of")
        assert data == {
            "scanned_open_cases": 4, "scanned_cases": 4, "skipped_root_or_settled_cases": 3, "updated_cases": 1, "skipped_root_settled_cases": 1,
            "updated_order_due_dates": 1, "updated_staff_obligations": 2, "updated_installments": 2,
            "updated_refunds": 1, "failed_cases": 1,
            "rebalanced_installments": 0, "synced_projections": 0, "blocked_settlement_cases": [],
            "recomputed_principal_cases": 0, "created_subsidy_refunds": 0, "retired_subsidy_installments": 0, "created_subsidy_coverage_receipts": 0,
            "settlement_states": [{"case_no": "D", "ongoing_completed": False,
                                   "ongoing_blocking_reasons": ["staff_payroll_pending"]}],
            "settlement_states_omitted": 0,
        }
        assert repo.calls == [(case, "planner") for case in "ABCD"]


def test_batch_reports_blocked_case_separately_from_failure_and_applied_repairs():
    class BlockedRepository(Repository):
        def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
            if case_no == "A":
                return CaseRefreshResult(settlement_blocked=True)
            if case_no == "D":
                return CaseRefreshResult(
                    rebalanced_installments=2, synced_projections=1, recomputed_principal=1,
                    created_subsidy_refunds=1, retired_subsidy_installments=2,
                )
            return super().refresh_case(case_no, actor=actor)

    result = refresh_open_accounting(BlockedRepository(), actor="test-admin")
    assert result.blocked_settlement_cases == ("A",)
    assert result.updated_cases == result.failed_cases == 1
    assert result.rebalanced_installments == 2
    assert result.synced_projections == 1
    assert result.recomputed_principal_cases == 1
    assert result.created_subsidy_refunds == 1
    assert result.retired_subsidy_installments == 2


def test_post_refresh_read_failure_does_not_erase_a_committed_change():
    class ReportUnavailable(Repository):
        def read_settlement_states(self, case_nos):
            raise CaseSettlementReadFailed()

    result = refresh_open_accounting(ReportUnavailable(), actor="test-admin")
    assert result.updated_cases == 1 and result.failed_cases == 1  # only original case B
    assert result.settlement_states == (
        RefreshedCaseSettlement("D", None, ("case_list_accounting_unavailable",)),
    )


def test_post_refresh_settlement_readback_is_a_bounded_single_batch():
    class ManyCases(Repository):
        def candidates(self, after, limit):
            return tuple(case for case in (f"{i:03d}" for i in range(25)) if case > after)[:limit]

        def read_settlement_states(self, case_nos):
            assert len(self.calls) == 25
            return tuple(RefreshedCaseSettlement(case, True) for case in case_nos)

        def refresh_case(self, case_no, *, actor):
            self.calls.append((case_no, actor))
            return CaseRefreshResult(refunds=1)

    result = refresh_open_accounting(ManyCases(), actor="test-admin", batch_size=3)
    assert result.updated_cases == 25
    assert len(result.settlement_states) == 20
    assert result.settlement_states_omitted == 5


def test_sql_selects_settled_cases_only_for_missing_advance_or_stale_funding():
    """The legacy plan can require work even when both roots were fully paid."""
    from contextlib import contextmanager
    import sqlite3
    from infrastructure.mysql.open_accounting_refresh_repository import (
        MySqlOpenAccountingRefreshRepository, _OPEN_STAFF_PRINCIPAL,
    )

    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    database.executescript("""
        CREATE TABLE orders(case_no TEXT,status TEXT,staff_payment_due_date DATE,actual_end_date DATE,end_date DATE,service_days INT);
        CREATE TABLE order_terms_apply_receipts(id INT,case_no TEXT,lifecycle_status TEXT,order_terms_event_id INT,order_version INT,result_snapshot TEXT);
        CREATE TABLE order_terms_change_events(id INT,case_no TEXT,before_terms TEXT,after_terms TEXT);
        CREATE TABLE client_obligations(case_no TEXT,status TEXT,obligation_type TEXT);
        CREATE TABLE staff_obligations(case_no TEXT,status TEXT,obligation_identity TEXT,obligation_kind TEXT,
            direction TEXT,amount_due_ntd INT,staff_id INT,source_obligation_identity TEXT,assignment_id INT);
        CREATE TABLE scheduling_aggregates(case_no TEXT,effective_generation_id INT);
        CREATE TABLE case_staff_assignments(id INT,case_no TEXT,generation_id INT,status TEXT);
        CREATE TABLE staff_schedule(assignment_id INT,generation_id INT,effective_marker INT,is_work_day INT);
        CREATE TABLE staff_obligation_installments(obligation_identity TEXT,amount_ntd INT,funding_kind TEXT);
        CREATE TABLE payroll_amount_controls(obligation_identity TEXT,settlement_base_ntd INT,effective_ntd INT);
        CREATE TABLE finance_case_subsidy_plan_events(case_no TEXT,version INT,scheme TEXT);
        CREATE TABLE finance_case_accounting_markers(case_no TEXT);
        CREATE TABLE staff_payout_events(id INT,event_type TEXT);
        CREATE TABLE staff_payout_obligation_links(payout_event_id INT,obligation_identity TEXT,allocated_amount_ntd INT);
    """)
    for case_no in ("complete", "missing", "stale", "superseded", "root-closed", "not-complete"):
        status = "服務中" if case_no == "not-complete" else "歷史訂單－服務完成"
        database.execute("INSERT INTO orders(case_no,status,staff_payment_due_date) VALUES(?,?,'2026-10-15')", (case_no, status))
        database.execute("INSERT INTO client_obligations VALUES (?,'settled','first')", (case_no,))
        database.execute(
            "INSERT INTO staff_obligations VALUES(?,'settled',?,'service_pay','payable_to_staff',36000,1,NULL,NULL)",
            (case_no, "staff:" + case_no),
        )
        database.execute("INSERT INTO staff_obligation_installments VALUES(?,36000,'client')", ("staff:" + case_no,))
        database.execute("INSERT INTO finance_case_subsidy_plan_events VALUES(?,1,'advance')", (case_no,))
    database.executemany("INSERT INTO client_obligations VALUES (?, 'settled','subsidy_return')", [("complete",), ("stale",)])
    database.execute("INSERT INTO staff_obligation_installments VALUES('staff:stale',12000,'subsidy')")
    database.execute("INSERT INTO finance_case_subsidy_plan_events VALUES('superseded',2,'direct')")
    database.execute("INSERT INTO finance_case_accounting_markers VALUES('root-closed')")
    database.commit()

    class Connection:
        def begin(self): database.execute("BEGIN")
        def rollback(self): database.rollback()
        def commit(self): database.commit()

        @contextmanager
        def cursor(self):
            class Cursor:
                def execute(self, sql, params=()):
                    self.result = database.execute(sql.replace("%s", "?").replace("%%", "%"), params)

                def fetchall(self):
                    return self.result.fetchall()

                def fetchone(self):
                    return self.result.fetchone()

            yield Cursor()

    repository = MySqlOpenAccountingRefreshRepository(Connection())
    try:
        assert repository.candidates("", 100) == ("missing", "stale")
        assert repository.candidates("missing", 1) == ("stale",)
        assert repository.count_root_or_settled() == 4

        # Both historical owners already show paid/settled. A newly effective
        # caregiver with no root must still make the case eligible for refresh.
        database.executescript("""
            INSERT INTO scheduling_aggregates VALUES('complete',42);
            INSERT INTO case_staff_assignments VALUES(7,'complete',42,'completed');
            INSERT INTO staff_schedule VALUES(7,42,1,1);
        """)
        assert repository.candidates("", 100) == ("complete", "missing", "stale")
        database.execute("UPDATE staff_obligations SET assignment_id=7 WHERE case_no='complete'")
        database.commit()
        assert repository.candidates("", 100) == ("missing", "stale")

        # A paid modern service-pay root stays open at its principal. It must
        # bypass repricing for a completed confirmed advance/direct, including
        # on replay, without masking unpaid, overpaid or non-completed cases.
        database.execute("UPDATE staff_obligations SET status='open' WHERE case_no='missing'")
        database.execute("UPDATE orders SET status='訂單完成' WHERE case_no='missing'")
        database.execute("INSERT INTO staff_payout_events VALUES(1,'payout')")
        database.execute("INSERT INTO staff_payout_obligation_links VALUES(1,'staff:missing',36000)")

        def has_open_principal():
            return database.execute(
                f"SELECT {_OPEN_STAFF_PRINCIPAL} FROM orders o WHERE case_no='missing'".replace("%%", "%"),
            ).fetchone()[0]

        assert not has_open_principal()
        database.execute("INSERT INTO client_obligations VALUES('missing','open','subsidy_return')")
        assert not has_open_principal()
        database.execute("UPDATE staff_payout_obligation_links SET allocated_amount_ntd=35999")
        assert has_open_principal()
        database.execute("UPDATE staff_payout_obligation_links SET allocated_amount_ntd=36001")
        assert has_open_principal()
        database.execute("UPDATE staff_payout_obligation_links SET allocated_amount_ntd=36000")
        database.execute("UPDATE orders SET status='服務中' WHERE case_no='missing'")
        assert has_open_principal()
        database.execute("UPDATE orders SET status='訂單完成' WHERE case_no='missing'")
        database.execute("INSERT INTO finance_case_subsidy_plan_events VALUES('missing',2,'split')")
        assert has_open_principal()

        # A completely paid case (no open roots) with equal planned and actual
        # shortened dates still needs the missing-refund repair candidate.
        database.execute("INSERT INTO orders VALUES('shortened','訂單完成','2026-11-15','2026-10-10','2026-10-10',10)")
        database.execute("INSERT INTO client_obligations VALUES('shortened','settled','deposit')")
        database.execute("INSERT INTO order_terms_change_events VALUES(1,'shortened',?,?)",
                         ('{"service_days":20}','{"service_days":10}'))
        database.execute("INSERT INTO order_terms_apply_receipts VALUES(1,'shortened','服務中',1,3,NULL)")
        database.commit()
        assert "shortened" in repository.candidates("",100)
        # A later service-days change supersedes that shortening receipt.
        database.execute("INSERT INTO order_terms_change_events VALUES(2,'shortened',?,?)",
                         ('{"service_days":10}','{"service_days":20}'))
        database.execute("INSERT INTO order_terms_apply_receipts VALUES(2,'shortened','服務中',2,4,NULL)")
        database.commit()
        assert "shortened" not in repository.candidates("",100)
        # Non-shortening deferred receipt is independently discoverable.
        database.execute("UPDATE order_terms_apply_receipts SET result_snapshot=? WHERE id=2",
                         ('{"started_service_accounting_reconciled":true,"started_service_refund_deferred":true,'
                          '"started_service_refund_basis":{"payable_ntd":1000}}',))
        database.commit()
        assert "shortened" in repository.candidates("",100)
        database.execute("UPDATE order_terms_apply_receipts SET result_snapshot=NULL WHERE id=2")
        database.commit()
        assert "shortened" not in repository.candidates("",100)
    finally:
        database.close()


def test_refresh_uses_existing_confirmed_plan_when_no_unpaid_principal(monkeypatch):
    """Old paid rows don't block B; a conflicting fresh preview does."""
    from types import SimpleNamespace

    from infrastructure.mysql import open_accounting_refresh_repository as refresh, payroll_installments, subsidy_confirmation_repository

    class Connection:
        def __init__(self):
            self.ledger = ("original-legacy-payout:36000", "original-client-payment:36000")
            self.funding = {"client": 36000, "subsidy": 12000}
            self.refund = None
            self.commits = self.rollbacks = 0
            self.current_plan = {"scheme": "advance", "version": 4}
            self.blocker = None

        def begin(self): pass
        def commit(self): self.commits += 1
        def rollback(self): self.rollbacks += 1
        def cursor(self): return self
        def __enter__(self): return self
        def __exit__(self, *args): return False

        def execute(self, statement, parameters):
            assert parameters == ("history-test",)
            if "case_no FROM orders" in statement:
                self.result = {"case_no": "history-test"}
            elif statement.startswith("SELECT 1 FROM finance_case_accounting_markers"):
                self.result = None
            elif "AS client_open" in statement:
                self.result = (
                    {"client_open": False, "staff_open": False, "stale_at_start": True}
                    if self.refund is None else None
                )
            elif "SELECT scheme,version" in statement:
                self.result = self.current_plan
            elif "AS missing_refund" in statement:
                self.result = {"missing_refund": self.refund is None, "stale_funding": "subsidy" in self.funding}
            elif statement.startswith("SELECT 1 FROM orders o"):
                self.result = {"unresolved": True} if "subsidy" in self.funding else None
            else:
                raise AssertionError(statement)

        def fetchone(self): return self.result

    conn = Connection()
    stages = []
    def no_principal(_conn):
        raise AssertionError("already settled roots must not enter Step A")

    def preview(_conn, case_no, scheme, version, **kwargs):
        assert case_no == "history-test" and (scheme, version) == ("advance", 4)
        assert kwargs == {"for_update": True}
        return SimpleNamespace(blocker=conn.blocker, obsolete_staff_subsidy_portions=("old-subsidy",),
                               confirmation_only=False, refund_plan=12_000,
                               fingerprint=SimpleNamespace(value="reviewed-version"))

    def retire(cursor, portions):
        assert cursor is conn and portions == ("old-subsidy",)
        stages.append("retire")
        del conn.funding["subsidy"]

    def persist(wrapped, case_no, plan, actor, _key, _correlation, source):
        assert wrapped is conn and case_no == "history-test"
        assert plan == 12_000 and source == "history-test:confirmed-plan:4"
        assert actor.actor_id == "bulk-refresh"
        stages.append("refund")
        conn.refund = plan

    def due_dates(*_args, **_kwargs):
        assert stages == ["retire", "refund"]
        stages.append("dates")
        return SimpleNamespace(orders=0, staff_obligations=0, installments=0, refunds=0,
                               rebalanced_installments=0, synced_projections=0)

    monkeypatch.setattr(refresh, "MySqlUnsettledAccountingAdjustment", no_principal)
    monkeypatch.setattr(refresh, "_require_early_end_refund_covered", lambda *_args: None)
    monkeypatch.setattr(refresh, "has_only_verified_self_pay_funding", lambda *_a, **_kw: True)
    monkeypatch.setattr(refresh, "sync_unpaid_case_due_dates", due_dates)
    monkeypatch.setattr(payroll_installments, "retire_obsolete_subsidy_portions", retire)
    monkeypatch.setattr(subsidy_confirmation_repository, "preview_manual_subsidy_plan", preview)
    monkeypatch.setattr(subsidy_confirmation_repository, "persist_confirmed_refund", persist)
    repository = refresh.MySqlOpenAccountingRefreshRepository(conn)

    original_ledger = conn.ledger
    conn.blocker = "subsidy_confirmation_plan_conflict"
    blocked = repository.refresh_case("history-test", actor="bulk-refresh")
    assert blocked.settlement_blocked and not blocked.changed
    assert stages == [] and conn.refund is None and conn.funding == {"client": 36000, "subsidy": 12000}

    conn.blocker = None
    result = repository.refresh_case("history-test", actor="bulk-refresh")
    assert result.created_subsidy_refunds == result.retired_subsidy_installments == 1
    assert not repository.refresh_case("history-test", actor="bulk-refresh").changed
    assert stages == ["retire", "refund", "dates"] and conn.commits == 1
    assert conn.current_plan == {"scheme": "advance", "version": 4}
    assert conn.ledger == original_ledger and conn.funding == {"client": 36000}


def test_completed_shortening_repair_recomputes_before_refund_and_is_idempotent(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import open_accounting_refresh_repository as refresh
    from infrastructure.mysql import client_difference_repository, client_payments_query_repository

    class Connection:
        def __init__(self):
            self.amount = 24000
            self.refund = 0
            self.ledger = (("receipt", 18000),)
            self.commits = 0
            self.sequence = []
            self.root_closed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self, *_):
            return self

        def begin(self):
            pass

        def rollback(self):
            pass

        def commit(self):
            self.commits += 1

        def execute(self, sql, _params):
            if "SELECT case_no FROM orders" in sql:
                self.row = {"case_no": "shortened"}
            elif "SELECT 1 FROM finance_case_accounting_markers" in sql:
                self.row = {"marker": 1} if self.root_closed else None
            elif "AS client_open" in sql:
                self.row = dict(order_status="訂單完成", client_open=0, staff_open=0,
                                stale_at_start=0, completed_shortening=True)
            elif "SELECT aggregate_version FROM client_finance_accounts" in sql:
                self.row = {"aggregate_version": 14}
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.row

    conn = Connection()
    def require_refund(*_):
        if conn.refund != 6000:
            raise refresh.SettlementReviewRequired("client_early_end_refund_missing")

    def refresh_principal(_cursor, _case, **kwargs):
        assert kwargs["refresh_client"] is True
        conn.sequence.append("principal")
        changed = conn.amount != 12000
        conn.amount = 12000
        return changed

    def reconcile(_cursor, case_no, **kwargs):
        assert case_no == "shortened" and conn.amount == 12000
        assert kwargs["key"] == "open-accounting-early-end:shortened:14"
        conn.sequence.append("refund")
        conn.refund = 6000
        return True

    monkeypatch.setattr(refresh, "_require_early_end_refund_covered", require_refund)
    monkeypatch.setattr(refresh, "_can_repair_completed_shortening_refund", lambda *_a: True, raising=False)
    monkeypatch.setattr(refresh, "MySqlUnsettledAccountingAdjustment",
                        lambda _: SimpleNamespace(refresh_in_transaction=refresh_principal))
    monkeypatch.setattr(refresh, "_sync_confirmed_subsidy_plan", lambda *_a, **_k: refresh._FundingRefresh())
    monkeypatch.setattr(refresh, "sync_unpaid_case_due_dates", lambda *_a, **_k: SimpleNamespace(
        orders=0, staff_obligations=0, installments=0, refunds=0, rebalanced_installments=0, synced_projections=0))
    monkeypatch.setattr(refresh, "_reconcile_verified_shortening_refund", reconcile, raising=False)
    monkeypatch.setattr(refresh, "root_accounting_is_closed", lambda *_a: True)
    repo = refresh.MySqlOpenAccountingRefreshRepository(conn)
    result = repo.refresh_case("shortened", actor="admin")
    assert result.recomputed_principal == 1 and result.refunds == 1 and result.changed
    assert not result.settlement_blocked
    assert conn.sequence == ["principal", "refund"] and conn.commits == 1
    assert conn.ledger == (("receipt", 18000),)
    assert not repo.refresh_case("shortened", actor="admin").changed
    assert conn.sequence == ["principal", "refund", "principal"]
    assert conn.commits == 1
    conn.root_closed = True
    assert repo.refresh_case("shortened", actor="admin").root_settled
    assert conn.sequence == ["principal", "refund", "principal"]

    # An unresolved protected history cannot run either writer.
    conn.root_closed = False
    conn.refund = 0
    monkeypatch.setattr(refresh, "_can_repair_completed_shortening_refund", lambda *_a: False, raising=False)
    blocked = repo.refresh_case("shortened", actor="admin")
    assert blocked.settlement_blocked and not blocked.changed
    assert conn.sequence == ["principal", "refund", "principal"]
