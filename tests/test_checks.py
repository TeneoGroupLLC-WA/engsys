import json
import random
import re
import shutil
import string
import subprocess
from dataclasses import asdict
from pathlib import Path
from stat import S_IXUSR
from types import SimpleNamespace

import pytest
from test_config import VALID
from test_scope_mutation import add_settings, commit, initialize_mutation_checkout

from engsys import cli, evidence, mutation
from engsys.evidence import MUTATION_STATES, EvidenceError, read_json, write_json
from engsys.workspace import checkout_identity, git, snapshot


def test_real_git_snapshot_excludes_ignored_and_missing_paths(tmp_path):
    root = tmp_path / "source"
    (root / "nested").mkdir(parents=True)
    git(root, "init", "-q")
    (root / ".gitignore").write_text(".env\n")
    (root / "nested" / "kept.py").write_text("x = 1\n")
    (root / "nested" / "kept.py").chmod(0o700)
    (root / "deleted").touch()
    git(root, "add", "deleted", "nested/kept.py")
    (root / "deleted").unlink()
    (root / ".env").write_text("PLACEHOLDER=test\n")
    output = tmp_path / "snapshot"
    snapshot(root, output)
    paths = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
    assert paths == {".gitignore", "nested/kept.py"}
    assert (output / "nested" / "kept.py").read_bytes() == b"x = 1\n"
    assert (output / "nested" / "kept.py").stat().st_mode & S_IXUSR


