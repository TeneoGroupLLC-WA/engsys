import ipaddress
import json
import subprocess

import pytest

from install import firewall
from install import vm_network as net

VALUES = {
    "ENGSYS_VM_SUBNET": "10.231.0.0/24",
    "ENGSYS_VM_DNS_RESOLVERS": "192.0.2.53, 198.51.100.53",
    "ENGSYS_PRIVATE_NETWORKS": "10.20.0.0/16,fd00::/8",
}


class Shell:
    """A fake command runner: replies by longest matching argument prefix."""

    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def __call__(self, args):
        args = tuple(args)
        self.calls.append(args)
        for prefix in sorted(self.replies, key=len, reverse=True):
            if args[: len(prefix)] == prefix:
                reply = self.replies[prefix]
                if callable(reply):
                    reply = reply(args)
                code, out = reply[0], reply[1]
                err = reply[2] if len(reply) > 2 else ""
                return subprocess.CompletedProcess(args, code, out, err)
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def network():
    return net.parse(VALUES)


def test_non_public_set_matches_the_host_runner_policy():
    assert net.NON_PUBLIC_V4 == firewall.NON_PUBLIC_V4


def test_parse_lays_out_the_gateway_and_one_address_per_slot(network):
    assert network.subnet == ipaddress.IPv4Network("10.231.0.0/24")
    assert network.gateway == ipaddress.IPv4Address("10.231.0.1")
    assert network.address(0) == ipaddress.IPv4Address("10.231.0.2")
    assert network.address(15) == ipaddress.IPv4Address("10.231.0.17")
    assert network.private == (ipaddress.IPv4Network("10.20.0.0/16"),)
    assert [str(item) for item in network.resolvers] == ["192.0.2.53", "198.51.100.53"]
    for slot in (-1, 16):
        with pytest.raises(ValueError, match="Slot out of range"):
            network.address(slot)
    assert network.guest(3) == {
        "address": "10.231.0.5/24",
        "gateway": "10.231.0.1",
        "resolvers": ["192.0.2.53", "198.51.100.53"],
        "mac": "52:54:00:e5:00:03",
    }
    assert net.tap(15) == "engsys-vmt15" and len(net.tap(15)) < 16
    assert net.parse(VALUES | {"ENGSYS_VM_SUBNET": "172.16.8.0/27"}).address(15) == (
        ipaddress.IPv4Address("172.16.8.17")
    )
    assert (
        net.parse({k: v for k, v in VALUES.items() if k != "ENGSYS_PRIVATE_NETWORKS"}).private == ()
    )


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_SUBNET": "10.231.0.1/24"}, "valid VM subnet"),
        ({"ENGSYS_VM_SUBNET": ""}, "valid VM subnet"),
        ({"ENGSYS_VM_DNS_RESOLVERS": "dns.example"}, "valid VM subnet"),
        ({"ENGSYS_PRIVATE_NETWORKS": "nope"}, "valid VM subnet"),
        ({"ENGSYS_VM_SUBNET": "8.8.8.0/24"}, "private IPv4 subnet"),
        ({"ENGSYS_VM_SUBNET": "10.231.0.0/28"}, "private IPv4 subnet"),
        ({"ENGSYS_VM_SUBNET": "10.0.0.0/15"}, "private IPv4 subnet"),
        ({"ENGSYS_VM_DNS_RESOLVERS": ""}, "one to three"),
        ({"ENGSYS_VM_DNS_RESOLVERS": "192.0.2.1,192.0.2.2,192.0.2.3,192.0.2.4"}, "one to three"),
        ({"ENGSYS_VM_DNS_RESOLVERS": "10.231.0.1"}, "outside ENGSYS_VM_SUBNET"),
        ({"ENGSYS_PRIVATE_NETWORKS": "10.231.0.128/25"}, "overlaps ENGSYS_PRIVATE"),
    ],
)
def test_parse_rejects_invalid_settings(change, message):
    with pytest.raises(ValueError, match=message):
        net.parse(VALUES | change)


