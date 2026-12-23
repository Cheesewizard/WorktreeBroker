"""Which chat edited which file, so a commit never sweeps in another chat's unfinished work.

Why: chats share one checkout, and `commit.py` commits whole files, so one chat committing a shared docs file could take
another chat's fresh entry with it. The session hook records every Edit/Write (any file type) in
`.sessions/edits.jsonl` with the editing chat's identity: its client process (turn_end.chat_process: the nearest
claude.exe/codex.exe/node.exe ancestor) and that process's start time, so a reused pid is never mistaken for it.

`foreign_edits(root, paths, me)` lists edits to the named files made by other chats after the commit that last cleared
them. `commit.py` refuses those files unless the committer passes `include_others` or commits its own hunks with `patch`.

What clears an edit: the file's newest commit, except a `--patch` commit, which took only the committing chat's hunks.
commit.py records each patch commit (hash, files, chat) in `.sessions/patch-commits.jsonl`; such a commit clears only
the committing chat's own edits to those files, so another chat's leftover lines stay protected until a whole-file
commit (or its own patch commit) takes them.

Shell commands' edits are recorded too (shell_edits.py, `"via": "shell"`). When two chats' shell commands ran at the
same time and both touched a file, nobody knows whose change it is: such an edit is reported as ambiguous and only
warned about, never refused. A command whose edits could not be recorded in time leaves an `"unknown"` row with its time
window instead: `unknown_edits` names the committed files it may have changed, also only as a warning. Limits: a background command's edits, Codex chats' edits (Codex gets no tool hooks) and
other programs' edits aren't recorded; a commit run from a plain terminal (no chat above it) is never refused.
"""

import json
import os
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PATCH_COMMITS = HERE / ".sessions" / "patch-commits.jsonl"
UNKNOWN_SECONDS = 24 * 3600  # how long a command whose edits are unknown is warned about
LOG_DEPTH = 200  # commits per file searched for the one that cleared an edit
FILE_LOGS = 25  # more files than this: one `git log` over the whole time span instead of one per file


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


def _git_lines(root, *args):
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", stdin=subprocess.DEVNULL, timeout=20,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    return result.stdout.splitlines() if result.returncode == 0 else []


def tracked_spellings(root):
    """{casefolded path: path as git tracks it} for the index and HEAD. Windows paths are case-insensitive, git's aren't,
    so a path typed or logged in another case must be mapped back before git is asked about it."""
    names = {}
    for args in (("ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD"), ("ls-files", "-z")):
        for line in _git_lines(root, "-c", "core.quotepath=off", *args):
            for name in line.split("\0"):
                if name:
                    names.setdefault(name.casefold(), name)
    return names


def record_patch_commit(commit, files, chat):
    """commit.py: a --patch commit took only `chat`'s hunks of `files` (repository-relative). Never raises."""
    try:
        PATCH_COMMITS.parent.mkdir(parents=True, exist_ok=True)
        with PATCH_COMMITS.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"time": round(time.time(), 3), "commit": commit, "files": list(files),
                                     "chat": chat}) + "\n")
    except OSError:
        pass


def patch_commits():
    """{commit hash: {"files": set of casefolded relative paths, "chat": identity or None}}."""
    found = {}
    try:
        lines = PATCH_COMMITS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return found
    for line in lines:
        try:
            row = json.loads(line)
            found[row["commit"]] = {"files": {str(f).casefold() for f in row.get("files") or []}, "chat": row.get("chat")}
        except (ValueError, KeyError, TypeError):
            continue
    return found


def _commit_history(root, relative):
    """[(hash, commit time)] newest first for the commits that touched `relative`."""
    history = []
    for line in _git_lines(root, "log", f"-{LOG_DEPTH}", "--format=%H %ct", "--", relative):
        commit, _, stamp = line.partition(" ")
        try:
            history.append((commit, float(stamp)))
        except ValueError:
            continue
    return history


