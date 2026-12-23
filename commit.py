"""Commit only the given paths, safely, while other chats share the same checkout.

Why: several chats commit in the main checkout. Two `git commit` runs at once race on the shared index: one fails with
"cannot lock ref 'HEAD'", or the index is left built from the old commit, showing the other chat's new files as deleted.
Committing all staged files also sweeps in whatever another chat staged.

How: one commit at a time per checkout (a lock file), and each commit is built in a private index from HEAD plus only
the given paths (`read-tree HEAD`, `add -A -- <paths>`, `write-tree`, `commit-tree`), so the shared index and anything
another chat staged are never read or changed for the commit itself. HEAD moves by compare-and-swap (`update-ref HEAD
<new> <old>`): if another commit lands in between, the build starts again on the new HEAD (up to 3 times). Afterwards
only the committed paths are refreshed in the shared index (`reset -q -- <paths>`), and the post-commit hook runs (Git
LFS's). Repositories with pre-commit, prepare-commit-msg or commit-msg hooks are refused instead of skipping them.

Other chats' edits: a named file that another chat edited (Edit/Write, recorded by the session hook) after the file's
last commit is refused, naming that chat (edit_owners.py), because a whole-file commit would take its unfinished work.
Either commit only your own hunks with --patch, or pass --include-others when taking theirs is deliberate (say so in
the message). A commit with no chat above it (the user's own terminal) is never refused. An edit that may be either
chat's (two shell commands changed the file at the same time) is only warned about (`ambiguous_edits`), and so are files
that another chat's shell command may have changed when its edits could not be recorded in time (`unknown_edits`).

--patch <file> commits exactly the hunks in a patch (`git diff` output, paths relative to the repository), applied to
the private index with `git apply --cached`; the working tree keeps everything, so the other chat's lines stay
uncommitted for it. Make one with `git diff -- <file> > mine.patch` and delete the hunks that aren't yours, or just the
`+` lines when they share a hunk with yours (a `-` line to leave out becomes a context line: `-` to a space); zero-context
patches (`git diff -U0`) apply too (`--unidiff-zero`; every hunk header is recounted and renumbered from the hunks
kept, see _renumber). A patch commit is recorded (edit_owners.record_patch_commit) so it
clears only this chat's edits to those files: the other chat's leftover lines stay protected from a later whole-file
commit.

Named paths are matched to git's spelling: on Windows `assets/foo.cs` is the tracked `Assets/Foo.cs` (`case_resolved`
in the result).

Staged as deleted, still on disk: a stale shared index (it missed the refresh after a commit that added the file) looks
exactly like a deliberate `git rm --cached`. Taking it as a removal once deleted 12 files from a project, so a removal
is never guessed: only --untrack stops tracking a file that is still on disk. project.json `commit.staged_deletion` says
what a commit naming such a file does: "keep" (default) commits it as it is on disk and says so (`kept_tracked`), so an
unattended chat is never stopped; "refuse" commits nothing until --untrack is passed or the file is unstaged.

Failed refreshes: the committed paths and their old index entries are written to worktree-broker-refresh.json in the git
dir before HEAD moves and cleared after the refresh, so a refresh that failed (index.lock held) or never ran (process
killed) is redone at the start of the next commit. Paths whose index entry changed since are left alone.

Many paths: Windows allows about 32,000 characters on a command line, so paths go to git over stdin where it takes them
(add, rm, reset: git 2.26 or later) and in batches where it doesn't. A caller with a long list has --paths-from.

CLI: python tools/WorktreeBroker/commit.py -m "message" [-C <checkout>] [--dry-run] [--untrack <path>]
     [--patch <file>] [--include-others] [--paths-from <file>] -- <path> ...
     (-F <file> reads the message from a file; "-" reads it from stdin). --paths-from reads
     more paths, one per line ("-": stdin). --untrack (repeatable) stops tracking a path
     but keeps it on disk, like `git rm --cached`, in the same private-index commit, so nothing is staged in the shared
     index first.
"""
import argparse
import json
import msvcrt
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ["GIT_OPTIONAL_LOCKS"] = "0"  # as in broker_state.py: looking never takes the index lock
LOCK_WAIT_SECONDS = 60
RETRIES = 3
BLOCKING_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg")
PATHS_ON_STDIN = ("--pathspec-from-file=-", "--pathspec-file-nul")
BATCH_CHARACTERS = 20_000  # of paths per git command line; Windows allows 32,767 for the whole of it
STAGED_DELETION_CHOICES = ("keep", "refuse")


