"""Focused Access Session policy checks without sleeping or touching MySQL."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from subsystems.access import authentication_session


def test_session_expiry_ignores_idle_elapsed_time_before_absolute_deadline() -> None:
    issued_at = datetime(2026, 9, 5, 9, 0, tzinfo=timezone.utc)
    absolute = issued_at + timedelta(hours=8)

    assert authentication_session._session_expiry(
        issued_at + timedelta(minutes=31), absolute
    ) == absolute


def test_session_queries_keep_revocation_enabled_and_absolute_guards() -> None:
    source = Path(authentication_session.__file__).read_text(encoding="utf-8")

    assert "s.revoked_at IS NULL" in source
    assert "u.enabled=TRUE" in source
    assert "s.absolute_expires_at > UTC_TIMESTAMP()" in source
    assert "s.expires_at > UTC_TIMESTAMP()" not in source


def test_get_and_refresh_skip_fresh_writes_and_keep_the_absolute_deadline() -> None:
    state = _SessionState()
    principal = authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    assert principal is not None and principal.access_control_version == 3
    state.now += timedelta(seconds=299)
    assert authentication_session.renew_admin_session(
        "session-token", connection_factory=state.connect, session_minutes=30,
    ) == state.absolute
    assert state.total_writes == 0
    assert all(conn.begins == conn.commits == 0 and conn.closed for conn in state.connections)

    state.now += timedelta(seconds=1)
    assert authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    assert state.total_writes == 1 and state.last_seen == state.now
    assert state.connections[-1].commits == 1
    assert authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    assert state.total_writes == 1 and state.connections[-1].begins == 0


@pytest.mark.parametrize("legacy", ["missing-last-seen", "old-expiry"])
def test_legacy_metadata_updates_once_without_extending_absolute_expiry(legacy) -> None:
    state = _SessionState()
    if legacy == "missing-last-seen":
        state.last_seen = None
    else:
        state.expiry = state.now - timedelta(minutes=5)
    assert authentication_session.renew_admin_session(
        "session-token", connection_factory=state.connect, session_minutes=30,
    ) == state.absolute == state.expiry
    assert state.total_writes == 1


@pytest.mark.parametrize("action", ["revoked", "disabled", "absolute-expiry"])
def test_get_and_refresh_reject_ineligible_sessions_without_a_write(action) -> None:
    state = _SessionState()
    assert authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    if action == "revoked":
        state.revoked = True
    elif action == "disabled":
        state.enabled = False
    else:
        state.now = state.absolute
    assert authentication_session.get_admin_session("session-token", connection_factory=state.connect) is None
    assert authentication_session.renew_admin_session(
        "session-token", connection_factory=state.connect, session_minutes=30,
    ) is None
    assert state.total_writes == 0


def test_fresh_request_reads_latest_role_and_version_without_cache() -> None:
    state = _SessionState()
    assert authentication_session.get_admin_session("session-token", connection_factory=state.connect).role == "system_admin"
    state.role, state.version = "line_viewer", 4
    principal = authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    assert (principal.role, principal.access_control_version) == ("line_viewer", 4)
    assert state.total_writes == 0


@pytest.mark.parametrize("revoked_during_touch", [False, True])
def test_losing_touch_rechecks_current_eligibility_without_duplicate_commit(revoked_during_touch) -> None:
    state = _SessionState()
    state.now += timedelta(minutes=5)
    def concurrent_change():
        if revoked_during_touch:
            state.revoked = True
        else:
            state.last_seen = state.now

    state.before_touch = concurrent_change
    result = authentication_session.get_admin_session("session-token", connection_factory=state.connect)
    assert (result is None) is revoked_during_touch
    conn = state.connections[0]
    assert state.total_writes == conn.begins == conn.rollbacks == 1
    assert conn.commits == 0 and len(conn.queries) == 3


class _SessionState:
    def __init__(self):
        self.now = datetime(2026, 9, 5, 9)
        self.absolute = self.now + timedelta(hours=8)
        self.expiry = self.absolute
        self.last_seen = self.now
        self.revoked = False
        self.enabled = True
        self.role = "system_admin"
        self.version = 3
        self.before_touch = None
        self.connections = []
        self.total_writes = 0

    def connect(self):
        conn = _SessionConnection(self)
        self.connections.append(conn)
        return conn

    def valid(self):
        return not self.revoked and self.enabled and self.now < self.absolute

    def due(self):
        return self.last_seen is None or self.now - self.last_seen >= timedelta(minutes=5) or self.expiry < self.absolute


class _SessionConnection:
    def __init__(self, state: _SessionState):
        self.state = state
        self.queries = []
        self.begins = self.commits = self.rollbacks = 0
        self.closed = False
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, parameters):
        self.queries.append(query)
        assert parameters == (authentication_session._token_hash("session-token"),)
        assert "s.revoked_at IS NULL" in query and "u.enabled=TRUE" in query
        assert "s.absolute_expires_at > UTC_TIMESTAMP()" in query
        assert "s.expires_at > UTC_TIMESTAMP()" not in query
        assert "INTERVAL 300 SECOND" in query
        if query.lstrip().startswith("UPDATE"):
            self.state.total_writes += 1
            assert "SET s.expires_at=s.absolute_expires_at" in query
            if self.state.before_touch:
                self.state.before_touch()
            if self.state.valid() and self.state.due():
                self.state.last_seen, self.state.expiry = self.state.now, self.state.absolute
                self.rowcount = 1

    def fetchone(self):
        state = self.state
        if not state.valid():
            return None
        return dict(id=1, username="test-user", display_name="Test", role=state.role,
            access_control_version=state.version, last_seen_at=state.last_seen,
            expires_at=state.expiry, absolute_expires_at=state.absolute, touch_due=state.due())

    def begin(self):
        self.begins += 1

    def cursor(self, *_args):
        return self

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True
