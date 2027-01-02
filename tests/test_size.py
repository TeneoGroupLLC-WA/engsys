"""The size check counts a pull request's diff against its limits."""

import os
import subprocess

import pytest

from ci import size

LIMITS = {"production_lines": 400, "production_files": 10, "total_lines": 1000}
SETTINGS = """[thresholds]
coverage = 90

[size]
production_lines = 400
production_files = 10
total_lines = 1000
generated = ["uv.lock", "ci/checks/uv.lock"]
"""


def lines(count, word="line"):
    return "".join(f"{word} {number}\n" for number in range(count))


class Repository:
    def __init__(self, root):
        self.root = root / "repository"
        self.root.mkdir()
        self.settings = root / "gates.toml"
        self.settings.write_text(SETTINGS)
        self.git("init", "-q")

    def git(self, *args):
        identity = ("-c", "user.name=CI Fixture", "-c", "user.email=ci@example.invalid")
        return subprocess.run(
            ("git", "-C", str(self.root), *identity, *args),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode() if isinstance(text, str) else text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def arguments(self, base, head):
        return [
            "--git-dir",
            str(self.root / ".git"),
            "--base",
            base,
            "--head",
            head,
            "--settings",
            str(self.settings),
        ]


def check(tmp_path, capsys, before, after):
    repository = Repository(tmp_path)
    base = repository.commit(before)
    head = repository.commit(after)
    status = size.main(repository.arguments(base, head))
    return status, capsys.readouterr().out.splitlines()


def sizes(production_lines, production_files, total_lines):
    return [
        f"Production lines: {production_lines} (limit 400)",
        f"Production files: {production_files} (limit 10)",
        f"Total lines: {total_lines} (limit 1000)",
    ]


def too_large(names):
    return (
        f"Too large: over the limit for {names}. Split the pull request into parts "
        "that each leave main working."
    )


@pytest.mark.parametrize(
    ("files", "measured", "over"),
    [
        ({"src/a.py": lines(400)}, (400, 1, 400), None),
        ({"src/a.py": lines(401)}, (401, 1, 401), "production lines"),
        ({f"src/{n}.py": "x\n" for n in range(10)}, (10, 10, 10), None),
        ({f"src/{n}.py": "x\n" for n in range(11)}, (11, 11, 11), "production files"),
        ({"tests/a.py": lines(1000)}, (0, 0, 1000), None),
        ({"tests/a.py": lines(1001)}, (0, 0, 1001), "total lines"),
        ({"src/a.py": lines(50), "tests/a.py": lines(401)}, (50, 1, 451), None),
        (
            {f"src/{n}.py": lines(100) for n in range(11)},
            (1100, 11, 1100),
            "production lines, production files, total lines",
        ),
    ],
)
def test_limits(tmp_path, capsys, files, measured, over):
    status, output = check(tmp_path, capsys, {}, files)
    assert output == sizes(*measured) + ([too_large(over)] if over else [])
    assert status == (1 if over else 0)


def test_deleted_lines_count_only_toward_the_total(tmp_path, capsys):
    before = {"src/a.py": lines(500)}
    status, output = check(tmp_path, capsys, before, {"src/a.py": lines(20)})
    assert (status, output) == (0, sizes(0, 0, 480))


def test_a_file_deleted_whole_does_not_count(tmp_path, capsys):
    status, output = check(tmp_path, capsys, {"src/a.py": lines(2000)}, {"src/a.py": None})
    assert (status, output) == (0, sizes(0, 0, 0))


@pytest.mark.parametrize("content", [lines(2000), b"\0\1\n" * 2000])
def test_a_file_that_is_only_moved_does_not_count(tmp_path, capsys, content):
    status, output = check(
        tmp_path, capsys, {"src/a.py": content}, {"src/a.py": None, "src/b.py": content}
    )
    assert (status, output) == (0, sizes(0, 0, 0))


def test_a_moved_file_counts_the_lines_that_changed(tmp_path, capsys):
    after = {"src/a.py": None, "src/b.py": lines(100) + "new\n"}
    status, output = check(tmp_path, capsys, {"src/a.py": lines(100)}, after)
    assert (status, output) == (0, sizes(1, 1, 1))


def test_a_file_that_git_takes_for_binary_counts_its_lines(tmp_path, capsys):
    status, output = check(tmp_path, capsys, {}, {"run.sh": b"# \0\n" * 401})
    assert (status, output) == (1, sizes(401, 1, 401) + [too_large("production lines")])


@pytest.mark.parametrize(
    ("before", "after", "total"),
    [
        (b"\0\na\n", b"\0\na\nb\n", 5),
        (b"\0\na\n", b"\0", 3),
        (None, b"\0\nlast", 2),
        (None, b"\0\n", 1),
    ],
)
def test_a_changed_binary_file_counts_all_its_old_and_new_lines(
    tmp_path, capsys, before, after, total
):
    files = {} if before is None else {"tests/data": before}
    status, output = check(tmp_path, capsys, files, {"tests/data": after})
    assert (status, output) == (0, sizes(0, 0, total))


def test_an_unchanged_binary_file_with_a_new_mode_does_not_count(tmp_path, capsys):
    repository = Repository(tmp_path)
    base = repository.commit({"src/a": b"\0\n"})
    repository.git("update-index", "--chmod=+x", "src/a")
    repository.git("commit", "-q", "-m", "mode")
    head = repository.git("rev-parse", "HEAD")
    assert size.main(repository.arguments(base, head)) == 0
    assert capsys.readouterr().out.splitlines() == sizes(0, 0, 0)


def test_generated_files_are_named_and_not_counted(tmp_path, capsys):
    files = {"uv.lock": lines(2000), "ci/checks/uv.lock": lines(2000), "a/uv.lock": "x\n"}
    status, output = check(tmp_path, capsys, {}, files)
    assert (status, output) == (
        0,
        sizes(1, 1, 1)
        + ['Not counted, generated: "ci/checks/uv.lock"', 'Not counted, generated: "uv.lock"'],
    )


@pytest.mark.parametrize(("old", "new"), [("src/a.py", "uv.lock"), ("uv.lock", "src/a.py")])
def test_a_move_to_or_from_a_generated_path_counts_its_changes(tmp_path, capsys, old, new):
    after = {old: None, new: lines(100) + "new\n"}
    status, output = check(tmp_path, capsys, {old: lines(100)}, after)
    assert status == 0
    assert output[2] == "Total lines: 1 (limit 1000)"
    assert len(output) == 3


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/engsys/cli.py", True),
        (".github/workflows/ci.yml", True),
        ("ci/gates.toml", True),
        ("tests/test_a.py", False),
        ("harness_tests/test_a.py", False),
        ("src/conftest.py", False),
        ("src/tests/a.py", True),
        ("README.md", False),
        ("docs/examples/ci/pr.yml", False),
        ("docs/tool.py", True),
        ("src/docs/a.yml", True),
    ],
)
def test_production(path, expected):
    assert size.production(path) is expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[", "The size settings cannot be read."),
        ("size = 1", "The settings have no [size] table."),
        (
            SETTINGS.replace("production_lines = 400", "production_lines = 0"),
            "The size limit production_lines must be a whole number above 0.",
        ),
        (
            SETTINGS.replace("production_files = 10", "production_files = true"),
            "The size limit production_files must be a whole number above 0.",
        ),
        (
            SETTINGS.replace("total_lines = 1000\n", ""),
            "The size limit total_lines must be a whole number above 0.",
        ),
        (
            SETTINGS.replace('["uv.lock", "ci/checks/uv.lock"]', '"uv.lock"'),
            "The size setting generated must be a list of paths.",
        ),
        (
            SETTINGS.replace('"uv.lock", ', "1, "),
            "The size setting generated must be a list of paths.",
        ),
    ],
)
def test_bad_settings_fail_the_check(tmp_path, capsys, text, message):
    repository = Repository(tmp_path)
    head = repository.commit({})
    repository.settings.write_text(text)
    assert size.main(repository.arguments(head, head)) == 1
    assert capsys.readouterr().err == f"Size check failed: {message}\n"


