#!/usr/bin/python3
"""Install the pilot's legacy netfilter guard, independently of host nftables."""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
from pathlib import Path

HOOK_DIRECTORY = Path("/etc/libvirt/hooks/qemu.d")
POLICY_DIRECTORY = Path("/etc/engsys")
HOOK_PREFIX = "50-engsys-"


def chains(name: str) -> tuple[str, str]:
    return f"eg-{name}-input", f"eg-{name}-forward"


def policy_path(name: str) -> Path:
    return POLICY_DIRECTORY / f"{name}.firewall.json"


def hook_path(name: str) -> Path:
    return HOOK_DIRECTORY / (HOOK_PREFIX + name)


def policies(
    name: str, bridge: str, guest: str, gateway: str, uplink: str, blocked: tuple[str, ...]
) -> tuple[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", uplink):
        raise ValueError("The default uplink name cannot be rendered safely.")
    incoming, forward = chains(name)
    table = f"*filter\n:{incoming} - [0:0]\n:{forward} - [0:0]\n-F {incoming}\n-F {forward}\n"
    local = f"-A {incoming} -i {bridge}"
    out = f"-A {forward} -i {bridge}"
    back = f"-A {forward} -o {bridge}"
    ipv4 = [
        f"{local} -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"{local} -p udp --sport 68 --dport 67 -j ACCEPT",
        f"{local} -d {gateway} -p udp --dport 53 -j ACCEPT",
        f"{local} -d {gateway} -p tcp --dport 53 -j ACCEPT",
        f"{local} -j DROP",
        f"{out} ! -s {guest} -j DROP",
        *(f"{out} -d {network} -j DROP" for network in blocked),
        f"{out} -o {uplink} -p tcp -m multiport --dports 80,443 -j ACCEPT",
        f"{out} -j DROP",
        f"{back} -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"{back} -j DROP",
    ]
    ipv6 = [f"{local} -j DROP", f"{out} -j DROP", f"{back} -j DROP"]
    return table + "\n".join(ipv4) + "\nCOMMIT\n", table + "\n".join(ipv6) + "\nCOMMIT\n"


def apply_rules(binary: str, name: str, rules: str) -> None:
    executable = f"/usr/sbin/{binary}-legacy"
    subprocess.run(
        (executable + "-restore", "--wait", "5", "--noflush"),
        input=rules,
        text=True,
        check=True,
    )
    for builtin, custom in zip(("INPUT", "FORWARD"), chains(name), strict=True):
        command = (executable, "--wait", "5")
        current = subprocess.check_output((*command, "-S", builtin), text=True)
        jump = f"-A {builtin} -j {custom}"
        entries = [entry for entry in current.splitlines() if entry.startswith("-A ")]
        if jump not in entries:
            subprocess.run((*command, "-I", builtin, "1", "-j", custom), check=True)
        elif entries[0] != jump:
            raise ValueError(f"The engsys guard must be first in legacy {builtin}.")


def dispatch(hook: Path, arguments: list[str]) -> int:
    name = hook.name.removeprefix(HOOK_PREFIX)
    applicable = ([name, "prepare", "begin"], [name, "reconnect", "begin"])
    if arguments[:3] not in applicable:
        return 0
    try:
        path = policy_path(name)
        info = path.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise ValueError("The guest firewall policy must be a root-owned regular file.")
        ipv4, ipv6 = json.loads(path.read_text(encoding="utf-8"))
        apply_rules("iptables", name, ipv4)
        apply_rules("ip6tables", name, ipv6)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engsys guest guard: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(dispatch(Path(sys.argv[0]), sys.argv[1:]))
