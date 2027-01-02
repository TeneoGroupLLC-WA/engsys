"""Fail a pull request that is too large to review well: the size check.

It counts the diff from the merge base to the head, read from Git objects, against the
``[size]`` table of the trusted ``ci/gates.toml``. The rules are in docs/pipeline.md:

- Production lines and production files count only added lines. Tests and docs do not count
  toward them.
- The total counts added and deleted lines.
- A file that is deleted whole, a file that is only moved and a generated file do not count.
  A moved file counts only if it was generated at its old path too.

A file that Git takes for binary cannot hide its lines: unless its content is unchanged, all
its new lines count as added and all its old lines as deleted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
TEST_FOLDERS = ("tests/", "harness_tests/")
LIMITS = ("production_lines", "production_files", "total_lines")


class SizeError(Exception):
    """The size cannot be measured."""


@dataclass(frozen=True)
class Change:
    """One changed file: its paths, which differ only for a move, and its line counts."""

    old: str
    new: str
    added: int
    deleted: int


def settings(path: Path) -> tuple[dict[str, int], frozenset[str]]:
    """Return the limits and the generated files from the trusted settings."""
    try:
        table = tomllib.loads(path.read_text(encoding="utf-8")).get("size")
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise SizeError("The size settings cannot be read.") from error
    if not isinstance(table, dict):
        raise SizeError("The settings have no [size] table.")
    limits: dict[str, int] = {}
    for name in LIMITS:
        value = table.get(name)
        if type(value) is not int or value < 1:
            raise SizeError(f"The size limit {name} must be a whole number above 0.")
        limits[name] = value
    generated = table.get("generated")
    if not isinstance(generated, list) or not all(isinstance(item, str) for item in generated):
        raise SizeError("The size setting generated must be a list of paths.")
    return limits, frozenset(generated)


def count(data: bytes) -> int:
    """The number of lines, with or without a newline at the end."""
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def git(git_dir: Path, env: Mapping[str, str], *args: str) -> bytes:
    try:
        return subprocess.run(
            ("git", "--git-dir", str(git_dir), *args),
            env=dict(env),
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        raise SizeError(f"git {args[0]} failed.") from error


def changes(git_dir: Path, base: str, head: str, env: Mapping[str, str]) -> list[Change]:
    """Return the files changed from base to head, without those deleted whole."""
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise SizeError("Base and head must be full commit SHAs.")
    numstat = git(
        git_dir,
        env,
        "diff",
        "--numstat",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
        "--find-renames",
        "-l0",
        "--diff-filter=d",
        base,
        head,
    )
    # Each record is "added, deleted, path". A move has an empty path and then both names.
    fields = iter(numstat.split(b"\0")[:-1])
    found: list[Change] = []
    for field in fields:
        added, deleted, name = field.split(b"\t", 2)
        pair = (name, name) if name else (next(fields), next(fields))
        old, new = (part.decode("utf-8", "surrogateescape") for part in pair)
        if added == b"-":
            after = git(git_dir, env, "cat-file", "blob", f"{head}:{new}")
            try:
                before = git(git_dir, env, "cat-file", "blob", f"{base}:{old}")
            except SizeError:
                before = b""  # A new file.
            same = before == after
            found.append(
                Change(old, new, 0 if same else count(after), 0 if same else count(before))
            )
            continue
        found.append(Change(old, new, int(added), int(deleted)))
    return found


def production(path: str) -> bool:
    """Whether a path is production code or settings, and not a test or a document."""
    name = PurePosixPath(path)
    if path.startswith(TEST_FOLDERS) or name.name == "conftest.py" or name.suffix == ".md":
        return False
    return not path.startswith("docs/") or name.suffix == ".py"


def measure(found: Sequence[Change], generated: frozenset[str]) -> tuple[dict[str, int], list[str]]:
    """Return the three sizes and the generated files left out of them."""
    sizes = dict.fromkeys(LIMITS, 0)
    left_out: list[str] = []
    for change in found:
        if change.old in generated and change.new in generated:
            left_out.append(change.new)
            continue
        sizes["total_lines"] += change.added + change.deleted
        if change.added and production(change.new):
            sizes["production_lines"] += change.added
            sizes["production_files"] += 1
    return sizes, left_out


def report(sizes: Mapping[str, int], limits: Mapping[str, int], left_out: Sequence[str]) -> int:
    """Print what was measured; return 1 if a limit is passed, otherwise 0."""
    over = []
    for name in LIMITS:
        label = name.replace("_", " ").capitalize()
        print(f"{label}: {sizes[name]} (limit {limits[name]})")
        if sizes[name] > limits[name]:
            over.append(label.lower())
    for path in left_out:
        # Quoted, so a name cannot start a workflow command or a new line.
        print(f"Not counted, generated: {json.dumps(path)}")
    if not over:
        return 0
    print(
        f"Too large: over the limit for {', '.join(over)}. Split the pull request into parts "
        "that each leave main working."
    )
    return 1


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="size")
    parser.add_argument("--git-dir", type=Path, required=True)
    parser.add_argument("--base", required=True, help="the merge base")
    parser.add_argument("--head", required=True)
    parser.add_argument("--settings", type=Path, required=True, help="the trusted gates.toml")
    args = parser.parse_args(argv)
    source = os.environ if environ is None else environ
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "HOME": os.devnull,
        "PATH": source.get("PATH", os.defpath),
    }
    try:
        limits, generated = settings(args.settings)
        found = changes(args.git_dir, args.base, args.head, env)
    except SizeError as error:
        print(f"Size check failed: {error}", file=sys.stderr)
        return 1
    sizes, left_out = measure(found, generated)
    return report(sizes, limits, left_out)


if __name__ == "__main__":
    raise SystemExit(main())
