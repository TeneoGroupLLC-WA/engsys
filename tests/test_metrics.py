import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from engsys.config import read_env
from engsys.host_config import host_settings
from install import install_metrics, metrics
from install import install_runner as runner
from install.install_common import InstallError


@pytest.mark.parametrize(
    ("status", "fields", "ready"),
    [
        (0, "disk ext4 rw,nodev", True),
        (1, "", False),
        (0, "other ext4 rw", False),
        (0, "disk ext4 ro", False),
        (0, "disk xfs rw", False),
    ],
)
def test_snapshot_reports_verified_mount_and_local_state(
    tmp_path, monkeypatch, status, fields, ready
):
    def check_mount(args, **kwargs):
        assert args == (
            "/usr/bin/findmnt",
            "--task",
            "1",
            "--mountpoint",
            str(tmp_path),
            "--noheadings",
            "--output",
            "UUID,FSTYPE,OPTIONS",
        )
        assert kwargs == {"check": False, "capture_output": True, "text": True}
        return SimpleNamespace(returncode=status, stdout=fields)

    def state(args, **kwargs):
        assert args[:4] == ("/usr/bin/systemctl", "show", "--property=ActiveState", "--value")
        assert kwargs == {"text": True}
        assert args[4] in {"engsys-example.service", "engsys-example-egress.service"}
        return "inactive\n" if args[4].endswith("-egress.service") else "active\n"

    monkeypatch.setattr(metrics.subprocess, "run", check_mount)
    monkeypatch.setattr(metrics.subprocess, "check_output", state)
    monkeypatch.setattr(metrics.shutil, "disk_usage", lambda path: SimpleNamespace(free=100))
    monkeypatch.setattr(metrics.time, "time", lambda: 123.4)
    result = metrics.snapshot("engsys-example", tmp_path, "disk", 50)
    assert 'engsys_runner_service_active{runner="engsys-example"} 1\n' in result
    assert 'engsys_runner_policy_active{runner="engsys-example"} 0\n' in result
    assert f'engsys_data_mount_ready{{runner="engsys-example"}} {int(ready)}\n' in result
    assert ('engsys_data_free_bytes{runner="engsys-example"} 100\n' in result) is ready
    assert 'engsys_data_reserve_bytes{runner="engsys-example"} 50\n' in result
    assert 'engsys_metrics_generated_timestamp_seconds{runner="engsys-example"} 123\n' in result
    assert "# TYPE engsys_runner_service_active gauge\n" in result


def test_snapshot_rejects_invalid_runner_label(tmp_path):
    with pytest.raises(ValueError, match="unit name"):
        metrics.snapshot("invalid", tmp_path, "disk", 50)


