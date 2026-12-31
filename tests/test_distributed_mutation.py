import json
import re
from dataclasses import replace

import pytest

from engsys import cli, mutation
from engsys.evidence import EvidenceError, mutation_result, read_json
from engsys.mutation import (
    Fragment,
    event_scope,
    fragment_data,
    job_shards,
    layout,
    load_fragment,
    load_plan,
    merge_distributed,
    plan_data,
    plan_layout,
    run_job,
)
from engsys.workspace import git
from tests.test_scope_mutation import FIRST, SECOND, SOURCE, commit, initialize_mutation_checkout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repository"
    (root / SOURCE).mkdir(parents=True)
    initialize_mutation_checkout(root)
    (root / SOURCE / "sample.py").write_bytes(FIRST)
    base = commit(root)
    (root / SOURCE / "sample.py").write_bytes(SECOND)
    head = commit(root)
    return root, base, head


@pytest.mark.parametrize(
    ("mutants", "settings", "expected"),
    [
        (0, (150, 4, 2), (0, 0)),
        (1, (150, 4, 2), (1, 1)),
        (149, (150, 4, 2), (1, 1)),
        (300, (150, 4, 2), (2, 1)),
        (750, (150, 4, 2), (5, 2)),
        (100_000, (150, 4, 2), (8, 2)),
        (9, (1, 3, 5), (9, 3)),
        (10, (1, 3, 5), (10, 4)),
    ],
)
def test_layout_follows_the_guidance(mutants, settings, expected):
    assert layout(mutants, *settings) == expected


@pytest.mark.parametrize("arguments", [(5, 0, 1, 1), (5, 1, 0, 1), (5, 1, 1, 0), (-1, 1, 1, 1)])
def test_layout_rejects_invalid_settings(arguments):
    with pytest.raises(EvidenceError, match="positive whole numbers"):
        layout(*arguments)


def test_plan_round_trips_and_detects_tampering(tmp_path, repo, monkeypatch):
    root, base, head = repo
    monkeypatch.setenv("GITHUB_SHA", head)
    plan, jobs = plan_layout(root, tmp_path / "plan", "files", base, (1, 2, 1))
    assert len(plan.shards) == 2 and jobs == 1
    data = json.loads(json.dumps(plan_data(plan)))
    assert load_plan(data) == plan
    assert data["digest"] == plan.digest()
    for change in (
        {"digest": "0" * 64},
        {"shards": [["only-one"]]},
        {"scope": "full"},
    ):
        with pytest.raises(EvidenceError, match="digest"):
            load_plan(data | change)
    for broken in (
        {"shards": "x"},
        {"catalog": []},
        {"identity": {"run": 1}},
        {"scope": 3},
        {"shards": [[1]]},
    ):
        with pytest.raises(EvidenceError):
            load_plan(data | broken)
    without_base = dict(data)
    del without_base["base"]
    with pytest.raises(EvidenceError, match="malformed"):
        load_plan(without_base)
    empty, jobs = plan_layout(root, tmp_path / "empty", "files", head, (1, 2, 1))
    assert empty.shards == () and jobs == 0
    assert load_plan(plan_data(empty)) == empty


def test_job_shards_bounds(tmp_path, repo, monkeypatch):
    root, base, head = repo
    monkeypatch.setenv("GITHUB_SHA", head)
    plan, _ = plan_layout(root, tmp_path / "plan", "files", base, (1, 3, 5))
    count = len(plan.shards)
    assert count > 3
    assert job_shards(plan, 0, 3) == range(0, 3)
    assert job_shards(plan, 1, 3) == range(3, min(6, count))
    for job, per_job in ((-1, 3), (10_000, 3), (0, 0)):
        with pytest.raises(EvidenceError, match="outside the plan"):
            job_shards(plan, job, per_job)


def test_run_job_runs_only_its_shards_in_fresh_workspaces(tmp_path, repo, monkeypatch):
    root, base, head = repo
    monkeypatch.setenv("GITHUB_SHA", head)
    plan, _ = plan_layout(root, tmp_path / "plan", "files", base, (1, 2, 4))
    seen = {}

    def execute(workspace, args):
        assert args[:3] == ("run", "--max-children", "1")
        assert (workspace / SOURCE / "sample.py").read_bytes() == SECOND
        seen[workspace] = args[3:]
        return 1

    def outcome(workspace, actual, index):
        assert actual == plan and seen[workspace] == plan.shards[index]
        return Fragment(plan.digest(), index, dict.fromkeys(plan.shards[index], "killed"))

    monkeypatch.setattr(mutation, "read_fragment", outcome)
    fragments = run_job(root, plan, 1, 2, execute)
    assert [fragment.index for fragment in fragments] == [2, 3]
    assert len(seen) == 2 and not any(path.exists() for path in seen)
    stale = replace(plan, revision=base)
    with pytest.raises(EvidenceError, match="not the planned revision"):
        run_job(root, stale, 0, 2, execute)
    seen.clear()
    other = replace(plan, toolchain="python 3.0, engine 0")
    with pytest.raises(EvidenceError, match=r"plan was made with python 3\.0, engine 0"):
        run_job(root, other, 0, 2, execute)
    assert not seen
    assert plan.toolchain == mutation.toolchain()


