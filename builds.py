"""Player builds through the main editor's build queue (unity-package/Editor/BuildQueue.cs; docs/builds.md).

Each request is its own file in <main>/Library/WorktreeBroker/builds/, named by a fresh id, so two chats asking at once
never overwrite each other. The editor builds them one at a time, oldest first, while it is idle, and writes
<id>.result.json. How the project builds (target, defines, extra files) is the project's own [BuildHandler] method.
"""

import json
import os
import time
from pathlib import Path
from uuid import uuid4

import broker_state

WAIT_SECONDS = 50
STATES = ("request", "building", "result")


def folder():
    return Path(broker_state.main_route()["worktree"]).resolve() / "Library" / "WorktreeBroker" / "builds"


def _checked_id(build_id):
    if not build_id or Path(build_id).name != build_id or not all(c.isalnum() or c == "-" for c in build_id):
        raise ValueError(f"Invalid build id: {build_id!r}")
    return build_id


def request(output, development=False, target=None, requested_by=None):
    """Queue a build. output: the player's path (for Windows the .exe), absolute. Returns the build id."""
    output_path = Path(output)
    if not output_path.is_absolute():
        raise ValueError("output must be an absolute path (for Windows, the player's .exe)")
    directory = folder()
    directory.mkdir(parents=True, exist_ok=True)
    build_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
    body = {"id": build_id, "output": str(output_path), "development": bool(development),
            "target": target or "", "requested_by": requested_by or ""}
    temporary = directory / f"{build_id}.tmp"
    temporary.write_text(json.dumps(body, indent=1), encoding="utf-8")
    # The editor only looks at *.request.json, so it never sees a half-written request.
    os.replace(temporary, directory / f"{build_id}.request.json")
    return build_id


def state(build_id):
    """queued (with how many are ahead), building, or done with the editor's result."""
    _checked_id(build_id)
    directory = folder()
    result = directory / f"{build_id}.result.json"
    if result.is_file():
        return {"build_id": build_id, "state": "done", **broker_state.read_json(result)}
    if (directory / f"{build_id}.building.json").is_file():
        return {"build_id": build_id, "state": "building"}
    mine = directory / f"{build_id}.request.json"
    if mine.is_file():
        queued = sorted(directory.glob("*.request.json"), key=lambda path: path.stat().st_mtime)
        building = [path.name.split(".")[0] for path in directory.glob("*.building.json")]
        return {"build_id": build_id, "state": "queued", "ahead": queued.index(mine) + len(building),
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


SCHEMA = {"type": "object", "properties": {
    "output": {"type": "string", "description": "Absolute path of the player to build (for Windows, the .exe)."},
    "development": {"type": "boolean", "description": "Development build (needed to drive it with player_* tools)."},
    "target": {"type": "string", "description": "Unity BuildTarget name, e.g. StandaloneWindows64. Default: the "
                                                "editor's active target, or whatever the project's [BuildHandler] picks."},
}, "required": ["output"], "additionalProperties": False}

ID_SCHEMA = {"type": "object", "properties": {"build_id": {"type": "string"}}, "required": ["build_id"],
             "additionalProperties": False}
