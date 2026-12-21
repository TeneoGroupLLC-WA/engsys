import hashlib
import subprocess
from pathlib import Path

import pytest

from install import propose_gates
from install.install_common import InstallError


@pytest.mark.parametrize("helper_name", [None, "gh_app_run.py"])
@pytest.mark.parametrize(
    "scenario", ["new", "open", "identical", "unsafe", "missing-bot", "push-error"]
)
def test_propose_uses_isolated_worktree_and_publishes_reviewed_file(
    tmp_path, monkeypatch, helper_name, scenario
):
    source = "a" * 40
    directory = tmp_path / "origin"
    directory.mkdir()
    workflow = tmp_path / "quality.yml"
    workflow.write_text("name: Quality\n")
    branch = "engsys/install-quality-" + hashlib.sha256(workflow.read_bytes()).hexdigest()[:12]
    helper = tmp_path / helper_name if helper_name else None
    calls = []
    monkeypatch.setenv("GH_APP_BOT_LOGIN", "example[bot]")
    url = "https://github.com/example/project/pull/1"

    def invoke(cwd, *args):
        calls.append((cwd, args))
        if args[:2] == ("uv", "run"):
            assert args[:5] == ("uv", "run", "--no-project", str(helper), "--")
            args = args[5:]
        if args[:2] == ("git", "config"):
            return "https://github.com/example/project.git"
        if args[:3] == ("gh", "repo", "view"):
            assert args[3:] == (
                "github.com/example/project",
                "--json",
                "defaultBranchRef",
                "--jq",
                ".defaultBranchRef.name",
            )
            return "trunk"
        if args[:2] == ("git", "check-ref-format"):
            assert args[2] == "refs/heads/trunk"
            return ""
        if args[:2] == ("git", "fetch"):
            assert args[2:] == (
                "--no-tags",
                "--no-write-fetch-head",
                "origin",
                "refs/heads/trunk:refs/remotes/origin/trunk",
            )
            return ""
        if args[:2] == ("git", "rev-parse"):
            assert args[2:] == ("--verify", "refs/remotes/origin/trunk^{commit}")
            return source
        if args[:3] == ("gh", "pr", "list"):
            assert args[3:] == (
                "--head",
                branch,
                "--repo",
                "github.com/example/project",
                "--state",
                "open",
                "--json",
                "url",
                "--jq",
                ".[0].url // empty",
            )
            return url if scenario == "open" else ""
        if args[:2] == ("gh", "api"):
            assert args[2:] == ("users/example%5Bbot%5D", "--jq", ".id")
            return "" if scenario == "missing-bot" else "10"
        if args[:3] == ("git", "worktree", "add"):
            assert args[3] == "--detach" and args[-1] == source
            target = Path(args[-2])
            target.mkdir()
            if scenario == "unsafe":
                (target / ".github").symlink_to(tmp_path, target_is_directory=True)
            if scenario == "identical":
                (target / ".github/workflows").mkdir(parents=True)
                (target / ".github/workflows/quality.yml").write_bytes(workflow.read_bytes())
            return ""
        if args[:2] == ("git", "add"):
            assert args[2:] == ("--", ".github/workflows/quality.yml")
            assert (cwd / args[-1]).read_bytes() == workflow.read_bytes()
            return ""
        if args[:2] == ("git", "show"):
            assert args[2:] == ("-s", "--format=%cI", source)
            return "2026-01-01T00:00:00+00:00"
        if args[0] == "env":
            assert args[1:4] == (
                "GIT_AUTHOR_DATE=2026-01-01T00:00:00+00:00",
                "GIT_COMMITTER_DATE=2026-01-01T00:00:00+00:00",
                "git",
            )
            if helper:
                assert "user.email=10+example[bot]@users.noreply.github.com" in args
            assert args[-3:] == ("commit", "-m", "Install engsys quality gates")
            return ""
        if args[:2] == ("git", "diff"):
            assert args[2:] == ("--name-only", source, "HEAD")
            return ".github/workflows/quality.yml"
        if args[:2] == ("git", "push"):
            assert args[2:] == ("origin", f"HEAD:refs/heads/{branch}")
            if scenario == "push-error":
                raise subprocess.CalledProcessError(1, args)
            return ""
        if args[:3] == ("gh", "pr", "create"):
            assert args[3:-1] == (
                "--base",
                "trunk",
                "--head",
                branch,
                "--repo",
                "github.com/example/project",
                "--title",
                "Install engsys quality gates",
                "--body-file",
            )
            assert "mutation testing" in Path(args[-1]).read_text()
            return url
        assert args[:4] == ("git", "worktree", "remove", "--force")
        return ""

    monkeypatch.setattr(propose_gates, "run", invoke)
    if scenario == "unsafe" or (scenario == "missing-bot" and helper):
        with pytest.raises(InstallError):
            propose_gates.propose(directory, workflow, helper)
    elif scenario == "push-error":
        with pytest.raises(subprocess.CalledProcessError):
            propose_gates.propose(directory, workflow, helper)
    elif scenario == "identical":
        assert propose_gates.propose(directory, workflow, helper).endswith("installed on trunk.")
    else:
        assert propose_gates.propose(directory, workflow, helper) == url
    visited = [args[:3] for _, args in calls]
    assert (("git", "worktree", "add") in visited) is (("git", "worktree", "remove") in visited)
    assert list(directory.iterdir()) == []


