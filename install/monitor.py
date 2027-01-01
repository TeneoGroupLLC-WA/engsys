#!/usr/bin/python3 -I
"""Fall back to GitHub-hosted runners while a self-hosted pool is down.

A timer runs one pass at a time on the monitoring host. Each pass reads the pools' metrics
endpoints and the GitHub API, as the monitor App, and decides whether each pool is down. While a
pool is down, the monitor sets the Actions variable ENGSYS_FALLBACK in every covered repository,
public, private or internal, restarts the listed check workflows' runs that wait for a self-hosted
runner, and runs each down pool's canary. It deletes the variable once every pool's canary has
passed and no down condition has held for the recovery time. With ENGSYS_MONITOR_ACT=false it only
reports.

A pass never sets or deletes ENGSYS_FALLBACK_FORCE. The separate `force` command lets an operator
set or delete it in every covered repository, for planned maintenance. A pass fails closed:
when it cannot read GitHub, it changes nothing.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

SETTINGS = Path("/etc/engsys/monitor/settings.env")
STATE = Path("/var/lib/engsys-monitor/state.json")
API = "https://api.github.com"
API_TIMEOUT = 20
SCRAPE_TIMEOUT = 10
SCRAPE_BYTES = 16 << 20
OPENSSL = "/usr/bin/openssl"
PAGE = 100
MAX_PAGES = 100
# GitHub gives at most this many results for a run list filtered by status.
FILTERED_LIMIT = 1000
# Restarted runs are remembered, so a rerun that waits again is not cancelled again.
REMEMBER = 500
VARIABLE = "ENGSYS_FALLBACK"
# Only the operator's force command writes this; a monitor pass never does.
FORCE = "ENGSYS_FALLBACK_FORCE"
KEY_ROOT = "/etc"
POOLS = ("vm", "host")
SELF_HOSTED = frozenset({"self-hosted"})
POOL_PARTS = ("METRICS", "LABEL", "CANARY")
CONDITIONS = ("scrape", "stale", "queue", "offline", "canary")
TIMESTAMP = {
    "vm": "engsys_vm_generated_timestamp_seconds",
    "host": "engsys_metrics_generated_timestamp_seconds",
}
OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
WORKFLOW = re.compile(r"[A-Za-z0-9_.-]{1,96}\.ya?ml")
LABEL = re.compile(r"engsys-[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
URL = re.compile(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9_.~/-]*)?")
APP_ID = re.compile(r"[1-9][0-9]{0,11}")
PATH = re.compile(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
SAMPLE = re.compile(r"([A-Za-z_:][A-Za-z0-9_:]*)(?:\{(.*)\})?[ \t]+(\S+)(?:[ \t]+\S+)?")
PAIR = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"')
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "engsys-monitor",
}
JSON = {"Content-Type": "application/json"}
AGENT = {"User-Agent": "engsys-monitor"}
# Setting: (default, lowest, highest), in seconds.
NUMBERS = {
    "ENGSYS_MONITOR_POLL_SEC": (60, 10, 3600),
    "ENGSYS_MONITOR_FALLBACK_AFTER_SEC": (300, 0, 86400),
    "ENGSYS_MONITOR_STALE_SEC": (120, 10, 86400),
    "ENGSYS_MONITOR_QUEUE_SEC": (600, 60, 86400),
    "ENGSYS_MONITOR_RECOVER_SEC": (900, 0, 86400),
    "ENGSYS_MONITOR_CANARY_INTERVAL_SEC": (900, 60, 86400),
    "ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC": (1209600, 86400, 7776000),
}
KEYS = frozenset(
    {
        "ENGSYS_MONITOR_APP_ID",
        "ENGSYS_MONITOR_APP_KEY_FILE",
        "ENGSYS_MONITOR_REPOSITORIES",
        "ENGSYS_MONITOR_RESTART",
        "ENGSYS_MONITOR_SCHEDULED",
        "ENGSYS_MONITOR_ACT",
        *NUMBERS,
        *(f"ENGSYS_MONITOR_{pool.upper()}_{part}" for pool in POOLS for part in POOL_PARTS),
    }
)


class SettingsError(ValueError):
    """The monitor settings are invalid."""


class ApiError(RuntimeError):
    """A GitHub API request failed."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Pool:
    name: str
    label: str
    endpoints: tuple[str, ...]
    # The canary's repository and workflow file.
    canary: tuple[str, str]


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_key: Path
    # None covers every repository the App is installed on, whatever its visibility.
    repositories: tuple[str, ...] | None
    # Restartable check workflows and scheduled workflows, as (repository, file name).
    restart: tuple[tuple[str, str], ...]
    scheduled: tuple[tuple[str, str], ...]
    pools: tuple[Pool, ...]
    act: bool
    poll_sec: int
    fallback_after_sec: int
    stale_sec: int
    queue_sec: int
    recover_sec: int
    canary_interval_sec: int
    schedule_max_age_sec: int

    def restartable(self, repository: str) -> set[str]:
        return {file for name, file in self.restart if same(name, repository)}


def same(one: str, other: str) -> bool:
    """GitHub compares owner and repository names without case."""
    return one.lower() == other.lower()