def test_publish_replaces_snapshot_and_cleans_staging(tmp_path):
    output = tmp_path / "engsys-example.prom"
    metrics.publish(output, "first\n")
    metrics.publish(output, "second\n")
    assert output.read_text() == "second\n"
    assert output.stat().st_mode & 0o777 == 0o644
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("owner", "instance", "key"),
    [
        ("example-org", "", "example-org"),
        ("example-org", "second", "example-org--second-runner"),
        ("a" * 39, "b" * 31, f"{'a' * 39}--{'b' * 31}-runner"),
    ],
)
def test_install_metrics_targets_existing_exporter(
    tmp_path, monkeypatch, apply, owner, instance, key
):
    values = read_env(Path(".env.example"), example=True) | {
        "ENGSYS_GITHUB_REPOSITORY": f"{owner}/example-project",
        "ENGSYS_RUNNER_INSTANCE": instance,
    }
    spec = host_settings(values)
    exporter = tmp_path.resolve() / "textfiles"
    exporter.mkdir()
    files = {}
    commands = []
    checked = []
    plans = []
    monkeypatch.setattr(install_metrics, "CONTROL", exporter.parent / "runners")
    monkeypatch.setattr(install_metrics, "COLLECTORS", exporter.parent / "collectors")
    monkeypatch.setattr(install_metrics, "SYSTEMD", exporter.parent / "units")
    monkeypatch.setattr(
        install_metrics, "check_root", lambda *args, **kwargs: checked.append((args, kwargs))
    )

    def read_plan(path):
        plans.append(path)
        return runner.plan(replace(spec, label="engsys-previous", memory_high=123))

    monkeypatch.setattr(install_metrics, "read_plan", read_plan)
    monkeypatch.setattr(install_metrics, "directory", lambda path: None)
    monkeypatch.setattr(
        install_metrics, "put", lambda source, target: files.update({target: source.read_text()})
    )

    def command(*args, **kwargs):
        assert kwargs == {"sudo": True}
        commands.append(args)

    monkeypatch.setattr(install_metrics, "command", command)
    install_metrics.install(spec, exporter, apply=apply)
    if not apply:
        assert not files and not commands and not plans
        assert checked == [((exporter,), {"must_exist": True})]
        return
    unit = f"{spec.unit}-metrics"
    registration = install_metrics.CONTROL / key
    assert plans == [registration]
    assert checked[:4] == [
        ((path,), {"must_exist": True})
        for path in (
            exporter,
            install_metrics.CONTROL.parent,
            install_metrics.CONTROL,
            registration,
        )
    ]
    service = files[install_metrics.SYSTEMD / f"{unit}.service"]
    program = install_metrics.COLLECTORS / key / "metrics.py"
    expected_exec = (
        f"ExecStart=/usr/bin/python3 -I {program} {spec.unit} "
        f"{spec.mount} {spec.uuid} {spec.free_bytes} {exporter / (spec.unit + '.prom')}"
    )
    assert service.splitlines() == [
        "[Unit]",
        "Description=Publish engsys host metrics",
        "",
        "[Service]",
        "Type=oneshot",
        expected_exec,
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "ProtectHome=yes",
        "ProtectSystem=strict",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "RestrictAddressFamilies=AF_UNIX",
        f"ReadWritePaths={exporter}",
        "TimeoutStartSec=20s",
        f"LogNamespace={spec.journal_namespace}",
    ]
    assert files[install_metrics.SYSTEMD / f"{unit}.timer"].splitlines() == [
        "[Unit]",
        "Description=Refresh engsys host metrics",
        "",
        "[Timer]",
        "OnActiveSec=1s",
        "OnUnitActiveSec=30s",
        "AccuracySec=5s",
        f"Unit={unit}.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
    ]
    assert commands == [
        ("systemctl", "daemon-reload"),
        ("systemctl", "start", f"{unit}.service"),
        ("systemctl", "enable", "--now", f"{unit}.timer"),
    ]


@pytest.mark.parametrize(
    "changed",
    [
        {"ENGSYS_GITHUB_REPOSITORY": "example-org/other"},
        {"ENGSYS_FREE_BYTES": "1024"},
        {"ENGSYS_DATA_UUID": "00000000-0000-0000-0000-000000000000"},
        None,
    ],
)
def test_install_metrics_rejects_mismatched_or_invalid_runner_plan(tmp_path, monkeypatch, changed):
    values = read_env(Path(".env.example"), example=True)
    original = host_settings(values)
    conflicting = host_settings(values | (changed or {}))
    monkeypatch.setattr(install_metrics, "CONTROL", tmp_path / "runners")
    monkeypatch.setattr(install_metrics, "check_root", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_metrics, "put", lambda *args: pytest.fail("overwrote collector"))
    monkeypatch.setattr(
        install_metrics, "directory", lambda *args: pytest.fail("changed collector")
    )

    def read_plan(*args, **kwargs):
        assert args == ("cat", str(install_metrics.CONTROL / "example-org" / "plan.json"))
        assert kwargs == {"sudo": True, "capture": True}
        return runner.plan(original) if changed else "[]"

    monkeypatch.setattr(runner, "command", read_plan)
    with pytest.raises(InstallError, match="differ from the prepared runner's scope or storage"):
        install_metrics.install(conflicting, tmp_path.resolve(), apply=True)


