"""Validate the direct runner's settings without inspecting the current host."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path

from .config import github_runner_group, validate_label
from .evidence import EvidenceError

IPV6_TRANSITION_PREFIXES = ("2001::/32", "2002::/16")


def setting(values: dict[str, str], key: str, pattern: str, default: str = "") -> str:
    value = values.get(key, default)
    if not re.fullmatch(pattern, value):
        raise EvidenceError(f"Set a valid {key} in the deployment configuration.")
    return value


@dataclass(frozen=True)
class HostSettings:
    mount: Path
    uuid: str
    repository: str
    name: str
    user: str
    group: str
    label: str
    dns: str
    denied_networks: tuple[str, ...]
    memory_high: int
    memory_max: int
    free_bytes: int
    days: int
    log_bytes: int
    log_backups: int
    github_group: str = ""
    instance: str = ""

    @property
    def owner(self) -> str:
        return self.repository.split("/", 1)[0].lower()

    @property
    def registration_key(self) -> str:
        return f"{self.owner}--{self.instance}-runner" if self.instance else self.owner

    @property
    def unit(self) -> str:
        return f"engsys-{self.registration_key}"

    @property
    def journal_namespace(self) -> str:
        unit = self.unit
        # The pathname of the varlink socket must fit in sun_path with its NUL.
        if len(f"/run/systemd/journal.{unit}/io.systemd.journal") >= 108:
            digest = hashlib.sha256(unit.encode()).hexdigest()[:24]
            return f"engsys--journal-{digest}"
        return unit

    @property
    def home(self) -> Path:
        return self.mount / "runners" / self.owner / (self.instance or self.name)


def host_settings(values: dict[str, str]) -> HostSettings:
    account = r"[a-z_][a-z0-9_-]{0,30}"
    name = r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}"
    repository = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}/[A-Za-z0-9_.-]+"
    uuid = r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"
    mount = setting(values, "ENGSYS_DATA_MOUNT", r"/srv(?:/[A-Za-z0-9_-]+)+")
    user = setting(values, "ENGSYS_RUNNER_USER", account)
    group = setting(values, "ENGSYS_RUNNER_GROUP", account)
    if "root" in (user, group):
        raise EvidenceError("Choose a non-root runner identity.")
    label = setting(values, "ENGSYS_RUNNER_LABEL", name)
    validate_label(label)
    try:
        resolver = ipaddress.ip_address(values.get("ENGSYS_DNS_RESOLVER", ""))
        if (
            resolver.is_unspecified
            or resolver.is_multicast
            or "%" in str(resolver)
            or any(resolver in ipaddress.ip_network(prefix) for prefix in IPV6_TRANSITION_PREFIXES)
        ):
            raise ValueError("Invalid resolver address.")
        denied = tuple(
            str(ipaddress.ip_network(item))
            for item in values.get("ENGSYS_PRIVATE_NETWORKS", "").split(",")
            if item
        )
    except ValueError as error:
        raise EvidenceError(
            "Set a valid DNS resolver and comma-separated private networks."
        ) from error
    high = int(setting(values, "ENGSYS_MEMORY_HIGH_BYTES", r"[1-9][0-9]{0,11}", "3221225472"))
    limit = int(setting(values, "ENGSYS_MEMORY_MAX_BYTES", r"[1-9][0-9]{0,11}", "4294967296"))
    if high > limit:
        raise EvidenceError("MemoryHigh must be no greater than MemoryMax.")
    repo = setting(values, "ENGSYS_GITHUB_REPOSITORY", repository)
    if repo.rsplit("/", 1)[-1] in {".", ".."}:
        raise EvidenceError("Choose a valid GitHub repository name.")
    github_group = github_runner_group(values)
    instance = setting(
        values, "ENGSYS_RUNNER_INSTANCE", r"(?:[a-z0-9](?:[a-z0-9-]{0,29}[a-z0-9])?)?"
    )
    if instance and github_group:
        raise EvidenceError("Use ENGSYS_RUNNER_INSTANCE for a repository registration.")
    return HostSettings(
        Path(mount),
        setting(values, "ENGSYS_DATA_UUID", uuid).lower(),
        repo,
        setting(values, "ENGSYS_RUNNER_NAME", name),
        user,
        group,
        label,
        str(resolver),
        denied,
        high,
        limit,
        int(setting(values, "ENGSYS_FREE_BYTES", r"[1-9][0-9]{0,11}", "8589934592")),
        int(setting(values, "ENGSYS_LOG_RETENTION_DAYS", r"[1-9][0-9]{0,2}", "7")),
        int(setting(values, "ENGSYS_LOG_MAX_BYTES", r"[1-9][0-9]{0,9}", "10485760")),
        int(setting(values, "ENGSYS_LOG_BACKUP_COUNT", r"[1-9][0-9]?", "5")),
        github_group,
        instance,
    )
