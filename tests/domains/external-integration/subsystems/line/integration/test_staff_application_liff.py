"""Run the production static scripts against isolated UI and LINE boundaries."""

from pathlib import Path
from subprocess import run


ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "requirements.txt").is_file())


def test_staff_onboarding_static_ui():
    run(
        ["node", "--test", str(Path(__file__).with_name("staff_application_liff_ui.mjs"))],
        cwd=ROOT,
        check=True,
        timeout=30,
    )
