"""Exercise the actual rootless loopback launcher on Linux."""

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

PROBE = """
import socket
import sys
import time

with open("/proc/self/status") as status:
    assert all(
        int(line.split()[1], 16) == 0 for line in status if line.startswith(("CapPrm:", "CapEff:"))
    )
with open("/proc/self/net/dev") as interfaces:
    assert [line.split(":")[0].strip() for line in interfaces if ":" in line] == ["lo"]
for family, address, port in [
    (socket.AF_INET, "127.0.0.1", int(sys.argv[1])),
    (socket.AF_INET6, "::1", int(sys.argv[2])),
]:
    with socket.socket(family) as client:
        client.settimeout(1)
        assert client.connect_ex((address, port)) != 0
    with socket.create_server((address, port), family=family) as server:
        time.sleep(0.1)
        with socket.create_connection((address, port), timeout=1):
            server.accept()[0].close()
"""


def test_rootless_shards_reuse_ports_without_reaching_host_loopback():
    if sys.platform != "linux" or not os.getuid() or not shutil.which("unshare"):
        pytest.skip("Linux and an unprivileged user are required.")
    if not hasattr(os, "unshare") or not socket.has_ipv6:
        pytest.skip("Python namespace support and IPv6 are required.")
    apparmor = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if apparmor.is_file() and apparmor.read_text().strip() == "1":
        pytest.skip("Host AppArmor policy restricts unprivileged user namespaces.")
    baseline = subprocess.run(
        ["unshare", "--user", "--map-current-user", "--net", "true"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if baseline.returncode:
        pytest.skip(f"User and network namespaces unavailable: {baseline.stderr.strip()}")
    launcher = Path(__file__).resolve().parents[1] / "install/loopback.py"
    with (
        socket.create_server(("127.0.0.1", 0)) as ipv4,
        socket.create_server(("::1", 0), family=socket.AF_INET6) as ipv6,
    ):
        command = [
            sys.executable,
            "-I",
            str(launcher),
            "--",
            sys.executable,
            "-I",
            "-c",
            PROBE,
            str(ipv4.getsockname()[1]),
            str(ipv6.getsockname()[1]),
        ]
        with (
            subprocess.Popen(command, stderr=subprocess.PIPE, text=True) as first,
            subprocess.Popen(command, stderr=subprocess.PIPE, text=True) as second,
        ):
            for shard in (first, second):
                _, errors = shard.communicate(timeout=10)
                assert shard.returncode == 0, errors
