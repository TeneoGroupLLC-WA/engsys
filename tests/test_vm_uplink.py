"""The optional uplink: guest traffic leaves by an isolated network's interface."""

import ipaddress
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import install_vm, vm_controller
from install import vm_network as net

VALUES = {
    "ENGSYS_VM_SUBNET": "10.231.0.0/24",
    "ENGSYS_VM_DNS_RESOLVERS": "192.0.2.53",
    "ENGSYS_PRIVATE_NETWORKS": "10.20.0.0/16",
    "ENGSYS_VM_UPLINK": "uplink0",
    "ENGSYS_VM_UPLINK_GATEWAY": "172.16.3.1",
}
PLAIN = {k: v for k, v in VALUES.items() if "UPLINK" not in k}
TABLE = str(net.UPLINK_TABLE)
OURS = net.UPLINK_PROTOCOL
RULE = {
    "priority": net.UPLINK_PRIORITY,
    "src": "all",
    "iif": net.BRIDGE,
    "table": TABLE,
    "protocol": OURS,
}
ROUTE = {"dst": "default", "gateway": "172.16.3.1", "dev": "uplink0", "protocol": OURS}
# Another service's rule and route that happen to use the same numbers.
FOREIGN_RULE = {"priority": net.UPLINK_PRIORITY, "src": "all", "fwmark": "0x9", "table": "99"}
# A rule from another service that looks up the uplink's table.
TABLE_USER = {"priority": 200, "src": "all", "fwmark": "0x5", "table": TABLE}
FOREIGN_ROUTE = {"dst": "203.0.113.0/24", "gateway": "198.51.100.1", "dev": "other0"}


class Host:
    """A fake host that keeps routing rules and the uplink table, and answers `ip`."""

    def __init__(self, rules=(), routes=None, link=True, address=True, carrier=True, master=None):
        self.rules = [dict(item) for item in rules]
        # None means the table has never been used, so listing it fails.
        self.routes = None if routes is None else [dict(item) for item in routes]
        flags = ["BROADCAST", "UP", "LOWER_UP"] if carrier else ["BROADCAST", "UP"]
        info = [{"family": "inet", "local": "172.16.3.12", "prefixlen": 24}] if address else []
        link_info = {"ifname": "uplink0", "flags": flags, "addr_info": info}
        if master:
            link_info["master"] = master
        self.links = [link_info] if link else None
        # The path the kernel picks for guest traffic; None means it follows the rules.
        self.path = None
        # The text `systemd-analyze cat-config` prints; None means networkd is not running.
        self.networkd = None
        self.networkd_state = "active"
        # How the kernel reaches the uplink's gateway.
        self.gateway_hop = {"dst": "172.16.3.1", "dev": "uplink0", "prefsrc": "172.16.3.12"}
        # The host's own default routes, by family.
        self.defaults = {"-4": [{"dst": "default", "gateway": "192.0.2.254", "dev": "eth0"}]}
        self.calls = []
        self.fail = {}
        self.stuck = False

    def __call__(self, args):
        args = tuple(args)
        self.calls.append(args)
        for prefix, reply in self.fail.items():
            if args[: len(prefix)] == prefix:
                return subprocess.CompletedProcess(args, reply[0], "", reply[1])
        code, out, err = self.answer(args)
        return subprocess.CompletedProcess(args, code, out, err)

    def answer(self, args):
        if args[:3] == (net.IP, "-N", "-j") and args[4:] == (
            "route",
            "show",
            "table",
            "all",
            "default",
        ):
            mine = [
                dict(r, table=TABLE)
                for r in self.routes or []
                if args[3] == "-4" and r["dst"] == "default"
            ]
            return 0, json.dumps(self.defaults.get(args[3], []) + mine), ""
        if args[:4] == (net.IP, "-j", "-4", "route") and args[4:6] == ("get", "172.16.3.1"):
            return 0, json.dumps([self.gateway_hop]), ""
        if args[:2] == (net.SYSTEMCTL, "is-active"):
            if self.networkd is None:
                return 3, "inactive\n", ""
            return 0, self.networkd_state + "\n", ""
        if args[:2] == (net.SYSTEMD_ANALYZE, "cat-config"):
            return 0, self.networkd or "", ""
        if args == (net.IP, "-N", "-j", "-4", "rule", "show"):
            return 0, json.dumps(self.rules), ""
        if args == (net.IP, "-N", "-j", "-4", "route", "show", "table", TABLE):
            if self.routes is None:
                return 2, "[]", "Error: ipv4: FIB table does not exist.\nDump terminated"
            return 0, json.dumps([dict(r, flags=[]) for r in self.routes]), ""
        if args[:6] == (net.IP, "-N", "-j", "-4", "route", "get"):
            return 0, json.dumps([self.route_get()]), ""
        if args == (net.IP, "-j", "-4", "address", "show", "dev", "uplink0"):
            if self.links is None:
                return 1, "", 'Device "uplink0" does not exist.'
            return 0, json.dumps(self.links), ""
        if args == (net.IP, "-4", "route", "delete", "default", "table", TABLE, "proto", OURS):
            match = next(
                r for r in self.routes or [] if r["dst"] == "default" and r.get("protocol") == OURS
            )
            self.routes.remove(match)
            return 0, "", ""
        if args[:5] == (net.IP, "-4", "route", "add", "default"):
            route = {"dst": "default", "gateway": args[6], "dev": args[8], "protocol": args[12]}
            self.routes = (self.routes or []) + [route]
            return 0, "", ""
        if args[:4] == (net.IP, "-4", "rule", "delete"):
            if not self.stuck:
                match = next(
                    r
                    for r in self.rules
                    if str(r["priority"]) == args[5]
                    and r.get("iif") == args[7]
                    and r.get("protocol") == args[9]
                )
                self.rules.remove(match)
            return 0, "", ""
        if args[:4] == (net.IP, "-4", "rule", "add"):
            self.rules.append(
                {
                    "priority": int(args[5]),
                    "src": "all",
                    "iif": args[7],
                    "table": args[9],
                    "protocol": args[11],
                }
            )
            return 0, "", ""
        return 0, "", ""

    def route_get(self):
        if self.path is not None:
            return {"dst": net.PROBE, "dev": self.path[0], "gateway": self.path[1]}
        if RULE in self.rules and ROUTE in (self.routes or []):
            return {"dst": net.PROBE, "dev": "uplink0", "gateway": "172.16.3.1", "table": TABLE}
        return {"dst": net.PROBE, "dev": "eth0", "gateway": "192.0.2.254", "table": "254"}


