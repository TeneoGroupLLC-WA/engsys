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
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol

SETTINGS = Path("/etc/engsys/vm/settings.env")
STATE = Path("/var/lib/engsys-vm/state.json")
LIMITS = Path("/run/engsys-pressure/limits.json")
PROC = Path("/proc")
API = "https://api.github.com"
POOL = "vm"
RUNNER_PREFIX = "engsys-vm-"
API_TIMEOUT = 20
# The guest powers off when its runner exits; give it this long after GitHub removes the
# registration before the controller stops the VM itself.
FINISH_GRACE_SEC = 120
RECONCILE_EVERY = 20
MAX_SLOTS = 16
OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
REPOSITORY = re.compile(r"[A-Za-z0-9._-]{1,100}")
LABEL = re.compile(r"engsys-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")
NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,12})")
DEFAULTS = {
    "ENGSYS_VM_MAX": "2",
    "ENGSYS_VM_MEMORY_MIB": "8192",
    "ENGSYS_VM_DISK_GIB": "40",
    "ENGSYS_VM_HOST_RESERVE_MIB": "6144",
    "ENGSYS_VM_POLL_SEC": "15",
    "ENGSYS_VM_IDLE_MIN": "10",
    "ENGSYS_VM_MAX_LIFETIME_MIN": "360",
    "ENGSYS_FREE_BYTES": "8589934592",
    "ENGSYS_PRESSURE_SAMPLE_SEC": "5",
}
REQUIRED = (
    "ENGSYS_VM_ORGANIZATION",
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
)


class SettingsError(ValueError):
    """The controller settings are invalid."""


