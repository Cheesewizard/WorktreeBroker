"""What went into a player build: its commit, the unsaved changes it included, and what has changed since.

Why: preview_start hands out a cached build, and nothing said how old its code was, so a chat could test an old version
without knowing.

How: nothing is recorded in Unity. The editor's result says when the build finished and how long it took, git's reflog
says which commit was checked out when it started, and a file's modification time says whether it was changed before or
after that. So this works for builds made before it existed, and the Unity package (whose edits recompile the shared
editor) stays as it is. Considered and not chosen: git run by the C# build queue at build time.

What it looks at: `Assets` and `Packages` of the main checkout's Unity project, without the files Unity rewrites by itself
(shell_edits.is_tool_churn, for example `*.meta`). A file counts as changed since the build when it is uncommitted, or
differs between the build's commit and HEAD, and was modified after the start. MARGIN_SECONDS before the start count as
after it: steps the project's [BuildHandler] adds after Unity's own build make the start look later than it was.
Not noticed: an unsaved change that was in the build and has been undone since, and packages outside the project folder.
"""

import os
import subprocess
import time
from pathlib import Path

FOLDERS = ("Assets", "Packages")
MARGIN_SECONDS = 30
GIT_SECONDS = 10
LISTED = 8


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", stdin=subprocess.DEVNULL, timeout=GIT_SECONDS, check=True,
                            env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.stdout, result.stderr


def _commit_at(root, moment):
    """The commit checked out at `moment`, or None when the reflog doesn't go back that far."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(moment))
    out, warning = _git(root, "rev-parse", "--verify", f"HEAD@{{{stamp}}}")
    return None if "only goes back to" in warning else out.strip()


def _modified(root, name):
    """When the file last changed. For a deleted one that is when its folder did; None if that is gone as well."""
    path = Path(root) / name
    try:
        return path.stat().st_mtime
    except OSError:
        try:
            return path.parent.stat().st_mtime
        except OSError:
            return None


def stamp(root, record):
    """{commit, built, minutes_ago, unsaved_changes_included, changed_since, summary, ...} for a build queue result
    (`finished`, `seconds`), or None when it has no times. Never raises."""
    try:
        finished = float(record["finished"])
        started = finished - float(record["seconds"])
    except (KeyError, TypeError, ValueError):
        return None
    minutes = max(0, int((time.time() - finished) // 60))
    age = f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago" if minutes < 2880 else f"{minutes // 1440} days ago"
    known = {"built": time.strftime("%Y-%m-%d %H:%M", time.localtime(finished)), "minutes_ago": minutes}
    try:
        from broker_state import in_checkout
        from shell_edits import is_tool_churn

        watched = [in_checkout(folder) for folder in FOLDERS]
        commit = _commit_at(root, started)
        status, _ = _git(root, "status", "--porcelain", "-uall", "-z", "--no-renames", "--", *watched)
        names = {entry[3:] for entry in status.split("\0") if len(entry) > 3}
        if commit:
            committed, _ = _git(root, "diff", "--name-only", "-z", "--no-renames", commit, "HEAD", "--", *watched)
            names |= {name for name in committed.split("\0") if name}
            known["commit"] = _git(root, "log", "-1", "--format=%h %s", commit)[0].strip()[:100]
        since, included = [], 0
        for name in names:
            if is_tool_churn(name):
                continue
            modified = _modified(root, name)
            if modified is None or modified >= started - MARGIN_SECONDS:
                since.append((modified or time.time(), name))
            else:
                included += 1
    except (OSError, subprocess.SubprocessError):
        return {**known, "summary": f"Built {age}. Git could not say what has changed since."}
    since = [name for _, name in sorted(since, reverse=True)]  # newest first
    known["unsaved_changes_included"] = included
    known["changed_since"] = len(since)
    if since:
        known["changed_files"] = since[:LISTED]
    origin = f"from commit {known['commit'].split(' ')[0]}" if commit else "from a commit older than git's log of HEAD"
    if included:
        origin += f" plus {included} unsaved change{'s' if included != 1 else ''}"
    folders = " and ".join(FOLDERS)
    news = (f"{len(since)} file{'s' if len(since) != 1 else ''} in {folders} changed since and {'are' if len(since) != 1 else 'is'} "
            "not in it" if since else f"nothing in {folders} has changed since")
    return {**known, "summary": f"Built {age} {origin}; {news}."}
