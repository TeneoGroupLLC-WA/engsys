import grp
import io
import json
import os
import pwd
import stat
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import vm_launcher as vl
from install import vm_network as net
from tests.test_vm_network import VALUES as NETWORK
from tests.test_vm_network import Shell

VALUES = NETWORK | {
    "ENGSYS_VM_UID_BASE": "50000",
    "ENGSYS_VM_GROUP": "engsys-vm",
    "ENGSYS_VM_VCPUS": "2",
    "ENGSYS_VM_IMAGE": "/srv/engsys/vm/base.qcow2",
}


def user(name):
    return pwd.struct_passwd((name, "x", 0, 0, "", "/", "/usr/sbin/nologin"))


def group(members=(), gid=990):
    return grp.struct_group(("engsys-vm", "x", gid, list(members)))


def slots(uid):
    if 50000 <= uid < 50016:
        return user(f"engsys-vm-slot{uid - 50000}")
    if 1000 <= uid < 1016:
        return user(f"engsys-vm-slot{uid - 1000}")
    if 59984 <= uid < 60000:
        return user(f"engsys-vm-slot{uid - 59984}")
    raise KeyError(uid)


def parse(values=VALUES, users=slots, groups=lambda name: group(), everyone=list, memberships=None):
    return vl.parse(
        values,
        users=users,
        groups=groups,
        everyone=everyone,
        memberships=memberships or (lambda name, gid: [gid]),
    )


def test_parse_requires_slot_accounts_without_other_groups():
    seen = []
    assert parse(memberships=lambda name, gid: seen.append(name) or [gid, gid]).gid == 990
    assert seen == [vl.account(slot) for slot in range(16)]
    with pytest.raises(ValueError, match="engsys-vm-slot0 must belong to engsys-vm alone"):
        parse(memberships=lambda name, gid: [gid, 27])


def test_parse_reads_the_launcher_settings():
    settings = parse()
    assert (settings.uid_base, settings.gid, settings.group, settings.vcpus) == (
        50000,
        990,
        "engsys-vm",
        2,
    )
    assert settings.image == vl.Path("/srv/engsys/vm/base.qcow2")
    assert settings.root == vl.Path("/srv/engsys/vm/slots")
    assert settings.uid(3) == 50003
    assert settings.network == net.parse(VALUES)
    assert parse({k: v for k, v in VALUES.items() if k != "ENGSYS_VM_VCPUS"}).vcpus == 4
    assert parse(VALUES | {"ENGSYS_VM_VCPUS": "64", "ENGSYS_VM_UID_BASE": "1000"}).vcpus == 64
    assert parse(VALUES | {"ENGSYS_VM_UID_BASE": str(60000 - 16)}).uid_base == 59984
    assert settings.overhead_mib == 1024
    assert parse(VALUES | {"ENGSYS_VM_MEMORY_OVERHEAD_MIB": "256"}).overhead_mib == 256
    assert parse(VALUES | {"ENGSYS_VM_MEMORY_OVERHEAD_MIB": "16384"}).overhead_mib == 16384


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_UID_BASE": "999"}, "UID from 1000"),
        ({"ENGSYS_VM_UID_BASE": "0050000"}, "UID from 1000"),
        ({"ENGSYS_VM_UID_BASE": "x"}, "UID from 1000"),
        ({"ENGSYS_VM_UID_BASE": str(60000 - 15)}, "no room"),
        ({"ENGSYS_VM_GROUP": ""}, "ENGSYS_VM_GROUP"),
        ({"ENGSYS_VM_GROUP": "Root"}, "ENGSYS_VM_GROUP"),
        ({"ENGSYS_VM_VCPUS": "0"}, "VCPUS from 1 to 64"),
        ({"ENGSYS_VM_VCPUS": "65"}, "VCPUS from 1 to 64"),
        ({"ENGSYS_VM_VCPUS": "100"}, "VCPUS from 1 to 64"),
        ({"ENGSYS_VM_MEMORY_OVERHEAD_MIB": "255"}, "OVERHEAD_MIB to a whole number from 256"),
        ({"ENGSYS_VM_MEMORY_OVERHEAD_MIB": "16385"}, "OVERHEAD_MIB to a whole number from 256"),
        ({"ENGSYS_VM_SUBNET": "bad"}, "valid VM subnet"),
        ({"ENGSYS_VM_IMAGE": ""}, "absolute path outside home"),
        ({"ENGSYS_VM_IMAGE": "images/base.qcow2"}, "absolute path outside home"),
        ({"ENGSYS_VM_IMAGE": "/home/ci/base.qcow2"}, "absolute path outside home"),
        ({"ENGSYS_VM_IMAGE": "/root/base.qcow2"}, "absolute path outside home"),
        ({"ENGSYS_VM_IMAGE": "/run/user/1000/base.qcow2"}, "absolute path outside home"),
    ],
)
def test_parse_rejects_invalid_settings(change, message):
    with pytest.raises(ValueError, match=message):
        parse(VALUES | change)