def changes(host):
    """The calls that change the host, leaving out reads."""
    reads = (net.SYSTEMCTL, net.SYSTEMD_ANALYZE)
    return [call for call in host.calls if "-j" not in call and call[0] not in reads]


@pytest.fixture
def network():
    return net.parse(VALUES)


def test_parse_reads_the_uplink_and_its_gateway(network):
    assert network.uplink == "uplink0"
    assert network.uplink_gateway == ipaddress.IPv4Address("172.16.3.1")
    assert net.parse(PLAIN).uplink is None and net.parse(PLAIN).uplink_gateway is None
    blank = PLAIN | {"ENGSYS_VM_UPLINK": " ", "ENGSYS_VM_UPLINK_GATEWAY": ""}
    assert net.parse(blank).uplink is None
    assert net.parse(VALUES | {"ENGSYS_VM_UPLINK": "a" * 15}).uplink == "a" * 15
    assert net.parse(VALUES | {"ENGSYS_VM_UPLINK": "eth0.3"}).uplink == "eth0.3"
    assert net.parse(VALUES | {"ENGSYS_VM_UPLINK_GATEWAY": "198.51.100.1"}).uplink_gateway


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"ENGSYS_VM_UPLINK": ""}, "together, or neither"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": ""}, "together, or neither"),
        ({"ENGSYS_VM_UPLINK": "a" * 16}, "name of a host interface"),
        ({"ENGSYS_VM_UPLINK": 'eth1" accept'}, "name of a host interface"),
        ({"ENGSYS_VM_UPLINK": "-eth1"}, "name of a host interface"),
        ({"ENGSYS_VM_UPLINK": "engsys-vmbr"}, "name of a host interface"),
        ({"ENGSYS_VM_UPLINK": "engsys-vmt3"}, "name of a host interface"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "gateway.example"}, "to an IPv4 address"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "fd00::1"}, "to an IPv4 address"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "10.231.0.9"}, "unicast address outside"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "0.0.0.0"}, "unicast address outside"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "127.0.0.1"}, "unicast address outside"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "169.254.0.1"}, "unicast address outside"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "224.0.0.1"}, "unicast address outside"),
        ({"ENGSYS_VM_UPLINK_GATEWAY": "255.255.255.255"}, "unicast address outside"),
    ],
)
def test_parse_rejects_a_bad_uplink(change, message):
    with pytest.raises(ValueError, match=message):
        net.parse(VALUES | change)


