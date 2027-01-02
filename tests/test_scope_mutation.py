import subprocess
from dataclasses import asdict, replace
from pathlib import Path
from shutil import copyfile
from stat import S_IXUSR

import pytest

from engsys import mutation
from engsys.evidence import EvidenceError, Identity, mutation_result
from engsys.mutation import (
    Fragment,
    Plan,
    exemption_reason,
    exemptions,
    make_plan,
    merge,
    partition,
    run,
    strip_exemptions,
)
from engsys.scope import (
    changed_functions,
    changed_sources,
    exemption_marks,
    renamed_functions,
)
from engsys.workspace import git, snapshot_commit

SOURCE = Path("src/engsys")
FOLDERS = (SOURCE, Path("install"), Path("ci"))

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


def initialize_mutation_checkout(root):
    git(root, "init", "-q")
    add_settings(root)


def add_settings(root):
    """Give a fixture engsys's own settings, and every folder that they name."""
    checkout = Path(__file__).resolve().parents[1]
    for name in ("pyproject.toml", "ci/engsys.toml", "ci/gates.toml"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        copyfile(checkout / name, root / name)
    for folder in ("src/engsys", "install", "tests"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "keep.txt").touch()


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "repository"
    (root / SOURCE).mkdir(parents=True)
    initialize_mutation_checkout(root)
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
        (FIRST, b"LIMIT=5\n" + FIRST, "code outside its functions changed"),
        # A removed function has no mutants left; alpha only lost lines and stays in scope.
        (FIRST, b"def alpha(x):\n    return x\n", {("", "alpha")}),
        (FIRST, b"def alpha(x):\n    return x + 5\n", set()),
        # A pure deletion inside a function that stays.
        (
            b"def alpha(x):\n    x = x * 2\n    return x + 5\n",
            b"def alpha(x):\n    return x + 5\n",
            {("", "alpha")},
        ),
        # Import lines add nothing, wherever they are at the module's top level.
        (FIRST, b"import os\nfrom a import b as c\n" + FIRST, set()),
        (b"import os\n" + FIRST, FIRST, set()),
        (b"import os\n" + FIRST, b"import sys\n" + SECOND, {("", "alpha")}),
        (FIRST, b"@decorator\n" + FIRST, {("", "alpha")}),
        (
            b"class A:\n    async def run(self):\n        return 1\n",
            b"class A:\n    async def run(self):\n        return 2\n",
            {("A", "run")},
        ),
        (
            b"class A:\n    def run(self):\n        pass\n",
            b"class B:\n    def run(self):\n        pass\n",
            "code outside its functions changed",
        ),
        (b"! invalid old syntax", SECOND, "the module does not parse"),
        (FIRST + FIRST, SECOND, "the module does not parse"),
        (FIRST, FIRST.replace(b"+ 5", b"+ 5  # pragma: no mutate"), "an exemption comment changed"),
        (FIRST.replace(b"+ 5", b"+ 5  # pragma: no mutate"), FIRST, "an exemption comment changed"),
        (
            FIRST.replace(b"+ 5", b"+ 5  # pragma: no mutate"),
            FIRST.replace(b"+ 5", b"+ 5  # pragma: no mutate") + b"# note\n",
            set(),
        ),
        (
            b"def a():\n    return 1  # pragma: no mutate\n\n\ndef b():\n    return 1\n",
            b"def a():\n    return 1\n\n\ndef b():\n    return 1  # pragma: no mutate\n",
            {("", "a"), ("", "b")},
        ),
        (FIRST, FIRST.replace(b"+ 5", b"+ 5  # Pragma:No Mutate"), "an exemption comment changed"),
        # An unchanged exemption range that moves from alpha to beta changes both.
        (
            b"# pragma: no mutate start\n"
            + FIRST.replace(b"\ndef beta", b"# pragma: no mutate end\ndef beta"),
            FIRST.replace(b"\ndef beta", b"# pragma: no mutate start\ndef beta")
            + b"# pragma: no mutate end\n",
            {("", "alpha"), ("", "beta")},
        ),
    ],
)
def test_changed_functions(before, after, expected):
    assert changed_functions(before, after) == expected


