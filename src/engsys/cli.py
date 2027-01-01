"""Run separately reportable CI checks through one Python entry point."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from . import mutation
from .config import read_env, runner_target, validate_routing, validate_runner
from .evidence import (
    EvidenceError,
    Identity,
    coverage_counts,
    coverage_evidence,
    mutation_result,
    object_data,
    read_json,
    uncovered_lines,
    write_json,
)
from .gates import threshold
from .host_config import host_settings
from .workspace import checkout_identity, git, snapshot

GITLEAKS_VERSION = "8.30.1"
COVERAGE_SETTINGS = "ci/coverage.toml"
PYTHON_CHECKS = {
    "lint": ("ruff", "check", "--config", "ci/ruff.toml", "."),
    "format": ("ruff", "format", "--check", "--config", "ci/ruff.toml", "."),
    "type": ("mypy", "--config-file", "ci/mypy.ini"),
    "static-analysis": (
        "bandit",
        "--ini",
        "ci/bandit.ini",
        "-r",
        "src",
        "install",
        "ci",
        "--severity-level",
        "medium",
    ),
}


def python(*args: str, directory: Path, env: dict[str, str] | None = None) -> int:
    command = (sys.executable, "-m", *args)
    return subprocess.run(command, cwd=directory, env=env, check=False).returncode


def unit(root: Path, report: Path, identity: Identity) -> int:
    report.unlink(missing_ok=True)
    with TemporaryDirectory(prefix="engsys-coverage-") as directory:
        raw = Path(directory) / "coverage.json"
        env = os.environ | {"COVERAGE_FILE": str(Path(directory) / ".coverage")}
        code = python(
            "coverage",
            "run",
            f"--rcfile={COVERAGE_SETTINGS}",
            "-m",
            "pytest",
            directory=root,
            env=env,
        )
        if code not in (0, 1):
            return code
        try:
            if python(
                "coverage",
                "json",
                f"--rcfile={COVERAGE_SETTINGS}",
                "-o",
                str(raw),
                directory=root,
                env=env,
            ):
                raise EvidenceError("coverage.py did not export a report.")
            exported = read_json(raw)
            counts = coverage_counts(exported)
            write_json(
                report,
                {
                    "schema": "engsys-coverage/1",
                    "identity": asdict(identity),
                    "covered": counts.matched,
                    "total": counts.total,
                    "uncovered": uncovered_lines(exported),
                },
            )
        except (EvidenceError, OSError) as error:
            print(f"Coverage evidence unavailable: {error}", file=sys.stderr)
        return code


def mutmut(directory: Path, args: tuple[str, ...]) -> int:
    return python("mutmut", *args, directory=directory)


def audit_dependencies(root: Path) -> int:
    with TemporaryDirectory(prefix="engsys-audit-") as directory:
        requirements = str(Path(directory) / "requirements.txt")
        subprocess.run(
            ("uv", "export", "--locked", "--no-emit-project", "-o", requirements),
            cwd=root,
            stdout=subprocess.DEVNULL,
            check=True,
        )
        return python(
            "pip_audit",
            "--strict",
            "--require-hashes",
            "--disable-pip",
            "-r",
            requirements,
            directory=root,
        )


def scan_secrets(root: Path) -> int:
    version = subprocess.check_output(("gitleaks", "version"), text=True).strip()
    if version != GITLEAKS_VERSION:
        raise EvidenceError(f"Install gitleaks {GITLEAKS_VERSION} before scanning.")
    with TemporaryDirectory(prefix="engsys-scan-") as directory:
        work = Path(directory)
        config = work / "policy.toml"
        config.write_text("[extend]\nuseDefault = true\n", encoding="utf-8")
        command = (
            "gitleaks",
            "--redact=100",
            "--no-banner",
            "--ignore-gitleaks-allow",
            "--config",
            str(config),
            "--gitleaks-ignore-path",
            directory,
        )
        snapshot(root, work / "tree")
        status = subprocess.run((*command, "dir", directory), check=False).returncode
        if status:
            return status
        if git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
            raise EvidenceError("Secret scanning requires a full Git history.")
        if not git(root, "rev-list", "--all", "--max-count=1"):
            return 0
        repository = str(work / "history.git")
        git(root, "clone", "--quiet", "--mirror", "--", str(root), repository)
        return subprocess.run(
            (*command, "git", "--log-opts=--all", repository), check=False
        ).returncode


def fragment_list(report: dict[str, object]) -> list[object]:
    items = report.get("fragments")
    if not isinstance(items, list):
        raise EvidenceError("A mutation job report has no fragment list.")
    return items


SUMMARY_FILES = 10


def literal(name: str) -> str:
    """A file name from the checked commit as inert table text.

    Line breaks, other control characters and non-ASCII characters become escapes, so the name
    stays in its cell and two names never look alike. A code span shows the rest as typed: no
    links, emoji or formatting, and runs of spaces are kept. Its fence is longer than any run of
    backticks in the name, and a pipe is escaped, because a table cell ends at a bare pipe.
    """
    text = name.encode("unicode_escape").decode("ascii").replace("|", "\\|")
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}"


def write_coverage_summary(
    path: Path, outcome: tuple[bool, str], minimum: int, uncovered: dict[str, int]
) -> None:
    """Add the total, the threshold, and the files with the most uncovered lines."""
    passed, score = outcome
    lines = [
        "## Coverage",
        "",
        f"{score}, required {minimum}%: {'PASS' if passed else 'FAIL'}",
    ]
    worst = sorted(
        ((count, name) for name, count in uncovered.items() if count), key=lambda x: (-x[0], x[1])
    )[:SUMMARY_FILES]
    if worst:
        lines += ["", "| Uncovered lines | File |", "| ---: | --- |"]
        lines += [f"| {count} | {literal(name)} |" for count, name in worst]
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")


def report_score(label: str, outcome: tuple[bool, str], minimum: int, stream: TextIO) -> int:
    passed, score = outcome
    print(f"{label}: {score}, required {minimum}% — {'PASS' if passed else 'FAIL'}", file=stream)
    return 0 if passed else 1


def minimum_score(name: str, trusted: Path | None) -> int:
    """Read a threshold from the trusted checkout, or without one from engsys's own."""
    if trusted is None:
        return threshold(name)
    return threshold(name, trusted / "ci" / "gates.toml")


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="engsys")
    commands = parser.add_subparsers(dest="check", required=True)
    for name in (*PYTHON_CHECKS, "secret-scan", "dependency-audit"):
        commands.add_parser(name)
    for name in ("unit", "coverage"):
        command = commands.add_parser(name)
        command.add_argument("--report", type=Path, required=True)
        if name == "coverage":
            command.add_argument("--trusted", type=Path)
    for name in ("mutation", "mutation-score"):
        check = commands.add_parser(name)
        check.add_argument("--report", type=Path, required=True)
        check.add_argument("--scope", choices=("full", "files", "functions"), default="full")
        check.add_argument("--base")
        if name == "mutation":
            check.add_argument("--shards", type=int, default=1)
            check.add_argument("--parallel", type=int, default=1)
    plan = commands.add_parser("mutation-plan")
    plan.add_argument("--plan", type=Path, required=True)
    plan.add_argument("--scope", choices=("auto", "full", "files", "functions"), default="auto")
    plan.add_argument("--base")
    plan.add_argument("--min-mutants", type=int, required=True)
    plan.add_argument("--shards-per-job", type=int, required=True)
    plan.add_argument("--max-jobs", type=int, required=True)
    job = commands.add_parser("mutation-job")
    job.add_argument("--plan", type=Path, required=True)
    job.add_argument("--job", type=int, required=True)
    job.add_argument("--shards-per-job", type=int, required=True)
    job.add_argument("--report", type=Path, required=True)
    merged = commands.add_parser("mutation-merge")
    merged.add_argument("--plan", type=Path, required=True)
    merged.add_argument("--fragments", type=Path, required=True)
    merged.add_argument("--scope", choices=("full", "files", "functions"), default="full")
    merged.add_argument("--base")
    merged.add_argument("--report", type=Path, required=True)
    for name in ("mutation", "mutation-score", "mutation-plan", "mutation-merge"):
        commands.choices[name].add_argument("--trusted", type=Path, required=True)
    commands.add_parser("runner-target")
    config = commands.add_parser("config")
    config.add_argument("--env-file", type=Path)
    profile = config.add_mutually_exclusive_group()
    profile.add_argument("--example", action="store_true")
    profile.add_argument("--deployed", action="store_true")
    return parser.parse_args(argv)


