"""Does the main checkout compile in the shared editor, and if not, whose files break it?

The editor package's CompileReport writes `<project>/Library/WorktreeBroker/compile-status.json` after every compile.
For each broken file this adds what is known about it:
- whether it has uncommitted changes in the main checkout (`git status`), and its last change time;
- which AI session last edited it, from `.sessions/edits.jsonl` (Claude Code's PostToolUse hook on Edit/Write,
  `session_hook.py`; Codex edits are not recorded yet, so for them only git and the time are known).

`warning()` is one short paragraph the broker appends to every Main Unity call while the build is broken, so each chat
learns at once that the errors are there and probably someone else's.
"""

import json
import os
import subprocess
import time
from pathlib import Path

import broker_state
from broker_state import EDITOR_FILES, HERE

STATUS = EDITOR_FILES / "compile-status.json"
EDITS = HERE / ".sessions" / "edits.jsonl"
MAX_EDIT_LOG = 1024 * 1024


def read_status():
    try:
        return json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


TRIM_MARK = HERE / ".sessions" / "edits.trimmed"  # the log's size after the last trim
KEEP_NEWEST = 2000  # rows always kept when trimming
LOCK_WAIT_SECONDS = 3
TRIM_SECONDS = 6


class _EditLogLock:
    """One writer of the edit log at a time across processes (hooks run concurrently). If the lock can't be had within
    LOCK_WAIT_SECONDS, `held` is False: an append goes ahead anyway (losing a row is worse), a trim is skipped."""

    def __init__(self, wait=LOCK_WAIT_SECONDS):
        self.wait = wait

    def __enter__(self):
        self.handle, self.held = None, False
        try:
            import msvcrt

            self.handle = open(EDITS.with_suffix(".lock"), "a+b")
            deadline = time.time() + self.wait
            while True:
                self.handle.seek(0)
                try:
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                    self.held = True
                    break
                except OSError:
                    if time.time() > deadline:
                        break
                    time.sleep(0.05)
        except Exception:  # noqa: BLE001 - no lock (not Windows, file trouble): carry on without one
            pass
        return self

    def __exit__(self, *_):
        try:
            if self.held:
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self.handle:
                self.handle.close()


