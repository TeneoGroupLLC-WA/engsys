"""Set up and check the isolated network for single-use VM runners.

Each VM's tap device joins one bridge with port isolation. An inet table lets guests reach
only public HTTP, HTTPS, and the configured DNS resolvers, and masquerades their traffic. A
bridge table pins each tap to its slot's MAC and IPv4 address, so a guest cannot pose as
another. The launcher checks this setup before every start and refuses to boot a VM when it
has drifted.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

BRIDGE = "engsys-vmbr"
TABLE = "engsys_vm"
MAX_SLOTS = 16
NFT = "/usr/sbin/nft"
IP = "/usr/sbin/ip"
IPTABLES = "/usr/sbin/iptables"
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_ANALYZE = "/usr/bin/systemd-analyze"
# systemd-networkd removes routing rules and routes it did not make unless both are off.
NETWORKD_KEEP = ("ManageForeignRoutingPolicyRules", "ManageForeignRoutes")
RUN = Path("/run/engsys-vm")
# The host firewall includes this file, so reloading it restores the VM tables.
PERSIST = Path("/etc/engsys/vm/network.nft")
HOST_INCLUDE = 'include "/etc/engsys/vm/*.nft"'
FORWARDING = Path("/proc/sys/net/ipv4/ip_forward")
# With an uplink, a rule at this priority sends everything that arrives from the bridge to
# this routing table, whose only route is the default route through the uplink's gateway.
UPLINK_TABLE = 4774
UPLINK_PRIORITY = 4774
# engsys tags its rule and route with this routing protocol number, and changes or removes
# only rules and routes that carry it, so it never touches another service's routing.
UPLINK_PROTOCOL = "77"
# Any public address: `ip route get` for it shows the path guest traffic takes.
PROBE = "1.1.1.1"
# A Linux interface name: at most 15 characters, none of them quotes or spaces.
INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")
# Keep equal to the host runner policy's set; a test compares them.
NON_PUBLIC_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/3",
)
PRIVATE_V4 = tuple(
    ipaddress.IPv4Network(item)
    for item in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16")
)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def execute(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603
        list(args), capture_output=True, text=True, timeout=60, check=False
    )


class NetworkError(OSError):
    """The VM network is missing, misconfigured, or has drifted."""


def tap(slot: int) -> str:
    return f"engsys-vmt{slot}"


def mac(slot: int) -> str:
    return f"52:54:00:e5:00:{slot:02x}"


@dataclass(frozen=True)
class Network:
    subnet: ipaddress.IPv4Network
    resolvers: tuple[ipaddress.IPv4Address, ...]
    private: tuple[ipaddress.IPv4Network, ...]
    # The host interface on an isolated network that guest traffic leaves by, and its
    # gateway. None means guests leave by the host's main routes.
    uplink: str | None = None
    uplink_gateway: ipaddress.IPv4Address | None = None

    @property
    def gateway(self) -> ipaddress.IPv4Address:
        return self.subnet.network_address + 1

    def address(self, slot: int) -> ipaddress.IPv4Address:
        if not 0 <= slot < MAX_SLOTS:
            raise ValueError("Slot out of range.")
        return self.subnet.network_address + 2 + slot

    def guest(self, slot: int) -> dict[str, object]:
        """The network settings a guest reads from its seed disk."""
        return {
            "address": f"{self.address(slot)}/{self.subnet.prefixlen}",
            "gateway": str(self.gateway),
            "resolvers": [str(item) for item in self.resolvers],
            "mac": mac(slot),
        }


def parse(values: dict[str, str]) -> Network:
    """Read and validate the VM network settings."""
    try:
        subnet = ipaddress.IPv4Network(values.get("ENGSYS_VM_SUBNET", ""))
        resolvers = tuple(
            ipaddress.IPv4Address(item.strip())
            for item in values.get("ENGSYS_VM_DNS_RESOLVERS", "").split(",")
            if item.strip()
        )
        private = tuple(
            ipaddress.ip_network(item.strip())
            for item in values.get("ENGSYS_PRIVATE_NETWORKS", "").split(",")
            if item.strip()
        )
    except ValueError as error:
        raise ValueError(
            f"Set a valid VM subnet, resolvers, and private networks: {error}"
        ) from error
    if not any(subnet.subnet_of(block) for block in PRIVATE_V4) or not 16 <= subnet.prefixlen <= 27:
        raise ValueError("Set ENGSYS_VM_SUBNET to a private IPv4 subnet from /16 to /27.")
    if not 1 <= len(resolvers) <= 3:
        raise ValueError("Set ENGSYS_VM_DNS_RESOLVERS to one to three IPv4 addresses.")
    if any(item in subnet for item in resolvers):
        raise ValueError("ENGSYS_VM_DNS_RESOLVERS must be outside ENGSYS_VM_SUBNET.")
    v4 = tuple(item for item in private if isinstance(item, ipaddress.IPv4Network))
    if any(subnet.overlaps(item) for item in v4):
        raise ValueError("ENGSYS_VM_SUBNET overlaps ENGSYS_PRIVATE_NETWORKS.")
    uplink, gateway = parse_uplink(values, subnet)
    return Network(subnet, resolvers, v4, uplink, gateway)


def parse_uplink(
    values: dict[str, str], subnet: ipaddress.IPv4Network
) -> tuple[str | None, ipaddress.IPv4Address | None]:
    """Read the optional uplink and its gateway, which must be set together."""
    name = values.get("ENGSYS_VM_UPLINK", "").strip()
    text = values.get("ENGSYS_VM_UPLINK_GATEWAY", "").strip()
    if not name and not text:
        return None, None
    if not name or not text:
        raise ValueError("Set ENGSYS_VM_UPLINK and ENGSYS_VM_UPLINK_GATEWAY together, or neither.")
    if not INTERFACE.fullmatch(name) or name == BRIDGE or name.startswith("engsys-vmt"):
        raise ValueError(
            "Set ENGSYS_VM_UPLINK to the name of a host interface outside the VM bridge."
        )
    try:
        gateway = ipaddress.IPv4Address(text)
    except ValueError as error:
        raise ValueError(f"Set ENGSYS_VM_UPLINK_GATEWAY to an IPv4 address: {error}") from error
    if (
        gateway in subnet
        or gateway.is_unspecified
        or gateway.is_loopback
        or gateway.is_link_local
        or gateway.is_multicast
        or gateway == ipaddress.IPv4Address("255.255.255.255")
    ):
        raise ValueError(
            "Set ENGSYS_VM_UPLINK_GATEWAY to a unicast address outside ENGSYS_VM_SUBNET."
        )
    return name, gateway


def rules(network: Network) -> str:
    """Render both VM tables. Loading the text replaces any earlier copy atomically."""
    denied = ", ".join(
        str(item) for item in (*map(ipaddress.IPv4Network, NON_PUBLIC_V4), *network.private)
    )
    resolvers = ", ".join(str(item) for item in network.resolvers)
    bridge = f'"{BRIDGE}"'
    uplink = f'"{network.uplink}"' if network.uplink else None
    lines = [
        f"destroy table inet {TABLE}",
        f"destroy table bridge {TABLE}",
        f"table inet {TABLE} {{",
        "    set nonpublic {",
        "        type ipv4_addr; flags interval; auto-merge;",
        f"        elements = {{ {denied} }}",
        "    }",
        "    chain input {",
        "        type filter hook input priority -10; policy accept;",
        f"        iifname {bridge} drop",
        # The uplink carries guest traffic only: nothing on it may reach the host.
        *([f"        iifname {uplink} drop"] if uplink else []),
        "    }",
        *(
            [
                "    chain output {",
                "        type filter hook output priority -10; policy accept;",
                # Let ICMP errors about guest flows out, such as Fragmentation Needed.
                f"        oifname {uplink} meta l4proto icmp ct state related"
                f" ct original ip saddr {network.subnet} accept",
                f"        oifname {uplink} drop",
                "    }",
            ]
            if uplink
            else []
        ),
        "    chain forward {",
        "        type filter hook forward priority -10; policy accept;",
        f"        oifname {bridge} iifname != {bridge} ct state established,related accept",
        f"        oifname {bridge} drop",
        f"        iifname {bridge} jump guest",
        # Nothing else crosses the uplink: not to containers, and not through the host.
        *([f"        iifname {uplink} drop", f"        oifname {uplink} drop"] if uplink else []),
        "    }",
        "    chain guest {",
        "        meta nfproto != ipv4 drop",
        # Fail closed: if the routing rule is lost, guests lose the internet instead of
        # leaving by the host's main routes.
        *([f"        oifname != {uplink} drop"] if uplink else []),
        f"        ip daddr {{ {resolvers} }} udp dport 53 accept",
        f"        ip daddr {{ {resolvers} }} tcp dport 53 accept",
        "        fib daddr type { local, broadcast, multicast } drop",
        "        ip daddr @nonpublic drop",
        f"        ip daddr {network.subnet} drop",
        "        tcp dport { 80, 443 } accept",
        "        drop",
        "    }",
        "    chain postrouting {",
        "        type nat hook postrouting priority srcnat; policy accept;",
        f"        ip saddr {network.subnet} oifname != {bridge} masquerade",
        "    }",
        "}",
        f"table bridge {TABLE} {{",
        "    chain prerouting {",
        "        type filter hook prerouting priority -200; policy accept;",
    ]
    lines += [f'        iifname "{tap(slot)}" jump slot{slot}' for slot in range(MAX_SLOTS)]
    lines += ['        iifname "engsys-vmt*" drop', "    }"]
    for slot in range(MAX_SLOTS):
        address = network.address(slot)
        lines += [
            f"    chain slot{slot} {{",
            f"        ether saddr != {mac(slot)} drop",
            f"        ether type arp arp saddr ether != {mac(slot)} drop",
            f"        ether type arp arp saddr ip != {address} drop",
            f"        ether type ip ip saddr != {address} drop",
            "        ether type != { ip, arp } drop",
            # A chain without a verdict returns to prerouting, whose next rule drops.
            "        accept",
            "    }",
        ]
    lines += ["}", ""]
    # Stamp both tables with a tag of the text, so a load can tell its own tables from
    # earlier ones that a firewall reload put back.
    tag = f'    comment "engsys {hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]}"'
    for opening in (f"table inet {TABLE} {{", f"table bridge {TABLE} {{"):
        lines.insert(lines.index(opening) + 1, tag)
    return "\n".join(lines)


def rules_tag(text: str) -> str:
    """The tag that rules() put in the tables of this text."""
    found = re.search(r'^    comment "(engsys [0-9a-f]{16})"$', text, re.MULTILINE)
    if not found:
        raise NetworkError("The VM firewall rules carry no tag.")
    return found.group(1)


def table_digest(run: Runner) -> str:
    """Hash both live VM tables, ignoring rule handles."""
    return live_tables(run)[0]


def live_tables(run: Runner) -> tuple[str, set[object]]:
    """Hash both live VM tables, ignoring rule handles, and read their tags, from one
    listing of each."""
    entries = []
    tags = set()
    for family in ("inet", "bridge"):
        result = run((NFT, "-j", "-n", "list", "table", family, TABLE))
        if result.returncode:
            raise NetworkError(f"The {family} VM table is missing.")
        try:
            for entry in json.loads(result.stdout)["nftables"]:
                for kind, properties in entry.items():
                    if kind == "table":
                        tags.add(properties.get("comment"))
                    if kind != "metainfo":
                        entries.append(
                            {kind: {k: v for k, v in properties.items() if k != "handle"}}
                        )
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise NetworkError(f"The {family} VM table could not be read: {error}") from error
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest(), tags


def routes_overlap(network: Network, run: Runner) -> list[str]:
    """Return host routes, outside the VM bridge, that overlap the VM subnet."""
    result = run((IP, "-j", "-4", "route", "show", "table", "all"))
    if result.returncode:
        raise NetworkError("The host routes could not be read.")
    found = []
    for route in json.loads(result.stdout or "[]"):
        destination = str(route.get("dst", ""))
        if route.get("dev") == BRIDGE or destination in ("", "default"):
            continue
        try:
            prefix = ipaddress.IPv4Network(destination, strict=False)
        except ValueError:
            continue
        if prefix.prefixlen and prefix.overlaps(network.subnet):
            found.append(destination)
    return found


def all_rules(run: Runner) -> list[dict[str, object]]:
    """Every IPv4 routing rule, with tables as numbers."""
    result = run((IP, "-N", "-j", "-4", "rule", "show"))
    if result.returncode:
        raise NetworkError("The routing rules could not be read.")
    # `ip` reports a rule without a source selector as `src all`.
    return [
        {k: v for k, v in rule.items() if (k, v) != ("src", "all")}
        for rule in json.loads(result.stdout or "[]")
    ]


def ours(rule: dict[str, object]) -> bool:
    """Whether engsys made a rule: it carries the engsys tag and matches the VM bridge."""
    return rule.get("protocol") == UPLINK_PROTOCOL and rule.get("iif") == BRIDGE


def uplink_rules(run: Runner) -> list[dict[str, object]]:
    """The routing rules that engsys made."""
    return [rule for rule in all_rules(run) if ours(rule)]


def foreign_table_rules(run: Runner) -> list[dict[str, object]]:
    """Rules from another service that look up the uplink's table, which a default route
    there would capture."""
    return [
        rule for rule in all_rules(run) if not ours(rule) and rule.get("table") == str(UPLINK_TABLE)
    ]


def expected_rule() -> dict[str, object]:
    return {
        "priority": UPLINK_PRIORITY,
        "iif": BRIDGE,
        "table": str(UPLINK_TABLE),
        "protocol": UPLINK_PROTOCOL,
    }


def uplink_routes(run: Runner) -> list[dict[str, object]]:
    """Every route in the uplink's table, including any engsys did not make."""
    result = run((IP, "-N", "-j", "-4", "route", "show", "table", str(UPLINK_TABLE)))
    if result.returncode:
        # An empty table that has never been used is not an error.
        if "does not exist" in result.stderr:
            return []
        raise NetworkError("The uplink's routing table could not be read.")
    return [
        {k: v for k, v in route.items() if k != "flags"}
        for route in json.loads(result.stdout or "[]")
    ]


