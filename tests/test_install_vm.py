import grp
import json
import pwd
import signal
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import install_vm as installer
from install import vm_launcher, vm_network

pytestmark = pytest.mark.usefixtures("bounded_time")


@pytest.fixture
def bounded_time():
    """Fail a test that never ends. A mutant that loops can fill the CI runner's memory."""

    def expired(signum, frame):
        # Not an Exception, so the code's own error handling can't catch it.
        pytest.fail("The test ran for 5 seconds: the code under test is looping.")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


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
    "ENGSYS_FREE_BYTES": "107374182400",
}


def test_vm_settings_keep_only_vm_keys_and_validate_them():
    chosen = installer.vm_settings(VALUES)
    assert "ENGSYS_RUNNER_USER" not in chosen
    assert chosen["ENGSYS_METRICS_TEXTFILE_DIR"] == "/var/lib/node_exporter/textfile"
    assert "ENGSYS_PRESSURE_VM_FLOOR" not in chosen
    for key in (
        "ENGSYS_GITHUB_APP_ID",
        "ENGSYS_GITHUB_APP_KEY_FILE",
        "ENGSYS_PRESSURE_SAMPLE_SEC",
        "ENGSYS_PRIVATE_NETWORKS",
        "ENGSYS_VM_UID_BASE",
        "ENGSYS_FREE_BYTES",
    ):
        assert key in chosen
    text = installer.render(chosen)
    keys = [line.split("=")[0] for line in text.splitlines()]
    assert keys == sorted(keys) and "ENGSYS_VM_SUBNET=10.231.0.0/24\n" in text
    assert installer.parse_env(text + "junk\n") == chosen


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_MAX": "0"}, "ENGSYS_VM_MAX"),
        ({"ENGSYS_VM_SUBNET": "bad"}, "valid VM subnet"),
        ({"ENGSYS_VM_UID_BASE": None}, "ENGSYS_VM_UID_BASE"),
        ({"ENGSYS_VM_GROUP": None}, "ENGSYS_VM_GROUP"),
        ({"ENGSYS_VM_VCPUS": "65"}, "ENGSYS_VM_VCPUS"),
        ({"ENGSYS_VM_UID_BASE": "59990"}, "no room"),
        ({"ENGSYS_GITHUB_APP_KEY_FILE": "/home/ops/app.pem"}, "outside home directories"),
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
    # Each child compiles the zipped modules, which is slow when they hold mutants.
    signal.alarm(60)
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
    assert installer.udev_rule("engsys-vm") == (
        'KERNEL=="kvm", GROUP="engsys-vm", MODE="0660", TAG-="uaccess"\n'
    )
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
        "LogNamespace=engsys-vm",
    ):
        assert f"\n{line}\n" in controller
    assert "\nLogNamespace=engsys-vm\n" in network
    assert "PrivateTmp" not in controller


def test_check_include_requires_the_vm_rules_in_the_host_firewall():
    installer.check_include(f'flush ruleset\n  {vm_network.HOST_INCLUDE}\ninclude "x"\n')
    with pytest.raises(installer.InstallError, match="Add this top-level line"):
        installer.check_include('flush ruleset\ninclude "/etc/engsys/runners/*/egress.nft"\n')
    installer.check_include(f"{vm_network.HOST_INCLUDE}\n")
    with pytest.raises(installer.InstallError, match="after any flush ruleset"):
        installer.check_include(f"{vm_network.HOST_INCLUDE}\nflush ruleset\n")
    installer.check_include(
        f"{vm_network.HOST_INCLUDE}\nflush ruleset\nflush ruleset\n{vm_network.HOST_INCLUDE}\n"
    )
    with pytest.raises(installer.InstallError, match="after any flush ruleset"):
        installer.check_include(f"{vm_network.HOST_INCLUDE}\nflush\t ruleset inet\n")
    installer.check_include(f"flush rulesets_note\n{vm_network.HOST_INCLUDE}\n")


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
    setfacl = tmp_path / "setfacl"
    monkeypatch.setattr(installer, "SETFACL", str(setfacl))
    with pytest.raises(installer.InstallError, match="setfacl is missing: install acl"):
        installer.check_tools((tmp_path / "kvm",))
    setfacl.write_text("")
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
    plain = lambda path: ["security.selinux"]  # noqa: E731
    tags = lambda: ":systemd:"  # noqa: E731
    installer.verify_kvm(990, device(0o660, 990), plain, tags)
    for bad in (device(0o660, 36), device(0o666, 990), device(0o600, 990), device(0o640, 990)):
        with pytest.raises(installer.InstallError, match="did not take"):
            installer.verify_kvm(990, bad, plain, tags)
    # A console user's access list would let someone outside the group open the device.
    with pytest.raises(installer.InstallError, match="still has an access control list"):
        installer.verify_kvm(990, device(0o660, 990), lambda path: [vm_launcher.ACL], tags)
    # logind would grant the access list again on a seat switch.
    with pytest.raises(installer.InstallError, match="gives /dev/kvm the uaccess tag"):
        installer.verify_kvm(990, device(0o660, 990), plain, lambda: ":seat:uaccess:systemd:")


def test_kvm_tags_reads_the_current_udev_tags(monkeypatch):
    seen = []
    output = "DEVNAME=/dev/kvm\nTAGS=:uaccess:systemd:\nCURRENT_TAGS=:systemd:\n"
    monkeypatch.setattr(installer, "command", lambda *a, **kw: seen.append(a) or output)
    assert installer.kvm_tags() == ":systemd:"
    assert seen == [("udevadm", "info", "--query=property", "--name=/dev/kvm")]
    monkeypatch.setattr(installer, "command", lambda *a, **kw: "DEVNAME=/dev/kvm\n")
    assert installer.kvm_tags() == ""


def test_check_direct_io_probes_in_its_own_directory(monkeypatch, tmp_path):
    calls = []

    def command(*args, **kw):
        calls.append((args, kw))
        replies = {"mktemp": f"{tmp_path}/engsys-io.abc123\n", "stat": "ext2/ext3\n"}
        return replies.get(args[0], "")

    monkeypatch.setattr(installer, "command", command)
    installer.check_direct_io(tmp_path)
    scratch = f"{tmp_path}/engsys-io.abc123"
    assert calls == [
        (("stat", "-f", "-c", "%T", "--", str(tmp_path)), {"capture": True}),
        (
            ("mktemp", "-d", f"--tmpdir={tmp_path}", "engsys-io.XXXXXX"),
            {"sudo": True, "capture": True},
        ),
        (
            (
                "dd",
                "if=/dev/zero",
                f"of={scratch}/probe",
                "bs=4096",
                "count=1",
                "oflag=direct",
                "status=none",
            ),
            {"sudo": True, "quiet": True},
        ),
        (("rm", "-rf", "--", scratch), {"sudo": True}),
    ]


