import hashlib
import io
import ipaddress
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from install import firewall
from install import install_common as common
from install import install_runner as runner
from install import prepare_host as host


@pytest.fixture
def pilot(tmp_path):
    return host.Pilot(
        tmp_path / "ci-data",
        "test-pilot",
        "test-runner",
        "test-runner",
        "test-admin",
        ipaddress.IPv4Network("10.99.0.0/24"),
        56,
        3072,
        4,
    )


def test_settings_only_accept_plain_unique_values(tmp_path):
    path = tmp_path / "settings"
    path.write_text("# settings\nENGSYS_VALUE=abc\nENGSYS_OPTIONAL=\n")
    path.chmod(0o600)
    assert common.settings(path) == {"ENGSYS_VALUE": "abc", "ENGSYS_OPTIONAL": ""}
    path.chmod(0o620)
    with pytest.raises(common.InstallError, match="owner-only"):
        common.settings(path)
    path.chmod(0o600)
    for text in (
        "ENGSYS_VALUE=$(whoami)",
        "ENGSYS_VALUE=x\nENGSYS_VALUE=y",
        "export ENGSYS_VALUE=x",
    ):
        path.write_text(text)
        with pytest.raises(
            common.InstallError,
            match="Invalid configuration assignment|Duplicate configuration key",
        ):
            common.settings(path)
    with pytest.raises(common.InstallError, match="Set a valid ENGSYS_TEST"):
        common.setting({}, "ENGSYS_TEST", ".+")


def test_sha256_is_exact(tmp_path):
    path = tmp_path / "asset"
    path.write_bytes(b"sample")
    common.verify(path, hashlib.sha256(b"sample").hexdigest())
    with pytest.raises(common.InstallError, match="SHA-256 verification failed for asset"):
        common.verify(path, hashlib.sha256(b"other").hexdigest())
    with pytest.raises(common.InstallError, match="require HTTPS"):
        common.download("http://example.invalid/asset", path)


@pytest.mark.parametrize(
    ("platform", "uid", "permitted"),
    [
        ("linux", 1000, True),
        ("linux2", 1, True),
        ("linux", 0, False),
        ("darwin", 1000, False),
    ],
)
def test_installers_require_unprivileged_linux_operator(monkeypatch, platform, uid, permitted):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    if permitted:
        common.guard_operator()
    else:
        with pytest.raises(common.InstallError, match="ordinary operator on Linux"):
            common.guard_operator()


def test_download_enforces_transport_and_optional_digest(tmp_path, monkeypatch):
    target = tmp_path / "asset"
    requests = []
    url = "https://example.invalid/release"
    data = b"verified binary"

    def open_url(actual_url, *, timeout):
        requests.append((actual_url, timeout))
        return io.BytesIO(data)

    def opener(handler):
        assert type(handler) is common.HttpsRedirects
        return SimpleNamespace(open=open_url)

    monkeypatch.setattr(common.urllib.request, "build_opener", opener)
    common.download(url, target)
    assert target.read_bytes() == data
    common.download(url, target, hashlib.sha256(data).hexdigest())
    with pytest.raises(common.InstallError, match="SHA-256 verification failed"):
        common.download(url, target, hashlib.sha256(b"invalid").hexdigest())
    assert requests == [(url, 60)] * 3


def test_redirects_check_scheme_before_reissuing_request():
    handler = common.HttpsRedirects()
    request = common.urllib.request.Request("https://example.invalid/release")
    body = io.BytesIO()
    headers = HTTPMessage()
    url = "https://downloads.example.invalid/release"
    assert handler.redirect_request(request, body, 302, "Found", headers, url).full_url == url
    for url in ("http://example.invalid", "file:///tmp/example"):
        with pytest.raises(common.InstallError, match="redirected away from HTTPS"):
            handler.redirect_request(request, body, 302, "Found", headers, url)


def test_command_elevates_arguments_without_shell_or_stdin_in_argv(monkeypatch):
    def run(argv, **options):
        assert argv == ("sudo", "--", "example", "arg with spaces")
        assert options == {
            "check": True,
            "text": True,
            "input": "input",
            "stdout": subprocess.PIPE,
        }
        return SimpleNamespace(stdout="result")

    monkeypatch.setattr(subprocess, "run", run)
    assert (
        common.command("example", "arg with spaces", sudo=True, capture=True, stdin="input")
        == "result"
    )


