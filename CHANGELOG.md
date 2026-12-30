# Changelog

Worktree Broker for Unity.

## Unreleased

- Projects now keep one unmarked build per session by default and delete remaining unmarked builds on session close.
  Configure `builds.keep` and `builds.delete_on_session_end` in `project.json`. A `KEEP` file always protects a build.
- **New player windows are placed in a 2×2 grid** shared by all chats, on the secondary monitor first and then on the others.
  Choose the monitor, or Off, on the dashboard's Machine page
  ([how it works](docs/players.md#automatic-window-placement)). It can change the size of captures, so choose Off for tests
  that need exact pixel dimensions. With one monitor, nothing is placed until you choose Primary.
- The dashboard shows which player windows belong to each chat, and **Jump to window** on the Overview page opens them.
- **The Unity project can be in a subfolder of its repository** (`client/MyGame`, say). `project_path` in `project.json` names
  the folder, and `python install.py config` finds it for a new install
  ([how it works](docs/configuration.md#a-project-in-a-subfolder)). Nothing changes for a project at the top.
- `verify` steps can use `{project}` and `{main_project}`, the Unity project's folder in the worktree and in the main checkout.
- `player_start` without `executable` and `preview_start` no longer fail now and then with `[WinError 5] Access is denied`
  on a `Builds/Swaps/.making-...` folder. The swap is made in its final folder instead of being renamed into it, which
  Windows refused while another program, such as a virus scanner, had a file in it open. Leftover `.making-` folders are
  deleted by the next new swap. Restart the brokers of open chats to get this.

## 1.0.0 (2026-12-27)

**Upgrading from 0.2.0:** restart the brokers of open chats, and run `python install.py claude` or `codex` again to update
the skill. Large commits need git 2.26 or later. The Unity package's code hasn't changed. On the first cleanup, player
screenshots beyond the newest 500 are deleted. A `KEEP` file no longer keeps a build for good: move releases out of
`Builds/Players` and `Builds/Previews` first. Code swap is off until `project.json` has a `code_swap` section.

### New

- **Code swap** (`docs/code-swap.md`): `player_start` without `executable` runs the C# on disk in the last development build,
  compiled in seconds without Unity's editor, and `preview_start` does the same with its cached preview. Development builds
  that only C# asks for are turned down unless `reason` is given. On when `project.json` has a `code_swap` section.
  Previews and game builds are compared separately, so a new game build doesn't stop an old preview being refreshed.
- `preview_start` and `build_status` say what a build holds: its commit, how many unsaved changes it included, and which
  files under `Assets` and `Packages` have changed since (`contents`). Works for existing builds; the Unity package is
  unchanged.
- Builds are refused with a clear message while the output drive has less than `builds.min_free_gb` (default 10) free, after
  deleting old builds beyond `builds.keep`.
- A broker that runs older code than what is installed says so in a tool result (once, then every 30 minutes), and
  `broker_status` lists outdated brokers.

- The dashboard has a light and a dark theme, and can match Windows (the default). Choose at the bottom left.

### Changed

- The Usage page shows Claude Code and ChatGPT (Codex) side by side, for all projects or only this one, each with its plan
  limit, and names each chat's app and model. The first scan after upgrading takes a few minutes.
- The dashboard has a new look: plain sections instead of boxes, coloured squares beside states, and colour kept for
  things that need attention. Overview opens with three status cells and also
  lists the newest broker calls; Machine puts Unity's processes right under the graphs, and the lists of who uses what
  below them. Both scroll in a small window. Everything they showed before is still there.
- `builds.keep` (default 5) is now a limit per chat session, across `Builds/Previews` and `Builds/Players` together, so one
  chat's builds don't push out another's. A `KEEP` file makes a build the last of its session's to go, but no longer keeps
  it for good. An absolute build output anywhere inside the builds folder is refused: builds sent to other folders there
  were never deleted and filled the disk.
- Player screenshots have a limit: housekeeping keeps the newest 500, up to 1 GB, across all player runs, plus anything
  from the last day or a running player (`player.keep_captures`, `player.max_captures_gb`). They used to pile up for 7 days.
- Housekeeping now runs every hour while a broker is open, not only when one starts, and always with the installed code and
  settings.
- The README is shorter: what the broker does, a five-step start and how to use it. The details moved to
  `docs/how-it-works.md` and `docs/configuration.md#installing-step-by-step`.

### Fixed

- Fixed the Usage page's counts: it left out every other project, added Claude and Codex together, let cache reads (over 95%)
  hide the rest, counted replies copied into forked chats twice, split days at midnight UTC, and showed an old Codex limit
  because it only read this project's chats.
- Fixed commits removing files from git: when the shared index missed its refresh after a commit that added a file, the
  next commit naming that file deleted it. Failed refreshes are now redone by the next commit, and a file still on disk
  is only removed with `--untrack` (new in `commit_paths`: `untrack`). For a file staged as deleted but still on disk,
  `commit.staged_deletion` in `project.json` chooses `"keep"` (default: commit it as it is and say so) or `"refuse"`.
- Fixed `--patch` calling a patch corrupt after single lines were taken out of a hunk: the headers were corrected too late.
  Hunks and files with no changes left are skipped.
- Large commits: naming hundreds of files no longer takes minutes, or fails with `WinError 206` (command line too long).
  `commit.py --paths-from <file>` reads the paths from a file. Needs git 2.26 or later.
- Fixed editor calls failing until the broker was restarted once Unity MCP had failed to start or its process had stopped:
  the next editor call now reconnects. A call cut off while Unity MCP is still starting no longer starts it over.
- The idle Play mode guard is no longer held off by calls that don't use the editor (`player_*`, `build_*`,
  `commit_paths` and others): only a call that takes the editor counts as use.
- Fixed shell commands' edits getting lost when the hook ran into its 10 s limit: its steps share an 8 s budget, all
  files are logged in one write, and before the log is trimmed. If that still isn't enough, the commit guard now warns
  which files such a command may have changed (`unknown_edits`).
- Fixed empty `.git/index.lock` files left in the project: the shell-command hook's `git status` could be killed at the
  hook's time limit while it held the optional index lock. The broker now runs git with `GIT_OPTIONAL_LOCKS=0`.
- A `preview.seed_files` entry whose fixture is gone now fails `preview_start` with a message naming the entry and
  saying to remove or replace it, instead of a bare `[Errno 2]`.

## 0.2.0 (2026-12-05)

- The Unity package id is now `com.philipigo.worktreebroker` (was `com.worktreebroker.unity`). Rename the key in your
  project's `Packages/manifest.json`.
- Dashboard Overview and Machine reworked so they answer questions instead of listing readings: a summary sentence
  (what needs you, the editor, room to start more), chats named by their own titles with their last Unity call, a
  compact editor card with the compile folded in, and memory reduced to RAM, reserved memory and the discrete GPU.
  Machine leads with what can be started, folds phantom copies of one GPU (an iGPU can be listed several times), says the GPU
  caveat once and keeps room for the Unity process table. "Reserved (commit)" is now "Reserved memory".
- Commits never take another chat's edits silently: the session hook records every Edit/Write with the editing chat,
  and `commit.py`/`commit_paths` refuse a file another chat edited since its last commit, naming it. `--patch`
  (`patch`) commits only your hunks; `--include-others` takes theirs on purpose. See `docs/checks-and-git.md`.
- Shell edits and Esc: the guard also records files changed by Bash/PowerShell commands (PreToolUse/PostToolUse hooks,
  `shell_edits.py`), and a turn stopped with Esc is freed when the next message arrives. Rerun
  `python install.py claude-hooks --write` to add the new hooks.
- Core rules for every client: each broker route sends a short `instructions` text at MCP connect (`broker.INSTRUCTIONS`,
  ~300 tokens), so Cursor, VS Code or any other MCP client gets them with no install step.
- `worktree-broker` skill (`skills/worktree-broker/SKILL.md`), installed into a project's `.claude/skills/` by
  `python install.py claude` and into `~/.codex/skills/` by `python install.py codex`: holding the editor and players only while in use, what each refusal means and how to
  resolve it, and committing in a shared checkout.
- Build retention and layout: managed builds go to `Builds/Previews/<build id>/` (`preview_start`) and
  `Builds/Players/<build id>[-label]/` (`build_player` with a bare file name and optional `label`). Each folder keeps the
  newest `builds.keep` (default 5); older ones are deleted on each new request and by housekeeping, never one that is
  queued, building, in use by a running process, the current preview, or pinned with a `KEEP` file. See
  `docs/builds.md#where-builds-go`.
- Build queue: `build_player`, `build_status`, `build_list` and `build_withdraw` queue player builds in the main editor, one
  at a time while it is idle. Each request is its own file, so two chats can't overwrite each other's. The project's one
  `[BuildHandler]` method (in the package's `BuildQueue`) decides how it builds. See `docs/builds.md`.
- Player tools through Unity Pipeline: `player_start` (with `player.presets` in `project.json`), `player_command`,
  `player_list`, `player_log` and `player_stop` drive a running development build, including the project's own
  `[CliGroupCommand]` commands. See `docs/players.md`.
- Players outlive the broker: a player started by `player_start` can keep running after the chat or broker that started it
  closes. Its run record says whether it does.
- Turn end frees everything: when a chat's turn ends (Stop, Interrupt or SessionEnd hook), its editor lease ends at once
  (Play mode stops if it held the lease) and its players stop within ~3 s, so the next chat never waits on a finished
  one. Each player has a watchdog that also stops it when its chat closes, or after the idle limit the chat set
  (`idle_minutes` on `player_start`/`preview_start`, else `player.idle_minutes`, default 10) as a safety net for a chat
  that breaks. `keep: true` leaves a player open for the user. Before this, players left behind by chats that forgot
  `player_stop` used CPU and kept the machine from sleeping. See `docs/shared-editor.md#turn-end-frees-the-editor-and-players`.
- Tested with `com.unity.pipeline` 1.0.0 (0.10 also worked).
- Machine page measures what fills memory and the disk: reserved memory (private commit) next to the working set for every
  Unity row and the largest process groups, sorted by reserved; the page file's size, use, peak and sizing; free space on
  its drive; leftover helper processes; and "room for more" from the tighter of spare RAM and spare commit, saying which.
- GPU cards list what holds memory on each card, with the model each process runs (from `-m`/`--model`, a model file
  argument, a `--config` JSON's `models`, or a Python script name). Model residency and spill are reported as
  **unverified**: Windows' counters can't tell spilled model memory from ordinary shared use, so no spill warning is given.
- A `git worktree list` timeout keeps the last list, retries every 2 s and says why; a recovered refresh clears the line.

### Fixes (audit before release)

- `requirements.txt` lists Pillow: the broker loads its capture module at startup, so without Pillow it failed to start
  (`No module named 'PIL'`). Rerun `python -m pip install -r requirements.txt` when upgrading.
- Commits: a path staged as deleted (`git rm --cached`, e.g. a submodule whose folder is still on disk) is committed as
  a removal instead of being re-added; a path typed in a different case resolves to git's spelling; `-U0` and trimmed
  `--patch` files apply (hunks are renumbered); a `--patch` commit no longer clears another chat's leftover lines in
  that file; staged deletions and renames are read with `-z`.
- Edit guard: shell-command edits are stamped per tool call, never matched to a stale stamp, skip Unity/package churn
  (`*.meta`, `ProjectSettings/`, `packages-lock.json`, `Library/`...), and edits from overlapping shell commands of two
  chats are reported as ambiguous instead of refused. The edit log is trimmed atomically under a lock. Codex edits are
  not recorded (documented).
- `install.py claude-hooks --write` replaces only this folder's hooks (or ones whose file is gone) and keeps the rest of
  each hook entry. `install.py config --project <checkout>` sets up a standalone clone; without `routes.json` a
  standalone clone now says so instead of treating its own repository as the game.
- The Unity-MCP block hook fails closed when the broker config can't be read.
- Players: `player_command`, `player_log` and `player_stop` without `run_id` act only on this chat's players; the
  launch-folder wait no longer eats the 90 s start-up budget; one watchdog per player.
- Turn end stops Play mode only when the chat's lease was still live, never after it lapsed.
- Builds: old builds are pruned after the queue lock is released (`preview_start` no longer fails behind a prune); only
  folders the broker made are pruned, and an absolute output inside `Builds/Players` or `Builds/Previews` is refused;
  status and list calls tolerate request files moving; housekeeping removes stale turn marks, launch locks and old build
  results.
- Dashboard: GPU processes started after the dashboard opened now appear; one failing section (GPU, processes, page
  file...) shows an error line and the rest stays live; integrated vs discrete GPU comes from DXCore, never memory size
  ("type unknown" otherwise); closing the window ends the process at once; the Activity log is reparsed only when it
  changes; GPU sampling keeps its query open (about 0.9 s to 0.03 s per sample); a quick resample keeps the last CPU
  figure; process list falls back to psutil when the native call fails.
- Game-specific examples and dated anecdotes removed from code, docs and test fixtures.

## 0.1.0 (2026-11-15)

The first public release. Windows only; tested with Unity 6000.4.

- MCP server (`broker.py`) with three routes. The **editor** route is the main checkout: a lean set of Unity MCP tools,
  pinned to its `Assets` path and its development branch, with one lock for every call. The **source** route is any other
  worktree. The **player** route is a worktree that runs a built player.
- Editor safety: a hard time limit on each call, Unity MCP restarted after a hung call, an editor lease for multi-step
  work, an idle Play mode guard, and a hook that blocks direct Unity MCP calls.
- `ui_live_reload`, `ui_revert`, `ui_capture`: stylesheets and `[MethodReload]` view methods applied to the running game
  in memory, plus captures (full, region, element or layout facts only) with the editor unfocused.
- `verify` / `verify_status`: configurable checks run on a worktree, with compile and `dotnet test` output parsers.
- `editor_compile_status`: the main editor's last compile, with the broken files named.
- `commit_paths` / `commit.py`: commits that include only the named paths, through a private index.
- `sync_publish` / `sync_preview`, `integrate`: snapshots, three-way previews and a combined tree of several worktrees,
  all in git objects only.
- `worktree_freshness` / `worktree_update`: drift reports and a safe merge.
- Dashboard: worktrees, chat state (Claude Code and Codex hooks), editor holder, compile line, memory, token use.
- Unity package `com.worktreebroker.unity` 0.1.0: CompileReport, LiveStyles, LiveReload, BrokerCapture,
  EditorIdleGuard, BrokerFiles.
- Project-agnostic: project specifics live in `project.json` and `routes.json` (templates: `*.example.json`). Both are
  optional: without `routes.json` the main route is the checkout the broker sits in, on its current branch.
- `install.py` (`config`, `claude`, `claude-hooks`, `codex`, `all`) writes every config from the Python running it and
  the broker's own location, so no path is typed by hand. `Open Dashboard.cmd` finds the installer's `pythonw`, then
  `py`, then `pythonw` on PATH.
- `commit.py --untrack` stops tracking a file in the same private-index commit.
- MIT licence; Windows CI (`.github/workflows/tests.yml`, Python 3.12 and 3.13).
- A standalone player patch prototype (`live-reload/`); the project supplies the bridge's C#.
