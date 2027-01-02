import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from ci import (
    data_lane,
    fetch_subject,
    gate,
    install_tool,
    lock_audit,
    suppressions,
    thresholds,
)
from engsys import gates
from engsys.evidence import EvidenceError

ENV = fetch_subject.git_environment(os.environ)
IDENTITY = ("-c", "user.name=CI Fixture", "-c", "user.email=ci@example.invalid")


def run_git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *IDENTITY, *args),
        env=ENV,
        check=True,
        capture_output=True,
    )
    return result.stdout.decode().strip()


@pytest.fixture
def origin(tmp_path):
    """A repository with a main branch and a pull request ref, like GitHub's."""
    root = tmp_path / "origin"
    root.mkdir()
    run_git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("base\n")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "base")
    base = run_git(root, "rev-parse", "HEAD")
    run_git(root, "checkout", "-q", "-b", "topic")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1  # noqa: E501\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "head")
    head = run_git(root, "rev-parse", "HEAD")
    run_git(root, "update-ref", "refs/pull/7/head", head)
    run_git(root, "checkout", "-q", "main")
    return root, base, head


def add_entry(root: Path, mode: str, name: str) -> str:
    """Commit a tree entry of the given mode on the topic branch and point the PR at it."""
    run_git(root, "checkout", "-q", "topic")
    blob = (
        subprocess.run(
            ("git", "-C", str(root), "hash-object", "-w", "--stdin"),
            input=b"target",
            env=ENV,
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    if mode == "160000":
        blob = run_git(root, "rev-parse", "HEAD")
    run_git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}")
    run_git(root, "commit", "-qm", f"add {mode}")
    head = run_git(root, "rev-parse", "HEAD")
    run_git(root, "update-ref", "refs/pull/7/head", head)
    run_git(root, "checkout", "-q", "main")
    return head


# fetch_subject


def test_git_environment_drops_inherited_settings():
    env = fetch_subject.git_environment(
        {"PATH": "/bin", "GIT_DIR": "/elsewhere", "HOME": "/home/x", "LANG": "C", "SECRET": "s"}
    )
    assert env["PATH"] == "/bin" and env["LANG"] == "C"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == env["HOME"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_ATTR_NOSYSTEM"] == "1"
    assert "GIT_DIR" not in env and "SECRET" not in env


def test_fetch_and_materialize_writes_regular_files_only(tmp_path, origin):
    root, base, head = origin
    git_dir = tmp_path / "subject.git"
    merge_base = fetch_subject.fetch(git_dir, str(root), 7, head, "main", ENV)
    assert merge_base == base
    destination = tmp_path / "subject"
    assert fetch_subject.materialize(git_dir, head, destination, ENV) == 3
    assert (destination / "src" / "app.py").read_text() == "x = 1  # noqa: E501\n"
    assert not os.access(destination / "run.sh", os.X_OK)
    with pytest.raises(fetch_subject.FetchError, match="must not exist"):
        fetch_subject.materialize(git_dir, head, destination, ENV)
    with pytest.raises(fetch_subject.FetchError, match="must not exist"):
        fetch_subject.fetch(git_dir, str(root), 7, head, "main", ENV)
    with pytest.raises(fetch_subject.FetchError, match="exceed 5 bytes"):
        fetch_subject.materialize(git_dir, head, tmp_path / "small", ENV, limit=5)
    # The size check comes from the listing, before any file is written.
    assert not (tmp_path / "small").exists()
    total = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
    assert fetch_subject.materialize(git_dir, head, tmp_path / "exact", ENV, limit=total) == 3
    with pytest.raises(fetch_subject.FetchError, match="exceed"):
        fetch_subject.materialize(git_dir, head, tmp_path / "under", ENV, limit=total - 1)


def test_materialize_removes_partial_output(tmp_path, origin, monkeypatch):
    root, _, head = origin
    git_dir = tmp_path / "subject.git"
    fetch_subject.fetch(git_dir, str(root), 7, head, "main", ENV)

    def fail(_root):
        raise fetch_subject.FetchError("late failure")

    monkeypatch.setattr(fetch_subject, "check_tree", fail)
    with pytest.raises(fetch_subject.FetchError, match="late failure"):
        fetch_subject.materialize(git_dir, head, tmp_path / "subject", ENV)
    assert not (tmp_path / "subject").exists()


def test_fetch_reports_a_failed_init(tmp_path, origin):
    root, _, head = origin
    (tmp_path / "file").write_text("x")
    with pytest.raises(fetch_subject.FetchError, match="git init failed"):
        fetch_subject.fetch(tmp_path / "file" / "a.git", str(root), 7, head, "main", ENV)


def test_fetch_refuses_a_moved_head_and_bad_input(tmp_path, origin):
    root, base, head = origin
    with pytest.raises(fetch_subject.FetchError, match="moved"):
        fetch_subject.fetch(tmp_path / "a.git", str(root), 7, base, "main", ENV)
    for pull, sha, branch in ((0, head, "main"), (7, "abc", "main"), (7, head, "main branch")):
        with pytest.raises(fetch_subject.FetchError, match="Invalid"):
            fetch_subject.fetch(tmp_path / "b.git", str(root), pull, sha, branch, ENV)
    with pytest.raises(fetch_subject.FetchError, match="git fetch failed"):
        fetch_subject.fetch(tmp_path / "c.git", str(root), 8, head, "main", ENV)


@pytest.mark.parametrize(
    ("mode", "message"),
    [("120000", "symbolic link"), ("160000", "submodule")],
)
def test_materialize_refuses_links_and_submodules(tmp_path, origin, mode, message):
    root, _, _ = origin
    head = add_entry(root, mode, "trap")
    git_dir = tmp_path / "subject.git"
    fetch_subject.fetch(git_dir, str(root), 7, head, "main", ENV)
    with pytest.raises(fetch_subject.FetchError, match=message):
        fetch_subject.materialize(git_dir, head, tmp_path / "subject", ENV)
    assert not (tmp_path / "subject").exists()


@pytest.mark.parametrize(
    "name",
    [b"../escape", b"/abs", b"a/../b", b".git/config", b"x/.GIT/hooks", b"a\\b", b"./a", b""],
)
def test_safe_path_refuses_escapes(name):
    with pytest.raises(fetch_subject.FetchError, match="unsafe path"):
        fetch_subject.safe_path(name)


def test_safe_path_accepts_ordinary_names():
    assert fetch_subject.safe_path(b"src/a.py").parts == ("src", "a.py")
    assert fetch_subject.safe_path(b".github/x.yml").parts == (".github", "x.yml")


def test_entries_refuse_other_kinds_and_too_many_files(tmp_path, origin, monkeypatch):
    root, _, head = origin
    git_dir = tmp_path / "subject.git"
    fetch_subject.fetch(git_dir, str(root), 7, head, "main", ENV)
    monkeypatch.setattr(fetch_subject, "MAX_FILES", 2)
    with pytest.raises(fetch_subject.FetchError, match="more than 2 files"):
        fetch_subject.entries(git_dir, head, ENV)
    monkeypatch.setattr(fetch_subject, "MAX_FILES", 10)
    monkeypatch.setattr(fetch_subject, "REGULAR", {b"100644"})
    with pytest.raises(fetch_subject.FetchError, match="not a regular file"):
        fetch_subject.entries(git_dir, head, ENV)


def test_check_tree_refuses_links(tmp_path):
    (tmp_path / "file").write_text("x")
    fetch_subject.check_tree(tmp_path)
    (tmp_path / "link").symlink_to(tmp_path / "file")
    with pytest.raises(fetch_subject.FetchError, match="link or special"):
        fetch_subject.check_tree(tmp_path)


def test_fetch_main_prints_the_merge_base(tmp_path, origin, capsys):
    root, base, head = origin
    arguments = [
        "--repository",
        "example-org/example",
        "--pull",
        "7",
        "--head",
        head,
        "--base-branch",
        "main",
        "--git-dir",
        str(tmp_path / "s.git"),
        "--destination",
        str(tmp_path / "s"),
        "--remote",
        str(root),
    ]
    assert fetch_subject.main(arguments, os.environ) == 0
    captured = capsys.readouterr()
    assert captured.out == f"merge-base={base}\n"
    assert "Fetched 3 files." in captured.err
    assert fetch_subject.main(arguments, os.environ) == 1
    assert "Fetch failed" in capsys.readouterr().err
    bad = [*arguments[:1], "not a repository", *arguments[2:]]
    assert fetch_subject.main(bad) == 1
    assert "Give --repository and --pull" in capsys.readouterr().err


def test_fetch_main_local_mode(tmp_path, origin, capsys):
    root, _, head = origin
    common = ["--local", "--git-dir", str(root / ".git"), "--destination"]
    assert fetch_subject.main([*common, str(tmp_path / "s"), "--head", head]) == 0
    assert (tmp_path / "s" / "run.sh").is_file()
    assert "Wrote 3 files." in capsys.readouterr().err
    assert fetch_subject.main([*common, str(tmp_path / "t"), "--head", "HEAD"]) == 1
    assert "Invalid head commit" in capsys.readouterr().err


# lock_audit

WHEEL = "sha256:" + "a" * 64
SDIST = "sha256:" + "b" * 64
LOCK = f"""
version = 1

[[package]]
name = "example"
version = "0.1.0"
source = {{ editable = "." }}
dependencies = [{{ name = "alpha" }}]

[package.dev-dependencies]
dev = [{{ name = "beta" }}]

[[package]]
name = "Alpha"
version = "1.2.3"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://files.example/alpha.tar.gz", hash = "{SDIST}" }}
wheels = [
  {{ url = "https://files.example/alpha.whl", hash = "{WHEEL}" }},
  {{ url = "https://files.example/alpha2.whl", hash = "{WHEEL}" }},
]

[[package]]
name = "beta"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://files.example/beta.whl", hash = "{WHEEL}" }}]
"""


ONLY_PROJECT = """version = 1

[[package]]
name = "example"
version = "0.1.0"
source = { editable = "." }
"""


def test_lock_requirements_pin_every_registry_package():
    assert lock_audit.requirements(LOCK) == [
        f"Alpha==1.2.3 --hash={WHEEL} --hash={SDIST}",
        f"beta==2.0 --hash={WHEEL}",
    ]
    virtual = LOCK.replace('editable = "."', 'virtual = "."')
    assert len(lock_audit.requirements(virtual)) == 2
    assert lock_audit.requirements(ONLY_PROJECT) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            ('registry = "https://pypi.org/simple" }\nsdist', 'git = "https://x" }\nsdist'),
            "does not",
        ),
        (('editable = "."', 'editable = "../other"'), "does not come"),
        (('editable = "."', 'path = "."'), "does not come"),
        (("https://pypi.org/simple", "https://mirror.example/simple"), "does not come"),
        (('version = "2.0"', 'version = "2.0 ; os"'), "invalid version"),
        (('name = "beta"', 'name = "-beta"'), "invalid name"),
        ((WHEEL, "md5:" + "a" * 32), "not SHA-256"),
        (("wheels = [{", "wheels = 3\nx = [{"), "not a list"),
        (('{ url = "https://files.example/beta.whl", hash', '{ url = "u", other'), "no hash"),
        (("[[package]]", "[[nothing]]"), "no package list"),
        (('dev = [{ name = "beta" }]', 'dev = [{ name = "gamma" }]'), "no package entry: gamma"),
        (('dev = [{ name = "beta" }]', "dev = 3"), "not a list"),
        (('dev = [{ name = "beta" }]', "dev = [3]"), "no name"),
        (("[package.dev-dependencies]\ndev = ", "dev-dependencies = "), "not a table"),
    ],
)
def test_lock_requirements_refuse_unsafe_entries(change, message):
    old, new = change
    text = LOCK.replace(old, new)
    with pytest.raises(lock_audit.LockError, match=message):
        lock_audit.requirements(text)