@pytest.fixture
def identities(pilot, monkeypatch, tmp_path):
    records = tmp_path / "identities"
    receipt = records / f"{pilot.service_user}.json"
    group = SimpleNamespace(gr_gid=302, gr_mem=[])
    user = SimpleNamespace(
        pw_name=pilot.service_user,
        pw_uid=303,
        pw_gid=302,
        pw_dir=str(pilot.mount),
        pw_shell="/usr/sbin/nologin",
    )
    state = SimpleNamespace(
        calls=[],
        groups={},
        users={},
        memberships=[302],
        owners={records: 0, receipt: 0},
        receipt=receipt,
        group=group,
        user=user,
    )

    def command(*args, sudo):
        assert sudo is True
        state.calls.append(args)
        match args[:2]:
            case ("groupadd", "--system"):
                state.groups[pilot.service_group] = group
            case ("useradd", "--system"):
                state.users[pilot.service_user] = user
            case ("install", "-d"):
                assert args[2:-1] == ("-m", "0755", "-o", "root", "-g", "root")
                directory = Path(args[-1])
                directory.mkdir(exist_ok=True)
                directory.chmod(0o755)
            case ("install", "-m"):
                assert args[2:-2] == ("0644", "-o", "root", "-g", "root")
                receipt = Path(args[-1])
                shutil.copyfile(args[-2], receipt)
                receipt.chmod(0o644)
            case _:
                pytest.fail(f"Unexpected command {args}")

    lstat = Path.lstat

    def lookup(path):
        info = lstat(path)
        return SimpleNamespace(st_uid=state.owners[path], st_mode=info.st_mode)

    monkeypatch.setattr(Path, "lstat", lookup)
    monkeypatch.setattr(common, "ACCOUNT_RECORDS", records)
    monkeypatch.setattr(common.grp, "getgrnam", state.groups.__getitem__)
    monkeypatch.setattr(common.pwd, "getpwnam", state.users.__getitem__)
    monkeypatch.setattr(common.pwd, "getpwall", lambda: list(state.users.values()))
    monkeypatch.setattr(os, "getgrouplist", lambda *_args: state.memberships)
    monkeypatch.setattr(common, "command", command)
    return state


def test_creates_and_reuses_dedicated_account(pilot, identities):
    assert not identities.calls
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert identities.calls[:2] == [
        ("groupadd", "--system", pilot.service_group),
        (
            "useradd",
            "--system",
            "--gid",
            "test-runner",
            "--home-dir",
            str(pilot.mount),
            "--shell",
            "/usr/sbin/nologin",
            "--no-create-home",
            pilot.service_user,
        ),
    ]
    assert len(identities.calls) == 4
    assert json.loads(identities.receipt.read_text()) == {
        "user": pilot.service_user,
        "group": pilot.service_group,
        "uid": 303,
        "gid": 302,
        "home": str(pilot.mount),
    }
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert len(identities.calls) == 4


@pytest.mark.parametrize(
    ("existing_group", "existing_user", "message"),
    [
        (True, False, "identity is partial"),
        (False, True, "identity is partial"),
        (True, True, "not provisioned by engsys"),
    ],
)
def test_refuses_to_adopt_an_unrecorded_identity(
    pilot, identities, existing_group, existing_user, message
):
    if existing_group:
        identities.groups[pilot.service_group] = identities.group
    if existing_user:
        identities.users[pilot.service_user] = identities.user
    with pytest.raises(common.InstallError, match=message):
        common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert not identities.calls


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("user", "pw_uid", 0),
        ("group", "gr_gid", 0),
        ("user", "pw_gid", 456),
        ("user", "pw_dir", "/other"),
        ("user", "pw_shell", "/bin/bash"),
        ("group", "gr_mem", ["someone-else"]),
    ],
)
def test_refuses_to_reuse_an_identity_with_drift(pilot, identities, target, field, value):
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    setattr(getattr(identities, target), field, value)
    with pytest.raises(common.InstallError, match="do not match"):
        common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert len(identities.calls) == 4


@pytest.mark.parametrize("primary", [True, False])
def test_refuses_to_reuse_a_shared_or_privileged_identity(pilot, identities, primary):
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    if primary:
        identities.users["other"] = SimpleNamespace(pw_name="other", pw_gid=302)
    else:
        identities.memberships.append(456)
    with pytest.raises(common.InstallError, match="do not match"):
        common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert len(identities.calls) == 4


@pytest.mark.parametrize(
    "damage", ["owner", "directory-owner", "mode", "directory-mode", "id", "link"]
)
def test_refuses_to_reuse_an_untrusted_identity_record(pilot, identities, damage):
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    receipt = identities.receipt
    match damage:
        case "owner":
            identities.owners[receipt] = 303
        case "directory-owner":
            identities.owners[receipt.parent] = 303
        case "mode":
            receipt.chmod(stat.S_IRUSR | stat.S_IWGRP)
        case "directory-mode":
            receipt.parent.chmod(0o775)
        case "id":
            identities.user.pw_uid = 304
        case "link":
            target = receipt.with_suffix(".old")
            receipt.rename(target)
            receipt.symlink_to(target)
    with pytest.raises(common.InstallError, match="record does not match"):
        common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert len(identities.calls) == 4


def test_command_without_sudo_returns_no_stdout(monkeypatch):
    def run(argv, **options):
        assert argv == ("example", "argument")
        assert options == {"check": True, "text": True, "input": None, "stdout": None}
        return SimpleNamespace(stdout=None)

    monkeypatch.setattr(subprocess, "run", run)
    assert common.command("example", "argument") == ""


