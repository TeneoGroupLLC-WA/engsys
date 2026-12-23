import io
import ipaddress
import json
import tarfile
import time

import pytest

from install import vm_guest as guest
from install import vm_launcher, vm_network
from tests.test_vm_network import VALUES

NAME = "engsys-vm-host-a_3-0a1b2c3d"
NETWORK = vm_network.parse(VALUES)
NAPS = []


def write_seed(tmp_path, name=NAME, config="Q09ORklH", network=None):
    path = tmp_path / "vdb"
    path.write_bytes(vm_launcher.seed(name, config, network or NETWORK.guest(3)))
    return path


def tar(tmp_path, files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for member, data in files.items():
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    path = tmp_path / "vdb"
    path.write_bytes(buffer.getvalue() + b"\0" * 4096)
    return path


def test_read_seed_round_trips_the_launcher_seed(tmp_path):
    seed = guest.read_seed(write_seed(tmp_path))
    assert seed == guest.Seed(
        name=NAME,
        config="Q09ORklH",
        address=ipaddress.IPv4Interface("10.231.0.5/24"),
        gateway=ipaddress.IPv4Address("10.231.0.1"),
        resolvers=(ipaddress.IPv4Address("192.0.2.53"), ipaddress.IPv4Address("198.51.100.53")),
        mac="52:54:00:e5:00:03",
    )


def good():
    return {
        "engsys/name": NAME.encode(),
        "engsys/jitconfig": b"Q09ORklH",
        "engsys/network.json": json.dumps(NETWORK.guest(3)).encode(),
    }


@pytest.mark.parametrize(
    "change,message",
    [
        ({"engsys/name": None}, "incomplete"),
        ({"engsys/name": b"\xff"}, "incomplete"),
        ({"engsys/network.json": b"{"}, "incomplete"),
        ({"engsys/name": b"other-runner"}, "invalid runner name"),
        ({"engsys/jitconfig": b"a b"}, "invalid runner configuration"),
        ({"engsys/jitconfig": b""}, "invalid runner configuration"),
        ({"engsys/network.json": b"{}"}, "invalid network settings"),
        ({"engsys/network.json": b"[]"}, "invalid network settings"),
    ],
)
def test_read_seed_rejects_bad_files(tmp_path, change, message):
    files = {k: v for k, v in (good() | change).items() if v is not None}
    with pytest.raises(guest.SeedError, match=message):
        guest.read_seed(tar(tmp_path, files))


@pytest.mark.parametrize(
    "change",
    [
        {"gateway": "10.9.0.1"},
        {"resolvers": []},
        {"resolvers": ["192.0.2.1"] * 4},
        {"mac": "52:54:00:aa:00:03"},
        {"address": "10.231.0.5/33"},
    ],
)
def test_read_seed_rejects_inconsistent_network(tmp_path, change):
    with pytest.raises(guest.SeedError, match="network settings"):
        guest.read_seed(write_seed(tmp_path, network=NETWORK.guest(3) | change))


def test_read_seed_ignores_other_members_and_oversized_files(tmp_path):
    files = good() | {"other/x": b"x", "engsys/big": b"y" * (guest.LIMIT + 1)}
    assert guest.read_seed(tar(tmp_path, files)).name == NAME
    files = good() | {"engsys/jitconfig": b"Q" * (guest.LIMIT + 1)}
    with pytest.raises(guest.SeedError, match="incomplete"):
        guest.read_seed(tar(tmp_path, files))


def make_net(tmp_path, interfaces):
    net = tmp_path / "net"
    for name, address in interfaces.items():
        (net / name).mkdir(parents=True)
        if address is not None:
            (net / name / "address").write_text(address + "\n")
    return net


def test_interface_finds_the_device_by_mac(tmp_path):
    net = make_net(tmp_path, {"lo": "00:00:00:00:00:00", "bad": None, "ens3": "52:54:00:e5:00:03"})
    assert guest.interface("52:54:00:e5:00:03", net) == "ens3"
    with pytest.raises(guest.SeedError, match="52:54:00:e5:00:09"):
        guest.interface("52:54:00:e5:00:09", net)


class Calls:
    def __init__(self, codes=None):
        self.calls = []
        self.codes = codes or {}

    def __call__(self, args):
        self.calls.append(tuple(args))
        for prefix, code in self.codes.items():
            if tuple(args[: len(prefix)]) == prefix:
                return code
        return 0


def test_configure_sets_the_address_route_and_resolvers(tmp_path):
    resolv = tmp_path / "resolv.conf"
    resolv.symlink_to(tmp_path / "stub")
    run = Calls()
    guest.configure(guest.read_seed(write_seed(tmp_path)), run, "ens3", resolv)
    assert run.calls == [
        (guest.IP, "address", "flush", "dev", "ens3"),
        (guest.IP, "address", "add", "10.231.0.5/24", "dev", "ens3"),
        (guest.IP, "link", "set", "dev", "ens3", "up"),
        (guest.IP, "route", "replace", "default", "via", "10.231.0.1", "dev", "ens3"),
    ]
    assert not resolv.is_symlink() and resolv.read_text() == (
        "nameserver 192.0.2.53\nnameserver 198.51.100.53\n"
    )
    failing = Calls({(guest.IP, "address", "add"): 2})
    with pytest.raises(guest.SeedError, match="address add 10.231.0.5/24 dev ens3 failed"):
        guest.configure(guest.read_seed(write_seed(tmp_path)), failing, "ens3", resolv)


def test_grow_resizes_only_after_growpart_succeeds_or_has_nothing_to_do():
    for code, resized in ((0, True), (1, True), (2, False)):
        run = Calls({(guest.GROWPART,): code})
        guest.grow(run)
        assert ((guest.RESIZE2FS, "/dev/vda1") in run.calls) is resized
        assert run.calls[0] == (guest.GROWPART, "/dev/vda", "1")


def make_proc(tmp_path, available_kib, stalled_us=2_500_000, kills=1):
    proc = tmp_path / "proc"
    (proc / "pressure").mkdir(parents=True, exist_ok=True)
    (proc / "meminfo").write_text(
        f"MemTotal:        8000000 kB\nMemAvailable:    {available_kib} kB\nShmem: 0 kB\n"
    )
    (proc / "pressure" / "memory").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=" + str(stalled_us) + "\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"
    )
    (proc / "vmstat").write_text(f"nr_free_pages 10\noom_kill {kills}\n")
    return proc


