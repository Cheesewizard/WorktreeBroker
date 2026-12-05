"""Free what a chat holds the moment its turn ends.

A chat's Stop, Interrupt and SessionEnd hooks (session_hook.py) call `finish()`. The hook and the chat's broker both run
under the chat's own client process, so the broker is found through it: for the hook and for each broker, the chat
process is the NEAREST ancestor named like an AI client (CLIENT_EXES). Nearest matters: the Claude desktop app is also
called claude.exe and is a parent of every chat, so a looser match (any shared ancestor, or the nearest two) would tie
every chat together. With no client process found, nothing is released (the idle limits still apply).

For each of that chat's brokers:

- its editor lease ends now, and if that lease was still live (not expired or lapsed as idle) and the editor is in Play
  mode, Play mode stops (best effort), so the next chat gets the editor straight away instead of after the idle limit;
- a turn-end mark `.runs/turns/<broker pid>.json` is written; each of its players' watchdogs (players.py) sees the mark
  newer than the player's last use and stops the player within a few seconds, unless the player was started with
  `keep: true`. A new turn that uses the player before the watchdog acts keeps it.

The timeouts a chat sets (`editor_lease` minutes, `player_start`/`preview_start` idle_minutes) stay as the safety net for
a chat that breaks without its hooks running.
"""

import json
import time

from broker_state import HERE, write_json

TURNS = HERE / ".runs" / "turns"
CLIENT_EXES = {"claude.exe", "codex.exe", "node.exe"}


def chat_process(chain, names):
    """The nearest pid in an ancestor chain (nearest first) whose process name is a known AI client, or None."""
    return next((pid for pid in chain if (names.get(pid) or "").lower() in CLIENT_EXES), None)


def brokers_for(hook_ancestors, servers, names=None):
    """The live broker records that belong to the chat whose hook has these ancestors. names: {pid: process name}."""
    if names is None:
        import procs

        names = {pid: row["name"] for pid, row in procs.processes().items()}
    mine = chat_process(hook_ancestors, names)
    if mine is None:
        return []
    return [server for server in servers if chat_process(server.get("ancestors", []), names) == mine]


def turn_ended_at(broker_pid):
    try:
        return json.loads((TURNS / f"{broker_pid}.json").read_text(encoding="utf-8")).get("ended_at", 0)
    except (OSError, ValueError, AttributeError):
        return 0


def finish(hook_ancestors, now=None, stop_play_mode=True):
    """Release everything the chat's brokers hold. Returns what was done, for logs and tests."""
    import lease
    import presence

    now = time.time() if now is None else now
    done = []
    for server in brokers_for(hook_ancestors, presence.live()):
        pid = server["pid"]
        write_json(TURNS / f"{pid}.json", {"ended_at": now})
        released = live = False
        try:
            released, live = lease.release_at_turn_end(pid)
        except Exception:  # noqa: BLE001 - a busy lock file: the idle limit still ends the lease
            pass
        # Only a lease that was still live means Play mode is this chat's: once it expired or lapsed as idle, another
        # chat may be using the editor (even in Play mode) without a lease of its own.
        if live and stop_play_mode:
            _stop_play_mode_if_playing()
        done.append({"broker": pid, "lease_released": released})
    return done


def _stop_play_mode_if_playing():
    try:
        from live_reload_tool import Pipeline, main_worktree

        pipeline = Pipeline(main_worktree())
        status = pipeline.request("/api/exec", {"command": "editor status", "parameters": {}}, timeout=3)
        result = status.get("result") if isinstance(status, dict) else None
        if isinstance(result, dict) and result.get("playMode") in {"playing", "paused"}:
            pipeline.request("/api/exec", {"command": "editor.playmode stop", "parameters": {}}, timeout=5)
    except Exception:  # noqa: BLE001 - editor closed or reloading: nothing to stop
        pass
