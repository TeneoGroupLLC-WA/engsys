import json
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import deploy

VALUES = {
    "ENGSYS_DEPLOY_REPOSITORY": "example-org/engsys",
    "ENGSYS_DEPLOY_APP_ID": "12345",
    "ENGSYS_DEPLOY_APP_KEY_FILE": "/etc/engsys/deploy/github-app.pem",
}
CONFIG = deploy.parse(VALUES)
EXAMPLE = "a" * 40


def test_parse_applies_defaults():
    assert CONFIG == deploy.Config(
        "example-org/engsys",
        "12345",
        Path("/etc/engsys/deploy/github-app.pem"),
        "main",
        "prod",
        5,
        None,
    )
    config = deploy.parse(
        VALUES
        | {
            "ENGSYS_DEPLOY_SOURCE_BRANCH": "trunk",
            "ENGSYS_DEPLOY_TARGET_BRANCH": "release",
            "ENGSYS_DEPLOY_INTERVAL_MIN": "15",
            "ENGSYS_METRICS_TEXTFILE_DIR": "/var/lib/node_exporter/textfile",
        }
    )
    assert (config.source, config.target, config.interval_min) == ("trunk", "release", 15)
    assert config.exporter == Path("/var/lib/node_exporter/textfile")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"ENGSYS_DEPLOY_REPOSITORY": "https://github.com/a/b.git"}, "ENGSYS_DEPLOY_REPOSITORY"),
        ({"ENGSYS_DEPLOY_REPOSITORY": "a/b; x"}, "ENGSYS_DEPLOY_REPOSITORY"),
        ({"ENGSYS_DEPLOY_REPOSITORY": "a/.."}, "ENGSYS_DEPLOY_REPOSITORY"),
        ({"ENGSYS_DEPLOY_REPOSITORY": "a"}, "ENGSYS_DEPLOY_REPOSITORY"),
        ({"ENGSYS_DEPLOY_APP_ID": "0"}, "ENGSYS_DEPLOY_APP_ID"),
        ({"ENGSYS_DEPLOY_APP_ID": "12a"}, "ENGSYS_DEPLOY_APP_ID"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "relative/key"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "/etc/../root/key"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "/home/ops/key"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "/root/key"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "/var/tmp/key"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_APP_KEY_FILE": "/etc/key file"}, "ENGSYS_DEPLOY_APP_KEY_FILE"),
        ({"ENGSYS_DEPLOY_SOURCE_BRANCH": "a/b"}, "two branch names"),
        ({"ENGSYS_DEPLOY_TARGET_BRANCH": "-x"}, "two branch names"),
        ({"ENGSYS_DEPLOY_TARGET_BRANCH": "main"}, "two branch names"),
        ({"ENGSYS_DEPLOY_INTERVAL_MIN": "0"}, "ENGSYS_DEPLOY_INTERVAL_MIN"),
        ({"ENGSYS_DEPLOY_INTERVAL_MIN": "100"}, "ENGSYS_DEPLOY_INTERVAL_MIN"),
        ({"ENGSYS_METRICS_TEXTFILE_DIR": "relative"}, "ENGSYS_METRICS_TEXTFILE_DIR"),
    ],
)
def test_parse_rejects_unsafe_values(change, message):
    with pytest.raises(deploy.DeployError, match=message):
        deploy.parse(VALUES | change)


def test_state_round_trips_with_owner_only_mode(tmp_path):
    path = tmp_path / "state.json"
    assert deploy.load_state(path) == deploy.State()
    state = deploy.State(EXAMPLE, "digest", None, None, 12.0, {"deployed": 2})
    deploy.save_state(path, state)
    assert deploy.load_state(path) == state
    assert path.stat().st_mode & 0o777 == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == ["state.json"]


@pytest.mark.parametrize(
    "saved",
    [
        [],
        {"deployed": None},
        {**deploy.asdict(deploy.State()), "deployed": "HEAD"},
        {**deploy.asdict(deploy.State()), "held": "b" * 39},
        {**deploy.asdict(deploy.State()), "counts": {"other": 1}},
        {**deploy.asdict(deploy.State()), "counts": {"deployed": -1}},
        {**deploy.asdict(deploy.State()), "counts": {"deployed": True}},
        {**deploy.asdict(deploy.State()), "counts": []},
    ],
)
def test_load_state_rejects_invalid_files(tmp_path, saved):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(saved))
    with pytest.raises(deploy.DeployError, match="state file is invalid"):
        deploy.load_state(path)


