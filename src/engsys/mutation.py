"""Plan deterministic mutant shards and reconcile the pinned mutmut results."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tomllib
from collections import Counter
from collections.abc import Callable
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
from .scope import SOURCE_DIRS, changed_sources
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


def check_engine_settings(workspace: Path) -> None:
    expected = {
        "source_paths": [path.as_posix() for path in SOURCE_DIRS],
        "pytest_add_cli_args_test_selection": ["tests"],
        "also_copy": ["pyproject.toml", ".env.example"],
        "pytest_add_cli_args": ["-p", "no:cacheprovider"],
    }
    try:
        data = tomllib.loads((workspace / "pyproject.toml").read_text(encoding="utf-8"))
        settings = data["tool"]["mutmut"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise EvidenceError("A valid mutation engine configuration is required.") from error
    if settings != expected:
        raise EvidenceError("Mutation engine configuration differs from the pilot settings.")


def check_test_sources(workspace: Path) -> None:
    paths = set((workspace / "tests").rglob("*")) | set(workspace.rglob("conftest.py"))
    for path in sorted(paths):
        if not path.is_file():
            continue
        source = path.read_bytes()
        if METADATA_SUFFIX.search(source) or any(token in source for token in MUTATION_INTERNALS):
            raise EvidenceError(
                f"Mutation test inputs must not reference engine internals: "
                f"{path.relative_to(workspace)}."
            )


def make_plan(root: Path, workspace: Path, scope: str, base: str | None, shards: int) -> Plan:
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

    check_test_sources(workspace)
    check_engine_settings(workspace)
    selected = None if base is None else changed_sources(root, base, revision, scope)
    if selected is None:
        selected = {
            path.relative_to(workspace): None
            for directory in SOURCE_DIRS
            for path in (workspace / directory).rglob("*.py")
        }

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
        else:
            wanted = {make_mutant_key(name, owner or None) for owner, name in functions}
            available = {raw.rpartition("__mutmut_")[0] for raw in qualified}
            if not wanted <= available:
                # Unsupported or unrecognizable units must not narrow the scope.
                mutants.extend(qualified.values())
            else:
                mutants.extend(
                    full
                    for raw, full in qualified.items()
                    if raw.rpartition("__mutmut_")[0] in wanted
                )
        if qualified:
            catalog[path.as_posix()] = tuple(sorted(qualified.values()))
    toolchain = (
        f"python {sys.version_info.major}.{sys.version_info.minor}, mutmut {version('mutmut')}"
    )
    return Plan(identity, scope, base, revision, toolchain, catalog, partition(mutants, shards))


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


def score_report(root: Path, report: dict[str, object], scope: str, base: str | None) -> Score:
    # The partition caps at the eligible population, so effective shard count reproduces it.
    with TemporaryDirectory(prefix="engsys-verify-mutation-") as directory:
        plan = make_plan(root, Path(directory), scope, base, max(1, count(report, "shards")))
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
    root: Path, scope: str, base: str | None, shards: int, parallel: int, invoke: Invoke
) -> dict[str, object]:
    if not 1 <= parallel <= shards:
        raise EvidenceError("Parallelism must be positive and no greater than the shard count.")
    with TemporaryDirectory(prefix="engsys-mutation-") as directory:
        workspace = Path(directory)
        plan = make_plan(root, workspace, scope, base, shards)
        with ThreadPoolExecutor(max_workers=parallel) as workers:
            futures = [
                workers.submit(run_shard, workspace, plan, index, invoke)
                for index in range(len(plan.shards))
            ]
            report = merge(plan, [future.result() for future in futures])
            verify_report(report, plan)
            return report