def test_git_scope_and_immutable_snapshot(tmp_path, history):
    root, base, head = history
    sample = SOURCE / "sample.py"
    new = SOURCE / "new.py"
    assert changed_sources(root, base, head, "functions", FOLDERS) == {
        sample: {("", "alpha")},
        new: "the file is new",
    }
    files = "the scope is changed files"
    assert changed_sources(root, base, head, "files", FOLDERS) == {sample: files, new: files}
    assert changed_sources(root, head, head, "functions", FOLDERS) == {}
    with pytest.raises(EvidenceError, match="full base commit SHA"):
        changed_sources(root, "--help", head, "files", FOLDERS)
    copied = tmp_path / "copied"
    (root / sample).write_bytes(b"uncommitted")
    snapshot_commit(root, copied, head)
    assert (copied / sample).read_bytes() == SECOND
    assert (copied / new).stat().st_mode & S_IXUSR
    assert (copied / SOURCE / "deleted.py").read_bytes() == FIRST
    with pytest.raises(subprocess.CalledProcessError):
        changed_sources(root, head, base, "files", FOLDERS)


def test_snapshot_commit_refuses_git_symlink(tmp_path, history):
    root, _, _ = history
    (root / "link").symlink_to("src")
    head = commit(root)
    with pytest.raises(EvidenceError, match="regular files"):
        snapshot_commit(root, tmp_path / "out", head)


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_example.py",
        "harness_tests/test_example.py",
        "conftest.py",
        "tests/conftest.py",
        "tests/deep/conftest.py",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".env.example",
        "ci/gates.toml",
    ],
)
def test_changes_to_tests_settings_or_the_lockfile_do_not_widen_scope(
    tmp_path, history, monkeypatch, path
):
    root, _, before = history
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    with (root / path).open("a") as changed:
        changed.write("\n# changed\n")
    head = commit(root)
    assert changed_sources(root, before, head, "functions", FOLDERS) == {}
    assert changed_sources(root, before, head, "files", FOLDERS) == {}
    plan = make_plan(root, tmp_path / "narrow", "functions", before, 1, root)
    assert not any(plan.shards)


def test_a_deleted_file_or_an_added_import_mutates_nothing_more(tmp_path, history, monkeypatch):
    root, _, before = history
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    (root / SOURCE / "deleted.py").unlink()
    (root / SOURCE / "sample.py").write_bytes(b"import os\n" + SECOND)
    after = commit(root)
    # The deleted file has no mutants, and the import adds nothing to sample.py's scope.
    assert changed_sources(root, before, after, "functions", FOLDERS) == {
        SOURCE / "sample.py": set()
    }
    assert changed_sources(root, before, after, "files", FOLDERS) == {
        SOURCE / "sample.py": "the scope is changed files"
    }
    plan = make_plan(root, tmp_path / "plan", "functions", before, 1, root)
    assert not any(plan.shards)


def test_the_plan_says_why_a_whole_file_is_in_scope(tmp_path, history, monkeypatch, capsys):
    root, _, before = history
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    (root / SOURCE / "sample.py").write_bytes(b"LIMIT = 5\n" + FIRST)
    commit(root)
    plan = make_plan(root, tmp_path / "plan", "functions", before, 1, root)
    assert any(name.startswith("engsys.sample.x_beta__") for name in plan.shards[0])
    assert capsys.readouterr().err == (
        "Mutation scope: all of src/engsys/sample.py, because code outside its functions changed.\n"
    )


