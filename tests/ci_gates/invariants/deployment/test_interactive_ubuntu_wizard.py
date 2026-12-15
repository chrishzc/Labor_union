"""The Ubuntu wizard does not enable or restore anything without explicit consent."""
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import warnings

import pytest

LINUX = Path(__file__).resolve().parents[4] / "deploy/linux"
sys.path.insert(0, str(LINUX))
import install
import native_restore
import wizard_input
import wizard_settings


def private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return str(path)


def run(args, answers, secrets=(), *, interrupt=EOFError):
    normal, hidden = iter(answers), iter(secrets)
    def standard(_):
        try:
            return next(normal)
        except StopIteration:
            raise interrupt() from None
    return install.cli(list(map(str, args)), wizard_io=wizard_input.Input(standard, lambda _: next(hidden)))


def generate_key(path, algorithm):
    subprocess.run(["openssl", "genpkey", "-algorithm", algorithm, "-out", path], check=True, capture_output=True)
    path.chmod(0o600)
    return path


def test_full_plan_and_prepare_are_masked_and_never_enable_timers(tmp_path, monkeypatch, capsys):
    rsa = generate_key(tmp_path / "rsa.pem", "RSA")
    signer = generate_key(tmp_path / "signer.pem", "Ed25519")
    pub = tmp_path / "public.pem"
    subprocess.run(["openssl", "pkey", "-in", signer, "-pubout", "-out", pub], check=True, capture_output=True)
    sa = private(tmp_path / "sa.json", json.dumps({
        "type": "service_account", "token_uri": "https://oauth2.googleapis.com/token",
        "client_email": "synthetic@example.test", "private_key_id": "synthetic-demo-id", "private_key": rsa.read_text(),
    }).encode())
    # Exercise actual openssl and schema; ownership requires real UID 0 in the VM tests.
    monkeypatch.setattr(wizard_settings.gcs_auth, "_private_read",
                        lambda path: wizard_input.read_file(path, private=True, limit=65536))
    root = tmp_path / "isolated"
    root.mkdir()
    answers = [
        "http://invalid.example", "https://portal.example.test", "https://line.example.test",
        "12", "809", "y", "123456-app", "100001", "123456-schedule", "123456-entry", "123456-apply",
        "y", "bad", "fixture_drive_12345", "fixture_folder_12345", "1", sa, "y", "25:30", "03:45",
        "y", "https://updates.example.test", "beta", "stable", str(pub), "", "01:01", "y",
    ]
    hidden = ["synthetic_secret_N1", "synthetic_token_N2", "synthetic_maps_N3"]
    assert run(["--wizard", "--plan-config"], answers, hidden) == 0
    assert not list(root.iterdir())
    assert run(["--wizard", "--prepare-only", "--root", root], [*answers, "INSTALL union_db"], hidden) == 0
    output = capsys.readouterr()
    for secret in (*hidden, "synthetic-demo-id", "BEGIN PRIVATE KEY"):
        assert secret not in output.out + output.err
    assert output.out.count("格式不符") == 10
    assert output.out.count("/api/v1/line/identity/registration/") == 8
    etc = root / "etc/union"
    env = (etc / "union.env").read_text()
    assert all(name + "=" in env for name in install.EXTERNAL_VALUES)
    assert all(item in env for item in hidden)
    assert (etc / "secrets/gdrive-backup-sa.json").read_bytes() == Path(sa).read_bytes()
    assert len(bytes.fromhex((etc / "secrets/backup.key").read_text())) == 32
    assert json.loads((etc / "backup-remote.json").read_text()) == {
        "provider": "gdrive", "drive_id": "fixture_drive_12345", "folder_id": "fixture_folder_12345",
    }
    assert json.loads((etc / "updater.conf").read_text()) == {"base_url":"https://updates.example.test",
        "channel":"stable", "mode":"notify", "public_key":"/etc/union/update-public.pem"}
    for name in ("union.env", "backup-remote.json", "updater.conf", "secrets/backup.key", "secrets/gdrive-backup-sa.json"):
        assert (etc / name).stat().st_mode & 0o777 == 0o600
    folder = root / "etc/systemd/system"
    for task, time in (("backup", "03:45"), ("updater", "01:01")):
        assert time + ":00 Asia/Taipei" in (folder / f"union-{task}.timer.d/10-schedule.conf").read_text()
    assert not list(folder.glob("*.wants"))
    assert not (etc / "cloudflared.yml").exists()


