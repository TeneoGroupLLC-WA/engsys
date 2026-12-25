"""Check the gate settings and ci scripts that live outside the mutation source paths."""

import subprocess
import sys
from pathlib import Path

from engsys import gates

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_gate_thresholds_meet_the_repository_floor():
    # The repository guidance sets these floors; raising a threshold stays allowed.
    settings = ROOT / "ci" / "gates.toml"
    assert gates.threshold("coverage", settings) >= 90
    assert gates.threshold("mutation", settings) >= 85


def test_fetch_script_runs_isolated(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()
    identity = ("-c", "user.name=CI Fixture", "-c", "user.email=ci@example.invalid")
    git = ("git", "-C", str(repository), *identity)
    subprocess.run((*git, "init", "-q"), check=True)
    (repository / "a.txt").write_text("data\n")
    subprocess.run((*git, "add", "-A"), check=True)
    subprocess.run((*git, "commit", "-qm", "fixture"), check=True)
    head = subprocess.run(
        (*git, "rev-parse", "HEAD"), check=True, capture_output=True, text=True
    ).stdout.strip()
    result = subprocess.run(
        (
            sys.executable,
            "-I",
            str(ROOT / "ci" / "fetch_subject.py"),
            "--local",
            "--git-dir",
            str(repository / ".git"),
            "--head",
            head,
            "--destination",
            str(tmp_path / "subject"),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "subject" / "a.txt").read_text() == "data\n"


def test_gitleaks_pin_matches_the_runner_installer():
    from ci import data_lane, install_gitleaks
    from install import install_runner

    assert install_gitleaks.VERSION == install_runner.GITLEAKS_VERSION == data_lane.GITLEAKS_VERSION
    assert install_gitleaks.SHA256 == install_runner.GITLEAKS_SHA256
