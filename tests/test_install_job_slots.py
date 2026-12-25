import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from install import install_job_slots as installer
from install import job_slots, runtime


@pytest.fixture
def spec(tmp_path):
    return runtime.Runtime(
        "/srv/engsys",
        "uuid",
        str(tmp_path / "runner"),
        "table",
        "engsys-example.service",
        100,
        7,
        1024,
        "example-ci",
        "example-ci",
        123,
        123,
    )


@pytest.mark.parametrize("fault", [None, "owner", "writable", "symlink", "unit", "group"])
def test_installed_runner_manifest_validation(tmp_path, monkeypatch, spec, fault):
    control = tmp_path / "etc" / "runners"
    manifest = control / "example" / "runtime.json"
    manifest.parent.mkdir(parents=True)
    checker = Mock()
    monkeypatch.setattr(installer, "CONTROL", control)
    monkeypatch.setattr(installer, "check_root", checker)
    data = vars(spec).copy()
    if fault == "unit":
        data["unit"] = "unrelated.service"
    if fault == "group":
        data["group"] = "not a group"
    metadata = {"owner": "81a0 123", "writable": "81b0 0", "symlink": "a1ff 0"}
    runner = Mock(
        side_effect=[str(manifest) + "\n", metadata.get(fault, "81a0 0"), json.dumps(data)]
    )
    monkeypatch.setattr(installer, "command", runner)
    if fault:
        with pytest.raises(installer.InstallError):
            installer.installed_runners()
    else:
        assert installer.installed_runners() == {manifest.parent: spec}
        assert runner.call_args_list[-1] == call("cat", str(manifest), sudo=True, capture=True)
    assert checker.call_args_list == [
        call(control.parent),
        call(control),
        call(manifest.parent, must_exist=True),
    ]
    assert runner.call_args_list[:2] == [
        call(
            "find",
            str(control),
            "-mindepth",
            "2",
            "-maxdepth",
            "2",
            "-name",
            "runtime.json",
            "-print",
            sudo=True,
            capture=True,
        ),
        call("stat", "-c", "%f %u", "--", str(manifest), sudo=True, capture=True),
    ]


def test_no_runners_to_refresh_on_a_new_host(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "CONTROL", tmp_path / "runners")
    monkeypatch.setattr(installer, "check_root", Mock())
    runner = Mock()
    monkeypatch.setattr(installer, "command", runner)
    assert installer.installed_runners() == {}
    runner.assert_not_called()


@pytest.mark.parametrize("active", [True, False])
def test_first_install_refuses_noninactive_listeners(monkeypatch, tmp_path, spec, active):
    command = Mock(return_value="active\n" if active else "inactive\n")
    monkeypatch.setattr(installer, "command", command)
    if active:
        with pytest.raises(installer.InstallError, match=spec.unit):
            installer.require_stopped({tmp_path: spec})
    else:
        installer.require_stopped({tmp_path: spec})
    command.assert_called_once_with(
        "systemctl", "show", "-p", "ActiveState", "--value", spec.unit, capture=True
    )


def test_units_define_the_socket_and_privilege_boundary():
    units = installer.unit_files(Path("/etc/engsys/job-slots/job_slots.py"))
    assert units.keys() == {"engsys-job-slots.socket", "engsys-job-slots@.service"}
    assert units[installer.SOCKET].splitlines()[4:8] == [
        "ListenStream=/run/engsys-job-slots.sock",
        "Accept=yes",
        "SocketMode=0666",
        "RemoveOnStop=yes",
    ]
    expected = {
        "Type=exec",
        "StandardInput=socket",
        "StandardOutput=journal",
        "StandardError=journal",
        "ExecStart=/usr/bin/python3 -I /etc/engsys/job-slots/job_slots.py",
        "RuntimeDirectory=engsys-job-slots",
        "RuntimeDirectoryMode=0700",
        "RuntimeDirectoryPreserve=yes",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=CAP_SYS_PTRACE CAP_DAC_READ_SEARCH",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateDevices=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "LogNamespace=engsys-job-slots",
    }
    assert set(units[installer.SERVICE].splitlines()[4:]) == expected


@pytest.mark.parametrize("fails", [False, True])
def test_publish_limit_replaces_atomically_and_cleans_up(tmp_path, monkeypatch, fails):
    dest = tmp_path / "limit"
    temp = tmp_path / ".limit-123"
    source = tmp_path / "operator-limit"
    command = Mock(return_value=str(temp) + "\n")
    publish = Mock(side_effect=OSError("no space") if fails else None)
    monkeypatch.setattr(installer, "command", command)
    monkeypatch.setattr(installer, "put", publish)
    if fails:
        with pytest.raises(OSError, match="no space"):
            installer.publish(source, dest)
    else:
        installer.publish(source, dest)
    publish.assert_called_once_with(source, temp, "0644", "root")
    expected = [call("mktemp", "--", str(tmp_path / ".limit-XXXXXX"), sudo=True, capture=True)]
    if not fails:
        expected.append(call("mv", "-T", "--", str(temp), str(dest), sudo=True))
    expected.append(call("rm", "-f", "--", str(temp), sudo=True))
    assert command.call_args_list == expected