def test_local_coverage_identity_tracks_source_tests_and_lockfile(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    module = tmp_path / "src" / "source.py"
    module.parent.mkdir()
    module.write_text("value = 3\n")
    before = checkout_identity(tmp_path)
    assert before.revision != "worktree"
    (tmp_path / ".env").write_text("ignored settings\n")
    assert checkout_identity(tmp_path) == before
    module.write_text("value = 4\n")
    after = checkout_identity(tmp_path)
    assert after != before
    (tmp_path / "uv.lock").write_text("lock data\n")
    assert checkout_identity(tmp_path) != after
    marker = tmp_path / "src" / "alias.py"
    marker.symlink_to(module)
    with pytest.raises(EvidenceError, match=r"^Coverage inputs must stay inside the checkout\.$"):
        checkout_identity(tmp_path)
    monkeypatch.setenv("GITHUB_SHA", "ci-revision")
    assert checkout_identity(tmp_path).revision == "ci-revision"


@pytest.mark.parametrize(
    "name",
    [
        "src/nested/module.py",
        "install/nested/module.py",
        "ci/nested/module.py",
        "ci/settings.toml",
        "ci/settings.ini",
        "tests/nested/test_module.py",
        "harness_tests/nested/test_module.py",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".env.example",
        "conftest.py",
    ],
)
def test_local_coverage_identity_covers_the_fixed_list(tmp_path, monkeypatch, name):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 3\n")
    before = checkout_identity(tmp_path)
    path.write_text("value = 4\n")
    assert checkout_identity(tmp_path) != before


OWN_FOLDERS = """[mutation]
source_folders = ["app"]
test_folders = ["specs"]
also_copy = ["fixtures", "notes.txt"]
"""


def own_folders_checkout(root, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    (root / "ci").mkdir()
    (root / "ci" / "engsys.toml").write_text(OWN_FOLDERS)


@pytest.mark.parametrize(
    "name", ["app/main.py", "specs/nested/test_main.py", "fixtures/data.json", "notes.txt"]
)
def test_local_coverage_identity_covers_a_repositorys_own_folders(tmp_path, monkeypatch, name):
    own_folders_checkout(tmp_path, monkeypatch)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 3\n")
    before = checkout_identity(tmp_path)
    path.write_text("value = 4\n")
    assert checkout_identity(tmp_path) != before


@pytest.mark.parametrize(
    "name",
    [
        "app/report.json",
        "fixtures/__pycache__/data.pyc",
        "fixtures/.pytest_cache/state",
        "elsewhere/main.py",
    ],
)
def test_local_coverage_identity_leaves_out_other_files(tmp_path, monkeypatch, name):
    own_folders_checkout(tmp_path, monkeypatch)
    (tmp_path / "fixtures").mkdir()
    before = checkout_identity(tmp_path)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 3\n")
    assert checkout_identity(tmp_path) == before


def test_local_coverage_identity_rejects_invalid_settings(tmp_path, monkeypatch):
    own_folders_checkout(tmp_path, monkeypatch)
    (tmp_path / "ci" / "engsys.toml").write_text("[mutation]\n")
    with pytest.raises(EvidenceError, match="needs one"):
        checkout_identity(tmp_path)


@pytest.mark.parametrize("external", [False, True])
def test_snapshot_rejects_symbolic_links(tmp_path, external):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    target = (tmp_path if external else root) / "target"
    target.touch()
    (root / "link").symlink_to(target)
    with pytest.raises(
        EvidenceError, match="outside the checkout" if external else "regular files"
    ):
        snapshot(root, tmp_path / "out")


@pytest.mark.parametrize("check", sorted(cli.PYTHON_CHECKS))
def test_independent_python_checks(check, monkeypatch):
    commands = {key: tuple(command) for key, command in cli.PYTHON_CHECKS.items()}
    observed = []

    def run(*args, directory):
        observed.append((args, directory))
        return 7

    monkeypatch.setattr(cli, "python", run)
    assert cli.main([check]) == 7
    assert observed == [(commands[check], Path.cwd().resolve())]


def test_python_invocation_passes_environment_and_argument_vector(tmp_path, monkeypatch):
    def run(command, **kwargs):
        assert command[1:] == ("-m", "pytest", "--help")
        assert kwargs == {"cwd": tmp_path, "env": {"DEMO": "1"}, "check": False}
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(subprocess, "run", run)
    assert cli.python("pytest", "--help", directory=tmp_path, env={"DEMO": "1"}) == 3


def test_dependency_audit_exports_and_checks_exact_locked_requirements(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    written = []

    def export(args, *, cwd, stdout, check):
        assert args[:-1] == ("uv", "export", "--locked", "--no-emit-project", "-o")
        assert cwd == tmp_path and stdout == subprocess.DEVNULL and check is True
        requirements = Path(args[-1])
        requirements.write_text("example==1.0\n")
        written.append(requirements)

    def audit(*args, directory):
        assert args[:-1] == ("pip_audit", "--strict", "--require-hashes", "--disable-pip", "-r")
        assert directory == tmp_path and Path(args[-1]).read_text() == "example==1.0\n"
        return 1

    monkeypatch.setattr(subprocess, "run", export)
    monkeypatch.setattr(cli, "python", audit)
    assert cli.main(["dependency-audit"]) == 1
    assert written and not written[0].exists()


@pytest.fixture
def gated(tmp_path_factory):
    """The arguments that name a trusted checkout with 90% and 85% thresholds."""
    trusted = tmp_path_factory.mktemp("default")
    write_gates(trusted, 90, 85)
    return ["--trusted", str(trusted)]


def test_config_mode_keeps_file_values_out_of_output(tmp_path, capsys):
    path = tmp_path / "deployment.env"
    path.write_text(VALID)
    path.chmod(0o600)
    assert cli.main(["config", "--env-file", str(path)]) == 0
    assert capsys.readouterr().out == "Runner settings: PASS\n"
    assert cli.main(["config", "--example"]) == 0


@pytest.mark.parametrize(("arguments", "name"), [([], ".env"), (["--example"], ".env.example")])
def test_config_reads_the_settings_of_the_current_folder(
    tmp_path, monkeypatch, capsys, arguments, name
):
    body = Path(".env.example").read_text() if arguments else VALID
    monkeypatch.chdir(tmp_path)
    assert cli.main(["config", *arguments]) == 2
    (tmp_path / name).write_text(body)
    (tmp_path / name).chmod(0o600)
    assert cli.main(["config", *arguments]) == 0


@pytest.mark.parametrize(
    ("pytest_code", "export_code", "expected_report"),
    [(0, 0, True), (1, 0, True), (2, 0, False), (5, 0, False), (0, 1, False)],
)
def test_unit_status_is_independent_from_coverage(
    tmp_path, monkeypatch, pytest_code, export_code, expected_report, capsys, gated
):
    path = tmp_path / "report.json"
    path.write_text("stale")

    def python(*args, directory, env):
        assert directory == Path.cwd().resolve()
        assert Path(env["COVERAGE_FILE"]).name == ".coverage"
        assert not path.exists()
        if args == ("coverage", "run", "--rcfile=ci/coverage.toml", "-m", "pytest"):
            return pytest_code
        assert args[:4] == ("coverage", "json", "--rcfile=ci/coverage.toml", "-o")
        assert pytest_code in (0, 1)
        if not export_code:
            write_json(
                Path(args[4]),
                {
                    "totals": {"covered_lines": 8, "num_statements": 10},
                    "files": {"src/a.py": {"summary": {"missing_lines": 2}}},
                },
            )
        return export_code

    monkeypatch.setattr(cli, "python", python)
    assert cli.main(["unit", "--report", str(path)]) == pytest_code
    assert path.exists() == expected_report
    if expected_report:
        assert read_json(path) == {
            "schema": "engsys-coverage/1",
            "identity": asdict(checkout_identity(Path.cwd().resolve())),
            "covered": 8,
            "total": 10,
            "uncovered": {"src/a.py": 2},
        }
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        assert cli.main(["coverage", "--report", str(path), *gated]) == 1
        assert capsys.readouterr().out == "Coverage: 80.00% (8/10), required 90% — FAIL\n"
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        assert cli.main(["coverage", "--report", str(path), *gated]) == 1
        assert summary.read_text(encoding="utf-8") == (
            "## Coverage\n\n80.00% (8/10), required 90%: FAIL\n\n"
            "| Uncovered lines | File |\n| ---: | --- |\n| 2 | ` src/a.py ` |\n"
        )
    else:
        assert cli.main(["coverage", "--report", str(path), *gated]) == 2
        assert "Could not read JSON evidence" in capsys.readouterr().err


def test_coverage_summary_lists_the_worst_files_safely(tmp_path):
    summary = tmp_path / "summary.md"
    uncovered = {f"f{n}.py": n for n in range(12)} | {"a|`b`.py": 11}
    cli.write_coverage_summary(summary, (True, "95.00% (95/100)"), 90, uncovered)
    lines = summary.read_text(encoding="utf-8").splitlines()
    assert lines[2] == "95.00% (95/100), required 90%: PASS"
    rows = lines[6:]
    # The ten files with the most uncovered lines, most first, ties by name; none with zero.
    assert rows[:2] == ["| 11 | `` a\\|`b`.py `` |", "| 11 | ` f11.py ` |"]
    assert len(rows) == cli.SUMMARY_FILES and rows[-1] == "| 3 | ` f3.py ` |"
    cli.write_coverage_summary(summary, (True, "100.00% (1/1)"), 90, {"x.py": 0})
    assert summary.read_text(encoding="utf-8").endswith("required 90%: PASS\n")


def test_file_names_stay_literal_and_distinct():
    # A line break cannot leave the table cell.
    assert cli.literal("a\n# b\r.py") == "` a\\n# b\\r.py `"
    # Inside a code span, no link, emoji or formatting applies, and spaces are kept.
    assert cli.literal("*x* www.example.com :rocket:  b.py") == (
        "` *x* www.example.com :rocket:  b.py `"
    )
    # The fence outgrows any backtick run, and a pipe is escaped for the table.
    assert cli.literal("a``b|c.py") == "``` a``b\\|c.py ```"
    names = ["a|b.py", "ab.py", "a\\|b.py", "a\\nb", "a\nb", "a b", "a  b"]
    assert len({cli.literal(name) for name in names}) == len(names)
    # Any name can be written, even one that is not valid Unicode.
    assert cli.literal("caf\u00e9\ud800.py") == "` caf\\xe9\\ud800.py `"


def test_coverage_reads_its_evidence_once(tmp_path, monkeypatch, gated):
    identity = checkout_identity(Path.cwd().resolve())
    path = tmp_path / "coverage.json"
    report = {
        "schema": "engsys-coverage/1",
        "identity": asdict(identity),
        "covered": 9,
        "total": 10,
        "uncovered": {"a.py": 1},
    }
    write_json(path, report)
    reads = []

    def read_once(target):
        reads.append(target)
        # A second read would see other evidence: the summary must not use it.
        write_json(path, report | {"uncovered": {"other.py": 1}})
        return report

    monkeypatch.setattr(evidence, "read_json", read_once)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert cli.main(["coverage", "--report", str(path), *gated]) == 0
    assert reads == [path]
    assert summary.read_text(encoding="utf-8").endswith("| 1 | ` a.py ` |\n")


def test_coverage_keeps_its_score_when_the_summary_cannot_be_written(
    tmp_path, monkeypatch, capsys, gated
):
    identity = checkout_identity(Path.cwd().resolve())
    path = tmp_path / "coverage.json"
    write_json(
        path,
        {
            "schema": "engsys-coverage/1",
            "identity": asdict(identity),
            "covered": 95,
            "total": 100,
            "uncovered": {"a.py": 5},
        },
    )
    # A folder cannot be appended to.
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    assert cli.main(["coverage", "--report", str(path), *gated]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Coverage: 95.00% (95/100), required 90% — PASS\n"
    assert captured.err.startswith("Coverage summary not written: ")
    # A failing score still fails.
    write_json(path, read_json(path) | {"covered": 80, "uncovered": {"a.py": 20}})
    assert cli.main(["coverage", "--report", str(path), *gated]) == 1
    captured = capsys.readouterr()
    assert captured.out == "Coverage: 80.00% (80/100), required 90% — FAIL\n"
    assert captured.err.startswith("Coverage summary not written: ")


def test_coverage_evidence_reads_the_file_counts_only_when_they_add_up(tmp_path):
    identity = evidence.Identity("run", "1", "revision", "default")
    path = tmp_path / "e.json"
    base = {"schema": "engsys-coverage/1", "identity": asdict(identity), "covered": 7, "total": 10}
    write_json(path, base | {"uncovered": {"a.py": 2, "b.py": 1, "c.py": 0}})
    assert evidence.coverage_evidence(path, identity) == (
        evidence.Score(7, 10),
        {"a.py": 2, "b.py": 1, "c.py": 0},
    )
    for uncovered in ({"a.py": 4}, {"a.py": 2}, [1], {"a.py": -1}, {"a.py": True}):
        write_json(path, base | {"uncovered": uncovered})
        assert evidence.coverage_evidence(path, identity) == (evidence.Score(7, 10), {})
    write_json(path, base)
    assert evidence.coverage_evidence(path, identity) == (evidence.Score(7, 10), {})
    # A fully covered report needs no file counts to add up.
    write_json(path, base | {"covered": 10})
    assert evidence.coverage_evidence(path, identity) == (evidence.Score(10, 10), {})
    assert evidence.uncovered_lines({"files": {"a.py": {"summary": {}}}}) == {}


def test_secret_scan_only_receives_snapshot_and_redaction(tmp_path, monkeypatch):
    def run(command, *, check):
        assert command[:5] == (
            "gitleaks",
            "--redact=100",
            "--no-banner",
            "--ignore-gitleaks-allow",
            "--config",
        )
        assert Path(command[5]).read_text() == "[extend]\nuseDefault = true\n"
        assert command[6:9] == ("--gitleaks-ignore-path", command[-1], "dir")
        assert check is False
        assert {path.name for path in Path(command[-1]).iterdir()} == {"tree", "policy.toml"}
        assert (Path(command[-1]) / "tree" / "scan-target").exists()
        return SimpleNamespace(returncode=1)

    def source(root, target):
        assert root == Path.cwd().resolve()
        target.mkdir()
        (target / "scan-target").touch()

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: cli.GITLEAKS_VERSION + "\n")
    monkeypatch.setattr(cli, "snapshot", source)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["secret-scan"]) == 1


@pytest.mark.parametrize(
    ("version", "shallow", "history", "expected"),
    [
        ("8.30.1", False, True, 1),
        ("8.30.1", False, False, 0),
        ("8.30.1", True, True, 2),
        ("8.0.0", False, True, 2),
    ],
)
def test_secret_scan_checks_binary_and_requires_available_history(
    tmp_path, monkeypatch, version, shallow, history, expected
):
    commands = []

    def run(command, *, check):
        commands.append(command)
        assert command[:4] == ("gitleaks", "--redact=100", "--no-banner", "--ignore-gitleaks-allow")
        assert check is False
        assert command[4] == "--config"
        assert command[6:8] == ("--gitleaks-ignore-path", str(Path(command[5]).parent))
        if command[8] == "dir":
            assert command[9] == command[7]
            return SimpleNamespace(returncode=0)
        assert command[8:] == ("git", "--log-opts=--all", str(Path(command[7]) / "history.git"))
        return SimpleNamespace(returncode=1)

    def git(root, *args):
        assert root == tmp_path
        if args == ("rev-parse", "--is-shallow-repository"):
            return b"true\n" if shallow else b"false\n"
        if args == ("rev-list", "--all", "--max-count=1"):
            return b"commit\n" if history else b""
        assert args[:5] == ("clone", "--quiet", "--mirror", "--", str(tmp_path))
        assert Path(args[5]).name == "history.git"
        return b""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: version + "\n")
    monkeypatch.setattr(cli, "snapshot", lambda *args: None)
    monkeypatch.setattr(cli, "git", git)
    assert cli.main(["secret-scan"]) == expected
    assert len(commands) == (2 if expected == 1 else int(version == "8.30.1"))


def mutation_report(directory, scope="full", base=None):
    identity = mutation.check_identity(directory, scope, base)
    return dict.fromkeys(MUTATION_STATES, 0) | {
        "schema": "engsys-mutation/1",
        "identity": asdict(identity),
        "revision": identity.revision,
        "scope": scope,
        "base": base,
        "total": 20,
        "killed": 17,
        "survived": 3,
        "check_was_interrupted_by_user": 0,
        "skipped": 0,
    }


def write_gates(checkout, coverage, mutants):
    (checkout / "ci").mkdir(parents=True, exist_ok=True)
    text = f"[thresholds]\ncoverage = {coverage}\nmutation = {mutants}\n"
    (checkout / "ci" / "gates.toml").write_text(text)


@pytest.mark.parametrize("command", ["coverage", "mutation"])
@pytest.mark.parametrize("settings", [None, "[thresholds]\n"])
def test_a_trusted_checkout_without_a_valid_threshold_fails(
    tmp_path, monkeypatch, capsys, command, settings
):
    trusted = tmp_path / "default"
    if settings is not None:
        write_gates(trusted, 90, 85)
        (trusted / "ci" / "gates.toml").write_text(settings)
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "report.json"
    write_json(
        path,
        {
            "schema": "engsys-coverage/1",
            "identity": asdict(checkout_identity(tmp_path)),
            "covered": 10,
            "total": 10,
        },
    )
    monkeypatch.setattr(mutation, "run", lambda *_: pytest.fail("it must fail before the run"))
    assert cli.main([command, "--report", str(path), "--trusted", str(trusted)]) == 2
    assert f"{command}: ERROR:" in capsys.readouterr().err
    assert path.exists() == (command == "coverage")


@pytest.mark.parametrize("command", ["coverage", "mutation-score", "mutation-merge"])
def test_a_score_uses_the_trusted_threshold(tmp_path, monkeypatch, mutation_checkout, command):
    root, _, _ = mutation_checkout
    trusted = tmp_path / "default"
    add_settings(trusted)
    path = tmp_path / "report.json"
    args = [command, "--report", str(path), "--trusted", str(trusted)]
    if command == "coverage":
        evidence = {"schema": "engsys-coverage/1", "identity": asdict(checkout_identity(root))}
        write_json(path, evidence | {"covered": 19, "total": 20})
        passing, failing = (95, 100), (96, 100)
    else:
        plan = mutation.make_plan(root, tmp_path / "plan", "full", None, 1, trusted)
        # One of two mutants survives, so engsys's own threshold would fail this score.
        killed, survived = plan.shards[0]
        fragment = mutation.Fragment(plan.digest(), 0, {killed: "killed", survived: "survived"})
        passing, failing = (100, 50), (100, 51)
        if command == "mutation-score":
            write_json(path, mutation.merge(plan, [fragment]))
        else:
            plan_file = tmp_path / "plan.json"
            write_json(plan_file, mutation.plan_data(plan))
            fragments = tmp_path / "fragments"
            fragments.mkdir()
            data = {"fragments": [mutation.fragment_data(fragment)]}
            write_json(fragments / "job.json", data)
            args += ["--plan", str(plan_file), "--fragments", str(fragments)]
    write_gates(trusted, *passing)
    assert cli.main(args) == 0
    write_gates(trusted, *failing)
    assert cli.main(args) == 1


def test_mutation_command_writes_verified_report(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    output = tmp_path / "report.json"
    output.write_text("stale")
    write_gates(tmp_path / "default", 90, 85)

    def run(root, scope, base, shards, parallel, invoke, trusted):
        assert root == tmp_path and trusted == Path("default")
        assert not output.exists()
        assert (scope, base, shards, parallel) == ("full", None, 1, 1)
        assert invoke(tmp_path, ("bad",)) == 9
        return mutation_report(tmp_path)

    def python(*args, directory):
        assert args[1:] == ("bad",) and directory == tmp_path
        return 9

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutation, "run", run)
    monkeypatch.setattr(cli, "python", python)
    assert cli.main(["mutation", "--report", str(output), "--trusted", "default"]) == 0
    assert read_json(output) == mutation_report(tmp_path)
    assert capsys.readouterr().out == "Mutation: 85.00% (17/20), required 85% — PASS\n"


@pytest.fixture
def mutation_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    root = tmp_path / "checkout"
    source = root / "src" / "engsys" / "example.py"
    source.parent.mkdir(parents=True)
    initialize_mutation_checkout(root)
    source.write_text("def adjust(value):\n    return value + 1\n")
    base = commit(root)
    monkeypatch.chdir(root)
    return root, base, source


def plan_report(plan, outcome):
    fragments = [
        mutation.Fragment(plan.digest(), index, dict.fromkeys(names, outcome))
        for index, names in enumerate(plan.shards)
    ]
    return mutation.merge(plan, fragments)


@pytest.mark.parametrize("scope", ["functions", "files"])
def test_only_a_verified_changed_scope_may_be_empty(
    tmp_path, monkeypatch, mutation_checkout, scope
):
    root, base, source = mutation_checkout
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", scope, base, 1, root)
    empty = plan_report(plan, "killed")
    monkeypatch.setattr(mutation, "run", lambda *args: empty)
    args = ["--scope", scope, "--base", base, "--report", str(path), "--trusted", str(root)]
    assert cli.main(["mutation", *args]) == 0
    assert cli.main(["mutation-score", *args]) == 0

    source.write_text("def adjust(value):\n    return value + 2\n")
    commit(root)
    changed = mutation.make_plan(root, tmp_path / "changed", scope, base, 1, root)
    assert changed.shards
    write_json(path, empty | {"identity": asdict(changed.identity), "revision": changed.revision})
    assert cli.main(["mutation-score", *args]) == 2


def survivors(plan, count):
    """A report in which the first ``count`` planned mutants survive and the rest die."""
    names = sorted(name for shard in plan.shards for name in shard)
    fragments = [
        mutation.Fragment(
            plan.digest(),
            index,
            {name: "survived" if name in names[:count] else "killed" for name in shard},
        )
        for index, shard in enumerate(plan.shards)
    ]
    return mutation.merge(plan, fragments), names


def test_a_pull_request_may_leave_one_surviving_mutant(tmp_path, mutation_checkout, capsys):
    root, base, source = mutation_checkout
    source.write_text("def adjust(value):\n    return value + 2\n")
    commit(root)
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    report, names = survivors(plan, 1)
    assert 1 < len(names) <= 6
    write_json(path, report)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 0
    killed = len(names) - 1
    assert capsys.readouterr().out == (
        f"Mutation: survived: {names[0]}\n"
        f"Mutation: {100 * killed / len(names):.2f}% ({killed}/{len(names)}), required 85%, "
        "but only one mutant survived, which a pull request allows. The reviewer checks it: "
        f"{names[0]} — PASS\n"
    )
    # Two survivors fail on the score alone.
    write_json(path, survivors(plan, 2)[0])
    assert cli.main(args) == 1
    assert "— FAIL" in capsys.readouterr().out


EXEMPT = "scaled = value * 3  # pragma: no mutate - only the sum is observable"
EXEMPTED = re.compile(
    r"^Mutation: exempted: src/engsys/example.py x_adjust: [1-9]\d* mutants; "
    r"reason: only the sum is observable$",
    re.M,
)


def exempting(root, source, body):
    """Commit a change that adds one exemption, and plan its mutation run."""
    source.write_text(f"def adjust(value):\n    {EXEMPT}\n{body}")
    commit(root)


def test_one_exempted_mutant_and_no_survivor_passes_and_is_named(
    tmp_path, mutation_checkout, capsys
):
    root, base, source = mutation_checkout
    exempting(root, source, "    return scaled + 2\n")
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    write_json(path, survivors(plan, 0)[0])
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert EXEMPTED.search(out)
    assert "x_adjust: 3 mutants; " in out  # the fixture's exemption covers three mutants
    assert "survived:" not in out
    assert out.endswith("PASS\n")


def test_exemptions_are_read_from_the_scored_commit_not_the_files_on_disk(
    tmp_path, mutation_checkout, capsys
):
    root, base, source = mutation_checkout
    exempting(root, source, "    return scaled + 2\n")
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    write_json(path, survivors(plan, 0)[0])
    # An uncommitted edit removes the exemption on disk. The scored commit still has it.
    source.write_text("def adjust(value):\n    scaled = value * 2\n    return scaled + 2\n")
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 0
    assert EXEMPTED.search(capsys.readouterr().out)


def test_an_exempted_mutant_uses_up_the_one_survivor_allowance(tmp_path, mutation_checkout, capsys):
    root, base, source = mutation_checkout
    exempting(root, source, "    return scaled + 2\n")
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    report, names = survivors(plan, 1)
    assert 100 * (len(names) - 1) < 85 * len(names)
    write_json(path, report)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 1
    out = capsys.readouterr().out
    assert f"Mutation: survived: {names[0]}\n" in out
    assert EXEMPTED.search(out)
    assert out.endswith("required 85% — FAIL\n")


def test_an_exempted_mutant_and_a_survivor_pass_on_the_score_and_both_are_named(
    tmp_path, mutation_checkout, capsys
):
    root, base, source = mutation_checkout
    body = "".join(f"    scaled = scaled + {n} - {n} * {n}\n" for n in range(2, 7))
    exempting(root, source, body + "    return scaled\n")
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    report, names = survivors(plan, 1)
    assert 100 * (len(names) - 1) >= 85 * len(names)
    write_json(path, report)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert f"Mutation: survived: {names[0]}\n" in out
    assert EXEMPTED.search(out)
    assert out.endswith("required 85% — PASS\n")


def test_a_timeout_is_not_a_survivor_that_the_allowance_covers(tmp_path, mutation_checkout, capsys):
    root, base, source = mutation_checkout
    source.write_text("def adjust(value):\n    return value + 2\n")
    commit(root)
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "functions", base, 1, root)
    report, names = survivors(plan, 1)
    report["findings"] = {names[0]: "timeout"}
    report["survived"], report["timeout"] = 0, 1
    write_json(path, report)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(path)]
    args += ["--trusted", str(root)]
    assert cli.main(args) == 1
    out = capsys.readouterr().out
    assert f"Mutation: timeout: {names[0]}\n" in out
    assert out.endswith("required 85% — FAIL\n")


