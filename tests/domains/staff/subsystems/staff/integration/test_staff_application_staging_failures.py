"""Staff-application read failures at the Redis repository boundary."""

import json
import logging

import pytest
from redis.exceptions import (
    AuthenticationError,
    ConnectionError,
    NoPermissionError,
    ResponseError,
    TimeoutError,
)

from infrastructure.redis.staff_application_staging_repository import (
    StaffApplicationStagingError,
    StaffApplicationStagingRepository,
)

_HEALTHY_ID = "a" * 32
_MISSING_ID = "b" * 32


class _PendingRedis:
    def time(self):
        return (100, 0)

    def zrange(self, *_args):
        return []

    def zrangebyscore(self, *_args, **_kwargs):
        return [_MISSING_ID.encode(), _HEALTHY_ID.encode()]

    def eval(self, _script, _numkeys, _prefix, _retention, _operation, application_id, _subject, _projection):
        if application_id == _MISSING_ID:
            return [b"content_missing"]
        return [b"ok", json.dumps({
            "id": _HEALTHY_ID, "status": "pending", "version": 1, "submitted_ms": 90_000,
        })]


def test_pending_list_keeps_healthy_application_when_one_content_key_disappears(caplog):
    staging = StaffApplicationStagingRepository(_PendingRedis())
    with caplog.at_level(logging.WARNING):
        records = staging.list("pending")
    assert [record.id for record in records] == [_HEALTHY_ID]
    assert f"application_id={_MISSING_ID}" in caplog.text
    assert _HEALTHY_ID not in caplog.text
    with pytest.raises(StaffApplicationStagingError, match="^staff_application_content_missing$"):
        staging.get(_MISSING_ID)


@pytest.mark.parametrize(
    ("error_class", "message_prefix", "reason"),
    [
        (NoPermissionError, "", "NOPERM"),
        (ResponseError, "ACL failure in script: ", "NOPERM"),
        (AuthenticationError, "", "authentication_failed"),
        (TimeoutError, "", "timeout"),
        (ConnectionError, "", "connection_failed"),
        (ResponseError, "", "redis_error"),
    ],
)
def test_list_read_logs_only_safe_redis_error_fields_and_propagates_failure(
    error_class, message_prefix, reason, caplog,
):
    raw_message = "TEST-PASSWORD TEST-LINE-ID TEST-APPLICATION-PAYLOAD"

    class _BrokenRedis(_PendingRedis):
        def eval(self, *_args):
            raise error_class(message_prefix + raw_message)

    staging = StaffApplicationStagingRepository(_BrokenRedis())
    with caplog.at_level(logging.WARNING):
        with pytest.raises(StaffApplicationStagingError, match="^staff_application_redis_unavailable$"):
            staging.list("pending")
    assert any(
        record.getMessage().endswith(f"method=eval exception={error_class.__name__} reason={reason}")
        for record in caplog.records
    )
    assert all(record.exc_info is None for record in caplog.records)
    assert not any(secret in caplog.text for secret in raw_message.split())
    assert _MISSING_ID not in caplog.text
