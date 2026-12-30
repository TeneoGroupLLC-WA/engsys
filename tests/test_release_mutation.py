from pathlib import Path
from shutil import copyfile

import pytest

from engsys import cli, release_mutation
from engsys.evidence import EvidenceError
from engsys.mutation import make_plan
from engsys.workspace import git

REPO = "example-org/example"
RELEASED = "c" * 40
PROD = "d" * 40
TOOLCHAIN = "python 3.13, engine 1.0"
SAMPLE = "src/engsys/sample.py"
FIRST = b"def alpha(x):\n    return x + 5\n\n\ndef beta(x):\n    return x - 2\n"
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


def report(revision, findings, **changes):
    return {
        "schema": "engsys-mutation/1",
        "scope": "full",
        "revision": revision,
        "toolchain": TOOLCHAIN,
        "findings": findings,
    } | changes


def a_run(**changes):
    return {
        "id": 41,
        "head_sha": RELEASED,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "path": ".github/workflows/ci.yml",
        "created_at": "2026-12-20T10:00:00Z",
    } | changes


def artifact(name, expired=False):
    return {"name": name, "expired": expired}


def github(runs=None, artifacts=None, parents=None, calls=None):
    runs = [a_run()] if runs is None else runs
    artifacts = {41: [artifact("mutation-report-1")]} if artifacts is None else artifacts
    parents = [{"sha": PROD}, {"sha": RELEASED}] if parents is None else parents

    def fetch(path, query):
        if calls is not None:
            calls.append((path, dict(query)))
        if path == f"/repos/{REPO}/commits/prod":
            return {"parents": parents}
        if path == f"/repos/{REPO}/actions/workflows/ci.yml/runs":
            assert query == {
                "event": "workflow_dispatch",
                "branch": "main",
                "head_sha": RELEASED,
                "per_page": "100",
                "page": query["page"],
            }
            return {"workflow_runs": runs if query["page"] == "1" else []}
        if path.startswith(f"/repos/{REPO}/actions/runs/"):
            run_id = int(path.split("/")[-2])
            return {"artifacts": artifacts.get(run_id, []) if query["page"] == "1" else []}
        raise AssertionError(path)

    return fetch


def test_the_last_release_is_the_merged_parent_of_prod():
    assert release_mutation.released_commit(github(), REPO, "prod") == RELEASED


@pytest.mark.parametrize(
    "parents",
    [[{"sha": RELEASED}], [], [{"sha": PROD}, {"sha": "main"}], [{"sha": PROD}, None]],
)
def test_a_prod_tip_that_is_not_a_release_merge_fails(parents):
    with pytest.raises(EvidenceError):
        release_mutation.released_commit(github(parents=parents), REPO, "prod")


def test_the_baseline_is_the_newest_report_of_the_releases_manual_run():
    runs = [
        a_run(id=41),
        a_run(id=43, created_at="2026-12-21T10:00:00Z"),
        a_run(id=45, created_at="2026-12-22T10:00:00Z"),
    ]
    artifacts = {
        41: [artifact("mutation-report-1")],
        43: [artifact("mutation-report-1"), artifact("mutation-report-3"), artifact("other")],
        45: [artifact("mutation-report-2", expired=True), artifact("mutation-report-x")],
    }
    found = release_mutation.baseline(github(runs, artifacts), REPO, "main", "prod")
    assert found == release_mutation.Baseline(RELEASED, 43, "mutation-report-3")


@pytest.mark.parametrize(
    "run",
    [
        a_run(head_sha="e" * 40),
        a_run(event="push"),
        a_run(head_branch="feature"),
        a_run(path=".github/workflows/other.yml"),
        a_run(id="41"),
        a_run(id=True),
    ],
)
def test_only_the_releases_manual_run_of_ci_counts(run):
    with pytest.raises(EvidenceError, match="No full mutation report exists for the last release"):
        release_mutation.baseline(
            github([run], {41: [artifact("mutation-report-1")]}), REPO, "main", "prod"
        )


def test_a_ref_suffix_on_the_path_counts():
    run = a_run(path=".github/workflows/ci.yml@refs/heads/main")
    assert release_mutation.baseline(github([run]), REPO, "main", "prod").run_id == 41


def test_without_a_report_the_release_fails():
    with pytest.raises(EvidenceError, match=f"last release, {RELEASED[:12]}"):
        release_mutation.baseline(github(artifacts={}), REPO, "main", "prod")


