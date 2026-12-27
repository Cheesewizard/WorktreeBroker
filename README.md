# Worktree Broker for Unity

The Worktree Broker for Unity is an MCP server, a small Unity package and a desktop dashboard. It lets AI coding chats
build, run, test and look at a Unity game on their own, and share **one** open Unity editor without getting in each
other's way. It works for one long-running chat in the main checkout, for several chats there at once, and for chats that
each have their own git worktree. Only the main checkout opens Unity. A chat in another worktree gets a narrow, locked set
of tools that check and show its work in that editor, and nothing it does there writes to the main checkout's files.

Status: 0.2.0 is the latest release. This page describes `main`, which is ahead of it; the [changelog](CHANGELOG.md) lists
what is unreleased. Tested on Windows 11 with Unity 6000.4. Expect rough edges on other setups.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img alt="The dashboard's Overview page: three status cells, the AI chats with their states, recent calls, the shared editor and the machine's memory" src="docs/images/dashboard-light.png">
</picture>

## Who it's for

It's for a developer who works on one Unity project with Claude Code or Codex, in any of these ways:

- **One long chat in the main checkout.** The chat builds the game, starts players, drives them, takes screenshots and
  commits, for hours or overnight. Changed C# can run in the last build without the editor, which is only taken for the
  few minutes a real build runs. The broker looks after what a long run leaves behind: it stops players when the turn
  ends or they sit idle, limits how many builds and screenshots are kept, refuses builds when the drive is nearly full,
  and reconnects to Unity when the connection breaks.
- **Several chats in the main checkout.** They also take turns with the editor and share one build queue, and a chat is
  stopped from committing another's unfinished edits (Claude Code chats' edits only; Codex's aren't recorded).
- **Several chats, each in its own git worktree.** They also see their UI changes in the one open editor. A Unity 6 editor
  often needs 2-3 GB plus most of a gigabyte per asset import worker, and a fresh worktree's first import is slow, so one
  editor per worktree can exhaust a 32 GB machine.

You can start with one chat and add more later: the setup is the same.

### What it's good for

- **Testing in a real player.** `preview_start` opens a cached development build in seconds and says which files have
  changed since it was built. `player_command` runs Unity Pipeline commands inside it (clicks, keys, C#, the project's own
  commands) and `player_capture` takes a screenshot. Several can run at once, and none of it takes the editor. It needs
  `com.unity.pipeline` and a preview build set up in `project.json`. See [Players](docs/players.md).
- **Changed C# without a new build.** `player_start` without `executable` compiles the C# on disk with Unity's own compiler
  and starts it in a copy of the last development build, usually up and running within a minute, without the editor.
  `preview_start` does the same with its cached preview. The result lists changed assets the player doesn't show. It
  needs a Mono development build and a `code_swap` section in `project.json`. See [Code swap](docs/code-swap.md).
- **Queued player builds.** `build_player` queues a player build in the main editor. Each request is its own file, so two
  chats can't overwrite each other's, and the editor builds them one at a time while it is idle. Each session keeps up to
  five builds across players and previews. With code swap on, a development build that only C# asks for is turned down
  unless the chat gives a `reason`. See [Player builds](docs/builds.md).
- **Live UI reloads from a worktree.** A worktree chat edits a `.uss` stylesheet, or the body of a C# view method tagged
  `[MethodReload]`, then calls `ui_live_reload`. The running game in the main editor picks up the change in memory and the
  chat gets a screenshot back, usually in 0.25 to 2 seconds of editor time. `ui_revert` undoes it. The main checkout's
  files are never written.
- **Captures.** `ui_capture` renders the game's UI at any resolution while the editor is unfocused or the desktop is
  locked. It can crop to a region or a named element, or return only the layout facts (bounds, classes, fonts, text),
  which costs far fewer tokens than a full image.
- **An editor lease for multi-step work.** Each editor call takes a lock. `editor_lease` holds the editor for a sequence
  (enter Play mode, step frames, capture, exit), so another chat's call can't land halfway through. It runs out on its own
  when idle. After a successful capture there is a 30-second idle grace period, or pass `release_editor: true` to
  `ui_capture` to release immediately after the last shot.