def beta_entry(qualifiers):
    return LOCK.replace('dev = [{ name = "beta" }]', f'dev = [{{ name = "beta", {qualifiers} }}]')


PYPI = 'source = { registry = "https://pypi.org/simple" }'


def test_lock_requirements_accept_the_listed_version_and_source():
    for qualifiers in ('version = "2.0"', PYPI, f'version = "2.0", {PYPI}'):
        assert len(lock_audit.requirements(beta_entry(qualifiers))) == 2
    # Two versions of one package, each named by its own entry.
    second = f'[[package]]\nname = "beta"\nversion = "1.0"\n{PYPI}\n'
    second += f'wheels = [{{ hash = "{WHEEL}" }}]\n'
    both = beta_entry('version = "2.0" }, { name = "Beta", version = "1.0"') + second
    assert len(lock_audit.requirements(both)) == 3


@pytest.mark.parametrize(
    ("qualifiers", "message"),
    [
        ('version = "1.0"', "no package entry: beta==1.0$"),
        (f'version = "1.0", {PYPI}', "no package entry: beta==1.0$"),
        ('source = { registry = "https://mirror.example" }', "no package entry: beta$"),
        ('version = "2.0", source = { editable = "." }', "no package entry: beta==2.0$"),
        ("version = 2", "entry has an invalid version"),
        ('version = "1\\nforged"', "entry has an invalid version"),
        ('source = "pypi"', "source is not a table"),
    ],
)
def test_lock_requirements_refuse_a_dependency_that_is_not_listed(qualifiers, message):
    with pytest.raises(lock_audit.LockError, match=message):
        lock_audit.requirements(beta_entry(qualifiers))


def test_lock_requirements_do_not_print_an_invalid_dependency_name():
    text = LOCK.replace('dev = [{ name = "beta" }]', 'dev = [{ name = "x\\n::error::forged" }]')
    with pytest.raises(lock_audit.LockError) as caught:
        lock_audit.requirements(text)
    assert str(caught.value) == "A dependency entry has an invalid name."


def test_lock_requirements_name_every_missing_package_from_each_dependency_list():
    lists = (
        'dependencies = [{ name = "gamma" }]\noptional-dependencies = { x = [{ name = "delta" }] }'
    )
    text = LOCK.replace('name = "beta"\n', f'name = "beta"\n{lists}\n')
    with pytest.raises(lock_audit.LockError) as caught:
        lock_audit.requirements(text)
    assert str(caught.value) == "A dependency has no package entry: delta, gamma"


@pytest.mark.parametrize(
    ("qualifiers", "message"),
    [
        ("version = 2", "A dependency entry has an invalid version."),
        ('source = "pypi"', "A source is not a table."),
    ],
)
def test_lock_requirements_explain_an_invalid_dependency(qualifiers, message):
    with pytest.raises(lock_audit.LockError) as caught:
        lock_audit.requirements(beta_entry(qualifiers))
    assert str(caught.value) == message


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("not toml [", "not valid TOML"),
        ("package = 3\n", "no package list"),
        ("version = 1\n", "no package list"),
        ("package = []\n", "exactly one project"),
        (LOCK.replace('source = { editable = "." }\n', ""), "invalid version|does not come"),
        (LOCK + ONLY_PROJECT.replace("version = 1\n", ""), "exactly one project"),
        (ONLY_PROJECT.replace('editable = "."', "x = 1"), "does not come"),
        ("package = [3]\n", "not a table"),
        (
            '[[package]]\nname = "x"\nversion = "1"\n'
            'source = { registry = "https://pypi.org/simple" }\n',
            "no hashed artifact",
        ),
    ],
)
def test_lock_requirements_refuse_malformed_files(text, message):
    with pytest.raises(lock_audit.LockError, match=message):
        lock_audit.requirements(text)


def fake_tool(tmp_path: Path, name: str, code: int = 0) -> Path:
    log = tmp_path / f"{name}.log"
    path = tmp_path / name
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "body = open(args[-1]).read() if args and args[-1].endswith('.txt') else ''\n"
        f"open({str(log)!r}, 'w').write(json.dumps([args, body]))\n"
        f"sys.exit({code})\n"
    )
    path.chmod(0o755)
    return path


def test_lock_audit_runs_pip_audit_without_pip(tmp_path, capsys):
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK)
    tool = fake_tool(tmp_path, "pip-audit", code=3)
    assert lock_audit.main(["--lock", str(lock), "--pip-audit", str(tool)]) == 3
    args, body = json.loads((tmp_path / "pip-audit.log").read_text())
    assert args[:-1] == [
        "--strict",
        "--disable-pip",
        "--require-hashes",
        "--no-deps",
        "--progress-spinner",
        "off",
        "-r",
    ]
    assert body.splitlines() == lock_audit.requirements(LOCK)
    lock.write_text(ONLY_PROJECT)
    assert lock_audit.main(["--lock", str(lock), "--pip-audit", str(tool)]) == 0
    assert "no registry packages" in capsys.readouterr().out
    lock.write_text("version = 1\n")
    assert lock_audit.main(["--lock", str(lock), "--pip-audit", str(tool)]) == 1
    assert "no package list" in capsys.readouterr().err
    lock.write_text(LOCK.replace("https://pypi.org/simple", "https://evil.example"))
    assert lock_audit.main(["--lock", str(lock), "--pip-audit", str(tool)]) == 1
    assert "does not come from" in capsys.readouterr().err
    assert lock_audit.main(["--lock", str(tmp_path / "missing"), "--pip-audit", str(tool)]) == 1


# suppressions

DIFF = b"""diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -3,0 +4,3 @@
+import os  # noqa: F401
+x = eval(y)  # nosec B307
+value = 1
@@ -10 +13 @@
-old = 1
+new = f()  # type: ignore[call-arg]  # pragma: no cover
diff --git a/b.toml b/b.toml
deleted file mode 100644
--- a/b.toml
+++ /dev/null
@@ -1 +0,0 @@
-# noqa
diff --git a/c.py b/c.py
--- /dev/null
+++ b/c.py
@@ -0,0 +1,2 @@
+key = "x"  # gitleaks:allow
+y = 1  # pyright: ignore  # pragma: no mutate
"""


def test_added_suppressions_report_path_line_and_kind():
    assert suppressions.added(DIFF) == [
        ("src/a.py", 4, "noqa"),
        ("src/a.py", 5, "nosec"),
        ("src/a.py", 13, "type-ignore"),
        ("src/a.py", 13, "no-cover"),
        ("c.py", 1, "gitleaks-allow"),
        ("c.py", 2, "pyright-ignore"),
        ("c.py", 2, "no-mutate"),
    ]


def test_added_counts_context_lines():
    diff = b"+++ b/a.py\n@@ -1,2 +1,2 @@\n context\n-x\n+y  # noqa\n"
    assert suppressions.added(diff) == [("a.py", 2, "noqa")]