def test_scope_selects_the_correct_class_method(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    root = tmp_path / "repo"
    (root / SOURCE).mkdir(parents=True)
    path = root / SOURCE / "example.py"
    initialize_mutation_checkout(root)
    before = (
        "class One:\n    def run(self, x):\n        return x + 2\n\n"
        "class Two:\n    def run(self, x):\n        return x + 3\n"
    )
    path.write_text(before)
    base = commit(root)
    path.write_text(before.replace("+ 2", "+ 5"))
    commit(root)
    plan = make_plan(root, tmp_path / "scoped", "functions", base, 1, root)
    assert plan.shards[0]
    assert all("xǁOneǁrun__" in name for name in plan.shards[0])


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
    plan = make_plan(root, tmp_path / "scoped", "functions", base, 2, root)
    selected = sum(plan.shards, ())
    assert plan.identity.revision == plan.revision == head
    assert plan.base == base and plan.scope == "functions"
    assert len(plan.shards) == 2 and "3.10.0" in plan.toolchain
    assert any(name.startswith("engsys.sample.x_alpha__") for name in selected)
    assert any(name.startswith("engsys.new.x_beta__") for name in selected)
    assert not any(name.startswith("engsys.sample.x_beta__") for name in selected)
    full = make_plan(root, tmp_path / "full", "full", None, 1, root)
    assert len(sum(full.shards, ())) > len(selected)
    assert full.base is None and plan.digest() != full.digest()
    with pytest.raises(EvidenceError, match="Specify a base"):
        make_plan(root, tmp_path / "missing", "functions", None, 1, root)
    with pytest.raises(EvidenceError, match="Specify a base"):
        make_plan(root, tmp_path / "unexpected", "full", base, 1, root)
    monkeypatch.setenv("GITHUB_SHA", base)
    with pytest.raises(EvidenceError, match="does not match the job revision"):
        make_plan(root, tmp_path / "stale", "files", base, 1, root)


def test_local_full_plan_works_without_a_commit(tmp_path, monkeypatch):
    root = tmp_path / "empty-history"
    (root / SOURCE).mkdir(parents=True)
    initialize_mutation_checkout(root)
    (root / SOURCE / "sample.py").write_bytes(FIRST)
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    plan = make_plan(root, tmp_path / "worktree", "full", None, 1, root)
    assert set(plan.catalog) == {"src/engsys/sample.py"}
    assert plan.scope == "full" and plan.shards[0]
    assert len(plan.revision) == 64 and plan.revision == plan.identity.revision


def test_local_plan_requires_engine_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    git(tmp_path, "init", "-q")
    add_settings(tmp_path)
    (tmp_path / "ci").mkdir(exist_ok=True)
    (tmp_path / "pyproject.toml").unlink()
    with pytest.raises(EvidenceError, match="valid mutation engine configuration"):
        make_plan(tmp_path, tmp_path / "snapshot", "full", None, 1, tmp_path)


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


def test_run_uses_isolated_workers_and_propagates_failure(tmp_path, history, monkeypatch):
    root, base, head = history
    monkeypatch.setenv("GITHUB_SHA", head)
    plan = make_plan(root, tmp_path / "plan", "functions", base, 2, root)
    requests = {}

    def execute(workspace, args):
        assert args[:3] == ("run", "--max-children", "1")
        assert workspace != root and workspace not in requests
        requests[workspace] = args[3:]
        assert (workspace / SOURCE / "sample.py").read_bytes() == SECOND
        return 0

    def outcome(workspace, actual_plan, index):
        assert actual_plan == plan
        assert requests[workspace] == plan.shards[index]
        return Fragment(plan.digest(), index, dict.fromkeys(plan.shards[index], "survived"))

    monkeypatch.setattr(mutation, "read_fragment", outcome)
    result = run(root, "functions", base, 2, 2, execute, root)
    assert mutation_result(result, plan.identity, plan.scope, plan.base).evaluate(85)[0] is False
    assert result["total"] == result["survived"] == len(sum(plan.shards, ()))
    assert len(requests) == 2 and all(not workspace.exists() for workspace in requests)
    with pytest.raises(EvidenceError, match="Parallelism"):
        run(root, "functions", base, 2, 3, execute, root)
    with pytest.raises(EvidenceError, match="exit code 4"):
        run(root, "functions", base, 1, 1, lambda *args: 4, root)


def test_planner_uses_one_read_only_git_diff(monkeypatch, tmp_path):
    from engsys import scope

    calls = []
    base, head = "a" * 40, "b" * 40

    def git_check(root, *args):
        assert root == tmp_path
        calls.append(args)
        if args[:3] == ("--literal-pathspecs", "diff", "--name-status"):
            return b"M\0src/engsys/changed.py\0"
        if args == ("show", f"{base}:src/engsys/changed.py"):
            return FIRST
        if args == ("show", f"{head}:src/engsys/changed.py"):
            return SECOND
        return b""

    monkeypatch.setattr(scope, "git", git_check)
    assert scope.changed_sources(tmp_path, base, head, "functions", FOLDERS) == {
        SOURCE / "changed.py": {("", "alpha")}
    }
    assert calls == [
        ("merge-base", "--is-ancestor", base, head),
        (
            "--literal-pathspecs",
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base,
            head,
            "--",
            "src/engsys",
            "install",
            "ci",
        ),
        ("show", f"{base}:src/engsys/changed.py"),
        ("show", f"{head}:src/engsys/changed.py"),
    ]


def exempting_history(tmp_path, before: bytes, after: bytes, name: str = "sample.py"):
    root = tmp_path / "repository"
    (root / SOURCE).mkdir(parents=True)
    initialize_mutation_checkout(root)
    (root / SOURCE / name).write_bytes(before)
    base = commit(root)
    (root / SOURCE / name).write_bytes(after)
    return root, base, commit(root)


@pytest.mark.parametrize(
    ("comment", "reason"),
    [
        ("# pragma: no mutate - the sum is checked", "the sum is checked"),
        ("# pragma: no mutate block: equivalent", "equivalent"),
        ("# pragma: no mutate", "no reason given"),
        ("# pragma: no mutate start", "no reason given"),
        ("# pragma: no mutate end", "no reason given"),
        ("# pragma: no mutate block two words", "two words"),
        ("# pragma: no mutate - Xray keeps no mutate words,", "Xray keeps no mutate words"),
        ("# no mutate here", None),
        ("# pragma: no cover", None),
    ],
)
def test_exemption_reason_reads_comments_as_the_engine_does(comment, reason):
    assert exemption_reason(comment) == reason


def test_strip_exemptions_blanks_only_exemption_comments():
    source = 'x = "# pragma: no mutate"  # pragma: no mutate why\ny = 1  # note\n'
    blank = " " * len("# pragma: no mutate why")
    assert strip_exemptions(source) == f'x = "# pragma: no mutate"  {blank}\ny = 1  # note\n'


@pytest.mark.parametrize("separator", ["\f", "\v", "\x1c", "\u2028", "\x85"])
def test_strip_exemptions_splits_lines_as_the_tokenizer_does(separator):
    # str.splitlines also splits on these, but the tokenizer does not.
    source = f"x = 1  # {separator} note\ny = 2  # pragma: no mutate why\n"
    blank = " " * len("# pragma: no mutate why")
    assert strip_exemptions(source) == f"x = 1  # {separator} note\ny = 2  {blank}\n"


def test_a_line_separator_in_the_base_keeps_its_old_exemption(tmp_path):
    kept = "def c(x, y):\n    q = x or y  # pragma: no mutate - old\n    return q + 1\n"
    before = f"# a \u2028 note\n{kept}\n\ndef a(x):\n    return x + 1\n".encode()
    after = f"# a \u2028 note\n{kept}\n\ndef a(x):\n    return x + 2\n".encode()
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == []


def test_exemptions_count_the_engine_s_mutants_in_the_changed_function(tmp_path):
    before = (
        b"def a(x):\n    return x + 1  # pragma: no mutate - kept\n\n\ndef b(x):\n    return x\n"
    )
    # The exemption moves from a to b, and both change.
    after = (
        b"def a(x):\n    return x + 1\n\n\n"
        b"def b(x):\n    return x - 1  # pragma: no mutate - moved\n"
    )
    root, base, head = exempting_history(tmp_path, before, after)
    found = exemptions(root, "functions", base, head, root)
    assert len(found) == 1
    assert found[0].startswith("src/engsys/sample.py x_b: ")
    assert found[0].endswith(" mutants; reason: moved")


def test_a_block_exemption_and_a_bare_one_are_counted_and_a_lookalike_is_not(tmp_path):
    before = b"def a(x):\n    return x\n\n\ndef b(x):\n    return x\n"
    after = (
        b"def a(x):  # pragma: no mutate block\n    y = x + 1\n    return y * 2\n\n\n"
        b"def b(x):\n    return x - 1  # no mutate, just a note\n"
    )
    root, base, head = exempting_history(tmp_path, before, after)
    found = exemptions(root, "functions", base, head, root)
    assert any(line.endswith("reason: no reason given") for line in found)
    assert not any(" x_b: " in line for line in found)


def test_a_conftest_under_a_source_folder_adds_no_mutants(tmp_path):
    root, base, head = exempting_history(
        tmp_path, b"def f():\n    return 1\n", b"def f():\n    return 2\n", "conftest.py"
    )
    assert changed_sources(root, base, head, "functions", FOLDERS) == {}


def test_exemptions_count_only_what_the_pull_request_adds(tmp_path):
    other = b"\n\ndef c(x, y):\n    q = x or y  # pragma: no mutate - old\n    return q + 1\n"
    before = b"def a(x, y):\n    z = x or y\n    w = z and y\n    return w + 1\n" + other
    after = (
        b"def a(x, y):\n"
        b"    z = x or y  # pragma: no mutate - first\n"
        b"    w = z and y  # pragma: no mutate - second\n"
        b"    return w + 1\n" + other
    )
    root, base, head = exempting_history(tmp_path, before, after)
    # c keeps the exemption that it had, so only a counts, though the whole file is in scope.
    for scope in ("functions", "files"):
        found = exemptions(root, scope, base, head, root)
        assert len(found) == 1
        assert found[0].startswith("src/engsys/sample.py x_a: ")
        assert found[0].endswith(" mutants; reason: first; second")


def test_an_edited_function_does_not_count_the_exemption_that_it_had(tmp_path):
    keep = b"    z = x or y  # pragma: no mutate - kept\n"
    before = b"def a(x, y):\n" + keep + b"    return z + 1\n"
    after = b"def a(x, y):\n" + keep + b"    return z + 2\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == []


def test_exemptions_find_a_method_by_its_class(tmp_path):
    before = b"class K:\n    def m(self, x, y):\n        z = x or y\n        return z + 1\n"
    after = (
        b"class K:\n    def m(self, x, y):\n"
        b"        z = x or y  # pragma: no mutate - kept\n        return z + 1\n"
    )
    root, base, head = exempting_history(tmp_path, before, after)
    found = exemptions(root, "functions", base, head, root)
    assert len(found) == 1 and found[0].endswith("m: 2 mutants; reason: kept")


def test_one_exempted_mutant_is_counted(tmp_path):
    before = b"def a(x):\n    z = x\n    return z + 1\n"
    after = b"def a(x):\n    z = x  # pragma: no mutate - one\n    return z + 1\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_a: 1 mutants; reason: one"
    ]


