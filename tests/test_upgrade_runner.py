import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from engsys.host_config import host_settings
from install import install_runner, loopback, runtime, units
from install import upgrade_runner as upgrade
from install.install_common import InstallError

VALUES = {
    "ENGSYS_DATA_MOUNT": "/srv/example-ci",
    "ENGSYS_DATA_UUID": "01234567-abcd-4321-8134-987654321abc",
    "ENGSYS_GITHUB_REPOSITORY": "Example-Org/example-project",
    "ENGSYS_RUNNER_NAME": "pilot",
    "ENGSYS_RUNNER_USER": "ci-runner",
    "ENGSYS_RUNNER_GROUP": "ci-group",
    "ENGSYS_RUNNER_LABEL": "engsys-example-ci",
    "ENGSYS_DNS_RESOLVER": "127.0.0.53",
}
ACCOUNT = SimpleNamespace(pw_uid=1500, pw_gid=1600)


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setattr(
        upgrade.pwd,
        "getpwnam",
        lambda name: ACCOUNT if name == "ci-runner" else pytest.fail(name),
    )


STATUS = {
    "ENGSYS_RUNNER_STATUS_APP_ID": "12345",
    "ENGSYS_RUNNER_STATUS_APP_KEY_FILE": "/etc/x/key.pem",
}


def item(values=None, **changes):
    found = upgrade.listener(VALUES | (values or {}))
    return replace(found, **changes) if changes else found


def test_listener_reads_its_drain_limit_and_exporter():
    plain = item()
    assert plain.spec == host_settings(VALUES)
    assert plain.data == Path("/etc/engsys/runners/example-org")
    assert plain.drain_sec == 3600
    assert plain.exporter is None
    assert plain.service == "engsys-example-org.service"
    tuned = item({"ENGSYS_RUNNER_DRAIN_SEC": "999999", "ENGSYS_METRICS_TEXTFILE_DIR": "/var/m"})
    assert tuned.drain_sec == 999999
    assert tuned.exporter == Path("/var/m")
    assert item({"ENGSYS_METRICS_TEXTFILE_DIR": ""}).exporter is None
    for value in ("0", "1000000", "ten"):
        with pytest.raises(InstallError, match="ENGSYS_RUNNER_DRAIN_SEC"):
            item({"ENGSYS_RUNNER_DRAIN_SEC": value})


def test_record_reads_the_saved_release_or_nothing(monkeypatch):
    texts = {}
    monkeypatch.setattr(upgrade, "installed_text", lambda path: texts.get(path, ""))
    data = Path("/control")
    assert upgrade.record(data) == {}
    texts[data / "release.json"] = '{"runner": "1"}'
    assert upgrade.record(data) == {"runner": "1"}
    texts[data / "release.json"] = "not json"
    assert upgrade.record(data) == {}
    texts[data / "release.json"] = "[1]"
    assert upgrade.record(data) == {}


def test_release_names_the_pinned_packages():
    assert upgrade.release() == {
        "runner": install_runner.RUNNER_VERSION,
        "runner_sha256": install_runner.RUNNER_SHA256,
        "gitleaks": install_runner.GITLEAKS_VERSION,
        "gitleaks_sha256": install_runner.GITLEAKS_SHA256,
    }


def test_missing_account_is_an_install_error(monkeypatch):
    def missing(name):
        raise KeyError(name)

    monkeypatch.setattr(upgrade.pwd, "getpwnam", missing)
    with pytest.raises(InstallError, match="ci-runner does not exist"):
        upgrade.account(host_settings(VALUES))


def test_placed_matches_what_the_installer_prepares():
    listener = item()
    spec, data = listener.spec, listener.data
    files = upgrade.placed(listener)
    journal = Path(f"/etc/systemd/journald@{spec.journal_namespace}.conf.d")
    assert upgrade.journal(spec) == journal
    rendered = units.files(spec, data)
    service = f"{spec.unit}.service"
    assert files[install_runner.SYSTEMD / service] == (rendered[service], "0644", "root")
    assert files[journal / "retention.conf"] == (rendered["retention.conf"], "0644", "root")
    assert files[data / "reserve.sh"] == (rendered["reserve.sh"], "0750", "ci-group")
    manifest = install_runner.runtime_manifest(spec, 1500, 1600)
    assert files[data / "runtime.json"] == (
        json.dumps(vars(manifest)) + "\n",
        "0640",
        "ci-group",
    )
    code = Path(runtime.__file__).read_text()
    assert files[data / "runtime.py"] == (code, "0640", "ci-group")
    assert files[data / "plan.json"] == (install_runner.plan(spec), "0640", "ci-group")
    # Every destination, written out: a file put anywhere else leaves systemd running the old one.
    systemd = Path("/etc/systemd/system")
    unit = "engsys-example-org"
    control = Path("/etc/engsys/runners/example-org")
    assert {path: (mode, group) for path, (_, mode, group) in files.items()} == {
        systemd / f"{unit}.service": ("0644", "root"),
        systemd / f"{unit}-egress.service": ("0644", "root"),
        systemd / f"{unit}-watch.service": ("0644", "root"),
        systemd / f"{unit}-watch.timer": ("0644", "root"),
        journal / "retention.conf": ("0644", "root"),
        control / "reserve.sh": ("0750", "ci-group"),
        control / "runtime.json": ("0640", "ci-group"),
        control / "runtime.py": ("0640", "ci-group"),
        control / "plan.json": ("0640", "ci-group"),
    }
    # And each unit's file holds that unit's text.
    for name in (f"{unit}-egress.service", f"{unit}-watch.service", f"{unit}-watch.timer"):
        assert files[systemd / name][0] == rendered[name]


