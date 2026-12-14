import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from redis import Redis
from redis.connection import ConnectionPool
from redis.exceptions import NoPermissionError

from infrastructure.redis.staff_application_staging_repository import (
    MAX_PAYLOAD_BYTES,
    PREFIX,
    RETENTION_MS,
    StaffApplicationStagingError,
    StaffApplicationStagingRepository,
)

_REPO_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "deploy").is_dir())
_ACL_SOURCES = (
    ("deploy/registration/redis-entrypoint.sh", "#${%s_hash}"),
    ("deploy/linux/configs/redis-registration-users.acl.tmpl", "#@%s@"),
)


def _deployment_acl_rules(source, role):
    relative_path, placeholder_format = source
    placeholder = placeholder_format % (role if source == _ACL_SOURCES[0] else role.upper())
    prefix = f"user registration-{role} "
    rule_line, = (
        line.removeprefix(prefix)
        for line in (_REPO_ROOT / relative_path).read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    )
    rules = re.findall(r"\([^)]*\)|\S+", rule_line)
    assert rules.count(placeholder) == 1
    return tuple("#TEST_CREDENTIAL" if rule == placeholder else rule for rule in rules)


@pytest.mark.parametrize("role", ("intake", "admin"))
def test_registration_acl_matches_between_docker_and_ubuntu(role):
    assert _deployment_acl_rules(_ACL_SOURCES[0], role) == _deployment_acl_rules(_ACL_SOURCES[1], role)


@contextmanager
def _registration_role(staging, role):
    username, secret = f"test-staff-{role}-{uuid4().hex}", uuid4().hex
    rules = _deployment_acl_rules(_ACL_SOURCES[0], role)
    staging.redis.execute_command(
        "ACL", "SETUSER", username, *(f">{secret}" if rule == "#TEST_CREDENTIAL" else rule for rule in rules)
    )
    try:
        root_pool = staging.redis.connection_pool
        with Redis.from_pool(ConnectionPool(
            connection_class=root_pool.connection_class,
            **(root_pool.connection_kwargs | {"username": username, "password": secret}),
        )) as connection:
            yield StaffApplicationStagingRepository(connection)
    finally:
        staging.redis.execute_command("ACL", "DELUSER", username)


@pytest.fixture
def staging():
    socket = os.environ.get("STAFF_APPLICATION_REDIS_TEST_SOCKET")
    if not socket and not os.environ.get("STAFF_APPLICATION_REDIS_TEST_PORT"):
        pytest.skip("requires dedicated disposable staff application Redis")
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


def test_intake_acl_can_replay_elapsed_receipt_without_delete_permission(staging, payload):
    with _registration_role(staging, "intake") as public:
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
        for key_to_check in (f"{PREFIX}content:{saved.id}", f"registration:passbook:data:test-{uuid4().hex}"):
            with pytest.raises(NoPermissionError):
                public.redis.delete(key_to_check)


def test_admin_acl_allows_full_staff_application_review_lifecycle(staging, payload):
    with _registration_role(staging, "intake") as intake, _registration_role(staging, "admin") as review:
        assert review.count_pending() == 0
        assert review.list("pending") == review.list("processed") == ()
        approved = intake.submit("U-test-acl-approved", str(uuid4()), payload)
        rejected = intake.submit("U-test-acl-rejected", str(uuid4()), payload)
        expired = intake.submit("U-test-acl-expired", str(uuid4()), payload)
        assert review.count_pending() == 3
        assert {(item.id, item.status) for item in review.list("pending")} == {
            (approved.id, "pending"), (rejected.id, "pending"), (expired.id, "pending"),
        }

        summary = review.get(approved.id, include_payload=False)
        detail = review.get(approved.id, include_payload=True)
        assert summary is not None and summary.name == payload["profile"]["name"]
        assert summary.payload is None and summary.line_user_id is None
        assert detail is not None and detail.payload == payload and detail.line_user_id == "U-test-acl-approved"

        claim = review.claim(approved.id, approved.version, "approval-first")
        assert claim.status == "approving" and claim.payload == payload
        assert review.processing_ids() == (approved.id,)
        assert review.count_pending() == 2
        assert (approved.id, "approving") in {(item.id, item.status) for item in review.list("pending")}

        released = review.release(approved.id, "approval-first")
        assert released.status == "pending" and released.version == claim.version + 1
        assert review.count_pending() == 3
        assert review.processing_ids() == ()
        review.claim(approved.id, released.version, "approval-after-release")
        completed = review.complete(approved.id, "approval-after-release", "UN-TEST")
        assert completed.status == "approved" and completed.approved_union_no == "UN-TEST"

        decision = review.reject(rejected.id, rejected.version, "資格不符")
        assert decision.status == "rejected" and decision.reason == "資格不符"
        _deadline_passed(staging, expired.id)
        assert review.expire_due() == 1
        assert review.count_pending() == 0 and review.list("pending") == ()
        processed = {item.id: item for item in review.list("processed")}
        assert {id_: item.status for id_, item in processed.items()} == {
            approved.id: "approved", rejected.id: "rejected", expired.id: "expired",
        }
        assert all(item.payload is None and item.line_user_id is None for item in processed.values())

        # Review may access registration and staff applications, not other keyspaces.
        assert review.redis.get("registration:ready") == staging.redis.get("registration:ready")
        for key in ("registration-other:acl-test", "staff_application_other:acl-test"):
            with pytest.raises(NoPermissionError):
                review.redis.get(key)
            with pytest.raises(NoPermissionError):
                review.redis.set(key, "test")