def test_added_reads_header_lookalikes_inside_a_hunk_as_content():
    diff = (
        b"+++ b/a.py\n@@ -0,0 +1,3 @@\n+++ b/other.py  # noqa\n--- a/x  # nosec\n+z = 1  # nosec\n"
    )
    # The first body line is added content that starts with "++ b/other.py"; the next is deleted.
    with pytest.raises(ValueError, match="ended a hunk early"):
        suppressions.added(diff)
    diff = b"+++ b/a.py\n@@ -1 +1,2 @@\n--- old\n+++ b/other.py  # noqa\n+z = 1  # nosec\n"
    assert suppressions.added(diff) == [("a.py", 1, "noqa"), ("a.py", 2, "nosec")]


def test_added_skips_the_no_newline_marker_and_defaults_counts_to_one():
    diff = b"+++ b/a.py\n@@ -1 +1 @@\n-x\n\\ No newline at end of file\n+y  # noqa\n"
    assert suppressions.added(diff) == [("a.py", 1, "noqa")]
    diff = b"+++ b/a.py\n@@ -2,0 +3 @@\n+y  # noqa\n+++ b/c.py\n@@ -0,0 +1 @@\n+k  # nosec\n"
    assert suppressions.added(diff) == [("a.py", 3, "noqa"), ("c.py", 1, "nosec")]


@pytest.mark.parametrize(
    ("header", "path"),
    [
        (b'"b/tab\\there.py"', "tab\there.py"),
        (b'"b/say \\"hi\\".py"', 'say "hi".py'),
        (b'"b/back\\\\slash.py"', "back\\slash.py"),
        (b'"b/caf\\303\\251.py"', "caf\u00e9.py"),
        (b'"b/bell\\a.py"', "bell\a.py"),
        (b"b/plain.py", "plain.py"),
        (b"b/with space.py\t", "with space.py"),
        (b'"b"', None),
        (b'"a/x.py"', None),
        (b"/dev/null", None),
    ],
)
def test_new_path_unquotes_git_paths(header, path):
    assert suppressions.new_path(header) == path


@pytest.mark.parametrize(
    "header", [b'"b/bad\\q.py"', b'"b/end\\"', b'"b/short\\12"', b'"b/big\\400.py"']
)
def test_new_path_refuses_malformed_quoting(header):
    with pytest.raises(ValueError, match="malformed quoted path"):
        suppressions.new_path(header)


def test_unquote_leaves_unquoted_and_short_names():
    assert suppressions.unquote(b'"') == b'"'
    assert suppressions.unquote(b'"x') == b'"x'
    assert suppressions.unquote(b'x"') == b'x"'
    assert suppressions.unquote(b'""') == b""


def test_suppressions_names_a_path_with_a_space(tmp_path, origin):
    root, _base, head = origin
    (root / "with space.py").write_text("y = 2  # nosec\n")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "space")
    after = run_git(root, "rev-parse", "HEAD")
    report = tmp_path / "space.json"
    arguments = ["--git-dir", str(root / ".git"), "--base", head, "--head", after]
    assert suppressions.main([*arguments, "--report", str(report)]) == 0
    assert json.loads(report.read_text()) == [{"path": "with space.py", "line": 1, "kind": "nosec"}]


def test_suppressions_main_reads_the_git_diff(tmp_path, origin, capsys):
    root, base, head = origin
    report = tmp_path / "out.json"
    arguments = ["--git-dir", str(root / ".git"), "--base", base, "--head", head]
    assert suppressions.main([*arguments, "--report", str(report)]) == 0
    assert json.loads(report.read_text()) == [{"path": "src/app.py", "line": 1, "kind": "noqa"}]
    out = capsys.readouterr().out
    assert out == 'New suppressions: 1\n"src/app.py":1 noqa\n'
    assert "x = 1" not in out
    bad = ["--git-dir", str(root / ".git"), "--base", "HEAD", "--head", head]
    assert suppressions.main([*bad, "--report", str(report)], {}) == 1
    assert "full commit SHAs" in capsys.readouterr().err
    missing = ["--git-dir", str(tmp_path / "none"), "--base", base, "--head", head]
    assert suppressions.main([*missing, "--report", str(report)]) == 1


# thresholds

HEAD = "c" * 40


@pytest.fixture(autouse=True)
def linux_x64(monkeypatch):
    """The pinned Gitleaks build installs only on Linux x86-64, the data lane's runners."""
    monkeypatch.setattr(install_tool, "host", lambda: ("Linux", "x86_64"))


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Linux", "x86_64", True),
        ("Linux", "AMD64", True),
        ("Linux", "aarch64", False),
        ("Linux", "arm64", False),
        ("Darwin", "x86_64", False),
        ("Windows", "AMD64", False),
    ],
)
def test_gitleaks_installs_only_on_linux_x64(system, machine, expected):
    assert install_tool.supported(system, machine) is expected


def test_gitleaks_refuses_another_platform_before_downloading(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install_tool, "host", lambda: ("Linux", "aarch64"))

    def fetch(url):
        raise AssertionError("downloaded on an unsupported platform")

    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "bin")], fetch) == 1
    error = capsys.readouterr().err
    assert "gitleaks build needs Linux on x86-64, not Linux on aarch64" in error
    assert "ENGSYS_HOSTED_LABEL" in error
    assert not (tmp_path / "bin").exists()


