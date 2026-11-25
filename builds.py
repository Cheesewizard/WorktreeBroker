"""Player builds through the main editor's build queue (unity-package/Editor/BuildQueue.cs; docs/builds.md).

Each request is its own file in <main>/Library/WorktreeBroker/builds/, named by a fresh id, so two chats asking at once
never overwrite each other. The editor builds them one at a time, oldest first, while it is idle, and writes
<id>.result.json. How the project builds (target, defines, extra files) is the project's own [BuildHandler] method.

Where builds go (docs/builds.md, "Where builds go"): under the builds folder (project.json `builds.folder`, default
<repo>/Builds) the broker manages two buckets, each holding one folder per build named by its build id:

    Previews/<build id>/            preview_start's cached development players
    Players/<build id>[-label]/     build_player requests that pass only a file name

Each bucket keeps the newest `builds.keep` (default 5) folders. Older ones are deleted when a new build is queued and by
the hourly housekeeping, except a folder that a running process uses, a build still queued or building, and any folder
holding a file named KEEP. Anything else under the builds folder, and any absolute output elsewhere, is never touched.
"""

import json
import os
import re
import shutil
import time
from pathlib import Path
from uuid import uuid4

import broker_state
from lease import locked_file

WAIT_SECONDS = 50
STATES = ("request", "building", "result")
DEFAULT_KEEP = 5
PIN = "KEEP"
TRASH_PREFIX = ".deleting-"


def folder():
    return Path(broker_state.main_route()["worktree"]).resolve() / "Library" / "WorktreeBroker" / "builds"


def _settings():
    return broker_state.PROJECT.get("builds", {})


def root():
    configured = _settings().get("folder")
    if not configured:
        return broker_state.REPOSITORY / "Builds"
    path = Path(configured)
    return path if path.is_absolute() else broker_state.REPOSITORY / path


def previews_folder():
    return root() / "Previews"


def players_folder():
    return root() / "Players"


def _legacy_previews():
    # Before 2026-11-24 previews went to Builds/WorktreeBroker/previews/<random hex>. Brokers still running the old code
    # keep writing there until they restart, so that folder is pruned and read as part of the preview bucket.
    return broker_state.REPOSITORY / "Builds" / "WorktreeBroker" / "previews"


def keep_count():
    return max(1, int(_settings().get("keep", DEFAULT_KEEP)))


def _new_id():
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"


def _checked_id(build_id):
    if not build_id or Path(build_id).name != build_id or not all(c.isalnum() or c == "-" for c in build_id):
        raise ValueError(f"Invalid build id: {build_id!r}")
    return build_id


def _slug(label):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", label or "").strip("-")[:40]
    if not slug:
        raise ValueError(f"label needs at least one letter or digit: {label!r}")
    return slug


def request(output, development=False, target=None, requested_by=None, label=None, build_id=None):
    """Queue a build. Returns the build id.

    output: just the player's file name (for Windows the .exe, e.g. CoopAdventure.exe), which places it in
    Players/<build id>[-label]/ where old builds are pruned; or an absolute path, which is left alone.
    """
    build_id = _checked_id(build_id) if build_id else _new_id()
    output_path = Path(output)
    if not output_path.is_absolute():
        if output_path.name != str(output) or not output_path.suffix:
            raise ValueError("output is either the player's file name alone (e.g. CoopAdventure.exe, built into "
                             "Builds/Players/<build id>/) or an absolute path (for Windows, the player's .exe)")
        output_path = players_folder() / (build_id + (f"-{_slug(label)}" if label else "")) / output_path.name
    elif label:
        raise ValueError("label only names the folder for a bare file name output; an absolute output names its own")
    library = broker_state.REPOSITORY / "Library"
    if output_path.resolve().is_relative_to(library.resolve()):
        raise ValueError(f"Unity refuses player builds inside {library}. Use an output under Builds instead.")
    directory = folder()
    directory.mkdir(parents=True, exist_ok=True)
    body = {"id": build_id, "output": str(output_path), "development": bool(development),
            "target": target or "", "requested_by": requested_by or ""}
    temporary = directory / f"{build_id}.tmp"
    temporary.write_text(json.dumps(body, indent=1), encoding="utf-8")
    # The editor only looks at *.request.json, so it never sees a half-written request.
    os.replace(temporary, directory / f"{build_id}.request.json")
    try:
        prune()
    except Exception:  # noqa: BLE001 - pruning must never fail a build request
        pass
    return build_id


def _record(path):
    try:
        return broker_state.read_json(path)
    except (FileNotFoundError, ValueError):
        return {}


def state(build_id):
    """queued (with how many are ahead), building, or done with the editor's result."""
    _checked_id(build_id)
    directory = folder()
    result = directory / f"{build_id}.result.json"
    if result.is_file():
        return {"build_id": build_id, "state": "done", **broker_state.read_json(result)}
    building = directory / f"{build_id}.building.json"
    if building.is_file():
        return {"build_id": build_id, "state": "building", "output": _record(building).get("output")}
    mine = directory / f"{build_id}.request.json"
    if mine.is_file():
        queued = sorted(directory.glob("*.request.json"), key=lambda path: path.stat().st_mtime)
        running = [path.name.split(".")[0] for path in directory.glob("*.building.json")]
        return {"build_id": build_id, "state": "queued", "ahead": queued.index(mine) + len(running),
                "output": _record(mine).get("output"),
                "note": "The editor builds while idle: not in Play mode and not compiling."}
    raise ValueError(f"No build {build_id} (unknown id, or its files were removed)")


