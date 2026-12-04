"""Which chat edited which file, so a commit never sweeps in another chat's unfinished work.

Why: chats share one checkout, and `commit.py` commits whole files. On 2026-12-04 one chat committed a shared
docs file and took another chat's fresh entry with it. The session hook records every Edit/Write (any file type) in
`.sessions/edits.jsonl` with the editing chat's identity: its client process (turn_end.chat_process: the nearest
claude.exe/codex.exe/node.exe ancestor) and that process's start time, so a reused pid is never mistaken for it.

`foreign_edits(root, paths, me)` lists edits to the named files made by other chats after the file's last commit.
`commit.py` refuses those files unless the committer passes `include_others` or commits its own hunks with `patch`.

Shell commands' edits are recorded too (shell_edits.py, `"via": "shell"`). Limits: a background command's edits and
other programs' edits aren't recorded; a commit run from a plain terminal (no chat above it) is never refused.
"""

import json
import subprocess
import time
from pathlib import Path


def chat_identity(chain=None):
    """{"pid", "started"} of the chat process above this process (or above `chain`), or None."""
    try:
        import presence
        import procs
        import turn_end

        table = procs.processes()
        names = {pid: row["name"] for pid, row in table.items()}
        pid = turn_end.chat_process(presence.ancestors() if chain is None else chain, names)
        return {"pid": pid, "started": round(table[pid]["created"], 1)} if pid else None
    except Exception:  # noqa: BLE001 - unknown identity only weakens the guard, never breaks a hook or commit
        return None


def same_chat(a, b):
    return bool(a and b and a.get("pid") == b.get("pid") and abs(a.get("started", 0) - b.get("started", 0)) < 2)


def _last_commit_time(root, relative):
    result = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct", "--", relative], capture_output=True,
                            text=True, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def _edits():
    from compile_status import EDITS

    try:
        lines = EDITS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def foreign_edits(root, paths, me, edits=None, commit_time=None):
    """[{file, session, source, time, chat}] for the newest edit by each other chat to each named path (files or folders)
    since that file's last commit. Empty when `me` is None (a terminal commit)."""
    if not me:
        return []
    root = Path(root).resolve()
    targets = [(root / p).resolve() if not Path(p).is_absolute() else Path(p).resolve() for p in paths]
    commit_time = commit_time or (lambda relative: _last_commit_time(root, relative))
    found, since = {}, {}
    for row in edits if edits is not None else _edits():
        chat = row.get("chat")
        if not chat or same_chat(chat, me):
            continue  # older records have no chat: unknown, not foreign
        try:
            file = Path(row["file"]).resolve()
        except (KeyError, OSError, TypeError):
            continue
        if not any(file == target or file.is_relative_to(target) for target in targets) or not file.is_relative_to(root):
            continue
        relative = file.relative_to(root).as_posix()
        if relative not in since:
            since[relative] = commit_time(relative)
        if row.get("time", 0) > since[relative]:
            found[(relative, chat["pid"])] = {"file": relative, "session": row.get("session"),
                                              "source": row.get("source"), "time": row.get("time"), "chat": chat,
                                              "via": row.get("via")}
    return sorted(found.values(), key=lambda item: (item["file"], item["time"]))


def describe(conflicts):
    lines = []
    for item in conflicts:
        when = time.strftime("%H:%M", time.localtime(item["time"]))
        who = {"claude": "Claude Code", "codex": "Codex"}.get(item.get("source"), "another chat")
        lines.append(f"{item['file']}: {who} chat {str(item.get('session') or '?')[:8]} (pid {item['chat']['pid']}) "
                     f"edited it at {when}{' with a shell command' if item.get('via') == 'shell' else ''}, "
                     "after its last commit")
    return lines