def own(route: dict[str, object]) -> bool:
    """Whether engsys made a route in the uplink's table: a default route with its tag and no
    TOS. A delete that names no TOS leaves a route that has one, so that route is not ours."""
    return (
        route.get("protocol") == UPLINK_PROTOCOL
        and route.get("dst") == "default"
        and "tos" not in route
    )


def own_routes(run: Runner) -> list[dict[str, object]]:
    return [route for route in uplink_routes(run) if own(route)]


def expected_routes(network: Network) -> list[dict[str, object]]:
    return [
        {
            "dst": "default",
            "gateway": str(network.uplink_gateway),
            "dev": network.uplink,
            "protocol": UPLINK_PROTOCOL,
        }
    ]


def uplink_problems(network: Network, run: Runner) -> list[str]:
    """Every way the uplink and its routing differ from the settings."""
    rules_found = uplink_rules(run)
    if network.uplink is None:
        if rules_found or own_routes(run):
            return ["Uplink routing remains, but ENGSYS_VM_UPLINK is not set."]
        return []
    problems = uplink_conflicts(network, run)
    if rules_found != [expected_rule()]:
        problems.append("The routing rule that sends guest traffic to the uplink is wrong.")
    if uplink_routes(run) != expected_routes(network):
        problems.append("The uplink's routing table does not hold exactly its default route.")
    if not problems and guest_path(network, run) != (network.uplink, str(network.uplink_gateway)):
        problems.append("Guest traffic would not leave by the uplink's gateway.")
    return problems


