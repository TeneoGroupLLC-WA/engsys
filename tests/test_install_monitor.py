from pathlib import Path
from unittest.mock import Mock, call

import pytest

from install import install_monitor as installer
from install import monitor

EXPORTER = Path("/var/lib/node_exporter/textfile")
VALUES = {
    "ENGSYS_MONITOR_APP_ID": "12345",
    "ENGSYS_MONITOR_APP_KEY_FILE": "/etc/engsys/monitor/app.pem",
    "ENGSYS_MONITOR_REPOSITORIES": "all",
    "ENGSYS_MONITOR_VM_METRICS": "http://vm.example.org:9100/metrics",
    "ENGSYS_MONITOR_VM_LABEL": "engsys-vm",
    "ENGSYS_MONITOR_VM_CANARY": "example-org/alpha:canary.yml",
}


def test_monitor_settings_keep_only_monitor_keys_sorted():
    content, parsed = installer.monitor_settings(
        {**VALUES, "ENGSYS_RUNNER_USER": "ci-runner", "ENGSYS_METRICS_TEXTFILE_DIR": "/x/y"}
    )
    assert content == "".join(f"{key}={VALUES[key]}\n" for key in sorted(VALUES))
    assert parsed.pools[0].name == "vm"


def test_invalid_monitor_settings_stop_the_installer():
    with pytest.raises(installer.InstallError) as raised:
        installer.monitor_settings({**VALUES, "ENGSYS_MONITOR_ACT": "1"})
    assert str(raised.value) == "Set ENGSYS_MONITOR_ACT to true or false."


def test_main_shows_help(capsys):
    with pytest.raises(SystemExit):
        installer.main(["--help"])
    assert "Install the fallback monitor on the monitoring host" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        installer.main([])


def test_service_runs_the_installed_monitor_with_hardening():
    text = installer.service_unit(EXPORTER)
    assert (
        "ExecStart=/usr/bin/python3 -I /etc/engsys/monitor/monitor.py --settings "
        "/etc/engsys/monitor/settings.env /var/lib/node_exporter/textfile/engsys-monitor.prom\n"
    ) in text
    for line in (
        "Type=oneshot",
        "TimeoutStartSec=15min",
        "StateDirectory=engsys-monitor",
        "StateDirectoryMode=0700",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "RestrictNamespaces=yes",
        "ReadWritePaths=/var/lib/node_exporter/textfile",
        "LimitCORE=0",
        "LogNamespace=engsys-monitor",
        "After=network-online.target",
    ):
        assert f"\n{line}\n" in text


def test_timer_runs_at_the_poll_interval():
    text = installer.timer_unit(45)
    for line in (
        "OnBootSec=1min",
        "OnUnitInactiveSec=45s",
        "AccuracySec=5s",
        "Unit=engsys-monitor.service",
        "WantedBy=timers.target",
    ):
        assert f"\n{line}\n" in text


@pytest.mark.parametrize("exporter", [Path("relative/dir"), Path("/"), Path("/a b/c")])
def test_install_rejects_bad_exporter_paths(exporter):
    with pytest.raises(installer.InstallError) as raised:
        installer.install(VALUES, exporter, apply=False)
    assert str(raised.value) == (
        "Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path."
    )


