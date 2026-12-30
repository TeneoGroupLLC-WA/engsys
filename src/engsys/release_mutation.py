"""Compare a release's full mutation run with the last release's.

A pull request mutates only the functions it changes, so a change to a test can weaken
the tests of code the pull request does not touch. The release's full run catches that:
a mutant in a function that is unchanged since the last release, which that release's
full run killed, must not survive now.

``baseline`` finds the last release's full report. The last release is the main-branch
parent of the deployment branch's tip, which is a merge commit, because a release merges
the default branch into the deployment branch. Its report is the ``mutation-report-N``
artifact of a ``workflow_dispatch`` run of ``ci.yml`` for that commit. The score job
uploads it only after the full score passed.

``regressions`` lists the mutants that were killed then and survive now, or have no test
now, in functions whose source is the same in both commits. A function counts as
unchanged only when its file's other code, and its ``no mutate`` lines, are unchanged too.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .evidence import EvidenceError
from .scope import module_functions, pragma_lines
from .workspace import git

API = "https://api.github.com"
PAGE = 100
WORKFLOW = ".github/workflows/ci.yml"
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPORT = re.compile(r"mutation-report-([1-9][0-9]*)", re.ASCII)
# A killed mutant that now has one of these outcomes means the tests got weaker.
WEAKER = frozenset({"survived", "no_tests"})
Fetch = Callable[[str, Mapping[str, str]], object]


@dataclass(frozen=True)
class Baseline:
    revision: str
    run_id: int
    artifact: str


def github(token: str) -> Fetch:
    def fetch(path: str, query: Mapping[str, str]) -> object:
        url = f"{API}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return json.load(response)

    return fetch


def mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise EvidenceError(f"GitHub returned an unexpected {what}.")
    return value


def pages(fetch: Fetch, path: str, key: str, query: Mapping[str, str]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    page = 1
    while True:
        data = mapping(fetch(path, {**query, "per_page": str(PAGE), "page": str(page)}), key)
        batch = data.get(key)
        if not isinstance(batch, list):
            raise EvidenceError(f"GitHub returned an unexpected {key} list.")
        items.extend(mapping(item, key) for item in batch)
        if len(batch) < PAGE:
            return items
        page += 1


def released_commit(fetch: Fetch, repository: str, deployment: str) -> str:
    """The default branch's commit that the deployment branch's tip merged."""
    tip = mapping(fetch(f"/repos/{repository}/commits/{deployment}", {}), "commit")
    parents = tip.get("parents")
    if not isinstance(parents, list) or len(parents) != 2:
        raise EvidenceError(f"The tip of {deployment} is not a release merge commit.")
    revision = mapping(parents[1], "commit").get("sha")
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise EvidenceError("GitHub returned an unexpected commit.")
    return revision


def baseline(fetch: Fetch, repository: str, default: str, deployment: str) -> Baseline:
    """Find the last release's full mutation report."""
    revision = released_commit(fetch, repository, deployment)
    runs = pages(
        fetch,
        f"/repos/{repository}/actions/workflows/ci.yml/runs",
        "workflow_runs",
        {"event": "workflow_dispatch", "branch": default, "head_sha": revision},
    )
    matching = [
        (str(run.get("created_at", "")), run_id)
        for run in runs
        if run.get("head_sha") == revision
        and run.get("event") == "workflow_dispatch"
        and run.get("head_branch") == default
        and str(run.get("path", "")).split("@", 1)[0] == WORKFLOW
        and isinstance(run_id := run.get("id"), int)
        and not isinstance(run_id, bool)
    ]
    # The newest run first: a rerun or a later dispatch for the same commit replaces it.
    for _, run_id in sorted(matching, reverse=True):
        reports = [
            (int(found.group(1)), str(artifact["name"]))
            for artifact in pages(
                fetch, f"/repos/{repository}/actions/runs/{run_id}/artifacts", "artifacts", {}
            )
            if artifact.get("expired") is False
            and (found := REPORT.fullmatch(str(artifact.get("name", ""))))
        ]
        if reports:
            return Baseline(revision, run_id, max(reports)[1])
    raise EvidenceError(
        f"No full mutation report exists for the last release, {revision[:12]}. A release "
        "needs one to compare with: the first release that this check runs on, or one after "
        "the last report expired, has none."
    )


Unit = tuple[str, str]
# Whether a mutant belongs to one of the given (class, function) units of a file.
InUnits = Callable[[str, str, set[Unit]], bool]


def engine_units(path: str, mutant: str, units: set[Unit]) -> bool:
    """The mutation engine's naming: a mutant is its function's name and a number."""
    from mutmut.utils.format_utils import get_mutant_name, make_mutant_key

    names = {
        str(get_mutant_name(Path(path), make_mutant_key(name, owner or None)))
        for owner, name in units
    }
    return mutant.rpartition("__mutmut_")[0] in names


def unchanged_units(before: bytes, after: bytes) -> set[Unit] | None:
    """The (class, function) units that are the same in both versions.

    None means every function is unchanged. An empty set means none counts as unchanged.
    """
    if before == after:
        return None
    if pragma_lines(before) != pragma_lines(after):
        return set()
    try:
        old, old_structure = module_functions(before)
        new, new_structure = module_functions(after)
    except (SyntaxError, ValueError):
        return set()
    if old_structure != new_structure:
        return set()
    return {key for key, unit in new.items() if old.get(key) == unit}


def source(root: Path, revision: str, path: str) -> bytes | None:
    try:
        return git(root, "show", f"{revision}:{path}")
    except subprocess.CalledProcessError:
        return None


def full_report(report: Mapping[str, object], what: str) -> tuple[str, str, dict[str, str]]:
    revision, toolchain = report.get("revision"), report.get("toolchain")
    findings = report.get("findings")
    if (
        report.get("schema") != "engsys-mutation/1"
        or report.get("scope") != "full"
        or not isinstance(revision, str)
        or not SHA.fullmatch(revision)
        or not isinstance(toolchain, str)
        or not isinstance(findings, dict)
        or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in findings.items()
        )
    ):
        raise EvidenceError(f"The {what} is not a full mutation report.")
    return revision, toolchain, findings


def regressions(
    root: Path,
    catalog: Mapping[str, tuple[str, ...]],
    current: Mapping[str, object],
    previous: Mapping[str, object],
    released: str,
    in_units: InUnits = engine_units,
) -> list[str]:
    """The mutants in unchanged functions that the last release killed and that now live."""
    revision, toolchain, findings = full_report(current, "current report")
    old_revision, old_toolchain, old_findings = full_report(previous, "last release's report")
    if old_revision != released:
        raise EvidenceError("The last release's report is for another commit.")
    if old_toolchain != toolchain:
        # Another mutmut or Python can name and number mutants differently.
        raise EvidenceError(
            f"The last release was scored with {old_toolchain}, this run with {toolchain}, "
            "so their mutants cannot be compared."
        )
    found = []
    for path, mutants in sorted(catalog.items()):
        before = source(root, released, path)
        if before is None:
            continue  # A new file has no mutant the last release could have killed.
        after = source(root, revision, path)
        if after is None:
            raise EvidenceError(f"{path} is in the plan but not in {revision[:12]}.")
        units = unchanged_units(before, after)
        for mutant in mutants:
            if findings.get(mutant) not in WEAKER or mutant in old_findings:
                continue
            if units is None or in_units(path, mutant, units):
                found.append(mutant)
    return found
