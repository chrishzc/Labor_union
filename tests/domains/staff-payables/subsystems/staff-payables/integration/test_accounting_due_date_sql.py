from __future__ import annotations

import sqlite3
from datetime import date

from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.accounting_due_date import effective_end_date_sql, staff_payout_evidence_sql


def test_effective_end_prioritizes_actual_then_effective_workday_then_agreed():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE orders (case_no TEXT, actual_end_date TEXT, end_date TEXT);
            CREATE TABLE staff_schedule (case_no TEXT, work_date TEXT, effective_marker INT, is_work_day INT);
            INSERT INTO orders VALUES ('scheduled',NULL,'2026-10-30'),
                ('ended','2026-10-25','2026-10-30'),('agreed',NULL,'2026-10-30'),('unknown',NULL,NULL);
            INSERT INTO staff_schedule VALUES ('scheduled','2026-11-02',1,1),
                ('scheduled','2026-12-01',0,1),('scheduled','2026-12-02',1,0),
                ('ended','2026-11-02',1,1),('other','2030-12-01',1,1);
        """)
        values = dict(db.execute(f"SELECT o.case_no,{effective_end_date_sql('o')} FROM orders o"))
        old = dict(db.execute("SELECT o.case_no,COALESCE(o.actual_end_date,o.end_date) FROM orders o"))
        assert old["scheduled"] == "2026-10-30"
        assert values == {"scheduled": "2026-11-02", "ended": "2026-10-25",
                          "agreed": "2026-10-30", "unknown": None}
        assert funding_due_date(date.fromisoformat(values["scheduled"]), directly_subsidized=False) == date(2026, 12, 15)
        assert funding_due_date(date.fromisoformat(values["scheduled"]), directly_subsidized=True) == date(2027, 1, 15)


def test_paid_evidence_covers_all_independent_sources():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE staff_obligations (obligation_identity TEXT,status TEXT,payout_history_exists INT);
            CREATE TABLE staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_projections (obligation_identity TEXT);
            CREATE TABLE payroll_amount_controls (obligation_identity TEXT,settlement_base_ntd INT);
            INSERT INTO staff_obligations VALUES ('unpaid','open',0),('settled','settled',0),
                ('flagged','open',1),('linked','open',0),('historical','open',0),('historical-link','open',0),('frozen','open',0);
            INSERT INTO staff_payout_obligation_links VALUES ('linked');
            INSERT INTO historical_staff_payout_projections VALUES ('historical');
            INSERT INTO historical_staff_payout_obligation_links VALUES ('historical-link');
            INSERT INTO payroll_amount_controls VALUES ('frozen',123),('unpaid',NULL);
        """)
        rows = dict(db.execute(f"SELECT p.obligation_identity,{staff_payout_evidence_sql('p')} FROM staff_obligations p"))
        assert rows == {"unpaid": 0, "settled": 1, "flagged": 1, "linked": 1, "historical": 1, "historical-link": 1, "frozen": 1}



def test_unknown_subsidy_does_not_block_scheduling_or_leave_projected_due_empty():
    from types import SimpleNamespace

    from infrastructure.mysql.payroll_rebuild_repository import _payment_due_date
    from subsystems.scheduling.assignment_plan_impacts import _staff_payment_due_date

    end = date(2026, 11, 2)
    expected = date(2026, 12, 15)
    assert _payment_due_date({"end_date": end, "identity_status": None}) == expected
    facts = SimpleNamespace(
        client_finance=SimpleNamespace(pricing=None, identity_status=None),
        order_terms=SimpleNamespace(floor_fee=SimpleNamespace(amount=0), service_day_quotas=()),
    )
    schedule = SimpleNamespace(assignments=(SimpleNamespace(service_dates=(end,), actual_hours=4),))
    finance = SimpleNamespace(payload=SimpleNamespace(stage_plans=()))
    assert _staff_payment_due_date(facts, schedule, finance) == expected


