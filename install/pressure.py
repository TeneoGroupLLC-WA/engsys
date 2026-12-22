"""Govern how many units of work each named pool may run under host memory pressure.

The governor samples memory pressure, swap-in and available memory, moves each pool's limit
along a ladder with hysteresis, and publishes the limits for the pool's own admission code.
It never stops running work. This file runs on the host with the standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import FrameType

PROC = Path("/proc")
SETTINGS = Path("/etc/engsys/pressure/settings.env")
STATE = Path("/var/lib/engsys-pressure/state.json")
LIMITS = Path("/run/engsys-pressure/limits.json")
WINDOWS = (10, 60, 300)
POOL = re.compile(r"[a-z][a-z0-9]{0,15}")
NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,8})")
DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,2})?")
VM_UNITS = "engsys-vm-slot-*.service"
MAX_MULTIPLIER = 64
COUNT_TIMEOUT = 10


class SettingsError(ValueError):
    pass


# The defaults are starting values. Calibrate them with an observe-only run.
LADDER_DEFAULTS = {
    "FLOOR": "0",
    "HIGH_PCT": "1.0",
    "HIGH_WINDOW": "60",
    "LOW_AVAILABLE_MIB": "6144",
    "SWAPIN_PAGES_PER_SEC": "256",
    "RESUME_PCT": "0.5",
    "CLEAR_PCT": "0.1",
    "CALM_WINDOW": "300",
    "DOWN_HOLD_SEC": "60",
    "DRAIN_HOLD_SEC": "300",
    "RESUME_HOLD_SEC": "300",
    "CLEAR_HOLD_SEC": "600",
    "REPEAT_WINDOW_SEC": "1800",
    "HOLD_MAX_SEC": "3600",
}
HOST_DEFAULTS = {
    "ENGSYS_PRESSURE_POOLS": "vm",
    "ENGSYS_PRESSURE_SAMPLE_SEC": "5",
    "ENGSYS_VM_MAX": "2",
    "ENGSYS_VM_MEMORY_MIB": "8192",
    "ENGSYS_VM_HOST_RESERVE_MIB": "6144",
}


@dataclass(frozen=True)
class Ladder:
    maximum: int
    floor: int
    high_pct: float
    high_window: int
    low_available_mib: int
    swapin_pages_per_sec: int
    resume_pct: float
    clear_pct: float
    calm_window: int
    down_hold: int
    drain_hold: int
    resume_hold: int
    clear_hold: int
    repeat_window: int
    hold_max: int


@dataclass(frozen=True)
class Settings:
    sample_sec: int
    pools: dict[str, Ladder]


def number(values: dict[str, str], key: str, default: str, pattern: re.Pattern[str]) -> str:
    value = values.get(key, default)
    if not pattern.fullmatch(value):
        raise SettingsError(f"Set a valid {key}.")
    return value


def integer(values: dict[str, str], key: str, default: str) -> int:
    return int(number(values, key, default, NUMBER))


def ladder(values: dict[str, str], pool: str, maximum: int) -> Ladder:
    prefix = f"ENGSYS_PRESSURE_{pool.upper()}_"

    def whole(name: str) -> int:
        return integer(values, prefix + name, LADDER_DEFAULTS[name])

    def percent(name: str) -> float:
        return float(number(values, prefix + name, LADDER_DEFAULTS[name], DECIMAL))

    result = Ladder(
        maximum,
        whole("FLOOR"),
        percent("HIGH_PCT"),
        whole("HIGH_WINDOW"),
        whole("LOW_AVAILABLE_MIB"),
        whole("SWAPIN_PAGES_PER_SEC"),
        percent("RESUME_PCT"),
        percent("CLEAR_PCT"),
        whole("CALM_WINDOW"),
        whole("DOWN_HOLD_SEC"),
        whole("DRAIN_HOLD_SEC"),
        whole("RESUME_HOLD_SEC"),
        whole("CLEAR_HOLD_SEC"),
        whole("REPEAT_WINDOW_SEC"),
        whole("HOLD_MAX_SEC"),
    )
    if not result.clear_pct < result.resume_pct < result.high_pct:
        raise SettingsError(f"Set {prefix}CLEAR_PCT < RESUME_PCT < HIGH_PCT.")
    if result.floor > maximum:
        raise SettingsError(f"Set {prefix}FLOOR no higher than the pool's maximum.")
    if result.high_window not in WINDOWS or result.calm_window not in WINDOWS:
        raise SettingsError(f"Set {prefix}HIGH_WINDOW and CALM_WINDOW to 10, 60, or 300.")
    holds = (
        result.down_hold,
        result.drain_hold,
        result.resume_hold,
        result.clear_hold,
        result.repeat_window,
    )
    if min(holds) < 1 or max(holds) > result.hold_max:
        raise SettingsError(f"Set every {prefix} hold between 1 and HOLD_MAX_SEC.")
    if result.swapin_pages_per_sec < 1:
        raise SettingsError(f"Set {prefix}SWAPIN_PAGES_PER_SEC to at least 1.")
    return result


def parse(values: dict[str, str], total_mib: int) -> Settings:
    """Validate the governor settings against the host's total memory."""
    names = number(
        values,
        "ENGSYS_PRESSURE_POOLS",
        HOST_DEFAULTS["ENGSYS_PRESSURE_POOLS"],
        re.compile(r"[a-z0-9,]+"),
    ).split(",")
    if len(set(names)) != len(names) or not all(POOL.fullmatch(name) for name in names):
        raise SettingsError("Set ENGSYS_PRESSURE_POOLS to distinct, comma-separated pool names.")
    known = {"ENGSYS_PRESSURE_POOLS", "ENGSYS_PRESSURE_SAMPLE_SEC"} | {
        f"ENGSYS_PRESSURE_{pool.upper()}_{name}" for pool in MAXIMUMS for name in LADDER_DEFAULTS
    }
    misspelled = {key for key in values if key.startswith("ENGSYS_PRESSURE_")} - known
    if misspelled:
        raise SettingsError(f"Unknown governor settings: {', '.join(sorted(misspelled))}.")
    unknown = set(names) - set(MAXIMUMS)
    if unknown:
        raise SettingsError(f"No governor pool is defined for: {', '.join(sorted(unknown))}.")
    sample = integer(
        values, "ENGSYS_PRESSURE_SAMPLE_SEC", HOST_DEFAULTS["ENGSYS_PRESSURE_SAMPLE_SEC"]
    )
    if not 1 <= sample <= 60:
        raise SettingsError("Set ENGSYS_PRESSURE_SAMPLE_SEC between 1 and 60.")
    pools = {name: ladder(values, name, MAXIMUMS[name](values, total_mib)) for name in names}
    return Settings(sample, pools)