def test_write_atomic_removes_its_temporary_file_on_failure(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(deploy.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        deploy.write_atomic(tmp_path / "out", "text", 0o644)
    assert list(tmp_path.iterdir()) == []


def private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


def test_snapshot_copies_and_hashes_every_present_settings_file(tmp_path):
    source, target = tmp_path / "settings", tmp_path / "snapshot"
    source.mkdir()
    private(source / "deploy.env", "ENGSYS_DEPLOY_INTERVAL_MIN=5\n")
    first = deploy.snapshot(source, target)
    assert deploy.snapshot(source, target) == first
    private(source / "vm.env", "# comment\nENGSYS_VM_MAX=2\n")
    second = deploy.snapshot(source, target)
    assert (target / "vm.env").read_text() == "ENGSYS_VM_MAX=2\n"
    assert (target / "vm.env").stat().st_mode & 0o777 == 0o600
    assert target.stat().st_mode & 0o777 == 0o700
    private(source / "vm.env", "ENGSYS_VM_MAX=3\n")
    third = deploy.snapshot(source, target)
    private(source / "pressure.env", "ENGSYS_VM_MAX=3\n")
    fourth = deploy.snapshot(source, target)
    private(source / "monitor.env", "ENGSYS_MONITOR_ACT=false\n")
    fifth = deploy.snapshot(source, target)
    private(source / "other.env", "ENGSYS_VM_MAX=3\n")
    assert len({first, second, third, fourth, fifth}) == 5
    assert deploy.snapshot(source, target) == fifth
    assert sorted(path.name for path in target.iterdir()) == [
        "deploy.env",
        "monitor.env",
        "pressure.env",
        "vm.env",
    ]
    (source / "vm.env").unlink()
    (source / "monitor.env").unlink()
    deploy.snapshot(source, target)
    assert sorted(path.name for path in target.iterdir()) == ["deploy.env", "pressure.env"]


def test_snapshot_includes_each_runner_listener_file(tmp_path):
    source, target = tmp_path / "settings", tmp_path / "snapshot"
    source.mkdir()
    private(source / "deploy.env", "ENGSYS_DEPLOY_INTERVAL_MIN=5\n")
    first = deploy.snapshot(source, target)
    for name in ("runner-b.env", "runner-a1.env", "runner-.env", "runner-A.env", "runner-a"):
        private(source / name, "ENGSYS_RUNNER_NAME=pilot\n")
    second = deploy.snapshot(source, target)
    assert second != first
    assert sorted(path.name for path in target.iterdir()) == [
        "deploy.env",
        "runner-a1.env",
        "runner-b.env",
    ]
    private(source / "runner-b.env", "ENGSYS_RUNNER_NAME=other\n")
    assert deploy.snapshot(source, target) != second


def test_components_lists_fixed_files_then_sorted_listeners(tmp_path):
    assert deploy.components(tmp_path / "missing") == []
    for name in ("runner-z.env", "vm.env", "runner-a.env", "pressure.env", "notes.env"):
        (tmp_path / name).write_text("")
    long = "runner-" + "a" * 63 + ".env"
    (tmp_path / long).write_text("")
    (tmp_path / ("runner-" + "a" * 64 + ".env")).write_text("")
    assert deploy.components(tmp_path) == [
        "pressure.env",
        "vm.env",
        "runner-a.env",
        long,
        "runner-z.env",
    ]


def test_snapshot_requires_the_deploy_settings(tmp_path):
    with pytest.raises(deploy.EvidenceError):
        deploy.snapshot(tmp_path, tmp_path / "snapshot")


def test_git_environment_ignores_user_config_and_holds_no_token():
    environment = deploy.Git(CONFIG, Path("/var/lib/engsys-deploy/repository.git")).environment()
    assert environment["HOME"] == "/var/lib/engsys-deploy"
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert environment["PATH"] == "/usr/bin:/bin"
    assert set(environment) == {
        "PATH",
        "HOME",
        "LANG",
        "GIT_TERMINAL_PROMPT",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
    }


def test_fetch_creates_the_repository_then_fetches_both_branches(monkeypatch, tmp_path):
    calls = []

    environments = []

    def run(argv, **options):
        calls.append((argv, options["timeout"]))
        environments.append(options["env"])
        return SimpleNamespace(stdout=b"")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    repository = tmp_path / "repository.git"
    with pytest.raises(deploy.DeployError, match="No credential"):
        deploy.Git(CONFIG, repository).fetch()
    assert calls == [] and not repository.exists()
    git = deploy.Git(CONFIG, repository, credential=lambda: "ghs_token")
    git.fetch()
    assert calls[0] == (("git", f"--git-dir={repository}", "init", "--quiet", "--bare"), 60)
    attributes = repository / "info" / "attributes"
    assert attributes.read_text() == deploy.ATTRIBUTES
    assert deploy.ATTRIBUTES == (
        "* -export-subst -export-ignore -text -eol -ident -filter -working-tree-encoding\n"
    )
    assert calls[1] == (
        (
            "git",
            f"--git-dir={repository}",
            "fetch",
            "--quiet",
            "--no-tags",
            "--prune",
            "--",
            "https://github.com/example-org/engsys.git",
            "+refs/heads/prod:refs/deploy/target",
            "+refs/heads/main:refs/deploy/source",
        ),
        deploy.FETCH_TIMEOUT_SEC,
    )
    assert "GIT_CONFIG_COUNT" not in environments[0]
    fetching = environments[1]
    assert fetching == git.environment() | {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        # base64 of "x-access-token:ghs_token"
        "GIT_CONFIG_VALUE_0": "Authorization: Basic eC1hY2Nlc3MtdG9rZW46Z2hzX3Rva2Vu",
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_ALLOW_PROTOCOL": "https",
    }
    assert not any("ghs_token" in part for part in calls[1][0])
    calls.clear()
    git.fetch()
    assert [argv[2] for argv, _ in calls] == ["fetch"]


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def github(answers):
    requests = []

    def opener(request, timeout):
        requests.append((request, timeout))
        answer = answers[len(requests) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return Response(answer)

    return opener, requests


def test_app_token_asks_only_to_read_the_deployed_repository():
    opener, requests = github([b'{"id": 77}', b'{"token": "ghs_' + b"a" * 36 + b'"}'])
    signed = []

    def sign(key, data):
        signed.append((key, data))
        return b"signature"

    token = deploy.app_token(CONFIG, opener=opener, sign=sign, clock=lambda: 1000.4)
    assert token == "ghs_" + "a" * 36
    key, data = signed[0]
    assert key == Path("/etc/engsys/deploy/github-app.pem")
    header, body = data.decode().split(".")
    assert json.loads(deploy.base64.urlsafe_b64decode(header + "==")) == {
        "alg": "RS256",
        "typ": "JWT",
    }
    assert json.loads(deploy.base64.urlsafe_b64decode(body + "==")) == {
        "iat": 940,
        "exp": 1540,
        "iss": "12345",
    }
    first, second = (request for request, _ in requests)
    assert first.get_method() == "GET"
    assert first.full_url == "https://api.github.com/repos/example-org/engsys/installation"
    assert first.data is None
    assert first.get_header("Authorization") == f"Bearer {data.decode()}.c2lnbmF0dXJl"
    assert first.get_header("User-agent") == "engsys-deploy"
    assert first.get_header("X-github-api-version") == "2022-11-28"
    assert first.get_header("Content-type") is None
    assert second.get_method() == "POST"
    assert second.full_url == "https://api.github.com/app/installations/77/access_tokens"
    assert json.loads(second.data) == {
        "repositories": ["engsys"],
        "permissions": {"contents": "read"},
    }
    assert second.get_header("Content-type") == "application/json"
    assert [timeout for _, timeout in requests] == [30, 30]


def test_app_token_accepts_dotted_tokens():
    token = "ghs_12345_" + "a" * 30 + "." + "b-c" * 10
    opener, _ = github([b'{"id": 7}', json.dumps({"token": token}).encode()])
    assert deploy.app_token(CONFIG, opener=opener, sign=lambda key, data: b"s") == token


def test_the_api_opener_refuses_redirects():
    handlers = [
        handler
        for handler in deploy.open_api.__self__.handlers
        if isinstance(handler, deploy.urllib.request.HTTPRedirectHandler)
    ]
    assert [type(handler) for handler in handlers] == [deploy.NoRedirect]
    assert handlers[0].redirect_request("request", None, 302, "Found", {}, "http://x/") is None


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        (
            [deploy.urllib.error.HTTPError("u", 404, "no", None, None)],
            "GitHub returned 404 for GET /repos/example-org/engsys/installation",
        ),
        ([OSError("down")], "could not be reached for GET .*: down"),
        ([b"not json"], "could not be reached"),
        ([b"[]"], "unexpected answer for GET"),
        ([b'{"id": 7}', b'{"token": 5}'], "no usable installation token"),
        ([b'{"id": 7}', b'{"token": "short"}'], "no usable installation token"),
        ([b'{"id": 7}', b'{"token": "ghs_aaaaaaaaaaaaaaaaaaaa\\nX"}'], "no usable"),
        ([b"{}"], "no usable installation ID"),
        ([b'{"id": "7"}'], "no usable installation ID"),
        ([b'{"id": 0}'], "no usable installation ID"),
        ([b'{"id": true}'], "no usable installation ID"),
    ],
)
def test_app_token_reports_failures(answers, message):
    opener, _ = github(answers)
    with pytest.raises(deploy.DeployError, match=message):
        deploy.app_token(CONFIG, opener=opener, sign=lambda key, data: b"s")


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (SimpleNamespace(returncode=1, stdout=b"x"), "could not sign a token.$"),
        (SimpleNamespace(returncode=0, stdout=b""), "could not sign a token.$"),
        (OSError("missing"), "could not sign a token: missing"),
        (subprocess.TimeoutExpired("openssl", 30), "could not sign a token: "),
    ],
)
def test_sign_rs256_reports_failures(monkeypatch, result, message):
    def run(*args, **options):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(deploy.subprocess, "run", run)
    with pytest.raises(deploy.DeployError, match=message):
        deploy.sign_rs256(Path("/etc/k.pem"), b"data")