def test_parse_requires_reserved_uids_and_a_dedicated_group():
    names = {50000 + slot: f"engsys-vm-slot{slot}" for slot in range(16)}

    def users(uid):
        if uid in names:
            return user(names[uid])
        raise KeyError(uid)

    assert parse(users=users).uid_base == 50000
    names[50004] = "postgres"
    with pytest.raises(ValueError, match="UID 50004 belongs to postgres, not engsys-vm-slot4"):
        parse(users=users)
    names[50004] = "engsys-vm-slot5"
    with pytest.raises(ValueError, match="UID 50004 belongs to engsys-vm-slot5"):
        parse(users=users)
    del names[50004]
    with pytest.raises(ValueError, match="Create the account engsys-vm-slot4 with UID 50004"):
        parse(users=users)
    assert parse(groups=lambda name: group(["engsys-vm-slot0", "engsys-vm-slot15"])).gid == 990
    with pytest.raises(
        ValueError, match="Only VM slot accounts may belong to engsys-vm: alice, bob"
    ):
        parse(groups=lambda name: group(["engsys-vm-slot1", "bob", "alice"]))
    accounts = [
        pwd.struct_passwd(("engsys-vm-slot2", "x", 50002, 990, "", "/", "/x")),
        pwd.struct_passwd(("carol", "x", 1001, 1001, "", "/", "/x")),
    ]
    assert parse(everyone=lambda: accounts).gid == 990
    accounts.append(pwd.struct_passwd(("dave", "x", 1002, 990, "", "/", "/x")))
    with pytest.raises(ValueError, match="belong to engsys-vm: dave"):
        parse(everyone=lambda: accounts)

    def missing(name):
        raise KeyError(name)

    with pytest.raises(ValueError, match="group engsys-vm does not exist"):
        parse(groups=missing)


def device(mode, gid=990, kind=stat.S_IFCHR, uid=0):
    return SimpleNamespace(
        stat=lambda: SimpleNamespace(st_mode=kind | mode, st_gid=gid, st_uid=uid)
    )


def test_check_kvm_requires_the_vm_group_only(monkeypatch):
    monkeypatch.setattr(vl, "attributes", lambda path: [])
    settings = parse()
    vl.check_kvm(settings, device(0o660), listing=lambda path: [])
    vl.check_kvm(settings, device(0o060), listing=lambda path: ["user.other"])
    with pytest.raises(ValueError, match="has an access control list"):
        vl.check_kvm(settings, device(0o660), listing=lambda path: [vl.ACL])
    for bad in (
        device(0o600),
        device(0o640),
        device(0o620),
        device(0o666),
        device(0o664),
        device(0o661),
        device(0o660, gid=36),
        device(0o660, kind=stat.S_IFREG),
        device(0o660, uid=1000),
    ):
        with pytest.raises(ValueError, match="must be root's and give engsys-vm read and write"):
            vl.check_kvm(settings, bad, listing=lambda path: [])

    def gone():
        raise FileNotFoundError("/dev/kvm")

    with pytest.raises(ValueError, match="/dev/kvm is missing"):
        vl.check_kvm(settings, SimpleNamespace(stat=gone))