def test_a_release_scores_one_surviving_mutant_like_any_other(tmp_path, mutation_checkout, capsys):
    root, _, _ = mutation_checkout
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "full", None, 1, root)
    report, names = survivors(plan, 1)
    assert 100 * (len(names) - 1) < 85 * len(names)
    write_json(path, report)
    assert cli.main(["mutation-score", "--report", str(path), "--trusted", str(root)]) == 1
    assert capsys.readouterr().out.endswith("required 85% — FAIL\n")


def test_mutation_score_reports_failure_and_rejects_a_truncated_plan(
    tmp_path, mutation_checkout, capsys
):
    root, _, _ = mutation_checkout
    path = tmp_path / "report.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "full", None, 2, root)
    report = plan_report(plan, "survived")
    write_json(path, report)
    args = ["mutation-score", "--report", str(path), "--trusted", str(root)]
    assert cli.main(args) == 1
    assert f"Mutation: 0.00% (0/{report['total']}), required 85% — FAIL" in capsys.readouterr().out

    findings = report["findings"]
    assert len(findings) > 1
    truncated = report | {"total": 1, "killed": 1, "survived": 0, "findings": {}}
    write_json(path, truncated)
    assert cli.main(args) == 2
    assert "does not match the recomputed plan" in capsys.readouterr().err

    for invalid, message in (
        ({"plan": "wrong"}, "recomputed plan"),
        ({"shards": 0}, "recomputed plan"),
        ({"findings": {"unexpected": "survived"}}, "unplanned finding"),
        ({"findings": {next(iter(findings)): "killed"}}, "invalid finding status"),
        ({"findings": {}}, "findings do not match"),
    ):
        write_json(path, report | invalid)
        assert cli.main(args) == 2
        assert message in capsys.readouterr().err