def guest_path(network: Network, run: Runner) -> tuple[object, object]:
    """The interface and gateway the kernel picks for a guest's packet to the internet,
    after every routing rule, including any another service added."""
    result = run(
        (
            IP,
            "-N",
            "-j",
            "-4",
            "route",
            "get",
            PROBE,
            "from",
            str(network.address(0)),
            "iif",
            BRIDGE,
        )
    )
    if result.returncode:
        raise NetworkError(
            f"The route for guest traffic could not be looked up: {result.stderr.strip()}"
        )
    found = json.loads(result.stdout or "[]")
    return (found[0].get("dev"), found[0].get("gateway")) if found else (None, None)


def uplink_conflicts(network: Network, run: Runner) -> list[str]:
    """What stops the uplink from carrying guest traffic safely: these are the operator's to
    fix, and the installer checks them before it drains the pool."""
    if network.uplink is None:
        return []
    problems = interface_problems(network.uplink, network.uplink_gateway, run)
    problems += default_route_problems(network.uplink, run)
    problems += networkd_problems(run)
    if not all(own(route) for route in uplink_routes(run)):
        problems.append(
            f"Another service has routes in table {UPLINK_TABLE}, which the uplink needs alone."
        )
    if foreign_table_rules(run):
        problems.append(
            f"Another routing rule uses table {UPLINK_TABLE}, which the uplink's route would"
            " capture."
        )
    return problems