def test_a_moved_exemption_range_counts_for_the_function_that_gains_it(tmp_path):
    a = b"def a(x, y):\n    return x or y\n"
    b_ = b"def b(x, y):\n    return x and y\n"
    start, end = b"# pragma: no mutate start - moved\n", b"# pragma: no mutate end\n"
    before = start + a + end + b"\n\n" + b_
    after = a + b"\n\n" + start + b_ + end
    root, base, head = exempting_history(tmp_path, before, after)
    found = exemptions(root, "functions", base, head, root)
    assert len(found) == 1 and found[0].startswith("src/engsys/sample.py x_b: ")


def test_an_exemption_moved_within_a_function_counts_in_full(tmp_path):
    before = (
        b"def a(x, y):\n    z = x or y  # pragma: no mutate - old\n    w = z and y\n    return w\n"
    )
    after = (
        b"def a(x, y):\n    z = x or y\n    w = z and y  # pragma: no mutate - new\n    return w\n"
    )
    root, base, head = exempting_history(tmp_path, before, after)
    found = exemptions(root, "functions", base, head, root)
    assert found == ["src/engsys/sample.py x_a: 2 mutants; reason: new"]


KEPT = b"    z = x or y  # pragma: no mutate - old\n"
BODY = b"def a(x, y):\n" + KEPT + b"    w = z and y\n    return w\n"


