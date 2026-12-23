"""Player screenshots and player runs in housekeeping.py, on throwaway folders."""
import json
import os
import sys
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import housekeeping

HOUR, DAY, MB = 3600, 86400, 1024 ** 2


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setattr(housekeeping, "RUNS", tmp_path)
    monkeypatch.setattr(housekeeping, "PROJECT", {"player": {"keep_captures": 3}})
    return tmp_path / "players"


def _run(runs, name, process=None):
    folder = runs / name
    folder.mkdir(parents=True)
    # A finished player's pid can be in use again: only the start time tells.
    info = {"pid": os.getpid(), "process_started_at": process.create_time() if process else 1}
    (folder / "run.json").write_text(json.dumps(info), encoding="utf-8")
    (folder / "player.log").write_text("log", encoding="utf-8")
    return folder


def _file(folder, name, age, size=1):
    path = folder / name
    with path.open("wb") as handle:
        handle.truncate(size)
    os.utime(path, (time.time() - age, time.time() - age))
    return path


def _shot(folder, number, age, size=1):
    return _file(folder, f"capture-{number:032x}.png", age, size)


def test_the_newest_screenshots_stay_across_all_runs(runs):
    first, second = _run(runs, "a"), _run(runs, "b")
    shots = [_shot(first if number % 2 else second, number, (2 + number) * DAY / 2) for number in range(2, 8)]
    others = [_file(first, "capture-notes.png", 5 * DAY), _file(first, "crop.png", 5 * DAY), first / "player.log"]
    assert [path for path, _ in housekeeping.excess_player_captures()] == shots[3:]
    assert all(path.exists() for path in shots)  # looking deletes nothing
    assert housekeeping._player_captures(time.time()) == 3
    assert [path.exists() for path in shots] == [True] * 3 + [False] * 3
    assert all(path.exists() for path in others)  # only the broker's own screenshots go


def test_the_size_limit_applies_too(runs, monkeypatch):
    monkeypatch.setattr(housekeeping, "PROJECT", {"player": {"max_captures_gb": 2.5 / 1024}})
    folder = _run(runs, "a")
    shots = [_shot(folder, number, (2 + number) * DAY, MB) for number in range(4)]
    assert [path for path, _ in housekeeping.excess_player_captures()] == shots[2:]


def test_the_last_day_and_running_players_are_left_alone(runs, monkeypatch):
    monkeypatch.setattr(housekeeping, "PROJECT", {"player": {"keep_captures": 0}})
    recent = _shot(_run(runs, "recent"), 1, 23 * HOUR)
    running = _shot(_run(runs, "running", psutil.Process()), 2, 3 * DAY)
    old = _shot(_run(runs, "old"), 3, 25 * HOUR)
    assert housekeeping._player_captures(time.time()) == 1
    assert recent.exists() and running.exists() and not old.exists()

    def denied(_):
        raise psutil.AccessDenied(1)

    monkeypatch.setattr("broker_state.player_running", denied)
    unknown = _shot(_run(runs, "unknown"), 4, 3 * DAY)
    assert housekeeping._player_captures(time.time()) == 0 and unknown.exists()


@pytest.mark.parametrize("value", ["many", None, -1, True])
def test_a_wrong_setting_means_the_default(runs, monkeypatch, value):
    monkeypatch.setattr(housekeeping, "PROJECT", {"player": {"keep_captures": value, "max_captures_gb": value}})
    folder = _run(runs, "a")
    for number in range(housekeeping.KEEP_PLAYER_CAPTURES + 2):
        _shot(folder, number, 2 * DAY + number)
    assert len(housekeeping.excess_player_captures()) == 2


def test_removing_screenshots_does_not_make_a_run_look_new(runs):
    old, recent = _run(runs, "old"), _run(runs, "recent")
    for name in ("run.json", "player.log"):
        os.utime(old / name, (time.time() - 8 * DAY,) * 2)  # the folder itself was changed just now
    assert housekeeping._player_runs(time.time()) == 1
    assert not old.exists() and recent.exists()
