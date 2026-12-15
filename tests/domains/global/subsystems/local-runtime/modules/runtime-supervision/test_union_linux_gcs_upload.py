"""Offline checks of the write-once GCS request and authenticated local input."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import runpy
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[7] / "deploy/linux/bin/union-backup-upload"
APP = runpy.run_path(str(SCRIPT))
ARCHIVE = "union-20261213T023000Z-000000000001.backup"
BUCKET = "fixture-backups"
NAME = f"union-encrypted/{ARCHIVE}"
PAYLOAD = b"synthetic-encrypted-backup"


class Response:
    def __init__(self, status, receipt):
        self.status = status
        self.receipt = receipt

    def read(self, maximum):
        return json.dumps(self.receipt).encode()[:maximum]


class FakeHTTPS:
    def __init__(self, response, calls):
        self.response = response
        self.calls = calls
        self.closed = False

    def __call__(self, host, port, timeout):
        assert (host, port, timeout) == ("storage.googleapis.com", 443, 120)
        return self

    def request(self, method, path, *, body, headers):
        self.calls.append((method, path, body.read(), headers))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


@pytest.fixture
def setup(tmp_path):
    tmp_path.chmod(0o700)
    (tmp_path / ARCHIVE).write_bytes(PAYLOAD)
    token_file = tmp_path / "token"
    token_file.write_text("synthetic-fixture-token\n")
    token_file.chmod(0o600)
    calls = []
    verify_calls = []
    fixture_backend = {
        "BACKUP_NAME": re.compile(r"union-[a-zA-Z0-9-]+\.backup\Z"),
        "readonly": lambda path: path.open("rb"),
        "checked_path": lambda path, **kwargs: path,
        "read_key": lambda path: b"fixture-key",
        "verify": lambda path, key: verify_calls.append((path.read_bytes(), key)),
    }
    args = argparse.Namespace(
        root=tmp_path, archive=ARCHIVE, bucket=BUCKET, key_file=tmp_path / "key",
        token_file=token_file, prefix="union-encrypted",
    )
    receipt = {
        "bucket": BUCKET, "name": NAME, "generation": "51",
        "size": str(len(PAYLOAD)), "md5Hash": base64.b64encode(
            hashlib.md5(PAYLOAD, usedforsecurity=False).digest()).decode(),
    }
    return args, fixture_backend, receipt, calls, verify_calls


def test_upload_verifies_local_snapshot_and_provider_receipt(setup):
    args, backend, receipt, calls, verified = setup
    connect = FakeHTTPS(Response(200, receipt), calls)
    out = APP["run"](args, backup=backend, connect=connect)
    assert verified == [(PAYLOAD, b"fixture-key")]
    (method, url, payload, headers), = calls
    assert (method, payload) == ("POST", PAYLOAD)
    parts = urlsplit(url)
    assert parts.path == f"/upload/storage/v1/b/{BUCKET}/o"
    assert parse_qs(parts.query)["ifGenerationMatch"] == ["0"]
    assert parse_qs(parts.query)["name"] == [NAME]
    assert headers["X-Goog-Hash"] == "md5=" + receipt["md5Hash"]
    assert headers["Authorization"] == "Bearer synthetic-fixture-token"
    assert out["local_sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
    assert out["status"] == "verified_upload" and connect.closed


@pytest.mark.parametrize("status", [307, 403, 409, 412])
def test_http_refusal_is_not_retried_or_followed(setup, status):
    args, backend, _, calls, _ = setup
    connect = FakeHTTPS(Response(status, {}), calls)
    with pytest.raises(APP["UploadError"], match="not verified|never overwritten"):
        APP["run"](args, backup=backend, connect=connect)
    assert len(calls) == 1 and connect.closed


@pytest.mark.parametrize(("field", "value"), [("md5Hash", "wrong"), ("size", "0"), ("name", "other")])
def test_unmatched_receipt_is_not_verified(setup, field, value):
    args, backend, receipt, calls, _ = setup
    receipt[field] = value
    with pytest.raises(APP["UploadError"], match="checksum differs"):
        APP["run"](args, backup=backend, connect=FakeHTTPS(Response(200, receipt), calls))


def test_reject_invalid_local_input_before_http(setup):
    args, backend, receipt, calls, _ = setup
    def reject(path, key):
        raise ValueError("fixture integrity failure")
    backend["verify"] = reject
    with pytest.raises(APP["UploadError"], match="local encrypted backup verification failed"):
        APP["run"](args, backup=backend, connect=FakeHTTPS(Response(200, receipt), calls))
    assert calls == []


def test_reject_readable_token_before_http(setup):
    args, backend, receipt, calls, _ = setup
    args.token_file.chmod(0o644)
    with pytest.raises(APP["UploadError"], match="owned 0600"):
        APP["run"](args, backup=backend, connect=FakeHTTPS(Response(200, receipt), calls))
    assert calls == []


class MediaResponse:
    def __init__(self, status, payload):
        from io import BytesIO
        self.status = status
        self.stream = BytesIO(payload)

    def read(self, maximum):
        return self.stream.read(maximum)


class FakeDownload(FakeHTTPS):
    def request(self, method, path, *, headers):
        self.calls.append((method, path, headers))


def configure_fetch(setup, tmp_path):
    args, backend, _, calls, verified = setup
    args.fetch_receipt = tmp_path / "receipt.json"
    args.fetch_receipt.write_text(json.dumps({
        "status": "verified_upload", "bucket": BUCKET, "object": NAME, "generation": "51",
        "bytes": len(PAYLOAD), "local_sha256": hashlib.sha256(PAYLOAD).hexdigest(),
    }))
    args.fetch_receipt.chmod(0o600)
    (args.root / ARCHIVE).unlink()
    return args, backend, calls, verified


def test_fetches_exact_generation_and_verifies_before_publishing(setup, tmp_path):
    args, backend, calls, verified = configure_fetch(setup, tmp_path)

    def verify_private_staging(path, key):
        assert not (args.root / ARCHIVE).exists()
        verified.append((path.read_bytes(), key))

    backend["verify"] = verify_private_staging
    conn = FakeDownload(MediaResponse(200, PAYLOAD), calls)
    output = APP["run_fetch"](args, backup=backend, connect=conn)
    (method, url, headers), = calls
    assert method == "GET" and conn.closed
    parts = urlsplit(url)
    assert parts.path == f"/storage/v1/b/{BUCKET}/o/union-encrypted%2F{ARCHIVE}"
    assert parse_qs(parts.query) == {"alt": ["media"], "generation": ["51"], "ifGenerationMatch": ["51"]}
    assert headers["Authorization"] == "Bearer synthetic-fixture-token"
    assert verified == [(PAYLOAD, b"fixture-key")]
    assert output["status"] == "verified_download" and output["restored"] is False
    assert (args.root / ARCHIVE).read_bytes() == PAYLOAD
    assert (args.root / ARCHIVE).stat().st_mode & 0o777 == 0o600
    assert not list(args.root.glob(".fetch-*"))


@pytest.mark.parametrize(("status", "payload", "error"), [
    (307, b"", "HTTP 307"),
    (404, b"", "HTTP 404"),
    (412, b"", "HTTP 412"),
    (200, PAYLOAD[:-1], "length differs"),
    (200, PAYLOAD + b"!", "length differs"),
    (200, PAYLOAD[:-1] + b"!", "checksum differs"),
])
def test_fetch_never_publishes_partial_wrong_or_redirected_content(setup, tmp_path, status, payload, error):
    args, backend, calls, verified = configure_fetch(setup, tmp_path)
    conn = FakeDownload(MediaResponse(status, payload), calls)
    with pytest.raises(APP["UploadError"], match=error):
        APP["run_fetch"](args, backup=backend, connect=conn)
    assert len(calls) == 1 and conn.closed
    assert not verified and not (args.root / ARCHIVE).exists()
    assert not list(args.root.glob(".fetch-*"))


@pytest.mark.parametrize("cause", ["existing", "other-prefix", "bad-generation"])
def test_fetch_refuses_existing_files_or_untrusted_receipt_before_network(setup, tmp_path, cause):
    args, backend, calls, _ = configure_fetch(setup, tmp_path)
    if cause == "existing":
        (args.root / ARCHIVE).write_bytes(b"leave me alone")
    else:
        receipt = json.loads(args.fetch_receipt.read_text())
        if cause == "other-prefix":
            receipt["object"] = f"elsewhere/{ARCHIVE}"
        else:
            receipt["generation"] = "0"
        args.fetch_receipt.write_text(json.dumps(receipt))
    with pytest.raises(APP["UploadError"]):
        APP["run_fetch"](args, backup=backend, connect=FakeDownload(MediaResponse(200, PAYLOAD), calls))
    assert not calls
    if cause == "existing":
        assert (args.root / ARCHIVE).read_bytes() == b"leave me alone"


def test_fetch_does_not_publish_when_authenticated_backup_verification_fails(setup, tmp_path):
    args, backend, calls, _ = configure_fetch(setup, tmp_path)
    def reject(_path, _key):
        raise ValueError("fixture contains a wrong key")
    backend["verify"] = reject
    with pytest.raises(APP["UploadError"], match="local encrypted backup verification failed"):
        APP["run_fetch"](args, backup=backend, connect=FakeDownload(MediaResponse(200, PAYLOAD), calls))
    assert not (args.root / ARCHIVE).exists() and not list(args.root.glob(".fetch-*"))


def test_remote_config_has_no_credentials_or_endpoint_override(setup, tmp_path):
    _, backend, _, _, _ = setup
    config = tmp_path / "remote-backup.json"
    config.write_text(json.dumps({"bucket": BUCKET, "prefix": "union-encrypted"}))
    config.chmod(0o600)
    assert APP["remote_settings"](config, None, None, backend) == (BUCKET, "union-encrypted")
    with pytest.raises(APP["UploadError"], match="cannot be combined"):
        APP["remote_settings"](config, "other-bucket", None, backend)
    config.write_text(json.dumps({"bucket": BUCKET, "prefix": "union-encrypted", "url": "https://fixture.invalid"}))
    with pytest.raises(APP["UploadError"], match="only accepts"):
        APP["remote_settings"](config, None, None, backend)


def test_fetch_cannot_replace_file_created_while_authenticating(setup, tmp_path):
    args, backend, calls, _ = configure_fetch(setup, tmp_path)

    def competing_writer(_path, _key):
        (args.root / ARCHIVE).write_bytes(b"do not replace")

    backend["verify"] = competing_writer
    with pytest.raises(APP["UploadError"], match="never overwritten"):
        APP["run_fetch"](args, backup=backend, connect=FakeDownload(MediaResponse(200, PAYLOAD), calls))
    assert (args.root / ARCHIVE).read_bytes() == b"do not replace"
    assert not list(args.root.glob(".fetch-*"))
