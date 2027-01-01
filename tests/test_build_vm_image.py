import subprocess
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
    assert ("--memsize", "4096") in pairs
    extract = next(i for i, a in enumerate(args) if a.startswith("tar -xzf /tmp/actions"))
    npm = args.index(builder.remove_bundled_npm("/opt/actions-runner/externals/node24"))
    # The scan sees the finished image: after npm is gone and the last change to the system.
    scan = (
        "tar -xzf /var/tmp/engsys-scan/trivy.tar.gz -C /var/tmp/engsys-scan trivy "
        "&& python3 -I /var/tmp/engsys-scan/vm_image_scan.py /var/tmp/engsys-scan "
        "&& rm -rf /var/tmp/engsys-scan"
    )
    assert extract < npm < args.index("apt-get clean") < args.index(scan) == len(args) - 3
    for name in ("trivy.tar.gz", "vm_image_scan.py"):
        assert ("--upload", f"{tmp_path / name}:/var/tmp/engsys-scan/{name}") in pairs
    # Crash dumps are off: the packages go, the crash kernel goes, and no core file is written.
    assert builder.CRASH_PACKAGES == ("kdump-tools", "linux-crashdump")
    assert ("--run-command", builder.remove_packages(builder.CRASH_PACKAGES)) in pairs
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
    documented = {
        "apport.service",
        "kdump-tools.service",
        "systemd-coredump.socket",
        "whoopsie.service",
        "cron.service",
        "rsyslog.service",
        "multipathd.service",
        "iscsid.service",
        "motd-news.timer",
        "man-db.timer",
        "fstrim.timer",
    }
    assert documented <= set(builder.MASKED)
    assert len(set(builder.MASKED)) == len(builder.MASKED)
    for kept in ("docker.service", "containerd.service", builder.GUEST_UNIT):
        assert kept not in builder.MASKED
    # The report comes last, so it shows the finished image.
    assert args[-2:] == ["--run-command", builder.report()]
    upload = args.index(f"{tmp_path / 'actions-runner.tar.gz'}:/tmp/actions-runner.tar.gz")
    assert upload < extract


REPORT_TEXT = (
    f"{builder.REPORT_UNITS}\n  engsys-vm-guest.service\n"
    f"{builder.REPORT_KERNEL}\n  linux /vmlinuz root=/dev/sda1\n"
)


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
        if args[0] == str(tools / "virt-customize"):
            stage = Path(args[4]).parent
            assert (stage / "vm_guest.py").read_bytes() == (SOURCE / "vm_guest.py").read_bytes()
            assert (stage / "vm_image_scan.py").read_bytes() == (
                SOURCE / "vm_image_scan.py"
            ).read_bytes()
            assert (stage / builder.GUEST_UNIT).read_text(encoding="utf-8") == builder.guest_unit()
        if args[:2] == ("test", "!") and Path(args[-1]).exists():
            raise builder.subprocess.CalledProcessError(1, args)
        if args[:2] == (str(tools / "qemu-img"), "convert"):
            Path(args[-1]).write_bytes(b"image")
        if args[0] == str(tools / "virt-cat"):
            return REPORT_TEXT
        if args[0] == "install":
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        if args[0] in ("ln", "rm"):
            builder.subprocess.run(args, check=True)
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
        ("trivy.tar.gz", builder.TRIVY_SHA256),
    ]
    assert [item[0] for item in downloads] == [
        VALUES["ENGSYS_VM_BUILD_CLOUD_IMAGE_URL"],
        "https://github.com/actions/runner/releases/download/"
        f"v{builder.RUNNER_VERSION}/actions-runner-linux-x64-{builder.RUNNER_VERSION}.tar.gz",
        "https://get.trivy.dev/trivy?type=tar.gz&version=0.77.0&os=linux&arch=amd64",
    ]
    qemu = str(tools / "qemu-img")
    assert calls[0] == (("test", "!", "-e", str(target)), True)
    del calls[0]
    assert [call[0][:2] for call in calls] == [
        (qemu, "convert"),
        (qemu, "resize"),
        (builder.VIRT_CUSTOMIZE, "--format"),
        (str(tools / "virt-cat"), "-a"),
        ("install", "-m"),
        ("ln", "-T"),
        ("rm", "-f"),
    ]
    work = calls[2][0][4]
    cloud = str(Path(work).with_name("cloud.img"))
    assert calls[0][0] == (qemu, "convert", "-O", "qcow2", cloud, work)
    assert calls[1][0] == (qemu, "resize", "-q", work, "16G")
    assert calls[2][1] is True and calls[3][1] is True and calls[4][1] is True
    assert calls[3][0][2:] == (calls[2][0][4], builder.REPORT)
    assert calls[4][0][:6] == ("install", "-m", "0640", "-o", "root", "-g")
    part = calls[4][0][-1]
    assert calls[4][0][6:][0] == "engsys-vm"
    assert part.startswith(f"{target}.") and part.endswith(".part")
    assert calls[5] == (("ln", "-T", part, str(target)), True)
    assert calls[6] == (("rm", "-f", part), True)
    assert list(image.parent.iterdir()) == [target] and target.read_bytes() == b"image"
    # The report, then how to use the image: a new image in the same folder needs no restart.
    assert capsys.readouterr().out.endswith(
        f"{REPORT_TEXT}"
        "Built. To use it, set these and run the VM installer with --apply:\n"
        f"ENGSYS_VM_IMAGE={target}\n"
        f"ENGSYS_VM_IMAGE_SHA256={builder.hashlib.sha256(b'image').hexdigest()}\n"
    )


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


