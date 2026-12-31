import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import deploy, deploy_apply, install_deploy

ROOT = Path(install_deploy.__file__).resolve().parent.parent
VALUES = {
    "ENGSYS_DEPLOY_REPOSITORY": "example-org/engsys",
    "ENGSYS_DEPLOY_APP_ID": "12345",
    "ENGSYS_DEPLOY_APP_KEY_FILE": "/etc/engsys/deploy/github-app.pem",
    "ENGSYS_DEPLOY_INTERVAL_MIN": "7",
}


def test_zipapp_bundles_the_deployer_and_runs_under_isolated_mode(tmp_path):
    payload = install_deploy.zipapp(ROOT)
    assert payload == install_deploy.zipapp(ROOT)
    archive = tmp_path / "engsys-deploy.pyz"
    archive.write_bytes(payload)
    with zipfile.ZipFile(archive) as bundle:
        assert sorted(bundle.namelist()) == sorted([*install_deploy.MODULES, "__main__.py"])
    result = subprocess.run(
        (sys.executable, "-I", str(archive), "--help"), capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "--retry" in result.stdout


def test_units_run_the_installed_deployer_on_a_timer():
    service = install_deploy.service_unit()
    for line in (
        "Type=oneshot",
        "ExecStart=/usr/bin/python3 -I /usr/local/lib/engsys/deploy/engsys-deploy.pyz",
        "TimeoutStartSec=infinity",
        "UMask=0077",
        "PrivateTmp=yes",
        "LimitCORE=0",
        "LogNamespace=engsys-deploy",
        "After=network-online.target",
    ):
        assert f"\n{line}\n" in service
    timer = install_deploy.timer_unit(7)
    for line in (
        "OnBootSec=5min",
        "OnUnitInactiveSec=7min",
        "RandomizedDelaySec=30s",
        "Unit=engsys-deploy.service",
        "WantedBy=timers.target",
    ):
        assert f"\n{line}\n" in timer


def test_check_key_uses_the_deploy_run_rule(monkeypatch):
    seen = []
    monkeypatch.setattr(deploy, "check_private", seen.append)
    install_deploy.check_key(Path("/etc/engsys/deploy/key"))
    assert seen == [Path("/etc/engsys/deploy/key")]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError(), "Put the read-only GitHub App"),
        (deploy.DeployError("must be root's"), "must be root's"),
    ],
)
def test_check_key_reports_a_missing_or_unsafe_key(monkeypatch, error, message):
    def fail(path):
        raise error

    monkeypatch.setattr(deploy, "check_private", fail)
    with pytest.raises(install_deploy.InstallError, match=message):
        install_deploy.check_key(Path("/etc/engsys/deploy/key"))


@pytest.fixture
def host(monkeypatch, tmp_path):
    settings = tmp_path / "settings"
    settings.mkdir()
    monkeypatch.setattr(deploy, "SETTINGS_DIR", settings)
    calls = []
    record = lambda name: lambda *args, **options: calls.append((name, *args))  # noqa: E731
    for name in ("check_root", "directory", "check_key", "publish_journal"):
        monkeypatch.setattr(install_deploy, name, record(name))
    published = {}

    def publish(source, target, mode="0644", group="root"):
        published[target] = source.read_bytes()
        calls.append(("publish", target))

    monkeypatch.setattr(install_deploy, "publish", publish)
    monkeypatch.setattr(install_deploy, "command", record("command"))
    smoked = []
    monkeypatch.setattr(install_deploy, "smoke_test", lambda program: smoked.append(program.name))
    return SimpleNamespace(settings=settings, calls=calls, published=published, smoked=smoked)


def test_install_preview_reports_components_and_changes_nothing(host, capsys):
    install_deploy.install(VALUES, apply=False, root=ROOT)
    assert host.calls == []
    assert "no components yet" in capsys.readouterr().out
    (host.settings / "vm.env").write_text("")
    (host.settings / "runner-pilot.env").write_text("")
    install_deploy.install(VALUES, apply=False, root=ROOT)
    shown = capsys.readouterr().out.replace("\n", " ")
    assert "every 7 min" in shown
    assert shown.endswith(": vm.env, runner-pilot.env. ")