def default_route_problems(uplink: str, run: Runner) -> list[str]:
    """The uplink must not carry a default route of the host itself, in any table and on
    any path of a multipath route: the inet table drops the host's traffic on it, so the
    host would lose its network."""
    for family in ("-4", "-6"):
        result = run((IP, "-N", "-j", family, "route", "show", "table", "all", "default"))
        if result.returncode:
            return ["The host's default routes could not be read."]
        for route in json.loads(result.stdout or "[]"):
            if family == "-4" and own(route) and route.get("table") == str(UPLINK_TABLE):
                continue
            hops = [route, *route.get("nexthops", [])]
            if any(hop.get("dev") == uplink for hop in hops):
                return [f"The uplink {uplink} carries a default route of the host itself."]
    return []


def networkd_problems(run: Runner) -> list[str]:
    """When systemd-networkd runs, it must keep routing it did not make, or a restart of it
    removes the uplink's rule and route."""
    state = run((SYSTEMCTL, "is-active", "systemd-networkd.service")).stdout.strip()
    if state in ("inactive", "failed"):
        return []
    if state not in ("active", "activating", "reloading", "refreshing"):
        return ["The state of systemd-networkd could not be read."]
    shown = run((SYSTEMD_ANALYZE, "cat-config", "systemd/networkd.conf"))
    if shown.returncode:
        return ["The systemd-networkd settings could not be read."]
    # Refuse in doubt rather than work out which value wins: both settings must be off in
    # a [Network] section, and no line anywhere may set either of them otherwise.
    section = ""
    off: set[str] = set()
    overridden = False
    # systemd ends a line and strips it at these characters only, not at other Unicode spaces.
    for raw in shown.stdout.split("\n"):
        line = raw.strip(" \t\r")
        if line.startswith("# /"):
            # cat-config starts each file with its path: sections do not carry over.
            section = ""
        if not line or line.startswith(("#", ";")):
            # systemd skips a comment line, even one that ends with a backslash.
            continue
        if line.endswith("\\"):
            return [
                "The systemd-networkd settings have a continued line: write each setting on"
                " one line."
            ]
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, _, value = line.partition("=")
        key = key.strip(" \t\r")
        if key not in NETWORKD_KEEP:
            continue
        if value.strip(" \t\r").lower() not in ("no", "false", "0", "off"):
            overridden = True
        elif section == "Network":
            off.add(key)
    if overridden or off != set(NETWORKD_KEEP):
        return [
            "systemd-networkd would remove the uplink's routing: set"
            f" {'=no and '.join(NETWORKD_KEEP)}=no in a networkd.conf.d file, and remove any"
            " line that sets either otherwise."
        ]
    return []


