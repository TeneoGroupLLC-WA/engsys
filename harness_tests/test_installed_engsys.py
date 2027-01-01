"""Install engsys as another repository would, and score a sample repository with it."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[1]
SAMPLE = "def alpha(x):\n    return x + 5\n\n\ndef beta(x):\n    return x - 2\n"
CHANGED = SAMPLE.replace("x + 5", "x + 9")
STRONG = (
    "from lib.sample import alpha, beta\n\n\n"
    # beta runs unchecked, so its mutants would survive and show if the run scored it.
    "def test_sample():\n    assert alpha(1) == 10\n    beta(5)\n"
)
# The base commit's test, which holds before the change.
BEFORE = STRONG.replace("== 10", "== 6")
# Runs every line, so coverage passes, but notices no change to alpha.
WEAK = STRONG.replace("alpha(1) == 10", "alpha(1)")
FILES = {
    "ci/engsys.toml": (
        '[mutation]\nsource_folders = ["lib"]\ntest_folders = ["checks"]\n'
        # The engine copies only tests/ and test/ by itself.
        'also_copy = ["pyproject.toml", "checks"]\n'
    ),
    "ci/gates.toml": "[thresholds]\ncoverage = 90\nmutation = 85\n",
    "ci/coverage.toml": '[tool.coverage.run]\nsource = ["lib"]\n',
    "pyproject.toml": (
        '[tool.pytest.ini_options]\ntestpaths = ["checks"]\npythonpath = ["."]\n\n'
        '[tool.mutmut]\nsource_paths = ["lib"]\n'
        'pytest_add_cli_args_test_selection = ["checks"]\n'
        'also_copy = ["pyproject.toml", "checks"]\n'
        'pytest_add_cli_args = ["-p", "no:cacheprovider"]\n'
    ),
    ".gitignore": "__pycache__/\n",
    "lib/__init__.py": "",
    "lib/sample.py": SAMPLE,
    "checks/test_sample.py": BEFORE,
    # A folder of the repository must not stand in for the installed engsys.
    "engsys/__init__.py": 'raise SystemExit("The repository replaced engsys.")\n',
}


def clean_environment():
    """Leave out what would tie the sample's runs to this checkout or this CI run."""
    prefixes = ("GITHUB_", "ENGSYS_", "COVERAGE_", "PYTHON", "PYTEST_", "VIRTUAL_ENV", "MUTANT_")
    return {name: value for name, value in os.environ.items() if not name.startswith(prefixes)}


def run(directory, *command, code=0):
    done = subprocess.run(
        [str(part) for part in command],
        cwd=directory,
        env=clean_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == code, done.stdout + done.stderr
    return done.stdout


@pytest.fixture(scope="module")
def engsys(tmp_path_factory):
    """Build the wheel and install it, with the versions that the lockfile pins."""
    uv = shutil.which("uv")
    assert uv, "uv is needed to build and install engsys."
    built = tmp_path_factory.mktemp("install")
    run(CHECKOUT, uv, "build", "--wheel", "--out-dir", built / "dist")
    (wheel,) = (built / "dist").glob("*.whl")
    pins = built / "pins.txt"
    run(CHECKOUT, uv, "export", "--frozen", "--no-hashes", "--no-emit-project", "-o", pins)
    run(built, uv, "venv", "--python", sys.executable, built / "venv")
    python = built / "venv" / "bin" / "python"
    # Only the mutation extra brings the engine.
    wanted = (f"engsys[mutation] @ {wheel.as_uri()}", "pytest", "coverage")
    run(built, uv, "pip", "install", "--python", python, "--constraint", pins, *wanted)
    return built / "venv" / "bin" / "engsys"


def commit(root, message):
    run(root, "git", "add", "-A")
    options = ("user.name=CI Fixture", "user.email=ci@example.invalid", "core.hooksPath=/dev/null")
    settings = [part for option in options for part in ("-c", option)]
    run(root, "git", *settings, "commit", "-qm", message)
    return run(root, "git", "rev-parse", "HEAD").strip()


@pytest.fixture
def sample(tmp_path):
    """A repository with folders of its own, and a checkout of its default branch."""
    root, trusted = tmp_path / "repository", tmp_path / "trusted"
    for name, content in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run(root, "git", "init", "-q")
    base = commit(root, "base")
    run(tmp_path, "git", "clone", "-q", root, trusted)
    return root, trusted, base


def test_the_installed_engsys_checks_coverage(engsys, sample, tmp_path):
    root, trusted, _ = sample
    report = tmp_path / "coverage.json"
    run(root, engsys, "unit", "--report", report)
    output = run(root, engsys, "coverage", "--report", report, "--trusted", trusted)
    assert "100.00%" in output
    assert "required 90%" in output


@pytest.mark.parametrize(
    ("tests", "code", "outcomes"),
    [(STRONG, 0, {}), (WEAK, 1, {"survived"})],
    ids=["strong", "weak"],
)
def test_the_installed_engsys_scores_the_changed_function(
    engsys, sample, tmp_path, tests, code, outcomes
):
    root, trusted, base = sample
    (root / "lib" / "sample.py").write_text(CHANGED, encoding="utf-8")
    (root / "checks" / "test_sample.py").write_text(tests, encoding="utf-8")
    commit(root, "change")
    report = tmp_path / "mutation.json"
    scope = ("--scope", "functions", "--base", base)
    options = ("--report", report, *scope, "--trusted", trusted)
    run(root, engsys, "mutation", *options, code=code)
    results = json.loads(report.read_text(encoding="utf-8"))
    assert results["total"] > 0
    assert set(results["findings"].values()) == set(outcomes)
    assert all("alpha" in name for name in results["findings"])