def test_parse_accepts_the_largest_and_smallest_subnets():
    assert net.parse(VALUES | {"ENGSYS_VM_SUBNET": "10.231.0.0/16"}).subnet.prefixlen == 16
    assert net.parse(VALUES | {"ENGSYS_VM_SUBNET": "10.231.0.0/27"}).subnet.prefixlen == 27
    three = "192.0.2.1,192.0.2.2,192.0.2.3"
    assert len(net.parse(VALUES | {"ENGSYS_VM_DNS_RESOLVERS": three}).resolvers) == 3


def test_rules_restrict_guests_and_pin_each_slot(network):
    text = net.rules(network)
    lines = [line.strip() for line in text.splitlines()]
    assert lines[:2] == ["destroy table inet engsys_vm", "destroy table bridge engsys_vm"]
    assert 'iifname "engsys-vmbr" drop' in lines
    assert (
        'oifname "engsys-vmbr" iifname != "engsys-vmbr" ct state established,related accept'
        in lines
    )
    assert 'oifname "engsys-vmbr" drop' in lines
    assert 'iifname "engsys-vmbr" jump guest' in lines
    guest = lines[lines.index("chain guest {") + 1 : lines.index("chain postrouting {") - 1]
    assert guest == [
        "meta nfproto != ipv4 drop",
        "ip daddr { 192.0.2.53, 198.51.100.53 } udp dport 53 accept",
        "ip daddr { 192.0.2.53, 198.51.100.53 } tcp dport 53 accept",
        "fib daddr type { local, broadcast, multicast } drop",
        "ip daddr @nonpublic drop",
        "ip daddr 10.231.0.0/24 drop",
        "tcp dport { 80, 443 } accept",
        "drop",
    ]
    elements = next(line for line in lines if line.startswith("elements = "))
    assert "10.20.0.0/16" in elements and "192.168.0.0/16" in elements
    assert elements.count("/") == len(net.NON_PUBLIC_V4) + 1
    assert 'ip saddr 10.231.0.0/24 oifname != "engsys-vmbr" masquerade' in lines
    assert "type nat hook postrouting priority srcnat; policy accept;" in lines
    assert "type filter hook forward priority -10; policy accept;" in lines
    assert "type filter hook input priority -10; policy accept;" in lines
    assert "type filter hook prerouting priority -200; policy accept;" in lines
    assert 'iifname "engsys-vmt15" jump slot15' in lines
    assert lines.index('iifname "engsys-vmt*" drop') > lines.index(
        'iifname "engsys-vmt15" jump slot15'
    )
    slot = lines[lines.index("chain slot3 {") + 1 : lines.index("chain slot4 {") - 1]
    assert slot == [
        "ether saddr != 52:54:00:e5:00:03 drop",
        "ether type arp arp saddr ether != 52:54:00:e5:00:03 drop",
        "ether type arp arp saddr ip != 10.231.0.5 drop",
        "ether type ip ip saddr != 10.231.0.5 drop",
        "ether type != { ip, arp } drop",
        "accept",
    ]
    assert text.endswith("}\n")


def listing(*entries):
    return json.dumps({"nftables": [{"metainfo": {"version": "1"}}, *entries]})


def tables(rule="drop", tag=None):
    """Live tables as nft lists them; by default tagged as the fixture's rules tag them."""
    tag = tag or net.rules_tag(net.rules(net.parse(VALUES)))
    return {
        (net.NFT, "-j", "-n", "list", "table", "inet"): (
            0,
            listing(
                {"table": {"name": "engsys_vm", "handle": 8, "comment": tag}},
                {"rule": {"chain": "guest", "expr": rule, "handle": 4}},
            ),
        ),
        (net.NFT, "-j", "-n", "list", "table", "bridge"): (
            0,
            listing({"table": {"name": "engsys_vm", "handle": 9, "comment": tag}}),
        ),
    }


