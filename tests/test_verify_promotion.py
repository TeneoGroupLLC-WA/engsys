import json

import pytest

from ci import verify_promotion as vp

HEAD = "a" * 40
OTHER = "b" * 40
REPO = "example-org/example"
ENV = {
    "GITHUB_REPOSITORY": REPO,
    "ENGSYS_HEAD_SHA": HEAD,
    "ENGSYS_HEAD_REF": "main",
    "ENGSYS_HEAD_REPOSITORY": "Example-Org/Example",
    "ENGSYS_DEFAULT_BRANCH": "main",
}


def job(name, conclusion="success"):
    return {"name": name, "conclusion": conclusion}


def all_jobs(**changes):
    jobs = {name: "success" for name in vp.EXPECTED}
    jobs["Mutation tests (part 1)"] = "success"
    jobs.update(changes)
    return [job(name, conclusion) for name, conclusion in jobs.items() if conclusion is not None]


def run(**changes):
    base = {
        "id": 7,
        "run_attempt": 2,
        "head_sha": HEAD,
        "event": "push",
        "head_branch": "main",
        "path": vp.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-25T10:00:00Z",
    }
    base.update(changes)
    return base


def github(runs=None, jobs=None, tip=HEAD, calls=None):
    runs = [run()] if runs is None else runs
    jobs = all_jobs() if jobs is None else jobs

    def fetch(path, query):
        if calls is not None:
            calls.append((path, dict(query)))
        if path == f"/repos/{REPO}/branches/main":
            return {"commit": {"sha": tip}}
        if path == f"/repos/{REPO}/actions/workflows/ci.yml/runs":
            assert query["event"] == "push" and query["branch"] == "main"
            assert query["head_sha"] == HEAD
            return {"workflow_runs": runs if query["page"] == "1" else []}
        if path.startswith(f"/repos/{REPO}/actions/runs/"):
            return {"jobs": jobs if query["page"] == "1" else []}
        raise AssertionError(path)

    return fetch


def test_a_green_push_run_on_the_tip_verifies():
    calls = []
    result = vp.verify(github(calls=calls), ENV)
    assert result["conclusion"] == "success" and result["head_sha"] == HEAD
    assert result["title"] == f"main at {HEAD[:12]} passed ci.yml"
    assert (
        result["summary"] == f"Verified ci.yml push run 7, attempt 2: {len(vp.EXPECTED) + 1} jobs."
    )
    assert (
        f"/repos/{REPO}/actions/runs/7/attempts/2/jobs",
        {"per_page": "100", "page": "1"},
    ) in calls


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"ENGSYS_HEAD_REPOSITORY": "someone/example"}, "not a branch of this repository"),
        ({"ENGSYS_HEAD_REPOSITORY": ""}, "not a branch of this repository"),
        ({"ENGSYS_HEAD_REF": "feature"}, "head branch is not main"),
        ({"ENGSYS_HEAD_SHA": "main"}, "Missing or invalid ENGSYS_HEAD_SHA"),
        ({"GITHUB_REPOSITORY": "x"}, "Missing or invalid GITHUB_REPOSITORY"),
        ({"ENGSYS_DEFAULT_BRANCH": ""}, "Missing or invalid ENGSYS_DEFAULT_BRANCH"),
    ],
)
def test_the_head_must_be_this_repositorys_default_branch(changes, message):
    with pytest.raises(vp.VerifyError, match=message):
        vp.verify(github(), ENV | changes)


def test_the_head_must_be_the_current_tip():
    with pytest.raises(vp.VerifyError, match="is not the tip of main"):
        vp.verify(github(tip=OTHER), ENV)


@pytest.mark.parametrize(
    "runs",
    [
        [],
        [run(head_sha=OTHER)],
        [run(event="workflow_dispatch")],
        [run(head_branch="feature")],
        [run(path=".github/workflows/other.yml")],
        [run(path=".github/workflows/other.yml@main")],
        [run(path=".github/workflows/ci.yml.bak@main")],
        [run(path=None)],
    ],
)
def test_only_a_push_run_of_ci_on_main_for_the_commit_counts(runs):
    with pytest.raises(vp.VerifyError, match="No push run of ci.yml on main"):
        vp.verify(github(runs=runs), ENV)


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml@main", ".github/workflows/ci.yml@refs/heads/main"]
)
def test_a_path_with_a_ref_suffix_counts(path):
    assert vp.verify(github(runs=[run(path=path)]), ENV)["conclusion"] == "success"


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("in_progress", None), ("completed", "failure"), ("completed", "cancelled")],
)
def test_the_run_must_have_finished_green(status, conclusion):
    with pytest.raises(vp.VerifyError, match="ci.yml run 7 is"):
        vp.verify(github(runs=[run(status=status, conclusion=conclusion)]), ENV)