def test_rules_keep_the_uplink_for_guest_traffic_only(network):
    lines = [line.strip() for line in net.rules(network).splitlines()]
    start = lines.index("chain input {")
    assert lines[start : start + 5] == [
        "chain input {",
        "type filter hook input priority -10; policy accept;",
        'iifname "engsys-vmbr" drop',
        'iifname "uplink0" drop',
        "}",
    ]
    start = lines.index("chain output {")
    assert lines[start : start + 5] == [
        "chain output {",
        "type filter hook output priority -10; policy accept;",
        'oifname "uplink0" meta l4proto icmp ct state related ct original ip saddr 10.231.0.0/24'
        " accept",
        'oifname "uplink0" drop',
        "}",
    ]
    start = lines.index("chain forward {")
    assert lines[start : start + 8] == [
        "chain forward {",
        "type filter hook forward priority -10; policy accept;",
        'oifname "engsys-vmbr" iifname != "engsys-vmbr" ct state established,related accept',
        'oifname "engsys-vmbr" drop',
        'iifname "engsys-vmbr" jump guest',
        'iifname "uplink0" drop',
        'oifname "uplink0" drop',
        "}",
    ]
    guest = lines[lines.index("chain guest {") + 1 :]
    assert guest[:2] == ["meta nfproto != ipv4 drop", 'oifname != "uplink0" drop']
    assert 'ip saddr 10.231.0.0/24 oifname != "engsys-vmbr" masquerade' in lines


def test_rules_without_an_uplink_add_nothing_for_it():
    text = net.rules(net.parse(PLAIN))
    assert "uplink0" not in text and "chain output" not in text


def test_uplink_rules_keep_only_ours_and_drop_src_all():
    local = {"priority": 0, "src": "all", "table": "255"}
    host = Host(rules=[local, FOREIGN_RULE, RULE])
    assert net.uplink_rules(host) == [net.expected_rule()]
    odd = dict(RULE, src="10.0.0.0/8")
    assert net.uplink_rules(Host(rules=[odd])) == [odd]
    host.fail[(net.IP, "-N", "-j", "-4", "rule")] = (1, "denied")
    with pytest.raises(net.NetworkError, match="routing rules could not be read"):
        net.uplink_rules(host)


def test_uplink_routes_read_an_unused_table_as_empty_and_report_other_errors():
    assert net.uplink_routes(Host()) == []
    assert net.uplink_routes(Host(routes=[ROUTE, FOREIGN_ROUTE])) == [ROUTE, FOREIGN_ROUTE]
    assert net.own_routes(Host(routes=[ROUTE, FOREIGN_ROUTE])) == [ROUTE]
    host = Host()
    host.fail[(net.IP, "-N", "-j", "-4", "route")] = (1, "Permission denied")
    with pytest.raises(net.NetworkError, match="routing table could not be read"):
        net.uplink_routes(host)


def test_uplink_problems_pass_a_matching_uplink(network):
    host = Host([FOREIGN_RULE, RULE], [ROUTE])
    assert net.uplink_problems(network, host) == []
    probe = next(call for call in host.calls if net.PROBE in call)
    assert probe == (
        net.IP, "-N", "-j", "-4", "route", "get", net.PROBE, "from", "10.231.0.2",
        "iif", net.BRIDGE,
    )  # fmt: skip
    assert net.uplink_problems(net.parse(PLAIN), Host()) == []


def test_uplink_problems_without_an_uplink_report_only_our_leftovers():
    plain = net.parse(PLAIN)
    message = ["Uplink routing remains, but ENGSYS_VM_UPLINK is not set."]
    assert net.uplink_problems(plain, Host(rules=[RULE])) == message
    assert net.uplink_problems(plain, Host(routes=[ROUTE])) == message
    foreign = Host([FOREIGN_RULE], [FOREIGN_ROUTE])
    assert net.uplink_problems(plain, foreign) == []


