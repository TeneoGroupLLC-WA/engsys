"""Exercise engine internals outside the suite selected for mutation."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from mutmut.mutation import file_mutation

from engsys.evidence import EvidenceError, Identity, write_json
from engsys.mutation import Fragment, Plan, make_plan, read_fragment
from engsys.workspace import git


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
    batch = repo / filename
    batch.parent.mkdir(parents=True)
    batch.write_text(source)
    with pytest.raises(EvidenceError, match=str(Path(filename))):
        make_plan(repo, tmp_path / "snapshot", "full", None, 1)


def test_explicit_harness_boundary_keeps_engine_tests_out_of_selected_suite(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    repo = tmp_path / "repo"
    harness = repo / "harness_tests"
    harness.mkdir(parents=True)
    git(repo, "init", "-q")
    (harness / "test_engine.py").write_text("import mutmut\n")
    plan = make_plan(repo, tmp_path / "snapshot", "full", None, 1)
    assert plan.shards == ()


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


def test_planner_rejects_engine_name_collisions(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    repo = tmp_path / "repo"
    source = repo / "src" / "engsys" / "case.py"
    source.parent.mkdir(parents=True)
    git(repo, "init", "-q")
    source.write_text("def case(x):\n    return x + 1\n")
    mutant = "x_case__mutmut_1"
    monkeypatch.setattr(
        file_mutation,
        "mutate_file_contents",
        lambda *args: SimpleNamespace(mutant_names=[mutant, mutant]),
    )
    with pytest.raises(EvidenceError, match="duplicate names"):
        make_plan(repo, tmp_path / "snapshot", "full", None, 1)
