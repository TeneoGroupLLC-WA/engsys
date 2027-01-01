"""Exercise engine internals outside the suite selected for mutation."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from mutmut.mutation import file_mutation

from engsys import cli
from engsys.evidence import EvidenceError, Identity, write_json
from engsys.mutation import Fragment, Plan, make_plan, read_fragment
from engsys.workspace import git
from tests.test_scope_mutation import add_settings


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    add_settings(repo)
    return repo


@pytest.mark.parametrize(
    ("filename", "source"),
    [
        ("tests/nested/test_worker.py", 'import os\nmarker = os.getenv("MUTANT_UNDER_TEST")\n'),
        (
            "fixtures/conftest.py",
            'from pathlib import Path\nPath("results.meta").write_text("{}")\n',
        ),
        ("tests/fixture.txt", "mutants/output.json"),
        ("tests/test_engine.py", "import mutmut"),
    ],
)
def test_planning_rejects_references_to_engine_state(tmp_path, monkeypatch, filename, source):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    add_settings(repo)
    batch = repo / filename
    batch.parent.mkdir(parents=True, exist_ok=True)
    batch.write_text(source)
    with pytest.raises(EvidenceError, match=str(Path(filename))):
        make_plan(repo, tmp_path / "snapshot", "full", None, 1, repo)


def test_explicit_harness_boundary_keeps_engine_tests_out_of_selected_suite(tmp_path, checkout):
    harness = checkout / "harness_tests"
    harness.mkdir(parents=True)
    (harness / "test_engine.py").write_text("import mutmut\n")
    tests = checkout / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_version.py").write_text(
        "from importlib.metadata import version\n"
        "import sys\n"
        "assert sys.meta_path and version('pytest')\n"
    )
    plan = make_plan(checkout, tmp_path / "snapshot", "full", None, 1, checkout)
    assert plan.shards == ()


@pytest.mark.parametrize(
    ("original", "edited"),
    [
        (
            'pytest_add_cli_args_test_selection = ["tests"]',
            'pytest_add_cli_args_test_selection = ["tests", "harness_tests"]',
        ),
        (
            'also_copy = ["pyproject.toml", ".env.example"]',
            'also_copy = ["pyproject.toml", ".env.example", "harness_tests"]',
        ),
        ("[tool.mutmut]", "[tool.disabled_engine]"),
    ],
)
def test_planner_rejects_engine_configuration_drift(tmp_path, checkout, original, edited):
    config = checkout / "pyproject.toml"
    source = config.read_text()
    assert original in source
    config.write_text(source.replace(original, edited))
    with pytest.raises(EvidenceError, match="(?i)mutation engine configuration"):
        make_plan(checkout, tmp_path / "snapshot", "full", None, 1, checkout)


def test_cli_invokes_the_configured_engine_module(tmp_path, monkeypatch):
    calls = []

    def python(*args, directory):
        calls.append((args, directory))
        return 9

    monkeypatch.setattr(cli, "python", python)
    assert cli.mutmut(tmp_path, ("run", "selected")) == 9
    assert calls == [(("mutmut", "run", "selected"), tmp_path)]


def test_read_fragment_rejects_bad_metadata_and_reads_valid_timeout(tmp_path):
    plan = Plan(
        Identity("run", "1", "sha", "default"),
        "functions",
        "base",
        "sha",
        "fixture-toolchain",
        {"src/module.py": ("a", "b")},
        (("a",), ("b",)),
    )
    path = tmp_path / "mutants" / "src" / "module.py.meta"
    for codes, message in [
        ({"a": 0}, "differ from the plan"),
        ({"a": None, "b": None}, "no completed result"),
        ({"a": True, "b": None}, "no completed result"),
        ({"a": 34, "b": None}, "Unexpected mutant status: skipped"),
        ({"a": 2, "b": None}, "Unexpected mutant status: check_was_interrupted_by_user"),
        ({"a": -15, "b": None}, "Unexpected mutant exit code: -15"),
    ]:
        write_json(path, {"exit_code_by_key": codes})
        with pytest.raises(EvidenceError, match=message):
            read_fragment(tmp_path, plan, 0)
    write_json(path, {"exit_code_by_key": {"a": 36, "b": None}})
    assert read_fragment(tmp_path, plan, 0) == Fragment(plan.digest(), 0, {"a": "timeout"})


def test_planner_rejects_engine_name_collisions(tmp_path, monkeypatch, checkout):
    source = checkout / "src" / "engsys" / "case.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("def case(x):\n    return x + 1\n")
    mutant = "x_case__mutmut_1"
    monkeypatch.setattr(
        file_mutation,
        "mutate_file_contents",
        lambda *args: SimpleNamespace(mutant_names=[mutant, mutant]),
    )
    with pytest.raises(EvidenceError, match="duplicate names"):
        make_plan(checkout, tmp_path / "snapshot", "full", None, 1, checkout)


def test_unrecognized_changed_function_widens_selection_to_the_whole_file(
    tmp_path, monkeypatch, checkout
):
    module = checkout / "src" / "engsys" / "case.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    revisions = []
    for value in (1, 2):
        module.write_text(f"def changed(x):\n    return x + {value}\n")
        git(checkout, "add", "-A")
        git(
            checkout,
            "-c",
            "user.name=CI Fixture",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
        )
        revisions.append(git(checkout, "rev-parse", "HEAD").decode().strip())
    monkeypatch.setenv("GITHUB_SHA", revisions[1])
    names = ["x_engine_alias__mutmut_1", "x_other_alias__mutmut_2"]
    monkeypatch.setattr(
        file_mutation, "mutate_file_contents", lambda *args: SimpleNamespace(mutant_names=names)
    )
    plan = make_plan(checkout, tmp_path / "snapshot", "functions", revisions[0], 1, checkout)
    assert plan.shards == (("engsys.case." + names[0], "engsys.case." + names[1]),)