def test_memory_watch_reports_the_lowest_available_memory(tmp_path):
    # Boot already stalled 1 s and killed one process; the report counts only the job.
    proc = make_proc(tmp_path, 4_096_000, stalled_us=1_000_000, kills=1)
    watch = guest.MemoryWatch(proc, interval=3600)
    watch.start()
    make_proc(tmp_path, 1_024_000)
    watch.sample()
    make_proc(tmp_path, 6_144_000, stalled_us=3_500_000, kills=2)
    assert watch.report() == (
        "Guest memory: lowest available 1000 MiB of 7812 MiB; stalled on memory 2.5 s; OOM kills 1."
    )
    assert watch.done.is_set()
    watch.thread.join(timeout=5)
    assert not watch.thread.is_alive()


def test_memory_watch_leaves_out_totals_without_a_start_reading(tmp_path):
    proc = make_proc(tmp_path, 4_096_000)
    (proc / "vmstat").write_text("nr_free_pages 1\n")
    (proc / "pressure" / "memory").write_text("some broken\n")
    watch = guest.MemoryWatch(proc, interval=3600)
    watch.start()
    make_proc(tmp_path, 4_096_000, stalled_us=9_000_000, kills=3)
    assert watch.report() == "Guest memory: lowest available 4000 MiB of 7812 MiB."


def test_memory_watch_samples_in_the_background(tmp_path):
    proc = make_proc(tmp_path, 4_096_000)
    watch = guest.MemoryWatch(proc, interval=0.01)
    watch.start()
    make_proc(tmp_path, 512_000)
    for _ in range(500):
        if watch.lowest == 500:
            break
        time.sleep(0.01)
    assert watch.lowest == 500
    watch.report()