def test_sign_rs256_signs_with_openssl(monkeypatch):
    seen = []

    def run(argv, **options):
        seen.append((argv, options))
        return SimpleNamespace(returncode=0, stdout=b"sig")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    assert deploy.sign_rs256(Path("/etc/k.pem"), b"data") == b"sig"
    assert seen == [
        (
            ("/usr/bin/openssl", "dgst", "-sha256", "-sign", "/etc/k.pem"),
            {"input": b"data", "capture_output": True, "timeout": 30, "check": False},
        )
    ]


def test_sign_rs256_signs_with_a_real_key(tmp_path):
    key = tmp_path / "key.pem"
    made = subprocess.run(
        ("openssl", "genrsa", "-out", str(key), "2048"), capture_output=True, check=False
    )
    if made.returncode or not Path("/usr/bin/openssl").exists():
        pytest.skip("openssl is not available")
    assert len(deploy.sign_rs256(key, b"data")) == 256


def test_run_checks_and_captures_with_the_clean_environment(monkeypatch, tmp_path):
    seen = {}

    def run(argv, **options):
        seen.update(options)
        return SimpleNamespace(stdout=b" value \n")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    git = deploy.Git(CONFIG, tmp_path / "repository.git")
    assert git.text("rev-parse", "HEAD") == "value"
    assert seen["check"] is True
    assert seen["capture_output"] is True
    assert seen["env"] == git.environment()