def execute(args: argparse.Namespace, root: Path) -> int:
    if args.check in PYTHON_CHECKS:
        return python(*PYTHON_CHECKS[args.check], directory=root)
    if args.check == "dependency-audit":
        return audit_dependencies(root)
    if args.check == "runner-target":
        print(f"runner-target={runner_target(dict(os.environ))}")
        return 0
    if args.check == "config":
        if args.deployed:
            if args.env_file:
                raise EvidenceError("Deployed settings come from the job environment.")
            validate_routing(dict(os.environ), deployed=True)
        else:
            path = args.env_file or root / (".env.example" if args.example else ".env")
            values = read_env(path, example=args.example)
            validate_runner(values)
            if args.example:
                host_settings(values)
        print("Runner settings: PASS")
        return 0
    if args.check == "secret-scan":
        return scan_secrets(root)
    if args.check in ("unit", "coverage"):
        identity = checkout_identity(root)
        if args.check == "unit":
            return unit(root, args.report.resolve(), identity)
        identity = replace(identity, attempt=os.getenv("ENGSYS_COVERAGE_ATTEMPT", identity.attempt))
        minimum = minimum_score("coverage", args.trusted)
        score, files = coverage_evidence(args.report, identity)
        coverage = score.evaluate(minimum)
        code = report_score("Coverage", coverage, minimum, sys.stdout)
        summary = os.getenv("GITHUB_STEP_SUMMARY")
        if summary:
            # The summary only explains the score: failing to write it never changes the result.
            try:
                write_coverage_summary(Path(summary), coverage, minimum, files)
            except OSError as error:
                print(f"Coverage summary not written: {error}", file=sys.stderr)
        return code
    if args.check == "mutation-plan":
        settings = (args.min_mutants, args.shards_per_job, args.max_jobs)
        scope, base = args.scope, args.base
        if scope == "auto":
            if base is not None:
                raise EvidenceError("--base is chosen by the event when the scope is auto.")
            scope, base = mutation.event_scope(root, dict(os.environ))
        with TemporaryDirectory(prefix="engsys-plan-") as directory:
            planned, jobs = mutation.plan_layout(
                root, Path(directory), scope, base, settings, args.trusted
            )
        write_json(args.plan, mutation.plan_data(planned))
        mutants = sum(len(shard) for shard in planned.shards)
        print(f"scope={scope}")
        print(f"base={base or ''}")
        print(f"mutants={mutants}")
        print(f"jobs={json.dumps(list(range(jobs)))}")
        return 0
    if args.check == "mutation-job":
        args.report.unlink(missing_ok=True)
        planned = mutation.load_plan(read_json(args.plan))
        fragments = mutation.run_job(root, planned, args.job, args.shards_per_job, mutmut)
        write_json(args.report, {"fragments": [mutation.fragment_data(f) for f in fragments]})
        return 0
    # A report is removed and the threshold read first, so a missing or invalid setting
    # fails before a long run and leaves no report from an earlier one.
    if args.check != "mutation-score":
        args.report.unlink(missing_ok=True)
    minimum = minimum_score("mutation", args.trusted)
    if args.check == "mutation-merge":
        planned = mutation.load_plan(read_json(args.plan))
        fragments = [
            mutation.load_fragment(object_data(item))
            for path in sorted(args.fragments.rglob("*.json"))
            for item in fragment_list(read_json(path))
        ]
        results = mutation.merge_distributed(
            root, planned, fragments, args.scope, args.base, args.trusted
        )
        # merge_distributed checked the run; a rerun of this job scores the planned attempt.
        current = mutation.check_identity(root, args.scope, args.base)
        identity = replace(current, attempt=planned.identity.attempt)
        score = mutation_result(results, identity, args.scope, args.base)
        write_json(args.report, results)
    elif args.check == "mutation":
        identity = mutation.check_identity(root, args.scope, args.base)
        results = mutation.run(
            root, args.scope, args.base, args.shards, args.parallel, mutmut, args.trusted
        )
        score = mutation_result(results, identity, args.scope, args.base)
        write_json(args.report, results)
    else:
        results = read_json(args.report)
        score = mutation.score_report(root, results, args.scope, args.base, args.trusted)
    if args.scope == "full":
        return report_score("Mutation", score.evaluate(minimum), minimum, sys.stdout)
    # A pull request names every mutant left and every exemption in its scope, even when it
    # passes. The exemptions are read from the commit that was scored.
    left = dict(sorted(object_data(results["findings"]).items()))
    exempted = mutation.exemptions(
        root, args.scope, str(args.base), str(results["revision"]), args.trusted
    )
    for name in mutation.unlisted_files(
        root, str(args.base), str(results["revision"]), args.trusted
    ):
        print(f"Mutation: not scored, in no listed folder: {literal(name)}")
    for name, outcome in left.items():
        print(f"Mutation: {outcome}: {name}")
    for line in exempted:
        print(f"Mutation: exempted: {line}")
    if score.total == 0:
        print("Mutation: no eligible mutants in the verified change scope.")
        return 0
    passed, text = score.evaluate(minimum)
    # On a tiny change one mutant can sink the score, so a pull request may leave one mutant
    # in total. An exempted mutant counts, and a timeout or a crash is not a survivor.
    if not passed and not exempted and list(left.values()) == ["survived"]:
        print(
            f"Mutation: {text}, required {minimum}%, but only one mutant survived, which a "
            f"pull request allows. The reviewer checks it: {next(iter(left))} — PASS"
        )
        return 0
    return report_score("Mutation", (passed, text), minimum, sys.stdout)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        return execute(args, Path.cwd().resolve())
    except (EvidenceError, ImportError, OSError, subprocess.CalledProcessError) as error:
        print(f"{args.check}: ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