def test_attributes_lists_the_extended_attributes(monkeypatch):
    monkeypatch.setattr(vl.os, "listxattr", lambda path: [str(path)], raising=False)
    assert vl.attributes(Path("/dev/kvm")) == ["/dev/kvm"]


def test_seed_is_a_padded_tar_archive_with_private_members():
    data = vl.seed("engsys-vm-host_0-aa", "CONFIG", {"b": 1, "a": "x"})
    assert len(data) == 1 << 20
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == [
            "engsys/name",
            "engsys/jitconfig",
            "engsys/network.json",
        ]
        assert {m.mode for m in members} == {0o600} and {m.mtime for m in members} == {0}
        read = {m.name: archive.extractfile(m).read().decode() for m in members}
    assert read == {
        "engsys/name": "engsys-vm-host_0-aa\n",
        "engsys/jitconfig": "CONFIG\n",
        "engsys/network.json": '{"a": "x", "b": 1}\n',
    }
    assert len(vl.seed("n", "x" * (1 << 20), {})) == 2 << 20
    assert vl.seed("n", "c", {}) == vl.seed("n", "c", {})


def test_properties_harden_the_unit_and_cap_memory():
    settings = parse()
    found = vl.properties(settings, 3, 4096, vl.Path("/srv/slots/3"))
    for expected in (
        "User=50003",
        "Group=engsys-vm",
        "Description=engsys VM slot 3",
        "PrivateTmp=yes",
        "RemoveIPC=yes",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "ReadWritePaths=/srv/slots/3",
        "DevicePolicy=closed",
        "DeviceAllow=/dev/kvm rw",
        "DeviceAllow=/dev/net/tun rw",
        "CapabilityBoundingSet=",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "LockPersonality=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "IPAddressDeny=any",
        "SystemCallArchitectures=native",
        f"MemoryMax={(4096 + 1024) << 20}",
        "MemorySwapMax=0",
        "TasksMax=256",
        "CPUWeight=50",
        "TimeoutStopSec=30",
    ):
        assert expected in found
    assert len(found) == 34
    assert "LogNamespace=engsys-vm" in found


def test_qemu_command_uses_kvm_the_sandbox_and_the_slot_devices():
    command = vl.qemu(parse(), 3, 4096, vl.Path("/srv/slots/3"))
    assert command[0] == "/usr/bin/qemu-system-x86_64"
    pairs = {
        flag: command[command.index(flag) + 1]
        for flag in ("-name", "-machine", "-cpu", "-smp", "-m", "-sandbox")
    }
    assert pairs["-name"] == "engsys-vm-slot3"
    assert pairs["-machine"] == "q35,accel=kvm"
    assert pairs["-cpu"] == "host"
    assert pairs["-smp"] == "2"
    assert pairs["-m"] == "4096"
    assert (
        pairs["-sandbox"]
        == "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny"
    )
    for flag in ("-nodefaults", "-no-user-config", "-no-reboot"):
        assert flag in command
    assert command[command.index("-display") + 1] == "none"
    assert command[command.index("-serial") + 1] == "stdio"
    assert command[command.index("-monitor") + 1] == "none"
    drives = [command[i + 1] for i, item in enumerate(command) if item == "-drive"]
    assert drives == [
        "file=/srv/slots/3/disk.qcow2,if=virtio,format=qcow2,discard=unmap,cache=none,aio=native",
        "file=/srv/slots/3/seed.tar,if=virtio,format=raw,readonly=on",
    ]
    assert (
        command[command.index("-netdev") + 1]
        == "tap,id=net0,ifname=engsys-vmt3,script=no,downscript=no"
    )
    devices = [command[i + 1] for i, item in enumerate(command) if item == "-device"]
    assert devices == [
        "virtio-net-pci,netdev=net0,mac=52:54:00:e5:00:03",
        "virtio-balloon-pci,free-page-reporting=on",
        "virtio-rng-pci",
    ]
    assert len(command) == 34