def _git(root, *args, env=None, check=True, input=None, timeout=300):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, env=env, input=input,
                            stdin=None if input is not None else subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {(result.stderr or result.stdout).strip()[:500]}")
    return result


def _out(root, *args, **kwargs):
    return _git(root, *args, **kwargs).stdout.strip()


class CheckoutLock:
    """One committer per checkout (worktrees have their own HEAD and index, so their own lock)."""

    def __init__(self, root):
        self.path = Path(_out(root, "rev-parse", "--path-format=absolute", "--git-path", "worktree-broker-commit.lock"))
        self.handle = None

    def __enter__(self):
        self.handle = self.path.open("a+b")
        deadline = time.time() + LOCK_WAIT_SECONDS
        while True:
            self.handle.seek(0)
            try:
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.time() > deadline:
                    self.handle.close()
                    raise RuntimeError(f"Another commit in this checkout held the lock for {LOCK_WAIT_SECONDS} s; retry.")
                time.sleep(0.2)

    def __exit__(self, *_):
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()


def _hooks_dir(root):
    return Path(_out(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))


def _check_hooks(root):
    found = [name for name in BLOCKING_HOOKS if (_hooks_dir(root) / name).is_file()]
    if found:
        raise RuntimeError(f"This repository has {', '.join(found)} hook(s), which a private-index commit would skip. "
                           "Use git commit -- <paths> instead.")


def _batches(paths):
    """`paths` in lists short enough for a command line."""
    batch, size = [], 0
    for path in paths:
        if batch and size + len(path) > BATCH_CHARACTERS:
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += len(path) + 3  # a space and quotes
    if batch:
        yield batch


def _folders(names):
    """Every folder above the posix paths `names`."""
    found = set()
    for name in names:
        while (cut := name.rfind("/")) > 0 and (name := name[:cut]) not in found:
            found.add(name)
    return found


def _changed(root, paths):
    """Paths among `paths` that differ from HEAD in the working tree (incl. new and deleted files)."""
    batches = list(_batches(paths))
    if len(batches) > 1:  # one look at everything beats a scan of the working tree per batch
        named = {_relative(root, p).casefold() for p in paths}
        out = _git(root, "status", "--porcelain", "-uall", "-z", "--no-renames").stdout
        return [entry[3:] for entry in out.split("\0") if len(entry) > 3
                and (entry[3:].casefold() in named or not named.isdisjoint(_folders([entry[3:].casefold()])))]
    out = _git(root, "status", "--porcelain", "-uall", "-z", "--", *paths).stdout
    found, skip = [], False
    for entry in out.split("\0"):
        if skip:  # the source path of a rename or copy
            skip = False
            continue
        if len(entry) < 4:
            continue
        found.append(entry[3:])
        skip = "R" in entry[:2] or "C" in entry[:2]
    return found


def _relative(root, path):
    """`path` (absolute, or relative to the repository) relative to the repository, posix, in the spelling given."""
    full = Path(path) if Path(path).is_absolute() else Path(root) / path
    return Path(os.path.relpath(os.path.abspath(full), os.path.abspath(root))).as_posix()


def _match_case(root, paths):
    """Named paths in git's spelling when they differ from a tracked path only by case (Windows paths ignore case,
    git pathspecs don't, so `git add -- assets/foo.cs` would silently commit nothing). Returns (paths, {given: tracked})."""
    import edit_owners

    spellings = edit_owners.tracked_spellings(root)
    exact = set(spellings.values())
    tracked_folders = _folders(exact)
    folder_spellings = {}
    for folder in tracked_folders:
        folder_spellings.setdefault(folder.casefold(), set()).add(folder)
    resolved, changes = [], {}
    for path in paths:
        relative = _relative(root, path)
        if relative in exact or relative in tracked_folders:
            resolved.append(path)
            continue
        if relative.casefold() in spellings:
            tracked = spellings[relative.casefold()]
        else:
            folders = folder_spellings.get(relative.casefold(), set())
            if len(folders) > 1:
                raise ValueError(f"{path!r} matches tracked folders spelled differently ({', '.join(sorted(folders))}); "
                                 "name the exact spelling.")
            tracked = next(iter(folders), None)
        if tracked is None:
            resolved.append(path)  # not tracked in any case: a new file
            continue
        resolved.append(tracked)
        changes[str(path)] = tracked
    return resolved, changes


