import hashlib
import io
import json
import os
import signal
import socket
import stat
import subprocess
import tarfile
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from engsys.host_config import host_settings
from install import install_metrics, install_vm, runtime, units, upgrade_runner, vm_network
from install import install_runner as runner
from install.install_common import InstallError


@pytest.fixture
def values():
    return {
        "ENGSYS_DATA_MOUNT": "/srv/example-ci",
        "ENGSYS_DATA_UUID": "01234567-ABCD-4321-8134-987654321ABC",
        "ENGSYS_GITHUB_REPOSITORY": "Example-Org/example-project",
        "ENGSYS_RUNNER_NAME": "pilot",
        "ENGSYS_RUNNER_USER": "ci-runner",
        "ENGSYS_RUNNER_GROUP": "ci-group",
        "ENGSYS_RUNNER_LABEL": "engsys-example-ci",
        "ENGSYS_DNS_RESOLVER": "127.0.0.53",
    }


@pytest.fixture
def spec(values, tmp_path):
    return replace(host_settings(values), mount=tmp_path / "disk")


@pytest.fixture
def service(spec):
    return runtime.Runtime(
        str(spec.mount),
        spec.uuid,
        str(spec.home),
        "engsys_abc123",
        "engsys-example.service",
        100,
        2,
        500,
        spec.user,
        spec.group,
        os.getuid(),
        250,
    )


def test_host_settings_accepts_an_explicit_github_runner_group(values):
    settings = host_settings(values | {"ENGSYS_GITHUB_RUNNER_GROUP": "engsys-example"})
    assert settings.github_group == "engsys-example"
    assert settings.group == "ci-group"


def test_private_loopback_is_opt_in_and_keeps_the_prepared_default_compatible(values, tmp_path):
    default = host_settings(values)
    enabled = host_settings(values | {"ENGSYS_PRIVATE_LOOPBACK": "true"})
    assert not default.private_loopback
    assert enabled.private_loopback
    assert "private_loopback" not in json.loads(runner.plan(default))
    assert runner.plan(enabled) == runner.plan(default)
    assert "RestrictNamespaces=yes" in units.sandbox(default, tmp_path, "/example")
    assert "IPAddressAllow=127.0.0.53" in units.sandbox(default, tmp_path, "/example")
    opted_in = units.sandbox(enabled, tmp_path, "/example", private_loopback=True)
    assert "RestrictNamespaces=user net" in opted_in
    assert "IPAddressAllow=127.0.0.53 127.0.0.1 ::1 198.18.0.1" in opted_in
    assert "NoNewPrivileges=yes" in opted_in
    assert "CapabilityBoundingSet=" in opted_in
    assert "RestrictNamespaces=yes" in units.files(enabled, tmp_path)[f"{enabled.unit}.service"]
    with pytest.raises(InstallError, match="ENGSYS_PRIVATE_LOOPBACK"):
        host_settings(values | {"ENGSYS_PRIVATE_LOOPBACK": "1"})


def test_named_repo_registration_uses_its_own_workspace_and_keeps_github_scope(values):
    legacy = host_settings(values)
    second = host_settings(
        values
        | {
            "ENGSYS_GITHUB_REPOSITORY": "Example-Org/second-project",
            "ENGSYS_RUNNER_INSTANCE": "second-project",
            "ENGSYS_RUNNER_USER": "second-ci",
            "ENGSYS_RUNNER_GROUP": "second-ci",
        }
    )
    assert legacy.registration_key == "example-org"
    assert second.owner == legacy.owner
    assert second.name == legacy.name
    assert second.registration_key == "example-org--second-project-runner"
    assert second.unit == "engsys-example-org--second-project-runner"
    assert second.home == Path("/srv/example-ci/runners/example-org/second-project")
    assert second.repository == "Example-Org/second-project"
    assert "instance" not in json.loads(runner.plan(legacy))
    assert json.loads(runner.plan(second))["instance"] == "second-project"


def test_named_listener_keys_distinguish_owners_and_helper_units(values):
    owner = host_settings(values)
    neighbor = host_settings(values | {"ENGSYS_GITHUB_REPOSITORY": "Example-Org-Metrics/project"})
    second = host_settings(
        values
        | {"ENGSYS_GITHUB_REPOSITORY": "Example-Org/metrics", "ENGSYS_RUNNER_INSTANCE": "metrics"}
    )
    third = host_settings(
        values
        | {
            "ENGSYS_GITHUB_REPOSITORY": "Example-Org/metrics-egress",
            "ENGSYS_RUNNER_INSTANCE": "metrics-egress",
        }
    )
    assert second.unit == "engsys-example-org--metrics-runner"
    assert third.unit == "engsys-example-org--metrics-egress-runner"
    assert second.unit not in {neighbor.unit, f"{owner.unit}-metrics"}
    assert third.unit != f"{second.unit}-egress"


def test_named_listener_can_use_the_same_organization_runner_group(values):
    values["ENGSYS_GITHUB_RUNNER_GROUP"] = "engsys-example"
    legacy = host_settings(values)
    second = host_settings(values | {"ENGSYS_RUNNER_INSTANCE": "second-project"})
    assert second.github_group == legacy.github_group == "engsys-example"
    assert second.label == legacy.label
    assert second.unit == "engsys-example-org--second-project-runner"
    assert second.home.parent == legacy.home.parent
    assert second.home != legacy.home


def test_long_runner_names_use_a_shared_short_journal_namespace(values):
    values["ENGSYS_GITHUB_REPOSITORY"] = f"{'a' * 39}/project"
    values["ENGSYS_RUNNER_INSTANCE"] = "b" * 31
    spec = host_settings(values)
    assert spec.unit == f"engsys-{'a' * 39}--{'b' * 31}-runner"
    expected = "engsys--journal-" + hashlib.sha256(spec.unit.encode()).hexdigest()[:24]
    assert spec.journal_namespace == expected
    assert len(f"/run/systemd/journal.{expected}/io.systemd.journal") < 108
    files = units.files(spec, Path("/etc/engsys/runners") / spec.registration_key)
    assert f"LogNamespace={expected}\n" in files[f"{spec.unit}.service"]


def test_host_settings_define_distinct_owner_storage_and_limits(values):
    values["ENGSYS_PRIVATE_NETWORKS"] = "10.2.0.0/16,2001:db8:1234::/48"
    conf = host_settings(values)
    assert conf.owner == "example-org"
    assert conf.journal_namespace == "engsys-example-org"
    assert conf.home == Path("/srv/example-ci/runners/example-org/pilot")
    assert conf.unit == "engsys-example-org"
    assert conf.uuid == "01234567-abcd-4321-8134-987654321abc"
    assert conf.denied_networks == ("10.2.0.0/16", "2001:db8:1234::/48")
    assert (conf.memory_high, conf.memory_max, conf.free_bytes) == (
        3221225472,
        4294967296,
        8589934592,
    )
    assert (conf.days, conf.log_bytes, conf.log_backups) == (7, 10485760, 5)


@pytest.mark.parametrize(
    ("key", "bad", "message"),
    [
        ("ENGSYS_RUNNER_NAME", "A" * 64, "RUNNER_NAME"),
        ("ENGSYS_RUNNER_NAME", "foo bar", "RUNNER_NAME"),
        ("ENGSYS_RUNNER_INSTANCE", "Second", "RUNNER_INSTANCE"),
        ("ENGSYS_RUNNER_INSTANCE", "second-", "RUNNER_INSTANCE"),
        ("ENGSYS_RUNNER_INSTANCE", "second/project", "RUNNER_INSTANCE"),
        ("ENGSYS_RUNNER_INSTANCE", "a" * 32, "RUNNER_INSTANCE"),
        ("ENGSYS_GITHUB_REPOSITORY", "example/..", "repository name"),
        ("ENGSYS_GITHUB_REPOSITORY", "ab../repo", "GITHUB_REPOSITORY"),
        ("ENGSYS_GITHUB_REPOSITORY", "example--org/repo", "GITHUB_REPOSITORY"),
        ("ENGSYS_RUNNER_USER", "root", "non-root"),
        ("ENGSYS_RUNNER_GROUP", "root", "non-root"),
        ("ENGSYS_RUNNER_LABEL", "ordinary", "dedicated runner label"),
        ("ENGSYS_DATA_MOUNT", "/srv/example/../other", "DATA_MOUNT"),
        ("ENGSYS_DATA_UUID", "bad", "DATA_UUID"),
        ("ENGSYS_DNS_RESOLVER", "224.0.0.1", "DNS resolver"),
        ("ENGSYS_DNS_RESOLVER", "::", "DNS resolver"),
        ("ENGSYS_DNS_RESOLVER", "fe80::1%eth0", "DNS resolver"),
        ("ENGSYS_DNS_RESOLVER", "2001::53", "DNS resolver"),
        ("ENGSYS_DNS_RESOLVER", "2002::53", "DNS resolver"),
        ("ENGSYS_PRIVATE_NETWORKS", "not-a-network", "private networks"),
        ("ENGSYS_MEMORY_MAX_BYTES", "2147483648", "MemoryHigh"),
        ("ENGSYS_LOG_RETENTION_DAYS", "0", "LOG_RETENTION_DAYS"),
    ],
)
def test_host_settings_reject_unsafe_syntax(values, key, bad, message):
    values[key] = bad
    with pytest.raises(InstallError, match=message):
        host_settings(values)


