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
    assert len(files) == len(rendered) + 3
    timer = f"{spec.unit}-watch.timer"
    assert files[install_runner.SYSTEMD / timer][1:] == ("0644", "root")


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


def test_changes_installs_an_enabled_loopback(installed):
    enabled = item({"ENGSYS_PRIVATE_LOOPBACK": "true"})
    assert upgrade.changes(enabled) == [
        "60-engsys-private-loopback.conf",
        loopback.LAUNCHER,
    ]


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
        assert seconds == upgrade.DRAIN_POLL_SEC
        self.now += seconds


def test_drain_stops_an_idle_listener_while_frozen(monkeypatch, systemctl):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, False))
    clock = Clock()
    upgrade.drain(item(), clock.sleep, clock)
    service = "engsys-example-org.service"
    assert systemctl == [
        (("systemctl", "freeze", service), {"sudo": True}),
        (("systemctl", "stop", service), {"sudo": True}),
    ]
    assert clock.now == 100.0


def test_drain_waits_for_the_job_and_thaws_after_a_late_start(monkeypatch, systemctl, capsys):
    answers = iter([True, False, True, False, False])
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, next(answers)))
    clock = Clock()
    upgrade.drain(item(), clock.sleep, clock)
    service = "engsys-example-org.service"
    assert systemctl == [
        (("systemctl", action, service), {"sudo": True})
        for action in ("freeze", "thaw", "freeze", "stop")
    ]
    assert clock.now == 100.0 + 2 * upgrade.DRAIN_POLL_SEC
    assert capsys.readouterr().out == 2 * f"Draining: waiting for {service} to finish its job.\n"


def test_drain_gives_up_at_the_limit_and_leaves_the_listener_running(monkeypatch, systemctl):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, True))
    clock = Clock()
    with pytest.raises(InstallError) as error:
        upgrade.drain(item(drain_sec=30), clock.sleep, clock)
    assert str(error.value) == (
        "engsys-example-org.service still runs a job after 30 s. It keeps running and nothing "
        "changed. Raise ENGSYS_RUNNER_DRAIN_SEC or retry later."
    )
    assert systemctl == []
    assert clock.now == 100.0 + 2 * upgrade.DRAIN_POLL_SEC


def test_drain_thaws_when_the_stop_fails(monkeypatch):
    monkeypatch.setattr(upgrade, "busy", lambda service: idle(service, False))
    calls = []

    def command(*args, **kwargs):
        calls.append(args[1])
        if args[1] == "stop":
            raise subprocess.CalledProcessError(1, "systemctl")
        return ""

    monkeypatch.setattr(upgrade, "command", command)
    clock = Clock()
    with pytest.raises(subprocess.CalledProcessError):
        upgrade.drain(item(), clock.sleep, clock)
    assert calls == ["freeze", "stop", "thaw"]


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
    return SimpleNamespace(log=log, states=states)


def SLEEP(seconds):
    pytest.fail("sleep")


def CLOCK():
    return 0.0


def test_upgrade_drains_publishes_checks_and_starts_a_running_listener(flow):
    listener = item({"ENGSYS_METRICS_TEXTFILE_DIR": "/var/m"})
    service = listener.service
    upgrade.upgrade([listener], admission=False, sleep=SLEEP, clock=CLOCK)
    unit = listener.spec.unit
    assert flow.log == [
        ("check", service),
        ("drain", service),
        ("publish", service, True),
        ("verify", unit, "example-org"),
        ("metrics", unit, Path("/var/m"), True),
        ("systemctl", "start", service),
        ("systemctl", "is-active", service),
    ]


def test_upgrade_leaves_a_stopped_listener_stopped(flow):
    listener = item()
    flow.states[listener.service] = "inactive"
    upgrade.upgrade([listener], admission=True)
    assert flow.log == [
        ("check", listener.service),
        ("publish", listener.service, True),
        ("admission", {"x": "y"}),
        ("verify", listener.spec.unit, "example-org"),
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


def second():
    return item(
        {
            "ENGSYS_GITHUB_REPOSITORY": "Example-Org/second",
            "ENGSYS_RUNNER_INSTANCE": "second",
        }
    )


def test_upgrade_restarts_the_drained_listeners_when_a_drain_fails(flow, monkeypatch):
    first, other = item(), second()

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
    first, other = item(), second()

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
    monkeypatch.setattr(
        upgrade,
        "upgrade",
        lambda group, admission, sleep, clock: log.append(
            ([listener.service for listener in group], admission, sleep, clock)
        ),
    )
    return SimpleNamespace(log=log, pending=pending)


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