@pytest.fixture
def make(tmp_path):
    def build(replies=None, problems=()):
        image = tmp_path / "images" / "base.qcow2"
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(b"base")
        settings = vl.LaunchSettings(
            uid_base=50000,
            gid=990,
            group="engsys-vm",
            vcpus=2,
            image=image,
            network=net.parse(VALUES),
        )
        proc = tmp_path / "proc"
        proc.mkdir(exist_ok=True)
        shared = tmp_path / "shared"
        shared.mkdir(exist_ok=True)
        owners = {}
        readable = {}
        shell = Shell(replies or {})
        kvm = []

        def device_check(settings):
            if kvm:
                raise ValueError(kvm[0])

        def create(args):
            vl.Path(args[-2]).write_bytes(b"overlay")
            return (0, "")

        shell.replies.setdefault((vl.QEMU_IMG, "create"), create)
        chowned = []
        checked = []
        groups = {}
        accounts = {}
        launcher = vl.QemuLauncher(
            settings,
            shell,
            proc=proc,
            shared=(shared,),
            chown=lambda path, uid, gid: chowned.append((path.name, uid, gid)),
            network_check=lambda network: list(problems),
            owner=lambda path: owners.get(path.name, 0),
            readable=lambda path, gid: readable.get(path, True),
            storage=lambda root: checked.append(root),
            memberships=lambda name, gid: groups.get(name, [gid]),
            users=lambda uid: (
                accounts.get(uid)
                or pwd.struct_passwd((slots(uid).pw_name, "x", uid, 990, "", "/", "/bin/false"))
            ),
            device_check=device_check,
        )
        return SimpleNamespace(
            launcher=launcher,
            kvm=kvm,
            shell=shell,
            chowned=chowned,
            owners=owners,
            proc=proc,
            shared=shared,
            image=image,
            readable=readable,
            checked=checked,
            groups=groups,
            accounts=accounts,
        )

    return build


def test_start_checks_slot_groups_and_storage_each_time(make):
    env = make()
    env.launcher.start(2, "engsys-vm-host_2-aa", "CONFIG", 4096, 30, env.image)
    assert env.checked == [env.image.parent / "slots"]
    env.groups["engsys-vm-slot3"] = [990, 27]
    with pytest.raises(OSError, match="engsys-vm-slot3 must belong to engsys-vm alone"):
        env.launcher.start(3, "engsys-vm-host_3-aa", "CONFIG", 4096, 30, env.image)
    assert not env.launcher.directory(3).exists()
    env.accounts[50004] = pwd.struct_passwd(("postgres", "x", 50004, 990, "", "/", "/bin/sh"))
    with pytest.raises(OSError, match="engsys-vm-slot4 must belong"):
        env.launcher.start(4, "engsys-vm-host_4-aa", "CONFIG", 4096, 30, env.image)
    env.accounts[50004] = pwd.struct_passwd(("engsys-vm-slot4", "x", 50004, 5, "", "/", "/bin/sh"))
    with pytest.raises(OSError, match="engsys-vm-slot4 must belong"):
        env.launcher.start(4, "engsys-vm-host_4-aa", "CONFIG", 4096, 30, env.image)

    def missing(uid):
        raise KeyError(uid)

    env.launcher.users = missing
    with pytest.raises(OSError, match="No account has the UID 50005 of engsys-vm-slot5"):
        env.launcher.start(5, "engsys-vm-host_5-aa", "CONFIG", 4096, 30, env.image)


def test_stop_checks_storage_before_deleting(make):
    env = make({(vl.SYSTEMCTL, "is-active"): (3, "")})
    env.launcher.directory(2).mkdir(parents=True)

    def refuse(root):
        raise OSError("link on the way")

    env.launcher.storage = refuse
    with pytest.raises(OSError, match="link on the way"):
        env.launcher.stop(2)
    assert env.launcher.directory(2).exists()


def test_check_storage_requires_root_owned_directories(tmp_path):
    vl.check_storage(Path("/usr/engsys-absent"))
    with pytest.raises(OSError, match="only root can change"):
        vl.check_storage(tmp_path / "slots")
    with pytest.raises(FileNotFoundError):
        vl.check_storage(Path("/usr/engsys-absent/slots"))