def test_unpaid_installment_operations_preserve_historical_payout_evidence():
    from infrastructure.mysql.payroll_installments import (
        is_unpaid_client_only_installment, sync_unpaid_installments_for_amount,
    )

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE staff_obligations (obligation_identity TEXT, status TEXT, payout_history_exists INT, obligation_kind TEXT);
            CREATE TABLE payroll_amount_controls (obligation_identity TEXT, settlement_base_ntd INT, amount_mode TEXT);
            CREATE TABLE staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_projections (obligation_identity TEXT);
            CREATE TABLE staff_obligation_installments (obligation_identity TEXT, funding_kind TEXT, amount_ntd INT, due_date DATE);
            INSERT INTO staff_obligations VALUES ('linked','open',0,'service_pay'),
                ('projected','open',0,'service_pay'),('unpaid','open',0,'service_pay'),
                ('manual','open',0,'service_pay');
            INSERT INTO payroll_amount_controls VALUES ('manual',NULL,'manual');
            INSERT INTO historical_staff_payout_obligation_links VALUES ('linked');
            INSERT INTO historical_staff_payout_projections VALUES ('projected');
            INSERT INTO staff_obligation_installments
                SELECT obligation_identity,'client',5000,NULL FROM staff_obligations;
        """)

        class Cursor:
            def execute(self, sql, args):
                assert sql.endswith(" FOR UPDATE") or sql.startswith("UPDATE ")
                self.result = db.execute(sql.removesuffix(" FOR UPDATE").replace("%s", "?"), args)

            def fetchone(self):
                row = self.result.fetchone()
                return None if row is None else dict(row)

            def fetchall(self):
                return self.result.fetchall()

        for identity in ("linked", "projected"):
            assert not is_unpaid_client_only_installment(Cursor(), identity, 5000, for_update=True)
            assert not sync_unpaid_installments_for_amount(Cursor(), identity, 5000, 5100)
        assert not sync_unpaid_installments_for_amount(Cursor(), "manual", 5000, 5100)
        assert sync_unpaid_installments_for_amount(Cursor(), "manual", 5000, 5100, allow_manual=True)
        assert is_unpaid_client_only_installment(Cursor(), "unpaid", 5000, for_update=True)
        assert sync_unpaid_installments_for_amount(Cursor(), "unpaid", 5000, 5100)
        assert dict(db.execute("SELECT obligation_identity,amount_ntd FROM staff_obligation_installments")) == {
            "linked": 5000, "projected": 5000, "unpaid": 5100, "manual": 5100,
        }


def test_subsidy_accounting_freeze_detects_historical_payout_event(monkeypatch):
    from infrastructure.mysql import holiday_repricing
    from infrastructure.mysql.accounting_freeze import is_subsidy_plan_accounting_frozen

    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_case_total", lambda *_: None)

    class Cursor:
        def execute(self, sql, params):
            assert sql.endswith(" FOR UPDATE")
            self.has_fact = ("FROM historical_staff_payout_events" in sql and params == ("historically-paid",))

        def fetchone(self):
            return {"found": 1} if self.has_fact else None

    assert is_subsidy_plan_accounting_frozen(Cursor(), "historically-paid", lock=True)
    assert not is_subsidy_plan_accounting_frozen(Cursor(), "unpaid", lock=True)


def test_due_date_refresh_does_not_write_frozen_general_refunds(monkeypatch):
    from types import SimpleNamespace

    from infrastructure.mysql import accounting_due_date as due

    class Cursor:
        def execute(self, sql, parameters):
            assert sql.startswith("SELECT"), sql
            assert parameters == ("SYN-REFUND-CASE",)

        def fetchone(self):
            return {"aggregate_version": 4}

        def fetchall(self):
            return [
                {"obligation_identity": key, "obligation_type": "refund", "due_date": None,
                 "source_obligation_identity": "fixture-stage", "current_event_id": 3,
                 "after_amount_ntd": 500, "cancellation_refund": False}
                for key in ("root-closed", "already-partly-paid", "unrelated-general-refund")
            ]

    visited = []

    def allow(key):
        visited.append(key)
        return False

    monkeypatch.setattr(due, "classify_client_obligation_mutability",
                        lambda *_args, **_kwargs: SimpleNamespace(permits_repricing=allow))
    assert due._sync_general_refunds(
        Cursor(), "SYN-REFUND-CASE", date(2026, 12, 4), cancelled=False,
        only_missing=True, actor="fixture-admin", dry_run=False, include_subsidy_refunds=False,
    ) == 0
    assert visited == ["root-closed", "already-partly-paid", "unrelated-general-refund"]
