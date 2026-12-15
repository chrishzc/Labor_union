"""Linux release construction is scoped, signed, and safe to relocate."""
from pathlib import Path
import os
import shlex
import shutil
from types import SimpleNamespace
import json
import subprocess
import sys
import tarfile

import pytest

from deploy.linux import install as installer, package_release as release
from infrastructure.runtime.react_admin_artifact import validate_react_admin_artifact
from scripts.build_react_admin_artifact import build_artifact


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


def test_signed_identical_frontends_pass_the_installer_gate(tmp_path, monkeypatch):
    repo, portable, vendor, source = sandbox(tmp_path)
    # A signed, relocatable fixture using the test interpreter. Only unrelated
    # bundled native dependency checks are substituted, not staging or the gate.
    inherited_pythonpath = os.environ.get("PYTHONPATH", "")
    entry = portable / "bin/python3.14"
    entry.write_text(
        "#!/bin/sh\nexport PYTHONPATH=\"$PYTHONPATH\":"
        + shlex.quote(inherited_pythonpath)
        + "\nexec " + shlex.quote(sys.executable) + ' "$@"\n',
        encoding="utf-8",
    )
    (source / "index.html").write_text('<div id="root"></div>', encoding="utf-8")
    (source / "assets").mkdir()
    (source / "assets/index-abcdefgh.js").write_text("console.log('unchanged')", encoding="utf-8")
    for relative in (
        "infrastructure/runtime/react_admin_artifact.py",
        "infrastructure/runtime/react_admin_api_compatibility.py",
        "config/react_admin_api_compatibility.registry.json",
    ):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative, target)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    key, pub = tmp_path / "signing.pem", tmp_path / "public.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(key)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)], check=True)

    def signed(version, *, legacy=False):
        frontend = tmp_path / f"frontend-{version}"
        assert build_artifact(
            frontend, source=source, source_ref=version,
            linux_release_version=None if legacy else version,
        )["healthy"]
        out = tmp_path / f"release-{version}"
        subprocess.run([
            sys.executable, str(PACKAGER), "--repo", str(repo), "--runtime", str(portable),
            "--vendor", str(vendor), "--frontend", str(frontend), "--output", str(out),
            "--version", version, "--min-compatible-version", "1.0.0",
            "--origin", "https://updates.example.invalid", "--signing-key", str(key),
        ], check=True)
        return out

    old = signed("1.2.2", legacy=True)
    old_other = signed("1.2.1", legacy=True)
    previous = signed("1.2.3")
    current = signed("1.2.4")
    monkeypatch.setattr(installer, "verify_release_runtime", lambda _: None)

    def gate(first, second, label):
        staging = tmp_path / label
        staging.mkdir()
        return installer.verified_releases(
            SimpleNamespace(release=first, previous_release=second, public_key=pub),
            staging, tmp_path / "opt",
        )

    with pytest.raises(installer.InstallBlocked, match="dual artifact manifest gate"):
        gate(old, old_other, "legacy-collision")
    gate(current, old, "mixed")
    cv, croot, pv, proot = gate(current, previous, "new-pair")
    assert (cv, pv) == ("v1.2.4", "v1.2.3")
    c = validate_react_admin_artifact(croot / "ui_react/dist")
    p = validate_react_admin_artifact(proot / "ui_react/dist")
    assert c.files == p.files
    assert c.artifact_version != p.artifact_version



@pytest.mark.parametrize(("version", "tag", "publish", "expected"), [
    ("1.0.0", "", "false", "1.0.0"),
    ("1.0.0", "v2.3.4", "false", "2.3.4"),
    ("3.4.5", "", "false", "3.4.5"),
    ("3.4.5", "v3.4.5", "true", "3.4.5"),
    ("3.4.5", "v3.4.6", "true", None),
    ("1.2.3\nOTHER=value", "", "false", None),
])
def test_release_workflow_resolves_one_version_for_builder_and_packager(
    tmp_path, version, tag, publish, expected,
):
    import yaml

    workflow = yaml.safe_load((PROJECT_ROOT / ".github/workflows/release-linux.yml").read_text(encoding="utf-8"))
    steps = {step["name"]: step["run"] for step in workflow["jobs"]["build"]["steps"] if "run" in step and "name" in step}
    output = tmp_path / "github-env"
    result = subprocess.run(
        ["bash", "-c", steps["Resolve effective release version"]],
        env={**os.environ, "RELEASE_VERSION": version, "TAG_REF": tag, "PUBLISH": publish, "GITHUB_ENV": str(output)},
        capture_output=True, text=True,
    )
    if expected is None:
        assert result.returncode != 0 and not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="utf-8") == f"RELEASE_VERSION={expected}\n"
    assert '--linux-release-version "$RELEASE_VERSION"' in steps["Build checked React artifact"]
    pack = steps["Assemble package and verify signature, contents, and relocatable entrypoint"]
    assert '--version "$RELEASE_VERSION"' in pack
    assert ' RELEASE_VERSION=' not in pack