def test_units_render_sandbox_dependency_and_reserved_outputs(spec):
    spec = replace(spec, denied_networks=("203.0.114.0/24", "2001:db8:100::/48"))
    data = Path("/etc/engsys/runners/example-org")
    files = units.files(replace(spec, log_bytes=(1 << 20) + 1), data)
    assert set(files) == {
        "engsys-example-org.service",
        "engsys-example-org-egress.service",
        "engsys-example-org-watch.service",
        "engsys-example-org-watch.timer",
        "retention.conf",
        "reserve.sh",
    }
    service = files["engsys-example-org.service"]
    expected = {
        "User=ci-runner",
        "Group=ci-group",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateIPC=yes",
        "TemporaryFileSystem=/dev/shm:rw,nosuid,nodev,noexec,mode=1777",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "ProtectSystem=strict",
        "PrivateDevices=yes",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "RestrictSUIDSGID=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "LockPersonality=yes",
        "RestrictRealtime=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "SystemCallArchitectures=native",
        "Type=exec",
        "IPAddressAllow=127.0.0.53",
        "UMask=0077",
        "MemoryHigh=3221225472",
        "MemoryMax=4294967296",
        "TasksMax=256",
        "Restart=on-failure",
        "KillMode=mixed",
        "TimeoutStopSec=90s",
        "Environment=RUNNER_LOGSIZE=2",
        "Environment=WORKER_LOGSIZE=2",
        "Environment=RUNNER_LOGRETENTION=7",
        "Environment=WORKER_LOGRETENTION=7",
        "LogNamespace=engsys-example-org",
        f"RequiresMountsFor={spec.mount}",
        f"BindsTo={units.mount_unit(spec.mount)}",
        f"After=network-online.target {units.mount_unit(spec.mount)} "
        "engsys-example-org-egress.service engsys-example-org-watch.timer",
        f"ConditionPathExists={data}/registered",
        "Requires=engsys-example-org-egress.service engsys-example-org-watch.timer",
        f"ExecStart={spec.home}/bin/runsvc.sh",
        f"ExecStartPre=+/usr/bin/python3 -I {data}/runtime.py verify {data}/runtime.json",
        f"ReadWritePaths={spec.home}/_work {spec.home}/_diag {spec.home}/_temp",
        f"WorkingDirectory={spec.home}",
        f"Environment=PATH={data}:/usr/local/bin:/usr/bin:/bin",
        f"Environment=HOME={spec.home}/_work/_home",
        f"Environment=TMPDIR={spec.home}/_temp",
        f"Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED={data}/reserve.sh",
    }
    assert expected <= set(service.splitlines())
    assert files["retention.conf"] == (
        "[Journal]\nSystemMaxUse=6291462\nRuntimeMaxUse=6291462\nMaxRetentionSec=7day\n"
    )
    assert files["reserve.sh"] == (
        f"#!/bin/sh\nexec /usr/bin/python3 -I {data}/runtime.py reserve {data}/runtime.json\n"
    )
    assert "RemainAfterExit=yes" in files["engsys-example-org-egress.service"]
    assert "After=nftables.service" in files["engsys-example-org-egress.service"]
    assert "OnUnitInactiveSec=15s" in files["engsys-example-org-watch.timer"]
    address_block = next(line for line in service.splitlines() if line.startswith("IPAddressDeny="))
    assert address_block.removeprefix("IPAddressDeny=").split() == [
        *runner.firewall.NON_PUBLIC_V4,
        "::/3",
        "4000::/2",
        "8000::/1",
        "2001::/32",
        "2002::/16",
        *spec.denied_networks,
    ]
    assert units.mount_unit(Path("/srv/test-disk/next_dir")) == r"srv-test\x2ddisk-next_dir.mount"
    assert (
        f"{data}/runtime.py watch {data}/runtime.json" in files["engsys-example-org-watch.service"]
    )


def test_root_paths_refuse_links_and_non_root_state(tmp_path, monkeypatch):
    missing = tmp_path / "new"
    runner.check_root(missing)
    with pytest.raises(FileNotFoundError):
        runner.check_root(missing, must_exist=True)
    link = tmp_path / "link"
    link.symlink_to(missing)
    with pytest.raises(InstallError, match="root-owned directory"):
        runner.check_root(link)
    for uid, mode in [(1, 0o755), (0, 0o775), (0, 0o757)]:
        monkeypatch.setattr(
            Path,
            "lstat",
            lambda _, uid=uid, mode=mode: SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | mode),
        )
        with pytest.raises(InstallError, match="root-owned directory"):
            runner.check_root(missing)


@pytest.mark.parametrize("damage", [None, "mode", "owner", "link", "directory"])
def test_firewall_input_must_be_a_protected_regular_file(tmp_path, monkeypatch, damage):
    path = tmp_path / "config"
    path.write_text("private config")
    path.chmod(0o644)
    if damage == "link":
        path.rename(tmp_path / "original")
        path.symlink_to(tmp_path / "original")
    elif damage == "directory":
        path.unlink()
        path.mkdir()
    elif damage == "mode":
        path.chmod(0o664)
    info = path.lstat()
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda _: SimpleNamespace(st_uid=int(damage == "owner"), st_mode=info.st_mode),
    )
    calls = []

    def read(*args, **options):
        calls.append((args, options))
        return path.read_text()

    monkeypatch.setattr(runner, "command", read)
    if damage:
        with pytest.raises(InstallError, match="root-owned configuration file"):
            runner.root_text(path)
        assert not calls
    else:
        assert runner.root_text(path) == "private config"
        assert calls == [(("cat", str(path)), {"sudo": True, "capture": True})]


