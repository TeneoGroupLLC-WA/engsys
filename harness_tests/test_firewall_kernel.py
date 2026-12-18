"""Validate restore syntax in a disposable Linux namespace when available."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from install import firewall


def test_legacy_restore_accepts_pilot_rules_without_committing(tmp_path):
    binaries = ("iptables-legacy-restore", "ip6tables-legacy-restore")
    if sys.platform != "linux" or not all(shutil.which(name) for name in ("unshare", *binaries)):
        pytest.skip("Linux user/network namespaces and both legacy restore tools are required.")
    env = os.environ | {"XTABLES_LOCKFILE": str(tmp_path / "xtables.lock")}
    namespace = ("unshare", "--user", "--map-root-user", "--net")
    for binary in binaries:
        baseline = subprocess.run(
            (*namespace, binary, "--test", "--noflush"),
            input="*filter\nCOMMIT\n",
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        if baseline.returncode:
            pytest.skip(
                "Legacy restore unavailable in a private network namespace: "
                + baseline.stderr.strip()
            )
    exercise = """\
import runpy
import sys

guard = runpy.run_path(sys.argv[1])
policies = guard["policies"](
    "example", "br-example", "10.99.0.10", "10.99.0.1", "eth0", ("10.0.0.0/8",)
)
for binary, rules in zip(("iptables", "ip6tables"), policies, strict=True):
    guard["apply_rules"](binary, "example", rules, test=True)
"""
    result = subprocess.run(
        (*namespace, sys.executable, "-I", "-c", exercise, str(Path(firewall.__file__).resolve())),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