class ApiError(RuntimeError):
    """A GitHub API request failed."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Settings:
    organization: str
    repositories: tuple[str, ...]
    label: str
    runner_group: str
    image: Path
    image_sha256: str
    app_id: str
    app_key: Path
    maximum: int
    memory_mib: int
    disk_gib: int
    reserve_mib: int
    poll_sec: int
    idle_sec: int
    lifetime_sec: int
    free_bytes: int
    sample_sec: int


def bounded(values: dict[str, str], key: str, low: int, high: int) -> int:
    value = values.get(key, DEFAULTS[key])
    if not NUMBER.fullmatch(value) or not low <= int(value) <= high:
        raise SettingsError(f"Set {key} to a whole number from {low} to {high}.")
    return int(value)


def parse(values: dict[str, str]) -> Settings:
    known = set(DEFAULTS) | set(REQUIRED) | set(LAUNCHER_KEYS)
    for key in values:
        if key.startswith("ENGSYS_VM_") and key not in known:
            raise SettingsError(f"Unknown VM setting {key}.")
    for key in REQUIRED:
        if not values.get(key):
            raise SettingsError(f"Set {key}.")
    organization = values["ENGSYS_VM_ORGANIZATION"]
    if not OWNER.fullmatch(organization):
        raise SettingsError("Set ENGSYS_VM_ORGANIZATION to a GitHub organization name.")
    repositories: list[str] = []
    for entry in values["ENGSYS_VM_REPOSITORIES"].split(","):
        owner, _, name = entry.strip().rpartition("/")
        if owner and owner.lower() != organization.lower():
            raise SettingsError(f"Repository {entry.strip()} is outside ENGSYS_VM_ORGANIZATION.")
        if not REPOSITORY.fullmatch(name) or name in (".", ".."):
            raise SettingsError("Set ENGSYS_VM_REPOSITORIES to repository names, comma-separated.")
        if name.lower() not in (known_name.lower() for known_name in repositories):
            repositories.append(name)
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
        paths[key] = path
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
        disk_gib=bounded(values, "ENGSYS_VM_DISK_GIB", 8, 2048),
        reserve_mib=bounded(values, "ENGSYS_VM_HOST_RESERVE_MIB", 0, 262144),
        poll_sec=bounded(values, "ENGSYS_VM_POLL_SEC", 5, 300),
        idle_sec=idle * 60,
        lifetime_sec=lifetime * 60,
        free_bytes=bounded(values, "ENGSYS_FREE_BYTES", 1, 10**12),
        sample_sec=bounded(values, "ENGSYS_PRESSURE_SAMPLE_SEC", 1, 60),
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
    result = subprocess.run(  # nosec B603
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", str(key)],
        input=data,
        capture_output=True,
        timeout=API_TIMEOUT,
        check=False,
    )
    if result.returncode or not result.stdout:
        raise ApiError("The GitHub App key could not sign a token.")
    return result.stdout


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


Opener = Callable[..., Any]


class GitHub:
    """The organization's GitHub API, as the registrar App."""

    def __init__(
        self,
        settings: Settings,
        *,
        opener: Opener = urllib.request.urlopen,
        sign: Callable[[Path, bytes], bytes] = sign_rs256,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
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
        except (OSError, ValueError) as error:
            raise ApiError(f"GitHub could not be reached for {method} {path}: {error}") from error
        try:
            return json.loads(payload) if payload else None
        except ValueError as error:
            raise ApiError(f"GitHub sent invalid JSON for {method} {path}.") from error

    def authorize(self) -> str:
        if self.token and self.clock() < self.expires - 300:
            return self.token
        app = self.jwt()
        organization = urllib.parse.quote(self.settings.organization)
        installation = self.send("GET", f"/orgs/{organization}/installation", app)
        granted = self.send(
            "POST", f"/app/installations/{int(installation['id'])}/access_tokens", app
        )
        self.token = str(granted["token"])
        self.expires = parse_time(str(granted["expires_at"]))
        return self.token

    def call(self, method: str, path: str, body: object = None) -> Any:
        return self.send(method, path, self.authorize(), body)

    def queued(self) -> list[float]:
        """Return the queue times of queued jobs that request the VM label, oldest first."""
        times: list[float] = []
        for repository in self.settings.repositories:
            base = f"/repos/{self.settings.organization}/{repository}/actions"
            for status in ("queued", "in_progress"):
                runs = self.call("GET", f"{base}/runs?status={status}&per_page=100")
                for run in runs["workflow_runs"]:
                    jobs = self.call(
                        "GET", f"{base}/runs/{int(run['id'])}/jobs?filter=latest&per_page=100"
                    )
                    times.extend(
                        parse_time(str(job["created_at"]))
                        for job in jobs["jobs"]
                        if job["status"] == "queued" and self.settings.label in job["labels"]
                    )
        return sorted(times)

    def runner_group(self) -> int:
        if self.group_id is None:
            path = f"/orgs/{self.settings.organization}/actions/runner-groups?per_page=100"
            for group in self.call("GET", path)["runner_groups"]:
                if group["name"] == self.settings.runner_group:
                    self.group_id = int(group["id"])
                    break
            else:
                raise ApiError(f"Runner group {self.settings.runner_group} does not exist.")
        return self.group_id

    def register(self, name: str) -> tuple[int, str]:
        """Create a single-use runner and return its ID and encoded configuration."""
        created = self.call(
            "POST",
            f"/orgs/{self.settings.organization}/actions/runners/generate-jitconfig",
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
        try:
            found = self.call("GET", f"/orgs/{self.settings.organization}/actions/runners/{runner}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return bool(found["busy"])

    def runners(self) -> dict[int, str]:
        path = f"/orgs/{self.settings.organization}/actions/runners?per_page=100"
        return {
            int(runner["id"]): str(runner["name"])
            for runner in self.call("GET", path)["runners"]
            if str(runner["name"]).startswith(RUNNER_PREFIX)
        }

    def remove(self, runner: int) -> None:
        try:
            self.call("DELETE", f"/orgs/{self.settings.organization}/actions/runners/{runner}")
        except ApiError as error:
            if error.status != 404:
                raise


class Launcher(Protocol):
    """Boots and removes the VM in one slot. Every method is safe to repeat."""

    def start(self, slot: int, name: str, config: str) -> None: ...

    def active(self, slot: int) -> bool: ...

    def stop(self, slot: int) -> None: ...

    def resident_bytes(self, slot: int) -> int: ...

    def disk_bytes(self, slot: int) -> int: ...


@dataclass
class Slot:
    runner: int
    name: str
    started: float
    assigned: bool = False
    removed_at: float | None = None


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


def load_state(path: Path) -> dict[int, Slot]:
    """Read the slots the controller started. Each record is written before its VM boots."""
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    slots = {}
    for index, record in saved["slots"].items():
        slot = Slot(**record)
        if not isinstance(slot.runner, int) or not slot.name.startswith(RUNNER_PREFIX):
            raise ValueError("The VM state file has an invalid slot.")
        slots[int(index)] = slot
    return slots


def read_limit(path: Path, now: float, stale_after: float) -> int | None:
    """Return the governor's current VM limit, or None when it is missing or stale."""
    try:
        published = json.loads(path.read_text(encoding="utf-8"))
        generated = float(published["generated"])
        limit = published["limits"][POOL]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(limit, int) or limit < 0 or not 0 <= now - generated <= stale_after:
        return None
    return limit


def available_bytes(proc: Path = PROC) -> int:
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        name, _, value = line.partition(":")
        if name == "MemAvailable":
            return int(value.split()[0]) * 1024
    raise ValueError("MemAvailable is missing.")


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
    "engsys_vm_running": ("gauge", "VMs the controller is tracking."),
    "engsys_vm_demand": ("gauge", "Queued VM jobs that no booting or idle VM can take."),
    "engsys_vm_oldest_demand_timestamp_seconds": (
        "gauge",
        "Queue time of the oldest queued VM job.",
    ),
    "engsys_vm_starts_total": ("counter", "VM starts by outcome."),
    "engsys_vm_deferrals_total": ("counter", "VM starts deferred by reason."),
    "engsys_vm_teardowns_total": ("counter", "VM teardowns by reason."),
    "engsys_vm_poll_errors_total": ("counter", "Failed GitHub polls."),
    "engsys_vm_image_age_seconds": ("gauge", "Age of the base image in use."),
}


@dataclass
class Counters:
    starts: dict[str, int] = field(default_factory=dict)
    deferrals: dict[str, int] = field(default_factory=dict)
    teardowns: dict[str, int] = field(default_factory=dict)
    poll_errors: int = 0

    @staticmethod
    def bump(table: dict[str, int], key: str) -> None:
        table[key] = table.get(key, 0) + 1


class Controller:
    def __init__(
        self,
        settings: Settings,
        github: GitHub,
        launcher: Launcher,
        *,
        state: Path = STATE,
        limits: Path = LIMITS,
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
        self.memory = memory
        self.free_disk = free_disk
        self.image_check = image_check
        self.log = log
        try:
            self.slots = load_state(state)
        except (OSError, ValueError, KeyError, TypeError) as error:
            # Reconciliation then stops every VM and removes every registration.
            log(f"Ignored an unusable VM state file: {error}")
            self.slots = {}
        self.counters = Counters()
        self.demand = 0
        self.oldest: float | None = None
        self.passes = 0

    def save(self) -> None:
        records = {str(index): asdict(slot) for index, slot in sorted(self.slots.items())}
        write_atomic(self.state, json.dumps({"slots": records}, sort_keys=True))

    def teardown(self, index: int, reason: str) -> None:
        """Stop the VM, delete its disks, and remove its registration; retry on failure."""
        slot = self.slots[index]
        try:
            self.launcher.stop(index)
            self.github.remove(slot.runner)
        except (OSError, subprocess.SubprocessError, ApiError) as error:
            self.log(f"Teardown of slot {index} ({reason}) will be retried: {error}")
            return
        del self.slots[index]
        self.save()
        Counters.bump(self.counters.teardowns, reason)
        self.log(f"Slot {index} torn down: {reason}.")

    def observe(self, now: float) -> None:
        changed = False
        for index, slot in sorted(self.slots.items()):
            try:
                busy: bool | None = self.github.busy(slot.runner)
            except ApiError as error:
                # Without GitHub's view, still enforce the exit and the lifetime cap.
                self.log(f"Runner status for slot {index} is unavailable: {error}")
                busy = False
            if busy and not slot.assigned:
                slot.assigned = changed = True
            if busy is None and slot.removed_at is None:
                slot.removed_at, changed = now, True
            age = now - slot.started
            reason = None
            if not self.launcher.active(index):
                reason = "exited"
            elif age >= self.settings.lifetime_sec:
                reason = "lifetime"
            elif not slot.assigned and age >= self.settings.idle_sec:
                reason = "idle"
            elif slot.removed_at is not None and now - slot.removed_at >= FINISH_GRACE_SEC:
                reason = "finished"
            if reason:
                self.teardown(index, reason)
        if changed:
            self.save()

    def admit(self, now: float) -> str | None:
        """Return why another VM cannot start now, or None when it can."""
        limit = read_limit(self.limits, now, 3 * self.settings.sample_sec)
        if limit is None:
            return "signal"
        if len(self.slots) >= min(limit, self.settings.maximum):
            return "limit"
        size = self.settings.memory_mib << 20
        reserve = self.settings.reserve_mib << 20
        growth = sum(max(0, size - self.launcher.resident_bytes(i)) for i in self.slots)
        if self.memory() < size + growth + reserve:
            return "memory"
        disk = self.settings.disk_gib << 30
        growth = sum(max(0, disk - self.launcher.disk_bytes(i)) for i in self.slots)
        if self.free_disk(self.settings.image.parent) < disk + growth + self.settings.free_bytes:
            return "disk"
        return None

    def start(self, now: float) -> bool:
        index = min(set(range(self.settings.maximum)) - set(self.slots))
        if not self.image_check(self.settings.image, self.settings.image_sha256):
            Counters.bump(self.counters.starts, "image")
            self.log("The VM base image does not match ENGSYS_VM_IMAGE_SHA256.")
            return False
        name = f"{RUNNER_PREFIX}{index}-{secrets.token_hex(4)}"
        try:
            runner, config = self.github.register(name)
        except ApiError as error:
            Counters.bump(self.counters.starts, "register")
            self.log(f"Runner registration failed: {error}")
            return False
        # Record the slot before booting, so a crash leaves something to reconcile.
        self.slots[index] = Slot(runner=runner, name=name, started=now)
        self.save()
        try:
            self.launcher.start(index, name, config)
        except (OSError, subprocess.SubprocessError) as error:
            Counters.bump(self.counters.starts, "boot")
            self.log(f"Slot {index} failed to boot: {error}")
            self.teardown(index, "boot")
            return False
        Counters.bump(self.counters.starts, "started")
        self.log(f"Slot {index} started {name}.")
        return True

    def reconcile(self) -> None:
        """Remove registrations, VMs, and disks that no slot record owns."""
        owned = {slot.runner for slot in self.slots.values()}
        for runner, name in self.github.runners().items():
            if runner not in owned:
                self.github.remove(runner)
                self.log(f"Removed stray runner registration {name}.")
        for index in range(MAX_SLOTS):
            if index not in self.slots:
                self.launcher.stop(index)

    def tick(self, now: float) -> None:
        if self.passes % RECONCILE_EVERY == 0:
            self.reconcile()
        self.passes += 1
        self.observe(now)
        queued = self.github.queued()
        waiting = sum(1 for slot in self.slots.values() if not slot.assigned)
        self.demand = max(0, len(queued) - waiting)
        self.oldest = queued[0] if queued else None
        for _ in range(self.demand):
            if self.settings.maximum <= len(self.slots):
                Counters.bump(self.counters.deferrals, "limit")
                break
            reason = self.admit(now)
            if reason:
                Counters.bump(self.counters.deferrals, reason)
                break
            if not self.start(now):
                break

    def metrics(self, now: float) -> str:
        lines = []
        samples: dict[str, list[tuple[str, float]]] = {
            "engsys_vm_generated_timestamp_seconds": [("", now)],
            "engsys_vm_running": [("", len(self.slots))],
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


def run(
    settings_path: Path,
    output: Path,
    launcher: Launcher,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    passes: int | None = None,
    client: Callable[[Settings], GitHub] = GitHub,
) -> None:
    reload = False

    def request_reload(*_: object) -> None:
        nonlocal reload
        reload = True

    signal.signal(signal.SIGHUP, request_reload)
    settings = parse(read_env(settings_path))
    controller = Controller(settings, client(settings), launcher, state=STATE, limits=LIMITS)
    while passes is None or passes > 0:
        if reload:
            reload = False
            try:
                fresh = parse(read_env(settings_path))
            except (OSError, SettingsError) as error:
                controller.log(f"Kept the previous settings: {error}")
            else:
                controller.settings = fresh
                if fresh != settings:
                    controller.github = client(fresh)
                settings = fresh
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
        write_atomic(output, controller.metrics(now), 0o644)
        if passes is not None:
            passes -= 1
        sleep(controller.settings.poll_sec)


def main(argv: list[str] | None = None, launcher: Launcher | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args(argv)
    if launcher is None:
        print("The VM launcher is not installed yet.", file=sys.stderr)
        return 2
    try:
        run(arguments.settings, arguments.output, launcher)
    except (OSError, SettingsError, ValueError) as error:
        print(f"VM controller stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
