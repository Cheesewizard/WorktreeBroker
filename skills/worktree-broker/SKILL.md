---
name: worktree-broker
description: How to share one Unity editor, players and a git checkout with other AI chats through the Worktree Broker, and how to get out of its edge cases cleanly. Use before any editor lease, player, preview or commit work in a project that has the broker, and whenever a broker tool refuses, waits, or reports a lease, a stopped player or another chat's edits.
---

# Working through the Worktree Broker

Several chats share one checkout, one Unity editor and one machine. The broker keeps them from blocking or overwriting
each other, and frees what a chat holds when its turn ends. Your job: hold things only while you use them, and when a
tool refuses, resolve it the way below instead of working around it.

Call `worktree_capabilities` first in a session. Never use raw Unity MCP tools, even if the broker is down: stop and tell
the user what the broker said.

## Hold things only while you use them

- **Editor lease.** Take `editor_lease` only for multi-step editor work (enter Play mode, step, capture), with `minutes`
  sized to the job (1-20). `editor_release` the moment the last step returns. Single editor calls don't need a lease.
- **Changed C#? Don't build.** `player_start` without `executable` runs the C# on disk in the last build, compiled in
  seconds, for all of the game's code. Its `swap` lists assets changed since, which it doesn't show. Builds are for changed
  assets, changed serialized fields and builds to hand over; a code-only development build is turned down without `reason`.
- **Players.** Prefer `preview_start` / `player_start` over the shared editor for runtime checks. Keep the `run_id`.
  `player_stop` it when you have your evidence, on failure paths too. Pass `idle_minutes` only if your gaps between
  player calls are longer than 10 minutes. Pass `keep: true` only when the user asked to have the player left open.
  `preview_start` opens a cached build: read `contents` in its result (the commit, and `changed_files` it doesn't have)
  before you trust a test. If an asset you are testing is listed, ask for a new build with `refresh: true`.
  Changed C# needs none when the result has a `swap` with a `base`: the preview already runs it.
- **Turn end.** When your turn ends, the broker ends your lease (and Play mode, if you held the lease) and stops your
  players within ~3 s. So don't plan to reuse a player in your next turn; start a new one. A turn the user stops with
  Esc is freed when their next message arrives.
- **Processes.** Leave no test, build or watcher running when you finish. `dotnet test` with `-nodeReuse:false`.

## When a tool refuses or waits

| What you see | What it means | Do this |
| --- | --- | --- |
| "Main editor is leased by X (reason), until HH:MM" | Another chat is mid-job in the editor | Use `preview_start` for runtime/UI checks. For editor-only work, wait: the lease ends when X's turn ends, at its expiry, or after its idle limit. Don't ask the user to free it unless X has held it past its reason. |
| "held the editor for 30 minutes in a row" | Your lease chain hit the cap | Wait the 60 s cooldown so others get a turn, then lease again if still needed. |
| `player_command`: "no longer running: stopped automatically: ..." | The watchdog stopped it (turn end, idle limit, or chat closed) | Start a new player. If it was idle-stopped mid-task, pass a larger `idle_minutes` next time. |
| "No regular player is running" | No run_id given and no non-preview player | Pass the `run_id` from `preview_start`. |
| "Build not queued: C:\ has N GB free" | The drive is almost full | Tell the user. Don't delete builds or other files yourself. `preview_start` without `refresh` still opens the newest finished preview. |
| "Unity MCP failed to start" or "Unity's MCP server stopped during this call" | The broker lost its connection to Unity; the next editor call reconnects | Check the editor state (`worktree_editor_resource`), then retry once. If it fails again, tell the user the reason in the message. |
| "this chat's broker is older than the installed one", or a tool behaves like its docs describe older behaviour | Your chat's broker process started before the broker was updated | Tell the user the chat needs restarting to load the new broker; don't patch around it. |
| Compile errors from files you didn't touch | Another chat's work in progress (`editor_compile_status` names it) | Don't fix it without asking the user. Use a preview build for your own check, or wait. |

## Committing in a shared checkout

Always commit with the broker's committer (`commit_paths`, or
`python <broker>/commit.py -m "..." -- <paths>` run from the repository root), naming only your files. Ask the user
before committing; never push without being asked.

**"Another chat has uncommitted edits in these files"** means a named file was also edited by another chat since its
last commit, and a whole-file commit would take that chat's unfinished work. Resolve it:

1. `git diff -- <file>` and find your hunks. If yours and theirs share one hunk, `git diff -U1` (or `-U0`) splits them
   finer.
2. Write only your hunks to a patch file in your scratch folder (keep the `diff --git`/`---`/`+++` header, delete the
   other hunks whole). If their lines sit right next to yours in one hunk, delete just their `+` lines, and change the
   `-` of a line they removed to a space. The hunk headers are corrected for you.
3. Commit with `--patch <file>` (`commit_paths`: `patch`, `paths: []`), plus any other whole files of yours in `paths`.
   The result's `left_uncommitted` lists files where the other chat's lines stay on disk for it. Zero-context
   (`-U0`) patches apply. A patch commit doesn't clear the other chat's claim: its lines stay protected afterwards.
4. Only use `--include-others` when taking their lines is deliberate: the other chat asked you to, or it is gone and the
   user agreed. Say so in the commit message.

If you find your own earlier work already inside another chat's commit (it committed a shared file whole), nothing is
lost: tell the user which commit holds it, and commit only what is left.

Hundreds of files: use `commit_paths`, or list them one per line in a file and pass `--paths-from <file>`. A command
line that long fails on Windows.

`ambiguous_edits` in a successful result means another chat's shell command changed that file while one of yours did
too, so the guard couldn't tell whose change it is and let it through: check the file's diff and tell the user if lines
that aren't yours went in.

`unknown_edits` means another chat ran a shell command whose edits couldn't be recorded in time, and it may have changed
the files listed. Run with `--dry-run` (`dry_run`) first and read those files' diffs. If lines aren't yours, commit only
your hunks with `--patch`.

The guard sees Claude Code chats' Edit/Write edits and the files their shell commands changed (it may name "a shell
command"), but not `.meta` files or Unity's `Library/`, `ProjectSettings/` and similar churn. It doesn't see Codex chats'
edits, edits made by background commands that finished after their call returned, or other programs' writes, so check a
shared file's diff for lines you didn't write before committing it whole.

Paths are matched to git's spelling (`case_resolved`). To stop tracking a file but keep it on disk, pass `--untrack <path>`
(`commit_paths`: `untrack`). A file staged as deleted but still on disk is never removed without it: by default it is
committed as it is on disk (`kept_tracked`; tell the user, and use `--untrack` if they meant to remove it). If the project
sets `commit.staged_deletion` to `"refuse"`, the commit is refused instead: use `--untrack` only when the user wants the
file out of git, otherwise unstage the deletion (`git reset -q HEAD -- <path>`) and commit again.

## Submodules

Commit inside a submodule from its own folder (`cd <submodule> && python commit.py -C . -m "..." -- <paths>`), because
paths resolve from the current folder, then commit the pointer in the parent repository.
