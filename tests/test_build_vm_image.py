import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from install import build_vm_image as builder
from install import install_vm, vm_controller
from tests.test_install_vm import VALUES as INSTALL_VALUES

SOURCE = Path(builder.__file__).resolve().parent
NOW = datetime(2026, 12, 22, 9, 5, tzinfo=UTC)
VALUES = INSTALL_VALUES | {
    "ENGSYS_VM_BUILD_CLOUD_IMAGE_URL": "https://cloud-images.example/noble.img",
    "ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256": "b" * 64,
    "ENGSYS_VM_BUILD_PACKAGES": "golang-go, nodejs make",
}


def test_build_settings_merge_packages_and_validate():
    url, digest, packages, image, group = builder.build_settings(VALUES)
    assert url == "https://cloud-images.example/noble.img" and digest == "b" * 64
    assert packages == tuple(sorted({*builder.PACKAGES, "golang-go", "nodejs", "make"}))
    assert image == Path("/srv/engsys/vm/base.qcow2") and group == "engsys-vm"


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_BUILD_CLOUD_IMAGE_URL": "http://x/y.img"}, "HTTPS URL"),
        ({"ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256": "B" * 64}, "SHA-256"),
        ({"ENGSYS_VM_BUILD_PACKAGES": "ok bad;pkg"}, "invalid package name: bad;pkg"),
        ({"ENGSYS_VM_VCPUS": "0"}, "ENGSYS_VM_VCPUS"),
        ({"ENGSYS_VM_MAX": "0"}, "ENGSYS_VM_MAX"),
        ({"ENGSYS_VM_DISK_GIB": "15"}, "ENGSYS_VM_DISK_GIB to a whole number from 16"),
    ],
)
def test_build_settings_reject_bad_values(change, message):
    with pytest.raises(builder.InstallError, match=message):
        builder.build_settings(VALUES | change)


def test_build_keys_pass_the_controller_and_stay_out_of_runtime_settings():
    vm_controller.parse(
        {k: v for k, v in VALUES.items() if k.startswith("ENGSYS_VM_")}
        | {"ENGSYS_GITHUB_APP_ID": "1", "ENGSYS_GITHUB_APP_KEY_FILE": "/etc/k"}
    )
    chosen = install_vm.vm_settings(VALUES)
    assert not [key for key in chosen if key.startswith("ENGSYS_VM_BUILD_")]
    with pytest.raises(ValueError, match="Unknown VM setting ENGSYS_VM_BUILDX"):
        vm_controller.parse(VALUES | {"ENGSYS_VM_BUILDX": "1"})


def test_guest_unit_runs_the_guest_program_once_after_docker():
    unit = builder.guest_unit()
    for line in (
        "Type=exec",
        "After=local-fs.target",
        "SuccessAction=poweroff",
        "FailureAction=poweroff",
        "ExecStart=/usr/bin/python3 -I /usr/local/lib/engsys/vm_guest.py",
        "StandardOutput=journal+console",
        "WantedBy=multi-user.target",
    ):
        assert f"\n{line}\n" in unit


def test_customize_installs_the_runner_and_locks_down_the_guest(tmp_path):
    args = builder.customize(tmp_path, ("docker.io", "git"))
    assert args[:5] == [
        builder.VIRT_CUSTOMIZE,
        "--format",
        "qcow2",
        "--add",
        str(tmp_path / "work.qcow2"),
    ]
    pairs = list(zip(args, args[1:], strict=False))
    assert ("--install", "docker.io,git") in pairs
    assert ("--root-password", "disabled") in pairs
    assert ("--touch", "/etc/cloud/cloud-init.disabled") in pairs
    assert ("--truncate", "/etc/machine-id") in pairs
    assert ("--upload", f"{tmp_path / 'vm_guest.py'}:/usr/local/lib/engsys/vm_guest.py") in pairs
    assert ("--run-command", "systemctl enable engsys-vm-guest.service") in pairs
    assert ("--run-command", "systemctl mask " + " ".join(builder.MASKED)) in pairs
    assert (
        "--run-command",
        "systemctl disable docker.service docker.socket containerd.service",
    ) in pairs
    assert "docker" not in builder.guest_unit()
    assert "ssh.service" in builder.MASKED and "systemd-resolved.service" in builder.MASKED
    assert args.index("--update") < args.index("--install")
    # Crash dumps are off: the packages go, the crash kernel goes, and no core file is written.
    purge = args.index(builder.remove_packages(builder.CRASH_PACKAGES))
    assert (
        args.index("--install") < purge < args.index("systemctl mask " + " ".join(builder.MASKED))
    )
    assert ("--run-command", builder.NO_CRASH_KERNEL) in pairs
    sysctl = "/etc/sysctl.d/99-engsys-no-core-dumps.conf:kernel.core_pattern=|/bin/false\n"
    assert ("--write", sysctl + "fs.suid_dumpable=0\n") in pairs
    limit = (
        "/etc/systemd/system.conf.d/99-engsys-no-core-dumps.conf:[Manager]\nDefaultLimitCORE=0\n"
    )
    assert ("--write", limit) in pairs
    for unit in ("apport.service", "kdump-tools.service", "systemd-coredump.socket"):
        assert unit in builder.MASKED
    assert len(set(builder.MASKED)) == len(builder.MASKED)
    # The report comes last, so it shows the finished image.
    assert args[-2:] == ["--run-command", builder.report()]
    assert builder.REPORT in builder.report()
    upload = args.index(f"{tmp_path / 'actions-runner.tar.gz'}:/tmp/actions-runner.tar.gz")
    extract = next(i for i, a in enumerate(args) if a.startswith("tar -xzf"))
    assert upload < extract


