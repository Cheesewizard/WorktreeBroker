"""Record AI session lifecycle metadata (Codex and Claude Code) without retaining prompts or transcripts.

Codex worktrees pass --worktree. Claude Code runs this from user-level hooks for every project, so without
--worktree the session's cwd is resolved to a worktree of the project and anything else is ignored. A hook must never
block or fail a session: every error is swallowed and the exit code is always 0.
"""

import argparse
import json
from pathlib import Path
import sys


def _interrupted(payload, root):
    """The session was still Working (no Stop since its last prompt) and the transcript shows an interrupt marker."""
    from hashlib import sha256

    from broker_state import HERE, read_json
    from shell_edits import was_interrupted

    session = payload.get("session_id")
    try:
        state = read_json(HERE / ".sessions" / f"{sha256(session.encode()).hexdigest()}.json").get("state")
    except (OSError, ValueError, AttributeError):
        return False
    return state == "Working" and was_interrupted(payload.get("transcript_path"))


def main():
    try:
        parser = argparse.ArgumentParser()
        parser.add_argument("--worktree", type=Path)
        parser.add_argument("--source", default="codex", choices=("codex", "claude"))
        args = parser.parse_args()
        payload = json.load(sys.stdin)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from broker_state import project_root_for, record_session

        root = args.worktree.resolve() if args.worktree else project_root_for(payload.get("cwd"))
        if root is None:
            return
        event = payload.get("hook_event_name")
        if event == "PreToolUse" and payload.get("tool_name") in {"Bash", "PowerShell"}:
            from shell_edits import before

            # shell_edits.py: what this command changes is recorded after it. Keyed per tool call, so parallel
            # shell calls keep their own start times.
            before(payload.get("session_id"), tool_use_id=payload.get("tool_use_id"))
            return
        if event == "PostToolUse" and payload.get("tool_name") in {"Bash", "PowerShell"}:
            from edit_owners import chat_identity
            from shell_edits import after, hook_deadline

            after(payload.get("session_id"), args.source, root, chat_identity(), tool_use_id=payload.get("tool_use_id"),
                  deadline=hook_deadline())
            return
        if event == "UserPromptSubmit" and _interrupted(payload, root):
            # Esc ends a turn with no hook; free what it held before the new turn starts (shell_edits.py).
            import presence
            import turn_end

            turn_end.finish(presence.ancestors())
        if payload.get("hook_event_name") == "PostToolUse":
            # Who edited which file: a compile error names the chat that made it (compile_status.py), and a commit
            # refuses another chat's uncommitted edits (edit_owners.py). Every file type counts for the second.
            file_path = (payload.get("tool_input") or {}).get("file_path") or (payload.get("tool_input") or {}).get("notebook_path")
            if file_path:
                from compile_status import record_edit
                from edit_owners import chat_identity
                from shell_edits import hook_deadline

                record_edit(payload.get("session_id"), args.source, root, Path(file_path).resolve(), chat_identity(),
                            deadline=hook_deadline())
            return
        recorded = record_session(payload, root, args.source)
        if payload.get("hook_event_name") in {"Stop", "Interrupt", "SessionEnd"}:
            # The chat is done for now: free its editor lease and let its players' watchdogs stop them (turn_end.py).
            import presence
            import turn_end

            turn_end.finish(presence.ancestors())
            if recorded and event == "SessionEnd":
                import builds

                builds.session_ended(args.source, payload["session_id"])
    except Exception:  # noqa: BLE001 - never break the session that ran the hook
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
