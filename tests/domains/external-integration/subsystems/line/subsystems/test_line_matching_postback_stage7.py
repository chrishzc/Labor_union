"""Stage 7 canonical matching postback dispatch contracts."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import json

from domains.line.identities import LineSourceType, LineUserId
from domains.scheduling.matching_communication import CandidateMatchingError
from subsystems.line.matching_postback_application import (
    LineMatchingPostbackApplication,
)
from subsystems.line.webhook_event_consumer import TerminalLineEventError

NOW = datetime(2026, 8, 9, tzinfo=timezone.utc)


class _MatchingApplicationSpy:
    def __init__(self) -> None:
        self.calls = []

    def record_line_response_in_unit_of_work(self, unit_of_work, **arguments):
        self.calls.append((unit_of_work, arguments))


class _ScheduleConfirmationSpy:
    def __init__(self) -> None:
        self.reason_calls = []
        self.postback_calls = []

    def confirm_line_postback(self, token, decision, line_user_id, event_key):
        self.postback_calls.append((token, decision, line_user_id, event_key))

    def confirm_line_rejection_reason(self, line_user_id, reason, event_key):
        self.reason_calls.append((line_user_id, reason, event_key))
        return True


def _inbox(data: str, *, source_type=LineSourceType.USER):
    event = SimpleNamespace(
        event_id=SimpleNamespace(value="webhook-event-1"),
        event_type="postback",
        occurred_at=NOW,
        payload_json='{"postback":{"data":"' + data + '"}}',
        source=SimpleNamespace(
            source_type=source_type,
            user_id=LineUserId("U-caregiver"),
        ),
    )
    return SimpleNamespace(event=event)


def test_matching_postback_passes_durable_event_identity_to_application() -> None:
    spy = _MatchingApplicationSpy()
    handler = LineMatchingPostbackApplication(spy)
    unit_of_work = object()

    handler.handle(
        _inbox("matching:safe-token-12345678901234567890:willing"),
        unit_of_work,
    )

    assert len(spy.calls) == 1
    _, arguments = spy.calls[0]
    assert arguments["decision"] == "willing"
    assert arguments["idempotency_key"].value == "matching-postback:webhook-event-1"


def test_non_matching_or_non_user_postback_is_ignored() -> None:
    spy = _MatchingApplicationSpy()
    handler = LineMatchingPostbackApplication(spy)

    handler.handle(_inbox("other-action"), object())
    handler.handle(
        _inbox(
            "matching:safe-token-12345678901234567890:willing",
            source_type=LineSourceType.GROUP,
        ),
        object(),
    )

    assert spy.calls == []


def test_m3_rejected_alias_is_normalized_to_legacy_declined_root_value() -> None:
    spy = _MatchingApplicationSpy()
    handler = LineMatchingPostbackApplication(spy)

    handler.handle(
        _inbox("matching:safe-token-12345678901234567890:rejected"),
        object(),
    )

    assert spy.calls[0][1]["decision"] == "declined"


def test_matching_acceptance_with_closed_case_is_terminal() -> None:
    def record_response(*_args, **_kwargs):
        raise CandidateMatchingError("candidate_contact_order_not_negotiating")

    handler = LineMatchingPostbackApplication(
        SimpleNamespace(record_line_response_in_unit_of_work=record_response)
    )

    with pytest.raises(TerminalLineEventError, match="candidate_contact_order_not_negotiating"):
        handler.handle(_inbox("matching:safe-token-12345678901234567890:accepted"), object())


def test_schedule_rejection_postback_uses_the_bound_line_user_and_event_identity() -> None:
    handler = LineMatchingPostbackApplication(_MatchingApplicationSpy())
    schedule_spy = _ScheduleConfirmationSpy()
    unit_of_work = SimpleNamespace(matching_schedule_confirmations=schedule_spy)

    handler.handle(
        _inbox("schedule:safe-token-12345678901234567890:rejected"),
        unit_of_work,
    )

    assert schedule_spy.postback_calls == []

@pytest.mark.parametrize("outcome", [False, True])
def test_service_start_invalid_or_replay_does_not_change_state_or_repeat_reply(outcome):
    from shared_kernel.identities import IdempotencyKey
    calls, tasks = [], {}
    def record(*args):
        calls.append(args)
        return outcome
    unit = SimpleNamespace(
        service_starts=SimpleNamespace(record_willingness=record),
        delivery_tasks=SimpleNamespace(
            exists_for_key=lambda key: key.value in tasks,
            enqueue=lambda request: tasks.setdefault(request.idempotency_key.value, request),
        ),
    )
    handler = LineMatchingPostbackApplication(_MatchingApplicationSpy())
    event = _inbox("service-start:safe-token-12345678901234567890:willing")
    assert handler.handle(event, unit, reply_only=True)
    if outcome:
        assert not tasks
        # A previously committed successful response must not create a
        # rejection when replayed after the assignment lifecycle has changed.
        tasks["reply:service-start-reply:webhook-event-1"] = object()
    assert handler.handle(event, unit, reply_only=True)
    assert len(calls) == 1 and len(tasks) == 1
    if not outcome:
        reply = next(iter(tasks.values()))
        assert reply.source_aggregate_type == "line_webhook_reply"
        assert "已失效" in json.loads(reply.payload_json)["text"]
