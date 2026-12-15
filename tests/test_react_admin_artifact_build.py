"""
File: test_react_admin_artifact_build.py
Description: 驗證 React artifact 建置、Vite 快取資格白名單、環境洗滌與 fail-closed 契約。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from infrastructure.runtime.react_admin_artifact import (
    ReactAdminArtifactError,
    load_react_admin_runtime_from_environment,
    validate_react_admin_artifact,
)
from scripts import build_react_admin_artifact as artifact_builder
from scripts.build_react_admin_artifact import build_artifact


def _source(root: Path, marker: str = "current") -> Path:
    source = root / f"dist-{marker}"
    (source / "assets").mkdir(parents=True)
    (source / "index.html").write_text(
        '<!doctype html><div id="root"></div><script src="/admin/assets/index-abcdefgh.js"></script>',
        encoding="utf-8",
    )
    (source / "assets/index-abcdefgh.js").write_text(
        f"globalThis.__artifact = '{marker}'", encoding="utf-8"
    )
    return source


def test_build_creates_exact_versioned_manifest_without_overwrite(tmp_path: Path) -> None:
    source = _source(tmp_path)
    output = tmp_path / "artifacts" / "current"
    output.parent.mkdir()

    result = build_artifact(
        output,
        source=source,
        source_ref="release-current",
        api_compatibility_revision="react-admin-api-v1",
    )

    manifest = json.loads((output / "artifact-manifest.json").read_text(encoding="utf-8"))
    assert result["healthy"] is True
    assert manifest["source_ref"] == "release-current"
    assert {row["path"] for row in manifest["files"]} == {
        "index.html",
        "assets/index-abcdefgh.js",
    }
    assert all(len(row["sha256"]) == 64 for row in manifest["files"])
    with pytest.raises(ReactAdminArtifactError, match="already exists"):
        build_artifact(output, source=source)


def test_non_production_build_uses_registry_active_revision_without_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    monkeypatch.setenv("REACT_ADMIN_API_COMPATIBILITY_REVISION", "unknown-env")

    build_artifact(tmp_path / "artifact", source=source)
    manifest = json.loads(
        (tmp_path / "artifact" / "artifact-manifest.json").read_text(encoding="utf-8")
    )

    assert manifest["source_ref"] == "working-tree"
    assert manifest["api_compatibility_revision"] == "react-admin-api-v1"


@pytest.mark.parametrize("mutation", ["extra", "missing", "mismatch"])
def test_validation_rejects_inventory_and_digest_drift(
    tmp_path: Path, mutation: str
) -> None:
    source = _source(tmp_path)
    output = tmp_path / "artifact"
    build_artifact(output, source=source)
    if mutation == "extra":
        (output / "unexpected.txt").write_text("drift", encoding="utf-8")
    elif mutation == "missing":
        (output / "assets/index-abcdefgh.js").unlink()
    else:
        (output / "assets/index-abcdefgh.js").write_text("tampered", encoding="utf-8")

    with pytest.raises(ReactAdminArtifactError):
        validate_react_admin_artifact(output, workspace_root=tmp_path)


def test_validation_rejects_root_marker_and_workspace_root(tmp_path: Path) -> None:
    source = _source(tmp_path)
    output = tmp_path / "artifact"
    build_artifact(output, source=source)

    with pytest.raises(ReactAdminArtifactError, match="workspace root"):
        validate_react_admin_artifact(output, workspace_root=output)

    (output / "index.html").write_text("<main>wrong root</main>", encoding="utf-8")
    with pytest.raises(ReactAdminArtifactError):
        validate_react_admin_artifact(output, workspace_root=tmp_path)


def test_validation_rejects_artifact_root_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    output = tmp_path / "artifact"
    build_artifact(output, source=source)
    linked = tmp_path / "linked-artifact"
    try:
        linked.symlink_to(output, target_is_directory=True)
    except OSError:
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == linked or original(path))
    with pytest.raises(ReactAdminArtifactError, match="real directory"):
        validate_react_admin_artifact(linked, workspace_root=tmp_path)


def test_clean_build_creates_dist_before_resolve_and_missing_output_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "ui" / "dist"
    output = tmp_path / "new" / "nested" / "current"

    def create_frontend_dist(output: Path) -> None:
        output.mkdir(parents=True, exist_ok=True)
        (output / "index.html").write_text('<div id="root"></div>', encoding="utf-8")
        (output / "assets.js").write_text("ready", encoding="utf-8")

    monkeypatch.setattr(artifact_builder, "_run_frontend_build", create_frontend_dist)
    result = build_artifact(output, source=source, run_frontend_build=True)
    assert output.is_dir()
    assert result["healthy"] is True


def test_frontend_build_uses_locked_project_tools_and_isolated_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui_root = tmp_path / "ui"
    tsc = ui_root / "node_modules/typescript/bin/tsc"
    vite = ui_root / "node_modules/vite/bin/vite.js"
    tsc.parent.mkdir(parents=True)
    vite.parent.mkdir(parents=True)
    tsc.write_text("", encoding="utf-8")
    vite.write_text("", encoding="utf-8")
    node = tmp_path / "node.exe"
    node.write_text("", encoding="utf-8")
    commands: list[list[str]] = []

    class Completed:
        returncode = 0

    monkeypatch.setattr(artifact_builder, "UI_ROOT", ui_root)
    monkeypatch.setattr(artifact_builder, "_node_executable", lambda: node)
    monkeypatch.setattr(
        artifact_builder.subprocess,
        "run",
        lambda command, **_kwargs: commands.append(command) or Completed(),
    )

    output = tmp_path / "isolated-dist"
    artifact_builder._run_frontend_build(output)

    assert commands == [
        [str(node), str(tsc), "-b"],
        [
            str(node),
            str(vite),
            "build",
            "--outDir",
            str(output),
            "--emptyOutDir",
        ],
    ]


def test_build_rejects_source_root_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    linked = tmp_path / "linked-source"
    try:
        linked.symlink_to(source, target_is_directory=True)
    except OSError:
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == linked or original(path))
    with pytest.raises(ReactAdminArtifactError, match="real directory"):
        build_artifact(tmp_path / "artifact", source=linked)


def test_vite_manifest_extracts_only_bundler_versioned_js_and_css_without_exposing_dot_vite(
    tmp_path: Path,
) -> None:
    source = tmp_path / "vite-dist"
    (source / "assets").mkdir(parents=True)
    (source / ".vite").mkdir(parents=True)
    (source / "index.html").write_text(
        '<!doctype html><div id="root"></div>'
        '<script type="module" src="/test/assets/index-CsNYCnR6.js"></script>'
        '<link rel="stylesheet" href="/test/assets/index-Da987654.css">',
        encoding="utf-8",
    )
    (source / "assets/index-CsNYCnR6.js").write_text("export default 1;\n", encoding="utf-8")
    (source / "assets/index-Da987654.css").write_text("#root{margin:0}\n", encoding="utf-8")
    (source / "assets/logo-12345678.svg").write_text("<svg></svg>\n", encoding="utf-8")
    (source / "assets/public-copied-12345678.js").write_text("unverified();\n", encoding="utf-8")
    (source / "favicon.svg").write_text("<svg></svg>\n", encoding="utf-8")
    (source / ".vite/manifest.json").write_text(
        json.dumps(
            {
                "index.html": {
                    "file": "assets/index-CsNYCnR6.js",
                    "src": "index.html",
                    "isEntry": True,
                    "css": ["assets/index-Da987654.css"],
                },
                "src/logo.svg": {
                    "file": "assets/logo-12345678.svg",
                    "src": "src/logo.svg",
                },
            }
        ),
        encoding="utf-8",
    )

    output = tmp_path / "artifact"
    build_artifact(output, source=source, source_ref="vite-proven")
    validated = validate_react_admin_artifact(output, workspace_root=tmp_path)
    manifest = json.loads((output / "artifact-manifest.json").read_text(encoding="utf-8"))

    assert not (output / ".vite").exists()
    assert manifest["immutable_assets"] == [
        "assets/index-CsNYCnR6.js",
        "assets/index-Da987654.css",
    ]
    assert validated.immutable_assets == frozenset(
        {"assets/index-CsNYCnR6.js", "assets/index-Da987654.css"}
    )


def test_frontend_build_environment_scrubs_untrusted_vite_variables() -> None:
    sanitized = artifact_builder._build_frontend_environment(
        {
            "PATH": "/usr/bin",
            "VITE_PUBLIC_PATH_PREFIX": "/test",
            "VITE_ACCESS_CONTROL_PROFILE": "production",
            "VITE_LINE_DEVELOPMENT_USER_ID": "U-personal-secret",
            "VITE_UNEXPECTED_TOKEN": "should-not-leak",
        }
    )

    assert sanitized["REACT_ADMIN_ARTIFACT_BUILD"] == "1"
    assert sanitized["VITE_PUBLIC_PATH_PREFIX"] == "/test"
    assert sanitized["VITE_ACCESS_CONTROL_PROFILE"] == "production"
    assert "VITE_LINE_DEVELOPMENT_USER_ID" not in sanitized
    assert "VITE_UNEXPECTED_TOKEN" not in sanitized


@pytest.mark.parametrize(
    "invalid_entry",
    [
        ["index.html"],
        ["assets/missing-12345678.js"],
        ["assets/unhashed.js"],
        ["assets/logo-12345678.svg"],
    ],
)
def test_validation_rejects_invalid_immutable_asset_entries(
    tmp_path: Path, invalid_entry: list[str]
) -> None:
    source = _source(tmp_path)
    (source / "assets/unhashed.js").write_text("export {};\n", encoding="utf-8")
    (source / "assets/logo-12345678.svg").write_text("<svg></svg>\n", encoding="utf-8")
    output = tmp_path / "artifact"
    build_artifact(output, source=source)

    manifest_path = output / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("artifact_digest")
    manifest["immutable_assets"] = invalid_entry
    manifest["artifact_digest"] = artifact_builder._digest_bytes(
        artifact_builder._canonical_json(manifest)
    )
    manifest_path.write_bytes(artifact_builder._canonical_json(manifest))

    with pytest.raises(ReactAdminArtifactError, match="immutable asset"):
        validate_react_admin_artifact(output, workspace_root=tmp_path)


def test_linux_release_identity_preserves_windows_and_supports_identical_frontends(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path)
    old = tmp_path / "legacy-old"
    other = tmp_path / "legacy-other"
    previous = tmp_path / "linux-previous"
    current = tmp_path / "linux-current"
    rebuilt = tmp_path / "linux-rebuilt"
    # Two releases may have the exact same Git SHA as well as the same assets.
    opts = {"source": source, "source_ref": "same-source"}
    old_result = build_artifact(old, **opts)
    other_result = build_artifact(other, source=source, source_ref="another-source")
    manifest = json.loads((old / "artifact-manifest.json").read_text(encoding="utf-8"))
    inventory = json.dumps(manifest["files"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    legacy_id = "react-admin-" + hashlib.sha256(inventory.encode("utf-8")).hexdigest()[:16]
    assert old_result["artifact_version"] == other_result["artifact_version"] == legacy_id
    assert old_result["artifact_digest"] != other_result["artifact_digest"]
    previous_result = build_artifact(previous, linux_release_version="1.2.3", **opts)
    current_result = build_artifact(current, linux_release_version="1.2.4", **opts)
    assert current_result == build_artifact(rebuilt, linux_release_version="1.2.4", **opts)

    def load(first: Path, second: Path, selector: str = "current"):
        return load_react_admin_runtime_from_environment({
            "APP_ENV": "production",
            "REACT_ADMIN_CURRENT_ARTIFACT_DIR": str(first),
            "REACT_ADMIN_PREVIOUS_ARTIFACT_DIR": str(second),
            "REACT_ADMIN_ACTIVE_SELECTOR": selector,
        })

    with pytest.raises(ReactAdminArtifactError, match="identities must differ"):
        load(old, other)
    with pytest.raises(ReactAdminArtifactError, match="identities must differ"):
        load(current, rebuilt)
    mixed = load(current, old)
    assert mixed is not None and mixed.current.files == mixed.previous.files
    runtime = load(current, previous, "previous")
    assert runtime is not None
    assert runtime.active.artifact_version == previous_result["artifact_version"]
    assert runtime.current.artifact_version == current_result["artifact_version"]
    assert runtime.current.files == runtime.previous.files
    (previous / "assets/index-abcdefgh.js").write_text("tampered", encoding="utf-8")
    with pytest.raises(ReactAdminArtifactError, match="does not match its manifest"):
        load(current, previous)


@pytest.mark.parametrize("version", ["", "v1.2.3", "01.2.3", "1.2.3\nNEXT=value", "1.2.3-rc1"])
def test_linux_release_identity_rejects_invalid_versions_before_build(tmp_path, version) -> None:
    target = tmp_path / "artifact"
    with pytest.raises(ReactAdminArtifactError, match="canonical x.y.z"):
        build_artifact(target, run_frontend_build=True, linux_release_version=version)
    assert not target.exists()
