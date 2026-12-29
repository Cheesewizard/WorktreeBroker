"""Player builds through the main editor's build queue (unity-package/Editor/BuildQueue.cs; docs/builds.md).

Each request is its own file in <Unity project>/Library/WorktreeBroker/builds/, named by a fresh id, so two chats asking at once
never overwrite each other. The editor builds them one at a time, oldest first, while it is idle, and writes
<id>.result.json. How the project builds (target, defines, extra files) is the project's own [BuildHandler] method.

Where builds go (docs/builds.md, "Where builds go"): under the builds folder (project.json `builds.folder`, default
<Unity project>/Builds) the broker manages two buckets, each holding one folder per build named by its build id:

    Previews/<build id>~<session>/            preview_start's cached development players
    Players/<build id>~<session>[-label]/     build_player requests that pass only a file name

Each session gets builds.keep unmarked slots across both buckets. KEEP exempts a build from all rotation.
Pending replacements leave the latest completed build available. Running and building players are never removed.
Absolute outputs outside the build root and manually named folders are outside retention.

A build is refused while its drive has less than `builds.min_free_gb` (default 10, 0 = no check) free, after deleting the
builds that may go: a build takes several GB, and a full system drive breaks far more than the build.
"""

from hashlib import sha256
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import broker_state
import presence
from lease import locked_file

PROCESS_STARTED = time.time_ns()
WAIT_SECONDS = 50
STATES = ("request", "building", "result")
DEFAULT_KEEP = 1
DEFAULT_MIN_FREE_GB = 10
GB = 1024 ** 3  # as Windows shows it
PIN = "KEEP"
TRASH_PREFIX = ".deleting-"
# A folder the broker made in a bucket: <build id> or <build id>-<label slug>. Only these are ever pruned.
BUILD_FOLDER = re.compile(r"(?P<build_id>\d{8}-\d{6}-[0-9a-f]{6})(?:~(?P<session>[0-9a-f]{16}))?(?:-[A-Za-z0-9-]+)?")


class LowDiskSpace(RuntimeError):
    pass


def folder():
    project = broker_state.unity_root(Path(broker_state.main_route()["worktree"]).resolve())
    return project / "Library" / "WorktreeBroker" / "builds"


def _settings():
    return broker_state.PROJECT.get("builds", {})


def root():
    configured = _settings().get("folder")
    if not configured:
        return broker_state.unity_root() / "Builds"
    path = Path(configured)
    return path if path.is_absolute() else broker_state.unity_root() / path


def previews_folder():
    return root() / "Previews"


def players_folder():
    return root() / "Players"


def keep_count():
    return max(1, int(_settings().get("keep", DEFAULT_KEEP)))


def _check_space(output):
    """Raises LowDiskSpace when the drive `output` goes to is too full for another build."""
    needed = float(_settings().get("min_free_gb", DEFAULT_MIN_FREE_GB))
    place = Path(output).resolve()
    while not place.exists() and place != place.parent:
        place = place.parent
    try:
        free = shutil.disk_usage(place).free / GB
    except OSError:
        return  # no such drive: the build itself will say so
    if free < needed:
        raise LowDiskSpace(
            f"Build not queued: {place.anchor} has {free:.1f} GB free, and builds need at least {needed:g} GB there "
            "(project.json builds.min_free_gb). Builds beyond builds.keep were already deleted. Tell the user the drive is "
            "almost full, and don't delete anything to get around this. preview_start without refresh still opens the "
            "newest finished preview, if there is one.")


def _new_id():
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"


def _session_key():
    """One MCP server per session. A host-provided chat id also survives reconnects."""
    for name in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        if os.environ.get(name):
            return f"{name}:{os.environ[name]}"
    server = presence.current()
    if server:
        return f"broker:{server['pid']}:{server['started']}"
    return f"process:{os.getpid()}:{PROCESS_STARTED}"


def _session_tag(key):
    return sha256(key.encode()).hexdigest()[:16]


def _build_name(build_id):
    session = _session_tag(_session_key())
    return f"{build_id}~{session}"