def test_build_keeps_the_image_that_another_build_placed_first(host, monkeypatch, capsys):
    calls, _, image, tools = host
    values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    target = image.parent / "base-202612220905.qcow2"
    fake = builder.command

    def command(*args, **kwargs):
        if args[0] == str(tools / "virt-cat"):
            # The other build places its image after this one's name check.
            target.write_bytes(b"other")
        return fake(*args, **kwargs)

    monkeypatch.setattr(builder, "command", command)
    with pytest.raises(builder.InstallError) as stopped:
        builder.build(values, apply=True, source=SOURCE, now=NOW)
    assert str(stopped.value) == (
        f"Cannot place the image at {target}. If another build took that name, "
        "run the build again in a minute."
    )
    assert target.read_bytes() == b"other" and list(image.parent.iterdir()) == [target]
    assert calls[-1][0][:2] == ("rm", "-f")
    assert "Built." not in capsys.readouterr().out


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


@pytest.mark.parametrize(
    "text",
    [
        "",
        REPORT_TEXT.replace(builder.REPORT_KERNEL, "Kernel:"),
        REPORT_TEXT.replace(builder.REPORT_UNITS, "Units:"),
        REPORT_TEXT.replace("engsys-vm-guest.service", "other.service"),
        REPORT_TEXT.replace("  linux /vmlinuz root=/dev/sda1\n", ""),
        REPORT_TEXT.replace("  linux", "  linuxefi-like"),
    ],
)
def test_checked_report_refuses_an_incomplete_report(text):
    with pytest.raises(builder.InstallError, match="incomplete"):
        builder.checked_report(text)
    assert builder.checked_report(REPORT_TEXT) == REPORT_TEXT


def test_build_stops_on_an_incomplete_report(host, monkeypatch):
    calls, _, image, _ = host
    values = VALUES | {"ENGSYS_VM_IMAGE": str(image)}
    monkeypatch.setattr(builder, "REPORT_KERNEL", "Missing section:")
    with pytest.raises(builder.InstallError, match="incomplete"):
        builder.build(values, apply=True, source=SOURCE, now=NOW)
    assert calls[-1][0][0] != "install"


def fake_tools(folder: Path, scripts: dict[str, str]) -> dict[str, str]:
    folder.mkdir()
    for name, body in scripts.items():
        (folder / name).write_text("#!/bin/sh\n" + body)
        (folder / name).chmod(0o755)
    return {"PATH": f"{folder}:/usr/bin:/bin"}


def shell(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)