def test_egress_uses_the_listener_table_and_account(monkeypatch):
    seen = []
    monkeypatch.setattr(upgrade.firewall, "policy", lambda *args: seen.append(args) or "rules")
    listener = item()
    assert upgrade.egress(listener) == "rules"
    table = "engsys_" + hashlib.sha256(b"example-org").hexdigest()[:24]
    assert install_runner.runtime_manifest(listener.spec, 1500, 1600).table == table
    assert seen == [(table, 1500, "127.0.0.53", ())]


def test_loopback_files_follow_the_option():
    plain = item()
    drop_in = (
        install_runner.SYSTEMD / f"{plain.spec.unit}.service.d" / "60-engsys-private-loopback.conf"
    )
    assert upgrade.loopback_files(plain) == {drop_in: ""}
    enabled = item({"ENGSYS_PRIVATE_LOOPBACK": "true"})
    launcher = Path(loopback.__file__).read_text()
    assert upgrade.loopback_files(enabled) == {
        drop_in: units.LOOPBACK_DROP_IN,
        enabled.data / loopback.LAUNCHER: launcher,
    }


@pytest.fixture
def installed(monkeypatch):
    """A listener whose installed files match this release."""
    listener = item()
    texts = {path: text for path, (text, _, _) in upgrade.placed(listener).items()}
    texts[listener.data / "egress.nft"] = upgrade.egress(listener)
    texts[listener.data / "release.json"] = json.dumps(upgrade.release() | {"entries": ["bin"]})
    monkeypatch.setattr(upgrade, "installed_text", lambda path: texts.get(path, ""))
    return SimpleNamespace(listener=listener, texts=texts)


def test_changes_finds_nothing_on_a_current_listener(installed):
    assert upgrade.changes(installed.listener) == []


def test_changes_names_each_differing_file(installed):
    data = installed.listener.data
    installed.texts[data / "runtime.py"] = "old"
    installed.texts[data / "egress.nft"] = "old"
    installed.texts[data / "release.json"] = json.dumps({"runner": "0.1", "entries": []})
    assert upgrade.changes(installed.listener) == ["the runner release", "runtime.py", "egress.nft"]


def test_changes_finds_an_unfinished_upgrade(installed):
    installed.texts[installed.listener.data / "upgrade.json"] = '{"running": false}'
    assert upgrade.changes(installed.listener) == ["an unfinished upgrade"]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("", None),
        ('{"running": false}', {"running": False}),
        ("not json", {"running": True}),
        ("[1]", {"running": True}),
    ],
)
def test_unfinished_reads_the_record_and_assumes_the_worst(monkeypatch, text, found):
    listener = item()
    paths = []
    monkeypatch.setattr(upgrade, "installed_text", lambda path: paths.append(path) or text)
    assert upgrade.unfinished(listener) == found
    assert paths == [listener.data / "upgrade.json"]


def test_a_damaged_upgrade_record_still_marks_the_upgrade_unfinished(monkeypatch, tmp_path):
    (tmp_path / "upgrade.json").write_bytes(b"\xff")
    # As root, the command runs without sudo.
    monkeypatch.setattr(upgrade.os, "geteuid", lambda: 0)
    assert upgrade.unfinished(item(data=tmp_path)) == {"running": True}


def test_mark_writes_a_root_only_record(monkeypatch, tmp_path):
    puts = []
    monkeypatch.setattr(upgrade, "put", lambda *args: puts.append(args))
    target = Path("/etc/engsys/runners/example-org/upgrade.json")
    upgrade.mark(target, {"running": True}, tmp_path)
    assert puts == [(tmp_path / "upgrade.json", target, "0600")]
    assert (tmp_path / "upgrade.json").read_text() == '{"running": true}\n'


def test_changes_installs_an_enabled_loopback(installed):
    enabled = item({"ENGSYS_PRIVATE_LOOPBACK": "true"})
    assert upgrade.changes(enabled) == [
        "60-engsys-private-loopback.conf",
        loopback.LAUNCHER,
    ]


def test_changes_finds_a_collector_that_writes_to_another_directory(installed):
    old = item({"ENGSYS_METRICS_TEXTFILE_DIR": "/var/old"})
    installed.texts.update(upgrade.install_metrics.files(old.spec, old.exporter))
    assert upgrade.changes(old) == []
    moved = item({"ENGSYS_METRICS_TEXTFILE_DIR": "/var/new"})
    assert upgrade.changes(moved) == [f"{moved.spec.unit}-metrics.service"]


def test_changes_finds_a_missing_or_outdated_collector(installed):
    enabled = item({"ENGSYS_METRICS_TEXTFILE_DIR": "/var/m"})
    unit = enabled.spec.unit
    every = [f"{unit}-metrics.service", f"{unit}-metrics.timer", "metrics.py"]
    assert upgrade.changes(enabled) == every
    installed.texts.update(upgrade.install_metrics.files(enabled.spec, enabled.exporter))
    program = next(path for path in installed.texts if path.name == "metrics.py")
    installed.texts[program] = "old"
    assert upgrade.changes(enabled) == ["metrics.py"]


