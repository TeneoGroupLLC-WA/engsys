import subprocess
from dataclasses import asdict, replace
from pathlib import Path
from stat import S_IXUSR
from types import SimpleNamespace

import pytest
from mutmut.mutation import file_mutation

from engsys.evidence import EvidenceError, Identity, mutation_result, write_json
from engsys.mutation import Fragment, Plan, make_plan, merge, partition, read_fragment, run
from engsys.scope import changed_functions, changed_sources
from engsys.workspace import git, snapshot_commit

SOURCE = Path("src/engsys")

FIRST = b"def alpha(x):\n    return x + 5\n\ndef beta(x):\n    return x - 2\n"
SECOND = FIRST.replace(b"+ 5", b"+ 9")


def commit(root):
    git(root, "add", "-A")
    git(
        root,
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
    return git(root, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "repository"
    (root / SOURCE).mkdir(parents=True)
    git(root, "init", "-q")
    source = root / SOURCE / "sample.py"
    source.write_bytes(FIRST)
    (root / SOURCE / "deleted.py").write_bytes(FIRST)
    base = commit(root)
    source.write_bytes(SECOND)
    (root / SOURCE / "new.py").write_bytes(FIRST)
    (root / SOURCE / "new.py").chmod(0o755)

    (root / SOURCE / "reference.txt").touch()
    head = commit(root)
    return root, base, head


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (FIRST, SECOND, {("", "alpha")}),
        (FIRST, FIRST + b"# unrelated comment\n", set()),
        (FIRST, b"LIMIT=5\n" + FIRST, None),
        (FIRST, b"def alpha(x):\n    return x\n", None),
        (FIRST, b"@decorator\n" + FIRST, {("", "alpha")}),
        (
            b"class A:\n    async def run(self):\n        return 1\n",
            b"class A:\n    async def run(self):\n        return 2\n",
            {("A", "run")},
        ),
        (
            b"class A:\n    def run(self):\n        pass\n",
            b"class B:\n    def run(self):\n        pass\n",
            None,
        ),
        (b"! invalid old syntax", SECOND, None),
        (FIRST + FIRST, SECOND, None),
    ],
)
def test_changed_functions(before, after, expected):
    assert changed_functions(before, after) == expected


def test_git_scope_and_immutable_snapshot(tmp_path, history):
    root, base, head = history
    sample = SOURCE / "sample.py"
    new = SOURCE / "new.py"
    assert changed_sources(root, base, head, "functions") == {sample: {("", "alpha")}, new: None}
    assert changed_sources(root, base, head, "files") == {sample: None, new: None}
    assert changed_sources(root, head, head, "functions") == {}
    with pytest.raises(EvidenceError, match="full base commit SHA"):
        changed_sources(root, "--help", head, "files")
    copied = tmp_path / "copied"
    (root / sample).write_bytes(b"uncommitted")
    snapshot_commit(root, copied, head)
    assert (copied / sample).read_bytes() == SECOND
    assert (copied / new).stat().st_mode & S_IXUSR
    assert (copied / SOURCE / "deleted.py").read_bytes() == FIRST
    with pytest.raises(subprocess.CalledProcessError):
        changed_sources(root, head, base, "files")


def test_snapshot_commit_refuses_git_symlink(tmp_path, history):
    root, _, _ = history
    (root / "link").symlink_to("src")
    head = commit(root)
    with pytest.raises(EvidenceError, match="regular files"):
        snapshot_commit(root, tmp_path / "out", head)


def test_changes_to_tests_widen_scope(tmp_path, history, monkeypatch):
    root, base, _ = history
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    (root / "tests").mkdir()
    (root / "tests/test_example.py").touch()
    head = commit(root)
    assert changed_sources(root, base, head, "functions") is None
    plan = make_plan(root, tmp_path / "wide", "functions", base, 1)
    assert any(name.startswith("engsys.sample.x_beta__mutmut_") for name in plan.shards[0])


