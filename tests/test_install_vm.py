import grp
import pwd
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import install_vm as installer
from install import vm_network

SOURCE = Path(installer.__file__).resolve().parent
VALUES = {
    "ENGSYS_VM_ENABLED": "true",
    "ENGSYS_VM_ORGANIZATION": "example-org",
    "ENGSYS_VM_REPOSITORIES": "app,tool",
    "ENGSYS_VM_LABEL": "engsys-vm",
    "ENGSYS_VM_RUNNER_GROUP": "engsys-vm-runners",
    "ENGSYS_VM_IMAGE": "/srv/engsys/vm/base.qcow2",
    "ENGSYS_VM_IMAGE_SHA256": "a" * 64,
    "ENGSYS_GITHUB_APP_ID": "12345",
    "ENGSYS_GITHUB_APP_KEY_FILE": "/etc/engsys/vm/app.pem",
    "ENGSYS_VM_HOST_ID": "host-a",
    "ENGSYS_VM_UID_BASE": "50000",
    "ENGSYS_VM_GROUP": "engsys-vm",
    "ENGSYS_VM_SUBNET": "10.231.0.0/24",
    "ENGSYS_VM_DNS_RESOLVERS": "192.0.2.53",
    "ENGSYS_PRIVATE_NETWORKS": "10.20.0.0/16",
    "ENGSYS_PRESSURE_SAMPLE_SEC": "5",
    "ENGSYS_METRICS_TEXTFILE_DIR": "/var/lib/node_exporter/textfile",
    "ENGSYS_RUNNER_USER": "ci-runner",
    "ENGSYS_PRESSURE_VM_FLOOR": "0",
}


def test_vm_settings_keep_only_vm_keys_sorted_and_valid():
    content = installer.vm_settings(VALUES)
    keys = [line.split("=")[0] for line in content.splitlines()]
    assert keys == sorted(keys)
    assert "ENGSYS_RUNNER_USER" not in keys and "ENGSYS_METRICS_TEXTFILE_DIR" not in keys
    assert "ENGSYS_PRESSURE_VM_FLOOR" not in keys
    for key in (
        "ENGSYS_GITHUB_APP_ID",
        "ENGSYS_GITHUB_APP_KEY_FILE",
        "ENGSYS_PRESSURE_SAMPLE_SEC",
        "ENGSYS_PRIVATE_NETWORKS",
        "ENGSYS_VM_UID_BASE",
    ):
        assert key in keys
    assert "ENGSYS_VM_SUBNET=10.231.0.0/24\n" in content


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_MAX": "0"}, "ENGSYS_VM_MAX"),
        ({"ENGSYS_VM_SUBNET": "bad"}, "valid VM subnet"),
        ({"ENGSYS_VM_UID_BASE": None}, "Set ENGSYS_VM_UID_BASE"),
        ({"ENGSYS_VM_GROUP": None}, "Set ENGSYS_VM_GROUP"),
    ],
)
def test_vm_settings_reject_invalid_values(change, message):
    values = {k: v for k, v in (VALUES | change).items() if v is not None}
    with pytest.raises(installer.InstallError, match=message):
        installer.vm_settings(values)


def test_enabled_reads_a_strict_flag():
    assert installer.enabled(VALUES) is True
    assert installer.enabled({}) is False
    assert installer.enabled({"ENGSYS_VM_ENABLED": "false"}) is False
    with pytest.raises(installer.InstallError, match="true or false"):
        installer.enabled({"ENGSYS_VM_ENABLED": "yes"})


def test_zipapp_bundles_the_modules_and_runs_under_isolated_mode(tmp_path):
    data = installer.zipapp(SOURCE)
    assert installer.zipapp(SOURCE) == data
    path = tmp_path / "engsys-vm.pyz"
    path.write_bytes(data)
    with zipfile.ZipFile(path) as archive:
        assert sorted(archive.namelist()) == [
            "__main__.py",
            "install/__init__.py",
            "install/vm_controller.py",
            "install/vm_launcher.py",
            "install/vm_network.py",
        ]
        assert archive.read("install/vm_network.py") == (SOURCE / "vm_network.py").read_bytes()
        assert {item.external_attr >> 16 for item in archive.infolist()} == {0o644}
    usage = subprocess.run([sys.executable, "-I", str(path)], capture_output=True, text=True)
    assert usage.returncode == 2 and "Usage: engsys-vm.pyz" in usage.stderr
    settings = tmp_path / "settings.env"
    settings.write_text("ENGSYS_VM_SUBNET=bad\n")
    network = subprocess.run(
        [sys.executable, "-I", str(path), "network", "check", "--settings", str(settings)],
        capture_output=True,
        text=True,
    )
    assert network.returncode == 1 and "VM network check failed" in network.stderr
    controller = subprocess.run(
        [sys.executable, "-I", str(path), "controller", "--settings", str(settings), "out"],
        capture_output=True,
        text=True,
    )
    assert controller.returncode == 2 and "ENGSYS_VM_ENABLED=true" in controller.stderr