@pytest.fixture
def checks(monkeypatch):
    log = []
    listing = {"value": "plan.json\nregistered\nruntime.json\n"}
    prepared = {"value": install_runner.plan(host_settings(VALUES))}
    monkeypatch.setattr(
        upgrade, "check_storage", lambda spec, data: log.append(("storage", spec.unit, data))
    )
    monkeypatch.setattr(
        upgrade, "check_root", lambda path, must_exist=False: log.append(("root", path, must_exist))
    )
    monkeypatch.setattr(upgrade, "check_firewall", lambda installed: log.append(("fw", installed)))
    monkeypatch.setattr(
        upgrade,
        "read_plan",
        lambda data: prepared["value"] if data.name == "example-org" else pytest.fail(data),
    )

    def command(*args, **kwargs):
        log.append((args, kwargs))
        return listing["value"]

    monkeypatch.setattr(upgrade, "command", command)
    return SimpleNamespace(log=log, listing=listing, prepared=prepared)


def test_check_accepts_a_registered_listener(checks):
    listener = item()
    upgrade.check(listener)
    data = listener.data
    assert checks.log == [
        ("storage", "engsys-example-org", data),
        ("root", data, True),
        ("root", listener.spec.home, True),
        (("ls", "-1A", str(data)), {"sudo": True, "capture": True}),
        ("fw", True),
    ]


def test_check_accepts_settings_a_reinstall_can_change(checks):
    upgrade.check(item({"ENGSYS_DNS_RESOLVER": "192.0.2.53", "ENGSYS_FREE_BYTES": "1"}))
    assert checks.log[-1] == ("fw", True)


def test_check_refuses_a_bad_textfile_directory(checks):
    with pytest.raises(InstallError, match="ENGSYS_METRICS_TEXTFILE_DIR"):
        upgrade.check(item({"ENGSYS_METRICS_TEXTFILE_DIR": "relative"}))


UNREGISTERED = (
    "engsys-example-org.service is not registered. Prepare and register it by hand: the deploy "
    "service upgrades registered listeners only."
)


def test_check_refuses_an_unregistered_listener(checks):
    checks.listing["value"] = "plan.json\nregistering\n"
    with pytest.raises(InstallError) as error:
        upgrade.check(item())
    assert str(error.value) == UNREGISTERED
    assert ("fw", True) not in checks.log


@pytest.mark.parametrize("missing", [0, 1])
def test_check_refuses_an_unprepared_listener(checks, monkeypatch, missing):
    calls = []

    def check_root(path, must_exist=False):
        calls.append(path)
        if len(calls) > missing:
            raise FileNotFoundError(path)

    monkeypatch.setattr(upgrade, "check_root", check_root)
    with pytest.raises(InstallError) as error:
        upgrade.check(item())
    assert str(error.value) == UNREGISTERED
    assert isinstance(error.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("plan", ["not json", "[]"])
def test_check_refuses_an_unreadable_plan(checks, plan):
    checks.prepared["value"] = plan
    with pytest.raises(InstallError) as error:
        upgrade.check(item())
    assert str(error.value) == (
        "The prepared settings of engsys-example-org.service are unreadable."
    )
    assert isinstance(error.value.__cause__, ValueError)


@pytest.mark.parametrize(
    ("key", "value", "field"),
    [
        ("ENGSYS_GITHUB_REPOSITORY", "Example-Org/other", "repository"),
        ("ENGSYS_RUNNER_NAME", "other", "name"),
        ("ENGSYS_RUNNER_LABEL", "engsys-other", "label"),
        ("ENGSYS_GITHUB_RUNNER_GROUP", "example-pool", "github_group"),
        ("ENGSYS_DATA_UUID", "11234567-abcd-4321-8134-987654321abc", "uuid"),
    ],
)
def test_check_refuses_a_change_that_needs_a_new_registration(checks, key, value, field):
    with pytest.raises(InstallError, match=f"change {field} of .*new registration"):
        upgrade.check(item({key: value}))
    assert ("fw", True) not in checks.log


def test_check_names_every_fixed_setting(checks):
    prepared = json.loads(checks.prepared["value"])
    for key in upgrade.FIXED:
        prepared[key] = "other"
    checks.prepared["value"] = json.dumps(prepared)
    with pytest.raises(InstallError) as error:
        upgrade.check(item())
    assert str(error.value) == (
        f"The settings change {', '.join(upgrade.FIXED)} of engsys-example-org.service, which "
        "needs a new registration. Prepare and register a new listener by hand."
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [("running", False), ("", False), ("frozen", True), ("freezing", True), ("thawing", True)],
)
def test_paused_reads_the_freezer_state(monkeypatch, value, expected):
    seen = []
    monkeypatch.setattr(
        upgrade, "command", lambda *args, **kwargs: seen.append((args, kwargs)) or f"{value}\n"
    )
    assert upgrade.paused("engsys-x.service") is expected
    assert seen == [
        (
            ("systemctl", "show", "-p", "FreezerState", "--value", "engsys-x.service"),
            {"capture": True},
        )
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [("active", True), ("activating", True), ("reloading", True), ("inactive", False)],
)
def test_active_reads_the_unit_state(monkeypatch, value, expected):
    seen = []
    monkeypatch.setattr(
        upgrade, "command", lambda *args, **kwargs: seen.append((args, kwargs)) or f"{value}\n"
    )
    assert upgrade.active("engsys-x.service") is expected
    assert upgrade.state("engsys-x.service") == value
    assert seen[0] == (
        ("systemctl", "show", "-p", "ActiveState", "--value", "engsys-x.service"),
        {"capture": True},
    )


@pytest.fixture
def cgroups(monkeypatch, tmp_path):
    root, proc = tmp_path / "cgroup", tmp_path / "proc"
    group = root / "system.slice" / "engsys-x.service"
    (group / "child").mkdir(parents=True)
    proc.mkdir()
    monkeypatch.setattr(upgrade, "CGROUP", root)
    monkeypatch.setattr(upgrade, "PROC", proc)
    seen = []

    def command(*args, **kwargs):
        seen.append((args, kwargs))
        return "/system.slice/engsys-x.service\n"

    monkeypatch.setattr(upgrade, "command", command)

    def process(pid, name, folder=group):
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "comm").write_text(name + "\n")
        procs = folder / "cgroup.procs"
        procs.write_text((procs.read_text() if procs.exists() else "") + f"{pid}\n")

    return SimpleNamespace(group=group, process=process, seen=seen)


