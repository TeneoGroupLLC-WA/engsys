"""The script that copies engsys into another repository, run against a local Git repository."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from engsys import sync

FIRST = {"LICENSE": "free\n", "src/engsys/sync.py": "one\n", "old/deep/gone.py": "gone\n"}


class Upstream:
    """A stand-in for the engsys repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=Example", "-c", "user.email=example@example.com")
        command = ("git", "-C", str(self.path), *identity, "-c", "commit.gpgsign=false", *args)
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str], listed: str | None = None) -> str:
        """Commit the files and a list that names them, or the given text as the list."""
        text = f"files = {json.dumps(list(files))}\n" if listed is None else listed
        for name, content in {**files, sync.FILE_LIST: text}.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "--message=change")
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path: Path) -> Upstream:
    return Upstream(tmp_path / "upstream")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "repository"
    path.mkdir()
    return path


def run(root: Path, upstream: Upstream, ref: str = "main", force: bool = False) -> str:
    return sync.sync(root, ".engsys", str(upstream.path), ref, force)


def tree(folder: Path) -> dict[str, str]:
    found = (path for path in folder.rglob("*") if path.is_file())
    return {path.relative_to(folder).as_posix(): path.read_text("utf-8") for path in found}


def copied(folder: Path) -> dict[str, str]:
    files = tree(folder)
    files.pop(sync.MANIFEST)
    return files


def test_first_copy_writes_the_listed_files_and_the_manifest(
    root: Path, upstream: Upstream
) -> None:
    (upstream.path / "unlisted.py").write_text("private", encoding="utf-8")
    commit = upstream.commit(FIRST)

    assert run(root, upstream) == f".engsys is at engsys {commit}: 3 written, 0 removed."

    assert copied(root / ".engsys") == FIRST
    hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in FIRST.items()}
    manifest = (root / ".engsys/manifest.json").read_text("utf-8")
    expected = json.dumps({"commit": commit, "files": hashes}, indent=2, sort_keys=True)
    assert manifest == expected + "\n"
    assert [path.name for path in root.iterdir()] == [".engsys"]


def test_update_adds_changes_and_removes_files(root: Path, upstream: Upstream) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    (root / ".engsys/own.txt").write_text("mine", encoding="utf-8")
    second = {"LICENSE": "free\n", "src/engsys/sync.py": "two\n", "new.py": "new\n"}
    commit = upstream.commit(second)

    assert run(root, upstream) == f".engsys is at engsys {commit}: 2 written, 1 removed."

    assert copied(root / ".engsys") == {**second, "own.txt": "mine"}
    assert not (root / ".engsys/old").exists()
    assert run(root, upstream) == f".engsys is at engsys {commit}: 0 written, 0 removed."


def test_update_removes_a_file_that_is_already_gone(root: Path, upstream: Upstream) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    (root / ".engsys/old/deep/gone.py").unlink()
    (root / ".engsys/old/deep").rmdir()
    upstream.commit({"LICENSE": "free\n"})

    run(root, upstream)

    assert copied(root / ".engsys") == {"LICENSE": "free\n"}


def test_executable_file_is_copied(root: Path, upstream: Upstream) -> None:
    upstream.commit({"tool.py": "run\n"})
    upstream.git("update-index", "--chmod=+x", "tool.py")
    upstream.git("commit", "--quiet", "--message=executable")
    assert upstream.git("ls-tree", "HEAD", "tool.py").startswith("100755 ")

    run(root, upstream)

    assert copied(root / ".engsys") == {"tool.py": "run\n"}


def test_removal_keeps_a_folder_that_still_has_files(root: Path, upstream: Upstream) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    (root / ".engsys/old/own.txt").write_text("mine", encoding="utf-8")
    upstream.commit({"LICENSE": "free\n"})

    run(root, upstream)

    assert copied(root / ".engsys") == {"LICENSE": "free\n", "old/own.txt": "mine"}
    assert not (root / ".engsys/old/deep").exists()


@pytest.mark.parametrize("kind", ["branch", "v1", "annotated", "sha"])
def test_ref_resolves_to_its_commit(root: Path, upstream: Upstream, kind: str) -> None:
    pinned = upstream.commit(FIRST)
    upstream.git("branch", "branch")
    upstream.git("tag", "v1")
    upstream.git("tag", "--annotate", "--message=release", "annotated")
    upstream.commit({"LICENSE": "later\n"})

    run(root, upstream, pinned if kind == "sha" else kind)

    assert json.loads((root / ".engsys/manifest.json").read_text("utf-8"))["commit"] == pinned
    assert copied(root / ".engsys") == FIRST