@pytest.mark.parametrize(
    ("installed", "variation", "error"),
    [
        (False, "stock", None),
        (False, "managed", None),
        (True, "managed", None),
        (True, "stock", "ExecStop"),
        (True, "changed-stop-rules", "stop policy changed"),
        (False, "missing-include", "top-level line"),
        (False, "include-before-flush", "not its last line"),
        (False, "wrong-start", "ExecStart"),
        (False, "extra-reload", "ExecReload"),
        (False, "missing-reload", "ExecReload"),
    ],
)
def test_firewall_requires_atomic_host_reload_and_stop(
    tmp_path, monkeypatch, installed, variation, error
):
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path)
    include = 'include "/etc/engsys/runners/*/egress.nft"'
    config = "flush ruleset\n" + include + "\n\n# footer\n"
    if variation == "missing-include":
        config = "flush ruleset\n"
    elif variation == "include-before-flush":
        config = include + "\nflush ruleset\n"
    stop_rules = "flush ruleset\n" + include + "\n"
    if variation == "changed-stop-rules":
        stop_rules = "flush ruleset\n"
    contents = {runner.NFT_CONFIG: config, runner.NFT_STOP: stop_rules}
    monkeypatch.setattr(runner, "root_text", contents.__getitem__)
    nft = "/usr/sbin/nft"
    launch = f"{nft} -f /etc/nftables.conf"
    stop = f"{nft} --file /etc/engsys/nftables-stop.nft"
    if variation == "stock":
        stop = f"{nft} flush ruleset"
    start = launch + ".local" if variation == "wrong-start" else launch
    output = f"ExecStart={{ argv[]={start} ; }}\nExecStop={{ argv[]={stop} ; }}\n"
    if variation != "missing-reload":
        reload = f"{{ argv[]={launch} ; }}"
        output += "ExecReload=" + (reload * 2 if variation == "extra-reload" else reload) + "\n"
    calls = []

    def command(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "systemctl":
            return output
        return ""

    monkeypatch.setattr(runner, "command", command)
    if error:
        with pytest.raises(InstallError, match=error):
            runner.check_firewall(installed=installed)
        if error in ("top-level line", "not its last line"):
            assert not calls
        return
    runner.check_firewall(installed=installed)
    assert calls == [
        (
            (
                "systemctl",
                "show",
                "nftables.service",
                "-p",
                "ExecStart",
                "-p",
                "ExecReload",
                "-p",
                "ExecStop",
            ),
            {"capture": True},
        ),
        ((nft, "--check", "--file", "/etc/nftables.conf"), {"sudo": True}),
        *(
            [((nft, "--check", "--file", "/etc/engsys/nftables-stop.nft"), {"sudo": True})]
            if installed
            else []
        ),
    ]


def test_installs_shared_nftables_stop_without_overwriting_operator_changes(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir()
    drop_in = tmp_path / "nftables.service.d"
    nft_stop = tmp_path / "nftables-stop.nft"
    command_file = drop_in / "60-engsys-policy.conf"
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path)
    monkeypatch.setattr(runner, "NFT_STOP", nft_stop)
    monkeypatch.setattr(runner, "root_text", lambda path: path.read_text())
    monkeypatch.setattr(runner, "directory", lambda path: path.mkdir(exist_ok=True))

    written = []

    def put(source, path):
        assert source.parent == stage and source.name == path.name
        written.append(path)
        path.write_text(source.read_text())

    monkeypatch.setattr(runner, "put", put)
    runner.install_firewall_stop(stage)
    assert written == [nft_stop, command_file]
    assert nft_stop.read_text() == 'flush ruleset\ninclude "/etc/engsys/runners/*/egress.nft"\n'
    assert command_file.read_text() == (
        f"[Service]\nExecStop=\nExecStop=/usr/sbin/nft --file {nft_stop}\n"
    )
    runner.install_firewall_stop(stage)
    assert written == [nft_stop, command_file]
    nft_stop.write_text("operator changes")
    with pytest.raises(InstallError, match="Unexpected content"):
        runner.install_firewall_stop(stage)
    assert nft_stop.read_text() == "operator changes"
    assert written == [nft_stop, command_file]


@pytest.mark.parametrize("failure", [None, "start", "stop"])
def test_publish_egress_checks_both_batches_before_making_fragment_visible(
    tmp_path, monkeypatch, failure
):
    source = tmp_path / "source.nft"
    source.write_text("candidate")
    data = tmp_path / "example-org"
    data.mkdir()
    target = data / "egress.nft"
    target.write_text("previous")
    pending = data / ".egress.nft.pending"
    checked = []

    def put(path, dest, mode, group):
        assert (path, dest, mode, group) == (source, pending, "0640", "ci-group")
        dest.write_text(source.read_text())

    def command(*args, sudo, stdin=None):
        assert sudo is True
        assert pending.read_text() == "candidate"
        assert list(data.glob("egress.nft")) == [target]
        assert target.read_text() == "previous"
        if args == ("mv", "-T", "--", str(pending), str(target)):
            assert checked == ["start", "stop"] and stdin is None
            pending.replace(target)
            return
        assert args == (runtime.NFT, "--check", "--file", "-")
        name, base = (
            ("start", Path("/etc/nftables.conf"))
            if not checked
            else ("stop", Path("/etc/engsys/nftables-stop.nft"))
        )
        assert stdin == f'include "{base}"\ninclude "{pending}"\n'
        checked.append(name)
        if name == failure:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(runner, "put", put)
    monkeypatch.setattr(runner, "command", command)
    if failure:
        with pytest.raises(subprocess.CalledProcessError):
            runner.publish_egress(source, data, "ci-group")
        assert checked == (["start"] if failure == "start" else ["start", "stop"])
        assert target.read_text() == "previous"
        assert pending.read_text() == "candidate"
    else:
        runner.publish_egress(source, data, "ci-group")
        assert target.read_text() == "candidate"
        assert not pending.exists()


def test_storage_checks_configured_mount_and_parent_paths(spec, tmp_path, monkeypatch):
    spec.mount.mkdir()
    checks = []
    monkeypatch.setattr(runner, "check_root", lambda path: checks.append(path))
    monkeypatch.setattr(runtime, "mount_check", lambda *args: checks.append(args))
    monkeypatch.setattr(
        shutil := runner.shutil, "disk_usage", lambda _: SimpleNamespace(free=spec.free_bytes)
    )
    data = tmp_path / "control"
    runner.check_storage(spec, data)
    assert checks == [
        (spec.mount, spec.uuid),
        spec.mount / "runners",
        spec.home.parent,
        spec.home,
        runner.CONTROL.parent,
        runner.CONTROL,
        data,
    ]
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=spec.free_bytes - 1))
    with pytest.raises(InstallError, match="reserve"):
        runner.check_storage(spec, data)
    link = tmp_path / "link"
    link.symlink_to(spec.mount)
    with pytest.raises(InstallError, match="canonical"):
        runner.check_storage(replace(spec, mount=link), data)


@pytest.mark.parametrize(
    ("changes", "mode", "uid", "device", "failure"),
    [
        ({}, 0o755, 0, 400, False),
        ({"target": "/other"}, 0o755, 0, 400, True),
        ({"fstype": "xfs"}, 0o755, 0, 400, True),
        ({"options": "ro,nodev"}, 0o755, 0, 400, True),
        ({"uuid": None}, 0o755, 0, 400, True),
        ({}, 0o775, 0, 400, True),
        ({}, 0o757, 0, 400, True),
        ({}, 0o755, 1, 400, True),
        ({}, 0o755, 0, 1, True),
    ],
)
def test_mount_verifies_uuid_filesystem_and_root_boundary(
    spec,
    monkeypatch,
    changes,
    mode,
    uid,
    device,
    failure,
):
    info = {"target": str(spec.mount), "uuid": spec.uuid, "fstype": "ext4", "options": "rw,nosuid"}

    def output(*args):
        assert args == (
            "/usr/bin/findmnt",
            "--json",
            "--mountpoint",
            str(spec.mount),
            "--output",
            "TARGET,FSTYPE,OPTIONS,UUID",
        )
        return json.dumps({"filesystems": [info | changes]})

    monkeypatch.setattr(runtime, "output", output)
    monkeypatch.setattr(Path, "stat", lambda _: SimpleNamespace(st_dev=1))
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda _: SimpleNamespace(st_dev=device, st_mode=stat.S_IFDIR | mode, st_uid=uid),
    )
    if failure:
        with pytest.raises(ValueError, match="dedicated ext4"):
            runtime.mount_check(spec.mount, spec.uuid)
    else:
        runtime.mount_check(spec.mount, spec.uuid)


def test_require_exactly_one_mount(monkeypatch):
    monkeypatch.setattr(runtime, "output", lambda *args: '{"filesystems": []}')
    with pytest.raises(ValueError, match="exactly one"):
        runtime.mount_check(Path("/srv/example"), "test")


def archive(path, members):
    with tarfile.open(path, "w:gz") as stream:
        for name, contents in members:
            entry = tarfile.TarInfo(name)
            entry.size = len(contents)
            stream.addfile(entry, io.BytesIO(contents))


@pytest.mark.parametrize("bad_scanner", [False, True])
def test_verified_packages_are_extracted_from_the_pinned_release(
    tmp_path, monkeypatch, bad_scanner
):
    calls = []

    def download(url, path, expected):
        calls.append((url, path.name, expected))
        if path.name == "actions-runner.tar.gz":
            archive(path, [("bin/Runner.Listener", b"release")])
        else:
            archive(path, [] if bad_scanner else [("./gitleaks", b"scanner")])

    monkeypatch.setattr(runner, "download", download)
    if bad_scanner:
        with pytest.raises(InstallError, match="one regular Gitleaks binary"):
            runner.packages(tmp_path)
    else:
        assert (runner.packages(tmp_path) / "bin/Runner.Listener").read_bytes() == b"release"
        assert (tmp_path / "gitleaks").read_bytes() == b"scanner"
    assert calls == [
        (
            "https://github.com/actions/runner/releases/download/v2.339.1/actions-runner-linux-x64-2.339.1.tar.gz",
            "actions-runner.tar.gz",
            runner.RUNNER_SHA256,
        ),
        (
            "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz",
            "gitleaks.tar.gz",
            runner.GITLEAKS_SHA256,
        ),
    ]


