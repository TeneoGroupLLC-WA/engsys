"""Check what the data lane's branch guard reads. The guard's script is only as good as
the values that its step passes to it."""

from pathlib import Path

import yaml

DATA_CHECKS = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "data-checks.yml"


def test_the_file_checks_guard_reads_the_run_s_own_event_and_branches():
    first = yaml.safe_load(DATA_CHECKS.read_text())["jobs"]["route"]["steps"][0]
    assert first["name"] == "Refuse a run from another branch"
    assert "if" not in first
    assert "uses" not in first
    assert first["env"] == {
        "EVENT": "${{ github.event_name }}",
        "REF": "${{ github.ref }}",
        "DEFAULT": "${{ github.event.repository.default_branch }}",
    }