def test_smallest_limit_is_allowed(tmp_path):
    path = tmp_path / "gates.toml"
    path.write_text(SETTINGS.replace("= 400", "= 1"))
    assert size.settings(path) == (
        LIMITS | {"production_lines": 1},
        frozenset({"uv.lock", "ci/checks/uv.lock"}),
    )


@pytest.mark.parametrize("which", ["base", "head"])
def test_a_commit_that_is_not_a_full_sha_fails_the_check(tmp_path, capsys, which):
    repository = Repository(tmp_path)
    head = repository.commit({})
    commits = {"base": head, "head": head, which: "HEAD"}
    assert size.main(repository.arguments(**commits)) == 1
    assert capsys.readouterr().err == (
        "Size check failed: Base and head must be full commit SHAs.\n"
    )


def test_a_failed_diff_fails_the_check(tmp_path, capsys):
    repository = Repository(tmp_path)
    head = repository.commit({})
    assert size.main(repository.arguments("0" * 40, head)) == 1
    assert capsys.readouterr().err == "Size check failed: git diff failed.\n"


@pytest.mark.parametrize(
    ("environ", "path"),
    [({"PATH": "/fictional/bin", "GIT_DIR": "elsewhere"}, "/fictional/bin"), ({}, os.defpath)],
)
def test_git_gets_only_a_closed_environment(monkeypatch, tmp_path, environ, path):
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return subprocess.CompletedProcess(command, 0, b"")

    repository = Repository(tmp_path)
    monkeypatch.setattr(size.subprocess, "run", run)
    assert size.main(repository.arguments("a" * 40, "b" * 40), environ) == 0
    [(command, options)] = calls
    assert command[:3] == ("git", "--git-dir", str(repository.root / ".git"))
    assert options == {
        "env": {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "HOME": os.devnull,
            "PATH": path,
        },
        "check": True,
        "capture_output": True,
    }


def test_the_path_comes_from_the_process_environment_by_default(monkeypatch, tmp_path):
    seen = []
    repository = Repository(tmp_path)
    monkeypatch.setattr(size, "changes", lambda *args: seen.append(args[3]["PATH"]) or [])
    monkeypatch.setenv("PATH", "/fictional/bin")
    assert size.main(repository.arguments("a" * 40, "b" * 40)) == 0
    assert seen == ["/fictional/bin"]


@pytest.mark.parametrize("option", ["--git-dir", "--base", "--head", "--settings"])
def test_every_argument_is_required(tmp_path, capsys, option):
    arguments = ["--git-dir", "g", "--base", "b", "--head", "h", "--settings", "s"]
    position = arguments.index(option)
    del arguments[position : position + 2]
    with pytest.raises(SystemExit) as stopped:
        size.main(arguments)
    assert stopped.value.code == 2
    assert capsys.readouterr().err.endswith(
        f"size: error: the following arguments are required: {option}\n"
    )
