"""Upgrade registered host runner listeners in place, after their running jobs finish.

The deploy service runs this for each listener settings file. A listener whose installed files
already match this release and its settings is left alone. Otherwise the upgrade records that it
is pending, waits until GitHub and the host show no job for the listener, stops it, replaces its
files, checks its sandbox again, and starts it if its unit is enabled. A step that fails stops
the upgrade and leaves it pending for the next run. The GitHub registration is kept: the upgrade
never reads, copies or replaces the registration files, and never registers a runner.
Preparing and registering a listener stay with the operator.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from engsys.host_config import HostSettings, host_settings

from . import firewall, install_job_slots, install_metrics, loopback, runner_status, runtime, units
from .install_common import InstallError, command, journal_config, setting
from .install_runner import (
    CONTROL,
    GITLEAKS_SHA256,
    GITLEAKS_VERSION,
    LOOPBACK_DROP_IN,
    RUNNER_SHA256,
    RUNNER_VERSION,
    SYSTEMD,
    check_firewall,
    check_root,
    check_storage,
    directory,
    firewall_table,
    packages,
    plan,
    publish_egress,
    publish_loopback,
    put,
    read_plan,
    runtime_manifest,
    verify_sandbox,
)
from .install_vm import installed_text

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
WORKER = "Runner.Worker"
RECORD = "release.json"
# The records that earlier releases wrote for an unfinished upgrade. This release records it in
# RECORD, so a leftover file is refused rather than ignored.
OLD_RECORD = "upgrade.json"
OLD_ADMISSION_RECORD = CONTROL / "admission-upgrade.json"
# Keys that mark RECORD as a pending upgrade, and whether host admission was changing.
PENDING = "pending"
ADMISSION = "admission"
# A drop-in that lasts until the reboot. It keeps systemd from restarting a killed listener.
RUNTIME_UNITS = Path("/run/systemd/system")
HOLD = "90-engsys-upgrade.conf"
STOP_POLL_SEC = 1
# How long a killed listener may take to stop.
STOP_SEC = 90
DRAIN_POLL_SEC = 15
# How long a paused listener waits before the last checks. It is longer than GitHub's job
# poll, so a job that GitHub was handing over when the pause began shows as busy.
QUIET_SEC = "90"
# How long an upgrade waits for a listener's running job by default.
DRAIN_SEC = "3600"
# Settings a GitHub registration or the prepared storage depends on. Changing one needs a new
# listener, prepared and registered by hand.
FIXED = (
    "mount",
    "uuid",
    "repository",
    "name",
    "user",
    "group",
    "label",
    "github_group",
    "instance",
)
# Release entries start with a letter or digit, so no name can reach the registration files,
# which start with a dot, or the runner's own folders, which start with an underscore.
ENTRY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
ACTIVE = ("active", "activating", "reloading")


class DrainTimeout(InstallError):
    """A listener kept its job for longer than the upgrade waits."""


@dataclass(frozen=True)
class Listener:
    spec: HostSettings
    data: Path
    drain_sec: int
    exporter: Path | None
    quiet_sec: int = int(QUIET_SEC)
    status: runner_status.StatusApp | None = None
    status_error: str = ""

    @property
    def service(self) -> str:
        return f"{self.spec.unit}.service"


def listener(values: dict[str, str]) -> Listener:
    spec = host_settings(values)
    key = "ENGSYS_RUNNER_DRAIN_SEC"
    drain = int(setting({key: values.get(key, DRAIN_SEC)}, key, r"[1-9][0-9]{0,5}"))
    exporter = values.get("ENGSYS_METRICS_TEXTFILE_DIR")
    key = "ENGSYS_RUNNER_QUIET_SEC"
    quiet = int(setting({key: values.get(key, QUIET_SEC)}, key, r"(?:[6-9][0-9]|[1-9][0-9]{2,3})"))
    # The status App is needed only to stop a running listener, so a missing one is an error
    # only then.
    try:
        status, error = runner_status.status_app(values), ""
    except InstallError as problem:
        status, error = None, str(problem)
    return Listener(
        spec,
        CONTROL / spec.registration_key,
        drain,
        Path(exporter) if exporter else None,
        quiet,
        status,
        error,
    )


def release() -> dict[str, str]:
    """The pinned packages this release installs."""
    return {
        "runner": RUNNER_VERSION,
        "runner_sha256": RUNNER_SHA256,
        "gitleaks": GITLEAKS_VERSION,
        "gitleaks_sha256": GITLEAKS_SHA256,
    }


def record(data: Path) -> dict[str, object]:
    """What the last upgrade installed, or nothing for a listener installed before records."""
    text = installed_text(data / RECORD)
    if not text:
        return {}
    try:
        saved = json.loads(text)
    except ValueError:
        return {}
    return saved if isinstance(saved, dict) else {}


def mark(item: Listener, value: dict[str, object], stage: Path) -> None:
    source = stage / f"{item.spec.unit}-{RECORD}"
    source.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    put(source, item.data / RECORD, "0640", item.spec.group)


def account(spec: HostSettings) -> pwd.struct_passwd:
    try:
        return pwd.getpwnam(spec.user)
    except KeyError as error:
        raise InstallError(f"The runner account {spec.user} does not exist.") from error


def journal(spec: HostSettings) -> Path:
    return journal_config(spec.journal_namespace)


def placed(item: Listener) -> dict[Path, tuple[str, str, str]]:
    """Each file the runner installer writes from the settings and code: text, mode and group."""
    spec, data = item.spec, item.data
    user = account(spec)
    manifest = runtime_manifest(spec, user.pw_uid, user.pw_gid)
    files = units.files(spec, data) | {"runtime.json": json.dumps(asdict(manifest)) + "\n"}
    result = {}
    for name, value in files.items():
        if name.endswith((".service", ".timer")):
            result[SYSTEMD / name] = (value, "0644", "root")
        elif name == "retention.conf":
            result[journal(spec)] = (value, "0644", "root")
        elif name == "reserve.sh":
            result[data / name] = (value, "0750", spec.group)
        else:
            result[data / name] = (value, "0640", spec.group)
    code = Path(runtime.__file__).resolve().read_text(encoding="utf-8")
    result[data / "runtime.py"] = (code, "0640", spec.group)
    result[data / "plan.json"] = (plan(spec), "0640", spec.group)
    return result


def egress(item: Listener) -> str:
    spec = item.spec
    user = account(spec)
    return firewall.policy(firewall_table(spec), user.pw_uid, spec.dns, spec.denied_networks)


def loopback_files(item: Listener) -> dict[Path, str]:
    """The private loopback drop-in and launcher, empty when the option is off."""
    drop_in = SYSTEMD / f"{item.spec.unit}.service.d" / LOOPBACK_DROP_IN
    if not item.spec.private_loopback:
        return {drop_in: ""}
    launcher = Path(loopback.__file__).resolve().read_text(encoding="utf-8")
    return {drop_in: units.LOOPBACK_DROP_IN, item.data / loopback.LAUNCHER: launcher}


def installed_release(saved: dict[str, object]) -> dict[str, object]:
    return {key: saved[key] for key in release() if key in saved}


def changes(item: Listener) -> list[str]:
    """What differs between the installed listener and this release: none means current."""
    found = []
    saved = record(item.data)
    if saved.get(PENDING):
        found.append("an unfinished upgrade")
    if installed_release(saved) != release():
        found.append("the runner release")
    expected = {path: text for path, (text, _, _) in placed(item).items()}
    expected[item.data / "egress.nft"] = egress(item)
    expected |= loopback_files(item)
    found += [path.name for path, text in expected.items() if installed_text(path) != text]
    return found


def check(item: Listener) -> None:
    """Refuse a listener the deploy service cannot upgrade, before anything changes."""
    spec, data = item.spec, item.data
    unregistered = InstallError(
        f"{item.service} is not registered. Prepare and register it by hand: the deploy "
        "service upgrades registered listeners only."
    )
    check_storage(spec, data)
    try:
        check_root(data, must_exist=True)
        check_root(spec.home, must_exist=True)
    except FileNotFoundError as error:
        raise unregistered from error
    if "registered" not in command("ls", "-1A", str(data), sudo=True, capture=True).split():
        raise unregistered
    try:
        prepared = json.loads(read_plan(data))
        if not isinstance(prepared, dict):
            raise ValueError
    except ValueError as error:
        raise InstallError(f"The prepared settings of {item.service} are unreadable.") from error
    requested = json.loads(plan(spec))
    fixed = [key for key in FIXED if prepared.get(key) != requested.get(key)]
    if fixed:
        raise InstallError(
            f"The settings change {', '.join(fixed)} of {item.service}, which needs a new "
            "registration. Prepare and register a new listener by hand."
        )
    check_firewall(installed=True)


def state(service: str) -> str:
    return command(
        "systemctl", "show", "-p", "ActiveState", "--value", service, capture=True
    ).strip()


def active(service: str) -> bool:
    return state(service) in ACTIVE


def busy(service: str) -> bool:
    """Whether the listener runs a job: a job runs under a worker process in its cgroup. A unit
    whose cgroup systemd does not name counts as busy, since nothing shows that it is idle."""
    group = command("systemctl", "show", "-p", "ControlGroup", "--value", service, capture=True)
    group = group.strip().removeprefix("/")
    if not group:
        return True
    for procs in sorted((CGROUP / group).rglob("cgroup.procs")):
        for pid in procs.read_text(encoding="ascii").split():
            try:
                name = (PROC / pid / "comm").read_text(encoding="utf-8").strip()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if name == WORKER:
                return True
    return False


def paused(service: str) -> bool:
    """Whether systemd holds the listener frozen, or is freezing it."""
    value = command("systemctl", "show", "-p", "FreezerState", "--value", service, capture=True)
    return value.strip() not in ("", "running")


def github_busy(item: Listener) -> bool:
    if item.status is None:
        raise InstallError(item.status_error)
    return runner_status.busy(item.status, item.spec)


def hold_path(service: str) -> Path:
    return RUNTIME_UNITS / f"{service}.d" / HOLD


def hold(service: str) -> None:
    """Turn off the listener's automatic restart until the drop-in is released."""
    path = hold_path(service)
    with TemporaryDirectory(prefix="engsys-runner-hold-") as folder:
        source = Path(folder) / HOLD
        source.write_text("[Service]\nRestart=no\n", encoding="utf-8")
        directory(path.parent)
        put(source, path)
    command("systemctl", "daemon-reload", sudo=True)


