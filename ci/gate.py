"""Decide a workflow gate from the results of the jobs it needs.

Every needed job must succeed. A job may be skipped only when the workflow names it with
``--may-skip`` for this run, so a job added to ``needs`` is required by default. The
default branch's copy of this script also names each gate's mandatory jobs, so a workflow
change that drops one from ``needs`` fails the gate instead of shrinking it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence

TESTS_AND_QUALITY = frozenset(
    {"route", "data", "code", "unit", "coverage", "plan", "mutation", "score"}
)

REQUIRED = {
    "Tests and quality gate": TESTS_AND_QUALITY,
    # The old name, kept until the cutover: a pull request's ci.yml runs the default
    # branch's copy of this script, which knows only the names merged before it.
    "CI gate": TESTS_AND_QUALITY,
    "File checks gate": frozenset(
        {
            "route",
            "lint",
            "format",
            "static-analysis",
            "dependency-audit",
            "secret-scan",
            "thresholds",
        }
    ),
}


class GateError(Exception):
    """The job results cannot be read."""


def results(text: str) -> dict[str, str]:
    """Return each needed job's result from the workflow's ``toJSON(needs)``."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise GateError("The job results are not valid JSON.") from error
    if not isinstance(data, dict) or not data:
        raise GateError("The gate needs at least one job.")
    found: dict[str, str] = {}
    for name, job in data.items():
        result = job.get("result") if isinstance(job, dict) else None
        if not isinstance(result, str):
            raise GateError(f"Job {name} has no result.")
        found[name] = result
    return found


def failures(found: Mapping[str, str], may_skip: set[str], required: frozenset[str]) -> list[str]:
    """Return the jobs that block the gate, with their results."""
    unknown = may_skip - found.keys()
    if unknown:
        names = ", ".join(sorted(unknown))
        raise GateError(f"May-skip names a job the gate does not need: {names}")
    blocked = [f"{name} (missing)" for name in sorted(required - found.keys())]
    for name, result in sorted(found.items()):
        if result == "success" or (result == "skipped" and name in may_skip):
            continue
        blocked.append(f"{name} ({result})")
    return blocked


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gate")
    parser.add_argument("--name", required=True, help="the gate's check name")
    parser.add_argument(
        "--may-skip", action="append", default=[], help="a job allowed to be skipped this run"
    )
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    try:
        if args.name not in REQUIRED:
            raise GateError("This script does not know that gate.")
        found = results(environ.get("ENGSYS_NEEDS", ""))
        blocked = failures(found, set(args.may_skip), REQUIRED[args.name])
    except GateError as error:
        print(f"{args.name}: {error}", file=sys.stderr)
        return 1
    if blocked:
        print(f"{args.name}: jobs did not succeed: " + ", ".join(blocked), file=sys.stderr)
        return 1
    print(f"{args.name}: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