@pytest.mark.parametrize(
    ("host", "problem"),
    [
        (Host([RULE], [ROUTE], link=False), "uplink0 is missing, down, without carrier"),
        (Host([RULE], [ROUTE], carrier=False), "uplink0 is missing, down, without carrier"),
        (Host([RULE], [ROUTE], address=False), "uplink0 is missing, down, without carrier"),
        (Host([RULE], [ROUTE], master="br9"), "uplink0 must not be a port of a bridge"),
        (Host([], [ROUTE]), "routing rule that sends guest traffic to the uplink is wrong"),
        (Host([RULE, RULE], [ROUTE]), "routing rule that sends guest traffic"),
        (Host([dict(RULE, priority=5)], [ROUTE]), "routing rule that sends guest traffic"),
        (Host([dict(RULE, table="99")], [ROUTE]), "routing rule that sends guest traffic"),
        (Host([RULE], None), "routing table does not hold exactly its default route"),
        (Host([RULE], [dict(ROUTE, gateway="172.16.3.9")]), "does not hold exactly its"),
        (Host([RULE], [dict(ROUTE, dev="eth9")]), "does not hold exactly its default route"),
        (Host([RULE], [ROUTE, dict(ROUTE, gateway="172.16.3.9")]), "does not hold exactly its"),
    ],
)
def test_uplink_problems_report_each_drift(network, host, problem):
    problems = net.uplink_problems(network, host)
    assert len(problems) == 1 and problem in problems[0]


@pytest.mark.parametrize(
    "path", [("eth0", "192.0.2.254"), ("uplink0", "172.16.3.9"), ("other0", "172.16.3.1")]
)
def test_uplink_problems_report_guest_traffic_that_another_rule_sends_elsewhere(network, path):
    host = Host([RULE], [ROUTE])
    host.path = path
    assert net.uplink_problems(network, host) == [
        "Guest traffic would not leave by the uplink's gateway."
    ]
    host.path = None
    host.fail[(net.IP, "-N", "-j", "-4", "route", "get")] = (2, "Network unreachable")
    with pytest.raises(net.NetworkError, match="could not be looked up: Network unreachable"):
        net.uplink_problems(network, host)


def test_the_guest_path_is_probed_only_when_routing_looks_right(network):
    host = Host([], [ROUTE])
    net.uplink_problems(network, host)
    assert not any(net.PROBE in call for call in host.calls)


def test_route_uplink_adds_the_route_then_the_rule_on_a_fresh_host(network):
    host = Host()
    net.route_uplink(network, host)
    assert changes(host) == [
        (net.IP, "-4", "route", "add", "default", "via", "172.16.3.1", "dev", "uplink0",
         "table", TABLE, "proto", OURS),
        (net.IP, "-4", "rule", "add", "priority", str(net.UPLINK_PRIORITY), "iif", net.BRIDGE,
         "table", TABLE, "protocol", OURS),
    ]  # fmt: skip
    assert net.uplink_problems(network, host) == []


def test_route_uplink_changes_nothing_when_routing_matches(network):
    host = Host([RULE], [ROUTE])
    net.route_uplink(network, host)
    assert changes(host) == []


def test_route_uplink_replaces_our_wrong_route_and_rule_and_keeps_others(network):
    stray = dict(RULE, priority=5)
    host = Host([FOREIGN_RULE, stray, RULE], [dict(ROUTE, gateway="172.16.3.9")])
    net.route_uplink(network, host)
    made = changes(host)
    assert made[0] == (net.IP, "-4", "route", "delete", "default", "table", TABLE, "proto", OURS)
    tail = ("iif", net.BRIDGE, "protocol", OURS)
    assert (net.IP, "-4", "rule", "delete", "priority", "5", *tail) in made
    assert (net.IP, "-4", "rule", "delete", "priority", str(net.UPLINK_PRIORITY), *tail) in made
    assert made[-1][:4] == (net.IP, "-4", "rule", "add")
    assert host.rules[0] == FOREIGN_RULE
    assert net.uplink_problems(network, host) == []


def test_route_uplink_refuses_a_broken_uplink_before_changing_anything(network):
    host = Host(link=False)
    with pytest.raises(net.NetworkError, match="uplink0 is missing, down"):
        net.route_uplink(network, host)
    host = Host(master="engsys-vmbr")
    with pytest.raises(net.NetworkError, match="must not be a port of a bridge"):
        net.route_uplink(network, host)
    assert changes(host) == []


def test_route_uplink_removes_only_our_leftovers_when_the_uplink_is_unset():
    plain = net.parse(PLAIN)
    host = Host([FOREIGN_RULE, RULE], [ROUTE, FOREIGN_ROUTE])
    net.route_uplink(plain, host)
    assert host.rules == [FOREIGN_RULE] and host.routes == [FOREIGN_ROUTE]
    for clean in (Host(), Host([FOREIGN_RULE], [FOREIGN_ROUTE])):
        net.route_uplink(plain, clean)
        assert changes(clean) == []