def test_check_direct_io_refuses_a_file_system_without_it(monkeypatch, tmp_path):
    calls = []

    def command(*args, **kw):
        calls.append(args[0])
        if args[0] == "dd":
            raise subprocess.CalledProcessError(1, args)
        return "/x/engsys-io.1\n"

    monkeypatch.setattr(installer, "command", command)
    with pytest.raises(installer.InstallError, match="does not support direct I/O"):
        installer.check_direct_io(tmp_path)
    assert calls == ["stat", "mktemp", "dd", "rm"]


@pytest.mark.parametrize("kind", ["tmpfs", "ramfs"])
def test_check_direct_io_refuses_memory_file_systems(monkeypatch, tmp_path, kind):
    calls = []
    monkeypatch.setattr(installer, "command", lambda *a, **kw: calls.append(a[0]) or kind + "\n")
    with pytest.raises(installer.InstallError, match=f"is on {kind}"):
        installer.check_direct_io(tmp_path)
    assert calls == ["stat"]


@pytest.fixture
def commands(monkeypatch):
    calls = []
    monkeypatch.setattr(installer, "command", lambda *args, **kw: calls.append(args) or "")
    return calls


def account(name, uid, gid=990, shell="/usr/sbin/nologin"):
    return pwd.struct_passwd((name, "x", uid, gid, "", "/nonexistent", shell))


