#!/usr/bin/python3 -I
"""Run a command with fresh IPv4 and IPv6 loopback in a rootless Linux namespace.

The namespace also holds one non-loopback test address on `lo` with no route,
for tests that probe a host's own interface addresses. Enumerating interfaces through
netlink (getifaddrs) stays blocked by the runner unit.
"""

import fcntl
import os
import socket
import struct
import sys
from pathlib import Path

LAUNCHER = "engsys-loopback"
# RFC 2544 benchmarking range: never routed, so it cannot shadow a real network.
TEST_ADDRESS = "198.18.0.1"
TEST_LABEL = b"lo:1"
INTERFACE = "16sh22x"  # Linux x86-64 struct ifreq with ifr_flags.
ADDRESS = "16sH2x4s16x"  # Linux x86-64 struct ifreq with an IPv4 sockaddr.
SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
SIOCSIFADDR = 0x8916
SIOCSIFNETMASK = 0x891C
IFF_UP = 1
CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000


def isolate() -> None:
    uid, gid = os.getuid(), os.getgid()
    if not uid or not gid or uid != os.geteuid() or gid != os.getegid():
        raise ValueError("Run as an unprivileged runner account.")
    # The kernel creates the user namespace first, granting authority only in
    # the new network namespace. No interfaces or routes are copied from the host.
    unshare = getattr(os, "unshare", None)
    if unshare is None:
        raise ValueError("Private loopback requires Linux and Python 3.12 or higher.")
    unshare(CLONE_NEWUSER | CLONE_NEWNET)
    for name, value in (
        ("uid_map", f"{uid} {uid} 1"),
        ("setgroups", "deny"),
        ("gid_map", f"{gid} {gid} 1"),
    ):
        (Path("/proc/self") / name).write_text(value + "\n", encoding="ascii")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
        request = struct.pack(INTERFACE, b"lo", 0)
        _, flags = struct.unpack(INTERFACE, fcntl.ioctl(control, SIOCGIFFLAGS, request))
        fcntl.ioctl(control, SIOCSIFFLAGS, struct.pack(INTERFACE, b"lo", flags | IFF_UP))
        # A host prefix keeps the rest of the range unreachable.
        for operation, value in ((SIOCSIFADDR, TEST_ADDRESS), (SIOCSIFNETMASK, "255.255.255.255")):
            fcntl.ioctl(
                control,
                operation,
                struct.pack(ADDRESS, TEST_LABEL, socket.AF_INET, socket.inet_aton(value)),
            )


def verify_host(ports: list[int]) -> None:
    for address, port in zip(("127.0.0.1", "::1"), ports, strict=True):
        try:
            with socket.create_connection((address, port), timeout=1):
                raise ValueError(f"The runner reached the host loopback probe on {address}.")
        except (TimeoutError, ConnectionRefusedError, PermissionError):
            pass
    # The service allows the test address for the namespaces, so the host
    # firewall alone must keep the runner from reaching it on the host.
    try:
        with socket.create_connection((TEST_ADDRESS, ports[0]), timeout=1):
            raise ValueError(f"The runner reached {TEST_ADDRESS} on the host.")
    except OSError:
        pass


def verify_private(ports: list[int]) -> None:
    for family, address, port in zip(
        (socket.AF_INET, socket.AF_INET6, socket.AF_INET),
        ("127.0.0.1", "::1", TEST_ADDRESS),
        [*ports, 0],
        strict=True,
    ):
        with socket.create_server((address, port), family=family) as server:
            server.settimeout(1)
            with socket.create_connection((address, server.getsockname()[1]), timeout=1):
                server.accept()[0].close()


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["--verify"]:
            ports = [int(port) for port in argv[1:]]
            verify_host(ports)
            # Re-exec after bringing the interface up so the probe's sockets
            # use the same unprivileged context as workflow commands.
            isolate()
            os.execv(sys.executable, [sys.executable, "-I", __file__, "--probe", *argv[1:]])
        elif argv[:1] == ["--probe"]:
            verify_private([int(port) for port in argv[1:]])
        elif argv[:1] == ["--"] and len(argv) > 1:
            isolate()
            os.execvp(argv[1], argv[1:])
        else:
            raise ValueError("Usage: engsys-loopback -- COMMAND [ARG ...]")
        return 0
    except (OSError, ValueError) as error:
        print(f"engsys-loopback: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
