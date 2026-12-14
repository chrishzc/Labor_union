"""A gate must not turn skipped checks into a green job."""

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_collectreport(report):
    if report.nodeid.startswith("tests/ci_gates/") and report.skipped:
        report.outcome = "failed"
        report.longrepr = f"CI gate collection must not skip: {report.nodeid}\n{report.longrepr}"


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.nodeid.startswith("tests/ci_gates/") and (report.skipped or hasattr(report, "wasxfail")):
        report.outcome = "failed"
        report.longrepr = f"CI gate test must not skip or xfail: {report.nodeid}\n{report.longrepr}"