def test_busy_is_false_without_a_worker(cgroups):
    cgroups.process(10, "Runner.Listener")
    (cgroups.group / "cgroup.procs").write_text("10\n99\n")
    assert upgrade.busy("engsys-x.service") is False
    assert cgroups.seen == [
        (
            ("systemctl", "show", "-p", "ControlGroup", "--value", "engsys-x.service"),
            {"capture": True},
        )
    ]


def test_busy_finds_a_worker_in_any_child_group(cgroups):
    (cgroups.group / "child" / "cgroup.procs").write_text("99\n")
    cgroups.process(10, "Runner.Listener")
    cgroups.process(11, "Runner.Worker", cgroups.group / "child")
    assert upgrade.busy("engsys-x.service") is True


def test_busy_is_false_for_a_stopped_unit(monkeypatch):
    monkeypatch.setattr(upgrade, "command", lambda *args, **kwargs: "\n")
    assert upgrade.busy("engsys-x.service") is False


@pytest.fixture
def systemctl(monkeypatch):
    calls = []
    monkeypatch.setattr(
        upgrade, "command", lambda *args, **kwargs: calls.append((args, kwargs)) or ""
    )
    return calls


def idle(service, answer):
    assert service == "engsys-example-org.service"
    return answer


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds in (upgrade.DRAIN_POLL_SEC, int(upgrade.QUIET_SEC))
        self.now += seconds


SERVICE = "engsys-example-org.service"


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setattr(upgrade.os, "geteuid", lambda: 0)
    states = ["active"]
    monkeypatch.setattr(upgrade, "state", lambda service: idle(service, states[0]))
    return states


def actions(calls):
    return [args[1] for args, kwargs in calls if kwargs == {"sudo": True}]


def test_drain_resumes_an_idle_listener_then_kills_it(monkeypatch, systemctl, root):
    # One list for the waits, the checks and the commands, so their order is pinned.
    events = systemctl
    monkeypatch.setattr(
        upgrade, "busy", lambda service: events.append("host") or idle(service, False)
    )
    clock = Clock()

    def sleep(seconds):
        events.append(("wait", seconds))
        clock.sleep(seconds)

    upgrade.drain(item(), sleep, clock, lambda found: events.append(("github", found.service)))
    assert events == [
        "host",
        (("systemctl", "freeze", SERVICE), {"sudo": True}),
        ("wait", int(upgrade.QUIET_SEC)),
        "host",
        ("github", SERVICE),
        (("systemctl", "thaw", SERVICE), {"sudo": True}),
        (("systemctl", "kill", "--signal=SIGKILL", SERVICE), {"sudo": True}),
        (("systemctl", "stop", SERVICE), {"sudo": True}),
        (("systemctl", "reset-failed", SERVICE), {"sudo": True}),
    ]


def test_drain_waits_while_github_or_the_host_shows_a_job(monkeypatch, systemctl, root, capsys):
    local = iter([True, False, True, False, False, False, False])
    remote = iter([True, False])
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, next(local)))
    clock = Clock()
    upgrade.drain(item(), clock.sleep, clock, lambda found: next(remote))
    assert actions(systemctl) == [
        "freeze", "thaw", "freeze", "thaw", "freeze", "thaw", "kill", "stop", "reset-failed",
    ]  # fmt: skip
    quiet, poll = int(upgrade.QUIET_SEC), upgrade.DRAIN_POLL_SEC
    assert clock.now == 100.0 + 3 * quiet + 3 * poll
    assert capsys.readouterr().out == 3 * f"Draining: waiting for {SERVICE} to finish its job.\n"


def test_drain_waits_for_systemd_to_finish_starting(monkeypatch, systemctl, root):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, False))
    states = iter(["activating", "reloading", "active"])
    monkeypatch.setattr(upgrade, "state", lambda service: next(states))
    clock = Clock()
    upgrade.drain(item(), clock.sleep, clock, lambda found: False)
    assert actions(systemctl) == ["freeze", "thaw", "kill", "stop", "reset-failed"]
    assert clock.now == 100.0 + 2 * upgrade.DRAIN_POLL_SEC + int(upgrade.QUIET_SEC)


