"""Run one data check over a directory of files, with tools and settings from a trusted tree.

The data-only lane and the default branch's data checks both call this from the default
branch's checkout: ``python3 -I trusted/ci/data_lane.py <check> ...``. Every tool comes
from the trusted tools' environment and every setting from the trusted tree; the
checked files are only read. A check never installs or imports the checked code.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

CHECKS = ("lint", "format", "static-analysis", "dependency-audit", "secret-scan")
SOURCES = ("src", "install", "ci")
GITLEAKS_VERSION = "8.30.1"
GITLEAKS_POLICY = "[extend]\nuseDefault = true\n"
# Location and test only: Bandit's default report prints the source line, and some of its
# messages quote a literal from it, such as a suspected password.
BANDIT_TEMPLATE = "{relpath}:{line}: {test_id} [{severity}]"
RANGE = re.compile(r"[0-9a-f]{40}\.\.[0-9a-f]{40}", re.ASCII)
Run = Callable[[Sequence[str], Path], int]


class LaneError(Exception):
    """The check cannot run safely."""


def run(command: Sequence[str], cwd: Path) -> int:
    return subprocess.run(tuple(command), cwd=cwd, check=False).returncode


def run_without_warnings(command: Sequence[str], cwd: Path) -> int:
    """Run a tool whose warnings can quote the subject's comments, and count them instead."""
    done = subprocess.run(tuple(command), cwd=cwd, check=False, stderr=subprocess.PIPE)
    lines = len(done.stderr.splitlines())
    if lines:
        name = Path(command[0]).name
        print(
            f"{name} wrote {lines} warning lines, hidden as they can quote the subject.",
            file=sys.stderr,
        )
    return done.returncode


def tool(tools: Path, name: str) -> str:
    path = tools / name
    if not path.is_file():
        raise LaneError(f"The trusted tools are not installed: {name} is missing.")
    return str(path)


def gitleaks_version(gitleaks: str, environ: Mapping[str, str]) -> str:
    return subprocess.check_output(
        (gitleaks, "version"), text=True, env={"PATH": environ.get("PATH", os.defpath)}
    ).strip()


def secret_scan(
    gitleaks: str,
    subject: Path,
    git_dir: Path | None,
    log_range: str | None,
    execute: Run,
    version: str,
) -> int:
    """Scan the files, then the history if given; fail if either scan finds anything.

    Both scans always run, so one report shows every finding. The history scan includes
    each merge's changes against its first parent, which plain ``git log -p`` omits.
    """
    if version != GITLEAKS_VERSION:
        raise LaneError(f"Install gitleaks {GITLEAKS_VERSION} before scanning.")
    if (git_dir is None) != (log_range is None):
        raise LaneError("Give both --git-dir and --range, or neither.")
    if log_range is not None and log_range != "--all" and not RANGE.fullmatch(log_range):
        raise LaneError("--range must be base..head as full SHAs, or --all.")
    with TemporaryDirectory(prefix="engsys-secrets-") as directory:
        policy = Path(directory) / "policy.toml"
        policy.write_text(GITLEAKS_POLICY, encoding="utf-8")
        common = (
            gitleaks,
            "--redact=100",
            "--no-banner",
            "--ignore-gitleaks-allow",
            "--config",
            str(policy),
            "--gitleaks-ignore-path",
            directory,
        )
        status = execute((*common, "dir", str(subject)), subject)
        if git_dir is None:
            return status
        options = f"--log-opts=--diff-merges=first-parent {log_range}"
        history = execute((*common, "git", options, str(git_dir.resolve())), subject)
        return status or history


def command(check: str, trusted: Path, tools: Path, subject: Path) -> tuple[str, ...]:
    settings = trusted / "ci"
    if check == "lint":
        return (
            tool(tools, "ruff"),
            "check",
            "--config",
            str(settings / "ruff.toml"),
            "--no-cache",
            "--no-respect-gitignore",
            "--output-format",
            "concise",
            ".",
        )
    if check == "format":
        return (
            tool(tools, "ruff"),
            "format",
            "--check",
            "--config",
            str(settings / "ruff.toml"),
            "--no-cache",
            "--no-respect-gitignore",
            ".",
        )
    if check == "static-analysis":
        present = [name for name in SOURCES if (subject / name).is_dir()]
        if not present:
            raise LaneError("No source directories to analyse.")
        return (
            tool(tools, "bandit"),
            "--ini",
            str(settings / "bandit.ini"),
            "-r",
            *present,
            "--severity-level",
            "medium",
            "--quiet",
            "--format",
            "custom",
            "--msg-template",
            BANDIT_TEMPLATE,
        )
    if check == "dependency-audit":
        return (
            sys.executable,
            "-I",
            str(settings / "lock_audit.py"),
            "--lock",
            str(subject / "uv.lock"),
            "--pip-audit",
            tool(tools, "pip-audit"),
        )
    raise LaneError(f"Unknown check {check}.")


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    execute: Run = run,
    version: Callable[[str, Mapping[str, str]], str] = gitleaks_version,
    quiet: Run = run_without_warnings,
) -> int:
    parser = argparse.ArgumentParser(prog="data_lane")
    parser.add_argument("check", choices=CHECKS)
    parser.add_argument("--trusted", type=Path, required=True)
    parser.add_argument("--tools", type=Path, required=True, help="the trusted tools' bin dir")
    parser.add_argument("--subject", type=Path, required=True)
    parser.add_argument("--git-dir", type=Path)
    parser.add_argument("--range")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    try:
        trusted, subject = args.trusted.resolve(), args.subject.resolve()
        if not subject.is_dir():
            raise LaneError("The subject directory does not exist.")
        tools = args.tools.resolve()
        if args.check == "secret-scan":
            gitleaks = tool(tools, "gitleaks")
            return secret_scan(
                gitleaks, subject, args.git_dir, args.range, execute, version(gitleaks, environ)
            )
        if args.check == "static-analysis":
            execute = quiet
        return execute(command(args.check, trusted, tools, subject), subject)
    except (LaneError, OSError, subprocess.CalledProcessError) as error:
        print(f"{args.check}: ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