def test_no_command_errors():
    with pytest.raises(SystemExit) as error:
        cli.main([])
    assert error.value.code == 2


@pytest.mark.parametrize("command", ["unit", "coverage", "mutation", "mutation-score"])
def test_report_argument_is_required(command, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main([command])
    assert error.value.code == 2
    assert "usage: engsys " + command in capsys.readouterr().err


def test_mutation_arguments_select_explicit_scope_and_preserve_defaults():
    defaults = cli.arguments(["mutation", "--report", "mutation.json", "--trusted", "main"])
    assert (defaults.scope, defaults.base, defaults.shards, defaults.parallel) == (
        "full",
        None,
        1,
        1,
    )
    parsed = cli.arguments(
        ["mutation", "--report", "result.json", "--base", "a" * 40, "--scope", "functions"]
        + ["--trusted", "main"]
    )
    assert parsed.report == Path("result.json") and parsed.base == "a" * 40
    assert parsed.scope == "functions"
    full = ["mutation", "--scope", "full", "--report", "report.json", "--trusted", "main"]
    assert cli.arguments(full).scope == "full"


R, P, T = Path("r.json"), Path("p.json"), Path("t")
SCORED = {"report": R, "scope": "full", "base": None, "trusted": T}
LAYOUT = ["--min-mutants", "1", "--shards-per-job", "2", "--max-jobs", "3"]
PARSED = [
    *([name, [], {}] for name in (*cli.PYTHON_CHECKS, "secret-scan", "dependency-audit")),
    ["runner-target", [], {}],
    ["unit", ["--report", "r.json"], {"report": R}],
    ["coverage", ["--report", "r.json", "--trusted", "t"], {"report": R, "trusted": T}],
    ["mutation", ["--report", "r.json", "--trusted", "t"], SCORED | {"shards": 1, "parallel": 1}],
    [
        "mutation",
        ["--report", "r.json", "--trusted", "t", "--shards", "4", "--parallel", "2"],
        SCORED | {"shards": 4, "parallel": 2},
    ],
    ["mutation-score", ["--report", "r.json", "--trusted", "t"], SCORED],
    [
        "mutation-merge",
        ["--plan", "p.json", "--fragments", "f", "--report", "r.json", "--trusted", "t"],
        SCORED | {"plan": P, "fragments": Path("f")},
    ],
    [
        "mutation-plan",
        ["--plan", "p.json", *LAYOUT, "--trusted", "t"],
        {"plan": P, "scope": "auto", "base": None, "trusted": T}
        | {"min_mutants": 1, "shards_per_job": 2, "max_jobs": 3},
    ],
    [
        "mutation-job",
        ["--plan", "p.json", "--job", "0", "--shards-per-job", "2", "--report", "r.json"],
        {"plan": P, "job": 0, "shards_per_job": 2, "report": R},
    ],
    ["config", [], {"env_file": None, "example": False, "deployed": False}],
    [
        "config",
        ["--env-file", "r.json", "--example"],
        {"env_file": R, "example": True, "deployed": False},
    ],
    ["config", ["--deployed"], {"env_file": None, "example": False, "deployed": True}],
]


@pytest.mark.parametrize(("name", "options", "expected"), PARSED)
def test_each_command_parses_its_options(name, options, expected):
    assert vars(cli.arguments([name, *options])) == {"check": name, **expected}


@pytest.mark.parametrize(
    ("name", "options"),
    [(name, options) for name, options, _ in PARSED if options and name != "config"],
)
def test_each_required_option_is_required(name, options, capsys):
    for at in range(0, len(options), 2):
        if options[at] in ("--shards", "--parallel"):
            continue
        with pytest.raises(SystemExit):
            cli.arguments([name, *options[:at], *options[at + 2 :]])
        assert f"required: {options[at]}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        ["coverage", "--report", "r.json"],
        ["mutation", "--report", "r.json"],
        ["mutation-score", "--report", "r.json"],
        ["mutation-merge", "--plan", "p.json", "--fragments", "f", "--report", "r.json"],
        ["mutation-plan", "--plan", "p.json", "--min-mutants", "1"]
        + ["--shards-per-job", "1", "--max-jobs", "1"],
    ],
)
def test_the_scoring_commands_require_a_trusted_checkout(command, capsys):
    with pytest.raises(SystemExit) as error:
        cli.arguments(command)
    assert error.value.code == 2
    assert "the following arguments are required: --trusted\n" in capsys.readouterr().err
    assert cli.arguments([*command, "--trusted", "main"]).trusted == Path("main")