def test_drain_gives_up_before_its_limit_and_leaves_the_listener_running(
    monkeypatch, systemctl, root
):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, True))
    clock = Clock()
    with pytest.raises(InstallError) as error:
        upgrade.drain(item(drain_sec=40), clock.sleep, clock, lambda found: False)
    assert str(error.value) == (
        f"{SERVICE} still has a job after 40 s. It keeps running and nothing "
        "changed. Raise ENGSYS_RUNNER_DRAIN_SEC or retry later."
    )
    assert systemctl == []
    # It never waits past the limit, so a job that ends later cannot lead to a late stop.
    assert clock.now == 100.0 + 2 * upgrade.DRAIN_POLL_SEC


@pytest.mark.parametrize("failing", ["kill", "github"])
def test_drain_resumes_the_listener_when_a_last_step_fails(monkeypatch, root, failing):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, False))
    calls = []

    def command(*args, **kwargs):
        calls.append(args[1])
        if args[1] == failing:
            raise subprocess.CalledProcessError(1, "systemctl")
        return ""

    def remote(found):
        if failing == "github":
            raise InstallError("GitHub could not be reached.")
        return False

    monkeypatch.setattr(upgrade, "command", command)
    clock = Clock()
    with pytest.raises((subprocess.CalledProcessError, InstallError)):
        upgrade.drain(item(), clock.sleep, clock, remote)
    assert calls == (["freeze", "thaw", "kill"] if failing == "kill" else ["freeze", "thaw"])


def test_drain_needs_the_deploy_service(monkeypatch, systemctl):
    monkeypatch.setattr(upgrade.os, "geteuid", lambda: 1000)
    with pytest.raises(InstallError, match="through the deploy service"):
        upgrade.drain(item(), Clock().sleep, Clock(), lambda found: False)
    assert systemctl == []


def test_github_busy_needs_the_status_app(monkeypatch):
    plain = item()
    assert plain.status is None and "ENGSYS_RUNNER_STATUS_APP_ID" in plain.status_error
    with pytest.raises(InstallError, match="ENGSYS_RUNNER_STATUS_APP_ID"):
        upgrade.github_busy(plain)
    configured = item(STATUS)
    assert configured.status == upgrade.runner_status.StatusApp("12345", Path("/etc/x/key.pem"))
    assert configured.status_error == ""
    seen = []
    monkeypatch.setattr(
        upgrade.runner_status, "busy", lambda app, spec: seen.append((app, spec)) or True
    )
    assert upgrade.github_busy(configured) is True
    assert seen == [(configured.status, configured.spec)]


@pytest.mark.parametrize(
    ("value", "valid"),
    [("60", True), ("9999", True), ("59", False), ("10000", False), ("x", False)],
)
def test_listener_reads_its_quiet_period(value, valid):
    if valid:
        assert item({"ENGSYS_RUNNER_QUIET_SEC": value}).quiet_sec == int(value)
    else:
        with pytest.raises(InstallError, match="ENGSYS_RUNNER_QUIET_SEC"):
            item({"ENGSYS_RUNNER_QUIET_SEC": value})
    assert item().quiet_sec == 90


def test_replace_bundle_swaps_program_entries_only(tmp_path, systemctl):
    bundle = tmp_path / "bundle"
    (bundle / "bin").mkdir(parents=True)
    (bundle / "run.sh").write_text("")
    spec = host_settings(VALUES)
    assert upgrade.replace_bundle(spec, bundle, ["bin", "old.sh"]) == ["bin", "run.sh"]
    home = spec.home
    assert systemctl == [
        (("rm", "-rf", "--", f"{home}/bin", f"{home}/old.sh", f"{home}/run.sh"), {"sudo": True}),
        (
            (
                "cp",
                "-a",
                "--no-preserve=ownership",
                str(bundle / "bin"),
                str(bundle / "run.sh"),
                str(home),
            ),
            {"sudo": True},
        ),
        (("chgrp", "-Rh", "ci-group", f"{home}/bin", f"{home}/run.sh"), {"sudo": True}),
        (("chmod", "-R", "u=rwX,g=rX,o=", f"{home}/bin", f"{home}/run.sh"), {"sudo": True}),
    ]


@pytest.mark.parametrize("name", [".credentials", ".runner", "_work", "_diag", "a/b", ""])
def test_replace_bundle_never_touches_registration_or_runner_folders(tmp_path, systemctl, name):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "bin").mkdir()
    with pytest.raises(InstallError, match="Unexpected runner release entry"):
        upgrade.replace_bundle(host_settings(VALUES), bundle, [name])
    assert systemctl == []


@pytest.fixture
def publishing(monkeypatch, tmp_path):
    log = []
    saved = {"value": {}}
    monkeypatch.setattr(
        upgrade,
        "record",
        lambda data: saved["value"] if data.name == "example-org" else pytest.fail(data),
    )
    monkeypatch.setattr(upgrade, "egress", lambda listener: f"rules {listener.spec.unit}\n")

    def packages(folder):
        bundle = folder / "runner"
        bundle.mkdir()
        (folder / "gitleaks").write_text("")
        log.append(("packages", folder.name))
        return bundle

    monkeypatch.setattr(upgrade, "packages", packages)
    monkeypatch.setattr(
        upgrade,
        "replace_bundle",
        lambda spec, bundle, previous: (
            log.append(("bundle", spec.unit, bundle.name, previous)) or ["bin"]
        ),
    )

    def command(*args, **kwargs):
        assert kwargs == {"sudo": True}
        log.append(args)

    monkeypatch.setattr(upgrade, "command", command)
    monkeypatch.setattr(upgrade, "directory", lambda path: log.append(("directory", path)))

    def put(source, path, mode="0644", group="root"):
        log.append(("put", path, mode, group, source.read_text()))

    monkeypatch.setattr(upgrade, "put", put)
    monkeypatch.setattr(
        upgrade,
        "publish_egress",
        lambda source, data, group: log.append(("egress", source.read_text(), data, group)),
    )
    monkeypatch.setattr(
        upgrade,
        "publish_loopback",
        lambda spec, data, stage: log.append(("loopback", spec.unit, data, stage.name)),
    )
    return SimpleNamespace(log=log, saved=saved, stage=tmp_path)


