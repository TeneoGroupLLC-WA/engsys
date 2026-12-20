"""Exercise the real nft parser in a disposable user and network namespace."""

import shutil
import subprocess
import sys

import pytest

from install.firewall import HOST_INCLUDE, HOST_STOP_RULES, policy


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


def test_kernel_preserves_filter_during_host_reload_with_a_live_worker(tmp_path):
    if sys.platform != "linux" or not all(shutil.which(name) for name in ("unshare", "nft", "ip")):
        pytest.skip("Linux user/network namespaces, nft and ip are required.")
    namespace = ("unshare", "--user", "--map-root-user", "--net")
    baseline = subprocess.run(
        (*namespace, "nft", "--check", "--file", "-"),
        input="table inet example {}\n",
        text=True,
        capture_output=True,
        check=False,
    )
    if baseline.returncode:
        pytest.skip("nft is unavailable inside a private namespace: " + baseline.stderr.strip())
    owner = tmp_path / "runners" / "example-org"
    owner.mkdir(parents=True)
    rules = policy("engsys_example", 301, "127.0.0.53", ())
    # The disposable namespace maps only the invoking UID, as namespace root.
    (owner / "egress.nft").write_text(rules.replace("meta skuid 301 ", "meta skuid 0 "))
    include_path = str(owner.parent / "*" / "egress.nft")
    start_path = tmp_path / "start.nft"
    stop_path = tmp_path / "stop.nft"
    start_path.write_text(
        "flush ruleset\ntable inet host_fixture {}\n"
        + HOST_INCLUDE.replace("/etc/engsys/runners/*/egress.nft", include_path)
        + "\n"
    )
    stop_path.write_text(HOST_STOP_RULES.replace("/etc/engsys/runners/*/egress.nft", include_path))
    pending = owner / ".egress.nft.pending"
    check = (*namespace, "nft", "--check", "--file", "-")
    for base in (start_path, stop_path):
        batch = f'include "{base}"\ninclude "{pending}"\n'
        pending.write_text(policy("engsys_candidate", 302, "127.0.0.53", ()))
        result = subprocess.run(check, input=batch, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
        pending.write_text("invalid nftables fragment\n")
        result = subprocess.run(check, input=batch, text=True, capture_output=True, check=False)
        assert result.returncode != 0
        result = subprocess.run(
            (*namespace, "nft", "--check", "--file", str(base)),
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    script = """
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from install import runtime

subprocess.run(("ip", "link", "set", "lo", "up"), check=True)
table = "engsys_example"
def load(path):
    subprocess.run(("nft", "--file", path), check=True)

load(sys.argv[1])
expected = runtime.policy_digest(table)
worker_code = '''
import socket
import sys
for line in sys.stdin:
    address, port = line.split()
    try:
        with socket.create_connection((address, int(port)), timeout=0.2):
            print("connected", flush=True)
    except OSError:
        print("blocked", flush=True)
'''
with (
    socket.create_server(("127.0.0.1", 0)) as v4,
    subprocess.Popen(
        (sys.executable, "-c", worker_code), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, bufsize=1,
    ) as worker,
):
    try:
        def probe():
            worker.stdin.write(f"127.0.0.1 {v4.getsockname()[1]}\\n")
            worker.stdin.flush()
            assert worker.stdout.readline().strip() == "blocked"

        probe()
        for phase in (sys.argv[2], sys.argv[1]):
            load(phase)
            assert runtime.policy_digest(table) == expected
            probe()
        assert worker.poll() is None
        directory = Path(sys.argv[1]).parent
        (directory / "policy.sha256").write_text(expected + "\\n")
        subprocess.run(("nft", "delete", "table", "inet", table), check=True)
        unit = "engsys-example.service"
        spec = SimpleNamespace(mount="/", uuid="", unit=unit, table=table)
        run = subprocess.run

        def run_in_namespace(args, **options):
            if args[0] != runtime.SYSTEMCTL:
                return run(args, **options)
            if args[1:4] == ("kill", "--kill-whom=all", "--signal=SIGKILL"):
                assert args[4] == unit
                worker.kill()
            else:
                assert args[1] == "stop"

        with (
            patch.object(runtime, "mount_check"),
            patch.object(runtime, "identity_check"),
            patch.object(runtime.subprocess, "run", side_effect=run_in_namespace),
        ):
            try:
                runtime.watch(spec, directory)
            except subprocess.CalledProcessError:
                pass
            else:
                raise AssertionError("Missing runner policy was not detected")
        assert worker.wait(timeout=2) == -9
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
"""
    result = subprocess.run(
        (*namespace, sys.executable, "-c", script, str(start_path), str(stop_path)),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