def _still_needed(rows, deadline):
    """The rows the commit guard may still need: an edit with a chat that no whole-file commit has cleared yet
    (edit_owners.py). One `git log` per worktree over the time the rows span. A worktree git can't answer for keeps
    all its rows, and so does whatever isn't looked at before `deadline`. Rows of commands whose edits are unknown
    (shell_edits.py) have no file and are kept for UNKNOWN_SECONDS."""
    import subprocess
    from edit_owners import UNKNOWN_SECONDS, patch_commits

    patches = patch_commits()
    by_worktree, keep = {}, []
    for row in rows:
        if row.get("unknown"):
            if time.time() - row.get("time", 0) < UNKNOWN_SECONDS:
                keep.append(row)
        elif row.get("chat"):
            by_worktree.setdefault(row.get("worktree"), []).append(row)
    for worktree, items in by_worktree.items():
        oldest = min(item.get("time", 0) for item in items)
        try:
            out = subprocess.run(["git", "-C", str(worktree), "-c", "core.quotepath=off", "log", f"--since=@{int(oldest) - 1}",
                                  "--format=%x01%H %ct", "--name-only"], capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=max(0.1, min(5, deadline - time.time())),
                                 stdin=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if out.returncode != 0:
                raise OSError(out.stderr)
            root = Path(worktree).resolve()
        except Exception:  # noqa: BLE001 - unknown: keep them
            keep += items
            continue
        cleared = {}  # casefolded relative path -> newest whole-file commit time
        commit, stamp = None, 0.0
        for line in out.stdout.splitlines():
            if line.startswith("\x01"):
                commit, _, value = line[1:].partition(" ")
                try:
                    stamp = float(value)
                except ValueError:
                    stamp = 0.0
            elif line.strip() and commit:
                key = line.strip().casefold()
                patch = patches.get(commit)
                if patch is None or key not in patch["files"]:
                    cleared[key] = max(cleared.get(key, 0.0), stamp)
        for item in items:
            if time.time() >= deadline:
                keep.append(item)
                continue
            try:
                key = Path(item["file"]).resolve().relative_to(root).as_posix().casefold()
            except Exception:  # noqa: BLE001 - outside the worktree or unreadable: keep it
                keep.append(item)
                continue
            if item.get("time", 0) > cleared.get(key, 0.0):
                keep.append(item)
    return keep


def _trim(deadline):
    """Shrink the log (under the lock): keep the newest KEEP_NEWEST rows and any older row the guard still needs.
    Atomic replace, so a reader never sees half a file. Rows that a hook which couldn't get the lock appended meanwhile
    are carried over."""
    content = EDITS.read_bytes()
    lines = content.decode("utf-8").splitlines()
    older, newest = lines[:-KEEP_NEWEST], lines[-KEEP_NEWEST:]
    rows = []
    for line in older:
        try:
            rows.append((line, json.loads(line)))
        except ValueError:
            continue
    needed = {id(row) for row in _still_needed([row for _, row in rows], deadline)}
    kept = [line for line, row in rows if id(row) in needed] + newest
    temporary = EDITS.with_suffix(".trim")
    temporary.write_bytes(("\n".join(kept) + "\n").encode("utf-8") + EDITS.read_bytes()[len(content):])
    for _ in range(10):
        try:
            os.replace(temporary, EDITS)
            break
        except PermissionError:  # a reader has it open for a moment
            time.sleep(0.05)
    else:
        temporary.unlink(missing_ok=True)
        return
    TRIM_MARK.write_text(str(EDITS.stat().st_size), encoding="utf-8")


def record_edit(session_id, source, worktree, file_path, chat=None, via=None, since=None, deadline=None):
    """Append one edit (hook side), see record_edits. Never raises."""
    record_edits(session_id, source, worktree, [file_path], chat, via, since, deadline)


def record_edits(session_id, source, worktree, files, chat=None, via=None, since=None, deadline=None):
    """Append the edits of one tool call (hook side) in one write under one lock. Never raises; returns whether they
    were written. chat: the editing chat's identity (edit_owners.chat_identity). since: for a shell command's edit, when
    the command started (shell_edits.py), so overlapping commands are seen."""
    common = {"time": round(time.time(), 3), "session": session_id, "source": source, "worktree": str(worktree),
              "chat": chat, **({"via": via} if via else {}), **({"since": round(since, 3)} if since else {})}
    return append_rows([dict(common, file=str(file)) for file in files], deadline)


def append_rows(rows, deadline=None):
    """The rows go in before any trim, so a hook killed at its time limit while trimming loses nothing. `deadline`
    (time.time()) bounds the wait for the lock and the trim; default: TRIM_SECONDS from now."""
    if not rows:
        return True
    deadline = time.time() + TRIM_SECONDS if deadline is None else deadline
    written = False
    try:
        EDITS.parent.mkdir(parents=True, exist_ok=True)
        data = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
        with _EditLogLock(min(LOCK_WAIT_SECONDS, deadline - time.time())) as lock:
            with EDITS.open("ab", buffering=0) as handle:  # one write, so rows stay whole even without the lock
                handle.write(data)
            written = True
            try:
                size = EDITS.stat().st_size if EDITS.exists() else 0
                try:
                    last_trim = int(TRIM_MARK.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    last_trim = 0
                # Rows the guard still needs are kept, so a trimmed log can stay big: trim again only once it doubles.
                if lock.held and deadline - time.time() > 1 and size > max(MAX_EDIT_LOG, 2 * last_trim):
                    _trim(deadline)
            except Exception:  # noqa: BLE001 - a failed trim only leaves the log longer
                pass
    except Exception:  # noqa: BLE001 - a hook must never fail
        pass
    return written


def _last_edits(root):
    """{relative posix path: last edit record} for edits inside root."""
    last = {}
    try:
        lines = EDITS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return last
    root = Path(root).resolve()
    for line in lines:
        try:
            item = json.loads(line)
            path = Path(item["file"]).resolve()
            last[path.relative_to(root).as_posix().lower()] = item
        except (ValueError, KeyError, OSError):
            continue
    return last


def _uncommitted(root, files):
    try:
        out = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", *files],
                             capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout  # no console flash
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line[3:].strip().strip('"').replace("\\", "/").lower() for line in out.splitlines() if len(line) > 3}


def _session_label(edit):
    """'Claude session 9eeaa4b6 in MyGame': the hooks see a session id, not the chat's title."""
    source = {"claude": "Claude", "codex": "Codex"}.get(edit.get("source"), "AI")
    return f"{source} session {(edit.get('session') or '?')[:8]} in {Path(edit.get('worktree', '?')).name}"


def broken_files(root, status=None):
    """[{file, errors, first_error, uncommitted, changed, last_edit}] for the last compile, worst first; [] if it compiled."""
    status = read_status() if status is None else status
    if not status or status.get("ok", True):
        return []
    by_file = {}
    for error in status.get("errors", []):
        file = error.get("file")  # Unity names it from the project's folder; git and the edit log from the checkout's top
        by_file.setdefault((file if Path(file).is_absolute() else broker_state.in_checkout(file)) if file else "(no file)",
                           []).append(error)
    files = [f for f in by_file if f != "(no file)"]
    dirty = _uncommitted(root, files) if files else set()
    edits = _last_edits(root)
    rows = []
    for file, items in by_file.items():
        key = file.lower()
        path = Path(root) / file
        try:
            changed = path.stat().st_mtime
        except OSError:
            changed = None
        first = items[0]
        rows.append({"file": file, "errors": len(items), "first_error": f"line {first.get('line')}: {first.get('message')}",
                     "assembly": first.get("assembly"), "uncommitted": key in dirty, "changed": changed,
                     "last_edit": edits.get(key)})
    rows.sort(key=lambda row: -(row["changed"] or 0))
    return rows


def _ago(stamp, now):
    seconds = max(0, int(now - stamp))
    return "just now" if seconds < 60 else f"{seconds // 60} min ago" if seconds < 3600 else f"{seconds // 3600} h ago"


def describe_file(row, now=None):
    now = time.time() if now is None else now
    facts = ["uncommitted" if row["uncommitted"] else "committed" if row["changed"] else "file not found"]
    if row["changed"]:
        facts.append(f"changed {_ago(row['changed'], now)}")
    edit = row.get("last_edit")
    if edit:
        facts.append(f"last edited by {_session_label(edit)} {_ago(edit['time'], now)}")
    return f"{row['file']} ({row['errors']} error{'s' if row['errors'] != 1 else ''}; {', '.join(facts)}): {row['first_error']}"


def summary(root):
    """One dashboard line, or None when the last compile succeeded."""
    rows = broken_files(root)
    if not rows:
        return None
    total = sum(row["errors"] for row in rows)
    head = rows[0]
    more = f" and {len(rows) - 1} more file{'s' if len(rows) > 2 else ''}" if len(rows) > 1 else ""
    state = "uncommitted" if head["uncommitted"] else "committed"
    return f"Main doesn't compile: {total} error{'s' if total != 1 else ''} in {head['file']} ({state}){more}"


def warning(root, max_files=4):
    """Text appended to Main Unity tool results while the build is broken, or None."""
    rows = broken_files(root)
    if not rows:
        return None
    total = sum(r["errors"] for r in rows)
    lines = [f"NOTE from the broker: Main Unity's last compile failed ({total} error{'s' if total != 1 else ''}), so it "
             "runs the last good build and new code isn't loaded. If you didn't edit these files, the errors are probably "
             "another chat's work in progress: don't fix or revert them without asking the user."]
    lines += ["- " + describe_file(row) for row in rows[:max_files]]
    if len(rows) > max_files:
        lines.append(f"- ... {len(rows) - max_files} more files (editor_compile_status lists them all)")
    return "\n".join(lines)
