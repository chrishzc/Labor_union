"""HTTP adapter implementing typed LINE push-message provider outcomes."""

from __future__ import annotations

import json
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from threading import BoundedSemaphore
from urllib.parse import quote
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import requests

from domains.line.delivery import LineDeliveryRequest
from domains.line.identities import LineProviderMessageId
from infrastructure.line.http_outcomes import (
    response_accepted_request_id,
    response_failure,
    response_request_id,
)
from subsystems.line.delivery_contracts import (
    LineProviderOutcome,
    LineProviderOutcomeType,
)

_PUSH_ENDPOINT = "https://api.line.me/v2/bot/message/push"
_REPLY_ENDPOINT = "https://api.line.me/v2/bot/message/reply"
_PROFILE_MAX_WORKERS = 4
_PROFILE_EXECUTOR = ThreadPoolExecutor(max_workers=_PROFILE_MAX_WORKERS)
_PROFILE_SLOTS = BoundedSemaphore(_PROFILE_MAX_WORKERS)


class LineMessagingApiAdapter:
    def __init__(
        self,
        channel_access_token: str,
        *,
        session: Any | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        normalized = channel_access_token.strip()
        if not normalized:
            raise ValueError("LINE channel access token is required")
        self._access_token = normalized
        self._session = session or requests.Session()
        self._timeout_seconds = timeout_seconds

    def display_names(self, user_ids: tuple[str, ...]) -> dict[str, str | None]:
        """Read-only profiles; omit lookups that cannot finish within the shared budget."""
        deadline = time.monotonic() + self._timeout_seconds

        def read(user_id: str) -> tuple[str, str | None]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return user_id, None
            try:
                response = self._session.get(
                    f"https://api.line.me/v2/bot/profile/{quote(user_id, safe='')}",
                    headers={"Authorization": f"Bearer {self._access_token}"},
                    timeout=remaining,
                )
                if response.status_code != 200:
                    return user_id, None
                profile = response.json()
                name = profile.get("displayName") if isinstance(profile, dict) and profile.get("userId") == user_id else None
                return user_id, name.strip() if isinstance(name, str) and name.strip() else None
            except (requests.RequestException, ValueError):
                return user_id, None

        def read_and_release(user_id: str) -> tuple[str, str | None]:
            try:
                return read(user_id)
            finally:
                _PROFILE_SLOTS.release()

        remaining_ids = iter(dict.fromkeys(user_ids))
        pending: set[Future[tuple[str, str | None]]] = set()
        values: dict[str, str | None] = {}

        def submit_next() -> bool:
            # No unbounded queue when requests arrive faster than LINE can respond.
            if not _PROFILE_SLOTS.acquire(blocking=False):
                return False
            user_id = next(remaining_ids, None)
            if user_id is None:
                _PROFILE_SLOTS.release()
                return False
            try:
                future = _PROFILE_EXECUTOR.submit(read_and_release, user_id)
            except RuntimeError:
                _PROFILE_SLOTS.release()
                return False

            def release_if_cancelled(completed: Future[tuple[str, str | None]]) -> None:
                if completed.cancelled():
                    _PROFILE_SLOTS.release()

            future.add_done_callback(release_if_cancelled)
            pending.add(future)
            return True

        for _ in range(_PROFILE_MAX_WORKERS):
            if not submit_next():
                break
        wait_budget = self._timeout_seconds
        while pending and wait_budget > 0:
            done, pending = wait(pending, timeout=wait_budget, return_when=FIRST_COMPLETED)
            if not done:
                break
            values.update(future.result() for future in done)
            for _ in done:
                if not submit_next():
                    break
            if pending:
                wait_budget = deadline - time.monotonic()
        for future in pending:
            future.cancel()
        return values

    def get_group_member_presence(
        self, group_id: str, line_user_id: str, *, timeout_seconds: float = 5.0,
    ) -> str:
        """Only a definitive 200/404 establishes presence/absence; do not log identities."""
        try:
            response = self._session.get(
                "https://api.line.me/v2/bot/group/"
                f"{quote(group_id, safe='')}/member/{quote(line_user_id, safe='')}",
                headers={"Authorization": f"Bearer {self._access_token}"},
                timeout=min(self._timeout_seconds, timeout_seconds),
            )
        except (requests.RequestException, ValueError):
            return "unknown"
        return {200: "present", 404: "absent"}.get(response.status_code, "unknown")

    def group_member_presences(self, group_id: str, user_ids: tuple[str, ...]) -> dict[str, str]:
        """A shared bounded lookup budget, including when invoked during binding."""
        deadline = time.monotonic() + min(5.0, self._timeout_seconds)
        remaining = iter(dict.fromkeys(user_ids))
        values = {user_id: "unknown" for user_id in user_ids}
        pending: dict[Future[str], str] = {}

        def read(user_id: str) -> str:
            try:
                budget = deadline - time.monotonic()
                return self.get_group_member_presence(
                    group_id, user_id, timeout_seconds=budget,
                ) if budget > 0 else "unknown"
            finally:
                _PROFILE_SLOTS.release()

        def submit_next() -> bool:
            if time.monotonic() >= deadline or not _PROFILE_SLOTS.acquire(blocking=False):
                return False
            user_id = next(remaining, None)
            if user_id is None:
                _PROFILE_SLOTS.release()
                return False
            try:
                future = _PROFILE_EXECUTOR.submit(read, user_id)
            except RuntimeError:
                _PROFILE_SLOTS.release()
                return False

            def release_if_cancelled(completed: Future[str]) -> None:
                if completed.cancelled():
                    _PROFILE_SLOTS.release()

            future.add_done_callback(release_if_cancelled)
            pending[future] = user_id
            return True

        for _ in range(_PROFILE_MAX_WORKERS):
            if not submit_next():
                break
        while pending and time.monotonic() < deadline:
            done, _ = wait(pending, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                values[pending.pop(future)] = future.result()
                submit_next()
        for future in pending:
            future.cancel()
        # LINE's profile 404 alone cannot distinguish a missing user from
        # the bot no longer belonging to the group. Before marking anyone
        # absent, verify that the bot can still read this exact group.
        if "absent" in values.values():
            summary_ok = False
            budget = deadline - time.monotonic()
            if budget > 0:
                try:
                    response = self._session.get(
                        f"https://api.line.me/v2/bot/group/{quote(group_id, safe='')}/summary",
                        headers={"Authorization": f"Bearer {self._access_token}"},
                        timeout=budget,
                    )
                    summary_ok = response.status_code == 200
                except (requests.RequestException, ValueError):
                    pass
            if not summary_ok:
                values = {user_id: "unknown" if value == "absent" else value for user_id, value in values.items()}
        return values

    def send(self, request: LineDeliveryRequest) -> LineProviderOutcome:
        try:
            response = self._session.post(
                _PUSH_ENDPOINT,
                headers=self._headers(request),
                data=_request_body(request),
                timeout=self._timeout_seconds,
            )
        except requests.Timeout:
            return _failed(LineProviderOutcomeType.TIMEOUT, "line_provider_timeout")
        except requests.RequestException:
            return _failed(
                LineProviderOutcomeType.UNAVAILABLE,
                "line_provider_unavailable",
            )
        if 200 <= int(response.status_code) < 300:
            request_id = _provider_message_identity(response, request)
            return LineProviderOutcome(
                LineProviderOutcomeType.SUCCESS,
                provider_message_id=LineProviderMessageId(request_id),
            )
        accepted_request_id = response_accepted_request_id(response)
        if int(response.status_code) == 409 and accepted_request_id:
            return LineProviderOutcome(
                LineProviderOutcomeType.SUCCESS,
                provider_message_id=LineProviderMessageId(
                    _sent_message_id(response) or accepted_request_id
                ),
            )
        return _failure_outcome(response)

    def reply(self, reply_token: str, message: dict[str, Any]) -> LineProviderOutcome:
        token = reply_token.strip()
        if not token:
            return _failed(LineProviderOutcomeType.REJECTED, "line_reply_token_required")
        try:
            response = self._session.post(
                _REPLY_ENDPOINT,
                headers={
                    "Authorization": f"Bearer {self._access_token}",
                    "Content-Type": "application/json",
                },
                data=json.dumps(
                    {"replyToken": token, "messages": [message]},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                timeout=self._timeout_seconds,
            )
        except requests.Timeout:
            return _failed(LineProviderOutcomeType.TIMEOUT, "line_provider_timeout")
        except requests.RequestException:
            return _failed(
                LineProviderOutcomeType.UNAVAILABLE,
                "line_provider_unavailable",
            )
        if 200 <= int(response.status_code) < 300:
            request_id = response_request_id(response) or str(uuid5(NAMESPACE_URL, token))
            return LineProviderOutcome(
                LineProviderOutcomeType.SUCCESS,
                provider_message_id=LineProviderMessageId(f"reply:{request_id}"),
            )
        return _failure_outcome(response)

    def _headers(self, request: LineDeliveryRequest) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
            "X-Line-Retry-Key": str(
                uuid5(NAMESPACE_URL, f"line-delivery:{request.idempotency_key.value}")
            ),
        }


def _request_body(request: LineDeliveryRequest) -> str:
    from subsystems.line.table_image_messages import provider_messages
    payload = {"messages": provider_messages(json.loads(request.payload_json)), "to": request.recipient.identity.value}
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _failure_outcome(response: object) -> LineProviderOutcome:
    from infrastructure.line.table_image_logging import redact_table_image_links
    failure = response_failure(response)
    return LineProviderOutcome(
        LineProviderOutcomeType(failure.category),
        error_code=failure.code,
        error_message=redact_table_image_links(failure.message),
        retry_after_seconds=failure.retry_after_seconds,
    )


def _provider_message_identity(response, request):
    return (
        _sent_message_id(response)
        or response_request_id(response)
        or request.idempotency_key.value
    )


def _sent_message_id(response: object) -> str | None:
    try:
        sent_messages = response.json().get("sentMessages", [])
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(sent_messages, list) or not sent_messages:
        return None
    first = sent_messages[0]
    if not isinstance(first, dict):
        return None
    message_id = first.get("id")
    if not isinstance(message_id, str) or not message_id.strip():
        return None
    return message_id.strip()


def _failed(outcome_type, error_code):
    return LineProviderOutcome(
        outcome_type,
        error_code=error_code,
        error_message=error_code.replace("_", " "),
    )


__all__ = ["LineMessagingApiAdapter"]
