"""Is this broker still running the installed code?

A broker loads its code once, when its chat starts, and a chat can stay open for days. After an update it keeps the old
behaviour with nothing to show for it. So the broker remembers the contents of its files at start (`remember`), and once
one that it loaded has changed, it adds a line to a tool result (`with_note`: the first one after the change, then at most
every NOTE_SECONDS) and says so in `broker_status`. It never restarts itself: the chat may be in the middle of a job.

Contents are compared, not times, so switching branches back and forth is no change. Files the broker doesn't load (the
dashboard, tests, hooks) don't count. Other brokers are judged from outside by time (`older_brokers`).
"""

import hashlib
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "project.json"  # read once at start, like the code
CHECK_SECONDS = 5
NOTE_SECONDS = 1800

_at_start = {}  # path: digest
_seen = {}  # path: ((mtime, size), digest) of the last look
_checked_at = _noted_at = float("-inf")
_changed = []


def _digest(path):
    """A file's digest, read again only when its time or size changed. None: it is gone."""
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if path not in _seen or _seen[path][0] != stamp:
            _seen[path] = (stamp, hashlib.sha256(path.read_bytes()).hexdigest())
        return _seen[path][1]
    except OSError:
        return None


def _loaded():
    """The broker's own files this process runs on: modules can also be loaded later, by a first call that needs them."""
    files = {Path(file).absolute() for module in list(sys.modules.values()) if (file := getattr(module, "__file__", None))}
    return {path for path in files if path.parent == HERE} | {SETTINGS}


def remember():
    """Called once, when the broker starts."""
    global _checked_at, _noted_at, _changed
    _at_start.clear()
    _at_start.update({path: _digest(path) for path in (*HERE.glob("*.py"), SETTINGS)})
    _checked_at = _noted_at = float("-inf")
    _changed = []


def changed(now=None):
    """Names of the loaded files that differ from the ones at start."""
    global _checked_at, _changed
    now = time.monotonic() if now is None else now
    if _at_start and now - _checked_at >= CHECK_SECONDS:
        _checked_at = now
        _changed = sorted(path.name for path in _loaded() if path in _at_start and _digest(path) != _at_start[path])
    return _changed


def note(now=None):
    global _noted_at
    now = time.monotonic() if now is None else now
    names = changed(now)
    if not names:
        _noted_at = float("-inf")
        return None
    if now - _noted_at < NOTE_SECONDS:
        return None
    _noted_at = now
    listed = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    return (f"NOTE from the broker: this chat's broker is older than the installed one (changed since it started: {listed}). "
            "Calls still work, the old way. Finish what you are doing, and mention to the user that this chat needs its "
            "broker reconnected (Claude Code: /mcp) or the chat restarted to get the update. Don't restart it yourself.")


def with_note(result):
    """`result` (MCP content, or a CallToolResult) with the note as a last text item, when it is due."""
    from mcp import types

    try:
        if not isinstance(result, (list, types.CallToolResult)):
            return result
        text = note()
        if text is None:
            return result
        item = types.TextContent(type="text", text=text)
        if isinstance(result, list):
            return [*result, item]
        return result.model_copy(update={"content": [*result.content, item]})
    except Exception:  # noqa: BLE001 - a note must never break the call it rides on
        return result


def older_brokers(records):
    """The records (presence.live) of brokers that started before the newest change to a file this broker loads."""
    times = []
    for path in _loaded():
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    newest = max(times, default=0)
    return [record for record in records if record.get("started", newest) < newest]
