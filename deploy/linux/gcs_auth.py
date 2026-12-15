"""Short-lived, purpose-scoped Google credentials for native backup."""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric import rsa

TOKEN_HOST = "oauth2.googleapis.com"
TOKEN_PATH = "/token"
TOKEN_URL = f"https://{TOKEN_HOST}{TOKEN_PATH}"
SCOPES = {
    "upload": "https://www.googleapis.com/auth/devstorage.read_write",
    "restore": "https://www.googleapis.com/auth/devstorage.read_only",
    "drive_upload": "https://www.googleapis.com/auth/drive.file",
}
_LIMIT = 65536


class CredentialsError(ValueError):
    """Safe diagnostic; never includes credential material."""


@dataclass(frozen=True)
class ServiceAccount:
    email: str = field(repr=False)
    key_id: str = field(repr=False)
    key: rsa.RSAPrivateKey = field(repr=False)


def _private_read(path):
    path = Path(path).absolute()
    if ".." in path.parts or any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("invalid credential path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("not private")
        raw = stream.read(_LIMIT + 1)
    if not raw or len(raw) > _LIMIT:
        raise ValueError("invalid length")
    return raw


def service_account_contents(path):
    """Return exactly the bytes validated for the credential installer."""
    try:
        raw = _private_read(path)
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("type") != "service_account"
                or data.get("token_uri") != TOKEN_URL):
            raise ValueError
        email, key_id = data["client_email"], data["private_key_id"]
        if (not re.fullmatch(r"[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+", email)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key_id)):
            raise ValueError
        pem = data["private_key"].encode("ascii")
        if not re.fullmatch(rb"-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----\r?\n"
                            rb"[A-Za-z0-9+/=\r\n]+-----END \1-----\r?\n?", pem):
            raise ValueError
        return raw, email, key_id, pem
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise CredentialsError("invalid service account file; expected root-owned regular 0600 service account JSON") from None


def validate_service_account_file(path):
    """Validate file permissions and credential envelope without exposing or loading the signing key."""
    service_account_contents(path)


def load_service_account(path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    _, email, key_id, pem = service_account_contents(path)
    try:
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
            raise ValueError
        return ServiceAccount(email, key_id, key)
    except Exception:
        raise CredentialsError("invalid service account file; expected root-owned regular 0600 service account JSON") from None


def _encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def _assertion(account, purpose, now):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT", "kid": account.key_id}
    claims = {"iss": account.email, "scope": SCOPES[purpose], "aud": TOKEN_URL,
              "iat": now, "exp": now + 300}
    message = b".".join(_encode(json.dumps(v, separators=(",", ":")).encode()) for v in (header, claims))
    sig = account.key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return b".".join((message, _encode(sig))).decode("ascii")


def load_token_file(path):
    try:
        token = _private_read(path).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", token):
            raise ValueError
        return token
    except Exception:
        raise CredentialsError("invalid access token file; expected root-owned regular 0600 token file") from None


def access_token(account, *, purpose, connect=http.client.HTTPSConnection, clock=time.time):
    if purpose not in SCOPES:
        raise CredentialsError("unrecognized token purpose")
    connection = None
    try:
        body = urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": _assertion(account, purpose, int(clock())),
        })
        # Direct TLS to a fixed host: no proxy env or redirect handling.
        connection = connect(TOKEN_HOST, 443, timeout=10)
        connection.request("POST", TOKEN_PATH, body=body,
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError
        raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise ValueError
        payload = json.loads(raw)
        token = payload["access_token"]
        expires = payload["expires_in"]
        if (payload["token_type"].lower() != "bearer" or type(expires) is not int
                or not 0 < expires <= 3600
                or not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", token)):
            raise ValueError
        return token
    except Exception:
        raise CredentialsError("Google token exchange failed") from None
    finally:
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass
