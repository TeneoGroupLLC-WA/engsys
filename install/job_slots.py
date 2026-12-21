"""Broker one host-wide queue for jobs assigned to engsys listeners."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import struct
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

CONTROL = Path("/etc/engsys/runners")
PROC = Path("/proc")
LIMIT = Path("/etc/engsys/job-slots/limit")
STATE = Path("/run/engsys-job-slots/queue.sqlite3")
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    worker_pid INTEGER NOT NULL,
    worker_start INTEGER NOT NULL,
    hook_pid INTEGER NOT NULL,
    hook_start INTEGER NOT NULL,
    admitted INTEGER NOT NULL DEFAULT 0,
    UNIQUE(worker_pid, worker_start)
)
"""


@dataclass(frozen=True)
class Process:
    pid: int
    started: int
    parent: int


def process(pid: int) -> Process | None:
    try:
        # The comm field can contain spaces and parentheses.
        fields = (PROC / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if fields[0] in {"Z", "X"}:
        return None
    return Process(pid, int(fields[19]), int(fields[1]))


def live(pid: int, started: int) -> bool:
    current = process(pid)
    return current is not None and current.started == started


def cgroup(pid: int) -> str:
    path = (PROC / str(pid) / "cgroup").read_text().strip()
    if not re.fullmatch(r"0::/system\.slice/engsys-[a-z0-9-]+\.service", path):
        raise ValueError("The admission client is outside an engsys runner service.")
    return path


def authorized_worker(pid: int, uid: int) -> tuple[Process, Process]:
    hook = process(pid)
    if hook is None or uid == 0:
        raise ValueError("Expected a live, unprivileged runner hook.")
    group = cgroup(pid)
    unit = group.rsplit("/", 1)[-1]
    for manifest in CONTROL.glob("*/runtime.json"):
        if not (manifest.parent / "registered").is_file():
            continue
        spec = json.loads(manifest.read_text(encoding="utf-8"))
        if (spec["unit"], spec["uid"]) == (unit, uid):
            expected = Path(spec["home"]) / "bin" / "Runner.Worker"
            break
    else:
        raise ValueError("The admission client has no matching runner registration.")
    ancestor = process(hook.parent)
    while ancestor is not None and cgroup(ancestor.pid) == group:
        if (PROC / str(ancestor.pid) / "exe").readlink() == expected:
            return hook, ancestor
        ancestor = process(ancestor.parent)
    raise ValueError("The admission client has no matching runner worker.")


def read_limit() -> int:
    number = int(LIMIT.read_text(encoding="ascii"))
    if number < 1:
        raise ValueError("The host job limit must be a positive integer.")
    return number


def claim(database: sqlite3.Connection, hook: Process, worker: Process) -> bool:
    with database:
        database.execute("BEGIN IMMEDIATE")
        for row in database.execute("SELECT * FROM jobs").fetchall():
            index, worker_pid, worker_start, hook_pid, hook_start, admitted = row
            if not live(worker_pid, worker_start) or (
                not admitted and not live(hook_pid, hook_start)
            ):
                database.execute("DELETE FROM jobs WHERE id = ?", (index,))
        database.execute(
            "INSERT OR IGNORE INTO jobs (worker_pid, worker_start, hook_pid, hook_start) "
            "VALUES (?, ?, ?, ?)",
            (worker.pid, worker.started, hook.pid, hook.started),
        )
        index, admitted = database.execute(
            "SELECT id, admitted FROM jobs WHERE worker_pid = ? AND worker_start = ?",
            (worker.pid, worker.started),
        ).fetchone()
        if admitted:
            return True
        active = database.execute("SELECT count(*) FROM jobs WHERE admitted = 1").fetchone()[0]
        first = database.execute("SELECT min(id) FROM jobs WHERE admitted = 0").fetchone()[0]
        if index != first or active >= read_limit():
            return False
        database.execute("UPDATE jobs SET admitted = 1 WHERE id = ?", (index,))
        return True


def serve(client: socket.socket) -> None:
    peer_credentials = getattr(socket, "SO_PEERCRED", None)
    if peer_credentials is None:
        raise ValueError("Job admission requires Linux socket credentials.")
    pid, uid, _ = struct.unpack(
        "3i", client.getsockopt(socket.SOL_SOCKET, peer_credentials, struct.calcsize("3i"))
    )
    hook, worker = authorized_worker(pid, uid)
    with closing(sqlite3.connect(STATE)) as database:
        database.execute(SCHEMA)
        while live(hook.pid, hook.started) and live(worker.pid, worker.started):
            if claim(database, hook, worker):
                client.sendall(b"1")
                return
            time.sleep(0.5)


def main() -> int:
    try:
        with socket.socket(fileno=0) as client:
            serve(client)
    except (OSError, ValueError, IndexError, KeyError, sqlite3.Error) as error:
        print(f"engsys job admission: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