def test_missing_executable_is_an_error(monkeypatch, capsys):
    def run(*args, **kwargs):
        raise FileNotFoundError("missing executable")

    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main(["lint"]) == 2
    assert "lint: ERROR: missing executable" in capsys.readouterr().err


def test_snapshot_git_failure_is_reported(monkeypatch, capsys):
    def run(*args):
        raise subprocess.CalledProcessError(1, "git")

    monkeypatch.setattr(cli, "snapshot", run)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: cli.GITLEAKS_VERSION)
    assert cli.main(["secret-scan"]) == 2
    assert "secret-scan: ERROR" in capsys.readouterr().err


def test_coverage_allows_retry_of_only_the_threshold_check(tmp_path, monkeypatch, gated):
    root = tmp_path
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_RUN_ID", "run")
    monkeypatch.setenv("GITHUB_SHA", "revision")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    path = root / "coverage.json"
    identity = checkout_identity(root)
    write_json(
        path,
        {"schema": "engsys-coverage/1", "identity": asdict(identity), "covered": 9, "total": 10},
    )
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert cli.main(["coverage", "--report", str(path), *gated]) == 2
    monkeypatch.setenv("ENGSYS_COVERAGE_ATTEMPT", "1")
    assert cli.main(["coverage", "--report", str(path), *gated]) == 0
    monkeypatch.setenv("GITHUB_SHA", "different")
    assert cli.main(["coverage", "--report", str(path), *gated]) == 2


