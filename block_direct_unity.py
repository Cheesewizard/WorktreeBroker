"""Claude Code PreToolUse hook: refuse direct Unity MCP calls (mcp__<unity_mcp.direct_server>__*, default unityMCP) in the project.

The project's editor is shared by several chats; only the broker locks it, names who holds it and cuts off hung calls.
A chat that meets a busy lock may otherwise switch to direct Unity MCP and work around every other chat. The Claude
desktop app gives every project a direct `unityMCP` server, so this hook (in the project's .claude/settings.json,
written by `install.py claude`) is what keeps the project's chats on the broker. Codex already has unityMCP
switched off in .codex/config.toml (install_worktree_defaults.py).

Fails closed: if the broker's configuration can't be loaded (project.json or routes.json broken), the server name isn't
known, so every call that reaches this hook (it is registered only for the direct server's tools) is denied with a
message saying what to fix, rather than let the hook crash and the call through.
"""

import json
import sys

try:
    from broker_state import DIRECT_UNITY_MCP, MCP_SERVER, PROJECT_NAME

    CONFIG_ERROR = None
except Exception as error:  # noqa: BLE001 - a broken config must not open the gate
    DIRECT_UNITY_MCP, MCP_SERVER, PROJECT_NAME = None, "unity_broker", "This project"
    CONFIG_ERROR = str(error) or type(error).__name__

REASON = (
    f"{PROJECT_NAME} forbids direct Unity MCP: use the broker's tool of the same name (mcp__{MCP_SERVER}__<tool>), "
    "which shares the editor safely with other chats. If the broker says the editor is busy or a call timed out, wait "
    "and retry once; if it still fails, stop and tell the user exactly what the broker said. Never work around the broker."
)


def _deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}))


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    tool = str(payload.get("tool_name", "")) if isinstance(payload, dict) else ""
    if CONFIG_ERROR is not None:
        _deny("Direct Unity MCP is blocked, and the Worktree Broker's configuration can't be loaded, so this call was "
              f"refused ({tool or 'unknown tool'}): {CONFIG_ERROR} Tell the user to fix the broker's project.json or "
              "routes.json; don't work around the broker.")
        return
    if not tool.startswith(f"mcp__{DIRECT_UNITY_MCP}__"):
        return
    _deny(REASON)


if __name__ == "__main__":
    main()
