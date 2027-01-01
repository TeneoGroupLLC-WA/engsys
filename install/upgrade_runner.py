"""Upgrade registered host runner listeners in place, after their running jobs finish.

The deploy service runs this for each listener settings file. A listener whose installed files
already match this release and its settings is left alone. Otherwise the upgrade waits until
GitHub and the host show no job for the listener, stops it, replaces its files, checks its
sandbox again, and starts it if it was running. The GitHub registration is kept: the upgrade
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
from .install_common import InstallError, command, setting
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
# Written before an upgrade stops anything and removed once every listener is checked and
# started, so a retry after a failure finishes the upgrade and starts what was running.
UNFINISHED = "upgrade.json"
# The same for a host admission refresh. GitHub logins hold no dot, so no listener's control
# folder can have this name.
ADMISSION_UNFINISHED = CONTROL / "admission-upgrade.json"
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


def unfinished(item: Listener) -> dict[str, object] | None:
    """The record of this listener's interrupted upgrade, if one was interrupted."""
    text = installed_text(item.data / UNFINISHED)
    if not text:
        return None
    try:
        saved = json.loads(text)
    except ValueError:
        saved = None
    # A damaged record still marks the upgrade unfinished, and assumes the listener ran.
    return saved if isinstance(saved, dict) else {"running": True}


def mark(path: Path, value: dict[str, object], stage: Path) -> None:
    source = stage / path.name
    source.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    put(source, path, "0600")


def account(spec: HostSettings) -> pwd.struct_passwd:
    try:
        return pwd.getpwnam(spec.user)
    except KeyError as error:
        raise InstallError(f"The runner account {spec.user} does not exist.") from error


def journal(spec: HostSettings) -> Path:
    return Path(f"/etc/systemd/journald@{spec.journal_namespace}.conf.d")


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
            result[journal(spec) / name] = (value, "0644", "root")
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


def changes(item: Listener) -> list[str]:
    """What differs between the installed listener and this release: none means current."""
    found = []
    if unfinished(item) is not None:
        found.append("an unfinished upgrade")
    saved = record(item.data)
    if {key: value for key, value in saved.items() if key != "entries"} != release():
        found.append("the runner release")
    expected = {path: text for path, (text, _, _) in placed(item).items()}
    expected[item.data / "egress.nft"] = egress(item)
    expected |= loopback_files(item)
    if item.exporter is not None:
        expected |= install_metrics.files(item.spec, item.exporter)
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
    # A bad textfile directory must fail here, not after the listener has stopped.
    if item.exporter is not None:
        install_metrics.install(spec, item.exporter, apply=False)


def state(service: str) -> str:
    return command(
        "systemctl", "show", "-p", "ActiveState", "--value", service, capture=True
    ).strip()


def active(service: str) -> bool:
    return state(service) in ACTIVE


def busy(service: str) -> bool:
    """Whether the listener runs a job: a job runs under a worker process in its cgroup."""
    group = command("systemctl", "show", "-p", "ControlGroup", "--value", service, capture=True)
    group = group.strip().removeprefix("/")
    if not group:
        return False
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