def test_scoring_rejects_mutation_report_after_local_edit(tmp_path, mutation_checkout):
    root, _, _ = mutation_checkout
    path = tmp_path / "mutation.json"
    plan = mutation.make_plan(root, tmp_path / "plan", "full", None, 1, root)
    write_json(path, plan_report(plan, "killed"))
    score = ["mutation-score", "--report", str(path), "--trusted", str(root)]
    assert cli.main(score) == 0
    (root / ".env.example").write_text("ENGSYS_TEST=new-value\n")
    assert cli.main(score) == 2


def test_cli_validates_deployed_values_without_an_env_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "GITHUB_REF": "refs/heads/main",
        "ENGSYS_DEFAULT_BRANCH": "main",
        "ENGSYS_RUNNER_LABEL": "engsys-example",
        "ENGSYS_MUTATION_SHARDS_PER_RUNNER": "4",
        "ENGSYS_MUTATION_SHARDS": "4",
    }.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["config", "--deployed"]) == 0
    assert capsys.readouterr().out == "Runner settings: PASS\n"
    monkeypatch.setenv("ENGSYS_MUTATION_SHARDS", "1")
    assert cli.main(["config", "--deployed"]) == 2
    assert "at least the parallelism" in capsys.readouterr().err
    assert cli.main(["config", "--deployed", "--env-file", "irrelevant.env"]) == 2
    assert "come from the job environment" in capsys.readouterr().err