def release_hold(service: str) -> None:
    command("rm", "-f", "--", str(hold_path(service)), sudo=True)
    command("systemctl", "daemon-reload", sudo=True)


def settle(service: str, sleep: Callable[[float], None], clock: Callable[[], float]) -> None:
    """Wait until systemd shows the killed listener stopped, then release the drop-in. It stays
    if the listener does not stop, so it cannot start again and take a job."""
    deadline = clock() + STOP_SEC
    while state(service) not in ("inactive", "failed"):
        if clock() >= deadline:
            raise InstallError(
                f"{service} did not stop after it was killed. Inspect it with `systemctl "
                f"status {service}`. Once it has stopped, run `systemctl reset-failed "
                f"{service}` and retry. {hold_path(service)} keeps it from restarting."
            )
        sleep(STOP_POLL_SEC)
    command("systemctl", "reset-failed", service, sudo=True)
    if state(service) != "inactive":
        raise InstallError(f"{service} is not inactive after it was stopped. Inspect its journal.")
    release_hold(service)


def pause_and_stop(
    item: Listener,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    remote: Callable[[Listener], bool],
) -> bool:
    """Pause the listener and stop it if it has no job. Unless it was killed, it is resumed
    and restarts as before, whatever failed."""
    service = item.service
    killed = False
    try:
        hold(service)
        value = command("systemctl", "show", "-p", "Restart", "--value", service, capture=True)
        if value.strip() != "no":
            raise InstallError(f"Could not turn off the automatic restart of {service}.")
        command("systemctl", "freeze", service, sudo=True)
        sleep(item.quiet_sec)
        if not busy(service) and not remote(item):
            command("systemctl", "kill", "--signal=SIGKILL", service, sudo=True)
            killed = True
            settle(service, sleep, clock)
    finally:
        if not killed:
            command("systemctl", "thaw", service, sudo=True)
            release_hold(service)
    return killed


