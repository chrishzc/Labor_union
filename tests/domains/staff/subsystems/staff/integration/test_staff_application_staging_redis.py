import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from redis import Redis
from redis.exceptions import ResponseError

from infrastructure.redis.staff_application_staging_repository import (
    MAX_PAYLOAD_BYTES,
    PREFIX,
    RETENTION_MS,
    StaffApplicationStagingError,
    StaffApplicationStagingRepository,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("STAFF_APPLICATION_REDIS_TEST_SOCKET")
    and not os.environ.get("STAFF_APPLICATION_REDIS_TEST_PORT"),
    reason="requires dedicated disposable staff application Redis",
)


@pytest.fixture
def staging():
    socket = os.environ.get("STAFF_APPLICATION_REDIS_TEST_SOCKET")
    if socket:
        connection = Redis(unix_socket_path=socket, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
    else:
        port = int(os.environ["STAFF_APPLICATION_REDIS_TEST_PORT"])
        assert port != 6379
        connection = Redis(host="127.0.0.1", port=port, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
    assert connection.ping()
    assert not list(connection.scan_iter(match=PREFIX + "*"))
    try:
        yield StaffApplicationStagingRepository(connection)
    finally:
        keys = list(connection.scan_iter(match=PREFIX + "*"))
        if keys:
            connection.delete(*keys)
        connection.close()


@pytest.fixture
def payload():
    return {
        "profile": {"name": "合成申請", "identity_card": "TEST123456"},
        "bank": {"account_no": "0000009876"},
        "preferences": {"notes": "合成私密備註"},
    }


def test_one_application_and_original_submission_receipt(staging, payload):
    line_user_id, submission = f"U-test-{uuid4().hex}", str(uuid4())
    with ThreadPoolExecutor(max_workers=4) as pool:
        attempts = list(pool.map(lambda _: staging.submit(line_user_id, submission, payload), range(4)))
    saved = attempts[0]
    assert all(attempt == saved for attempt in attempts)
    assert saved.version == 1 and saved.status == "pending"
    assert staging.count_pending() == 1
    assert saved.name is None and saved.payload is None and saved.line_user_id is None
    assert staging.current(line_user_id, submission) == saved
    assert staging.current("U-wrong", submission) is None
    with pytest.raises(StaffApplicationStagingError, match="submission_conflict"):
        staging.submit("U-wrong", submission, payload)

    changed = {**payload, "profile": {"name": "不同資料"}}
    with pytest.raises(StaffApplicationStagingError, match="submission_conflict"):
        staging.submit(line_user_id, submission, changed)
    with pytest.raises(StaffApplicationStagingError, match="active_conflict"):
        staging.submit(line_user_id, str(uuid4()), changed)
    alias = str(uuid4())
    with pytest.raises(StaffApplicationStagingError, match="active_conflict"):
        staging.submit(line_user_id, alias, payload)
    assert not staging.redis.exists(f"{PREFIX}submission:{alias}")

    summary, = staging.list()
    assert summary.name == payload["profile"]["name"]
    assert summary.bank_account_masked == "****9876"
    assert summary.payload is None and summary.line_user_id is None
    detail = staging.get(saved.id)
    assert detail is not None and detail.payload == payload and detail.line_user_id == line_user_id


def test_claim_is_compared_once_and_replays_only_the_same_claim(staging, payload):
    submission = str(uuid4())
    saved = staging.submit("U-test", submission, payload)

    def attempt(operation):
        try:
            return staging.claim(saved.id, 1, operation)
        except StaffApplicationStagingError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(attempt, ("first-claim", "second-claim")))
    assert results.count("staff_application_stale") == 1
    claim, = (value for value in results if not isinstance(value, str))
    assert claim.version == 2 and claim.status == "approving"
    assert claim.payload == payload and claim.claim_id is not None
    assert staging.redis.pttl(f"{PREFIX}content:{saved.id}") == -1
    assert staging.processing_ids() == (saved.id,)
    assert staging.count_pending() == 0
    assert staging.claim(saved.id, 1, claim.claim_id) == claim
    with pytest.raises(StaffApplicationStagingError, match="stale"):
        staging.reject(saved.id, 2, "handled")
    with pytest.raises(StaffApplicationStagingError, match="stale"):
        staging.complete(saved.id, "another-claim", "UN-TEST")

    completed = staging.complete(saved.id, claim.claim_id, "UN-TEST")
    assert completed.status == "approved" and completed.version == 3
    assert completed.approved_union_no == "UN-TEST"
    assert staging.complete(saved.id, claim.claim_id, "UN-TEST") == completed
    assert staging.claim(saved.id, 1, claim.claim_id) == completed
    assert staging.current("U-test", submission) == completed
    assert staging.current("U-test") is None
    assert staging.processing_ids() == ()
    assert staging.list("processed") == (completed,)
    assert not staging.redis.exists(f"{PREFIX}content:{saved.id}")
    meta = staging.redis.get(f"{PREFIX}meta:{saved.id}")
    assert all(secret not in meta for secret in ("U-test", "0000009876", "TEST123456", "合成申請", "合成私密備註"))
    assert 0 < staging.redis.pttl(f"{PREFIX}meta:{saved.id}") <= RETENTION_MS


def test_reject_purges_payload_and_does_not_create_new_submission_on_replay(staging, payload):
    submission = str(uuid4())
    saved = staging.submit("U-test", submission, payload)
    with pytest.raises(StaffApplicationStagingError, match="stale"):
        staging.reject(saved.id, 2, "未進入審查")
    result = staging.reject(saved.id, 1, "資格不符")
    assert (result.status, result.version, result.reason) == ("rejected", 2, "資格不符")
    assert staging.submit("U-test", submission, payload) == result
    assert result.name is None and result.bank_account_masked is None and result.payload is None
    assert not staging.redis.exists(f"{PREFIX}content:{saved.id}")
    assert staging.submit("U-test", str(uuid4()), payload).id != saved.id


def _deadline_passed(staging, id_):
    # Move the fixture's deadline in its isolated Redis; no waiting 14 days.
    key = f"{PREFIX}meta:{id_}"
    data = json.loads(staging.redis.get(key))
    data["expires_ms"] = 1
    staging.redis.set(key, json.dumps(data))
    if data["status"] == "pending":
        staging.redis.zadd(PREFIX + "deadlines", {id_: 1})


def test_expiry_scrubs_pending_but_preserves_claim_until_known_rollback(staging, payload):
    expired = staging.submit("U-pending", str(uuid4()), payload)
    assert 0 < staging.redis.pttl(f"{PREFIX}content:{expired.id}") <= RETENTION_MS
    _deadline_passed(staging, expired.id)
    assert staging.count_pending() == 0
    before = staging.redis.get(f"{PREFIX}meta:{expired.id}")
    assert staging.list() == ()
    pending = staging.get(expired.id)
    assert pending is not None and pending.status == "expired"
    assert staging.redis.get(f"{PREFIX}meta:{expired.id}") == before
    assert staging.expire_due() == 1
    result = staging.get(expired.id)
    assert result is not None and result.status == "expired"
    assert not staging.redis.exists(f"{PREFIX}content:{expired.id}")

    item = staging.submit("U-processing", str(uuid4()), payload)
    staging.claim(item.id, 1, "durable-attempt")
    _deadline_passed(staging, item.id)
    held = staging.get(item.id)
    assert held is not None and held.payload == payload
    with pytest.raises(StaffApplicationStagingError, match="stale"):
        staging.release(item.id, "old-attempt")
    refreshed = staging.release(item.id, "durable-attempt")
    assert refreshed.status == "expired" and refreshed.payload is None
    assert not staging.redis.exists(f"{PREFIX}content:{item.id}")


def test_confirmed_rollback_restores_pending_with_fresh_version(staging, payload):
    item = staging.submit("U-test", str(uuid4()), payload)
    staging.claim(item.id, 1, "first-attempt")
    released = staging.release(item.id, "first-attempt")
    assert released.status == "pending" and released.version == 3
    assert staging.count_pending() == 1
    assert 0 < staging.redis.pttl(f"{PREFIX}content:{item.id}") <= RETENTION_MS
    with pytest.raises(StaffApplicationStagingError, match="stale"):
        staging.claim(item.id, 1, "first-attempt")
    assert staging.claim(item.id, 3, "next-attempt").payload == payload


def test_payload_limit_uses_utf8_bytes(staging, payload):
    large = {**payload, "preferences": {"notes": "測" * (MAX_PAYLOAD_BYTES // 2)}}
    with pytest.raises(StaffApplicationStagingError, match="payload_too_large"):
        staging.submit("U-large", str(uuid4()), large)
    assert staging.list() == ()



def test_intake_acl_can_replay_elapsed_receipt_without_delete_permission(staging, payload, monkeypatch):
    from redis.connection import ConnectionPool

    import infrastructure.redis.staff_application_staging_repository as module

    config = Path("deploy/registration/redis-entrypoint.sh").read_text(encoding="utf-8")
    line = next(line for line in config.splitlines() if line.startswith("user registration-intake "))
    rules = re.findall(r"\([^)]*\)|\S+", line.removeprefix("user registration-intake "))
    username, secret = "test-staff-intake-" + uuid4().hex, uuid4().hex
    rules = [f">{secret}" if rule == "#${intake_hash}" else rule for rule in rules]
    staging.redis.execute_command("ACL", "SETUSER", username, *rules)
    root_pool = staging.redis.connection_pool
    intake_connection = Redis.from_pool(ConnectionPool(
        connection_class=root_pool.connection_class,
        **(root_pool.connection_kwargs | {"username": username, "password": secret}),
    ))
    try:
        monkeypatch.setattr(module, "RETENTION_MS", 250)
        public = StaffApplicationStagingRepository(intake_connection)
        subject, key = "U-test-acl-staff", str(uuid4())
        saved = public.submit(subject, key, payload)
        assert saved.status == "pending"
        meta_key = f"{PREFIX}meta:{saved.id}"
        raw = json.loads(staging.redis.get(meta_key))
        raw["expires_ms"] = 1
        staging.redis.set(meta_key, json.dumps(raw), px=10_000)
        replay = public.submit(subject, key, payload)
        assert replay.status == "expired" and replay.version == saved.version + 1
        assert json.loads(staging.redis.get(meta_key))["status"] == "pending"
        for key_to_check in (f"{PREFIX}content:{saved.id}", "registration:passbook:data:test"):
            with pytest.raises(ResponseError, match="permission"):
                staging.redis.execute_command("ACL", "DRYRUN", username, "DEL", key_to_check)
    finally:
        intake_connection.close()
        staging.redis.execute_command("ACL", "DELUSER", username)