- **Verify and compile checks without a second editor.** `verify` runs your configured checks (for example a compile of
  every assembly against Unity's DLLs, or `dotnet test`) on a worktree, two at a time across the machine, and returns
  parsed errors. `editor_compile_status` reports the main editor's last compile and names the broken files. You supply the
  checks: the broker runs them and parses their output.
- **Safe commits in a shared checkout.** `commit_paths` (or `python commit.py -m "..." -- <paths>`) commits only the
  paths you name, through a private index, one commit at a time per checkout. Another chat's staged files are never swept
  in, and a file that another Claude Code chat has edited since its last commit is refused, naming that chat. It never pushes.
- **The integrate preview.** `integrate` merges several worktrees' saved state onto main using git objects only (no
  checkout, no index, no branch is moved) and reports conflicts. `ui_live_reload` with `integration` then shows the
  combined UI in the main editor.
- **Worktree drift.** `worktree_freshness` says how far a worktree is behind main and whether its changes overlap main's
  uncommitted work. `worktree_update` does a safe merge or refuses.
- **The dashboard.** A Tk window shows every worktree, which chat is running or waiting for you, who holds the editor,
  the last compile, live CPU, memory and GPU graphs, Unity and player memory, and the tokens Claude Code and ChatGPT
  (Codex) use per project and chat, read from their local records. Light, dark, or matching Windows. See [The dashboard](docs/dashboard.md).

### What it's NOT good for

- **A chat that only makes a few editor calls.** If you use one chat, never build or run players, and don't need the commit
  or cleanup tools, Unity's own MCP server is simpler. The broker adds setup and a process per chat for what it does.
- **Projects that aren't Unity.** Everything is built around a Unity editor, Unity MCP and Unity's Pipeline package.
- **macOS and Linux.** It's Windows only for now: `msvcrt` file locks, `NtQuerySystemInformation`, `taskkill`, Win32 window
  APIs and pywin32 counters.
- **Big scene, prefab or asset edits from a worktree.** Only two things reach the running editor live: stylesheets that
  already exist in the main project, and bodies of already-tagged C# methods reloaded through Pipeline. New files, new
  fields, signature changes, UXML, scenes, prefabs and imported assets need a normal import or compile in the main
  checkout, which means merging the worktree's branch first.
- **Two editors in Play mode at once.** There is one editor, and one chat at a time drives Play mode (through the lease).
  For networked play, test with built players instead (the `player` route can run one).
- **Worktree changes only reach the main editor through the broker's routes.** Those are live reload, captures, `verify`
  (which runs outside the editor), sync snapshots and the integrate preview. Everything else reaches it the normal way:
  merged into the main checkout's development branch. A worktree chat has no general editor control; only the main
  checkout's chat gets the full Unity MCP tool set.
- **A Unity project in a subfolder of the repository.** `Assets` has to be at the repository root.

## Requirements

