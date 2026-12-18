import subprocess
from dataclasses import asdict
from pathlib import Path
from stat import S_IXUSR
from types import SimpleNamespace

import pytest
from test_config import VALID

from engsys import cli, mutation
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
    with pytest.raises(EvidenceError, match="inside the checkout"):
        checkout_identity(tmp_path)
    monkeypatch.setenv("GITHUB_SHA", "ci-revision")
    assert checkout_identity(tmp_path).revision == "ci-revision"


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


def test_config_mode_keeps_file_values_out_of_output(tmp_path, capsys):
    path = tmp_path / "deployment.env"
    path.write_text(VALID)
    path.chmod(0o600)
    assert cli.main(["config", "--env-file", str(path)]) == 0
    assert capsys.readouterr().out == "Runner settings: PASS\n"
    assert cli.main(["config", "--example"]) == 0


@pytest.mark.parametrize(
    ("pytest_code", "export_code", "expected_report"),
    [(0, 0, True), (1, 0, True), (2, 0, False), (5, 0, False), (0, 1, False)],
)
def test_unit_status_is_independent_from_coverage(
    tmp_path, monkeypatch, pytest_code, export_code, expected_report, capsys
):
    path = tmp_path / "report.json"
    path.write_text("stale")

    def python(*args, directory, env):
        assert directory == Path.cwd().resolve()
        assert Path(env["COVERAGE_FILE"]).name == ".coverage"
        assert not path.exists()
        if args == ("coverage", "run", "-m", "pytest"):
            return pytest_code
        assert args[:3] == ("coverage", "json", "-o")
        assert pytest_code in (0, 1)
        if not export_code:
            write_json(Path(args[3]), {"totals": {"covered_lines": 8, "num_statements": 10}})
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
        }
        assert cli.main(["coverage", "--report", str(path)]) == 1
        assert capsys.readouterr().out == "Coverage: 80.00% (8/10), required 90% — FAIL\n"
    else:
        assert cli.main(["coverage", "--report", str(path)]) == 2
        assert "Could not read JSON evidence" in capsys.readouterr().err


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


def test_mutation_command_writes_verified_report(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    output = tmp_path / "report.json"
    output.write_text("stale")

    def run(root, scope, base, shards, parallel, invoke):
        assert root == tmp_path
        assert not output.exists()
        assert (scope, base, shards, parallel) == ("full", None, 1, 1)
        assert invoke(tmp_path, ("bad",)) == 9
        return mutation_report(tmp_path)

    def python(*args, directory):
        assert args == ("mutmut", "bad") and directory == tmp_path
        return 9

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutation, "run", run)
    monkeypatch.setattr(cli, "python", python)
    assert cli.main(["mutation", "--report", str(output)]) == 0
    assert read_json(output) == mutation_report(tmp_path)
    assert capsys.readouterr().out == "Mutation: 85.00% (17/20), required 85% — PASS\n"


@pytest.mark.parametrize(("scope", "expected"), [("full", 2), ("functions", 0), ("files", 0)])
def test_only_a_verified_changed_scope_may_be_empty(tmp_path, monkeypatch, scope, expected):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    path = tmp_path / "mutation.json"
    root = Path.cwd().resolve()
    base = None
    if scope != "full":
        root = tmp_path / "repo"
        root.mkdir()
        git(root, "init", "-q")
        (root / "README.md").touch()
        git(root, "add", "README.md")
        git(
            root,
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
        )
        base = git(root, "rev-parse", "HEAD").decode().strip()
        monkeypatch.chdir(root)
    empty = mutation_report(root, scope, base) | dict.fromkeys(MUTATION_STATES, 0) | {"total": 0}
    monkeypatch.setattr(mutation, "run", lambda *args: empty)
    scope_args = ["--scope", scope, "--report", str(path)] + (["--base", base] if base else [])
    assert cli.main(["mutation", *scope_args]) == expected
    assert cli.main(["mutation-score", *scope_args]) == expected


def test_mutation_score_reports_fail_separately(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "report.json"
    write_json(path, mutation_report(tmp_path) | {"killed": 16, "survived": 4})
    assert cli.main(["mutation-score", "--report", str(path)]) == 1
    assert capsys.readouterr().out == "Mutation: 80.00% (16/20), required 85% — FAIL\n"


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
    defaults = cli.arguments(["mutation", "--report", "mutation.json"])
    assert (defaults.scope, defaults.base, defaults.shards, defaults.parallel) == (
        "full",
        None,
        1,
        1,
    )
    parsed = cli.arguments(
        ["mutation", "--report", "result.json", "--base", "a" * 40, "--scope", "functions"]
    )
    assert parsed.report == Path("result.json") and parsed.base == "a" * 40
    assert parsed.scope == "functions"
    assert cli.arguments(["mutation", "--scope", "full", "--report", "report.json"]).scope == "full"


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


def test_coverage_allows_retry_of_only_the_threshold_check(tmp_path, monkeypatch):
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
    assert cli.main(["coverage", "--report", str(path)]) == 2
    monkeypatch.setenv("ENGSYS_COVERAGE_ATTEMPT", "1")
    assert cli.main(["coverage", "--report", str(path)]) == 0
    monkeypatch.setenv("GITHUB_SHA", "different")
    assert cli.main(["coverage", "--report", str(path)]) == 2


def test_scoring_rejects_mutation_report_after_local_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    path = tmp_path / "mutation.json"
    write_json(path, mutation_report(tmp_path))
    assert cli.main(["mutation-score", "--report", str(path)]) == 0
    (tmp_path / ".env.example").write_text("ENGSYS_TEST=new-value\n")
    assert cli.main(["mutation-score", "--report", str(path)]) == 2
