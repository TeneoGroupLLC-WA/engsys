"""Select changed Python functions without relying on patch line-number heuristics."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from .evidence import EvidenceError
from .workspace import git

SOURCE_DIRS = (Path("src/engsys"), Path("install"), Path("ci"))
Function = ast.FunctionDef | ast.AsyncFunctionDef
Symbols = dict[tuple[str, str], str]
PRAGMA = re.compile(rb"no\s*mutate", re.IGNORECASE)
# Changes to these widen a diff run to every source. A change to a test file does not:
# it can only weaken the tests of code it does not touch, and the release's full run
# catches that by comparing each unchanged mutant with the last release.
WIDENING = (
    ":(glob)**/conftest.py",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    ".env.example",
)


def module_functions(source: bytes) -> tuple[Symbols, str]:
    """Return mutable units and the remaining module structure independently."""
    tree = ast.parse(source)
    lines = source.splitlines()
    units: Symbols = {}

    def record(owner: str, function: Function) -> None:
        key = (owner, function.name)
        if key in units:
            raise EvidenceError("Ambiguous function identity.")
        # The tree omits comments, so a unit also carries the exemptions inside it.
        start, end = function.lineno, function.end_lineno or function.lineno
        exempt = [
            (number - start, lines[number - 1].strip())
            for number in range(start, end + 1)
            if PRAGMA.search(lines[number - 1])
        ]
        units[key] = ast.dump(function) + repr(exempt)

    body = []
    for node in tree.body:
        if isinstance(node, Function):
            record("", node)
            continue
        if isinstance(node, ast.ClassDef):
            members = []
            for member in node.body:
                if isinstance(member, Function):
                    record(node.name, member)
                else:
                    members.append(member)
            node.body = members
        body.append(node)
    tree.body = body
    return units, ast.dump(tree)


def pragma_lines(source: bytes) -> list[bytes]:
    """Return the lines that exempt code from mutation, which the syntax tree omits."""
    return sorted(line.strip() for line in source.splitlines() if PRAGMA.search(line))


def changed_functions(before: bytes, after: bytes) -> set[tuple[str, str]] | None:
    """Return changed function keys, or None when the whole module is in scope."""
    if pragma_lines(before) != pragma_lines(after):
        return None  # A changed exemption changes the population without changing the tree.
    try:
        old, old_structure = module_functions(before)
        new, new_structure = module_functions(after)
    except (SyntaxError, ValueError):
        return None
    if old_structure != new_structure or old.keys() - new.keys():
        return None
    return {key for key, value in new.items() if old.get(key) != value}


def changed_sources(
    root: Path, base: str, head: str, scope: str
) -> dict[Path, set[tuple[str, str]] | None] | None:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise EvidenceError("Scoped mutation requires a full base commit SHA.")
    git(root, "merge-base", "--is-ancestor", base, head)
    if git(
        root,
        "diff",
        "--name-only",
        base,
        head,
        "--",
        *WIDENING,
    ):
        return None  # A change to the test setup or the settings can change any mutant's result.
    entries = (
        git(
            root,
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base,
            head,
            "--",
            *(path.as_posix() for path in SOURCE_DIRS),
        )
        .rstrip(b"\0")
        .split(b"\0")
    )
    if entries == [b""]:
        return {}

    selected: dict[Path, set[tuple[str, str]] | None] = {}
    for status, encoded in zip(entries[::2], entries[1::2], strict=True):
        path = Path(os.fsdecode(encoded))
        if path.suffix != ".py":
            continue
        if status == b"D":
            return None
        if status != b"M" or scope == "files":
            selected[path] = None
        else:
            before = git(root, "show", f"{base}:{path.as_posix()}")
            after = git(root, "show", f"{head}:{path.as_posix()}")
            selected[path] = changed_functions(before, after)
    return selected