def test_table_digest_ignores_handles_and_needs_both_tables():
    first = net.table_digest(Shell(tables()))
    moved = tables()
    tag = net.rules_tag(net.rules(net.parse(VALUES)))
    moved[(net.NFT, "-j", "-n", "list", "table", "inet")] = (
        0,
        listing(
            {"table": {"name": "engsys_vm", "handle": 98, "comment": tag}},
            {"rule": {"chain": "guest", "expr": "drop", "handle": 99}},
        ),
    )
    assert net.table_digest(Shell(moved)) == first
    assert net.table_digest(Shell(tables("accept"))) != first
    missing = tables() | {(net.NFT, "-j", "-n", "list", "table", "bridge"): (1, "")}
    with pytest.raises(net.NetworkError, match="bridge VM table is missing"):
        net.table_digest(Shell(missing))


def routes(*items):
    return {(net.IP, "-j", "-4", "route", "show", "table", "all"): (0, json.dumps(list(items)))}


def test_routes_overlap_ignores_default_the_bridge_and_unrelated_routes(network):
    shell = Shell(
        routes(
            {"dst": "default", "dev": "eth0"},
            {"dst": "10.231.0.0/24", "dev": "engsys-vmbr"},
            {"dst": "10.1.0.0/16", "dev": "eth0"},
            {"dst": "10.231.0.0/16", "dev": "wg0"},
            {"dst": "10.231.0.9", "dev": "eth1"},
            {"dst": "fe80::/64", "dev": "eth0"},
            {"dev": "eth0"},
        )
    )
    assert net.routes_overlap(network, shell) == ["10.231.0.0/16", "10.231.0.9"]
    with pytest.raises(net.NetworkError, match="routes could not be read"):
        net.routes_overlap(network, Shell({(net.IP, "-j", "-4", "route"): (1, "")}))
    assert net.routes_overlap(network, Shell({(net.IP, "-j", "-4", "route"): (0, "")})) == []


def healthy(tmp_path, docker=False, digest=None):
    state = tmp_path / "run"
    state.mkdir(exist_ok=True)
    forwarding = tmp_path / "ip_forward"
    forwarding.write_text("1\n")
    replies = tables()
    (state / "network.sha256").write_text((digest or net.table_digest(Shell(replies))) + "\n")
    (state / "network.nft").write_text(net.rules(net.parse(VALUES)))
    address = [
        {"flags": ["BROADCAST", "UP"], "addr_info": [{"local": "10.231.0.1", "prefixlen": 24}]}
    ]
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (0, json.dumps(address))
    replies[(net.IPTABLES, "-w", "-n", "-L", "DOCKER-USER")] = (0 if docker else 1, "")
    return replies, forwarding, state


def test_check_passes_when_everything_matches(tmp_path, network):
    replies, forwarding, state = healthy(tmp_path)
    assert net.check(network, Shell(replies), forwarding, state) == []
    replies, forwarding, state = healthy(tmp_path, docker=True)
    shell = Shell(replies)
    assert net.check(network, shell, forwarding, state) == []
    assert (
        net.IPTABLES,
        "-w",
        "-C",
        "DOCKER-USER",
        "-i",
        net.BRIDGE,
        "-j",
        "ACCEPT",
    ) in shell.calls


def test_check_reports_each_drift(tmp_path, network):
    replies, forwarding, state = healthy(tmp_path, docker=True, digest="0" * 64)
    forwarding.write_text("0\n")
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (
        0,
        json.dumps(
            [{"flags": ["BROADCAST"], "addr_info": [{"local": "10.231.0.1", "prefixlen": 24}]}]
        ),
    )
    replies[(net.IPTABLES, "-w", "-C", "DOCKER-USER", "-o")] = (1, "")
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The VM firewall tables changed.",
        "IPv4 forwarding is off.",
        "The bridge engsys-vmbr is down or has the wrong addresses.",
        "The DOCKER-USER chain does not accept VM bridge traffic.",
    ]


