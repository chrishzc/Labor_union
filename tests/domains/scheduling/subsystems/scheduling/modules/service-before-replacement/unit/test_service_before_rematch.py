from dataclasses import replace
from datetime import date
from unittest.mock import MagicMock, create_autospec

import pytest

from domains.orders.lifecycle import OrderLifecycleStatus
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.orders.service_before_rematch import (
    RematchApply,
    RematchOrdersState,
    RematchReceipt,
    ServiceBeforeRematch,
    ServiceBeforeRematchError,
    ServiceBeforeRematchRepository,
)


def _fixture():
    state = RematchOrdersState("DEMO-REMATCH", OrderLifecycleStatus.ESTABLISHED, 7, None, None, (), (), 0)
    repository = create_autospec(ServiceBeforeRematchRepository, instance=True)
    repository.load.return_value = state
    repository.find_receipt.return_value = None
    unit = MagicMock()
    unit.__enter__.return_value = unit
    application = ServiceBeforeRematch(repository, lambda: unit, lambda: date(2026, 11, 30))
    command = RematchApply(
        state.case_no, state.order_version, state.fingerprint(), IdempotencyKey("rematch-demo"),
        ActorContext("admin-demo"), CorrelationId("rematch-preview"),
    )
    receipt = RematchReceipt(state.case_no, command.idempotency_key, 12, command.fingerprint(), "complete")
    repository.persist.return_value = receipt
    return state, command, receipt, application, repository, unit


def test_rematch_without_prior_schedule_or_signback_starts_with_no_preview_write():
    state, command, receipt, application, repository, unit = _fixture()
    assert application.preview(state.case_no) == state
    repository.persist.assert_not_called()
    unit.commit.assert_not_called()
    assert application.apply(command) == (receipt, False)
    repository.lock_case.assert_called_once_with(state.case_no)
    repository.persist.assert_called_once_with(command, state, command.fingerprint(), date(2026, 11, 30))
    unit.commit.assert_called_once()


@pytest.mark.parametrize(
    ("status", "blocker"),
    [
        (OrderLifecycleStatus.IN_SERVICE, "service_before_rematch_in_service"),
        (OrderLifecycleStatus.COMPLETED, "service_before_rematch_case_closed"),
    ],
)
def test_status_change_after_preview_blocks_before_any_persist(status, blocker):
    state, command, _, application, repository, unit = _fixture()
    repository.load.return_value = replace(state, order_status=status, order_version=8)
    with pytest.raises(ServiceBeforeRematchError, match=blocker):
        application.apply(command)
    repository.persist.assert_not_called()
    unit.commit.assert_not_called()


def test_same_key_result_uses_original_receipt_and_never_repeats_delete():
    _, command, receipt, application, repository, unit = _fixture()
    repository.find_receipt.return_value = receipt
    assert application.apply(command) == (receipt, True)
    assert application.result(command.case_no, command.idempotency_key) == receipt
    with pytest.raises(ServiceBeforeRematchError, match="service_before_rematch_idempotency_conflict"):
        application.apply(replace(command, preview_fingerprint=fingerprint_payload({"other": True})))
    repository.load.assert_not_called()
    repository.persist.assert_not_called()
    unit.commit.assert_not_called()