@pytest.mark.parametrize(
    ("ubuntu_version", "instance", "key"),
    [
        ("24.04", "", "example-org"),
        ("26.04", "second-project", "example-org--second-project-runner"),
    ],
)
def test_prepare_installs_private_paths_and_starts_filter_before_registration(
    spec,
    tmp_path,
    monkeypatch,
    ubuntu_version,
    instance,
    key,
):
    calls = []
    control = tmp_path / "control"
    systemd = tmp_path / "units"
    monkeypatch.setattr(runner, "SYSTEMD", systemd)
    if instance:
        legacy_data = control / "example-org"
        legacy_data.mkdir(parents=True)
        (legacy_data / "registered").touch()
        systemd.mkdir()
        (systemd / "engsys-example-org.service").write_text("existing owner unit\n")
        spec = replace(
            spec,
            repository="Example-Org/second-project",
            instance=instance,
            user="second-ci",
            group="second-ci",
        )
    data = control / key
    stage = tmp_path / "stage"
    stage.mkdir()
    bundle = stage / "runner"
    bundle.mkdir()
    (bundle / "bin").mkdir()
    (bundle / "config.sh").touch()
    bsdtar = tmp_path / "bsdtar"
    if ubuntu_version == "26.04":
        bsdtar.touch()
        bsdtar.chmod(0o755)
    monkeypatch.setattr(runner, "BSDTAR", bsdtar)
    monkeypatch.setattr(
        runner.platform, "freedesktop_os_release", lambda: {"VERSION_ID": ubuntu_version}
    )
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(runner, "packages", lambda path: path / "runner")
    monkeypatch.setattr(runner, "check_firewall", lambda **kw: calls.append(("firewall-check", kw)))
    monkeypatch.setattr(
        runner, "install_firewall_stop", lambda path: calls.append(("firewall-stop", path))
    )
    monkeypatch.setattr(
        runner, "publish_egress", lambda *args: calls.append(("publish-egress", *args))
    )
    monkeypatch.setattr(runner, "check_storage", lambda *args: calls.append(args))
    monkeypatch.setattr(runner, "initialize_account", lambda *args: calls.append(args))
    monkeypatch.setattr(
        runner.pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=388, pw_gid=402)
    )
    runner.prepare(spec, data, stage)
    assert calls[:8] == [
        (("sudo", "-v"), {}),
        ("firewall-check", {"installed": False}),
        (spec, data),
        (
            ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", str(data.parent)),
            {"sudo": True},
        ),
        (("mkdir", "-m", "0750", str(data)), {"sudo": True}),
        (spec.user, spec.group, spec.home),
        (("chgrp", spec.group, str(data)), {"sudo": True}),
        (
            ("install", "-d", "-m", "0700", "-o", "root", "-g", spec.group, str(spec.home)),
            {"sudo": True},
        ),
    ]
    journal = f"/etc/systemd/journald@{spec.journal_namespace}.conf.d"
    registration = spec.home / "_temp/registration"
    program = tuple(str(spec.home / name) for name in ("bin", "config.sh"))
    expected = [
        (
            "cp",
            "-a",
            "--no-preserve=ownership",
            str(bundle / "bin"),
            str(bundle / "config.sh"),
            str(spec.home),
        ),
        ("chgrp", "-Rh", spec.group, *program),
        ("chmod", "-R", "u=rwX,g=rX,o=", *program),
        *(
            (
                "install",
                "-d",
                "-m",
                "0700",
                "-o",
                "root",
                "-g",
                "root",
                str(spec.home / name),
            )
            for name in ("_work", "_work/_home", "_diag", "_temp", "_temp/registration")
        ),
        ("cp", "-a", "--no-preserve=ownership", str(bundle) + "/.", str(registration)),
        (
            "chown",
            "-Rh",
            f"{spec.user}:{spec.group}",
            *(str(spec.home / name) for name in ("_work", "_diag", "_temp")),
        ),
        ("chmod", "0750", str(spec.home)),
        (
            "install",
            "-m",
            "0640",
            "-o",
            "root",
            "-g",
            spec.group,
            str(Path(runtime.__file__).resolve()),
            str(data / "runtime.py"),
        ),
        (
            "install",
            "-m",
            "0750",
            "-o",
            "root",
            "-g",
            spec.group,
            str(stage / "gitleaks"),
            str(data / "gitleaks"),
        ),
        *([("ln", "-sT", str(bsdtar), str(data / "tar"))] if ubuntu_version == "26.04" else []),
        ("install", "-d", "-m", "0755", "-o", "root", "-g", "root", journal),
        *(
            (
                "install",
                "-m",
                "0644",
                "-o",
                "root",
                "-g",
                "root",
                str(stage / filename),
                str(systemd / filename),
            )
            for filename in (
                f"engsys-{key}.service",
                f"engsys-{key}-egress.service",
                f"engsys-{key}-watch.service",
                f"engsys-{key}-watch.timer",
            )
        ),
        (
            "install",
            "-m",
            "0750",
            "-o",
            "root",
            "-g",
            spec.group,
            str(stage / "reserve.sh"),
            str(data / "reserve.sh"),
        ),
        (
            "install",
            "-m",
            "0644",
            "-o",
            "root",
            "-g",
            "root",
            str(stage / "retention.conf"),
            journal + "/retention.conf",
        ),
        (
            "install",
            "-m",
            "0640",
            "-o",
            "root",
            "-g",
            spec.group,
            str(stage / "runtime.json"),
            str(data / "runtime.json"),
        ),
        ("systemctl", "daemon-reload"),
        ("systemctl", "start", f"engsys-{key}-egress.service"),
        (
            "install",
            "-m",
            "0640",
            "-o",
            "root",
            "-g",
            spec.group,
            str(stage / "plan.json"),
            str(data / "plan.json"),
        ),
    ]
    remaining = [(args, {"sudo": True}) for args in expected]
    remaining.insert(-3, ("firewall-stop", stage))
    remaining.insert(-2, ("firewall-check", {"installed": True}))
    remaining.insert(-2, ("publish-egress", stage / "egress.nft", data, spec.group))
    assert calls[8:] == remaining
    manifest = runtime.Runtime.load(stage / "runtime.json")
    assert manifest == runtime.Runtime(
        str(spec.mount),
        spec.uuid,
        str(spec.home),
        "engsys_" + hashlib.sha256(key.encode()).hexdigest()[:24],
        f"{spec.unit}.service",
        spec.free_bytes,
        spec.days,
        spec.log_bytes * 6,
        spec.user,
        spec.group,
        388,
        402,
    )
    assert "meta skuid 388 jump runner" in (stage / "egress.nft").read_text()
    assert (stage / "egress.nft").read_text().startswith(f"destroy table inet {manifest.table}\n")
    assert json.loads((stage / "plan.json").read_text())["repository"] == spec.repository
    if instance:
        assert (systemd / "engsys-example-org.service").read_text() == "existing owner unit\n"
        assert list(legacy_data.iterdir()) == [legacy_data / "registered"]


@pytest.mark.parametrize(
    "existing",
    [
        "data",
        "home",
        "engsys-example-org.service",
        "engsys-example-org-watch.timer",
        "dangling-unit",
    ],
)
def test_prepare_refuses_existing_paths_without_elevating(spec, tmp_path, monkeypatch, existing):
    data = tmp_path / "control"
    systemd = tmp_path / "units"
    systemd.mkdir()
    monkeypatch.setattr(runner, "SYSTEMD", systemd)
    if existing == "data":
        data.mkdir()
    elif existing == "home":
        spec.home.mkdir(parents=True)
    elif existing == "dangling-unit":
        (systemd / "engsys-example-org.service").symlink_to(systemd / "missing.service")
    else:
        (systemd / existing).touch()
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: pytest.fail("mutated host"))
    with pytest.raises(InstallError, match="Inspect an interrupted installation before retrying"):
        runner.prepare(spec, data, tmp_path)


def test_prepare_requires_bsdtar_before_elevating(spec, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path / "units")
    monkeypatch.setattr(runner, "BSDTAR", tmp_path / "missing-bsdtar")
    monkeypatch.setattr(runner.platform, "freedesktop_os_release", lambda: {"VERSION_ID": "26.04"})
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(InstallError, match="Install libarchive-tools"):
        runner.prepare(spec, tmp_path / "control", tmp_path)
    assert calls == []


def test_transient_uses_the_same_policy_unit_and_pipes_registration_token(
    spec, tmp_path, monkeypatch
):
    calls = []
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: calls.append((args, kwargs)))
    data = tmp_path / "control"
    runner.transient(spec, data, "register", "config-dir", stdin="placeholder-token")
    args, kwargs = calls[0]
    assert args[:6] == (
        "systemd-run",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--unit=engsys-example-org-register",
    )
    assert (
        "--property=Requires=engsys-example-org-egress.service engsys-example-org-watch.timer"
        in args
    )
    mount = units.mount_unit(spec.mount)
    assert f"--property=BindsTo={mount}" in args
    assert (
        f"--property=After={mount} engsys-example-org-egress.service engsys-example-org-watch.timer"
        in args
    )
    assert "--property=Type=exec" in args
    assert "--property=IPAddressAllow=127.0.0.53" in args
    assert (
        f"--property=ExecStartPre=+/usr/bin/python3 -I {data}/runtime.py verify {data}/runtime.json"
        in args
    )
    assert "--property=NoNewPrivileges=yes" in args
    assert "--property=ProtectHome=yes" in args
    assert f"--property=Environment=PATH={data}:/usr/local/bin:/usr/bin:/bin" in args
    assert f"--setenv=HOME={spec.home}/_temp" in args
    assert (
        f"--property=ReadWritePaths={spec.home}/_work {spec.home}/_diag {spec.home}/_temp" in args
    )
    assert args[-6:] == (
        "/usr/bin/python3",
        "-I",
        str(data / "runtime.py"),
        "register",
        str(data / "runtime.json"),
        "config-dir",
    )
    assert kwargs == {"sudo": True, "stdin": "placeholder-token"}
    assert "placeholder-token" not in args