def test_memory_watch_reports_what_it_can(tmp_path):
    assert guest.MemoryWatch(tmp_path / "none").report() == "Guest memory: unavailable."
    proc = make_proc(tmp_path, 2048)
    (proc / "pressure" / "memory").write_text("some broken\n")
    (proc / "vmstat").write_text("nr_free_pages 1\n")
    assert guest.MemoryWatch(proc).report() == "Guest memory: lowest available 2 MiB of 7812 MiB."


def test_main_runs_the_runner_once_then_powers_off(tmp_path, capsys):
    net = make_net(tmp_path, {"ens3": "52:54:00:e5:00:03"})
    run = Calls({(guest.RUNUSER,): 7})
    watch = guest.MemoryWatch(make_proc(tmp_path, 4_096_000), interval=3600)
    status = guest.main(
        [],
        run,
        write_seed(tmp_path),
        net,
        tmp_path / "resolv.conf",
        sleep=NAPS.append,
        watch=watch,
    )
    assert status == 7
    assert (
        guest.RUNUSER,
        "-u",
        "runner",
        "--",
        "/opt/actions-runner/run.sh",
        "--jitconfig",
        "Q09ORklH",
    ) in run.calls
    assert run.calls[-1] == (guest.SYSTEMCTL, "poweroff", "--no-block")
    assert run.calls[0] == (guest.UDEVADM, "settle", "--timeout=60")
    engine = run.calls.index(
        (
            guest.TIMEOUT,
            "300",
            guest.SYSTEMCTL,
            "start",
            "containerd.service",
            "docker.service",
        )
    )
    route = next(i for i, call in enumerate(run.calls) if call[1:3] == ("route", "replace"))
    assert route < engine < next(i for i, c in enumerate(run.calls) if c[0] == guest.RUNUSER)
    out = capsys.readouterr().out
    assert f"Starting runner {NAME}." in out and "Runner exited with status 7." in out
    assert "Guest memory: lowest available 4000 MiB of 7812 MiB" in out
    assert watch.done.is_set()
    assert "Q09ORklH" not in out


def test_main_powers_off_when_setup_fails(tmp_path, capsys):
    run = Calls()
    naps = []
    assert (
        guest.main([], run, tmp_path / "missing", tmp_path, tmp_path / "resolv", naps.append) == 1
    )
    assert naps == [1] * 59
    assert run.calls == [(guest.SYSTEMCTL, "poweroff", "--no-block")]
    assert "Guest setup failed" in capsys.readouterr().err
    (tmp_path / "junk").write_bytes(b"not a tar" * 100)
    run = Calls()
    assert guest.main([], run, tmp_path / "junk", tmp_path, tmp_path / "resolv", NAPS.append) == 1
    assert run.calls == [(guest.SYSTEMCTL, "poweroff", "--no-block")]


def test_main_powers_off_when_the_container_engine_fails(tmp_path):
    net = make_net(tmp_path, {"ens3": "52:54:00:e5:00:03"})
    run = Calls({(guest.TIMEOUT,): 124})
    assert (
        guest.main([], run, write_seed(tmp_path), net, tmp_path / "resolv.conf", NAPS.append) == 1
    )
    assert not [call for call in run.calls if call[0] == guest.RUNUSER]
    assert run.calls[-1] == (guest.SYSTEMCTL, "poweroff", "--no-block")


def test_wait_retries_a_late_device_for_a_minute():
    tries = []

    def late():
        tries.append(1)
        if len(tries) < 5:
            raise guest.SeedError("not yet")
        return "ens3"

    naps = []
    assert guest.wait(late, naps.append) == "ens3"
    assert naps == [1] * 4

    def never():
        raise OSError("absent")

    naps.clear()
    with pytest.raises(OSError, match="absent"):
        guest.wait(never, naps.append)
    assert len(naps) == 59


def test_main_waits_for_a_late_interface(tmp_path):
    net = tmp_path / "net"
    net.mkdir()
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            make_net(tmp_path, {"ens3": "52:54:00:e5:00:03"})

    run = Calls()
    assert guest.main([], run, write_seed(tmp_path), net, tmp_path / "resolv.conf", nap) == 0
    assert naps == [1, 1, 1]
    assert (guest.IP, "address", "add", "10.231.0.5/24", "dev", "ens3") in run.calls
