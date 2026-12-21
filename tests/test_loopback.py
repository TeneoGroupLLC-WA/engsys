import socket
import struct
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from install import loopback


def test_isolate_maps_only_runner_identity_and_brings_up_lo(monkeypatch, tmp_path):
    monkeypatch.setattr(loopback.os, "getuid", lambda: 734)
    monkeypatch.setattr(loopback.os, "geteuid", lambda: 734)
    monkeypatch.setattr(loopback.os, "getgid", lambda: 523)
    monkeypatch.setattr(loopback.os, "getegid", lambda: 523)
    monkeypatch.setattr(loopback, "Path", lambda value: tmp_path / value.removeprefix("/"))
    (tmp_path / "proc/self").mkdir(parents=True)
    namespaces = []
    monkeypatch.setattr(loopback.os, "unshare", namespaces.append, raising=False)
    requests = []

    def ioctl(control, operation, payload):
        assert control.family == socket.AF_INET and control.type == socket.SOCK_DGRAM
        assert len(payload) == 40
        if operation in (0x8913, 0x8914):
            name, flags = struct.unpack("16sh22x", payload)
            requests.append((operation, name.rstrip(b"\0"), flags))
        else:
            name, family, port, address, tail = struct.unpack("16sH2s4s16s", payload)
            assert family == socket.AF_INET and port == bytes(2) and tail == bytes(16)
            requests.append((operation, name.rstrip(b"\0"), socket.inet_ntoa(address)))
        return struct.pack("16sh22x", b"lo", 8)

    monkeypatch.setattr(loopback.fcntl, "ioctl", ioctl)
    loopback.isolate()
    assert namespaces == [0x50000000]
    assert (tmp_path / "proc/self/uid_map").read_text() == "734 734 1\n"
    assert (tmp_path / "proc/self/setgroups").read_text() == "deny\n"
    assert (tmp_path / "proc/self/gid_map").read_text() == "523 523 1\n"
    assert requests == [
        (0x8913, b"lo", 0),
        (0x8914, b"lo", 9),
        (0x8916, b"lo:1", "198.18.0.1"),
        (0x891C, b"lo:1", "255.255.255.255"),
    ]


@pytest.mark.parametrize(
    "uids,gids", [((0, 0), (3, 3)), ((3, 3), (0, 0)), ((3, 4), (3, 3)), ((3, 3), (3, 4))]
)
def test_isolate_refuses_privileged_or_mixed_identities(monkeypatch, uids, gids):
    for name, value in zip(("getuid", "geteuid", "getgid", "getegid"), uids + gids, strict=True):
        monkeypatch.setattr(loopback.os, name, lambda value=value: value)
    with pytest.raises(ValueError, match="unprivileged"):
        loopback.isolate()


def test_isolate_fails_closed_without_namespace_support(monkeypatch):
    for name in ("getuid", "geteuid", "getgid", "getegid"):
        monkeypatch.setattr(loopback.os, name, lambda: 5)
    monkeypatch.delattr(loopback.os, "unshare", raising=False)
    with pytest.raises(ValueError, match="requires Linux"):
        loopback.isolate()