def interface_problems(
    uplink: str, gateway: ipaddress.IPv4Address | None, run: Runner
) -> list[str]:
    """What is wrong with the uplink interface itself."""
    shown = run((IP, "-j", "-4", "address", "show", "dev", uplink))
    links = json.loads(shown.stdout or "[]") if not shown.returncode else []
    flags = links[0].get("flags", []) if links else []
    if not links or "LOWER_UP" not in flags or not links[0].get("addr_info"):
        return [f"The uplink {uplink} is missing, down, without carrier, or has no IPv4 address."]
    if links[0].get("master"):
        # A bridge port would carry guest frames past the inet table.
        return [f"The uplink {uplink} must not be a port of a bridge."]
    subnets = [
        ipaddress.IPv4Interface(f"{item.get('local')}/{item.get('prefixlen')}").network
        for item in links[0]["addr_info"]
    ]
    if not any(gateway in subnet for subnet in subnets):
        return [f"ENGSYS_VM_UPLINK_GATEWAY is not on a subnet of {uplink}."]
    # The kernel must reach the gateway directly on the uplink, or the route add fails.
    found = run((IP, "-j", "-4", "route", "get", str(gateway), "oif", uplink))
    hops = json.loads(found.stdout or "[]") if not found.returncode else []
    if not hops or hops[0].get("dev") != uplink or hops[0].get("gateway"):
        return [f"ENGSYS_VM_UPLINK_GATEWAY is not reachable directly on {uplink}."]
    return []


