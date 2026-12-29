import fnmatch
import json
import signal
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from install import pressure, vm_launcher

TOTAL = 32 * 1024


def rules(**changes):
    base = pressure.ladder({}, "vm", 2)
    return replace(base, **changes)


def proc_tree(tmp_path, *, some=(0.0, 0.0, 0.0), swapped=0, available_kib=16 * 1024 * 1024):
    root = tmp_path / "proc"
    (root / "pressure").mkdir(parents=True, exist_ok=True)
    avg10, avg60, avg300 = some
    (root / "pressure" / "memory").write_text(
        f"some avg10={avg10:.2f} avg60={avg60:.2f} avg300={avg300:.2f} total=1\n"
        "full avg10=9.00 avg60=9.00 avg300=9.00 total=1\n",
        encoding="ascii",
    )
    (root / "vmstat").write_text(f"pgpgin 5\npswpin {swapped}\npswpout 7\n", encoding="ascii")
    (root / "meminfo").write_text(
        f"MemTotal:       {TOTAL * 1024} kB\nMemFree: 1 kB\nMemAvailable:   {available_kib} kB\n",
        encoding="ascii",
    )
    return root


def sample(at, *, some=0.0, calm=None, swapped=0, available=16384):
    calm = some if calm is None else calm
    return pressure.Sample(at, {10: some, 60: some, 300: calm}, swapped, available)


def signals_with(*samples):
    signals = pressure.Signals()
    for item in samples:
        signals.add(item)
    return signals


# Settings


def test_defaults_parse_to_the_documented_vm_ladder():
    settings = pressure.parse({}, TOTAL)
    assert settings.sample_sec == 5
    assert settings.pools == {
        "vm": pressure.Ladder(
            2, 0, 1.0, 60, 6144, 256, 0.5, 0.1, 300, 60, 300, 300, 600, 1800, 3600
        )
    }


def test_every_ladder_setting_is_read_from_its_pool_prefix():
    values = {
        "ENGSYS_PRESSURE_VM_FLOOR": "1",
        "ENGSYS_PRESSURE_VM_HIGH_PCT": "5.25",
        "ENGSYS_PRESSURE_VM_HIGH_WINDOW": "10",
        "ENGSYS_PRESSURE_VM_LOW_AVAILABLE_MIB": "4000",
        "ENGSYS_PRESSURE_VM_SWAPIN_PAGES_PER_SEC": "9",
        "ENGSYS_PRESSURE_VM_RESUME_PCT": "2",
        "ENGSYS_PRESSURE_VM_CLEAR_PCT": "0.5",
        "ENGSYS_PRESSURE_VM_CALM_WINDOW": "60",
        "ENGSYS_PRESSURE_VM_DOWN_HOLD_SEC": "11",
        "ENGSYS_PRESSURE_VM_DRAIN_HOLD_SEC": "12",
        "ENGSYS_PRESSURE_VM_RESUME_HOLD_SEC": "13",
        "ENGSYS_PRESSURE_VM_CLEAR_HOLD_SEC": "14",
        "ENGSYS_PRESSURE_VM_REPEAT_WINDOW_SEC": "15",
        "ENGSYS_PRESSURE_VM_HOLD_MAX_SEC": "16",
        "ENGSYS_PRESSURE_SAMPLE_SEC": "60",
        "ENGSYS_VM_MAX": "3",
        "ENGSYS_VM_MEMORY_MIB": "4096",
        "ENGSYS_VM_HOST_RESERVE_MIB": "1024",
    }
    settings = pressure.parse(values, TOTAL)
    assert settings.sample_sec == 60
    assert settings.pools["vm"] == pressure.Ladder(
        3, 1, 5.25, 10, 4000, 9, 2.0, 0.5, 60, 11, 12, 13, 14, 15, 16
    )


