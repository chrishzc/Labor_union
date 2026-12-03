"""
File: test_access_control_disposable_mysql_e2e.py
Description: 在明確指定的 disposable MySQL 驗證帳號中心安全狀態與 MFA 登入閉環。
"""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from threading import Barrier
from urllib.parse import parse_qs, urlparse

import pymysql
import pytest
from cryptography.fernet import Fernet

DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    not DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


@pytest.fixture(autouse=True)
def _disposable_access_control_database(monkeypatch):
    """Use an already bootstrapped disposable schema and an ephemeral TOTP encryption key."""
    assert DATABASE is not None and DATABASE.startswith("lu_test_")
    monkeypatch.setenv("ACCESS_CONTROL_TOTP_KEYRING", f"v1:{Fernet.generate_key().decode('ascii')}")
    monkeypatch.setenv("ACCESS_CONTROL_TOTP_ACTIVE_KEY_VERSION", "v1")
    monkeypatch.setenv("ACCESS_CONTROL_ACCOUNT_RECEIPT_HMAC_KEY", base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"))


def test_recent_session_reads_complete_while_mysql_row_is_write_locked() -> None:
    from subsystems.access import authentication_session as auth

    assert os.environ['LABOR_UNION_TEST_MYSQL_HOST'] in {'127.0.0.1', 'localhost'}
    with _connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO admin_users(username,password_hash,display_name,role) "
                "VALUES (%s,'not-a-login-credential','Synthetic session test','line_agent')",
                ("session-read-" + secrets.token_hex(6),),
            )
            account_id = cursor.lastrowid
        connection.commit()
    token = _seed_active_session(account_id)
    key = auth._token_hash(token)
    # Normalize the legacy seed so the first read is already within the throttle.
    assert auth.renew_admin_session(token, connection_factory=_connection, session_minutes=30) is not None

    def read():
        def open_reader():
            conn = _connection()
            with conn.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout=2")
            return conn
        return auth.get_admin_session(token, connection_factory=open_reader)

    with _connection() as locker:
        with locker.cursor() as cursor:
            cursor.execute("SELECT last_seen_at FROM admin_sessions WHERE session_token_hash=%s FOR UPDATE", (key,))
            recent = cursor.fetchone()["last_seen_at"]
        try:
            # A write on any of these distinct connections cannot succeed while
            # the original transaction holds the row's exclusive lock.
            with ThreadPoolExecutor(max_workers=8) as readers:
                principals = list(readers.map(lambda _: read(), range(8)))
            assert all(principal is not None and principal.id == account_id for principal in principals)
            with locker.cursor() as cursor:
                cursor.execute("SELECT last_seen_at FROM admin_sessions WHERE session_token_hash=%s", (key,))
                assert cursor.fetchone()["last_seen_at"] == recent
        finally:
            locker.rollback()

    with _connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE admin_sessions SET last_seen_at=UTC_TIMESTAMP()-INTERVAL 6 MINUTE WHERE session_token_hash=%s",
                (key,),
            )
            cursor.execute("SELECT last_seen_at,absolute_expires_at FROM admin_sessions WHERE session_token_hash=%s", (key,))
            old = cursor.fetchone()
        connection.commit()
    assert read() is not None
    with _connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT last_seen_at,absolute_expires_at FROM admin_sessions WHERE session_token_hash=%s", (key,))
            touched = cursor.fetchone()
            assert touched["last_seen_at"] > old["last_seen_at"]
            assert touched["absolute_expires_at"] == old["absolute_expires_at"]
            cursor.execute("UPDATE admin_users SET enabled=FALSE WHERE id=%s", (account_id,))
        connection.commit()
    assert read() is None
    assert auth.revoke_admin_session(token, connection_factory=_connection)
    with _connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE admin_users SET enabled=TRUE WHERE id=%s", (account_id,))
        connection.commit()
    assert read() is None