def test_fragments_load_strictly():
    fragment = Fragment("digest", 2, {"a": "killed"})
    assert load_fragment(json.loads(json.dumps(fragment_data(fragment)))) == fragment
    for broken in (
        {"plan": "d", "index": True, "outcomes": {}},
        {"plan": 3, "index": 0, "outcomes": {}},
        {"plan": "d", "index": 0, "outcomes": {"a": 1}},
        {"plan": "d", "index": 0, "outcomes": []},
    ):
        with pytest.raises(EvidenceError):
            load_fragment(broken)


def test_merge_distributed_recomputes_the_plan(tmp_path, repo, monkeypatch):
    root, base, head = repo
    monkeypatch.setenv("GITHUB_SHA", head)
    plan, _ = plan_layout(root, tmp_path / "plan", "files", base, (1, 2, 1))
    fragments = [
        Fragment(plan.digest(), index, dict.fromkeys(shard, "killed"))
        for index, shard in enumerate(plan.shards)
    ]
    report = merge_distributed(root, plan, fragments, "files", base)
    assert report["killed"] == report["total"] == sum(len(shard) for shard in plan.shards)
    assert report["plan"] == plan.digest()
    with pytest.raises(EvidenceError, match="different scope or base"):
        merge_distributed(root, plan, fragments, "full", None)
    with pytest.raises(EvidenceError, match="different scope or base"):
        merge_distributed(root, plan, fragments, "files", head)
    forged = replace(plan, toolchain="other")
    with pytest.raises(EvidenceError, match="does not match the recomputed plan"):
        merge_distributed(root, forged, fragments, "files", base)
    names = [name for shard in plan.shards for name in shard]
    padded = replace(plan, shards=(tuple(names[:-1]),))
    with pytest.raises(EvidenceError, match="recomputed population"):
        merge_distributed(root, padded, fragments, "files", base)
    with pytest.raises(EvidenceError, match="missing"):
        merge_distributed(root, plan, fragments[:1], "files", base)
    # A rerun of the score in a later attempt of the same run accepts the earlier plan.
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    rerun = merge_distributed(root, plan, fragments, "files", base)
    assert rerun["plan"] == plan.digest() and rerun["identity"] == report["identity"]
    monkeypatch.setenv("GITHUB_RUN_ID", "other-run")
    with pytest.raises(EvidenceError, match="different workflow run"):
        merge_distributed(root, plan, fragments, "files", base)
    monkeypatch.delenv("GITHUB_RUN_ID")
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT")
    empty, _ = plan_layout(root, tmp_path / "empty", "files", head, (1, 2, 1))
    report = merge_distributed(root, empty, [], "files", head)
    assert report["total"] == 0
    assert mutation_result(report, empty.identity, "files", head).total == 0