def _commits_since(root, since, head="HEAD"):
    """[(hash, commit time, [paths])] newest first for the commits up to `head` made at or after `since`."""
    commits = []
    for line in _git_lines(root, "-c", "core.quotepath=off", "log", "--cc", f"--since=@{int(since)}",
                           "--format=%x01%H %ct", "--name-only", head):
        if line.startswith("\x01"):
            commit, _, stamp = line[1:].partition(" ")
            commits.append((commit, float(stamp or 0), []))
        elif line and commits:
            commits[-1][2].append(line)
    return commits


def _commit_histories(root, oldest_edits):
    """{relative: [(hash, commit time)] newest first} for {relative: time of its oldest edit in question}. Commits
    older than that edit can't have cleared it, so with many files one log over the time span answers for all."""
    if len(oldest_edits) <= FILE_LOGS:
        return {relative: _commit_history(root, relative) for relative in oldest_edits}
    histories = {relative.casefold(): [] for relative in oldest_edits}
    for commit, stamp, files in _commits_since(root, min(oldest_edits.values())):
        for file in files:
            if file.casefold() in histories:
                histories[file.casefold()].append((commit, stamp))
    return {relative: histories[relative.casefold()] for relative in oldest_edits}


def _covers(targets):
    """A test whether a path (os.path.normcase) is one of `targets` or inside one. Each folder is looked at once, so
    many named paths against many logged edits stay cheap."""
    folders = {}

    def inside(path):
        if path in targets:
            return True
        parent = os.path.dirname(path)
        if parent == path:
            return False
        if parent not in folders:
            folders[parent] = inside(parent)
        return folders[parent]

    return inside


def _cleared_at(history, relative, chat, patches):
    """Time of the newest commit that cleared `chat`'s edits to `relative`: any whole-file commit, or a patch commit
    made by that same chat. 0 when there is none."""
    key = relative.casefold()
    for commit, stamp in history:
        patch = patches.get(commit)
        if patch is None or key not in patch["files"] or same_chat(patch["chat"], chat):
            return stamp
    return 0.0


def _last_commit_time(root, relative):
    history = _commit_history(root, relative)
    return history[0][1] if history else 0.0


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


def _overlaps(a, b):
    """Two shell-edit rows whose command windows ([since, time]) overlap."""
    try:
        return a["since"] <= b["time"] and b["since"] <= a["time"]
    except (KeyError, TypeError):
        return False


def foreign_edits(root, paths, me, edits=None, commit_time=None, patches=None):
    """[{file, session, source, time, chat, via, ambiguous}] for the newest edit by each other chat to each named path
    (files or folders) since the commit that cleared it. Empty when `me` is None (a terminal commit). `ambiguous`: every
    such edit came from a shell command that ran while one of mine changed the same file, so it may be mine; the caller
    warns about those instead of refusing. commit_time(relative) overrides the git lookup (tests)."""
    if not me:
        return []
    root = Path(root).resolve()
    covered = _covers({os.path.normcase((root / p).resolve()) for p in paths})
    patches = patch_commits() if patches is None else patches
    spellings, real_folders, real_files = None, {}, {}
    rows = list(edits if edits is not None else _edits())
    parsed = []
    for row in rows:
        chat = row.get("chat")
        if not chat:
            continue  # older records have no chat: unknown, not foreign
        try:
            # Resolving asks the disk (~0.7 ms), so it's done once per folder, and per file only for the few that match.
            named = row["file"]
            folder, name = os.path.split(named)
            if folder not in real_folders:
                real_folders[folder] = os.path.normcase(os.path.realpath(folder))
            if not covered(os.path.join(real_folders[folder], os.path.normcase(name))):
                continue
            if named not in real_files:
                real_files[named] = Path(named).resolve()
            file = real_files[named]
        except (KeyError, OSError, TypeError, ValueError):
            continue
        if not file.is_relative_to(root):
            continue
        relative = file.relative_to(root).as_posix()
        if not file.exists():
            # A deleted file keeps the casing of the edit log, which may not be git's: ask git in its own spelling.
            if spellings is None:
                spellings = tracked_spellings(root)
            relative = spellings.get(relative.casefold(), relative)
        parsed.append((row, chat, relative))
    mine, oldest = {}, {}  # my shell edits per file; each file's oldest foreign edit
    for row, chat, relative in parsed:
        if not same_chat(chat, me):
            oldest[relative] = min(oldest.get(relative, float("inf")), row.get("time", 0))
        elif row.get("via") == "shell":
            mine.setdefault(relative.casefold(), []).append(row)
    histories = _commit_histories(root, oldest) if commit_time is None else {}
    found = {}
    for row, chat, relative in parsed:
        if same_chat(chat, me):
            continue
        if commit_time is not None:
            since = commit_time(relative)
        else:
            since = _cleared_at(histories[relative], relative, chat, patches)
        if row.get("time", 0) <= since:
            continue
        ambiguous = row.get("via") == "shell" and any(
            _overlaps(row, other) for other in mine.get(relative.casefold(), ()))
        key = (relative.casefold(), chat["pid"])
        previous = found.get(key)
        entry = {"file": relative, "session": row.get("session"), "source": row.get("source"), "time": row.get("time"),
                 "chat": chat, "via": row.get("via"),
                 "ambiguous": ambiguous and (previous is None or previous["ambiguous"])}
        if previous is not None and (previous.get("time") or 0) > (row.get("time") or 0):
            entry = dict(previous, ambiguous=entry["ambiguous"])
        found[key] = entry
    return sorted(found.values(), key=lambda item: (item["file"], item["time"] or 0))


