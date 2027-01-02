"""Run one job in a single-use VM guest, then power off.

The base image runs this at boot as root through engsys-vm-guest.service. It reads the seed
disk the launcher attached as the second drive, configures the network, starts the
just-in-time runner once as the runner account, and powers the guest off when the runner
exits or anything fails. Standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

SEED = Path("/dev/vdb")
PROC = Path("/proc")
MEMORY_SAMPLE_SEC = 2.0
NET = Path("/sys/class/net")
RESOLV = Path("/etc/resolv.conf")
RUNNER = Path("/opt/actions-runner")
ACCOUNT = "runner"
IP = "/usr/sbin/ip"
GROWPART = "/usr/bin/growpart"
RESIZE2FS = "/usr/sbin/resize2fs"
SYSTEMCTL = "/usr/bin/systemctl"
RUNUSER = "/usr/sbin/runuser"
CONTAINER_UNITS = ("containerd.service", "docker.service")
TIMEOUT = "/usr/bin/timeout"
UDEVADM = "/usr/bin/udevadm"
ENGINE_START_SEC = 300
DEVICE_WAIT_SEC = 60
NAME = re.compile(r"engsys-vm-[a-z0-9-]{1,12}_[0-9]{1,2}-[0-9a-f]{1,32}")
MAC = re.compile(r"52:54:00:e5:00:[0-9a-f]{2}")
LIMIT = 1 << 20
TOKEN = re.compile(r"[0-9a-f]{32}")
# The controller looks for this line and the request's token on the console.
TEST_PASSED = "engsys-vm-test-passed"
GITHUB = "api.github.com"
CONNECT_SEC = 30

Runner = Callable[[Sequence[str]], int]


class SeedError(Exception):
    """The seed disk is missing or malformed."""


@dataclass(frozen=True)
class Seed:
    name: str
    config: str
    address: ipaddress.IPv4Interface
    gateway: ipaddress.IPv4Address
    resolvers: tuple[ipaddress.IPv4Address, ...]
    mac: str
    # For a test boot, the request's token. No job runs then.
    test: str = ""


def read_seed(path: Path = SEED) -> Seed:
    """Read and validate the seed files from the tar archive on the seed disk."""
    files: dict[str, bytes] = {}
    with path.open("rb") as device, tarfile.open(fileobj=device, mode="r:") as archive:
        for member in archive:
            if member.isfile() and member.name.startswith("engsys/") and member.size <= LIMIT:
                stream = archive.extractfile(member)
                if stream is not None:
                    files[member.name] = stream.read()
    try:
        name = files["engsys/name"].decode("ascii").strip()
        config = files["engsys/jitconfig"].decode("ascii").strip()
        network = json.loads(files["engsys/network.json"])
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SeedError(f"The seed disk is incomplete: {error}") from error
    if not NAME.fullmatch(name):
        raise SeedError("The seed disk has an invalid runner name.")
    if not re.fullmatch(r"[A-Za-z0-9+/=]{1,65536}", config):
        raise SeedError("The seed disk has an invalid runner configuration.")
    try:
        address = ipaddress.IPv4Interface(network["address"])
        gateway = ipaddress.IPv4Address(network["gateway"])
        resolvers = tuple(ipaddress.IPv4Address(item) for item in network["resolvers"])
        mac = str(network["mac"])
    except (KeyError, TypeError, ValueError) as error:
        raise SeedError(f"The seed disk has invalid network settings: {error}") from error
    if gateway not in address.network or not 1 <= len(resolvers) <= 3 or not MAC.fullmatch(mac):
        raise SeedError("The seed disk has inconsistent network settings.")
    test = files.get("engsys/test", b"").decode("ascii", "replace").strip()
    if "engsys/test" in files and not TOKEN.fullmatch(test):
        raise SeedError("The seed disk has an invalid test token.")
    return Seed(name, config, address, gateway, resolvers, mac, test)


def wait(ready: Callable[[], object], sleep: Callable[[float], None]) -> object:
    """Retry a device lookup for up to a minute: udev may add the device late."""
    for _ in range(DEVICE_WAIT_SEC - 1):
        try:
            return ready()
        except (OSError, SeedError):
            sleep(1)
    return ready()


def interface(mac: str, net: Path = NET) -> str:
    """The name of the network interface with the seed's MAC address."""
    for item in sorted(net.iterdir()):
        try:
            if (item / "address").read_text(encoding="ascii").strip() == mac:
                return item.name
        except OSError:
            continue
    raise SeedError(f"No network interface has the MAC address {mac}.")


def execute(args: Sequence[str]) -> int:
    return subprocess.run(args, check=False).returncode


def require(run: Runner, *args: str) -> None:
    if run(args):
        raise SeedError(f"{' '.join(args)} failed.")


def configure(seed: Seed, run: Runner, device: str, resolv: Path = RESOLV) -> None:
    require(run, IP, "address", "flush", "dev", device)
    require(run, IP, "address", "add", str(seed.address), "dev", device)
    require(run, IP, "link", "set", "dev", device, "up")
    require(run, IP, "route", "replace", "default", "via", str(seed.gateway), "dev", device)
    # Replace any link to a local stub resolver: the guest may query only these resolvers.
    resolv.unlink(missing_ok=True)
    resolv.write_text("".join(f"nameserver {item}\n" for item in seed.resolvers), "ascii")