def route_uplink(network: Network, run: Runner) -> None:
    """Make engsys's routing rule and route match the settings, removing them without an
    uplink. Leaves both alone when they already match, so running guests keep their route."""
    if network.uplink is not None:
        problems = uplink_conflicts(network, run)
        if problems:
            raise NetworkError(" ".join(problems))
        if uplink_routes(run) != expected_routes(network):
            flush_own_routes(run)
            require(
                run,
                IP,
                "-4",
                "route",
                "add",
                "default",
                "via",
                str(network.uplink_gateway),
                "dev",
                network.uplink,
                "table",
                str(UPLINK_TABLE),
                "proto",
                UPLINK_PROTOCOL,
            )
        if uplink_rules(run) == [expected_rule()]:
            return
    clear_rules(run)
    if network.uplink is None:
        flush_own_routes(run)
        return
    require(
        run,
        IP,
        "-4",
        "rule",
        "add",
        "priority",
        str(UPLINK_PRIORITY),
        "iif",
        BRIDGE,
        "table",
        str(UPLINK_TABLE),
        "protocol",
        UPLINK_PROTOCOL,
    )


def flush_own_routes(run: Runner) -> None:
    """Remove engsys's routes from the uplink's table, and only those."""
    for _ in own_routes(run):
        require(
            run,
            IP,
            "-4",
            "route",
            "delete",
            "default",
            "table",
            str(UPLINK_TABLE),
            "proto",
            UPLINK_PROTOCOL,
        )


def clear_rules(run: Runner) -> None:
    """Remove every rule engsys made, then make sure that none remains."""
    for rule in uplink_rules(run):
        require(
            run,
            IP,
            "-4",
            "rule",
            "delete",
            "priority",
            str(rule.get("priority")),
            "iif",
            BRIDGE,
            "protocol",
            UPLINK_PROTOCOL,
        )
    if uplink_rules(run):
        raise NetworkError("The routing rules for the uplink did not go away.")


def docker_rules() -> tuple[tuple[str, ...], ...]:
    return (("-i", BRIDGE, "-j", "ACCEPT"), ("-o", BRIDGE, "-j", "ACCEPT"))


def docker_present(run: Runner) -> bool:
    return run((IPTABLES, "-w", "-n", "-L", "DOCKER-USER")).returncode == 0


def check(
    network: Network,
    run: Runner = execute,
    forwarding: Path = FORWARDING,
    state: Path = RUN,
) -> list[str]:
    """Return every way the live VM network differs from what was loaded."""
    with locked(state, fcntl.LOCK_SH):
        return check_unlocked(network, run, forwarding, state)


