"""List the inline suppressions a pull request adds, for its reviewer.

It reads the diff between the merge base and the head from Git objects, with external
diff drivers and text conversion off. It prints each suppression's file, line and kind,
never the line's text, so the reviewer gets structured data rather than the pull
request's words. It reports; it does not fail on a suppression.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

KINDS = {
    "noqa": re.compile(r"#\s*noqa\b", re.IGNORECASE),
    "nosec": re.compile(r"#\s*nosec\b", re.IGNORECASE),
    "type-ignore": re.compile(r"#\s*type:\s*ignore\b"),
    "pyright-ignore": re.compile(r"#\s*pyright:\s*ignore\b"),
    "no-cover": re.compile(r"pragma:\s*no\s*cover\b", re.IGNORECASE),
    "no-mutate": re.compile(r"pragma:\s*no\s*mutate\b", re.IGNORECASE),
    "gitleaks-allow": re.compile(r"gitleaks:allow\b", re.IGNORECASE),
}
HUNK = re.compile(rb"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
ESCAPES = {
    ord("a"): 7, ord("b"): 8, ord("t"): 9, ord("n"): 10, ord("v"): 11, ord("f"): 12,
    ord("r"): 13, ord('"'): 34, ord("\\"): 92,
}  # fmt: skip


def unquote(name: bytes) -> bytes:
    """Undo Git's C-style quoting of a path, which it uses for tabs, quotes and the like."""
    if len(name) < 2 or not (name.startswith(b'"') and name.endswith(b'"')):
        return name
    body, out, index = name[1:-1], bytearray(), 0
    while index < len(body):
        byte = body[index]
        if byte != ord("\\"):
            out.append(byte)
            index += 1
            continue
        code = body[index + 1 : index + 4]
        octal = len(code) == 3 and all(ord("0") <= digit <= ord("7") for digit in code)
        if octal and int(code, 8) <= 0xFF:
            out.append(int(code, 8))
            index += 4
        elif code[:1] and code[0] in ESCAPES:
            out.append(ESCAPES[code[0]])
            index += 2
        else:
            raise ValueError("The diff has a malformed quoted path.")
    return bytes(out)


def new_path(name: bytes) -> str | None:
    """Return the new side's path from a ``+++`` header, or None for a deleted file.

    Git ends the header with a tab when the name holds a space. A tab in the name itself
    is always quoted, so a trailing tab is never part of the path.
    """
    name = unquote(name.removesuffix(b"\t"))
    if not name.startswith(b"b/"):
        return None
    return name[2:].decode("utf-8", "replace")


def added(diff: bytes) -> list[tuple[str, int, str]]:
    """Return (path, line, kind) for each suppression on an added line.

    Inside a hunk it counts the lines the hunk header announces, so an added line that
    happens to look like a file header is still read as content.
    """
    found: list[tuple[str, int, str]] = []
    path: str | None = None
    line = old_left = new_left = 0
    for raw in diff.split(b"\n"):
        if old_left or new_left:
            if raw.startswith(b"+") and new_left:
                if path is not None:
                    text = raw[1:].decode("utf-8", "replace")
                    found.extend(
                        (path, line, kind) for kind, rule in KINDS.items() if rule.search(text)
                    )
                line += 1
                new_left -= 1
            elif raw.startswith(b"-") and old_left:
                old_left -= 1
            elif raw.startswith(b" ") and old_left and new_left:
                line += 1
                old_left -= 1
                new_left -= 1
            elif not raw.startswith(b"\\"):  # "\ No newline at end of file" is not a line.
                raise ValueError("The diff ended a hunk early.")
            continue
        if raw.startswith(b"+++ "):
            path = new_path(raw[4:])
            continue
        hunk = HUNK.match(raw)
        if hunk:
            old_count, start, new_count = hunk.groups()
            old_left = 1 if old_count is None else int(old_count)
            new_left = 1 if new_count is None else int(new_count)
            line = int(start)
    return found


def diff(repository: Path, base: str, head: str, env: Mapping[str, str]) -> bytes:
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError("Base and head must be full commit SHAs.")
    return subprocess.run(
        (
            "git",
            "--git-dir",
            str(repository),
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            "-U0",
            base,
            head,
        ),
        env=dict(env),
        check=True,
        capture_output=True,
    ).stdout


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="suppressions")
    parser.add_argument("--git-dir", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    source = os.environ if environ is None else environ
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HOME": os.devnull,
        "PATH": source.get("PATH", os.defpath),
    }
    try:
        found = added(diff(args.git_dir, args.base, args.head, env))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Suppression listing failed: {error}", file=sys.stderr)
        return 1
    report = [{"path": path, "line": line, "kind": kind} for path, line, kind in found]
    args.report.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(f"New suppressions: {len(report)}")
    for path, line, kind in found:
        print(f"{json.dumps(path)}:{line} {kind}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