def test_install_rejects_invalid_settings(host):
    with pytest.raises(install_deploy.InstallError, match="ENGSYS_DEPLOY_REPOSITORY"):
        install_deploy.install({}, apply=True, root=ROOT)
    assert host.calls == []


def test_install_checks_then_publishes_and_enables_the_timer(host):
    values = VALUES | {"ENGSYS_METRICS_TEXTFILE_DIR": "/var/lib/node_exporter/textfile"}
    install_deploy.install(values, apply=True, root=ROOT)
    names = [call[0] for call in host.calls]
    assert names.index("check_key") < names.index("directory") < names.index("publish")
    assert ("check_root", deploy.SETTINGS_DIR.parent) in host.calls
    assert ("check_root", deploy.SETTINGS_DIR) in host.calls
    assert ("check_root", Path("/var/lib/node_exporter/textfile")) in host.calls
    assert ("check_key", Path("/etc/engsys/deploy/github-app.pem")) in host.calls
    assert host.published[install_deploy.PROGRAM] == install_deploy.zipapp(ROOT)
    timer = host.published[install_deploy.SYSTEMD / install_deploy.TIMER].decode()
    assert timer == install_deploy.timer_unit(7)
    service = host.published[install_deploy.SYSTEMD / install_deploy.SERVICE].decode()
    assert service == install_deploy.service_unit()
    assert host.calls[-3:] == [
        ("command", "systemctl", "daemon-reload"),
        ("command", "systemctl", "enable", "engsys-deploy.timer"),
        ("command", "systemctl", "start", "engsys-deploy.timer"),
    ]
    names = [call[0] for call in host.calls]
    assert names.index("publish_journal") < names.index("publish")
    assert host.smoked == [install_deploy.PROGRAM.name]


def test_install_from_a_release_restarts_only_a_running_timer(host):
    install_deploy.install(VALUES, apply=True, root=ROOT, start=False)
    assert host.calls[-1] == ("command", "systemctl", "try-restart", "engsys-deploy.timer")


def test_install_validates_log_settings_before_any_change(host):
    with pytest.raises(install_deploy.InstallError, match="ENGSYS_LOG_RETENTION_DAYS"):
        install_deploy.install(VALUES | {"ENGSYS_LOG_RETENTION_DAYS": "0"}, apply=True, root=ROOT)
    assert host.calls == []


def test_install_skips_the_exporter_check_without_one(host):
    install_deploy.install(VALUES, apply=True, root=ROOT)
    roots = [call[1] for call in host.calls if call[0] == "check_root"]
    assert roots == [
        deploy.SETTINGS_DIR.parent,
        deploy.SETTINGS_DIR,
        install_deploy.LIBRARY.parent,
        install_deploy.LIBRARY,
    ]


def test_smoke_test_runs_the_new_program_under_the_service_flags(monkeypatch):
    seen = []

    def run(argv, **options):
        seen.append((argv, options["timeout"], options["check"]))
        return SimpleNamespace(returncode=len(seen) - 1, stderr=" ImportError: x \n")

    monkeypatch.setattr(install_deploy.subprocess, "run", run)
    install_deploy.smoke_test(Path("/tmp/new.pyz"))
    assert seen == [(("/usr/bin/python3", "-I", "/tmp/new.pyz", "--help"), 60, False)]
    with pytest.raises(install_deploy.InstallError, match="does not start: ImportError: x$"):
        install_deploy.smoke_test(Path("/tmp/new.pyz"))


