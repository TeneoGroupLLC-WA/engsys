"""Decide a workflow gate from the results of the jobs it needs.

Every needed job must succeed. A job may be skipped only when the workflow names it with
``--may-skip`` for this run, so a job added to ``needs`` is required by default.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence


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


def failures(found: Mapping[str, str], may_skip: set[str]) -> list[str]:
    """Return the jobs that block the gate, with their results."""
    unknown = may_skip - found.keys()
    if unknown:
        names = ", ".join(sorted(unknown))
        raise GateError(f"May-skip names a job the gate does not need: {names}")
    blocked = []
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
        blocked = failures(results(environ.get("ENGSYS_NEEDS", "")), set(args.may_skip))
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