def test_account_center_security_transitions_are_atomic_and_root_is_protected(monkeypatch) -> None:
    from subsystems.access import authentication_session

    audit_before = _audit_counts()
    run_id = secrets.token_hex(6)
    root_username = f"root-{run_id}"
    child_username = f"child-{run_id}"
    root, root_secret, root_token = _bootstrap_and_enroll(root_username)
    from api.routes import admin_auth

    assert admin_auth.me(root).data.username == root_username
    assert asyncio.run(admin_auth.logout(f"Bearer {root_token}", root, connection_factory=_connection)).data.logged_out
    assert authentication_session.get_admin_session(root_token, connection_factory=_connection) is None
    replay_challenge = authentication_session.issue_password_login_challenge(
        root_username, "Root-password-123",
        connection_factory=_connection,
    )
    assert isinstance(replay_challenge, authentication_session.PasswordLoginChallenge)
    from subsystems.access.totp import _totp_code

    assert authentication_session.complete_password_login_challenge(
        challenge_id=replay_challenge.challenge_id,
        challenge_token=replay_challenge.challenge_token,
        factor_code=_totp_code(root_secret, _last_factor_step(root.id)),
     connection_factory=_connection) is None
    wrong_factor_challenge = authentication_session.issue_password_login_challenge(
        root_username, "Root-password-123",
        connection_factory=_connection,
    )
    assert isinstance(wrong_factor_challenge, authentication_session.PasswordLoginChallenge)
    assert authentication_session.complete_password_login_challenge(
        challenge_id=wrong_factor_challenge.challenge_id,
        challenge_token=wrong_factor_challenge.challenge_token,
        factor_code="000000",
     connection_factory=_connection) is None
    expired_challenge = authentication_session.issue_password_login_challenge(
        root_username, "Root-password-123",
        connection_factory=_connection,
    )
    assert isinstance(expired_challenge, authentication_session.PasswordLoginChallenge)
    original_now = authentication_session._utc_now_naive
    monkeypatch.setattr(
        authentication_session,
        "_utc_now_naive",
        lambda: expired_challenge.expires_at.replace(tzinfo=None) + timedelta(seconds=1),
    )
    assert authentication_session.complete_password_login_challenge(
        challenge_id=expired_challenge.challenge_id,
        challenge_token=expired_challenge.challenge_token,
        factor_code="000000",
     connection_factory=_connection) is None
    monkeypatch.setattr(authentication_session, "_utc_now_naive", original_now)
    child = authentication_session.create_account_center_user(
        actor=root,
        username=child_username,
        password="Child-password-123",
        display_name="Child",
        reason="E2E create",
        idempotency_key="create-child",
        connection_factory=_connection,
    )
    child_principal, child_secret, child_token = _enroll_and_login(child_username, "Child-password-123")
    assert child_principal.id == child.id

    authentication_session.set_account_center_enabled(
        actor=root, account_id=child.id, enabled=False, reason="E2E disable",
        expected_version=1, idempotency_key="disable-child",
        connection_factory=_connection,
    )
    assert authentication_session.get_admin_session(child_token, connection_factory=_connection) is None
    assert _user_state(child.id) == (False, 2)
    assert authentication_session.issue_password_login_challenge(
        child_username, "Child-password-123", source_identifier="disabled-account-e2e",
        connection_factory=_connection,
    ) is None
    authentication_session.set_account_center_enabled(
        actor=root, account_id=child.id, enabled=True, reason="E2E enable",
        expected_version=2, idempotency_key="enable-child",
        connection_factory=_connection,
    )
    password_reset_token = _seed_active_session(child.id)
    authentication_session.reset_account_center_password(
        actor=root, account_id=child.id, password="Child-password-456", reason="E2E password",
        expected_version=3, idempotency_key="password-child",
        connection_factory=_connection,
    )
    assert authentication_session.get_admin_session(password_reset_token, connection_factory=_connection) is None
    assert authentication_session.issue_password_login_challenge(child_username, "Child-password-123", connection_factory=_connection) is None
    mfa_reset_token = _seed_active_session(child.id)

    authentication_session.reset_account_center_mfa(
        actor=root, account_id=child.id, reason="E2E MFA lost", expected_version=4,
        idempotency_key="mfa-child",
        connection_factory=_connection,
    )
    assert authentication_session.get_admin_session(mfa_reset_token, connection_factory=_connection) is None
    enrollment = authentication_session.issue_password_login_challenge(child_username, "Child-password-456", connection_factory=_connection)
    assert isinstance(enrollment, authentication_session.MfaEnrollmentChallenge)
    with pytest.raises(ValueError, match="root 帳號受保護"):
        authentication_session.set_account_center_enabled(
            actor=root, account_id=root.id, enabled=False, reason="must fail",
            expected_version=1, idempotency_key="root-disable",
            connection_factory=_connection,
        )

    before = _user_state(child.id)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            authentication_session, "_save_account_command_receipt",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("receipt unavailable")),
        )
        with pytest.raises(RuntimeError, match="receipt unavailable"):
            authentication_session.set_account_center_enabled(
                actor=root, account_id=child.id, enabled=False, reason="must rollback",
                expected_version=5, idempotency_key="receipt-rollback",
                connection_factory=_connection,
            )
    assert _user_state(child.id) == before
    for _ in range(5):
        assert authentication_session.issue_password_login_challenge(
            f"unknown-{run_id}", "incorrect-password", source_identifier="e2e-rate-limit",
            connection_factory=_connection,
        ) is None
    with pytest.raises(authentication_session.AdminLoginRateLimitedError):
        authentication_session.issue_password_login_challenge(
            f"unknown-{run_id}", "incorrect-password", source_identifier="e2e-rate-limit",
            connection_factory=_connection,
        )
    assert root_secret
    assert _audit_counts() == audit_before
    _assert_concurrent_receipt_commands(root, run_id)