@pytest.mark.parametrize("ending, interrupt, expected", [
    ([], EOFError, 1), ([], KeyboardInterrupt, 1), (["INSTALL union_db "], EOFError, 0),
])
def test_abort_leaves_zero_files(tmp_path, ending, interrupt, expected):
    assert run(["--wizard", "--prepare-only", "--root", tmp_path], [""] * 7 + ending,
               interrupt=interrupt) == expected
    assert not list(tmp_path.iterdir())


def test_no_getpass_echo_fallback(tmp_path, capsys):
    def warn(_):
        warnings.warn("no terminal", getpass.GetPassWarning)
        pytest.fail("insecure fallthrough")
    standard = iter(["", "", "", "y"])
    assert install.cli(["--wizard", "--prepare-only", "--root", str(tmp_path)],
                       wizard_io=wizard_input.Input(lambda _: next(standard), warn)) == 1
    assert not list(tmp_path.iterdir())
    assert "無法安全讀取" in capsys.readouterr().err


def test_conflict_and_write_failure_do_not_replace_existing_settings(tmp_path, monkeypatch):
    retained = tmp_path / "etc/union/worker.env"
    retained.parent.mkdir(parents=True)
    retained.write_text("retained")
    argv = ["--wizard", "--prepare-only", "--root", tmp_path]
    assert run(argv, [""] * 7 + ["INSTALL union_db"]) == 1
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [retained]
    assert retained.read_text() == "retained"
    retained.unlink()
    real = wizard_settings.publish_file
    def inject(path, *args):
        if path.name == "worker.env":
            raise OSError("synthetic interruption")
        return real(path, *args)
    monkeypatch.setattr(wizard_settings, "publish_file", inject)
    assert run(argv, [""] * 7 + ["INSTALL union_db"]) == 1
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_drive_wizard_previews_and_requires_exact_confirmation(tmp_path, monkeypatch, capsys):
    token = private(tmp_path / "token", b"synthetic-read-token")
    key = private(tmp_path / "backup-key", b"a" * 32)
    account = base64.urlsafe_b64encode(b"a" * 32).rstrip(b"=")
    native = private(tmp_path / "native", account)
    digest = private(tmp_path / "independent-digest", hashlib.sha256(account).hexdigest().encode())
    receipt = private(tmp_path / "receipt", json.dumps({
        "status": "verified_upload", "provider": "gdrive", "bytes": 10,
        "drive_id": "fixture_drive_12345", "folder_id": "fixture_folder_12345", "file_id": "fixture_file_12345",
        "archive": "union-20261215T012345Z-123456789abc.backup", "local_sha256": "a" * 64,
    }).encode())
    remote = private(tmp_path / "cloud.json", b'{"provider":"gdrive","drive_id":"fixture_drive_12345","folder_id":"fixture_folder_12345"}')
    applied = []
    monkeypatch.setattr(native_restore, "restore", lambda args, *_: applied.append(args))
    monkeypatch.setattr(wizard_settings.gcs_auth, "_private_read",
                        lambda path: wizard_input.read_file(path, private=True, limit=65536))
    data_before = {path: path.read_bytes() for path in tmp_path.iterdir()}
    answers = ["1", receipt, remote, token, key, native, native, digest]
    assert run(["--wizard", "--restore"], [*answers, "RESTORE other"]) == 0
    assert not applied
    assert data_before == {path: path.read_bytes() for path in tmp_path.iterdir()}
    output = capsys.readouterr().out
    for text in ('"source": "gdrive"', '"file_id": "fixture_file_12345"',
                 '"download_verified": false', '"restored": false'):
        assert text in output
    assert "synthetic-read-token" not in output
    assert run(["--wizard", "--restore"], [*answers, "RESTORE union_db", native]) == 0
    assert len(applied) == 1 and applied[0].gdrive_read_token_file == Path(token)
    assert applied[0].confirm_restore == "RESTORE union_db"