def test_udev_rule_and_units():
    assert installer.udev_rule("engsys-vm") == 'KERNEL=="kvm", GROUP="engsys-vm", MODE="0660"\n'
    network = installer.network_unit()
    pyz = "/usr/local/lib/engsys/vm/engsys-vm.pyz"
    for line in (
        "Type=oneshot",
        "RemainAfterExit=yes",
        f"ExecStart=/usr/bin/python3 -I {pyz} network load",
        f"ExecReload=/usr/bin/python3 -I {pyz} network load",
        f"ExecStop=/usr/bin/python3 -I {pyz} network unload",
        "After=network-online.target nftables.service docker.service",
        "WantedBy=multi-user.target",
    ):
        assert f"\n{line}\n" in network
    controller = installer.controller_unit(Path("/var/lib/node_exporter/textfile"))
    for line in (
        "Requires=engsys-vm-network.service",
        "After=engsys-vm-network.service engsys-pressure.service",
        f"ExecStart=/usr/bin/python3 -I {pyz} controller "
        "/var/lib/node_exporter/textfile/engsys-vm.prom",
        "ExecReload=/bin/kill -HUP $MAINPID",
        "Restart=always",
        "TimeoutStopSec=300",
        "StateDirectory=engsys-vm",
        "StateDirectoryMode=0700",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "ProtectHome=yes",
    ):
        assert f"\n{line}\n" in controller
    assert "PrivateTmp" not in controller


def test_check_include_requires_the_vm_rules_in_the_host_firewall():
    installer.check_include(f'flush ruleset\n  {vm_network.HOST_INCLUDE}\ninclude "x"\n')
    with pytest.raises(installer.InstallError, match="Add this top-level line"):
        installer.check_include('flush ruleset\ninclude "/etc/engsys/runners/*/egress.nft"\n')


def test_check_tools_refuses_a_host_without_kvm_or_qemu(tmp_path, monkeypatch):
    with pytest.raises(installer.InstallError, match="/dev/kvm is missing"):
        installer.check_tools((tmp_path / "kvm",))
    (tmp_path / "kvm").write_text("")
    qemu, image = tmp_path / "qemu", tmp_path / "qemu-img"
    monkeypatch.setattr(installer.vm_launcher, "QEMU", str(qemu))
    monkeypatch.setattr(installer.vm_launcher, "QEMU_IMG", str(image))
    with pytest.raises(installer.InstallError, match="qemu is missing"):
        installer.check_tools((tmp_path / "kvm",))
    qemu.write_text("")
    with pytest.raises(installer.InstallError, match="qemu-img is missing"):
        installer.check_tools((tmp_path / "kvm",))
    image.write_text("")
    installer.check_tools((tmp_path / "kvm",))


def test_check_kvm_owner_refuses_a_device_held_by_another_group(monkeypatch):
    names = {36: "kvm", 990: "engsys-vm", 108: "libvirt"}

    def lookup(gid):
        if gid in names:
            return grp.struct_group((names[gid], "x", gid, []))
        raise KeyError(gid)

    monkeypatch.setattr(installer.grp, "getgrgid", lookup)
    installer.check_kvm_owner("engsys-vm", device(0o660, 36))
    installer.check_kvm_owner("engsys-vm", device(0o660, 990))
    with pytest.raises(installer.InstallError, match="belongs to libvirt"):
        installer.check_kvm_owner("engsys-vm", device(0o660, 108))
    with pytest.raises(installer.InstallError, match="belongs to an unknown group"):
        installer.check_kvm_owner("engsys-vm", device(0o660, 7))


def device(mode, gid):
    return SimpleNamespace(stat=lambda: SimpleNamespace(st_mode=0o20000 | mode, st_gid=gid))