@pytest.mark.parametrize(
    ("blocker", "group", "instance"),
    [
        (None, "", ""),
        (None, "engsys-example", ""),
        (None, "engsys-example", "another-listener"),
        ("mismatch", "", ""),
        ("existing", "", ""),
        ("token", "", ""),
        ("marker", "", ""),
    ],
)
def test_registration_validates_previous_state_before_asking_for_the_token(
    spec,
    tmp_path,
    monkeypatch,
    blocker,
    group,
    instance,
):
    spec = replace(spec, github_group=group, instance=instance)
    saved_plan = json.loads(runner.plan(spec))
    if group:
        assert saved_plan["github_group"] == group
    else:
        assert "github_group" not in saved_plan
    assert saved_plan.get("instance", "") == instance
    calls = []
    token = "example-short-lived-token"
    data = tmp_path / "control"
    monkeypatch.setattr(runner, "check_root", lambda *args, **kwargs: None)

    def command(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "cat":
            return "different" if blocker == "mismatch" else runner.plan(spec)
        if args[0] == "ls":
            assert args == ("ls", "-1A", str(data))
            return "runtime.json\nregistering\n" if blocker == "marker" else "runtime.json\n"
        if args[0] == "find":
            assert args[2:] == (
                "-maxdepth",
                "1",
                "(",
                "-name",
                ".runner",
                "-o",
                "-name",
                ".credentials",
                "-o",
                "-name",
                ".credentials_rsaparams",
                ")",
                "-print",
                "-quit",
            )
            if blocker == "existing":
                return ".credentials"
        return ""

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner, "verify_sandbox", lambda *args: calls.append(("probe", *args)))
    monkeypatch.setattr(
        runner.getpass, "getpass", lambda *args: "" if blocker == "token" else token
    )
    monkeypatch.setattr(runner.pwd, "getpwnam", lambda _: SimpleNamespace(pw_gid=402))
    if blocker:
        with pytest.raises(
            InstallError,
            match={
                "mismatch": "differ",
                "existing": "started",
                "token": "format",
                "marker": "started",
            }[blocker],
        ):
            runner.register(spec, data)
        assert all(item[0][0] != "systemd-run" for item in calls if item[0] != "probe")
        return
    runner.register(spec, data)
    registration = str(spec.home / "_temp/registration")
    assert calls[4] == ("probe", spec, data)
    assert calls[5] == (
        ("/usr/bin/python3", "-I", str(data / "runtime.py"), "mark", str(data / "runtime.json")),
        {"sudo": True},
    )
    launch, options = calls[6]
    assert options == {"sudo": True, "stdin": token}
    url = (
        "https://github.com/example-org"
        if group
        else "https://github.com/Example-Org/example-project"
    )
    group_args = ("--runnergroup", group) if group else ()
    assert launch[-(10 + len(group_args)) :] == (
        registration,
        "--url",
        url,
        *group_args,
        "--name",
        "pilot",
        "--no-default-labels",
        "--labels",
        "engsys-example-ci",
        "--work",
        "_work",
    )
    assert calls[7:] == [
        (
            (
                "/usr/bin/python3",
                "-I",
                str(data / "runtime.py"),
                "seal",
                str(data / "runtime.json"),
                registration,
            ),
            {"sudo": True},
        ),
        (("sudo", "-u", spec.user, "--", "rm", "-r", "--", registration), {}),
        (("systemctl", "enable", "--now", f"{spec.unit}.service"), {"sudo": True}),
        (("systemctl", "is-active", f"{spec.unit}.service"), {"sudo": True}),
    ]


@pytest.mark.parametrize(
    ("args", "tty", "expected"),
    [
        ([], True, 0),
        (["--apply"], True, 0),
        (["--register"], True, 0),
        (["--register"], False, 1),
        (["--upgrade"], True, 0),
    ],
)
@pytest.mark.parametrize(
    ("instance", "key"), [("", "example-org"), ("second", "example-org--second-runner")]
)
@pytest.mark.parametrize("metrics_dir", [False, True])
def test_cli_preview_apply_and_registration_are_distinct(
    spec, tmp_path, monkeypatch, capsys, args, tty, expected, instance, key, metrics_dir
):
    calls = []
    spec = replace(spec, instance=instance)
    config = tmp_path / "pilot.env"
    monkeypatch.setattr(runner, "CONTROL", tmp_path / "control")
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path / "units")
    if not args:
        (runner.CONTROL / key).mkdir(parents=True)
    monkeypatch.setattr(runner, "guard_operator", lambda: calls.append("operator"))
    monkeypatch.setattr(runner, "require_ubuntu", lambda *args: calls.append(args))
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")
    values = {"ENGSYS_METRICS_TEXTFILE_DIR": "/var/lib/textfiles"} if metrics_dir else {}
    monkeypatch.setattr(
        runner, "settings", lambda path: values if path == config else pytest.fail(path)
    )
    monkeypatch.setattr(
        install_metrics, "install", lambda *args, **kw: calls.append(("metrics", *args, kw))
    )
    monkeypatch.setattr(runner, "host_settings", lambda _: spec)
    monkeypatch.setattr(runner, "check_storage", lambda *args: calls.append(("storage", *args)))
    monkeypatch.setattr(runner, "prepare", lambda *args: calls.append(("prepare", *args)))
    monkeypatch.setattr(runner, "verify_sandbox", lambda *args: calls.append(("probe", *args)))
    monkeypatch.setattr(runner, "register", lambda *args: calls.append(("register", *args)))
    monkeypatch.setattr(upgrade_runner, "apply", lambda *args: calls.append(("upgrade", *args)))
    monkeypatch.setattr(runner, "check_firewall", lambda **kw: calls.append(("firewall", kw)))
    monkeypatch.setattr(runner, "command", lambda *args: calls.append(args))
    monkeypatch.setattr(runner.sys, "stdin", SimpleNamespace(isatty=lambda: tty))
    assert runner.main(["--env-file", str(config), *args]) == expected
    data = runner.CONTROL / key
    output = capsys.readouterr().out
    assert f"→ engsys-{key}.service" in output
    assert f"Runner configuration: {data}\n" in output
    if not args:
        assert f"Existing installation path: {data}\n" in output
    assert calls[:3] == ["operator", ("24.04", "26.04"), ("storage", spec, data)]
    if args == ["--apply"]:
        assert calls[3][:3] == ("prepare", spec, data)
        assert not calls[3][3].exists()
        assert calls[4:] == [("probe", spec, data)] + (
            [("metrics", spec, Path("/var/lib/textfiles"), {"apply": True})] if metrics_dir else []
        )
    elif args == ["--register"] and tty:
        assert calls[3:] == [
            ("sudo", "-v"),
            ("firewall", {"installed": True}),
            ("register", spec, data),
        ]
    elif args == ["--upgrade"]:
        assert calls[3:] == [("sudo", "-v"), ("upgrade", [values])]
    else:
        assert len(calls) == 3


def test_policy_digest_ignores_generated_metadata_and_detects_meaningful_edits(monkeypatch):
    table = {"table": {"name": "engsys_test", "family": "inet", "handle": 3}}
    rule = {"rule": {"expr": [{"drop": None}], "handle": 17}}
    state = [table, rule]

    def output(*args):
        assert args == (runtime.NFT, "-j", "-n", "list", "table", "inet", "engsys_test")
        return json.dumps({"nftables": [{"metainfo": {"version": "1.1"}}, *state]})

    monkeypatch.setattr(runtime, "output", output)
    first = runtime.policy_digest("engsys_test")
    canonical = [
        {"table": {"name": "engsys_test", "family": "inet"}},
        {"rule": {"expr": [{"drop": None}]}},
    ]
    assert first == hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    rule["rule"]["handle"] = 21
    assert runtime.policy_digest("engsys_test") == first
    rule["rule"]["expr"] = [{"accept": None}]
    assert runtime.policy_digest("engsys_test") != first
    state.clear()
    with pytest.raises(ValueError, match="empty"):
        runtime.policy_digest("engsys_test")


