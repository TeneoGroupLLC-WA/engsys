#!/usr/bin/python3 -I
"""Start a single-use VM runner for each queued VM job, within the pressure governor's limit.

The controller polls GitHub for queued jobs that request the VM label, registers a
just-in-time runner for each unserved job, and boots it in a free slot through a launcher.
It tears a VM down when its guest exits, when it waits too long for a job, or when it
reaches its lifetime cap, and it removes registrations, VMs, and disks that it no longer
tracks. Admission fails closed: without a fresh governor limit, nothing starts.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol

SETTINGS = Path("/etc/engsys/vm/settings.env")
STATE = Path("/var/lib/engsys-vm/state.json")
LIMITS = Path("/run/engsys-pressure/limits.json")
# The installer creates this file to drain the pool before a restart. It lives under /run, so a
# reboot never leaves the pool drained.
DRAIN = Path("/run/engsys-vm-drain")
# The controller writes the drain request's token here after a pass that saw it, so the
# installer knows no start is in flight.
DRAIN_ACK = DRAIN.with_name(DRAIN.name + ".ack")
# A request older than a VM's lifetime and this margin was abandoned by its installer.
DRAIN_STALE_SEC = 600
# The installer asks for a test boot of a new image here. The controller answers beside it.
TEST = Path("/run/engsys-vm-test")
# How long a test waits for a slot, and how long its VM may run.
TEST_SEC = 600
# The guest's console line when its test passed, followed by the request's token.
TEST_PASSED = "engsys-vm-test-passed"
# A test VM registers no runner, so its seed holds this in place of a configuration.
TEST_CONFIG = "TEST"
TOKEN = re.compile(r"[0-9a-f]{32}")
PROC = Path("/proc")
API = "https://api.github.com"
POOL = "vm"
RUNNER_PREFIX = "engsys-vm-"
API_TIMEOUT = 20
# The guest powers off when its runner exits; give it this long after GitHub removes the
# registration before the controller stops the VM itself.
FINISH_GRACE_SEC = 120
RECONCILE_EVERY = 20
# After a failed registration, an organization's jobs wait this long, so an organization whose
# registrations keep failing cannot hold the oldest-first queue against the others.
REGISTER_BACKOFF_SEC = 60
MAX_SLOTS = 16
PAGE = 100
MAX_PAGES = 10
OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
REPOSITORY = re.compile(r"[A-Za-z0-9._-]{1,100}")
LABEL = re.compile(r"engsys-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Keeps runner names short: engsys-vm-, 12, _, 2 digits, -, 8 hex is at most 34 characters.
HOST_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,10}[a-z0-9])?")
NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,12})")
DEFAULTS = {
    "ENGSYS_VM_MAX": "2",
    "ENGSYS_VM_MEMORY_MIB": "8192",
    # Room above guest memory for QEMU and the kernel memory a VM uses on the host.
    "ENGSYS_VM_MEMORY_OVERHEAD_MIB": "1024",
    "ENGSYS_VM_DISK_GIB": "40",
    "ENGSYS_VM_HOST_RESERVE_MIB": "6144",
    "ENGSYS_VM_POLL_SEC": "15",
    "ENGSYS_VM_IDLE_MIN": "10",
    "ENGSYS_VM_MAX_LIFETIME_MIN": "360",
    "ENGSYS_FREE_BYTES": "8589934592",
    "ENGSYS_PRESSURE_SAMPLE_SEC": "5",
}
REQUIRED = (
    "ENGSYS_VM_REPOSITORIES",
    "ENGSYS_VM_LABEL",
    "ENGSYS_VM_RUNNER_GROUP",
    "ENGSYS_VM_IMAGE",
    "ENGSYS_VM_IMAGE_SHA256",
    "ENGSYS_GITHUB_APP_ID",
    "ENGSYS_GITHUB_APP_KEY_FILE",
)
# Settings that the launcher and network policy read. The controller accepts them so one
# settings file serves the whole VM pool, and rejects any other ENGSYS_VM_ key.
LAUNCHER_KEYS = (
    "ENGSYS_VM_ENABLED",
    "ENGSYS_VM_UID_BASE",
    "ENGSYS_VM_GROUP",
    "ENGSYS_VM_VCPUS",
    "ENGSYS_VM_SUBNET",
    "ENGSYS_VM_DNS_RESOLVERS",
    "ENGSYS_VM_UPLINK",
    "ENGSYS_VM_UPLINK_GATEWAY",
)
# ENGSYS_VM_ORGANIZATION is the owner of repositories listed without one.
OPTIONAL = ("ENGSYS_VM_HOST_ID", "ENGSYS_VM_ORGANIZATION")


class SettingsError(ValueError):
    """The controller settings are invalid."""


class Stopping(Exception):
    """The operator stopped the controller while it was waiting."""


class ApiError(RuntimeError):
    """A GitHub API request failed."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Settings:
    # The owner of repositories listed without one, or "".
    organization: str
    # Enrolled repositories as (organization, name), one organization spelling each.
    repositories: tuple[tuple[str, str], ...]
    label: str
    runner_group: str
    image: Path
    image_sha256: str
    app_id: str
    app_key: Path
    maximum: int
    memory_mib: int
    overhead_mib: int
    disk_gib: int
    reserve_mib: int
    poll_sec: int
    idle_sec: int
    lifetime_sec: int
    free_bytes: int
    sample_sec: int
    host_id: str

    @property
    def prefix(self) -> str:
        """Runner names this host owns. A host ID cannot contain "_", so one host's prefix
        never matches another host's names."""
        return f"{RUNNER_PREFIX}{self.host_id}_"

    @property
    def organizations(self) -> tuple[str, ...]:
        """The organizations the pool serves, in the order they are first listed."""
        return tuple(dict.fromkeys(owner for owner, _ in self.repositories))

    @property
    def legacy_owner(self) -> str | None:
        """The organization of slot records written before slots named theirs: such a
        controller served only ENGSYS_VM_ORGANIZATION."""
        if self.organization:
            return self.organization
        return self.organizations[0] if len(self.organizations) == 1 else None

    def repositories_of(self, organization: str) -> list[str]:
        return [name for owner, name in self.repositories if same(owner, organization)]

    @property
    def footprint_mib(self) -> int:
        """Memory one VM may use on the host: its guest memory and its overhead."""
        return self.memory_mib + self.overhead_mib


# The image builder's base disk size. An overlay cannot be smaller than its base.
MIN_DISK_GIB = 16
OVERHEAD_RANGE = (256, 16384)


def same(one: str, other: str) -> bool:
    """GitHub compares organization names without case."""
    return one.lower() == other.lower()


def default_host_id() -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().split(".")[0].lower())
    return name.strip("-")[:12].strip("-")


def bounded(values: dict[str, str], key: str, low: int, high: int) -> int:
    value = values.get(key, DEFAULTS[key])
    if not NUMBER.fullmatch(value) or not low <= int(value) <= high:
        raise SettingsError(f"Set {key} to a whole number from {low} to {high}.")
    return int(value)