def test_the_latest_run_decides():
    older = run(id=5, created_at="2026-12-25T09:00:00Z")
    newer = run(id=9, created_at="2026-12-25T11:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="ci.yml run 9 is completed, failure"):
        vp.verify(github(runs=[older, newer]), ENV)
    same_time = run(id=11, created_at="2026-12-25T10:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="run 11"):
        vp.verify(github(runs=[run(), same_time]), ENV)


def test_a_rerun_turns_a_passed_check_red():
    def body(runs, jobs=None, calls=None):
        return vp.check_run(vp.result_for(github(runs=runs, jobs=jobs, calls=calls), ENV), HEAD)

    assert body([run(run_attempt=1)])["conclusion"] == "success"
    rerunning = body([run(status="in_progress", conclusion=None)])
    assert rerunning["conclusion"] == "failure"
    assert rerunning["output"]["summary"] == "ci.yml run 7 is in_progress, no result."
    assert body([run(conclusion="failure")])["conclusion"] == "failure"
    calls = []
    failed_job = body([run()], all_jobs(**{"Unit tests": "failure"}), calls)
    assert failed_job["conclusion"] == "failure"
    assert failed_job["output"]["summary"] == "ci.yml run 7 attempt 2: Unit tests: failure"
    assert any(path.endswith("/runs/7/attempts/2/jobs") for path, _ in calls)


@pytest.mark.parametrize("field", ["id", "run_attempt"])
@pytest.mark.parametrize("value", [0, None, "7", True])
def test_run_numbers_must_be_positive_integers(field, value):
    with pytest.raises(vp.VerifyError, match=f"unexpected {field}"):
        vp.verify(github(runs=[run(**{field: value})]), ENV)


def test_every_job_must_succeed_and_every_expected_job_exist():
    problems = vp.job_problems(
        all_jobs(**{"Coverage threshold": "failure", "Lint (Ruff)": None, "Extra": "skipped"})
    )
    assert problems == ["Coverage threshold: failure", "Extra: skipped", "Lint (Ruff): missing"]
    assert vp.job_problems(all_jobs(**{"Unit tests": ""})) == ["Unit tests: unfinished"]
    assert vp.job_problems([job("", "failure")] + all_jobs()) == ["(unnamed): failure"]
    with pytest.raises(vp.VerifyError, match="attempt 2: Coverage threshold: failure"):
        vp.verify(github(jobs=all_jobs(**{"Coverage threshold": "failure"})), ENV)


def test_only_a_mutation_job_may_be_skipped():
    skipped = all_jobs(
        **{"Mutation tests (part 1)": None, "Mutation tests (part ${{ matrix.job }})": "skipped"}
    )
    assert vp.job_problems(skipped) == []
    assert vp.job_problems(all_jobs(**{"Mutation tests": "skipped"})) == []
    assert vp.job_problems(all_jobs(**{"Mutation score threshold": "skipped"})) == [
        "Mutation score threshold: skipped"
    ]
    assert vp.job_problems(all_jobs(**{"Mutation tests (part 1)": "failure"})) == [
        "Mutation tests (part 1): failure"
    ]
    assert vp.job_problems(all_jobs(**{"Mutation testsX": "skipped"})) == [
        "Mutation testsX: skipped"
    ]


def test_the_expected_jobs_are_ci_ymls():
    assert vp.EXPECTED == {
        "Choose runners",
        "Lint (Ruff)",
        "Format (Ruff)",
        "Security lint (Bandit)",
        "Dependency vulnerabilities (pip-audit)",
        "Secret scan (Gitleaks)",
        "Type check (mypy)",
        "Example configuration check",
        "Unit tests",
        "Coverage threshold",
        "Mutation test plan",
        "Mutation score threshold",
        "Tests and quality gate",
    }


def test_lists_are_read_page_by_page():
    first = [run(id=n, created_at=f"2026-12-25T00:00:{n:02d}Z") for n in range(1, 101)]
    seen = []

    def fetch(path, query):
        seen.append(query.get("page"))
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        if path.endswith("/runs"):
            return {
                "workflow_runs": first
                if query["page"] == "1"
                else [run(id=200, created_at="2026-12-26")]
            }
        return {"jobs": all_jobs()}

    assert vp.verify(fetch, ENV)["summary"].startswith("Verified ci.yml push run 200,")
    assert seen.count("2") == 1


@pytest.mark.parametrize(
    "reply",
    [[], {"workflow_runs": "x"}, {"workflow_runs": ["x"]}],
)
def test_unexpected_replies_fail(reply):
    def fetch(path, query):
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        return reply

    with pytest.raises(vp.VerifyError, match="unexpected"):
        vp.verify(fetch, ENV)
    with pytest.raises(vp.VerifyError, match="unexpected branch"):
        vp.verify(lambda path, query: {"commit": "x"}, ENV)


def test_any_error_becomes_a_failing_result():
    result = vp.result_for(github(tip=OTHER), ENV)
    assert result["conclusion"] == "failure" and result["head_sha"] == HEAD
    assert "is not the tip of main" in result["summary"]

    def broken(path, query):
        raise OSError("network down")

    assert vp.result_for(broken, ENV)["summary"] == "network down"
    assert vp.result_for(None, ENV)["summary"] == "GITHUB_TOKEN is required to read the runs."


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
        seen["url"], seen["auth"], seen["timeout"] = (
            request.full_url,
            request.get_header("Authorization"),
            timeout,
        )
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    assert vp.github("t")("/x", {"a": "b c"}) == {"ok": True}
    assert seen == {"url": f"{vp.API}/x?a=b+c", "auth": "Bearer t", "timeout": 30}
    vp.github("t")("/y", {})
    assert seen["url"] == f"{vp.API}/y"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert vp.result_for(None, dict(ENV, GITHUB_TOKEN="t"))["conclusion"] == "failure"


def test_check_run_posts_only_a_well_formed_success_for_this_head():
    good = {"conclusion": "success", "head_sha": HEAD, "title": "T", "summary": "S"}
    body = vp.check_run(good, HEAD)
    assert body == {
        "name": "engsys / main CI verified",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "output": {"title": "T", "summary": "S"},
    }
    assert vp.check_run(good, OTHER)["conclusion"] == "failure"
    assert vp.check_run(good | {"title": 1}, HEAD)["conclusion"] == "failure"
    failed = vp.check_run({"conclusion": "failure", "summary": "why"}, HEAD)
    assert failed["conclusion"] == "failure" and failed["output"]["summary"] == "why"
    for broken in (None, [], {"conclusion": "success"}):
        body = vp.check_run(broken, HEAD)
        assert body["conclusion"] == "failure"
        assert body["output"] == {
            "title": "The candidate is not verified",
            "summary": "Verification did not finish.",
        }
    long = vp.check_run(good | {"title": "t" * 300, "summary": "s" * 70000}, HEAD)["output"]
    assert len(long["title"]) == 200 and len(long["summary"]) == 60000


def test_main_verifies_then_posts(tmp_path, capsys):
    result = tmp_path / "r.json"
    assert vp.main(["verify", "--result", str(result)], ENV, github()) == 0
    assert json.loads(result.read_text())["conclusion"] == "success"
    assert "engsys / main CI verified: success." in capsys.readouterr().out
    sent = []
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(result)], env, send=lambda *a: sent.append(a)) == 0
    assert sent[0][0]["conclusion"] == "success" and sent[0][1:] == (REPO, "tok")
    assert "Posted engsys / main CI verified: success." in capsys.readouterr().out