def test_main_requires_root_and_reports_failures(monkeypatch, capsys):
    monkeypatch.setattr(install_deploy.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(install_deploy.sys, "platform", "linux")
    assert install_deploy.main([]) == 1
    assert "Run with sudo" in capsys.readouterr().err
    monkeypatch.setattr(install_deploy.os, "geteuid", lambda: 0)
    monkeypatch.setattr(install_deploy, "require_ubuntu", lambda *versions: None)
    seen = []
    monkeypatch.setattr(install_deploy, "read_env", lambda path: VALUES)
    monkeypatch.setattr(
        install_deploy, "install", lambda values, apply, root: seen.append((values, apply, root))
    )
    assert install_deploy.main(["--apply"]) == 0
    assert seen == [(VALUES, True, ROOT)]

    def fail(path):
        raise install_deploy.EvidenceError("Could not read configuration.")

    monkeypatch.setattr(install_deploy, "read_env", fail)
    assert install_deploy.main([]) == 1
    assert "Deploy service installer stopped" in capsys.readouterr().err


@pytest.fixture
def components(monkeypatch, tmp_path):
    folder = tmp_path / "settings"
    folder.mkdir()
    for name in ("deploy.env",):
        (folder / name).write_text("")
    calls = []
    monkeypatch.setattr(deploy_apply, "read_env", lambda path: {"FILE": path.name})
    monkeypatch.setattr(
        deploy_apply.install_pressure,
        "install",
        lambda values, exporter, total, apply: calls.append(
            ("pressure", values, apply) if (exporter, total) == (Path("."), 4096) else ()
        ),
    )
    monkeypatch.setattr(
        deploy_apply.pressure,
        "total_memory_mib",
        lambda proc: 4096 if proc == deploy_apply.pressure.PROC else 0,
    )
    monkeypatch.setattr(
        deploy_apply.install_vm,
        "install",
        lambda values, apply, source, restart: calls.append(
            ("vm", source, restart) if (values, apply) == ({"FILE": "vm.env"}, True) else ()
        ),
    )
    monkeypatch.setattr(
        deploy_apply.install_monitor,
        "install",
        lambda values, exporter, apply: calls.append(("monitor", values, exporter, apply)),
    )
    monkeypatch.setattr(
        deploy_apply.install_deploy,
        "install",
        lambda values, apply, root, start: calls.append(
            ("deploy", values, root, start) if apply is True else ()
        ),
    )
    return SimpleNamespace(folder=folder, calls=calls)


def test_apply_installs_the_monitor_before_the_deploy_service(components, monkeypatch, capsys):
    (components.folder / "monitor.env").write_text("")
    monkeypatch.setattr(
        deploy_apply,
        "read_env",
        lambda path: {"FILE": path.name, "ENGSYS_METRICS_TEXTFILE_DIR": "/x/y"},
    )
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert [entry[0] for entry in components.calls] == ["monitor", "deploy"]
    assert components.calls[0][1:] == (
        {"FILE": "monitor.env", "ENGSYS_METRICS_TEXTFILE_DIR": "/x/y"},
        Path("/x/y"),
        True,
    )
    assert "Fallback monitor: apply.\n" in capsys.readouterr().out
    monkeypatch.setattr(deploy_apply, "read_env", lambda path: {"FILE": path.name})
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert components.calls[2][2] == Path("")


def test_apply_installs_only_the_deploy_service_without_components(components):
    source = Path("/releases/x/install")
    deploy_apply.apply(components.folder, source)
    assert components.calls == [("deploy", {"FILE": "deploy.env"}, Path("/releases/x"), False)]


@pytest.mark.parametrize(
    ("action", "expected"),
    [("none", False), ("reload", False), ("start", False), ("restart", True)],
)
def test_apply_runs_each_component_then_the_deploy_service(
    components, monkeypatch, capsys, action, expected
):
    for name in ("pressure.env", "vm.env"):
        (components.folder / name).write_text("")
    monkeypatch.setattr(deploy_apply.install_vm, "pending", lambda values, source: action)
    monkeypatch.setattr(deploy_apply.install_vm, "enabled", lambda values: True)
    source = Path("/releases/x/install")
    deploy_apply.apply(components.folder, source)
    assert components.calls == [
        ("pressure", {"FILE": "pressure.env"}, True),
        ("vm", source, expected),
        ("deploy", {"FILE": "deploy.env"}, Path("/releases/x"), False),
    ]
    shown = "reload" if action == "none" else action
    assert capsys.readouterr().out == (
        f"Pressure governor: apply.\nVM pool: {shown}.\nDeploy service: apply.\n"
    )


def test_apply_leaves_a_switched_off_stopped_pool_alone(components, monkeypatch):
    (components.folder / "vm.env").write_text("")
    monkeypatch.setattr(deploy_apply.install_vm, "pending", lambda values, source: "none")
    monkeypatch.setattr(deploy_apply.install_vm, "enabled", lambda values: False)
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert [call[0] for call in components.calls] == ["deploy"]


def test_apply_refuses_to_turn_the_pool_off(components, monkeypatch):
    for name in ("pressure.env", "vm.env"):
        (components.folder / name).write_text("")
    monkeypatch.setattr(deploy_apply.install_vm, "pending", lambda values, source: "disable")
    with pytest.raises(deploy_apply.InstallError, match="ends running VM jobs"):
        deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert components.calls == [("pressure", {"FILE": "pressure.env"}, True)]


def test_apply_main_requires_root_and_reports_failures(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(deploy_apply.os, "geteuid", lambda: 1000)
    assert deploy_apply.main(["--settings-dir", str(tmp_path)]) == 1
    assert "as root" in capsys.readouterr().err
    monkeypatch.setattr(deploy_apply.os, "geteuid", lambda: 0)
    monkeypatch.setattr(deploy_apply, "require_ubuntu", lambda *versions: None)
    seen = []
    monkeypatch.setattr(deploy_apply, "apply", lambda folder, source: seen.append((folder, source)))
    assert deploy_apply.main(["--settings-dir", str(tmp_path)]) == 0
    assert seen == [(tmp_path, Path(deploy_apply.__file__).resolve().parent)]

    def fail(folder, source):
        raise subprocess.CalledProcessError(1, "systemctl")

    monkeypatch.setattr(deploy_apply, "apply", fail)
    assert deploy_apply.main(["--settings-dir", str(tmp_path)]) == 1
    assert "Release apply stopped" in capsys.readouterr().err


def test_release_runs_as_a_module_from_its_folder(tmp_path):
    """The deployer runs `python3 -m install.deploy_apply` from the release folder."""
    result = subprocess.run(
        (sys.executable, "-B", "-s", "-m", "install.deploy_apply", "--help"),
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "--settings-dir" in result.stdout


def test_apply_upgrades_the_runner_listeners_before_the_deploy_service(
    components, monkeypatch, capsys
):
    for name in ("runner-b.env", "runner-a.env", "runner-.env", "other.env"):
        (components.folder / name).write_text("")
    monkeypatch.setattr(
        deploy_apply.upgrade_runner,
        "apply",
        lambda settings: components.calls.append(("runners", settings)),
    )
    monkeypatch.setattr(
        deploy_apply.upgrade_runner,
        "preflight",
        lambda settings: components.calls.append(("preflight", settings)),
    )
    (components.folder / "monitor.env").write_text("")
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert "Runner listeners: check.\nDeploy service: apply.\n" in capsys.readouterr().out
    assert [call[0] for call in components.calls] == ["preflight", "monitor", "runners", "deploy"]
    assert components.calls[0][1] == components.calls[2][1]
    assert components.calls[2][1] == [{"FILE": "runner-a.env"}, {"FILE": "runner-b.env"}]


def test_apply_skips_the_runner_step_without_listener_settings(components, monkeypatch, capsys):
    monkeypatch.setattr(
        deploy_apply.upgrade_runner, "apply", lambda settings: pytest.fail("no listeners")
    )
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert "Runner listeners" not in capsys.readouterr().out


def test_apply_passes_each_component_its_settings(monkeypatch, tmp_path, capsys):
    folder = tmp_path / "settings"
    folder.mkdir()
    for name in ("deploy.env", "pressure.env", "vm.env"):
        (folder / name).write_text("")
    calls = []
    monkeypatch.setattr(
        deploy_apply,
        "read_env",
        lambda path: {"FILE": path.name, "ENGSYS_METRICS_TEXTFILE_DIR": f"/x/{path.stem}"},
    )
    monkeypatch.setattr(
        deploy_apply.pressure, "total_memory_mib", lambda proc: calls.append(proc) or 4096
    )
    monkeypatch.setattr(
        deploy_apply.install_pressure,
        "install",
        lambda values, exporter, total, apply: calls.append(
            ("pressure", values["FILE"], exporter, total, apply)
        ),
    )
    monkeypatch.setattr(
        deploy_apply.install_vm,
        "pending",
        lambda values, source: calls.append(("pending", values["FILE"], source)) or "none",
    )
    monkeypatch.setattr(
        deploy_apply.install_vm,
        "enabled",
        lambda values: calls.append(("enabled", values["FILE"])) or True,
    )
    monkeypatch.setattr(
        deploy_apply.install_vm,
        "install",
        lambda values, apply, source, restart: calls.append(
            ("vm", values["FILE"], apply, source, restart)
        ),
    )
    monkeypatch.setattr(
        deploy_apply.install_deploy,
        "install",
        lambda values, apply, root, start: calls.append(
            ("deploy", values["FILE"], apply, root, start)
        ),
    )
    source = Path("/releases/x/install")
    deploy_apply.apply(folder, source)
    assert calls == [
        deploy_apply.pressure.PROC,
        ("pressure", "pressure.env", Path("/x/pressure"), 4096, True),
        ("pending", "vm.env", source),
        ("enabled", "vm.env"),
        ("vm", "vm.env", True, source, False),
        ("deploy", "deploy.env", True, Path("/releases/x"), False),
    ]
    assert capsys.readouterr().out == (
        "Pressure governor: apply.\nVM pool: reload.\nDeploy service: apply.\n"
    )


def test_apply_explains_why_it_will_not_turn_the_pool_off(components, monkeypatch):
    (components.folder / "vm.env").write_text("")
    monkeypatch.setattr(deploy_apply.install_vm, "pending", lambda values, source: "disable")
    with pytest.raises(deploy_apply.InstallError) as raised:
        deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert str(raised.value) == (
        "vm.env turns the VM pool off, which ends running VM jobs. Turn it off with "
        "the VM installer by hand, or remove vm.env to leave the pool alone."
    )


def test_apply_main_checks_the_release_and_needs_its_settings(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(deploy_apply.os, "geteuid", lambda: 1000)
    assert deploy_apply.main(["--settings-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().err == (
        "Release apply stopped: The deploy service applies releases as root.\n"
    )
    monkeypatch.setattr(deploy_apply.os, "geteuid", lambda: 0)
    versions = []
    monkeypatch.setattr(deploy_apply, "require_ubuntu", lambda *given: versions.append(given))
    monkeypatch.setattr(deploy_apply, "apply", lambda folder, source: None)
    assert deploy_apply.main(["--settings-dir", str(tmp_path)]) == 0
    assert versions == [("24.04", "26.04")]
    with pytest.raises(SystemExit):
        deploy_apply.main([])
    with pytest.raises(SystemExit):
        deploy_apply.main(["--help"])
    assert "Apply a staged engsys release to this host." in capsys.readouterr().out


def test_apply_installs_the_monitor_then_upgrades_listeners(components, monkeypatch, capsys):
    monkeypatch.setattr(deploy_apply.upgrade_runner, "preflight", lambda settings: None)
    for name in ("monitor.env", "runner-a.env"):
        (components.folder / name).write_text("")
    monkeypatch.setattr(
        deploy_apply.upgrade_runner,
        "apply",
        lambda settings: components.calls.append(("runners", settings)),
    )
    deploy_apply.apply(components.folder, Path("/releases/x/install"))
    assert [call[0] for call in components.calls] == ["monitor", "runners", "deploy"]
    assert capsys.readouterr().out == (
        "Fallback monitor: apply.\nRunner listeners: check.\nDeploy service: apply.\n"
    )