def test_clear_rules_removes_every_rule_of_ours_and_reports_one_that_stays():
    many = Host([RULE] * 17 + [FOREIGN_RULE, dict(RULE, iif="eth9"), dict(RULE, protocol="9")])
    net.clear_rules(many)
    assert many.rules == [FOREIGN_RULE, dict(RULE, iif="eth9"), dict(RULE, protocol="9")]
    stuck = Host([RULE])
    stuck.stuck = True
    with pytest.raises(net.NetworkError, match="did not go away"):
        net.clear_rules(stuck)
    assert len([call for call in stuck.calls if call[2:4] == ("rule", "delete")]) == 1


def test_load_routes_the_uplink_after_the_tables(tmp_path, network):
    host = Host()

    def run(args):
        if tuple(args[:2]) == (net.NFT, "-j"):
            tag = net.rules_tag(net.rules(network))
            listed = {"nftables": [{"table": {"name": "engsys_vm", "comment": tag}}]}
            return subprocess.CompletedProcess(args, 0, json.dumps(listed), "")
        return host(args)

    state = tmp_path / "state"
    net.load(network, run, tmp_path / "fwd", state)
    calls = host.calls
    tables = calls.index((net.NFT, "--file", str(state / "network.nft.new")))
    route = next(i for i, call in enumerate(calls) if call[2:4] == ("route", "add"))
    rule = next(i for i, call in enumerate(calls) if call[2:4] == ("rule", "add"))
    assert tables < route < rule
    assert net.uplink_problems(network, host) == []


def test_check_reports_uplink_drift_and_unreadable_routing(tmp_path, network):
    forwarding = tmp_path / "fwd"
    forwarding.write_text("1\n")
    state = tmp_path / "state"
    host = Host([], [ROUTE])
    problems = net.check(network, host, forwarding, state)
    assert "The routing rule that sends guest traffic to the uplink is wrong." in problems
    host.fail[(net.IP, "-N", "-j", "-4", "rule")] = (1, "denied")
    problems = net.check(network, host, forwarding, state)
    assert "The routing rules could not be read." in problems


def test_unload_removes_only_our_uplink_routing(tmp_path):
    tagged_other = dict(FOREIGN_ROUTE, protocol=OURS)
    for host, deletes in (
        (Host([FOREIGN_RULE, RULE], [ROUTE]), 1),
        (Host([FOREIGN_RULE], [FOREIGN_ROUTE, tagged_other]), 0),
        (Host([FOREIGN_RULE]), 0),
    ):
        kept = [r for r in host.routes or [] if r is not None and r.get("dst") != "default"]

        def run(args, host=host):
            if tuple(args[:3]) == (net.IP, "link", "show"):
                return subprocess.CompletedProcess(args, 1, "", "does not exist")
            if tuple(args[:2]) == (net.IPTABLES, "-w"):
                return subprocess.CompletedProcess(args, 1, "", "")
            return host(args)

        net.unload(run, tmp_path)
        assert host.rules == [FOREIGN_RULE]
        # Another service's routes stay, even one that happens to carry the engsys tag.
        assert host.routes in (None, kept)
        removed = [
            call for call in host.calls if call[2:4] in (("route", "delete"), ("route", "flush"))
        ]
        assert len(removed) == deletes
        assert all(call[4:] == ("default", "table", TABLE, "proto", OURS) for call in removed)


def test_the_uplink_settings_are_known_and_need_a_restart():
    keys = {"ENGSYS_VM_UPLINK", "ENGSYS_VM_UPLINK_GATEWAY"}
    assert keys <= set(vm_controller.LAUNCHER_KEYS)
    assert keys <= set(install_vm.RESTART_KEYS)
    assert all(install_vm.KEYS.fullmatch(key) for key in keys)


def test_the_installer_refuses_a_broken_uplink_before_any_change(monkeypatch):
    monkeypatch.setattr(vm_controller, "parse", lambda chosen: SimpleNamespace(image="image"))
    monkeypatch.setattr(vm_controller, "check_host", lambda *args: None)
    monkeypatch.setattr(vm_controller, "meminfo", lambda key: 0)
    monkeypatch.setattr(install_vm, "filesystem_size", lambda image: 0)
    monkeypatch.setattr(net, "routes_overlap", lambda network, run: [])
    seen = []

    def problems(network, run):
        seen.append(network.uplink)
        return ["The uplink uplink0 is missing, down, without carrier, or has no IPv4 address."]

    monkeypatch.setattr(net, "uplink_conflicts", problems)
    with pytest.raises(install_vm.InstallError, match="uplink0 is missing"):
        install_vm.check_host(VALUES)
    assert seen == ["uplink0"]
    monkeypatch.setattr(net, "uplink_conflicts", lambda network, run: [])
    install_vm.check_host(VALUES)


