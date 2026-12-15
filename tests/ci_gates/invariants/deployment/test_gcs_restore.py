"""GCS recovery must admit an exact receipt, not latest contents or unchecked writes."""
import base64
import hashlib
import io
import json
import os
import re
import runpy
import argparse
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

LINUX = Path(__file__).resolve().parents[4] / "deploy/linux"
sys.path.insert(0, str(LINUX))
import gcs_auth as auth
import gcs_restore_stage as stage
import native_restore

uploader = runpy.run_path(str(LINUX / "bin/union-backup-upload"))


class Response(io.BytesIO):
    def __init__(self, status, payload):
        super().__init__(payload)
        self.status = status


def connector(status, payload, requests):
    class Connection:
        def __init__(self, host, port, timeout):
            self.host = host
            assert port == 443 and timeout > 0

        def request(self, method, endpoint, **kwargs):
            requests.append((self.host, method, endpoint, kwargs))

        def getresponse(self):
            return Response(status, payload)

        def close(self):
            pass
    return Connection


def decode(fragment):
    raw = fragment.encode()
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


@pytest.fixture
def sa():
    return auth.ServiceAccount("example@example.iam.gserviceaccount.com", "keyid",
                               rsa.generate_private_key(public_exponent=65537, key_size=2048))


@pytest.mark.parametrize("purpose", ["restore", "upload", "drive_upload"])
def test_rs256_and_fixed_endpoint(sa, purpose):
    req = []
    connect = connector(200, b'{"token_type":"Bearer","expires_in":3599,"access_token":"mock-token"}', req)
    assert auth.access_token(sa, purpose=purpose, connect=connect, clock=lambda: 42) == "mock-token"
    [(host, method, endpoint, kwargs)] = req
    assert (host, method, endpoint) == ("oauth2.googleapis.com", "POST", "/token")
    h, c, sig = parse_qs(kwargs["body"])["assertion"][0].split(".")
    assert json.loads(decode(h)) == {"alg": "RS256", "typ": "JWT", "kid": "keyid"}
    claims = json.loads(decode(c))
    assert claims == {"iss": sa.email, "iat": 42, "exp": 342, "aud": auth.TOKEN_URL, "scope": auth.SCOPES[purpose]}
    if purpose == "drive_upload":
        assert claims["scope"] == "https://www.googleapis.com/auth/drive.file"
    sa.key.public_key().verify(decode(sig), (h + "." + c).encode(), padding.PKCS1v15(), hashes.SHA256())


@pytest.mark.parametrize("status", [302, 401, 500])
def test_oauth_rejects_without_reporting_body(sa, status):
    req = []
    with pytest.raises(auth.CredentialsError, match="Google token exchange failed") as caught:
        auth.access_token(sa, purpose="restore", connect=connector(status, b"credential secret", req))
    assert len(req) == 1 and "credential secret" not in str(caught.value)


def test_no_symlink_or_non_private_file(tmp_path):
    regular = tmp_path / "token"
    regular.write_bytes(b"mock-token")
    regular.chmod(0o644)
    with pytest.raises(auth.CredentialsError):
        auth.load_token_file(regular)
    regular.chmod(0o600)
    link = tmp_path / "alias"
    link.symlink_to(regular)
    with pytest.raises(auth.CredentialsError):
        auth.load_token_file(link)
    if os.geteuid() == 0:
        assert auth.load_token_file(regular) == "mock-token"
    else:
        with pytest.raises(auth.CredentialsError):
            auth.load_token_file(regular)


@pytest.mark.parametrize("status, raw, manifest_ok, ok", [
    (200, b"data", True, True), (412, b"data", True, False),
    (200, b"bad!", True, False), (200, b"data-extra", True, False),
    (200, b"data", False, False),
])
def test_fixed_receipt_stages_only_verified_data(tmp_path, monkeypatch, status, raw, manifest_ok, ok):
    root = tmp_path / "staging"
    root.mkdir(mode=0o700)
    config, receipt = tmp_path / "config", tmp_path / "receipt"
    config.write_text('{"bucket":"mock-bucket","prefix":"protected"}')
    archive = "verified.backup"
    digest = hashlib.sha256(b"data").hexdigest()
    receipt.write_text(json.dumps({"status":"verified_upload","bucket":"mock-bucket",
        "object":"protected/" + archive,"generation":"314159","bytes":4,"local_sha256":digest}))
    read = []
    req = []
    monkeypatch.setattr(auth, "load_token_file", lambda path: "mock")
    def verify(p, k):
        assert p.read_bytes() == b"data" and k == b"key"
        if not manifest_ok:
            raise ValueError("invalid key")
    backend = {"readonly": lambda path: path.open("rb"), "BACKUP_NAME": re.compile(r"verified[.]backup"),
        "checked_path": lambda path, **_: path, "read_key": lambda p: read.append(p) or b"key", "verify": verify}
    plan = stage.plan(receipt=receipt, remote_config=config, service_account_path=None,
        token_path=Path("token"), uploader=uploader, backend=backend)
    assert plan.sha256 == digest and list(root.iterdir()) == [] and read == [] and req == []
    def exercise():
        with stage.staged_archive(plan, staging_root=root, backup_key_file=Path("key"),
            uploader=uploader, backend=backend, media_connect=connector(status, raw, req)) as p:
            assert p.read_bytes() == b"data" and p.stat().st_mode & 0o777 == 0o600
    if ok:
        exercise()
    else:
        with pytest.raises(ValueError, match="restore not started"):
            exercise()
    assert list(root.iterdir()) == []
    [(host, method, endpoint, kwargs)] = req
    assert (host, method) == ("storage.googleapis.com", "GET")
    assert parse_qs(urlsplit(endpoint).query) == {"alt":["media"],"generation":["314159"],"ifGenerationMatch":["314159"]}