def test_gitleaks_host_reads_the_platform(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(install_tool.platform, "system", lambda: "Linux")
    monkeypatch.setattr(install_tool.platform, "machine", lambda: "x86_64")
    assert install_tool.host() == ("Linux", "x86_64")


def git_repo(path: Path, files: dict[str, bytes | None]) -> tuple[Path, str]:
    """A bare repository with one commit holding ``files``; returns it and the commit."""
    work = path / "work"
    env = thresholds.git_environment() | {
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
    }
    subprocess.run(["git", "init", "-q", str(work)], env=env, check=True)
    for name, data in files.items():
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if data is None:
            target.mkdir()
            (target / "x").write_text("x")
        else:
            target.write_bytes(data)
    subprocess.run(["git", "-C", str(work), "add", "-A"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-q", "--allow-empty", "-m", "c"], env=env, check=True
    )
    commit = (
        subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"], env=env, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )
    return work / ".git", commit


def test_extract_base_writes_the_merge_bases_gates(tmp_path):
    body = b"[thresholds]\ncoverage = 90\n"
    git_dir, commit = git_repo(tmp_path, {"ci/gates.toml": body, "other.toml": b"x"})
    output = tmp_path / "base.toml"
    assert thresholds.extract_base(git_dir, commit, output)
    assert output.read_bytes() == body
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        thresholds.extract_base(git_dir, commit, output)


def test_extract_base_reports_a_base_without_gates(tmp_path):
    git_dir, commit = git_repo(tmp_path, {"README.md": b"x"})
    output = tmp_path / "base.toml"
    assert not thresholds.extract_base(git_dir, commit, output)
    assert not output.exists()
    argv = ["--extract-base", commit, "--git-dir", str(git_dir), "--output", str(output)]
    assert thresholds.main(argv, {}) == 0
    assert not output.exists()


def test_extract_base_refuses_a_directory_or_a_bad_commit(tmp_path, capsys):
    git_dir, commit = git_repo(tmp_path, {"ci/gates.toml": None})
    with pytest.raises(thresholds.ThresholdError, match="not a regular file"):
        thresholds.extract_base(git_dir, commit, tmp_path / "o")
    with pytest.raises(thresholds.ThresholdError, match="full commit SHA"):
        thresholds.extract_base(git_dir, "main", tmp_path / "o")
    with pytest.raises(thresholds.ThresholdError, match="git cat-file failed"):
        thresholds.extract_base(git_dir, "d" * 40, tmp_path / "o")
    argv = ["--extract-base", "d" * 40, "--git-dir", str(git_dir), "--output", str(tmp_path / "o")]
    assert thresholds.main(argv, {}) == 1
    assert "Threshold check failed: git cat-file failed." in capsys.readouterr().err


def test_extract_base_refuses_a_large_file(tmp_path, monkeypatch):
    git_dir, commit = git_repo(tmp_path, {"ci/gates.toml": b"x" * 11})
    monkeypatch.setattr(thresholds, "MAX_GATES", 10)
    with pytest.raises(thresholds.ThresholdError, match="larger than expected"):
        thresholds.extract_base(git_dir, commit, tmp_path / "o")
    monkeypatch.setattr(thresholds, "MAX_GATES", 11)
    assert thresholds.extract_base(git_dir, commit, tmp_path / "o")


def test_threshold_git_environment_drops_inherited_settings(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    monkeypatch.setenv("PATH", "/custom/bin")
    env = thresholds.git_environment()
    assert "GIT_DIR" not in env and env["PATH"] == "/custom/bin"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["HOME"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_ATTR_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    monkeypatch.delenv("PATH")
    assert thresholds.git_environment()["PATH"] == "/usr/bin:/bin"


NEEDS = "--protected, --git-dir and --merge-base are required"
GATES_PATH = "ci/gates.toml"
HELP = """\
usage: thresholds [-h] [--protected PROTECTED] [--merge-base SHA] [--trusted TRUSTED]
                  [--subject SUBJECT] [--base BASE] [--extract-base SHA] [--git-dir GIT_DIR]
                  [--output OUTPUT]

options:
  -h, --help            show this help message and exit
  --protected PROTECTED
                        default branch protected.toml
  --merge-base SHA      the pull request's merge base
  --trusted TRUSTED     default branch gates.toml
  --subject SUBJECT     pull request gates.toml
  --base BASE           merge base gates.toml, absent if it had none
  --extract-base SHA    write the merge base's copy
  --git-dir GIT_DIR     the fetched pull request's Git directory
  --output OUTPUT       where --extract-base writes the copy
"""


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--extract-base", "a" * 40], "--extract-base needs --git-dir and --output"),
        (
            ["--extract-base", "a" * 40, "--git-dir", "g"],
            "--extract-base needs --git-dir and --output",
        ),
        (["--trusted", "t"], "--trusted and --subject are required"),
        ([], "--trusted and --subject are required"),
        (["--trusted", "t", "--subject", "s"], NEEDS),
        (["--trusted", "t", "--subject", "s", "--protected", "p", "--git-dir", "g"], NEEDS),
        (["--trusted", "t", "--subject", "s", "--git-dir", "g", "--merge-base", "b"], NEEDS),
    ],
)
def test_threshold_main_needs_its_arguments(args, message, capsys):
    with pytest.raises(SystemExit) as caught:
        thresholds.main(args, {})
    assert caught.value.code == 2
    assert capsys.readouterr().err.endswith(f"thresholds: error: {message}\n")


def test_threshold_main_describes_its_arguments(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "100")
    # Either one makes argparse color the help.
    monkeypatch.delenv("PYTHON_COLORS", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    with pytest.raises(SystemExit):
        thresholds.main(["--help"])
    assert capsys.readouterr().out == HELP


def test_extract_base_says_whether_the_base_had_gates(tmp_path, capsys):
    for files, word in (({"README.md": b"x"}, "none"), ({GATES_PATH: b"[thresholds]\n"}, "found")):
        git_dir, commit = git_repo(tmp_path / word, files)
        output = tmp_path / word / "out.toml"
        argv = ["--extract-base", commit, "--git-dir", str(git_dir), "--output", str(output)]
        assert thresholds.main(argv, {}) == 0
        assert capsys.readouterr().out == f"Merge base ci/gates.toml: {word}.\n"
        assert output.exists() == (word == "found")


def test_the_check_reads_the_head_from_the_environment(tmp_path):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    extra, env = unchanged(tmp_path)
    argv = [*extra, "--trusted", str(trusted), "--subject", str(trusted)]
    assert thresholds.main(argv, env) == 0
    # Without a head, the protected paths cannot be compared.
    assert thresholds.main(argv, {}) == 1


def test_lowered_counts_only_what_the_pull_request_changed():
    trusted = {"coverage": 95, "mutation": 85}
    stale = {"coverage": 90, "mutation": 85}

    def changed(subject, base=stale):
        return thresholds.lowered(trusted, subject, base, compare_base=True)

    # main raised coverage after the branch point; the branch left it alone.
    assert thresholds.lowered(trusted, stale) == ["coverage"]
    assert changed(stale) == []
    # The branch lowered mutation itself.
    assert changed({"coverage": 90, "mutation": 80}) == ["mutation"]
    # A key the base lacked and the branch also lacks was not removed by the branch.
    assert changed({"mutation": 85}, {"mutation": 85}) == []
    # A key the branch removed is lowered.
    assert changed({"coverage": 95}, trusted) == ["mutation"]
    # A branch that changed a value, but not below main's, lowers nothing.
    assert changed({"coverage": 99, "mutation": 85}) == []
    # A branch that changed coverage to a value still below main's lowers it.
    assert changed({"coverage": 92, "mutation": 85}) == ["coverage"]


def test_lowered_with_no_file_on_either_side():
    trusted = {"coverage": 95}
    assert thresholds.lowered(trusted, None, None, compare_base=True) == []
    assert thresholds.lowered(trusted, None, {"coverage": 90}, compare_base=True) == ["coverage"]
    assert thresholds.lowered(trusted, None, None) == ["coverage"]
    assert thresholds.lowered(trusted, None) == ["coverage"]


def test_check_reads_the_base_file(tmp_path, capsys):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 95\n")
    stale = gates_file(tmp_path / "s.toml", "[thresholds]\ncoverage = 90\n")
    assert thresholds.check(trusted, stale, {}, base=stale) == 0
    assert "none lowered" in capsys.readouterr().out
    extra, env = unchanged(tmp_path)
    argv = [*extra, "--trusted", str(trusted), "--subject", str(stale), "--base", str(stale)]
    assert thresholds.main(argv, env) == 0
    # A missing base file means the base had none, so the branch's copy is its own change.
    argv[-1] = str(tmp_path / "absent.toml")
    assert thresholds.main(argv, env) == 1
    assert "Thresholds lowered or removed: coverage." in capsys.readouterr().out


def unchanged(path: Path) -> tuple[list[str], dict[str, str]]:
    """The protected-path arguments and environment for a pull request that changes nothing."""
    listing = gates_file(path / "protected.toml", '[protected]\npaths = ["ci/**"]\n')
    git_dir, base, head = history(path / "unchanged", {"a": b"a"}, {"a": b"a"})
    argv = ["--protected", str(listing), "--git-dir", str(git_dir), "--merge-base", base]
    return argv, {"ENGSYS_HEAD_SHA": head}


def gates_file(path: Path, body: str) -> Path:
    path.write_text(body)
    return path


def test_thresholds_parse_and_compare(tmp_path):
    trusted = gates_file(tmp_path / "a.toml", "[thresholds]\ncoverage = 90\nmutation = 85\n")
    values = thresholds.thresholds(trusted)
    assert values == {"coverage": 90, "mutation": 85}
    assert thresholds.thresholds(tmp_path / "missing.toml") is None
    assert thresholds.lowered(values, None) == ["coverage", "mutation"]
    assert thresholds.lowered(values, {"coverage": 90, "mutation": 86}) == []
    assert thresholds.lowered(values, {"coverage": 89, "mutation": 90}) == ["coverage"]
    assert thresholds.lowered(values, {"coverage": 95}) == ["mutation"]
    assert thresholds.lowered({"coverage": 1}, {"coverage": 1}) == []
    for body, message in (
        ("x = [", "not valid TOML"),
        ("thresholds = 3\n", "no \\[thresholds\\]"),
        ('[thresholds]\ncoverage = "90"\n', "whole percentage"),
        ("[thresholds]\ncoverage = true\n", "whole percentage"),
        ("[thresholds]\ncoverage = 89.5\n", "whole percentage"),
        ("[thresholds]\ncoverage = nan\n", "whole percentage"),
        ("[thresholds]\ncoverage = 0\n", "whole percentage"),
        ("[thresholds]\ncoverage = 101\n", "whole percentage"),
    ):
        with pytest.raises(thresholds.ThresholdError, match=message):
            thresholds.thresholds(gates_file(tmp_path / "b.toml", body))
    for value in (1, 100):
        path = gates_file(tmp_path / "c.toml", f"[thresholds]\ncoverage = {value}\n")
        assert thresholds.thresholds(path) == {"coverage": value}


def test_a_missing_trusted_file_fails(tmp_path):
    subject = gates_file(tmp_path / "s.toml", "[thresholds]\ncoverage = 90\n")
    with pytest.raises(thresholds.ThresholdError, match="trusted missing.toml is missing"):
        thresholds.check(tmp_path / "missing.toml", subject, {})
    extra, env = unchanged(tmp_path)
    argv = [*extra, "--trusted", str(tmp_path / "missing.toml"), "--subject", str(subject)]
    assert thresholds.main(argv, env) == 1


def test_approvers_must_be_logins():
    assert thresholds.approvers(" Alice, bob-2 ,") == {"alice", "bob-2"}
    for text in ("", " , ", "alice,not valid", "-x"):
        with pytest.raises(thresholds.ThresholdError, match="maintainer logins"):
            thresholds.approvers(text)


def review(login: str, state: str, commit: str = HEAD, kind: str = "User") -> dict[str, object]:
    return {"user": {"login": login, "type": kind}, "state": state, "commit_id": commit}


def pages(*batches: list[object]):
    calls = []

    def fetch(path: str, query: str) -> object:
        calls.append((path, query))
        return batches[len(calls) - 1]

    return fetch, calls


def test_approved_uses_each_login_s_latest_review_of_the_head():
    fetch, calls = pages([review("Alice", "APPROVED")])
    assert thresholds.approved(fetch, "example-org/example", 7, HEAD, {"alice"})
    assert calls == [("/repos/example-org/example/pulls/7/reviews", "per_page=100&page=1")]
    cases = [
        ([review("alice", "APPROVED", "d" * 40)], False),
        ([review("alice", "APPROVED"), review("alice", "CHANGES_REQUESTED")], False),
        ([review("alice", "APPROVED"), review("alice", "DISMISSED")], False),
        ([review("alice", "APPROVED"), review("alice", "COMMENTED")], True),
        ([review("mallory", "APPROVED")], False),
    ]
    for batch, expected in cases:
        fetch, _ = pages(batch)
        assert thresholds.approved(fetch, "o/r", 7, HEAD, {"alice"}) is expected
    full = [review("bob", "COMMENTED")] * thresholds.PAGE
    fetch, calls = pages(full, [review("alice", "APPROVED")])
    assert thresholds.approved(fetch, "o/r", 7, HEAD, {"alice"})
    assert calls[1][1] == "per_page=100&page=2"
    for bad in ({"x": 1}, [3], [{"user": "alice"}]):
        fetch, _ = pages(bad)
        with pytest.raises(thresholds.ThresholdError, match="unexpected review"):
            thresholds.approved(fetch, "o/r", 7, HEAD, {"alice"})


def test_a_bot_s_approval_never_counts():
    # A bot's review is skipped even when its login is on the list.
    fetch, _ = pages([review("alice", "APPROVED", kind="Bot")])
    assert not thresholds.approved(fetch, "o/r", 7, HEAD, {"alice"})
    fetch, _ = pages([{"user": {"login": "alice"}, "state": "APPROVED", "commit_id": HEAD}])
    assert not thresholds.approved(fetch, "o/r", 7, HEAD, {"alice"})
    # A bot's login cannot be listed.
    for text in ("example-bot[bot]", "alice,example-bot[bot]"):
        with pytest.raises(thresholds.ThresholdError, match="maintainer logins"):
            thresholds.approvers(text)


def test_threshold_check_passes_lowering_only_with_approval(tmp_path, capsys):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    same = gates_file(tmp_path / "s.toml", "[thresholds]\ncoverage = 90\n")
    lower = gates_file(tmp_path / "l.toml", "[thresholds]\ncoverage = 80\n")
    environ = {
        "GITHUB_REPOSITORY": "example-org/example",
        "ENGSYS_HEAD_SHA": HEAD,
        "ENGSYS_PULL_NUMBER": "7",
        "ENGSYS_THRESHOLD_APPROVERS": "alice",
    }
    assert thresholds.check(trusted, same, {}) == 0
    assert "none lowered" in capsys.readouterr().out
    fetch, _ = pages([review("alice", "APPROVED")])
    assert thresholds.check(trusted, lower, environ, fetch) == 0
    assert "approved the current head: PASS" in capsys.readouterr().out
    fetch, _ = pages([])
    assert thresholds.check(trusted, lower, environ, fetch) == 1
    assert "then re-run this check" in capsys.readouterr().out
    for key, value in (("ENGSYS_HEAD_SHA", "abc"), ("ENGSYS_PULL_NUMBER", "x")):
        with pytest.raises(thresholds.ThresholdError, match="pull request details"):
            thresholds.check(trusted, lower, environ | {key: value}, fetch)
    with pytest.raises(thresholds.ThresholdError, match="GITHUB_TOKEN"):
        thresholds.check(trusted, lower, environ)
    assert isinstance(thresholds.github("token"), type(thresholds.github))


def test_threshold_main_reports_errors(tmp_path, capsys):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    broken = gates_file(tmp_path / "b.toml", "nope = [")
    extra, env = unchanged(tmp_path)
    assert thresholds.main([*extra, "--trusted", str(trusted), "--subject", str(trusted)], env) == 0
    assert thresholds.main([*extra, "--trusted", str(trusted), "--subject", str(broken)], env) == 1
    assert "Threshold check failed" in capsys.readouterr().err


def test_github_fetch_sends_the_token(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b"[]"

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["accept"] = request.get_header("Accept")
        seen["version"] = request.get_header("X-github-api-version")
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr(thresholds.urllib.request, "urlopen", urlopen)
    assert thresholds.github("secret")("/repos/o/r/pulls/1/reviews", "page=1") == []
    assert seen == {
        "url": "https://api.github.com/repos/o/r/pulls/1/reviews?page=1",
        "auth": "Bearer secret",
        "accept": "application/vnd.github+json",
        "version": "2022-11-28",
        "timeout": 30,
    }


def test_the_check_names_each_change_and_reads_every_pull_request_detail(
    tmp_path, monkeypatch, capsys
):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\nmutation = 85\n")
    lower = gates_file(tmp_path / "l.toml", "[thresholds]\ncoverage = 80\nmutation = 80\n")
    environ = {
        "GITHUB_REPOSITORY": "example-org/example",
        "ENGSYS_HEAD_SHA": HEAD,
        "ENGSYS_PULL_NUMBER": "7",
        "ENGSYS_THRESHOLD_APPROVERS": "alice",
        "GITHUB_TOKEN": "secret",
    }
    fetch, calls = pages([review("alice", "APPROVED")])
    tokens = []
    monkeypatch.setattr(thresholds, "github", lambda token: tokens.append(token) or fetch)
    found = ["a/conftest.py", "uv.lock"]
    assert thresholds.check(trusted, lower, environ, protected=found) == 0
    assert capsys.readouterr().out == (
        "Thresholds lowered or removed: coverage, mutation.\n"
        "Protected changes: a/conftest.py, uv.lock.\n"
        "A maintainer approved the current head: PASS.\n"
    )
    assert tokens == ["secret"]
    assert calls == [("/repos/example-org/example/pulls/7/reviews", "per_page=100&page=1")]
    for name, message in (
        ("GITHUB_REPOSITORY", "Missing or invalid pull request details."),
        ("ENGSYS_HEAD_SHA", "Missing or invalid pull request details."),
        ("ENGSYS_PULL_NUMBER", "Missing or invalid pull request details."),
        ("ENGSYS_THRESHOLD_APPROVERS", "ENGSYS_THRESHOLD_APPROVERS must list maintainer logins."),
        ("GITHUB_TOKEN", "GITHUB_TOKEN is required to read the reviews."),
    ):
        missing = {key: value for key, value in environ.items() if key != name}
        with pytest.raises(thresholds.ThresholdError) as caught:
            thresholds.check(trusted, lower, missing, protected=found)
        assert str(caught.value) == message


def test_approved_reads_every_review_and_reports_a_bad_list_exactly():
    # A bot's review comes first on the page, and a person's approval after it still counts.
    fetch, _ = pages([review("helper", "APPROVED", kind="Bot"), review("alice", "APPROVED")])
    assert thresholds.approved(fetch, "example-org/example", 7, HEAD, {"alice"})
    for batch, message in (
        ({}, "GitHub returned an unexpected review list."),
        ([{"user": "alice"}], "GitHub returned an unexpected review."),
    ):
        fetch, _ = pages(batch)
        with pytest.raises(thresholds.ThresholdError) as caught:
            thresholds.approved(fetch, "example-org/example", 7, HEAD, {"alice"})
        assert str(caught.value) == message


# data_lane


@pytest.fixture
def lane(tmp_path):
    trusted, tools, subject = (
        tmp_path / "trusted",
        tmp_path / "bin",
        tmp_path / "subject",
    )
    for name in ("ruff", "bandit", "pip-audit", "gitleaks"):
        tools.mkdir(exist_ok=True)
        (tools / name).write_text("")
    (subject / "src").mkdir(parents=True)
    (subject / "ci").mkdir()
    trusted.mkdir()
    return trusted, tools, subject


def test_lane_commands_use_trusted_tools_and_settings(lane):
    trusted, tools, subject = lane
    lint = data_lane.command("lint", trusted, tools, subject)
    assert lint[0] == str(tools / "ruff") and lint[1] == "check"
    assert lint[lint.index("--config") + 1] == str(trusted / "ci" / "ruff.toml")
    assert "--no-cache" in lint and "--no-respect-gitignore" in lint and lint[-1] == "."
    fmt = data_lane.command("format", trusted, tools, subject)
    assert fmt[1:3] == ("format", "--check") and "--no-respect-gitignore" in fmt
    assert fmt[fmt.index("--config") + 1] == str(trusted / "ci" / "ruff.toml")
    bandit = data_lane.command("static-analysis", trusted, tools, subject)
    assert bandit[bandit.index("--ini") + 1] == str(trusted / "ci" / "bandit.ini")
    assert bandit[bandit.index("-r") + 1 : bandit.index("--severity-level")] == (
        "src",
        "ci",
    )
    # The report names the location and finding, never the source line.
    assert bandit[bandit.index("--format") + 1] == "custom"
    template = bandit[bandit.index("--msg-template") + 1]
    assert template == "{relpath}:{line}: {test_id} [{severity}]"
    audit = data_lane.command("dependency-audit", trusted, tools, subject)
    assert audit[:3] == (sys.executable, "-I", str(trusted / "ci" / "lock_audit.py"))
    assert audit[-4:] == (
        "--lock",
        str(subject / "uv.lock"),
        "--pip-audit",
        str(tools / "pip-audit"),
    )
    with pytest.raises(data_lane.LaneError, match="Unknown check"):
        data_lane.command("other", trusted, tools, subject)
    (tools / "ruff").unlink()
    with pytest.raises(data_lane.LaneError, match="ruff is missing"):
        data_lane.command("lint", trusted, tools, subject)
    for name in ("src", "ci"):
        (subject / name).rmdir()
    with pytest.raises(data_lane.LaneError, match="No source directories"):
        data_lane.command("static-analysis", trusted, tools, subject)


def test_secret_scan_scans_files_then_history(tmp_path):
    calls = []

    def execute(command, cwd):
        calls.append(tuple(command))
        policy = Path(command[command.index("--config") + 1])
        assert policy.read_text() == data_lane.GITLEAKS_POLICY
        assert cwd == tmp_path
        return 0

    scan = data_lane.secret_scan
    sha = "a" * 40 + ".." + "b" * 40
    assert scan("/t/gitleaks", tmp_path, tmp_path / "g", sha, execute, "8.30.1") == 0
    files, history = calls
    assert files[:5] == (
        "/t/gitleaks",
        "--redact=100",
        "--no-banner",
        "--ignore-gitleaks-allow",
        "--config",
    )
    assert files[-2:] == ("dir", str(tmp_path))
    log = f"--log-opts=--diff-merges=first-parent {sha}"
    assert history[0] == "/t/gitleaks"
    assert history[-3:] == ("git", log, str((tmp_path / "g").resolve()))
    calls.clear()
    assert scan("/t/gitleaks", tmp_path, None, None, execute, "8.30.1") == 0
    assert len(calls) == 1
    calls.clear()
    assert scan("/t/gitleaks", tmp_path, tmp_path, "--all", execute, "8.30.1") == 0
    assert calls[1][-2] == "--log-opts=--diff-merges=first-parent --all"


@pytest.mark.parametrize(("files", "history"), [(1, 0), (0, 1), (1, 1)])
def test_secret_scan_runs_both_scans_and_fails_on_either(tmp_path, files, history):
    results = iter((files, history))
    calls = []

    def execute(command, cwd):
        calls.append(command[-2])
        return next(results)

    assert data_lane.secret_scan("g", tmp_path, tmp_path, "--all", execute, "8.30.1") == 1
    assert len(calls) == 2


def test_secret_scan_resolves_a_relative_git_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = []
    data_lane.secret_scan(
        "g",
        tmp_path,
        Path("trusted/.git"),
        "--all",
        lambda c, d: seen.append(c) or 0,
        "8.30.1",
    )
    assert seen[1][-1] == str(tmp_path / "trusted" / ".git")


@pytest.mark.parametrize(
    ("git_dir", "log_range", "version", "message"),
    [
        (None, None, "8.0", "Install gitleaks"),
        ("dir", None, "8.30.1", "both"),
        (None, "--all", "8.30.1", "both"),
        ("dir", "main..HEAD", "8.30.1", "full SHAs"),
    ],
)
def test_secret_scan_refuses_bad_input(tmp_path, git_dir, log_range, version, message):
    git = tmp_path if git_dir else None
    with pytest.raises(data_lane.LaneError, match=message):
        data_lane.secret_scan("g", tmp_path, git, log_range, lambda c, d: 0, version)


def test_static_analysis_hides_warnings_that_quote_the_subject(lane, tmp_path, capfd):
    trusted, tools, subject = lane
    (subject / "src").mkdir(exist_ok=True)
    common = ["--trusted", str(trusted), "--tools", str(tools), "--subject", str(subject)]

    def refuse(command, cwd):
        raise AssertionError("static analysis must not print the tool's warnings")

    seen = []

    def quiet(command, cwd):
        seen.append(command[0])
        return 3

    assert data_lane.main(["static-analysis", *common], {}, refuse, quiet=quiet) == 3
    assert seen == [str(tools / "bandit")]
    tool = tmp_path / "bandit"
    script = "import sys\nprint('SECRET-MARKER', file=sys.stderr)\nprint('a:1: B1 [HIGH] x')\n"
    tool.write_text(f"#!{sys.executable}\n{script}raise SystemExit(4)\n")
    tool.chmod(0o755)
    assert data_lane.run_without_warnings([str(tool)], tmp_path) == 4
    out, err = capfd.readouterr()
    assert "a:1: B1 [HIGH] x" in out and "SECRET-MARKER" not in err
    assert "bandit wrote 1 warning lines" in err
    silent = tmp_path / "silent"
    silent.write_text(f"#!{sys.executable}\n")
    silent.chmod(0o755)
    assert data_lane.run_without_warnings([str(silent)], tmp_path) == 0
    assert capfd.readouterr().err == ""


def test_lane_main_runs_one_check(lane, capsys):
    trusted, tools, subject = lane
    seen = []

    def execute(command, cwd):
        seen.append((command[0], cwd))
        return 5

    common = ["--trusted", str(trusted), "--tools", str(tools), "--subject", str(subject)]
    assert data_lane.main(["lint", *common], {}, execute) == 5
    assert seen == [(str(tools / "ruff"), subject.resolve())]
    secrets = ["secret-scan", *common]
    versions = []

    def version(gitleaks, environ):
        versions.append(gitleaks)
        return "8.30.1"

    seen.clear()
    assert data_lane.main(secrets, {}, execute, version) == 5
    assert versions == [str(tools / "gitleaks")]
    assert seen == [(str(tools / "gitleaks"), subject.resolve())]
    assert data_lane.main(secrets, {}, execute, lambda gitleaks, environ: "1.0") == 2
    assert "Install gitleaks" in capsys.readouterr().err
    (tools / "gitleaks").unlink()
    assert data_lane.main(secrets, {}, execute, version) == 2
    assert "gitleaks is missing" in capsys.readouterr().err
    missing = [
        "lint",
        "--trusted",
        str(trusted),
        "--tools",
        str(tools),
        "--subject",
        "/nope",
    ]
    assert data_lane.main(missing, {}, execute) == 2
    assert "does not exist" in capsys.readouterr().err


def test_gitleaks_version_reads_the_tool(monkeypatch):
    def check_output(command, text, env):
        assert command == ("/t/gitleaks", "version") and env == {"PATH": "/x"}
        return " 8.30.1\n"

    monkeypatch.setattr(data_lane.subprocess, "check_output", check_output)
    assert data_lane.gitleaks_version("/t/gitleaks", {"PATH": "/x"}) == "8.30.1"


def test_lane_run_returns_the_exit_code(tmp_path):
    assert data_lane.run((sys.executable, "-c", "raise SystemExit(3)"), tmp_path) == 3


# gates


def test_threshold_reads_whole_percentages(tmp_path):
    path = tmp_path / "gates.toml"
    for body, message in (
        ("[thresholds]\ncoverage = 0\n", "from 1 to 100"),
        ("[thresholds]\ncoverage = 101\n", "from 1 to 100"),
        ("[thresholds]\ncoverage = 90.5\n", "from 1 to 100"),
        ("[thresholds]\ncoverage = true\n", "from 1 to 100"),
        ("thresholds = 1\n", "from 1 to 100"),
        ("[other]\n", "from 1 to 100"),
        ("x = [", "Cannot read"),
    ):
        path.write_text(body)
        with pytest.raises(EvidenceError, match=message):
            gates.threshold("coverage", path)
    path.write_text("[thresholds]\ncoverage = 1\nmutation = 100\n")
    assert gates.threshold("coverage", path) == 1 and gates.threshold("mutation", path) == 100
    missing = tmp_path / "missing.toml"
    with pytest.raises(EvidenceError, match="Cannot read") as caught:
        gates.threshold("coverage", missing)
    assert str(missing) in str(caught.value) and "--trusted" in str(caught.value)


# gate


def needs(**jobs: str) -> str:
    return json.dumps({name: {"result": result, "outputs": {}} for name, result in jobs.items()})


@pytest.fixture
def test_gate(monkeypatch):
    """A gate named G that requires job a, beside the real gates."""
    monkeypatch.setitem(gate.REQUIRED, "G", frozenset({"a"}))
    monkeypatch.setitem(gate.REQUIRED, "Open", frozenset())


@pytest.mark.parametrize(
    ("jobs", "may_skip", "blocked"),
    [
        ({"a": "success", "b": "success"}, [], []),
        ({"a": "success", "b": "skipped"}, [], ["b (skipped)"]),
        ({"a": "success", "b": "skipped"}, ["b"], []),
        ({"a": "failure", "b": "skipped"}, ["a", "b"], ["a (failure)"]),
        ({"a": "cancelled", "b": "success"}, [], ["a (cancelled)"]),
        ({"b": "failure", "a": "skipped"}, [], ["a (skipped)", "b (failure)"]),
    ],
)
def test_gate_requires_every_needed_job(jobs, may_skip, blocked, capsys, test_gate):
    argv = [
        "--name",
        "Open",
        *(item for name in may_skip for item in ("--may-skip", name)),
    ]
    code = gate.main(argv, {"ENGSYS_NEEDS": needs(**jobs)})
    out, err = capsys.readouterr()
    assert code == (1 if blocked else 0)
    if blocked:
        assert err == "Open: jobs did not succeed: " + ", ".join(blocked) + "\n"
    else:
        assert out == "Open: PASS\n"


@pytest.mark.parametrize(("name", "jobs"), sorted(gate.REQUIRED.items()))
def test_gate_requires_its_mandatory_jobs(name, jobs, capsys):
    every = dict.fromkeys(jobs, "success")
    assert gate.main(["--name", name], {"ENGSYS_NEEDS": needs(**every)}) == 0
    for job in sorted(jobs):
        fewer = {key: value for key, value in every.items() if key != job} or {"extra": "success"}
        assert gate.main(["--name", name], {"ENGSYS_NEEDS": needs(**fewer)}) == 1
        assert f"{job} (missing)" in capsys.readouterr().err


def test_gate_names_both_gates():
    assert gate.REQUIRED == {
        "Tests and quality gate": {
            "route",
            "code",
            "unit",
            "coverage",
            "plan",
            "mutation",
            "score",
        },
        "File checks gate": {
            "route",
            "lint",
            "format",
            "static-analysis",
            "dependency-audit",
            "secret-scan",
            "thresholds",
        },
    }


@pytest.mark.parametrize(
    ("text", "argv", "message"),
    [
        ("", [], "not valid JSON"),
        ("[]", [], "at least one job"),
        ("{}", [], "at least one job"),
        ('{"a": 3}', [], "Job a has no result"),
        ('{"a": {"result": null}}', [], "Job a has no result"),
        (needs(a="success"), ["--may-skip", "z"], "does not need: z"),
        (needs(b="success"), [], "a (missing)"),
    ],
)
def test_gate_fails_closed_on_bad_input(text, argv, message, capsys, test_gate):
    assert gate.main(["--name", "G", *argv], {"ENGSYS_NEEDS": text}) == 1
    assert message in capsys.readouterr().err


def test_gate_refuses_an_unknown_gate(capsys):
    assert gate.main(["--name", "Other"], {"ENGSYS_NEEDS": needs(a="success")}) == 1
    assert "does not know that gate" in capsys.readouterr().err


def test_gate_reads_the_environment(monkeypatch, capsys, test_gate):
    monkeypatch.setenv("ENGSYS_NEEDS", needs(a="success"))
    assert gate.main(["--name", "G"]) == 0
    assert capsys.readouterr().out == "G: PASS\n"


# install_tool


def archive(members: dict[str, bytes], kind: bytes = tarfile.REGTYPE) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.type = kind
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture
def pinned(monkeypatch):
    """Pin a fixture archive's digest in place of the real release's."""

    def pin(data: bytes) -> bytes:
        monkeypatch.setattr(install_tool, "SHA256", hashlib.sha256(data).hexdigest())
        return data

    return pin


def test_install_tool_writes_only_the_verified_binary(tmp_path, pinned, capsys):
    data = pinned(archive({"README.md": b"docs", "gitleaks": b"\x7fELF binary"}))
    urls = []

    def fetch(url):
        urls.append(url)
        return data

    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "bin")], fetch) == 0
    target = tmp_path / "bin" / "gitleaks"
    assert target.read_bytes() == b"\x7fELF binary"
    assert os.access(target, os.X_OK)
    assert sorted(path.name for path in (tmp_path / "bin").iterdir()) == ["gitleaks"]
    assert urls == [
        "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/"
        "gitleaks_8.30.1_linux_x64.tar.gz"
    ]
    assert "Installed gitleaks 8.30.1" in capsys.readouterr().err
    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "bin")], fetch) == 1
    assert "already installed" in capsys.readouterr().err