# A run on a real kernel, in a throwaway network namespace, where the platform allows one.
REAL = """
import json, subprocess, sys, tempfile
from pathlib import Path
from install import vm_network as net

def sh(*args):
    subprocess.run(args, check=True, capture_output=True, text=True)

sh("ip", "link", "add", "uplink0", "type", "dummy")
sh("ip", "address", "add", "192.0.2.12/24", "dev", "uplink0")
sh("ip", "link", "set", "uplink0", "up")
sh("ip", "rule", "add", "priority", "4774", "fwmark", "9", "table", "99")
values = {"ENGSYS_VM_SUBNET": "10.123.0.0/24", "ENGSYS_VM_DNS_RESOLVERS": "192.0.2.1",
          "ENGSYS_VM_UPLINK": "uplink0", "ENGSYS_VM_UPLINK_GATEWAY": "192.0.2.1"}
network = net.parse(values)
# The namespace has no system manager to ask about systemd-networkd; unit tests cover that.
net.networkd_problems = lambda run: []
state = Path(tempfile.mkdtemp())
forwarding = Path("/proc/sys/net/ipv4/ip_forward")
net.load(network, net.execute, forwarding, state)
result = {"loaded": net.check(network, net.execute, forwarding, state),
          "path": list(net.guest_path(network, net.execute))}
sh("ip", "rule", "delete", "priority", "4774", "iif", "engsys-vmbr", "protocol", "77")
result["lost"] = net.check(network, net.execute, forwarding, state)
net.load(network, net.execute, forwarding, state)
sh("ip", "route", "add", "default", "via", "192.0.2.1", "dev", "uplink0", "table", "4774",
   "proto", "77", "tos", "0x10")
result["tos"] = net.uplink_problems(network, net.execute)
net.unload(net.execute, state)
result["routes"] = subprocess.run(
    ["ip", "route", "show", "table", "4774"], capture_output=True, text=True
).stdout
result["left"] = subprocess.run(["ip", "rule"], capture_output=True, text=True).stdout
print(json.dumps(result))
"""


def namespace_available():
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    if not all(shutil.which(tool, path="/usr/sbin:/usr/bin:/sbin:/bin") for tool in ("ip", "nft")):
        return False
    probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, check=False)
    return probe.returncode == 0


@pytest.mark.skipif(not namespace_available(), reason="needs unprivileged network namespaces")
def test_load_check_and_unload_on_a_real_kernel():
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(root), PATH="/usr/sbin:/usr/bin:/sbin:/bin")
    done = subprocess.run(
        ["unshare", "-rn", sys.executable, "-c", REAL],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["loaded"] == []
    assert result["path"] == ["uplink0", "192.0.2.1"]
    assert "The routing rule that sends guest traffic to the uplink is wrong." in result["lost"]
    assert "fwmark 0x9 lookup 99" in result["left"]
    assert "engsys-vmbr" not in result["left"]
    # A real kernel reports the TOS, and unload removes our route and leaves that one.
    assert any("needs alone" in problem for problem in result["tos"])
    assert result["routes"].count("default") == 1 and "tos" in result["routes"]


def test_uplink_conflicts_need_the_gateway_on_the_uplink_and_no_other_table_user(network):
    assert net.uplink_conflicts(net.parse(PLAIN), Host(link=False)) == []
    assert net.uplink_conflicts(network, Host()) == []
    off = net.parse(VALUES | {"ENGSYS_VM_UPLINK_GATEWAY": "172.16.4.1"})
    assert net.uplink_conflicts(off, Host()) == [
        "ENGSYS_VM_UPLINK_GATEWAY is not on a subnet of uplink0."
    ]
    assert net.uplink_conflicts(network, Host([TABLE_USER])) == [
        f"Another routing rule uses table {TABLE}, which the uplink's route would capture."
    ]
    with pytest.raises(net.NetworkError, match="table 4774"):
        net.route_uplink(network, Host([TABLE_USER]))


def test_uplink_problems_report_another_rule_on_the_uplink_table(network):
    problems = net.uplink_problems(network, Host([RULE, TABLE_USER], [ROUTE]))
    assert problems == [
        f"Another routing rule uses table {TABLE}, which the uplink's route would capture."
    ]


KEEP = "# /etc/systemd/networkd.conf\n[Network]\n#ManageForeignRoutes=yes\n"
KEEP += "# /etc/systemd/networkd.conf.d/keep.conf\n[Network]\n"
KEEP += "ManageForeignRoutingPolicyRules=no\nManageForeignRoutes = no\n"


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        (KEEP, True),
        (KEEP.replace("= no", "= false"), True),
        ("[Network]\nManageForeignRoutingPolicyRules=no\n", False),
        ("[Network]\nManageForeignRoutes=no\n", False),
        (KEEP + "[Network]\nManageForeignRoutes=yes\n", False),
        ("[DHCPv4]\nManageForeignRoutingPolicyRules=no\nManageForeignRoutes=no\n", False),
        ("", False),
    ],
)
def test_networkd_must_keep_routing_it_did_not_make(network, text, ok):
    host = Host()
    host.networkd = text
    problems = net.uplink_conflicts(network, host)
    assert (problems == []) is ok
    if not ok:
        assert problems == [
            "systemd-networkd would remove the uplink's routing: set"
            " ManageForeignRoutingPolicyRules=no and ManageForeignRoutes=no in a"
            " networkd.conf.d file, and remove any line that sets either otherwise."
        ]
    host.fail[(net.SYSTEMD_ANALYZE,)] = (1, "not found")
    assert net.uplink_conflicts(network, host) == [
        "The systemd-networkd settings could not be read."
    ]


