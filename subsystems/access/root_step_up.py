"""Consume a root TOTP step before scheduling privileged maintenance."""

from datetime import datetime, timezone

import pymysql

from subsystems.access import authentication_session as auth
from subsystems.access.totp import EncryptedTotpSecret, verify_totp

_SOURCE = "ubuntu_update_apply"


def consume_root_totp(connect: auth.ConnectionFactory, principal: auth.AdminPrincipal, code: str) -> str:
    """Serialize attempts and share the factor replay counter with normal login."""
    connection = connect()
    transaction = auth.AccessControlUnitOfWork(connection)
    committed = False
    try:
        transaction.__enter__()
        with connection.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute(
                """SELECT u.id, u.username, u.enabled, u.access_control_version
                   FROM admin_root_account r JOIN admin_users u ON u.id=r.admin_user_id
                   WHERE r.singleton_key=1 FOR UPDATE"""
            )
            root = cursor.fetchone()
            if not root or not root["enabled"] or root["id"] != principal.id or (
                root["access_control_version"] != principal.access_control_version
            ):
                return "forbidden"
            subject = str(root["username"])
            if auth._is_rate_limited(cursor, subject, _SOURCE):
                return "rate_limited"

            factor = auth._active_factor_for_user(cursor, root["id"])
            outcome = "failed"
            if factor:
                cipher = auth.totp_cipher_from_environment()
                secret = cipher.decrypt(EncryptedTotpSecret(
                    ciphertext=factor["seed_ciphertext"],
                    key_version=factor["encryption_key_version"],
                ))
                match = verify_totp(secret=secret, code=code, now=datetime.now(timezone.utc))
                if match is not None:
                    previous = factor["last_successful_step"]
                    if previous is not None and previous >= match.matched_step:
                        outcome = "mfa_replay"
                    else:
                        cursor.execute(
                            "UPDATE admin_totp_factors SET last_successful_step=%s WHERE id=%s",
                            (match.matched_step, factor["id"]),
                        )
                        outcome = "succeeded"
            auth._record_login_attempt(cursor, subject, _SOURCE, outcome)
        transaction.commit()
        committed = True
        return outcome
    finally:
        try:
            if not committed:
                transaction.rollback()
        finally:
            connection.close()