def test_policy_load_validation_and_loss_shut_down_only_the_intended_listener(
    service,
    tmp_path,
    monkeypatch,
):
    calls = []
    digest = "expected"
    monkeypatch.setattr(
        runtime.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    monkeypatch.setattr(
        runtime, "policy_digest", lambda table: digest if table == service.table else ""
    )
    monkeypatch.setattr(runtime, "identity_check", lambda actual: None)
    monkeypatch.setattr(runtime, "mount_check", lambda path, uuid: None)
    runtime.load_policy(service, tmp_path)
    rules = str(tmp_path / "egress.nft")
    assert calls == [
        (((runtime.NFT, "--check", "--file", rules),), {"check": True}),
        (((runtime.NFT, "--file", rules),), {"check": True}),
    ]
    receipt = tmp_path / "policy.sha256"
    assert receipt.read_text() == "expected\n"
    runtime.watch(service, tmp_path)
    assert len(calls) == 2
    digest = "changed"
    targets = (service.unit, "engsys-example-probe.service", "engsys-example-register.service")
    shutdown = [
        (
            ((runtime.SYSTEMCTL, "kill", "--kill-whom=all", "--signal=SIGKILL", *targets),),
            {"check": False},
        ),
        (
            (
                (
                    runtime.SYSTEMCTL,
                    "stop",
                    *targets,
                    "engsys-example-egress.service",
                    "engsys-example-watch.timer",
                ),
            ),
            {"check": False},
        ),
    ]
    with pytest.raises(ValueError, match="changed"):
        runtime.watch(service, tmp_path)
    assert calls[-2:] == shutdown
    receipt.unlink()
    with pytest.raises(FileNotFoundError):
        runtime.watch(service, tmp_path)
    assert calls[-2:] == shutdown

    def missing_mount(path, uuid):
        assert (path, uuid) == (Path(service.mount), service.uuid)
        raise ValueError("mount unavailable")

    monkeypatch.setattr(runtime, "mount_check", missing_mount)
    with pytest.raises(ValueError, match="mount unavailable"):
        runtime.watch(service, tmp_path)
    assert calls[-2:] == shutdown

    def invalid_mount_table(_path, _uuid):
        raise TypeError("invalid mount data")

    monkeypatch.setattr(runtime, "mount_check", invalid_mount_table)
    with pytest.raises(TypeError, match="invalid mount data"):
        runtime.watch(service, tmp_path)
    assert calls[-2:] == shutdown


def test_register_executes_config_under_the_runner_using_stdin(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    working = tmp_path / "registration"
    working.mkdir()
    monkeypatch.setattr(runtime.sys, "stdin", io.StringIO(" test-runner-token\n"))
    monkeypatch.setattr(runtime.os, "environ", {})
    calls = []
    monkeypatch.setattr(runtime.os, "execv", lambda path, args: calls.append((path, args)))
    runtime.register(str(working), ["--url", "https://github.com/example/repo"])
    assert runtime.os.environ == {"ACTIONS_RUNNER_INPUT_TOKEN": "test-runner-token"}
    assert Path.cwd() == working
    assert calls == [
        (
            "./config.sh",
            [
                "./config.sh",
                "--unattended",
                "--disableupdate",
                "--url",
                "https://github.com/example/repo",
            ],
        )
    ]
    monkeypatch.setattr(runtime.sys, "stdin", io.StringIO("  "))
    with pytest.raises(ValueError, match="token is required"):
        runtime.register(str(working), [])


@pytest.mark.parametrize("bad", [None, "symlink", "hardlink", "large", "directory", "empty", "uid"])
def test_seal_copies_only_regular_bounded_registration_files(
    service,
    tmp_path,
    monkeypatch,
    bad,
):
    stage = tmp_path / "registration"
    home = Path(service.home)
    stage.mkdir()
    home.mkdir(parents=True)
    for name in runtime.REGISTRATION_FILES:
        (stage / name).write_text(name)
    (stage / "unsupported").write_text("extra")
    target = stage / ".credentials"
    source = tmp_path / "external"
    source.write_text("external file")
    if bad == "symlink":
        target.unlink()
        target.symlink_to(source)
    elif bad == "hardlink":
        target.unlink()
        os.link(source, target)
    elif bad == "large":
        target.write_bytes(b"x" * 65537)
    elif bad == "directory":
        target.unlink()
        target.mkdir()
    elif bad == "empty":
        target.write_bytes(b"")
    elif bad == "uid":
        service = replace(service, uid=service.uid + 1)
    owners = []
    monkeypatch.setattr(runtime.os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
    if bad:
        with pytest.raises((OSError, ValueError)):
            runtime.seal(service, stage)
        assert not list(home.iterdir())
    else:
        runtime.seal(service, stage)
        assert sorted(item.name for item in home.iterdir()) == sorted(runtime.REGISTRATION_FILES)
        assert owners == [(0, 250)] * len(runtime.REGISTRATION_FILES)
        for name in runtime.REGISTRATION_FILES:
            assert (home / name).read_text() == name
            assert stat.S_IMODE((home / name).stat().st_mode) == 0o640


def test_marker_is_exclusive_and_syncs_file_and_parent(tmp_path, monkeypatch):
    calls = []
    marker = tmp_path / "ready"
    monkeypatch.setattr(
        runtime.os,
        "fsync",
        lambda descriptor: calls.append(stat.S_ISDIR(os.fstat(descriptor).st_mode)),
    )
    runtime.marker(marker)
    assert marker.read_bytes() == b""
    assert calls == [False, True]
    with pytest.raises(FileExistsError):
        runtime.marker(marker)
    assert calls == [False, True]


@pytest.mark.parametrize(
    "block", [None, "disk", "fixture", "https", "runner", "scanner", "loopback"]
)
def test_probe_checks_work_paths_programs_and_synthetic_boundaries(
    service,
    tmp_path,
    monkeypatch,
    block,
):
    home = Path(service.home)
    for name in ("_work", "_diag", "_temp"):
        (home / name).mkdir(parents=True)
    baits = [str(tmp_path / "protected")]

    def usage(path):
        assert path == service.mount
        return SimpleNamespace(free=99 if block == "disk" else 100)

    def output(*args):
        if args == (str(home / "bin/Runner.Listener"), "--version"):
            return "" if block == "runner" else "2.339.1"
        assert args == (str(Path(runtime.__file__).with_name("gitleaks")), "version")
        return "" if block == "scanner" else "8.30.1"

    def link(address, *, timeout):
        assert address == ("127.0.0.1", 45237)
        assert timeout == 1
        if block == "loopback":
            from contextlib import nullcontext

            return nullcontext()
        raise TimeoutError

    class Response:
        status = 503 if block == "https" else 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def urlopen(url, *, timeout):
        assert url == "https://github.com/" and timeout == 10
        return Response()

    monkeypatch.setattr(runtime.shutil, "disk_usage", usage)
    monkeypatch.setattr(runtime.os, "access", lambda path, flag: block == "fixture")
    monkeypatch.setattr(runtime, "output", output)
    monkeypatch.setattr(runtime, "probe_archive", lambda path: None)
    monkeypatch.setattr(runtime.socket, "create_connection", link)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", urlopen)
    if block:
        with pytest.raises(ValueError):
            runtime.probe(service, 45237, baits)
    else:
        runtime.probe(service, 45237, baits)
    assert all(not (home / name / ".engsys-probe").exists() for name in ("_work", "_diag", "_temp"))


@pytest.mark.parametrize("outcome", ["success", "corrupt", "failed"])
def test_archive_probe_extracts_nested_content_and_cleans_up(tmp_path, monkeypatch, outcome):
    scratch = tmp_path / "_temp"
    scratch.mkdir()
    output = runtime.output

    def extract(*args):
        executable, flags, archive, change_directory, target = args
        assert (executable, flags, change_directory) == ("tar", "-xzf", "-C")
        assert Path(archive).parent == Path(target)
        if outcome == "failed":
            raise subprocess.CalledProcessError(2, args)
        result = output(*args)
        if outcome == "corrupt":
            (Path(target) / "action/file.txt").write_bytes(b"wrong file")
        return result

    monkeypatch.setattr(runtime, "output", extract)
    if outcome == "corrupt":
        with pytest.raises(ValueError, match="action archive extraction"):
            runtime.probe_archive(tmp_path)
    elif outcome == "failed":
        with pytest.raises(subprocess.CalledProcessError):
            runtime.probe_archive(tmp_path)
    else:
        runtime.probe_archive(tmp_path)
    assert list(scratch.iterdir()) == []


def test_job_reserve_prunes_only_closed_rotated_diagnostics(service, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "JOB_LIMIT", tmp_path / "no-limit")
    path = Path(service.home) / "_diag"
    path.mkdir(parents=True)
    now = 1_800_000_000
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    monkeypatch.setattr(runtime.shutil, "disk_usage", lambda _: SimpleNamespace(free=100))
    for name, size, age in [
        ("Runner_06.log", 300, 0),
        ("Runner_05.log", 190, 1),
        ("Runner_04.log", 40, 2),
        ("Runner_01.log", 3, 9 * 86400),
        ("Worker_04.log", 10, 5 * 86400),
        ("Worker_02.log", 1, 3 * 86400),
        ("unrelated.log", 800, 10 * 86400),
    ]:
        file = path / name
        file.write_bytes(b"+" * size)
        os.utime(file, (now - age, now - age))
    outside = tmp_path / "operator-file"
    outside.touch()
    (path / "Runner_02.log").symlink_to(outside)
    runtime.reserve(service)
    assert {file.name for file in path.iterdir()} == {
        "Runner_06.log",
        "Runner_05.log",
        "Runner_02.log",
        "Worker_04.log",
        "unrelated.log",
    }
    assert outside.is_file()


@pytest.mark.parametrize(
    ("action", "tail", "expected"),
    [
        ("policy", [], [("mount",), ("identity",), ("load",)]),
        ("verify", [], [("mount",), ("identity",), ("verify",)]),
        ("watch", [], [("watch",)]),
        (
            "register",
            ["staged", "--url", "https://example.invalid"],
            [("register", "staged", ["--url", "https://example.invalid"])],
        ),
        ("mark", [], []),
        ("seal", ["staged"], [("seal", Path("staged"))]),
        ("probe", ["8000", "fixture"], [("probe", 8000, ["fixture"])]),
        ("reserve", [], [("reserve",)]),
    ],
)
def test_runtime_dispatches_only_scheduled_operations(
    service,
    tmp_path,
    monkeypatch,
    action,
    tail,
    expected,
):
    calls = []
    from dataclasses import asdict

    manifest = tmp_path / "runtime.json"
    manifest.write_text(json.dumps(asdict(service)))
    monkeypatch.setattr(runtime, "mount_check", lambda *args: calls.append(("mount",)))
    monkeypatch.setattr(runtime, "identity_check", lambda *args: calls.append(("identity",)))
    for method, label in [
        ("load_policy", "load"),
        ("verify_policy", "verify"),
        ("watch", "watch"),
        ("reserve", "reserve"),
    ]:
        monkeypatch.setattr(runtime, method, lambda *args, label=label: calls.append((label,)))
    monkeypatch.setattr(runtime, "register", lambda *args: calls.append(("register", *args)))
    monkeypatch.setattr(runtime, "seal", lambda spec, *args: calls.append(("seal", *args)))
    monkeypatch.setattr(runtime, "probe", lambda spec, *args: calls.append(("probe", *args)))
    assert runtime.main([action, str(manifest), *tail]) == 0
    assert calls == expected
    if action == "mark":
        assert (tmp_path / "registering").is_file()
        assert runtime.main([action, str(manifest)]) == 1
    if action == "seal":
        assert (tmp_path / "registered").is_file()


def test_runtime_fails_on_missing_manifest(tmp_path, capsys):
    assert runtime.main(["watch", str(tmp_path / "missing")]) == 1
    assert "engsys watch:" in capsys.readouterr().err


def test_sandbox_verification_supplies_live_world_readable_fixtures(spec, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    seen = []
    factory = runner.NamedTemporaryFile
    shm = tmp_path / "shm"
    shm.mkdir()

    def temporary(*, dir, prefix):
        return factory(dir=shm if dir == "/dev/shm" else dir, prefix=prefix)

    monkeypatch.setattr(runner, "NamedTemporaryFile", temporary)

    def transient(actual_spec, data, mode, port, operator_home, scratch, shared, process):
        assert actual_spec is spec and data == tmp_path and mode == "probe"
        assert int(port) >= 1024
        assert Path(operator_home).parent == tmp_path
        assert Path(scratch).parent == Path("/tmp")
        assert Path(shared).parent == shm
        assert process == f"/proc/{os.getpid()}/cmdline"
        assert Path(operator_home).name.startswith(".engsys-probe-")
        assert Path(scratch).name.startswith("engsys-probe-")
        for name in (operator_home, scratch, shared):
            assert stat.S_IMODE(Path(name).stat().st_mode) == 0o644
            assert Path(name).read_bytes() == b""
            seen.append(Path(name))

    monkeypatch.setattr(runner, "transient", transient)
    runner.verify_sandbox(spec, tmp_path)
    assert len(seen) == 3 and all(not path.exists() for path in seen)


def test_loopback_probe_checks_both_host_listeners_before_entering_sandbox(
    spec, tmp_path, monkeypatch
):
    network = Mock()
    ipv4_server = Mock()
    ipv4_server.getsockname.return_value = ("127.0.0.1", 22001)
    ipv6_server = Mock()
    ipv6_server.getsockname.return_value = ("::1", 22002, 0, 0)
    contexts = [MagicMock(), MagicMock()]
    for server, context in zip((ipv4_server, ipv6_server), contexts, strict=True):
        server.accept.return_value = (Mock(), ())
        context.__enter__.return_value = server
    network.create_server.side_effect = contexts
    network.create_connection.return_value = nullcontext()
    monkeypatch.setattr(
        runner,
        "socket",
        SimpleNamespace(
            AF_INET6=socket.AF_INET6,
            create_server=network.create_server,
            create_connection=network.create_connection,
        ),
    )

    probes = []

    def transient(actual_spec, data, mode, option, ipv4, ipv6, *, program):
        assert (actual_spec, data, mode, option) == (spec, tmp_path, "probe", "--verify")
        assert program == (str(tmp_path / "engsys-loopback"),)
        for server, context in zip((ipv4_server, ipv6_server), contexts, strict=True):
            context.__enter__.assert_called_once_with()
            context.__exit__.assert_not_called()
            server.close.assert_not_called()
        assert network.mock_calls == [
            call.create_server(("127.0.0.1", 0)),
            call.create_server(("::1", 0), family=socket.AF_INET6),
            call.create_connection(("127.0.0.1", 22001), timeout=1),
            call.create_connection(("::1", 22002), timeout=1),
        ]
        probes.append((ipv4, ipv6))

    monkeypatch.setattr(runner, "transient", transient)
    runner.verify_loopback(spec, tmp_path)
    assert probes == [("22001", "22002")]
    for server, context in zip((ipv4_server, ipv6_server), contexts, strict=True):
        context.__exit__.assert_called_once_with(None, None, None)
        server.accept.return_value[0].close.assert_called_once_with()


@pytest.mark.parametrize(
    "mismatch,registered",
    [(False, True), (True, True), (False, False)],
)
def test_configure_loopback_checks_existing_registration(
    spec, tmp_path, monkeypatch, mismatch, registered
):
    enabled = replace(spec, private_loopback=True, memory_max=spec.memory_max * 2)
    installed = replace(spec, label="engsys-another") if mismatch else spec
    calls = []
    monkeypatch.setattr(runner, "check_root", lambda *a, **k: None)
    monkeypatch.setattr(runner, "root_text", lambda path: calls.append(path))
    monkeypatch.setattr(runner, "read_plan", lambda path: runner.plan(installed))

    def command(*args, **kwargs):
        assert args == ("ls", "-1A", str(tmp_path))
        assert kwargs == {"sudo": True, "capture": True}
        return "registered\n" if registered else "registering\n"

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner, "check_firewall", lambda *, installed: calls.append(installed))
    monkeypatch.setattr(runner, "publish_loopback", lambda *a: calls.append(a))
    if not registered:
        with pytest.raises(InstallError, match="registered runner"):
            runner.configure_loopback(enabled, tmp_path, tmp_path)
        assert calls == []
    elif mismatch:
        with pytest.raises(InstallError, match="differ"):
            runner.configure_loopback(enabled, tmp_path, tmp_path)
        assert calls == [runner.SYSTEMD / f"{spec.unit}.service"]
    else:
        runner.configure_loopback(enabled, tmp_path, tmp_path)
        assert calls == [
            runner.SYSTEMD / f"{spec.unit}.service",
            True,
            (enabled, tmp_path, tmp_path),
        ]


@pytest.mark.parametrize(
    "enable,failure", [(True, None), (True, "probe"), (True, "restart"), (False, None)]
)
def test_publish_loopback_uses_a_scoped_drop_in(spec, tmp_path, monkeypatch, enable, failure):
    spec = replace(spec, private_loopback=enable)
    data = tmp_path / "data"
    drop_ins = tmp_path / f"{spec.unit}.service.d"
    destination = drop_ins / runner.LOOPBACK_DROP_IN
    calls = []
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path)
    monkeypatch.setattr(runner, "directory", lambda path: calls.append(path))
    monkeypatch.setattr(runner, "put", lambda source, path, *args: calls.append((path, args)))
    states = iter(("inactive\n", "active\n" if failure == "restart" else "inactive\n"))

    def command(*args, **kwargs):
        if args[:2] == ("systemctl", "show"):
            assert args[2:] == ("-p", "ActiveState", "--value", f"{spec.unit}.service")
            assert kwargs == {"capture": True}
            return next(states)
        calls.append((args, kwargs))
        return ""

    monkeypatch.setattr(runner, "command", command)

    def verify(actual_spec, actual_data):
        assert (actual_spec, actual_data) == (spec, data)
        calls.append("verified")
        if failure == "probe":
            raise InstallError("probe failed")

    monkeypatch.setattr(runner, "verify_loopback", verify)
    if failure:
        with pytest.raises(InstallError, match="probe failed" if failure == "probe" else "stop"):
            runner.publish_loopback(spec, data, tmp_path)
        assert calls == [(data / "engsys-loopback", ("0750", spec.group)), "verified"]
    else:
        runner.publish_loopback(spec, data, tmp_path)
        if enable:
            assert calls[:-1] == [
                (data / "engsys-loopback", ("0750", spec.group)),
                "verified",
                drop_ins,
                (destination, ()),
            ]
            assert (tmp_path / runner.LOOPBACK_DROP_IN).read_text() == (
                "[Service]\nRestrictNamespaces=\nRestrictNamespaces=user net\n"
                "IPAddressAllow=127.0.0.1 ::1 198.18.0.1\n"
            )
        else:
            assert calls[:-1] == [(("rm", "-f", "--", str(destination)), {"sudo": True})]
        assert calls[-1] == (("systemctl", "daemon-reload"), {"sudo": True})


@pytest.mark.parametrize(
    "existing,accepted",
    [
        (
            "[Service]\nRestrictNamespaces=\nRestrictNamespaces=user net\n"
            "IPAddressAllow=127.0.0.1 ::1\n",
            True,
        ),
        (runner.units.LOOPBACK_DROP_IN, True),
        ("[Service]\nIPAddressAllow=any\n", False),
    ],
)
def test_publish_loopback_replaces_only_engsys_drop_ins(
    spec, tmp_path, monkeypatch, existing, accepted
):
    spec = replace(spec, private_loopback=False)
    destination = tmp_path / f"{spec.unit}.service.d" / runner.LOOPBACK_DROP_IN
    destination.parent.mkdir()
    destination.write_text(existing)
    calls = []
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path)
    monkeypatch.setattr(runner, "check_root", lambda *a, **k: None)
    monkeypatch.setattr(runner, "require_stopped", lambda unit: None)
    monkeypatch.setattr(runner, "root_text", lambda path: path.read_text())

    def command(*args, **kwargs):
        calls.append(args)
        return ""

    monkeypatch.setattr(runner, "command", command)
    if accepted:
        runner.publish_loopback(spec, tmp_path, tmp_path)
        assert calls == [("rm", "-f", "--", str(destination)), ("systemctl", "daemon-reload")]
    else:
        with pytest.raises(InstallError, match="Expected an engsys private loopback drop-in"):
            runner.publish_loopback(spec, tmp_path, tmp_path)
        assert calls == []


def test_registration_rejects_loopback_option_changed_since_prepare(spec, tmp_path, monkeypatch):
    spec = replace(spec, private_loopback=True)
    monkeypatch.setattr(runner, "SYSTEMD", tmp_path)
    monkeypatch.setattr(runner, "check_root", lambda *a, **k: None)
    monkeypatch.setattr(runner, "read_plan", lambda path: runner.plan(spec))
    with pytest.raises(InstallError, match="private loopback setting differs"):
        runner.register(spec, tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        None,
        "uid",
        "gid",
        "new-group",
        "supplementary",
        "group-shared",
        "uid-alias",
        "primary",
        "gid-alias",
    ],
)
def test_runtime_binds_the_filter_to_the_actual_uid_and_private_group(
    service,
    monkeypatch,
    change,
):
    uid, gid = service.uid, service.gid
    user = SimpleNamespace(
        pw_uid=uid + (change == "uid"),
        pw_gid=gid + (change == "gid"),
    )
    group = SimpleNamespace(
        gr_gid=gid + (change == "new-group"),
        gr_mem=["unrelated"] if change == "group-shared" else [],
    )
    monkeypatch.setattr(
        runtime.pwd, "getpwnam", lambda name: user if name == service.user else None
    )
    monkeypatch.setattr(
        runtime.grp, "getgrnam", lambda name: group if name == service.group else None
    )
    monkeypatch.setattr(
        runtime.grp,
        "getgrall",
        lambda: [
            SimpleNamespace(gr_name=service.group, gr_gid=gid),
            SimpleNamespace(gr_name="other", gr_gid=gid if change == "gid-alias" else gid + 5),
        ],
    )
    monkeypatch.setattr(
        runtime.pwd,
        "getpwall",
        lambda: [
            SimpleNamespace(pw_name=service.user, pw_uid=uid, pw_gid=gid),
            SimpleNamespace(
                pw_name="other",
                pw_uid=uid if change == "uid-alias" else uid + 5,
                pw_gid=gid if change == "primary" else gid + 5,
            ),
        ],
    )

    def memberships(name, expected_gid):
        assert (name, expected_gid) == (service.user, gid)
        return [gid, 1234] if change == "supplementary" else [gid]

    monkeypatch.setattr(runtime.os, "getgrouplist", memberships)
    if change:
        with pytest.raises(ValueError, match="private group changed"):
            runtime.identity_check(service)
    else:
        runtime.identity_check(service)