def drain(
    item: Listener,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    remote: Callable[[Listener], bool] = github_busy,
) -> None:
    """Stop the listener once it has no job, waiting up to its drain limit.

    The listener is paused (frozen) before the last checks, so it cannot take a job, and it
    stays paused for longer than GitHub's job poll. It is stopped only if then neither the
    host nor GitHub shows a job. It is killed while still paused, because a plain stop first
    resumes it, and a job GitHub hands over in that moment would be cancelled. A job that
    GitHub had not yet handed over waits in its queue until the listener is back.
    """
    if os.geteuid() != 0:
        raise InstallError(
            f"{item.service} is running. Upgrade it through the deploy service, which asks "
            "GitHub whether it has a job, or stop it by hand first."
        )
    deadline = clock() + item.drain_sec
    while True:
        # A listener that systemd is starting or reloading cannot be paused yet.
        if state(item.service) == "active" and not busy(item.service):
            if pause_and_stop(item, sleep, clock, remote):
                return
        if clock() + DRAIN_POLL_SEC > deadline:
            raise DrainTimeout(
                f"{item.service} still has a job after {item.drain_sec} s. It keeps running "
                "and nothing changed for it. Raise ENGSYS_RUNNER_DRAIN_SEC or retry later."
            )
        print(f"Draining: waiting for {item.service} to finish its job.", flush=True)
        sleep(DRAIN_POLL_SEC)