def test_private_update_download_key_retry_preview_publish_and_no_overwrite(tmp_path, monkeypatch, capsys):
    # Model a root-owned operator file in an unprivileged test runner while
    # preserving the real file format, mode, regular-file, and symlink checks.
    read_file = wizard_settings.read_file
    def read_as_root(path, **options):
        assert options.get("owner") == 0
        return read_file(path, **{**options, "owner": os.geteuid()})
    monkeypatch.setattr(wizard_settings, "read_file", read_as_root)
    monkeypatch.setattr(wizard_settings, "updater_key", lambda _: b"synthetic public key")

    root = tmp_path / "isolated"
    root.mkdir()
    public = private(tmp_path / "public", b"unimportant")
    fake = b"synthetic-download-key-never-echo!=" + bytes([10])
    source = private(tmp_path / "source", fake)
    insecure = Path(private(tmp_path / "insecure", fake))
    insecure.chmod(0o644)
    invalid = private(tmp_path / "invalid", b"two words")
    linked = tmp_path / "symlink"
    linked.symlink_to(source)
    answers = ["", "", "", "", "", "y", "https://updates.example.test", "stable",
               public, str(insecure), str(linked), invalid, source, "", ""]
    assert run(["--wizard", "--plan-config"], answers) == 0
    assert not list(root.iterdir())
    argv = ["--wizard", "--prepare-only", "--root", root]
    assert run(argv, [*answers, "CANCEL"]) == 0
    assert not list(root.iterdir())

    real_publish = wizard_settings.publish_file
    def fail_after_key(path, *args):
        if path.name == "updater.conf":
            assert (root / wizard_settings.DOWNLOAD_KEY).read_bytes() == fake
            raise OSError("synthetic publication interruption")
        return real_publish(path, *args)
    with monkeypatch.context() as patch:
        patch.setattr(wizard_settings, "publish_file", fail_after_key)
        assert run(argv, [*answers, "INSTALL union_db"]) == 1
    assert not list(root.iterdir())

    assert run(argv, [*answers, "INSTALL union_db"]) == 0
    destination = root / wizard_settings.DOWNLOAD_KEY
    assert destination.read_bytes() == fake
    assert destination.stat().st_mode & 0o777 == 0o600
    config = json.loads((root / "etc/union/updater.conf").read_text())
    assert config["download_key_file"] == "/" + wizard_settings.DOWNLOAD_KEY
    assert source not in str(config)
    config["download_key_file"] = str(destination)
    release_source = runpy.run_path(str(LINUX / "bin/union-update"))["ReleaseSource"]
    assert release_source(config).key == fake.decode().strip()
    assert run(argv, [*answers, "INSTALL union_db"]) == 1
    assert destination.read_bytes() == fake
    captured = capsys.readouterr()
    assert fake.decode().strip() not in captured.out + captured.err
    assert "已設定（遮罩）" in captured.out
    assert captured.out.count("格式不符") == 15


def test_private_update_download_key_requires_root_owner(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("requires an unprivileged test runner to create a non-root file")
    with pytest.raises(wizard_input.InvalidInput):
        wizard_settings.updater_download_key(private(tmp_path / "key", b"synthetic-credential"))


def test_rejects_insecure_configuration_directory_with_safe_diagnostic(tmp_path, capsys):
    config_dir = tmp_path / "etc/redis"
    config_dir.mkdir(parents=True)
    config_dir.chmod(0o777)
    assert run(["--wizard", "--prepare-only", "--root", tmp_path],
               [""] * 7 + ["INSTALL union_db"]) == 1
    assert not (tmp_path / "etc/union").exists()
    assert not list(config_dir.iterdir())
    diagnostic = capsys.readouterr().err
    assert "/etc/redis" in diagnostic and "mode=0777" in diagnostic
    assert str(tmp_path) not in diagnostic


def test_only_native_ubuntu_package_redis_directory_has_owner_exception(monkeypatch):
    from types import SimpleNamespace

    package = SimpleNamespace(st_mode=0o42770, st_uid=110, st_gid=111)
    monkeypatch.setattr(wizard_settings.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=110, pw_gid=111))
    monkeypatch.setattr(wizard_settings.os, "geteuid", lambda: 0)
    assert wizard_settings.packaged_redis_directory("etc/redis", package, native_host=True)
    assert not wizard_settings.packaged_redis_directory("etc/redis", package, native_host=False)
    assert not wizard_settings.packaged_redis_directory("etc/mysql", package, native_host=True)
    for overrides in ({"st_mode": 0o40777}, {"st_mode": 0o120777}, {"st_uid": 123}, {"st_gid": 123}):
        altered = SimpleNamespace(**{**vars(package), **overrides})
        assert not wizard_settings.packaged_redis_directory("etc/redis", altered, native_host=True)


def test_redis_acl_group_never_follows_untrusted_final_name(tmp_path, monkeypatch):
    original = tmp_path / "protected"
    original.write_text("unchanged")
    original.chmod(0o640)
    alias = tmp_path / "union-registration-users.acl"
    alias.symlink_to(original)
    observed = []
    monkeypatch.setattr(install.os, "fchown", lambda fd, uid, gid: observed.append((os.fstat(fd).st_ino, uid, gid)))
    with pytest.raises(install.InstallBlocked, match="Redis ACL"):
        install.set_registration_acl_group(alias, 111)
    assert not observed
    alias.unlink()
    original.rename(alias)
    install.set_registration_acl_group(alias, 111)
    assert observed == [(alias.stat().st_ino, 0, 111)]
