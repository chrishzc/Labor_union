"""Workspace receipt restore gates without a live service, credentials or database."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import runpy
import sys

import pytest

LINUX = Path(__file__).resolve().parents[4] / "deploy/linux"
sys.path.insert(0, str(LINUX))
import gcs_auth
import gcs_restore_stage as stage
import native_restore

UPLOADER = runpy.run_path(str(LINUX / "bin/union-backup-upload"))
DRIVE_ID = "fixture-drive-12345"
FOLDER_ID = "fixture-folder-12345"
FILE_ID = "fixture-file-123456"
ARCHIVE = "union-20261213T023000Z-000000000001.backup"
TOKEN = "synthetic-viewer-token"
BYTES = b"synthetic encrypted archive"
SHA = hashlib.sha256(BYTES).hexdigest()


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    receipt, remote, token = (tmp_path / name for name in ("receipt", "remote", "token"))
    receipt.write_text(json.dumps({"status": "verified_upload", "provider": "gdrive",
        "drive_id": DRIVE_ID, "folder_id": FOLDER_ID, "file_id": FILE_ID,
        "archive": ARCHIVE, "bytes": len(BYTES), "local_sha256": SHA}))
    remote.write_text(json.dumps({"provider": "gdrive", "drive_id": DRIVE_ID, "folder_id": FOLDER_ID}))
    token.write_text(TOKEN)
    token.chmod(0o600)
    def authorized(path):
        # Apply the real owned/mode checks, but use current EUID for CI.
        try:
            return UPLOADER["read_token"](UPLOADER["load_backup"](), path)
        except UPLOADER["UploadError"]:
            raise gcs_auth.CredentialsError("invalid synthetic token file") from None
    monkeypatch.setattr(gcs_auth, "load_token_file", authorized)
    return receipt, remote, token


@pytest.mark.parametrize("mode", ["ready", "wrong-provider", "wrong-folder", "readable-token"])
def test_shared_drive_restore_preview_never_downloads_or_writes(inputs, tmp_path, capsys, monkeypatch, mode):
    receipt, config, token = inputs
    if mode == "wrong-provider":
        config.write_text('{"bucket":"old-backup","prefix":"archive"}')
    elif mode == "wrong-folder":
        config.write_text(json.dumps({"provider":"gdrive","drive_id":DRIVE_ID,"folder_id":"other-folder-12345"}))
    elif mode == "readable-token":
        token.chmod(0o644)
    parser = argparse.ArgumentParser()
    native_restore.add_restore_arguments(parser)
    args = parser.parse_args(["--restore-receipt", str(receipt), "--remote-config", str(config),
                              "--gdrive-read-token-file", str(token)])

    def forbidden(*_, **__):
        pytest.fail("preview crossed the local-only boundary")

    monkeypatch.setattr(stage, "staged_archive", forbidden)
    installer = type("IsolatedInstaller", (), {"HERE": LINUX, "first_install_preflight": forbidden})
    if mode == "ready":
        native_restore.restore(args, {}, installer())
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "gdrive_plan_only" and result["restored"] is False
        assert result["download_verified"] is False
        assert result["source"] == {"provider":"gdrive", "drive_id":DRIVE_ID, "folder_id":FOLDER_ID,
                                   "file_id":FILE_ID, "archive":ARCHIVE, "bytes":len(BYTES), "sha256":SHA}
        assert TOKEN not in json.dumps(result)
    else:
        with pytest.raises(native_restore.RestoreBlocked, match="無法核對"):
            native_restore.restore(args, {}, installer())
    assert {child.name for child in tmp_path.iterdir()} == {"receipt", "remote", "token"}


@pytest.mark.parametrize(("raw", "manifest_ok", "status", "ready"), [
    (BYTES, True, 200, True), (BYTES[:-1], True, 200, False), (b"X" + BYTES[1:], True, 200, False),
    (BYTES, False, 200, False), (BYTES, True, 307, False),
])
def test_shared_drive_stage_pins_receipt_and_rejects_invalid_content(inputs, tmp_path, raw, manifest_ok, status, ready):
    receipt, config, token = inputs
    backend = UPLOADER["load_backup"]()
    paths = []
    requests = []
    def verify(path, _key):
        paths.append(path)
        assert path.read_bytes() == BYTES
        if not manifest_ok:
            raise ValueError("not authenticated")
    backend.update(read_key=lambda _: b"fixture-key", verify=verify)
    class Connect:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("www.googleapis.com", 443, 120)
        def request(self, method, endpoint, *, headers):
            requests.append((method, endpoint))
            assert headers == {"Authorization": "Bearer " + TOKEN, "Accept-Encoding": "identity"}
        def getresponse(self):
            response = BytesIO(raw)
            response.status = status
            return response
        def close(self):
            pass
    staging = tmp_path / "private-stage"
    staging.mkdir(mode=0o700)
    plan = stage.drive_plan(receipt=receipt, remote_config=config, token_path=token,
                            uploader=UPLOADER, backend=backend)
    assert not requests
    def exercise():
        with stage.staged_archive(plan, staging_root=staging, backup_key_file=tmp_path / "backup-key",
                                  uploader=UPLOADER, backend=backend, media_connect=Connect) as sealed:
            assert sealed == paths[0] and sealed.name == ARCHIVE
            assert sealed.stat().st_mode & 0o777 == 0o600
    if ready:
        exercise()
    else:
        with pytest.raises(ValueError, match="restore not started"):
            exercise()
    assert not list(staging.iterdir())
    assert requests == [("GET", f"/drive/v3/files/{FILE_ID}?alt=media&supportsAllDrives=true")]