@pytest.mark.parametrize("family", ["-4", "-6"])
def test_an_uplink_that_carries_the_host_default_route_is_refused(network, family):
    host = Host()
    host.defaults = {family: [{"dst": "default", "dev": "uplink0"}]}
    expected = ["The uplink uplink0 carries a default route of the host itself."]
    assert net.uplink_conflicts(network, host) == expected
    with pytest.raises(net.NetworkError, match="default route of the host itself"):
        net.route_uplink(network, host)
    host = Host()
    host.fail[(net.IP, "-N", "-j", family, "route", "show", "table", "all")] = (1, "denied")
    assert net.uplink_conflicts(network, host) == ["The host's default routes could not be read."]


def test_load_refuses_a_conflicting_uplink_before_changing_the_host(tmp_path, network):
    host = Host()
    host.defaults = {"-4": [{"dst": "default", "dev": "uplink0"}]}
    with pytest.raises(net.NetworkError, match="default route of the host itself"):
        net.load(network, host, tmp_path / "fwd", tmp_path / "state")
    assert not any(call[:2] == (net.NFT, "--file") for call in host.calls)
    assert not any(call[1:3] in (("link", "add"), ("address", "add")) for call in host.calls)
    assert not (tmp_path / "fwd").exists()


def test_another_services_route_in_the_uplink_table_is_refused(network):
    host = Host(routes=[FOREIGN_ROUTE])
    assert net.uplink_conflicts(network, host) == [
        f"Another service has routes in table {TABLE}, which the uplink needs alone."
    ]
    with pytest.raises(net.NetworkError, match="needs alone"):
        net.route_uplink(network, host)
    assert changes(host) == []


def test_a_tagged_route_with_a_tos_is_not_ours(network):
    tos = dict(ROUTE, tos="0x10")
    host = Host([RULE], [tos])
    needs_alone = f"Another service has routes in table {TABLE}, which the uplink needs alone."
    assert needs_alone in net.uplink_problems(network, host)
    # Refused before any change: a delete that names no TOS could not remove the route.
    with pytest.raises(net.NetworkError, match="needs alone"):
        net.route_uplink(network, host)
    assert changes(host) == []
    # Removing the uplink takes our rule away and leaves the route.
    net.route_uplink(net.parse(PLAIN), host)
    assert host.rules == [] and host.routes == [tos]
    assert net.uplink_problems(net.parse(PLAIN), host) == []


def test_default_routes_in_other_tables_and_multipath_routes_count(network):
    for route in (
        {"dst": "default", "dev": "uplink0", "table": "100"},
        {"dst": "default", "nexthops": [{"dev": "eth0"}, {"dev": "uplink0"}]},
        dict(ROUTE, table="99"),
    ):
        host = Host()
        host.defaults = {"-4": [route]}
        assert net.uplink_conflicts(network, host) == [
            "The uplink uplink0 carries a default route of the host itself."
        ]
    # engsys's own default route in the uplink's table is not the host's.
    assert net.uplink_conflicts(network, Host([RULE], [ROUTE])) == []