def test_storage_requires_new_mount_and_matching_uuid(pilot, monkeypatch):
    info = {
        "target": str(pilot.mount),
        "source": "/dev/test",
        "fstype": "ext4",
        "options": "rw",
        "uuid": "known",
    }
    monkeypatch.setattr(host, "command", lambda *_args, **_kw: json.dumps({"filesystems": [info]}))
    original = Path.stat

    def stat(path, *args, **kwargs):
        return (
            SimpleNamespace(st_dev=902, st_uid=0, st_mode=0o755)
            if path == pilot.mount
            else original(path, *args, **kwargs)
        )

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(host.shutil, "disk_usage", lambda _path: SimpleNamespace(free=128 << 30))
    assert host.require_storage(pilot, "known") == "/dev/test"
    with pytest.raises(common.InstallError, match="does not match"):
        host.require_storage(pilot, "different")
    info["options"] = "ro"
    with pytest.raises(common.InstallError, match="writable ext4"):
        host.require_storage(pilot)
    info["options"] = "rw"
    monkeypatch.setattr(Path, "stat", original)
    pilot.mount.mkdir()
    with pytest.raises(common.InstallError, match="writable ext4"):
        host.require_storage(pilot)


def test_route_overlap_and_generated_network_guards(pilot, monkeypatch):
    routes = [
        {"dst": "default", "dev": "eth0"},
        {"dst": "203.0.113.0/24", "dev": "lan0"},
    ]

    def routing_command(*args, **options):
        assert args == ("ip", "-j", "-4", "route", "show", "table", "main")
        assert options == {"capture": True}
        return json.dumps(routes)

    routes.append({"dst": "10.99.0.0/24", "dev": "br-test-pilot"})
    monkeypatch.setattr(host, "command", routing_command)
    uplink, blocked = host.host_routes(pilot)
    assert uplink == "eth0" and "203.0.113.0/24" in blocked
    rules, ipv6 = json.loads(host.firewall_policy(pilot, uplink, blocked))
    assert "-A eg-test-pilot-forward -i br-test-pilot -d 203.0.113.0/24 -j DROP" in rules
    assert "-A eg-test-pilot-forward -o br-test-pilot -j DROP" in ipv6
    with pytest.raises(ValueError, match="safely"):
        host.firewall_policy(pilot, 'bad"name', blocked)
    routes.append({"dst": "10.99.0.0/24", "dev": "lan0"})
    with pytest.raises(common.InstallError, match="overlaps"):
        host.host_routes(pilot)
    xml = ElementTree.fromstring(host.network_xml(pilot))
    assert xml.find("./ip/dhcp/host").attrib["ip"] == "10.99.0.10"
    assert xml.find("./forward").attrib["mode"] == "nat"
    assert xml.find("./bridge").attrib == {"name": "br-test-pilot", "stp": "on", "delay": "0"}
    assert xml.find("./ip").attrib == {"address": "10.99.0.1", "prefix": "24"}
    assert xml.find("./ip/dhcp/host").attrib == {
        "name": "test-pilot",
        "ip": "10.99.0.10",
        "mac": host.guest_mac("test-pilot"),
    }
    assert xml.findtext("./name") == "test-pilot"


def test_mac_is_stable_and_uses_the_qemu_prefix():
    assert host.guest_mac("pilot-a") == "52:54:00:16:88:2e"
    assert host.guest_mac("pilot-b") == "52:54:00:be:4e:fb"


def test_cloud_config_has_only_authorized_operator_and_guest_marker(pilot):
    source = host.lock_down_guest(pilot, "ssh-ed25519 YWJj test-comment")
    assert "ssh_pwauth: false" in source and "disable_root: true" in source
    assert '"ssh-ed25519 YWJj"' in source and "test-comment" not in source
    assert "path: /etc/engsys/pilot-guest" in source and "content: test-pilot" in source
    assert "hostname: test-pilot" in source and "name: test-admin" in source
    assert "owner: root:root" in source and "permissions: '0644'" in source
    assert "lock_passwd: true" in source and "shell: /bin/bash" in source
    assert "sudo: 'ALL=(ALL) NOPASSWD:ALL'" in source
    with pytest.raises(common.InstallError, match="public key"):
        host.lock_down_guest(pilot, "ssh-ed25519 YWJj\nnew line")