def parse(values: dict[str, str]) -> Settings:
    known = set(DEFAULTS) | set(REQUIRED) | set(LAUNCHER_KEYS) | set(OPTIONAL)
    for key in values:
        # ENGSYS_VM_BUILD_ settings belong to the image builder.
        if (
            key.startswith("ENGSYS_VM_")
            and not key.startswith("ENGSYS_VM_BUILD_")
            and key not in known
        ):
            raise SettingsError(f"Unknown VM setting {key}.")
    for key in REQUIRED:
        if not values.get(key):
            raise SettingsError(f"Set {key}.")
    organization = values.get("ENGSYS_VM_ORGANIZATION", "")
    if organization and not OWNER.fullmatch(organization):
        raise SettingsError("Set ENGSYS_VM_ORGANIZATION to a GitHub organization name.")
    spelling: dict[str, str] = {}
    repositories: list[tuple[str, str]] = []
    for entry in values["ENGSYS_VM_REPOSITORIES"].split(","):
        owner, _, name = entry.strip().rpartition("/")
        owner = owner or organization
        if not owner:
            raise SettingsError(
                "Name each repository in ENGSYS_VM_REPOSITORIES as organization/name, "
                "or set ENGSYS_VM_ORGANIZATION for names without one."
            )
        if not OWNER.fullmatch(owner):
            raise SettingsError(f"Repository {entry.strip()} names an invalid organization.")
        if not REPOSITORY.fullmatch(name) or name in (".", ".."):
            raise SettingsError(
                "Set ENGSYS_VM_REPOSITORIES to repositories, comma-separated, "
                "each organization/name or a name in ENGSYS_VM_ORGANIZATION."
            )
        # Use one spelling per organization, so each has one client and one slot owner.
        owner = spelling.setdefault(owner.lower(), owner)
        if not any(same(owner, o) and same(name, n) for o, n in repositories):
            repositories.append((owner, name))
    for key, pattern in (
        ("ENGSYS_VM_LABEL", LABEL),
        ("ENGSYS_VM_RUNNER_GROUP", GROUP),
        ("ENGSYS_VM_IMAGE_SHA256", DIGEST),
        ("ENGSYS_GITHUB_APP_ID", re.compile(r"[1-9][0-9]{0,11}")),
    ):
        if not pattern.fullmatch(values[key]):
            raise SettingsError(f"{key} has an invalid value.")
    paths = {}
    for key in ("ENGSYS_VM_IMAGE", "ENGSYS_GITHUB_APP_KEY_FILE"):
        path = Path(values[key])
        if not path.is_absolute() or ".." in path.parts:
            raise SettingsError(f"Set {key} to an absolute path.")
        # The VM units hide home directories, so QEMU could not read an image there.
        hidden = (Path("/home"), Path("/root"), Path("/run/user"))
        if key == "ENGSYS_VM_IMAGE" and any(path.is_relative_to(tree) for tree in hidden):
            raise SettingsError("Set ENGSYS_VM_IMAGE outside home directories.")
        paths[key] = path
    host_id = values.get("ENGSYS_VM_HOST_ID") or default_host_id()
    if not HOST_ID.fullmatch(host_id):
        raise SettingsError("Set ENGSYS_VM_HOST_ID to 1-12 lowercase letters, digits, or hyphens.")
    idle = bounded(values, "ENGSYS_VM_IDLE_MIN", 1, 120)
    lifetime = bounded(values, "ENGSYS_VM_MAX_LIFETIME_MIN", 2, 1440)
    if lifetime <= idle:
        raise SettingsError("Set ENGSYS_VM_MAX_LIFETIME_MIN above ENGSYS_VM_IDLE_MIN.")
    return Settings(
        organization=organization,
        repositories=tuple(repositories),
        label=values["ENGSYS_VM_LABEL"],
        runner_group=values["ENGSYS_VM_RUNNER_GROUP"],
        image=paths["ENGSYS_VM_IMAGE"],
        image_sha256=values["ENGSYS_VM_IMAGE_SHA256"],
        app_id=values["ENGSYS_GITHUB_APP_ID"],
        app_key=paths["ENGSYS_GITHUB_APP_KEY_FILE"],
        maximum=bounded(values, "ENGSYS_VM_MAX", 1, MAX_SLOTS),
        memory_mib=bounded(values, "ENGSYS_VM_MEMORY_MIB", 1024, 262144),
        overhead_mib=bounded(values, "ENGSYS_VM_MEMORY_OVERHEAD_MIB", *OVERHEAD_RANGE),
        disk_gib=bounded(values, "ENGSYS_VM_DISK_GIB", MIN_DISK_GIB, 2048),
        reserve_mib=bounded(values, "ENGSYS_VM_HOST_RESERVE_MIB", 0, 262144),
        poll_sec=bounded(values, "ENGSYS_VM_POLL_SEC", 5, 300),
        idle_sec=idle * 60,
        lifetime_sec=lifetime * 60,
        free_bytes=bounded(values, "ENGSYS_FREE_BYTES", 1, 10**12),
        sample_sec=bounded(values, "ENGSYS_PRESSURE_SAMPLE_SEC", 1, 60),
        host_id=host_id,
    )