def vm_maximum(values: dict[str, str], total_mib: int) -> int:
    count = integer(values, "ENGSYS_VM_MAX", HOST_DEFAULTS["ENGSYS_VM_MAX"])
    memory = integer(values, "ENGSYS_VM_MEMORY_MIB", HOST_DEFAULTS["ENGSYS_VM_MEMORY_MIB"])
    reserve = integer(
        values, "ENGSYS_VM_HOST_RESERVE_MIB", HOST_DEFAULTS["ENGSYS_VM_HOST_RESERVE_MIB"]
    )
    if count < 1 or memory < 1024:
        raise SettingsError("Set ENGSYS_VM_MAX to at least 1 and ENGSYS_VM_MEMORY_MIB to 1024+.")
    if count * memory + reserve > total_mib:
        raise SettingsError(
            "ENGSYS_VM_MAX × ENGSYS_VM_MEMORY_MIB + ENGSYS_VM_HOST_RESERVE_MIB exceeds memory."
        )
    low = integer(
        values, "ENGSYS_PRESSURE_VM_LOW_AVAILABLE_MIB", LADDER_DEFAULTS["LOW_AVAILABLE_MIB"]
    )
    if low > total_mib - count * memory:
        raise SettingsError(
            "Set ENGSYS_PRESSURE_VM_LOW_AVAILABLE_MIB no higher than memory minus the VM pool."
        )
    return count


# Each pool names where its maximum comes from. A host job pool can be added here later.
MAXIMUMS: dict[str, Callable[[dict[str, str], int], int]] = {"vm": vm_maximum}


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"ENGSYS_[A-Z0-9_]+", key) or key in values:
            raise SettingsError("The governor settings file has an invalid line.")
        values[key] = value
    return values


@dataclass(frozen=True)
class Sample:
    at: float
    some: dict[int, float]
    swapped_in: int
    available_mib: int


def read_sample(proc: Path, now: float) -> Sample:
    """Read system-wide memory pressure, the swap-in counter and available memory."""
    some: dict[int, float] = {}
    for line in (proc / "pressure" / "memory").read_text(encoding="ascii").splitlines():
        kind, *pairs = line.split()
        if kind == "some":
            fields = dict(pair.split("=", 1) for pair in pairs)
            some = {window: float(fields[f"avg{window}"]) for window in WINDOWS}
    swapped = [
        int(line.split()[1])
        for line in (proc / "vmstat").read_text(encoding="ascii").splitlines()
        if line.startswith("pswpin ")
    ]
    available = [
        int(line.split()[1]) // 1024
        for line in (proc / "meminfo").read_text(encoding="ascii").splitlines()
        if line.startswith("MemAvailable:")
    ]
    if not some or len(swapped) != 1 or len(available) != 1:
        raise ValueError("A memory signal is missing from /proc.")
    return Sample(now, some, swapped[0], available[0])


def total_memory_mib(proc: Path) -> int:
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) // 1024
    raise ValueError("MemTotal is missing from /proc/meminfo.")


@dataclass
class Signals:
    """Keep enough recent samples to average swap-in over the longest window."""

    history: deque[Sample] = field(default_factory=deque)

    def add(self, sample: Sample) -> None:
        self.history.append(sample)
        while len(self.history) > 1 and self.history[1].at <= sample.at - max(WINDOWS):
            self.history.popleft()

    def swapin_rate(self, window: int) -> float:
        latest = self.history[-1]
        earliest = next(s for s in self.history if s.at >= latest.at - window)
        if earliest is latest:
            if len(self.history) == 1:
                return 0.0
            earliest = self.history[-2]
        elapsed = latest.at - earliest.at
        if elapsed <= 0:
            return 0.0
        return max(0, latest.swapped_in - earliest.swapped_in) / elapsed


@dataclass(frozen=True)
class Pool:
    """One pool's ladder position.

    Times come from a monotonic clock. Each timer holds the time a condition began, or None.
    """

    limit: int
    multiplier: int = 1
    condition: str = "holding"
    high_since: float | None = None
    resume_since: float | None = None
    clear_since: float | None = None
    last_down: float | None = None
    last_up: float | None = None
    drained_since: float | None = None
    quiet_since: float | None = None
    steps_down: int = 0
    steps_up: int = 0


def held(since: float | None, now: float, hold: float) -> bool:
    return since is not None and now - since >= hold


def advance(pool: Pool, rules: Ladder, signals: Signals, running: int, now: float) -> Pool:
    """Move one pool along its ladder for the latest sample."""
    sample = signals.history[-1]
    calm_swap = signals.swapin_rate(rules.calm_window) < rules.swapin_pages_per_sec
    high = signals.swapin_rate(rules.high_window) >= rules.swapin_pages_per_sec or (
        sample.some[rules.high_window] >= rules.high_pct
        and sample.available_mib < rules.low_available_mib
    )
    calm = sample.some[rules.calm_window]
    resume = calm_swap and calm <= rules.resume_pct
    clear = calm_swap and calm <= rules.clear_pct
    drained = pool.drained_since if running <= pool.limit else None
    if running <= pool.limit and drained is None:
        drained = now
    pool = replace(pool, drained_since=drained)
    if pool.multiplier > 1 and held(pool.quiet_since, now, rules.repeat_window):
        pool = replace(pool, multiplier=1, quiet_since=None)

    if high:
        pool = replace(
            pool,
            condition="high",
            high_since=pool.high_since if pool.high_since is not None else now,
            resume_since=None,
            clear_since=None,
        )
        ready = pool.last_down is None or held(pool.drained_since, now, rules.drain_hold)
        if pool.limit > rules.floor and held(pool.high_since, now, rules.down_hold) and ready:
            # Double the climb holds once per oscillation: a step down after a step up.
            repeated = (
                pool.last_up is not None
                and (pool.last_down is None or pool.last_up > pool.last_down)
                and now - pool.last_up <= rules.repeat_window
            )
            limit = pool.limit - 1
            pool = replace(
                pool,
                limit=limit,
                multiplier=min(pool.multiplier * 2, MAX_MULTIPLIER)
                if repeated
                else pool.multiplier,
                last_down=now,
                quiet_since=now,
                drained_since=now if running <= limit else None,
                steps_down=pool.steps_down + 1,
            )
        return pool

    if not resume:
        return replace(
            pool, condition="holding", high_since=None, resume_since=None, clear_since=None
        )
    pool = replace(
        pool,
        condition="clear" if clear else "resume",
        high_since=None,
        resume_since=pool.resume_since if pool.resume_since is not None else now,
        clear_since=(pool.clear_since if pool.clear_since is not None else now) if clear else None,
    )

    def hold(base: int) -> int:
        return min(base * pool.multiplier, rules.hold_max)

    if pool.limit >= rules.maximum:
        return pool
    up = replace(pool, limit=pool.limit + 1, last_up=now, steps_up=pool.steps_up + 1)
    if held(pool.clear_since, now, hold(rules.clear_hold)):
        return replace(up, resume_since=now, clear_since=now)
    if pool.limit < rules.maximum - 1 and held(pool.resume_since, now, hold(rules.resume_hold)):
        # A Resume step leaves an All clear period running.
        return replace(up, resume_since=now)
    return pool


SAVED = ("limit", "multiplier", "steps_down", "steps_up")


def restore(saved: dict[str, object], rules: Ladder, now: float) -> Pool:
    """Resume a saved position, clamped to the pool's current floor and maximum.

    An escalated hold stays escalated for a full repeat window after the restart.
    """
    if not saved:
        return Pool(rules.maximum)
    if set(saved) != set(SAVED) or not all(
        type(saved[key]) is int and saved[key] >= 0  # type: ignore[operator]
        for key in SAVED
    ):
        raise ValueError("The governor state file is invalid.")
    limit, multiplier, steps_down, steps_up = (int(saved[key]) for key in SAVED)  # type: ignore[call-overload]
    if not 1 <= multiplier <= MAX_MULTIPLIER:
        raise ValueError("The governor state file is invalid.")
    return Pool(
        max(rules.floor, min(rules.maximum, limit)),
        multiplier,
        quiet_since=now if multiplier > 1 else None,
        steps_down=steps_down,
        steps_up=steps_up,
    )


def errored(pool: Pool, rules: Ladder) -> Pool:
    """Fall back to the floor while a signal cannot be read. Running work continues."""
    return replace(
        pool,
        limit=rules.floor,
        condition="error",
        high_since=None,
        resume_since=None,
        clear_since=None,
    )


def running_vms() -> int:
    listing = subprocess.run(
        (
            "/usr/bin/systemctl",
            "list-units",
            "--plain",
            "--no-legend",
            "--state=active,activating,deactivating",
            VM_UNITS,
        ),
        check=True,
        capture_output=True,
        text=True,
        timeout=COUNT_TIMEOUT,
    ).stdout
    return len([line for line in listing.splitlines() if line.strip()])


RUNNING: dict[str, Callable[[], int]] = {"vm": running_vms}


