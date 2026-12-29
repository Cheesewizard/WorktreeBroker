# Setup and configuration

Setup details, `routes.json`, `project.json` and the editor package's exchange files. Part of [Worktree Broker for Unity](../README.md).

## Setup

Requirements: Windows only (the broker uses msvcrt file locks, Win32 window APIs and pywin32 performance counters),
Python 3.12 or later (3.13 tested) with `requirements.txt` (`mcp`, `psutil`, `websockets`, `pywin32`), git, uv (for
`uvx`), Unity 6, the `com.coplaydev.unity-mcp` package, the broker's Unity package, and optionally `com.unity.pipeline`
(1.0.0; 0.10 also worked) for live reload, captures and the player tools.

The Unity project can be at the top of the git repository or [in a subfolder](#a-project-in-a-subfolder).

- **Unity package**: add `com.philipigo.worktreebroker` to `Packages/manifest.json` (see `unity-package/README.md`).
- **Routes** (optional): `python install.py config` writes `routes.json` from this checkout, or copy
  `routes.example.json`. The `main` route names the editor checkout and its development branch; change the branch there
  when development moves. Without `routes.json` the broker uses one main route, the repository this folder sits in,
  pinned to the branch it was on when the broker started (`broker_state.default_routes()`). Player routes need the
  file. One loader (`broker_state.routes()` / `main_route()`) reads it and gives a clear message when it is invalid or has
  no single route named `main` with `worktree` and `development_branch`.
- **Project** (optional): `python install.py config` writes a minimal `project.json`; fill in more from
  `project.example.json` (see "Project configuration" below). Without it every optional feature is off. Both real files
  (`routes.json`, `project.json`) are in `.gitignore`; only the examples are committed.
- **Chats**: `python install.py claude` (`.mcp.json` and the blocking hook in the main checkout) and
  `python install.py codex` (each worktree's `.codex/config.toml`, never overwritten; `install_worktree_defaults.py`
  does the same). For Codex chat state, `python install_session_hooks.py <worktree>`, then review the hooks once with
  `/hooks` in Codex. Reopen the chat to pick up new tools.
- **A chat that hasn't reloaded its tools**: `python broker_client.py --worktree <path> list`, or
  `python broker_client.py --worktree <path> <tool> --arguments '<json>'`.
- **Register a separately launched player** for the dashboard: `python register_player.py <PID> <worktree>`.
- **Claude Code chat state:** `python install.py claude-hooks` prints the user-level hooks for `~/.claude/settings.json`
  (`--write` merges them, keeping a `.bak`; see the dashboard section). A session started before they were added appears
  after its next event.

## Installing, step by step

The [quick start](../README.md#quick-start) in full, with the other layouts and what each command writes.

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
3. `python install.py config` (standalone: `python install.py config --project <your game's main checkout>`, or the Unity project's folder in it). It writes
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
7. Optional, to test in players: set `preview.executable` ([Parallel UI previews](players.md#parallel-ui-previews)) and
   `code_swap.roots` ([Code swap](code-swap.md#settings)) in `project.json`. Code swap is off without its section.
8. Optional: add your own `verify` checks to `project.json` ([Bring your own compile check](checks-and-git.md#bring-your-own-compile-check), and
   `project.example.json`).

## A project in a subfolder

If `Assets` isn't at the top of the repository (`client/MyGame/Assets`, say, beside a `server` folder), `project.json` names
the Unity project's folder:

```json
"project_path": "client/MyGame"
```

`python install.py config` finds the folder and writes this for a new install. With several Unity projects in the
repository, pass the one to use: `--project <repository>/client/MyGame`. It never changes a `project.json` that exists, but
prints the line to add. Reopen running chats after changing it.

- **Two roots.** Git's side works on the whole repository: worktrees, `commit_paths`, `worktree_update` and drift
  warnings, so files outside the Unity project are covered too. Unity's side works in the project's folder: the editor,
  `Library`, builds, code swap and live reload.
- **Paths.** The broker prints paths from the repository's top, as git does (`client/MyGame/Assets/A.cs`). `sync_publish`,
  `sync_preview` and `ui_live_reload` also take `Assets/A.cs`. `commit_paths` needs the full path.
- **Settings.** `code_swap.roots`, `builds.folder` and `preview.seed_files` start at the Unity project; everything in
  `routes.json`, `integrate.extra_paths` and the folder `verify` steps run in start at the repository's top. A step can name the project with
  `{project}`.
- **Packages outside the project.** A package the manifest loads from elsewhere in the repository (`file:../../../shared`)
  isn't part of `integrate` unless `integrate.extra_paths` lists it, and a change to it isn't noticed by code swap or a
  build's `contents`.
- `.mcp.json`, `.claude` and `.codex` go to the repository's top, so open chats there.
- The path to the broker's Unity package in `Packages/manifest.json` is relative to that `Packages` folder: as a submodule in
  `tools/WorktreeBroker`, `client/MyGame` needs `file:../../../tools/WorktreeBroker/unity-package`.

Why a setting, and not a search at every start: the editor, hooks and dashboard all need the same answer quickly, and a
repository can hold several projects.

## Project configuration

The broker knows nothing about any particular game. Two files next to `broker.py` describe the project, and a feature
whose section is missing switches itself off ("not configured") instead of failing.

**`routes.json`** (optional; template: `routes.example.json`; `python install.py config` writes one) lists the worktrees the broker serves. Without it, the main route is the repository this folder sits in, on its current branch. The route with a
`development_branch` is the main checkout: its `worktree` is the repository (default: the checkout this folder sits in,
for example `<repo>/tools/WorktreeBroker` as a submodule; a standalone clone has no default and needs routes.json), and its
editor is the one every chat shares.

**`project.json`** (template: `project.example.json`) holds what differs between Unity projects:

| Key | Used by | Meaning |
| --- | --- | --- |
| `name` | dashboard, tool texts, hooks | What the project is called (default: the repository's folder name). Token usage counts transcripts whose folder or cwd contains the repository's folder name. |
| `project_path` (optional) | everything that touches Unity's files | The Unity project's folder inside the repository, for example `client/MyGame`. Leave it out when `Assets` is at the top. See [A project in a subfolder](#a-project-in-a-subfolder). |
| `mcp_server` | `install_worktree_defaults.py`, `block_direct_unity.py` | The broker's MCP server name as registered in `.mcp.json` / `.codex/config.toml` (default `unity_broker`). Tools appear as `mcp__<name>__<tool>`. |
| `editor.capture` (optional) | `ui_live_reload`, `ui_capture` | C# run in the editor (`script eval`) to save a PNG of the running game at `{path}`, `{width}` x `{height}`. Optionally also writes `layout/<capture>.json` beside it for the element and region views. Default: the package's `BrokerCapture.ForBroker`. Override only if the game isn't a single `UIDocument` over `Camera.main`. |
| `editor.style_apply`, `editor.style_revert` (optional) | `ui_live_reload` `styles`, `ui_revert` | C# that swaps the stylesheet at `{asset}` for the saved text in `{file}` in memory, and puts every swapped sheet back. Defaults: the package's `LiveStyles.Apply` and `LiveStyles.RevertAll`. Override only to use your own style code. |
| `unity_mcp` | the editor route, `install_worktree_defaults.py`, `block_direct_unity.py` | `server`: the uvx package spec that pins Unity's MCP server (default `mcpforunityserver==10.3.0`; keep it matching the `com.coplaydev.unity-mcp` package in the project). `uvx`: path to uvx if it isn't on PATH (otherwise PATH, then `~/.local/bin`, are searched). `direct_server` (default `unityMCP`): the name of the direct Unity MCP server that `block_direct_unity.py` blocks and `install_worktree_defaults.py` switches off for Codex. The upstream server gets the proxy, certificate and `UV_*` environment variables. `tools`: which Unity MCP tools chats see: `"lean"` (default: `execute_code`, `read_console`, `refresh_unity`, `manage_editor`, `manage_scene`, `find_gameobjects`, `run_tests`, `get_test_job`, `unity_reflect`, `validate_script`), `"all"`, or a list. Unlisted tools still work if called by name. |
| `preview` (optional) | `preview_start` | `executable`: the preview player's file name, for example `MyGamePreview.exe`; without it there are no previews. `preset`, `arguments`, `env` and `seed_files`: how it is launched. See [Parallel UI previews](players.md#parallel-ui-previews). |
| `code_swap` (optional) | `player_start` without `executable`, `preview_start`, and which builds are turned down | `roots`: the folders whose assembly definitions are the project's own code. `editors`: Unity's install folder, if it isn't the usual one. Without this section code swap is off. See [Code swap](code-swap.md#settings). |
| `lease_idle_minutes` | editor lease | Minutes without an editor call (and none running) after which a lease lapses. Default 5. |
| `builds` (optional) | `build_player`, `preview_start`, housekeeping | `folder`: where managed builds go (absolute, or relative to the Unity project; default `Builds`). `keep`: the number of unmarked builds per session across `Previews/` and `Players/` (default 1). `delete_on_session_end`: remove remaining unmarked builds when the session closes (default true). A `KEEP` file exempts a build from both rules. `min_free_gb`: refuse a build while its drive has less free than this (default 10, `0` = no check). See [Where builds go](builds.md#where-builds-go). |
| `commit.staged_deletion` (optional) | `commit_paths`, `commit.py` | What a commit does with a file you name that is staged as deleted but still on disk: `"keep"` (default) commits it as it is on disk and says so, `"refuse"` commits nothing until you confirm the removal with `--untrack`. See [Commits that can't race](checks-and-git.md#commits-that-cant-race-commit_paths-commitpy). |
| `integrate.extra_paths` | `integrate` | Folders beyond `Assets`, `Packages` and `ProjectSettings` that an integrate tree needs, for example a compile-check script and test projects. |
| `verify.checks` | `verify` | Named checks, each a list of `steps` (`command`, optional `env`, `requires`, `filter_args`), an optional `parser` (`unity-compile-check`, `dotnet-test` or `lines`), `runs_first` (checks reported before it) and `"slot": false` for fast checks that skip the machine-wide queue. `verify.default` names the default check. |
| `player` | `bot_start`, `register_player.py`, `live-reload/`, `player_start` (`presets`) | The standalone player: `executable`, launch `arguments` and `host_arguments` (`{port}` from the route), the log line that means it's ready (`ready_marker`), and for the standalone patch prototype `bridge_source`, `references`, `hook` and `bridge_assembly`. `presets` is a map of named launches (`{"<name>": {"description", "arguments", "env"}}`) for `player_start`, with the `{free_port}` and `{run}` slots; see [Driving a development player](players.md#driving-a-development-player-unity-pipeline). `idle_minutes` (default 10, `0` = off): stop a broker-started player after this long without a broker call ([Stopping](players.md#stopping)). `keep_captures` (default 500) and `max_captures_gb` (default 1): how many `player_capture` screenshots housekeeping keeps, whichever limit is reached first. |
| `process_names.players` | dashboard performance page | Executable names counted as players of this project. |

Templates fill `{name}` slots by plain text replacement, so C# braces in snippets need no escaping. Command slots:
`{main}` the main checkout, `{worktree}` the worktree being checked, `{main_project}` and `{project}` the Unity project's folder in each, `{work}` its `.runs/verify/...` folder,
`{filter}` the test filter, `{broker}` this folder.

**Editor side.** The scripts that run inside Unity ship in `unity-package/` (`com.philipigo.worktreebroker`; see its
`README.md`). Without the package the features below have nothing to show.

- `CompileReport`: writes each compile's result after every compile (`editor_compile_status`, the dashboard's compile line).
- `LiveStyles`: applies and reverts stylesheets in memory for `ui_live_reload` and `ui_revert`.
- `LiveReload` (runtime): reruns `[MethodReload]` rebuild methods on views that called `LiveReload.Track(this)`.
- `BrokerCapture`: renders the capture and writes the layout facts.
- `EditorIdleGuard`: stops Play mode left unused.
- `BuildQueue`: builds the player requests queued by `build_player`, one at a time while the editor is idle. Its hook is
  the project's one `[BuildHandler]` method, see [Player builds](builds.md).
- `BrokerFiles`: the exchange folder, `<project>/Library/WorktreeBroker/`.

The editor and the broker exchange these files in `<project>/Library/WorktreeBroker/`:

- `compile-status.json` (written by the editor) after every compile:
  `{"time": <unix seconds>, "ok": bool, "errors": [{"file", "line", "message", "assembly"}]}`, with `file`
  relative to the project root.
- `editor-guard.jsonl` (written by the editor): the idle Play mode guard's actions, for the dashboard.
- `editor-last-activity` (written by the broker): the guard reads it.
- `builds/<id>.request.json` (written by the broker, through a `.tmp` file renamed into place): a queued player build.
- `builds/<id>.building.json` (renamed by the editor): the build that is running now.
- `builds/<id>.result.json` (written by the editor): the build's result, read by `build_status`. See
  [Player builds](builds.md#the-exchange-files).

`.runs/activity.jsonl` and the other broker-only files stay in the broker's own `.runs/` folder. `ui_live_reload` needs
`com.unity.pipeline` and `[MethodReload]`-tagged rebuild methods. The `editor` section of `project.json` is optional;
the package supplies the capture and style hooks.
