"""Guards on the GitHub Actions workflows, read as text (no YAML parser needed)."""

import re
from pathlib import Path

from cinema_digest.send_gate import MAX_WAIT, SEND_STEP

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _read(name: str) -> str:
    return (WORKFLOWS / name).read_text()


def _all():
    return {p.name: p.read_text() for p in WORKFLOWS.glob("*.yml")}


def test_no_workflow_skips_silently_when_a_secret_is_missing():
    # A missing secret must turn the run red. "warning ... exit 0" kept the
    # old rebuild green for 39 days while it did nothing.
    for name, text in _all().items():
        assert not re.search(r"::warning::[^\n]*not set[^\n]*\n\s*exit 0", text), name


def test_website_deploy_fails_without_its_secrets_and_checks_the_live_site():
    text = _read("deploy_site.yml")
    assert "NETLIFY_AUTH_TOKEN" in text and "NETLIFY_SITE_ID" in text
    assert re.search(r"::error::Missing repository secret", text)
    assert "exit 1" in text
    assert "playwright install --with-deps chromium" in text
    assert "cinema_digest.site_check" in text


def test_actions_are_on_node_24_versions():
    # checkout@v4, setup-python@v5 and cache@v4 run on the deprecated Node 20
    minimum = {"actions/checkout": 5, "actions/setup-python": 6, "actions/cache": 5, "actions/upload-artifact": 6}
    for name, text in _all().items():
        for action, version in re.findall(r"uses:\s*(actions/[\w-]+)@v(\d+)", text):
            assert int(version) >= minimum.get(action, 0), f"{name}: {action}@v{version}"


def test_github_is_asked_every_hour_so_one_run_is_ready_by_6pm():
    # GitHub started the 12:17 timer between 19:22 and 10:56 the next day in Dec 2026, so one timer is not enough (DEC-7)
    text = _read("cinema_digest.yml")
    assert re.findall(r"cron:\s*'([^']+)'", text) == ["17 18-23 * * 1", "17 * * * 2"]


def test_the_gate_decides_whether_a_timed_run_sends():
    text = _read("cinema_digest.yml")
    gate, send = text.split("  send-digest:")
    assert "python3 -m cinema_digest.send_gate" in gate
    assert int(re.search(r"timeout-minutes: (\d+)", gate).group(1)) > MAX_WAIT.total_seconds() / 60
    assert "(dry run)" in re.search(r"^run-name:.*$", text, re.MULTILINE).group()
    assert "needs: gate" in send and "needs.gate.outputs.send == 'true'" in send
    # The gate recognises a sent digest by this step
    assert f"- name: {SEND_STEP}" in send
    # A run that sends nothing must still keep the timer from being switched off
    assert "cinema_digest.yml/enable" in gate


def test_digest_run_saves_its_output_and_checks_it_against_the_pages():
    text = _read("cinema_digest.yml")
    assert "--report run-report" in text
    assert "actions/upload-artifact@" in text
    assert "python -m cinema_digest.run_check run-report/listings_check.json" in text
    # A manual dry run builds everything but sends no email
    assert re.search(r"dry_run:\s*\n\s*description:", text)
    assert "DRY_RUN: ${{ inputs.dry_run" in text


def test_tests_run_on_a_schedule_and_require_the_browser_tests():
    text = _read("tests.yml")
    assert re.search(r"^\s*schedule:\s*\n\s*- cron:", text, re.MULTILINE)
    assert "REQUIRE_BROWSER_TESTS" in text
    assert "playwright install --with-deps chromium" in text