def write_atomic(path: Path, content: str, mode: int = 0o644, *, durable: bool = False) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=".engsys-", dir=path.parent, delete=False
    ) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fchmod(temporary.fileno(), mode)
            if durable:
                os.fsync(temporary.fileno())
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
    if not durable:
        return
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


METRICS = {
    "engsys_pressure_generated_timestamp_seconds": ("gauge", "Unix time of the last snapshot."),
    "engsys_pressure_limit": ("gauge", "Current ladder limit for the pool."),
    "engsys_pressure_max": ("gauge", "Configured maximum for the pool."),
    "engsys_pressure_running": ("gauge", "Units of work running in the pool."),
    "engsys_pressure_state": ("gauge", "1 for the pool's current ladder condition."),
    "engsys_pressure_steps_total": ("counter", "Ladder steps by direction."),
    "engsys_pressure_signal_error": ("gauge", "1 while a signal or running count is unreadable."),
    "engsys_pressure_memory_some_ratio": ("gauge", "Memory pressure some, as a fraction."),
    "engsys_pressure_swapin_pages_per_second": ("gauge", "Swap-in rate over the window."),
    "engsys_pressure_memory_available_bytes": ("gauge", "MemAvailable at the last sample."),
}
CONDITIONS = ("high", "holding", "resume", "clear", "error")


def metrics(
    pools: dict[str, Pool],
    settings: Settings,
    running: dict[str, int | None],
    signals: Signals,
    error: bool,
    now: float,
) -> str:
    samples: dict[str, list[str]] = {name: [] for name in METRICS}
    samples["engsys_pressure_generated_timestamp_seconds"].append(f" {int(now)}")
    samples["engsys_pressure_signal_error"].append(f" {int(error)}")
    for name, pool in pools.items():
        label = f'pool="{name}"'
        samples["engsys_pressure_limit"].append(f"{{{label}}} {pool.limit}")
        samples["engsys_pressure_max"].append(f"{{{label}}} {settings.pools[name].maximum}")
        count = running.get(name)
        if count is not None:
            samples["engsys_pressure_running"].append(f"{{{label}}} {count}")
        for condition in CONDITIONS:
            samples["engsys_pressure_state"].append(
                f'{{{label},state="{condition}"}} {int(pool.condition == condition)}'
            )
        samples["engsys_pressure_steps_total"].append(
            f'{{{label},direction="down"}} {pool.steps_down}'
        )
        samples["engsys_pressure_steps_total"].append(f'{{{label},direction="up"}} {pool.steps_up}')
    if not error and signals.history:
        latest = signals.history[-1]
        for window in WINDOWS:
            samples["engsys_pressure_memory_some_ratio"].append(
                f'{{window="{window}"}} {latest.some[window] / 100:.6f}'
            )
            samples["engsys_pressure_swapin_pages_per_second"].append(
                f'{{window="{window}"}} {signals.swapin_rate(window):.3f}'
            )
        samples["engsys_pressure_memory_available_bytes"].append(
            f" {latest.available_mib * 1024 * 1024}"
        )
    return "".join(
        f"# HELP {name} {METRICS[name][1]}\n# TYPE {name} {METRICS[name][0]}\n"
        + "".join(f"{name}{sample}\n" for sample in lines)
        for name, lines in samples.items()
        if lines
    )


def snapshot(pools: dict[str, Pool]) -> str:
    return json.dumps(
        {name: {key: asdict(pool)[key] for key in SAVED} for name, pool in pools.items()},
        sort_keys=True,
    )


