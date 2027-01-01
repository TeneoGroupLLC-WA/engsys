"""Check the gate settings and ci scripts that live outside the mutation source paths."""

import subprocess
import sys
import tomllib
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
    from ci import data_lane, install_tool
    from install import install_runner

    assert install_tool.VERSION == install_runner.GITLEAKS_VERSION == data_lane.GITLEAKS_VERSION
    assert install_tool.SHA256 == install_runner.GITLEAKS_SHA256


def test_the_mutation_extra_pins_the_engine_that_engsys_is_tested_with():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    engine = [item for item in data["dependency-groups"]["dev"] if item.startswith("mutmut")]
    assert len(engine) == 1 and engine[0].startswith("mutmut==")
    assert data["project"]["optional-dependencies"]["mutation"] == engine


def test_size_limits_match_the_pipeline_standard():
    table = tomllib.loads((ROOT / "ci" / "gates.toml").read_text())["size"]
    assert table["production_lines"] == 400
    assert table["production_files"] == 10
    assert table["total_lines"] == 1000
    assert all((ROOT / path).is_file() for path in table["generated"])