def puts(log):
    return [entry for entry in log if entry[0] == "put"]


def test_publish_files_keeps_the_package_when_the_release_matches(publishing):
    publishing.saved["value"] = upgrade.release() | {"entries": ["bin", "run.sh"]}
    listener = item()
    upgrade.publish_files(listener, publishing.stage)
    data, unit = listener.data, listener.spec.unit
    log = publishing.log
    assert not [entry for entry in log if entry[0] in ("packages", "bundle")]
    assert log[0] == ("directory", upgrade.journal(listener.spec))
    placed = upgrade.placed(listener)
    assert puts(log)[:-1] == [("put", path, *rest[1:], rest[0]) for path, rest in placed.items()]
    record = puts(log)[-1]
    assert record[1:4] == (data / "release.json", "0640", "ci-group")
    assert json.loads(record[4]) == upgrade.release() | {"entries": ["bin", "run.sh"]}
    tail = log[len(placed) + 1 :]
    assert tail[:4] == [
        ("egress", f"rules {unit}\n", data, "ci-group"),
        ("systemctl", "daemon-reload"),
        ("systemctl", "restart", f"{unit}-egress.service"),
        ("loopback", unit, data, unit),
    ]
    assert len(tail) == 5


@pytest.mark.parametrize("entries", [["bin"], "bin", None])
def test_publish_files_replaces_a_changed_package_behind_a_closed_home(publishing, entries):
    publishing.saved["value"] = {"runner": "0.1"} | (
        {} if entries is None else {"entries": entries}
    )
    listener = item()
    upgrade.publish_files(listener, publishing.stage)
    home, data = listener.spec.home, listener.data
    previous = ["bin"] if entries == ["bin"] else []
    assert publishing.log[:6] == [
        ("packages", listener.spec.unit),
        ("chmod", "0700", str(home)),
        ("bundle", listener.spec.unit, "runner", previous),
        ("put", data / "gitleaks", "0750", "ci-group", ""),
        ("chmod", "0750", str(home)),
        ("directory", upgrade.journal(listener.spec)),
    ]
    assert json.loads(puts(publishing.log)[-1][4]) == upgrade.release() | {"entries": ["bin"]}


@pytest.fixture
def flow(monkeypatch):
    log = []
    states = {}
    monkeypatch.setattr(upgrade, "check", lambda listener: log.append(("check", listener.service)))
    monkeypatch.setattr(upgrade, "state", lambda service: states.get(service, "active"))
    paused = set()
    monkeypatch.setattr(upgrade, "paused", lambda service: service in paused)
    monkeypatch.setattr(upgrade.os, "geteuid", lambda: 0)
    monkeypatch.setattr(upgrade, "installed_text", lambda path: "")
    earlier = {}
    monkeypatch.setattr(upgrade, "unfinished", lambda listener: earlier.get(listener.service))
    monkeypatch.setattr(
        upgrade,
        "mark",
        lambda path, value, stage: log.append(("mark", path.parent.name, path.name, value)),
    )

    def drain(listener, sleep, clock):
        assert (sleep, clock) == (SLEEP, CLOCK)
        log.append(("drain", listener.service))

    monkeypatch.setattr(upgrade, "drain", drain)
    stages = []

    def publish_files(listener, stage):
        assert stage.is_dir() and stage.name.startswith("engsys-runner-upgrade-")
        stages.append(stage)
        log.append(("publish", listener.service, True))

    monkeypatch.setattr(upgrade, "publish_files", publish_files)
    monkeypatch.setattr(
        upgrade,
        "verify_sandbox",
        lambda spec, data: log.append(("verify", spec.unit, data.name)),
    )
    monkeypatch.setattr(
        upgrade.install_metrics,
        "install",
        lambda spec, exporter, apply: log.append(("metrics", spec.unit, exporter, apply)),
    )

    def command(*args, **kwargs):
        assert kwargs == {"sudo": True}
        log.append(args)

    monkeypatch.setattr(upgrade, "command", command)

    def refresh(stage, runners):
        assert stage == stages[-1]
        log.append(("admission", runners))

    monkeypatch.setattr(upgrade.install_job_slots, "refresh_admission", refresh)
    monkeypatch.setattr(upgrade.install_job_slots, "installed_runners", lambda: {"x": "y"})
    return SimpleNamespace(log=log, states=states, earlier=earlier, paused=paused)


def finished(*listeners, admission=False):
    paths = [str(listener.data / upgrade.UNFINISHED) for listener in listeners]
    return ("rm", "-f", "--", *paths, *((str(upgrade.ADMISSION_UNFINISHED),) if admission else ()))


def SLEEP(seconds):
    pytest.fail("sleep")


def CLOCK():
    return 0.0