def test_install_tool_refuses_a_wrong_archive(tmp_path, pinned, capsys, monkeypatch):
    good = pinned(archive({"gitleaks": b"x"}))
    for data, message in (
        (good + b"tampered", "does not match"),
        (b"x" * (install_tool.MAX_ARCHIVE + 1), "larger than expected"),
    ):
        fetch = (lambda archive: lambda url: archive)(data)
        assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "a")], fetch) == 1
        assert message in capsys.readouterr().err
    missing = pinned(archive({"other": b"x"}))
    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "b")], lambda url: missing) == 1
    assert "gitleaks install failed" in capsys.readouterr().err
    link = pinned(archive({"gitleaks": b""}, tarfile.SYMTYPE))
    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "c")], lambda url: link) == 1
    assert "no regular gitleaks file" in capsys.readouterr().err
    assert not (tmp_path / "a" / "gitleaks").exists()


def test_install_tool_reports_an_unreadable_member(pinned, monkeypatch):
    data = pinned(archive({"gitleaks": b"x"}))
    monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda self, member: None)
    with pytest.raises(install_tool.InstallError, match="cannot be read"):
        install_tool.binary(data)


def test_install_tool_download_reads_at_most_the_limit(monkeypatch):
    sizes = []

    class Response(io.BytesIO):
        def read(self, size=-1):
            sizes.append(size)
            return b"data"

    def urlopen(url, timeout):
        assert url == "https://example.invalid/x" and timeout == 60
        return Response()

    monkeypatch.setattr(install_tool.urllib.request, "urlopen", urlopen)
    assert install_tool.download("https://example.invalid/x") == b"data"
    assert sizes == [install_tool.MAX_ARCHIVE + 1]