def test_check_reports_a_network_that_was_never_loaded(tmp_path, network):
    replies = {
        (net.NFT,): (1, ""),
        (net.IP, "-j", "-4", "address"): (1, ""),
        (net.IPTABLES,): (1, ""),
    }
    problems = net.check(network, Shell(replies), tmp_path / "missing", tmp_path / "none")
    assert problems == [
        "The VM network has not been loaded.",
        "IPv4 forwarding could not be read.",
        "The bridge engsys-vmbr is down or has the wrong addresses.",
    ]
    replies, forwarding, state = healthy(tmp_path)
    (state / "network.sha256").write_text("\n")
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The VM network has not been loaded."
    ]
    replies, forwarding, state = healthy(tmp_path)
    (state / "network.nft").unlink()
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The VM network has not been loaded."
    ]
    replies, forwarding, state = healthy(tmp_path)
    other = net.parse(VALUES | {"ENGSYS_VM_DNS_RESOLVERS": "192.0.2.99"})
    (state / "network.nft").write_text(net.rules(other))
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The loaded VM firewall rules are for other settings."
    ]
    replies, forwarding, state = healthy(tmp_path)
    replies[(net.NFT, "-j", "-n", "list", "table", "inet")] = (1, "")
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The inet VM table is missing."
    ]
    replies, forwarding, state = healthy(tmp_path)
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (
        0,
        json.dumps([{"flags": ["UP"], "addr_info": [{"local": "10.231.0.1", "prefixlen": 25}]}]),
    )
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The bridge engsys-vmbr is down or has the wrong addresses."
    ]
    replies, forwarding, state = healthy(tmp_path)
    stale = [{"local": "10.231.0.1", "prefixlen": 24}, {"local": "10.9.0.1", "prefixlen": 24}]
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (
        0,
        json.dumps([{"flags": ["UP"], "addr_info": stale}]),
    )
    assert net.check(network, Shell(replies), forwarding, state) == [
        "The bridge engsys-vmbr is down or has the wrong addresses."
    ]


def test_load_creates_the_bridge_loads_tables_and_records_the_digest(tmp_path, network):
    forwarding = tmp_path / "ip_forward"
    forwarding.write_text("0\n")
    state = tmp_path / "run" / "engsys-vm"
    replies = tables() | routes({"dst": "10.1.0.0/16", "dev": "eth0"})
    replies[(net.IP, "link", "show")] = (1, "", "does not exist")
    replies[(net.IPTABLES, "-w", "-n", "-L", "DOCKER-USER")] = (0, "")
    replies[(net.IPTABLES, "-w", "-C")] = (1, "")
    shell = Shell(replies)
    net.load(network, shell, forwarding, state)
    rules = str(state / "network.nft.new")
    assert (state / "network.nft").read_text() == net.rules(network)
    assert not (state / "network.nft.new").exists()
    assert oct(state.stat().st_mode & 0o777) == "0o700"
    assert forwarding.read_text() == "1\n"
    assert (state / "network.sha256").read_text() == net.table_digest(Shell(tables())) + "\n"
    calls = shell.calls
    order = [
        (net.NFT, "--check", "--file", rules),
        (net.IP, "link", "add", "name", net.BRIDGE, "type", "bridge"),
        (net.IP, "address", "flush", "dev", net.BRIDGE),
        (net.IP, "address", "add", "10.231.0.1/24", "dev", net.BRIDGE),
        (net.IP, "link", "set", "dev", net.BRIDGE, "up"),
        (net.NFT, "--file", rules),
        (net.IPTABLES, "-w", "-I", "DOCKER-USER", "-i", net.BRIDGE, "-j", "ACCEPT"),
        (net.IPTABLES, "-w", "-I", "DOCKER-USER", "-o", net.BRIDGE, "-j", "ACCEPT"),
    ]
    assert [call for call in calls if call in order] == order


def test_load_reuses_the_bridge_and_skips_present_docker_rules(tmp_path, network):
    replies = tables() | routes()
    replies[(net.IPTABLES, "-w", "-n", "-L", "DOCKER-USER")] = (0, "")
    shell = Shell(replies)
    net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert not any(call[1:3] == ("link", "add") for call in shell.calls)
    assert not any("-I" in call for call in shell.calls)
    shell = Shell(tables() | routes() | {(net.IPTABLES, "-w", "-n", "-L"): (1, "")})
    net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert not any(call[:2] == (net.IPTABLES, "-w") and "-C" in call for call in shell.calls)


