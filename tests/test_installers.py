import hashlib
import ipaddress
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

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
    path.write_text("# settings\nENGSYS_VALUE=abc\n")
    assert common.settings(path) == {"ENGSYS_VALUE": "abc"}
    for text in (
        "ENGSYS_VALUE=$(whoami)",
        "ENGSYS_VALUE=x\nENGSYS_VALUE=y",
        "export ENGSYS_VALUE=x",
    ):
        path.write_text(text)
        with pytest.raises(common.InstallError, match="Invalid or duplicate"):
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


def test_account_creation_and_privilege_guard(pilot, monkeypatch):
    calls = []
    entry = SimpleNamespace(gr_gid=302)
    account = SimpleNamespace(
        pw_uid=303, pw_gid=302, pw_dir=str(pilot.mount), pw_shell="/usr/sbin/nologin"
    )

    def group(name):
        if not any(args[0] == "groupadd" for args in calls):
            raise KeyError(name)
        return entry

    def user(name):
        if not any(args[0] == "useradd" for args in calls):
            raise KeyError(name)
        return account

    def command(*args, sudo):
        assert sudo is True
        calls.append(args)

    monkeypatch.setattr(common.grp, "getgrnam", group)
    monkeypatch.setattr(common.pwd, "getpwnam", user)
    monkeypatch.setattr(common, "command", command)
    monkeypatch.setattr(common.os, "getgrouplist", lambda *_args: [302])
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    assert calls[0] == ("groupadd", "--system", pilot.service_group)
    assert calls[1][-3:] == (
        "/usr/sbin/nologin",
        "--no-create-home",
        pilot.service_user,
    )
    monkeypatch.setattr(common.os, "getgrouplist", lambda *_args: [302, 998])
    with pytest.raises(common.InstallError, match="dedicated service identity"):
        common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)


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
            SimpleNamespace(st_dev=902) if path == pilot.mount else original(path, *args, **kwargs)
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
    monkeypatch.setattr(host, "command", lambda *_args, **_kw: json.dumps(routes))
    uplink, blocked = host.host_routes(pilot)
    assert uplink == "eth0" and "203.0.113.0/24" in blocked
    rules = host.firewall(pilot, uplink, blocked)
    assert 'iifname "br-test-pilot" meta nfproto ipv6 drop' in rules
    assert 'iifname "br-test-pilot" oifname != "eth0" drop' in rules
    assert "tcp dport { 80, 443 } accept" in rules
    assert 'oifname "br-test-pilot" drop' in rules
    with pytest.raises(common.InstallError, match="safely"):
        host.firewall(pilot, 'bad"name', blocked)
    routes.append({"dst": "10.99.0.0/24", "dev": "lan0"})
    with pytest.raises(common.InstallError, match="overlaps"):
        host.host_routes(pilot)
    xml = ElementTree.fromstring(host.network_xml(pilot))
    assert xml.find("./ip/dhcp/host").attrib["ip"] == "10.99.0.10"
    assert xml.find("./forward").attrib["mode"] == "nat"


def test_cloud_config_has_only_authorized_operator_and_guest_marker(pilot):
    source = host.lock_down_guest(pilot, "ssh-ed25519 YWJj test-comment")
    assert "ssh_pwauth: false" in source and "disable_root: true" in source
    assert '"ssh-ed25519 YWJj"' in source and "test-comment" not in source
    assert "path: /etc/engsys/pilot-guest" in source and "content: test-pilot" in source
    with pytest.raises(common.InstallError, match="public key"):
        host.lock_down_guest(pilot, "ssh-ed25519 YWJj\nnew line")


def test_prepare_checks_firewall_before_starting_network_or_vm(pilot, tmp_path, monkeypatch):
    observed, accounts = [], []
    stage = tmp_path / "staging"
    stage.mkdir()

    def command(*args, **options):
        observed.append((args, options))
        return ""

    monkeypatch.setattr(host, "command", command)
    monkeypatch.setattr(host, "cloud_image", lambda directory: directory / "verified-image")
    monkeypatch.setattr(host, "initialize_account", lambda *args: accounts.append(args))
    host.prepare(pilot, "ssh-ed25519 YWJj", "eth0", ("10.0.0.0/8",), stage)
    home, guest = pilot.mount / "service-home", pilot.mount / "test-pilot"
    disk, seed = guest / "root.qcow2", guest / "seed.iso"
    assert accounts == [("test-runner", "test-runner", home)]
    assert observed[0] == (("sudo", "-v"), {})
    elevated = {"sudo": True}
    inventory = elevated | {"capture": True}
    assert observed[1:] == [
        (("apt-get", "update"), elevated),
        (("apt-get", "install", "-y", *host.PACKAGES), elevated),
        (("/usr/bin/python3", "-c", host.KVM_PROBE), elevated),
        (("virsh", "-c", "qemu:///system", "list", "--all", "--name"), inventory),
        (("virsh", "-c", "qemu:///system", "net-list", "--all", "--name"), inventory),
        (("nft", "--check", "--file", str(stage / "firewall.nft")), elevated),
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
        (
            ("install", "-m", "0644", str(stage / "firewall.nft"), str(guest / "firewall.nft")),
            elevated,
        ),
        (("nft", "--file", str(guest / "firewall.nft")), elevated),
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
        f"ExecStart={tmp_path}/runsvc.sh",
        f"Environment=HOME={tmp_path}",
        "Environment=PATH=/usr/local/bin:/usr/bin:/bin",
        "Environment=RUNNER_LOGSIZE=10",
        "Environment=WORKER_LOGSIZE=10",
        "Environment=RUNNER_LOGRETENTION=7",
        "Environment=WORKER_LOGRETENTION=7",
        "LogNamespace=engsys",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectHome=true",
        "ProtectSystem=strict",
        f"ReadWritePaths={tmp_path}",
        "UMask=0077",
        "Restart=on-failure",
        "RestartSec=10s",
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
                "--labels",
                "example-ci",
                "--work",
                "_work",
            ),
            {"stdin": token},
        ),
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
        "ENGSYS_RUNNER_LABEL=example-private-ci\n"
        "ENGSYS_LOG_RETENTION_DAYS=7\n"
        "ENGSYS_LOG_MAX_BYTES=10485760\n"
        "ENGSYS_LOG_BACKUP_COUNT=5\n"
    )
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
    assert events[-1][-1].name.startswith("engsys-install-")
    assert not events[-1][-1].exists()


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
    policy = pilot.directory / "firewall.nft"
    assert invoke(*args) == 1 and not calls
    policy.write_text("modified\n")
    assert invoke(*args) == 1 and not calls
    assert "Saved firewall rules" in capsys.readouterr().err
    policy.write_text(host.firewall(pilot, "eth0", blocked))
    assert invoke(*args) == 0
    assert events == [(pilot, TEST_DISK_UUID)] * 3
    assert calls[0] == (("nft", "--file", str(policy)), {"sudo": True})
    assert calls[1] == (
        ("virsh", "-c", "qemu:///system", "net-list", "--name"),
        {"sudo": True, "capture": True},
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
        "label example-private-ci, home /var/lib/example-ci."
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
        "example-private-ci",
        7,
        10485760,
        5,
    )


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ("example-private-ci", "self-hosted", "dedicated private runner label"),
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