def test_scope_selects_the_correct_class_method(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    root = tmp_path / "repo"
    (root / SOURCE).mkdir(parents=True)
    path = root / SOURCE / "example.py"
    git(root, "init", "-q")
    before = (
        "class One:\n    def run(self, x):\n        return x + 2\n\n"
        "class Two:\n    def run(self, x):\n        return x + 3\n"
    )
    path.write_text(before)
    base = commit(root)
    path.write_text(before.replace("+ 2", "+ 5"))
    commit(root)
    plan = make_plan(root, tmp_path / "scoped", "functions", base, 1)
    assert plan.shards[0]
    assert all("xǁOneǁrun__mutmut_" in name for name in plan.shards[0])


def test_partition_is_deterministic_and_rejects_invalid_input():
    assert partition(["c", "a", "d", "b"], 2) == (("a", "c"), ("b", "d"))
    assert partition(["a"], 3) == (("a",),)
    assert partition([], 1) == ()
    for names, count in ((["a", "a"], 1), (["a"], 0)):
        with pytest.raises(EvidenceError, match="Invalid shard"):
            partition(names, count)


def test_plan_uses_changed_functions_and_binds_revisions(tmp_path, history, monkeypatch):
    root, base, head = history
    monkeypatch.setenv("GITHUB_SHA", head)
    plan = make_plan(root, tmp_path / "scoped", "functions", base, 2)
    selected = sum(plan.shards, ())
    assert plan.identity.revision == plan.revision == head
    assert plan.base == base and plan.scope == "functions"
    assert len(plan.shards) == 2 and "mutmut 3.10.0" in plan.toolchain
    assert any(name.startswith("engsys.sample.x_alpha__mutmut_") for name in selected)
    assert any(name.startswith("engsys.new.x_beta__mutmut_") for name in selected)
    assert not any(name.startswith("engsys.sample.x_beta__mutmut_") for name in selected)
    full = make_plan(root, tmp_path / "full", "full", None, 1)
    assert len(sum(full.shards, ())) > len(selected)
    assert full.base is None and plan.digest() != full.digest()
    with pytest.raises(EvidenceError, match="Specify a base"):
        make_plan(root, tmp_path / "missing", "functions", None, 1)
    with pytest.raises(EvidenceError, match="Specify a base"):
        make_plan(root, tmp_path / "unexpected", "full", base, 1)
    monkeypatch.setenv("GITHUB_SHA", base)
    with pytest.raises(EvidenceError, match="does not match the job revision"):
        make_plan(root, tmp_path / "stale", "files", base, 1)


def test_plan_falls_back_for_unrecognized_function_and_rejects_name_collisions(
    tmp_path, history, monkeypatch
):
    root, base, _ = history
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    unusual = "x_beta__mutmut_1"
    monkeypatch.setattr(
        file_mutation, "mutate_file_contents", lambda *args: SimpleNamespace(mutant_names=[unusual])
    )
    plan = make_plan(root, tmp_path / "fallback", "functions", base, 1)
    assert plan.shards == (("engsys.new." + unusual, "engsys.sample." + unusual),)
    monkeypatch.setattr(
        file_mutation,
        "mutate_file_contents",
        lambda *args: SimpleNamespace(mutant_names=[unusual, unusual]),
    )
    with pytest.raises(EvidenceError, match="duplicate names"):
        make_plan(root, tmp_path / "duplicates", "functions", base, 1)


def test_local_full_plan_works_without_a_commit(tmp_path, monkeypatch):
    root = tmp_path / "empty-history"
    (root / SOURCE).mkdir(parents=True)
    git(root, "init", "-q")
    (root / SOURCE / "sample.py").write_bytes(FIRST)
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    plan = make_plan(root, tmp_path / "worktree", "full", None, 1)
    assert set(plan.catalog) == {"src/engsys/sample.py"}
    assert plan.scope == "full" and plan.shards[0]
    assert len(plan.revision) == 64 and plan.revision == plan.identity.revision


def sample_plan(shards):
    return Plan(
        Identity("run", "1", "sha", "default"),
        "functions",
        "base",
        "sha",
        "fixture-toolchain",
        {"src/module.py": ("a", "b")},
        shards,
    )


def test_merge_scores_the_same_regardless_of_partition():
    one = sample_plan((("a", "b"),))
    two = sample_plan((("a",), ("b",)))
    report_one = merge(one, [Fragment(one.digest(), 0, {"a": "killed", "b": "timeout"})])
    report_two = merge(
        two,
        [Fragment(two.digest(), 1, {"b": "timeout"}), Fragment(two.digest(), 0, {"a": "killed"})],
    )
    expected = (one.identity, one.scope, one.base)
    assert mutation_result(report_one, *expected) == mutation_result(report_two, *expected)
    assert report_one["killed"] == report_two["timeout"] == 1
    assert report_two["total"] == 2
    assert report_two["plan"] == two.digest()
    assert report_two["schema"] == "engsys-mutation/1"
    assert report_two["identity"] == asdict(two.identity)
    assert (report_two["scope"], report_two["base"], report_two["revision"]) == (
        "functions",
        "base",
        "sha",
    )
    assert report_two["toolchain"] == "fixture-toolchain"
    assert report_two["findings"] == {"b": "timeout"}


def test_merge_rejects_missing_duplicate_foreign_and_incomplete_shards():
    plan = sample_plan((("a", "b"),))
    report = Fragment(plan.digest(), 0, {"a": "killed", "b": "survived"})
    for fragments, error in [
        ([], "missing"),
        ([report, report], "duplicated"),
        ([replace(report, plan="wrong")], "not belong"),
        ([replace(report, outcomes={"a": "killed"})], "account for"),
        ([replace(report, outcomes={"a": "killed", "b": "not checked"})], "invalid result"),
    ]:
        with pytest.raises(EvidenceError, match=error):
            merge(plan, fragments)


def test_read_fragment_rejects_drift_and_mutants_without_outcome(tmp_path):
    plan = sample_plan((("a",), ("b",)))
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


def test_run_uses_isolated_workers_and_propagates_failure(tmp_path, history, monkeypatch):
    root, base, head = history
    monkeypatch.setenv("GITHUB_SHA", head)
    plan = make_plan(root, tmp_path / "plan", "functions", base, 2)
    workspaces = []

    def execute(workspace, args):
        assert args[:3] == ("run", "--max-children", "1")
        assert workspace != root and workspace not in workspaces
        workspaces.append(workspace)
        selected = set(args[3:])
        for path, names in plan.catalog.items():
            write_json(
                workspace / "mutants" / (path + ".meta"),
                {"exit_code_by_key": {name: 1 if name in selected else None for name in names}},
            )
        return 0

    result = run(root, "functions", base, 2, 2, execute)
    assert mutation_result(result, plan.identity, plan.scope, plan.base).evaluate(85)[0] is True
    assert result["total"] == result["killed"] == len(sum(plan.shards, ()))
    assert len(workspaces) == 2 and all(not workspace.exists() for workspace in workspaces)
    with pytest.raises(EvidenceError, match="Parallelism"):
        run(root, "functions", base, 2, 3, execute)
    with pytest.raises(EvidenceError, match="exit code 4"):
        run(root, "functions", base, 1, 1, lambda *args: 4)


@pytest.mark.parametrize("widening", ["deletion", ".env.example"])
def test_scope_widens_for_removed_modules_and_example_config(history, widening):
    root, _, before = history
    if widening == "deletion":
        (root / SOURCE / "deleted.py").unlink()
    else:
        (root / widening).write_text("ENGSYS_TEST=value\n")
    after = commit(root)
    assert changed_sources(root, before, after, "functions") is None
    assert changed_sources(root, before, after, "files") is None