def drain(
    item: Listener,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    remote: Callable[[Listener], bool] = github_busy,
) -> None:
    """Stop the listener once it has no job, waiting up to its drain limit.

    The listener is paused (frozen) before the last checks, so it cannot take a job, and it
    stays paused for longer than GitHub's job poll. It is stopped only if then neither the
    host nor GitHub shows a job. It is resumed before it is killed: systemd 259 refuses to
    stop or resume a unit that was killed while frozen, until the host reboots. A job that
    GitHub hands over between the resume and the kill is lost. A job that GitHub had not yet
    handed over waits in its queue until the listener is back.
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
            command("systemctl", "freeze", item.service, sudo=True)
            try:
                sleep(item.quiet_sec)
                idle = not busy(item.service) and not remote(item)
            finally:
                command("systemctl", "thaw", item.service, sudo=True)
            if idle:
                command("systemctl", "kill", "--signal=SIGKILL", item.service, sudo=True)
                # The kill counts as a failure, so stop also cancels the automatic restart.
                command("systemctl", "stop", item.service, sudo=True)
                command("systemctl", "reset-failed", item.service, sudo=True)
                return
        if clock() + DRAIN_POLL_SEC > deadline:
            raise InstallError(
                f"{item.service} still has a job after {item.drain_sec} s. It keeps running "
                "and nothing changed. Raise ENGSYS_RUNNER_DRAIN_SEC or retry later."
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


def publish_files(item: Listener, stage: Path) -> None:
    """Publish the listener's files while it is stopped. The record is written last, so an
    interrupted upgrade is found and repeated by the next one."""
    spec, data = item.spec, item.data
    saved = record(data)
    folder = stage / spec.unit
    folder.mkdir()
    previous = saved.get("entries")
    entries = [str(name) for name in previous] if isinstance(previous, list) else []
    if {key: value for key, value in saved.items() if key != "entries"} != release():
        bundle = packages(folder)
        # Keep the tree unreachable by the runner UID during privileged writes.
        command("chmod", "0700", str(spec.home), sudo=True)
        entries = replace_bundle(spec, bundle, entries)
        put(folder / "gitleaks", data / "gitleaks", "0750", spec.group)
        command("chmod", "0750", str(spec.home), sudo=True)
    directory(journal(spec))
    for path, (text, mode, group) in placed(item).items():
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
    saved_record = folder / RECORD
    saved_record.write_text(json.dumps(release() | {"entries": entries}) + "\n", "utf-8")
    put(saved_record, data / RECORD, "0640", spec.group)


def upgrade(
    group: list[Listener],
    *,
    admission: bool,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Drain and stop the listeners, publish their files, check them, and start the ones that
    were running. A failed drain starts the listeners it stopped again, unchanged."""
    for item in group:
        check(item)
        # An upgrade interrupted during its quiet period leaves the listener paused.
        if paused(item.service):
            command("systemctl", "thaw", item.service, sudo=True)
    states = {item.service: state(item.service) for item in group}
    halted = [service for service, value in states.items() if value not in (*ACTIVE, "inactive")]
    if halted:
        raise InstallError(
            f"{', '.join(halted)} stopped on an error. Inspect its journal and start or stop it "
            "by hand before the next deploy."
        )
    # A listener an interrupted upgrade stopped counts as running, so it starts again.
    earlier = {item.service: unfinished(item) for item in group}

    def was_running(item: Listener) -> bool:
        saved = earlier[item.service]
        return states[item.service] in ACTIVE or (
            saved is not None and saved.get("running") is not False
        )

    running = [item for item in group if was_running(item)]
    # Refuse before recording anything when a running listener cannot be drained.
    for item in running:
        if states[item.service] in ACTIVE:
            if os.geteuid() != 0:
                raise InstallError(
                    f"{item.service} is running. Upgrade it through the deploy service, which "
                    "asks GitHub whether it has a job, or stop it by hand first."
                )
            if item.status is None:
                raise InstallError(item.status_error)
    with TemporaryDirectory(prefix="engsys-runner-upgrade-") as folder:
        stage = Path(folder)
        # An existing record is kept as it is: rewriting it would briefly remove it.
        for item in group:
            if earlier[item.service] is None:
                mark(item.data / UNFINISHED, {"running": item in running}, stage)
        if admission and not installed_text(ADMISSION_UNFINISHED):
            mark(ADMISSION_UNFINISHED, {"started": True}, stage)
        stopped: list[Listener] = []
        try:
            for item in running:
                if states[item.service] in ACTIVE:
                    drain(item, sleep, clock)
                    # Only a listener this attempt stopped is started again on a failure:
                    # one that was already stopped may still need its files repaired.
                    stopped.append(item)
        except BaseException:
            for item in stopped:
                with suppress(subprocess.CalledProcessError):
                    command("systemctl", "start", item.service, sudo=True)
            raise
        for item in group:
            publish_files(item, stage)
        if admission:
            install_job_slots.refresh_admission(stage, install_job_slots.installed_runners())
    for item in group:
        verify_sandbox(item.spec, item.data)
        if item.exporter is not None:
            install_metrics.install(item.spec, item.exporter, apply=True)
    for item in running:
        command("systemctl", "start", item.service, sudo=True)
        command("systemctl", "is-active", item.service, sudo=True)
    # Only now is the upgrade finished: the next deploy finds these listeners current.
    command(
        "rm",
        "-f",
        "--",
        *(str(item.data / UNFINISHED) for item in group),
        *((str(ADMISSION_UNFINISHED),) if admission else ()),
        sudo=True,
    )


def apply(
    settings: list[dict[str, str]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Upgrade each listener whose files differ from this release, one at a time. New host
    admission code needs every listener stopped at once, so then all of them upgrade together.
    """
    listeners = [listener(values) for values in settings]
    services = [item.service for item in listeners]
    if len(set(services)) != len(services):
        raise InstallError("Two runner settings files name the same listener.")
    pending = {item.service: changes(item) for item in listeners}
    for item in listeners:
        print(f"Runner listener {item.service}: {', '.join(pending[item.service]) or 'current'}.")
    if install_job_slots.pending() or installed_text(ADMISSION_UNFINISHED):
        print("Host job admission: refresh.")
        # Admission refuses any listener that is not inactive, a failed one included.
        others = [
            spec.unit
            for spec in install_job_slots.installed_runners().values()
            if spec.unit not in services and state(spec.unit) != "inactive"
        ]
        if others:
            raise InstallError(
                "New host job admission code needs every listener stopped, and these have no "
                f"deploy settings: {', '.join(others)}. Add their settings or stop them."
            )
        upgrade(listeners, admission=True, sleep=sleep, clock=clock)
        return
    for item in listeners:
        if pending[item.service]:
            upgrade([item], admission=False, sleep=sleep, clock=clock)
