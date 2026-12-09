"""
File: test_staff_payout_public_contract.py
Description: 驗證 Staff Payout Preview 以 strict typed candidate 取代 raw dict，且 JobAccepted 不被誤作付款完成。
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from api.dependencies.admin_auth import require_system_admin
from api.dependencies.durable_job_handlers import _staff_payout_request
from api.dependencies.staff_payout import get_staff_payout_application
from api.routes.staff_payout import _payout_selection, _preview_payload, _staff_payout_payload, router
from api.schemas.jobs import JobAcceptedResponse
from api.schemas.staff_payout import PayoutDifferencePreviewBody, PayoutPreviewBody, StaffPayoutPreviewView
from domains.staff_payables.reconciliation import (
    StaffPayableStatus,
    StaffPayoutCandidate,
    StaffPayoutEventStatus,
    StaffPayoutEventType,
    StaffPayoutLedgerEventCandidate,
    StaffPayoutObligationLinkCandidate,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.payout_reconciliation import (
    StaffPayoutApplyRequest, StaffPayoutReconciliationPreview, StaffSubsidySplit,
)


class _PreviewOnlyPayoutApplication:
    """只提供零寫入 Preview，供 HTTP public-contract 驗證使用。"""

    def __init__(self, preview: StaffPayoutReconciliationPreview) -> None:
        self._preview = preview

    def preview(self, _selection, _correlation_id) -> StaffPayoutReconciliationPreview:
        return self._preview


def test_preview_candidate_is_a_strict_typed_union_not_raw_dict():
    fingerprint = PreviewFingerprint("a" * 64)
    candidate = StaffPayoutCandidate(
        staff_id=7,
        bank_total=MoneyNTD(1000),
        obligation_total=MoneyNTD(1000),
        allocations=(),
        fingerprint=fingerprint,
        events=(
            StaffPayoutLedgerEventCandidate(
                "payout:7:1", StaffPayoutEventType.PAYOUT,
                StaffPayoutEventStatus.SUCCEEDED, 7, MoneyNTD(1000), "bank:1",
            ),
        ),
        obligation_links=(),
        resulting_status=StaffPayableStatus.COMPLETED,
    )
    view = _preview_payload(
        StaffPayoutReconciliationPreview(candidate, 4, 9, fingerprint),
        StaffPayoutEventType.PAYOUT,
    )
    assert isinstance(view, StaffPayoutPreviewView)
    assert view.candidate.staff_id == 7
    assert view.candidate.events[0].amount.amount == 1000
    assert StaffPayoutPreviewView.model_fields["candidate"].annotation is not dict


def test_payout_difference_request_contract_accepts_underpayment_but_rejects_unknown_mode():
    assert PayoutDifferencePreviewBody(
        finance_import_row_ids=[8], obligation_identities=["obligation:8"], mode="underpayment",
    ).mode == "underpayment"
    with pytest.raises(ValidationError):
        PayoutDifferencePreviewBody(
            finance_import_row_ids=[8],
            obligation_identities=["obligation:8"],
            mode="unknown",
        )


def test_job_accepted_is_queue_receipt_not_payout_completion_receipt():
    accepted = JobAcceptedResponse(job_id="job-1", status_url="/api/v1/jobs/job-1")
    assert not hasattr(accepted, "resulting_status")
    assert not hasattr(accepted, "event_count")


def test_preview_route_serializes_closed_candidate_union_without_a_payment_receipt():
    fingerprint = PreviewFingerprint("b" * 64)
    candidate = StaffPayoutCandidate(
        staff_id=8,
        bank_total=MoneyNTD(1200),
        obligation_total=MoneyNTD(1200),
        allocations=(),
        fingerprint=fingerprint,
        events=(
            StaffPayoutLedgerEventCandidate(
                "payout:8:1", StaffPayoutEventType.PAYOUT,
                StaffPayoutEventStatus.SUCCEEDED, 8, MoneyNTD(1200), "bank:8",
            ),
        ),
        obligation_links=(),
        resulting_status=StaffPayableStatus.COMPLETED,
    )
    application = _PreviewOnlyPayoutApplication(
        StaffPayoutReconciliationPreview(candidate, 5, 12, fingerprint)
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: object()
    app.dependency_overrides[get_staff_payout_application] = lambda: application
    try:
        response = TestClient(app).post(
            "/api/v1/staff-payables/payout/preview",
            headers={"X-Correlation-ID": "staff-payout-public-contract"},
            json={"finance_import_row_ids": [8], "obligation_identities": ["obligation:8"]},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["candidate"]["bank_total"] == {"amount": 1200}
    assert payload["data"]["candidate"]["resulting_status"] == "completed"
    assert "event_count" not in payload["data"]


def test_combined_payout_preview_names_the_case_receiving_a_new_scheme_and_installments():
    fingerprint = PreviewFingerprint("c" * 64)
    candidate = StaffPayoutCandidate(
        staff_id=8,
        bank_total=MoneyNTD(2_385),
        obligation_total=MoneyNTD(2_400),
        allocations=(),
        fingerprint=fingerprint,
        obligation_links=(
            StaffPayoutObligationLinkCandidate("payout:8:1", "obligation:1", MoneyNTD(1_200)),
            StaffPayoutObligationLinkCandidate("payout:8:1", "obligation:2", MoneyNTD(1_200)),
        ),
        transfer_fee=MoneyNTD(15),
    )
    split = StaffSubsidySplit("case:2", "obligation:2", 0, False, 2_000, 1_200, 800, 1_200, True, (), confirm_plan=True)
    preview = StaffPayoutReconciliationPreview(candidate, 4, 9, fingerprint, subsidy_splits=(split,))
    view = _preview_payload(preview, StaffPayoutEventType.PAYOUT)
    assert view.model_dump()["subsidy_splits"] == [{
        "case_no": "case:2",
        "total_ntd": 2_000,
        "subsidy_ntd": 1_200,
        "client_remaining_ntd": 800,
        "subsidy_remaining_ntd": 1_200,
        "client_due_date": None,
        "subsidy_due_date": None,
        "confirms_scheme_one": True,
        "establishes_installments": True,
    }]


def test_only_explicit_combined_taishin_confirmation_enters_the_durable_command():
    facts = {"finance_import_row_ids": [8], "obligation_identities": ["obligation:1", "obligation:2"]}
    for supplied in (False, True):
        selection = _payout_selection(PayoutPreviewBody.model_validate({**facts, "confirm_taishin_combined": supplied}))
        command = StaffPayoutApplyRequest(
            selection, ExpectedVersion(4), ExpectedVersion(9), PreviewFingerprint("c" * 64),
            IdempotencyKey("taishin-combined-contract"), ActorContext("synthetic"), "",
            CorrelationId("taishin-combined-contract"),
        )
        payload = _staff_payout_payload(command)
        assert ("confirm_taishin_combined" in payload["selection"]) is supplied
        assert _staff_payout_request(payload) == command
    assert PayoutPreviewBody.model_validate(facts).confirm_taishin_combined is False
    with pytest.raises(ValidationError):
        PayoutPreviewBody.model_validate({**facts, "confirm_taishin_combined": "true"})