def test_propose_rejects_empty_file_and_requires_app_identity(tmp_path, monkeypatch):
    workflow = tmp_path / "quality.yml"
    workflow.touch()
    with pytest.raises(InstallError, match="empty"):
        propose_gates.propose(tmp_path, workflow, None)
    workflow.write_text("name: Quality\n")
    monkeypatch.delenv("GH_APP_BOT_LOGIN", raising=False)
    with pytest.raises(InstallError, match="GH_APP_BOT_LOGIN"):
        propose_gates.propose(tmp_path, workflow, tmp_path / "helper.py")
    with pytest.raises(InstallError, match="YAML filename"):
        propose_gates.propose(tmp_path, tmp_path / "quality.txt", None)


@pytest.mark.parametrize("app", [False, True])
@pytest.mark.parametrize("error", [None, OSError, subprocess.CalledProcessError, InstallError])
def test_propose_cli_preserves_input_paths(tmp_path, monkeypatch, capsys, app, error):
    repo = tmp_path / "repo"
    source = tmp_path / "quality.yml"
    helper = tmp_path / "publisher.py"

    def publish(*args):
        assert args == (repo.resolve(), source.resolve(), helper.resolve() if app else None)
        if error is subprocess.CalledProcessError:
            raise error(2, ("gh",))
        if error:
            raise error("could not open PR")
        return "https://github.com/example/project/pull/1"

    monkeypatch.setattr(propose_gates, "propose", publish)
    args = ["--repo", str(repo), "--workflow", str(source)]
    if app:
        args += ["--github-app-run", str(helper)]
    assert propose_gates.main(args) == (1 if error else 0)
    report = capsys.readouterr()
    if error:
        assert report.err.startswith("Gate installation PR stopped: ")
    else:
        assert report.out == "https://github.com/example/project/pull/1\n"


def test_propose_help_lists_command_purpose(capsys):
    with pytest.raises(SystemExit) as stopped:
        propose_gates.main(["--help"])
    assert stopped.value.code == 0
    assert propose_gates.__doc__ in " ".join(capsys.readouterr().out.split())


def test_git_and_cli_run_in_requested_checkout(tmp_path, monkeypatch):
    for name in ("GH_REPO", "GH_HOST", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.setenv(name, "unrelated")
    monkeypatch.setenv("GH_TOKEN", "placeholder")

    def execute(args, *, cwd, env, text):
        assert args == ("gh", "pr", "list")
        assert cwd == tmp_path
        assert text is True
        assert "unrelated" not in [
            env.get(name)
            for name in ("GH_REPO", "GH_HOST", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
        ]
        assert env["GH_TOKEN"] == "placeholder"
        return "result\n"

    monkeypatch.setattr(propose_gates.subprocess, "check_output", execute)
    assert propose_gates.run(tmp_path, "gh", "pr", "list") == "result"