def unknown_edits(root, files, me, head, rows=None):
    """Warnings, one per command of another chat whose edits could not be recorded (shell_edits.py) and that may have
    changed some of `files` (repository-relative, about to be committed on top of `head`): the file is gone or was
    modified after the command started, and no whole-file commit up to `head` took it since the command ended."""
    if not me or not files:
        return []
    if rows is None:
        import shell_edits

        rows = [*_edits(), *shell_edits.unfinished()]
    root = Path(root).resolve()
    now = time.time()
    windows = {}
    for row in rows:
        try:
            if (row.get("unknown") and not same_chat(row["chat"], me) and now - row["time"] < UNKNOWN_SECONDS
                    and Path(row["worktree"]).resolve() == root):
                windows[(row["chat"]["pid"], row["since"], row["time"])] = row
        except (KeyError, TypeError, OSError):
            continue
    if not windows:
        return []
    modified = {}
    for file in files:
        try:
            modified[file] = (root / file).stat().st_mtime
        except OSError:
            modified[file] = now  # deleted: nothing says when
    patches, committed = patch_commits(), {}
    for commit, stamp, names in _commits_since(root, min(row["time"] for row in windows.values()), head):
        for name in names:
            if name.casefold() not in patches.get(commit, {}).get("files", ()):
                committed[name.casefold()] = max(committed.get(name.casefold(), 0.0), stamp)
    warnings = []
    for row in sorted(windows.values(), key=lambda item: item["time"]):
        maybe = [file for file in files
                 if modified[file] >= row["since"] and committed.get(file.casefold(), 0.0) <= row["time"]]
        if maybe:
            start, end = (time.strftime("%H:%M:%S", time.localtime(row[key])) for key in ("since", "time"))
            who = {"claude": "Claude Code", "codex": "Codex"}.get(row.get("source"), "another chat")
            warnings.append(f"{who} chat {str(row.get('session') or '?')[:8]} (pid {row['chat']['pid']}) ran a shell command "
                            f"from {start} to {end} whose edits could not be recorded. It may have changed: "
                            + ", ".join(maybe[:10]) + (f" and {len(maybe) - 10} more" if len(maybe) > 10 else ""))
    return warnings


def describe(conflicts):
    lines = []
    for item in conflicts:
        when = time.strftime("%H:%M", time.localtime(item["time"]))
        who = {"claude": "Claude Code", "codex": "Codex"}.get(item.get("source"), "another chat")
        lines.append(f"{item['file']}: {who} chat {str(item.get('session') or '?')[:8]} (pid {item['chat']['pid']}) "
                     f"edited it at {when}{' with a shell command' if item.get('via') == 'shell' else ''}, "
                     "after its last commit"
                     + (" (a shell command of yours ran at the same time, so it may be your change)"
                        if item.get("ambiguous") else ""))
    return lines
