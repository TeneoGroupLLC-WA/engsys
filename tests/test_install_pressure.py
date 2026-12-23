from pathlib import Path
from unittest.mock import Mock, call

import pytest

from install import install_pressure as installer
from install import pressure

TOTAL = 32 * 1024
JOURNALS = Mock()
EXPORTER = Path("/var/lib/node_exporter/textfile")


def test_governor_settings_keep_only_governor_keys_sorted():
    values = {
        "ENGSYS_VM_MAX": "1",
        "ENGSYS_PRESSURE_VM_FLOOR": "0",
        "ENGSYS_VM_MEMORY_MIB": "4096",
        "ENGSYS_VM_HOST_RESERVE_MIB": "2048",
        "ENGSYS_RUNNER_USER": "ci-runner",
        "ENGSYS_VM_MAXIMUM": "9",
        "ENGSYS_PRESSURE_": "x",
    }
    content, parsed = installer.governor_settings({**values, "ENGSYS_PRESSURE_": "x"}, TOTAL)
    assert content == (
        "ENGSYS_PRESSURE_VM_FLOOR=0\n"
        "ENGSYS_VM_HOST_RESERVE_MIB=2048\n"
        "ENGSYS_VM_MAX=1\n"
        "ENGSYS_VM_MEMORY_MIB=4096\n"
    )
    assert parsed.pools["vm"].maximum == 1


def test_invalid_governor_settings_stop_the_installer():
    with pytest.raises(installer.InstallError, match="ENGSYS_VM_MAX"):
        installer.governor_settings({"ENGSYS_VM_MAX": "9"}, TOTAL)


def test_unit_runs_the_installed_governor_with_hardening():
    text = installer.unit(EXPORTER)
    assert (
        "ExecStart=/usr/bin/python3 -I /etc/engsys/pressure/pressure.py --settings "
        "/etc/engsys/pressure/settings.env /var/lib/node_exporter/textfile/engsys-pressure.prom\n"
    ) in text
    for line in (
        "ExecReload=/bin/kill -HUP $MAINPID",
        "StateDirectory=engsys-pressure",
        "RuntimeDirectory=engsys-pressure",
        "RuntimeDirectoryMode=0755",
        "RuntimeDirectoryPreserve=restart",
        "Type=exec",
        "Restart=always",
        "RestartSec=5s",
        "CapabilityBoundingSet=",
        "ProtectSystem=strict",
        "PrivateNetwork=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "ReadWritePaths=/var/lib/node_exporter/textfile",
        "WantedBy=multi-user.target",
    ):
        assert f"\n{line}\n" in text


@pytest.mark.parametrize("exporter", [Path("relative/dir"), Path("/"), Path("/a b/c")])
def test_install_rejects_bad_exporter_paths(exporter):
    with pytest.raises(installer.InstallError):
        installer.install({}, exporter, TOTAL, apply=False)


