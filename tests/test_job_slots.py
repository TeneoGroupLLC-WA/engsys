import json
import socket
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import Mock

import pytest

from install import job_slots, runtime


@pytest.fixture
def queued_jobs(monkeypatch):
    processes = {pid: job_slots.Process(pid, pid + 100, 1) for pid in range(2, 12)}
    monkeypatch.setattr(job_slots, "process", processes.get)
    monkeypatch.setattr(job_slots, "read_limit", lambda: 2)
    return processes


def claim(database, processes, number):
    return job_slots.claim(database, processes[number * 2], processes[number * 2 + 1])


def test_five_runners_share_two_fifo_job_slots(queued_jobs):
    with closing(sqlite3.connect(":memory:")) as database:
        database.execute(job_slots.SCHEMA)
        assert [claim(database, queued_jobs, number) for number in range(1, 6)] == [
            True,
            True,
            False,
            False,
            False,
        ]
        # The first completed worker frees exactly one slot. A later arrival
        # cannot take it before the oldest waiting job.
        del queued_jobs[3]
        assert not claim(database, queued_jobs, 5)
        assert claim(database, queued_jobs, 3)
        assert claim(database, queued_jobs, 3)
        assert not claim(database, queued_jobs, 4)
        del queued_jobs[5]
        assert claim(database, queued_jobs, 4)
        del queued_jobs[9]
        assert claim(database, queued_jobs, 5)


def test_cancelled_waiter_and_reused_pid_cannot_block_the_queue(queued_jobs):
    with closing(sqlite3.connect(":memory:")) as database:
        database.execute(job_slots.SCHEMA)
        assert claim(database, queued_jobs, 1)
        assert claim(database, queued_jobs, 2)
        assert not claim(database, queued_jobs, 3)
        assert not claim(database, queued_jobs, 4)
        del queued_jobs[6]
        queued_jobs[3] = job_slots.Process(3, 999, 1)
        assert claim(database, queued_jobs, 4)
        assert database.execute(
            "SELECT worker_pid FROM jobs WHERE admitted = 1 ORDER BY worker_pid"
        ).fetchall() == [(5,), (9,)]


