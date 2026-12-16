from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from subsystems.access import root_step_up
from subsystems.access.authentication_session import AdminPrincipal


@pytest.mark.parametrize(
    ("last_step", "matches", "limited", "expected"),
    [(3, 4, False, "succeeded"), (4, 4, False, "mfa_replay"),
     (5, 4, False, "mfa_replay"), (None, None, False, "failed"),
     (None, 4, True, "rate_limited")],
)
def test_root_factor_is_monotonic_and_rate_limited(monkeypatch, last_step, matches, limited, expected):
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {"id": 1, "username": "root", "enabled": True, "access_control_version": 1}
    cipher = MagicMock()
    monkeypatch.setattr(root_step_up.auth, "_is_rate_limited", lambda *_: limited)
    monkeypatch.setattr(root_step_up.auth, "_active_factor_for_user", lambda *_: {
        "id": 9, "seed_ciphertext": "placeholder", "encryption_key_version": "v1",
        "last_successful_step": last_step,
    })
    monkeypatch.setattr(root_step_up.auth, "totp_cipher_from_environment", lambda: cipher)
    monkeypatch.setattr(root_step_up, "verify_totp", lambda **_: (
        SimpleNamespace(matched_step=matches) if matches is not None else None
    ))
    principal = AdminPrincipal(1, "root", "Root", "system_admin", is_root=True)
    assert root_step_up.consume_root_totp(lambda: connection, principal, "123456") == expected
    statements = [str(call.args[0]) for call in cursor.execute.call_args_list]
    assert any("UPDATE admin_totp_factors" in sql for sql in statements) == (expected == "succeeded")
    assert any("INSERT INTO admin_login_attempts" in sql for sql in statements) == (not limited)
    assert connection.commit.called == (not limited)
    assert connection.rollback.called == limited
    connection.close.assert_called_once()