def test_ancestor_raises_on_errors_other_than_not_an_ancestor(monkeypatch, tmp_path):
    def run(argv, **options):
        raise subprocess.CalledProcessError(128, argv)

    monkeypatch.setattr(deploy.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        deploy.Git(CONFIG, tmp_path).ancestor("a", "b")


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ("git", "-C", str(folder), *args),
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Example",
            "GIT_AUTHOR_EMAIL": "example@example.invalid",
            "GIT_COMMITTER_NAME": "Example",
            "GIT_COMMITTER_EMAIL": "example@example.invalid",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    ).stdout.strip()


def commit(folder: Path, name: str, text: str) -> str:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", name)
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    """A source branch with two commits, a deployment branch that merged the first, and a
    promotion merge of the second."""
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    first = commit(work, "install/a.py", "one\n")
    second = commit(work, "src/b.py", "two\n")
    git(work, "checkout", "-q", "-b", "prod", first)
    git(work, "merge", "-q", "--no-ff", "-m", "promote", second)
    merge = git(work, "rev-parse", "HEAD")
    git(work, "update-ref", "refs/deploy/source", second)
    return SimpleNamespace(
        work=work,
        first=first,
        second=second,
        merge=merge,
        git=deploy.Git(CONFIG, work / ".git"),
    )


def test_git_reads_commits_trees_parents_and_ancestry(history):
    tool = history.git
    assert tool.commit("refs/deploy/source") == history.second
    assert tool.parents(history.merge) == [history.first, history.second]
    assert tool.tree(history.merge) == tool.tree(history.second)
    assert tool.ancestor(history.first, history.second) is True
    assert tool.ancestor(history.second, history.first) is False


def test_check_accepts_a_promotion_merge_and_a_source_commit(history):
    assert deploy.check(history.git, history.merge, history.first) == history.second
    assert deploy.check(history.git, history.second, history.first) == history.second
    assert deploy.check(history.git, history.first, None) == history.first


def test_check_refuses_a_rollback(history):
    with pytest.raises(deploy.DeployError, match="does not descend from the deployed"):
        deploy.check(history.git, history.first, history.merge)


def test_check_refuses_a_merge_that_moves_the_source_backwards(history):
    # GitHub would refuse nothing here: a merge commit with the older source's tree.
    tree = git(history.work, "rev-parse", f"{history.first}^{{tree}}")
    older = git(
        history.work, "commit-tree", tree, "-p", history.merge, "-p", history.first, "-m", "older"
    )
    assert history.git.ancestor(history.merge, older)
    with pytest.raises(deploy.DeployError, match="does not descend from the deployed source"):
        deploy.check(history.git, older, history.merge)


def test_check_accepts_a_source_that_moves_forward(history):
    git(history.work, "checkout", "-q", "main")
    third = commit(history.work, "src/c.py", "three\n")
    git(history.work, "update-ref", "refs/deploy/source", third)
    git(history.work, "checkout", "-q", "prod")
    git(history.work, "merge", "-q", "--no-ff", "-m", "promote third", third)
    merge = git(history.work, "rev-parse", "HEAD")
    assert deploy.check(history.git, merge, history.merge) == third


def test_check_refuses_changes_made_on_the_deployment_branch(history):
    git(history.work, "checkout", "-q", "prod")
    git(history.work, "merge", "-q", "--no-ff", "-m", "again", history.second)
    extra = commit(history.work, "install/extra.py", "x\n")
    git(history.work, "checkout", "-q", "-b", "side", history.second)
    side = commit(history.work, "src/c.py", "three\n")
    git(history.work, "update-ref", "refs/deploy/source", side)
    git(history.work, "checkout", "-q", "prod")
    git(history.work, "merge", "-q", "--no-ff", "-m", "promote side", side)
    merge = git(history.work, "rev-parse", "HEAD")
    with pytest.raises(deploy.DeployError, match="changes files outside"):
        deploy.check(history.git, merge, extra)


def test_check_refuses_a_single_parent_commit_off_the_source_branch(history):
    git(history.work, "checkout", "-q", "prod")
    extra = commit(history.work, "install/extra.py", "x\n")
    with pytest.raises(deploy.DeployError, match="neither a source commit"):
        deploy.check(history.git, extra, history.merge)


