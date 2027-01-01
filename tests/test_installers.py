import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import install_common as common


@pytest.fixture
def pilot(tmp_path):
    return SimpleNamespace(
        mount=tmp_path / "ci-data", service_user="test-runner", service_group="test-runner"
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

    def open_url(request, *, timeout):
        requests.append((request.full_url, request.get_header("User-agent"), timeout))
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
    assert requests == [(url, "engsys", 60)] * 3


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
            "stderr": None,
        }
        return SimpleNamespace(stdout="result")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(common.os, "geteuid", lambda: 1000)
    assert (
        common.command("example", "arg with spaces", sudo=True, capture=True, stdin="input")
        == "result"
    )


def test_command_as_root_runs_without_sudo(monkeypatch):
    seen = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **options: seen.append(argv) or SimpleNamespace(stdout="")
    )
    monkeypatch.setattr(common.os, "geteuid", lambda: 0)
    common.command("example", "argument", sudo=True)
    assert seen == [("example", "argument")]


@pytest.fixture
def identities(pilot, monkeypatch, tmp_path):
    records = tmp_path / "identities"
    receipt = records / f"{pilot.service_user}.json"
    group = SimpleNamespace(gr_name=pilot.service_group, gr_gid=302, gr_mem=[])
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
    monkeypatch.setattr(common.grp, "getgrall", lambda: list(state.groups.values()))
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


@pytest.mark.parametrize("shared", ["primary", "supplementary", "alias"])
def test_refuses_to_reuse_a_shared_or_privileged_identity(pilot, identities, shared):
    common.initialize_account(pilot.service_user, pilot.service_group, pilot.mount)
    if shared == "primary":
        identities.users["other"] = SimpleNamespace(pw_name="other", pw_gid=302)
    elif shared == "alias":
        identities.groups["other"] = SimpleNamespace(gr_name="other", gr_gid=302)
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
        assert options == {
            "check": True,
            "text": True,
            "input": None,
            "stdout": None,
            "stderr": None,
        }
        return SimpleNamespace(stdout=None)

    monkeypatch.setattr(subprocess, "run", run)
    assert common.command("example", "argument") == ""


def test_command_quiet_hides_the_error_message(monkeypatch):
    seen = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **options: seen.append(options) or SimpleNamespace(stdout=""),
    )
    common.command("cat", "missing", quiet=True)
    assert seen[0]["stderr"] is subprocess.DEVNULL


@pytest.mark.parametrize(
    ("release", "supported"),
    [
        ({"ID": "ubuntu", "VERSION_ID": "24.04"}, True),
        ({"ID": "ubuntu", "VERSION_ID": "26.04"}, True),
        ({"ID": "ubuntu", "VERSION_ID": "22.04"}, False),
        ({"ID": "debian", "VERSION_ID": "26.04"}, False),
        ({}, False),
    ],
)
def test_require_ubuntu_enforces_platform_support(release, supported, monkeypatch):
    monkeypatch.setattr(common.platform, "freedesktop_os_release", lambda: release)
    if supported:
        common.require_ubuntu("24.04", "26.04")
    else:
        with pytest.raises(
            common.InstallError, match=r"^Run this installer on Ubuntu 24\.04, 26\.04\.$"
        ):
            common.require_ubuntu("24.04", "26.04")