def test_upgrade_drains_publishes_checks_and_starts_a_running_listener(flow):
    listener = item({"ENGSYS_METRICS_TEXTFILE_DIR": "/var/m", **STATUS})
    service = listener.service
    upgrade.upgrade([listener], admission=False, sleep=SLEEP, clock=CLOCK)
    unit = listener.spec.unit
    assert flow.log == [
        ("check", service),
        ("mark", "example-org", "upgrade.json", {"running": True}),
        ("drain", service),
        ("publish", service, True),
        ("verify", unit, "example-org"),
        ("metrics", unit, Path("/var/m"), True),
        ("systemctl", "start", service),
        ("systemctl", "is-active", service),
        finished(listener),
    ]


@pytest.mark.parametrize("saved", [{"running": True}, {"other": 1}])
def test_upgrade_finishes_an_interrupted_one_and_starts_what_ran(flow, saved):
    listener = item()
    flow.states[listener.service] = "inactive"
    flow.earlier[listener.service] = saved
    upgrade.upgrade([listener], admission=False, sleep=SLEEP, clock=CLOCK)
    service = listener.service
    # The record is kept as it is, never rewritten.
    assert flow.log == [
        ("check", service),
        ("publish", service, True),
        ("verify", listener.spec.unit, "example-org"),
        ("systemctl", "start", service),
        ("systemctl", "is-active", service),
        finished(listener),
    ]


def test_upgrade_keeps_the_record_when_a_check_fails(flow, monkeypatch):
    listener = item(STATUS)

    def verify(spec, data):
        raise InstallError("sandbox")

    monkeypatch.setattr(upgrade, "verify_sandbox", verify)
    with pytest.raises(InstallError, match="sandbox"):
        upgrade.upgrade([listener], admission=True, sleep=SLEEP, clock=CLOCK)
    assert ("mark", "runners", "admission-upgrade.json", {"started": True}) in flow.log
    assert not any(entry[0] == "rm" for entry in flow.log)


def test_upgrade_leaves_a_stopped_listener_stopped(flow):
    listener = item()
    flow.states[listener.service] = "inactive"
    upgrade.upgrade([listener], admission=True)
    assert flow.log == [
        ("check", listener.service),
        ("mark", "example-org", "upgrade.json", {"running": False}),
        ("mark", "runners", "admission-upgrade.json", {"started": True}),
        ("publish", listener.service, True),
        ("admission", {"x": "y"}),
        ("verify", listener.spec.unit, "example-org"),
        finished(listener, admission=True),
    ]


@pytest.mark.parametrize("value", ["failed", "deactivating"])
def test_upgrade_refuses_a_listener_that_stopped_on_an_error(flow, value):
    listener = item()
    flow.states[listener.service] = value
    with pytest.raises(InstallError) as error:
        upgrade.upgrade([listener], admission=False)
    assert str(error.value) == (
        f"{listener.service} stopped on an error. Inspect its journal and start or stop it by "
        "hand before the next deploy."
    )
    assert flow.log == [("check", listener.service)]


def test_upgrade_thaws_a_listener_an_interrupted_upgrade_left_paused(flow):
    listener = item(STATUS)
    flow.paused.add(listener.service)
    upgrade.upgrade([listener], admission=False, sleep=SLEEP, clock=CLOCK)
    assert flow.log[:2] == [("check", listener.service), ("systemctl", "thaw", listener.service)]


@pytest.mark.parametrize("root", [True, False])
def test_upgrade_refuses_before_recording_anything(flow, monkeypatch, root):
    """A running listener that cannot be drained is refused before any record is written."""
    listener = item() if root else item(STATUS)
    monkeypatch.setattr(upgrade.os, "geteuid", lambda: 0 if root else 1000)
    with pytest.raises(InstallError, match="STATUS_APP_ID" if root else "deploy service"):
        upgrade.upgrade([listener], admission=True, sleep=SLEEP, clock=CLOCK)
    assert flow.log == [("check", listener.service)]


def test_upgrade_keeps_an_existing_admission_record(flow, monkeypatch):
    listener = item()
    flow.states[listener.service] = "inactive"
    monkeypatch.setattr(upgrade, "installed_text", lambda path: '{"started": true}\n')
    upgrade.upgrade([listener], admission=True)
    assert not any(entry[:2] == ("mark", "runners") for entry in flow.log)


def test_a_failed_drain_leaves_an_already_stopped_listener_stopped(flow, monkeypatch):
    first, other = item(STATUS), second()
    flow.states[first.service] = "inactive"
    flow.earlier[first.service] = {"running": True}

    def drain(listener, sleep, clock):
        raise InstallError("still runs a job")

    monkeypatch.setattr(upgrade, "drain", drain)
    with pytest.raises(InstallError, match="still runs a job"):
        upgrade.upgrade([first, other], admission=False, sleep=SLEEP, clock=CLOCK)
    assert not any(entry[:2] == ("systemctl", "start") for entry in flow.log)


def second():
    return item(
        {
            "ENGSYS_GITHUB_REPOSITORY": "Example-Org/second",
            "ENGSYS_RUNNER_INSTANCE": "second",
            **STATUS,
        }
    )


def test_upgrade_restarts_the_drained_listeners_when_a_drain_fails(flow, monkeypatch):
    first, other = item(STATUS), second()

    def drain(listener, sleep, clock):
        if listener is other:
            raise InstallError("still runs a job")
        assert (sleep, clock) == (SLEEP, CLOCK)
        flow.log.append(("drain", listener.service))

    monkeypatch.setattr(upgrade, "drain", drain)
    with pytest.raises(InstallError, match="still runs a job"):
        upgrade.upgrade([first, other], admission=True, sleep=SLEEP, clock=CLOCK)
    assert flow.log[-2:] == [("drain", first.service), ("systemctl", "start", first.service)]


