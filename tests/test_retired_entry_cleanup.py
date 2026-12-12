from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_retired_entries_no_longer_ship() -> None:
    retired = (
        "infrastructure/file/libreoffice_contract_renderer.py",
        "api/routes/llm_configuration.py",
        "api/dependencies/llm_configuration.py",
        "api/dependencies/service_day_log_reminders.py",
        "infrastructure/mysql/service_day_log_reminder_repository.py",
        "api/schemas/line_onboarding.py",
        "subsystems/line/knowledge_question_application.py",
        "ui_react/src/pages/FileSettingsPage.tsx",
        "ui_react/src/pages/StorageManagementPage.tsx",
        "ui_react/src/pages/line_management/AlertGroupSecurity.tsx",
    )
    assert [path for path in retired if (ROOT / path).exists()] == []


def test_setup_readme_does_not_point_to_retired_nas_runbook() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "(deployment/nas/README.md)" not in readme
    assert "(scripts/scripts_map.md)" in readme
    assert (ROOT / "scripts/scripts_map.md").is_file()