def test_load_refuses_an_overlapping_route_and_reports_failed_commands(tmp_path, network):
    shell = Shell(routes({"dst": "10.231.0.0/16", "dev": "wg0"}))
    with pytest.raises(net.NetworkError, match="overlaps host routes: 10.231.0.0/16"):
        net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert len(shell.calls) == 1
    replies = routes() | {(net.NFT, "--check"): (1, "", "syntax error")}
    with pytest.raises(net.NetworkError, match="--check --file .* failed: syntax error"):
        net.load(network, Shell(replies), tmp_path / "fwd", tmp_path / "state")
    assert not (tmp_path / "fwd").exists()


def test_unload_removes_everything_and_tolerates_absence(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "network.sha256").write_text("x\n")
    present = {"-i": 1, "-o": 2}

    def checked(args):
        return (0, "") if present[args[4]] else (1, "")

    def deleted(args):
        present[args[4]] -= 1
        return (0, "")

    replies = {
        (net.IPTABLES, "-w", "-n", "-L", "DOCKER-USER"): (0, ""),
        (net.IPTABLES, "-w", "-C"): checked,
        (net.IPTABLES, "-w", "-D"): deleted,
        (net.IP, "-j", "link", "show"): (0, json.dumps([{"ifname": "x"}])),
    }
    shell = Shell(replies)
    net.unload(shell, state)
    assert present == {"-i": 0, "-o": 0}
    assert (net.NFT, "destroy", "table", "inet", net.TABLE) in shell.calls
    assert (net.NFT, "destroy", "table", "bridge", net.TABLE) in shell.calls
    assert (net.IP, "link", "delete", "dev", net.BRIDGE) in shell.calls
    assert not (state / "network.sha256").exists()
    absent = Shell({(net.IPTABLES,): (1, ""), (net.IP, "link", "show"): (1, "", "does not exist")})
    net.unload(absent, state)
    assert (net.IP, "link", "delete", "dev", net.BRIDGE) not in absent.calls
    failing = Shell(
        {
            (net.NFT, "destroy"): (1, "", "netlink error"),
            (net.IP, "link", "show"): (1, "", "does not exist"),
        }
    )
    with pytest.raises(net.NetworkError, match="netlink error"):
        net.unload(failing, state)
    unlisted = Shell({(net.IP, "-j", "link"): (1, "", "bus error")})
    with pytest.raises(net.NetworkError, match="bus error"):
        net.unload(unlisted, state)


def test_unload_refuses_while_vm_taps_remain(tmp_path):
    links = [{"ifname": "engsys-vmt2"}, {"ifname": "other0"}, {"ifname": "engsys-vmt5"}, {}]
    shell = Shell({(net.IP, "-j", "link", "show"): (0, json.dumps(links))})
    with pytest.raises(net.NetworkError, match="taps remain: engsys-vmt2, engsys-vmt5"):
        net.unload(shell, tmp_path)
    assert shell.calls == [(net.IP, "-j", "link", "show")]