def test_check_refuses_a_merged_commit_missing_from_the_source_branch(history):
    git(history.work, "checkout", "-q", "-b", "other", history.second)
    other = commit(history.work, "src/d.py", "four\n")
    git(history.work, "checkout", "-q", "prod")
    git(history.work, "merge", "-q", "--no-ff", "-m", "promote other", other)
    merge = git(history.work, "rev-parse", "HEAD")
    with pytest.raises(deploy.DeployError, match="is not on the source branch"):
        deploy.check(history.git, merge, history.merge)


def test_stage_unpacks_install_and_src_once(history, tmp_path):
    commit(history.work, "docs/readme.md", "docs\n")
    head = git(history.work, "rev-parse", "HEAD")
    releases = tmp_path / "releases"
    (releases / f".{head}.partial").mkdir(parents=True)
    release = deploy.stage(history.git, head, releases)
    assert release == releases / head
    assert (release / "install" / "a.py").read_text() == "one\n"
    assert (release / "src" / "b.py").read_text() == "two\n"
    assert not (release / "docs").exists()
    assert releases.stat().st_mode & 0o777 == 0o700
    assert sorted(path.name for path in releases.iterdir()) == [head]
    (release / "install" / "a.py").write_text("kept\n")
    assert deploy.stage(history.git, head, releases) == release
    assert (release / "install" / "a.py").read_text() == "kept\n"


def test_stage_ignores_archive_attributes_in_the_tree(history, tmp_path):
    commit(
        history.work,
        ".gitattributes",
        "install/* export-subst\nsrc/* export-ignore\ninstall/c.py text eol=crlf\n",
    )
    commit(history.work, "install/c.py", "line\n")
    commit(history.work, "install/a.py", "$Format:%H$\n")
    head = git(history.work, "rev-parse", "HEAD")
    changed = deploy.stage(history.git, head, tmp_path / "changed")
    assert (changed / "install" / "a.py").read_text() == f"{head}\n"
    assert not (changed / "src" / "b.py").exists()
    info = history.work / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text(deploy.ATTRIBUTES)
    exact = deploy.stage(history.git, head, tmp_path / "exact")
    assert (exact / "install" / "a.py").read_text() == "$Format:%H$\n"
    assert (exact / "src" / "b.py").read_text() == "two\n"
    assert (exact / "install" / "c.py").read_bytes() == b"line\n"
    assert (changed / "install" / "c.py").read_bytes() == b"line\r\n"


def test_stage_refuses_unsafe_archive_members(monkeypatch, tmp_path):
    import io

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("../escape")
        archive.addfile(info, io.BytesIO(b""))
    tool = SimpleNamespace(archive=lambda commit: buffer.getvalue())
    with pytest.raises(tarfile.TarError):
        deploy.stage(tool, EXAMPLE, tmp_path / "releases")
    assert not (tmp_path / "escape").exists()


def test_prune_keeps_the_newest_releases_and_the_one_in_use(tmp_path):
    names = [f"{index:040x}" for index in range(5)]
    for age, name in enumerate(names):
        (tmp_path / name).mkdir()
        os.utime(tmp_path / name, (1000 + age, 1000 + age))
    (tmp_path / "notes").mkdir()
    deploy.prune(tmp_path, names[0], count=2)
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        [names[0], names[3], names[4], "notes"]
    )


def test_apply_runs_the_release_installer_with_a_clean_environment(monkeypatch, tmp_path):
    seen = {}

    def run(argv, **options):
        seen["argv"], seen["options"] = argv, options

    monkeypatch.setattr(deploy.subprocess, "run", run)
    deploy.apply(tmp_path, Path("/etc/engsys/deploy"))
    assert seen["argv"] == (
        "/usr/bin/python3",
        "-B",
        "-s",
        "-m",
        "install.deploy_apply",
        "--settings-dir",
        "/etc/engsys/deploy",
    )
    assert seen["options"]["check"] is True
    assert seen["options"]["cwd"] == tmp_path
    assert seen["options"]["env"]["PYTHONPATH"] == f"{tmp_path / 'src'}:{tmp_path}"
    assert set(seen["options"]["env"]) == {"PATH", "PYTHONPATH", "LANG"}


def test_metrics_report_counts_the_last_outcome_and_holds():
    state = deploy.State(EXAMPLE, "d", "b" * 40, "d", 1700.4, {"deployed": 3, "failed": 1})
    text = deploy.metrics(state, "failed", 1800.6)
    assert 'engsys_deploy_runs_total{outcome="deployed"} 3\n' in text
    assert 'engsys_deploy_runs_total{outcome="error"} 0\n' in text
    assert 'engsys_deploy_outcome{outcome="failed"} 1\n' in text
    assert 'engsys_deploy_outcome{outcome="deployed"} 0\n' in text
    assert "engsys_deploy_held 1\n" in text
    assert "engsys_deploy_generated_timestamp_seconds 1801\n" in text
    assert "engsys_deploy_last_success_timestamp_seconds 1700\n" in text
    fresh = deploy.metrics(deploy.State(), "error", 5)
    assert "engsys_deploy_held 0\n" in fresh
    assert "last_success" not in fresh