def replace_bundle(spec: HostSettings, bundle: Path, previous: list[str]) -> list[str]:
    """Replace the runner's program files and keep its registration and folders."""
    entries = sorted(path.name for path in bundle.iterdir())
    names = sorted({*entries, *previous})
    unexpected = [name for name in names if not ENTRY.fullmatch(name)]
    if unexpected:
        raise InstallError(f"Unexpected runner release entry: {unexpected[0]}.")
    command("rm", "-rf", "--", *(str(spec.home / name) for name in names), sudo=True)
    installed = [str(spec.home / name) for name in entries]
    command(
        "cp",
        "-a",
        "--no-preserve=ownership",
        *(str(bundle / name) for name in entries),
        str(spec.home),
        sudo=True,
    )
    command("chgrp", "-Rh", spec.group, *installed, sudo=True)
    command("chmod", "-R", "u=rwX,g=rX,o=", *installed, sudo=True)
    return entries


def publish_files(item: Listener, stage: Path, admission: bool) -> dict[str, object]:
    """Publish the listener's files while it is stopped, and return the record of them. The
    record stays pending until the listener is checked and started."""
    spec, data = item.spec, item.data
    saved = record(data)
    folder = stage / spec.unit
    folder.mkdir()
    previous = saved.get("entries")
    entries = [str(name) for name in previous] if isinstance(previous, list) else []
    if installed_release(saved) != release():
        bundle = packages(folder)
        # Keep the tree unreachable by the runner UID during privileged writes.
        command("chmod", "0700", str(spec.home), sudo=True)
        entries = replace_bundle(spec, bundle, entries)
        put(folder / "gitleaks", data / "gitleaks", "0750", spec.group)
        command("chmod", "0750", str(spec.home), sudo=True)
    for path, (text, mode, group) in placed(item).items():
        if path == journal(spec):
            install_job_slots.publish_journal(spec.journal_namespace, text, folder)
            continue
        source = folder / path.name
        source.write_text(text, encoding="utf-8")
        put(source, path, mode, group)
    policy = folder / "egress.nft"
    policy.write_text(egress(item), encoding="utf-8")
    publish_egress(policy, data, spec.group)
    command("systemctl", "daemon-reload", sudo=True)
    # Load the new policy, so the watch checks the table against it.
    command("systemctl", "restart", f"{spec.unit}-egress.service", sudo=True)
    publish_loopback(spec, data, folder)
    installed: dict[str, object] = release() | {"entries": entries}
    mark(item, installed | {PENDING: True, ADMISSION: admission}, folder)
    return installed


def enabled(service: str) -> bool:
    value = command("systemctl", "show", "-p", "UnitFileState", "--value", service, capture=True)
    return value.strip().startswith("enabled")


def refuse(group: list[Listener]) -> dict[str, str]:
    """Raise for anything that stops these listeners from upgrading, before anything changes.
    Return the state of each."""
    for item in group:
        check(item)
    states = {item.service: state(item.service) for item in group}
    halted = [service for service, value in states.items() if value not in (*ACTIVE, "inactive")]
    if halted:
        raise InstallError(
            f"{', '.join(halted)} stopped on an error. Inspect the journal, run `systemctl "
            f"reset-failed {' '.join(halted)}`, then retry."
        )
    for item in group:
        if states[item.service] in ACTIVE:
            if os.geteuid() != 0:
                raise InstallError(
                    f"{item.service} is running. Upgrade it through the deploy service, which "
                    "asks GitHub whether it has a job, or stop it by hand first."
                )
            if item.status is None:
                raise InstallError(item.status_error)
    return states


