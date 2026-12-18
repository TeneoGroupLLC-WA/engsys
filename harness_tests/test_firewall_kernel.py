"""Validate restore syntax in a disposable Linux namespace when available."""

import os
import shutil
import subprocess
import sys

import pytest

from install.firewall import policies


def test_legacy_restore_accepts_pilot_rules_without_committing(tmp_path):
    binaries = ("iptables-legacy-restore", "ip6tables-legacy-restore")
    if sys.platform != "linux" or not all(shutil.which(name) for name in ("unshare", *binaries)):
        pytest.skip("Linux user/network namespaces and both legacy restore tools are required.")
    env = os.environ | {"XTABLES_LOCKFILE": str(tmp_path / "xtables.lock")}
    rules = policies(
        "example",
        "br-example",
        "10.99.0.10",
        "10.99.0.1",
        "eth0",
        ("10.0.0.0/8",),
    )
    for binary, policy in zip(binaries, rules, strict=True):
        command = ("unshare", "--user", "--map-root-user", "--net", binary, "--test", "--noflush")
        baseline = subprocess.run(
            command,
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
        result = subprocess.run(
            command,
            input=policy,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