@pytest.mark.parametrize("name", ["LICENSE", "old/deep/gone.py"])
def test_edited_file_stops_the_update_unless_forced(
    root: Path, upstream: Upstream, name: str
) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    (root / ".engsys" / name).write_text("edited", encoding="utf-8")
    before = tree(root / ".engsys")
    second = {"LICENSE": "paid\n", "src/engsys/sync.py": "two\n"}
    upstream.commit(second)

    with pytest.raises(sync.SyncError, match=f"not as engsys left them: {name}. Use --force"):
        run(root, upstream)
    assert tree(root / ".engsys") == before

    run(root, upstream, force=True)
    assert copied(root / ".engsys") == second


def test_every_edited_file_is_named_and_force_is_off_by_default(
    root: Path, upstream: Upstream
) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    for name in ("LICENSE", "old/deep/gone.py"):
        (root / ".engsys" / name).write_text("edited", encoding="utf-8")

    with pytest.raises(sync.SyncError, match=r"left them: LICENSE, old/deep/gone\.py\. Use"):
        sync.sync(root, ".engsys", str(upstream.path), "main")


def test_new_file_does_not_replace_the_repositorys_own(root: Path, upstream: Upstream) -> None:
    upstream.commit({"LICENSE": "free\n"})
    run(root, upstream)
    (root / ".engsys/new.py").write_text("mine", encoding="utf-8")
    upstream.commit({"LICENSE": "free\n", "new.py": "theirs"})

    with pytest.raises(sync.SyncError, match="left them: new.py"):
        run(root, upstream)
    assert (root / ".engsys/new.py").read_text("utf-8") == "mine"


def test_deleted_file_comes_back(root: Path, upstream: Upstream) -> None:
    upstream.commit(FIRST)
    run(root, upstream)
    (root / ".engsys/LICENSE").unlink()

    run(root, upstream)

    assert copied(root / ".engsys") == FIRST


def test_edit_that_equals_the_new_version_is_not_a_conflict(root: Path, upstream: Upstream) -> None:
    upstream.commit({"LICENSE": "free\n"})
    run(root, upstream)
    (root / ".engsys/LICENSE").write_text("paid\n", encoding="utf-8")
    upstream.commit({"LICENSE": "paid\n"})

    assert "0 written" in run(root, upstream)


def test_folder_that_it_did_not_create_needs_force(root: Path, upstream: Upstream) -> None:
    upstream.commit({"LICENSE": "free\n"})
    (root / ".engsys").mkdir()
    (root / ".engsys/own.txt").write_text("mine", encoding="utf-8")

    with pytest.raises(sync.SyncError, match=r"\.engsys has files but no manifest\.json"):
        run(root, upstream)
    assert tree(root / ".engsys") == {"own.txt": "mine"}

    run(root, upstream, force=True)
    assert copied(root / ".engsys") == {"LICENSE": "free\n", "own.txt": "mine"}


def test_empty_folder_needs_no_force(root: Path, upstream: Upstream) -> None:
    upstream.commit({"LICENSE": "free\n"})
    (root / ".engsys").mkdir()
    run(root, upstream)
    assert copied(root / ".engsys") == {"LICENSE": "free\n"}


UNSAFE = ["", ".", "..", "/", "/etc/x", "//x", "../x", "a/../x", "a//b", "a/", "./a", "a\\b"]
UNSAFE += ["C:x", "a\0b", ".git/config", "a/.GIT/hooks/x"]


@pytest.mark.parametrize("name", [*UNSAFE, None, 3])
def test_unsafe_path_is_refused(name: object) -> None:
    with pytest.raises(sync.SyncError, match="is not a plain path below the folder"):
        sync.safe(name)


@pytest.mark.parametrize("name", ["a", "a/b.py", ".engsys", ".gitignore", "a/..b"])
def test_plain_path_is_accepted(name: str) -> None:
    assert sync.safe(name) == name


def test_unsafe_folder_is_refused(root: Path, upstream: Upstream) -> None:
    with pytest.raises(sync.SyncError, match="is not a plain path"):
        sync.sync(root, "../other", str(upstream.path), "main", True)


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        ('files = ["../escape"]', "is not a plain path"),
        ('files = ["LICENSE", "manifest.json"]', "may not list manifest.json"),
        ('files = ["missing.py"]', "has no regular file missing.py"),
        ('files = ["src"]', "has no regular file src"),
        ('files = ["link"]', "has no regular file link"),
        ("files = []", "lists no files"),
        ('files = "LICENSE"', "lists no files"),
        ("", "lists no files"),
        ("files = [", "unreadable src/engsys/sync-files.toml"),
    ],
)
def test_bad_list_changes_nothing(
    root: Path, upstream: Upstream, listed: str, message: str
) -> None:
    (upstream.path / "link").symlink_to("LICENSE")
    upstream.commit({"LICENSE": "free\n", "manifest.json": "{}"}, listed)

    with pytest.raises(sync.SyncError, match=message):
        run(root, upstream, force=True)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("link", [".engsys", ".engsys/src", ".engsys/src/engsys/sync.py"])