def test_pinned_scanner_redacts_worktree_and_history_despite_checkout_policy(tmp_path, capfd):
    binary = shutil.which("gitleaks")
    if binary is None or subprocess.check_output((binary, "version"), text=True).strip() != (
        cli.GITLEAKS_VERSION
    ):
        pytest.skip("Install the pinned Gitleaks binary for the scanner integration test.")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    rng = random.Random(12703)
    token = "gh" + "p_" + "".join(rng.choices(string.ascii_letters + string.digits, k=36))
    fixture = root / "client.conf"
    fixture.write_text(f"token = {token}\n")
    commit(root)
    fingerprints = []
    for mode in ("dir", "git"):
        report = tmp_path / f"{mode}-scan.json"
        stock = subprocess.run(
            (binary, mode, ".", "--redact=100", "--report-format=json", f"--report-path={report}"),
            cwd=root,
            capture_output=True,
            check=False,
        )
        assert stock.returncode == 1
        fingerprints.append(json.loads(report.read_text())[0]["Fingerprint"])
    (root / ".gitleaksignore").write_text("\n".join(fingerprints) + "\n")
    (root / ".gitleaks.toml").write_text(
        '[extend]\nuseDefault = true\n[allowlist]\npaths = [".*"]\n'
    )
    assert cli.scan_secrets(root) == 1
    first = capfd.readouterr()
    assert token not in first.out + first.err
    fixture.unlink()
    commit(root)
    assert cli.scan_secrets(root) == 1
    second = capfd.readouterr()
    assert token not in second.out + second.err


def test_runner_target_cli_writes_only_the_workflow_output(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("ENGSYS_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("ENGSYS_REPOSITORY_VISIBILITY", "private")
    monkeypatch.setenv("ENGSYS_RUNNER_LABEL", "engsys-example")
    monkeypatch.delenv("ENGSYS_GITHUB_RUNNER_GROUP", raising=False)
    assert cli.main(["runner-target"]) == 0
    assert capsys.readouterr().out == 'runner-target="engsys-example"\n'
