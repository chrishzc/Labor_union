"""Linux release construction is scoped, signed, and safe to relocate."""
from pathlib import Path
import json
import subprocess
import sys
import tarfile

import pytest

from deploy.linux import package_release as release


PROJECT_ROOT = Path(__file__).resolve().parents[7]
PACKAGER = PROJECT_ROOT / "deploy/linux/package_release.py"


def sandbox(tmp_path):
    repo, runtime, vendor, frontend = (tmp_path / name for name in ("repo", "runtime", "vendor", "frontend"))
    for directory in (repo, runtime, vendor, frontend):
        directory.mkdir()
    files = {
        "api/main.py": "# standalone fixture\n",
        "api/.ENV": "credential-not-for-a-bundle\n",
        "deploy/linux/bin/unionctl": "#!/bin/sh\n",
        "outputs/captured.txt": "not application source\n",
        "document/line/AI客服QA題庫.jsonl": '{"id":"fixture"}\n',
        "document/line/internal-notes.txt": "not application source\n",
    }
    for name, value in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    (repo / "api/runtime-record.json").write_text('{"ignored_for_bundle":true}')
    (runtime / "bin").mkdir()
    (runtime / "bin/python3.14").write_text("#!/bin/sh\n")
    (runtime / "bin/python3.14").chmod(0o755)
    (runtime / "bin/python3").symlink_to("python3.14")
    (vendor / "real_module.py").write_text("# vendor fixture\n")
    (frontend / "index.html").write_text("<p>fixture</p>")
    return repo, runtime, vendor, frontend


def test_signed_linux_package_excludes_secrets_and_flattens_internal_links(tmp_path):
    repo, runtime, vendor, frontend = sandbox(tmp_path)
    out = tmp_path / "release"
    private_key, public_key = tmp_path / "private.pem", tmp_path / "public.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(private_key)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(private_key), "-pubout", "-out", str(public_key)], check=True)
    subprocess.run([
        sys.executable, str(PACKAGER), "--repo", str(repo), "--runtime", str(runtime),
        "--vendor", str(vendor), "--frontend", str(frontend), "--output", str(out),
        "--version", "1.2.3", "--min-compatible-version", "1.0.0",
        "--origin", "https://updates.example.invalid", "--signing-key", str(private_key),
    ], check=True)
    archive = out / "union-v1.2.3-linux-x64.tar.gz"
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
        assert set(release.MANDATORY).issubset(names)
        assert not any("private.pem" in name or name.startswith("outputs/") for name in names)
        assert "api/.ENV" not in names and "api/runtime-record.json" not in names
        assert "document/line/internal-notes.txt" not in names
        assert tar.extractfile("document/line/AI客服QA題庫.jsonl").read() == (repo / "document/line/AI客服QA題庫.jsonl").read_bytes()
        assert tar.getmember("runtime/bin/python3").isfile()
        assert tar.getmember("runtime/bin/python3").mode == 0o755
        assert not any(member.issym() or member.islnk() for member in tar)
    manifest = out / "manifest.json"
    assert json.loads(manifest.read_text())["sha256"] == release.checksum(archive)
    subprocess.run([
        "openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", str(public_key),
        "-in", str(manifest), "-sigfile", str(out / "manifest.json.sig"),
    ], check=True)
    manifest.write_bytes(manifest.read_bytes() + b" ")
    bad = subprocess.run([
        "openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", str(public_key),
        "-in", str(manifest), "-sigfile", str(out / "manifest.json.sig"),
    ], check=False)
    assert bad.returncode != 0


def test_package_rejects_runtime_link_outside_its_source(tmp_path):
    _, runtime, _, _ = sandbox(tmp_path)
    outside = tmp_path / "do-not-package"
    outside.write_text("external fixture")
    (runtime / "bin/leak").symlink_to(outside)
    with pytest.raises(ValueError, match="external or cyclic link"):
        release.copy_verified_tree(runtime, tmp_path / "copy")


@pytest.mark.parametrize("origin", [
    "http://updates.example.invalid", "https://user:secret@updates.example.invalid",
    "https://updates.example.invalid/unexpected", "https://updates.example.invalid/?secret",
])
def test_package_rejects_untrusted_release_origin(origin):
    with pytest.raises(ValueError, match="release origin"):
        release.release_url(origin, "union-v1.0.0-linux-x64.tar.gz")
