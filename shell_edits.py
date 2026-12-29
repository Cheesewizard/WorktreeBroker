"""Edits made by shell commands, for the commit guard (edit_owners.py), and interrupted turns, for turn_end.py.

Shell edits: Edit/Write tool calls name their file, but a Bash/PowerShell command (sed, a Python heredoc, a generator)
doesn't. So the session hook stamps the time before each shell command (PreToolUse) and, after it (PostToolUse), records
every changed file (`git status --porcelain`, ~0.3 s, in the async hook so the chat never waits) modified since that
stamp, as an edit by this chat with `"via": "shell"` and the command's start (`"since"`).

Time limit: Claude Code kills a hook after 10 s (install.py), which used to lose the command's edits without a trace.
All steps now share one deadline, HOOK_SECONDS after the hook process started: git gets what is left minus
RECORD_SECONDS, and all files go into the log in one write. If git doesn't answer in time, the log gets one `"unknown"`
row with the command's window instead. The stamp is marked `"ended"` first and deleted last, so a hook that is killed
anyway leaves a marked stamp, which counts as unknown too. commit.py warns when a file it commits may have been changed
by another chat's unknown command (edit_owners.unknown_edits).

- Stamps are keyed per tool call (the hook payload's tool_use_id), so a chat's parallel shell calls don't overwrite each
  other's start time; without an id they fall back to one stamp per session. A PostToolUse whose stamp is missing
  (its PreToolUse hadn't run yet, or never ran) records nothing rather than use an older command's stamp, and a stamp is
  used once and then deleted. A hook killed before it could mark its stamp isn't noticed.
- Unity and tool churn is never attributed: `*.meta`, `Library/`, `Temp/`, `Logs/`, `UserSettings/`, `ProjectSettings/`
  and `Packages/packages-lock.json` change under every chat's feet when the editor imports or resolves packages.
- A file another chat wrote with Edit/Write during the same window is left to that chat. When two chats' shell commands
  ran at the same time and both saw a file change, the edit can't be pinned on either: edit_owners.py treats it as
  ambiguous and the commit guard only warns about it.

Limits: background commands finish after their PostToolUse and aren't seen; another process writing a file during a long
command can be misattributed (the guard's message says the edit came from a shell command).

Interrupted turns: Claude Code runs no hook when the user stops a turn with Esc, so the turn's lease and players would
wait for their time limits. It writes a harness `user` entry "[Request interrupted by user...]" to the transcript
instead. On the next UserPromptSubmit, if the session was still "Working" (no Stop since) and that marker is among the
last user entries, the previous turn ended by interruption: turn_end.finish frees what it held, then the new turn starts.
A message sent mid-turn (no marker) frees nothing.
"""

import json
import os
import subprocess
import time
from pathlib import Path

from broker_state import HERE, write_json

STAMPS = HERE / ".sessions" / "shell"
SHELL_TOOLS = {"Bash", "PowerShell"}
MARGIN_SECONDS = 2  # the async PreToolUse hook can start a moment after the command does
STAMP_WAIT_SECONDS = 2  # ...and its stamp can land after a fast command's PostToolUse hook started
STALE_STAMP_SECONDS = 6 * 3600  # stamps of calls that never got a PostToolUse are pruned after this
HOOK_SECONDS = 8  # of the 10 s in install.py's hook settings, counted from the hook's process start
RECORD_SECONDS = 2  # kept back for writing the log after git answered
LEFT_BEHIND_SECONDS = 60  # a marked stamp this old belongs to a hook that was killed
INTERRUPT_MARKER = "[Request interrupted by user"
CHURN_FOLDERS = {"library", "temp", "logs", "usersettings", "projectsettings"}


def _clean(value):
    return "".join(c for c in str(value) if c.isalnum() or c in "-_")


def _stamp_path(session, tool_use_id=None):
    key = _clean(session)[:64] + (f"--{_clean(tool_use_id)[:64]}" if tool_use_id else "")
    return STAMPS / f"{key}.json"


def hook_deadline():
    """When this hook process must be done. Counted from the process's start: Python's own start-up is on the clock."""
    try:
        import psutil

        started = psutil.Process().create_time()
    except Exception:  # noqa: BLE001 - only makes the budget a little generous
        started = time.time()
    return started + HOOK_SECONDS