def test_install_tool_refuses_an_existing_target(tmp_path, pinned, capsys):
    data = pinned(archive({"gitleaks": b"verified"}))
    argv = ["gitleaks", "--bin", str(tmp_path / "bin")]
    assert install_tool.main(argv, lambda url: data) == 0
    assert install_tool.main(argv, lambda url: data) == 1
    assert "already installed" in capsys.readouterr().err
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "gitleaks").symlink_to(tmp_path / "nowhere")
    assert install_tool.main(["gitleaks", "--bin", str(tmp_path / "other")], lambda url: data) == 1


def tool_archive(member: str, payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        bundle.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_install_tool_pins_uv(tmp_path, monkeypatch, capsys):
    data = tool_archive("uv-x86_64-unknown-linux-gnu/uv", b"uv-binary")
    monkeypatch.setattr(install_tool, "UV_SHA256", hashlib.sha256(data).hexdigest())
    seen = []

    def fetch(url):
        seen.append(url)
        return data

    # A host runner can have a strict umask. The tool must still be executable by all.
    previous = os.umask(0o077)
    try:
        assert install_tool.main(["uv", "--bin", str(tmp_path / "bin")], fetch) == 0
    finally:
        os.umask(previous)
    assert seen == [install_tool.UV_URL]
    assert (tmp_path / "bin" / "uv").read_bytes() == b"uv-binary"
    assert (tmp_path / "bin" / "uv").stat().st_mode & 0o777 == 0o755
    assert "Installed uv 0.13.17" in capsys.readouterr().err
    # The real pin is never the test's archive.
    monkeypatch.undo()
    monkeypatch.setattr(install_tool, "host", lambda: ("Linux", "x86_64"))
    assert install_tool.main(["uv", "--bin", str(tmp_path / "other")], fetch) == 1
    assert "uv archive does not match its pinned SHA-256" in capsys.readouterr().err


def test_install_tool_pins_the_released_uv():
    uv = install_tool.tools()["uv"]
    assert uv.version == "0.13.17" == install_tool.UV_VERSION
    assert uv.url == (
        "https://github.com/astral-sh/uv/releases/download/0.13.17/"
        "uv-x86_64-unknown-linux-gnu.tar.gz"
    )
    assert uv.sha256 == "aed32e5d7f83da8d91dc5cd266791282eb2c4d0393ae825d26786d1cf72ac55c"
    assert uv.member == "uv-x86_64-unknown-linux-gnu/uv"
    assert install_tool.tools()["gitleaks"].member == "gitleaks"


def test_install_tool_refuses_an_unknown_tool(tmp_path, capsys):
    with pytest.raises(SystemExit):
        install_tool.main(["ruff", "--bin", str(tmp_path)], lambda url: b"")
    assert "invalid choice" in capsys.readouterr().err


def test_install_tool_names_the_tool_in_errors(tmp_path, monkeypatch, capsys):
    data = tool_archive("elsewhere/uv", b"x")
    monkeypatch.setattr(install_tool, "UV_SHA256", hashlib.sha256(data).hexdigest())
    assert install_tool.main(["uv", "--bin", str(tmp_path / "a")], lambda url: data) == 1
    assert "uv install failed" in capsys.readouterr().err
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "uv").write_text("old")
    assert install_tool.main(["uv", "--bin", str(tmp_path / "b")], lambda url: data) == 1
    assert "uv is already installed in that directory." in capsys.readouterr().err
    big = b"x" * (install_tool.MAX_ARCHIVE + 1)
    with pytest.raises(install_tool.InstallError, match="The uv archive is larger"):
        install_tool.binary(big, install_tool.tools()["uv"])


