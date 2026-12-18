"""Run separately reportable CI checks through one Python entry point."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from . import mutation
from .config import read_env, validate_runner
from .evidence import (
    EvidenceError,
    Identity,
    coverage_counts,
    coverage_result,
    mutation_result,
    read_json,
    write_json,
)
from .workspace import checkout_identity, git, snapshot

COVERAGE_MIN = 90
MUTATION_MIN = 85
GITLEAKS_VERSION = "8.30.1"
PYTHON_CHECKS = {
    "lint": ("ruff", "check", "."),
    "format": ("ruff", "format", "--check", "."),
    "type": ("mypy",),
    "static-analysis": ("bandit", "-r", "src", "install", "--severity-level", "medium"),
}


def python(*args: str, directory: Path, env: dict[str, str] | None = None) -> int:
    command = (sys.executable, "-m", *args)
    return subprocess.run(command, cwd=directory, env=env, check=False).returncode


def unit(root: Path, report: Path, identity: Identity) -> int:
    report.unlink(missing_ok=True)
    with TemporaryDirectory(prefix="engsys-coverage-") as directory:
        raw = Path(directory) / "coverage.json"
        env = os.environ | {"COVERAGE_FILE": str(Path(directory) / ".coverage")}
        code = python("coverage", "run", "-m", "pytest", directory=root, env=env)
        if code not in (0, 1):
            return code
        try:
            if python("coverage", "json", "-o", str(raw), directory=root, env=env):
                raise EvidenceError("coverage.py did not export a report.")
            counts = coverage_counts(read_json(raw))
            write_json(
                report,
                {
                    "schema": "engsys-coverage/1",
                    "identity": asdict(identity),
                    "covered": counts.matched,
                    "total": counts.total,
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
    command = ("gitleaks", "--redact=100", "--no-banner", "--ignore-gitleaks-allow")
    with TemporaryDirectory(prefix="engsys-scan-") as directory:
        snapshot(root, Path(directory))
        status = subprocess.run((*command, "dir", directory), check=False).returncode
    if status:
        return status
    if git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise EvidenceError("Secret scanning requires a full Git history.")
    if not git(root, "rev-list", "--all", "--max-count=1"):
        return 0
    return subprocess.run((*command, "git", "--log-opts=--all", str(root)), check=False).returncode


def report_score(label: str, outcome: tuple[bool, str], minimum: int, stream: TextIO) -> int:
    passed, score = outcome
    print(f"{label}: {score}, required {minimum}% — {'PASS' if passed else 'FAIL'}", file=stream)
    return 0 if passed else 1


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="engsys")
    commands = parser.add_subparsers(dest="check", required=True)
    for name in (*PYTHON_CHECKS, "secret-scan", "dependency-audit"):
        commands.add_parser(name)
    for name in ("unit", "coverage", "mutation-score"):
        commands.add_parser(name).add_argument("--report", type=Path, required=True)
    mutants = commands.add_parser("mutation")
    mutants.add_argument("--report", type=Path, required=True)
    mutants.add_argument("--scope", choices=("full", "files", "functions"), default="full")
    mutants.add_argument("--base")
    mutants.add_argument("--shards", type=int, default=1)
    mutants.add_argument("--parallel", type=int, default=1)
    config = commands.add_parser("config")
    config.add_argument("--env-file", type=Path)
    config.add_argument("--example", action="store_true")
    return parser.parse_args(argv)


def execute(args: argparse.Namespace, root: Path) -> int:
    if args.check in PYTHON_CHECKS:
        return python(*PYTHON_CHECKS[args.check], directory=root)
    if args.check == "dependency-audit":
        return audit_dependencies(root)
    if args.check == "config":
        checkout = Path(__file__).resolve().parents[2]
        path = args.env_file or checkout / (".env.example" if args.example else ".env")
        validate_runner(read_env(path, example=args.example))
        print("Runner settings: PASS")
        return 0
    if args.check == "secret-scan":
        return scan_secrets(root)
    if args.check == "unit":
        return unit(root, args.report.resolve(), checkout_identity(root))
    if args.check == "coverage":
        score = coverage_result(args.report, checkout_identity(root)).evaluate(COVERAGE_MIN)
        return report_score("Coverage", score, COVERAGE_MIN, sys.stdout)
    if args.check == "mutation":
        args.report.unlink(missing_ok=True)
        results = mutation.run(root, args.scope, args.base, args.shards, args.parallel, mutmut)
        checked = mutation_result(results)
        write_json(args.report, results)
        if args.scope != "full" and checked.total == 0:
            print("Mutation: no eligible mutants in the verified change scope.")
            return 0
    score = mutation_result(read_json(args.report)).evaluate(MUTATION_MIN)
    return report_score("Mutation", score, MUTATION_MIN, sys.stdout)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        return execute(args, Path.cwd().resolve())
    except (EvidenceError, ImportError, OSError, subprocess.CalledProcessError) as error:
        print(f"{args.check}: ERROR: {error}", file=sys.stderr)
        return 2
