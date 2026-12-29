"""Set the broker up on this machine, with this machine's own paths.

Each command writes its configs from the Python running it (`sys.executable`) and this folder's own location, so they
work for whoever runs it and nobody types a path by hand. Nothing existing is overwritten except the broker's own entries, which are replaced in place.

    python install.py config         routes.json and project.json, if missing, worked out from this checkout
                                     (a standalone clone: add --project <the game's main checkout, or
                                     the Unity project's folder in it>)
    python install.py claude         the main checkout's .mcp.json (broker server), .claude/settings.json
                                     (the hook that blocks direct Unity MCP) and the worktree-broker skill in
                                     .claude/skills/ (replaced in place: it is the broker's own file)
    python install.py claude-hooks   prints the user-level Claude Code hooks for the dashboard's chat state;
                                     --write merges them into ~/.claude/settings.json (a .bak copy is kept)
    python install.py codex          each worktree's .codex/config.toml (broker on, direct Unity MCP off; keeps
                                     existing files) and the worktree-broker skill in ~/.codex/skills/
    python install.py all            config, claude and codex, then prints the hooks

Run it with the Python you installed requirements.txt into. The broker always runs from the main checkout's copy of this
folder, so every worktree's chat runs the same broker code.
"""

import argparse
import json
from pathlib import Path
import re
import shutil
import sys

HERE = Path(__file__).resolve().parent
PYTHON = Path(sys.executable).resolve()
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Notification", "Stop", "SessionEnd")


def _pythonw():
    candidate = PYTHON.with_name("pythonw.exe")
    return candidate if candidate.is_file() else PYTHON


def _remember_python():
    """Open Dashboard.cmd starts the dashboard with the pythonw next to the Python that ran the installer."""
    (HERE / ".python-path").write_text(str(_pythonw()), encoding="utf-8")


def _read(path):
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        sys.exit(f"{path} is not valid JSON ({error}); fix it first, nothing was written.")


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {path}")


def _quote(path):
    return f"\"{Path(path).as_posix()}\""


def _find_project(checkout):
    """Where the Unity project is inside a checkout: "" for its top, a folder like client/MyGame, or None when there is
    none. Several projects in one repository: the user has to say which."""
    import subprocess

    if (checkout / "Assets").is_dir():
        return ""
    try:
        listed = subprocess.check_output(["git", "-C", str(checkout), "ls-files", "-z", "--", "*ProjectVersion.txt"],
                                         text=True, encoding="utf-8", timeout=30, stdin=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    found = sorted({name.removesuffix("/ProjectSettings/ProjectVersion.txt") for name in listed.split("\0")
                    if name.endswith("/ProjectSettings/ProjectVersion.txt")})
    found = [name for name in found if (checkout / name / "Assets").is_dir()]
    if len(found) > 1:
        sys.exit(f"{checkout} has several Unity projects: {', '.join(found)}. Rerun with --project <the folder of the one "
                 "to use>; nothing was written.")
    return found[0] if found else None


def _route_for(project):
    """(main route, project_path) for a game given by path: its checkout's top folder, or the Unity project's folder in
    it (a standalone broker can't work it out from where it sits)."""
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "-C", str(project), *args], text=True, timeout=10,
                                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).strip()
    try:
        top = Path(git("rev-parse", "--path-format=absolute", "--show-toplevel")).resolve()
        main = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve().parent
        branch = git("-C", str(main), "symbolic-ref", "-q", "--short", "HEAD")
    except (OSError, subprocess.SubprocessError):
        sys.exit(f"{project} is not a git checkout on a branch; nothing was written.")
    if project != top and (project / "Assets").is_dir():
        folder = project.relative_to(top).as_posix()
        if not (main / folder / "Assets").is_dir():
            folder = None
    else:
        folder = _find_project(main)
    if folder is None:
        sys.exit(f"{main} has no Unity project (a folder with Assets in it); nothing was written.")
    return {"name": "main", "kind": "editor", "worktree": main.as_posix(), "development_branch": branch}, folder


def config(project=None):
    routes, folder = HERE / "routes.json", ""
    if routes.exists():
        print(f"Kept {routes}")
        main = None
    else:
        if project:
            main, folder = _route_for(Path(project).resolve())
        else:
            import broker_state

            main = {key: value for key, value in broker_state.default_routes()[0].items() if key != "default"}
            folder = _find_project(Path(main["worktree"])) or ""
        _write(routes, [main])
        print(f"  main checkout {main['worktree']}, development branch {main['development_branch']}")
    project_file = HERE / "project.json"
    if project_file.exists():
        print(f"Kept {project_file}")
        if folder and _read(project_file).get("project_path") != folder:
            print(f"  the Unity project is in {folder}: add \"project_path\": {json.dumps(folder)} to it")
    else:
        if main is None:
            import broker_state

            name = broker_state.REPOSITORY.name
            folder = _find_project(broker_state.REPOSITORY) or ""
        else:
            name = Path(main["worktree"]).name
        _write(project_file, {"name": name, **({"project_path": folder} if folder else {}), "mcp_server": "unity_broker",
                              "unity_mcp": {"server": "mcpforunityserver==10.3.0", "direct_server": "unityMCP"}})
        if "broker_state" in sys.modules:  # it read the settings before they were written; `all` goes on with them
            import importlib

            importlib.reload(sys.modules["broker_state"])
        print("  add verify checks, a player and editor hooks later; see project.example.json")


def _state():
    import broker_state

    main = broker_state.main_route()
    return Path(main["worktree"]).resolve(), broker_state.MCP_SERVER, broker_state.DIRECT_UNITY_MCP