# dpkg-query's last argument is the package. 1 means it is unknown, 2 a fatal error.
QUERY = """case "$3" in
  kdump-tools) printf installed ;;
  linux-crashdump) printf "$CRASHDUMP_STATE" ;;
  *) exit 1 ;;
esac
"""


def test_remove_packages_purges_only_the_installed_ones(tmp_path):
    log = tmp_path / "purged"
    env = fake_tools(tmp_path / "bin", {"dpkg-query": QUERY, "dpkg": f'echo "$@" > {log}\n'})
    script = builder.remove_packages(("kdump-tools", "linux-crashdump", "absent"))
    assert shell(script, env | {"CRASHDUMP_STATE": "config-files"}).returncode == 0
    assert log.read_text() == "--purge kdump-tools\n"
    assert (
        shell(
            builder.remove_packages(builder.CRASH_PACKAGES), env | {"CRASHDUMP_STATE": "installed"}
        ).returncode
        == 0
    )
    assert log.read_text() == "--purge kdump-tools linux-crashdump\n"
    log.unlink()
    env = env | {"CRASHDUMP_STATE": "config-files"}
    assert shell(builder.remove_packages(("linux-crashdump", "absent")), env).returncode == 0
    assert not log.exists()


def test_remove_packages_stops_on_a_failed_query_or_a_refused_purge(tmp_path):
    log = tmp_path / "purged"
    env = fake_tools(tmp_path / "bin", {"dpkg-query": "exit 2\n", "dpkg": f"touch {log}\n"})
    run = shell(builder.remove_packages(builder.CRASH_PACKAGES), env)
    assert run.returncode == 2 and "Cannot query the package kdump-tools" in run.stderr
    assert not log.exists()
    # dpkg refuses to remove a package that another one needs.
    env = fake_tools(tmp_path / "refuse", {"dpkg-query": QUERY, "dpkg": "exit 1\n"})
    assert shell(builder.remove_packages(builder.CRASH_PACKAGES), env).returncode == 1


def test_remove_bundled_npm_keeps_node_and_stops_without_it(tmp_path):
    node = tmp_path / "node24"
    gone = ("lib/node_modules/npm", "lib/node_modules/corepack")
    for folder in (*gone, "lib/node_modules/kept", "bin"):
        (node / folder).mkdir(parents=True)
    (node / "lib/node_modules/npm/cli.js").write_text("")
    (node / "bin/node").write_text("")
    (node / "bin/node").chmod(0o755)
    for name in ("npm", "npx", "corepack"):
        (node / "bin" / name).symlink_to("../lib/node_modules/npm/cli.js")
    command = builder.remove_bundled_npm(str(node))
    assert shell(command, {"PATH": "/usr/bin:/bin"}).returncode == 0
    assert [p.name for p in (node / "bin").iterdir()] == ["node"]
    assert [p.name for p in (node / "lib/node_modules").iterdir()] == ["kept"]
    (node / "bin/node").unlink()
    assert shell(command, {"PATH": "/usr/bin:/bin"}).returncode != 0


def crash_kernel_command(root: Path) -> str:
    return builder.NO_CRASH_KERNEL.replace(builder.GRUB_BOOT, str(root / "boot"))


ENTRY = "menuentry 'Ubuntu' {\n\tlinux /vmlinuz root=/dev/sda1 \\\n\t\tcrashkernel=512M\n}\n"
CLEAN = "menuentry 'Ubuntu' {\n\tlinux /vmlinuz root=/dev/sda1\n}\n"


def boot_tree(root: Path, entry: str, regenerated: str) -> tuple[Path, dict[str, str]]:
    (root / "boot").mkdir()
    cfg = root / "boot" / "grub.cfg"
    cfg.write_text(entry)
    marker = root / "regenerated"
    source = root / "regenerated.cfg"
    source.write_text(regenerated)
    update = f"touch {marker}\ncat {source} > {cfg}\n"
    return marker, fake_tools(root / "bin", {"update-grub": update})


