"""Payroll-owned assignment rate snapshot persistence tests."""

from types import SimpleNamespace

from infrastructure.mysql.payroll_terms_writer import (
    persist_scheduling_assignment_rate_snapshots,
)


class _Cursor:
    def __init__(self, source_policy):
        self.source_policy = source_policy
        self.current = None
        self.inserted = ()

    def execute(self, statement, _parameters):
        if "WHERE source.id=" in statement:
            assert _parameters == (91, "CASE-1")
            self.current = {"staff_id": 7, "policy_version": None, **(self.source_policy or {})}
            return
        self.current = {
            "policy_version": "case-v1",
            "policy_kind": "citizen",
            "hourly_rate_ntd": 300,
            "source_identity_status": "一般市民",
        }

    def fetchone(self):
        return self.current

    def executemany(self, _statement, rows):
        self.inserted = rows


def _command():
    assignment = SimpleNamespace(
        candidate_key="CASE-1:g2:a1",
        source_assignment_id=91,
        staff_id=7,
    )
    return SimpleNamespace(
        candidate=SimpleNamespace(case_no="CASE-1", assignments=(assignment,))
    )


def _result():
    return SimpleNamespace(
        assignment_resolution=SimpleNamespace(
            assignment_id_by_candidate_key={"CASE-1:g2:a1": 101}
        )
    )


def test_assignment_rate_falls_back_to_existing_case_policy():
    cursor = _Cursor(None)

    persist_scheduling_assignment_rate_snapshots(cursor, _command(), _result())

    assert cursor.inserted == ((101, "case-v1", "citizen", 300, "case-policy"),)


def test_assignment_rate_carries_the_source_assignment_snapshot():
    cursor = _Cursor({
        "policy_version": "frozen-v2",
        "policy_kind": "private",
        "hourly_rate_ntd": 450,
        "source_identity_status": "legacy",
    })

    persist_scheduling_assignment_rate_snapshots(cursor, _command(), _result())

    assert cursor.inserted == (
        (101, "frozen-v2", "private", 450, "carried-from:91"),
    )



def test_handover_to_a_different_person_uses_the_bound_case_policy_not_the_original_person_rate():
    cursor = _Cursor({
        "staff_id": 17,
        "policy_version": "original-person",
        "policy_kind": "twins",
        "hourly_rate_ntd": 450,
    })

    persist_scheduling_assignment_rate_snapshots(cursor, _command(), _result())

    assert cursor.inserted == ((101, "case-v1", "citizen", 300, "case-policy"),)


def test_terms_workflow_sets_carry_existing_payroll_rates_when_payroll_impact_does_not_mutate():
    from types import SimpleNamespace
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.orders.terms_workflow import OrderTermsWorkflow

    captured = []

    class FakeRepo:
        def append_terms_event(self, request, preview):
            return 101

        def replace_scheduling_generation(self, command):
            captured.append(command)
            return SimpleNamespace(
                scheduling_receipt_id=202,
                assignment_resolution=SimpleNamespace(assignment_id_by_candidate_key={"CASE-121:g2:a1": 289}),
            )

        def update_order_terms(self, command):
            return None

        def persist_lifecycle_impact(self, command):
            return None

        def save_receipt(self, command):
            return None

    workflow = OrderTermsWorkflow(FakeRepo(), SimpleNamespace(), SimpleNamespace(now=lambda: None))
    request = SimpleNamespace(
        case_no="CASE-121",
        idempotency_key=IdempotencyKey("terms-121"),
        actor=ActorContext("admin"),
        reason="條件變更",
        correlation_id=CorrelationId("terms-121"),
        proposed_terms=SimpleNamespace(service_time=None),
        allow_started_service_change=False,
        replacement_service_dates=None,
    )
    preview = SimpleNamespace(
        order_version=1,
        fingerprint=PreviewFingerprint("a" * 64),
        historical_correction=None,
        scheduling_replacement_required=True,
        scheduling=SimpleNamespace(assignments=(SimpleNamespace(candidate_key="CASE-121:g2:a1", staff_id=7),)),
        actual_start_date=None,
        accounting_freeze_reminder=None,
        early_end_accounting_reconciled=False,
        client_finance_impact=None,
        payroll_impact=None,
        planned_end_date=None,
        lifecycle_impact=SimpleNamespace(actual_end_date=None, after_status="訂單成立"),
        confirmed_service_date_candidate=None,
    )
    receipt = SimpleNamespace(
        case_no="CASE-121",
        order_version=2,
        lifecycle_status="訂單成立",
        scheduling_version=2,
    )
    workflow._persist(request, preview, PreviewFingerprint("b" * 64), receipt)
    assert len(captured) == 1
    assert captured[0].carry_existing_payroll_rates is True
