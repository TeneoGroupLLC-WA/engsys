"""Check that the data-only lane's workflow runs only from the default branch's copy."""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_data_checks_run_only_on_pull_request_target():
    text = (WORKFLOWS / "data-checks.yml").read_text()
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "pull_request_target:" in triggers
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["pull_request_target"]
    assert "secrets." not in text and "environment:" not in text
    assert "ref: ${{ github.workflow_sha }}" in text
    assert "github.event.pull_request.head.sha }}" in text
    for line in text.splitlines():
        assert "head.ref" not in line and "pull_request.title" not in line