class MemoryWatch:
    """Track the guest's lowest available memory while the job runs, so the console shows
    how much of the VM's memory the job needed."""

    def __init__(self, proc: Path = PROC, interval: float = MEMORY_SAMPLE_SEC) -> None:
        self.proc = proc
        self.interval = interval
        self.lowest: int | None = None
        self.total: int | None = None
        # Counters at the start, so the report covers the job and not the boot.
        self.base: dict[str, float] = {}
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def fields(self, name: str) -> dict[str, str]:
        lines = (self.proc / name).read_text("ascii").splitlines()
        return dict(line.split(maxsplit=1) for line in lines if " " in line)

    def sample(self) -> None:
        try:
            info = self.fields("meminfo")
            available = int(info["MemAvailable:"].split()[0]) >> 10
            self.total = int(info["MemTotal:"].split()[0]) >> 10
        except (OSError, KeyError, ValueError, IndexError):
            return
        self.lowest = available if self.lowest is None else min(self.lowest, available)

    def loop(self) -> None:
        while not self.done.wait(self.interval):
            self.sample()

    def counters(self) -> dict[str, float]:
        found: dict[str, float] = {}
        try:
            some = self.fields("pressure/memory")["some"]
            found["stalled"] = int(some.rsplit("total=", 1)[1]) / 1e6
        except (OSError, KeyError, ValueError, IndexError):
            pass
        try:
            found["oom"] = int(self.fields("vmstat")["oom_kill"])
        except (OSError, KeyError, ValueError):
            pass
        return found

    def start(self) -> None:
        self.base = self.counters()
        self.sample()
        self.thread.start()

    def report(self) -> str:
        # Stop the sampler first, so the last reading is not racing it.
        self.done.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)
        self.sample()
        parts = []
        if self.lowest is not None:
            parts.append(f"lowest available {self.lowest} MiB of {self.total} MiB")
        now = self.counters()
        # Without a reading at the start, a total would include the boot, so leave it out.
        if "stalled" in now and "stalled" in self.base:
            parts.append(f"stalled on memory {now['stalled'] - self.base['stalled']:.1f} s")
        if "oom" in now and "oom" in self.base:
            parts.append(f"OOM kills {int(now['oom'] - self.base['oom'])}")
        return "Guest memory: " + ("; ".join(parts) or "unavailable") + "."


def grow(run: Runner) -> None:
    """Grow the root file system to the overlay's size. Best effort: the job may not need it."""
    if run((GROWPART, "/dev/vda", "1")) in (0, 1):
        run((RESIZE2FS, "/dev/vda1"))


def reach(host: str = GITHUB) -> None:
    """Open a verified TLS connection to the host, and close it."""
    context = ssl.create_default_context()
    with (
        socket.create_connection((host, 443), timeout=CONNECT_SEC) as plain,
        context.wrap_socket(plain, server_hostname=host),
    ):
        pass


def check_image(seed: Seed, run: Runner, connect: Callable[[], None]) -> None:
    """The test boot: start the runner program only to print its version, and reach GitHub."""
    listener = str(RUNNER / "bin" / "Runner.Listener")
    require(
        run, TIMEOUT, str(ENGINE_START_SEC), RUNUSER, "-u", ACCOUNT, "--", listener, "--version"
    )
    connect()
    print(f"{TEST_PASSED} {seed.test}", flush=True)


def main(
    argv: list[str] | None = None,
    run: Runner = execute,
    seed_path: Path = SEED,
    net: Path = NET,
    resolv: Path = RESOLV,
    sleep: Callable[[float], None] = time.sleep,
    watch: MemoryWatch | None = None,
    connect: Callable[[], None] = reach,
) -> int:
    del argv
    status = 1
    watch = watch or MemoryWatch()
    try:
        seed = cast(Seed, wait(lambda: read_seed(seed_path), sleep))
        # Let udev finish naming devices, so the interface keeps the name found here.
        run((UDEVADM, "settle", f"--timeout={DEVICE_WAIT_SEC}"))
        device = cast(str, wait(lambda: interface(seed.mac, net), sleep))
        grow(run)
        configure(seed, run, device, resolv)
        # Start the container engine only now, so it sees the guest's address and resolvers.
        # Bound the wait: a stalled engine must not keep the guest from powering off.
        require(run, TIMEOUT, str(ENGINE_START_SEC), SYSTEMCTL, "start", *CONTAINER_UNITS)
        if seed.test:
            check_image(seed, run, connect)
            # The finally clause below still powers the guest off.
            return 0
        print(f"Starting runner {seed.name}.", flush=True)
        watch.start()
        status = run(
            (
                RUNUSER,
                "-u",
                ACCOUNT,
                "--",
                str(RUNNER / "run.sh"),
                "--jitconfig",
                seed.config,
            )
        )
        print(f"Runner exited with status {status}.", flush=True)
        print(watch.report(), flush=True)
    except (OSError, tarfile.TarError, SeedError) as error:
        print(f"Guest setup failed: {error}", file=sys.stderr, flush=True)
    finally:
        # A single-use guest never outlives its runner, whatever happened.
        run((SYSTEMCTL, "poweroff", "--no-block"))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
