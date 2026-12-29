"""The optional uplink: guest traffic leaves by an isolated network's interface."""

import ipaddress
import json
import subprocess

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
TABLE = str(net.UPLINK_TABLE)
RULE = {"priority": net.UPLINK_PRIORITY, "src": "all", "iif": net.BRIDGE, "table": TABLE}
ROUTE = {"dst": "default", "gateway": "172.16.3.1", "dev": "uplink0", "flags": []}


class Host:
    """A fake host that keeps routing rules and the uplink table, and answers `ip`."""

    def __init__(self, rules=(), routes=None, link=True, address=True, up=True):
        self.rules = [dict(item) for item in rules]
        # None means the table has never been used, so listing it fails.
        self.routes = None if routes is None else [dict(item) for item in routes]
        flags = ["BROADCAST", "UP"] if up else ["BROADCAST"]
        info = [{"family": "inet", "local": "172.16.3.12", "prefixlen": 24}] if address else []
        self.links = [{"ifname": "uplink0", "flags": flags, "addr_info": info}] if link else None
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
        if args == (net.IP, "-j", "-4", "rule", "show"):
            return 0, json.dumps(self.rules), ""
        if args == (net.IP, "-j", "-4", "route", "show", "table", TABLE):
            if self.routes is None:
                return 2, "[]", "Error: ipv4: FIB table does not exist.\nDump terminated"
            return 0, json.dumps(self.routes), ""
        if args == (net.IP, "-j", "-4", "address", "show", "dev", "uplink0"):
            if self.links is None:
                return 1, "", 'Device "uplink0" does not exist.'
            return 0, json.dumps(self.links), ""
        if args == (net.IP, "-4", "route", "flush", "table", TABLE):
            if self.routes is None:
                return 2, "", "Error: ipv4: FIB table does not exist."
            self.routes = []
            return 0, "", ""
        if args[:5] == (net.IP, "-4", "route", "add", "default"):
            self.routes = (self.routes or []) + [
                {"dst": "default", "gateway": args[6], "dev": args[8], "flags": []}
            ]
            return 0, "", ""
        if args[:4] == (net.IP, "-4", "rule", "delete"):
            if not self.stuck:
                # `ip rule delete priority N` removes one matching rule.
                match = next(r for r in self.rules if str(r["priority"]) == args[5])
                self.rules.remove(match)
            return 0, "", ""
        if args[:4] == (net.IP, "-4", "rule", "add"):
            self.rules.append(
                {"priority": int(args[5]), "src": "all", "iif": args[7], "table": args[9]}
            )
            return 0, "", ""
        return 0, "", ""


class DeletingHost(Host):
    """A host whose rule deletes work."""


def conf(tmp_path, all_value="2", uplink_value="0"):
    for name, value in (("all", all_value), ("uplink0", uplink_value)):
        if value is not None:
            (tmp_path / name).mkdir(parents=True, exist_ok=True)
            (tmp_path / name / "rp_filter").write_text(value + "\n")
    return tmp_path


@pytest.fixture
def network():
    return net.parse(VALUES)


