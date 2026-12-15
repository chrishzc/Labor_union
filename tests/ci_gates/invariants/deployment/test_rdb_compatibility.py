"""Backup reader reports unsupported RDB versions without spilling diagnostics."""
import argparse
import json
from pathlib import Path
import runpy
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "deploy/linux"))
import native_restore


@pytest.mark.parametrize("reason", ["version", "corrupt"])
def test_checker_failure_keeps_private_details_out_of_diagnostic(tmp_path, monkeypatch, reason):
    backup = runpy.run_path(str(ROOT / "deploy/linux/bin/union-backup"))
    rdb = tmp_path / "dump.rdb"
    rdb.write_bytes(b"REDIS0012stored-fixture")
    check = tmp_path / "redis-check-rdb"
    message = "Can't handle RDB format version 12" if reason == "version" else "Incorrect CRC checksum"
    check.write_text(f"#!/bin/sh\nprintf '%s\\n' \"{message}\" 'synthetic-private-keyname'\nexit 1\n", encoding="utf-8")
    check.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    if reason == "version":
        with pytest.raises(backup["UnsupportedRedisRdb"]) as error:
            backup["check_rdb"](rdb)
        assert error.value.version == 12
    else:
        with pytest.raises(backup["Blocked"], match="完整性") as error:
            backup["check_rdb"](rdb)
    assert "synthetic-private-keyname" not in str(error.value)


def test_copy_never_advances_to_import_if_rdb_format_is_unsupported(tmp_path):
    class Installer:
        HERE = ROOT / "deploy/linux"

        @staticmethod
        def run(phase, args, **kwargs):
            assert "Redis RDB gate" in phase
            assert kwargs["capture"] is True
            return json.dumps({"unsupported_redis_rdb_version": 12})

    args = argparse.Namespace(backup_file=tmp_path / "encrypted.backup", archive_sha256="a" * 64,
                              backup_key_file=tmp_path / "private")
    with pytest.raises(native_restore.RestoreBlocked, match="RDB 格式 12.*未匯入"):
        native_restore.verify_snapshot(Installer(), tmp_path, args, tmp_path / "unused")
    assert not list(tmp_path.iterdir())