@pytest.mark.parametrize(("regenerated", "code"), [(CLEAN, 0), (ENTRY, 1)])
def test_no_crash_kernel_regenerates_once_and_fails_if_it_remains(tmp_path, regenerated, code):
    # The reservation is on a continued line of the kernel command.
    marker, env = boot_tree(tmp_path, ENTRY, regenerated)
    run = shell(crash_kernel_command(tmp_path), env)
    assert marker.exists() and run.returncode == code
    assert ("Remove crashkernel= from the GRUB settings" in run.stderr) == (code == 1)


def test_no_crash_kernel_ignores_comments_and_other_files(tmp_path):
    marker, env = boot_tree(tmp_path, "# crashkernel= in a comment\n" + CLEAN, CLEAN)
    # An unused custom.cfg is not a boot entry.
    (tmp_path / "boot" / "custom.cfg").write_text(ENTRY)
    assert shell(crash_kernel_command(tmp_path), env).returncode == 0
    assert not marker.exists()


def test_no_crash_kernel_fails_when_it_cannot_read_the_boot_entries(tmp_path):
    marker, env = boot_tree(tmp_path, CLEAN, CLEAN)
    (tmp_path / "boot" / "grub.cfg").unlink()
    run = shell(crash_kernel_command(tmp_path), env)
    assert run.returncode == 2 and "Cannot read the GRUB configuration" in run.stderr
    assert not marker.exists()


UNITS = "engsys-vm-guest.service enabled enabled\ncron.service enabled enabled\n"


def report_command(root: Path) -> str:
    return (
        builder.report()
        .replace(str(Path(builder.REPORT).parent), str(root / "state"))
        .replace(builder.GRUB_BOOT, str(root / "boot"))
    )


def report_tree(root: Path, units: str, status: int = 0) -> dict[str, str]:
    (root / "boot").mkdir()
    (root / "boot" / "grub.cfg").write_text(
        "menuentry 'Ubuntu' {\n\tlinux /vmlinuz root=/dev/sda1 quiet\n}\n"
        "menuentry 'Ubuntu, recovery' {\n\tlinux /vmlinuz root=/dev/sda1 single\n}\n"
    )
    return fake_tools(root / "bin", {"systemctl": f"printf '{units}'\nexit {status}\n"})


def test_report_lists_the_enabled_unit_files_and_kernel_lines(tmp_path):
    env = report_tree(tmp_path, UNITS)
    (tmp_path / "scratch").mkdir()
    env["TMPDIR"] = str(tmp_path / "scratch")
    # Files that the image already has stay as they are.
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "units").write_text("keep")
    (tmp_path / "state" / "kernel").write_text("keep")
    assert shell(report_command(tmp_path), env).returncode == 0
    text = (tmp_path / "state" / Path(builder.REPORT).name).read_text()
    assert text == (
        f"{builder.REPORT_UNITS}\n  engsys-vm-guest.service\n  cron.service\n"
        f"{builder.REPORT_KERNEL}\n  menuentry 'Ubuntu' {{\n  linux /vmlinuz root=/dev/sda1 quiet\n"
        f"  menuentry 'Ubuntu, recovery' {{\n  linux /vmlinuz root=/dev/sda1 single\n"
    )
    assert builder.checked_report(text) == text
    assert sorted(path.name for path in (tmp_path / "state").iterdir()) == [
        "image-report.txt",
        "kernel",
        "units",
    ]
    assert (tmp_path / "state" / "units").read_text() == "keep"
    assert (tmp_path / "state" / "kernel").read_text() == "keep"
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.mark.parametrize("case", ["systemctl fails", "no guest unit", "no grub.cfg"])
def test_report_stops_on_an_error(tmp_path, case):
    units = "cron.service enabled enabled\n" if case == "no guest unit" else UNITS
    env = report_tree(tmp_path, units, 1 if case == "systemctl fails" else 0)
    if case == "no grub.cfg":
        (tmp_path / "boot" / "grub.cfg").unlink()
    assert shell(report_command(tmp_path), env).returncode != 0
    assert not (tmp_path / "state" / Path(builder.REPORT).name).exists()