@pytest.mark.parametrize("case", ["preview", "first", "retune", "refresh", "invalid"])
def test_installation_lifecycle(tmp_path, monkeypatch, spec, case, capsys):
    limit = tmp_path / "etc" / "job-slots" / "limit"
    if case in {"retune", "refresh"}:
        limit.parent.mkdir(parents=True)
        limit.write_text("1\n")
    log = Mock()
    log.installed_runners.return_value = {tmp_path: spec}

    def check_publish(source, target, *permissions):
        if target == limit:
            assert source.name == "limit"
            assert source.read_text() == "2\n"

    log.publish.side_effect = check_publish

    monkeypatch.setattr(installer, "LIMIT", limit)
    for name in (
        "check_root",
        "installed_runners",
        "require_stopped",
        "directory",
        "command",
        "publish",
        "publish_journal",
    ):
        monkeypatch.setattr(installer, name, getattr(log, name))
    if case == "invalid":
        with pytest.raises(installer.InstallError, match="positive integer"):
            installer.install(0, apply=True)
        assert log.mock_calls == []
        return
    installer.install(2, apply=case != "preview", refresh=case == "refresh", retention="limits")
    assert log.check_root.call_args_list == [call(limit.parent.parent), call(limit.parent)]
    action = "Update the host job limit" if case == "retune" else "Install host-wide job admission"
    assert capsys.readouterr().out == f"{action} with 2 concurrent jobs.\n"
    if case not in {"first", "refresh"}:
        log.installed_runners.assert_not_called()
        log.command.assert_not_called()
        assert log.publish.call_count == int(case == "retune")
        assert log.publish_journal.call_count == int(case == "retune")
        return
    log.installed_runners.assert_called_once_with()
    assert log.require_stopped.call_args_list == [call({tmp_path: spec})] * 2
    log.directory.assert_called_once_with(limit.parent)
    assert log.publish.call_count == 5
    assert log.publish.call_args_list[0] == call(
        Path(job_slots.__file__).resolve(), limit.parent / "job_slots.py"
    )
    assert [entry.args[1] for entry in log.publish.call_args_list[1:3]] == [
        installer.SYSTEMD / installer.SOCKET,
        installer.SYSTEMD / installer.SERVICE,
    ]
    assert log.publish.call_args_list[3] == call(
        Path(runtime.__file__).resolve(), tmp_path / "runtime.py", "0640", spec.group
    )
    assert log.publish_journal.call_args_list[0].args[:2] == ("engsys-job-slots", "limits")
    assert log.command.call_args_list == [
        call("systemctl", "daemon-reload", sudo=True),
        call("systemctl", "enable", installer.SOCKET, sudo=True),
        call("systemctl", "restart", installer.SOCKET, sudo=True),
    ]
    assert [entry[0] for entry in log.mock_calls][-6:] == [
        "require_stopped",
        "command",
        "command",
        "command",
        "publish",
        "publish_journal",
    ]


@pytest.mark.parametrize(
    ("value", "refresh"),
    [(None, False), ("2", True), ("0", False), ("02", False), ("-1", False), ("bad", False)],
)
def test_cli_reads_private_configuration(monkeypatch, tmp_path, capsys, value, refresh):
    env = tmp_path / ".env"
    env.write_text("" if value is None else f"ENGSYS_RUNNER_SLOTS={value}\n")
    env.chmod(0o600)
    oper = Mock()
    monkeypatch.setattr(installer, "guard_operator", oper.guard_operator)
    monkeypatch.setattr(installer, "require_ubuntu", oper.require_ubuntu)
    monkeypatch.setattr(installer, "install", oper.install)
    args = ["--env-file", str(env), "--apply"]
    if refresh:
        args.append("--refresh")
    if value not in (None, "2"):
        assert installer.main(args) == 1
        oper.install.assert_not_called()
        assert "Expected a positive integer" in capsys.readouterr().err
    else:
        assert installer.main(args) == 0
        assert oper.mock_calls == [
            call.guard_operator(),
            call.require_ubuntu("24.04", "26.04"),
            call.install(
                1 if value is None else 2,
                apply=True,
                refresh=refresh,
                retention=installer.journal_retention({}),
            ),
        ]


@pytest.mark.parametrize(
    "error",
    [OSError("permission"), KeyError("group"), subprocess.CalledProcessError(1, "systemctl")],
)
def test_cli_reports_installation_errors(monkeypatch, tmp_path, capsys, error):
    monkeypatch.setattr(installer, "guard_operator", Mock(side_effect=error))
    assert installer.main(["--env-file", str(tmp_path / ".env")]) == 1
    assert capsys.readouterr().err == f"Host job slots installer stopped: {error}\n"


def test_pending_compares_installed_admission_with_this_release(tmp_path, monkeypatch):
    limit = tmp_path / "job-slots" / "limit"
    units = tmp_path / "units"
    monkeypatch.setattr(installer, "LIMIT", limit)
    monkeypatch.setattr(installer, "SYSTEMD", units)
    assert installer.pending() is False
    limit.parent.mkdir()
    units.mkdir()
    limit.write_text("2\n")
    assert installer.pending() is True
    program = limit.parent / "job_slots.py"
    program.write_text(Path(job_slots.__file__).resolve().read_text())
    for name, text in installer.unit_files(program).items():
        (units / name).write_text(text)
    assert installer.pending() is False
    (units / installer.SOCKET).write_text("old")
    assert installer.pending() is True
    (units / installer.SOCKET).write_text(installer.unit_files(program)[installer.SOCKET])
    program.write_text("old")
    assert installer.pending() is True
    assert installer.text(tmp_path / "missing") == ""