@pytest.mark.parametrize(
    "values",
    [
        {"ENGSYS_PRESSURE_POOLS": "vm,vm"},
        {"ENGSYS_PRESSURE_POOLS": "VM"},
        {"ENGSYS_PRESSURE_POOLS": ""},
        {"ENGSYS_PRESSURE_POOLS": "vm,"},
        {"ENGSYS_PRESSURE_POOLS": "host"},
        {"ENGSYS_PRESSURE_POOLS": "1vm"},
        {"ENGSYS_PRESSURE_SAMPLE_SEC": "0"},
        {"ENGSYS_PRESSURE_SAMPLE_SEC": "61"},
        {"ENGSYS_PRESSURE_SAMPLE_SEC": "05"},
        {"ENGSYS_PRESSURE_SAMPLE_SEC": "-1"},
        {"ENGSYS_PRESSURE_VM_HIGH_PCT": "0.5"},
        {"ENGSYS_PRESSURE_VM_CLEAR_PCT": "0.5"},
        {"ENGSYS_PRESSURE_VM_RESUME_PCT": "1.0"},
        {"ENGSYS_PRESSURE_VM_HIGH_PCT": "1.000"},
        {"ENGSYS_PRESSURE_VM_HIGH_PCT": "1e1"},
        {"ENGSYS_PRESSURE_VM_FLOOR": "3"},
        {"ENGSYS_PRESSURE_VM_HIGH_WINDOW": "30"},
        {"ENGSYS_PRESSURE_VM_CALM_WINDOW": "600"},
        {"ENGSYS_PRESSURE_VM_DOWN_HOLD_SEC": "0"},
        {"ENGSYS_PRESSURE_VM_DRAIN_HOLD_SEC": "0"},
        {"ENGSYS_PRESSURE_VM_RESUME_HOLD_SEC": "0"},
        {"ENGSYS_PRESSURE_VM_CLEAR_HOLD_SEC": "3601"},
        {"ENGSYS_PRESSURE_VM_REPEAT_WINDOW_SEC": "3601"},
        {"ENGSYS_PRESSURE_VM_HOLD_MAX_SEC": "599"},
        {"ENGSYS_PRESSURE_VM_SWAPIN_PAGES_PER_SEC": "0"},
        {"ENGSYS_VM_MAX": "0"},
        {"ENGSYS_VM_MEMORY_MIB": "1023"},
        {"ENGSYS_VM_MAX": "4"},
        {"ENGSYS_VM_HOST_RESERVE_MIB": "16385"},
        {"ENGSYS_PRESSURE_VM_LOW_AVAILABLE_MIB": "16385"},
        {"ENGSYS_VM_MAX": "x"},
    ],
)
def test_invalid_settings_are_rejected(values):
    with pytest.raises(pressure.SettingsError):
        pressure.parse(values, TOTAL)


def test_memory_limits_accept_exact_fits():
    values = {
        "ENGSYS_VM_HOST_RESERVE_MIB": "16384",
        "ENGSYS_PRESSURE_VM_LOW_AVAILABLE_MIB": "16384",
    }
    assert pressure.parse(values, TOTAL).pools["vm"].maximum == 2
    floor = pressure.parse({"ENGSYS_PRESSURE_VM_FLOOR": "2", "ENGSYS_VM_MEMORY_MIB": "1024"}, TOTAL)
    assert floor.pools["vm"].floor == 2
    edges = {
        "ENGSYS_PRESSURE_SAMPLE_SEC": "1",
        "ENGSYS_PRESSURE_VM_HOLD_MAX_SEC": "600",
        "ENGSYS_PRESSURE_VM_REPEAT_WINDOW_SEC": "600",
        "ENGSYS_PRESSURE_VM_DOWN_HOLD_SEC": "1",
        "ENGSYS_PRESSURE_VM_SWAPIN_PAGES_PER_SEC": "1",
        "ENGSYS_VM_MEMORY_MIB": "1024",
        "ENGSYS_VM_MAX": "1",
    }
    assert pressure.parse(edges, TOTAL).pools["vm"].hold_max == 600