def test_prepare_checks_firewall_before_starting_network_or_vm(pilot, tmp_path, monkeypatch):
    observed, accounts, mounts = [], [], []
    stage = tmp_path / "staging"
    stage.mkdir()

    def command(*args, **options):
        observed.append((args, options))
        if args == ("virt-install", "--osinfo", "list"):
            return "ubuntu22.04\nubuntu24.04\n"
        if args[:2] == ("systemctl", "list-units"):
            return "libvirtd.service loaded active running\n"
        return ""

    monkeypatch.setattr(host, "command", command)
    monkeypatch.setattr(host, "cloud_image", lambda directory: directory / "verified-image")
    monkeypatch.setattr(host, "initialize_account", lambda *args: accounts.append(args))
    monkeypatch.setattr(host, "require_storage", lambda *args: mounts.append(args))
    host.prepare(pilot, "ssh-ed25519 YWJj", "eth0", ("10.0.0.0/8",), stage, TEST_DISK_UUID)
    home, guest = pilot.mount / "service-home", pilot.mount / "test-pilot"
    disk, seed = guest / "root.qcow2", guest / "seed.iso"
    assert accounts == [("test-runner", "test-runner", home)]
    assert mounts == [(pilot, TEST_DISK_UUID)]
    assert observed[0] == (("sudo", "-v"), {})
    elevated = {"sudo": True}
    inventory = elevated | {"capture": True}
    assert observed[1:] == [
        (("apt-get", "update"), elevated),
        (("apt-get", "install", "-y", *host.PACKAGES), elevated),
        (("/usr/bin/python3", "-c", host.KVM_PROBE), elevated),
        (("virt-install", "--osinfo", "list"), {"capture": True}),
        (("virsh", "-c", "qemu:///system", "list", "--all", "--name"), inventory),
        (("virsh", "-c", "qemu:///system", "net-list", "--all", "--name"), inventory),
        (("install", "-d", "-m", "0755", "/etc/engsys", "/etc/libvirt/hooks/qemu.d"), elevated),
        (
            (
                "install",
                "-m",
                "0644",
                str(stage / "firewall.json"),
                "/etc/engsys/test-pilot.firewall.json",
            ),
            elevated,
        ),
        (
            (
                "install",
                "-m",
                "0755",
                str(Path(firewall.__file__).resolve()),
                "/etc/libvirt/hooks/qemu.d/50-engsys-test-pilot",
            ),
            elevated,
        ),
        (
            (
                "/etc/libvirt/hooks/qemu.d/50-engsys-test-pilot",
                "test-pilot",
                "validate",
                "begin",
                "-",
            ),
            elevated,
        ),
        (
            (
                "systemctl",
                "list-units",
                "--type=service",
                "--state=active",
                "--plain",
                "--no-legend",
                "libvirtd.service",
                "virtqemud.service",
            ),
            {"capture": True},
        ),
        (("systemctl", "try-restart", "libvirtd.service"), elevated),
        (
            ("install", "-d", "-m", "0750", "-o", "test-runner", "-g", "test-runner", str(home)),
            elevated,
        ),
        (("install", "-d", "-m", "0755", str(guest)), elevated),
        (
            ("qemu-img", "convert", "-O", "qcow2", str(stage / "verified-image"), str(disk)),
            elevated,
        ),
        (("qemu-img", "resize", str(disk), "56G"), elevated),
        (
            ("cloud-localds", str(seed), str(stage / "user-data"), str(stage / "meta-data")),
            elevated,
        ),
        (("virsh", "-c", "qemu:///system", "net-define", str(stage / "network.xml")), elevated),
        (("virsh", "-c", "qemu:///system", "net-start", "test-pilot"), elevated),
        (
            (
                "virt-install",
                "--connect",
                "qemu:///system",
                "--name",
                "test-pilot",
                "--virt-type",
                "kvm",
                "--memory",
                "3072",
                "--vcpus",
                "4",
                "--osinfo",
                "ubuntu24.04",
                "--import",
                "--graphics",
                "none",
                "--noautoconsole",
                "--disk",
                f"path={disk},format=qcow2,bus=virtio",
                "--disk",
                f"path={seed},device=cdrom,readonly=on",
                "--network",
                f"network=test-pilot,model=virtio,mac={host.guest_mac('test-pilot')}",
            ),
            elevated,
        ),
    ]
    assert (
        stage / "meta-data"
    ).read_text() == "instance-id: test-pilot\nlocal-hostname: test-pilot\n"
    assert "ssh-ed25519 YWJj" in (stage / "user-data").read_text()


def test_guest_marker_rejects_absent_or_writable_file(tmp_path):
    marker = tmp_path / "guest"
    with pytest.raises(common.InstallError, match="isolated pilot guest"):
        runner.require_guest("pilot", marker)
    marker.write_text("pilot\n")
    marker.chmod(0o666)
    with pytest.raises(common.InstallError, match="root-owned"):
        runner.require_guest("pilot", marker)


def test_guest_service_uses_unprivileged_identity_and_native_log_rotation(tmp_path):
    service = runner.runner_service("ci-user", "ci-group", tmp_path, 7, (9 << 20) + 1)
    assert service.splitlines() == [
        "[Unit]",
        "Description=Isolated engsys GitHub Actions runner",
        "After=network-online.target",
        "Wants=network-online.target",
        "ConditionPathExists=/etc/engsys/pilot-guest",
        "",
        "[Service]",
        "User=ci-user",
        "Group=ci-group",
        f"WorkingDirectory={tmp_path}",
        f"ExecStart={tmp_path}/bin/runsvc.sh",
        f"Environment=HOME={tmp_path}/_work/_home",
        "Environment=PATH=/usr/local/bin:/usr/bin:/bin",
        "Environment=RUNNER_LOGSIZE=10",
        "Environment=WORKER_LOGSIZE=10",
        "Environment=RUNNER_LOGRETENTION=7",
        "Environment=WORKER_LOGRETENTION=7",
        "LogNamespace=engsys",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "PrivateDevices=true",
        "ProtectHome=true",
        "ProtectSystem=strict",
        f"ReadWritePaths={tmp_path}/_work {tmp_path}/_diag",
        "UMask=0077",
        "Restart=on-failure",
        "RestartSec=10s",
        "KillMode=mixed",
        "TimeoutStopSec=90s",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ]