def test_main_posts_a_failure_when_verification_failed_or_never_ran(tmp_path):
    result = tmp_path / "r.json"
    assert vp.main(["verify", "--result", str(result)], ENV, github(tip=OTHER)) == 0
    sent = []
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(result)], env, send=lambda *a: sent.append(a)) == 1
    assert (
        vp.main(["post", "--result", str(tmp_path / "none")], env, send=lambda *a: sent.append(a))
        == 1
    )
    (tmp_path / "bad").write_text("{")
    assert (
        vp.main(["post", "--result", str(tmp_path / "bad")], env, send=lambda *a: sent.append(a))
        == 1
    )
    assert [body["conclusion"] for body, *_ in sent] == ["failure"] * 3


@pytest.mark.parametrize(
    "changes",
    [{"ENGSYS_PROMOTION_TOKEN": ""}, {"ENGSYS_HEAD_SHA": "x"}, {"GITHUB_REPOSITORY": "x"}],
)
def test_post_needs_its_inputs(tmp_path, changes, capsys):
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"} | changes
    sent = []
    assert (
        vp.main(["post", "--result", str(tmp_path / "r")], env, send=lambda *a: sent.append(a)) == 1
    )
    assert sent == [] and "Cannot post" in capsys.readouterr().err


def test_post_reports_a_failed_send(tmp_path, capsys):
    def fail(*args):
        raise OSError("refused")

    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(tmp_path / "r")], env, send=fail) == 1
    assert "Posting engsys / main CI verified failed: refused" in capsys.readouterr().err


def test_post_sends_the_check_run(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        seen.update(
            url=request.full_url,
            method=request.get_method(),
            timeout=timeout,
            auth=request.get_header("Authorization"),
            body=json.loads(request.data),
            type=request.get_header("Content-type"),
        )
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    vp.post({"name": "n"}, REPO, "tok")
    assert seen == {
        "url": f"{vp.API}/repos/{REPO}/check-runs",
        "method": "POST",
        "timeout": 30,
        "auth": "Bearer tok",
        "body": {"name": "n"},
        "type": "application/json",
    }