def start(listeners: list[Listener]) -> list[str]:
    """Try to start each listener, and return the ones that did not start."""
    failed = []
    for item in listeners:
        try:
            command("systemctl", "start", item.service, sudo=True)
            command("systemctl", "is-active", item.service, sudo=True)
        except subprocess.CalledProcessError:
            failed.append(item.service)
    return failed


def upgrade(
    group: list[Listener],
    *,
    admission: bool,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Record the upgrade as pending, drain and stop the listeners, publish their files, check
    them, and start the enabled ones."""
    states = refuse(group)
    for item in group:
        # An upgrade that was killed during its quiet period leaves the listener paused.
        if paused(item.service):
            command("systemctl", "thaw", item.service, sudo=True)
        if installed_text(hold_path(item.service)):
            release_hold(item.service)
    running = [item for item in group if states[item.service] in ACTIVE]
    with TemporaryDirectory(prefix="engsys-runner-upgrade-") as folder:
        stage = Path(folder)
        earlier = {item.service: record(item.data) for item in group}
        # Recorded before anything stops, so a run that dies here is finished by the next.
        for item in group:
            mark(item, earlier[item.service] | {PENDING: True, ADMISSION: admission}, stage)
        stopped: list[Listener] = []
        try:
            for item in running:
                drain(item, sleep, clock)
                stopped.append(item)
        except DrainTimeout:
            # Nothing changed, so the earlier records come back, except for a listener that
            # does not start again.
            failed = start(stopped)
            for item in group:
                if item.service not in failed:
                    mark(item, earlier[item.service], stage)
            raise
        except BaseException:
            for item in stopped:
                with suppress(subprocess.CalledProcessError):
                    command("systemctl", "start", item.service, sudo=True)
            raise
        installed = {item.service: publish_files(item, stage, admission) for item in group}
        if admission:
            install_job_slots.refresh_admission(stage, install_job_slots.installed_runners())
        for item in group:
            verify_sandbox(item.spec, item.data)
            if item.exporter is not None:
                install_metrics.install(item.spec, item.exporter, apply=True)
        starting = [item for item in group if enabled(item.service)]
        for item in running:
            if item not in starting:
                print(f"{item.service} was running but is disabled, so it stays stopped.")
        failed = start(starting)
        for item in group:
            if item.service not in failed:
                mark(item, installed[item.service], stage)
    if failed:
        raise InstallError(
            f"Did not start: {', '.join(failed)}. Inspect the journal, run `systemctl "
            f"reset-failed {' '.join(failed)}`, then retry."
        )


@dataclass(frozen=True)
class Upgrade:
    listeners: list[Listener]
    pending: dict[str, list[str]]
    admission: bool


def preflight(settings: list[dict[str, str]]) -> Upgrade:
    """Work out what to upgrade, and refuse what cannot be, without changing anything."""
    listeners = [listener(values) for values in settings]
    services = [item.service for item in listeners]
    if len(set(services)) != len(services):
        raise InstallError("Two runner settings files name the same listener.")
    leftovers = [OLD_ADMISSION_RECORD, *(item.data / OLD_RECORD for item in listeners)]
    for path in leftovers:
        if installed_text(path):
            raise InstallError(
                f"An earlier release left an unfinished upgrade in {path}. Check that the "
                "listeners are started, remove the file, then retry."
            )
    pending = {item.service: changes(item) for item in listeners}
    admission = install_job_slots.pending() or any(
        record(item.data).get(ADMISSION) for item in listeners
    )
    if admission:
        others = [
            spec.unit
            for spec in install_job_slots.installed_runners().values()
            if f"{spec.unit}.service" not in services
        ]
        if others:
            raise InstallError(
                "New host job admission code upgrades every listener, and these have no deploy "
                f"settings: {', '.join(others)}. Add their settings."
            )
    refuse([item for item in listeners if admission or pending[item.service]])
    return Upgrade(listeners, pending, admission)


def apply(
    settings: list[dict[str, str]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Upgrade each listener whose files differ from this release, one at a time. New host
    admission code needs every listener stopped at once, so then all of them upgrade together.
    """
    found = preflight(settings)
    for item in found.listeners:
        differences = ", ".join(found.pending[item.service]) or "current"
        print(f"Runner listener {item.service}: {differences}.")
    if found.admission:
        print("Host job admission: refresh.")
        upgrade(found.listeners, admission=True, sleep=sleep, clock=clock)
    else:
        for item in found.listeners:
            if found.pending[item.service]:
                upgrade([item], admission=False, sleep=sleep, clock=clock)