@pytest.fixture
def accounts(monkeypatch):
    state = SimpleNamespace(
        group=grp.struct_group(("engsys-vm", "x", 990, [])),
        users={"engsys-vm-slot0": account("engsys-vm-slot0", 50000)},
        others=[],
        extra=[],
    )

    def getgrnam(name):
        if state.group is None:
            raise KeyError(name)
        return state.group

    def getpwnam(name):
        if name in state.users:
            return state.users[name]
        raise KeyError(name)

    def getpwuid(uid):
        for entry in [*state.users.values(), *state.others]:
            if entry.pw_uid == uid:
                return entry
        raise KeyError(uid)

    monkeypatch.setattr(installer.grp, "getgrnam", getgrnam)
    monkeypatch.setattr(installer.pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(installer.pwd, "getpwuid", getpwuid)
    monkeypatch.setattr(installer.pwd, "getpwall", lambda: [*state.users.values(), *state.others])
    monkeypatch.setattr(installer.os, "getgrouplist", lambda name, gid: [gid, *state.extra])
    state.groups = []
    monkeypatch.setattr(
        installer.grp, "getgrall", lambda: [g for g in [state.group, *state.groups] if g]
    )
    return state


def test_check_identities_accepts_only_a_group_the_installer_made(accounts):
    accounts.users = {}
    with pytest.raises(installer.InstallError, match="already exists. Name a new group"):
        installer.check_identities(50000, "engsys-vm")
    accounts.users = {"engsys-vm-slot0": account("engsys-vm-slot0", 50000)}
    accounts.others = [account("ops", 1000, gid=990)]
    with pytest.raises(installer.InstallError, match="ops"):
        installer.check_identities(50000, "engsys-vm")
    accounts.others = []
    accounts.groups = [grp.struct_group(("shadow", "x", 990, []))]
    with pytest.raises(installer.InstallError, match="GID of engsys-vm is shared with shadow"):
        installer.check_identities(50000, "engsys-vm")


def test_check_identities_returns_missing_slots_and_rejects_mismatches(accounts):
    assert installer.check_identities(50000, "engsys-vm") == list(range(1, 16))
    accounts.group = grp.struct_group(("engsys-vm", "x", 990, ["ops"]))
    with pytest.raises(installer.InstallError, match="Only VM slot accounts may belong.*ops"):
        installer.check_identities(50000, "engsys-vm")
    accounts.group = grp.struct_group(("engsys-vm", "x", 990, []))
    accounts.others = [account("backup", 1200, gid=990)]
    with pytest.raises(installer.InstallError, match="backup"):
        installer.check_identities(50000, "engsys-vm")
    accounts.others = [account("postgres", 50003, gid=5)]
    with pytest.raises(installer.InstallError, match="UID 50003 belongs to postgres"):
        installer.check_identities(50000, "engsys-vm")
    accounts.others = []
    accounts.extra = [27]
    with pytest.raises(installer.InstallError, match="slot0 does not match.*fixed once"):
        installer.check_identities(50000, "engsys-vm")
    accounts.extra = []
    accounts.users["engsys-vm-slot1"] = account("engsys-vm-slot1", 50001)
    for wrong in (
        account("engsys-vm-slot0", 50009),
        account("engsys-vm-slot0", 50000, gid=1),
        account("engsys-vm-slot0", 50000, shell="/bin/bash"),
    ):
        accounts.users["engsys-vm-slot0"] = wrong
        with pytest.raises(installer.InstallError, match="engsys-vm-slot0 does not match"):
            installer.check_identities(50000, "engsys-vm")


def test_check_identities_rejects_an_account_when_the_group_is_missing(accounts):
    accounts.group = None
    with pytest.raises(installer.InstallError, match="slot0 does not match"):
        installer.check_identities(50000, "engsys-vm")
    accounts.users = {}
    assert installer.check_identities(50000, "engsys-vm") == list(range(16))


def test_create_identities_adds_the_group_and_missing_accounts(accounts, monkeypatch):
    calls = []
    monkeypatch.setattr(installer, "command", lambda *args, **kw: calls.append((args, kw)))
    assert installer.create_identities(50000, "engsys-vm", []) == 990
    assert calls == []
    accounts.group = None

    def command(*args, **kw):
        calls.append((args, kw))
        if args[0] == "groupadd":
            accounts.group = grp.struct_group(("engsys-vm", "x", 991, []))

    monkeypatch.setattr(installer, "command", command)
    assert installer.create_identities(50000, "engsys-vm", [1, 15]) == 991
    assert calls == [
        (("groupadd", "--system", "engsys-vm"), {"sudo": True}),
        (
            (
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
            ),
            {"sudo": True},
        ),
        ((*calls[2][0][:-1], "engsys-vm-slot15"), {"sudo": True}),
    ]
    assert calls[2][0][3] == "50015"


def test_disable_stops_both_units_and_unloads_the_network(monkeypatch, commands, tmp_path):
    monkeypatch.setattr(installer, "PROGRAM", tmp_path / "engsys-vm.pyz")
    monkeypatch.setattr(installer, "SYSTEMD", tmp_path)
    active = []
    monkeypatch.setattr(installer, "controller_active", lambda: bool(active))
    installer.disable()
    # A host without the units checks that no VM runs and removes any stale boot links.
    wants = tmp_path / "multi-user.target.wants"
    assert commands == [
        ("rm", "-f", "--", str(wants / "engsys-vm.service")),
        commands[1],
        ("rm", "-f", "--", str(wants / "engsys-vm-network.service")),
    ]
    assert commands[1][1] == "list-units"
    commands.clear()
    # A controller still running without its unit file is stopped anyway.
    active.append(True)
    installer.disable()
    assert commands[0] == ("systemctl", "stop", "engsys-vm.service")
    commands.clear()
    (tmp_path / "engsys-vm.service").write_text("")
    (tmp_path / "engsys-vm-network.service").write_text("")
    installer.disable()
    assert commands == [
        ("systemctl", "disable", "--now", "engsys-vm.service"),
        (
            "systemctl",
            "list-units",
            "--plain",
            "--no-legend",
            "--state=active,activating,deactivating,reloading",
            "engsys-vm-slot*.service",
        ),
        ("systemctl", "disable", "--now", "engsys-vm-network.service"),
    ]
    (tmp_path / "engsys-vm.pyz").write_bytes(b"")
    installer.disable()
    assert commands[-1] == ("python3", "-I", str(tmp_path / "engsys-vm.pyz"), "network", "unload")


def test_installed_settings_and_controller_state(monkeypatch):
    monkeypatch.setattr(installer, "command", lambda *a, **kw: "ENGSYS_VM_SUBNET=10.1.0.0/24\n")
    assert installer.installed_settings() == {"ENGSYS_VM_SUBNET": "10.1.0.0/24"}

    def missing(*args, **kw):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(installer, "command", missing)
    assert installer.installed_settings() == {}
    for state, active in (
        ("active", True),
        ("reloading", True),
        ("activating", True),
        ("inactive", False),
        ("failed", False),
    ):
        monkeypatch.setattr(installer, "command", lambda *a, state=state, **kw: state + "\n")
        assert installer.controller_active() is active


@pytest.fixture
def host(monkeypatch, tmp_path, commands):
    published = {}
    state = SimpleNamespace(
        active=False, previous={}, missing=[3], published=published, commands=commands
    )
    monkeypatch.setattr(
        installer,
        "publish",
        lambda source, target, mode="0644", group="root": (
            commands.append(("publish", str(target))),
            published.update({str(target): (source.read_bytes(), mode)}),
        ),
    )
    monkeypatch.setattr(installer, "root_text", lambda path: vm_network.HOST_INCLUDE + "\n")
    monkeypatch.setattr(
        installer,
        "directory",
        lambda path, owner="root", group="root", mode="0755": commands.append(
            ("install", "-d", "-m", mode, "-o", owner, "-g", group, str(path))
        ),
    )
    monkeypatch.setattr(installer, "check_tools", lambda: None)
    monkeypatch.setattr(
        installer, "check_direct_io", lambda place: commands.append(("direct io", str(place)))
    )
    monkeypatch.setattr(installer, "check_root", lambda path, must_exist=False: None)
    monkeypatch.setattr(
        installer,
        "publish_journal",
        lambda namespace, retention, stage: commands.append(("journal", namespace, retention)),
    )
    monkeypatch.setattr(installer, "check_kvm_owner", lambda group: None)
    monkeypatch.setattr(installer, "check_identities", lambda base, group: state.missing)
    monkeypatch.setattr(
        installer,
        "create_identities",
        lambda base, group, missing: commands.append(("identities", tuple(missing))) or 990,
    )
    monkeypatch.setattr(installer, "verify_kvm", lambda gid: None)
    monkeypatch.setattr(installer, "controller_active", lambda: state.active)
    monkeypatch.setattr(installer, "installed_settings", lambda: state.previous)
    monkeypatch.setattr(installer, "disable", lambda: commands.append(("disable",)))
    monkeypatch.setattr(installer, "check_key", lambda path: commands.append(("key", path)))
    monkeypatch.setattr(installer, "check_host", lambda chosen: None)
    monkeypatch.setattr(installer, "installed_rules", lambda: state.rules)
    # By default the installed program and units match this release.
    state.code = installer.hashlib.sha256(installer.zipapp(SOURCE)).hexdigest()
    monkeypatch.setattr(installer, "installed_digest", lambda path: state.code)
    state.units = None
    monkeypatch.setattr(
        installer,
        "installed_text",
        lambda path: (
            state.units
            if state.units is not None
            else {
                installer.SYSTEMD / installer.NETWORK_UNIT: installer.network_unit(),
                installer.SYSTEMD / installer.CONTROLLER_UNIT: installer.controller_unit(
                    Path(state.values["ENGSYS_METRICS_TEXTFILE_DIR"])
                ),
            }.get(path, "")
        ),
    )
    monkeypatch.setattr(
        installer, "require_slots_stopped", lambda: commands.append(("slots stopped",))
    )
    image = tmp_path / "vm" / "base.qcow2"
    state.values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    state.rules = vm_network.rules(vm_network.parse(VALUES))
    state.image = image
    return state


@pytest.mark.parametrize(
    ("code", "units", "named"),
    [
        ("old", None, "the VM program"),
        (None, "old", "engsys-vm-network.service, engsys-vm.service"),
    ],
)
def test_install_requires_restart_for_new_code_or_units_on_a_running_pool(host, code, units, named):
    host.active = True
    host.previous = installer.vm_settings(host.values)
    if code:
        host.code = code
    host.units = units
    with pytest.raises(installer.InstallError, match=f"Changing {named} needs a restart"):
        installer.install(host.values, apply=True, source=SOURCE)
    assert host.published == {}


def test_install_dry_run_validates_and_reports_only(host, capsys):
    installer.install(host.values, apply=False, source=SOURCE)
    out = capsys.readouterr().out
    assert "engsys-vm-network.service and engsys-vm.service" in out
    assert "engsys-vm-slot0..engsys-vm-slot15 from UID 50000" in out
    assert host.commands == [] and host.published == {}
    installer.install(host.values | {"ENGSYS_VM_ENABLED": "false"}, apply=False, source=SOURCE)
    assert "ENGSYS_VM_ENABLED=false: stop and disable" in capsys.readouterr().out
    assert host.commands == []
    with pytest.raises(installer.InstallError, match="ENGSYS_METRICS_TEXTFILE_DIR"):
        installer.install(
            host.values | {"ENGSYS_METRICS_TEXTFILE_DIR": "relative"}, apply=False, source=SOURCE
        )


def test_install_publishes_files_and_starts_the_controller(host):
    installer.install(host.values, apply=True, source=SOURCE)
    assert set(host.published) == {
        "/usr/local/lib/engsys/vm/engsys-vm.pyz",
        "/etc/engsys/vm/settings.env",
        "/etc/udev/rules.d/71-engsys-vm-kvm.rules",
        "/etc/systemd/system/engsys-vm-network.service",
        "/etc/systemd/system/engsys-vm.service",
    }
    assert host.published["/etc/engsys/vm/settings.env"] == (
        installer.render(installer.vm_settings(host.values)).encode(),
        "0600",
    )
    assert host.published["/usr/local/lib/engsys/vm/engsys-vm.pyz"][0] == installer.zipapp(SOURCE)
    calls = [call for call in host.commands if call[0] != "publish"]
    assert calls == [
        ("key", "/etc/engsys/vm/app.pem"),
        ("identities", (3,)),
        ("install", "-d", "-m", "0700", "-o", "root", "-g", "root", "/etc/engsys/vm"),
        ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", "/usr/local/lib/engsys"),
        ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", "/usr/local/lib/engsys/vm"),
        ("install", "-d", "-m", "0750", "-o", "root", "-g", "engsys-vm", str(host.image.parent)),
        ("direct io", str(host.image.parent)),
        ("slots stopped",),
        ("rm", "-f", "--", "/etc/udev/rules.d/60-engsys-vm-kvm.rules"),
        (
            "journal",
            "engsys-vm",
            "[Journal]\nSystemMaxUse=62914560\nRuntimeMaxUse=62914560\nMaxRetentionSec=7day\nMaxFileSec=1day\n",
        ),
        ("udevadm", "control", "--reload"),
        ("udevadm", "trigger", "--sysname-match=kvm", "--settle"),
        ("/usr/bin/setfacl", "--remove-all", "--", "/dev/kvm"),
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "--now", "engsys-vm-network.service"),
        ("systemctl", "reload", "engsys-vm-network.service"),
        ("systemctl", "enable", "engsys-vm.service"),
        ("rm", "-f", "--", "/run/engsys-vm-drain"),
        ("systemctl", "start", "engsys-vm.service"),
    ]


