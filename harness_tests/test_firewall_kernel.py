"""Exercise the real nft parser in a disposable user and network namespace."""

import shutil
import subprocess
import sys

import pytest

from install.firewall import policy


def test_kernel_accepts_the_generated_host_policy():
    if sys.platform != "linux" or not all(shutil.which(name) for name in ("unshare", "nft")):
        pytest.skip("Linux user/network namespaces and nft are required.")
    command = ("unshare", "--user", "--map-root-user", "--net", "nft", "--check", "--file", "-")
    baseline = subprocess.run(
        command, input="table inet example {}\n", text=True, capture_output=True, check=False
    )
    if baseline.returncode:
        pytest.skip("nft is unavailable inside a private namespace: " + baseline.stderr.strip())
    rules = policy("engsys_example", 301, "127.0.0.53", ("10.1.0.0/16", "2001:db8::/32"))
    result = subprocess.run(command, input=rules, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
