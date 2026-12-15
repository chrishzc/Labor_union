"""Offline transport contract for encrypted backups in a Workspace Shared Drive."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

local_backup = runpy.run_path(str(Path(__file__).with_name("test_union_linux_backup.py")))["local_backup"]

APP = runpy.run_path(str(Path(__file__).resolve().parents[7] / "deploy/linux/bin/union-backup-upload"))
DRIVE = ("shared_drive-0123", "backup_folder-123")
FILE_ID = "backup_file-0123456"
ARCHIVE = "union-20261213T023000Z-000000000001.backup"
DATA = b"already-encrypted-fake"
SESSION = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=opaque"
TOKEN = "synthetic-private-drive-token"


def md5(payload):
    return hashlib.md5(payload, usedforsecurity=False).hexdigest()


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


class Response(BytesIO):
    def __init__(self, status, body=b"", location=None):
        super().__init__(body)
        self.status = status
        self.location = location

    def getheader(self, name):
        assert name == "Location"
        return self.location


class HTTP:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = 0

    def __call__(self, host, port, timeout):
        assert (host, port, timeout) == ("www.googleapis.com", 443, 120)
        assert self.responses, "unexpected HTTP retry or request"
        return self

    def request(self, method, endpoint, *, body=None, headers):
        assert headers["Authorization"] == "Bearer " + TOKEN
        if method == "PUT":
            assert not isinstance(body, (str, bytes)) and body.readable()
            assert Path(body.name).parent.name.startswith(".upload-")
            assert Path(body.name).stat().st_mode & 0o777 == 0o600
            body = b"".join(iter(lambda: body.read(5), b""))
        self.calls.append((method, endpoint, body, headers))

    def getresponse(self):
        return self.responses.pop(0)

    def close(self):
        self.closed += 1


def metadata(data=DATA, archive=ARCHIVE):
    return {"id": FILE_ID, "name": archive, "driveId": DRIVE[0], "parents": [DRIVE[1]],
            "size": str(len(data)), "md5Checksum": md5(data)}


def receipt(data=DATA, archive=ARCHIVE):
    return {"status": "verified_upload", "provider": "gdrive", "drive_id": DRIVE[0],
            "folder_id": DRIVE[1], "file_id": FILE_ID, "archive": archive,
            "bytes": len(data), "md5_hex": md5(data), "local_sha256": sha(data)}


def token_for(root):
    key = root / "oauth-token"
    key.write_text(TOKEN + "\n")
    key.chmod(0o600)
    return key


@pytest.fixture
def setup(tmp_path):
    tmp_path.chmod(0o700)
    args = argparse.Namespace(root=tmp_path, archive=ARCHIVE, key_file=tmp_path / "key",
                              token_file=token_for(tmp_path), fetch_receipt=tmp_path / "receipt.json")
    (tmp_path / ARCHIVE).write_bytes(DATA)
    args.fetch_receipt.write_text(json.dumps(receipt()))
    backend = APP["load_backup"]()
    verified = []

    def verify(staged, key):
        assert staged.parent.stat().st_mode & 0o777 == 0o700
        verified.append((staged.read_bytes(), key))

    backend.update(verify=verify, read_key=lambda p: b"fixture-key")
    return args, backend, verified


@pytest.mark.parametrize("final_status", [200, 201])
def test_upload_initializes_fixed_shared_drive_session_and_streams(setup, final_status):
    args, backend, verified = setup
    http = HTTP(Response(200, location=SESSION), Response(final_status, json.dumps(metadata()).encode()))
    assert APP["run"](args, backup=backend, connect=http, drive=DRIVE) == receipt()
    assert verified == [(DATA, b"fixture-key")]
    post, put = http.calls
    assert post[0] == "POST" and urlsplit(post[1]).path == "/upload/drive/v3/files"
    assert parse_qs(urlsplit(post[1]).query) == {
        "uploadType": ["resumable"], "supportsAllDrives": ["true"],
        "fields": ["id,name,driveId,parents,size,md5Checksum"],
    }
    assert json.loads(post[2]) == {"name": ARCHIVE, "parents": [DRIVE[1]]}
    assert post[3]["Content-Type"] == "application/json; charset=UTF-8"
    assert post[3]["X-Upload-Content-Type"] == "application/octet-stream"
    assert post[3]["X-Upload-Content-Length"] == str(len(DATA))
    assert put[:3] == ("PUT", "/upload/drive/v3/files?uploadType=resumable&upload_id=opaque", DATA)
    assert put[3]["Content-Type"] == "application/octet-stream"
    assert put[3]["Content-Length"] == str(len(DATA)) and http.closed == 2


@pytest.mark.parametrize("location", [
    None, "https://example.invalid/upload/drive/v3/files?upload_id=one",
    "https://www.googleapis.com.example.invalid/upload/drive/v3/files?a=b",
    "https://www.googleapis.com@example.invalid/upload/drive/v3/files?a=b",
    "http://www.googleapis.com/upload/drive/v3/files?a=b", "https://www.googleapis.com/other?a=b",
    "https://www.googleapis.com/upload/drive/v3/files?a=b#fragment",
    "https://www.googleapis.com/upload/drive/v3/files?a=\nb",
    "https://www.googleapis.com:444/upload/drive/v3/files?a=b",
])
def test_rejects_unexpected_session_without_sending_ciphertext(setup, location):
    args, backend, _ = setup
    http = HTTP(Response(200, location=location))
    with pytest.raises(APP["UploadError"], match="invalid Drive resumable session"):
        APP["run"](args, backup=backend, connect=http, drive=DRIVE)
    assert [call[0] for call in http.calls] == ["POST"] and http.closed == 1


@pytest.mark.parametrize("phase", ["initialize", "stream"])
@pytest.mark.parametrize("status", [307, 308, 403, 404])
def test_http_failure_is_not_followed_or_retried(setup, phase, status):
    args, backend, _ = setup
    failure = Response(status, b"private-provider-response", location=SESSION)
    http = HTTP(failure) if phase == "initialize" else HTTP(Response(200, location=SESSION), failure)
    with pytest.raises(APP["UploadError"], match=f"HTTP {status}") as err:
        APP["run"](args, backup=backend, connect=http, drive=DRIVE)
    assert "private-provider-response" not in str(err.value)
    assert [call[0] for call in http.calls] == (["POST"] if phase == "initialize" else ["POST", "PUT"])


@pytest.mark.parametrize(("field", "wrong"), [
    ("driveId", "different_drive007"), ("parents", ["different_folder007"]),
    ("md5Checksum", "0" * 32), ("size", "0"), ("name", ARCHIVE + ".extra"), ("id", "path/file"),
])
def test_receipt_mismatch_never_claims_success(setup, field, wrong):
    args, backend, _ = setup
    result = {**metadata(), field: wrong}
    http = HTTP(Response(200, location=SESSION), Response(200, json.dumps(result).encode()))
    with pytest.raises(APP["UploadError"], match="no verified receipt"):
        APP["run"](args, backup=backend, connect=http, drive=DRIVE)
    assert len(http.calls) == 2


@pytest.mark.parametrize("failure", ["verification", "0644-token", "sa-json", "root-mode"])
def test_local_admission_precedes_all_http(setup, failure):
    args, backend, _ = setup
    if failure == "verification":
        def invalid(*_):
            raise ValueError("synthetic untrusted output")
        backend["verify"] = invalid
    elif failure == "0644-token":
        args.token_file.chmod(0o644)
    elif failure == "sa-json":
        args.token_file.write_text('{"type":"service_account","private_key":"synthetic-not-a-token"}')
    else:
        args.root.chmod(0o755)
    http = HTTP()
    with pytest.raises(APP["UploadError"]):
        APP["run"](args, backup=backend, connect=http, drive=DRIVE)
    assert http.calls == []


@pytest.mark.parametrize(("status", "data", "reason"), [
    (200, DATA[:-1], "length differs"), (200, DATA+b"+", "length differs"),
    (200, b"X" + DATA[1:], "checksum differs"), (307, DATA, "HTTP 307"), (404, DATA, "HTTP 404"),
])
def test_download_failure_leaves_no_public_file(setup, status, data, reason):
    args, backend, verified = setup
    (args.root / ARCHIVE).unlink()
    http = HTTP(Response(status, data, location=SESSION))
    with pytest.raises(APP["UploadError"], match=reason):
        APP["run_fetch"](args, backup=backend, connect=http, drive=DRIVE)
    assert verified == [] and not (args.root / ARCHIVE).exists()
    assert not list(args.root.glob(".fetch-*")) and len(http.calls) == 1


@pytest.mark.parametrize("fault", ["existing", "drive", "folder", "malformed-file", "size-bool", "receipt-mode", "disk", "key"])
def test_fetch_admission_rejects_before_network(setup, monkeypatch, fault):
    args, backend, _ = setup
    if fault != "existing":
        (args.root / ARCHIVE).unlink()
    edits = {
        "drive": {"drive_id": "other-drive-0000"}, "folder": {"folder_id": "other-folder-0000"},
        "malformed-file": {"file_id": "path/invalid"}, "size-bool": {"bytes": True},
    }
    if fault in edits:
        args.fetch_receipt.write_text(json.dumps({**receipt(), **edits[fault]}))
    if fault == "receipt-mode":
        args.fetch_receipt.chmod(0o666)
    if fault == "disk":
        monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=2*len(DATA) - 1))
    if fault == "key":
        def invalid_key(_):
            raise APP["UploadError"]("invalid backup key")
        backend["read_key"] = invalid_key
    http = HTTP()
    with pytest.raises(APP["UploadError"]):
        APP["run_fetch"](args, backup=backend, connect=http, drive=DRIVE)
    assert not http.calls
    if fault == "existing":
        assert (args.root / ARCHIVE).read_bytes() == DATA


def test_real_aes_gcm_round_trip_and_correct_file_id(local_backup, tmp_path):
    root, key, _, _, _, verify, create = local_backup
    built = create("--quiesced")
    assert built.returncode == 0, built.stderr
    name = json.loads(built.stdout)["archive"]
    cipher = root / name
    encrypted = cipher.read_bytes()
    args = argparse.Namespace(root=root, archive=name, key_file=key, token_file=token_for(root),
                              fetch_receipt=tmp_path / "receipt.json")
    http = HTTP(Response(200, location=SESSION), Response(200, json.dumps(metadata(encrypted, name)).encode()))
    assert APP["run"](args, connect=http, drive=DRIVE) == receipt(encrypted, name)
    cipher.unlink()
    tampered = encrypted[:-1] + bytes([encrypted[-1] ^ 1])
    args.fetch_receipt.write_text(json.dumps(receipt(tampered, name)))
    with pytest.raises(APP["UploadError"], match="encrypted backup verification failed"):
        APP["run_fetch"](args, connect=HTTP(Response(200, tampered)), drive=DRIVE)
    assert not cipher.exists()
    args.fetch_receipt.write_text(json.dumps(receipt(encrypted, name)))
    http = HTTP(Response(200, encrypted))
    assert APP["run_fetch"](args, connect=http, drive=DRIVE) == {
        "status": "verified_download", "provider": "gdrive", "archive": name,
        "file_id": FILE_ID, "local_sha256": sha(encrypted), "restored": False,
    }
    method, endpoint, _, headers = http.calls[0]
    assert method == "GET" and urlsplit(endpoint).path == f"/drive/v3/files/{FILE_ID}"
    assert parse_qs(urlsplit(endpoint).query) == {"alt": ["media"], "supportsAllDrives": ["true"]}
    assert headers["Accept-Encoding"] == "identity"
    assert cipher.read_bytes() == encrypted and cipher.stat().st_mode & 0o777 == 0o600
    assert verify("verify", name).returncode == 0


def test_config_strict_for_both_providers(setup):
    args, backend, _ = setup
    config = args.root / "remote.json"
    values = {"provider": "gdrive", "drive_id": DRIVE[0], "folder_id": DRIVE[1]}
    config.write_text(json.dumps(values))
    assert APP["remote_destination"](config, None, None, backend) == ("gdrive", DRIVE)
    for bucket, prefix in (("a-bucket", None), (None, "custom-prefix")):
        with pytest.raises(APP["UploadError"], match="cannot be combined"):
            APP["remote_destination"](config, bucket, prefix, backend)
    for data in (
        json.dumps({**values, "endpoint": "https://example.invalid"}),
        json.dumps({**values, "token": TOKEN}), json.dumps({**values, "folder_id": "too-short"}),
        json.dumps({**values, "drive_id": "é" * 15}),
        '{"provider":"gdrive","provider":"gdrive","drive_id":"shared_drive-0123","folder_id":"backup_folder-123"}',
    ):
        config.write_text(data)
        with pytest.raises(APP["UploadError"]):
            APP["remote_destination"](config, None, None, backend)
    for defaults in ({}, {"provider": "gcs"}):
        config.write_text(json.dumps({**defaults, "bucket": "fixture-bucket", "prefix": "test-prefix"}))
        assert APP["remote_settings"](config, None, None, backend) == ("fixture-bucket", "test-prefix")


@pytest.mark.parametrize("fetch", [True, False])
def test_public_cli_dispatches_shared_drive_configuration(setup, monkeypatch, capsys, fetch):
    args, backend, _ = setup
    config = args.root / "remote.json"
    config.write_text(json.dumps({"provider": "gdrive", "drive_id": DRIVE[0], "folder_id": DRIVE[1]}))
    invocation = ["union-backup-upload", "--remote-config", str(config), "--token-file", str(args.token_file)]
    invocation.extend(["--fetch-receipt", str(args.fetch_receipt)] if fetch else [ARCHIVE])
    monkeypatch.setattr(sys, "argv", invocation)
    body = APP["main"].__globals__
    monkeypatch.setitem(body, "load_backup", lambda: backend)

    def drive_only(parsed, *, backup, drive):
        assert drive == DRIVE and backup is backend
        assert (parsed.fetch_receipt == args.fetch_receipt) if fetch else (parsed.archive == ARCHIVE)
        return {"provider": "gdrive", "status": "verified_download" if fetch else "verified_upload"}

    def wrong_operation(*_, **__):
        pytest.fail("the wrong backup operation was selected")

    monkeypatch.setitem(body, "run_fetch" if fetch else "run", drive_only)
    monkeypatch.setitem(body, "run" if fetch else "run_fetch", wrong_operation)
    assert APP["main"]() == 0
    result = capsys.readouterr()
    assert json.loads(result.out)["provider"] == "gdrive" and result.err == ""