def check_host(settings: Settings, total: int, disk: int) -> None:
    """Require the full VM pool plus its reserves to fit in the host's memory and in the
    filesystem that holds the overlays."""
    needed = (settings.maximum * settings.footprint_mib + settings.reserve_mib) << 20
    if needed > total:
        raise SettingsError(
            "ENGSYS_VM_MAX x (ENGSYS_VM_MEMORY_MIB + ENGSYS_VM_MEMORY_OVERHEAD_MIB) + "
            "ENGSYS_VM_HOST_RESERVE_MIB exceeds memory."
        )
    # Admission counts each VM at its largest overlay, so a pool that cannot fit at that
    # size never starts its last VMs.
    if (settings.maximum * settings.disk_gib << 30) + settings.free_bytes > disk:
        raise SettingsError(
            "ENGSYS_VM_MAX x ENGSYS_VM_DISK_GIB + ENGSYS_FREE_BYTES exceeds the size of the "
            "VM overlays' filesystem."
        )


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"ENGSYS_[A-Z0-9_]+", key) or key in values:
            raise SettingsError("The VM settings file has an invalid line.")
        values[key] = value
    return values


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_rs256(key: Path, data: bytes) -> bytes:
    """Sign with the App's RSA key. The standard library has no RSA, so use openssl."""
    try:
        result = subprocess.run(  # nosec B603
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", str(key)],
            input=data,
            capture_output=True,
            timeout=API_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ApiError(f"The GitHub App key could not sign a token: {error}") from error
    if result.returncode or not result.stdout:
        raise ApiError("The GitHub App key could not sign a token.")
    return result.stdout


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


Opener = Callable[..., Any]


class GitHub:
    """One organization's GitHub API, as the registrar App's installation there."""

    def __init__(
        self,
        settings: Settings,
        organization: str,
        *,
        opener: Opener = urllib.request.urlopen,
        sign: Callable[[Path, bytes], bytes] = sign_rs256,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.organization = organization
        self.opener = opener
        self.sign = sign
        self.clock = clock
        self.token = ""
        self.expires = 0.0
        self.group_id: int | None = None

    def jwt(self) -> str:
        now = int(self.clock())
        header = encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = {"iat": now - 60, "exp": now + 540, "iss": self.settings.app_id}
        body = encode(json.dumps(claims, separators=(",", ":")).encode())
        signed = f"{header}.{body}".encode("ascii")
        return f"{header}.{body}.{encode(self.sign(self.settings.app_key, signed))}"

    def send(self, method: str, path: str, bearer: str, body: object = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310 - fixed HTTPS API origin
            API + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {bearer}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "engsys-vm-controller",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with self.opener(request, timeout=API_TIMEOUT) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            message = f"GitHub returned {error.code} for {method} {path}."
            raise ApiError(message, error.code) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ApiError(f"GitHub could not be reached for {method} {path}: {error}") from error
        try:
            return json.loads(payload) if payload else None
        except ValueError as error:
            raise ApiError(f"GitHub sent invalid JSON for {method} {path}.") from error

    def authorize(self) -> str:
        if self.token and self.clock() < self.expires - 300:
            return self.token
        app = self.jwt()
        organization = urllib.parse.quote(self.organization)
        installation = self.send("GET", f"/orgs/{organization}/installation", app)
        # Ask only for what the controller uses: job status in the enrolled repositories
        # and the organization's self-hosted runners.
        repositories = self.settings.repositories_of(self.organization)
        try:
            granted = self.send(
                "POST",
                f"/app/installations/{int(installation['id'])}/access_tokens",
                app,
                {
                    "repositories": repositories,
                    "permissions": {
                        "actions": "read",
                        "organization_self_hosted_runners": "write",
                    },
                },
            )
        except ApiError as error:
            if error.status != 422:
                raise
            # GitHub refuses the whole token when the installation cannot reach one of the
            # named repositories, so name them and where to grant access.
            raise ApiError(
                f"{error} The App's installation on {self.organization} must have access to "
                f"every repository listed for it in ENGSYS_VM_REPOSITORIES: "
                f"{', '.join(repositories)}.",
                error.status,
            ) from error
        self.token = str(granted["token"])
        self.expires = parse_time(str(granted["expires_at"]))
        return self.token

    def call(self, method: str, path: str, body: object = None) -> Any:
        return self.send(method, path, self.authorize(), body)

    def pages(self, path: str, key: str) -> list[Any]:
        """Read every page of a list, up to MAX_PAGES pages of PAGE items."""
        items: list[Any] = []
        for page in range(1, MAX_PAGES + 1):
            joiner = "&" if "?" in path else "?"
            batch = self.call("GET", f"{path}{joiner}per_page={PAGE}&page={page}")[key]
            items.extend(batch)
            if len(batch) < PAGE:
                break
        return items

    def queued(self) -> dict[int, float | None]:
        """Return queued jobs that request the VM label, by job ID, with their queue time.

        A run can change status between the two scans, so jobs are keyed by ID.
        """
        found: dict[int, float | None] = {}
        for repository in self.settings.repositories_of(self.organization):
            base = f"/repos/{self.organization}/{repository}/actions"
            for status in ("queued", "in_progress"):
                for run in self.pages(f"{base}/runs?status={status}", "workflow_runs"):
                    jobs = self.pages(f"{base}/runs/{int(run['id'])}/jobs?filter=latest", "jobs")
                    for job in jobs:
                        if job["status"] == "queued" and self.settings.label in job["labels"]:
                            created = job.get("created_at")
                            found[int(job["id"])] = parse_time(str(created)) if created else None
        return found

    def runner_group(self) -> int:
        if self.group_id is None:
            path = f"/orgs/{self.organization}/actions/runner-groups"
            for group in self.pages(path, "runner_groups"):
                if group["name"] == self.settings.runner_group:
                    self.group_id = int(group["id"])
                    break
            else:
                raise ApiError(
                    f"Runner group {self.settings.runner_group} does not exist.", status=404
                )
        return self.group_id

    def register(self, name: str) -> tuple[int, str]:
        """Create a single-use runner and return its ID and encoded configuration."""
        created = self.call(
            "POST",
            f"/orgs/{self.organization}/actions/runners/generate-jitconfig",
            {
                "name": name,
                "runner_group_id": self.runner_group(),
                "labels": [self.settings.label],
                "work_folder": "_work",
            },
        )
        return int(created["runner"]["id"]), str(created["encoded_jit_config"])

    def busy(self, runner: int) -> bool | None:
        """Return whether the runner has a job, or None once GitHub has removed it."""
        # Authorize first, so a missing installation is not mistaken for a removed runner.
        token = self.authorize()
        try:
            found = self.send("GET", f"/orgs/{self.organization}/actions/runners/{runner}", token)
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return bool(found["busy"])

    def runners(self) -> dict[int, str]:
        path = f"/orgs/{self.organization}/actions/runners"
        return {
            int(runner["id"]): str(runner["name"])
            for runner in self.pages(path, "runners")
            if str(runner["name"]).startswith(self.settings.prefix)
        }

    def remove(self, runner: int) -> None:
        token = self.authorize()
        try:
            self.send("DELETE", f"/orgs/{self.organization}/actions/runners/{runner}", token)
        except ApiError as error:
            if error.status != 404:
                raise


class Fleet:
    """The GitHub API of every organization the pool serves, one client each.

    A failure in one organization's API does not stop polling the others."""

    def __init__(
        self, settings: Settings, make: Callable[[Settings, str], GitHub] = GitHub
    ) -> None:
        self.settings = settings
        self.clients = {owner.lower(): make(settings, owner) for owner in settings.organizations}

    def client(self, organization: str) -> GitHub:
        try:
            return self.clients[organization.lower()]
        except KeyError:
            raise ApiError(f"The pool does not serve {organization}.") from None

    def ask(self, organization: str, request: Callable[[GitHub], Any]) -> Any:
        """Run one request, reporting a malformed reply as an API error of that organization,
        so it is isolated like any other failure there."""
        client = self.client(organization)
        try:
            return request(client)
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ApiError(f"GitHub sent an unexpected reply in {organization}: {error}") from error

    def queued(self) -> tuple[dict[int, tuple[str, float | None]], list[str]]:
        """Return queued VM jobs by job ID, with their organization and queue time, and the
        organizations whose poll failed."""
        found: dict[int, tuple[str, float | None]] = {}
        failed: list[str] = []
        for client in self.clients.values():
            try:
                jobs = self.ask(client.organization, lambda found: found.queued())
            except ApiError as error:
                failed.append(f"{client.organization}: {error}")
                continue
            found.update({job: (client.organization, moment) for job, moment in jobs.items()})
        return found, failed

    def register(self, organization: str, name: str) -> tuple[int, str]:
        # A malformed reply leaves the outcome unknown: the runner may exist.
        result: tuple[int, str] = self.ask(organization, lambda client: client.register(name))
        return result

    def busy(self, organization: str, runner: int) -> bool | None:
        result: bool | None = self.ask(organization, lambda client: client.busy(runner))
        return result

    def runners(self, organization: str) -> dict[int, str]:
        result: dict[int, str] = self.ask(organization, lambda client: client.runners())
        return result

    def remove(self, organization: str, runner: int) -> None:
        self.ask(organization, lambda client: client.remove(runner))


class Launcher(Protocol):
    """Boots and removes the VM in one slot. Every method is safe to repeat.

    `stop` stops the slot's VM if it runs and deletes the slot's overlay and seed disk.
    """

    def start(
        self,
        slot: int,
        name: str,
        config: str,
        memory_mib: int,
        disk_gib: int,
        image: Path,
        test: str = "",
    ) -> None: ...

    def console_holds(self, slot: int, line: str, since: float) -> bool:
        """Whether the slot's VM printed the line on its console since the given time."""
        ...

    def network_problems(self) -> list[str]: ...

    def active(self, slot: int) -> bool: ...

    def outcome(self, slot: int) -> str:
        """How the slot's VM last ended: "success", or systemd's failure result."""
        ...

    def stop(self, slot: int) -> None: ...

    def resident_bytes(self, slot: int) -> int: ...

    def disk_bytes(self, slot: int) -> int: ...


@dataclass
class Slot:
    """One VM. Its resources and deadlines are fixed when it starts, so a reload cannot
    change them for a running job."""

    runner: int | None
    name: str
    # The organization that registered the runner.
    organization: str
    started: float
    memory_mib: int
    disk_gib: int
    idle_sec: int
    lifetime_sec: int
    assigned: bool = False
    removed_at: float | None = None
    stopped: bool = False
    # For a test boot, the request's token and the image's SHA-256. It has no runner.
    test: str = ""
    digest: str = ""

    @property
    def waiting(self) -> bool:
        """The VM can still take a queued job."""
        return not (self.test or self.assigned or self.stopped or self.removed_at is not None)


def write_atomic(path: Path, content: str, mode: int = 0o600) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=".engsys-", dir=path.parent, delete=False
    ) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fchmod(temporary.fileno(), mode)
            os.fsync(temporary.fileno())
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def load_orphans(path: Path) -> dict[int, str]:
    """Read the registrations whose deletion GitHub refused, by runner ID and organization."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    saved = data.get("orphans", {}) if isinstance(data, dict) else None
    if not isinstance(saved, dict):
        raise ValueError("The VM state file has an invalid orphan list.")
    # Skip a bad entry rather than lose the others.
    return {
        int(key): value
        for key, value in saved.items()
        if re.fullmatch(r"[1-9][0-9]{0,18}", key)
        and isinstance(value, str)
        and OWNER.fullmatch(value)
    }


def load_state(path: Path, legacy_owner: str | None = None) -> dict[int, Slot]:
    """Read the slots the controller started. Each record is written before its VM boots.

    A record without an organization gets legacy_owner, the only organization the
    controller that wrote it could serve."""
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(saved, dict) or not isinstance(saved.get("slots"), dict):
        raise ValueError("The VM state file has no slot table.")

    def moment(value: object) -> bool:
        try:
            return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]
        except OverflowError:
            return False

    def count(value: object) -> bool:
        return type(value) is int and value > 0  # type: ignore[operator,unused-ignore]

    slots = {}
    for index, record in saved["slots"].items():
        if isinstance(record, dict) and "organization" not in record:
            if not legacy_owner:
                # Discarding the records would stop VMs whose jobs are running.
                raise SettingsError(
                    "The VM state predates several organizations: set ENGSYS_VM_ORGANIZATION "
                    "to the organization that served those VMs."
                )
            record = record | {"organization": legacy_owner}
        if isinstance(record, dict):
            # Only a test boot's record holds these.
            record = {"test": "", "digest": ""} | record
        if not isinstance(record, dict) or set(record) != {item.name for item in fields(Slot)}:
            raise ValueError("The VM state file has an invalid slot.")
        slot = Slot(**record)
        if (
            not (slot.runner is None or count(slot.runner))
            or not isinstance(slot.name, str)
            or not slot.name.startswith(RUNNER_PREFIX)
            or not isinstance(slot.organization, str)
            or not OWNER.fullmatch(slot.organization)
            or not moment(slot.started)
            or not all(
                count(value)
                for value in (slot.memory_mib, slot.disk_gib, slot.idle_sec, slot.lifetime_sec)
            )
            or type(slot.assigned) is not bool
            or not isinstance(slot.test, str)
            or not isinstance(slot.digest, str)
            or type(slot.stopped) is not bool
            or not (slot.removed_at is None or moment(slot.removed_at))
            or not re.fullmatch(r"[0-9]{1,2}", index)
            or not int(index) < MAX_SLOTS
        ):
            raise ValueError("The VM state file has an invalid slot.")
        slots[int(index)] = slot
    return slots


@dataclass(frozen=True)
class TestRequest:
    image: Path
    sha256: str
    token: str
    asked: float


def read_request(path: Path) -> TestRequest | None:
    """Return the installer's test request, or None without a usable one."""
    try:
        asked = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
        image, sha256, token = Path(data["image"]), data["sha256"], data["token"]
        if not DIGEST.fullmatch(sha256) or not TOKEN.fullmatch(token):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not image.is_absolute() or ".." in image.parts:
        return None
    return TestRequest(image, sha256, token, asked)


def answered(path: Path) -> str:
    """The token of the last test result, or nothing."""
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def read_limit(path: Path, now: float, stale_after: float) -> int | None:
    """Return the governor's current VM limit, or None when it is missing or stale."""
    try:
        published = json.loads(path.read_text(encoding="utf-8"))
        generated = float(published["generated"])
        limit = published["limits"][POOL]
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    if type(limit) is not int or limit < 0 or not 0 <= now - generated <= stale_after:
        return None
    return limit


def meminfo(field_name: str, proc: Path = PROC) -> int:
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        name, _, value = line.partition(":")
        if name == field_name:
            return int(value.split()[0]) * 1024
    raise ValueError(f"{field_name} is missing.")


def available_bytes(proc: Path = PROC) -> int:
    return meminfo("MemAvailable", proc)


def image_matches(path: Path, expected: str) -> bool:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as image:
            while chunk := image.read(1 << 20):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == expected


METRICS = {
    "engsys_vm_generated_timestamp_seconds": ("gauge", "Unix time of the last controller pass."),
    "engsys_vm_running": ("gauge", "VMs that are booting or running."),
    "engsys_vm_busy": ("gauge", "VMs running a job."),
    "engsys_vm_draining": ("gauge", "1 while the controller drains for a restart."),
    "engsys_vm_demand": ("gauge", "Queued jobs that request the VM label."),
    "engsys_vm_oldest_demand_timestamp_seconds": (
        "gauge",
        "Queue time of the oldest queued VM job.",
    ),
    "engsys_vm_starts_total": ("counter", "VM starts by outcome."),
    "engsys_vm_deferrals_total": ("counter", "VM starts deferred by reason."),
    "engsys_vm_teardowns_total": ("counter", "VM teardowns by reason."),
    "engsys_vm_deaths_total": ("counter", "VMs that ended abnormally, by systemd result."),
    "engsys_vm_poll_errors_total": ("counter", "Failed GitHub polls."),
    "engsys_vm_image_age_seconds": ("gauge", "Age of the base image in use."),
}


@dataclass
class Counters:
    starts: dict[str, int] = field(default_factory=dict)
    deferrals: dict[str, int] = field(default_factory=dict)
    teardowns: dict[str, int] = field(default_factory=dict)
    deaths: dict[str, int] = field(default_factory=dict)
    poll_errors: int = 0

    @staticmethod
    def bump(table: dict[str, int], key: str) -> None:
        table[key] = table.get(key, 0) + 1


class Controller:
    def __init__(
        self,
        settings: Settings,
        github: Fleet,
        launcher: Launcher,
        *,
        state: Path = STATE,
        limits: Path = LIMITS,
        drain: Path = DRAIN,
        request: Path = TEST,
        clock: Callable[[], float] = time.time,
        memory: Callable[[], int] = available_bytes,
        free_disk: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
        image_check: Callable[[Path, str], bool] = image_matches,
        log: Callable[[str], None] = lambda message: print(message, file=sys.stderr),
    ) -> None:
        self.settings = settings
        self.github = github
        self.launcher = launcher
        self.state = state
        self.limits = limits
        self.drain = drain
        self.request = request
        self.answer = request.with_name(request.name + ".result")
        self.clock = clock
        self.memory = memory
        self.free_disk = free_disk
        self.image_check = image_check
        self.log = log
        loaded = False
        try:
            self.slots = load_state(state, settings.legacy_owner)
            loaded = bool(self.slots)
        except SettingsError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as error:
            # Reconciliation then stops every VM and removes every registration.
            log(f"Ignored an unusable VM state file: {error}")
            self.slots = {}
        try:
            self.orphans = load_orphans(state)
        except (OSError, ValueError) as error:
            log(f"Ignored an unusable orphan list: {error}")
            self.orphans = {}
        served = {organization.lower() for organization in settings.organizations}
        for runner, owner in sorted(self.orphans.items()):
            if owner.lower() not in served:
                log(
                    f"Runner {runner} of {owner} remains registered, and the pool no longer "
                    f"serves {owner}: remove it in GitHub."
                )
        self.counters = Counters()
        self.demand = 0
        self.oldest: float | None = None
        self.passes = 0
        # Nothing starts until every slot without a record is known to be stopped.
        self.swept = False
        self.drift: list[str] = []
        self.stopping = False
        # Draining starts no VM, so running and waiting VMs finish before a restart. Idle VMs
        # are not cut short: GitHub could assign one a job just as it is torn down.
        self.draining = False
        self.drain_token = ""
        # Runners whose abnormal end is already reported, so a retried teardown counts it once.
        self.reported: set[str] = set()
        # When each organization whose registration failed may register again. Meanwhile
        # the other organizations' jobs still start.
        self.paused: dict[str, float] = {}
        # Test VMs that an earlier controller started. Their tests fail.
        self.interrupted = {slot.name for slot in self.slots.values() if slot.test}
        # How each ended test VM did, by name, until its result is written.
        self.verdicts: dict[str, str] = {}
        if loaded:
            # Record the owner given to records from before slots named theirs, so a later
            # change of the default organization cannot reassign them.
            self.save()

    def save(self) -> None:
        records = {str(index): asdict(slot) for index, slot in sorted(self.slots.items())}
        for record in records.values():
            # Keep a job's record as an earlier controller reads it.
            if not record["test"]:
                del record["test"], record["digest"]
        orphans = {str(runner): owner for runner, owner in sorted(self.orphans.items())}
        write_atomic(self.state, json.dumps({"slots": records, "orphans": orphans}, sort_keys=True))

    def drain_requested(self) -> bool:
        """Read the installer's drain request, and log when it begins or ends."""
        try:
            info = self.drain.stat()
            token = self.drain.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            info, token = None, ""
        requested = info is not None
        # The installer waits for the longest lifetime a running VM started with.
        lifetime = max(
            [self.settings.lifetime_sec, *(slot.lifetime_sec for slot in self.slots.values())]
        )
        if info is not None and self.clock() - info.st_mtime > lifetime + DRAIN_STALE_SEC:
            # The installer that asked gave up long ago, so its request must not idle the pool.
            # Withdraw the confirmation before any start, so it cannot authorize a restart.
            with suppress(OSError):
                self.drain.with_name(self.drain.name + ".ack").unlink(missing_ok=True)
            if self.drain_token != "stale":
                self.log(f"Ignored a stale drain request; remove {self.drain}.")
            requested, token = False, "stale"
        self.drain_token = token
        if requested != self.draining:
            self.draining = requested
            self.log(
                "Draining: no new VMs; running and waiting VMs finish."
                if requested
                else "Drain ended: starting VMs again."
            )
        return requested

    def halt(self, index: int) -> None:
        """Stop the slot's VM and delete its disks, and record that it is stopped."""
        slot = self.slots[index]
        if not slot.stopped:
            self.launcher.stop(index)
            slot.stopped = True
            self.save()

    def teardown(self, index: int, reason: str) -> None:
        """Stop the VM and delete its disks, retrying on failure, then remove its registration.

        Once the VM is gone the slot is free, even if GitHub keeps the registration: GitHub
        refuses to remove a runner while it still counts a job on it, which can last minutes
        after the VM died. Reconciliation removes the registration later as a stray.
        """
        slot = self.slots[index]
        try:
            self.halt(index)
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"Teardown of slot {index} ({reason}) will be retried: {error}")
            return
        if slot.runner is not None:
            try:
                self.github.remove(slot.organization, slot.runner)
            except ApiError as error:
                # Keep the ID, so the removal is retried even after a host ID change.
                self.orphans[slot.runner] = slot.organization
                self.log(
                    f"Slot {index} is free; reconciliation removes runner {slot.name} "
                    f"once GitHub allows it: {error}"
                )
        if slot.test:
            problem = self.verdicts.pop(slot.name, f"The test VM was torn down: {reason}.")
            if reason != "withdrawn":
                self.conclude(slot.test, slot.digest, "fail" if problem else "pass", problem)
        del self.slots[index]
        self.reported.discard(slot.name)
        self.save()
        if not slot.test:
            Counters.bump(self.counters.teardowns, reason)
        self.log(f"Slot {index} torn down: {reason}.")

    def observe(self, now: float) -> None:
        changed = False
        for index, slot in sorted(self.slots.items()):
            if slot.runner is None and not slot.stopped and not slot.test:
                # Reconciliation decides whether a pending registration exists.
                continue
            known = False
            busy: bool | None = False
            if slot.runner is not None and not slot.stopped:
                try:
                    busy = self.github.busy(slot.organization, slot.runner)
                    known = True
                except ApiError as error:
                    # Without GitHub's view, enforce only the exit and the lifetime cap: an
                    # unknown status must not make a VM with a job look idle.
                    self.log(f"Runner status for slot {index} is unavailable: {error}")
            if busy and not slot.assigned:
                slot.assigned = changed = True
            if known and busy is None and slot.removed_at is None:
                slot.removed_at, changed = now, True
            age = now - slot.started
            reason = None
            try:
                active = slot.stopped or self.launcher.active(index)
            except (OSError, subprocess.SubprocessError) as error:
                # Check the other slots; this one is checked again next pass, but the
                # lifetime cap still applies.
                self.log(f"VM status for slot {index} is unavailable: {error}")
                if age >= slot.lifetime_sec:
                    self.teardown(index, "lifetime")
                continue
            if slot.stopped:
                reason = "retry"
            elif slot.name in self.interrupted:
                reason = "restart"
            elif not active:
                reason = "exited"
                if slot.test:
                    # Before the teardown, which forgets how the unit ended. Judge once: a
                    # retried teardown must not turn a failure into a pass.
                    if slot.name not in self.verdicts:
                        self.verdicts[slot.name] = self.judge(index)
                else:
                    self.inspect(index)
            elif age >= slot.lifetime_sec:
                reason = "lifetime"
            elif known and not slot.assigned and age >= slot.idle_sec:
                reason = "idle"
            elif slot.removed_at is not None and now - slot.removed_at >= FINISH_GRACE_SEC:
                reason = "finished"
            if reason:
                self.teardown(index, reason)
        if changed:
            self.save()

    def inspect(self, index: int) -> None:
        """Report a VM that ended abnormally, for example killed for exceeding its memory."""
        name = self.slots[index].name
        if name in self.reported:
            return
        try:
            result = self.launcher.outcome(index)
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"How slot {index} ended is unknown: {error}")
            return
        self.reported.add(name)
        if result != "success":
            Counters.bump(self.counters.deaths, result)
            during = " during a job" if self.slots[index].assigned else ""
            self.log(f"The VM in slot {index} died{during}: {result}.")

    def judge(self, index: int) -> str:
        """Why the ended test VM failed, or nothing when it passed."""
        slot = self.slots[index]
        try:
            result = self.launcher.outcome(index)
            if result != "success":
                return f"The test VM ended with {result}."
            line = f"{TEST_PASSED} {slot.test}"
            if not self.launcher.console_holds(index, line, slot.started):
                return "The test VM's console does not hold the line of a passed test."
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return f"How the test VM ended is unknown: {error}"
        return ""

    def conclude(self, token: str, digest: str, result: str, reason: str) -> None:
        """Write a test's result for the installer."""
        content = {"token": token, "sha256": digest, "result": result, "reason": reason}
        try:
            write_atomic(self.answer, json.dumps(content, sort_keys=True))
        except OSError as error:
            self.log(f"The test result was not written: {error}")
        self.log(f"Test boot: {result}. {reason}".rstrip())

    def test(self) -> None:
        """Boot the image the installer asks to test, in the next free slot."""
        request = read_request(self.request)
        token = request.token if request else ""
        for index, slot in sorted(self.slots.items()):
            if slot.test and slot.test != token:
                self.teardown(index, "withdrawn")
        if (
            request is None
            or self.stopping
            or answered(self.answer) == token
            or any(slot.test == token for slot in self.slots.values())
        ):
            return

        def end(result: str, reason: str) -> None:
            self.conclude(token, request.sha256, result, reason)

        def wait(reason: str) -> None:
            if reason == "draining" or self.clock() - request.asked > TEST_SEC:
                end("not run", f"No test VM could start: {reason}.")

        # A reload keeps the old image when the folder changes, so a pass there proves nothing.
        if request.image.parent != self.settings.image.parent:
            return end("fail", "The image is outside the current image's folder.")
        free = set(range(self.settings.maximum)) - set(self.slots)
        reason = self.admit(self.clock()) if free else "limit"
        if reason:
            return wait(reason)
        image = request.image.resolve()
        if not self.image_check(image, request.sha256):
            return end("fail", "The image does not match its SHA-256.")
        # Check admission again after the slow image check.
        now = self.clock()
        reason = self.admit(now)
        if reason:
            return wait(reason)
        index = min(free)
        name = f"{self.settings.prefix}{index}-{secrets.token_hex(4)}"
        self.slots[index] = Slot(
            runner=None,
            name=name,
            organization=self.settings.organizations[0],
            started=now,
            memory_mib=self.settings.memory_mib,
            disk_gib=self.settings.disk_gib,
            idle_sec=TEST_SEC,
            lifetime_sec=TEST_SEC,
            test=token,
            digest=request.sha256,
        )
        self.save()
        record = self.slots[index]
        try:
            self.launcher.start(
                index, name, TEST_CONFIG, record.memory_mib, record.disk_gib, image, token
            )
        except (OSError, subprocess.SubprocessError) as error:
            self.verdicts[name] = f"The test VM failed to boot: {error}"
            self.teardown(index, "boot")
            return None
        self.log(f"Slot {index} started a test boot.")
        return None

    def admit(self, now: float, exclude: int | None = None) -> str | None:
        """Return why another VM cannot start now, or None when it can."""
        if not self.swept:
            return "reconcile"
        # Read the request again: a drain can begin during a slow image check or registration.
        if self.drain_requested():
            return "draining"
        if self.drift:
            return "network"
        limit = read_limit(self.limits, now, 3 * self.settings.sample_sec)
        if limit is None:
            return "signal"
        live = {
            index: slot
            for index, slot in self.slots.items()
            if not slot.stopped and index != exclude
        }
        if len(live) >= min(limit, self.settings.maximum):
            return "limit"
        overhead = self.settings.overhead_mib
        size = self.settings.footprint_mib << 20
        growth = sum(
            max(0, ((slot.memory_mib + overhead) << 20) - self.launcher.resident_bytes(index))
            for index, slot in live.items()
        )
        if self.memory() < size + growth + (self.settings.reserve_mib << 20):
            return "memory"
        disk = self.settings.disk_gib << 30
        growth = sum(
            max(0, (slot.disk_gib << 30) - self.launcher.disk_bytes(index))
            for index, slot in live.items()
        )
        folder = overlay_folder(self.settings.image)
        if self.free_disk(folder) < disk + growth + self.settings.free_bytes:
            return "disk"
        return None

    def start(self, organization: str) -> bool:
        """Start one VM for the organization if admission still allows it. Return whether to
        try another. A failed registration skips only this organization for the pass."""
        free = set(range(self.settings.maximum)) - set(self.slots)
        if not free:
            Counters.bump(self.counters.deferrals, "limit")
            return False
        index = min(free)
        # Resolve the image once: the checksum and the boot must cover the same file, even if
        # an operator retargets a link while the runner registers.
        image = self.settings.image.resolve()
        if not self.image_check(image, self.settings.image_sha256):
            Counters.bump(self.counters.starts, "image")
            self.log("The VM base image does not match ENGSYS_VM_IMAGE_SHA256.")
            return False
        # Check admission after the slow image check, against a fresh limit.
        now = self.clock()
        reason = self.admit(now)
        if reason:
            Counters.bump(self.counters.deferrals, reason)
            return False
        name = f"{self.settings.prefix}{index}-{secrets.token_hex(4)}"
        # Record the name before registering, so reconciliation can recognize the runner
        # if the controller stops before it learns the runner's ID.
        self.slots[index] = Slot(
            runner=None,
            name=name,
            organization=organization,
            started=now,
            memory_mib=self.settings.memory_mib,
            disk_gib=self.settings.disk_gib,
            idle_sec=self.settings.idle_sec,
            lifetime_sec=self.settings.lifetime_sec,
        )
        self.save()
        try:
            runner, config = self.github.register(organization, name)
        except ApiError as error:
            Counters.bump(self.counters.starts, "register")
            self.paused[organization.lower()] = self.clock() + REGISTER_BACKOFF_SEC
            if error.status is None or error.status >= 500:
                # GitHub may have created the runner. Keep the record so reconciliation
                # can find and remove it.
                self.log(f"Runner registration outcome in {organization} is unknown: {error}")
            else:
                del self.slots[index]
                self.save()
                self.log(f"Runner registration failed: {error}")
            return True
        self.paused.pop(organization.lower(), None)
        self.slots[index].runner = runner
        self.save()
        # Registration can be slow: check the stop request and a fresh limit before booting.
        reason = self.admit(self.clock(), exclude=index)
        if self.stopping:
            reason = "stopping"
        if reason:
            Counters.bump(self.counters.deferrals, reason)
            self.teardown(index, "cancelled")
            return False
        try:
            record = self.slots[index]
            self.launcher.start(index, name, config, record.memory_mib, record.disk_gib, image)
        except (OSError, subprocess.SubprocessError) as error:
            Counters.bump(self.counters.starts, "boot")
            self.log(f"Slot {index} failed to boot: {error}")
            self.teardown(index, "boot")
            return False
        # The lifetime cap counts from boot.
        self.slots[index].started = self.clock()
        self.save()
        Counters.bump(self.counters.starts, "started")
        self.log(f"Slot {index} started {name}.")
        return True

    def sweep(self) -> None:
        """Stop VMs and delete disks in every slot that has no record."""
        failed = False
        for index in range(MAX_SLOTS):
            if index in self.slots:
                continue
            try:
                self.launcher.stop(index)
            except (OSError, subprocess.SubprocessError) as error:
                failed = True
                self.log(f"Slot {index} cleanup failed; starts wait for it: {error}")
        self.swept = not failed

    def reconcile(self) -> None:
        """Adopt or remove this host's registrations that no slot knows by ID.

        A registration without a record is removed only after the sweep has stopped every
        unrecorded VM, so no running VM loses its registration.
        """
        self.retry_orphans()
        pending = {
            (slot.organization.lower(), slot.name): index
            for index, slot in self.slots.items()
            if slot.runner is None and not slot.test
        }
        tracked = {(slot.organization.lower(), slot.name) for slot in self.slots.values()}
        # Registered names by organization, for the organizations whose listing succeeded.
        listed: dict[str, set[str]] = {}
        changed = False
        failed = []
        for organization in self.settings.organizations:
            try:
                remote = self.github.runners(organization)
            except ApiError as error:
                failed.append(f"{organization}: {error}")
                continue
            key = organization.lower()
            listed[key] = set(remote.values())
            for runner, name in remote.items():
                if (key, name) in pending:
                    self.slots[pending[key, name]].runner, changed = runner, True
                elif (
                    (key, name) not in tracked
                    and self.swept
                    and not same(self.orphans.get(runner, ""), organization)
                ):
                    try:
                        self.github.remove(organization, runner)
                    except ApiError as error:
                        self.log(f"Stray runner registration {name} remains: {error}")
                    else:
                        self.log(f"Removed stray runner registration {name}.")
        if changed:
            self.save()
        served = {organization.lower() for organization in self.settings.organizations}
        for (key, name), index in pending.items():
            # A record of an organization the pool no longer serves cannot be confirmed.
            if key not in served or (key in listed and name not in listed[key]):
                self.teardown(index, "unregistered")
        if failed:
            # The other organizations are reconciled; the next pass retries these.
            raise ApiError("; ".join(failed))

    def retry_orphans(self) -> None:
        """Retry removing registrations GitHub refused, by ID, apart from the runner listing.

        A registration of another organization waits until the pool serves it again."""
        live = {(slot.organization.lower(), slot.runner) for slot in self.slots.values()}
        served = {organization.lower() for organization in self.settings.organizations}
        for runner, owner in sorted(self.orphans.items()):
            if owner.lower() not in served or (owner.lower(), runner) in live:
                continue
            try:
                self.github.remove(owner, runner)
            except ApiError as error:
                self.log(f"Runner {runner} remains registered: {error}")
                continue
            del self.orphans[runner]
            self.save()

    def probe(self) -> list[str]:
        try:
            return self.launcher.network_problems()
        except (OSError, subprocess.SubprocessError) as error:
            return [f"The VM network could not be checked: {error}"]

    def guard(self) -> None:
        """Stop every VM when the network isolating them has drifted, for example when a
        host firewall reload removed the VM tables. Starts wait until it is restored."""
        # Check twice, so one transient failure does not cancel every job.
        drift = self.probe() and self.probe()
        if drift != self.drift:
            self.log("VM network: " + (" ".join(drift) if drift else "restored."))
        self.drift = drift
        if drift:
            # Stop every VM before any API call, so a slow GitHub cannot keep one running.
            for index in sorted(self.slots):
                try:
                    self.halt(index)
                except (OSError, subprocess.SubprocessError) as error:
                    self.log(f"Slot {index} did not stop: {error}")
            for index in sorted(self.slots):
                if self.slots[index].stopped:
                    self.teardown(index, "network")

    def tick(self, now: float) -> None:
        self.passes += 1
        self.drain_requested()
        periodic = self.passes % RECONCILE_EVERY == 1
        if periodic or not self.swept:
            self.sweep()
        self.guard()
        if periodic or any(slot.runner is None and not slot.test for slot in self.slots.values()):
            try:
                self.reconcile()
            except ApiError as error:
                # Teardown and admission still run; the next reconciliation retries.
                self.log(f"Reconciliation failed: {error}")
        self.observe(now)
        # A test goes before queued jobs, or a busy pool could put it off for too long.
        self.test()
        queued, failed = self.github.queued()
        for problem in failed:
            self.counters.poll_errors += 1
            self.log(f"Polling failed for {problem}")
        times = [moment for _, moment in queued.values() if moment is not None]
        self.oldest = min(times) if times else None
        self.demand = len(queued)
        unserved = self.unserved(queued)
        if unserved and self.draining:
            Counters.bump(self.counters.deferrals, "draining")
            return
        for organization in unserved:
            if self.paused.get(organization.lower(), -math.inf) > self.clock():
                continue
            if self.stopping or not self.start(organization):
                break

    def unserved(self, queued: dict[int, tuple[str, float | None]]) -> list[str]:
        """Return the organization of each queued job no waiting VM covers, oldest job first.

        A waiting VM of an organization can take any of its queued jobs, so each one covers
        that organization's oldest uncovered job."""

        def age(moment: float | None) -> float:
            return math.inf if moment is None else moment

        waiting: dict[str, int] = {}
        for slot in self.slots.values():
            if slot.waiting:
                key = slot.organization.lower()
                waiting[key] = waiting.get(key, 0) + 1
        jobs: dict[str, list[tuple[float, str]]] = {}
        for organization, moment in queued.values():
            jobs.setdefault(organization.lower(), []).append((age(moment), organization))
        uncovered = [
            job for key, found in jobs.items() for job in sorted(found)[waiting.get(key, 0) :]
        ]
        return [organization for _, organization in sorted(uncovered)]

    def shutdown(self) -> None:
        """Tear down every VM when the operator stops the pool: local VMs first, so a
        stop timeout cannot leave a VM running while registrations are removed."""
        self.sweep()
        if any(slot.runner is None and not slot.test for slot in self.slots.values()):
            # Find registrations whose creation was not confirmed, so they are removed too.
            try:
                self.reconcile()
            except ApiError as error:
                self.log(f"Reconciliation failed: {error}")
        for index in sorted(self.slots):
            try:
                self.halt(index)
            except (OSError, subprocess.SubprocessError) as error:
                self.log(f"Slot {index} did not stop: {error}")
        for index in sorted(self.slots):
            self.teardown(index, "stopped")

    def metrics(self, now: float) -> str:
        lines = []
        samples: dict[str, list[tuple[str, float]]] = {
            "engsys_vm_generated_timestamp_seconds": [("", now)],
            "engsys_vm_running": [("", sum(1 for slot in self.slots.values() if not slot.stopped))],
            "engsys_vm_busy": [
                ("", sum(1 for slot in self.slots.values() if slot.assigned and not slot.stopped))
            ],
            "engsys_vm_draining": [("", int(self.draining))],
            "engsys_vm_demand": [("", self.demand)],
            "engsys_vm_oldest_demand_timestamp_seconds": (
                [("", self.oldest)] if self.oldest is not None else []
            ),
            "engsys_vm_starts_total": [
                (f'{{outcome="{key}"}}', value)
                for key, value in sorted(self.counters.starts.items())
            ],
            "engsys_vm_deferrals_total": [
                (f'{{reason="{key}"}}', value)
                for key, value in sorted(self.counters.deferrals.items())
            ],
            "engsys_vm_teardowns_total": [
                (f'{{reason="{key}"}}', value)
                for key, value in sorted(self.counters.teardowns.items())
            ],
            "engsys_vm_deaths_total": [
                (f'{{result="{key}"}}', value)
                for key, value in sorted(self.counters.deaths.items())
            ],
            "engsys_vm_poll_errors_total": [("", self.counters.poll_errors)],
        }
        try:
            samples["engsys_vm_image_age_seconds"] = [
                ("", max(0.0, now - self.settings.image.stat().st_mtime))
            ]
        except OSError:
            samples["engsys_vm_image_age_seconds"] = []
        for name, (kind, text) in METRICS.items():
            lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
            lines += [f"{name}{labels} {value:.15g}" for labels, value in samples[name]]
        return "\n".join(lines) + "\n"