def test_verify_kvm_requires_the_group_rule_to_apply():
    installer.verify_kvm(990, device(0o660, 990))
    for bad in (device(0o660, 36), device(0o666, 990), device(0o600, 990), device(0o640, 990)):
        with pytest.raises(installer.InstallError, match="did not take"):
            installer.verify_kvm(990, bad)


@pytest.fixture
def commands(monkeypatch):
    calls = []
    monkeypatch.setattr(installer, "command", lambda *args, **kw: calls.append(args) or "")
    return calls


def test_ensure_group_reuses_or_creates(monkeypatch, commands):
    monkeypatch.setattr(
        installer.grp, "getgrnam", lambda name: grp.struct_group((name, "x", 990, []))
    )
    assert installer.ensure_group("engsys-vm") == 990
    assert commands == []
    created = []

    def lookup(name):
        if not created:
            raise KeyError(name)
        return grp.struct_group((name, "x", 991, []))

    monkeypatch.setattr(installer.grp, "getgrnam", lookup)
    monkeypatch.setattr(installer, "command", lambda *args, **kw: created.append(args))
    assert installer.ensure_group("engsys-vm") == 991
    assert created == [("groupadd", "--system", "engsys-vm")]


def account(name, uid, gid=990, shell="/usr/sbin/nologin"):
    return pwd.struct_passwd((name, "x", uid, gid, "", "/nonexistent", shell))


def test_ensure_accounts_creates_missing_and_checks_existing(monkeypatch, commands):
    existing = {"engsys-vm-slot0": account("engsys-vm-slot0", 50000)}
    by_uid = {50000: existing["engsys-vm-slot0"]}

    def by_name(name):
        if name in existing:
            return existing[name]
        raise KeyError(name)

    def uid_lookup(uid):
        if uid in by_uid:
            return by_uid[uid]
        raise KeyError(uid)

    monkeypatch.setattr(installer.pwd, "getpwnam", by_name)
    monkeypatch.setattr(installer.pwd, "getpwuid", uid_lookup)
    installer.ensure_accounts(50000, "engsys-vm", 990)
    assert len(commands) == 15
    assert commands[0] == (
        "useradd",
        "--system",
        "--uid",
        "50001",
        "--gid",
        "engsys-vm",
        "--home-dir",
        "/nonexistent",
        "--no-create-home",
        "--shell",
        "/usr/sbin/nologin",
        "engsys-vm-slot1",
    )
    assert commands[-1][-1] == "engsys-vm-slot15"
    by_uid[50003] = account("postgres", 50003)
    with pytest.raises(installer.InstallError, match="UID 50003 belongs to postgres"):
        installer.ensure_accounts(50000, "engsys-vm", 990)
    del by_uid[50003]
    for wrong in (
        account("engsys-vm-slot0", 50009),
        account("engsys-vm-slot0", 50000, gid=1),
        account("engsys-vm-slot0", 50000, shell="/bin/bash"),
    ):
        existing["engsys-vm-slot0"] = wrong
        with pytest.raises(installer.InstallError, match="engsys-vm-slot0 does not match"):
            installer.ensure_accounts(50000, "engsys-vm", 990)


@pytest.fixture
def host(monkeypatch, tmp_path, commands):
    published = {}
    monkeypatch.setattr(
        installer,
        "publish",
        lambda source, target, mode="0644", group="root": published.update(
            {str(target): (source.read_bytes(), mode)}
        ),
    )
    monkeypatch.setattr(installer, "root_text", lambda path: vm_network.HOST_INCLUDE + "\n")
    monkeypatch.setattr(installer, "check_root", lambda path, must_exist=False: None)
    monkeypatch.setattr(
        installer,
        "directory",
        lambda path, owner="root", group="root", mode="0755": commands.append(
            ("install", "-d", "-m", mode, "-o", owner, "-g", group, str(path))
        ),
    )
    monkeypatch.setattr(installer, "check_tools", lambda: None)
    monkeypatch.setattr(installer, "check_kvm_owner", lambda group: None)
    monkeypatch.setattr(installer, "ensure_group", lambda name: 990)
    monkeypatch.setattr(installer, "ensure_accounts", lambda base, group, gid: None)
    monkeypatch.setattr(installer, "verify_kvm", lambda gid: None)
    return SimpleNamespace(published=published, commands=commands)