def split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def repository(value: str, key: str) -> str:
    owner, _, name = value.partition("/")
    if not OWNER.fullmatch(owner) or not NAME.fullmatch(name) or name in (".", ".."):
        raise SettingsError(f"Name each repository in {key} as owner/name.")
    return value


def workflows(value: str, key: str) -> tuple[tuple[str, str], ...]:
    found = []
    for item in split(value):
        name, _, file = item.rpartition(":")
        if not WORKFLOW.fullmatch(file):
            raise SettingsError(f"Write each entry of {key} as owner/name:workflow.yml.")
        found.append((repository(name, key), file))
    return tuple(found)


def number(values: dict[str, str], key: str) -> int:
    default, lowest, highest = NUMBERS[key]
    text = values.get(key, str(default))
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", text) or not lowest <= int(text) <= highest:
        raise SettingsError(f"Set {key} from {lowest} to {highest}.")
    return int(text)


def parse(values: dict[str, str]) -> Settings:
    """Validate the monitor's settings. Other engsys settings are ignored."""
    unknown = sorted(key for key in values if key.startswith("ENGSYS_MONITOR_") and key not in KEYS)
    if unknown:
        raise SettingsError(f"Unknown monitor setting {unknown[0]}.")
    app_id = values.get("ENGSYS_MONITOR_APP_ID", "")
    if not APP_ID.fullmatch(app_id):
        raise SettingsError("Set ENGSYS_MONITOR_APP_ID to the monitor App's ID.")
    key = values.get("ENGSYS_MONITOR_APP_KEY_FILE", "")
    if not PATH.fullmatch(key) or ".." in key.split("/") or not key.startswith(f"{KEY_ROOT}/"):
        raise SettingsError("Set ENGSYS_MONITOR_APP_KEY_FILE to an absolute path under /etc.")
    covered = values.get("ENGSYS_MONITOR_REPOSITORIES", "")
    listed = split(covered)
    if not listed:
        raise SettingsError("Set ENGSYS_MONITOR_REPOSITORIES to all or to owner/name entries.")
    repositories = (
        None
        if listed == ["all"]
        else tuple(repository(item, "ENGSYS_MONITOR_REPOSITORIES") for item in listed)
    )
    pools = []
    for name in POOLS:
        prefix = f"ENGSYS_MONITOR_{name.upper()}_"
        endpoints = split(values.get(f"{prefix}METRICS", ""))
        if not endpoints:
            continue
        if not all(URL.fullmatch(endpoint) for endpoint in endpoints):
            raise SettingsError(f"Set {prefix}METRICS to http or https metrics URLs.")
        label = values.get(f"{prefix}LABEL", "")
        if not LABEL.fullmatch(label):
            raise SettingsError(f"Set {prefix}LABEL to the pool's runner label.")
        canary = workflows(values.get(f"{prefix}CANARY", ""), f"{prefix}CANARY")
        if len(canary) != 1:
            raise SettingsError(f"Set {prefix}CANARY to one owner/name:workflow.yml.")
        pools.append(Pool(name, label, tuple(endpoints), canary[0]))
    if not pools:
        raise SettingsError("Set the metrics endpoints of at least one pool.")
    act = values.get("ENGSYS_MONITOR_ACT", "false")
    if act not in ("true", "false"):
        raise SettingsError("Set ENGSYS_MONITOR_ACT to true or false.")
    return Settings(
        app_id=app_id,
        app_key=Path(key),
        repositories=repositories,
        restart=workflows(values.get("ENGSYS_MONITOR_RESTART", ""), "ENGSYS_MONITOR_RESTART"),
        scheduled=workflows(values.get("ENGSYS_MONITOR_SCHEDULED", ""), "ENGSYS_MONITOR_SCHEDULED"),
        pools=tuple(pools),
        act=act == "true",
        poll_sec=number(values, "ENGSYS_MONITOR_POLL_SEC"),
        fallback_after_sec=number(values, "ENGSYS_MONITOR_FALLBACK_AFTER_SEC"),
        stale_sec=number(values, "ENGSYS_MONITOR_STALE_SEC"),
        queue_sec=number(values, "ENGSYS_MONITOR_QUEUE_SEC"),
        recover_sec=number(values, "ENGSYS_MONITOR_RECOVER_SEC"),
        canary_interval_sec=number(values, "ENGSYS_MONITOR_CANARY_INTERVAL_SEC"),
        schedule_max_age_sec=number(values, "ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC"),
    )


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"ENGSYS_[A-Z0-9_]+", key) or key in values:
            raise SettingsError("The monitor settings file has an invalid line.")
        values[key] = value
    return values