def _staged_deletions(root, paths):
    """Repository-relative paths under `paths` that the shared index has staged as deleted (git rm --cached)."""
    if not paths:
        return []
    out = "".join(_git(root, "diff", "--cached", "--name-status", "-z", "--no-renames", "--", *batch).stdout
                  for batch in _batches(paths))
    fields = out.split("\0")
    return [fields[i + 1] for i in range(0, len(fields) - 1, 2) if fields[i] == "D"]


def _staged_deletion_choice():
    """project.json `commit.staged_deletion`: what to do with a named file staged as deleted but still on disk."""
    import broker_state

    choice = broker_state.PROJECT.get("commit", {}).get("staged_deletion", "keep")
    if choice not in STAGED_DELETION_CHOICES:
        raise ValueError(f"project.json commit.staged_deletion is {choice!r}; use one of "
                         f"{', '.join(STAGED_DELETION_CHOICES)}.")
    return choice


def _pending_file(root):
    return Path(_out(root, "rev-parse", "--path-format=absolute", "--git-path", "worktree-broker-refresh.json"))


def _load_pending(root):
    """{path: its index entries before the commit} for commits whose shared index refresh isn't known to be done."""
    try:
        pending = json.loads(_pending_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return pending if isinstance(pending, dict) else {}


def _save_pending(root, pending):
    """Never raises: losing this record must not fail a commit."""
    path = _pending_file(root)
    try:
        if not pending:
            path.unlink(missing_ok=True)
            return
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(pending), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def _index_entries(root):
    """{path: ["<mode> <object> <stage>", ...]} of the shared index."""
    entries = {}
    for row in _git(root, "ls-files", "-s", "-z").stdout.split("\0"):
        if row:
            entry, name = row.split("\t", 1)
            entries.setdefault(name, []).append(entry)
    return entries


def _stale(root):
    """The pending paths whose index entry is still the one from before their commit. One that changed since was
    refreshed or staged by someone, and must not be reset."""
    pending = _load_pending(root)
    if not pending:
        return {}
    entries = _index_entries(root)
    return {path: old for path, old in pending.items() if entries.get(path, []) == old}


def _repair_index(root):
    """Redo refreshes that earlier commits could not do. Returns the paths that are still stale."""
    if not _load_pending(root):
        return set()
    with CheckoutLock(root):
        stale = _stale(root)
        for attempt in range(4 if stale else 0):
            if attempt:
                time.sleep(0.25)
            if _git(root, "--literal-pathspecs", "reset", "-q", *PATHS_ON_STDIN, "HEAD",
                    input="\0".join(stale), check=False).returncode == 0:
                stale = {}
                break
        _save_pending(root, stale)
    return set(stale)


def _patch_paths(root, patch):
    """Repository-relative paths a patch touches (git apply --numstat)."""
    with tempfile.TemporaryDirectory() as tmp:
        out = _out(root, "apply", "--numstat", "-z", str(_recounted(patch, tmp)))
    return [field.split("\t")[-1] for field in out.split("\0") if "\t" in field]


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$", re.DOTALL)


def _hunk_line(bare):
    return bare[:1] in (" ", "-", "+", "\\") or bare == ""


def _renumber(text):
    """The patch with every hunk header recounted and its new-side start recomputed from the hunks kept before it.
    Deleting other chats' hunks leaves the new-side numbers of later hunks off by their size, and git apply starts its
    search at the new-side line: a context hunk still finds its place, but a zero-context addition (`git diff -U0`) has
    nothing to match and would land that many lines off."""
    lines = text.splitlines(keepends=True)
    out, offset, index = [], 0, 0
    while index < len(lines):
        line = lines[index]
        bare = line.rstrip("\r\n")
        if bare.startswith("diff "):
            offset = 0
        match = HUNK.match(bare)
        if not match:
            out.append(line)
            index += 1
            continue
        end = index + 1
        while end < len(lines):
            current = lines[end].rstrip("\r\n")
            next_line = lines[end + 1] if end + 1 < len(lines) else ""
            if (current.startswith(("@@", "diff ")) or not _hunk_line(current)
                    or (current.startswith("--- ") and next_line.startswith("+++ "))):
                break
            end += 1
        while end > index + 1 and lines[end - 1].rstrip("\r\n") == "":
            end -= 1  # blank lines after the last hunk belong to no hunk
        body = lines[index + 1:end]
        kinds = [b.rstrip("\r\n")[:1] or " " for b in body]
        old_count = sum(1 for kind in kinds if kind in " -")
        new_count = sum(1 for kind in kinds if kind in " +")
        if not {"-", "+"} & set(kinds):
            index = end  # every change in it was taken out: git refuses a hunk that changes nothing
            continue
        old_start = int(match.group(1))
        if old_count == 0:
            new_start = old_start + 1 + offset
        elif new_count == 0:
            new_start = old_start - 1 + offset
        else:
            new_start = old_start + offset
        ending = line[len(bare):] or "\n"
        out.append(f"@@ -{old_start},{old_count} +{max(new_start, 0)},{new_count} @@{match.group(5)}{ending}")
        out.extend(body)
        offset += new_count - old_count
        index = end
    return "".join(out)


def _recounted(patch, folder):
    """A copy of the patch in `folder` with right hunk headers (_renumber). Git calls a hand-edited patch corrupt when
    the counts don't match, whatever it is asked to do with it, so every git call gets this copy."""
    text = _without_empty_files(_renumber(Path(patch).read_bytes().decode("utf-8", errors="surrogateescape")))
    if not text.strip():
        raise ValueError(f"There are no changes in the patch {patch}.")
    copy = Path(folder) / "renumbered.patch"
    copy.write_bytes(text.encode("utf-8", errors="surrogateescape"))
    return copy


def _without_empty_files(text):
    """The patch without files whose hunks were all taken out: git refuses a `---`/`+++` header with nothing under it.
    A file with something else to say (renamed, new, mode changed) stays."""
    sections = [[]]
    for line in text.splitlines(keepends=True):
        if line.startswith("diff ") and sections[-1]:
            sections.append([])
        sections[-1].append(line)
    plain = ("diff ", "index ", "--- ", "+++ ")
    return "".join("".join(section) for section in sections
                   if not all(line.startswith(plain) or not line.strip() for line in section))


def _build(root, head, paths, message, untrack=(), patch=None):
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        _git(root, "read-tree", head, env=env)
        # A path gone from both the disk and HEAD has nothing to commit (git add would fail on the pathspec).
        gone = [p for p in paths if not (Path(root) / p).exists()]
        if gone:
            tracked = set(_git(root, "ls-files", "-z", env=env).stdout.split("\0"))
            tracked |= _folders(tracked)
            nowhere = {p for p in gone if _relative(root, p) not in tracked
                       and not (set("*?[") & set(p) and _out(root, "ls-files", "--", p, env=env))}  # a glob
            paths = [p for p in paths if p not in nowhere]
        if not paths and not untrack and not patch:
            return None, ""
        if paths:
            _git(root, "add", "-A", *PATHS_ON_STDIN, env=env, input="\0".join(paths))
        if patch:
            applied = _git(root, "apply", "--cached", "--unidiff-zero", "--whitespace=nowarn",
                           str(_recounted(patch, tmp)), env=env, check=False)
            if applied.returncode != 0:
                raise RuntimeError("The patch does not apply to HEAD (it must be `git diff` output against the last "
                                   f"commit, paths relative to the repository): {applied.stderr.strip()[:400]}")
        if untrack:
            _git(root, "rm", "-q", "--cached", "--ignore-unmatch", *PATHS_ON_STDIN, env=env, input="\0".join(untrack))
        tree = _out(root, "write-tree", env=env)
        files = _out(root, "diff-index", "--cached", "--name-status", "--no-renames", head, env=env)
    if tree == _out(root, "rev-parse", f"{head}^{{tree}}"):
        return None, ""
    commit = _out(root, "commit-tree", tree, "-p", head, "-F", "-", input=message)
    return commit, files


def _guard(root, paths, me=None):
    """Refuse named files that another chat edited since their last commit (edit_owners.py). Returns the edits that
    may be either chat's (overlapping shell commands): those are warned about, not refused."""
    import edit_owners

    found = edit_owners.foreign_edits(root, paths, me)
    conflicts = [item for item in found if not item.get("ambiguous")]
    if conflicts:
        raise RuntimeError("Another chat has uncommitted edits in these files, and a whole-file commit would take them:\n- "
                           + "\n- ".join(edit_owners.describe(conflicts))
                           + "\nCommit only your hunks: `git diff -- <file> > mine.patch`, delete the hunks that aren't "
                             "yours, then commit with --patch mine.patch (commit_paths: patch). If taking theirs is "
                             "deliberate (they asked, or their chat is gone and the user agreed), pass --include-others "
                             "(commit_paths: include_others) and say so in the message.")
    return [item for item in found if item.get("ambiguous")]


def commit(root, paths, message, dry_run=False, untrack=(), patch=None, include_others=False, me=None):
    root = Path(_out(root, "rev-parse", "--show-toplevel"))
    untrack = [str(p) for p in untrack]
    paths = [str(p) for p in paths if str(p) not in untrack]
    if patch is not None:
        patch = Path(patch).resolve()
        if not patch.is_file():
            raise ValueError(f"No patch file at {patch}")
    if not paths and not untrack and not patch:
        raise ValueError("Name the paths to commit; this tool never commits everything.")
    real_root = root.resolve()
    for path in [*paths, *untrack]:
        # "." or the repository root would sweep in every other chat's unfinished work; ":(...)" is git pathspec magic.
        full = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
        if not path.strip() or path.lstrip().startswith(":") or full == real_root or not full.is_relative_to(real_root):
            raise ValueError(f"Refusing to commit {path!r}: name files or folders inside the repository, not the "
                             "repository itself, a path outside it, or a git pathspec.")
    if not message.strip():
        raise ValueError("A commit message is required.")
    paths, case_resolved = _match_case(root, paths)
    untrack, untrack_resolved = _match_case(root, untrack)
    case_resolved.update(untrack_resolved)
    on_staged_deletion = _staged_deletion_choice()
    branch = _out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if not branch:
        raise RuntimeError("HEAD is detached; switch to a branch first.")
    if _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0:
        raise RuntimeError("A merge is in progress in this checkout; finish it with git first.")
    _check_hooks(root)
    stale = set(_stale(root)) if dry_run else _repair_index(root)
    untracked = {_relative(root, p) for p in untrack}
    staged_deletions = [p for p in _staged_deletions(root, paths) if p not in untracked and p not in stale]
    # A deletion staged somewhere under a named folder may be another chat's: it is only touched when named itself.
    named = {_relative(root, p).casefold() for p in paths}
    hidden = [p for p in staged_deletions if p.casefold() not in named]
    if hidden:
        raise RuntimeError("Staged as deleted under a folder you named, but not named itself: " + ", ".join(hidden)
                           + ". To commit one as it is on disk (or its removal, if it is gone from disk), name it too. "
                             "To stop tracking one and keep the file, pass --untrack (commit_paths: untrack).")
    # Still on disk: never taken as a removal (see the top of this file).
    kept = [p for p in staged_deletions if os.path.lexists(root / p)]
    if kept and on_staged_deletion == "refuse":
        raise RuntimeError("Staged as deleted but still on disk: " + ", ".join(kept) + ". To stop tracking these and keep "
                           "the files, pass --untrack (commit_paths: untrack). To keep them in git, unstage the deletion "
                           "first: git reset -q HEAD -- <paths>. (project.json commit.staged_deletion is \"refuse\".)")
    if (not include_others or patch) and me is None:
        import edit_owners

        me = edit_owners.chat_identity()
    ambiguous = [] if include_others else _guard(root, paths, me)
    patched = _patch_paths(root, patch) if patch else []
    with CheckoutLock(root):
        pending = _load_pending(root)
        for attempt in range(RETRIES):
            head = _out(root, "rev-parse", "HEAD")
            new, files = _build(root, head, paths, message, untrack, patch)
            kept = [p for p in kept if f"D\t{p}" not in files.splitlines()]  # a file replaced by a folder is gone
            kept_note = {"kept_tracked": kept, "note": (
                "Staged as deleted in the shared index but still on disk, so they stay in git as they are on disk: "
                + ", ".join(kept) + ". If removing them was meant, commit again with --untrack (commit_paths: untrack); "
                "the files stay on disk.")} if kept else {}
            if new is None:
                return {"committed": False, "reason": "None of these paths differ from HEAD.",
                        "paths": [*paths, *patched], **kept_note}
            changed = [p for p in _git(root, "diff", "--name-only", "-z", "--no-renames", head, new).stdout.split("\0") if p]
            unknown_note = {}
            if not include_others:
                import edit_owners

                # A patch holds only my hunks, so its files need no warning.
                unknown = edit_owners.unknown_edits(root, [p for p in changed if p not in patched], me, head)
                unknown_note = {"unknown_edits": unknown} if unknown else {}
            if dry_run:
                return {"committed": False, "dry_run": True, "branch": branch, "files": files.splitlines(),
                        **kept_note, **unknown_note,
                        **({"case_resolved": case_resolved} if case_resolved else {})}
            # Recorded before HEAD moves, so a refresh that fails or never runs is redone by the next commit.
            entries = _index_entries(root)
            _save_pending(root, {**pending, **{p: entries.get(p, []) for p in changed}})
            swap = _git(root, "update-ref", "-m", f"commit (broker): {message.splitlines()[0][:80]}", "HEAD", new, head,
                        check=False)
            if swap.returncode == 0:
                if patched:
                    import edit_owners

                    # This commit took only my hunks: it must not clear other chats' edits to these files.
                    edit_owners.record_patch_commit(new, patched, me)
                break
            time.sleep(0.3)  # another commit landed in between: rebuild on the new HEAD
        else:
            _save_pending(root, pending)
            raise RuntimeError("HEAD kept moving while committing (another chat committing); nothing was committed. Retry.")
        # Refresh only the committed paths in the shared index; another chat's staged files stay staged.
        refreshed = True
        for _ in range(20):
            if _git(root, "reset", "-q", *PATHS_ON_STDIN, "HEAD", input="\0".join([*paths, *untrack, *patched]),
                    check=False).returncode == 0:
                break
            time.sleep(0.25)  # index.lock held by another git command
        else:
            refreshed = False
        if refreshed:
            _save_pending(root, {p: old for p, old in pending.items() if p not in changed})
        if (_hooks_dir(root) / "post-commit").is_file():
            _git(root, "hook", "run", "post-commit", check=False)
    result = {"committed": True, "commit": new[:10], "branch": branch, "files": files.splitlines(),
              "subject": message.splitlines()[0]}
    if not refreshed:
        result["warning"] = ("The shared index was busy, so it may still show these files as changed. The "
                             "next commit made with this tool repairs it.")
    left = _changed(root, paths) if paths else []
    if left:
        result["still_changed"] = left  # edited again while committing
    if patched:
        result["left_uncommitted"] = _changed(root, patched)  # the hunks the patch left out, still on disk
    if include_others:
        result["included_others"] = True
    if case_resolved:
        result["case_resolved"] = case_resolved
    result.update(kept_note)
    result.update(unknown_note)
    if ambiguous:
        import edit_owners

        result["ambiguous_edits"] = edit_owners.describe(ambiguous)
    return result


def main():
    parser = argparse.ArgumentParser(description="Commit only the given paths without touching anyone else's staging.")
    parser.add_argument("-C", dest="root", default=".")
    parser.add_argument("-m", dest="message")
    parser.add_argument("-F", dest="message_file")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--untrack", action="append", default=[], help="stop tracking this path, keep the file")
    parser.add_argument("--patch", help="commit only the hunks in this patch file (git diff output)")
    parser.add_argument("--include-others", action="store_true",
                        help="commit named files even though another chat has uncommitted edits in them")
    parser.add_argument("--paths-from", metavar="FILE",
                        help="also commit the paths listed in this file, one per line (- for stdin)")
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if args.message_file:
        message = sys.stdin.read() if args.message_file == "-" else Path(args.message_file).read_text(encoding="utf-8")
    else:
        message = args.message or ""
    if args.paths_from:
        listed = (sys.stdin.buffer.read() if args.paths_from == "-" else Path(args.paths_from).read_bytes())
        args.paths += [line for line in listed.decode("utf-8-sig").splitlines() if line.strip()]
    # Paths on the command line are relative to where it was run, like git's own.
    paths = [os.path.abspath(p) for p in args.paths]
    untrack = [os.path.abspath(p) for p in args.untrack]
    try:
        result = commit(args.root, paths, message, args.dry_run, untrack, args.patch and os.path.abspath(args.patch),
                        args.include_others)
    except (RuntimeError, ValueError) as error:
        print(f"Not committed: {error}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