def test_locked_admits_one_holder(tmp_path):
    lock = tmp_path / "lock"
    with deploy.locked(lock) as first:
        assert first is True
        with deploy.locked(lock) as second:
            assert second is False
    with deploy.locked(lock) as again:
        assert again is True


class FakeGit:
    def __init__(self, candidate=EXAMPLE, fail=None):
        self.candidate = candidate
        self.fail = fail

    def fetch(self):
        if self.fail:
            raise self.fail

    def commit(self, ref):
        assert ref == "refs/deploy/target"
        return self.candidate


def run_deploy(state, *, git=None, check=None, stage=None, apply=None, monkeypatch=None):
    if check is not None:
        monkeypatch.setattr(deploy, "check", check)
    applied = []
    outcome = deploy.deploy(
        CONFIG,
        git or FakeGit(),
        state,
        "digest",
        stage_release=stage or (lambda commit: Path("/releases") / commit),
        apply_release=apply or applied.append,
        now=lambda: 99.0,
    )
    return outcome, applied


def test_deploy_reports_a_fetch_error_without_holding(capsys):
    state = deploy.State()
    outcome, applied = run_deploy(state, git=FakeGit(fail=subprocess.CalledProcessError(1, "git")))
    assert (outcome, applied, state) == ("error", [], deploy.State())
    assert "Could not fetch prod" in capsys.readouterr().err


def test_deploy_skips_a_current_or_held_release(monkeypatch):
    current = deploy.State(EXAMPLE, "digest")
    assert run_deploy(current) == ("current", [])
    held = deploy.State("b" * 40, "digest", EXAMPLE, "digest")
    assert run_deploy(held) == ("held", [])


def test_deploy_applies_the_same_commit_again_after_a_settings_change(monkeypatch):
    state = deploy.State(EXAMPLE, "old")
    monkeypatch.setattr(deploy, "check", lambda git, candidate, deployed: candidate)
    outcome, applied = run_deploy(state, monkeypatch=monkeypatch)
    assert outcome == "deployed" and applied == [Path("/releases") / EXAMPLE]
    assert state.settings == "digest"


def test_deploy_retries_a_held_commit_after_a_settings_change(monkeypatch):
    state = deploy.State(None, None, EXAMPLE, "old")
    monkeypatch.setattr(deploy, "check", lambda git, candidate, deployed: candidate)
    assert run_deploy(state, monkeypatch=monkeypatch)[0] == "deployed"
    assert (state.held, state.held_settings) == (None, None)


def test_deploy_holds_a_release_that_fails_its_checks(monkeypatch, capsys):
    def refuse(git, candidate, deployed):
        raise deploy.DeployError("not a fast-forward")

    state = deploy.State("b" * 40, "digest")
    outcome, applied = run_deploy(state, check=refuse, monkeypatch=monkeypatch)
    assert (outcome, applied) == ("failed", [])
    assert (state.deployed, state.held, state.held_settings) == ("b" * 40, EXAMPLE, "digest")
    assert "Holding aaaaaaaaaaaa: not a fast-forward" in capsys.readouterr().err


def test_deploy_retries_a_staging_error_next_time(monkeypatch, capsys):
    def stage(commit):
        raise OSError("disk full")

    state = deploy.State()
    monkeypatch.setattr(deploy, "check", lambda git, candidate, deployed: candidate)
    outcome, applied = run_deploy(state, stage=stage, monkeypatch=monkeypatch)
    assert (outcome, applied, state.held) == ("error", [], None)
    assert "Could not stage aaaaaaaaaaaa: disk full" in capsys.readouterr().err


def test_deploy_holds_a_release_whose_apply_fails(monkeypatch, capsys):
    def apply(release):
        raise subprocess.CalledProcessError(1, "apply")

    state = deploy.State("b" * 40, "digest")
    monkeypatch.setattr(deploy, "check", lambda git, candidate, deployed: "c" * 40)
    outcome, _ = run_deploy(state, apply=apply, monkeypatch=monkeypatch)
    assert outcome == "failed"
    assert (state.deployed, state.held) == ("b" * 40, EXAMPLE)
    assert state.settings is None
    assert "its apply failed" in capsys.readouterr().err


def test_deploy_records_a_successful_release(monkeypatch, capsys):
    state = deploy.State("b" * 40, "digest", "d" * 40, "digest")
    monkeypatch.setattr(deploy, "check", lambda git, candidate, deployed: "c" * 40)
    outcome, applied = run_deploy(state, monkeypatch=monkeypatch)
    assert outcome == "deployed"
    assert state == deploy.State(EXAMPLE, "digest", None, None, 99.0, {})
    output = capsys.readouterr().out
    assert "Deploying aaaaaaaaaaaa (source cccccccccccc)." in output
    assert "Deployed aaaaaaaaaaaa." in output