@pytest.fixture
def host(monkeypatch, tmp_path):
    calls = []
    image = tmp_path / "vm" / "base.qcow2"
    image.parent.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("virt-customize", "virt-cat", "qemu-img"):
        (tools / name).write_text("")
    monkeypatch.setattr(builder, "VIRT_CUSTOMIZE", str(tools / "virt-customize"))
    monkeypatch.setattr(builder, "VIRT_CAT", str(tools / "virt-cat"))
    monkeypatch.setattr(builder.vm_launcher, "QEMU_IMG", str(tools / "qemu-img"))
    downloads = []

    def download(url, target, expected):
        downloads.append((url, target.name, expected))
        target.write_bytes(b"data")

    def command(*args, sudo=False, capture=False):
        calls.append((args, sudo))
        if args[:2] == ("test", "!") and Path(args[-1]).exists():
            raise builder.subprocess.CalledProcessError(1, args)
        if args[:2] == (str(tools / "qemu-img"), "convert"):
            Path(args[-1]).write_bytes(b"image")
        if args[0] == str(tools / "virt-cat"):
            return "Enabled units:\n  engsys-vm-guest.service\n"
        return ""

    monkeypatch.setattr(builder, "download", download)
    monkeypatch.setattr(builder, "command", command)
    return calls, downloads, image, tools


def test_build_dry_run_reports_only(host, capsys):
    calls, downloads, image, _ = host
    values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    target = builder.build(values, apply=False, source=SOURCE, now=NOW)
    assert target == image.parent / "base-202612220905.qcow2"
    assert calls == [] and downloads == []
    assert "Actions runner" in capsys.readouterr().out


def test_build_downloads_customizes_and_places_the_image(host, capsys):
    calls, downloads, image, tools = host
    values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    target = builder.build(values, apply=True, source=SOURCE, now=NOW)
    assert [item[1:] for item in downloads] == [
        ("cloud.img", "b" * 64),
        ("actions-runner.tar.gz", builder.RUNNER_SHA256),
    ]
    assert downloads[1][0].endswith(f"actions-runner-linux-x64-{builder.RUNNER_VERSION}.tar.gz")
    qemu = str(tools / "qemu-img")
    assert calls[0] == (("test", "!", "-e", str(target)), True)
    del calls[0]
    assert [call[0][:2] for call in calls] == [
        (qemu, "convert"),
        (qemu, "resize"),
        (builder.VIRT_CUSTOMIZE, "--format"),
        (str(tools / "virt-cat"), "-a"),
        ("install", "-m"),
    ]
    assert calls[1][0][-1] == "16G"
    assert calls[2][1] is True and calls[3][1] is True and calls[4][1] is True
    assert calls[3][0][2:] == (calls[2][0][4], builder.REPORT)
    assert calls[4][0][:6] == ("install", "-m", "0640", "-o", "root", "-g")
    assert calls[4][0][6:][0] == "engsys-vm" and calls[4][0][-1] == str(target)
    out = capsys.readouterr().out
    assert "Enabled units:\n  engsys-vm-guest.service\n" in out
    assert f"ENGSYS_VM_IMAGE={target}" in out
    assert f"ENGSYS_VM_IMAGE_SHA256={builder.hashlib.sha256(b'image').hexdigest()}" in out


def test_build_refuses_missing_tools_or_an_existing_target(host):
    calls, _, image, tools = host
    values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    (image.parent / "base-202612220905.qcow2").write_text("")
    with pytest.raises(builder.InstallError, match="already exists"):
        builder.build(values, apply=True, source=SOURCE, now=NOW)
    assert [call[0][0] for call in calls] == ["test"]
    calls.clear()
    (tools / "virt-cat").unlink()
    with pytest.raises(builder.InstallError, match="virt-cat is missing"):
        builder.build(values, apply=True, source=SOURCE, now=NOW)
    (tools / "virt-customize").unlink()
    with pytest.raises(builder.InstallError, match="virt-customize is missing"):
        builder.build(values, apply=True, source=SOURCE, now=NOW)
    assert calls == []