class RootOwnedCredential:
    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def fstat(fd):
        info = os.fstat(fd)
        return type("CredentialStat", (), {"st_mode": info.st_mode, "st_uid": 0})()


@pytest.mark.parametrize("bad", ["wrong-mode", "symlink", "wrong-bucket", "both-sources", "confirmation"])
def test_restore_preview_refuses_invalid_source(tmp_path, monkeypatch, capsys, bad):
    token = tmp_path / "recovery-token"
    token.write_text("synthetic-secret-token")
    token.chmod(0o600)
    config = tmp_path / "remote"
    config.write_text('{"bucket":"recovery-bucket","prefix":"backup"}')
    receipt = tmp_path / "receipt"
    receipt.write_text(json.dumps({"status": "verified_upload", "bucket": "recovery-bucket",
                                   "object": "backup/union-20261215T100000Z-aabbccddeeff.backup",
                                   "generation": "314159", "bytes": 8192, "local_sha256": "b" * 64}))
    if bad == "wrong-mode":
        token.chmod(0o644)
    if bad == "symlink":
        alias = token.with_name("symlink")
        alias.symlink_to(token)
        token = alias
    if bad == "wrong-bucket":
        config.write_text('{"bucket":"other-bucket","prefix":"backup"}')
    # Only emulate root ownership here; retain real file-type and mode checks.
    monkeypatch.setattr(auth, "os", RootOwnedCredential())
    parser = argparse.ArgumentParser()
    native_restore.add_restore_arguments(parser)
    cli = ["--restore-receipt", str(receipt), "--remote-config", str(config),
           "--gcs-read-token-file", str(token)]
    if bad == "both-sources":
        with pytest.raises(SystemExit):
            parser.parse_args(cli + ["--backup-file", str(token)])
        return
    if bad == "confirmation":
        cli += ["--confirm-restore", "RESTORE"]
    class Installer:
        HERE = LINUX
        def first_install_preflight(self):
            pytest.fail("preview reached host preflight")
    with pytest.raises(native_restore.RestoreBlocked):
        native_restore.restore(parser.parse_args(cli), {}, Installer())
    assert "synthetic-secret-token" not in capsys.readouterr().err


def test_gcs_preview_is_exact_and_does_not_create_scratch_or_access_network(tmp_path, monkeypatch, capsys):
    config = tmp_path / "remote"
    config.write_text('{"bucket":"recovery-bucket","prefix":"backup"}')
    receipt = tmp_path / "receipt"
    object_name = "backup/union-20261215T100000Z-aabbccddeeff.backup"
    receipt.write_text(json.dumps({"status": "verified_upload", "bucket": "recovery-bucket", "object": object_name,
                                   "generation": "314159", "bytes": 8192, "local_sha256": "b" * 64}))
    token = tmp_path / "recovery-token"
    token.write_text("synthetic-secret-token")
    token.chmod(0o600)
    monkeypatch.setattr(auth, "os", RootOwnedCredential())
    def forbidden(*args, **kwargs):
        pytest.fail("plan performed network, host or scratch operation")
    monkeypatch.setattr(stage.tempfile, "TemporaryDirectory", forbidden)
    monkeypatch.setattr(auth, "access_token", forbidden)
    parser = argparse.ArgumentParser()
    native_restore.add_restore_arguments(parser)
    args = parser.parse_args(["--restore-receipt", str(receipt), "--remote-config", str(config),
                              "--gcs-read-token-file", str(token)])
    installer = type("Installer", (), {"HERE": LINUX, "first_install_preflight": forbidden})
    native_restore.restore(args, {}, installer)
    result = json.loads(capsys.readouterr().out)
    assert result["source"] == {"bucket": "recovery-bucket", "object": object_name,
                                 "generation": "314159", "bytes": 8192, "sha256": "b" * 64}
    assert result["restored"] is False and result["download_verified"] is False
    assert {path.name for path in tmp_path.iterdir()} == {"remote", "receipt", "recovery-token"}
