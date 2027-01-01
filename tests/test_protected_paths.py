"""Check the repository's own protected list against changes that its patterns must catch."""

import pytest

from ci import thresholds
from tests.test_ci_lanes import LISTING, history


@pytest.mark.parametrize(
    "name",
    [
        "conftest.py",
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "tox.ini",
        "setup.cfg",
    ],
)
def test_a_test_settings_file_deep_in_the_tree_needs_approval(tmp_path, name):
    path = f"harness_tests/deep/er/{name}"
    git_dir, base, head = history(tmp_path, {"a": b"a\n"}, {"a": b"a\n", path: b"x\n"})
    assert thresholds.protected_changes(git_dir, base, head, LISTING) == [path]


LOCK = b"""version = 1
revision = 3
requires-python = ">=3.14"

[[package]]
name = "engsys"
version = "0.1.0"
source = { editable = "." }

[[package]]
name = "pytest"
version = "9.0.0"
source = { registry = "https://pypi.org/simple" }
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"revision = 3", b"revision = 5"),
        (b'requires-python = ">=3.14"', b'requires-python = ">=3.13"'),
        (b'version = "0.1.0"', b'version = "0.2.0"'),
        (b'editable = "."', b'virtual = "."'),
    ],
    ids=["revision", "python", "project-version", "project-source"],
)
def test_a_lockfile_change_that_moves_no_package_needs_approval(tmp_path, old, new):
    changed = LOCK.replace(old, new)
    assert changed != LOCK
    git_dir, base, head = history(tmp_path, {"uv.lock": LOCK}, {"uv.lock": changed})
    assert thresholds.protected_changes(git_dir, base, head, LISTING) == ["uv.lock"]
