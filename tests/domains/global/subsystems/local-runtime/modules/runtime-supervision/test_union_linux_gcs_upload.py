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
