"""Select changed Python functions without relying on patch line-number heuristics.

A pull request's mutation scope is its diff and never more. A change to the tests, the
test settings or the lockfile adds no mutants, a deleted file has none, and an import
line adds nothing. A function that changed, or only lost lines, is in scope. When a
module's own code outside its functions changed, the one file is the limit, and the
scope gives the reason. The release's full run scores every mutant of every file.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tomllib
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path, PurePosixPath

from .evidence import EvidenceError
from .workspace import git

SETTINGS_FILE = "ci/engsys.toml"
Function = ast.FunctionDef | ast.AsyncFunctionDef
Symbols = dict[tuple[str, str], str]
# For each changed file: its changed functions, or why the whole file is in scope.
Selection = dict[Path, set[tuple[str, str]] | str]
PRAGMA = re.compile(rb"no\s*mutate", re.IGNORECASE)


@dataclass(frozen=True)
class Settings:
    """What a repository scores, and what the mutation engine needs to run its tests."""

    source_folders: tuple[Path, ...]
    test_folders: tuple[Path, ...]
    also_copy: tuple[Path, ...]


def setting_paths(key: str, value: object) -> tuple[Path, ...]:
    """Return a setting's paths, each inside the repository and written in its plain form."""
    if not isinstance(value, list) or not value:
        raise EvidenceError(f"{SETTINGS_FILE}: {key} must be a list with at least one path.")
    for item in value:
        plain = isinstance(item, str) and item != "." and item == PurePosixPath(item).as_posix()
        if not plain or item.startswith("/") or ".." in item.split("/"):
            raise EvidenceError(
                f"{SETTINGS_FILE}: {key} must name paths inside the repository, not {item!r}."
            )
    if len(set(value)) != len(value):
        raise EvidenceError(f"{SETTINGS_FILE}: {key} names a path twice.")
    return tuple(Path(item) for item in value)


def read_settings(source: bytes) -> Settings:
    """Read the settings file, and fail on anything missing, empty, invalid or unknown."""
    try:
        data = tomllib.loads(source.decode("utf-8"))
    except ValueError as error:
        raise EvidenceError(f"{SETTINGS_FILE} is not valid TOML.") from error
    table = data.get("mutation")
    keys = ("source_folders", "test_folders", "also_copy")
    if set(data) != {"mutation"} or not isinstance(table, dict) or set(table) != set(keys):
        raise EvidenceError(f"{SETTINGS_FILE} needs one [mutation] table with {', '.join(keys)}.")
    settings = Settings(*(setting_paths(key, table[key]) for key in keys))
    for one, two in combinations((*settings.source_folders, *settings.test_folders), 2):
        if one == two or one in two.parents or two in one.parents:
            raise EvidenceError(f"{SETTINGS_FILE}: the folders {one} and {two} overlap.")
    return settings


def checkout_settings(checkout: Path) -> Settings:
    """Read the settings file of a checkout or a snapshot."""
    try:
        source = (checkout / SETTINGS_FILE).read_bytes()
    except OSError as error:
        raise EvidenceError(f"{SETTINGS_FILE} is missing or unreadable.") from error
    return read_settings(source)


def inside(path: Path, folders: tuple[Path, ...]) -> bool:
    return any(folder in path.parents for folder in folders)


def engine_lines(source: bytes) -> set[int]:
    """Return the lines that exemption comments cover, as the mutation engine reads them.

    A range or a block can cover a function from a comment outside it.
    """
    if not PRAGMA.search(source):
        return set()
    # The engine is an optional dependency, which only a file with an exemption needs.
    import libcst as cst
    from mutmut.mutation.pragma_handling import PragmaVisitor

    try:
        # The engine reads a file as UTF-8, whatever encoding it declares.
        text = io.TextIOWrapper(io.BytesIO(source), encoding="utf-8").read()
        visitor = PragmaVisitor("source")
        cst.MetadataWrapper(cst.parse_module(text)).visit(visitor)
    except Exception as error:  # noqa: BLE001 - any failure to read leaves the lines unknown
        raise EvidenceError("The engine cannot read the exemption comments.") from error
    return visitor.no_mutate_lines | visitor.ignore_node_lines


def module_functions(source: bytes) -> tuple[Symbols, str]:
    """Return mutable units and the remaining module structure independently."""
    units, structure, _ = module_units(source)
    return units, structure


def exemption_marks(source: bytes) -> Symbols:
    """Return each function's exemption comments and the lines that they cover in it."""
    return module_units(source)[2]


def module_units(source: bytes) -> tuple[Symbols, str, Symbols]:
    """Return the units, the module structure, and each unit's exemption marks."""
    tree = ast.parse(source)
    lines = source.splitlines()
    covered = engine_lines(source)
    codes = [line.partition(b"#")[0].strip() for line in lines]
    units: Symbols = {}
    marks: Symbols = {}

    def record(owner: str, function: Function) -> None:
        key = (owner, function.name)
        if key in units:
            raise EvidenceError("Ambiguous function identity.")
        # The tree omits comments, so a unit also carries the exemptions inside it.
        start, end = function.lineno, function.end_lineno or function.lineno
        # A comment's place is the code line that it is on or before, and which one of the
        # function's lines like it that is. So a new line elsewhere moves no comment.
        exempt = []
        for index in range(start - 1, end):
            if PRAGMA.search(lines[index]):
                at = next(number for number in range(index, end) if codes[number])
                place = codes[start - 1 : at].count(codes[at])
                # The indentation stays: it decides what a block comment covers.
                exempt.append((lines[index].rstrip(), codes[at], place))
        # A range or a block that starts outside the function can still cover it.
        marks[key] = repr(exempt) + repr(start in covered)
        units[key] = ast.dump(function) + marks[key]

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
    return units, ast.dump(tree), marks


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


def changed_sources(
    root: Path, base: str, head: str, scope: str, folders: tuple[Path, ...]
) -> Selection:
    """Return the changed source files and what of each is in scope."""
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise EvidenceError("Scoped mutation requires a full base commit SHA.")
    git(root, "merge-base", "--is-ancestor", base, head)
    entries = (
        git(
            root,
            "--literal-pathspecs",  # A folder name never acts as a pattern.
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base,
            head,
            "--",
            *(path.as_posix() for path in folders),
        )
        .rstrip(b"\0")
        .split(b"\0")
    )
    if entries == [b""]:
        return {}

    selected: Selection = {}
    for status, encoded in zip(entries[::2], entries[1::2], strict=True):
        path = Path(os.fsdecode(encoded))
        if path.suffix != ".py" or status == b"D" or path.name == "conftest.py":
            continue  # A deleted file has no mutants, and a conftest.py is test setup.
        if scope == "files":
            selected[path] = "the scope is changed files"
        elif status != b"M":
            selected[path] = "the file is new"
        else:
            before = git(root, "show", f"{base}:{path.as_posix()}")
            after = git(root, "show", f"{head}:{path.as_posix()}")
            selected[path] = changed_functions(before, after)
    return selected
