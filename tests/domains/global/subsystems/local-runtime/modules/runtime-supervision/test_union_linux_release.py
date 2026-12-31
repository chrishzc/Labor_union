"""Exercise the release client with an ephemeral signing key and local fixtures."""

from argparse import Namespace
from contextlib import redirect_stderr
import gzip
from hashlib import sha256
import io
import json
import os
import runpy
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import time
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch


REPO = next(parent for parent in Path(__file__).resolve().parents if (parent / "AGENTS.md").exists())
UPDATER = REPO / "deploy/linux/bin/union-update"


class TestSignedLinuxRelease(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "union"
        self.source = self.folder / "source"
        self.old = self.root / "releases/v1.0.0"
        self.old.mkdir(parents=True)
        self.make_tree(self.old, "1.0.0")
        (self.root / "current").symlink_to("releases/v1.0.0")
        (self.source / "stable").mkdir(parents=True)
        (self.source / "releases").mkdir()
        self.key = self.folder / "key.pem"
        self.pub = self.folder / "public.pem"
        self.openssl("genpkey", "-algorithm", "Ed25519", "-out", str(self.key))
        self.openssl("pkey", "-in", str(self.key), "-pubout", "-out", str(self.pub))
        self.hook_log = self.folder / "hooks"
        self.cfg = self.folder / "updater.json"
        self.config = {
            "public_key": str(self.pub), "source_directory": str(self.source), "mode": "auto",
        }
        for name in ("snapshot", "schema_gate", "restart", "readiness"):
            script = self.folder / name
            script.write_text(f"#!/bin/sh\nprintf '%s:%s\\n' {name} \"${{UNION_CANDIDATE_RELEASE##*/}}\" >> '{self.hook_log}'\n")
            script.chmod(0o700)
            self.config[name] = [str(script)]
        self.cfg.write_text(json.dumps(self.config))

    def openssl(self, *args):
        subprocess.run(["/usr/bin/openssl", *args], check=True, capture_output=True)

    @staticmethod
    def entries(version):
        return (
            ("VERSION", version.encode(), 0o644),
            ("api/main.py", b"synthetic API\n", 0o644),
            ("ui_react/dist/index.html", b"<html>synthetic administrative frontend</html>\n", 0o644),
            ("runtime/bin/python3", b"#!/bin/sh\nexit 0\n", 0o755),
        )

    def make_tree(self, directory, version):
        for entry, raw, mode in self.entries(version):
            p = directory / entry
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            p.chmod(mode)

    def sign(self, *, version="1.1.0", minimum="1.0.0", member=None, duplicate=False):
        filename = f"union-v{version}-linux-x64.tar.gz"
        artifact = self.source / "releases" / filename
        with tarfile.open(artifact, "w:gz") as tar:
            for name, raw, mode in self.entries(version):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(raw), mode
                tar.addfile(info, io.BytesIO(raw))
            if member:
                tar.addfile(member, io.BytesIO(b"x"))
            if duplicate:
                tar.addfile(tarfile.TarInfo("VERSION"))
        manifest = self.source / "stable/manifest.json"
        manifest.write_bytes(json.dumps({
            "version": version, "min_compatible_version": minimum,
            "released_at": "2026-12-13T00:00:00Z",
            "artifact_url": f"https://updates.example.test/releases/{filename}",
            "sha256": sha256(artifact.read_bytes()).hexdigest(),
        }).encode())
        sig = self.source / "stable/manifest.json.sig"
        self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", str(self.key),
                     "-in", str(manifest), "-out", str(sig))
        return manifest, sig, artifact

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(UPDATER), *args, "--root", str(self.root), "--config", str(self.cfg)],
            capture_output=True, text=True, check=False, timeout=42,
        )

    def check_old_untouched(self):
        self.assertEqual((self.root / "current").readlink(), Path("releases/v1.0.0"))
        self.assertFalse((self.root / "previous").is_symlink())
        self.assertEqual((self.old / "VERSION").read_text(), "1.0.0")

    def test_prepared_release_directories_remain_traversable_for_unprivileged_services(self):
        manifest, sig, archive = self.sign()
        destination = self.root / "releases/v1.1.0"
        verify = subprocess.run([
            sys.executable, str(UPDATER), "verify", "--manifest", str(manifest),
            "--signature", str(sig), "--artifact", str(archive), "--public-key", str(self.pub),
            "--prepare-dir", str(destination),
        ], capture_output=True, text=True, check=False, umask=0o077)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        for directory in (destination, destination / "api", destination / "runtime/bin", destination / "ui_react/dist"):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755, directory.name)
        self.assertEqual(stat.S_IMODE((destination / "api/main.py").stat().st_mode), 0o644)
        self.check_old_untouched()

    def test_check_signed_manifest_does_not_write_or_run_hooks(self):
        _, _, artifact = self.sign()
        artifact.unlink()  # --check never downloads payload.
        r = self.run_cli("update", "--check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("signed release available: v1.1.0", r.stdout)
        self.assertFalse(self.hook_log.exists())
        self.assertFalse((self.root / ".update.lock").exists())
        self.check_old_untouched()

    def test_timer_notify_only_reads_signed_manifest_without_installing(self):
        _, _, artifact = self.sign()
        artifact.unlink()
        self.config["mode"] = "notify"
        self.cfg.write_text(json.dumps(self.config))
        result = self.run_cli("update", "--auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("signed release available: v1.1.0", result.stdout)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_timer_auto_installs_signed_latest_and_is_noop_when_current(self):
        self.sign()
        result = self.run_cli("update", "--auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "current").readlink(), Path("releases/v1.1.0"))
        self.assertEqual((self.root / "previous").readlink(), Path("releases/v1.0.0"))
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_gate:payload", "restart:v1.1.0", "readiness:v1.1.0",
        ])
        before = self.hook_log.read_bytes()
        self.assertIn("no newer signed release", self.run_cli("update", "--auto").stdout)
        self.assertEqual(self.hook_log.read_bytes(), before)

    def test_timer_auto_preserves_opt_in_migration_and_blocks_on_gate(self):
        self.sign()
        self._enable_schema_migrate()
        with (self.folder / "schema_gate").open("a") as script:
            script.write("exit 1\n")
        result = self.run_cli("update", "--auto")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("schema gate failed", result.stderr)
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_migrate:payload", "schema_gate:payload",
        ])
        self.check_old_untouched()

    def test_timer_auto_fails_closed_on_invalid_signature(self):
        _, sig, _ = self.sign()
        sig.write_bytes(b"X" * 64)
        result = self.run_cli("update", "--auto")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_timer_auto_restart_failure_restores_healthy_previous(self):
        self.sign()
        with (self.folder / "restart").open("a") as script:
            script.write('test "${UNION_CANDIDATE_RELEASE##*/}" = v1.0.0\n')
        result = self.run_cli("update", "--auto")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("previous release restored and healthy", result.stderr)
        self.assertIn("readiness:v1.0.0", self.hook_log.read_text())
        self.check_old_untouched()

    def test_auto_run_rechecks_config_after_metadata_before_install(self):
        self.sign()
        scope = runpy.run_path(str(UPDATER))
        execute = scope["execute"]
        old_bytes = self.cfg.read_bytes()
        old_config = json.loads(old_bytes)
        args = Namespace(action="update", root=str(self.root), config=str(self.cfg),
                         check=False, auto=True, version=None)
        # The scheduler read auto, but a persisted admin change won the race.
        self.cfg.write_text(json.dumps(old_config | {"mode": "notify"}))
        with self.assertRaisesRegex(scope["UpdateError"], "configuration changed"):
            execute(args, old_config, config_raw=old_bytes, automatic_operation={})
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_native_acl_preflight_blocks_signed_update_before_hooks_and_switch(self):
        self.sign()
        execute = runpy.run_path(str(UPDATER))["execute"]
        args = Namespace(root=str(self.root), action="update", check=False, auto=False, version=None)
        with patch.dict(execute.__globals__, {"NATIVE_ROOT": self.root}):
            with self.assertRaisesRegex(execute.__globals__["UpdateError"], "ACL inputs unavailable; no release switched"):
                execute(args, self.config)
        self.check_old_untouched()
        self.assertFalse(self.hook_log.exists())
        self.assertFalse((self.root / "releases/v1.1.0").exists())

    def test_signed_success_then_same_version_is_noop_and_manual_rollback_reads_back(self):
        self.sign()
        r = self.run_cli("update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "current").readlink(), Path("releases/v1.1.0"))
        self.assertEqual((self.root / "previous").readlink(), Path("releases/v1.0.0"))
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_gate:payload", "restart:v1.1.0", "readiness:v1.1.0",
        ])
        before = self.hook_log.read_bytes()
        self.assertIn("no newer signed release", self.run_cli("update").stdout)
        self.assertEqual(self.hook_log.read_bytes(), before)
        r = self.run_cli("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "current").readlink(), Path("releases/v1.0.0"))
        self.assertEqual((self.root / "previous").readlink(), Path("releases/v1.1.0"))
        self.assertIn("readiness:v1.0.0", self.hook_log.read_text())

    def _enable_schema_migrate(self, *, fail=False, snapshot=None):
        script = self.folder / "schema_migrate"
        before_switch = f"test \"$(readlink '{self.root / 'current'}')\" = releases/v1.0.0 || exit 1"
        proof_check = (f"test \"$UNION_SCHEMA_SNAPSHOT\" = '{snapshot}' || exit 1\n"
                       if snapshot else 'test -z "$UNION_SCHEMA_SNAPSHOT" || exit 1\n')
        script.write_text(
            "#!/bin/sh\n"
            + before_switch + "\n" + proof_check
            + f"printf 'schema_migrate:%s\\n' \"${{UNION_CANDIDATE_RELEASE##*/}}\" >> '{self.hook_log}'\n"
            + ("printf 'synthetic-private-db-value\\n' >&2\nexit 1\n" if fail else "")
        )
        script.chmod(0o700)
        self.config["schema_migrate"] = [str(script)]
        self.cfg.write_text(json.dumps(self.config))

    def test_opt_in_schema_migrate_precedes_gate_and_rollback_never_migrates(self):
        self.sign()
        self._enable_schema_migrate()
        r = self.run_cli("update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_migrate:payload", "schema_gate:payload",
            "restart:v1.1.0", "readiness:v1.1.0",
        ])
        self.assertEqual((self.root / "current").readlink(), Path("releases/v1.1.0"))
        r = self.run_cli("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.hook_log.read_text().splitlines()[5:], [
            "snapshot:v1.0.0", "schema_gate:v1.0.0",
            "restart:v1.0.0", "readiness:v1.0.0",
        ])

    def test_schema_migrate_failure_keeps_old_release_and_hides_diagnostics(self):
        self.sign()
        self._enable_schema_migrate(fail=True)
        r = self.run_cli("update")
        self.assertEqual(r.returncode, 1)
        self.assertIn("schema_migrate_failed; no release switched", r.stderr)
        self.assertNotIn("synthetic-private-db-value", r.stdout + r.stderr)
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_migrate:payload",
        ])
        self.check_old_untouched()
        self.assertFalse((self.root / "releases/v1.1.0").exists())

    def test_schema_migrate_symlink_cannot_select_release_executable(self):
        self.sign()
        path = self.folder / "migration-link"
        path.symlink_to(self.old / "runtime/bin/python3")
        self.config["schema_migrate"] = [str(path)]
        self.cfg.write_text(json.dumps(self.config))
        r = self.run_cli("update")
        self.assertEqual(r.returncode, 1)
        self.assertIn("schema_migrate must not come from a release", r.stderr)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def _run_native_update(self, backup_directory):
        scope = runpy.run_path(str(UPDATER))
        fake_ops = SimpleNamespace(reserved_operation=lambda: "op123", refresh_cli=lambda *a, **kw: None)
        argv = [str(UPDATER), "update", "--root", str(self.root), "--config", str(self.cfg),
                "--expected-current", "v1.0.0", "--operation-id", "op123"]
        stderr = io.StringIO()
        # Native paths and owner identity are adapted only for this disposable
        # unprivileged test. The updater still verifies the actual artifact.
        owner = backup_directory.stat()
        with patch.dict(scope["main"].__globals__, {
                    "NATIVE_ROOT": self.root.resolve(),
                    "NATIVE_SNAPSHOT_DIR": backup_directory,
                    "NATIVE_SNAPSHOT_OWNER": (owner.st_uid, owner.st_gid),
                }), \
                patch.object(scope["registration_redis"], "require_candidate_acl", lambda *_a, **_kw: None), \
                patch.dict(sys.modules, {"native_ops": fake_ops}), \
                patch.object(sys, "argv", argv), redirect_stderr(stderr):
            return scope["main"](), stderr.getvalue()

    def test_native_opt_in_rejects_successful_snapshot_without_fresh_private_gzip(self):
        for kind in ("missing", "rename", "rename_other", "rename_outside_stale",
                     "hardlink", "symlink", "empty", "invalid_gzip", "truncated", "bad_crc",
                     "public", "ambiguous"):
            with self.subTest(kind=kind):
                # Each unsafe snapshot must fail on a fresh release root even on
                # the historical updater that accidentally switched the pointer.
                self.setUp()
                self.sign()
                backup = self.folder / ("backups-" + kind)
                backup.mkdir(mode=0o700)
                original = backup / ("other-existing.sql.gz" if kind == "rename_other"
                                     else "pre-update-existing.sql.gz")
                original.write_bytes(gzip.compress(b"SELECT 1;"))
                original.chmod(0o600)
                candidate = backup / "pre-update-fresh.sql.gz"
                self._enable_schema_migrate(snapshot=candidate)
                outside = self.folder / "stale-snapshot.sql.gz"
                outside.write_bytes(gzip.compress(b"SELECT 1;"))
                outside.chmod(0o600)
                stale_time = time.time_ns() - 60_000_000_000
                os.utime(outside, ns=(stale_time, stale_time))
                compressed = gzip.compress(b"SELECT 1;\n" * 5000)
                truncated = self.folder / "truncated.sql.gz"
                truncated.write_bytes(compressed[:-8])
                bad_crc = self.folder / "bad-crc.sql.gz"
                bad_crc.write_bytes(compressed[:-8] + bytes([compressed[-8] ^ 1]) + compressed[-7:])
                action = {
                    "missing": ":",
                    "rename": f"mv '{original}' '{candidate}'",
                    "rename_other": f"mv '{original}' '{candidate}'",
                    "rename_outside_stale": f"mv '{outside}' '{candidate}'",
                    "hardlink": f"ln '{original}' '{candidate}'",
                    "symlink": f"ln -s '{original}' '{candidate}'",
                    "empty": f"printf '' | /usr/bin/gzip -c > '{candidate}'",
                    "invalid_gzip": f"printf 'not-gzip' > '{candidate}'",
                    "truncated": f"cat '{truncated}' > '{candidate}'",
                    "bad_crc": f"cat '{bad_crc}' > '{candidate}'",
                    "public": f"printf 'SELECT 1;' | /usr/bin/gzip -c > '{candidate}'; chmod 0644 '{candidate}'",
                    "ambiguous": (f"printf 'SELECT 1;' | /usr/bin/gzip -c > '{candidate}'; "
                                  f"printf 'SELECT 2;' | /usr/bin/gzip -c > '{backup / 'pre-update-other.sql.gz'}'"),
                }[kind]
                snapshot = self.folder / "snapshot"
                snapshot.write_text("#!/bin/sh\n"
                                    f"printf 'snapshot:payload\\n' >> '{self.hook_log}'\n"
                                    f"umask 077\nsleep 0.02\n{action}\nexit 0\n")
                self.hook_log.unlink(missing_ok=True)
                status, error = self._run_native_update(backup)
                self.assertEqual(status, 1, error)
                self.assertIn("snapshot artifact", error)
                self.assertEqual(self.hook_log.read_text().splitlines(), ["snapshot:payload"])
                self.check_old_untouched()
                self.assertFalse((self.root / "releases/v1.1.0").exists())

    def _prepare_native_valid_snapshot(self):
        self.sign()
        backup = self.folder / "backups"
        backup.mkdir(mode=0o700)
        output = backup / "pre-update-fresh.sql.gz"
        self._enable_schema_migrate(snapshot=output)
        snapshot = self.folder / "snapshot"
        snapshot.write_text("#!/bin/sh\n"
                            f"printf 'snapshot:payload\\n' >> '{self.hook_log}'\n"
                            f"umask 077\nsleep 0.02\nprintf 'SELECT 1;' | /usr/bin/gzip -c > '{output}'\n")
        return backup, output

    def test_native_opt_in_accepts_new_private_snapshot_before_migration(self):
        backup, output = self._prepare_native_valid_snapshot()
        status, error = self._run_native_update(backup)
        self.assertEqual(status, 0, error)
        self.assertEqual(gzip.decompress(output.read_bytes()), b"SELECT 1;")
        self.assertEqual(self.hook_log.read_text().splitlines(), [
            "snapshot:payload", "schema_migrate:payload", "schema_gate:payload",
            "restart:v1.1.0", "readiness:v1.1.0",
        ])

    def test_native_snapshot_full_verification_timeout_is_fail_closed(self):
        backup, _ = self._prepare_native_valid_snapshot()
        real_run = subprocess.run
        verify_calls = []

        def run(cmd, **kwargs):
            if tuple(cmd[:3]) == ("/usr/bin/python3", "-I", "-c"):
                self.assertGreater(kwargs["timeout"], 0)
                self.assertLessEqual(kwargs["timeout"], 45)
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertTrue(stat.S_ISREG(os.fstat(kwargs["stdin"].fileno()).st_mode))
                self.assertNotIn("DB_PASSWORD", kwargs["env"])
                verify_calls.append(cmd)
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], output=b"private-db-value")
            return real_run(cmd, **kwargs)

        with patch.object(subprocess, "run", run):
            status, error = self._run_native_update(backup)
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(status, 1, error)
        self.assertIn("snapshot artifact", error)
        self.assertNotIn("private-db-value", error)
        self.assertEqual(self.hook_log.read_text().splitlines(), ["snapshot:payload"])
        self.check_old_untouched()

    def test_native_snapshot_must_remain_same_file_after_integrity_check(self):
        for kind in ("rewrite", "replace"):
            with self.subTest(kind=kind):
                self.setUp()
                backup, output = self._prepare_native_valid_snapshot()
                real_run = subprocess.run
                verify_calls = []

                def run(cmd, **kwargs):
                    result = real_run(cmd, **kwargs)
                    if tuple(cmd[:3]) == ("/usr/bin/python3", "-I", "-c"):
                        self.assertEqual(result.returncode, 0)
                        verify_calls.append(cmd)
                        changed = output if kind == "rewrite" else backup / "replacement"
                        changed.write_bytes(gzip.compress(b"SELECT 'different complete dump';"))
                        changed.chmod(0o600)
                        if kind == "replace":
                            os.replace(changed, output)
                    return result

                with patch.object(subprocess, "run", run):
                    status, error = self._run_native_update(backup)
                self.assertEqual(len(verify_calls), 1)
                self.assertEqual(status, 1, error)
                self.assertIn("snapshot artifact", error)
                self.assertEqual(self.hook_log.read_text().splitlines(), ["snapshot:payload"])
                self.check_old_untouched()

    def test_manifest_byte_change_fails_before_download_or_hooks(self):
        manifest, _, _ = self.sign()
        manifest.write_bytes(manifest.read_bytes() + b" ")
        r = self.run_cli("update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("signature verification failed", r.stderr)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_artifact_digest_mismatch_fails_before_hooks_or_switch(self):
        _, _, artifact = self.sign()
        artifact.write_bytes(b"corrupt")
        r = self.run_cli("update")
        self.assertIn("SHA-256 mismatch", r.stderr)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_incompatible_floor_fails_without_hooks_or_switch(self):
        self.sign(minimum="1.0.9")
        r = self.run_cli("update")
        self.assertIn("below compatibility floor", r.stderr)
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_signed_unsafe_archive_is_not_opened_outside_staging(self):
        member = tarfile.TarInfo("../outside")
        member.size = 1
        self.sign(member=member)
        r = self.run_cli("update")
        self.assertIn("unsafe release archive member", r.stderr)
        self.assertFalse((self.root / "outside").exists())
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_duplicate_member_and_existing_candidate_fail_closed(self):
        self.sign(duplicate=True)
        r = self.run_cli("update")
        self.assertIn("duplicate or excessive archive members", r.stderr)
        self.sign()
        candidate = self.root / "releases/v1.1.0"
        candidate.mkdir()
        (candidate / "keep").write_text("must be left alone")
        r = self.run_cli("update")
        self.assertIn("refusing to overwrite", r.stderr)
        self.assertEqual((candidate / "keep").read_text(), "must be left alone")
        self.check_old_untouched()

    def test_schema_gate_rejection_does_not_switch_or_run_services(self):
        self.sign()
        gate = self.folder / "schema_gate"
        gate.write_text("#!/bin/sh\nexit 1\n")
        r = self.run_cli("update")
        self.assertEqual(r.returncode, 1)
        self.assertIn("schema gate failed", r.stderr)
        self.assertNotIn("restart", self.hook_log.read_text())
        self.check_old_untouched()

        scope = runpy.run_path(str(UPDATER))
        fake_ops = SimpleNamespace(reserved_operation=lambda: "op123", refresh_cli=lambda *a, **kw: None)
        argv = [str(UPDATER), "update", "--root", str(self.root), "--config", str(self.cfg),
                "--expected-current", "v1.0.0", "--operation-id", "op123"]
        with patch.dict(scope["main"].__globals__, {"NATIVE_ROOT": self.root}), \
                patch.object(scope["registration_redis"], "require_candidate_acl", lambda *_a, **_kw: None), \
                patch.dict(sys.modules, {"native_ops": fake_ops}), \
                patch.object(sys, "argv", argv):
            self.assertEqual(scope["main"](), 6)
        self.assertNotIn("restart", self.hook_log.read_text())
        self.check_old_untouched()

    def test_candidate_restart_failure_restores_and_verifies_old_release(self):
        self.sign()
        restart = self.folder / "restart"
        with restart.open("a") as script:
            script.write('test "${UNION_CANDIDATE_RELEASE##*/}" = v1.0.0\n')
        r = self.run_cli("update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("previous release restored and healthy", r.stderr)
        self.assertIn("readiness:v1.0.0", self.hook_log.read_text())
        self.check_old_untouched()

    def test_https_uses_product_user_agent_with_or_without_download_key(self):
        scope = runpy.run_path(str(UPDATER))
        key = self.folder / "request-key"
        key.write_text("synthetic-updater-key")
        key.chmod(0o600)
        release_source = scope["ReleaseSource"]
        for enabled in (False, True):
            config = {"base_url": "https://updates.example.invalid"}
            if enabled:
                config["download_key_file"] = str(key)
            request = capture = SimpleNamespace()
            def open_request(req, timeout):
                capture.headers = dict(req.header_items())
                capture.timeout = timeout
                return request
            with patch.dict(release_source.open.__globals__, {
                "build_opener": lambda _: SimpleNamespace(open=open_request),
            }):
                self.assertIs(release_source(config).open("stable/manifest.json"), request)
            self.assertEqual(capture.headers.get("User-agent"), "union-update/1.0")
            self.assertEqual(capture.headers.get("X-union-update-key"),
                             "synthetic-updater-key" if enabled else None)
            self.assertEqual(capture.timeout, 15)

    def test_readiness_default_allows_a_55_second_cold_start(self):
        self._simulate_readiness(candidate_at=55)
        self.assertEqual((self.root / "current").resolve().name, "v1.1.0")

    def test_readiness_timeout_restores_previous_pointer_and_polls_its_cold_start(self):
        _, attempts = self._simulate_readiness(candidate_at=121, rollback_at=55)
        self.assertEqual(attempts["v1.1.0"], list(range(120)))
        self.assertEqual(attempts["v1.0.0"], list(range(56)))
        self.check_old_untouched()

    def test_readiness_overrides_are_bounded_and_rollback_can_time_out(self):
        elapsed, _ = self._simulate_readiness(candidate_at=31, rollback_at=91,
                                              readiness_timeout=20, rollback_readiness_timeout=25)
        self.assertEqual(elapsed, 45)
        self.check_old_untouched()
        scope = runpy.run_path(str(UPDATER))
        for invalid in (True, 0, 901, "120", None):
            with self.assertRaises(scope["UpdateError"]):
                scope["configured_timeout"]({"time": invalid}, "time", 120)

    def _simulate_readiness(self, *, candidate_at, rollback_at=None, **overrides):
        scope = runpy.run_path(str(UPDATER))
        switch = scope["switch_and_check"]
        candidate = Path("releases/v1.1.0")
        (self.root / candidate).mkdir()
        self.make_tree(self.root / candidate, "1.1.0")
        tick = 0
        restarted = {}
        attempts = {"v1.1.0": [], "v1.0.0": []}

        def hook(name, old, new, timeout):
            if name == "restart":
                restarted[new.name] = tick
                return True
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
            elapsed = tick - restarted[new.name]
            attempts[new.name].append(elapsed)
            return elapsed >= (candidate_at if new.name == candidate.name else rollback_at)

        def sleep(seconds):
            nonlocal tick
            self.assertEqual(seconds, 1)
            tick += seconds

        with patch.dict(switch.__globals__, {"run_hook": hook,
                "time": SimpleNamespace(monotonic=lambda: tick, sleep=sleep)}):
            args = (self.root, Path("releases/v1.0.0"), None, candidate,
                    {"restart": "restart", "readiness": "ready"})
            if rollback_at is None:
                switch(*args, **overrides)
            else:
                recovered = rollback_at < overrides.get("rollback_readiness_timeout", 90)
                expected = "restored and healthy" if recovered else "recovery did not pass"
                with self.assertRaisesRegex(scope["UpdateError"], expected):
                    switch(*args, **overrides)
        return tick, attempts

    def test_pre_update_snapshot_can_run_while_updater_owns_update_lock(self):
        scope = runpy.run_path(str(UPDATER))
        capture = runpy.run_path(str(UPDATER.parent.parent / "hooks/snapshot"))["capture"]
        backup = self.folder / "backups"
        backup.mkdir(mode=0o700)
        restore_lock = self.folder / "restore.lock"
        with scope["exclusive_lock"](self.root):
            # Prove the lock really excludes a separate open file description.
            with self.assertRaisesRegex(scope["UpdateError"], "another release operation"):
                with scope["exclusive_lock"](self.root):
                    self.fail("lock was not acquired")
            output = capture(backup, restore_lock, dump=("/usr/bin/printf", "SELECT 1;"))
        self.assertEqual(gzip.decompress(output.read_bytes()), b"SELECT 1;")
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        self.assertEqual(list(backup.iterdir()), [output])
        with self.assertRaisesRegex(RuntimeError, "empty"):
            capture(backup, restore_lock, dump=("/usr/bin/true",))
        with self.assertRaisesRegex(RuntimeError, "export failed"):
            capture(backup, restore_lock, dump=("/usr/bin/false",))
        self.assertEqual(list(backup.iterdir()), [output])

    def test_standard_readiness_waits_for_both_units_and_http_200(self):
        ready = runpy.run_path(str(UPDATER.parent.parent / "hooks/readiness"))["ready"]
        for jobs, inactive, http_status, expected in (
            (b"restart pending", None, 200, False),
            (b"", "union-worker.service", 200, False),
            (b"", "union-app.service", 200, False),
            (b"", None, 204, False),
            (b"", None, 200, True),
        ):
            commands = []
            def run(command, **kwargs):
                commands.append(command)
                return SimpleNamespace(returncode=int(command[-1] == inactive), stdout=jobs)
            with patch.dict(ready.__globals__, {"subprocess": SimpleNamespace(
                    run=run, DEVNULL=-1, PIPE=-1, SubprocessError=subprocess.SubprocessError),
                    "HTTPConnection": lambda host, port, timeout: SimpleNamespace(
                        request=lambda *_: None, close=lambda: None,
                        getresponse=lambda: SimpleNamespace(status=http_status))}):
                self.assertIs(ready(), expected)
            self.assertIn("list-jobs", commands[0])

    def test_local_offline_verification_can_prepare_without_activating(self):
        manifest, sig, artifact = self.sign()
        target = self.root / "releases/v1.1.0"
        r = self.run_cli("verify", "--manifest", str(manifest), "--signature", str(sig),
                         "--artifact", str(artifact), "--public-key", str(self.pub),
                         "--prepare-dir", str(target))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((target / "VERSION").read_text(), "1.1.0")
        self.assertFalse(self.hook_log.exists())
        self.check_old_untouched()

    def test_release_switch_syncs_and_rolls_back_union_runtime_wrapper(self):
        scope = runpy.run_path(str(UPDATER))
        sync = scope["sync_runtime_wrapper"]
        restore = scope["restore_runtime_wrapper"]
        old_wrapper = b"#!/bin/bash\n# v1.0.0\n"
        new_wrapper = b"#!/bin/bash\n# v1.1.0\n"
        installed = self.root / "bin/union-runtime"
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_bytes(old_wrapper)
        installed.chmod(0o755)

        candidate = self.root / "releases/v1.1.0"
        candidate_wrapper = candidate / "deploy/linux/bin/union-runtime"
        candidate_wrapper.parent.mkdir(parents=True, exist_ok=True)
        candidate_wrapper.write_bytes(new_wrapper)

        previous, changed = sync(self.root, candidate)
        self.assertTrue(changed)
        self.assertEqual(previous, old_wrapper)
        self.assertEqual(installed.read_bytes(), new_wrapper)
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o755)

        # Idempotent when already in sync.
        _, changed_again = sync(self.root, candidate)
        self.assertFalse(changed_again)

        # Rollback restores the prior wrapper bytes.
        restore(self.root, self.old, previous)
        self.assertEqual(installed.read_bytes(), old_wrapper)
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o755)

        # Rejects CRLF in candidate wrapper.
        candidate_wrapper.write_bytes(b"#!/bin/bash\r\n")
        with self.assertRaisesRegex(scope["UpdateError"], "CR/CRLF"):
            sync(self.root, candidate)