def test_read_env_skips_comments_and_blank_lines(tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("# note\n\nENGSYS_VM_SUBNET = 10.231.0.0/24\n  # indented\nA=b=c\n")
    assert net.read_env(path) == {"ENGSYS_VM_SUBNET": "10.231.0.0/24", "A": "b=c"}


def test_main_runs_each_action(tmp_path, monkeypatch, capsys):
    path = tmp_path / "settings.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    seen = []
    monkeypatch.setattr(
        net, "load", lambda network, run, persist: seen.append(("load", network.subnet, persist))
    )
    monkeypatch.setattr(net, "unload", lambda run, persist: seen.append(("unload", persist)))
    monkeypatch.setattr(net, "check", lambda network, run: [])
    assert net.main(["load", "--settings", str(path)]) == 0
    assert net.main(["unload", "--settings", str(path)]) == 0
    assert net.main(["check", "--settings", str(path)]) == 0
    assert seen == [
        ("load", ipaddress.IPv4Network("10.231.0.0/24"), net.PERSIST),
        ("unload", net.PERSIST),
    ]
    monkeypatch.setattr(net, "check", lambda network, run: ["IPv4 forwarding is off.", "x"])
    assert net.main(["check", "--settings", str(path)]) == 1
    assert capsys.readouterr().err == "IPv4 forwarding is off.\nx\n"
    path.write_text("ENGSYS_VM_SUBNET=bad\n")
    assert net.main(["load", "--settings", str(path)]) == 1
    assert capsys.readouterr().err.startswith("VM network load failed: Set a valid VM subnet")
    assert net.main(["check", "--settings", str(tmp_path / "missing")]) == 1
    assert "VM network check failed: " in capsys.readouterr().err


def test_execute_runs_a_command_and_captures_text():
    result = net.execute(["/bin/echo", "hi"])
    assert (result.returncode, result.stdout) == (0, "hi\n")


def test_load_changes_nothing_when_the_rules_do_not_validate(tmp_path, network):
    shell = Shell(routes() | {(net.NFT, "--check"): (1, "", "syntax error")})
    with pytest.raises(net.NetworkError, match="syntax error"):
        net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert [call[0] for call in shell.calls] == [net.IP, net.NFT]


def test_a_failed_load_keeps_the_previous_rules_and_digest(tmp_path, network):
    replies, forwarding, state = healthy(tmp_path)
    before = (state / "network.sha256").read_text()
    other = net.parse(VALUES | {"ENGSYS_VM_DNS_RESOLVERS": "192.0.2.99"})
    shell = Shell(routes() | {(net.NFT, "--file"): (1, "", "apply failed")})
    with pytest.raises(net.NetworkError, match="apply failed"):
        net.load(other, shell, forwarding, state)
    assert (state / "network.sha256").read_text() == before
    assert (state / "network.nft").read_text() == net.rules(network)
    assert net.check(network, Shell(replies), forwarding, state) == []
    assert net.check(other, Shell(replies), forwarding, state) == [
        "The loaded VM firewall rules are for other settings."
    ]


def test_load_and_unload_hold_the_network_lock(tmp_path, network, monkeypatch):
    held = []
    monkeypatch.setattr(net.fcntl, "flock", lambda handle, mode: held.append((handle.name, mode)))
    replies = tables() | routes()
    replies |= {(net.IP, "link", "show"): (1, "", "does not exist"), (net.IPTABLES,): (1, "")}
    net.load(network, Shell(replies), tmp_path / "fwd", tmp_path / "state")
    net.unload(Shell(replies), tmp_path / "state")
    lock = str(tmp_path / "state" / "network.lock")
    assert held == [(lock, net.fcntl.LOCK_EX), (lock, net.fcntl.LOCK_EX)]


def test_link_exists_raises_on_errors_other_than_absence():
    assert net.link_exists(Shell(), "x") is True
    assert net.link_exists(Shell({(net.IP,): (1, "", 'Device "x" does not exist.')}), "x") is False
    with pytest.raises(net.NetworkError, match="link x could not be read: netlink busy"):
        net.link_exists(Shell({(net.IP,): (1, "", "netlink busy")}), "x")


def test_table_digest_reports_unreadable_output():
    for out in ("not json", "{}", "[]", '{"nftables": [null]}', '{"nftables": [{"rule": 1}]}'):
        replies = tables() | {(net.NFT, "-j", "-n", "list", "table", "inet"): (0, out)}
        with pytest.raises(net.NetworkError, match="inet VM table could not be read"):
            net.table_digest(Shell(replies))


def test_unload_stops_when_docker_rules_do_not_go_away(tmp_path):
    shell = Shell({(net.IP, "link", "show"): (1, "", "does not exist")})
    with pytest.raises(net.NetworkError, match="did not go away"):
        net.unload(shell, tmp_path)
    assert sum(1 for call in shell.calls if "-D" in call) == 17


def test_unload_removes_exactly_sixteen_copies_of_each_docker_rule(tmp_path):
    present = {"-i": 16, "-o": 1}

    def checked(args):
        return (0, "") if present[args[4]] else (1, "")

    def deleted(args):
        present[args[4]] -= 1
        return (0, "")

    shell = Shell(
        {
            (net.IP, "link", "show"): (1, "", "does not exist"),
            (net.IPTABLES, "-w", "-C"): checked,
            (net.IPTABLES, "-w", "-D"): deleted,
        }
    )
    net.unload(shell, tmp_path)
    assert present == {"-i": 0, "-o": 0}


def test_check_holds_a_shared_lock(tmp_path, network, monkeypatch):
    held = []
    monkeypatch.setattr(net.fcntl, "flock", lambda handle, mode: held.append(mode))
    replies, forwarding, state = healthy(tmp_path)
    assert net.check(network, Shell(replies), forwarding, state) == []
    assert held == [net.fcntl.LOCK_SH]


def test_a_failed_digest_capture_publishes_nothing(tmp_path, network):
    replies, forwarding, state = healthy(tmp_path)
    before = ((state / "network.nft").read_text(), (state / "network.sha256").read_text())
    other = net.parse(VALUES | {"ENGSYS_VM_DNS_RESOLVERS": "192.0.2.99"})
    shell = Shell(routes() | {(net.NFT, "-j", "-n", "list"): (1, "")})
    with pytest.raises(net.NetworkError, match="table is missing"):
        net.load(other, shell, forwarding, state)
    assert ((state / "network.nft").read_text(), (state / "network.sha256").read_text()) == before


def test_load_and_unload_keep_a_persistent_copy_for_the_host_firewall(tmp_path, network):
    persist = tmp_path / "etc" / "network.nft"
    persist.parent.mkdir()
    replies = tables() | routes() | {(net.IPTABLES,): (1, "")}
    net.load(network, Shell(replies), tmp_path / "fwd", tmp_path / "state", persist)
    assert persist.read_text() == net.rules(network)
    assert not persist.with_name("network.nft.new").exists()
    order = []
    shell = Shell(
        {
            (net.IP, "link", "show"): (1, "", "does not exist"),
            (net.IPTABLES,): (1, ""),
            (net.NFT, "destroy"): lambda args: order.append(persist.exists()) or (0, ""),
        }
    )
    net.unload(shell, tmp_path / "state", persist)
    assert not persist.exists() and order == [False, False]
    assert net.HOST_INCLUDE == 'include "/etc/engsys/vm/*.nft"'


def test_load_keeps_a_matching_bridge_address_so_guests_keep_their_gateway(tmp_path, network):
    replies = tables() | routes() | {(net.IPTABLES,): (1, "")}
    present = [{"flags": ["DOWN"], "addr_info": [{"local": "10.231.0.1", "prefixlen": 24}]}]
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (0, json.dumps(present))
    shell = Shell(replies)
    net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert not [
        call for call in shell.calls if call[1:3] in (("address", "flush"), ("address", "add"))
    ]
    assert (net.IP, "link", "set", "dev", net.BRIDGE, "up") in shell.calls
    extra = [*present, {"flags": [], "addr_info": [{"local": "10.9.0.1", "prefixlen": 24}]}]
    replies[(net.IP, "-j", "-4", "address", "show", "dev", net.BRIDGE)] = (0, json.dumps(extra))
    shell = Shell(replies)
    net.load(network, shell, tmp_path / "fwd", tmp_path / "state")
    assert (net.IP, "address", "flush", "dev", net.BRIDGE) in shell.calls


def test_load_stages_the_persistent_copy_before_changing_the_host(tmp_path, network):
    persist = tmp_path / "etc" / "network.nft"
    persist.parent.mkdir()
    persist.write_text("old")
    staged = []
    replies = tables() | routes() | {(net.IPTABLES,): (1, "")}
    replies[(net.NFT, "--check")] = lambda args: (
        staged.append(persist.with_name("network.nft.new").read_text()) or (0, "")
    )
    replies[(net.NFT, "--file")] = (1, "", "boom")
    with pytest.raises(net.NetworkError):
        net.load(network, Shell(replies), tmp_path / "fwd", tmp_path / "state", persist)
    assert staged == [net.rules(network)] and persist.read_text() == "old"


def test_rules_tag_both_tables_with_a_tag_of_their_text(network):
    text = net.rules(network)
    tag = net.rules_tag(text)
    assert text.count(f'    comment "{tag}"') == 2
    assert tag != net.rules_tag(
        net.rules(net.parse(VALUES | {"ENGSYS_VM_DNS_RESOLVERS": "9.9.9.9"}))
    )
    with pytest.raises(net.NetworkError, match="carry no tag"):
        net.rules_tag(text.replace("comment", "# comment"))


OLD = "engsys 0000000000000000"


@pytest.mark.parametrize(
    ("inet", "bridge"),
    [(OLD, OLD), (None, None), ("new", OLD), (OLD, "new")],
    ids=["earlier rules", "untagged rules", "bridge reloaded", "inet reloaded"],
)
def test_load_fails_when_a_reload_put_other_tables_back(tmp_path, network, inet, bridge):
    new = net.rules_tag(net.rules(network))

    def tagged(family, tag):
        tag = new if tag == "new" else tag
        table = {"name": "engsys_vm", "handle": 1} | ({"comment": tag} if tag else {})
        return (net.NFT, "-j", "-n", "list", "table", family), (0, listing({"table": table}))

    state = tmp_path / "run" / "engsys-vm"
    state.mkdir(parents=True)
    persist = tmp_path / "etc" / "network.nft"
    persist.parent.mkdir()
    for path, text in (
        (state / "network.sha256", "earlier\n"),
        (state / "network.nft", "a"),
        (persist, "a"),
    ):
        path.write_text(text)
    replies = routes({"dst": "10.1.0.0/16", "dev": "eth0"}) | dict(
        [tagged("inet", inet), tagged("bridge", bridge)]
    )
    replies[(net.IP, "link", "show")] = (1, "", "does not exist")
    replies[(net.IPTABLES, "-w", "-C")] = (1, "")
    with pytest.raises(net.NetworkError, match="changed during the load"):
        net.load(network, Shell(replies), tmp_path / "fwd", state, persist)
    # Nothing is published: checks keep the earlier pair, and the next host firewall
    # reload keeps the earlier include.
    assert (state / "network.sha256").read_text() == "earlier\n"
    assert (state / "network.nft").read_text() == "a"
    assert persist.read_text() == "a"


def test_the_tag_follows_the_rules_text_not_only_the_settings(network, monkeypatch):
    before = net.rules_tag(net.rules(network))
    # New code that renders other rules from the same settings gets another tag.
    monkeypatch.setattr(net, "NON_PUBLIC_V4", (*net.NON_PUBLIC_V4, "198.18.0.0/15"))
    assert net.rules_tag(net.rules(network)) != before


def test_load_takes_the_digest_and_tags_from_one_listing_of_each_table(tmp_path, network):
    replies = tables() | routes() | {(net.IPTABLES,): (1, "")}
    first = {key: value for key, value in replies.items() if key[:2] == (net.NFT, "-j")}
    reads = []

    def once(args):
        # Later reads see tables a reload put back; only the first read is the load's.
        reads.append(args)
        stale = tables("accept", tag=OLD)[tuple(args[:6])]
        return first[tuple(args[:6])] if len(reads) <= 2 else stale

    for key in first:
        replies[key] = once
    net.load(network, Shell(replies), tmp_path / "fwd", tmp_path / "state")
    assert len(reads) == 2
    expected = net.table_digest(Shell(tables()))
    assert (tmp_path / "state" / "network.sha256").read_text() == expected + "\n"
