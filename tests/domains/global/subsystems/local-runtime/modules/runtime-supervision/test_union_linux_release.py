"""Exercise the release client with an ephemeral signing key and local fixtures."""

from argparse import Namespace
from hashlib import sha256
import io
import json
import runpy
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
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
        self.assertIn("schema gate failed", r.stderr)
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

    def test_readiness_timeout_restores_previous_pointer_and_checks_old_service(self):
        scope = runpy.run_path(str(UPDATER))
        switch = scope["switch_and_check"]
        candidate = Path("releases/v1.1.0")
        (self.root / candidate).mkdir()
        self.make_tree(self.root / candidate, "1.1.0")
        calls = []

        def hook(name, old, new, timeout):
            calls.append((name, new.name))
            return name != "ready" or new == self.old

        with patch.dict(switch.__globals__, {"run_hook": hook}), \
                patch.object(scope["time"], "monotonic", side_effect=(10, 11, 11, 40)), \
                patch.object(scope["time"], "sleep"):
            with self.assertRaisesRegex(scope["UpdateError"], "previous release restored and healthy"):
                switch(self.root, Path("releases/v1.0.0"), None, candidate, {
                    "restart": "restart", "readiness": "ready",
                })
        self.assertEqual(calls, [
            ("restart", "v1.1.0"), ("ready", "v1.1.0"),
            ("restart", "v1.0.0"), ("ready", "v1.0.0"),
        ])
        self.check_old_untouched()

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