def overlay_folder(image: Path) -> Path:
    """The folder whose filesystem holds the VMs' overlays: the launcher's slots folder once
    it exists, which may be a mount of its own, and before that the image's folder, where the
    launcher creates it."""
    slots = image.parent / "slots"
    return slots if slots.is_dir() else image.parent


def disk_size(path: Path) -> int:
    return shutil.disk_usage(path).total


def load_settings(
    path: Path, total: Callable[[], int], disk: Callable[[Path], int] = disk_size
) -> Settings:
    settings = parse(read_env(path))
    check_host(settings, total(), disk(overlay_folder(settings.image)))
    return settings


def reload_settings(
    controller: Controller,
    path: Path,
    total: Callable[[], int],
    client: Callable[[Settings], Fleet],
    disk: Callable[[Path], int] = disk_size,
) -> None:
    """Apply changed settings to new starts. Running VMs keep the values they started with."""
    try:
        fresh = load_settings(path, total, disk)
    except (OSError, ValueError) as error:
        controller.log(f"Kept the previous settings: {error}")
        return
    current = controller.settings
    served = {organization.lower() for organization in fresh.organizations}
    owners = [slot.organization for slot in controller.slots.values()]
    # A registration whose removal GitHub refused is retried only in a served organization.
    owners += list(controller.orphans.values())
    dropped = any(owner.lower() not in served for owner in owners)
    if (controller.slots and fresh.host_id != current.host_id) or dropped:
        controller.log(
            "Kept the previous settings: drain the VMs before changing the host ID, and "
            "before dropping an organization, wait until its runners are removed."
        )
        return
    if fresh.overhead_mib != current.overhead_mib:
        # The launcher caps memory with the overhead it started with; admission must match.
        controller.log("Kept the memory overhead: it changes only on a restart.")
        fresh = replace(fresh, overhead_mib=current.overhead_mib)
    if fresh.image.parent != current.image.parent:
        # The launcher keeps the slots folder beside the image it started with, and admission
        # must measure the same filesystem.
        controller.log("Kept the image: a new image folder takes effect only on a restart.")
        fresh = replace(fresh, image=current.image, image_sha256=current.image_sha256)
    if fresh != current:
        controller.github = client(fresh)
    controller.settings = fresh


