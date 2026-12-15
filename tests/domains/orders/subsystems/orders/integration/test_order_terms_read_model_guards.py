from types import SimpleNamespace

import pytest

from infrastructure.mysql.order_terms_read_model import (
    _historical_precision_restarted,
    _resolve_assignment_rate,
    _select_frozen_leave_rate_inheritance,
    lock_staff_mutexes,
    _select_payroll_assignment_ancestry,
)


def test_empty_impacted_staff_set_requires_no_mutex_query():
    cursor = SimpleNamespace(execute=lambda *_args: pytest.fail("unexpected SQL"))

    lock_staff_mutexes(cursor, ())


class _RestartCursor:
    def __init__(self, row):
        self.row = row
        self.statement = None
        self.parameters = None

    def execute(self, statement, parameters):
        self.statement = " ".join(statement.split())
        self.parameters = parameters

    def fetchone(self):
        return self.row


def test_historical_precision_restart_provenance_uses_the_immutable_lifecycle_event():
    cursor = _RestartCursor({"id": 17})

    assert _historical_precision_restarted(cursor, "CASE-HISTORY", lock=True) is True
    assert "trigger_event='orders_historical_precision_restart'" in cursor.statement
    assert "ORDER BY id DESC LIMIT 1 FOR UPDATE" in cursor.statement
    assert cursor.parameters == ("CASE-HISTORY", "訂單成立")


def test_missing_historical_precision_restart_event_does_not_enable_the_exception():
    cursor = _RestartCursor(None)

    assert _historical_precision_restarted(cursor, "CASE-NORMAL", lock=False) is False


def test_payment_family_ancestry_stops_at_a_different_caregiver_so_returning_staff_do_not_inherit_old_adjustments():
    class Cursor:
        def execute(self, _sql, _params):
            pass

        def fetchall(self):
            return (
                {"new_assignment_id": 2, "old_assignment_identity": "assignment:1", "old_staff_id": 7},
                {"new_assignment_id": 3, "old_assignment_identity": "assignment:2", "old_staff_id": 7},
                {"new_assignment_id": 4, "old_assignment_identity": "assignment:2", "old_staff_id": 7},
                {"new_assignment_id": 5, "old_assignment_identity": "assignment:4", "old_staff_id": 8},
            )

    result = _select_payroll_assignment_ancestry(Cursor(), "CASE", (
        {"id": 3, "staff_id": 7}, {"id": 4, "staff_id": 8}, {"id": 5, "staff_id": 7}), False)
    assert result == {3: (1, 2), 4: (), 5: ()}


def test_payment_family_rejects_cycles_without_treating_database_identity_order_as_business_history():
    class Cursor:
        def execute(self, _sql, _params):
            pass

        def fetchall(self):
            return self.rows

    cursor = Cursor()
    cursor.rows = ({"new_assignment_id": 3, "old_assignment_identity": "assignment:20", "old_staff_id": 7},)
    assert _select_payroll_assignment_ancestry(cursor, "CASE", ({"id": 3, "staff_id": 7},), False) == {3: (20,)}
    cursor.rows += ({"new_assignment_id": 20, "old_assignment_identity": "assignment:3", "old_staff_id": 7},)
    with pytest.raises(ValueError, match="payroll_assignment_lineage_invalid"):
        _select_payroll_assignment_ancestry(cursor, "CASE", ({"id": 3, "staff_id": 7},), False)