def test_start_prepares_private_disks_and_a_tap_then_runs_the_unit(make):
    env = make()
    env.launcher.start(2, "engsys-vm-host_2-aa", "CONFIG", 4096, 30, env.image)
    directory = env.launcher.directory(2)
    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    assert oct((directory / "disk.qcow2").stat().st_mode & 0o777) == "0o600"
    assert oct((directory / "seed.tar").stat().st_mode & 0o777) == "0o600"
    assert oct(directory.parent.stat().st_mode & 0o777) == "0o711"
    with tarfile.open(directory / "seed.tar") as archive:
        network = json.loads(archive.extractfile("engsys/network.json").read())
    assert network["address"] == "10.231.0.4/24"
    assert env.chowned == [("2", 50002, 990), ("disk.qcow2", 50002, 990), ("seed.tar", 50002, 990)]
    calls = env.shell.calls
    image = str(env.launcher.settings.image)
    assert calls[0] == (vl.QEMU_IMG, "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", image) + (
        str(directory / "disk.qcow2"),
        "30G",
    )
    assert calls[1:8] == [
        (net.IP, "link", "delete", "dev", "engsys-vmt2"),
        (net.IP, "tuntap", "add", "dev", "engsys-vmt2", "mode", "tap", "user", "50002"),
        (net.IP, "link", "set", "dev", "engsys-vmt2", "master", net.BRIDGE),
        (
            vl.BRIDGE_TOOL,
            "fdb",
            "replace",
            "52:54:00:e5:00:02",
            "dev",
            "engsys-vmt2",
            "master",
            "static",
        ),
        (vl.BRIDGE_TOOL, "link", "set", "dev", "engsys-vmt2", "isolated", "on", "learning", "off")
        + ("flood", "off", "mcast_flood", "off"),
        (net.IP, "link", "set", "dev", "engsys-vmt2", "up"),
        (vl.SYSTEMCTL, "reset-failed", "engsys-vm-slot2.service"),
    ]
    run = calls[8]
    # Not --collect: a failed unit must stay loaded so the controller can read its result.
    assert run[:3] == (vl.SYSTEMD_RUN, "--unit=engsys-vm-slot2.service", "--quiet")
    split = run.index("--")
    assert list(run[3:split]) == [
        f"--property={item}" for item in vl.properties(env.launcher.settings, 2, 4096, directory)
    ]
    assert list(run[split + 1 :]) == vl.qemu(env.launcher.settings, 2, 4096, directory)
    assert len(calls) == 9


def test_start_replaces_an_old_slot_directory(make):
    env = make()
    old = env.launcher.directory(1)
    old.mkdir(parents=True)
    (old / "stale").write_text("x")
    env.launcher.start(1, "n", "c", 4096, 30, env.image)
    assert not (old / "stale").exists()


def test_start_refuses_when_the_network_drifted(make):
    env = make(problems=["IPv4 forwarding is off.", "Tables changed."])
    with pytest.raises(net.NetworkError, match="drifted: IPv4 forwarding is off. Tables changed."):
        env.launcher.start(0, "n", "c", 4096, 30, env.image)
    assert env.shell.calls == []


def test_start_refuses_when_kvm_is_open_to_others(make):
    env = make()
    env.kvm.append("/dev/kvm has an access control list.")
    with pytest.raises(OSError, match="/dev/kvm has an access control list"):
        env.launcher.start(0, "n", "c", 4096, 30, env.image)
    assert env.shell.calls == []


