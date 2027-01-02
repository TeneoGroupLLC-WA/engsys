"""Plan deterministic mutant shards and reconcile the pinned mutmut results."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
import tomllib
from collections import Counter
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from .evidence import (
    MUTATION_STATES,
    EvidenceError,
    Identity,
    Score,
    count,
    mutation_result,
    object_data,
    read_json,
)
from .scope import (
    SETTINGS_FILE,
    Settings,
    changed_sources,
    checkout_settings,
    exemption_marks,
    inside,
    read_settings,
    renamed_functions,
)
from .workspace import checkout_identity, git, snapshot, snapshot_commit

Invoke = Callable[[Path, tuple[str, ...]], int]
MUTATION_INTERNALS = (b"MUTANT_UNDER_TEST", b"mutmut", b"mutants/")
METADATA_SUFFIX = re.compile(rb"\.meta\b")


@dataclass(frozen=True)
class Plan:
    identity: Identity
    scope: str
    base: str | None
    revision: str
    toolchain: str
    catalog: dict[str, tuple[str, ...]]
    shards: tuple[tuple[str, ...], ...]

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Fragment:
    plan: str
    index: int
    outcomes: dict[str, str]


def partition(names: list[str], maximum: int) -> tuple[tuple[str, ...], ...]:
    if maximum < 1 or len(set(names)) != len(names):
        raise EvidenceError("Invalid shard count or duplicate mutant names.")
    ordered = sorted(names)
    count = min(maximum, len(ordered))
    return tuple(tuple(ordered[index::count]) for index in range(count))


def check_identity(root: Path, scope: str, base: str | None) -> Identity:
    identity = Identity.current()
    if scope not in {"full", "files", "functions"} or (scope == "full") == (base is not None):
        raise EvidenceError("Specify a base only for a changed-file or changed-function run.")
    if base is not None and not re.fullmatch(r"[0-9a-f]{40}", base):
        raise EvidenceError("Scoped mutation requires a full base commit SHA.")
    if scope == "full" and identity.revision == "worktree":
        return checkout_identity(root)
    revision = git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if identity.revision not in {"worktree", revision}:
        raise EvidenceError("The checked-out revision does not match the job revision.")
    return replace(identity, revision=revision)


def check_engine_settings(workspace: Path, chosen: Settings) -> None:
    expected = {
        "source_paths": [path.as_posix() for path in chosen.source_folders],
        "pytest_add_cli_args_test_selection": [path.as_posix() for path in chosen.test_folders],
        "also_copy": [path.as_posix() for path in chosen.also_copy],
        "pytest_add_cli_args": ["-p", "no:cacheprovider"],
    }
    try:
        data = tomllib.loads((workspace / "pyproject.toml").read_text(encoding="utf-8"))
        settings = data["tool"]["mutmut"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise EvidenceError("A valid mutation engine configuration is required.") from error
    if settings != expected:
        raise EvidenceError("Mutation engine configuration differs from the repository's settings.")


def check_test_sources(workspace: Path, *chosen: Settings) -> None:
    """Reject engine internals in the tests, every conftest.py, and what else the engine copies."""
    paths = set(workspace.rglob("conftest.py"))
    for settings in chosen:
        for folder in settings.test_folders:
            paths.update((workspace / folder).rglob("*"))
        for extra in settings.also_copy:
            # pyproject.toml must name the engine, and check_engine_settings checks that table.
            if extra != Path("pyproject.toml"):
                paths.update((workspace / extra, *(workspace / extra).rglob("*")))
    for path in sorted(paths):
        if not path.is_file():
            continue
        source = path.read_bytes()
        if METADATA_SUFFIX.search(source) or any(token in source for token in MUTATION_INTERNALS):
            raise EvidenceError(
                f"Mutation test inputs must not reference engine internals: "
                f"{path.relative_to(workspace)}."
            )


def snapshot_settings(workspace: Path) -> Settings:
    """Read the settings of the snapshot being scored, whose folders must all exist in it."""
    settings = checkout_settings(workspace)
    for folder in (*settings.source_folders, *settings.test_folders):
        if not (workspace / folder).is_dir():
            raise EvidenceError(f"{SETTINGS_FILE}: the folder {folder} does not exist.")
    return settings


def scored_folders(root: Path, revision: str, trusted: Path) -> tuple[Path, ...]:
    """Return the source folders of a scored commit and of the trusted checkout together."""
    current = read_settings(git(root, "show", f"{revision}:{SETTINGS_FILE}"))
    return (*current.source_folders, *checkout_settings(trusted).source_folders)


def make_plan(
    root: Path,
    workspace: Path,
    scope: str,
    base: str | None,
    shards: int,
    trusted: Path,
) -> Plan:
    from mutmut.mutation.file_mutation import mutate_file_contents
    from mutmut.utils.format_utils import get_mutant_name, make_mutant_key

    identity = check_identity(root, scope, base)
    revision = identity.revision
    if scope == "full" and Identity.current().revision == "worktree":
        snapshot(root, workspace)
        if checkout_identity(workspace.resolve()) != identity:
            raise EvidenceError("Mutation inputs changed while taking the worktree snapshot.")
    else:
        snapshot_commit(root, workspace, revision)

    current, default = snapshot_settings(workspace), checkout_settings(trusted)
    # The scored commit can add a source folder, but it cannot take one out of its own scope.
    folders = (*current.source_folders, *default.source_folders)
    check_test_sources(workspace, current, replace(default, also_copy=()))
    check_engine_settings(workspace, current)
    selected: dict[Path, set[tuple[str, str]] | str | None]
    if base is None:
        selected = {
            path.relative_to(workspace): None
            for directory in folders
            for path in (workspace / directory).rglob("*.py")
        }
    else:
        selected = dict(changed_sources(root, base, revision, scope, folders))
    for path in sorted(selected):
        if not inside(path, current.source_folders):
            raise EvidenceError(
                f"{SETTINGS_FILE} drops the source folder of {path}, which is still in scope."
            )

    catalog: dict[str, tuple[str, ...]] = {}
    mutants: list[str] = []
    for path, functions in sorted(selected.items()):
        source = (workspace / path).read_text(encoding="utf-8")
        generated = mutate_file_contents(path.as_posix(), source).mutant_names
        qualified = {name: str(get_mutant_name(path, name)) for name in generated}
        if len(set(qualified.values())) != len(generated):
            raise EvidenceError("The mutation engine generated duplicate names.")
        if functions is None:
            mutants.extend(qualified.values())
        elif isinstance(functions, str):
            whole = f"Mutation scope: all of {path.as_posix()}, because {functions}."
            print(whole, file=sys.stderr)
            mutants.extend(qualified.values())
        else:
            wanted = {make_mutant_key(name, owner or None) for owner, name in functions}
            available = {raw.rpartition("__mutmut_")[0] for raw in qualified}
            if not wanted <= available:
                # Unsupported or unrecognizable units must not narrow the scope.
                print(
                    f"Mutation scope: all of {path.as_posix()}, because the engine names "
                    "no mutants for a changed function.",
                    file=sys.stderr,
                )
                mutants.extend(qualified.values())
            else:
                mutants.extend(
                    full
                    for raw, full in qualified.items()
                    if raw.rpartition("__mutmut_")[0] in wanted
                )
        if qualified:
            catalog[path.as_posix()] = tuple(sorted(qualified.values()))
    return Plan(identity, scope, base, revision, toolchain(), catalog, partition(mutants, shards))


def toolchain() -> str:
    """Name the interpreter and engine versions that decide which mutants exist."""
    return f"python {sys.version_info.major}.{sys.version_info.minor}, mutmut {version('mutmut')}"


def read_fragment(workspace: Path, plan: Plan, index: int) -> Fragment:
    from mutmut.stats import status_by_exit_code

    selected = set(plan.shards[index])
    outcomes: dict[str, str] = {}
    for path, generated in plan.catalog.items():
        expected = selected.intersection(generated)
        if not expected:
            continue
        data = read_json(workspace / "mutants" / (path + ".meta"))
        codes = object_data(data.get("exit_code_by_key"))
        if set(codes) != set(generated):
            raise EvidenceError("Mutmut's generated names differ from the plan.")
        for name in expected:
            code = codes[name]
            if not isinstance(code, int) or isinstance(code, bool):
                raise EvidenceError("A planned mutant has no completed result.")
            raw_status = status_by_exit_code.get(code)
            if raw_status is None:
                raise EvidenceError(f"Unexpected mutant exit code: {code}.")
            status: str = raw_status.replace(" ", "_")
            if status not in MUTATION_STATES:
                raise EvidenceError(f"Unexpected mutant status: {status}.")
            outcomes[name] = status
    return Fragment(plan.digest(), index, outcomes)


def merge(plan: Plan, reports: list[Fragment]) -> dict[str, object]:
    digest = plan.digest()
    expected = set(range(len(plan.shards)))
    counts: Counter[str] = Counter()
    findings: dict[str, str] = {}
    for report in reports:
        if report.plan != digest or report.index not in expected:
            raise EvidenceError("Mutation shard is duplicated or does not belong to the plan.")
        if report.outcomes.keys() != set(plan.shards[report.index]):
            raise EvidenceError("A shard does not account for its planned mutants.")
        if not set(report.outcomes.values()) <= set(MUTATION_STATES):
            raise EvidenceError("A shard contains an invalid result.")
        counts.update(report.outcomes.values())
        findings.update(
            {name: status for name, status in report.outcomes.items() if status != "killed"}
        )
        expected.remove(report.index)
    if expected:
        raise EvidenceError("One or more mutation shards are missing.")
    return {
        **dict.fromkeys(MUTATION_STATES, 0),
        **counts,
        "schema": "engsys-mutation/1",
        "identity": asdict(plan.identity),
        "scope": plan.scope,
        "base": plan.base,
        "revision": plan.revision,
        "toolchain": plan.toolchain,
        "plan": digest,
        "shards": len(plan.shards),
        "findings": dict(sorted(findings.items())),
        "total": counts.total(),
        "skipped": 0,
        "check_was_interrupted_by_user": 0,
    }


def verify_report(report: dict[str, object], plan: Plan) -> Score:
    score = mutation_result(report, plan.identity, plan.scope, plan.base)
    eligible = {name for shard in plan.shards for name in shard}
    if (
        report.get("plan") != plan.digest()
        or count(report, "shards") != len(plan.shards)
        or score.total != len(eligible)
    ):
        raise EvidenceError("Mutation evidence does not match the recomputed plan.")
    findings = object_data(report.get("findings"))
    if not findings.keys() <= eligible:
        raise EvidenceError("Mutation evidence includes an unplanned finding.")
    remaining = MUTATION_STATES[1:]
    if any(status not in remaining for status in findings.values()):
        raise EvidenceError("Mutation evidence includes an invalid finding status.")
    counts = Counter(findings.values())
    if any(count(report, key) != counts[key] for key in remaining):
        raise EvidenceError("Mutation findings do not match the reported counts.")
    return score


def score_report(
    root: Path,
    report: dict[str, object],
    scope: str,
    base: str | None,
    trusted: Path,
) -> Score:
    # The partition caps at the eligible population, so effective shard count reproduces it.
    with TemporaryDirectory(prefix="engsys-verify-mutation-") as directory:
        shards = max(1, count(report, "shards"))
        plan = make_plan(root, Path(directory), scope, base, shards, trusted)
    return verify_report(report, plan)


def run_shard(source: Path, plan: Plan, index: int, invoke: Invoke) -> Fragment:
    with TemporaryDirectory(prefix="engsys-shard-") as directory:
        workspace = Path(directory) / "source"
        shutil.copytree(source, workspace)
        code = invoke(workspace, ("run", "--max-children", "1", *plan.shards[index]))
        if code not in (0, 1):
            raise EvidenceError(f"Mutation shard stopped with exit code {code}.")
        return read_fragment(workspace, plan, index)


def run(
    root: Path,
    scope: str,
    base: str | None,
    shards: int,
    parallel: int,
    invoke: Invoke,
    trusted: Path,
) -> dict[str, object]:
    if not 1 <= parallel <= shards:
        raise EvidenceError("Parallelism must be positive and no greater than the shard count.")
    with TemporaryDirectory(prefix="engsys-mutation-") as directory:
        workspace = Path(directory)
        plan = make_plan(root, workspace, scope, base, shards, trusted)
        with ThreadPoolExecutor(max_workers=parallel) as workers:
            futures = [
                workers.submit(run_shard, workspace, plan, index, invoke)
                for index in range(len(plan.shards))
            ]
            report = merge(plan, [future.result() for future in futures])
            verify_report(report, plan)
            return report


def layout(mutants: int, minimum: int, per_job: int, max_jobs: int) -> tuple[int, int]:
    """Return (shards, jobs) for a planned population, by the CI/CD guidance's arithmetic."""
    if min(minimum, per_job, max_jobs) < 1 or mutants < 0:
        raise EvidenceError("Mutation layout settings must be positive whole numbers.")
    if mutants == 0:
        return 0, 0
    shards = min(max(1, mutants // minimum), per_job * max_jobs)
    return shards, -(-shards // per_job)


def plan_layout(
    root: Path,
    workspace: Path,
    scope: str,
    base: str | None,
    settings: tuple[int, int, int],
    trusted: Path,
) -> tuple[Plan, int]:
    """Plan the run and partition it for distributed jobs; return the plan and job count."""
    minimum, per_job, max_jobs = settings
    plan = make_plan(root, workspace, scope, base, 1, trusted)
    names = [name for shard in plan.shards for name in shard]
    shards, jobs = layout(len(names), minimum, per_job, max_jobs)
    return replace(plan, shards=partition(names, shards) if shards else ()), jobs


def plan_data(plan: Plan) -> dict[str, object]:
    return {**asdict(plan), "digest": plan.digest()}


def names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple) or not all(isinstance(name, str) for name in value):
        raise EvidenceError("The mutation plan is malformed.")
    return tuple(value)


def text(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise EvidenceError("The mutation plan is malformed.")
    return value


def load_plan(data: dict[str, object]) -> Plan:
    """Rebuild a plan from its JSON form, failing if it does not match its own digest."""
    fields = object_data(data.get("identity"))
    shards = data.get("shards")
    if not isinstance(shards, list | tuple) or "base" not in data:
        raise EvidenceError("The mutation plan is malformed.")
    plan = Plan(
        identity=Identity(*(text(fields, key) for key in ("run", "attempt", "revision", "matrix"))),
        scope=text(data, "scope"),
        base=None if data["base"] is None else text(data, "base"),
        revision=text(data, "revision"),
        toolchain=text(data, "toolchain"),
        catalog={path: names(value) for path, value in object_data(data.get("catalog")).items()},
        shards=tuple(names(shard) for shard in shards),
    )
    if data.get("digest") != plan.digest():
        raise EvidenceError("The mutation plan does not match its digest.")
    return plan


def job_shards(plan: Plan, job: int, per_job: int) -> range:
    if per_job < 1 or job < 0 or job * per_job >= len(plan.shards):
        raise EvidenceError("The mutation job is outside the plan.")
    return range(job * per_job, min((job + 1) * per_job, len(plan.shards)))


def run_job(root: Path, plan: Plan, job: int, per_job: int, invoke: Invoke) -> list[Fragment]:
    """Run one job's shards of a distributed plan, each in its own workspace."""
    indices = job_shards(plan, job, per_job)
    revision = git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if revision != plan.revision:
        raise EvidenceError("The checked-out revision is not the planned revision.")
    if toolchain() != plan.toolchain:
        raise EvidenceError(
            f"This worker runs {toolchain()}, but the plan was made with {plan.toolchain}."
        )
    with TemporaryDirectory(prefix="engsys-mutation-job-") as directory:
        workspace = Path(directory)
        snapshot_commit(root, workspace, plan.revision)
        # This job runs the commit's own code and tests, so it reads the commit's settings.
        # The score job rebuilds the plan with the trusted copy as well.
        settings = snapshot_settings(workspace)
        check_test_sources(workspace, settings)
        check_engine_settings(workspace, settings)
        with ThreadPoolExecutor(max_workers=len(indices)) as workers:
            futures = [
                workers.submit(run_shard, workspace, plan, index, invoke) for index in indices
            ]
            return [future.result() for future in futures]


def fragment_data(fragment: Fragment) -> dict[str, object]:
    return asdict(fragment)


def load_fragment(data: dict[str, object]) -> Fragment:
    outcomes = object_data(data.get("outcomes"))
    index, digest = data.get("index"), data.get("plan")
    if not isinstance(index, int) or isinstance(index, bool) or not isinstance(digest, str):
        raise EvidenceError("A mutation shard report is malformed.")
    if not all(isinstance(status, str) for status in outcomes.values()):
        raise EvidenceError("A mutation shard report has an invalid outcome.")
    return Fragment(digest, index, {name: str(status) for name, status in outcomes.items()})


def merge_distributed(
    root: Path,
    planned: Plan,
    reports: list[Fragment],
    scope: str,
    base: str | None,
    trusted: Path,
) -> dict[str, object]:
    """Recompute the plan from the checkout, check it is the planned one, and merge."""
    if planned.scope != scope or planned.base != base:
        raise EvidenceError("The mutation plan has a different scope or base.")
    with TemporaryDirectory(prefix="engsys-merge-mutation-") as directory:
        names = [name for shard in planned.shards for name in shard]
        rebuilt = make_plan(root, Path(directory), scope, base, 1, trusted)
        population = [name for shard in rebuilt.shards for name in shard]
        if sorted(population) != sorted(names):
            raise EvidenceError("The mutation plan does not match the recomputed population.")
        if rebuilt.identity.run != planned.identity.run:
            raise EvidenceError("The mutation plan comes from a different workflow run.")
        # A rerun of this job keeps the plan made in an earlier attempt of the same run.
        rebuilt = replace(
            rebuilt,
            identity=replace(rebuilt.identity, attempt=planned.identity.attempt),
            shards=partition(names, len(planned.shards)) if planned.shards else (),
        )
    if rebuilt.digest() != planned.digest():
        raise EvidenceError("The mutation plan does not match the recomputed plan.")
    report = merge(rebuilt, reports)
    verify_report(report, rebuilt)
    return report


FULL_SCOPE_EVENTS = frozenset({"schedule", "workflow_dispatch"})
NO_COMMIT = "0" * 40


def event_scope(root: Path, environ: dict[str, str]) -> tuple[str, str | None]:
    """Return the contract's scope and base for the run's event."""
    event = environ.get("GITHUB_EVENT_NAME", "")
    if event in FULL_SCOPE_EVENTS:
        return "full", None
    if event == "pull_request":
        parents = git(root, "rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split()
        if len(parents) != 3:
            raise EvidenceError("A pull request run must check out its two-parent merge commit.")
        _, first, second = parents
        head, base = environ.get("ENGSYS_PR_HEAD_SHA", ""), environ.get("ENGSYS_PR_BASE_SHA", "")
        if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[0-9a-f]{40}", base):
            raise EvidenceError("A pull request run needs the event's head and base commits.")
        if second != head:
            raise EvidenceError("The merge commit's source is not the pull request's head.")
        # GitHub may build the merge on a newer base tip than the event names.
        try:
            git(root, "merge-base", "--is-ancestor", base, first)
        except subprocess.CalledProcessError as error:
            message = "The merge commit's base does not contain the event's base."
            raise EvidenceError(message) from error
        return "functions", first
    if event == "push":
        before = environ.get("ENGSYS_PUSH_BEFORE", "")
        if before == NO_COMMIT:
            return "full", None
        if not re.fullmatch(r"[0-9a-f]{40}", before):
            raise EvidenceError("A push run needs the event's previous commit.")
        return "files", before
    raise EvidenceError(f"No mutation scope is defined for the {event or 'unknown'} event.")


# What a mutant changes, as mutant_changes describes it.
Change = tuple[tuple[str, ...], int, int, tuple[str, ...]]


def strip_exemptions(source: str, keep: Collection[int] = ()) -> str:
    """Blank every exemption comment, as the engine reads them, keeping each line's length.

    The comments on the lines in `keep` stay.
    """
    # Split the lines as the tokenizer reads them: str.splitlines also splits on a form feed
    # and on Unicode line separators, which would misalign the token rows.
    lines = io.StringIO(source).readlines()
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for token in tokens:
        if (
            token.type == tokenize.COMMENT
            and token.start[0] not in keep
            and exemption_reason(token.string) is not None
        ):
            row, start = token.start
            line = lines[row - 1]
            lines[row - 1] = (
                line[:start] + " " * len(token.string) + line[start + len(token.string) :]
            )
    return "".join(lines)


def unlisted_files(root: Path, base: str, revision: str, trusted: Path) -> list[str]:
    """Name the changed Python files that no listed folder holds, so nothing scores them.

    Both copies' folders count. A moved file shows under its new name. A conftest.py is test
    setup, and a deleted file has no code left.
    """
    current = read_settings(git(root, "show", f"{revision}:{SETTINGS_FILE}"))
    default = checkout_settings(trusted)
    listed = (
        *scored_folders(root, revision, trusted),
        *current.test_folders,
        *default.test_folders,
    )
    changed = git(
        root, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=d", base, revision
    )
    paths = (Path(os.fsdecode(name)) for name in changed.split(b"\0") if name)
    return sorted(
        path.as_posix()
        for path in paths
        if path.suffix == ".py" and path.name != "conftest.py" and not inside(path, listed)
    )


def exemption_reason(comment: str) -> str | None:
    """Return the reason that an exemption comment gives, or None if it is not one."""
    if "# pragma:" not in comment or "no mutate" not in comment:
        return None  # The engine's own test for an exemption comment.
    tail = comment.partition("no mutate")[2].strip(" :-")
    words = tail.split(maxsplit=1)
    if words and words[0].rstrip(":,") in {"block", "start", "end"}:
        tail = words[1] if len(words) > 1 else ""
    return tail.strip(" :-,") or "no reason given"


def exemptions(root: Path, scope: str, base: str, revision: str, trusted: Path) -> list[str]:
    """Name each function in a pull request's scope that gains exempted mutants.

    The engine counts the mutants with and without the exemption comments, so the count is
    the engine's own, whatever form the comment takes. An exempted mutant that the function,
    or the function it was renamed from, had at the base does not count.
    """
    from mutmut.utils.format_utils import make_mutant_key

    found: list[str] = []
    # A function whose exemption comments changed is in the scope, so the scope needs no filter.
    folders = scored_folders(root, revision, trusted)
    for path in sorted(changed_sources(root, base, revision, scope, folders)):
        name = path.as_posix()
        source = git(root, "show", f"{revision}:{name}").decode("utf-8")
        removed = exempted(name, source)
        # A function whose exemption comments did not change keeps as many exemptions as it
        # had. One whose comments changed keeps those of the same mutants. A base that the
        # engine cannot read counts as having none.
        had = git(root, "--literal-pathspecs", "ls-tree", "--name-only", base, "--", name).strip()
        old = git(root, "show", f"{base}:{name}") if had else b""
        try:
            marks = exemption_marks(source.encode("utf-8"))
        except EvidenceError:
            # Several functions of one name, such as typing.overload declarations, have no
            # identity to compare with the base, so every exemption in the file counts.
            marks = {}
        try:
            earlier = exemption_marks(old) if old else {}
            before = exempted(name, old.decode("utf-8")) if old else Counter()
            renamed = renamed_functions(old, source.encode("utf-8")) if old else {}
        except Exception:  # noqa: BLE001 - any failure on the base counts it as none
            earlier, before, renamed = {}, Counter(), {}
        for identity, mark in marks.items():
            origin = renamed.get(identity, identity)
            if origin not in earlier:
                continue
            key = make_mutant_key(identity[1], identity[0] or None)
            was = make_mutant_key(origin[1], origin[0] or None)
            if mark == earlier[origin]:
                removed[key] = max(removed[key] - before[was], 0)
            elif removed[key]:
                now = exempted_changes(name, source)[key]
                then = exempted_changes(name, old.decode("utf-8")).get(was, Counter())
                removed[key] = (now - then).total()
        gained = sorted(key for key in removed if removed[key] > 0)
        why = reasons(name, source) if gained else {}
        found.extend(
            f"{name} {key}: {removed[key]} mutants; reason: "
            f"{'; '.join(why.get(key, ())) or 'no reason given'}"
            for key in gained
        )
    return found


def exempted(name: str, source: str) -> Counter[str]:
    """Return the number of exempted mutants of each function."""
    from mutmut.mutation.file_mutation import mutate_file_contents

    kept, every = (
        Counter(
            mutant.rpartition("__mutmut_")[0]
            for mutant in mutate_file_contents(name, text).mutant_names
        )
        for text in (source, strip_exemptions(source))
    )
    return every - kept


def exempted_changes(name: str, source: str) -> dict[str, Counter[Change]]:
    """Return what each exempted mutant changes, for each function."""
    kept, every = (mutant_changes(name, text) for text in (source, strip_exemptions(source)))
    return {key: changes - kept.get(key, Counter()) for key, changes in every.items()}


def mutant_changes(name: str, source: str) -> dict[str, Counter[Change]]:
    """Describe each mutant by the lines that it changes, whatever the function's name.

    The lines are the syntax tree's, so comments and layout add nothing. The change is all
    between the first and the last line that differ. Its first line also carries which one it
    is of the lines with the same text, and how many there are.
    """
    from mutmut.mutation.file_mutation import mutate_file_contents

    result = mutate_file_contents(name, source)
    functions = {
        node.name: node
        for node in ast.walk(ast.parse(result.code))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }

    def lines(function: str) -> list[str]:
        node = functions[function]
        node.name = "_"
        return ast.unparse(node).split("\n")

    found: dict[str, Counter[Change]] = {}
    originals: dict[str, list[str]] = {}
    for mutant in result.mutant_names:
        key = mutant.rpartition("__mutmut_")[0]
        if key not in originals:
            originals[key] = lines(f"{key}__mutmut_orig")
        old, new = originals[key], lines(mutant)
        first = common_start(old, new)
        after = common_start(old[first:][::-1], new[first:][::-1])
        anchor = old[first : first + 1]
        change = (
            tuple(old[first : len(old) - after]),
            old[:first].count(anchor[0]) if anchor else 0,
            old.count(anchor[0]) if anchor else 0,
            tuple(new[first : len(new) - after]),
        )
        found.setdefault(key, Counter())[change] += 1
    return found


def common_start(old: list[str], new: list[str]) -> int:
    """Return how many lines the two lists share at their start."""
    pairs = enumerate(zip(old, new, strict=False))
    return next((index for index, (a, b) in pairs if a != b), min(len(old), len(new)))


def exemption_groups(source: str) -> list[tuple[tuple[int, ...], str]]:
    """Return the comment lines and the reason of each exemption.

    A range's `start` and `end` comments are one exemption. Its reason is the one that
    `start` gives, or else the one that `end` gives. An `end` closes the latest open
    `start`, so ranges can nest.
    """
    from libcst import Comment
    from mutmut.mutation.pragma_handling import _parse_pragma_token

    groups: list[tuple[tuple[int, ...], str]] = []
    opened: list[tuple[int, str]] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT or (reason := exemption_reason(token.string)) is None:
            continue
        row = token.start[0]
        # The engine pairs only comments on their own lines. One after code is its own.
        alone = not token.line[: token.start[1]].strip()
        kind = _parse_pragma_token(Comment(token.string)) if alone else None
        if kind == "start":
            opened.append((row, reason))
        elif kind == "end" and opened:
            first, given = opened.pop()
            groups.append(((first, row), reason if given == "no reason given" else given))
        else:
            groups.append(((row,), reason))
    return groups


def reasons(name: str, source: str) -> dict[str, list[str]]:
    """Return, for each function, the reasons of the exemptions that exempt its mutants.

    The engine reads each exemption with all the others removed, so it alone says which
    functions the comment reaches, wherever the comment is.
    """
    found: dict[str, list[str]] = {}
    for rows, reason in exemption_groups(source):
        for key in exempted(name, strip_exemptions(source, rows)):
            found.setdefault(key, []).append(reason)
    return found
