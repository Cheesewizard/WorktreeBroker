# How it works

What each part does, which tools a chat gets and where the limits are. Part of [Worktree Broker for Unity](../README.md).

## Why one editor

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

## Routes and tools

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

## What each part does

- **Testing in a real player.** `preview_start` opens a cached development build in seconds and says which files have
  changed since it was built. `player_command` runs Unity Pipeline commands inside it (clicks, keys, C#, the project's own
  commands) and `player_capture` takes a screenshot. Several can run at once, and none of it takes the editor. It needs
  `com.unity.pipeline` and a preview build set up in `project.json`. See [Players](players.md).
- **Changed C# without a new build.** `player_start` without `executable` compiles the C# on disk with Unity's own compiler
  and starts it in a copy of the last development build, usually up and running within a minute, without the editor.
  `preview_start` does the same with its cached preview. The result lists changed assets the player doesn't show. It
  needs a Mono development build and a `code_swap` section in `project.json`. See [Code swap](code-swap.md).
- **Queued player builds.** `build_player` queues a player build in the main editor. Each request is its own file, so two
  chats can't overwrite each other's, and the editor builds them one at a time while it is idle. Each session keeps up to
  five builds across players and previews. With code swap on, a development build that only C# asks for is turned down
  unless the chat gives a `reason`. See [Player builds](builds.md).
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
  (Codex) use per project and chat, read from their local records. Light, dark, or matching Windows. See [The dashboard](dashboard.md).

## What it isn't for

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
  and IL2CPP players, need a real build ([the full list](code-swap.md#when-a-build-is-still-right)).
- `verify` runs checks you configure. The broker ships no compile check of its own (see [Bring your own compile check](checks-and-git.md#bring-your-own-compile-check)).
- The test suite (`python -m pytest`, also run on GitHub for Python 3.12 and 3.13) uses throwaway folders and stand-ins for
  Unity. It covers commits and the edit guard, builds, code swap's file handling, players, cleanup, the dashboard's
  machine readings, the Unity connection, `integrate` and `install.py`. Nothing in it runs Unity, so the C# package,
  live reload and compiling a code swap are only tested by hand. `verify`, `worktree_update` and the sync snapshots have
  no tests of their own yet.
