"""Prune the broker's run data so it stops growing forever.

Without it, captures, verify builds, sync previews and session files pile up (hundreds of MB within a week), the
dashboard re-reads every session file every 2 s, and git refs pin every published snapshot. This keeps what is recent
and deletes the rest:

| What | Kept |
| --- | --- |
| captures (`.runs/<route>/captures`, with their `layout/*.json`) | newest 60 per route, and anything from the last day |
| verify work folders (`.runs/verify/*`) | used in the last 7 days |
| sync previews (`.sync/previews/*`) | last 3 days |
| published snapshots (`.sync/published/*` and their `refs/worktree-broker/snapshots/<id>`) | last 14 days |
| player runs (`.runs/<route>/<run id>/`) | last 7 days, and any still running |
| player screenshots (`.runs/players/<run id>/capture-*.png`) | newest `player.keep_captures` (500) up to `player.max_captures_gb` (1) across all runs, and anything from the last day or a running player |
| session files (`.sessions/*.json`) | everything but Closed ones older than a day and any untouched for 7 days |
| player builds (`Builds/Previews/*`, `Builds/Players/*`) | `builds.keep` unmarked per session (default 1), retry expired outputs, see builds.py |
| build queue results (`<Unity project>/Library/WorktreeBroker/builds/*.result.json`) | last 7 days, and the current preview's |
| turn-end marks (`.runs/turns/<broker pid>.json`) | while that broker process is alive |
| launch locks (`.runs/players/launch-*.lock`) | while a start holds one, and for an hour after |

Every broker keeps this going while it is open (`keep_going`, a background thread): at its start and then whenever an hour
has passed since the last pass by any of them. The pass itself is a new process (`python housekeeping.py --if-due`), not
the broker's own code, because a broker can be open for days: with the code and project.json it started with, it would go
on deleting by limits that have been changed since. A lock lets only one pass run at a time. Outside the broker's own
folders it touches only the snapshot refs it created itself, the two build folders builds.py manages and the build
queue's old result files.
"""

import json
import random
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from broker_state import HERE, PROJECT, REPOSITORY

RUNS, SYNC, SESSIONS = HERE / ".runs", HERE / ".sync", HERE / ".sessions"
MARKER = RUNS / "housekeeping.stamp"
HOUR, DAY = 3600, 86400
KEEP_CAPTURES = 60
KEEP_PLAYER_CAPTURES, MAX_PLAYER_CAPTURES_GB = 500, 1  # defaults of project.json player.keep_captures, max_captures_gb
LONGEST_START_DELAY = 60  # seconds; brokers waiting for the same hour don't all start a process at once
PLAYER_CAPTURE = re.compile(r"capture-[0-9a-f]{32}\.png")  # players.capture's own files, nothing else in a run folder


def _age(path, now):
    try:
        return now - path.stat().st_mtime
    except OSError:
        return 0


def _remove(path):
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return 1
    except OSError:
        return 0


def _captures(now):
    removed = 0
    for folder in RUNS.glob("*/captures"):
        shots = sorted(folder.glob("*.png"), key=lambda path: path.stat().st_mtime, reverse=True)
        for shot in shots[KEEP_CAPTURES:]:
            if _age(shot, now) > DAY:
                removed += _remove(shot)
                (folder / "layout" / (shot.stem + ".json")).unlink(missing_ok=True)
    return removed


def _old_children(folder, max_age, now, keep=lambda path: False):
    removed = 0
    for child in folder.glob("*") if folder.is_dir() else ():
        if child.is_dir() and _age(child, now) > max_age and not keep(child):
            removed += _remove(child)
    return removed