@pytest.mark.parametrize("reply", [[], {"workflow_runs": "x"}, {"workflow_runs": [1]}])
def test_unexpected_replies_fail(reply):
    def fetch(path, query):
        return {"parents": [{"sha": PROD}, {"sha": RELEASED}]} if "/commits/" in path else reply

    with pytest.raises(EvidenceError, match="unexpected"):
        release_mutation.baseline(fetch, REPO, "main", "prod")


def test_lists_are_read_page_by_page():
    pages = []
    first = [a_run(id=n, created_at="2026-12-01") for n in range(100, 200)]

    def fetch(path, query):
        pages.append(query.get("page"))
        if "/commits/" in path:
            return {"parents": [{"sha": PROD}, {"sha": RELEASED}]}
        if path.endswith("/runs"):
            return {"workflow_runs": first if query["page"] == "1" else [a_run(id=7)]}
        return {"artifacts": [artifact("mutation-report-1")] if "/7/" in path else []}

    assert release_mutation.baseline(fetch, REPO, "main", "prod").run_id == 7
    assert pages.count("2") == 1


def test_the_token_reads_github(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b'{"ok": true}'

    def urlopen(request, timeout):
        seen.update(url=request.full_url, auth=request.get_header("Authorization"), timeout=timeout)
        return Response()

    monkeypatch.setattr(release_mutation.urllib.request, "urlopen", urlopen)
    assert release_mutation.github("t")("/x", {"a": "b c"}) == {"ok": True}
    assert seen == {"url": f"{release_mutation.API}/x?a=b+c", "auth": "Bearer t", "timeout": 30}
    release_mutation.github("t")("/y", {})
    assert seen["url"] == f"{release_mutation.API}/y"


def test_unchanged_units():
    assert release_mutation.unchanged_units(FIRST, FIRST) is None
    assert release_mutation.unchanged_units(FIRST, SECOND) == {("", "beta")}
    method = b"class C:\n    def m(self):\n        return 1\n\n    def n(self):\n        return 2\n"
    changed = method.replace(b"return 2", b"return 3")
    assert release_mutation.unchanged_units(method, changed) == {("C", "m")}
    # A change outside the functions, to an exemption, or to unparsable code leaves none.
    assert release_mutation.unchanged_units(FIRST, b"LIMIT = 1\n" + FIRST) == set()
    assert release_mutation.unchanged_units(FIRST, FIRST + b"# pragma: no mutate\n") == set()
    assert release_mutation.unchanged_units(FIRST, b"def (") == set()


def in_units(path, mutant, units):
    """This file's fake naming: a mutant is module.function.number."""
    return ("", mutant.split(".")[-2]) in units


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "repository"
    (root / "src/engsys").mkdir(parents=True)
    git(root, "init", "-q")
    (root / SAMPLE).write_bytes(FIRST)
    (root / "src/engsys/same.py").write_bytes(FIRST)
    released = commit(root)
    (root / SAMPLE).write_bytes(SECOND)
    (root / "src/engsys/new.py").write_bytes(FIRST)
    head = commit(root)
    return root, released, head


CATALOG = {
    SAMPLE: (
        "engsys.sample.alpha.1",
        "engsys.sample.beta.1",
        "engsys.sample.beta.2",
        "engsys.sample.beta.3",
    ),
    "src/engsys/same.py": ("engsys.same.alpha.1", "engsys.same.beta.1"),
    "src/engsys/new.py": ("engsys.new.alpha.1",),
}


def test_a_killed_mutant_in_unchanged_code_must_not_live(history):
    root, released, head = history
    current = report(
        head,
        {
            "engsys.sample.alpha.1": "survived",  # alpha changed
            "engsys.sample.beta.1": "survived",  # regression
            "engsys.sample.beta.2": "no_tests",  # regression
            "engsys.sample.beta.3": "timeout",  # not a weaker test
            "engsys.same.alpha.1": "survived",  # lived at the release too
            "engsys.same.beta.1": "survived",  # regression, file unchanged
            "engsys.new.alpha.1": "survived",  # new file
        },
    )
    previous = report(released, {"engsys.same.alpha.1": "survived"})
    assert release_mutation.regressions(root, CATALOG, current, previous, released, in_units) == [
        "engsys.same.beta.1",
        "engsys.sample.beta.1",
        "engsys.sample.beta.2",
    ]
    assert (
        release_mutation.regressions(root, CATALOG, report(head, {}), previous, released, in_units)
        == []
    )


@pytest.mark.parametrize(
    ("current", "previous", "message"),
    [
        ({"scope": "functions"}, {}, "current report is not a full"),
        ({}, {"scope": "files"}, "last release's report is not a full"),
        ({"schema": "x"}, {}, "current report is not"),
        ({"findings": []}, {}, "current report is not"),
        ({"findings": {"a": 1}}, {}, "current report is not"),
        ({"toolchain": None}, {}, "current report is not"),
        ({}, {"revision": "e" * 40}, "another commit"),
        ({}, {"revision": "short"}, "not a full"),
        ({}, {"toolchain": "python 3.13, engine 1.1"}, "cannot be compared"),
    ],
)
def test_reports_that_cannot_be_compared_fail(history, current, previous, message):
    root, released, head = history
    with pytest.raises(EvidenceError, match=message):
        release_mutation.regressions(
            root, CATALOG, report(head, {}) | current, report(released, {}) | previous, released
        )


def test_a_planned_file_missing_from_the_commit_fails(history):
    root, released, head = history
    git(root, "rm", "-q", "src/engsys/same.py")
    later = commit(root)
    catalog = {"src/engsys/same.py": ("engsys.same.alpha.1",)}
    with pytest.raises(EvidenceError, match="in the plan but not in"):
        release_mutation.regressions(
            root, catalog, report(later, {}), report(released, {}), released
        )


def plan_file(tmp_path, revision, catalog, scope="full"):
    from engsys import mutation
    from engsys.evidence import Identity

    plan = mutation.Plan(
        Identity("local", "1", revision, "default"),
        scope,
        None if scope == "full" else "e" * 40,
        revision,
        TOOLCHAIN,
        {path: tuple(sorted(names)) for path, names in catalog.items()},
        (tuple(name for names in catalog.values() for name in names),),
    )
    path = tmp_path / "plan.json"
    cli.write_json(path, mutation.plan_data(plan))
    return path


def test_the_regression_command_lists_what_lives(history, tmp_path, monkeypatch, capsys):
    root, released, head = history
    monkeypatch.chdir(root)
    plan = plan_file(tmp_path, head, CATALOG)
    current, previous = tmp_path / "current.json", tmp_path / "previous.json"
    cli.write_json(current, report(head, {"engsys.same.beta.1": "survived"}))
    cli.write_json(previous, report(released, {}))
    args = ["mutation-regression", "--plan", str(plan), "--report", str(current)]
    args += ["--baseline", str(previous), "--released", released]
    assert cli.main(args) == 1
    err = capsys.readouterr().err
    assert f"1 mutants in code unchanged since the last release, {released[:12]}" in err
    assert "  engsys.same.beta.1" in err
    cli.write_json(current, report(head, {}))
    assert cli.main(args) == 0
    assert f"none since the last release, {released[:12]}" in capsys.readouterr().out


def test_the_baseline_command_writes_the_outputs(monkeypatch, capsys):
    tokens = []
    monkeypatch.setattr(release_mutation, "github", lambda token: tokens.append(token) or github())
    env = {"GITHUB_REPOSITORY": REPO, "ENGSYS_DEFAULT_BRANCH": "main", "GITHUB_TOKEN": "t"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["mutation-baseline", "--deployment-branch", "prod"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"released={RELEASED}",
        "run-id=41",
        "artifact=mutation-report-1",
    ]
    assert tokens == ["t"]


@pytest.mark.parametrize("missing", ["GITHUB_REPOSITORY", "ENGSYS_DEFAULT_BRANCH", "GITHUB_TOKEN"])
def test_the_baseline_command_needs_its_settings(monkeypatch, capsys, missing):
    for key in ("GITHUB_REPOSITORY", "ENGSYS_DEFAULT_BRANCH", "GITHUB_TOKEN"):
        monkeypatch.setenv(key, "x")
    monkeypatch.delenv(missing)
    assert cli.main(["mutation-baseline", "--deployment-branch", "prod"]) == 2
    assert "are required" in capsys.readouterr().err


def test_an_unreadable_answer_fails_the_baseline_command(monkeypatch, capsys):
    def broken(path, query):
        raise ValueError("not JSON")

    monkeypatch.setattr(release_mutation, "github", lambda token: broken)
    for key in ("GITHUB_REPOSITORY", "ENGSYS_DEFAULT_BRANCH", "GITHUB_TOKEN"):
        monkeypatch.setenv(key, "x")
    assert cli.main(["mutation-baseline", "--deployment-branch", "prod"]) == 2
    assert "unreadable answer" in capsys.readouterr().err


def test_the_regression_command_needs_the_report_of_its_plan(
    history, tmp_path, monkeypatch, capsys
):
    root, released, head = history
    monkeypatch.chdir(root)
    current, previous = tmp_path / "current.json", tmp_path / "previous.json"
    cli.write_json(current, report(head, {}))
    cli.write_json(previous, report(released, {}))
    for plan in (
        plan_file(tmp_path, released, CATALOG),
        plan_file(tmp_path, head, CATALOG, "functions"),
    ):
        args = ["mutation-regression", "--plan", str(plan), "--report", str(current)]
        args += ["--baseline", str(previous), "--released", released]
        assert cli.main(args) == 2
        assert "not the same full run" in capsys.readouterr().err


HEADERS = {
    "Accept": "application/vnd.github+json",
    "Authorization": "Bearer t",
    "X-github-api-version": "2022-11-28",
}


def test_the_token_sends_githubs_headers(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b"{}"

    def urlopen(request, timeout):
        seen.update(request.header_items())
        return Response()

    monkeypatch.setattr(release_mutation.urllib.request, "urlopen", urlopen)
    release_mutation.github("t")("/x", {})
    assert seen == HEADERS


@pytest.mark.parametrize(
    "reply", [None, {"parents": [{"sha": PROD}, "x"]}, {"parents": [{}, {"sha": None}]}]
)
def test_an_unexpected_commit_fails_with_its_name(reply):
    with pytest.raises(EvidenceError) as raised:
        release_mutation.released_commit(lambda path, query: reply, REPO, "prod")
    assert str(raised.value) == "GitHub returned an unexpected commit."


def test_a_tip_that_is_no_merge_says_so():
    with pytest.raises(EvidenceError) as raised:
        release_mutation.released_commit(github(parents=[{"sha": PROD}]), REPO, "prod")
    assert str(raised.value) == "The tip of prod is not a release merge commit."


def test_the_missing_report_message_is_whole():
    with pytest.raises(EvidenceError) as raised:
        release_mutation.baseline(github(artifacts={}), REPO, "main", "prod")
    assert str(raised.value) == (
        f"No full mutation report exists for the last release, {RELEASED[:12]}. A release "
        "needs one to compare with: the first release that this check runs on, or one after "
        "the last report expired, has none."
    )


def test_the_comparison_messages_are_whole(history):
    root, released, head = history
    cases = [
        (
            report("e" * 40, {}),
            "The last release's report is for another commit.",
        ),
        (
            report(released, {}, toolchain="python 3.13, engine 1.1"),
            "The last release was scored with python 3.13, engine 1.1, this run with "
            "python 3.13, engine 1.0, so their mutants cannot be compared.",
        ),
    ]
    for previous, message in cases:
        with pytest.raises(EvidenceError) as raised:
            release_mutation.regressions(root, CATALOG, report(head, {}), previous, released)
        assert str(raised.value) == message


def test_the_comparison_asks_about_each_files_own_units(history):
    root, released, head = history
    asked = []

    def record(path, mutant, units):
        asked.append((path, mutant, units))
        return False

    current = report(head, {"engsys.sample.beta.1": "survived"})
    release_mutation.regressions(root, CATALOG, current, report(released, {}), released, record)
    assert asked == [(SAMPLE, "engsys.sample.beta.1", {("", "beta")})]


def test_a_missing_planned_file_names_the_commit(history):
    root, released, _ = history
    git(root, "rm", "-q", "src/engsys/same.py")
    later = commit(root)
    catalog = {"src/engsys/same.py": ("engsys.same.alpha.1",)}
    with pytest.raises(EvidenceError) as raised:
        release_mutation.regressions(
            root, catalog, report(later, {}), report(released, {}), released
        )
    assert str(raised.value) == f"src/engsys/same.py is in the plan but not in {later[:12]}."


def test_engine_units_match_the_planners_names(tmp_path, monkeypatch):
    """The real engine's names, taken from a plan, so this file need not name the engine."""
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    root = tmp_path / "repository"
    (root / "src/engsys").mkdir(parents=True)
    git(root, "init", "-q")
    copyfile(Path(__file__).resolve().parents[1] / "pyproject.toml", root / "pyproject.toml")
    source = (
        b"def alpha(x):\n    return x + 5\n\n\n"
        b"class Box:\n    def size(self, x):\n        return x * 2\n"
    )
    (root / SAMPLE).write_bytes(source)
    commit(root)
    names = make_plan(root, tmp_path / "plan", "full", None, 1).catalog[SAMPLE]
    alpha = [n for n in names if release_mutation.engine_units(SAMPLE, n, {("", "alpha")})]
    size = [n for n in names if release_mutation.engine_units(SAMPLE, n, {("Box", "size")})]
    assert alpha and size and sorted(alpha + size) == sorted(names)
    assert not set(alpha) & set(size)
    assert not [n for n in names if release_mutation.engine_units(SAMPLE, n, set())]
    other = "src/engsys/other.py"
    assert not [n for n in names if release_mutation.engine_units(other, n, {("", "alpha")})]