def test_settings_file_parser(tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("# comment\n\n ENGSYS_VM_MAX=1 \nENGSYS_PRESSURE_POOLS=vm\n", encoding="utf-8")
    assert pressure.read_env(path) == {"ENGSYS_VM_MAX": "1", "ENGSYS_PRESSURE_POOLS": "vm"}
    for bad in ("ENGSYS_A=1\nENGSYS_A=2\n", "OTHER=1\n", "ENGSYS_A\n", "engsys_a=1\n"):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(pressure.SettingsError):
            pressure.read_env(path)


# Signals


def test_read_sample_uses_some_pressure_swap_in_and_available_memory(tmp_path):
    root = proc_tree(tmp_path, some=(1.5, 2.25, 3.0), swapped=42, available_kib=2048 * 1024 + 1023)
    assert pressure.read_sample(root, 7.0) == pressure.Sample(
        7.0, {10: 1.5, 60: 2.25, 300: 3.0}, 42, 2048
    )
    assert pressure.total_memory_mib(root) == TOTAL


@pytest.mark.parametrize("damage", ["pressure", "vmstat", "meminfo"])
def test_missing_signals_raise(tmp_path, damage):
    root = proc_tree(tmp_path)
    target = {"pressure": root / "pressure" / "memory"}.get(damage, root / damage)
    target.write_text("full avg10=0 avg60=0 avg300=0 total=0\n", encoding="ascii")
    with pytest.raises(ValueError):
        pressure.read_sample(root, 0.0)
    if damage == "meminfo":
        with pytest.raises(ValueError):
            pressure.total_memory_mib(root)


def test_swapin_rate_averages_over_the_window():
    signals = signals_with(sample(0, swapped=0))
    assert signals.swapin_rate(60) == 0.0
    signals.add(sample(5, swapped=50))
    assert signals.swapin_rate(10) == 10.0
    for second in range(10, 400, 5):
        signals.add(sample(second, swapped=second * 10))
    assert signals.swapin_rate(10) == pytest.approx(10.0)
    assert signals.swapin_rate(300) == pytest.approx(10.0)
    assert signals.history[0].at >= 395 - 300 - 5
    assert signals.history[1].at > 395 - 300
    signals.add(sample(400, swapped=0))
    assert signals.swapin_rate(10) == 0.0


def test_swapin_rate_uses_the_previous_sample_when_the_window_is_short():
    signals = signals_with(sample(0, swapped=0), sample(100, swapped=1000))
    assert signals.swapin_rate(10) == 10.0


# Ladder


def step(pool, ladder, items, running=0):
    signals = pressure.Signals()
    for item in items:
        signals.add(item)
        pool = pressure.advance(pool, ladder, signals, running, item.at)
    return pool


def test_pressure_must_last_the_down_hold_before_a_step():
    ladder = rules()
    pool = step(pressure.Pool(2), ladder, [sample(t, some=2.0, available=100) for t in (0, 30)])
    assert (pool.limit, pool.condition, pool.high_since) == (2, "high", 0)
    pool = step(pool, ladder, [sample(60, some=2.0, available=100)])
    assert (pool.limit, pool.last_down, pool.steps_down) == (1, 60, 1)


def test_pressure_with_plenty_of_memory_is_not_high():
    pool = step(pressure.Pool(2), rules(), [sample(t, some=50.0, calm=0.7) for t in (0, 100)])
    assert (pool.limit, pool.condition) == (2, "holding")
    edge = step(pressure.Pool(2), rules(), [sample(t, some=1.0, available=6143) for t in (0, 60)])
    assert edge.limit == 1
    below = step(pressure.Pool(2), rules(), [sample(t, some=0.99, available=1) for t in (0, 60)])
    assert below.condition != "high"


def test_swap_in_alone_is_high():
    items = [sample(t, swapped=t * 256) for t in range(0, 70, 5)]
    assert step(pressure.Pool(2), rules(), items).limit == 1
    slower = [sample(t, swapped=t * 255) for t in range(0, 70, 5)]
    assert step(pressure.Pool(2), rules(), slower).limit == 2


def test_a_second_step_waits_for_the_drain_and_its_hold():
    ladder = rules()
    items = [sample(t, some=5.0, available=1) for t in range(0, 61, 30)]
    pool = step(pressure.Pool(2), ladder, items, running=2)
    assert (pool.limit, pool.drained_since) == (1, None)
    pool = step(pool, ladder, [sample(t, some=5.0, available=1) for t in (400, 500)], running=2)
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(600, some=5.0, available=1)], running=1)
    assert (pool.limit, pool.drained_since) == (1, 600)
    pool = step(pool, ladder, [sample(899, some=5.0, available=1)], running=1)
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(900, some=5.0, available=1)], running=1)
    assert (pool.limit, pool.drained_since, pool.steps_down) == (0, None, 2)
    pool = step(pool, ladder, [sample(t, some=5.0, available=1) for t in (2000, 3000)], running=0)
    assert pool.limit == 0


def test_a_drained_pool_steps_again_after_the_drain_hold():
    ladder = rules()
    pool = step(pressure.Pool(2), ladder, [sample(t, some=5.0, available=1) for t in (0, 60)])
    assert (pool.limit, pool.drained_since) == (1, 60)
    pool = step(pool, ladder, [sample(359, some=5.0, available=1)])
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(360, some=5.0, available=1)])
    assert pool.limit == 0


def test_resume_and_all_clear_climb_one_step_at_a_time():
    ladder = rules()
    pool = pressure.Pool(0, high_since=5, condition="high")
    pool = step(pool, ladder, [sample(0, calm=0.5)])
    assert (pool.condition, pool.high_since, pool.resume_since, pool.clear_since) == (
        "resume",
        None,
        0,
        None,
    )
    pool = step(pool, ladder, [sample(299, calm=0.5)])
    assert pool.limit == 0
    pool = step(pool, ladder, [sample(300, calm=0.5)])
    assert (pool.limit, pool.last_up, pool.resume_since, pool.steps_up) == (1, 300, 300, 1)
    pool = step(pool, ladder, [sample(10_000, calm=0.5)])
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(10_001, calm=0.1)])
    assert (pool.condition, pool.clear_since) == ("clear", 10_001)
    pool = step(pool, ladder, [sample(10_600, calm=0.1)])
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(10_601, calm=0.1)])
    assert (pool.limit, pool.clear_since) == (2, 10_601)
    assert step(pool, ladder, [sample(99_999, calm=0.0)]).limit == 2