def test_gate_help_names_its_options(capsys, monkeypatch):
    monkeypatch.setenv("PYTHON_COLORS", "0")  # Python 3.14 argparse colors its output.
    with pytest.raises(SystemExit) as raised:
        gate.main(["--help"], {})
    assert raised.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert text.startswith("usage: gate [-h] --name NAME [--may-skip MAY_SKIP]")
    assert "--name NAME the gate's check name" in text
    assert "--may-skip MAY_SKIP a job allowed to be skipped this run" in text


def test_gate_requires_a_name(capsys, monkeypatch):
    monkeypatch.setenv("PYTHON_COLORS", "0")  # Python 3.14 argparse colors its output.
    with pytest.raises(SystemExit) as raised:
        gate.main([], {})
    assert raised.value.code == 2
    assert "the following arguments are required: --name" in capsys.readouterr().err


def test_gate_messages_are_whole(capsys):
    name = "File checks gate"
    every = dict.fromkeys(gate.REQUIRED[name], "success")
    assert gate.main(["--name", name], {"ENGSYS_NEEDS": needs(**every)}) == 0
    assert capsys.readouterr().out == f"{name}: PASS\n"
    assert gate.main(["--name", name], {}) == 1
    assert capsys.readouterr().err == f"{name}: The job results are not valid JSON.\n"
    assert gate.main(["--name", "Other gate"], {"ENGSYS_NEEDS": needs(**every)}) == 1
    assert capsys.readouterr().err == "Other gate: This script does not know that gate.\n"
    blocked = every | {"lint": "failure", "format": "skipped"}
    assert gate.main(["--name", name], {"ENGSYS_NEEDS": needs(**blocked)}) == 1
    assert capsys.readouterr().err == (
        f"{name}: jobs did not succeed: format (skipped), lint (failure)\n"
    )
    skips = ["--may-skip", "format", "--may-skip", "lint"]
    assert gate.main(["--name", name, *skips], {"ENGSYS_NEEDS": needs(**blocked)}) == 1
    assert capsys.readouterr().err == f"{name}: jobs did not succeed: lint (failure)\n"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{}", "The gate needs at least one job."),
        ("[1]", "The gate needs at least one job."),
        ('{"lint": {}}', "Job lint has no result."),
        ('{"lint": "success"}', "Job lint has no result."),
        ('{"lint": {"result": 1}}', "Job lint has no result."),
    ],
)
def test_gate_result_messages_are_whole(text, message):
    with pytest.raises(gate.GateError) as raised:
        gate.results(text)
    assert str(raised.value) == message