def _checked_id(build_id):
    if not build_id or Path(build_id).name != build_id or not all(c.isalnum() or c == "-" for c in build_id):
        raise ValueError(f"Invalid build id: {build_id!r}")
    return build_id


def _slug(label):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", label or "").strip("-")[:40]
    if not slug:
        raise ValueError(f"label needs at least one letter or digit: {label!r}")
    return slug


def _in_builds_folder(path):
    return Path(path).resolve().is_relative_to(root().resolve())


def request(output, development=False, target=None, requested_by=None, label=None, build_id=None, prune_now=True,
            _managed=False):
    """Queue a build. Returns the build id.

    output: just the player's file name (for Windows the .exe, e.g. MyGame.exe), which places it in
    Players/<build id>~<session>[-label]/ where old builds are pruned; or an absolute path outside the builds folder, which is
    left alone. prune_now=False leaves pruning to the caller (preview() prunes after releasing its queue lock).
    _managed: preview() placing its own build in Previews/<build id>~<session>/.
    """
    build_id = _checked_id(build_id) if build_id else _new_id()
    output_path = Path(output)
    if not output_path.is_absolute():
        if output_path.name != str(output) or not output_path.suffix:
            raise ValueError("output is either the player's file name alone (e.g. MyGame.exe, built into "
                             "Builds/Players/<build id>~<session>/) or an absolute path (for Windows, the player's .exe)")
        output_path = players_folder() / (_build_name(build_id) + (f"-{_slug(label)}" if label else "")) / output_path.name
    elif label:
        raise ValueError("label only names the folder for a bare file name output; an absolute output names its own")
    elif not _managed and _in_builds_folder(output_path):
        raise ValueError(f"An absolute output inside {root()} would escape its build limit. Pass the file name alone "
                         "(with a label to tell it apart) to build into Players, or an absolute path elsewhere.")
    library = broker_state.unity_root() / "Library"
    if output_path.resolve().is_relative_to(library.resolve()):
        raise ValueError(f"Unity refuses player builds inside {library}. Pass the file name alone instead.")
    try:
        _check_space(output_path)
    except LowDiskSpace:
        if not prune_now:
            raise
        _prune_quietly()
        _check_space(output_path)
    directory = folder()
    directory.mkdir(parents=True, exist_ok=True)
    body = {"id": build_id, "output": str(output_path), "development": bool(development),
            "target": target or "", "requested_by": requested_by or ""}
    temporary = directory / f"{build_id}.tmp"
    temporary.write_text(json.dumps(body, indent=1), encoding="utf-8")
    # The editor only looks at *.request.json, so it never sees a half-written request.
    os.replace(temporary, directory / f"{build_id}.request.json")
    if prune_now:
        _prune_quietly()
    return build_id


def _prune_quietly():
    try:
        prune()
    except Exception:
        logging.exception("Could not prune player builds")


def _record(path):
    try:
        return broker_state.read_json(path)
    except (FileNotFoundError, ValueError):
        return {}


def _mtime(path):
    """A file's modification time, or None if it just vanished (the editor renames request files as it works)."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _state_once(directory, build_id):
    """One look at the build's files; None if they moved between two reads (the caller looks again)."""
    result = directory / f"{build_id}.result.json"
    if result.is_file():
        return {"build_id": build_id, "state": "done", **broker_state.read_json(result)}
    building = directory / f"{build_id}.building.json"
    if building.is_file():
        return {"build_id": build_id, "state": "building", "output": _record(building).get("output")}
    mine = directory / f"{build_id}.request.json"
    if mine.is_file():
        stamped = [(stamp, path) for path in directory.glob("*.request.json") if (stamp := _mtime(path)) is not None]
        queued = [path for _, path in sorted(stamped)]
        if mine not in queued:
            return None  # claimed by the editor since is_file()
        running = [path.name.split(".")[0] for path in directory.glob("*.building.json")]
        return {"build_id": build_id, "state": "queued", "ahead": queued.index(mine) + len(running),
                "output": _record(mine).get("output"),
                "note": "The editor builds while idle: not in Play mode and not compiling."}
    return None