@pytest.fixture
def paths(monkeypatch, tmp_path):
    settings = tmp_path / "settings"
    settings.mkdir()
    private(
        settings / "deploy.env",
        "\n".join(f"{key}={value}" for key, value in VALUES.items())
        + f"\nENGSYS_METRICS_TEXTFILE_DIR={tmp_path / 'textfile'}\n",
    )
    (tmp_path / "textfile").mkdir()
    key = settings / "github-app.pem"
    private(key, "key")
    settings.chmod(0o700)
    private(
        settings / "deploy.env",
        "\n".join(
            f"{k}={v}" for k, v in (VALUES | {"ENGSYS_DEPLOY_APP_KEY_FILE": str(key)}).items()
        )
        + f"\nENGSYS_METRICS_TEXTFILE_DIR={tmp_path / 'textfile'}\n",
    )
    monkeypatch.setattr(deploy, "OWNER", os.geteuid())
    state = tmp_path / "state"
    for name, value in {
        "SETTINGS_DIR": settings,
        "SETTINGS": settings / "deploy.env",
        "STATE_DIR": state,
        "STATE": state / "state.json",
        "LOCK": state / "lock",
        "RELEASES": state / "releases",
        "SNAPSHOT": state / "settings",
        "KEY_ROOT": str(tmp_path),
        "RETRY": state / "retry",
    }.items():
        monkeypatch.setattr(deploy, name, value)
    return SimpleNamespace(root=tmp_path, settings=settings, state=state)


def test_run_saves_counts_prunes_and_writes_metrics(monkeypatch, paths):
    seen = {}

    def fake(config, git, state, digest, **options):
        seen["git"], seen["held"] = git, state.held
        state.deployed = EXAMPLE
        return "deployed"

    pruned = []
    monkeypatch.setattr(deploy, "deploy", fake)
    monkeypatch.setattr(deploy, "prune", lambda releases, keep: pruned.append(keep))
    paths.state.mkdir()
    deploy.save_state(paths.state / "state.json", deploy.State(None, None, "b" * 40, "x"))
    (paths.state / "releases").mkdir()
    deploy.write_atomic(paths.state / "retry", "", 0o600)
    assert deploy.run(now=lambda: 50.0) == 0
    assert not (paths.state / "retry").exists()
    assert seen["held"] is None
    assert isinstance(seen["git"], deploy.Git)
    saved = deploy.load_state(paths.state / "state.json")
    assert saved.counts == {"deployed": 1} and saved.deployed == EXAMPLE
    assert pruned == [EXAMPLE]
    text = (paths.root / "textfile" / deploy.METRICS).read_text()
    assert 'engsys_deploy_outcome{outcome="deployed"} 1' in text


@pytest.mark.parametrize("outcome", ["failed", "error"])
def test_run_fails_on_a_failed_or_errored_pass(monkeypatch, paths, outcome):
    monkeypatch.setattr(deploy, "deploy", lambda *args, **options: outcome)
    assert deploy.run() == 1
    assert deploy.load_state(paths.state / "state.json").counts == {outcome: 1}


def test_run_keeps_a_hold_without_retry_and_skips_metrics_without_an_exporter(monkeypatch, paths):
    key = paths.settings / "github-app.pem"
    values = VALUES | {"ENGSYS_DEPLOY_APP_KEY_FILE": str(key)}
    private(paths.settings / "deploy.env", "\n".join(f"{k}={v}" for k, v in values.items()))
    seen = {}

    def fake(config, git, state, digest, **options):
        seen["held"] = state.held
        return "held"

    monkeypatch.setattr(deploy, "deploy", fake)
    paths.state.mkdir()
    deploy.save_state(paths.state / "state.json", deploy.State(None, None, "b" * 40, "x"))
    assert deploy.run() == 0
    assert seen["held"] == "b" * 40
    assert not (paths.root / "textfile" / deploy.METRICS).exists()


def test_run_wires_the_real_stage_and_apply(monkeypatch, paths):
    seen = {}

    def fake(config, git, state, digest, *, stage_release, apply_release, now):
        seen["apply"] = apply_release
        monkeypatch.setattr(deploy, "stage", lambda tool, commit: (tool, commit))
        seen["stage"] = stage_release(EXAMPLE)
        return "current"

    monkeypatch.setattr(deploy, "deploy", fake)
    applied = []
    monkeypatch.setattr(
        deploy, "apply", lambda release, settings: applied.append((release, settings))
    )
    assert deploy.run() == 0
    seen["apply"](Path("/releases/x"))
    assert applied == [(Path("/releases/x"), paths.state / "settings")]
    deploy.save_state(paths.state / "state.json", deploy.State("a" * 40, "digest"))
    state = deploy.load_state(paths.state / "state.json")
    monkeypatch.setattr(
        deploy,
        "stage",
        lambda git, commit: (git, commit, deploy.load_state(paths.state / "state.json").settings),
    )
    assert deploy.staging(state, "git", EXAMPLE) == ("git", EXAMPLE, None)
    assert state.settings is None
    assert (paths.state / "settings" / "deploy.env").is_file()
    assert seen["stage"][1] == EXAMPLE and isinstance(seen["stage"][0], deploy.Git)
    monkeypatch.setattr(deploy, "app_token", lambda config: f"token-{config.app_id}")
    assert seen["stage"][0].credential() == "token-12345"