def test_guest_install_keeps_registration_token_out_of_arguments(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()
    temp_asset = tmp_path / "gitleaks"
    temp_asset.write_bytes(b"test asset")
    token = "operator_test_token"
    observed, downloads, accounts = [], [], []

    def download(url, path, expected):
        downloads.append((url, path, expected))
        if expected == runner.GITLEAKS_SHA256:
            with tarfile.open(path, "w:gz") as output:
                output.add(temp_asset, arcname="gitleaks")
        else:
            assert expected == runner.RUNNER_SHA256
            path.touch()

    def command(*args, **options):
        assert all(token not in arg for arg in args)
        observed.append((args, options))
        return runner.GITLEAKS_VERSION + "\n" if args[-1] == "version" else ""

    monkeypatch.setattr(runner, "download", download)
    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner.getpass, "getpass", lambda _prompt: token)
    monkeypatch.setattr(runner, "initialize_account", lambda *args: accounts.append(args))
    runner.install(
        staging,
        "pilot",
        "ci",
        "ci",
        tmp_path / "home",
        "example/project",
        "example-ci",
        7,
        10485760,
        5,
    )
    home = tmp_path / "home"
    archive = staging / "actions-runner.tar.gz"
    journal_dir = "/etc/systemd/journald@engsys.conf.d"
    elevated = {"sudo": True}
    assert downloads == [
        (
            f"https://github.com/actions/runner/releases/download/v{runner.RUNNER_VERSION}/"
            f"actions-runner-linux-x64-{runner.RUNNER_VERSION}.tar.gz",
            archive,
            runner.RUNNER_SHA256,
        ),
        (
            f"https://github.com/gitleaks/gitleaks/releases/download/v{runner.GITLEAKS_VERSION}/"
            f"gitleaks_{runner.GITLEAKS_VERSION}_linux_x64.tar.gz",
            staging / "gitleaks.tar.gz",
            runner.GITLEAKS_SHA256,
        ),
    ]
    assert accounts == [("ci", "ci", home)]
    assert staging.stat().st_mode & 0o777 == 0o711
    assert archive.stat().st_mode & 0o777 == 0o644
    assert (staging / "gitleaks").read_bytes() == b"test asset"
    assert (staging / "retention.conf").read_text() == (
        "[Journal]\nSystemMaxUse=62914560\nRuntimeMaxUse=62914560\nMaxRetentionSec=7day\n"
    )
    assert observed == [
        (("sudo", "-v"), {}),
        (("apt-get", "update"), elevated),
        (
            (
                "apt-get",
                "install",
                "-y",
                "ca-certificates",
                "git",
                "libicu74",
                "libssl3t64",
                "libkrb5-3",
                "zlib1g",
            ),
            elevated,
        ),
        (("install", "-m", "0755", str(staging / "gitleaks"), "/usr/local/bin/gitleaks"), elevated),
        (("/usr/local/bin/gitleaks", "version"), {"capture": True}),
        (("install", "-d", "-m", "0750", "-o", "ci", "-g", "ci", str(home)), elevated),
        (
            (
                "sudo",
                "-u",
                "ci",
                "-H",
                "--",
                "/usr/bin/python3",
                "-c",
                runner.EXTRACT,
                str(archive),
                str(home),
            ),
            {},
        ),
        (
            (
                "sudo",
                "-u",
                "ci",
                "-H",
                "--",
                "/usr/bin/python3",
                "-c",
                runner.REGISTER,
                str(home),
                "--url",
                "https://github.com/example/project",
                "--name",
                "pilot",
                "--no-default-labels",
                "--labels",
                "example-ci",
                "--work",
                "_work",
            ),
            {"stdin": token},
        ),
        (("chown", "-R", "--no-dereference", "root:ci", str(home)), elevated),
        (("chmod", "-R", "g=rX,o=", str(home)), elevated),
        (
            (
                "install",
                "-d",
                "-m",
                "0700",
                "-o",
                "ci",
                "-g",
                "ci",
                str(home / "_work"),
                str(home / "_work" / "_home"),
                str(home / "_diag"),
            ),
            elevated,
        ),
        (("chown", "-R", "--no-dereference", "ci:ci", str(home / "_diag")), elevated),
        (("install", "-d", "-m", "0755", journal_dir), elevated),
        (
            (
                "install",
                "-m",
                "0644",
                str(staging / "retention.conf"),
                journal_dir + "/retention.conf",
            ),
            elevated,
        ),
        (
            (
                "install",
                "-m",
                "0644",
                str(staging / "engsys-runner.service"),
                "/etc/systemd/system/engsys-runner.service",
            ),
            elevated,
        ),
        (("systemctl", "daemon-reload"), elevated),
        (("systemctl", "enable", "--now", "engsys-runner.service"), elevated),
        (("systemctl", "is-active", "engsys-runner.service"), elevated),
    ]


def test_guest_cli_stops_before_registering_on_host(tmp_path, monkeypatch, capsys):
    path = tmp_path / "pilot.env"
    path.write_text("ENGSYS_GUEST_NAME=pilot\n")
    path.chmod(0o600)
    monkeypatch.setattr(sys, "argv", ["install_runner.py", "--env-file", str(path), "--apply"])
    monkeypatch.setattr(runner, "guard_operator", lambda: None)
    monkeypatch.setattr(
        runner,
        "require_guest",
        lambda _name: (_ for _ in ()).throw(common.InstallError("wrong host")),
    )
    assert runner.main() == 1
    assert "wrong host" in capsys.readouterr().err


@pytest.fixture
def pilot_env(tmp_path):
    env = tmp_path / "example.env"
    env.write_text(
        "ENGSYS_DATA_MOUNT=/srv/example-ci\n"
        "ENGSYS_GUEST_NAME=test-pilot\n"
        "ENGSYS_RUNNER_USER=test-runner\n"
        "ENGSYS_RUNNER_GROUP=runner-group\n"
        "ENGSYS_GUEST_ADMIN=test-admin\n"
        "ENGSYS_GUEST_SUBNET=10.99.0.0/24\n"
        "ENGSYS_GUEST_DISK_GIB=56\n"
        "ENGSYS_GUEST_MEMORY_MIB=3072\n"
        "ENGSYS_GUEST_VCPUS=4\n"
        "ENGSYS_GUEST_RUNNER_HOME=/var/lib/example-ci\n"
        "ENGSYS_GITHUB_REPOSITORY=example/project\n"
        "ENGSYS_RUNNER_NAME=example-runner\n"
        "ENGSYS_RUNNER_LABEL=engsys-example-ci\n"
        "ENGSYS_LOG_RETENTION_DAYS=7\n"
        "ENGSYS_LOG_MAX_BYTES=10485760\n"
        "ENGSYS_LOG_BACKUP_COUNT=5\n"
    )
    env.chmod(0o600)
    return env


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ("/srv/example-ci", "/srv/../elsewhere", "ENGSYS_DATA_MOUNT"),
        ("10.99.0.0/24", "203.0.113.0/24", "private /24"),
        ("test-admin", "test-runner", "distinct non-root"),
        ("test-admin", "root", "distinct non-root"),
        ("ENGSYS_RUNNER_USER=test-runner", "ENGSYS_RUNNER_USER=root", "distinct non-root"),
        ("ENGSYS_GUEST_VCPUS=4", "ENGSYS_GUEST_VCPUS=0", "ENGSYS_GUEST_VCPUS"),
    ],
)
def test_host_configuration_rejects_unsafe_values(pilot_env, before, after, message):
    pilot_env.write_text(pilot_env.read_text().replace(before, after))
    with pytest.raises(common.InstallError, match=message):
        host.load(pilot_env)


def test_host_configuration_loads_every_setting(pilot_env):
    assert host.load(pilot_env) == host.Pilot(
        Path("/srv/example-ci"),
        "test-pilot",
        "test-runner",
        "runner-group",
        "test-admin",
        ipaddress.IPv4Network("10.99.0.0/24"),
        56,
        3072,
        4,
    )


@pytest.fixture
def host_cli(pilot_env, pilot, monkeypatch):
    monkeypatch.setattr(host, "guard_operator", lambda: None)
    monkeypatch.setattr(host, "require_ubuntu", lambda *versions: versions == ("24.04", "26.04"))
    monkeypatch.setattr(host, "load", lambda path: pilot if path == pilot_env else None)
    monkeypatch.setattr(host.platform, "machine", lambda: "x86_64")
    original = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: path == Path("/dev/kvm") or original(path))
    blocked = ("10.0.0.0/8",)
    events = []
    monkeypatch.setattr(
        host, "require_storage", lambda config, uuid: events.append((config, uuid)) or "/dev/test"
    )
    monkeypatch.setattr(host, "host_routes", lambda config: ("eth0", blocked))
    monkeypatch.setattr(host, "prepare", lambda *args: events.append(args))

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["prepare_host.py", "--env-file", str(pilot_env), *args])
        return host.main()

    return invoke, events, blocked


TEST_DISK_UUID = "01234567-abcd-4321-8134-987654321abc"


def test_host_cli_preview_and_apply(host_cli, pilot, tmp_path, capsys):
    invoke, events, blocked = host_cli
    assert invoke() == 0 and events == [(pilot, None)]
    assert f"{pilot.mount}: /dev/test; guest test-pilot: 10.99.0.10, 4 vCPU, 3072 MiB, 56 GiB" in (
        capsys.readouterr().out
    )
    assert invoke("--apply") == 1
    assert "ext4 filesystem UUID" in capsys.readouterr().err
    args = ("--apply", "--disk-uuid", TEST_DISK_UUID)
    assert invoke(*args) == 1
    assert "--ssh-public-key" in capsys.readouterr().err
    key = tmp_path / "operator.pub"
    key.write_text("ssh-ed25519 YWJj\n")
    assert invoke(*args, "--ssh-public-key", str(key)) == 0
    assert events[-2] == (pilot, TEST_DISK_UUID)
    assert events[-1][:4] == (pilot, "ssh-ed25519 YWJj", "eth0", blocked)
    assert events[-1][4].name.startswith("engsys-install-")
    assert not events[-1][4].exists() and events[-1][5] == TEST_DISK_UUID


@pytest.mark.parametrize("already_active", [False, True])
def test_host_cli_resume_checks_policy_then_starts_stopped_objects(
    host_cli, pilot, already_active, monkeypatch, capsys
):
    invoke, events, blocked = host_cli
    args = ("--resume", "--disk-uuid", TEST_DISK_UUID)
    calls = []

    def command(*args, **options):
        calls.append((args, options))
        return (
            ("foreign\n" + (pilot.name + "\n" if already_active else ""))
            if options.get("capture")
            else ""
        )

    monkeypatch.setattr(host, "command", command)
    pilot.directory.mkdir(parents=True)
    monkeypatch.setattr(firewall, "POLICY_DIRECTORY", pilot.directory)
    policy = firewall.policy_path(pilot.name)
    assert invoke(*args) == 1 and not calls
    policy.write_text("modified\n")
    assert invoke(*args) == 1 and not calls
    assert "Saved firewall rules" in capsys.readouterr().err
    policy.write_text(host.firewall_policy(pilot, "eth0", blocked))
    assert invoke(*args) == 0
    assert events == [(pilot, TEST_DISK_UUID)] * 3
    assert calls[0] == (
        ("/etc/libvirt/hooks/qemu.d/50-engsys-test-pilot", "test-pilot", "validate", "begin", "-"),
        {"sudo": True},
    )
    assert calls[1] == (
        ("virsh", "-c", "qemu:///system", "net-list", "--name"),
        {"sudo": True, "capture": True},
    )
    if already_active:
        assert calls.pop() == (
            (
                "/etc/libvirt/hooks/qemu.d/50-engsys-test-pilot",
                "test-pilot",
                "prepare",
                "begin",
                "-",
            ),
            {"sudo": True},
        )
    names = [argv[3] for argv, _ in calls[1:]]
    assert names == (
        ["net-list", "list"] if already_active else ["net-list", "net-start", "list", "start"]
    )


def test_cloud_image_requires_matching_signed_manifest(tmp_path, monkeypatch):
    files = []
    calls = []
    digest = "0123456789abcdef" * 4
    checksum = f"{digest}  other.img\n{digest} *{host.IMAGE_NAME}\n"

    def download(url, path, expected=None):
        files.append((url, path, expected))
        if path.name == "SHA256SUMS":
            path.write_text(checksum)

    monkeypatch.setattr(host, "download", download)
    monkeypatch.setattr(host, "command", lambda *args: calls.append(args))
    assert host.cloud_image(tmp_path) == tmp_path / host.IMAGE_NAME
    assert files == [
        (host.IMAGE_ROOT + "SHA256SUMS", tmp_path / "SHA256SUMS", None),
        (host.IMAGE_ROOT + "SHA256SUMS.gpg", tmp_path / "SHA256SUMS.gpg", None),
        (host.IMAGE_ROOT + host.IMAGE_NAME, tmp_path / host.IMAGE_NAME, digest),
    ]
    assert calls == [
        (
            "gpgv",
            "--keyring",
            "/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg",
            str(tmp_path / "SHA256SUMS.gpg"),
            str(tmp_path / "SHA256SUMS"),
        )
    ]
    checksum = f"junk\n{digest}  other.img\n"
    with pytest.raises(common.InstallError, match="No signed checksum"):
        host.cloud_image(tmp_path)


@pytest.fixture
def guest_cli(pilot_env, monkeypatch):
    monkeypatch.setattr(runner, "guard_operator", lambda: None)
    monkeypatch.setattr(runner, "require_ubuntu", lambda *versions: versions == ("24.04",))
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runner, "require_guest", lambda name: name == "test-pilot")
    resolve = Path.resolve
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda path, *args, **kwargs: (
            path if path == Path("/var/lib/example-ci") else resolve(path, *args, **kwargs)
        ),
    )
    calls = []
    monkeypatch.setattr(runner, "install", lambda *args: calls.append(args))

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["install_runner.py", "--env-file", str(pilot_env), *args])
        return runner.main()

    return invoke, calls