def check_unlocked(network: Network, run: Runner, forwarding: Path, state: Path) -> list[str]:
    problems = []
    try:
        expected = (state / "network.sha256").read_text(encoding="ascii").strip()
        loaded = (state / "network.nft").read_text(encoding="ascii")
    except OSError:
        expected = loaded = ""
    if not expected:
        problems.append("The VM network has not been loaded.")
    elif loaded != rules(network):
        problems.append("The loaded VM firewall rules are for other settings.")
    try:
        if expected and table_digest(run) != expected:
            problems.append("The VM firewall tables changed.")
    except NetworkError as error:
        problems.append(str(error))
    try:
        if forwarding.read_text(encoding="ascii").strip() != "1":
            problems.append("IPv4 forwarding is off.")
    except OSError:
        problems.append("IPv4 forwarding could not be read.")
    if bridge_addresses(run, up=True) != {(str(network.gateway), network.subnet.prefixlen)}:
        problems.append(f"The bridge {BRIDGE} is down or has the wrong addresses.")
    try:
        problems += uplink_problems(network, run)
    except (NetworkError, ValueError) as error:
        problems.append(str(error))
    if docker_present(run):
        for rule in docker_rules():
            if run((IPTABLES, "-w", "-C", "DOCKER-USER", *rule)).returncode:
                problems.append("The DOCKER-USER chain does not accept VM bridge traffic.")
                break
    return problems


def bridge_addresses(run: Runner, *, up: bool = False) -> set[tuple[object, object]]:
    """The bridge's IPv4 addresses, empty when it is missing or, with `up`, down."""
    shown = run((IP, "-j", "-4", "address", "show", "dev", BRIDGE))
    links = json.loads(shown.stdout or "[]") if not shown.returncode else []
    return {
        (item.get("local"), item.get("prefixlen"))
        for link in links
        if not up or "UP" in link.get("flags", [])
        for item in link.get("addr_info", [])
    }


def link_exists(run: Runner, name: str) -> bool:
    """Whether a network link exists. An error other than absence is raised."""
    result = run((IP, "link", "show", "dev", name))
    if not result.returncode:
        return True
    if "does not exist" in result.stderr:
        return False
    raise NetworkError(f"The link {name} could not be read: {result.stderr.strip()}")


def require(run: Runner, *args: str) -> str:
    result = run(args)
    if result.returncode:
        raise NetworkError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