def test_install_rejects_non_canonical_exporter(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(installer.InstallError) as raised:
        installer.install(VALUES, (tmp_path / "link").absolute(), apply=False)
    assert str(raised.value) == "The textfile directory must use its canonical path."


@pytest.mark.parametrize(
    ("values", "shown"),
    [
        (VALUES, "runs every 60s and alerts only; pools: vm."),
        (
            {
                **VALUES,
                "ENGSYS_MONITOR_ACT": "true",
                "ENGSYS_MONITOR_POLL_SEC": "30",
                "ENGSYS_MONITOR_HOST_METRICS": "http://host.example.org/m",
                "ENGSYS_MONITOR_HOST_LABEL": "engsys-host",
                "ENGSYS_MONITOR_HOST_CANARY": "example-org/alpha:canary.yml",
            },
            "runs every 30s and acts; pools: vm, host.",
        ),
    ],
)
def test_preview_changes_nothing(monkeypatch, capsys, tmp_path, values, shown):
    runner = Mock()
    monkeypatch.setattr(installer, "command", runner)
    installer.install(values, tmp_path.resolve(), apply=False)
    assert capsys.readouterr().out == f"engsys-monitor.timer {shown}\n"
    runner.assert_not_called()


def test_check_key_reports_a_bad_key(monkeypatch):
    def refuse(path):
        raise monitor.SettingsError("The monitor App's key cannot be read.")

    monkeypatch.setattr(installer.monitor, "check_private", refuse)
    with pytest.raises(installer.InstallError) as raised:
        installer.check_key(Path("/etc/engsys/monitor/app.pem"))
    assert str(raised.value) == (
        "The monitor App's key cannot be read. Put it where ENGSYS_MONITOR_APP_KEY_FILE says."
    )
    seen = []
    monkeypatch.setattr(installer.monitor, "check_private", seen.append)
    installer.check_key(Path("/etc/x/y"))
    assert seen == [Path("/etc/x/y")]


@pytest.fixture
def host(monkeypatch, tmp_path):
    home = tmp_path / "etc" / "monitor"
    monkeypatch.setattr(installer, "HOME", home)
    monkeypatch.setattr(installer, "PROGRAM", home / "monitor.py")
    monkeypatch.setattr(installer.monitor, "SETTINGS", home / "settings.env")
    monkeypatch.setattr(installer, "SYSTEMD", tmp_path / "systemd")
    published = {}

    def publish(source, target, mode="0644"):
        published[target] = (Path(source).read_text(), mode)

    monkeypatch.setattr(installer, "publish", publish)
    checks = Mock()
    monkeypatch.setattr(installer, "check_root", checks)
    made = Mock()
    monkeypatch.setattr(installer, "directory", made)
    journals = Mock()
    monkeypatch.setattr(installer, "publish_journal", journals)
    keys = Mock()
    monkeypatch.setattr(installer, "check_key", keys)
    runner = Mock(return_value="")
    monkeypatch.setattr(installer, "command", runner)
    return home, published, checks, made, journals, keys, runner


def test_apply_publishes_the_program_settings_and_units(host, tmp_path):
    home, published, checks, made, journals, keys, runner = host
    exporter = tmp_path.resolve()
    installer.install({**VALUES, "ENGSYS_LOG_RETENTION_DAYS": "3"}, exporter, apply=True)
    assert checks.call_args_list == [
        call(exporter, must_exist=True),
        call(home.parent),
        call(home),
    ]
    keys.assert_called_once_with(Path("/etc/engsys/monitor/app.pem"))
    made.assert_called_once_with(home)
    assert journals.call_args[0][0] == "engsys-monitor"
    assert "MaxRetentionSec=3day" in journals.call_args[0][1]
    systemd = tmp_path / "systemd"
    assert published == {
        home / "monitor.py": (Path(monitor.__file__).read_text(), "0644"),
        home / "settings.env": (
            "".join(f"{key}={VALUES[key]}\n" for key in sorted(VALUES)),
            "0600",
        ),
        systemd / "engsys-monitor.service": (installer.service_unit(exporter), "0644"),
        systemd / "engsys-monitor.timer": (installer.timer_unit(60), "0644"),
    }
    assert list(published) == [
        home / "monitor.py",
        home / "settings.env",
        systemd / "engsys-monitor.service",
        systemd / "engsys-monitor.timer",
    ]
    assert runner.call_args_list == [
        call("systemctl", "daemon-reload", sudo=True),
        call("systemctl", "enable", "--now", "engsys-monitor.timer", sudo=True),
    ]


def test_apply_checks_the_key_before_any_change(host, tmp_path):
    _, published, _, made, _, keys, runner = host
    keys.side_effect = installer.InstallError("bad key")
    with pytest.raises(installer.InstallError, match="bad key"):
        installer.install(VALUES, tmp_path.resolve(), apply=True)
    made.assert_not_called()
    runner.assert_not_called()
    assert published == {}


def test_main_reads_the_env_file_and_reports_failures(monkeypatch, capsys, tmp_path):
    seen = []
    monkeypatch.setattr(installer, "guard_operator", lambda: None)
    monkeypatch.setattr(installer, "require_ubuntu", lambda *versions: seen.append(versions))
    monkeypatch.setattr(
        installer, "settings", lambda path: {"ENGSYS_METRICS_TEXTFILE_DIR": "/x/y", "P": str(path)}
    )
    monkeypatch.setattr(
        installer,
        "install",
        lambda values, exporter, apply: seen.append((values["P"], exporter, apply)),
    )
    env = tmp_path / ".env"
    assert installer.main(["--env-file", str(env), "--apply"]) == 0
    assert seen == [("24.04", "26.04"), (str(env), Path("/x/y"), True)]
    monkeypatch.setattr(installer, "settings", lambda path: {"P": "q"})
    assert installer.main(["--env-file", str(env)]) == 0
    assert seen[-1] == ("q", Path(""), False)

    def fail(values, exporter, apply):
        raise installer.InstallError("nope")

    monkeypatch.setattr(installer, "install", fail)
    assert installer.main(["--env-file", str(env)]) == 1
    assert capsys.readouterr().err == "Monitor installer stopped: nope\n"
