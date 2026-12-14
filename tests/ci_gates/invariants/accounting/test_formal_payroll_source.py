"""Payroll §3.2: a declared formal schedule cannot silently use unrelated history."""
from types import SimpleNamespace

import pytest

from infrastructure.mysql import unsettled_accounting_adjustment as adjustment


class _CaseCursor:
    def execute(self, _statement, _args):
        pass

    def fetchone(self):
        return None


def test_invalid_effective_schedule_requires_review_instead_of_legacy_payroll(monkeypatch):
    order = {"case_no": "synthetic", "status": adjustment.OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
    monkeypatch.setattr(adjustment, "select_scheduling_aggregate",
                        lambda *_args, **_kwargs: {"effective_generation_id": 1})
    monkeypatch.setattr(adjustment, "classify_staff_obligation_mutability",
                        lambda *_args, **_kwargs: SimpleNamespace(root_closed=False))

    class InvalidFormalSource:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, case_no, *, for_update):
            assert case_no == order["case_no"] and for_update
            raise ValueError("payroll_effective_generation_missing")

    def legacy_must_not_run(*_args, **_kwargs):
        pytest.fail("a declared but invalid formal generation is not an absent generation")

    monkeypatch.setattr(adjustment, "MySqlPayrollRebuildRepository", InvalidFormalSource)
    monkeypatch.setattr(adjustment.MySqlUnsettledAccountingAdjustment, "_historical_plan", legacy_must_not_run)
    result = adjustment.MySqlUnsettledAccountingAdjustment(None)._plan_for_order(
        _CaseCursor(), order, lock=True,
    )

    assert result.view.status == "blocked"
    assert result.view.reason_code == "case_pricing_service_facts_required"
    assert result.payroll is None
    assert result.historical_preview is None
    assert result.client is None


