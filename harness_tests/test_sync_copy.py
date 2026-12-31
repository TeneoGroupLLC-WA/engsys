"""The real list of copied files must give another repository a copy that works on its own.

Mutation runs leave this folder out, because their workspace lacks some of the listed files.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from engsys import sync

ROOT = Path(__file__).resolve().parents[1]


def run(folder: Path, *command: str) -> str:
    done = subprocess.run(command, cwd=folder, capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (0, "")
    return done.stdout


def test_real_list_delivers_a_working_copy(tmp_path: Path) -> None:
    names = tomllib.loads((ROOT / sync.FILE_LIST).read_text("utf-8"))["files"]
    assert {"src/engsys/sync.py", sync.FILE_LIST} <= set(names)
    upstream, repository = tmp_path / "upstream", tmp_path / "repository"
    repository.mkdir()
    for name in names:
        (upstream / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, upstream / name)
    run(upstream, "git", "init", "--quiet", "--initial-branch=main")
    run(upstream, "git", "add", "--all")
    identity = ("-c", "user.name=Example", "-c", "user.email=example@example.com")
    commit = ("-c", "commit.gpgsign=false", "commit", "--quiet", "--message=engsys")
    run(upstream, "git", *identity, *commit)

    sync.sync(repository, ".engsys", str(upstream), "main")

    # The repository's own copy updates itself.
    script = ".engsys/src/engsys/sync.py"
    updated = run(repository, sys.executable, "-B", script, "--source", str(upstream))
    assert updated.endswith("0 written, 0 removed.\n")
    # The copied package imports only what was copied, and finds its own thresholds.
    source = repository / ".engsys/src"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from engsys import cli, gates; "
        "print(cli.__file__, gates.threshold('coverage'))"
    )
    started = run(repository, sys.executable, "-B", "-I", "-c", code, str(source))
    assert started.startswith(str(source))