def _assert_concurrent_receipt_commands(root, run_id: str) -> None:
    from subsystems.access import authentication_session as auth

    create = partial(
        auth.create_account_center_user_with_receipt, connection_factory=_connection,
        actor=root, username=f"concurrent-{run_id}", password="Initial-fixture-password",
        display_name="Concurrent account", reason="Concurrent creation",
        idempotency_key=f"concurrent-create-{run_id}",
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        barrier = Barrier(4, timeout=10)

        def run(command):
            barrier.wait()
            return command()

        same = [pool.submit(run, create) for _ in range(4)]
        created = [future.result(timeout=30) for future in same]
        assert sum(not result.receipt.replayed for result in created) == 1
        assert len({result.account.id for result in created}) == 1
        assert len({result.receipt.receipt_identity for result in created}) == 1
        account_id = created[0].account.id

        reset = partial(
            auth.reset_account_center_password, connection_factory=_connection,
            actor=root, account_id=account_id, password="Updated-fixture-password",
            reason="Concurrent password reset", expected_version=1,
            idempotency_key=f"concurrent-reset-{run_id}",
        )
        same = [pool.submit(run, reset) for _ in range(4)]
        receipts = [future.result(timeout=30) for future in same]
        assert sum(not receipt.replayed for receipt in receipts) == 1
        assert len({receipt.receipt_identity for receipt in receipts}) == 1
        assert _user_state(account_id) == (True, 2)

        conflict_key = f"concurrent-conflict-{run_id}"
        barrier = Barrier(2, timeout=10)
        different = [
            pool.submit(run, partial(create, username=f"{label}-{run_id}", idempotency_key=conflict_key))
            for label in ("left", "right")
        ]
        outcomes = [future.exception(timeout=30) for future in different]
        assert sum(error is None for error in outcomes) == 1
        assert len([error for error in outcomes if isinstance(error, ValueError) and str(error) == "idempotency_key_conflict"]) == 1

    with _connection() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM admin_users WHERE username IN (%s, %s)", (f"left-{run_id}", f"right-{run_id}"))
        assert cursor.fetchone()["count"] == 1


def _bootstrap_and_enroll(username: str):
    from subsystems.access import authentication_session

    password = "Root-password-123"
    root = authentication_session.bootstrap_root_admin(
        username=username, password=password, display_name="Root",
        connection_factory=_connection,
    )
    principal, secret, token = _enroll_and_login(username, password)
    assert principal.id == root.admin_user_id and principal.is_root
    return principal, secret, token


def _enroll_and_login(username: str, password: str):
    from subsystems.access import authentication_session
    from subsystems.access.totp import _totp_code, totp_step

    enrollment = authentication_session.issue_password_login_challenge(username, password, connection_factory=_connection)
    assert isinstance(enrollment, authentication_session.MfaEnrollmentChallenge)
    secret = parse_qs(urlparse(enrollment.provisioning_uri).query)["secret"][0]
    authentication_session.complete_mfa_enrollment(
        challenge_id=enrollment.challenge_id,
        challenge_token=enrollment.challenge_token,
        totp_code=_totp_code(secret, totp_step(datetime.now(timezone.utc))),
        connection_factory=_connection,
    )
    return _login_with_secret(username, password, secret)


def _login_with_secret(username: str, password: str, secret: str, *, step_offset: int = 1):
    from subsystems.access import authentication_session
    from subsystems.access.totp import _totp_code, totp_step

    challenge = authentication_session.issue_password_login_challenge(username, password, connection_factory=_connection)
    assert isinstance(challenge, authentication_session.PasswordLoginChallenge)
    result = authentication_session.complete_password_login_challenge(
        challenge_id=challenge.challenge_id,
        challenge_token=challenge.challenge_token,
        factor_code=_totp_code(secret, totp_step(datetime.now(timezone.utc)) + step_offset),
        connection_factory=_connection,
    )
    assert result is not None
    token, _expires_at, principal = result
    return principal, secret, token


def _connection():
    return pymysql.connect(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE,
        charset="utf8mb4",
        autocommit=False,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _user_state(account_id: int) -> tuple[bool, int]:
    connection = _connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT enabled,access_control_version FROM admin_users WHERE id=%s", (account_id,))
            row = cursor.fetchone()
            assert row is not None
            return bool(row["enabled"]), int(row["access_control_version"])
    finally:
        connection.close()


def _seed_active_session(account_id: int) -> str:
    """Create a bearer-like row only to prove the administration command revokes it."""
    from subsystems.access.authentication_session import _token_hash

    token = secrets.token_urlsafe(32)
    connection = _connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO admin_sessions (
                    admin_user_id, session_token_hash, expires_at, absolute_expires_at, last_seen_at
                ) VALUES (%s,%s,DATE_ADD(UTC_TIMESTAMP(6),INTERVAL 30 MINUTE),
                  DATE_ADD(UTC_TIMESTAMP(6),INTERVAL 8 HOUR),UTC_TIMESTAMP(6))""",
                (account_id, _token_hash(token)),
            )
        connection.commit()
        return token
    finally:
        connection.close()


def _last_factor_step(account_id: int) -> int:
    connection = _connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT last_successful_step FROM admin_totp_factors WHERE admin_user_id=%s", (account_id,)
            )
            row = cursor.fetchone()
            assert row is not None and row["last_successful_step"] is not None
            return int(row["last_successful_step"])
    finally:
        connection.close()


def _audit_counts() -> tuple[int, int]:
    connection = _connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM admin_audit_logs")
            audit_count = int(cursor.fetchone()["count"])
            cursor.execute("SELECT COUNT(*) AS count FROM admin_security_alert_outbox")
            return audit_count, int(cursor.fetchone()["count"])
    finally:
        connection.close()