def state(build_id):
    """queued (with how many are ahead), building, or done with the editor's result."""
    _checked_id(build_id)
    directory = folder()
    # The editor renames request -> building -> result while we read; a file that vanishes between two reads is a
    # move, not an error, so look again a few times before calling the build unknown.
    for attempt in range(5):
        try:
            current = _state_once(directory, build_id)
        except (FileNotFoundError, ValueError):  # gone, or a result being written
            current = None
        if current:
            return current
        if attempt < 4:
            time.sleep(0.05)
    raise ValueError(f"No build {build_id} (unknown id, or its files were removed)")


def wait(build_id, seconds=WAIT_SECONDS):
    deadline = time.monotonic() + seconds
    while True:
        current = state(build_id)
        if current["state"] == "done" or time.monotonic() >= deadline:
            if current["state"] != "done":
                current["next"] = "Call build_status with this build_id to keep waiting."
            else:
                if current.get("ok"):
                    current["contents"] = contents(current)
                _prune_quietly()
            return current
        time.sleep(1)


def contents(record):
    """What went into a finished build and what changed since (build_stamp.py), or None."""
    import build_stamp

    return build_stamp.stamp(broker_state.REPOSITORY, record)


def withdraw(build_id):
    """Remove a request that hasn't started. A running build can't be stopped from outside the editor."""
    path = folder() / f"{_checked_id(build_id)}.request.json"
    try:
        path.unlink()
    except FileNotFoundError:
        raise ValueError(f"Build {build_id} isn't queued (already building, done, or unknown)") from None
    return {"build_id": build_id, "withdrawn": True}


def recent(limit=10):
    directory = folder()
    if not directory.is_dir():
        return []
    rows = []
    stamped = [(stamp, path) for path in directory.glob("*.json") if (stamp := _mtime(path)) is not None]
    for _, path in sorted(stamped, key=lambda pair: pair[0], reverse=True):
        build_id, kind = path.name.split(".")[0], path.name.split(".")[1]
        if kind not in STATES or any(row["build_id"] == build_id for row in rows):
            continue
        try:
            row = state(build_id)
        except ValueError:
            continue  # removed while we listed
        rows.append({key: row.get(key) for key in ("build_id", "state", "ok", "result", "output", "seconds", "ahead")
                     if row.get(key) is not None})
        if len(rows) >= limit:
            break
    return rows


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def is_preview(output):
    """Whether a build's output is one of preview_start's."""
    return _key(Path(output).parent.parent) == _key(previews_folder())


def _current_preview_result():
    """The result file of the preview preview_start would hand out now (the newest good one), or None."""
    directory = folder()
    results = sorted(directory.glob("*.result.json"), reverse=True) if directory.is_dir() else ()
    for path in results:
        record = _record(path)
        output = Path(record.get("output") or "")
        if record.get("ok") and record.get("development") and is_preview(output) and output.is_file():
            return path
    return None


def _busy_folders():
    """Folders that must stay: outputs of builds still queued or building, and folders a running process started from."""
    busy = set()
    directory = folder()
    for pattern in ("*.request.json", "*.building.json"):
        for path in directory.glob(pattern) if directory.is_dir() else ():
            output = _record(path).get("output")
            if output:
                busy.add(_key(Path(output).parent))
    try:
        import psutil

        for process in psutil.process_iter(["exe"]):
            exe = process.info.get("exe")
            if exe:
                busy.add(_key(Path(exe).parent))
    except Exception as error:
        raise RuntimeError("Cannot check running players safely") from error
    return busy


def _retention_groups(busy):
    groups = {}
    for bucket, parent in (("previews", previews_folder()), ("players", players_folder())):
        if parent.resolve() != parent.absolute():
            raise RuntimeError(f"Refusing to prune redirected build folder {parent}")
        paths = {_key(child): child for child in parent.iterdir() if child.is_dir()} if parent.is_dir() else {}
        # Session close must also track requests whose output folders do not exist yet.
        for key in busy:
            if _key(Path(key).parent) == _key(parent):
                paths.setdefault(key, Path(key))
        for child in paths.values():
            match = BUILD_FOLDER.fullmatch(child.name)
            if not match or child.is_symlink() or child.is_junction():
                continue
            groups.setdefault(match["session"], []).append((bucket, child))
    return groups