@pytest.mark.parametrize(
    "after",
    [
        # The kept exemption moves down a line, and only its reason changes.
        BODY.replace(KEPT, b"    y = y\n" + KEPT),
        BODY.replace(b"- old", b"- a better reason"),
        # The function is renamed.
        BODY.replace(b"def a(", b"def renamed("),
    ],
)
def test_an_exemption_of_the_same_mutants_does_not_count_again(tmp_path, after):
    root, base, head = exempting_history(tmp_path, BODY, after)
    assert exemptions(root, "functions", base, head, root) == []


def test_a_rename_keeps_an_exemption_on_the_header_line(tmp_path):
    before = b"def a(x=1):  # pragma: no mutate - old\n    return x\n"
    root, base, head = exempting_history(tmp_path, before, before.replace(b"def a(", b"def b("))
    assert exemptions(root, "functions", base, head, root) == []


def test_an_exemption_moved_to_another_of_several_equal_lines_counts(tmp_path):
    plain, false = b"    yield True\n", b"    yield False\n"
    old = b"    yield True  # pragma: no mutate - old\n"
    new = b"    yield True  # pragma: no mutate - new\n"
    before = b"def f():\n" + plain + false + old + plain * 3
    after = b"def f():\n" + false + new + plain * 4
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_f: 1 mutants; reason: new"
    ]