def test_run_steps_aside_for_a_running_deploy(monkeypatch, paths, capsys):
    paths.state.mkdir()
    monkeypatch.setattr(deploy, "deploy", lambda *args, **options: pytest.fail("ran"))
    with deploy.locked(paths.state / "lock"):
        assert deploy.run() == 0
    assert "Another deploy is running." in capsys.readouterr().out


def test_check_private_requires_a_root_only_key_and_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(deploy, "OWNER", os.geteuid())
    folder = tmp_path / "deploy"
    folder.mkdir(mode=0o700)
    key = folder / "key"
    private(key, "key")
    deploy.check_private(key)
    for mode in (0o640, 0o604):
        key.chmod(mode)
        with pytest.raises(deploy.DeployError, match="mode 0600"):
            deploy.check_private(key)
    key.chmod(0o600)
    for mode in (0o770, 0o702):
        folder.chmod(mode)
        with pytest.raises(deploy.DeployError, match="only root can change"):
            deploy.check_private(key)
    folder.chmod(0o700)
    monkeypatch.setattr(deploy, "OWNER", os.geteuid() + 1)
    with pytest.raises(deploy.DeployError):
        deploy.check_private(key)
    monkeypatch.setattr(deploy, "OWNER", os.geteuid())
    (folder / "real").write_text("key")
    (folder / "real").chmod(0o600)
    key.unlink()
    key.symlink_to(folder / "real")
    with pytest.raises(deploy.DeployError):
        deploy.check_private(key)
    link = tmp_path / "linked"
    link.symlink_to(folder)
    with pytest.raises(deploy.DeployError):
        deploy.check_private(link / "real")


def test_check_private_refuses_a_writable_folder_higher_up(monkeypatch, tmp_path):
    monkeypatch.setattr(deploy, "OWNER", os.geteuid())
    outer = tmp_path / "outer"
    folder = outer / "deploy"
    folder.mkdir(parents=True, mode=0o700)
    key = folder / "key"
    private(key, "key")
    outer.chmod(0o700)
    deploy.check_private(key)
    outer.chmod(0o777)
    with pytest.raises(deploy.DeployError, match="under folders only root can change"):
        deploy.check_private(key)
    outer.chmod(0o700)


def test_check_private_accepts_a_sticky_shared_folder_above(monkeypatch, tmp_path):
    monkeypatch.setattr(deploy, "OWNER", os.geteuid())
    shared = tmp_path / "shared"
    folder = shared / "deploy"
    folder.mkdir(parents=True, mode=0o700)
    key = folder / "key"
    private(key, "key")
    shared.chmod(0o1777)
    deploy.check_private(key)
    shared.chmod(0o700)


def test_run_counts_an_unusable_key_as_an_error_and_writes_metrics(monkeypatch, paths, capsys):
    (paths.settings / "github-app.pem").chmod(0o644)
    monkeypatch.setattr(deploy, "deploy", lambda *args, **options: pytest.fail("ran"))
    assert deploy.run() == 1
    assert deploy.load_state(paths.state / "state.json").counts == {"error": 1}
    text = (paths.root / "textfile" / deploy.METRICS).read_text()
    assert 'engsys_deploy_outcome{outcome="error"} 1' in text
    assert "Cannot use the App key" in capsys.readouterr().err


def test_run_reads_its_settings_from_the_snapshot(monkeypatch, paths):
    read = []
    original = deploy.read_env
    monkeypatch.setattr(deploy, "read_env", lambda path: read.append(path) or original(path))
    monkeypatch.setattr(deploy, "deploy", lambda *args, **options: "current")
    deploy.run()
    assert paths.state / "settings" / "deploy.env" in read
    assert paths.settings / "deploy.env" in read
    assert read.index(paths.settings / "deploy.env") < read.index(
        paths.state / "settings" / "deploy.env"
    )


def test_main_requires_root(monkeypatch, capsys):
    monkeypatch.setattr(deploy.os, "geteuid", lambda: 1000)
    assert deploy.main([]) == 1
    assert "as root" in capsys.readouterr().err


def test_main_retries_through_the_service_and_reports_errors(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(deploy.os, "geteuid", lambda: 0)
    monkeypatch.setattr(deploy, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(deploy, "RETRY", tmp_path / "state" / "retry")
    retry = tmp_path / "state" / "retry"
    started = []
    takes = {"at": 2}

    def start(argv, check):
        started.append((argv, check))
        assert retry.stat().st_mode & 0o777 == 0o600
        if len(started) == takes["at"]:
            retry.unlink()
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(deploy.subprocess, "run", start)
    ran = []
    monkeypatch.setattr(deploy, "run", lambda: ran.append(True) or 0)
    assert deploy.main(["--retry"]) == 3
    assert started == [(("systemctl", "start", "engsys-deploy.service"), False)] * 2
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700
    started.clear()
    takes["at"] = 0
    assert deploy.main(["--retry"]) == 1
    assert len(started) == 3
    assert "did not take the retry request" in capsys.readouterr().err
    assert ran == []
    assert deploy.main([]) == 0
    assert ran == [True]

    def fail():
        raise deploy.DeployError("bad settings")

    monkeypatch.setattr(deploy, "run", fail)
    assert deploy.main([]) == 1
    assert "Deploy stopped: bad settings" in capsys.readouterr().err