def test_main_reports_failures(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    env.chmod(0o600)
    monkeypatch.setattr(builder, "guard_operator", lambda: None)
    monkeypatch.setattr(builder, "require_ubuntu", lambda *v: None)
    seen = []
    monkeypatch.setattr(
        builder, "build", lambda values, apply, source, now: seen.append((apply, source, now))
    )
    assert builder.main(["--env-file", str(env)], now=NOW) == 0
    assert seen == [(False, SOURCE, NOW)]
    assert builder.main(["--env-file", str(env), "--apply"]) == 0
    assert seen[-1][0] is True and seen[-1][2].tzinfo is UTC

    def fail(values, apply, source, now):
        raise builder.InstallError("Set ENGSYS_VM_BUILD_CLOUD_IMAGE_URL")

    monkeypatch.setattr(builder, "build", fail)
    assert builder.main(["--env-file", str(env)]) == 1
    assert "VM image build stopped: Set ENGSYS_VM_BUILD" in capsys.readouterr().err


def fake_tools(folder: Path, scripts: dict[str, str]) -> dict[str, str]:
    folder.mkdir()
    for name, body in scripts.items():
        (folder / name).write_text("#!/bin/sh\n" + body)
        (folder / name).chmod(0o755)
    return {"PATH": f"{folder}:/usr/bin:/bin"}


def test_remove_packages_purges_only_the_installed_ones(tmp_path):
    log = tmp_path / "purged"
    env = fake_tools(
        tmp_path / "bin",
        {
            # dpkg-query lists known packages and fails for the rest, as the real one does.
            "dpkg-query": "echo 'apport installed'; echo 'whoopsie config-files'; exit 1\n",
            "apt-get": f'echo "$@" > {log}\n',
        },
    )
    subprocess.run(
        ["sh", "-c", builder.remove_packages(builder.CRASH_PACKAGES)], env=env, check=True
    )
    assert log.read_text() == "purge -y apport\n"
    log.unlink()
    env = fake_tools(tmp_path / "none", {"dpkg-query": "exit 1\n", "apt-get": f"touch {log}\n"})
    subprocess.run(
        ["sh", "-c", builder.remove_packages(builder.CRASH_PACKAGES)], env=env, check=True
    )
    assert not log.exists()


def crash_kernel_command(root: Path) -> str:
    return builder.NO_CRASH_KERNEL.replace("/etc/default", str(root / "default")).replace(
        "/boot/grub/grub.cfg", str(root / "grub.cfg")
    )


@pytest.mark.skipif(sys.platform != "linux", reason="needs GNU sed and find")
@pytest.mark.parametrize("regenerated", ["clean", "still"])
def test_no_crash_kernel_strips_the_setting_and_fails_if_it_remains(tmp_path, regenerated):
    (tmp_path / "default" / "grub.d").mkdir(parents=True)
    grub = tmp_path / "default" / "grub"
    grub.write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet crashkernel=2G-:512M splash"\n')
    extra = tmp_path / "default" / "grub.d" / "kdump-tools.cfg"
    extra.write_text('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=512M"\n')
    other = tmp_path / "default" / "keep"
    other.write_text("crashkernel=1G\n")
    (tmp_path / "grub.cfg").write_text("  linux /vmlinuz root=/dev/sda1 crashkernel=512M\n")
    result = "linux /vmlinuz root=/dev/sda1\n" if regenerated == "clean" else "crashkernel=1\n"
    env = fake_tools(
        tmp_path / "bin", {"update-grub": f"printf '{result}' > {tmp_path / 'grub.cfg'}\n"}
    )
    run = subprocess.run(["sh", "-c", crash_kernel_command(tmp_path)], env=env, check=False)
    assert grub.read_text() == 'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\n'
    assert extra.read_text() == 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT"\n'
    assert other.read_text() == "crashkernel=1G\n"
    assert run.returncode == (0 if regenerated == "clean" else 1)


@pytest.mark.skipif(sys.platform != "linux", reason="needs GNU sed and find")
def test_no_crash_kernel_leaves_a_clean_image_alone(tmp_path):
    (tmp_path / "default").mkdir()
    (tmp_path / "default" / "grub").write_text('GRUB_CMDLINE_LINUX_DEFAULT=""\n')
    (tmp_path / "grub.cfg").write_text("linux /vmlinuz root=/dev/sda1\n")
    marker = tmp_path / "ran"
    env = fake_tools(tmp_path / "bin", {"update-grub": f"touch {marker}\n"})
    subprocess.run(["sh", "-c", crash_kernel_command(tmp_path)], env=env, check=True)
    assert not marker.exists()