def test_symbolic_link_is_refused_even_with_force(
    root: Path, upstream: Upstream, tmp_path: Path, link: str
) -> None:
    upstream.commit(FIRST)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / link).parent.mkdir(parents=True, exist_ok=True)
    (root / link).symlink_to(outside)

    with pytest.raises(sync.SyncError, match=f"^{link} is a symbolic link"):
        run(root, upstream, force=True)
    assert list(outside.iterdir()) == []


def test_file_and_folder_in_the_way_are_refused(root: Path, upstream: Upstream) -> None:
    upstream.commit(FIRST)
    (root / ".engsys/LICENSE").mkdir(parents=True)
    with pytest.raises(sync.SyncError, match=r"^\.engsys/LICENSE is in the way of"):
        run(root, upstream, force=True)
    (root / ".engsys/LICENSE").rmdir()
    (root / ".engsys/src").write_text("mine", encoding="utf-8")
    with pytest.raises(sync.SyncError, match=r"^\.engsys/src is in the way of"):
        run(root, upstream, force=True)


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        "{}",
        '{"files": []}',
        '{"files": {"../../victim": "%s"}}' % ("0" * 64),
        '{"files": {"manifest.json": "%s"}}' % ("0" * 64),
        '{"files": {"LICENSE": "short"}}',
        '{"files": {"LICENSE": 3}}',
    ],
)
def test_damaged_manifest_is_refused_even_with_force(
    root: Path, upstream: Upstream, text: str
) -> None:
    (root / ".engsys").mkdir()
    (root / ".engsys/manifest.json").write_text(text, encoding="utf-8")
    with pytest.raises(sync.SyncError, match="is damaged. Restore it from Git"):
        run(root, upstream, force=True)


def test_source_is_never_read_as_a_git_option(
    root: Path, upstream: Upstream, tmp_path: Path
) -> None:
    upstream.commit(FIRST)
    marker = tmp_path / "marker"

    with pytest.raises(sync.SyncError, match="git fetch failed"):
        sync.sync(root, ".engsys", f"--upload-pack=touch {marker};", str(upstream.path))
    assert not marker.exists()


def test_git_never_asks_for_a_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    alias = 'alias.prompt=!printf %s "$GIT_TERMINAL_PROMPT"'
    assert sync.git(tmp_path, "-c", alias, "prompt") == b"0"


def test_git_error_that_is_not_utf8_is_still_reported(tmp_path: Path) -> None:
    with pytest.raises(sync.SyncError, match="failed: bad \ufffd$"):
        sync.git(tmp_path, "-c", "alias.broken=!printf 'bad \\377' >&2; exit 1 #", "broken")


def test_help_describes_every_option(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as stopped:
        sync.main(["--help"])
    assert stopped.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert " Copy engsys into this repository, or update it. options: " in text
    assert " --ref REF an engsys branch, tag or full commit SHA --folder " in text
    assert " --folder FOLDER the folder, from the current one --source " in text
    assert " --source SOURCE the engsys repository to fetch from --force " in text
    assert text.endswith(" --force replace files that were edited")


def test_command_line_copies_and_reports(
    root: Path,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commit = upstream.commit({"LICENSE": "free\n"})
    monkeypatch.chdir(root)
    monkeypatch.setattr(sync, "SOURCE", str(upstream.path))

    assert sync.main([]) == 0
    assert capsys.readouterr().out == f".engsys is at engsys {commit}: 1 written, 0 removed.\n"

    (root / ".engsys/LICENSE").write_text("edited", encoding="utf-8")
    assert sync.main([]) == 1
    assert capsys.readouterr().err.startswith("sync: These files in .engsys are not")
    assert sync.main(["--force"]) == 0

    others = ["--folder", "tools/engsys", "--source", str(upstream.path), "--ref"]
    assert sync.main([*others, "absent"]) == 1
    assert "sync: git fetch failed: fatal: " in capsys.readouterr().err
    assert sync.main([*others, commit]) == 0
    assert copied(root / "tools/engsys") == {"LICENSE": "free\n"}