def wait(build_id, seconds=WAIT_SECONDS):
    deadline = time.monotonic() + seconds
    while True:
        current = state(build_id)
        if current["state"] == "done" or time.monotonic() >= deadline:
            if current["state"] != "done":
                current["next"] = "Call build_status with this build_id to keep waiting."
            return current
        time.sleep(1)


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
    for path in sorted(directory.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        build_id, kind = path.name.split(".")[0], path.name.split(".")[1]
        if kind not in STATES or any(row["build_id"] == build_id for row in rows):
            continue
        row = state(build_id)
        rows.append({key: row.get(key) for key in ("build_id", "state", "ok", "result", "output", "seconds", "ahead")
                     if row.get(key) is not None})
        if len(rows) >= limit:
            break
    return rows


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _built_at(path):
    """When the build folder was made: its build id's timestamp, else (legacy hex names) the folder's creation time."""
    match = re.match(r"(\d{8}-\d{6})-", path.name)
    if match:
        return time.mktime(time.strptime(match.group(1), "%Y%m%d-%H%M%S"))
    info = path.stat()
    return getattr(info, "st_birthtime", info.st_ctime)


def _busy_folders():
    """Folders that must stay: outputs of builds still queued or building, and folders a running process started from."""
    busy = set()
    directory = folder()
    for pattern in ("*.request.json", "*.building.json"):
        for path in directory.glob(pattern) if directory.is_dir() else ():
            output = _record(path).get("output")
            if output:
                busy.add(_key(Path(output).parent))
    # The preview preview_start would hand out now, even if newer preview builds failed.
    caches = {_key(previews_folder()), _key(_legacy_previews())}
    results = sorted(directory.glob("*.result.json"), reverse=True) if directory.is_dir() else ()
    for path in results:
        record = _record(path)
        output = Path(record.get("output") or "")
        if record.get("ok") and record.get("development") and _key(output.parent.parent) in caches and output.is_file():
            busy.add(_key(output.parent))
            break
    try:
        import psutil

        for process in psutil.process_iter(["exe"]):
            exe = process.info.get("exe")
            if exe:
                busy.add(_key(Path(exe).parent))
    except Exception:  # noqa: BLE001 - without the process list, the rename below still refuses folders in use
        pass
    return busy


def prune(keep=None):
    """Delete all but the newest `keep` build folders in each managed bucket. Returns {bucket: [folders removed]}."""
    keep = keep_count() if keep is None else keep
    busy = _busy_folders()
    report = {}
    for bucket, parents in (("previews", [previews_folder(), _legacy_previews()]), ("players", [players_folder()])):
        builds, removed = [], []
        for parent in parents:
            if not parent.is_dir():
                continue
            for child in parent.iterdir():
                if not child.is_dir():
                    continue
                if child.name.startswith(TRASH_PREFIX):
                    shutil.rmtree(child, ignore_errors=True)  # left over from an interrupted delete
                elif not child.name.startswith(".") and not (child / PIN).exists():
                    builds.append(child)
        builds.sort(key=_built_at, reverse=True)
        for build in builds[keep:]:
            if _key(build) in busy:
                continue
            # Rename first: Windows refuses to rename a folder while a file in it is open, so a player the process scan
            # missed keeps its build intact instead of losing half its files to rmtree.
            trash = build.with_name(TRASH_PREFIX + build.name)
            try:
                os.rename(build, trash)
            except OSError:
                continue
            shutil.rmtree(trash, ignore_errors=True)
            removed.append(build.name)
        report[bucket] = removed
    return report


def preview(requested_by, refresh=False):
    """Use the last successful preview, or share one pending build across sessions."""
    config = broker_state.PROJECT.get("preview", {})
    executable = config.get("executable")
    if not executable or Path(executable).name != executable:
        raise RuntimeError("Configure preview.executable in the broker's project.json first.")
    directory = folder()
    cache = previews_folder()
    caches = {_key(cache), _key(_legacy_previews())}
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
                return {"build_id": build_id, "state": "ready", "output": str(output), "cached": True}
            if kind in {"request", "building"}:
                pending = pending or state(build_id)
        if pending:
            return pending
        build_id = _new_id()
        output = cache / build_id / executable
        request(str(output), development=True, requested_by=requested_by, build_id=build_id)
        broker_state.write_json(ticket, {"build_id": build_id})
        return state(build_id)


SCHEMA = {"type": "object", "properties": {
    "output": {"type": "string", "description": "The player's file name alone (for Windows the .exe, e.g. "
                                                "CoopAdventure.exe): it builds into Builds/Players/<build id>[-label]/, "
                                                "where only the newest few builds are kept. Or an absolute path, which "
                                                "is never cleaned up."},
    "label": {"type": "string", "description": "Optional short name appended to the folder, e.g. voice-timing."},
    "development": {"type": "boolean", "description": "Development build (needed to drive it with player_* tools)."},
    "target": {"type": "string", "description": "Unity BuildTarget name, e.g. StandaloneWindows64. Default: the "
                                                "editor's active target, or whatever the project's [BuildHandler] picks."},
}, "required": ["output"], "additionalProperties": False}

ID_SCHEMA = {"type": "object", "properties": {"build_id": {"type": "string"}}, "required": ["build_id"],
             "additionalProperties": False}