def test_install_rejects_non_canonical_exporter(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(installer.InstallError, match="canonical"):
        installer.install({}, (tmp_path / "link").absolute(), TOTAL, apply=False)


def test_preview_changes_nothing(monkeypatch, capsys, tmp_path):
    runner = Mock()
    monkeypatch.setattr(installer, "command", runner)
    installer.install({}, tmp_path.resolve(), TOTAL, apply=False)
    assert capsys.readouterr().out == "engsys-pressure.service governs: vm (maximum 2)\n"
    runner.assert_not_called()


@pytest.fixture
def host(monkeypatch, tmp_path):
    home = tmp_path / "etc" / "pressure"
    monkeypatch.setattr(installer, "HOME", home)
    monkeypatch.setattr(installer, "PROGRAM", home / "pressure.py")
    monkeypatch.setattr(installer, "RESTART_OWED", home / "restart-owed")
    monkeypatch.setattr(installer.pressure, "SETTINGS", home / "settings.env")
    monkeypatch.setattr(installer, "SYSTEMD", tmp_path / "systemd")
    published = {}
    monkeypatch.setattr(
        installer,
        "publish",
        lambda source, target: published.update({target: Path(source).read_text()}),
    )
    checks = Mock()
    monkeypatch.setattr(installer, "check_root", checks)
    made = Mock()
    monkeypatch.setattr(installer, "directory", made)
    monkeypatch.setattr(installer, "publish_journal", JOURNALS)
    JOURNALS.reset_mock()
    return home, published, checks, made


@pytest.mark.parametrize(
    ("installed", "state", "action"),
    [
        (None, "inactive", "restart"),
        ("same", "active", "reload"),
        ("same", "failed", "restart"),
        ("older", "active", "restart"),
        ("unit", "active", "restart"),
        ("no-unit", "active", "restart"),
        ("owed", "active", "restart"),
    ],
)
def test_apply_publishes_and_reloads_only_an_unchanged_running_governor(
    host, monkeypatch, tmp_path, installed, state, action
):
    home, published, checks, made = host
    exporter = tmp_path.resolve()
    current = Path(pressure.__file__).read_text(encoding="utf-8")
    systemd = tmp_path / "systemd"
    if installed:
        home.mkdir(parents=True)
        (home / "pressure.py").write_text("x")
        if installed != "no-unit":
            systemd.mkdir()
            (systemd / "engsys-pressure.service").write_text("x")
        if installed == "owed":
            (home / "restart-owed").write_text("")
    texts = {
        home / "pressure.py": "old" if installed == "older" else current,
        systemd / "engsys-pressure.service": "old"
        if installed == "unit"
        else installer.unit(exporter),
    }
    monkeypatch.setattr(installer, "root_text", lambda path: texts[path])
    runner = Mock(side_effect=lambda *args, **kwargs: f"{state}\n" if "show" in args else "")
    monkeypatch.setattr(installer, "command", runner)
    installer.install({"ENGSYS_VM_MAX": "1"}, exporter, TOTAL, apply=True)
    assert checks.call_args_list == [
        call(exporter, must_exist=True),
        call(home.parent),
        call(home),
    ]
    made.assert_called_once_with(home)
    assert published == {
        home / "pressure.py": current,
        home / "settings.env": "ENGSYS_VM_MAX=1\n",
        systemd / "engsys-pressure.service": installer.unit(exporter),
    }
    assert runner.call_args_list == [
        call(
            "systemctl",
            "show",
            "-p",
            "ActiveState",
            "--value",
            "engsys-pressure.service",
            capture=True,
        ),
        *([call("touch", "--", str(home / "restart-owed"), sudo=True)] * (action == "restart")),
        call("systemctl", "daemon-reload", sudo=True),
        call("systemctl", "enable", "engsys-pressure.service", sudo=True),
        call("systemctl", action, "engsys-pressure.service", sudo=True),
        *([call("rm", "-f", "--", str(home / "restart-owed"), sudo=True)] * (action == "restart")),
    ]
    JOURNALS.assert_called_once()
    namespace, retention, _ = JOURNALS.call_args.args
    assert namespace == "engsys-pressure"
    assert retention == (
        "[Journal]\nSystemMaxUse=62914560\nRuntimeMaxUse=62914560\nMaxRetentionSec=7day\nMaxFileSec=1day\n"
    )
    assert "\nLogNamespace=engsys-pressure\n" in installer.unit(exporter)


def test_main_previews_with_host_memory(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    monkeypatch.setattr(installer, "guard_operator", Mock())
    monkeypatch.setattr(installer, "require_ubuntu", Mock())
    monkeypatch.setattr(
        installer, "settings", Mock(return_value={"ENGSYS_METRICS_TEXTFILE_DIR": "/x/y"})
    )
    monkeypatch.setattr(installer.pressure, "total_memory_mib", Mock(return_value=TOTAL))
    run = Mock()
    monkeypatch.setattr(installer, "install", run)
    assert installer.main(["--env-file", str(env)]) == 0
    installer.require_ubuntu.assert_called_once_with("24.04", "26.04")
    installer.settings.assert_called_once_with(env)
    assert run.call_args == call(
        {"ENGSYS_METRICS_TEXTFILE_DIR": "/x/y"}, Path("/x/y"), TOTAL, apply=False
    )
    assert installer.main(["--env-file", str(env), "--apply"]) == 0
    assert run.call_args.kwargs == {"apply": True}


def test_main_reports_failures(monkeypatch, capsys):
    monkeypatch.setattr(installer, "guard_operator", Mock(side_effect=installer.InstallError("no")))
    assert installer.main(["--env-file", "x"]) == 1
    assert capsys.readouterr().err == "Pressure governor installer stopped: no\n"
