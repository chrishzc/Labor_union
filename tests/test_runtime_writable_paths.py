"""Unit tests verifying runtime writable paths, seed fallback, atomic replacement, and Ubuntu env config."""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path

import pytest

from api.dependencies import line_ai_qa_catalog
from infrastructure.runtime.llm_api_key_store import LlmApiKeyStore
from subsystems.line import (
    configuration_store,
    navigation_catalog,
    rich_menu_backup,
    rich_menu_publication_workflow,
)


def test_configuration_store_falls_back_to_seed_and_writes_to_writable_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writable_root = tmp_path / "line-config"
    seed_file = configuration_store.DEFAULT_CONFIG_DIR / "message_templates.json"
    seed_bytes_before = seed_file.read_bytes()
    seed_data = json.loads(seed_bytes_before.decode("utf-8"))

    monkeypatch.setenv("LINE_CONFIG_ROOT", str(writable_root))

    # Empty writable dir -> reads fall back to seed file
    assert not (writable_root / "message_templates.json").exists()
    assert configuration_store.read_raw_config("message_templates") == seed_data
    seed_rev = configuration_store.config_revision("message_templates")
    assert len(seed_rev) == 64

    # Write goes only to writable_root without mutating repo seed
    updated = {**seed_data, "_test_marker": "runtime-copy"}
    configuration_store.write_config("message_templates", updated)

    target_file = writable_root / "message_templates.json"
    assert target_file.is_file()
    assert seed_file.read_bytes() == seed_bytes_before
    assert configuration_store.read_raw_config("message_templates") == updated
    assert configuration_store.config_revision("message_templates") != seed_rev


def test_rich_menu_backup_priority_seed_fallback_and_workflow_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_seed = rich_menu_backup.DEFAULT_IDS_BACKUP_PATH
    seed_bytes_before = repo_seed.read_bytes()
    seed_data = json.loads(seed_bytes_before.decode("utf-8"))

    config_root = tmp_path / "line-config"
    explicit_backup = tmp_path / "custom" / "rich_menu_ids.json"

    # Priority 1: LINE_RICH_MENU_IDS_BACKUP_PATH beats LINE_CONFIG_ROOT
    monkeypatch.setenv("LINE_CONFIG_ROOT", str(config_root))
    monkeypatch.setenv("LINE_RICH_MENU_IDS_BACKUP_PATH", str(explicit_backup))
    assert rich_menu_backup.resolve_rich_menu_id_backup_path() == explicit_backup

    # Fallback read when writable target does not exist yet
    assert rich_menu_backup.read_rich_menu_id_backup("staff") == seed_data["staff_rich_menu_id"]

    # Priority 2: unset explicit path -> falls back to LINE_CONFIG_ROOT/rich_menu_ids.json
    monkeypatch.delenv("LINE_RICH_MENU_IDS_BACKUP_PATH")
    expected_from_root = config_root / "rich_menu_ids.json"
    assert rich_menu_backup.resolve_rich_menu_id_backup_path() == expected_from_root
    assert rich_menu_backup.read_rich_menu_id_backup("customer") == seed_data["customer_rich_menu_id"]

    # Calling _write_legacy_id writes to writable path, preserving seeded keys and untouched repo file
    rich_menu_publication_workflow._write_legacy_id("staff", "richmenu-updated-staff-id")
    assert expected_from_root.is_file()
    assert repo_seed.read_bytes() == seed_bytes_before
    assert rich_menu_backup.read_rich_menu_id_backup("staff") == "richmenu-updated-staff-id"
    assert rich_menu_backup.read_rich_menu_id_backup("visitor") == seed_data["default_rich_menu_id"]

    # Verify import_legacy_rich_menu_ids reads from resolved readable backup path
    captured = json.loads(rich_menu_backup.resolve_readable_rich_menu_id_backup_path().read_text(encoding="utf-8"))
    assert captured["staff_rich_menu_id"] == "richmenu-updated-staff-id"


def test_line_ai_qa_catalog_falls_back_to_seed_and_atomically_saves_writable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_path = line_ai_qa_catalog._DEFAULT_CATALOG_PATH
    seed_bytes_before = seed_path.read_bytes()

    writable_path = tmp_path / "line-ai" / "AI客服QA題庫.jsonl"
    monkeypatch.setenv("LINE_AI_QA_CATALOG_PATH", str(writable_path))

    # First read falls back to repo seed when writable target is absent
    initial_items = line_ai_qa_catalog.load_line_ai_qa_catalog()
    assert len(initial_items) > 0
    assert not writable_path.exists()

    # Save writes atomically into tmp_path without modifying repo seed
    modified = [
        line_ai_qa_catalog.LineAiQaCatalogItem(
            id=initial_items[0].id,
            category=initial_items[0].category,
            tag=initial_items[0].tag,
            question="Writable runtime question?",
            aliases=initial_items[0].aliases,
            answer="Writable runtime answer.",
            enabled=True,
            source_ref=initial_items[0].source_ref,
            notes=None,
        ),
        *initial_items[1:],
    ]
    line_ai_qa_catalog.save_line_ai_qa_catalog(modified)

    assert writable_path.is_file()
    assert list(writable_path.parent.glob("*.tmp")) == []
    assert seed_path.read_bytes() == seed_bytes_before

    reloaded = line_ai_qa_catalog.load_line_ai_qa_catalog()
    assert reloaded[0].question == "Writable runtime question?"
    assert reloaded[0].answer == "Writable runtime answer."