def claude():
    repository, server, direct = _state()
    mcp_path = repository / ".mcp.json"
    mcp = _read(mcp_path)
    mcp.setdefault("mcpServers", {})[server] = {"command": str(PYTHON), "args": [str(HERE / "broker.py")]}
    _write(mcp_path, mcp)
    settings_path = repository / ".claude" / "settings.json"
    settings = _read(settings_path)
    hook = {"type": "command", "command": f"{_quote(PYTHON)} {_quote(HERE / 'block_direct_unity.py')}", "timeout": 10}
    pre = settings.setdefault("hooks", {}).setdefault("PreToolUse", [])
    pre[:] = [entry for entry in pre
              if not any("block_direct_unity.py" in item.get("command", "") for item in entry.get("hooks", []))]
    pre.append({"matcher": f"mcp__{direct}__.*", "hooks": [hook]})
    _write(settings_path, settings)
    install_skill(repository)


def install_skill(base, folder=".claude/skills"):
    """Copy skills/worktree-broker to <base>/<folder>/worktree-broker: a project's .claude/skills for Claude Code
    (`claude`), the user's ~/.codex/skills for Codex (`codex`; Codex reads skills there, in the same SKILL.md format).
    The copy is the broker's own file and is replaced in place."""
    import shutil

    source = Path(__file__).resolve().parent / "skills" / "worktree-broker"  # the code's own copy, not HERE
    target = Path(base) / folder / "worktree-broker"
    target.mkdir(parents=True, exist_ok=True)
    for file in source.iterdir():
        if file.is_file():
            shutil.copyfile(file, target / file.name)
    print(f"Wrote {target}")


def _session_hooks():
    command = f"{_quote(PYTHON)} {_quote(HERE / 'session_hook.py')} --source claude"
    hook = {"type": "command", "command": command, "timeout": 10, "async": True}
    hooks = {event: [{"hooks": [dict(hook)]}] for event in HOOK_EVENTS}
    # Who last edited which file, so a compile error can name the chat (compile_status.py).
    hooks["PostToolUse"] = [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [dict(hook)]},
                            # shell commands' edits, for the commit guard (shell_edits.py)
                            {"matcher": "Bash|PowerShell", "hooks": [dict(hook)]}]
    hooks["PreToolUse"] = [{"matcher": "Bash|PowerShell", "hooks": [dict(hook)]}]
    return hooks


def claude_hooks(write):
    hooks = _session_hooks()
    if not write:
        print(json.dumps({"hooks": hooks}, indent=2))
        print("\nMerge this into ~/.claude/settings.json, or rerun with --write to do it (a .bak copy is kept).")
        return
    path = Path.home() / ".claude" / "settings.json"
    settings = _read(path)
    if path.is_file():
        shutil.copyfile(path, path.with_name("settings.json.bak"))
    existing = settings.setdefault("hooks", {})
    for event, entries in hooks.items():
        kept = []
        for entry in existing.get(event, []):
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                kept.append(entry)
                continue
            items = [item for item in entry["hooks"] if not _is_replaced_hook(item)]
            if items:  # the user's own hooks in the same entry stay
                kept.append(dict(entry, hooks=items))
            elif not entry["hooks"]:
                kept.append(entry)
        existing[event] = kept + entries
    _write(path, settings)


SESSION_HOOK_PATH = re.compile(r"\"([^\"]*session_hook\.py)\"|'([^']*session_hook\.py)'|(\S*session_hook\.py)")


def _is_replaced_hook(item):
    """A hook item this install replaces: one that runs this folder's session_hook.py, or a session_hook.py that no
    longer exists (a moved or deleted broker copy). Another broker copy that still exists, and every other hook, stay."""
    command = item.get("command", "") if isinstance(item, dict) else ""
    for match in SESSION_HOOK_PATH.finditer(command if isinstance(command, str) else ""):
        script = Path(next(group for group in match.groups() if group))
        try:
            if not script.is_absolute() or not script.is_file() or script.resolve() == (HERE / "session_hook.py").resolve():
                return True
        except OSError:
            return True
    return False


def codex():
    import broker_state

    for row in broker_state.worktrees():
        root = Path(row["path"])
        if not (broker_state.unity_root(root) / "Assets").is_dir():
            continue
        target = root / ".codex" / "config.toml"
        if target.exists():
            print(f"Kept {target}")
            continue
        target.parent.mkdir(exist_ok=True)
        arguments = json.dumps([str(HERE / "broker.py"), "--worktree", str(root)])
        target.write_text(
            f"[mcp_servers.{broker_state.DIRECT_UNITY_MCP}]\nenabled = false\n\n"
            f"[mcp_servers.{broker_state.MCP_SERVER}]\n"
            f"command = {json.dumps(str(PYTHON))}\nargs = {arguments}\nstartup_timeout_sec = 60\n",
            encoding="utf-8")
        print(f"Wrote {target}")
    install_skill(Path.home() / ".codex", "skills")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("config", "claude", "claude-hooks", "codex", "all"))
    parser.add_argument("--write", action="store_true", help="claude-hooks: merge into ~/.claude/settings.json")
    parser.add_argument("--project", help="config: the game's main checkout, or the Unity project's folder in it (needed when this broker is its own clone)")
    args = parser.parse_args()
    _remember_python()
    if args.command in ("config", "all"):
        config(args.project)
    if args.command in ("claude", "all"):
        claude()
    if args.command in ("codex", "all"):
        codex()
    if args.command in ("claude-hooks", "all"):
        claude_hooks(args.write and args.command == "claude-hooks")
    if args.command in ("claude", "codex", "all"):
        print("Reopen running chats so they load the broker.")


if __name__ == "__main__":
    main()