@dataclass
class Governor:
    settings: Settings
    pools: dict[str, Pool]
    signals: Signals = field(default_factory=Signals)

    @classmethod
    def start(cls, settings: Settings, saved: dict[str, dict[str, object]], now: float) -> Governor:
        return cls(
            settings,
            {
                name: restore(saved.get(name, {}), rules, now)
                for name, rules in settings.pools.items()
            },
        )

    @classmethod
    def at_floor(cls, settings: Settings) -> Governor:
        """Start every pool at its floor, as after an error, when saved state is unusable."""
        return cls(settings, {name: Pool(rules.floor) for name, rules in settings.pools.items()})

    def reload(self, settings: Settings) -> None:
        """Apply new settings to the next decision. A lower maximum clamps the limit."""
        self.pools = {
            name: (
                replace(
                    self.pools[name],
                    limit=max(rules.floor, min(rules.maximum, self.pools[name].limit)),
                )
                if name in self.pools
                else Pool(rules.maximum)
            )
            for name, rules in settings.pools.items()
        }
        self.settings = settings

    def tick(self, read: Callable[[], Sample], running: dict[str, int | None], now: float) -> bool:
        """Advance every pool. A pool whose running count is unknown drops to its floor."""
        try:
            self.signals.add(read())
        except (OSError, ValueError, KeyError, IndexError):
            self.pools = {
                name: errored(pool, self.settings.pools[name]) for name, pool in self.pools.items()
            }
            return False
        pools = {}
        for name, pool in self.pools.items():
            count = running.get(name)
            rules = self.settings.pools[name]
            pools[name] = (
                errored(pool, rules)
                if count is None
                else advance(pool, rules, self.signals, count, now)
            )
        self.pools = pools
        return None not in (running.get(name) for name in self.pools)

    def limits(self, generated: float) -> str:
        return json.dumps(
            {
                "generated": int(generated),
                "limits": {name: pool.limit for name, pool in self.pools.items()},
            },
            sort_keys=True,
        )


def load_state(path: Path) -> dict[str, dict[str, object]]:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(saved, dict) or not all(isinstance(v, dict) for v in saved.values()):
        raise ValueError("The governor state file is invalid.")
    return saved


def count_running(name: str) -> int | None:
    try:
        return RUNNING[name]()
    except (OSError, subprocess.SubprocessError) as error:
        print(f"engsys pressure: cannot count {name} work: {error}", file=sys.stderr)
        return None


def run(
    settings_path: Path,
    metrics_path: Path,
    *,
    proc: Path = PROC,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    cycles: int | None = None,
) -> None:
    pending = {"reload": False}

    def request_reload(_signum: int, _frame: FrameType | None) -> None:
        pending["reload"] = True

    # Install the handler first, so a reload during startup cannot end the process.
    signal.signal(signal.SIGHUP, request_reload)
    total = total_memory_mib(proc)
    settings = parse(read_env(settings_path), total)
    try:
        governor = Governor.start(settings, load_state(STATE), clock())
    except (OSError, ValueError) as error:
        print(f"engsys pressure: starting every pool at its floor: {error}", file=sys.stderr)
        governor = Governor.at_floor(settings)
    saved = ""
    count = 0
    while cycles is None or count < cycles:
        count += 1
        if pending["reload"]:
            pending["reload"] = False
            try:
                governor.reload(parse(read_env(settings_path), total))
                print("engsys pressure: reloaded settings", file=sys.stderr)
            except (OSError, ValueError) as error:
                print(f"engsys pressure: kept previous settings: {error}", file=sys.stderr)
        now = clock()
        running = {name: count_running(name) for name in governor.pools}
        healthy = governor.tick(partial(read_sample, proc, now), running, now)
        stamp = wall()
        # Only the state needs to survive a power cut. Write it when it changes, so a
        # slow disk under memory pressure cannot stall each sample.
        state = snapshot(governor.pools) + "\n"
        if state != saved:
            write_atomic(STATE, state, 0o600, durable=True)
            saved = state
        write_atomic(LIMITS, governor.limits(stamp) + "\n")
        write_atomic(
            metrics_path,
            metrics(
                governor.pools, governor.settings, running, governor.signals, not healthy, stamp
            ),
        )
        sleep(governor.settings.sample_sec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("metrics", type=Path)
    args = parser.parse_args(argv)
    try:
        run(args.settings, args.metrics)
    except (OSError, ValueError) as error:
        print(f"engsys pressure: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