def test_only_the_added_exemption_counts(tmp_path):
    after = BODY.replace(b"w = z and y", b"w = z and y  # pragma: no mutate - new")
    root, base, head = exempting_history(tmp_path, BODY, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_a: 2 mutants; reason: old; new"
    ]


def test_an_exemption_moved_to_the_same_text_on_another_line_counts(tmp_path):
    line = b"    z = x or y\n"
    marked = b"    z = x or y  # pragma: no mutate - old\n"
    before = b"def a(x, y):\n" + marked + line + b"    return z\n"
    after = b"def a(x, y):\n" + line + marked + b"    return z\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_a: 2 mutants; reason: old"
    ]


def test_a_renamed_method_keeps_its_exemption(tmp_path):
    before = b"class K:\n    def m(self, x, y):\n    " + KEPT + b"        return z\n"
    root, base, head = exempting_history(tmp_path, before, before.replace(b"def m(", b"def n("))
    assert exemptions(root, "functions", base, head, root) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Two removed functions could each be the source, or two new ones could claim it.
        (b"def a(x):\n    return x\ndef b(x):\n    return x\n", b"def c(x):\n    return x\n"),
        (b"def a(x):\n    return x\n", b"def b(x):\n    return x\ndef c(x):\n    return x\n"),
        # A copy of a function that stays, a changed body, and another class.
        (b"def a(x):\n    return x\n", b"def a(x):\n    return x\ndef b(x):\n    return x\n"),
        (b"def a(x):\n    return x\n", b"def b(x):\n    return -x\n"),
        (
            b"class K:\n    def a(self):\n        return 1\n",
            b"class L:\n    def b(self):\n        return 1\n",
        ),
    ],
)
def test_only_a_plain_rename_is_a_rename(before, after):
    assert renamed_functions(before, after) == {}


def test_a_rename_is_matched_to_its_source():
    assert renamed_functions(
        b"def a(x):\n    return x\n\n\ndef k():\n    pass\n",
        b"def k():\n    pass\n\n\ndef b(x):\n    return x\n",
    ) == {("", "b"): ("", "a")}


def test_a_base_that_the_engine_cannot_read_counts_as_having_no_exemptions(tmp_path):
    before = b"def a(x):\n    # pragma: no mutate start\n    return x\n"
    after = b"def a(x):\n    z = x  # pragma: no mutate - one\n    return z\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_a: 1 mutants; reason: one"
    ]


def test_a_file_with_overloads_counts_its_exemptions_in_full(tmp_path):
    # Overload declarations give several functions one name, so the file has no function
    # identities. Its exemptions count in full, even one that it had, and nothing crashes.
    overloads = (
        b"from typing import overload\n\n\n"
        b"@overload\ndef f(x: int) -> int: ...\n\n\n"
        b"@overload\ndef f(x: str) -> str: ...\n\n\n"
        b"def f(x):\n    return x\n\n\n"
    )
    kept = b"def c(x, y):\n    q = x or y  # pragma: no mutate - old\n    return q + 1\n"
    before = overloads + kept + b"\n\ndef a(x):\n    return x + 1\n"
    after = overloads + kept + b"\n\ndef a(x):\n    return x + 2\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_c: 2 mutants; reason: old"
    ]


