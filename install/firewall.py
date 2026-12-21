"""Render the nftables policy for one reserved runner identity."""

from __future__ import annotations

import ipaddress
import re

from engsys.host_config import IPV6_TRANSITION_PREFIXES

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
NON_PUBLIC_V6 = ("::/3", "4000::/2", "8000::/1", *IPV6_TRANSITION_PREFIXES)
HOST_INCLUDE = 'include "/etc/engsys/runners/*/egress.nft"'
HOST_STOP_RULES = "flush ruleset\n" + HOST_INCLUDE + "\n"


def policy(table: str, uid: int, resolver: str, private: tuple[str, ...]) -> str:
    if not re.fullmatch(r"engsys_[a-z0-9_]+", table) or not 0 < uid < 2**32 - 1:
        raise ValueError("Expected an engsys table and a dedicated numeric UID.")
    address = ipaddress.ip_address(resolver)
    family = {4: "ip", 6: "ip6"}
    deny = []
    for network in map(ipaddress.ip_network, (*NON_PUBLIC_V4, *IPV6_TRANSITION_PREFIXES, *private)):
        deny.append(f"        {family[network.version]} daddr {network} drop")
    return "\n".join(
        [
            f"destroy table inet {table}",
            f"table inet {table} {{",
            "    chain output {",
            "        type filter hook output priority 10; policy accept;",
            f"        meta skuid {uid} jump runner",
            "    }",
            "    chain runner {",
            f"        {family[address.version]} daddr {address} tcp dport 53 accept",
            f"        {family[address.version]} daddr {address} udp dport 53 accept",
            "        fib daddr type local drop",
            '        oifname "lo" drop',
            *deny,
            "        ip6 daddr != 2000::/3 drop",
            "        tcp dport { 80, 443 } accept",
            "        drop",
            "    }",
            "}",
            "",
        ]
    )