def test_install_dry_run_validates_and_reports_only(host, capsys):
    installer.install(VALUES, apply=False, source=SOURCE)
    out = capsys.readouterr().out
    assert "engsys-vm-network.service and engsys-vm.service (enabled)" in out
    assert "engsys-vm-slot0..engsys-vm-slot15 from UID 50000" in out
    assert host.commands == [] and host.published == {}
    installer.install(VALUES | {"ENGSYS_VM_ENABLED": "false"}, apply=False, source=SOURCE)
    assert "(installed, not enabled)" in capsys.readouterr().out
    with pytest.raises(installer.InstallError, match="ENGSYS_METRICS_TEXTFILE_DIR"):
        installer.install(
            VALUES | {"ENGSYS_METRICS_TEXTFILE_DIR": "relative"}, apply=False, source=SOURCE
        )


def test_install_publishes_files_and_starts_the_controller(host, capsys, monkeypatch):
    installer.install(VALUES, apply=True, source=SOURCE)
    assert set(host.published) == {
        "/usr/local/lib/engsys/vm/engsys-vm.pyz",
        "/etc/engsys/vm/settings.env",
        "/etc/udev/rules.d/60-engsys-vm-kvm.rules",
        "/etc/systemd/system/engsys-vm-network.service",
        "/etc/systemd/system/engsys-vm.service",
    }
    assert host.published["/etc/engsys/vm/settings.env"] == (
        installer.vm_settings(VALUES).encode(),
        "0600",
    )
    assert host.published["/usr/local/lib/engsys/vm/engsys-vm.pyz"][0] == installer.zipapp(SOURCE)
    assert host.commands == [
        ("install", "-d", "-m", "0700", "-o", "root", "-g", "root", "/etc/engsys/vm"),
        ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", "/usr/local/lib/engsys"),
        ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", "/usr/local/lib/engsys/vm"),
        ("install", "-d", "-m", "0750", "-o", "root", "-g", "engsys-vm", "/srv/engsys/vm"),
        ("udevadm", "control", "--reload"),
        ("udevadm", "trigger", "--sysname-match=kvm", "--settle"),
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "--now", "engsys-vm-network.service"),
        ("systemctl", "reload", "engsys-vm-network.service"),
        ("systemctl", "enable", "engsys-vm.service"),
        ("systemctl", "show", "-p", "ActiveState", "--value", "engsys-vm.service"),
        ("systemctl", "start", "engsys-vm.service"),
    ]


def test_install_reloads_a_running_controller_and_says_how_to_restart(host, capsys, monkeypatch):
    calls = host.commands

    def command(*args, **kw):
        calls.append(args)
        return "active\n" if args[:2] == ("systemctl", "show") else ""

    monkeypatch.setattr(installer, "command", command)
    installer.install(VALUES, apply=True, source=SOURCE)
    assert calls[-1] == ("systemctl", "reload", "engsys-vm.service")
    assert "sudo systemctl restart engsys-vm.service` when no VM job is running" in (
        capsys.readouterr().out
    )


def test_install_disables_the_controller_when_vms_are_off(host, capsys):
    installer.install(VALUES | {"ENGSYS_VM_ENABLED": "false"}, apply=True, source=SOURCE)
    assert host.commands[-1] == (
        "systemctl",
        "disable",
        "--now",
        "engsys-vm.service",
        "engsys-vm-network.service",
    )
    assert ("systemctl", "enable", "--now", "engsys-vm-network.service") not in host.commands
    assert "ends any running VM job" in capsys.readouterr().out


def test_install_requires_the_host_firewall_include(host, monkeypatch):
    monkeypatch.setattr(installer, "root_text", lambda path: "flush ruleset\n")
    with pytest.raises(installer.InstallError, match="Add this top-level line"):
        installer.install(VALUES, apply=True, source=SOURCE)
    assert host.published == {}


def test_main_reports_failures(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    env.chmod(0o600)
    monkeypatch.setattr(installer, "guard_operator", lambda: None)
    monkeypatch.setattr(installer, "require_ubuntu", lambda *v: None)
    seen = []
    monkeypatch.setattr(
        installer, "install", lambda values, apply, source: seen.append((apply, source))
    )
    assert installer.main(["--env-file", str(env), "--apply"]) == 0, capsys.readouterr().err
    assert seen == [(True, SOURCE)]

    def fail(values, apply, source):
        raise installer.InstallError("Set ENGSYS_VM_GROUP")

    monkeypatch.setattr(installer, "install", fail)
    assert installer.main(["--env-file", str(env)]) == 1
    assert "VM runner installer stopped: Set ENGSYS_VM_GROUP" in capsys.readouterr().err