MARKED = b"def a(x):\n    return x + 1\n\n\ndef b(x):\n    return x + 2\n"
BLOCK = b"# pragma: no mutate block\n"


def test_a_moved_block_marker_selects_the_function_that_it_no_longer_covers():
    before = b"import math\n\n" + BLOCK + MARKED
    after = b"import math\n\n" + MARKED.replace(b"def b", BLOCK + b"def b")
    assert changed_functions(before, after) == {("", "a")}


def test_a_range_marker_inside_a_string_covers_nothing():
    source = b'x = """\n# pragma: no mutate start\n"""\n' + MARKED
    assert exemption_marks(source) == {("", "a"): "[][]", ("", "b"): "[][]"}


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_the_engine_s_lines_match_the_function_s_lines_with_each_line_ending(newline):
    source = (b"# pragma: no mutate start\n" + MARKED).replace(
        b"\ndef b", b"# pragma: no mutate end\ndef b"
    )
    assert exemption_marks(source.replace(b"\n", newline)) == {
        ("", "a"): "[][0, 1]",
        ("", "b"): "[][]",
    }


@pytest.mark.parametrize(
    "source",
    [
        b"# pragma: no mutate start\n" + MARKED,  # the engine refuses an open range
        b"# coding: latin-1\n# \xe9 no mutate\n" + MARKED,  # the engine reads UTF-8 only
    ],
)
def test_a_file_whose_exemptions_the_engine_cannot_read_is_scored_whole(source):
    with pytest.raises(EvidenceError, match="cannot read the exemption comments"):
        exemption_marks(source)
    assert changed_functions(source, source) == "the module does not parse"


def test_exemption_marks_give_each_function_its_comments_and_range_lines():
    source = (
        b"# pragma: no mutate start\n"
        b"def f(x):\n    return x\n"
        b"# pragma: no mutate end\n"
        b"class K:\n    size = 1\n\n"
        b"    def m(self):\n        return 2  # pragma: no mutate - kept\n"
    )
    assert exemption_marks(source) == {
        ("", "f"): "[][0, 1]",
        ("K", "m"): "[(1, b'return 2  # pragma: no mutate - kept')][1]",
    }


def test_two_functions_of_one_name_are_ambiguous():
    with pytest.raises(EvidenceError) as caught:
        exemption_marks(b"def f():\n    pass\n\n\ndef f():\n    pass\n")
    assert str(caught.value) == "Ambiguous function identity."


def test_a_change_to_a_class_attribute_is_code_outside_its_functions():
    before = b"class K:\n    size = 1\n\n    def m(self):\n        return 2\n"
    assert changed_functions(before, before.replace(b"size = 1", b"size = 3")) == (
        "code outside its functions changed"
    )


def test_a_method_keeps_the_exemption_that_it_had(tmp_path):
    keep = b"        z = x or y  # pragma: no mutate - kept\n"
    before = b"class K:\n    def m(self, x, y):\n" + keep + b"        return z + 1\n"
    after = b"class K:\n    def m(self, x, y):\n" + keep + b"        return z + 2\n"
    root, base, head = exempting_history(tmp_path, before, after)
    assert exemptions(root, "functions", base, head, root) == []


def test_a_new_file_counts_every_exemption_that_it_has(tmp_path):
    root = tmp_path / "repository"
    (root / SOURCE).mkdir(parents=True)
    initialize_mutation_checkout(root)
    (root / SOURCE / "kept.py").write_bytes(b"def k():\n    return 1\n")
    base = commit(root)
    (root / SOURCE / "fresh.py").write_bytes(
        b"def a(x):\n    z = x  # pragma: no mutate - new\n    return z\n"
    )
    head = commit(root)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/fresh.py x_a: 1 mutants; reason: new"
    ]