@pytest.mark.parametrize(
    "hop",
    [
        {"dst": "172.16.3.1", "dev": "eth0"},
        {"dst": "172.16.3.1", "dev": "uplink0", "gateway": "172.16.3.254"},
        None,
    ],
)
def test_the_gateway_must_be_reachable_directly_on_the_uplink(network, hop):
    host = Host()
    if hop is None:
        host.fail[(net.IP, "-j", "-4", "route", "get")] = (2, "Network unreachable")
    else:
        host.gateway_hop = hop
    assert net.uplink_conflicts(network, host) == [
        "ENGSYS_VM_UPLINK_GATEWAY is not reachable directly on uplink0."
    ]


@pytest.mark.parametrize(
    ("state", "checked", "problem"),
    [
        ("activating", True, None),
        ("reloading", True, None),
        ("refreshing", True, None),
        ("failed", False, None),
        ("", False, "The state of systemd-networkd could not be read."),
        ("unknown", False, "The state of systemd-networkd could not be read."),
    ],
)
def test_networkd_state_decides_whether_its_settings_matter(network, state, checked, problem):
    host = Host()
    host.networkd = KEEP
    host.networkd_state = state
    problems = net.uplink_conflicts(network, host)
    assert problems == ([problem] if problem else [])
    read = any(call[0] == net.SYSTEMD_ANALYZE for call in host.calls)
    assert read is checked


def test_networkd_is_asked_about_its_own_unit_and_settings_file(network):
    host = Host()
    host.networkd = KEEP
    assert net.uplink_conflicts(network, host) == []
    assert (net.SYSTEMCTL, "is-active", "systemd-networkd.service") in host.calls
    assert (net.SYSTEMD_ANALYZE, "cat-config", "systemd/networkd.conf") in host.calls


OFF = "ManageForeignRoutingPolicyRules=no\nManageForeignRoutes=no\n"


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        # A drop-in without a section header does not inherit the previous file's section.
        ("# /a.conf\n[Network]\n# /b.conf\n" + OFF, False),
        # A comment that ends with a backslash does not swallow the next line.
        (KEEP + "# a note \\\nManageForeignRoutes=yes\n", False),
        (KEEP + "; a note \\\nManageForeignRoutes=yes\n", False),
        # A comment that looks like a file header does not hide an override.
        (KEEP + "# /a note\nManageForeignRoutes=yes\n", False),
        # An override counts wherever it is, and an empty value restores the default.
        ("[Network]\nManageForeignRoutes=yes\n" + KEEP, False),
        (KEEP + "[DHCPv4]\nManageForeignRoutes=yes\n", False),
        (KEEP + "ManageForeignRoutes=\n", False),
        ("[Network]\n" + OFF + "# a note \\\n", True),
        (KEEP + "SpeedMeter=yes\n", True),
        # Another setting does not end the search for the two.
        ("[Network]\nSpeedMeter=yes\n" + OFF, True),
        # A comment of either kind may end with a backslash.
        (KEEP + "; a note \\\n", True),
        # Only a line in brackets names a section.
        ("[Network]\nLogTarget=a]\n" + OFF, True),
        # The value is everything after the first "=".
        (KEEP + "ManageForeignRoutes=yes=no\n", False),
        # Every spelling of off that the check accepts.
        (KEEP.replace("= no", "= 0"), True),
        (KEEP.replace("= no", "= off"), True),
        # systemd keeps a non-breaking space, so this is no comment and it swallows a line.
        (
            "[Network]\nManageForeignRoutingPolicyRules=no\n\u00a0# note\\\n"
            "ManageForeignRoutes=no\n",
            False,
        ),
        # Only a newline ends a line, not another Unicode line separator.
        (
            "[Network]\nManageForeignRoutingPolicyRules=no\n# note\u2028ManageForeignRoutes=no\n",
            False,
        ),
        # A non-breaking space is part of the value or the name that it touches.
        (KEEP + "ManageForeignRoutes=no\u00a0\n", False),
        (KEEP + "ManageForeignRoutes\u00a0=yes\n", True),
    ],
)
def test_networkd_settings_are_refused_in_doubt(network, text, ok):
    host = Host()
    host.networkd = text
    assert (net.uplink_conflicts(network, host) == []) is ok


@pytest.mark.parametrize(
    "line",
    [
        "ManageForeignRoutingPolicyRules=\\\n  no",
        "ManageForeignRoutes\\\n=yes",
        "LogLevel=debug\\\n# a note\nSpeedMeter=yes",
    ],
)
def test_networkd_settings_with_a_continued_line_are_refused(network, line):
    host = Host()
    host.networkd = KEEP + line + "\n"
    assert net.uplink_conflicts(network, host) == [
        "The systemd-networkd settings have a continued line: write each setting on one line."
    ]