def test_guest_preview_and_interactive_registration(guest_cli, monkeypatch, capsys):
    invoke, calls = guest_cli
    assert invoke() == 0 and not calls
    assert (
        "Pilot guest test-pilot: runner example-runner, repository example/project, "
        "label engsys-example-ci, home /var/lib/example-ci."
    ) in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert invoke("--apply") == 1 and not calls
    assert "interactive guest login" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert invoke("--apply") == 0
    assert len(calls) == 1 and calls[0][0].name.startswith("engsys-guest-install-")
    assert calls[0][1:] == (
        "example-runner",
        "test-runner",
        "runner-group",
        Path("/var/lib/example-ci"),
        "example/project",
        "engsys-example-ci",
        7,
        10485760,
        5,
    )


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ("engsys-example-ci", "self-hosted", "dedicated runner label"),
        ("/var/lib/example-ci", "/opt/runner", "ENGSYS_GUEST_RUNNER_HOME"),
        ("ENGSYS_RUNNER_USER=test-runner", "ENGSYS_RUNNER_USER=root", "non-root"),
        ("ENGSYS_RUNNER_GROUP=runner-group", "ENGSYS_RUNNER_GROUP=root", "non-root"),
        ("/var/lib/example-ci", "/var/lib/../example-ci", "ENGSYS_GUEST_RUNNER_HOME"),
    ],
)
def test_guest_rejects_unsafe_configuration(guest_cli, pilot_env, before, after, message, capsys):
    pilot_env.write_text(pilot_env.read_text().replace(before, after))
    invoke, calls = guest_cli
    assert invoke() == 1 and not calls
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "release",
    [
        {"ID": "ubuntu", "VERSION_ID": "22.04"},
        {"ID": "debian", "VERSION_ID": "24.04"},
        {"ID": "ubuntu"},
    ],
)
def test_release_validation_rejects_unsupported_hosts(release, monkeypatch):
    monkeypatch.setattr(common.platform, "freedesktop_os_release", lambda: release)
    with pytest.raises(common.InstallError, match=r"Ubuntu 24\.04, 26\.04"):
        common.require_ubuntu("24.04", "26.04")


@pytest.mark.parametrize("version", ("24.04", "26.04"))
def test_release_validation_accepts_supported_hosts(version, monkeypatch):
    monkeypatch.setattr(
        common.platform, "freedesktop_os_release", lambda: {"ID": "ubuntu", "VERSION_ID": version}
    )
    common.require_ubuntu("24.04", "26.04")


@pytest.mark.parametrize(
    ("changes", "device", "uid", "mode", "free", "failure"),
    [
        ({"target": "/srv/wrong"}, 902, 0, 0o755, 128, "writable ext4"),
        ({"fstype": "xfs"}, 902, 0, 0o755, 128, "writable ext4"),
        ({"source": "volume"}, 902, 0, 0o755, 128, "writable ext4"),
        ({}, 902, 1000, 0o755, 128, "root-owned"),
        ({}, 902, 0, 0o775, 128, "root-owned"),
        ({}, 902, 0, 0o757, 128, "root-owned"),
        ({}, 902, 0, 0o755, 63, "too small"),
        ({}, 902, 0, 0o755, 64, None),
    ],
)
def test_storage_check_rejects_each_unsafe_mount(
    pilot, monkeypatch, changes, device, uid, mode, free, failure
):
    mount = {
        "target": str(pilot.mount),
        "source": "/dev/example",
        "fstype": "ext4",
        "options": "rw,nodev,nosuid",
        "uuid": TEST_DISK_UUID,
    } | changes

    def find_mount(*args, **options):
        assert args == (
            "findmnt",
            "--json",
            "--mountpoint",
            str(pilot.mount),
            "--output",
            "TARGET,SOURCE,FSTYPE,OPTIONS,UUID",
        )
        assert options == {"capture": True}
        return json.dumps({"filesystems": [mount]})

    original = Path.stat
    monkeypatch.setattr(
        Path,
        "stat",
        lambda path, *args, **kwargs: (
            SimpleNamespace(st_dev=device, st_uid=uid, st_mode=mode)
            if path == pilot.mount
            else original(path, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(host, "command", find_mount)
    monkeypatch.setattr(host.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free << 30))
    if failure:
        with pytest.raises(common.InstallError, match=failure):
            host.require_storage(pilot, TEST_DISK_UUID)
    else:
        assert host.require_storage(pilot, TEST_DISK_UUID) == "/dev/example"


def test_route_selection_refuses_ambiguous_uplinks(pilot, monkeypatch):
    routes = [
        {"dst": "default", "dev": "eth0"},
        {"dst": "default", "dev": "eth1"},
    ]
    monkeypatch.setattr(host, "command", lambda *args, **kwargs: json.dumps(routes))
    with pytest.raises(common.InstallError, match="exactly one IPv4"):
        host.host_routes(pilot)
    routes.clear()
    with pytest.raises(common.InstallError, match="exactly one IPv4"):
        host.host_routes(pilot)