def test_payment_history_uses_canonical_links_even_when_cached_flag_is_not_set_or_net_payment_was_fully_returned():
    from contextlib import closing
    import sqlite3

    from infrastructure.mysql.order_terms_read_model import _STAFF_OBLIGATIONS_SQL
    from infrastructure.mysql.payroll_rebuild_repository import _EXISTING_OBLIGATION_SELECT_SQL

    # Exercise both production projections instead of coupling the guard to an SQL alias.
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE staff_obligations (
                obligation_identity TEXT PRIMARY KEY, assignment_id INTEGER, staff_id INTEGER,
                obligation_kind TEXT, direction TEXT, amount_due_ntd INTEGER, due_date TEXT,
                source_obligation_identity TEXT, status TEXT, payout_history_exists INTEGER,
                current_event_id INTEGER, payroll_version INTEGER, case_no TEXT
            );
            CREATE TABLE staff_obligation_events (id INTEGER, after_amount_ntd INTEGER);
            CREATE TABLE staff_payout_obligation_links (
                obligation_identity TEXT, payout_event_id INTEGER, allocated_amount_ntd INTEGER
            );
            CREATE TABLE staff_payout_events (id INTEGER, event_type TEXT);
            CREATE TABLE historical_staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_projections (
                obligation_identity TEXT, amount_snapshot_ntd INTEGER, obligation_payroll_version INTEGER
            );
            CREATE TABLE payroll_amount_controls (
                obligation_identity TEXT, amount_mode TEXT, settlement_base_ntd INTEGER, effective_ntd INTEGER
            );
            CREATE TABLE finance_case_subsidy_plan_events (case_no TEXT, scheme TEXT, version INTEGER);
            CREATE TABLE staff_obligation_installments (obligation_identity TEXT, funding_kind TEXT, amount_ntd INTEGER);
            INSERT INTO staff_obligation_events VALUES (1,3000),(2,3000),(3,3000);
            INSERT INTO staff_obligations VALUES
                ('unpaid',1,7,'service_pay','payable_to_staff',3000,NULL,NULL,'open',0,1,1,'CASE'),
                ('paid',2,7,'service_pay','payable_to_staff',3000,NULL,NULL,'open',0,2,1,'CASE'),
                ('returned',3,7,'service_pay','payable_to_staff',3000,NULL,NULL,'open',0,3,1,'CASE');
            INSERT INTO staff_payout_events VALUES (2,'payout'),(3,'payout'),(4,'return');
            INSERT INTO staff_payout_obligation_links VALUES ('paid',2,1000),('returned',3,3000),('returned',4,3000);
        """)
        for query in (_STAFF_OBLIGATIONS_SQL, _EXISTING_OBLIGATION_SELECT_SQL):
            rows = db.execute(query.replace("%s", "?").replace("%%", "%"), ("CASE",)).fetchall()
            assert {row["obligation_identity"]: row["payout_history_exists"] for row in rows} == {
                "unpaid": 0, "paid": 1, "returned": 1,
            }
            if query == _STAFF_OBLIGATIONS_SQL:
                assert {row["obligation_identity"]: row["paid_net_amount_ntd"] for row in rows} == {
                    "unpaid": 0, "paid": 1000, "returned": 0,
                }


def test_accounting_frozen_assignment_inherits_the_unique_latest_rate_in_its_payment_family():
    older = {"generation_number": 1, "hourly_rate_ntd": 300}
    latest = {"generation_number": 2, "hourly_rate_ntd": 450}
    direct = {"generation_number": 3, "hourly_rate_ntd": 600}

    assert _resolve_assignment_rate(3, {70: older, 20: latest}, (20, 70), inheritance_confirmed=True) is latest
    assert _resolve_assignment_rate(3, {3: direct, 20: latest}, (20,), inheritance_confirmed=True) is direct


def test_missing_or_ambiguous_lineage_never_guesses_a_payroll_rate():
    latest = {"generation_number": 2, "hourly_rate_ntd": 450}
    sibling = {"generation_number": 2, "hourly_rate_ntd": 300}

    assert _resolve_assignment_rate(3, {20: latest}, (), inheritance_confirmed=True) is None
    assert _resolve_assignment_rate(3, {20: latest}, (10,), inheritance_confirmed=True) is None
    assert _resolve_assignment_rate(3, {20: latest, 21: sibling}, (20, 21), inheritance_confirmed=True) is None


def test_normal_assignment_without_a_snapshot_cannot_inherit_from_lineage():
    rate = {"generation_number": 2, "hourly_rate_ntd": 450}
    assert _resolve_assignment_rate(3, {20: rate}, (20,), inheritance_confirmed=False) is None
    assert _resolve_assignment_rate(3, {3: rate}, (), inheritance_confirmed=False) is rate


def test_rate_inheritance_requires_receipt_for_this_generation_and_unchanged_payroll_version():
    class Cursor(_RestartCursor):
        def fetchall(self):
            return ({"id": 3},)

    cursor = Cursor(None)
    assert _select_frozen_leave_rate_inheritance(cursor, (3,), True) == frozenset({3})
    assert "receipt.case_no=generation.case_no" in cursor.statement
    assert "receipt.resulting_generation_number=generation.generation_number" in cursor.statement
    assert "receipt.resulting_scheduling_version=generation.resulting_aggregate_version" in cursor.statement
    assert "receipt.resulting_payroll_version=receipt.expected_payroll_version" in cursor.statement
    assert cursor.statement.endswith("FOR UPDATE")
    assert cursor.parameters == (3,)


def test_payroll_source_keeps_the_assignment_snapshot_instead_of_the_case_policy():
    from domains.payroll.calculation import PayrollPolicyKind
    from infrastructure.mysql.order_terms_read_model import _payroll_source
    from shared_kernel.money import MoneyNTD
    from subsystems.payroll.terms_impact import CasePayrollPolicyTerms

    case_policy = CasePayrollPolicyTerms("case-v1", PayrollPolicyKind.CITIZEN, MoneyNTD(300))
    active = _payroll_source(
        {"case_no": "CASE", "staff_payment_due_date": None, "client_identity_status": "一般市民",
         "status": "歷史訂單－服務完成"},
        {"aggregate_version": 2},
        ({"id": 31, "staff_id": 7},),
        ({"assignment_id": 31, "policy_version": "assignment-v2", "policy_kind": "twins",
          "hourly_rate_ntd": 450, "generation_number": 2},),
        {}, (), case_policy,
    )

    source, = active.source_terms
    assert source.policy_version == "assignment-v2"
    assert source.hourly_rate == MoneyNTD(450)
    assert active.case_policy == case_policy