def acknowledge(controller: Controller, path: Path) -> None:
    """Confirm a drain request by its token once a whole pass has honored it."""
    try:
        if controller.draining and controller.drain_token:
            write_atomic(path, controller.drain_token, 0o644)
        else:
            path.unlink(missing_ok=True)
    except OSError as error:
        controller.log(f"The drain was not confirmed: {error}")


def run(
    settings_path: Path,
    output: Path,
    launcher: Launcher,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    passes: int | None = None,
    client: Callable[[Settings], Fleet] = Fleet,
    total: Callable[[], int] = lambda: meminfo("MemTotal"),
    disk: Callable[[Path], int] = disk_size,
) -> None:
    settings = load_settings(settings_path, total, disk)
    controller = Controller(
        settings,
        client(settings),
        launcher,
        state=STATE,
        limits=LIMITS,
        drain=DRAIN,
        request=TEST,
        clock=clock,
    )
    reload = sleeping = False

    def request_reload(*_: object) -> None:
        nonlocal reload
        reload = True

    def request_stop(*_: object) -> None:
        nonlocal sleeping
        controller.stopping = True
        if sleeping:
            # Clear the flag first, so a second request cannot interrupt the shutdown.
            sleeping = False
            raise Stopping

    signal.signal(signal.SIGHUP, request_reload)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        while not controller.stopping and (passes is None or passes > 0):
            if reload:
                reload = False
                reload_settings(controller, settings_path, total, client, disk)
            now = clock()
            try:
                controller.tick(now)
            except (
                ApiError,
                OSError,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                ValueError,
            ) as error:
                controller.counters.poll_errors += 1
                controller.log(f"Controller pass failed: {error}")
            try:
                write_atomic(output, controller.metrics(now), 0o644)
            except OSError as error:
                controller.log(f"Metrics were not written: {error}")
            acknowledge(controller, DRAIN_ACK)
            if passes is not None:
                passes -= 1
            # Mark the wait before checking the flag, so a stop request in between
            # interrupts the wait instead of being missed until it ends.
            sleeping = True
            if controller.stopping:
                break
            sleep(controller.settings.poll_sec)
            sleeping = False
    except Stopping:
        pass
    finally:
        sleeping = False
    if controller.stopping:
        controller.shutdown()


def default_launcher(values: dict[str, str]) -> Launcher:
    from install import vm_launcher

    return vm_launcher.build(values)


def main(
    argv: list[str] | None = None,
    launcher: Launcher | None = None,
    build: Callable[[dict[str, str]], Launcher] = default_launcher,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if launcher is None:
            values = read_env(arguments.settings)
            if values.get("ENGSYS_VM_ENABLED") != "true":
                print("VM runners are not enabled: set ENGSYS_VM_ENABLED=true.", file=sys.stderr)
                return 2
            # Launcher settings take effect when the controller starts, not on reload.
            launcher = build(values)
        run(arguments.settings, arguments.output, launcher)
    except (OSError, SettingsError, ValueError) as error:
        print(f"VM controller stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