def test_launcher_execs_exact_command_only_after_isolation(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(loopback, "isolate", lambda: calls.append("isolated"))

    def execute(command, args):
        calls.append((command, args))
        raise FileNotFoundError("program is missing")

    monkeypatch.setattr(loopback.os, "execvp", execute)
    assert loopback.main(["--", "demo", "one two", "--flag"]) == 1
    assert calls == ["isolated", ("demo", ["demo", "one two", "--flag"])]
    assert "program is missing" in capsys.readouterr().err
    assert loopback.main(["--"]) == 1
    assert loopback.main(["demo"]) == 1
    assert "Usage: engsys-loopback -- COMMAND" in capsys.readouterr().err


def test_private_probe_reexecutes_with_ports_after_host_check(monkeypatch):
    calls = []
    monkeypatch.setattr(loopback, "verify_host", lambda ports: calls.append(ports))
    monkeypatch.setattr(loopback, "isolate", lambda: calls.append("isolated"))
    monkeypatch.setattr(loopback.os, "execv", lambda command, args: calls.append((command, args)))
    assert loopback.main(["--verify", "22200", "22201"]) == 0
    assert calls == [
        [22200, 22201],
        "isolated",
        (
            loopback.sys.executable,
            [loopback.sys.executable, "-I", loopback.__file__, "--probe", "22200", "22201"],
        ),
    ]


@pytest.mark.parametrize("reachable", ["127.0.0.1", "::1", None])
def test_host_probe_fails_if_a_host_socket_is_reachable(monkeypatch, reachable):
    attempted = []

    def connect(endpoint, *, timeout):
        assert timeout == 1
        attempted.append(endpoint)
        if endpoint[0] == reachable:
            return nullcontext()
        raise TimeoutError

    monkeypatch.setattr(loopback.socket, "create_connection", connect)
    if reachable:
        with pytest.raises(ValueError, match=reachable):
            loopback.verify_host([40001, 40002])
    else:
        loopback.verify_host([40001, 40002])
    assert (
        attempted
        == {
            "127.0.0.1": [("127.0.0.1", 40001)],
            "::1": [("127.0.0.1", 40001), ("::1", 40002)],
            None: [("127.0.0.1", 40001), ("::1", 40002), ("198.18.0.1", 40001)],
        }[reachable]
    )


@pytest.mark.parametrize(
    "outcome",
    [None, TimeoutError, ConnectionRefusedError, PermissionError, OSError(101, "unreachable")],
)
def test_host_probe_requires_the_test_address_to_be_unreachable(monkeypatch, outcome):
    def connect(endpoint, *, timeout):
        assert timeout == 1
        if endpoint[0] != "198.18.0.1":
            raise ConnectionRefusedError
        assert endpoint == ("198.18.0.1", 40001)
        if outcome is None:
            return nullcontext()
        raise outcome

    monkeypatch.setattr(loopback.socket, "create_connection", connect)
    if outcome is None:
        with pytest.raises(ValueError, match="reached 198.18.0.1 on the host"):
            loopback.verify_host([40001, 40002])
    else:
        loopback.verify_host([40001, 40002])


def test_private_probe_opens_both_address_families(monkeypatch):
    network = Mock()
    ipv4 = Mock()
    ipv4.getsockname.return_value = ("127.0.0.1", 22001)
    ipv6 = Mock()
    ipv6.getsockname.return_value = ("::1", 22002, 0, 0)
    test = Mock()
    test.getsockname.return_value = ("198.18.0.1", 22003)
    for server in (ipv4, ipv6, test):
        server.accept.return_value = (Mock(), ())
    network.create_server.side_effect = [nullcontext(ipv4), nullcontext(ipv6), nullcontext(test)]
    network.create_connection.return_value = nullcontext()
    monkeypatch.setattr(
        loopback,
        "socket",
        SimpleNamespace(
            AF_INET=socket.AF_INET,
            AF_INET6=socket.AF_INET6,
            create_server=network.create_server,
            create_connection=network.create_connection,
        ),
    )

    assert loopback.main(["--probe", "0", "0"]) == 0
    assert network.mock_calls == [
        call.create_server(("127.0.0.1", 0), family=socket.AF_INET),
        call.create_connection(("127.0.0.1", 22001), timeout=1),
        call.create_server(("::1", 0), family=socket.AF_INET6),
        call.create_connection(("::1", 22002), timeout=1),
        call.create_server(("198.18.0.1", 0), family=socket.AF_INET),
        call.create_connection(("198.18.0.1", 22003), timeout=1),
    ]
    for server in (ipv4, ipv6, test):
        server.settimeout.assert_called_once_with(1)
        server.accept.return_value[0].close.assert_called_once_with()


def test_test_address_is_a_never_routed_ipv4_host():
    import ipaddress

    address = ipaddress.ip_address(loopback.TEST_ADDRESS)
    assert address in ipaddress.ip_network("198.18.0.0/15")
    assert not address.is_loopback and not address.is_global