def _build_order(entry):
    path = entry[1]
    try:
        created = path.stat().st_birthtime_ns
    except FileNotFoundError:
        created = time.time_ns()  # queued
    return path.name[:15], created, path.name


def session_ended(source, session_id):
    variable = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}[source]
    if session_id:
        prune(ended=_session_tag(f"{variable}:{session_id}"))


def server_ended():
    # Only clients without a host session ID use the server lifetime as their session.
    key = _session_key()
    if key.startswith("broker:"):
        prune(ended=_session_tag(key))


def _remove_trash(trash):
    for path in trash:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            continue
        except OSError as error:
            logging.warning("Will retry build cleanup for %s: %s", path, error)


def _trash_folders(parent):
    for path in parent.glob(TRASH_PREFIX + "*"):
        if (BUILD_FOLDER.fullmatch(path.name[len(TRASH_PREFIX):]) and path.is_dir()
                and not path.is_symlink() and not path.is_junction()):
            yield path


def prune(keep=None, *, ended=None):
    """Rotate unmarked builds, or expire only the session named by a lifecycle event."""
    keep = keep_count() if keep is None else keep
    if keep < 1:
        raise ValueError("Build retention must allow at least one build")
    report = {"previews": [], "players": []}
    expire = _settings().get("delete_on_session_end", True)
    if not isinstance(expire, bool):
        raise ValueError("builds.delete_on_session_end must be true or false")
    if not root().is_dir() or (ended is not None and not expire):
        return report
    trash = []
    with locked_file(root() / ".retention.lock"):
        busy = _busy_folders()
        groups = _retention_groups(busy)
        # Remember exact outputs, so a reopened chat's new builds cannot inherit an earlier close.
        pending = root() / ".expired-builds.json"
        expired = set(broker_state.read_json(pending)) if pending.exists() else set()
        if ended is not None:
            if ended not in groups:
                return report
            expired.update(path.name for _, path in groups.get(ended, []))
        else:
            for parent in (previews_folder(), players_folder()):
                trash.extend(_trash_folders(parent))
        remaining = set()
        queue = folder()
        for session, entries in groups.items():
            ordinary = []
            victims = []
            for bucket, path in entries:
                if (path / PIN).is_file():
                    continue
                if expire and path.name in expired:
                    remaining.add(path.name)
                    if ended is None or session == ended:
                        victims.append((bucket, path))
                elif ended is None:
                    build_id = BUILD_FOLDER.fullmatch(path.name)["build_id"]
                    if (queue / f"{build_id}.request.json").exists() or (queue / f"{build_id}.building.json").exists():
                        continue
                    if _record(queue / f"{build_id}.result.json").get("ok") is False:
                        victims.append((bucket, path))
                    else:
                        ordinary.append((bucket, path))
            if ended is None:
                victims.extend(sorted(ordinary, key=_build_order)[:-keep])
            for bucket, build in victims:
                if _key(build) in busy or (build / PIN).is_file():
                    continue
                destination = build.with_name(TRASH_PREFIX + build.name)
                try:
                    os.rename(build, destination)
                except OSError as error:
                    logging.warning("Build still in use or unavailable %s: %s", build, error)
                    continue
                remaining.discard(build.name)
                report[bucket].append(build.name)
                trash.append(destination)
        if remaining:
            broker_state.write_json(pending, sorted(remaining))
        elif pending.exists():
            pending.unlink()
    if ended is None:
        _remove_trash(trash)
    elif trash:
        # A large player can take longer to unlink than the host allows its SessionEnd hook.
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--empty-trash"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return report