def test_upgrade_reports_the_drain_failure_even_if_a_restart_fails(flow, monkeypatch):
    first, other = item(STATUS), second()

    def drain(listener, sleep, clock):
        if listener is other:
            raise InstallError("still runs a job")

    def command(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "systemctl")

    monkeypatch.setattr(upgrade, "drain", drain)
    monkeypatch.setattr(upgrade, "command", command)
    with pytest.raises(InstallError, match="still runs a job"):
        upgrade.upgrade([first, other], admission=True)


@pytest.fixture
def applying(monkeypatch):
    log = []
    pending = {}
    monkeypatch.setattr(upgrade, "changes", lambda listener: pending.get(listener.service, []))
    monkeypatch.setattr(upgrade.install_job_slots, "pending", lambda: False)
    texts = {}
    monkeypatch.setattr(upgrade, "installed_text", lambda path: texts.get(path, ""))
    monkeypatch.setattr(
        upgrade,
        "upgrade",
        lambda group, admission, sleep, clock: log.append(
            ([listener.service for listener in group], admission, sleep, clock)
        ),
    )
    return SimpleNamespace(log=log, pending=pending, texts=texts)


def second_values():
    return VALUES | {
        "ENGSYS_GITHUB_REPOSITORY": "Example-Org/second",
        "ENGSYS_RUNNER_INSTANCE": "second",
    }


def test_apply_leaves_current_listeners_alone(applying, capsys):
    upgrade.apply([VALUES])
    assert applying.log == []
    assert capsys.readouterr().out == "Runner listener engsys-example-org.service: current.\n"


def test_apply_upgrades_each_changed_listener_alone(applying, capsys):
    applying.pending["engsys-example-org--second-runner.service"] = ["runtime.py", "plan.json"]
    upgrade.apply([VALUES, second_values()], sleep=SLEEP, clock=CLOCK)
    assert applying.log == [(["engsys-example-org--second-runner.service"], False, SLEEP, CLOCK)]
    assert (
        "Runner listener engsys-example-org--second-runner.service: runtime.py, plan.json.\n"
        in capsys.readouterr().out
    )


def test_apply_finishes_an_interrupted_admission_refresh(applying, monkeypatch, capsys):
    applying.texts[upgrade.ADMISSION_UNFINISHED] = '{"started": true}\n'
    monkeypatch.setattr(upgrade.install_job_slots, "installed_runners", lambda: {})
    upgrade.apply([VALUES], sleep=SLEEP, clock=CLOCK)
    assert applying.log == [(["engsys-example-org.service"], True, SLEEP, CLOCK)]
    assert "Host job admission: refresh.\n" in capsys.readouterr().out


def test_apply_refuses_two_files_for_one_listener(applying):
    with pytest.raises(InstallError, match="^Two runner settings files name the same listener.$"):
        upgrade.apply([VALUES, VALUES | {"ENGSYS_RUNNER_DRAIN_SEC": "5"}])


def test_apply_upgrades_every_listener_together_for_new_admission(applying, monkeypatch, capsys):
    monkeypatch.setattr(upgrade.install_job_slots, "pending", lambda: True)
    managed = SimpleNamespace(unit="engsys-example-org.service")
    idle = SimpleNamespace(unit="engsys-other.service")
    monkeypatch.setattr(
        upgrade.install_job_slots,
        "installed_runners",
        lambda: {Path("a"): managed, Path("b"): idle},
    )
    seen = []
    monkeypatch.setattr(upgrade, "state", lambda service: seen.append(service) or "inactive")
    upgrade.apply([VALUES, second_values()], sleep=SLEEP, clock=CLOCK)
    assert applying.log == [
        (
            ["engsys-example-org.service", "engsys-example-org--second-runner.service"],
            True,
            SLEEP,
            CLOCK,
        )
    ]
    assert seen == ["engsys-other.service"]
    assert "Host job admission: refresh.\n" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["active", "failed"])
def test_apply_refuses_new_admission_with_a_running_unmanaged_listener(
    applying, monkeypatch, value
):
    monkeypatch.setattr(upgrade.install_job_slots, "pending", lambda: True)
    monkeypatch.setattr(
        upgrade.install_job_slots,
        "installed_runners",
        lambda: {
            Path("b"): SimpleNamespace(unit="engsys-other.service"),
            Path("c"): SimpleNamespace(unit="engsys-third.service"),
        },
    )
    monkeypatch.setattr(upgrade, "state", lambda service: value)
    with pytest.raises(InstallError) as error:
        upgrade.apply([VALUES])
    assert str(error.value) == (
        "New host job admission code needs every listener stopped, and these have no deploy "
        "settings: engsys-other.service, engsys-third.service. Add their settings or stop them."
    )
    assert applying.log == []


def test_upgrade_names_every_listener_that_stopped_on_an_error(flow):
    first, other = item(), second()
    flow.states[first.service] = flow.states[other.service] = "failed"
    with pytest.raises(InstallError) as error:
        upgrade.upgrade([first, other], admission=True)
    assert str(error.value).startswith(f"{first.service}, {other.service} stopped on an error.")