def test_host_overrides_are_read_without_changing_other_defaults(values):
    values |= {
        "ENGSYS_MEMORY_HIGH_BYTES": "1",
        "ENGSYS_MEMORY_MAX_BYTES": "1",
        "ENGSYS_FREE_BYTES": "999999999999",
        "ENGSYS_LOG_RETENTION_DAYS": "999",
        "ENGSYS_LOG_MAX_BYTES": "9999999999",
        "ENGSYS_LOG_BACKUP_COUNT": "99",
        "ENGSYS_DNS_RESOLVER": "fd00:0:0:0::53",
    }
    config = host_settings(values)
    assert config.memory_high == config.memory_max == 1
    assert config.free_bytes == 999999999999
    assert (config.days, config.log_bytes, config.log_backups) == (999, 9999999999, 99)
    assert config.dns == "fd00::53"


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("ENGSYS_DATA_MOUNT", "/srv"),
        ("ENGSYS_DATA_MOUNT", "/opt/example"),
        ("ENGSYS_LOG_RETENTION_DAYS", "1000"),
        ("ENGSYS_LOG_MAX_BYTES", "0"),
        ("ENGSYS_LOG_MAX_BYTES", "10000000000"),
        ("ENGSYS_LOG_BACKUP_COUNT", "0"),
        ("ENGSYS_LOG_BACKUP_COUNT", "100"),
        ("ENGSYS_MEMORY_HIGH_BYTES", "0"),
        ("ENGSYS_MEMORY_MAX_BYTES", "1000000000000"),
        ("ENGSYS_FREE_BYTES", "0"),
        ("ENGSYS_RUNNER_USER", "U"),
        ("ENGSYS_RUNNER_GROUP", "x" * 32),
        ("ENGSYS_RUNNER_LABEL", "x" * 64),
    ],
)
def test_host_validation_rejects_out_of_bounds_explicit_options(values, env, value):
    values[env] = value
    with pytest.raises(InstallError, match=env):
        host_settings(values)