def prune_results(max_age, now=None):
    """Delete queue result files older than max_age seconds, except the one behind the current preview (preview_start
    finds its cached build through it). Returns how many were removed."""
    now = time.time() if now is None else now
    directory = folder()
    keep = _current_preview_result()
    removed = 0
    for path in directory.glob("*.result.json") if directory.is_dir() else ():
        stamp = _mtime(path)
        if stamp is None or now - stamp <= max_age or (keep and _key(path) == _key(keep)):
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def preview(requested_by, refresh=False):
    """Use the last successful preview, or share one pending build across sessions."""
    try:
        result = _preview(requested_by, refresh)
    except LowDiskSpace:
        _prune_quietly()  # outside the queue lock, see _preview
        result = _preview(requested_by, refresh)
    if result["state"] == "ready":
        _prune_quietly()
        if not Path(result["output"]).is_file():
            return _preview(requested_by, refresh)
    return result


def _preview(requested_by, refresh):
    config = broker_state.PROJECT.get("preview", {})
    executable = config.get("executable")
    if not executable or Path(executable).name != executable:
        raise RuntimeError("Configure preview.executable in the broker's project.json first.")
    directory = folder()
    cache = previews_folder()
    caches = {_key(cache)}
    cache.mkdir(parents=True, exist_ok=True)
    with locked_file(cache / "queue.lock"):
        ticket = cache / f"{executable}.latest.json"
        pending = None
        if ticket.is_file():
            try:
                latest = state(broker_state.read_json(ticket)["build_id"])
            except (FileNotFoundError, ValueError):
                pass  # The request was withdrawn or moved between queue states.
            else:
                if latest["state"] != "done":
                    pending = latest
        for path in sorted(directory.glob("*.json"), reverse=True):
            parts = path.name.split(".")
            if len(parts) != 3 or parts[1] not in STATES:
                continue
            try:
                record = broker_state.read_json(path)
            except FileNotFoundError:
                continue  # The editor just claimed or finished this request.
            output = Path(record.get("output") or "")
            if output.name != executable or _key(output.parent.parent) not in caches or not record.get("development"):
                continue
            build_id, kind, _ = parts
            if kind == "result" and record.get("ok") and output.is_file() and not refresh:
                return {"build_id": build_id, "state": "ready", "output": str(output), "cached": True,
                        "finished": record.get("finished"), "seconds": record.get("seconds")}
            if kind in {"request", "building"} and not pending:
                try:
                    pending = state(build_id)
                except ValueError:
                    pass  # withdrawn or removed while we looked
        if pending:
            return pending
        build_id = _new_id()
        output = cache / _build_name(build_id) / executable
        # Pruning deletes multi-GB folders: do it after the lock is released, since other brokers wait at most 5 s for it.
        request(str(output), development=True, requested_by=requested_by, build_id=build_id, prune_now=False,
                _managed=True)
        broker_state.write_json(ticket, {"build_id": build_id})
        queued = state(build_id)
    _prune_quietly()
    return queued


SCHEMA = {"type": "object", "properties": {
    "output": {"type": "string", "description": "The player's file name alone (for Windows the .exe, e.g. "
                                                "MyGame.exe): it builds into Builds/Players/<build id>~<session>[-label]/, "
                                                "with a per-session build limit. Or an absolute path outside "
                                                "the Builds folder, which is never cleaned up."},
    "label": {"type": "string", "description": "Optional short name appended to the folder, e.g. voice-timing."},
    "development": {"type": "boolean", "description": "Development build (needed to drive it with player_* tools)."},
    "target": {"type": "string", "description": "Unity BuildTarget name, e.g. StandaloneWindows64. Default: the "
                                                "editor's active target, or whatever the project's [BuildHandler] picks."},
}, "required": ["output"], "additionalProperties": False}

ID_SCHEMA = {"type": "object", "properties": {"build_id": {"type": "string"}}, "required": ["build_id"],
             "additionalProperties": False}


if __name__ == "__main__" and sys.argv[1:] == ["--empty-trash"]:
    for parent in (previews_folder(), players_folder()):
        if parent.resolve() == parent.absolute():
            _remove_trash(_trash_folders(parent))