def test_install_leaves_an_existing_image_directory_alone(host):
    host.image.parent.mkdir()
    installer.install(host.values, apply=True, source=SOURCE)
    assert not [
        call for call in host.commands if str(host.image.parent) in call and call[0] != "direct io"
    ]


def test_install_reloads_a_running_controller_when_nothing_needs_a_restart(host, capsys):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {"ENGSYS_VM_MAX": "1"}
    installer.install(host.values, apply=True, source=SOURCE)
    assert host.commands[-1] == ("systemctl", "reload", "engsys-vm.service")
    assert ("systemctl", "stop", "engsys-vm.service") not in host.commands
    assert "Settings reloaded. Running VMs keep going." in capsys.readouterr().out


def test_install_reloads_for_a_new_image_in_the_same_folder(host):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {
        "ENGSYS_VM_IMAGE": str(host.image.with_name("previous.qcow2")),
        "ENGSYS_VM_IMAGE_SHA256": "b" * 64,
    }
    installer.install(host.values, apply=True, source=SOURCE)
    assert host.commands[-1] == ("systemctl", "reload", "engsys-vm.service")
    assert ("systemctl", "stop", "engsys-vm.service") not in host.commands


def test_install_requires_restart_for_a_new_image_folder(host):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {
        "ENGSYS_VM_IMAGE": "/srv/engsys/other/base.qcow2",
    }
    with pytest.raises(installer.InstallError, match="Changing the VM image's folder needs"):
        installer.install(host.values, apply=True, source=SOURCE)
    assert host.published == {}


def test_install_refuses_restart_only_changes_while_vms_may_run(host):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {
        "ENGSYS_VM_DNS_RESOLVERS": "192.0.2.54",
    }
    with pytest.raises(
        installer.InstallError,
        match="Changing ENGSYS_VM_DNS_RESOLVERS needs a restart",
    ):
        installer.install(host.values, apply=True, source=SOURCE)
    assert host.published == {}
    assert ("identities", (3,)) not in host.commands


def test_install_restart_drains_then_stops_the_controller_before_publishing(host, monkeypatch):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {"ENGSYS_VM_SUBNET": "10.9.0.0/24"}
    host.previous["ENGSYS_VM_MAX_LIFETIME_MIN"] = "600"
    host.previous["ENGSYS_VM_POLL_SEC"] = "60"
    monkeypatch.setattr(installer, "slot_lifetimes", lambda: [700 * 60])
    monkeypatch.setattr(
        installer, "drain", lambda limit, ack: host.commands.append(("drain", limit, ack))
    )
    installer.install(host.values, apply=True, source=SOURCE, restart=True)
    stop = host.commands.index(("systemctl", "stop", "engsys-vm.service"))
    # A running VM keeps the lifetime it started with, so allow the longest and a margin, and
    # give a slow-polling controller three passes to confirm.
    assert host.commands[stop - 1] == ("drain", 700 * 60 + 150, 180)
    # The new controller starts with the pool open.
    assert host.commands[stop + 1] == ("rm", "-f", "--", "/run/engsys-vm-drain")
    assert host.commands[stop + 2] == ("slots stopped",)
    first = next(i for i, call in enumerate(host.commands) if call[0] == "publish")
    assert stop < first
    assert host.commands[-1] == ("systemctl", "start", "engsys-vm.service")


def test_install_restart_now_skips_the_drain(host, monkeypatch):
    host.active = True
    monkeypatch.setattr(installer, "drain", lambda *args: host.commands.append(("drain",)))
    installer.install(host.values, apply=True, source=SOURCE, restart=True, now=True)
    assert ("drain",) not in host.commands
    assert ("systemctl", "stop", "engsys-vm.service") in host.commands


BUSY = "engsys-vm-slot0.service loaded active running x\n"
TOKEN = "t0ken"
REQUEST = ("tee", "--", "/run/engsys-vm-drain")
END_DRAIN = ("rm", "-f", "--", "/run/engsys-vm-drain")


@pytest.fixture
def ack(monkeypatch, tmp_path):
    path = tmp_path / "drain.ack"
    monkeypatch.setattr(installer.vm_controller, "DRAIN_ACK", path)
    return path


def test_drain_waits_for_confirmation_then_for_running_vms(monkeypatch, capsys, ack):
    calls = []
    listings = [BUSY, ""]

    def command(*args, **kw):
        calls.append((args, kw.get("stdin")))
        return listings.pop(0) if args[1] == "list-units" else ""

    monkeypatch.setattr(installer, "command", command)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        # A confirmation of an earlier request does not count.
        ack.write_text(TOKEN if len(sleeps) > 1 else "old")

    installer.drain(100, 60, sleep=sleep, clock=lambda: 0, token=TOKEN)
    assert calls[0] == (REQUEST, TOKEN)
    assert (END_DRAIN, None) not in calls
    # Two waits for the confirmation, one for the running VM.
    assert sleeps == [installer.DRAIN_POLL_SEC] * 3
    assert "Draining: waiting for 1 VM job(s) to finish." in capsys.readouterr().out


def test_drain_makes_a_fresh_token(monkeypatch, ack):
    tokens = []

    def command(*args, **kw):
        if args[0] == "tee":
            tokens.append(kw["stdin"])
            ack.write_text(kw["stdin"])
        return ""

    monkeypatch.setattr(installer, "command", command)
    installer.drain(100, 60, sleep=lambda s: None, clock=lambda: 0)
    installer.drain(100, 60, sleep=lambda s: None, clock=lambda: 0)
    assert len(tokens) == 2 and tokens[0] != tokens[1] and len(tokens[0]) == 32


def test_drain_refuses_a_controller_that_cannot_drain(monkeypatch, ack):
    calls = []
    monkeypatch.setattr(installer, "command", lambda *a, **kw: calls.append(a) or "")
    times = iter([0, 0, 0, 30, 60])
    with pytest.raises(installer.InstallError, match="may predate draining") as caught:
        installer.drain(1000, 60, sleep=lambda s: None, clock=lambda: next(times), token=TOKEN)
    assert "--restart --now" in str(caught.value)
    assert calls == [REQUEST, END_DRAIN]