def test_parse_reads_the_uplink_and_its_gateway(network):
    assert network.uplink == "uplink0"
    assert network.uplink_gateway == ipaddress.IPv4Address("172.16.3.1")
    plain = {k: v for k, v in VALUES.items() if "UPLINK" not in k}
    assert net.parse(plain).uplink is None and net.parse(plain).uplink_gateway is None
    blank = plain | {"ENGSYS_VM_UPLINK": " ", "ENGSYS_VM_UPLINK_GATEWAY": ""}
    assert net.parse(blank).uplink is None
    longest = net.parse(VALUES | {"ENGSYS_VM_UPLINK": "a" * 15})
    assert longest.uplink == "a" * 15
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
    assert lines[start : start + 4] == [
        "chain output {",
        "type filter hook output priority -10; policy accept;",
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
    plain = net.parse({k: v for k, v in VALUES.items() if "UPLINK" not in k})
    text = net.rules(plain)
    assert "uplink0" not in text and "chain output" not in text


def test_uplink_rules_keep_only_the_uplink_priority_and_drop_src_all():
    host = Host(rules=[{"priority": 0, "src": "all", "table": "local"}, RULE])
    assert net.uplink_rules(host) == [net.expected_rule()]
    odd = dict(RULE, src="10.0.0.0/8")
    assert net.uplink_rules(Host(rules=[odd])) == [odd]
    host.fail[(net.IP, "-j", "-4", "rule")] = (1, "denied")
    with pytest.raises(net.NetworkError, match="routing rules could not be read"):
        net.uplink_rules(host)


def test_uplink_routes_read_an_unused_table_as_empty_and_report_other_errors():
    assert net.uplink_routes(Host()) == []
    assert net.uplink_routes(Host(routes=[ROUTE])) == [
        {"dst": "default", "gateway": "172.16.3.1", "dev": "uplink0"}
    ]
    host = Host()
    host.fail[(net.IP, "-j", "-4", "route")] = (1, "Permission denied")
    with pytest.raises(net.NetworkError, match="routing table could not be read"):
        net.uplink_routes(host)


def test_uplink_problems_pass_a_matching_uplink(tmp_path, network):
    assert net.uplink_problems(network, Host([RULE], [ROUTE]), conf(tmp_path)) == []
    plain = net.parse({k: v for k, v in VALUES.items() if "UPLINK" not in k})
    assert net.uplink_problems(plain, Host(), tmp_path / "unread") == []


def test_uplink_problems_report_leftovers_without_an_uplink(tmp_path):
    plain = net.parse({k: v for k, v in VALUES.items() if "UPLINK" not in k})
    message = ["Uplink routing remains, but ENGSYS_VM_UPLINK is not set."]
    assert net.uplink_problems(plain, Host(rules=[RULE]), tmp_path) == message
    assert net.uplink_problems(plain, Host(routes=[ROUTE]), tmp_path) == message


@pytest.mark.parametrize(
    ("host", "problem"),
    [
        (Host([RULE], [ROUTE], link=False), "The uplink uplink0 is missing, down, or has no"),
        (Host([RULE], [ROUTE], up=False), "The uplink uplink0 is missing, down, or has no"),
        (Host([RULE], [ROUTE], address=False), "The uplink uplink0 is missing, down, or has no"),
        (Host([], [ROUTE]), "routing rule that sends guest traffic to the uplink is wrong"),
        (Host([RULE, RULE], [ROUTE]), "routing rule that sends guest traffic to the uplink"),
        (Host([dict(RULE, iif="eth9")], [ROUTE]), "routing rule that sends guest traffic"),
        (Host([dict(RULE, table="99")], [ROUTE]), "routing rule that sends guest traffic"),
        (Host([RULE], None), "routing table does not hold exactly its default route"),
        (Host([RULE], [dict(ROUTE, gateway="172.16.3.9")]), "does not hold exactly its"),
        (Host([RULE], [dict(ROUTE, dev="eth9")]), "does not hold exactly its default route"),
        (Host([RULE], [ROUTE, dict(ROUTE, dst="10.9.0.0/16")]), "does not hold exactly its"),
    ],
)
def test_uplink_problems_report_each_drift(tmp_path, network, host, problem):
    problems = net.uplink_problems(network, host, conf(tmp_path))
    assert len(problems) == 1 and problem in problems[0]


@pytest.mark.parametrize(
    ("all_value", "uplink_value", "strict"),
    [
        ("0", "0", False),
        ("2", "0", False),
        ("0", "2", False),
        ("2", "1", False),
        ("1", "0", True),
        ("0", "1", True),
        ("1", "1", True),
        (None, "0", True),
        ("0", None, True),
        ("x", "0", True),
    ],
)
def test_reverse_path_filter_uses_the_higher_value(tmp_path, all_value, uplink_value, strict):
    assert net.strict_reverse_path("uplink0", conf(tmp_path, all_value, uplink_value)) is strict


def test_a_strict_reverse_path_filter_is_reported(tmp_path, network):
    problems = net.uplink_problems(network, Host([RULE], [ROUTE]), conf(tmp_path, "1", "0"))
    assert problems == ["The reverse path filter on uplink0 is strict."]


def test_route_uplink_adds_the_route_then_the_rule_on_a_fresh_host(tmp_path, network):
    host = DeletingHost()
    net.route_uplink(network, host, conf(tmp_path))
    changes = [call for call in host.calls if "-j" not in call]
    assert changes == [
        (
            net.IP,
            "-4",
            "route",
            "add",
            "default",
            "via",
            "172.16.3.1",
            "dev",
            "uplink0",
            "table",
            TABLE,
        ),
        (
            net.IP,
            "-4",
            "rule",
            "add",
            "priority",
            str(net.UPLINK_PRIORITY),
            "iif",
            net.BRIDGE,
            "table",
            TABLE,
        ),
    ]
    assert net.uplink_problems(network, host, conf(tmp_path)) == []


def test_route_uplink_changes_nothing_when_routing_matches(tmp_path, network):
    host = DeletingHost([RULE], [ROUTE])
    net.route_uplink(network, host, conf(tmp_path))
    assert [call for call in host.calls if "-j" not in call] == []


def test_route_uplink_replaces_a_wrong_route_and_a_wrong_rule(tmp_path, network):
    other = {"priority": 0, "src": "all", "table": "local"}
    host = DeletingHost([other, dict(RULE, iif="eth9"), RULE], [dict(ROUTE, gateway="172.16.3.9")])
    net.route_uplink(network, host, conf(tmp_path))
    changes = [call for call in host.calls if "-j" not in call]
    assert changes[0] == (net.IP, "-4", "route", "flush", "table", TABLE)
    delete = (net.IP, "-4", "rule", "delete", "priority", str(net.UPLINK_PRIORITY))
    assert changes.count(delete) == 2
    assert changes[-1][:4] == (net.IP, "-4", "rule", "add")
    assert host.rules[0] == other
    assert net.uplink_problems(network, host, conf(tmp_path)) == []


def test_route_uplink_refuses_a_broken_uplink_before_changing_anything(tmp_path, network):
    host = DeletingHost(link=False)
    with pytest.raises(net.NetworkError, match="uplink0 is missing, down"):
        net.route_uplink(network, host, conf(tmp_path))
    host = DeletingHost()
    with pytest.raises(net.NetworkError, match="reverse path filter on uplink0 is strict"):
        net.route_uplink(network, host, conf(tmp_path, "1", "1"))
    assert [call for call in host.calls if "-j" not in call] == []


def test_route_uplink_removes_leftovers_when_the_uplink_is_unset(tmp_path):
    plain = net.parse({k: v for k, v in VALUES.items() if "UPLINK" not in k})
    host = DeletingHost([RULE], [ROUTE])
    net.route_uplink(plain, host, tmp_path)
    assert host.rules == [] and host.routes == []
    clean = DeletingHost()
    net.route_uplink(plain, clean, tmp_path)
    assert [call for call in clean.calls if "-j" not in call] == []


def test_clear_rules_stops_when_a_rule_does_not_go_away():
    host = Host([RULE])
    host.stuck = True
    with pytest.raises(net.NetworkError, match="did not go away"):
        net.clear_rules(host)
    deletes = [call for call in host.calls if call[2:4] == ("rule", "delete")]
    assert len(deletes) == 17
    many = DeletingHost([RULE] * 16)
    net.clear_rules(many)
    assert many.rules == []


def test_load_routes_the_uplink_after_the_tables(tmp_path, network):
    host = DeletingHost()
    fake = conf(tmp_path / "conf")
    replies_ok = host

    def run(args):
        result = replies_ok(args)
        if args[:2] == (net.NFT, "-j"):
            return subprocess.CompletedProcess(args, 0, json.dumps({"nftables": []}), "")
        return result

    state = tmp_path / "state"
    net.load(network, run, tmp_path / "fwd", state, None, fake)
    calls = host.calls
    tables = calls.index((net.NFT, "--file", str(state / "network.nft.new")))
    route = next(i for i, call in enumerate(calls) if call[2:4] == ("route", "add"))
    rule = next(i for i, call in enumerate(calls) if call[2:4] == ("rule", "add"))
    assert tables < route < rule
    assert net.uplink_problems(network, host, fake) == []


def test_check_reports_uplink_drift_and_unreadable_routing(tmp_path, network):
    fake = conf(tmp_path / "conf")
    forwarding = tmp_path / "fwd"
    forwarding.write_text("1\n")
    state = tmp_path / "state"
    host = DeletingHost([], [ROUTE])
    problems = net.check(network, host, forwarding, state, fake)
    assert "The routing rule that sends guest traffic to the uplink is wrong." in problems
    host.fail[(net.IP, "-j", "-4", "rule")] = (1, "denied")
    problems = net.check(network, host, forwarding, state, fake)
    assert "The routing rules could not be read." in problems


def test_unload_removes_the_uplink_routing(tmp_path):
    host = DeletingHost([RULE], [ROUTE])

    def run(args):
        if args[:3] == (net.IP, "link", "show"):
            return subprocess.CompletedProcess(args, 1, "", "does not exist")
        if args[:2] == (net.IPTABLES, "-w"):
            return subprocess.CompletedProcess(args, 1, "", "")
        return host(args)

    net.unload(run, tmp_path)
    assert host.rules == [] and host.routes == []
    empty = DeletingHost()

    def quiet(args):
        if args[:3] == (net.IP, "link", "show"):
            return subprocess.CompletedProcess(args, 1, "", "does not exist")
        if args[:2] == (net.IPTABLES, "-w"):
            return subprocess.CompletedProcess(args, 1, "", "")
        return empty(args)

    net.unload(quiet, tmp_path)
    assert not any(call[2:4] == ("route", "flush") for call in empty.calls)


def test_the_uplink_settings_are_known_and_need_a_restart():
    assert {"ENGSYS_VM_UPLINK", "ENGSYS_VM_UPLINK_GATEWAY"} <= set(vm_controller.LAUNCHER_KEYS)
    assert {"ENGSYS_VM_UPLINK", "ENGSYS_VM_UPLINK_GATEWAY"} <= set(install_vm.RESTART_KEYS)
    assert install_vm.KEYS.fullmatch("ENGSYS_VM_UPLINK_GATEWAY")