def test_probe_calls_network_and_artifact_checks_in_real_execution_order(
    service,
    monkeypatch,
    tmp_path,
):
    home = Path(service.home)
    for name in ("_work", "_diag", "_temp"):
        (home / name).mkdir(parents=True)
    calls = []

    def path_check(path, flags):
        calls.append(("access", path, flags))
        return False

    def open_url(url, **kwargs):
        calls.append(("urlopen", url, kwargs))
        from contextlib import nullcontext

        return nullcontext(SimpleNamespace(status=200))

    def connect(address, **kwargs):
        calls.append(("connect", address, kwargs))
        raise TimeoutError("expected filtered loopback")

    def output(*args):
        calls.append(("output", *args))
        return "version"

    monkeypatch.setattr(runtime, "disk_check", lambda value: calls.append(("disk", value)))
    monkeypatch.setattr(runtime, "probe_archive", lambda path: calls.append(("archive", path)))
    monkeypatch.setattr(runtime.os, "access", path_check)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(runtime.socket, "create_connection", connect)
    monkeypatch.setattr(runtime, "output", output)
    runtime.probe(service, 41325, ["other-home", "host-tmp"])
    assert calls == [
        ("disk", service),
        ("access", "other-home", os.R_OK),
        ("access", "host-tmp", os.R_OK),
        ("archive", home),
        ("urlopen", "https://github.com/", {"timeout": 10}),
        ("output", str(home / "bin/Runner.Listener"), "--version"),
        ("output", str(Path(runtime.__file__).with_name("gitleaks")), "version"),
        ("connect", ("127.0.0.1", 41325), {"timeout": 1}),
    ]


def test_runtime_output_preserves_argument_boundaries(monkeypatch):
    calls = []

    def check_output(args, **kwargs):
        calls.append((args, kwargs))
        return "result\n"

    monkeypatch.setattr(runtime.subprocess, "check_output", check_output)
    assert runtime.output("command", "arg with spaces") == "result\n"
    assert calls == [(("command", "arg with spaces"), {"text": True})]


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


@pytest.mark.usefixtures("bounded_time")
def test_both_installers_accept_the_documented_include_order(monkeypatch):
    both = f"flush ruleset\n{vm_network.HOST_INCLUDE}\n{runner.firewall.HOST_INCLUDE}\n"
    swapped = f"flush ruleset\n{runner.firewall.HOST_INCLUDE}\n{vm_network.HOST_INCLUDE}\n"
    install_vm.check_include(both)
    install_vm.check_include(swapped)
    monkeypatch.setattr(runner, "root_text", lambda path: swapped)
    with pytest.raises(InstallError, match="is not its last line"):
        runner.check_firewall(installed=True)