# Each move or growth of an exemption here must change the marks, so the function is scored.
UNSAFE_EDITS = {
    "moved_between_closing_brackets": (
        b"def f(x):\n    a = (\n        x + 1\n    )  # pragma: no mutate\n"
        b"    b = x * 2\n    return a + b\n",
        b"def f(x):\n    a = x + 1\n    b = (\n        x * 2\n"
        b"    )  # pragma: no mutate\n    return a + b\n",
    ),
    "leaves_a_pair_of_brackets": (
        b"def f(x):\n    (\n    # pragma: no mutate block\n    print(x + 1)\n    )\n",
        b"def f(x):\n    # pragma: no mutate block\n    print(x + 1)\n",
    ),
    "moved_between_lines_with_a_hash_in_a_string": (
        b'def f(x):\n    # pragma: no mutate block\n    y = "#a" + x\n    y = "#b" + x\n'
        b"    return y\n",
        b'def f(x):\n    y = (\n        "#a" + x)\n    # pragma: no mutate block\n'
        b'    y = "#b" + x\n    return y\n',
    ),
    "outer_range_grows_over_it": (
        b"# pragma: no mutate start\n# pragma: no mutate end\n"
        b"def f(x):  # pragma: no mutate\n    return x + 1\n",
        b"# pragma: no mutate start\n"
        b"def f(x):  # pragma: no mutate\n    return x + 1\n# pragma: no mutate end\n",
    ),
}


@pytest.mark.parametrize("before, after", UNSAFE_EDITS.values(), ids=UNSAFE_EDITS)
def test_an_exemption_that_moves_or_grows_selects_the_function(before, after):
    assert changed_functions(before, after) == {("", "f")}


@pytest.mark.parametrize("value", [None, [1], ["a", None]])
def test_a_plan_names_only_strings(value):
    with pytest.raises(EvidenceError) as raised:
        mutation.names(value)
    assert str(raised.value) == "The mutation plan is malformed."


def test_a_plan_field_must_be_text():
    with pytest.raises(EvidenceError) as raised:
        mutation.text({"run": 1}, "run")
    assert str(raised.value) == "The mutation plan is malformed."


def test_a_shard_runs_in_its_own_copy_of_the_source(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    seen = []

    def invoke(workspace, arguments):
        seen.append((workspace.name, workspace.parent.name, (workspace / "file").read_text()))
        return 2

    with pytest.raises(EvidenceError, match="exit code 2"):
        mutation.run_shard(tmp_path, sample_plan((("a",),)), 0, invoke)
    name, parent, content = seen[0]
    assert (name, content) == ("source", "x")
    assert parent.startswith("engsys-shard-")


def test_a_report_is_verified_against_a_plan_built_in_a_temporary_folder(tmp_path, monkeypatch):
    seen = []

    def plan(root, directory, scope, base, shards, trusted):
        seen.append((directory.name, shards))
        return "plan"

    monkeypatch.setattr(mutation, "make_plan", plan)
    monkeypatch.setattr(mutation, "verify_report", lambda report, plan: plan)
    assert mutation.score_report(tmp_path, {"shards": 2}, "full", None, tmp_path) == "plan"
    assert seen[0][0].startswith("engsys-verify-mutation-")
    assert seen[0][1] == 2


def test_an_unexplained_exemption_says_so(tmp_path):
    after = BODY.replace(b"  # pragma: no mutate - old", b"").replace(
        b"w = z and y", b"w = z and y  # pragma: no mutate"
    )
    root, base, head = exempting_history(tmp_path, BODY.replace(b"- old", b""), after)
    assert exemptions(root, "functions", base, head, root) == [
        "src/engsys/sample.py x_a: 2 mutants; reason: no reason given"
    ]


def test_a_new_exemption_before_a_kept_one_counts_alone(tmp_path):
    first = b"def first(x, y):\n    return x or y\n"
    kept = b"\n\ndef second(x, y):\n    return x and y  # pragma: no mutate - kept\n"
    new = first.replace(b"x or y", b"x or y  # pragma: no mutate - new")
    root, base, head = exempting_history(tmp_path, first + kept, new + kept)
    assert exemptions(root, "files", base, head, root) == [
        "src/engsys/sample.py x_first: 1 mutants; reason: new"
    ]