def _published(now):
    removed = 0
    for folder in (SYNC / "published").glob("*") if (SYNC / "published").is_dir() else ():
        manifest = folder / "manifest.json"
        try:
            created = json.loads(manifest.read_text(encoding="utf-8")).get("created_at", 0)
        except (OSError, ValueError):
            created = 0
        if now - (created or now - _age(folder, now)) > 14 * DAY:
            subprocess.run(["git", "-C", str(REPOSITORY), "update-ref", "-d", f"refs/worktree-broker/snapshots/{folder.name}"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            removed += _remove(folder)
    return removed


def _running(run_folder):
    try:
        from broker_state import player_running

        return player_running(json.loads((run_folder / "run.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError):
        return False
    except Exception:  # noqa: BLE001 - Windows won't tell (access denied): count it as running
        return True


def _last_written(folder, now):
    """Seconds since a file in the run folder was written. Not the folder's own time: deleting a screenshot renews that."""
    return min((_age(path, now) for path in folder.iterdir() if path.is_file()), default=_age(folder, now))


def _player_runs(now):
    removed = 0
    for run in RUNS.glob("*/*/run.json"):
        folder = run.parent
        if _last_written(folder, now) > 7 * DAY and not _running(folder):
            removed += _remove(folder)
    return removed


def _limit(name, default):
    """A number from project.json's player section; a wrong value means the default, so it can't stop the other pruning."""
    value = PROJECT.get("player", {}).get(name, default)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else default


def excess_player_captures(now=None):
    """[(path, bytes)] of the player screenshots over the limit, newest first. Deletes nothing."""
    now = time.time() if now is None else now
    shots = []
    for path in (RUNS / "players").glob("*/capture-*.png"):
        try:
            stat = path.stat()
        except OSError:
            continue
        if PLAYER_CAPTURE.fullmatch(path.name):
            shots.append((stat.st_mtime, stat.st_size, path))
    shots.sort(key=lambda shot: shot[0], reverse=True)
    count, room = _limit("keep_captures", KEEP_PLAYER_CAPTURES), _limit("max_captures_gb", MAX_PLAYER_CAPTURES_GB) * 1024 ** 3
    excess, running, used = [], {}, 0
    for index, (stamp, size, path) in enumerate(shots):
        used += size
        if (index < count and used <= room) or now - stamp <= DAY:
            continue
        if path.parent not in running:
            running[path.parent] = _running(path.parent)
        if not running[path.parent]:
            excess.append((path, size))
    return excess


def _player_captures(now):
    return sum(_remove(path) for path, _ in excess_player_captures(now))


def _sessions(now):
    removed = 0
    for file in SESSIONS.glob("*.json"):
        try:
            record = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = {}
        updated = record.get("updated_at") or (now - _age(file, now))
        if (record.get("state") == "Closed" and now - updated > DAY) or now - updated > 7 * DAY:
            removed += _remove(file)
    return removed


def _builds():
    try:
        import builds

        return sum(len(removed) for removed in builds.prune().values())
    except Exception:  # noqa: BLE001 - a build folder in use or a missing main route must not stop the other pruning
        return 0


def _build_results(now):
    try:
        import builds

        return builds.prune_results(7 * DAY, now)
    except Exception:  # noqa: BLE001 - a missing main route must not stop the other pruning
        return 0


def _pid_alive(pid):
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - unknown counts as alive, so a live chat's mark is never removed
        return True


def _turn_marks():
    """Turn-end marks of broker processes that are gone (turn_end.py writes one per broker pid)."""
    removed = 0
    for mark in (RUNS / "turns").glob("*.json"):
        if mark.stem.isdigit() and not _pid_alive(int(mark.stem)):
            removed += _remove(mark)
    return removed


def _launch_locks(now):
    """Per-folder launch locks (players.py) older than an hour that no start holds: the lock is a byte lock on an open
    handle, so one we can take ourselves has no owner. Windows refuses to delete a file another process has open."""
    import msvcrt

    removed = 0
    for path in (RUNS / "players").glob("launch-*.lock"):
        if _age(path, now) < HOUR:
            continue
        try:
            with path.open("a+b") as handle:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            continue  # a player start holds it right now
        removed += _remove(path)
    return removed


def due_in(now=None):
    """Seconds until the next pass; 0 when it is due."""
    now = time.time() if now is None else now
    if not MARKER.exists():
        return 0
    return min(HOUR, max(0, HOUR - _age(MARKER, now)))  # at most an hour, even if the clock was set back


@contextmanager
def _only_one():
    """Yields whether this process may prune now: False while another one is at it."""
    import msvcrt

    MARKER.parent.mkdir(parents=True, exist_ok=True)
    with MARKER.with_suffix(".lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def run(force=False, now=None):
    """Prune once an hour at most. Returns {what: items removed}, or None when it isn't due or another process is
    pruning. force: prune even if it isn't due."""
    now = time.time() if now is None else now
    if not force and due_in(now) > 0:
        return None
    with _only_one() as mine:
        if not mine or (not force and due_in(now) > 0):  # done by another process just before we got the lock
            return None
        MARKER.write_text(str(now), encoding="utf-8")
        return _prune(now)


def keep_going(wait=time.sleep):
    """Runs in a broker's background thread for as long as the broker is open, see the top of this file."""
    while True:
        try:
            if due_in() <= 0:
                subprocess.run([sys.executable, str(HERE / "housekeeping.py"), "--if-due"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(HERE),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # Not due yet: until it is. Still due (it failed, or another process is pruning): not again right away.
            pause = due_in() or 10 * 60
        except Exception:  # noqa: BLE001 - tidying up must never disturb the broker
            pause = HOUR
        wait(pause + random.uniform(1, LONGEST_START_DELAY))


def _prune(now):
    return {
        "captures": _captures(now),
        "verify": _old_children(RUNS / "verify", 7 * DAY, now),
        "previews": _old_children(SYNC / "previews", 3 * DAY, now),
        "published": _published(now),
        "player_runs": _player_runs(now),
        "player_captures": _player_captures(now),
        "sessions": _sessions(now),
        "builds": _builds(),
        "build_results": _build_results(now),
        "turn_marks": _turn_marks(),
        "launch_locks": _launch_locks(now),
    }


if __name__ == "__main__":
    done = run(force="--if-due" not in sys.argv[1:])
    print(json.dumps(done, indent=2) if done is not None else "Nothing done: not due yet, or another process is pruning.")
