"""Select changed Python functions without relying on patch line-number heuristics.

A pull request's mutation scope is its diff and never more. A change to the tests, the
test settings or the lockfile adds no mutants, a deleted file has none, and an import
line adds nothing. A function that changed, or only lost lines, is in scope. When a
module's own code outside its functions changed, the one file is the limit, and the
scope gives the reason. The release's full run scores every mutant of every file.
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from pathlib import Path

from .evidence import EvidenceError
from .workspace import git

SOURCE_DIRS = (Path("src/engsys"), Path("install"), Path("ci"))
Function = ast.FunctionDef | ast.AsyncFunctionDef
Symbols = dict[tuple[str, str], str]
# For each changed file: its changed functions, or why the whole file is in scope.
Selection = dict[Path, set[tuple[str, str]] | str]
PRAGMA = re.compile(rb"no\s*mutate", re.IGNORECASE)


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
        if isinstance(node, ast.Import | ast.ImportFrom):
            continue  # An import line has no mutants and adds nothing to the scope.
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


def changed_functions(before: bytes, after: bytes) -> set[tuple[str, str]] | str:
    """Return the changed function keys, or the reason that the whole module is in scope.

    A removed function has no mutants left, so it adds nothing.
    """
    if pragma_lines(before) != pragma_lines(after):
        # A changed exemption changes the population without changing the tree.
        return "an exemption comment changed"
    try:
        old, old_structure = module_functions(before)
        new, new_structure = module_functions(after)
    except (SyntaxError, ValueError):
        return "the module does not parse"
    if old_structure != new_structure:
        return "code outside its functions changed"
    return {key for key, value in new.items() if old.get(key) != value}


def changed_sources(root: Path, base: str, head: str, scope: str) -> Selection:
    """Return the changed source files and what of each is in scope."""
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise EvidenceError("Scoped mutation requires a full base commit SHA.")
    git(root, "merge-base", "--is-ancestor", base, head)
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

    selected: Selection = {}
    for status, encoded in zip(entries[::2], entries[1::2], strict=True):
        path = Path(os.fsdecode(encoded))
        if path.suffix != ".py" or status == b"D":
            continue  # A deleted file has no mutants.
        if scope == "files":
            selected[path] = "the scope is changed files"
        elif status != b"M":
            selected[path] = "the file is new"
        else:
            before = git(root, "show", f"{base}:{path.as_posix()}")
            after = git(root, "show", f"{head}:{path.as_posix()}")
            selected[path] = changed_functions(before, after)
    return selected


def added_exemptions(root: Path, base: str, head: str) -> list[str]:
    """Return each exemption comment that the change adds, with its file, for the report."""
    names = git(
        root,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        base,
        head,
        "--",
        *(path.as_posix() for path in SOURCE_DIRS),
    )
    added = []
    for encoded in names.rstrip(b"\0").split(b"\0"):
        path = os.fsdecode(encoded)
        if not path.endswith(".py"):
            continue
        sides = [git(root, "ls-tree", "--name-only", rev, "--", path) for rev in (base, head)]
        before, after = (
            git(root, "show", f"{rev}:{path}") if listed else b""
            for rev, listed in zip((base, head), sides, strict=True)
        )
        new = Counter(pragma_lines(after)) - Counter(pragma_lines(before))
        added += [f"{path}: {line.decode(errors='replace')}" for line in sorted(new.elements())]
    return added