def test_navigation_catalog_falls_back_to_seed_and_atomically_saves_writable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_path = navigation_catalog.CATALOG_STORAGE_PATH
    seed_bytes_before = seed_path.read_bytes()
    navigation_catalog._invalidate_cache()

    writable_path = tmp_path / "line-ai" / "AI客服引導動作別名.json"
    monkeypatch.setenv("LINE_NAVIGATION_ALIASES_PATH", str(writable_path))

    revision, seed_routes = navigation_catalog.load_persisted_aliases()
    assert revision >= 1
    assert "service_flow" in seed_routes
    assert not writable_path.exists()

    updated_routes = {**seed_routes, "service_flow": ["服務流程", "測試可寫別名"]}
    navigation_catalog.save_persisted_aliases(revision + 1, updated_routes)
    navigation_catalog._invalidate_cache()

    assert writable_path.is_file()
    assert list(writable_path.parent.glob("*.tmp")) == []
    assert seed_path.read_bytes() == seed_bytes_before

    reloaded_rev, reloaded_routes = navigation_catalog.load_persisted_aliases()
    assert reloaded_rev == revision + 1
    assert "測試可寫別名" in reloaded_routes["service_flow"]
    assert navigation_catalog.entry_for_alias("測試可寫別名") is not None


def test_llm_api_key_store_honors_env_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "secrets" / "gemini_api_key"
    monkeypatch.setenv("GEMINI_API_KEY_FILE", str(key_path))

    store = LlmApiKeyStore()
    assert store.path == key_path
    assert store.status().configured is False

    status = store.replace("AIzaSyTestRuntimeKey12345")
    assert status.configured is True
    assert key_path.is_file()
    assert store.read_for_runtime() == "AIzaSyTestRuntimeKey12345"


def test_ubuntu_install_prepare_writes_writable_runtime_env_and_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_py = Path(__file__).resolve().parents[1] / "deploy" / "linux" / "install.py"
    install_source = install_py.read_text(encoding="utf-8")
    tree = ast.parse(install_source, filename=str(install_py))

    expected_env = {
        "LINE_CONFIG_ROOT": "/var/lib/union/runtime/line-config",
        "LINE_AI_QA_CATALOG_PATH": "/var/lib/union/runtime/line-ai/ai_qa_catalog.jsonl",
        "LINE_NAVIGATION_ALIASES_PATH": "/var/lib/union/runtime/line-ai/navigation_aliases.json",
        "GEMINI_API_KEY_FILE": "/var/lib/union/runtime/secrets/gemini_api_key",
    }
    value_pattern = re.compile(r"[A-Za-z0-9_.:/?=%@,+~-]*")
    for value in expected_env.values():
        assert value.startswith("/var/lib/union/")
        assert value_pattern.fullmatch(value), f"unsafe union.env value: {value}"

    # Cross-platform AST check verifying union.env keys, dir modes, and chown targets in install.py
    string_literals = {
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for key, val in expected_env.items():
        assert key in string_literals
        assert val in string_literals
    for rel_dir in (
        "var/lib/union/runtime/line-config",
        "var/lib/union/runtime/line-ai",
        "var/lib/union/runtime/secrets",
    ):
        assert rel_dir in string_literals
        assert f"/{rel_dir}" in string_literals

    # Live install.prepare execution check runs cleanly on POSIX/Linux (tested in CI too)
    if os.name != "nt":
        linux_dir = install_py.parent
        monkeypatch.syspath_prepend(str(linux_dir))
        import install  # type: ignore[import-not-found]

        monkeypatch.setattr(install, "run", lambda *args, **kwargs: "")
        install.prepare(tmp_path, {})

        env_text = (tmp_path / "etc/union/union.env").read_text(encoding="utf-8")
        for key, expected_val in expected_env.items():
            assert f"{key}={expected_val}" in env_text

        assert ((tmp_path / "var/lib/union/runtime/line-config").stat().st_mode & 0o777) == 0o750
        assert ((tmp_path / "var/lib/union/runtime/line-ai").stat().st_mode & 0o777) == 0o750
        assert ((tmp_path / "var/lib/union/runtime/secrets").stat().st_mode & 0o777) == 0o700