def test_start_refuses_while_the_slot_uid_owns_processes_or_files(make):
    env = make()
    for pid, uid in (("10", 50001), ("11", 50002), ("12", 0)):
        (env.proc / pid).mkdir()
        (env.proc / pid / "status").write_text(f"Name:\tq\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (env.proc / "13").mkdir()
    (env.proc / "self").mkdir()
    (env.proc / "self" / "status").write_text("Uid:\t50001\n")
    with pytest.raises(OSError, match="Slot 1 UID still owns: process 10"):
        env.launcher.start(1, "n", "c", 4096, 30, env.image)
    assert env.shell.calls == []
    (env.proc / "10" / "status").unlink()
    (env.shared / "nested").mkdir()
    (env.shared / "nested" / "left.sock").write_text("")
    env.owners["left.sock"] = 50001
    with pytest.raises(OSError, match=r"still owns: .*nested/left\.sock"):
        env.launcher.start(1, "n", "c", 4096, 30, env.image)
    env.owners.clear()
    env.owners["nested"] = 50001
    with pytest.raises(OSError, match=r"still owns: .*shared/nested$"):
        env.launcher.start(1, "n", "c", 4096, 30, env.image)


def test_leftovers_skip_the_slot_directory_and_unreadable_entries(make, monkeypatch):
    env = make()
    own = env.launcher.directory(1)
    own.mkdir(parents=True)
    (own / "disk.qcow2").write_text("")
    env.owners["disk.qcow2"] = 50001
    other = env.launcher.directory(2)
    other.mkdir()
    (other / "seed.tar").write_text("")
    env.owners["seed.tar"] = 50001
    assert env.launcher.leftovers(1) == [str(other / "seed.tar")]
    (env.proc / "5").mkdir()
    (env.proc / "5" / "status").mkdir()
    env.owners.clear()

    def broken(path):
        raise OSError("gone")

    env.launcher.owner = broken
    assert env.launcher.leftovers(1) == []


def test_start_reports_a_failed_command(make):
    env = make({(vl.QEMU_IMG, "create"): (1, "", "backing file missing")})
    with pytest.raises(OSError, match="create .* failed: backing file missing"):
        env.launcher.start(0, "n", "c", 4096, 30, env.image)


def test_active_and_stop_use_the_slot_unit(make):
    env = make({(vl.SYSTEMCTL, "is-active"): (3, "")})
    assert env.launcher.active(4) is False
    directory = env.launcher.directory(4)
    directory.mkdir(parents=True)
    (directory / "disk.qcow2").write_text("x")
    env.launcher.stop(4)
    assert not directory.exists()
    assert env.shell.calls[1:] == [
        (vl.SYSTEMCTL, "stop", "engsys-vm-slot4.service"),
        (vl.SYSTEMCTL, "is-active", "--quiet", "engsys-vm-slot4.service"),
        (vl.SYSTEMCTL, "reset-failed", "engsys-vm-slot4.service"),
        (net.IP, "link", "show", "dev", "engsys-vmt4"),
        (net.IP, "link", "delete", "dev", "engsys-vmt4"),
    ]
    env = make(
        {(vl.SYSTEMCTL, "is-active"): (3, ""), (net.IP, "link", "show"): (1, "", "does not exist")}
    )
    env.launcher.stop(4)
    env.launcher.stop(4)
    assert not any(call[2] == "delete" for call in env.shell.calls if len(call) > 2)


def test_stop_raises_when_the_unit_keeps_running(make):
    env = make()
    assert env.launcher.active(0) is True
    with pytest.raises(OSError, match="engsys-vm-slot0.service did not stop"):
        env.launcher.stop(0)
    env = make({(vl.SYSTEMCTL, "is-active"): (3, ""), (net.IP, "link", "delete"): (1, "", "busy")})
    with pytest.raises(OSError, match="failed: busy"):
        env.launcher.stop(0)


def test_resident_and_disk_bytes(make):
    env = make({(vl.SYSTEMCTL, "show"): (0, "123456\n")})
    assert env.launcher.resident_bytes(1) == 123456
    assert env.shell.calls[-1] == (
        vl.SYSTEMCTL,
        "show",
        "--property=MemoryCurrent",
        "--value",
        "engsys-vm-slot1.service",
    )
    for reply in ((0, "[not set]\n"), (0, "infinity\n"), (1, "5\n"), (0, "")):
        assert make({(vl.SYSTEMCTL, "show"): reply}).launcher.resident_bytes(1) == 0
    assert env.launcher.disk_bytes(1) == 0
    directory = env.launcher.directory(1)
    directory.mkdir(parents=True)
    (directory / "disk.qcow2").write_bytes(b"x" * 10000)
    assert env.launcher.disk_bytes(1) == (directory / "disk.qcow2").stat().st_blocks * 512 > 0


def test_build_parses_and_checks_kvm(monkeypatch):
    calls = []
    monkeypatch.setattr(vl, "parse", lambda values: calls.append(values) or "settings")
    monkeypatch.setattr(vl, "check_kvm", lambda settings: calls.append(settings))
    launcher = vl.build({"a": "1"})
    assert isinstance(launcher, vl.QemuLauncher) and launcher.settings == "settings"
    assert calls == [{"a": "1"}, "settings"]
    assert launcher.run is net.execute and launcher.chown is os.chown


def test_names_fit_systemd_and_interface_limits():
    assert vl.unit(15) == "engsys-vm-slot15.service"
    assert vl.account(15) == "engsys-vm-slot15"


def test_start_uses_the_image_it_is_given_and_requires_group_read(make, tmp_path):
    env = make()
    newer = tmp_path / "images" / "newer.qcow2"
    newer.write_bytes(b"new")
    env.readable[newer] = False
    with pytest.raises(OSError, match=f"engsys-vm cannot read {newer}"):
        env.launcher.start(0, "n", "c", 4096, 30, newer)
    assert env.shell.calls == []
    env.readable[newer] = True
    env.launcher.start(0, "n", "c", 4096, 30, newer)
    assert env.shell.calls[0][8] == str(newer)


def test_start_checks_readability_of_the_resolved_image(make, tmp_path):
    env = make()
    target = tmp_path / "private" / "real.qcow2"
    target.parent.mkdir()
    target.write_bytes(b"x")
    link = tmp_path / "images" / "current.qcow2"
    link.symlink_to(target)
    env.readable[target.resolve()] = False
    with pytest.raises(OSError, match="cannot read"):
        env.launcher.start(0, "n", "c", 4096, 30, link)
    assert env.shell.calls == []


def test_start_sets_the_slot_root_mode_despite_the_umask(make):
    env = make()
    old = os.umask(0o077)
    try:
        env.launcher.start(0, "n", "c", 4096, 30, env.image)
    finally:
        os.umask(old)
    assert oct(env.launcher.settings.root.stat().st_mode & 0o777) == "0o711"


def test_network_problems_checks_the_launchers_network(make):
    env = make(problems=["IPv4 forwarding is off."])
    assert env.launcher.network_problems() == ["IPv4 forwarding is off."]


def test_outcome_reads_how_the_unit_ended(make):
    env = make({(vl.SYSTEMCTL, "show"): (0, "oom-kill\n")})
    assert env.launcher.outcome(1) == "oom-kill"
    assert env.shell.calls[-1] == (
        vl.SYSTEMCTL,
        "show",
        "--property=Result",
        "--value",
        "engsys-vm-slot1.service",
    )
    # An unloaded unit shows success, and so does an empty answer.
    assert make({(vl.SYSTEMCTL, "show"): (0, "\n")}).launcher.outcome(1) == "success"
    with pytest.raises(OSError, match="result of engsys-vm-slot1.service is unknown: bus down"):
        make({(vl.SYSTEMCTL, "show"): (1, "", "bus down")}).launcher.outcome(1)


def test_active_and_stop_report_systemd_errors(make):
    for code in (0, 3, 4):
        assert make({(vl.SYSTEMCTL, "is-active"): (code, "")}).launcher.active(0) is (code == 0)
    env = make({(vl.SYSTEMCTL, "is-active"): (1, "", "bus down")})
    with pytest.raises(OSError, match="state of engsys-vm-slot0.service is unknown: bus down"):
        env.launcher.active(0)
    env = make(
        {(vl.SYSTEMCTL, "stop"): (1, "", "access denied"), (vl.SYSTEMCTL, "is-active"): (3, "")}
    )
    with pytest.raises(OSError, match="engsys-vm-slot0.service did not stop: access denied"):
        env.launcher.stop(0)
    assert len(env.shell.calls) == 1
    env = make(
        {(vl.SYSTEMCTL, "stop"): (5, "", "not loaded"), (vl.SYSTEMCTL, "is-active"): (4, "")}
    )
    env.launcher.stop(0)


def test_group_readable_needs_read_on_the_file_and_search_on_each_parent(tmp_path, monkeypatch):
    modes = {}

    def fake_stat(self, *args, **kwargs):
        mode, gid = modes.get(str(self), (0o755 | stat.S_IFDIR, 0))
        return SimpleNamespace(st_mode=mode, st_gid=gid)

    monkeypatch.setattr(vl.Path, "stat", fake_stat)
    image = vl.Path("/srv/vm/base.qcow2")
    modes[str(image)] = (0o640 | stat.S_IFREG, 990)
    assert vl.group_readable(image, 990)
    assert not vl.group_readable(image, 991)
    modes[str(image)] = (0o604 | stat.S_IFREG, 0)
    assert vl.group_readable(image, 991)
    modes[str(image)] = (0o600 | stat.S_IFREG, 990)
    assert not vl.group_readable(image, 990)
    modes[str(image)] = (0o640 | stat.S_IFREG, 990)
    modes["/srv/vm"] = (0o750 | stat.S_IFDIR, 0)
    assert not vl.group_readable(image, 990)
    modes["/srv/vm"] = (0o710 | stat.S_IFDIR, 990)
    assert vl.group_readable(image, 990)
    modes["/srv/vm"] = (0o701 | stat.S_IFDIR, 0)
    assert vl.group_readable(image, 990)

    def missing(self, *args, **kwargs):
        raise FileNotFoundError(str(self))

    monkeypatch.setattr(vl.Path, "stat", missing)
    assert not vl.group_readable(image, 990)


def test_image_paths_hidden_by_protect_home_are_refused(make, tmp_path, monkeypatch):
    assert vl.hidden(vl.Path("/home/ci/base.qcow2"))
    assert vl.hidden(vl.Path("/run/user/1000/x"))
    assert not vl.hidden(vl.Path("/srv/vm/base.qcow2"))
    link = tmp_path / "linked.qcow2"
    monkeypatch.setattr(vl.Path, "resolve", lambda self: vl.Path("/home/ci/base.qcow2"))
    assert vl.hidden(link)
    env = make()
    with pytest.raises(OSError, match="cannot read .* outside home"):
        env.launcher.start(0, "n", "c", 4096, 30, link)
    assert env.shell.calls == []


def test_stop_raises_when_the_tap_cannot_be_read(make):
    env = make({(vl.SYSTEMCTL, "is-active"): (3, ""), (net.IP, "link", "show"): (1, "", "busy")})
    with pytest.raises(net.NetworkError, match="could not be read: busy"):
        env.launcher.stop(0)


def test_start_gives_qemu_the_resolved_image_path(make, tmp_path):
    env = make()
    link = tmp_path / "current.qcow2"
    link.symlink_to(env.image)
    env.launcher.start(0, "n", "c", 4096, 30, link)
    assert env.shell.calls[0][8] == str(env.image.resolve())


def test_slot_root_stays_in_the_configured_directory(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (real / "base.qcow2").write_bytes(b"x")
    (tmp_path / "link").symlink_to(real)
    settings = vl.LaunchSettings(50000, 990, "engsys-vm", 2, tmp_path / "link" / "base.qcow2", None)
    assert settings.root == tmp_path / "link" / "slots"
    # A link on the slot path fails the storage check, even when root owns everything.
    real_lstat = Path.lstat

    def as_root(path):
        info = real_lstat(path)
        values = list(info)
        values[4] = 0
        values[0] &= ~0o022
        return os.stat_result(values)

    monkeypatch.setattr(Path, "lstat", as_root)
    vl.check_storage(real / "slots")
    with pytest.raises(OSError, match="only root can change"):
        vl.check_storage(settings.root)