def test_all_clear_restarts_its_hold_after_each_step():
    ladder = rules(maximum=3)
    pool = step(pressure.Pool(0), ladder, [sample(0, calm=0.0)])
    pool = step(pool, ladder, [sample(300, calm=0.0)])
    assert pool.limit == 1
    pool = step(pool, ladder, [sample(600, calm=0.0)])
    assert (pool.limit, pool.clear_since) == (2, 600)
    pool = step(pool, ladder, [sample(1199, calm=0.0)])
    assert pool.limit == 2
    pool = step(pool, ladder, [sample(1200, calm=0.0)])
    assert pool.limit == 3


def test_a_one_vm_pool_needs_all_clear():
    ladder = rules(maximum=1)
    pool = step(pressure.Pool(0), ladder, [sample(t, calm=0.4) for t in (0, 5000)])
    assert pool.limit == 0
    assert step(pool, ladder, [sample(t, calm=0.1) for t in (6000, 6600)]).limit == 1


def test_holding_resets_every_timer():
    pool = pressure.Pool(1, high_since=1, resume_since=2, clear_since=3)
    pool = step(pool, rules(), [sample(10, some=0.9, calm=0.9, available=1)])
    assert (pool.condition, pool.high_since, pool.resume_since, pool.clear_since) == (
        "holding",
        None,
        None,
        None,
    )


def test_swap_in_blocks_resume_and_clear():
    items = [sample(t, calm=0.0, swapped=t * 300) for t in range(0, 900, 5)]
    pool = step(pressure.Pool(0), rules(down_hold=10_000 - 1, hold_max=10_000), items)
    assert pool.limit == 0
    assert pool.condition == "high"


def test_pressure_resets_resume_timers():
    pool = pressure.Pool(0, resume_since=1, clear_since=1)
    pool = step(pool, rules(), [sample(5, some=9.0, available=1)])
    assert (pool.resume_since, pool.clear_since) == (None, None)


def test_a_step_down_soon_after_a_step_up_doubles_the_climb_holds():
    ladder = rules()
    pool = pressure.Pool(1, last_up=0, high_since=0)
    pool = step(pool, ladder, [sample(1800, some=5.0, available=1)])
    assert (pool.limit, pool.multiplier) == (0, 2)
    pool = step(pool, ladder, [sample(t, calm=0.4) for t in (1801, 2400)])
    assert pool.limit == 0
    pool = step(pool, ladder, [sample(2401, calm=0.4)])
    assert pool.limit == 1
    late = step(
        pressure.Pool(1, last_up=0, high_since=0), ladder, [sample(1801, some=5.0, available=1)]
    )
    assert late.multiplier == 1


def test_the_floor_stops_the_descent():
    pool = step(
        pressure.Pool(1),
        rules(floor=1),
        [sample(t, some=9.0, available=1) for t in range(0, 900, 60)],
    )
    assert pool.limit == 1


def test_errors_drop_to_the_floor_and_keep_running_work():
    pool = pressure.errored(
        pressure.Pool(2, high_since=1, resume_since=1, clear_since=1), rules(floor=1)
    )
    assert (pool.limit, pool.condition, pool.high_since, pool.resume_since, pool.clear_since) == (
        1,
        "error",
        None,
        None,
        None,
    )


# State


# Governor