def test_install_metrics_preserves_an_existing_runner_with_the_helper_name(tmp_path, monkeypatch):
    spec = host_settings(read_env(Path(".env.example"), example=True))
    control = tmp_path / "runners"
    (control / "example-org-metrics").mkdir(parents=True)
    monkeypatch.setattr(install_metrics, "CONTROL", control)
    monkeypatch.setattr(install_metrics, "check_root", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_metrics, "read_plan", lambda path: runner.plan(spec))
    monkeypatch.setattr(install_metrics, "directory", lambda *args: pytest.fail("changed runner"))
    with pytest.raises(InstallError, match="reserved by a runner"):
        install_metrics.install(spec, tmp_path.resolve(), apply=True)


def test_install_rejects_noncanonical_exporter(tmp_path):
    spec = host_settings(read_env(Path(".env.example"), example=True))
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(InstallError, match="canonical"):
        install_metrics.install(spec, alias, apply=False)


@pytest.mark.parametrize("error", [None, OSError, ValueError, subprocess.CalledProcessError])
def test_metrics_cli_passes_snapshot_inputs(tmp_path, monkeypatch, capsys, error):
    output = tmp_path / "state.prom"
    calls = []

    def sample(*args):
        assert args == ("engsys-example", tmp_path, "uuid", 42)
        if error is subprocess.CalledProcessError:
            raise error(2, ("findmnt",))
        if error:
            raise error("sample failed")
        return "sample\n"

    monkeypatch.setattr(metrics, "snapshot", sample)
    monkeypatch.setattr(metrics, "publish", lambda *args: calls.append(args))
    status = metrics.main(["engsys-example", str(tmp_path), "uuid", "42", str(output)])
    if error:
        assert status == 1
        assert not calls
        assert capsys.readouterr().err.startswith("engsys metrics: ")
    else:
        assert status == 0
        assert calls == [(output, "sample\n")]


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("error", [None, OSError, ValueError, subprocess.CalledProcessError])
def test_install_metrics_cli_loads_only_the_selected_config(
    tmp_path, monkeypatch, capsys, apply, error
):
    config = tmp_path / ".env"
    values = read_env(Path(".env.example"), example=True)
    values["ENGSYS_METRICS_TEXTFILE_DIR"] = str(tmp_path / "metrics")
    expected = host_settings(values)
    calls = []

    def load(path):
        assert path == config
        return values

    def perform(spec, exporter, *, apply):
        calls.append((spec, exporter, apply))
        if error is subprocess.CalledProcessError:
            raise error(2, ("systemctl",))
        if error:
            raise error("install failed")

    monkeypatch.setattr(install_metrics, "guard_operator", lambda: calls.append("operator"))
    monkeypatch.setattr(install_metrics, "require_ubuntu", lambda *args: calls.append(args))
    monkeypatch.setattr(install_metrics, "settings", load)
    monkeypatch.setattr(install_metrics, "install", perform)
    args = ["--env-file", str(config)] + (["--apply"] if apply else [])
    assert install_metrics.main(args) == (1 if error else 0)
    assert calls == ["operator", ("24.04", "26.04"), (expected, tmp_path / "metrics", apply)]
    if error:
        assert capsys.readouterr().err.startswith("Metrics installer stopped: ")


@pytest.mark.parametrize(
    ("entry", "description"),
    [(metrics.main, metrics.__doc__), (install_metrics.main, install_metrics.__doc__)],
)
def test_metrics_help_lists_command_purpose(entry, description, capsys):
    with pytest.raises(SystemExit) as stopped:
        entry(["--help"])
    assert stopped.value.code == 0
    lines = " ".join(capsys.readouterr().out.split())
    assert description in lines


def test_failed_publication_keeps_previous_complete_snapshot(tmp_path, monkeypatch):
    target = tmp_path / "engsys.prom"
    target.write_text("previous\n")

    def fail(path, destination):
        assert path.parent == destination.parent
        assert destination == target
        assert path.read_text() == "new\n"
        raise OSError("rename failed")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="rename failed"):
        metrics.publish(target, "new\n")
    assert target.read_text() == "previous\n"
    assert list(tmp_path.iterdir()) == [target]