@contextmanager
def locked(state: Path, mode: int = fcntl.LOCK_EX) -> Iterator[None]:
    """Hold the VM network lock: exclusive to change the network, shared to check it, so
    a check never sees a load or unload half done."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "network.lock").open("a") as handle:
        fcntl.flock(handle, mode)
        yield


def load(
    network: Network,
    run: Runner = execute,
    forwarding: Path = FORWARDING,
    state: Path = RUN,
    persist: Path | None = None,
) -> None:
    """Create the bridge and load the tables. Safe to repeat.

    The rules text and digest are published together only after the load succeeds, so a
    failed load leaves the previous pair, which still describes the live tables.
    """
    with locked(state):
        load_unlocked(network, run, forwarding, state, persist)


def load_unlocked(
    network: Network,
    run: Runner,
    forwarding: Path,
    state: Path,
    persist: Path | None,
) -> None:
    overlapping = routes_overlap(network, run)
    if overlapping:
        raise NetworkError(f"ENGSYS_VM_SUBNET overlaps host routes: {', '.join(overlapping)}.")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = state / "network.nft"
    pending = state / "network.nft.new"
    pending.write_text(rules(network), encoding="ascii")
    # Stage every file before changing the host, so a full disk fails first.
    copy = None if persist is None else persist.with_name(persist.name + ".new")
    if copy is not None:
        copy.write_text(rules(network), encoding="ascii")
    # Validate the rules and the uplink before changing anything on the host.
    require(run, NFT, "--check", "--file", str(pending))
    conflicts = uplink_conflicts(network, run)
    if conflicts:
        raise NetworkError(" ".join(conflicts))
    if not link_exists(run, BRIDGE):
        require(run, IP, "link", "add", "name", BRIDGE, "type", "bridge")
    # Replace the addresses only when they differ, so a reload with the same subnet keeps
    # running guests' gateway in place.
    if bridge_addresses(run) != {(str(network.gateway), network.subnet.prefixlen)}:
        require(run, IP, "address", "flush", "dev", BRIDGE)
        gateway = f"{network.gateway}/{network.subnet.prefixlen}"
        require(run, IP, "address", "add", gateway, "dev", BRIDGE)
    require(run, IP, "link", "set", "dev", BRIDGE, "up")
    require(run, NFT, "--file", str(pending))
    # After the tables, so a new uplink's rules already drop guest traffic that would
    # leave by another interface when the route appears.
    route_uplink(network, run)
    forwarding.write_text("1\n", encoding="ascii")
    if docker_present(run):
        for rule in docker_rules():
            if run((IPTABLES, "-w", "-C", "DOCKER-USER", *rule)).returncode:
                require(run, IPTABLES, "-w", "-I", "DOCKER-USER", *rule)
    # Capture the digest first, so a failed listing publishes nothing. A host firewall
    # reload does not take this lock: if one put earlier tables back since the load, they
    # lack this text's tag, and recording their digest would bless them.
    digest, tags = live_tables(run)
    if tags != {rules_tag(rules(network))}:
        raise NetworkError(
            "The VM tables changed during the load, for example by a firewall reload. Load again."
        )
    staged = state / "network.sha256.new"
    staged.write_text(digest + "\n", encoding="ascii")
    if copy is not None and persist is not None:
        copy.replace(persist)
    pending.replace(text)
    staged.replace(state / "network.sha256")


def unload(run: Runner = execute, state: Path = RUN, persist: Path | None = None) -> None:
    """Remove the VM network under the lock."""
    with locked(state):
        unload_unlocked(run, state, persist)


def unload_unlocked(run: Runner, state: Path, persist: Path | None) -> None:
    """Remove the tables, the bridge, and the Docker accepts. Safe to repeat.

    Refuses while any VM tap exists, so a running guest never loses its filtering.
    """
    # List every link, not only the bridge's ports: a tap detached from the bridge still
    # belongs to a running guest.
    links = require(run, IP, "-j", "link", "show")
    taps = [
        str(link.get("ifname"))
        for link in json.loads(links or "[]")
        if str(link.get("ifname", "")).startswith("engsys-vmt")
    ]
    if taps:
        raise NetworkError(f"Stop the VMs first; taps remain: {', '.join(taps)}.")
    present = link_exists(run, BRIDGE)
    # Remove the persistent copy first, so a firewall reload cannot restore the tables.
    if persist is not None:
        persist.unlink(missing_ok=True)
    for family in ("inet", "bridge"):
        require(run, NFT, "destroy", "table", family, TABLE)
    clear_rules(run)
    flush_own_routes(run)
    if present:
        require(run, IP, "link", "delete", "dev", BRIDGE)
    if docker_present(run):
        for rule in docker_rules():
            # Remove every copy, with a bound in case deletion does not take effect.
            # One more check than deletions, so exactly 16 copies are all removed.
            for _ in range(17):
                if run((IPTABLES, "-w", "-C", "DOCKER-USER", *rule)).returncode:
                    break
                require(run, IPTABLES, "-w", "-D", "DOCKER-USER", *rule)
            else:
                raise NetworkError("The DOCKER-USER accepts for the VM bridge did not go away.")
    (state / "network.sha256").unlink(missing_ok=True)


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def main(argv: list[str] | None = None, run: Runner = execute) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("load", "check", "unload"))
    parser.add_argument("--settings", type=Path, default=Path("/etc/engsys/vm/settings.env"))
    arguments = parser.parse_args(argv)
    try:
        if arguments.action == "unload":
            unload(run, persist=PERSIST)
            return 0
        network = parse(read_env(arguments.settings))
        if arguments.action == "load":
            load(network, run, persist=PERSIST)
            return 0
        problems = check(network, run)
    except (OSError, ValueError) as error:
        print(f"VM network {arguments.action} failed: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