def check_private(key: Path) -> None:
    """Only root may read the key or change a folder above it. The message never names the
    key's path."""
    try:
        info = key.lstat()
        folders = [folder.lstat() for folder in key.parents]
    except OSError as error:
        raise SettingsError("The monitor App's key cannot be read.") from error
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_mode & 0o077
        or any(
            not stat.S_ISDIR(folder.st_mode) or folder.st_uid != 0 or folder.st_mode & 0o022
            for folder in folders
        )
    ):
        raise SettingsError(
            "The monitor App's key must be root's, mode 0600, in folders only root can change."
        )


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_rs256(key: Path, data: bytes) -> bytes:
    """Sign with the App's RSA key. The standard library has no RSA, so use openssl."""
    try:
        result = subprocess.run(  # nosec B603
            (OPENSSL, "dgst", "-sha256", "-sign", str(key)),
            input=data,
            capture_output=True,
            timeout=API_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ApiError("The monitor App's key could not sign a token.") from error
    if result.returncode or not result.stdout:
        raise ApiError("The monitor App's key could not sign a token.")
    return result.stdout


def parse_time(value: object) -> float:
    if not isinstance(value, str):
        raise ApiError("GitHub sent a missing or invalid time.")
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError as error:
        raise ApiError("GitHub sent a missing or invalid time.") from error


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the default handler resends the Authorization header to the target."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


Opener = Callable[..., Any]
open_url: Opener = urllib.request.build_opener(NoRedirect()).open


class GitHub:
    """The GitHub API, as the monitor App's installation on each owner."""

    def __init__(
        self,
        settings: Settings,
        *,
        opener: Opener = open_url,
        sign: Callable[[Path, bytes], bytes] = sign_rs256,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.opener = opener
        self.sign = sign
        self.clock = clock
        self.tokens: dict[str, tuple[str, float]] = {}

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
                **HEADERS,
                "Authorization": f"Bearer {bearer}",
                **(JSON if data is not None else {}),
            },
        )
        try:
            with self.opener(request, timeout=API_TIMEOUT) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            raise ApiError(
                f"GitHub returned {error.code} for {method} {path}.", error.code
            ) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ApiError(f"GitHub could not be reached for {method} {path}: {error}") from error
        try:
            return json.loads(payload) if payload else None
        except ValueError as error:
            raise ApiError(f"GitHub sent invalid JSON for {method} {path}.") from error

    def token(self, owner: str) -> str:
        cached = self.tokens.get(owner.lower())
        if cached is not None and self.clock() < cached[1] - 300:
            return cached[0]
        app = self.jwt()
        found = self.send("GET", f"/orgs/{urllib.parse.quote(owner)}/installation", app)
        installation = found.get("id") if isinstance(found, dict) else None
        if not isinstance(installation, int) or isinstance(installation, bool) or installation < 1:
            raise ApiError(f"GitHub sent no usable installation for {owner}.")
        # Ask only for what the monitor uses.
        granted = self.send(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            app,
            {
                "permissions": {
                    "actions": "write",
                    "actions_variables": "write",
                    "metadata": "read",
                    "organization_self_hosted_runners": "read",
                }
            },
        )
        token = granted.get("token") if isinstance(granted, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{20,4096}", token):
            raise ApiError(f"GitHub sent no usable installation token for {owner}.")
        self.tokens[owner.lower()] = (token, parse_time(granted.get("expires_at")))
        return token

    def call(self, method: str, path: str, body: object = None) -> Any:
        """Call a /repos/OWNER/... or /orgs/OWNER/... path as OWNER's installation."""
        owner = path.split("/")[2]
        return self.send(method, path, self.token(owner), body)

    def pages(self, path: str, key: str) -> list[Any]:
        return every_page(lambda page: self.call("GET", page)[key], path)

    def owners(self) -> list[str]:
        """The accounts the App is installed on."""
        app = self.jwt()
        found = every_page(lambda page: self.send("GET", page, app), "/app/installations")
        return [str(item["account"]["login"]) for item in found]

    def installed(self, owner: str) -> list[str]:
        """Every repository of OWNER the App can reach: public, private or internal."""
        token = self.token(owner)
        found = every_page(
            lambda page: self.send("GET", page, token)["repositories"],
            "/installation/repositories",
        )
        return [str(item["full_name"]) for item in found]

    def variable(self, repository: str, name: str = VARIABLE) -> str | None:
        try:
            found = self.call("GET", f"/repos/{repository}/actions/variables/{name}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return str(found["value"])


def every_page(fetch: Callable[[str], list[Any]], path: str) -> list[Any]:
    """Every item of the list at PATH.

    A list that is still going after MAX_PAGES pages raises ApiError, so no caller takes
    part of a list for the whole of it.
    """
    joiner = "&" if "?" in path else "?"
    items: list[Any] = []
    for page in range(1, MAX_PAGES + 1):
        batch = fetch(f"{path}{joiner}per_page={PAGE}&page={page}")
        items.extend(batch)
        if len(batch) < PAGE:
            return items
    raise ApiError(f"GitHub's list at {path} is longer than {MAX_PAGES * PAGE} entries.")


def log(message: str) -> None:
    print(f"engsys monitor: {message}")


def warn(message: str) -> None:
    print(f"engsys monitor: {message}", file=sys.stderr)


def covered(github: GitHub, settings: Settings) -> list[str]:
    """The repositories the monitor covers, whatever their visibility.

    A listed repository the App cannot read raises ApiError, so the caller changes nothing.
    """
    if settings.repositories is None:
        return [name for owner in github.owners() for name in github.installed(owner)]
    for name in settings.repositories:
        github.call("GET", f"/repos/{name}")
    return list(settings.repositories)


@dataclass
class Jobs:
    """What the covered repositories' queued and running jobs show."""

    # Per pool label: the oldest queued job and the latest start.
    oldest: dict[str, float] = field(default_factory=dict)
    started: dict[str, float] = field(default_factory=dict)
    # Runs with a job that waits for a self-hosted runner.
    waiting: list[dict[str, Any]] = field(default_factory=list)
    # One message for each run list that GitHub cut short.
    short: list[str] = field(default_factory=list)


def status_runs(github: GitHub, path: str) -> tuple[list[Any], int]:
    """The runs of the status-filtered list at PATH, and how many GitHub left out."""
    totals: list[int] = []

    def fetch(page: str) -> list[Any]:
        found = github.call("GET", page)
        totals.append(int(found["total_count"]))
        runs: list[Any] = found["workflow_runs"]
        return runs

    runs = every_page(fetch, path)
    # A page past the limit reports no runs at all, so take the largest total. Below the limit,
    # a difference only means that runs changed between two pages.
    total = max(totals)
    return runs, max(total - len(runs), 0) if total > FILTERED_LIMIT else 0


def scan(github: GitHub, repositories: list[str], labels: set[str]) -> Jobs:
    jobs = Jobs()
    for name in repositories:
        base = f"/repos/{name}/actions/runs"
        runs: dict[int, Any] = {}
        for status in ("queued", "in_progress"):
            listed, left_out = status_runs(github, f"{base}?status={status}")
            if left_out:
                jobs.short.append(f"GitHub left out {left_out} {status} runs of {name}.")
            for run in listed:
                runs[int(run["id"])] = run
        for identifier, run in runs.items():
            found = github.pages(f"{base}/{identifier}/jobs?filter=latest", "jobs")
            for job in found:
                for label in set(job["labels"]) & labels:
                    if job["status"] == "queued":
                        created = parse_time(job["created_at"])
                        jobs.oldest[label] = min(jobs.oldest.get(label, created), created)
                    elif job["status"] == "in_progress" and job.get("started_at"):
                        began = parse_time(job["started_at"])
                        jobs.started[label] = max(jobs.started.get(label, began), began)
            if any(
                job["status"] == "queued" and set(job["labels"]) & (labels | SELF_HOSTED)
                for job in found
            ):
                jobs.waiting.append(record(name, run))
    return jobs


def record(name: str, run: Any) -> dict[str, Any]:
    """What a restart needs to know about a run, taken before it is cancelled."""
    pulls = run.get("pull_requests") or []
    return {
        "repository": name,
        "id": int(run["id"]),
        "attempt": int(run["run_attempt"]),
        "head_sha": str(run["head_sha"]),
        "branch": run.get("head_branch"),
        "workflow": PurePosixPath(str(run["path"])).name,
        "pull": int(pulls[0]["number"]) if pulls else None,
        "pull_head": str(pulls[0]["head"]["sha"]) if pulls else None,
        # GitHub lists no pull request for a fork's run, so a fork's run is never restarted.
        "fork": (run.get("head_repository") or {}).get("full_name", name).lower() != name.lower(),
        "stage": "recorded",
    }


def online(github: GitHub, owners: list[str], label: str) -> bool:
    """Whether GitHub reports any runner with LABEL online in the owners' organizations."""
    for owner in owners:
        for runner in github.pages(f"/orgs/{owner}/actions/runners", "runners"):
            names = {item["name"] for item in runner["labels"]}
            if label in names and runner["status"] == "online":
                return True
    return False


def samples(text: str, wanted: str) -> list[tuple[dict[str, str], float]]:
    """The samples of one metric in Prometheus text format."""
    found = []
    for line in text.splitlines():
        match = SAMPLE.fullmatch(line.strip())
        if match is None or match.group(1) != wanted:
            continue
        try:
            value = float(match.group(3))
        except ValueError:
            continue
        if math.isfinite(value):
            found.append((dict(PAIR.findall(str(match.group(2)))), value))
    return found


def scrape(url: str, opener: Opener = open_url) -> str | None:
    """Read a metrics endpoint, or None when it cannot be read."""
    request = urllib.request.Request(url, headers=AGENT)  # noqa: S310
    try:
        with opener(request, timeout=SCRAPE_TIMEOUT) as response:
            return bytes(response.read(SCRAPE_BYTES)).decode("utf-8")
    except (OSError, ValueError, http.client.HTTPException):
        return None


@dataclass
class PoolState:
    # When a down condition was first seen, in the current unbroken stretch.
    since: float | None = None
    down: bool = False
    # When no down condition has held since, while the pool is down.
    clear_since: float | None = None
    # When a job was last seen taken, and the VM pool's busy count then.
    taken: float | None = None
    busy: float | None = None
    canary_run: int | None = None
    canary_at: float | None = None
    canary: str | None = None


@dataclass
class State:
    pools: dict[str, PoolState] = field(default_factory=dict)
    # Whether the monitor set ENGSYS_FALLBACK and has yet to delete it everywhere.
    fallback: bool = False
    restarts: dict[str, dict[str, Any]] = field(default_factory=dict)
    restarted: list[str] = field(default_factory=list)


def load_state(path: Path) -> State:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return State()
    except ValueError as error:  # not UTF-8, or not JSON
        raise SettingsError(f"The monitor state file is invalid: {path}.") from error
    try:
        return State(
            pools={name: PoolState(**value) for name, value in saved["pools"].items()},
            fallback=saved["fallback"] is True,
            restarts=dict(saved["restarts"]),
            restarted=[str(key) for key in saved["restarted"]],
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise SettingsError(f"The monitor state file is invalid: {path}.") from error


def recover_state(path: Path) -> tuple[State, int]:
    """Load the state, and return it with the number of errors that loading it gave.

    An invalid file must not stop every pass. It is kept aside for the operator, and the pass
    starts with no record, as after a lost state file."""
    try:
        return load_state(path), 0
    except SettingsError as error:
        # A name of its own, so that a file kept earlier is never overwritten.
        handle, aside = tempfile.mkstemp(prefix=f"{path.name}.invalid-", dir=path.parent)
        os.close(handle)
        os.replace(path, aside)
        warn(f"{error} Starting with no record. The file is kept as {aside}.")
        return State(), 1


def write_atomic(path: Path, content: str, mode: int) -> None:
    staged = path.with_name(f".{path.name}.new")
    try:
        staged.write_text(content, encoding="utf-8")
        staged.chmod(mode)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def save_state(path: Path, state: State) -> None:
    write_atomic(path, json.dumps(asdict(state)) + "\n", 0o600)


def conditions(
    pool: Pool,
    settings: Settings,
    texts: list[str | None],
    jobs: Jobs,
    runners_online: bool | None,
    state: PoolState,
    now: float,
) -> list[str]:
    """The pool's down conditions that hold now. Updates when a job was last taken."""
    held = []
    scraped = [text for text in texts if text is not None]
    stamps = [
        value
        for text in scraped
        for labels, value in samples(text, TIMESTAMP[pool.name])
        if pool.name == "vm" or labels.get("pool") == pool.label
    ]
    fresh = [value for value in stamps if now - value <= settings.stale_sec]
    if not scraped:
        held.append("scrape")
    elif not fresh:
        held.append("stale")
    taken = max(now if state.taken is None else state.taken, jobs.started.get(pool.label, 0.0))
    oldest = jobs.oldest.get(pool.label)
    if pool.name == "vm":
        busy = sum(value for text in scraped for _, value in samples(text, "engsys_vm_busy"))
        if state.busy is not None and busy > state.busy:
            taken = now
        state.busy = busy
        demand = [
            value
            for text in scraped
            for _, value in samples(text, "engsys_vm_oldest_demand_timestamp_seconds")
        ]
        oldest = min(demand, default=None)
    else:
        listeners = [
            value
            for text in scraped
            for labels, value in samples(text, "engsys_runner_online")
            if labels.get("pool") == pool.label
        ]
        if not runners_online or (listeners and not any(listeners)):
            held.append("offline")
    state.taken = taken
    if (
        oldest is not None
        and now - oldest > settings.queue_sec
        and now - taken > settings.queue_sec
    ):
        held.append("queue")
    if state.canary == "failure":
        held.append("canary")
    return held


def advance(
    state: PoolState, held: list[str], settings: Settings, now: float, *, canary: bool
) -> str | None:
    """Move the pool between up and down. Returns "down" or "up" on a change.

    `canary` requires a passing canary to recover. Alert-only mode runs no canary."""
    if held:
        state.clear_since = None
        if state.since is None:
            state.since = now
        if not state.down and now - state.since >= settings.fallback_after_sec:
            state.down = True
            state.canary = state.canary_at = state.canary_run = None
            return "down"
        return None
    state.since = None
    if not state.down:
        return None
    if state.clear_since is None:
        state.clear_since = now
    # Only the latest canary counts: it ended, passed, and started after the pool looked clear.
    passed = (
        state.canary == "success"
        and state.canary_run is None
        and state.canary_at is not None
        and state.canary_at >= state.clear_since
    )
    if now - state.clear_since >= settings.recover_sec and (passed or not canary):
        state.down = False
        state.clear_since = None
        state.canary = state.canary_at = state.canary_run = None
        return "up"
    return None


def run_canary(
    github: GitHub, pool: Pool, state: PoolState, settings: Settings, now: float
) -> None:
    """Check the pool's canary run, and start a new one at the canary interval."""
    name, workflow = pool.canary
    if state.canary_run is not None and state.canary_at is not None:
        run = github.call("GET", f"/repos/{name}/actions/runs/{state.canary_run}")
        if run["status"] == "completed":
            state.canary = "success" if run["conclusion"] == "success" else "failure"
            log(f"The {pool.name} pool's canary run {state.canary_run} ended: {state.canary}.")
            state.canary_run = None
        elif now - state.canary_at >= settings.canary_interval_sec:
            # No runner of the pool took it in time.
            cancel(github, name, state.canary_run)
            log(f"The {pool.name} pool's canary run {state.canary_run} timed out.")
            state.canary = "failure"
            state.canary_run = None
        else:
            return
    if state.canary_at is not None and now - state.canary_at < settings.canary_interval_sec:
        return
    if (
        state.canary == "success"
        and state.canary_at is not None
        and state.clear_since is not None
        and state.canary_at >= state.clear_since
    ):
        # This pass already counts for recovery; a new run would hide it.
        return
    # The canary repository may be public, private or internal.
    branch = github.call("GET", f"/repos/{name}")["default_branch"]
    started = github.call(
        "POST",
        f"/repos/{name}/actions/workflows/{workflow}/dispatches",
        {"ref": branch, "inputs": {"pool": pool.name}, "return_run_details": True},
    )
    identifier = started.get("workflow_run_id") if isinstance(started, dict) else None
    if not isinstance(identifier, int) or isinstance(identifier, bool):
        raise ApiError(f"GitHub sent no run for the {pool.name} pool's canary.")
    state.canary_run = identifier
    state.canary_at = now
    log(f"Started the {pool.name} pool's canary run {identifier} in {name}.")


def cancel(github: GitHub, name: str, identifier: int) -> None:
    try:
        github.call("POST", f"/repos/{name}/actions/runs/{identifier}/cancel")
    except ApiError as error:
        # 409: the run has already completed.
        if error.status != 409:
            raise


def set_fallback(github: GitHub, name: str, current: str | None) -> None:
    if current == "true":
        return
    body = {"name": VARIABLE, "value": "true"}
    if current is None:
        github.call("POST", f"/repos/{name}/actions/variables", body)
    else:
        github.call("PATCH", f"/repos/{name}/actions/variables/{VARIABLE}", body)
    log(f"Set {VARIABLE}=true in {name}.")


def clear_fallback(github: GitHub, name: str, current: str | None) -> None:
    if current is None:
        return
    github.call("DELETE", f"/repos/{name}/actions/variables/{VARIABLE}")
    log(f"Deleted {VARIABLE} in {name}.")


def head_is_current(github: GitHub, item: dict[str, Any]) -> bool:
    """Whether the run's pull request head, or its branch tip, is still the run's commit."""
    name = item["repository"]
    if item["pull"] is not None:
        pull = github.call("GET", f"/repos/{name}/pulls/{item['pull']}")
        return bool(pull["state"] == "open" and pull["head"]["sha"] == item["pull_head"])
    if not item["branch"]:
        return False
    branch = urllib.parse.quote(str(item["branch"]), safe="")
    try:
        tip = github.call("GET", f"/repos/{name}/branches/{branch}")
    except ApiError as error:
        if error.status == 404:
            return False
        raise
    return bool(tip["commit"]["sha"] == item["head_sha"])


def restart(github: GitHub, item: dict[str, Any]) -> bool:
    """Take one recorded run a step through the restart. Returns whether it is finished.

    Every step can be repeated, so a pass that stops part way resumes from the record."""
    name, identifier = item["repository"], item["id"]
    run = github.call("GET", f"/repos/{name}/actions/runs/{identifier}")
    if int(run["run_attempt"]) > item["attempt"]:
        return True
    if run["status"] != "completed":
        if item["stage"] == "recorded":
            # Cancel only a run that still has a job waiting and none running.
            found = github.pages(
                f"/repos/{name}/actions/runs/{identifier}/jobs?filter=latest", "jobs"
            )
            statuses = {job["status"] for job in found}
            if "queued" not in statuses or "in_progress" in statuses:
                log(f"Run {identifier} in {name} no longer waits; it is not restarted.")
                return True
            cancel(github, name, identifier)
            item["stage"] = "cancelling"
            log(f"Cancelled run {identifier} in {name}, attempt {item['attempt']}.")
        return False
    if run["conclusion"] != "cancelled":
        log(f"Run {identifier} in {name} ended by itself; it is not rerun.")
        return True
    if not head_is_current(github, item):
        log(f"Run {identifier} in {name} is not rerun: a newer commit has its own run.")
        return True
    github.call("POST", f"/repos/{name}/actions/runs/{identifier}/rerun")
    log(f"Reran run {identifier} in {name}.")
    return True


@dataclass
class Report:
    now: float
    act: bool
    errors: int = 0
    pools: dict[str, list[str]] = field(default_factory=dict)
    down: dict[str, bool] = field(default_factory=dict)
    repositories: int = 0
    fallback: int = 0
    restarts: int = 0
    # (repository, workflow): last successful scheduled run, or None.
    schedules: dict[tuple[str, str], float | None] = field(default_factory=dict)
    schedule_max_age: int = 0


def check_schedules(github: GitHub, settings: Settings, report: Report) -> None:
    for name, workflow in settings.scheduled:
        try:
            found = github.call(
                "GET",
                f"/repos/{name}/actions/workflows/{workflow}/runs"
                "?event=schedule&status=success&per_page=1",
            )["workflow_runs"]
            last = parse_time(found[0]["created_at"]) if found else None
        except (ApiError, KeyError, TypeError) as error:
            warn(f"Could not read the scheduled runs of {workflow} in {name}: {error}")
            report.errors += 1
            continue
        report.schedules[(name, workflow)] = last
        if last is None or report.now - last > settings.schedule_max_age_sec:
            warn(f"{workflow} in {name} has no successful scheduled run in the allowed age.")


def act(
    github: GitHub,
    settings: Settings,
    state: State,
    repositories: list[str],
    jobs: Jobs,
    present: dict[str, str | None],
    report: Report,
    save: Callable[[], None],
) -> None:
    """Set or delete ENGSYS_FALLBACK, restart waiting runs, and run canaries."""
    active = any(pool.down for pool in state.pools.values())
    if not active and not state.fallback and any(present.values()):
        # The monitor has no record of setting it, for example after its state was lost.
        # Verify every pool with its canary before deleting it.
        warn(f"{VARIABLE} is set with no record of why; checking every pool before clearing it.")
        for held in state.pools.values():
            held.down, held.since, held.clear_since = True, report.now, None
        active = True
    if active:
        state.fallback = True
        for name in repositories:
            try:
                set_fallback(github, name, present[name])
                present[name] = "true"
            except ApiError as error:
                warn(f"Could not set {VARIABLE} in {name}: {error}")
                report.errors += 1
        for run in jobs.waiting:
            key = f"{run['repository']}#{run['id']}"
            allowed = settings.restartable(run["repository"])
            if (
                run["workflow"] in allowed
                # A rerun routes away from the pool only where fallback is set.
                and present.get(run["repository"]) == "true"
                and not run.get("fork", True)
                and key not in state.restarts
                and key not in state.restarted
            ):
                state.restarts[key] = run
                log(f"Recorded run {run['id']} in {run['repository']} to restart.")
        save()
    else:
        failed = []
        for name in repositories:
            try:
                clear_fallback(github, name, present[name])
                present[name] = None
            except ApiError as error:
                warn(f"Could not delete {VARIABLE} in {name}: {error}")
                report.errors += 1
                failed.append(name)
        state.fallback = bool(failed)
    for key, item in list(state.restarts.items()):
        owner = str(item.get("repository"))
        current = next((name for name in repositories if same(name, owner)), None)
        if current is None or item.get("workflow") not in settings.restartable(current):
            # The configuration no longer covers this run, so it is left alone.
            log(f"Dropped the restart of run {item.get('id')} in {owner}: it is no longer covered.")
            del state.restarts[key]
            continue
        item["repository"] = current
        if item.get("stage") == "recorded" and (
            present.get(current) != "true" or item.get("fork", True)
        ):
            # Not cancelled yet: cancel only a run whose rerun leaves the pool. A record
            # saved before forks were marked counts as a fork's run.
            log(f"Dropped the restart of run {item.get('id')} in {owner}: it would not move.")
            del state.restarts[key]
            continue
        try:
            finished = restart(github, item)
        except (ApiError, KeyError, TypeError, ValueError) as error:
            warn(f"Could not restart run {item.get('id')} in {item.get('repository')}: {error}")
            report.errors += 1
            continue
        if finished:
            del state.restarts[key]
            state.restarted = [*state.restarted, key][-REMEMBER:]
    for pool in settings.pools:
        pool_state = state.pools[pool.name]
        if not pool_state.down:
            continue
        try:
            run_canary(github, pool, pool_state, settings, report.now)
        except (ApiError, KeyError, TypeError) as error:
            warn(f"Could not run the {pool.name} pool's canary: {error}")
            report.errors += 1


def run_pass(
    settings: Settings,
    state: State,
    github: GitHub,
    *,
    now: float,
    save: Callable[[], None],
    read: Callable[[str], str | None] = scrape,
) -> Report:
    """One monitor pass. Updates the state in place."""
    report = Report(now=now, act=settings.act, schedule_max_age=settings.schedule_max_age_sec)
    labels = {pool.label for pool in settings.pools}
    try:
        repositories = covered(github, settings)
        jobs = scan(github, repositories, labels)
        hosts = [pool for pool in settings.pools if pool.name == "host"]
        owners = sorted({name.split("/")[0].lower() for name in repositories})
        reachable = {pool.name: online(github, owners, pool.label) for pool in hosts}
        present = {name: github.variable(name) for name in repositories}
    except (ApiError, KeyError, TypeError, ValueError) as error:
        # Fail closed: without GitHub's view, change nothing.
        warn(f"Could not read GitHub; changing nothing: {error}")
        report.errors = 1
        return report
    report.repositories = len(repositories)
    # The runs that were read still count: a list this long is itself a sign of an outage.
    for message in jobs.short:
        warn(message)
        report.errors += 1
    for pool in settings.pools:
        pool_state = state.pools.setdefault(pool.name, PoolState())
        texts = [read(url) for url in pool.endpoints]
        held = conditions(pool, settings, texts, jobs, reachable.get(pool.name), pool_state, now)
        report.pools[pool.name] = held
        change = advance(pool_state, held, settings, now, canary=settings.act)
        if change == "down":
            warn(f"The {pool.name} pool is down: {', '.join(held)}.")
        elif change == "up":
            log(f"The {pool.name} pool has recovered.")
        elif held:
            log(f"The {pool.name} pool shows: {', '.join(held)}.")
    for name in list(state.pools):
        if name not in report.pools:
            del state.pools[name]
    if settings.act:
        act(github, settings, state, repositories, jobs, present, report, save)
    elif any(pool.down for pool in state.pools.values()):
        warn(f"Alert only: a pool is down, and {VARIABLE} is left as it is.")
    report.down = {name: pool.down for name, pool in state.pools.items()}
    report.fallback = sum(1 for value in present.values() if value == "true")
    report.restarts = len(state.restarts)
    check_schedules(github, settings, report)
    return report


METRICS = {
    "engsys_monitor_generated_timestamp_seconds": "Unix time of the last monitor pass.",
    "engsys_monitor_errors": "Errors in the last monitor pass.",
    "engsys_monitor_act": "1 when the monitor acts, 0 when it only alerts.",
    "engsys_monitor_repositories": "Repositories the monitor covers.",
    "engsys_monitor_pool_down": "1 while the monitor holds the pool down.",
    "engsys_monitor_pool_condition": "1 for each down condition that holds now.",
    "engsys_monitor_fallback_repositories": "Covered repositories with ENGSYS_FALLBACK=true.",
    "engsys_monitor_restarts_pending": "Recorded runs whose restart is not finished.",
    "engsys_monitor_schedule_last_success_timestamp_seconds": "Last successful scheduled run.",
    "engsys_monitor_schedule_stale": "1 when no successful scheduled run is recent enough.",
}


def metrics(report: Report) -> str:
    series: dict[str, list[tuple[str, float]]] = {name: [] for name in METRICS}
    series["engsys_monitor_generated_timestamp_seconds"].append(("", report.now))
    series["engsys_monitor_errors"].append(("", report.errors))
    series["engsys_monitor_act"].append(("", int(report.act)))
    series["engsys_monitor_repositories"].append(("", report.repositories))
    series["engsys_monitor_fallback_repositories"].append(("", report.fallback))
    series["engsys_monitor_restarts_pending"].append(("", report.restarts))
    for pool, held in report.pools.items():
        series["engsys_monitor_pool_down"].append(
            (f'{{pool="{pool}"}}', int(report.down.get(pool, False)))
        )
        for condition in CONDITIONS:
            series["engsys_monitor_pool_condition"].append(
                (f'{{pool="{pool}",condition="{condition}"}}', int(condition in held))
            )
    for (name, workflow), last in report.schedules.items():
        labels = f'{{repository="{name}",workflow="{workflow}"}}'
        if last is not None:
            series["engsys_monitor_schedule_last_success_timestamp_seconds"].append((labels, last))
        stale = last is None or report.now - last > report.schedule_max_age
        series["engsys_monitor_schedule_stale"].append((labels, int(stale)))
    lines = []
    for name, text in METRICS.items():
        lines += [f"# HELP {name} {text}", f"# TYPE {name} gauge"]
        lines += [f"{name}{labels} {value:.15g}" for labels, value in series[name]]
    return "\n".join(lines) + "\n"


def force(github: GitHub, settings: Settings, *, on: bool, apply: bool) -> int:
    """Set or delete ENGSYS_FALLBACK_FORCE in every covered repository. Returns the failures."""
    failures = 0
    verb = "set" if on else "delete"
    for name in covered(github, settings):
        current = github.variable(name, FORCE)
        if (current == "true") if on else current is None:
            print(f"{name}: {FORCE} is already {'true' if on else 'absent'}.")
            continue
        if not apply:
            print(f"{name}: would {verb} {FORCE}.")
            continue
        path = f"/repos/{name}/actions/variables"
        try:
            if not on:
                github.call("DELETE", f"{path}/{FORCE}")
            elif current is None:
                github.call("POST", path, {"name": FORCE, "value": "true"})
            else:
                github.call("PATCH", f"{path}/{FORCE}", {"name": FORCE, "value": "true"})
        except ApiError as error:
            warn(f"Could not {verb} {FORCE} in {name}: {error}")
            failures += 1
            continue
        log(f"{verb.capitalize()} {FORCE} in {name}.")
    return failures


def force_main(argv: list[str], *, make: Callable[[Settings], GitHub] = GitHub) -> int:
    parser = argparse.ArgumentParser(
        prog="monitor.py force",
        description="Set or delete ENGSYS_FALLBACK_FORCE in every covered repository. "
        "Without --apply, only show what would change.",
    )
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--on", action="store_true", help="route every run to GitHub-hosted")
    choice.add_argument("--off", action="store_true", help="end the forced fallback")
    parser.add_argument("--apply", action="store_true", help="make the changes")
    args = parser.parse_args(argv)
    try:
        settings = parse(read_env(args.settings))
        check_private(settings.app_key)
        failures = force(make(settings), settings, on=args.on, apply=args.apply)
    except (SettingsError, ApiError, OSError, KeyError, TypeError) as error:
        warn(f"Force stopped: {error}")
        return 1
    return 1 if failures else 0


def main(
    argv: list[str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    make: Callable[[Settings], GitHub] = GitHub,
) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["force"]:
        return force_main(arguments[1:], make=make)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("output", type=Path, help="the metrics textfile to write")
    args = parser.parse_args(arguments)
    report = Report(now=clock(), act=False)
    try:
        settings = parse(read_env(args.settings))
        check_private(settings.app_key)
        state, invalid = recover_state(args.state)
        report = run_pass(
            settings,
            state,
            make(settings),
            now=report.now,
            save=lambda: save_state(args.state, state),
        )
        report.errors += invalid
        save_state(args.state, state)
    except (SettingsError, OSError, ValueError) as error:
        warn(f"Stopped: {error}")
        report.errors = report.errors + 1
    try:
        write_atomic(args.output, metrics(report), 0o644)
    except OSError as error:
        warn(f"Could not write metrics: {error}")
        return 1
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