def _marked_stamps():
    """[(path, unknown row)] of the stamps whose command ended but whose edits aren't in the log (yet)."""
    found = []
    try:
        for path in STAMPS.glob("*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                if row.get("unknown") and row.get("chat"):
                    found.append((path, row))
            except (OSError, ValueError, AttributeError):
                continue
    except OSError:
        pass
    return found


def unfinished():
    """Unknown rows of commands whose hook is still recording, or was killed while it did."""
    return [row for _, row in _marked_stamps()]


def _prune(now):
    from compile_status import append_rows

    for path, row in _marked_stamps():
        if now - row.get("time", now) > LEFT_BEHIND_SECONDS and append_rows([row]):
            path.unlink(missing_ok=True)
    try:
        for stamp in STAMPS.glob("*.json"):
            try:
                if now - stamp.stat().st_mtime > STALE_STAMP_SECONDS:
                    stamp.unlink()
            except OSError:
                continue
    except OSError:
        pass


def before(session, now=None, tool_use_id=None):
    now = time.time() if now is None else now
    write_json(_stamp_path(session, tool_use_id), {"time": now})
    _prune(now)


def _take_stamp(session, tool_use_id, wait):
    """(start time this command's PreToolUse stamped, stamp path); (None, path) if there is none. after() deletes it."""
    path = _stamp_path(session, tool_use_id)
    deadline = time.time() + wait
    while True:
        try:
            started = float(json.loads(path.read_text(encoding="utf-8"))["time"])
            break
        except (OSError, ValueError, KeyError, TypeError):
            if time.time() >= deadline:
                return None, path
            time.sleep(0.1)
    return started, path


def is_tool_churn(relative):
    """Files Unity or package tools rewrite on their own, which no chat's shell command should be blamed for."""
    from broker_state import in_project

    parts = in_project(relative.replace("\\", "/")).casefold().split("/")
    if parts[-1].endswith(".meta"):
        return True
    if "/".join(parts[-2:]) == "packages/packages-lock.json":
        return True
    for part in parts[:-1]:
        if part == "assets":
            return False  # a project's own Assets/Library/... is content
        if part in CHURN_FOLDERS:
            return True
    return False


def changed_since(root, since, timeout=8):
    """Files in root (git status: modified, added, untracked) whose modification time is at or after `since`, minus
    Unity/tool churn (is_tool_churn). Raises when git fails or takes longer than `timeout`."""
    out = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-uall", "-z"], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=timeout, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    files, entries, skip = [], out.split("\0"), False
    for entry in entries:
        if skip:  # the second path of a rename
            skip = False
            continue
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        skip = "R" in status or "C" in status
        if is_tool_churn(path):
            continue
        full = Path(root) / path
        try:
            if full.is_file() and full.stat().st_mtime >= since:
                files.append(full.resolve())
        except OSError:
            continue
    return files


def after(session, source, root, chat, tool_use_id=None, wait=STAMP_WAIT_SECONDS, deadline=None):
    """Record the files this shell command changed as this chat's edits. Returns them. deadline: hook_deadline()."""
    from compile_status import EDITS, append_rows, record_edits
    from edit_owners import same_chat

    ended = time.time()
    deadline = ended + HOOK_SECONDS if deadline is None else deadline
    stamp, stamp_path = _take_stamp(session, tool_use_id, wait)
    if stamp is None:
        return []  # no stamp for this call: don't guess with another command's
    started = stamp - MARGIN_SECONDS
    unknown = {"unknown": True, "time": round(ended, 3), "since": round(started, 3), "session": session,
               "source": source, "worktree": str(root), "chat": chat, "via": "shell"}
    try:
        write_json(stamp_path, unknown)  # from here on, a killed hook leaves its mark
    except OSError:
        pass
    try:
        files = changed_since(root, started, timeout=max(0.1, deadline - RECORD_SECONDS - time.time()))
    except (OSError, subprocess.SubprocessError):
        if not chat or append_rows([unknown], deadline):
            stamp_path.unlink(missing_ok=True)
        return []
    # A file another chat wrote inside this window is theirs, not this command's: with Edit/Write, or with a shell
    # command that started and finished while this one ran (a long test run must not claim a short script's edit).
    # Only commands that merely overlap this one stay unresolved (edit_owners reports those as ambiguous).
    theirs = set()
    try:
        for line in reversed(EDITS.read_text(encoding="utf-8").splitlines()):
            try:
                row = json.loads(line)
                if row.get("unknown"):
                    continue  # names no file, and may have been written late
                if row.get("time", 0) < started - LEFT_BEHIND_SECONDS:
                    break  # rows are in time order, give or take a few seconds
                if (row.get("time", 0) >= started and row.get("chat") and not same_chat(row["chat"], chat)
                        and (row.get("via") != "shell" or (row.get("since") or 0) >= started)):
                    theirs.add(os.path.normcase(str(Path(row["file"]).resolve())))
            except (ValueError, KeyError, TypeError, OSError):
                continue
    except OSError:
        pass
    mine = [file for file in files if os.path.normcase(str(file)) not in theirs]
    if record_edits(session, source, root, mine, chat, via="shell", since=started, deadline=deadline):
        stamp_path.unlink(missing_ok=True)
    return mine


def was_interrupted(transcript_path, tail_bytes=262144):
    """True if one of the last two user-text entries in the transcript is Claude Code's interrupt marker."""
    try:
        with open(transcript_path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - tail_bytes))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        return False
    texts = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("type") != "user":
            continue
        content = (row.get("message") or {}).get("content")
        parts = [content] if isinstance(content, str) else [p.get("text", "") for p in content or []
                                                           if isinstance(p, dict) and p.get("type") == "text"]
        if not parts:
            continue  # a tool result, not a user message
        texts.append(" ".join(parts))
        if len(texts) == 2:
            break
    return any(text.lstrip().startswith(INTERRUPT_MARKER) for text in texts)