def test_event_scope_follows_the_contract(tmp_path, repo):
    root, base, head = repo
    assert event_scope(root, {"GITHUB_EVENT_NAME": "schedule"}) == ("full", None)
    assert event_scope(root, {"GITHUB_EVENT_NAME": "workflow_dispatch"}) == ("full", None)
    push = {"GITHUB_EVENT_NAME": "push"}
    assert event_scope(root, push | {"ENGSYS_PUSH_BEFORE": "0" * 40}) == ("full", None)
    assert event_scope(root, push | {"ENGSYS_PUSH_BEFORE": base}) == ("files", base)
    for before in ("", "abc", base.upper()):
        with pytest.raises(
            EvidenceError, match=r"^A push run needs the event's previous commit\.$"
        ):
            event_scope(root, push | {"ENGSYS_PUSH_BEFORE": before})
    with pytest.raises(
        EvidenceError, match=r"^A pull request run must check out its two-parent merge commit\.$"
    ):
        event_scope(root, {"GITHUB_EVENT_NAME": "pull_request"})
    with pytest.raises(
        EvidenceError, match=r"^A merge queue run must check out its two-parent queue commit\.$"
    ):
        event_scope(root, {"GITHUB_EVENT_NAME": "merge_group"})
    git(root, "checkout", "-q", "-b", "topic", base)
    (root / SOURCE / "other.py").write_bytes(FIRST)
    commit(root)
    git(
        root,
        "-c",
        "user.name=CI Fixture",
        "-c",
        "user.email=ci@example.invalid",
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "merge",
        head,
    )
    first_parent = git(root, "rev-parse", "HEAD^1").decode().strip()
    # A queue commit is scored like a pull request's merge: its first parent is the base.
    assert event_scope(root, {"GITHUB_EVENT_NAME": "merge_group"}) == ("functions", first_parent)
    pull = {"GITHUB_EVENT_NAME": "pull_request", "ENGSYS_PR_HEAD_SHA": head}
    # The event's base may be the first parent or, after a base update, one of its ancestors.
    for event_base in (first_parent, base):
        found = event_scope(root, pull | {"ENGSYS_PR_BASE_SHA": event_base})
        assert found == ("functions", first_parent)
    source = "The merge commit's source is not the pull request's head."
    contain = "The merge commit's base does not contain the event's base."
    commits = "A pull request run needs the event's head and base commits."
    for env, message in (
        (pull | {"ENGSYS_PR_BASE_SHA": base, "ENGSYS_PR_HEAD_SHA": base}, source),
        (pull | {"ENGSYS_PR_BASE_SHA": head}, contain),
        (pull, commits),
        (pull | {"ENGSYS_PR_BASE_SHA": "abc"}, commits),
        ({"GITHUB_EVENT_NAME": "pull_request", "ENGSYS_PR_BASE_SHA": base}, commits),
    ):
        with pytest.raises(EvidenceError, match=f"^{re.escape(message)}$"):
            event_scope(root, env)
    for event, name in (("", "unknown"), ("pull_request_target", "pull_request_target")):
        message = f"No mutation scope is defined for the {name} event."
        with pytest.raises(EvidenceError, match=f"^{re.escape(message)}$"):
            event_scope(root, {"GITHUB_EVENT_NAME": event})
    with pytest.raises(EvidenceError, match="^No mutation scope is defined for the unknown event"):
        event_scope(root, {})


def test_cli_plans_runs_and_merges(tmp_path, repo, monkeypatch, capsys):
    root, base, head = repo
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_SHA", head)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("ENGSYS_PUSH_BEFORE", base)
    plan_path = tmp_path / "out" / "plan.json"
    settings = ["--min-mutants", "1", "--shards-per-job", "2", "--max-jobs", "1"]
    assert cli.main(["mutation-plan", "--plan", str(plan_path), *settings]) == 0
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    plan = load_plan(read_json(plan_path))
    assert lines["scope"] == "files" and lines["base"] == base
    assert int(lines["mutants"]) == sum(len(shard) for shard in plan.shards)
    assert json.loads(lines["jobs"]) == [0]
    with_base = ["mutation-plan", "--plan", str(plan_path), "--base", base, *settings]
    assert cli.main(with_base) == 2
    assert "chosen by the event" in capsys.readouterr().err

    def shard(workspace, actual, index, invoke):
        assert (workspace / SOURCE / "sample.py").read_bytes() == SECOND
        return Fragment(actual.digest(), index, dict.fromkeys(actual.shards[index], "killed"))

    monkeypatch.setattr(mutation, "run_shard", shard)
    job_report = tmp_path / "fragments" / "job-0" / "job.json"
    job_report.parent.mkdir(parents=True)
    job_report.write_text("stale")
    job = ["mutation-job", "--plan", str(plan_path), "--job", "0", "--shards-per-job", "2"]
    assert cli.main([*job, "--report", str(job_report)]) == 0
    assert len(read_json(job_report)["fragments"]) == 2
    merged = tmp_path / "mutation.json"
    merge = ["mutation-merge", "--plan", str(plan_path), "--fragments", str(tmp_path / "fragments")]
    arguments = [*merge, "--scope", "files", "--base", base, "--report", str(merged)]
    assert cli.main(arguments) == 0
    assert "Mutation: 100.00%" in capsys.readouterr().out
    assert read_json(merged)["killed"] == int(lines["mutants"])
    # Re-running only the score in a later attempt keeps the earlier plan's evidence.
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert cli.main(arguments) == 0
    assert "Mutation: 100.00%" in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT")
    job_report.write_text(json.dumps({"fragments": "nope"}))
    assert cli.main(arguments) == 2
    assert "no fragment list" in capsys.readouterr().err