- Windows 10 or 11.
- Python 3.12 or later (3.13 tested) with `pip install -r requirements.txt` (`mcp` 1.29, `pillow`, `psutil`, `websockets`, `pywin32`).
- git 2.26 or later, and [uv](https://docs.astral.sh/uv/) for `uvx`, which starts Unity's MCP server (`mcpforunityserver==10.3.0`).
- Unity 6 (tested on 6000.4) with the Unity project at the repository root, the `com.coplaydev.unity-mcp` package (keep
  it matching the pinned server) and this repository's `unity-package/` (`com.philipigo.worktreebroker`).
- Optional: `com.unity.pipeline` (0.10.0-exp.1 or later; 1.0.0 tested) for C# view reload and the player tools. Without
  it, only stylesheets reload and `player_*` has nothing to talk to.
- An MCP client: Claude Code or Codex. Other MCP clients can call the tools, but chat state on the dashboard comes from
  Claude Code and Codex hooks.

## Quick start

Every path below comes from your own machine: `install.py` writes the configs from the Python that runs it and from
where this folder sits, and never needs editing by hand. Run it with the Python you installed `requirements.txt` into.

1. Get this folder and run `python -m pip install -r requirements.txt`. Two layouts work:
   - **Inside the game** (simplest): a submodule in the game's main checkout,
     `git submodule add https://github.com/Cheesewizard/WorktreeBroker.git tools/WorktreeBroker`. The broker treats the
     superproject (your game) as the project, and broker changes are committed inside the submodule.
   - **Standalone** (the broker in its own clone outside the game, handy when you work on the broker itself; one
     clone serves one game): clone it anywhere, for
     example `C:/Tools/WorktreeBroker`. It can't guess the project from where it sits, so step 3 needs `--project`.
2. Add the Unity package to `Packages/manifest.json`: `"com.philipigo.worktreebroker": "file:../tools/WorktreeBroker/unity-package"`
   inside the game, or the absolute path for a standalone clone (`"file:C:/Tools/WorktreeBroker/unity-package"`). See
   `unity-package/README.md`.
3. `python install.py config` (standalone: `python install.py config --project <your game's main checkout>`). It writes
   `routes.json` (the main route, pinned to the branch the game is on now) and a minimal `project.json`, and keeps files
   that already exist. Inside the game both are optional: without `routes.json` the broker works out the same main route
   by itself, and without `project.json` it runs with defaults. A standalone clone needs `routes.json`.
4. Register the broker with your chats. Both commands point at this folder's `broker.py`, so every worktree of the
   game runs the same broker code:
   - Claude Code: `python install.py claude` writes the broker into the main checkout's `.mcp.json`, the hook that
     refuses direct Unity MCP calls into `.claude/settings.json`, and the `worktree-broker` skill (how to hold the
     editor and players only while in use, and how to resolve refusals, leases and shared-file commits) into
     `.claude/skills/`. Only the broker's own entries are replaced. Any MCP client also gets a short version of those
     rules from the broker's MCP `instructions` at connect.
   - Codex: `python install.py codex` writes each worktree's `.codex/config.toml` (broker on, direct Unity MCP off),
     keeping any that exist, and the `worktree-broker` skill into `~/.codex/skills/`.
5. Open the main checkout in Unity, then start a chat (or reopen a running one) and call `worktree_capabilities`. It
   says which route the chat is on and how to check its work there.
6. Optional: `python install.py claude-hooks` prints the Claude Code hooks that give the dashboard each chat's state
   (`--write` merges them into `~/.claude/settings.json` and keeps a `.bak` copy). Then double-click
   `Open Dashboard.cmd`: it uses the `pythonw` next to the Python that ran the installer, then the `py` launcher, then
   `pythonw` on PATH.
7. Optional, to test in players: set `preview.executable` ([Parallel UI previews](docs/players.md#parallel-ui-previews)) and
   `code_swap.roots` ([Code swap](docs/code-swap.md#settings)) in `project.json`. Code swap is off without its section.
8. Optional: add your own `verify` checks to `project.json` ([Bring your own compile check](docs/checks-and-git.md#bring-your-own-compile-check), and
   `project.example.json`).

[Setup and configuration](docs/configuration.md) has the details, [Reference](docs/reference.md#token-cost) says what
the broker costs each chat in context, and "Known limitations" below lists what isn't done yet.

## How to use it

You talk to your chat as usual; it calls the broker's tools. `worktree_capabilities` tells it what it can do where it is,
and the `worktree-broker` skill teaches it the rest. Things you can ask for:

| You say | What the chat does |
| --- | --- |
| "Open a preview and check the inventory screen" | `preview_start`, then `player_command` to get there and `player_capture` to look. It reads `contents` first, to see whether the build has the change you mean. |
| "Test the code you just changed" | `player_start` without `executable`: the C# on disk, in the last build. After another edit, `player_stop` and the same again. |
| "Make a new build with the new art and test it" | `preview_start` with `refresh`, `build_status` until it's done, then `preview_start` again. The editor has to be out of Play mode. |
| "Keep improving this overnight" | The same in a loop. Players stop by themselves, old builds and screenshots are deleted, and nothing waits for a click from the broker. |
| "Enter Play mode in the editor and step through it" | `editor_lease`, the editor calls, then `editor_release`. |
| "Commit your work" | `commit_paths` with only its own files. Pushing is never done by the broker. |
| "Show me this worktree's UI in the game" | `ui_live_reload` (from a worktree, with the main editor in Play mode). |

**One long chat.** Start it in the main checkout and leave it open. You don't need worktrees, a lease for single calls, or
the dashboard. Set `preview.executable` and `code_swap` in `project.json` once (step 7 above), so the chat can test without
the editor. Changed C# then reaches a player the next time one starts. Changed assets, scenes, prefabs, packages and
serialized fields need a new build.

**Adding a second chat.** Just start it. In the same checkout both chats see each other's files at once; when they edit
the same file, each commits only its own lines ([how](docs/checks-and-git.md#another-chats-edits-in-the-same-file)). Give a
chat its own git worktree when its changes should stay apart until you merge them.

**What cleans itself up.** Players stop when the chat's turn ends or after 10 idle minutes. Each session keeps up to 5
builds, and 2 code swaps are kept in all. The newest 500 screenshots are kept (up to 1 GB), and other run data for days
([what is kept](docs/shared-editor.md#activity-log-and-the-editor-guard)). A file named `KEEP` in a build's folder makes
that build the last to go, but doesn't protect it for good: copy releases and screenshots you need for longer elsewhere.

**After updating the broker.** A running broker keeps its old code. It tells its chat so, and `broker_status` lists every
outdated one. Reconnect the broker in that chat (Claude Code: `/mcp`). If `broker_status` still lists it afterwards, close
the chat and open it again.

## The problem it solves

A long chat that tests its own work needs builds, players and the editor, and leaves something behind each time. Several
chats need all of that at once. With git worktrees they don't overwrite each other's files, but the obvious way to let
each chat check its work in Unity, one editor per worktree, doesn't last: each editor costs gigabytes of memory and a slow
first import.

The broker keeps **one** editor (the main checkout named in `routes.json`) and gives every chat a safe, narrow way
to use it:

| Problem | What the broker does |
| --- | --- |
| Too many Unity editors | Only the main checkout opens Unity. Worktree chats get tools instead of an editor. |
| Calls going to the wrong editor | Every editor call is pinned to the main checkout's exact `Assets` path, and the checkout must be on its configured development branch. |
| Testing blocks the editor | Chats test in standalone players from a shared build cache, several at a time. |
| Every C# change needs a build that takes minutes | `player_start` runs the C# on disk in the last development build, without the editor. |
| Long runs fill the disk and leave players running | Players stop with the turn or when idle; builds, screenshots and run data have limits, checked every hour. |
| Two chats driving the editor at once | Editor calls take a shared lock, so one chat's calls never land in the middle of another's. |
| Worktrees can't see their UI changes | `ui_live_reload` applies a worktree's stylesheets and view code to the running game and returns a screenshot, in well under a second of editor time. The main checkout's files are never written. |
| Sharing unfinished work between worktrees | `sync_publish` / `sync_preview` snapshot saved edits and preview a three-way merge without touching either checkout or its git index. |
| Seeing several worktrees' UI at once | `integrate` merges many worktrees' saved state onto main in git objects only; `ui_live_reload` with `integration` shows the combined result. |
| Running a bot match from a worktree | `bot_start` / `bot_status` run and watch a standalone player with memory checks. |
| Knowing what all the chats and windows are doing | A live dashboard lists worktrees, AI chat state, Unity windows and memory. |

## How it is wired

The broker is an MCP server (`broker.py`). Each worktree's Codex config (`.codex/config.toml`) starts it with
`--worktree <path>` and turns direct Unity MCP **off** for that worktree, so the broker is the only way in. What a
session can do depends on its **route** (`routes.json`):

| Route | Worktree | Tools |
| --- | --- | --- |
| `editor` (`main`) | The main checkout named in `routes.json` | Every Unity MCP tool (pinned and locked), plus the shared tools below. |
| `source` | Any other worktree of the project (registered or not) | The shared tools below, plus `worktree_freshness` and `worktree_update`. No other editor control. |
| `player` | A worktree with a player route | `bot_start`, `bot_status`, `preview_patch`, plus the tools every route has. |

- **Every route:** `broker_status`, `worktree_capabilities`, `worktree_target`, `sync_publish`, `sync_list`, `sync_preview`,
  `integrate`, `integrate_status`, `integrate_list`, `build_player`, `build_status`, `build_list`, `build_withdraw`,
  `preview_start`, `player_start`, `player_command`, `player_capture`, `player_list`, `player_log`, `player_stop`.
- **Editor and source routes:** `ui_live_reload`, `ui_revert`, `ui_capture`, `editor_lease`, `editor_release`,
  `editor_compile_status`, `verify`, `verify_status`, `commit_paths`.

Start any session by calling `worktree_capabilities`: it says which route you're on and how to verify your work there.

## Documentation

| Page | What's in it |
| --- | --- |
| [Setup and configuration](docs/configuration.md) | Setup details, `routes.json`, `project.json` and every key, the editor package's exchange files |
| [UI live reload and captures](docs/live-reload.md) | `ui_live_reload`, `ui_revert`, `ui_capture`, what a view needs for C# reload, cheaper capture views |
| [The shared editor](docs/shared-editor.md) | Pinning, the lock and time limits, the editor lease, compile status, the activity log, the idle Play mode guard |
| [Checks and git tools](docs/checks-and-git.md) | `verify` and bringing your own compile check, worktree drift, `commit_paths`, `integrate`, sync snapshots |
| [The dashboard](docs/dashboard.md) | Pages, chat states, the editor line, machine headroom, the Usage page |
| [Code swap](docs/code-swap.md) | Running changed C# in the last build, in seconds, and which builds are turned down |
| [Players](docs/players.md) | The player route (`bot_start`, `bot_status`, `preview_patch`), and driving a development build through Unity Pipeline (`player_start`, `player_command`, presets) |
| [Player builds](docs/builds.md) | The build queue: `build_player`, `build_status`, `build_list`, `build_withdraw`, and the project's `[BuildHandler]` hook |
| [Reference](docs/reference.md) | Token cost, tool annotations, troubleshooting, every file |
| [Unity package](unity-package/README.md) | The editor side: install, parts, Pipeline toggles |
| [Standalone player patch](live-reload/README.md) | The prototype player patcher and its bridge |

## Known limitations

- Every chat's broker on the main route starts its own Unity MCP server through `uvx`: about 300 MB per chat, counting uv
  and the Python helpers. Sharing one server over HTTP is possible (the server supports `--transport http`) but isn't
  done yet.
- Windows only: file locks use `msvcrt`, the process table uses `NtQuerySystemInformation`, hung children are ended with
  `taskkill`, and the dashboard uses Win32 window APIs and pywin32 counters. A port needs a replacement for each.
- The Unity project must be at the repository root (`Assets` at the top). A project in a subfolder is refused with a
  message.
- Live reload covers stylesheets that already exist in the main project and bodies of `[MethodReload]` methods already
  compiled into the main editor. Everything else a worktree changes reaches the main editor only once it is merged into
  the main checkout.
- Code swap covers C# in Mono development builds only. Changed assets, packages, serialized fields or assembly references,
  and IL2CPP players, need a real build ([the full list](docs/code-swap.md#when-a-build-is-still-right)).
- `verify` runs checks you configure. The broker ships no compile check of its own (see [Bring your own compile check](docs/checks-and-git.md#bring-your-own-compile-check)).
- The test suite (`python -m pytest`, also run on GitHub for Python 3.12 and 3.13) uses throwaway folders and stand-ins for
  Unity. It covers commits and the edit guard, builds, code swap's file handling, players, cleanup, the dashboard's
  machine readings, the Unity connection, `integrate` and `install.py`. Nothing in it runs Unity, so the C# package,
  live reload and compiling a code swap are only tested by hand. `verify`, `worktree_update` and the sync snapshots have
  no tests of their own yet.