def test_drain_refuses_when_the_drain_ended_early(monkeypatch, ack):
    ack.write_text(TOKEN)
    calls = []

    def command(*args, **kw):
        calls.append(args)
        if args[1] == "list-units":
            ack.unlink()
        return ""

    monkeypatch.setattr(installer, "command", command)
    with pytest.raises(installer.InstallError, match="The drain ended before the restart"):
        installer.drain(100, 60, sleep=lambda s: None, clock=lambda: 0, token=TOKEN)
    assert calls[-1] == END_DRAIN


def test_drain_resumes_the_pool_when_listing_fails(monkeypatch, ack):
    ack.write_text(TOKEN)
    calls = []

    def command(*args, **kw):
        calls.append(args)
        if args[1] == "list-units":
            raise subprocess.CalledProcessError(1, args)
        return ""

    monkeypatch.setattr(installer, "command", command)
    with pytest.raises(installer.InstallError, match="The pool takes jobs again"):
        installer.drain(100, 60, sleep=lambda s: None, clock=lambda: 0, token=TOKEN)
    assert calls[-1] == END_DRAIN


def test_drain_reports_when_it_cannot_resume_the_pool(monkeypatch, ack):
    def command(*args, **kw):
        if args[0] in ("tee", "rm"):
            raise subprocess.CalledProcessError(1, args)
        return ""

    monkeypatch.setattr(installer, "command", command)
    with pytest.raises(installer.InstallError, match="run sudo rm -f /run/engsys-vm-drain"):
        installer.drain(100, 60, sleep=lambda s: None, clock=lambda: 0)


@pytest.mark.parametrize("stop", ["timeout", "interrupt"])
def test_drain_resumes_the_pool_when_it_cannot_finish(monkeypatch, stop, ack):
    ack.write_text(TOKEN)
    calls = []
    monkeypatch.setattr(
        installer,
        "command",
        lambda *args, **kw: calls.append(args) or (BUSY if args[1] == "list-units" else ""),
    )
    times = iter([0, 0, 0, 50, 101])

    def sleep(seconds):
        if stop == "interrupt":
            raise KeyboardInterrupt

    message = "after the drain limit" if stop == "timeout" else "Interrupted"
    with pytest.raises(installer.InstallError, match=message) as caught:
        installer.drain(100, 60, sleep=sleep, clock=lambda: next(times), token=TOKEN)
    assert "The pool takes jobs again; nothing was changed." in str(caught.value)
    assert calls[-1] == END_DRAIN


def test_slot_lifetimes_reads_the_controller_state(monkeypatch):
    state = json.dumps({"slots": {"0": {"lifetime_sec": 900}, "3": {"lifetime_sec": 60}}})
    monkeypatch.setattr(installer, "command", lambda *a, **kw: state)
    assert installer.slot_lifetimes() == [900, 60]
    for broken in ("not json", "[]", '{"slots": {"0": {}}}'):
        monkeypatch.setattr(installer, "command", lambda *a, broken=broken, **kw: broken)
        assert installer.slot_lifetimes() == []

    def missing(*args, **kw):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(installer, "command", missing)
    assert installer.slot_lifetimes() == []


def test_installed_settings_reads_quietly_and_allows_a_first_install(monkeypatch):
    seen = []
    monkeypatch.setattr(installer, "command", lambda *a, **kw: seen.append(kw) or "A=1\nB=2\n")
    assert installer.installed_settings() == {"A": "1", "B": "2"}
    assert seen == [{"sudo": True, "capture": True, "quiet": True}]

    def missing(*args, **kw):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(installer, "command", missing)
    assert installer.installed_settings() == {}


def test_install_requires_restart_when_the_running_settings_are_unknown(host):
    host.active = True
    with pytest.raises(installer.InstallError, match="ENGSYS_VM_UID_BASE.*needs a restart"):
        installer.install(host.values, apply=True, source=SOURCE)


def test_install_requires_restart_when_new_code_changes_the_rules(host):
    host.active = True
    host.previous = installer.vm_settings(host.values)
    host.rules = "older rules"
    with pytest.raises(installer.InstallError, match="Changing the VM network rules needs"):
        installer.install(host.values, apply=True, source=SOURCE)
    host.active = False
    installer.install(host.values, apply=True, source=SOURCE)
    assert host.commands[-1] == ("systemctl", "start", "engsys-vm.service")


def test_install_disables_the_pool_when_vms_are_off(host, capsys):
    installer.install({"ENGSYS_VM_ENABLED": "false"}, apply=True, source=SOURCE)
    assert host.commands == [("disable",)]
    assert "ends any running VM job" in capsys.readouterr().out


def test_install_requires_the_host_firewall_include(host, monkeypatch):
    monkeypatch.setattr(installer, "root_text", lambda path: "flush ruleset\n")
    with pytest.raises(installer.InstallError, match="Add this top-level line"):
        installer.install(host.values, apply=True, source=SOURCE)
    assert host.published == {} and host.commands == []