def test_absent_formal_generation_keeps_historical_source(monkeypatch):
    order = {"case_no": "synthetic", "status": adjustment.OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
    monkeypatch.setattr(adjustment, "select_scheduling_aggregate",
                        lambda *_args, **_kwargs: {"effective_generation_id": None})
    historical_result = object()
    monkeypatch.setattr(adjustment.MySqlUnsettledAccountingAdjustment, "_historical_plan",
                        lambda _, cursor, actual, *, lock: historical_result)
    result = adjustment.MySqlUnsettledAccountingAdjustment(None)._plan_for_order(
        _CaseCursor(), order, lock=True,
    )

    assert result is historical_result


@pytest.mark.parametrize(("reason", "expected_status"), [
    ("historical_payroll_funding_pending", "ready"),
    ("historical_payroll_service_basis_missing", "blocked"),
])
def test_proven_legacy_payroll_does_not_need_a_split_to_establish_principal(
    monkeypatch, reason, expected_status,
):
    """Payroll §3.2: only a missing payment arrangement may wait after establishment."""
    order = {"case_no": "synthetic", "lifecycle_version": 1,
             "status": adjustment.OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
    items = [
        {"action": "created", "assignment_id": staff, "staff_id": staff, "due_date": "2026-12-15",
         "obligation_identity": f"staff-obligation:assignment:{staff}", "service_days": 2,
         "service_hours": 16, "proposed_ntd": 4800, "pending_reason": reason}
        for staff in (1, 2)
    ]
    historical = {"action": "created", "items": items, "pending_reason": reason}
    monkeypatch.setattr(adjustment, "lock_service_pay_owners", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(adjustment, "classify_staff_obligation_mutability",
                        lambda *_args, **_kwargs: SimpleNamespace(root_closed=False, evidence={}))
    monkeypatch.setattr(adjustment, "synchronize_historical_payroll",
                        lambda *_args, **_kwargs: historical)
    monkeypatch.setattr(adjustment.MySqlUnsettledAccountingAdjustment, "_can_defer_partial_split",
                        lambda *_args: True)

    class SplitCase(_CaseCursor):
        def fetchone(self):
            return {"scheme": "split", "version": 2}

    result = adjustment.MySqlUnsettledAccountingAdjustment(None)._historical_plan(SplitCase(), order, lock=True)
    assert result.view.status == expected_status
    if expected_status == "ready":
        assert result.view.preview_fingerprint is not None
        assert result.view.payroll_after_ntd == 9600
        assert result.staff_review_reasons == ("payroll_funding_requires_review",)
        assert result.historical_preview == historical
    else:
        assert result.historical_preview is None
        assert result.view.preview_fingerprint is None


@pytest.mark.parametrize(("original_owner_exists", "verified_partial"), [(False, True), (True, True), (False, False)])
def test_formal_first_establishment_can_defer_split_without_creating_funding(
    monkeypatch, original_owner_exists, verified_partial,
):
    """Payroll §3.2: defer funding only when this cannot multiply an existing principal."""
    from datetime import date

    from shared_kernel.money import MoneyNTD
    from infrastructure.mysql.accounting_freeze import StaffObligationMutability
    from subsystems.payroll.rebuild_workflow import ExistingServicePayOwner, StaffObligationAction

    order = {"case_no": "synthetic", "lifecycle_version": 1,
             "status": adjustment.OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
    money = MoneyNTD(4800)
    action = StaffObligationAction(
        "assignment:2", "staff-obligation:assignment:2", adjustment.StaffObligationActionKind.CREATE,
        MoneyNTD(0), money, money, date(2027, 1, 15),
    )
    facts = SimpleNamespace(
        service_facts=(SimpleNamespace(effective=True),), rate_snapshots=(), terms=None, adjustments=(),
        existing_obligations=(), staff_payment_due_date=action.due_date, payroll_version=1,
    )
    calculated = SimpleNamespace(total_payable=money, assignments=(
        SimpleNamespace(assignment_identity="assignment:2", staff_id=2,
                        actual_hours=16, official_service_day_count=2),
    ))

    class FormalSource:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args, **_kwargs):
            return facts

        def resolve_handover_obligations(self, source, **_kwargs):
            return source

    class SplitCase(_CaseCursor):
        def fetchone(self):
            return {"scheme": "split", "version": 2}

    def ambiguous_funding(*_args, **_kwargs):
        raise ValueError("staff_subsidy_split_amount_conflict")

    monkeypatch.setattr(adjustment, "select_scheduling_aggregate",
                        lambda *_args, **_kwargs: {"effective_generation_id": 1})
    monkeypatch.setattr(adjustment, "classify_staff_obligation_mutability",
                        lambda *_args, **_kwargs: StaffObligationMutability(False, {}, {}, {}))
    monkeypatch.setattr(adjustment, "MySqlPayrollRebuildRepository", FormalSource)
    monkeypatch.setattr(adjustment, "lock_service_pay_owners", lambda *_args, **_kwargs:
                        (ExistingServicePayOwner(1, 1, True),) if original_owner_exists else ())
    monkeypatch.setattr(adjustment, "build_case_payroll_candidate", lambda *_args: calculated)
    monkeypatch.setattr(adjustment, "_build_actions", lambda *_args: (action,))
    monkeypatch.setattr(adjustment, "build_source_preview", lambda _case, version, payroll, actions: SimpleNamespace(
        payroll_version=version, payroll=payroll, actions=actions,
        fingerprint=SimpleNamespace(value="synthetic-preview"),
    ))
    monkeypatch.setattr(adjustment.MySqlUnsettledAccountingAdjustment, "_plan_installments", ambiguous_funding)
    monkeypatch.setattr(adjustment.MySqlUnsettledAccountingAdjustment, "_can_defer_partial_split",
                        lambda *_args: verified_partial)
    result = adjustment.MySqlUnsettledAccountingAdjustment(None)._plan_for_order(SplitCase(), order, lock=True)

    assert result.installment_updates == ()
    assert result.view.reason_code == "payroll_funding_requires_review"
    if original_owner_exists or not verified_partial:
        assert result.view.status == "blocked"
        assert result.payroll is None
    else:
        assert result.view.status == "ready"
        assert result.payroll.actions == (action,)
        assert result.staff_review_reasons == ("payroll_funding_requires_review",)