def test_simultaneous_claims_respect_the_limit_after_reopen(tmp_path, queued_jobs, monkeypatch):
    path = tmp_path / "queue.sqlite3"
    with closing(sqlite3.connect(path)) as database:
        database.execute(job_slots.SCHEMA)
    barrier = Barrier(5)

    def worker(number):
        with closing(sqlite3.connect(path)) as database:
            barrier.wait(timeout=10)
            return claim(database, queued_jobs, number)

    with ThreadPoolExecutor(max_workers=5) as workers:
        assert sum(workers.map(worker, range(1, 6))) == 2
    # A lower limit lets current workers finish. It blocks new claims at equality.
    monkeypatch.setattr(job_slots, "read_limit", lambda: 1)
    with closing(sqlite3.connect(path)) as database:
        active = database.execute(
            "SELECT worker_pid FROM jobs WHERE admitted = 1 ORDER BY id"
        ).fetchall()
        pending = database.execute(
            "SELECT worker_pid FROM jobs WHERE admitted = 0 ORDER BY id"
        ).fetchone()[0]
        del queued_jobs[active[0][0]]
        assert not claim(database, queued_jobs, pending // 2)
        del queued_jobs[active[1][0]]
        assert claim(database, queued_jobs, pending // 2)


def write_process(root, pid, *, parent, started, state="S"):
    directory = root / str(pid)
    directory.mkdir(exist_ok=True)
    (directory / "stat").write_text(
        " ".join([f"{pid} (Worker with ) spaces)", state, str(parent), *["0"] * 17, str(started)])
    )
    (directory / "cgroup").write_text("0::/system.slice/engsys-example.service\n")
    return directory


@pytest.fixture
def registered_hook(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    control = tmp_path / "runners"
    data = control / "example"
    data.mkdir(parents=True)
    home = tmp_path / "runner"
    (data / "registered").touch()
    (data / "runtime.json").write_text(
        json.dumps({"unit": "engsys-example.service", "home": str(home), "uid": 123})
    )
    write_process(proc, 9, parent=8, started=901)
    worker = write_process(proc, 8, parent=1, started=801)
    (worker / "exe").symlink_to(home / "bin" / "Runner.Worker")
    monkeypatch.setattr(job_slots, "PROC", proc)
    monkeypatch.setattr(job_slots, "CONTROL", control)
    return proc, data


def test_hook_identity_is_bound_to_its_registered_worker(registered_hook):
    assert job_slots.authorized_worker(9, 123) == (
        job_slots.Process(9, 901, 8),
        job_slots.Process(8, 801, 1),
    )
    assert job_slots.live(8, 801)
    assert not job_slots.live(8, 802)
    assert not job_slots.live(7, 701)


def test_broker_discovers_a_second_registration_without_refresh(registered_hook, tmp_path):
    proc, legacy = registered_hook
    assert job_slots.authorized_worker(9, 123)[1].pid == 8

    data = legacy.parent / "example--second-runner"
    data.mkdir()
    home = tmp_path / "second-runner"
    (data / "runtime.json").write_text(
        json.dumps({"unit": "engsys-example--second-runner.service", "home": str(home), "uid": 124})
    )
    (data / "registered").touch()
    worker = write_process(proc, 10, parent=1, started=1001)
    hook = write_process(proc, 11, parent=10, started=1101)
    (worker / "exe").symlink_to(home / "bin" / "Runner.Worker")
    for directory in (worker, hook):
        (directory / "cgroup").write_text(
            "0::/system.slice/engsys-example--second-runner.service\n"
        )

    assert job_slots.authorized_worker(11, 124)[1].pid == 10
    assert job_slots.authorized_worker(9, 123)[1].pid == 8
    with pytest.raises(ValueError, match="no matching runner registration"):
        job_slots.authorized_worker(11, 123)


@pytest.mark.parametrize("state", ["Z", "X"])
def test_exited_process_is_not_live(registered_hook, state):
    proc, _ = registered_hook
    write_process(proc, 8, parent=1, started=801, state=state)
    assert not job_slots.live(8, 801)


@pytest.mark.parametrize("defect", ["root", "unknown_uid", "unregistered", "host", "wrong_worker"])
def test_unauthorized_hook_is_rejected(registered_hook, defect):
    proc, data = registered_hook
    uid = 123
    if defect == "root":
        uid = 0
    if defect == "unknown_uid":
        uid = 124
    if defect == "unregistered":
        (data / "registered").unlink()
    if defect == "host":
        (proc / "9" / "cgroup").write_text("0::/system.slice/other.service\n")
    if defect == "wrong_worker":
        (proc / "8" / "exe").unlink()
        (proc / "8" / "exe").symlink_to("/usr/bin/bash")
    with pytest.raises(ValueError):
        job_slots.authorized_worker(9, uid)


def test_socket_helper_admits_using_kernel_credentials(registered_hook, tmp_path, monkeypatch):
    monkeypatch.setattr(job_slots, "STATE", tmp_path / "queue.sqlite3")
    monkeypatch.setattr(job_slots, "read_limit", lambda: 1)
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    calls = []

    class Client:
        def getsockopt(self, level, option, size):
            assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            return struct.pack("3i", 9, 123, 123)

        def sendall(self, message):
            calls.append(message)

    job_slots.serve(Client())
    assert calls == [b"1"]


def test_socket_helper_requires_linux_peer_credentials(monkeypatch):
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    with pytest.raises(ValueError, match="requires Linux socket credentials"):
        job_slots.serve(Mock())


@pytest.mark.parametrize(("cancels", "exits"), [(False, False), (True, False), (False, True)])
def test_waiting_hook_retries_until_admitted_or_cancelled(tmp_path, monkeypatch, cancels, exits):
    hook = job_slots.Process(9, 901, 8)
    worker = job_slots.Process(8, 801, 1)
    client = Mock()
    client.getsockopt.return_value = struct.pack("3i", 9, 123, 123)
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    authorization = Mock(return_value=(hook, worker))
    monkeypatch.setattr(job_slots, "authorized_worker", authorization)
    monkeypatch.setattr(job_slots, "STATE", tmp_path / "queue.sqlite3")
    liveness = Mock(side_effect=[True, True, not cancels, not exits])
    monkeypatch.setattr(job_slots, "live", liveness)
    claim_slot = Mock(side_effect=[False, True])
    monkeypatch.setattr(job_slots, "claim", claim_slot)
    delay = Mock()
    monkeypatch.setattr(job_slots.time, "sleep", delay)
    job_slots.serve(client)
    authorization.assert_called_once_with(9, 123)
    delay.assert_called_once_with(0.5)
    assert claim_slot.call_count == (1 if cancels or exits else 2)
    assert claim_slot.call_args.args[1:] == (hook, worker)
    if cancels or exits:
        client.sendall.assert_not_called()
    else:
        client.sendall.assert_called_once_with(b"1")


@pytest.mark.parametrize("error", [None, OSError("socket unavailable"), sqlite3.Error("state")])
def test_admission_service_entry_point(monkeypatch, capsys, error):
    connection = Mock()
    client = Mock()
    client.__enter__ = Mock(return_value=connection)
    client.__exit__ = Mock(return_value=False)
    open_socket = Mock(return_value=client)
    serve = Mock(side_effect=error)
    monkeypatch.setattr(socket, "socket", open_socket)
    monkeypatch.setattr(job_slots, "serve", serve)
    assert job_slots.main() == (1 if error else 0)
    open_socket.assert_called_once_with(fileno=0)
    serve.assert_called_once_with(connection)
    assert capsys.readouterr().err == (f"engsys job admission: {error}\n" if error else "")


@pytest.mark.parametrize(("text", "expected"), [("2\n", 2), ("1", 1), ("0", None), ("junk", None)])
def test_read_host_job_limit(tmp_path, monkeypatch, text, expected):
    path = tmp_path / "limit"
    path.write_text(text)
    monkeypatch.setattr(job_slots, "LIMIT", path)
    if expected is None:
        with pytest.raises(ValueError):
            job_slots.read_limit()
    else:
        assert job_slots.read_limit() == expected


@pytest.mark.parametrize("response", [b"1", b"", None])
def test_runner_hook_waits_for_ack_when_enabled(tmp_path, monkeypatch, response):
    limit = tmp_path / "limit"
    if response is not None:
        limit.touch()
    monkeypatch.setattr(runtime, "JOB_LIMIT", limit)
    calls = []

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def connect(self, address):
            calls.append(address)

        def recv(self, count):
            assert count == 1
            return response

    def connect(family, kind):
        assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
        return Client()

    monkeypatch.setattr(runtime.socket, "socket", connect)
    if response == b"":
        with pytest.raises(ValueError, match="did not grant"):
            runtime.wait_for_job_slot()
    else:
        runtime.wait_for_job_slot()
    assert calls == ([runtime.JOB_SOCKET] if response is not None else [])
