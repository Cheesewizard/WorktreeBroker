"""Who used the shared editor, and when.

Every broker tool call is appended to `.runs/activity.jsonl` (time, route, worktree, tool, seconds, ok). A call that takes
the main Unity editor (broker.editor_turn, the one way in) also refreshes `<project>/Library/WorktreeBroker/editor-last-activity`, a one-line timestamp that the editor guard
(an optional project editor script) and the dashboard read to tell "in use" from "left running". No prompts,
arguments or results are recorded.
"""

import asyncio
import contextlib
import functools
import json
import time

from broker_state import EDITOR_FILES, HERE
import code_version
import editor_holder
import presence

RUNS = HERE / ".runs"
LOG = RUNS / "activity.jsonl"
LAST_EDITOR = EDITOR_FILES / "editor-last-activity"
# Tools that never take the Unity editor, for the dashboard's activity page only. What counts as editor use is marked
# where the editor is taken (mark_editor_use), so a tool missing here can't keep an idle Play mode alive. test_activity.py
# checks that every tool the broker offers is either here or takes the editor.
NON_EDITOR = {"broker_status", "worktree_capabilities", "sync_publish", "sync_list", "sync_preview",
              "bot_start", "bot_status", "preview_patch", "editor_release", "editor_compile_status",
              "verify", "verify_status", "commit_paths",
              "integrate", "integrate_status", "integrate_list", "worktree_freshness", "worktree_update",
              "build_player", "build_status", "build_list", "build_withdraw",
              "preview_start", "player_start", "player_command", "player_capture", "player_list", "player_log",
              "player_stop"}
MARK_SECONDS = 60  # how often a long editor call renews its mark
MAX_LOG_BYTES = 2 * 1024 * 1024


def record(route_name, worktree, tool, seconds, ok, error=None):
    try:
        RUNS.mkdir(parents=True, exist_ok=True)
        now = time.time()
        me = presence.current() or {}
        line = json.dumps({"time": round(now, 3), "route": route_name, "worktree": str(worktree), "tool": tool,
                           "seconds": round(seconds, 3), "ok": ok, "client": me.get("client"), "pid": me.get("pid"),
                           **({"error": error} if error else {})})
        if LOG.exists() and LOG.stat().st_size > MAX_LOG_BYTES:
            LOG.replace(LOG.with_suffix(".old.jsonl"))
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass  # logging must never break a tool call


def mark_editor_use(route_name, tool):
    """The editor is in use now (see editor_in_use)."""
    try:
        LAST_EDITOR.parent.mkdir(parents=True, exist_ok=True)
        LAST_EDITOR.write_text(f"{time.time():.3f} {route_name} {tool}\n", encoding="utf-8")
    except OSError:
        pass


@contextlib.asynccontextmanager
async def editor_in_use(route_name, tool):
    """Marks the editor as used when a call takes it, every MARK_SECONDS while the call runs, and when it ends."""
    async def renew():
        while True:
            await asyncio.sleep(MARK_SECONDS)
            mark_editor_use(route_name, tool)

    mark_editor_use(route_name, tool)
    renewing = asyncio.create_task(renew())
    try:
        yield
    finally:
        renewing.cancel()
        mark_editor_use(route_name, tool)


def last_editor_use():
    """(epoch seconds, "route tool") of the last editor call, or (0, "") if none recorded."""
    try:
        stamp, _, rest = LAST_EDITOR.read_text(encoding="utf-8").strip().partition(" ")
        return float(stamp), rest
    except (OSError, ValueError):
        return 0.0, ""


def compact(result):
    """Plain dict/list results as one compact JSON text item. Left to the MCP library, a dict goes out pretty-printed
    (indent=2) and again as structured content, which some clients show to the model as well: both cost the chat tokens
    for nothing. Content items (text, images) and CallToolResults from Unity MCP pass through unchanged."""
    if isinstance(result, dict) or (isinstance(result, list) and not any(hasattr(item, "type") for item in result)):
        from mcp import types

        return [types.TextContent(type="text", text=json.dumps(result, separators=(",", ":"), ensure_ascii=False,
                                                                 default=str))]
    return result


def logged(route_name, worktree, on_timeout=None):
    """Decorator for an MCP call handler: records every call, even failing ones, and cuts off any call that runs past
    its limit (editor_holder.limit_for). on_timeout (async) runs after a cut-off, e.g. to restart Unity MCP."""
    def wrap(handler):
        @functools.wraps(handler)
        async def call(name, arguments):
            started = time.perf_counter()
            presence.call_started(name)
            ok, error = False, None
            limit = editor_holder.limit_for(name)
            try:
                try:
                    async with asyncio.timeout(limit):
                        result = await handler(name, arguments)
                except TimeoutError as error:
                    if on_timeout is not None:
                        await on_timeout()
                    raise RuntimeError(
                        f"{name} did not finish within {limit} s, so the broker stopped waiting and freed the editor "
                        "(Unity may have been reloading). The broker restarted its Unity connection: check the editor "
                        "state (worktree_editor_resource) and retry once. Do not switch to Unity MCP directly; if it "
                        "fails again, stop and tell the user.") from error
                ok = True
                return code_version.with_note(compact(result))
            except Exception as failure:
                # The message only (e.g. "Main editor is leased by ..."), never arguments or results.
                error = (str(failure) or type(failure).__name__)[:200]
                raise
            finally:
                presence.call_finished()
                record(route_name, worktree, name, time.perf_counter() - started, ok, error)
        return call
    return wrap
