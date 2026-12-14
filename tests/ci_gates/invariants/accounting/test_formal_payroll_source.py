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