def test_main_reports_failures(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    env.chmod(0o600)
    monkeypatch.setattr(installer, "guard_operator", lambda: None)
    monkeypatch.setattr(installer, "require_ubuntu", lambda *v: None)
    seen = []
    monkeypatch.setattr(
        installer,
        "install",
        lambda values, apply, source, restart, now: seen.append((apply, source, restart, now)),
    )
    assert installer.main(["--env-file", str(env), "--apply"]) == 0, capsys.readouterr().err
    assert installer.main(["--env-file", str(env), "--apply", "--restart"]) == 0
    assert installer.main(["--env-file", str(env), "--apply", "--restart", "--now"]) == 0
    assert seen == [
        (True, SOURCE, False, False),
        (True, SOURCE, True, False),
        (True, SOURCE, True, True),
    ]
    with pytest.raises(SystemExit):
        installer.main(["--env-file", str(env), "--apply", "--now"])
    assert "--now applies only with --restart" in capsys.readouterr().err

    def fail(values, apply, source, restart, now):
        raise installer.InstallError("Set ENGSYS_VM_GROUP")

    monkeypatch.setattr(installer, "install", fail)
    assert installer.main(["--env-file", str(env)]) == 1
    assert "VM runner installer stopped: Set ENGSYS_VM_GROUP" in capsys.readouterr().err


def test_require_slots_stopped_reports_running_slot_units(monkeypatch):
    monkeypatch.setattr(installer, "command", lambda *a, **kw: "")
    installer.require_slots_stopped()
    listing = (
        "engsys-vm-slot2.service loaded active running x\n"
        "engsys-vm-slot9.service loaded deactivating stop-sigterm y\n"
    )
    monkeypatch.setattr(installer, "command", lambda *a, **kw: listing)
    with pytest.raises(
        installer.InstallError,
        match="still running: engsys-vm-slot2.service, engsys-vm-slot9.service",
    ):
        installer.require_slots_stopped()


def test_installed_rules_reads_the_persistent_copy(monkeypatch):
    seen = []
    monkeypatch.setattr(installer, "command", lambda *a, **kw: seen.append((a, kw)) or "rules")
    assert installer.installed_rules() == "rules"
    assert seen == [
        (
            ("cat", "--", "/etc/engsys/vm/network.nft"),
            {"sudo": True, "capture": True, "quiet": True},
        )
    ]

    def missing(*args, **kw):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(installer, "command", missing)
    assert installer.installed_rules() == ""


def test_check_host_runs_memory_disk_and_route_checks(monkeypatch):
    monkeypatch.setattr(
        installer.vm_controller, "meminfo", lambda name: 64 << 30 if name == "MemTotal" else 0
    )
    disk = [1 << 40]
    folders = []
    monkeypatch.setattr(
        installer, "filesystem_size", lambda folder: folders.append(folder) or disk[0]
    )
    routes = []
    monkeypatch.setattr(installer.vm_network, "routes_overlap", lambda network, run: routes)
    installer.check_host(installer.vm_settings(VALUES))
    assert folders == [installer.vm_controller.parse(installer.vm_settings(VALUES)).image]
    monkeypatch.setattr(
        installer.vm_controller, "meminfo", lambda name: 4 << 30 if name == "MemTotal" else 0
    )
    with pytest.raises(installer.InstallError, match="exceeds memory"):
        installer.check_host(installer.vm_settings(VALUES))
    monkeypatch.setattr(
        installer.vm_controller, "meminfo", lambda name: 64 << 30 if name == "MemTotal" else 0
    )
    disk[0] = 1 << 30
    with pytest.raises(installer.InstallError) as refused:
        installer.check_host(installer.vm_settings(VALUES))
    assert str(refused.value) == (
        "ENGSYS_VM_MAX x ENGSYS_VM_DISK_GIB + ENGSYS_FREE_BYTES exceeds the size of the "
        "VM overlays' filesystem."
    )
    disk[0] = 1 << 40
    routes.append("10.231.0.0/16 dev wg0")
    with pytest.raises(installer.InstallError, match="overlaps host routes: 10.231.0.0/16"):
        installer.check_host(installer.vm_settings(VALUES))


def test_filesystem_size_measures_the_nearest_existing_folder_as_root(monkeypatch):
    seen = []
    present = {"/srv/example-ci"}

    def command(*args, **kwargs):
        seen.append((args, kwargs))
        if args[-1] not in present:
            raise subprocess.CalledProcessError(1, args)
        return "1000 4096\n"

    monkeypatch.setattr(installer, "command", command)
    image = Path("/srv/example-ci/vm/base.qcow2")
    assert installer.filesystem_size(image) == 1000 * 4096
    assert [args[-1] for args, _ in seen] == [
        "/srv/example-ci/vm/slots",
        "/srv/example-ci/vm",
        "/srv/example-ci",
    ]
    assert seen[0] == (
        ("stat", "-f", "-c", "%b %S", "--", "/srv/example-ci/vm/slots"),
        {"sudo": True, "capture": True, "quiet": True},
    )
    present.add("/srv/example-ci/vm/slots")
    seen.clear()
    assert installer.filesystem_size(image) == 1000 * 4096
    assert [args[-1] for args, _ in seen] == ["/srv/example-ci/vm/slots"]
    present.clear()
    with pytest.raises(installer.InstallError, match="Cannot measure the filesystem for"):
        installer.filesystem_size(image)


def test_check_key_resolves_the_path_as_root(monkeypatch):
    seen = []
    monkeypatch.setattr(
        installer, "command", lambda *a, **kw: seen.append((a, kw)) or "/etc/engsys/vm/app.pem\n"
    )
    installer.check_key("/etc/engsys/vm/key")
    assert seen == [
        (("readlink", "-e", "--", "/etc/engsys/vm/key"), {"sudo": True, "capture": True}),
        (
            ("test", "-f", "/etc/engsys/vm/app.pem", "-a", "-s", "/etc/engsys/vm/app.pem"),
            {"sudo": True},
        ),
    ]
    monkeypatch.setattr(installer, "command", lambda *a, **kw: "/home/ops/app.pem\n")
    with pytest.raises(installer.InstallError, match="leads into a home directory"):
        installer.check_key("/etc/engsys/vm/key")


def test_nft_commands_split_like_nftables():
    text = (
        'table inet x { chain y { } }; flush \\\n  ruleset # note "\n'
        'define s = "a;b#c"\n\n  include   "/x"  ;'
    )
    assert installer.nft_commands(text) == [
        "table inet x { chain y { } }",
        "flush ruleset",
        'define s = "a;b#c"',
        'include "/x"',
    ]


@pytest.mark.parametrize(
    "text",
    [
        "{include}\ntable inet t {{ }}; flush ruleset\n",
        "{include}\nflush \\\nruleset\n",
        "{include}\nflush\truleset\n",
    ],
)
def test_check_include_finds_hidden_flushes(text):
    with pytest.raises(installer.InstallError, match="after any flush ruleset"):
        installer.check_include(text.format(include=vm_network.HOST_INCLUDE))


def test_nft_commands_skip_lines_inside_blocks():
    text = 'table inet t {\n  include "/etc/engsys/vm/*.nft"\n  chain c { }\n}\nflush ruleset\n'
    assert installer.nft_commands(text) == ["table inet t {", "flush ruleset"]
    with pytest.raises(installer.InstallError, match="Add this top-level line"):
        installer.check_include(text.replace("flush ruleset\n", ""))


def test_nft_commands_drop_comment_only_lines_inside_a_continuation():
    text = f"{vm_network.HOST_INCLUDE}\nflush \\\n  # a note\nruleset\n"
    assert installer.nft_commands(text) == [vm_network.HOST_INCLUDE, "flush ruleset"]
    with pytest.raises(installer.InstallError, match="after any flush ruleset"):
        installer.check_include(text)
    # An inline comment still ends its command, and a semicolon keeps the line non-blank.
    assert installer.nft_commands('flush ruleset # x\ninclude "a"; # y\nz\n') == [
        "flush ruleset",
        'include "a"',
        "z",
    ]


def test_check_include_ignores_commented_flushes():
    installer.check_include(f"{vm_network.HOST_INCLUDE}\n# flush ruleset\n")


def test_nft_commands_end_a_comment_at_its_newline_even_after_a_backslash():
    text = f"{vm_network.HOST_INCLUDE}\n# note \\\nflush ruleset\n"
    assert installer.nft_commands(text) == [vm_network.HOST_INCLUDE, "flush ruleset"]
    with pytest.raises(installer.InstallError, match="after any flush ruleset"):
        installer.check_include(text)
    assert installer.nft_commands("flush \\\nruleset\n") == ["flush ruleset"]


def test_journal_retention_follows_the_deployment_log_settings():
    assert (
        installer.journal_retention(
            {
                "ENGSYS_LOG_RETENTION_DAYS": "30",
                "ENGSYS_LOG_MAX_BYTES": "1000",
                "ENGSYS_LOG_BACKUP_COUNT": "2",
            }
        )
        == "[Journal]\nSystemMaxUse=3000\nRuntimeMaxUse=3000\nMaxRetentionSec=30day\n"
        "MaxFileSec=1day\n"
    )
    for key, value in (
        ("ENGSYS_LOG_RETENTION_DAYS", "0"),
        ("ENGSYS_LOG_MAX_BYTES", "x"),
        ("ENGSYS_LOG_BACKUP_COUNT", "100"),
    ):
        with pytest.raises(installer.InstallError, match=key):
            installer.journal_retention({key: value})


def test_publish_journal_bounds_a_namespace_and_applies_it(monkeypatch, tmp_path):
    from install import install_common as common
    from install import install_job_slots as slots

    seen = []
    monkeypatch.setattr(slots, "check_root", lambda path: seen.append(("check", str(path))))
    monkeypatch.setattr(slots, "directory", lambda path: seen.append(("dir", str(path))))
    monkeypatch.setattr(
        slots,
        "publish",
        lambda source, target: seen.append(("publish", str(target), source.read_text())),
    )
    monkeypatch.setattr(slots, "command", lambda *args, **kw: seen.append(args))
    config = tmp_path / "journald@engsys-vm.conf.d" / "retention.conf"
    monkeypatch.setattr(slots, "journal_config", lambda namespace: config)
    monkeypatch.setattr(slots, "root_text", lambda path: path.read_text())
    config.parent.mkdir()
    config.write_text("limits")
    slots.publish_journal("engsys-vm", "limits", tmp_path)
    assert [entry[0] for entry in seen] == ["check", "check"]
    seen.clear()
    config.write_text("older")
    slots.publish_journal("engsys-vm", "limits", tmp_path)
    assert seen[-1] == ("systemctl", "try-restart", "systemd-journald@engsys-vm.service")
    seen.clear()
    config.unlink()
    monkeypatch.setattr(slots, "journal_config", common.journal_config)
    slots.publish_journal("engsys-vm", "limits", tmp_path)
    assert seen == [
        ("check", "/etc/systemd"),
        ("check", "/etc/systemd/journald@engsys-vm.conf.d"),
        ("dir", "/etc/systemd/journald@engsys-vm.conf.d"),
        ("publish", "/etc/systemd/journald@engsys-vm.conf.d/retention.conf", "limits"),
        ("systemctl", "try-restart", "systemd-journald@engsys-vm.service"),
    ]


@pytest.fixture
def installed(monkeypatch):
    """A running pool whose installed files match VALUES and this code."""
    chosen = installer.vm_settings(VALUES)
    exporter = Path(VALUES["ENGSYS_METRICS_TEXTFILE_DIR"])
    files = {
        installer.SYSTEMD / installer.NETWORK_UNIT: installer.network_unit(),
        installer.SYSTEMD / installer.CONTROLLER_UNIT: installer.controller_unit(exporter),
        installer.UDEV: installer.udev_rule("engsys-vm"),
        installer.journal_config(vm_launcher.LOG_NAMESPACE): installer.journal_retention(VALUES),
    }
    state = {
        "active": True,
        "settings": dict(chosen),
        "rules": vm_network.rules(vm_network.parse(chosen)),
        "digest": installer.hashlib.sha256(installer.zipapp(SOURCE)).hexdigest(),
        "files": files,
    }
    monkeypatch.setattr(installer, "controller_active", lambda: state["active"])
    monkeypatch.setattr(installer, "installed_settings", lambda: state["settings"])
    monkeypatch.setattr(installer, "installed_rules", lambda: state["rules"])
    monkeypatch.setattr(installer, "installed_digest", lambda path: state["digest"])
    monkeypatch.setattr(installer, "installed_text", lambda path: state["files"].get(path, ""))
    return state


def test_pending_is_none_when_code_and_settings_match(installed):
    assert installer.pending(VALUES, SOURCE) == "none"


def test_pending_starts_a_stopped_pool_and_disables_a_switched_off_one(installed):
    installed["active"] = False
    assert installer.pending(VALUES, SOURCE) == "start"
    off = VALUES | {"ENGSYS_VM_ENABLED": "false"}
    assert installer.pending(off, SOURCE) == "none"
    installed["active"] = True
    assert installer.pending(off, SOURCE) == "disable"


def test_pending_restarts_for_new_code_units_rules_or_restart_settings(installed):
    installed["digest"] = "0" * 64
    assert installer.pending(VALUES, SOURCE) == "restart"
    installed["digest"] = installer.hashlib.sha256(installer.zipapp(SOURCE)).hexdigest()
    installed["rules"] = ""
    assert installer.pending(VALUES, SOURCE) == "restart"
    installed["rules"] = vm_network.rules(vm_network.parse(installer.vm_settings(VALUES)))
    unit = installer.SYSTEMD / installer.CONTROLLER_UNIT
    saved = installed["files"].pop(unit)
    assert installer.pending(VALUES, SOURCE) == "restart"
    installed["files"][unit] = saved
    network = installer.SYSTEMD / installer.NETWORK_UNIT
    saved = installed["files"].pop(network)
    assert installer.pending(VALUES, SOURCE) == "restart"
    installed["files"][network] = saved
    assert installer.pending(VALUES | {"ENGSYS_VM_VCPUS": "2"}, SOURCE) == "restart"


def test_pending_reloads_for_other_settings_the_udev_rule_or_log_limits(installed):
    assert installer.pending(VALUES | {"ENGSYS_VM_MAX": "1"}, SOURCE) == "reload"
    installed["files"][installer.UDEV] = ""
    assert installer.pending(VALUES, SOURCE) == "reload"
    installed["files"][installer.UDEV] = installer.udev_rule("engsys-vm")
    assert installer.pending(VALUES | {"ENGSYS_LOG_RETENTION_DAYS": "3"}, SOURCE) == "reload"


def test_pending_reloads_a_new_image_and_restarts_for_a_new_image_folder(installed):
    folder = Path(VALUES["ENGSYS_VM_IMAGE"]).parent
    same = {"ENGSYS_VM_IMAGE": str(folder / "next.qcow2"), "ENGSYS_VM_IMAGE_SHA256": "b" * 64}
    assert installer.pending(VALUES | same, SOURCE) == "reload"
    moved = {"ENGSYS_VM_IMAGE": str(folder.parent / "other" / "next.qcow2")}
    assert installer.pending(VALUES | moved, SOURCE) == "restart"


def test_installed_text_marks_a_damaged_file_as_present(monkeypatch, tmp_path):
    damaged = tmp_path / "damaged"
    damaged.write_bytes(b"\xff\xfe")
    # As root, the command runs without sudo.
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    assert installer.installed_text(damaged) == "\ufffd"


def test_installed_text_and_digest_read_quietly_as_root(monkeypatch):
    seen = []

    def command(*args, **options):
        seen.append((args, options))
        if args[-1] == "/missing":
            raise subprocess.CalledProcessError(1, args)
        return "abc123  /x\n" if args[0] == "sha256sum" else "text\n"

    monkeypatch.setattr(installer, "command", command)
    assert installer.installed_text(Path("/x")) == "text\n"
    assert installer.installed_digest(Path("/x")) == "abc123"
    assert installer.installed_text(Path("/missing")) == ""
    assert installer.installed_digest(Path("/missing")) == ""
    assert seen[0] == (("cat", "--", "/x"), {"sudo": True, "capture": True, "quiet": True})
    assert seen[1] == (("sha256sum", "--", "/x"), {"sudo": True, "capture": True, "quiet": True})


def test_vm_settings_keep_both_uplink_settings():
    uplink = {"ENGSYS_VM_UPLINK": "uplink0", "ENGSYS_VM_UPLINK_GATEWAY": "172.16.3.1"}
    chosen = installer.vm_settings(VALUES | uplink)
    assert {key: chosen[key] for key in uplink} == uplink


real_check_host = installer.check_host


def test_install_checks_the_uplink_before_it_drains_a_running_pool(host, monkeypatch):
    host.active = True
    host.previous = installer.vm_settings(host.values) | {"ENGSYS_VM_SUBNET": "10.9.0.0/24"}
    monkeypatch.setattr(installer, "slot_lifetimes", lambda: [])
    monkeypatch.setattr(installer, "drain", lambda *args: host.commands.append(("drain",)))

    # Run the real check_host, so the uplink settings must reach the uplink check.
    monkeypatch.setattr(installer, "check_host", real_check_host)
    monkeypatch.setattr(installer.vm_controller, "check_host", lambda *args: None)
    monkeypatch.setattr(installer.vm_controller, "meminfo", lambda key: 0)
    monkeypatch.setattr(installer, "filesystem_size", lambda image: 0)
    monkeypatch.setattr(vm_network, "routes_overlap", lambda network, run: [])
    seen = []

    def conflicts(network, run):
        seen.append((network.uplink, str(network.uplink_gateway)))
        return ["The uplink uplink0 is missing."] if network.uplink else []

    monkeypatch.setattr(vm_network, "uplink_conflicts", conflicts)
    uplink = {"ENGSYS_VM_UPLINK": "uplink0", "ENGSYS_VM_UPLINK_GATEWAY": "172.16.3.1"}
    with pytest.raises(installer.InstallError, match="uplink0 is missing"):
        installer.install(host.values | uplink, apply=True, source=SOURCE, restart=True)
    assert seen == [("uplink0", "172.16.3.1")]
    assert ("drain",) not in host.commands
    assert not any(call[:2] == ("systemctl", "stop") for call in host.commands)


def recorded(monkeypatch, answer=""):
    """Record each host command with its options."""
    calls = []
    monkeypatch.setattr(installer, "command", lambda *a, **kw: calls.append((a, kw)) or answer)
    return calls


def test_controller_active_asks_systemd_for_the_unit_state(monkeypatch):
    calls = recorded(monkeypatch, "inactive\n")
    assert installer.controller_active() is False
    show = ("systemctl", "show", "-p", "ActiveState", "--value", "engsys-vm.service")
    assert calls == [(show, {"capture": True})]


def test_installed_settings_and_slot_lifetimes_read_as_root(monkeypatch):
    calls = recorded(monkeypatch, '{"slots": {}}')
    assert installer.installed_settings() == {}
    assert installer.slot_lifetimes() == []
    options = {"sudo": True, "capture": True, "quiet": True}
    assert calls == [
        (("cat", "--", str(installer.vm_controller.SETTINGS)), options),
        (("cat", "--", str(installer.vm_controller.STATE)), options),
    ]


@pytest.mark.parametrize("state", ["{}", '{"slots": {"0": {"lifetime_sec": null}}}'])
def test_slot_lifetimes_treats_a_state_without_caps_as_empty(monkeypatch, state):
    recorded(monkeypatch, state)
    assert installer.slot_lifetimes() == []


def test_running_slots_lists_every_state_that_can_hold_a_vm(monkeypatch):
    listed = "engsys-vm-slot1.service loaded active running x\n"
    calls = recorded(monkeypatch, listed)
    assert installer.running_slots() == ["engsys-vm-slot1.service"]
    listing = (
        "systemctl",
        "list-units",
        "--plain",
        "--no-legend",
        "--state=active,activating,deactivating,reloading",
        "engsys-vm-slot*.service",
    )
    assert calls == [(listing, {"capture": True})]


@pytest.mark.parametrize("units", [False, True])
def test_disable_runs_every_change_as_root(monkeypatch, tmp_path, units):
    monkeypatch.setattr(installer, "PROGRAM", tmp_path / "engsys-vm.pyz")
    monkeypatch.setattr(installer, "SYSTEMD", tmp_path)
    monkeypatch.setattr(installer, "controller_active", lambda: True)
    monkeypatch.setattr(installer, "require_slots_stopped", lambda: None)
    (tmp_path / "engsys-vm.pyz").write_bytes(b"")
    if units:
        (tmp_path / "engsys-vm.service").write_text("")
        (tmp_path / "engsys-vm-network.service").write_text("")
    calls = recorded(monkeypatch)
    installer.disable()
    assert len(calls) == (3 if units else 4)
    assert all(options == {"sudo": True} for _, options in calls)


def test_zipapp_entries_are_compressed_and_carry_a_fixed_date(tmp_path):
    path = tmp_path / "engsys-vm.pyz"
    path.write_bytes(installer.zipapp(SOURCE))
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        assert {item.date_time for item in entries} == {(1980, 1, 1, 0, 0, 0)}
        assert archive.read("__main__.py").decode() == installer.ENTRY


def test_installed_digest_and_end_drain_run_exact_commands(monkeypatch):
    calls = recorded(monkeypatch, "abc  /x\n")
    assert installer.installed_digest(Path("/x")) == "abc"
    installer.end_drain()
    assert calls[0] == (("sha256sum", "--", "/x"), {"sudo": True, "capture": True, "quiet": True})
    assert calls[1] == (("rm", "-f", "--", str(installer.vm_controller.DRAIN)), {"sudo": True})


def test_drain_writes_its_token_as_root_and_polls_while_vms_run(monkeypatch, capsys):
    calls = recorded(monkeypatch)
    running = iter([["engsys-vm-slot1.service"], []])
    monkeypatch.setattr(installer, "confirmed", lambda token: token == "t" * 32)
    monkeypatch.setattr(installer, "running_slots", lambda: next(running))
    slept = []

    def sleep(seconds):
        # The clock never moves, so a drain that keeps waiting would loop until memory ran out.
        assert not slept, "the drain waited more than once"
        slept.append(seconds)

    installer.drain(100, 60, sleep=sleep, clock=lambda: 0.0, token="t" * 32)
    write = ("tee", "--", str(installer.vm_controller.DRAIN))
    assert calls == [(write, {"stdin": "t" * 32, "sudo": True, "capture": True})]
    assert slept == [installer.DRAIN_POLL_SEC]
    assert capsys.readouterr().out == "Draining: waiting for 1 VM job(s) to finish.\n"


def test_main_allows_both_supported_releases(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("")
    env.chmod(0o600)
    seen = []
    monkeypatch.setattr(installer, "guard_operator", lambda: None)
    monkeypatch.setattr(installer, "require_ubuntu", lambda *versions: seen.append(versions))
    monkeypatch.setattr(installer, "install", lambda values, **kw: seen.append(values))
    assert installer.main(["--env-file", str(env)]) == 0
    assert seen == [("24.04", "26.04"), {}]