def test_gate_names_every_unknown_skip():
    with pytest.raises(gate.GateError) as raised:
        gate.failures({"lint": "success"}, {"b", "a"}, frozenset())
    assert str(raised.value) == "May-skip names a job the gate does not need: a, b"


# protected changes

LISTING = Path(__file__).resolve().parents[1] / "ci" / "protected.toml"


def history(path: Path, before: dict[str, bytes], after: dict[str, bytes]) -> tuple[Path, str, str]:
    """A repository with two commits: ``before``, then ``after`` in place of it."""
    work = path / "history"
    env = thresholds.git_environment() | {
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
    }

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(work), *args], env=env, check=True, capture_output=True
        )
        return done.stdout.decode().strip()

    subprocess.run(["git", "init", "-q", str(work)], env=env, check=True)
    commits = []
    for files in (before, after):
        git("rm", "-rq", "--ignore-unmatch", ".")
        for name, data in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_bytes(data)
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", "c")
        commits.append(git("rev-parse", "HEAD"))
    return work / ".git", commits[0], commits[1]


@pytest.mark.parametrize(
    "path",
    [
        "ci/protected.toml",
        ".github/workflows/ci.yml",
        ".github/workflows/promotion.yml",
        ".github/CODEOWNERS",
        "ci/gate.py",
        "ci/gates.toml",
        "ci/checks/pyproject.toml",
        "ci/checks/uv.lock",
        "ci/generated.toml",
        "ci/verify_promotion.py",
        "conftest.py",
        "tests/conftest.py",
        "harness_tests/deep/conftest.py",
        "pyproject.toml",
        ".python-version",
        "uv.lock",
        "src/engsys/scope.py",
        "src/engsys/mutation.py",
        "src/engsys/cli.py",
        "src/engsys/evidence.py",
        "src/engsys/gates.py",
        "src/engsys/workspace.py",
        "src/engsys/config.py",
        "src/engsys/host_config.py",
        "src/engsys/__init__.py",
        "pytest.toml",
        "tests/.pytest.ini",
    ],
)
def test_the_list_protects_itself_the_gates_the_test_settings_and_the_host_settings(path):
    patterns = thresholds.protected_list(LISTING)
    assert any(thresholds.matches(item, path) for item in patterns)


@pytest.mark.parametrize(
    "path",
    [
        "src/engsys/report.py",
        "docs/gates.md",
        "tests/test_scope.py",
        # Exempt until the next release into prod (#287).
        "install/deploy.py",
        "install/upgrade_runner.py",
        "installer.py",
        "tox.ini.bak",
        "cifoo.py",
    ],
)
def test_other_paths_are_not_protected(path):
    patterns = thresholds.protected_list(LISTING)
    assert not any(thresholds.matches(item, path) for item in patterns)


def test_deletes_and_renames_count_for_the_old_and_the_new_path(tmp_path, capsys):
    listing = gates_file(tmp_path / "p.toml", '[protected]\npaths = ["ci/**", "pyproject.toml"]\n')
    before = {
        "ci/a.py": b"a = 1\n",
        "src/b.py": b"b = 1\n",
        "pyproject.toml": b"x\n",
        "c.md": b"c\n",
    }
    # ci/a.py moves out of ci/, src/b.py moves into it, and pyproject.toml is deleted.
    after = {"src/a.py": b"a = 1\n", "ci/b.py": b"b = 1\n", "c.md": b"c\n"}
    git_dir, base, head = history(tmp_path, before, after)
    found = thresholds.protected_changes(git_dir, base, head, listing)
    assert found == ["ci/a.py", "ci/b.py", "pyproject.toml"]
    assert (
        capsys.readouterr().out == "Protected paths: 5 changed files checked against 2 patterns.\n"
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (None, "trusted p.toml is missing"),
        ("", "lists no protected paths"),
        ("[protected]\npaths = []\n", "lists no protected paths"),
        ('protected = "ci/**"\n', "lists no protected paths"),
        ('[protected]\npaths = "ci/**"\n', "lists no protected paths"),
        ("[protected\n", "not valid TOML"),
        ("[protected]\npaths = [3]\n", "must be a string"),
        ('[protected]\npaths = ["ci/*.py"]\n', "not a supported pattern"),
        ('[protected]\npaths = ["**/a/b.py"]\n', "not a supported pattern"),
        ('[protected]\npaths = ["../x"]\n', "not a supported pattern"),
        ('[protected]\npaths = ["/x"]\n', "not a supported pattern"),
        ('[protected]\npaths = ["a//b"]\n', "not a supported pattern"),
        ('[protected]\npaths = ["a b"]\n', "not a supported pattern"),
    ],
)
def test_a_missing_empty_or_unreadable_list_fails(tmp_path, body, message, capsys):
    listing = tmp_path / "p.toml"
    if body is not None:
        listing.write_text(body)
    with pytest.raises(thresholds.ThresholdError, match=message):
        thresholds.protected_list(listing)
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    git_dir, base, head = history(tmp_path, {"a": b"a"}, {"a": b"b"})
    argv = ["--trusted", str(trusted), "--subject", str(trusted), "--protected", str(listing)]
    argv += ["--git-dir", str(git_dir), "--merge-base", base]
    assert thresholds.main(argv, {"ENGSYS_HEAD_SHA": head}) == 1
    assert "Threshold check failed:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "protected"),
    [
        *(
            (f"{folder}{name}", True)
            for folder in ("", "tests/")
            for name in (
                "pytest.toml",
                ".pytest.toml",
                "pytest.ini",
                ".pytest.ini",
                "pyproject.toml",
                "tox.ini",
                "setup.cfg",
            )
        ),
        ("tests/test_new_feature.py", False),
    ],
)
def test_creating_a_pytest_settings_file_in_any_folder_needs_approval(tmp_path, path, protected):
    git_dir, base, head = history(
        tmp_path, {"README.md": b"a\n"}, {"README.md": b"a\n", path: b"[pytest]\n"}
    )
    found = thresholds.protected_changes(git_dir, base, head, LISTING)
    assert found == ([path] if protected else [])


def test_the_command_passes_the_protected_changes_it_finds_to_the_check(tmp_path, monkeypatch):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    listing = gates_file(tmp_path / "p.toml", '[protected]\npaths = ["**/conftest.py"]\n')
    git_dir, base, head = history(
        tmp_path, {"tests/conftest.py": b"a\n"}, {"tests/conftest.py": b"b\n"}
    )
    seen = []
    monkeypatch.setattr(thresholds, "check", lambda *a, **k: seen.append(k["protected"]) or 1)
    argv = ["--trusted", str(trusted), "--subject", str(trusted), "--protected", str(listing)]
    argv += ["--git-dir", str(git_dir), "--merge-base", base]
    assert thresholds.main(argv, {"ENGSYS_HEAD_SHA": head}) == 1
    assert seen == [["tests/conftest.py"]]


def test_a_protected_change_blocks_until_a_maintainer_approves_and_another_passes(tmp_path, capsys):
    trusted = gates_file(tmp_path / "t.toml", "[thresholds]\ncoverage = 90\n")
    listing = gates_file(tmp_path / "p.toml", '[protected]\npaths = ["**/conftest.py"]\n')
    git_dir, base, head = history(
        tmp_path, {"tests/conftest.py": b"a\n"}, {"tests/conftest.py": b"b\n"}
    )
    environ = {
        "GITHUB_REPOSITORY": "example-org/example",
        "ENGSYS_HEAD_SHA": head,
        "ENGSYS_PULL_NUMBER": "7",
        "ENGSYS_THRESHOLD_APPROVERS": "alice",
    }
    found = thresholds.protected_changes(git_dir, base, head, listing)
    assert found == ["tests/conftest.py"]
    capsys.readouterr()
    fetch, _ = pages([])
    assert thresholds.check(trusted, trusted, environ, fetch, protected=found) == 1
    out = capsys.readouterr().out
    assert out == (
        "Thresholds: none lowered.\n"
        "Protected changes: tests/conftest.py.\n"
        "A maintainer must approve the current head, then re-run this check.\n"
    )
    fetch, _ = pages([review("alice", "APPROVED", head)])
    assert thresholds.check(trusted, trusted, environ, fetch, protected=found) == 0
    assert "approved the current head: PASS" in capsys.readouterr().out
    # A change to an unprotected file passes with no approval and no call to GitHub.
    git_dir, base, head = history(tmp_path / "2", {"src/a.py": b"a\n"}, {"src/a.py": b"b\n"})
    argv = ["--trusted", str(trusted), "--subject", str(trusted), "--protected", str(listing)]
    argv += ["--git-dir", str(git_dir), "--merge-base", base]
    assert thresholds.main(argv, {"ENGSYS_HEAD_SHA": head}) == 0
    assert capsys.readouterr().out == (
        "Protected paths: 1 changed files checked against 1 patterns.\n"
        "Thresholds: none lowered.\n"
        "Protected paths: none changed.\n"
    )


def test_changed_paths_needs_full_commit_shas(tmp_path):
    git_dir, base, head = history(tmp_path, {"a": b"a"}, {"a": b"b"})
    with pytest.raises(thresholds.ThresholdError, match="full commit SHAs"):
        thresholds.changed_paths(git_dir, "HEAD", head)
    with pytest.raises(thresholds.ThresholdError, match="full commit SHAs"):
        thresholds.changed_paths(git_dir, base, "")
