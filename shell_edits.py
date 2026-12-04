"""Edits made by shell commands, for the commit guard (edit_owners.py), and interrupted turns, for turn_end.py.

Shell edits: Edit/Write tool calls name their file, but a Bash/PowerShell command (sed, a Python heredoc, a generator)
doesn't. So the session hook stamps the time before each shell command (PreToolUse) and, after it (PostToolUse), records
every changed file (`git status --porcelain`, ~0.3 s, in the async hook so the chat never waits) modified since that
stamp, as an edit by this chat with `"via": "shell"`. A file another chat wrote with Edit/Write during the same window
is left to that chat. Limits: background commands finish after their PostToolUse and aren't seen; another process
writing a file during a long command can be misattributed (the guard's message says the edit came from a shell command).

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
INTERRUPT_MARKER = "[Request interrupted by user"


def _stamp_path(session):
    return STAMPS / f"{''.join(c for c in str(session) if c.isalnum() or c == '-')[:64]}.json"


def before(session, now=None):
    write_json(_stamp_path(session), {"time": time.time() if now is None else now})


def changed_since(root, since):
    """Files in root (git status: modified, added, untracked) whose modification time is at or after `since`."""
    out = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-uall", "-z"], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=8,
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
        full = Path(root) / path
        try:
            if full.is_file() and full.stat().st_mtime >= since:
                files.append(full.resolve())
        except OSError:
            continue
    return files


def after(session, source, root, chat, now=None):
    """Record the files this shell command changed as this chat's edits. Returns them."""
    from compile_status import EDITS, record_edit

    try:
        started = json.loads(_stamp_path(session).read_text(encoding="utf-8"))["time"] - MARGIN_SECONDS
    except (OSError, ValueError, KeyError):
        return []
    files = changed_since(root, started)
    # A file another chat wrote with Edit/Write inside this window is theirs, not this command's.
    theirs = set()
    try:
        for line in EDITS.read_text(encoding="utf-8").splitlines()[-500:]:
            row = json.loads(line)
            if row.get("time", 0) >= started and row.get("chat") and row["chat"] != chat and row.get("via") != "shell":
                theirs.add(os.path.normcase(str(Path(row["file"]).resolve())))
    except (OSError, ValueError):
        pass
    mine = [file for file in files if os.path.normcase(str(file)) not in theirs]
    for file in mine:
        record_edit(session, source, root, file, chat, via="shell")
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