def test_write_atomic_replaces_with_mode(tmp_path):
    target = tmp_path / "out"
    pressure.write_atomic(target, "one", 0o600)
    assert (target.read_text(), target.stat().st_mode & 0o777) == ("one", 0o600)
    pressure.write_atomic(target, "two")
    assert (target.read_text(), target.stat().st_mode & 0o777) == ("two", 0o644)
    assert [path.name for path in tmp_path.iterdir()] == ["out"]


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(pressure, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(pressure, "LIMITS", tmp_path / "limits.json")
    settings = tmp_path / "settings.env"
    settings.write_text("ENGSYS_PRESSURE_SAMPLE_SEC=7\n", encoding="utf-8")
    handlers = {}
    monkeypatch.setattr(
        pressure.signal, "signal", lambda number, handler: handlers.update({number: handler})
    )
    return tmp_path, settings, handlers


def test_the_doubled_hold_is_capped_and_resets_after_a_quiet_window():
    ladder = rules()
    pool = pressure.Pool(1, multiplier=pressure.MAX_MULTIPLIER, last_up=0, high_since=0)
    assert step(pool, ladder, [sample(60, some=5.0, available=1)]).multiplier == 64
    capped = step(
        pressure.Pool(0, multiplier=32, quiet_since=3000),
        ladder,
        [sample(t, calm=0.4) for t in (2, 3601)],
    )
    assert (capped.limit, capped.multiplier) == (0, 32)
    capped = step(capped, ladder, [sample(3602, calm=0.4)])
    assert capped.limit == 1
    quiet = step(
        pressure.Pool(1, multiplier=8, quiet_since=0),
        ladder,
        [sample(1799, calm=0.9, available=1)],
    )
    assert quiet.multiplier == 8
    quiet = step(quiet, ladder, [sample(1800, calm=0.9, available=1)])
    assert (quiet.multiplier, quiet.quiet_since) == (1, None)
    doubled = step(
        pressure.Pool(1, multiplier=32, last_up=10, high_since=10),
        ladder,
        [sample(100, some=5.0, available=1)],
    )
    assert (doubled.multiplier, doubled.quiet_since, doubled.last_down) == (64, 100, 100)


def test_one_oscillation_doubles_the_holds_once():
    ladder = rules()
    pool = pressure.Pool(2, last_up=0, high_since=0)
    pool = step(pool, ladder, [sample(60, some=5.0, available=1)])
    assert (pool.limit, pool.multiplier) == (1, 2)
    pool = step(pool, ladder, [sample(360, some=5.0, available=1)])
    assert (pool.limit, pool.multiplier) == (0, 2)
    again = pressure.Pool(1, last_up=350, last_down=340, high_since=0, drained_since=0)
    assert step(again, ladder, [sample(400, some=5.0, available=1)]).multiplier == 2
    stale = pressure.Pool(1, last_up=340, last_down=350, high_since=0, drained_since=0)
    assert step(stale, ladder, [sample(400, some=5.0, available=1)]).multiplier == 1


def test_a_resume_step_leaves_all_clear_running():
    ladder = rules()
    pool = step(pressure.Pool(0), ladder, [sample(t, calm=0.0) for t in (0, 300)])
    assert (pool.limit, pool.clear_since, pool.resume_since) == (1, 0, 300)
    pool = step(pool, ladder, [sample(600, calm=0.0)])
    assert (pool.limit, pool.clear_since, pool.resume_since, pool.last_up) == (2, 600, 600, 600)


def test_backward_or_repeated_timestamps_give_no_swap_rate():
    signals = signals_with(sample(10, swapped=0), sample(10, swapped=500))
    assert signals.swapin_rate(10) == 0.0
    signals = signals_with(sample(10, swapped=0), sample(5, swapped=500))
    assert signals.swapin_rate(300) == 0.0


def test_errors_keep_the_multiplier_and_last_steps():
    pool = pressure.Pool(2, multiplier=4, last_down=7, last_up=6, steps_down=3)
    after = pressure.errored(pool, rules())
    assert (after.multiplier, after.last_down, after.last_up, after.steps_down) == (4, 7, 6, 3)


# State


def test_restore_resumes_and_clamps_the_saved_position():
    ladder = rules(floor=1)
    assert pressure.restore({}, ladder, 5.0) == pressure.Pool(2)
    saved = {"limit": 9, "multiplier": 4, "steps_down": 6, "steps_up": 5}
    assert pressure.restore(saved, ladder, 5.0) == pressure.Pool(
        2, 4, quiet_since=5.0, steps_down=6, steps_up=5
    )
    assert pressure.restore({**saved, "limit": 0}, ladder, 5.0).limit == 1
    plain = pressure.restore({**saved, "multiplier": 1}, ladder, 5.0)
    assert (plain.multiplier, plain.quiet_since) == (1, None)
    assert pressure.restore({**saved, "multiplier": 64}, ladder, 5.0).multiplier == 64


@pytest.mark.parametrize(
    "change",
    [
        {"limit": -1},
        {"limit": True},
        {"limit": 1.0},
        {"limit": None},
        {"multiplier": 0},
        {"multiplier": 65},
        {"steps_up": "1"},
        {"steps_down": -1},
        {"extra": 1},
    ],
)
def test_restore_rejects_invalid_state(change):
    saved = {"limit": 1, "multiplier": 1, "steps_down": 0, "steps_up": 0}
    with pytest.raises(ValueError):
        pressure.restore({**saved, **change}, rules(), 0.0)


def test_restore_rejects_missing_keys():
    with pytest.raises(ValueError):
        pressure.restore({"limit": 1}, rules(), 0.0)


def test_state_round_trip_and_load(tmp_path):
    pools = {"vm": pressure.Pool(1, 2, last_down=3, last_up=4, steps_down=5, steps_up=6)}
    text = pressure.snapshot(pools)
    assert json.loads(text) == {"vm": {"limit": 1, "multiplier": 2, "steps_down": 5, "steps_up": 6}}
    path = tmp_path / "state.json"
    assert pressure.load_state(path) == {}
    path.write_text(text, encoding="utf-8")
    started = pressure.Governor.start(pressure.parse({}, TOTAL), pressure.load_state(path), 9.0)
    assert started.pools == {"vm": pressure.Pool(1, 2, quiet_since=9.0, steps_down=5, steps_up=6)}
    for bad in ("[]", '{"vm": 1}'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            pressure.load_state(path)


def test_at_floor_starts_every_pool_at_its_floor():
    settings = pressure.parse({"ENGSYS_PRESSURE_VM_FLOOR": "1"}, TOTAL)
    assert pressure.Governor.at_floor(settings).pools == {"vm": pressure.Pool(1)}


# Governor


def test_reload_clamps_to_a_lower_maximum_and_adds_new_pools():
    governor = pressure.Governor.start(pressure.parse({}, TOTAL), {}, 0.0)
    governor.pools["vm"] = replace(governor.pools["vm"], multiplier=4)
    governor.reload(pressure.parse({"ENGSYS_VM_MAX": "1"}, TOTAL))
    assert governor.pools == {"vm": pressure.Pool(1, 4)}
    governor.reload(pressure.parse({"ENGSYS_VM_MAX": "3", "ENGSYS_VM_MEMORY_MIB": "4096"}, TOTAL))
    assert governor.pools["vm"].limit == 1
    assert governor.settings.pools["vm"].maximum == 3
    governor.pools = {}
    governor.reload(pressure.parse({}, TOTAL))
    assert governor.pools == {"vm": pressure.Pool(2)}
    governor.pools["vm"] = pressure.Pool(0)
    governor.reload(pressure.parse({"ENGSYS_PRESSURE_VM_FLOOR": "1"}, TOTAL))
    assert governor.pools["vm"].limit == 1


def test_tick_advances_or_falls_back_on_unreadable_signals():
    governor = pressure.Governor.start(pressure.parse({}, TOTAL), {}, 0.0)
    assert governor.tick(lambda: sample(0, some=5.0, available=1), {"vm": 2}, 0)
    assert (governor.pools["vm"].condition, governor.pools["vm"].drained_since) == ("high", 0)
    for failure in (OSError, ValueError, KeyError, IndexError):
        governor.pools["vm"] = pressure.Pool(2)
        assert not governor.tick(Mock(side_effect=failure), {"vm": 0}, 1)
        assert (governor.pools["vm"].limit, governor.pools["vm"].condition) == (0, "error")
    assert json.loads(governor.limits(12.9)) == {"generated": 12, "limits": {"vm": 0}}


def test_tick_treats_an_unknown_running_count_as_an_error():
    governor = pressure.Governor.start(pressure.parse({}, TOTAL), {}, 0.0)
    assert not governor.tick(lambda: sample(0), {"vm": None}, 0)
    assert (governor.pools["vm"].limit, governor.pools["vm"].condition) == (0, "error")
    assert len(governor.signals.history) == 1
    assert not governor.tick(lambda: sample(5), {}, 5)


def test_metrics_report_pools_and_signals():
    settings = pressure.parse({}, TOTAL)
    signals = signals_with(
        pressure.Sample(0, {10: 1.0, 60: 2.0, 300: 3.0}, 0, 1),
        pressure.Sample(10, {10: 1.0, 60: 2.0, 300: 3.0}, 100, 2),
    )
    pools = {"vm": pressure.Pool(1, condition="resume", steps_down=3, steps_up=2)}
    text = pressure.metrics(pools, settings, {"vm": 2}, signals, False, 12.7)
    lines = set(text.splitlines())
    assert {
        "engsys_pressure_generated_timestamp_seconds 12",
        "engsys_pressure_signal_error 0",
        'engsys_pressure_limit{pool="vm"} 1',
        'engsys_pressure_max{pool="vm"} 2',
        'engsys_pressure_running{pool="vm"} 2',
        'engsys_pressure_state{pool="vm",state="resume"} 1',
        'engsys_pressure_state{pool="vm",state="high"} 0',
        'engsys_pressure_steps_total{pool="vm",direction="down"} 3',
        'engsys_pressure_steps_total{pool="vm",direction="up"} 2',
        'engsys_pressure_memory_some_ratio{window="300"} 0.030000',
        'engsys_pressure_swapin_pages_per_second{window="10"} 10.000',
        "engsys_pressure_memory_available_bytes 2097152",
        "# TYPE engsys_pressure_steps_total counter",
        "# TYPE engsys_pressure_limit gauge",
        "# HELP engsys_pressure_limit Current ladder limit for the pool.",
    } <= lines
    assert sum(line.startswith("engsys_pressure_state{") for line in lines) == 5
    errored = pressure.metrics(pools, settings, {"vm": None}, signals, True, 0)
    assert "engsys_pressure_signal_error 1" in errored
    assert "engsys_pressure_running" not in errored
    assert "memory_some_ratio" not in errored
    empty = pressure.metrics(pools, settings, {}, pressure.Signals(), False, 0)
    assert "memory_available" not in empty


def test_running_vms_pattern_matches_the_launchers_unit_names():
    for slot in (0, 3, 15):
        assert fnmatch.fnmatchcase(vm_launcher.unit(slot), pressure.VM_UNITS)
    assert not fnmatch.fnmatchcase("engsys-vm.service", pressure.VM_UNITS)
    assert not fnmatch.fnmatchcase("engsys-vm-network.service", pressure.VM_UNITS)


def test_running_vms_counts_listed_units(monkeypatch):
    result = Mock(stdout="engsys-vm-slot0.service loaded active running x\n\n  \nb\n")
    runner = Mock(return_value=result)
    monkeypatch.setattr(pressure.subprocess, "run", runner)
    assert pressure.running_vms() == 2
    assert runner.call_args.args[0] == (
        "/usr/bin/systemctl",
        "list-units",
        "--plain",
        "--no-legend",
        "--state=active,activating,deactivating",
        "engsys-vm-slot*.service",
    )
    assert runner.call_args.kwargs == {
        "check": True,
        "capture_output": True,
        "text": True,
        "timeout": 10,
    }


@pytest.mark.parametrize(
    "failure",
    [OSError("x"), subprocess.CalledProcessError(1, "x"), subprocess.TimeoutExpired("x", 10)],
)
def test_count_running_reports_failures_as_unknown(monkeypatch, capsys, failure):
    monkeypatch.setitem(pressure.RUNNING, "vm", Mock(side_effect=failure))
    assert pressure.count_running("vm") is None
    assert capsys.readouterr().err.startswith("engsys pressure: cannot count vm work: ")
    monkeypatch.setitem(pressure.RUNNING, "vm", Mock(return_value=3))
    assert pressure.count_running("vm") == 3


def test_run_samples_publishes_and_reloads(host, monkeypatch):
    folder, settings, handlers = host
    root = proc_tree(folder, some=(9.0, 9.0, 9.0), available_kib=1024)
    counts = Mock(side_effect=[1, 1, OSError()])
    monkeypatch.setitem(pressure.RUNNING, "vm", counts)
    clock = iter((0.0, 100.0, 200.0, 300.0))
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            settings.write_text("ENGSYS_VM_MAX=1\n", encoding="utf-8")
            handlers[signal.SIGHUP](signal.SIGHUP, None)
        if len(sleeps) == 2:
            settings.write_text("ENGSYS_VM_MAX=bad\n", encoding="utf-8")
            handlers[signal.SIGHUP](signal.SIGHUP, None)

    metrics = folder / "pressure.prom"
    pressure.run(
        settings,
        metrics,
        proc=root,
        clock=lambda: next(clock),
        wall=lambda: 5000.0,
        sleep=sleep,
        cycles=2,
    )
    assert sleeps == [7, 5]
    assert json.loads((folder / "limits.json").read_text()) == {
        "generated": 5000,
        "limits": {"vm": 0},
    }
    saved = json.loads((folder / "state.json").read_text())
    assert saved == {"vm": {"limit": 0, "multiplier": 1, "steps_down": 1, "steps_up": 0}}
    assert (folder / "state.json").stat().st_mode & 0o777 == 0o600
    assert (folder / "limits.json").stat().st_mode & 0o777 == 0o644
    text = metrics.read_text()
    assert 'engsys_pressure_running{pool="vm"} 1' in text
    assert 'engsys_pressure_max{pool="vm"} 1' in text
    assert "engsys_pressure_generated_timestamp_seconds 5000" in text
    settings.write_text("ENGSYS_PRESSURE_SAMPLE_SEC=7\n", encoding="utf-8")
    clock = iter((400.0, 500.0))
    pressure.run(
        settings,
        metrics,
        proc=root,
        clock=lambda: next(clock),
        wall=lambda: 1.0,
        sleep=Mock(),
        cycles=1,
    )
    assert "engsys_pressure_signal_error 1" in metrics.read_text()


def test_run_records_signal_errors(host):
    folder, settings, _ = host
    root = proc_tree(folder)
    (root / "vmstat").write_text("", encoding="ascii")
    metrics = folder / "pressure.prom"
    pressure.run(settings, metrics, proc=root, clock=lambda: 1.0, sleep=Mock(), cycles=1)
    assert "engsys_pressure_signal_error 1" in metrics.read_text()


@pytest.mark.parametrize("bad", ["", "{", '{"vm": {"limit": "x"}}', "[]", "\xff"])
def test_run_starts_at_the_floor_with_unusable_state(host, monkeypatch, capsys, bad):
    folder, settings, _ = host
    (folder / "state.json").write_bytes(bad.encode("latin-1"))
    settings.write_text("ENGSYS_PRESSURE_VM_FLOOR=1\n", encoding="utf-8")
    monkeypatch.setitem(pressure.RUNNING, "vm", Mock(return_value=0))
    root = proc_tree(folder, some=(0.0, 0.9, 0.9))
    pressure.run(settings, folder / "m.prom", proc=root, clock=lambda: 1.0, sleep=Mock(), cycles=1)
    assert json.loads((folder / "limits.json").read_text())["limits"] == {"vm": 1}
    assert "starting every pool at its floor" in capsys.readouterr().err


def test_run_installs_the_reload_handler_before_reading_settings(host):
    folder, settings, handlers = host
    with pytest.raises(FileNotFoundError):
        pressure.run(folder / "missing", folder / "m.prom", proc=proc_tree(folder), cycles=0)
    assert signal.SIGHUP in handlers


def test_main_reports_startup_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(pressure, "run", Mock(side_effect=ValueError("bad")))
    assert pressure.main(["--settings", str(tmp_path / "s"), str(tmp_path / "m")]) == 1
    assert capsys.readouterr().err == "engsys pressure: bad\n"
    run = Mock()
    monkeypatch.setattr(pressure, "run", run)
    assert pressure.main([str(tmp_path / "m")]) == 0
    assert run.call_args.args == (pressure.SETTINGS, Path(tmp_path / "m"))


def test_unknown_governor_keys_are_rejected():
    with pytest.raises(pressure.SettingsError, match="ENGSYS_PRESSURE_VM_HIHG_PCT"):
        pressure.parse({"ENGSYS_PRESSURE_VM_HIHG_PCT": "2"}, TOTAL)
    with pytest.raises(pressure.SettingsError):
        pressure.parse({"ENGSYS_PRESSURE_HOST_FLOOR": "1"}, TOTAL)


def test_write_atomic_syncs_file_and_directory(tmp_path, monkeypatch):
    synced = []
    real = pressure.os.fsync
    monkeypatch.setattr(pressure.os, "fsync", lambda fd: synced.append(fd) or real(fd))
    pressure.write_atomic(tmp_path / "f", "x")
    assert synced == []
    pressure.write_atomic(tmp_path / "f", "y", durable=True)
    assert len(synced) == 2
    assert (tmp_path / "f").read_text() == "y"


def test_run_writes_state_only_when_it_changes(host, monkeypatch):
    folder, settings, _ = host
    monkeypatch.setitem(pressure.RUNNING, "vm", Mock(return_value=0))
    writes = []
    real = pressure.write_atomic
    monkeypatch.setattr(
        pressure,
        "write_atomic",
        lambda path, content, mode=0o644, **kw: (
            writes.append((path.name, kw)) or real(path, content, mode, **kw)
        ),
    )
    clock = iter((0.0, 1.0, 2.0, 3.0))
    root = proc_tree(folder, some=(0.0, 0.9, 0.9))
    pressure.run(
        settings, folder / "m.prom", proc=root, clock=lambda: next(clock), sleep=Mock(), cycles=3
    )
    assert writes.count(("state.json", {"durable": True})) == 1
    assert writes.count(("limits.json", {})) == 3


def test_run_starts_at_the_floor_when_state_cannot_be_read(host, monkeypatch, capsys):
    folder, settings, _ = host
    monkeypatch.setitem(pressure.RUNNING, "vm", Mock(return_value=0))
    monkeypatch.setattr(pressure, "load_state", Mock(side_effect=PermissionError("denied")))
    root = proc_tree(folder, some=(0.0, 0.9, 0.9))
    pressure.run(settings, folder / "m.prom", proc=root, clock=lambda: 1.0, sleep=Mock(), cycles=1)
    assert json.loads((folder / "limits.json").read_text())["limits"] == {"vm": 0}
    assert "starting every pool at its floor: denied" in capsys.readouterr().err
