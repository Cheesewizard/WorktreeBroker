# Players

Part of [Worktree Broker for Unity](../README.md).

There are two ways to run a built player from a worktree. Bot matches use the player route. Driving a development
build uses Unity Pipeline's runtime server, and works on every route.

## Automatic window placement

On Windows the broker places new windowed players in a 2×2 grid shared by sessions. The default is the secondary
monitor first, then other monitors. Select **Machine → Player windows · 2×2** in the dashboard to choose primary,
secondary, a specific display or Off. Clear **Use other monitors when full** to limit placement to one screen.
Settings are saved locally in `.runs/player-layout.json` and apply on the next launch. On a single display, choose
Primary to enable tiling. If all allowed slots are taken the new window keeps its normal launch position.

Slots fill left to right, top to bottom. Closing a player releases its slot without moving other windows. The
broker fits a 16:9 game view inside each quadrant, accounting for scaling, borders and the taskbar. This can
change capture dimensions. Choose Off before tests that require exact pixel dimensions. Explicit fullscreen
and headless launches skip placement. Moving a player or using Alt+Enter after placement does not retile it.
The run folder's `window.json` records the display and slot, or why placement was skipped.

## Bot matches (player route)

`bot_start` launches the prepared player configured in `routes.json`, using `project.json` `player.executable` with its
configured arguments, for an automated match. It first checks for at
least 2 GiB of free RAM and 4 GiB of commit headroom, and that no match is already running for this worktree. With a
`startup_patch`, it applies the configured C# and PNG once the first bot turn starts. `bot_status` returns the run, the
process state and the last log lines. `preview_patch` applies one C# + PNG patch to a running preview (one per run).
Runs and logs are under `.runs/<route>/`. To keep a match running after the chat ends, run
`python broker.py --worktree <path> --start-bot` from a terminal.

The patch receiver is a prototype (`live-reload/`): one fixed entry point and one patch per run. `PreparePlayer.cs`
takes the hook and the bridge's source from `project.json`; `live-reload/README.md` shows the shape of a bridge.
The Pipeline tools below are the newer, general way to drive a running build. Pipeline's own method reload can also push
`[MethodReload]` edits into a development player.

## Driving a development player (Unity Pipeline)

Seven tools start, command, capture, list, read and stop a player through Unity Pipeline's runtime server:
`preview_start`, `player_start`, `player_command`, `player_capture`, `player_list`, `player_log` and `player_stop`. They
are on every route (main editor, source and player). Building the player is done with `build_player` ([Player builds](builds.md)).

### Requirements

- `com.unity.pipeline` 1.0.0 in the project (0.10 also worked).
- A **development** build made with Project Settings > Pipeline > Runtime **Enable in Development & Profiled Builds**
  turned on. A release build carries no server, and `player_start` says so if the server doesn't appear.

### Example sequence

1. `build_player` with `output` set to the player's file name alone (`MyGame.exe`) and `development: true`. Wait for `done`,
   then use the `output` path from the result.
2. `player_start` with `executable` set to that path and `preset: "dev-solo"` (a preset from `project.json`, see below).
   It returns a `run_id`.
3. `player_command` with `command: "runtime status"` and the `run_id`, to check the player is up.
4. `player_command` with one of the project's own commands, for example `command: "<group> <name>"` with its
   `parameters`. `command: "pipeline commands"` lists every command the player has.
5. `player_stop` with the `run_id`. It sends `runtime quit`.

### Commands

`player_command` takes `command` as `"group name"`, `parameters` (an object, by parameter name), an optional `run_id`
and an optional `timeout` in seconds, from 1 to 120 (default 60). The reply is
Pipeline's, with the `run_id` and `command` added.

Without `run_id`, `player_command`, `player_log` and `player_stop` use the newest running non-preview player that this
chat's broker started, never another chat's. If it started none, the call fails, lists the running run IDs and asks for
`run_id`. Previews always need their `run_id`.

Pipeline's own commands:

- `runtime status`
- `runtime simulate_pointer` with `x` and `y` (counted from the bottom-left)
- `runtime simulate_key`
- `console get`
- `script eval` (runs C# inside the player)
- `runtime quit`
- `pipeline commands` (lists every command, the project's included)

The project's own commands are static methods tagged `[CliGroupCommand(group, description)]` from
`Unity.Pipeline.Attributes`. Pipeline finds them by reflection in the player. Put them in an assembly whose
`defineConstraints` carry both `UNITY_EDITOR || ENABLE_PROFILER` and `UNITY_EDITOR || ENABLE_RUNTIME_PIPELINE_DEV`, so
release builds leave them out. The broker only carries the commands. What they do is the project's business.

### Parallel UI previews

Use `preview_start` for work that can run in a development player, especially when `broker_status` shows
another session has the editor. It launches a fresh process from the latest successful preview build.
Each process has its own run ID and can be driven through `player_command` and captured with `player_capture`.
Always pass the run ID returned by `preview_start`.
For a task that can use either target, pass `standalone_ok: true` to `editor_lease`. On contention it returns
`leased: false` and the standalone preview or its queued build ID. Editor-only tasks use an ordinary lease.

If the cache is empty, the tool returns a queued build ID. Concurrent requests share that build. Check
`build_status` and call `preview_start` again after it succeeds. A cold build or a refresh still needs Main
Unity idle in Edit mode. An existing preview stays usable while a refresh is queued or building.
Preview binaries live under `Builds/Previews/<build id>~<session>` and count toward the creating session's build limit ([Where builds go](builds.md#where-builds-go)). Unity rejects build outputs inside `Library`,
where the build queue stores its request and result files.
Use `preview_start {"refresh": true}` to request an updated build from the saved files in Main and use the
returned build ID to check when it is available.

Projects opt in with `preview.executable` in `project.json`. The project's build handler can use that
dedicated executable name to choose its scene and payload. The `preview` section also accepts an optional
`preset`, launch `arguments` and `seed_files` (filename to project-relative fixture path, copied into each
run's directory) and `env`. For example, a project can set `MYGAME_PREVIEW=1` and `MYGAME_PREVIEW_DATA` to `{run}`
(that run's directory) in the preview `env`, and its `MyGamePreview.exe` can then load a lighter scene, leave out large
optional payloads and load a seeded save, with each preview saving to its own copy.

Use Pipeline's `script eval` to inspect and modify runtime state and `runtime simulate_pointer` or
`runtime simulate_key` for input. A standalone capture shows the current player resolution. Use Main's
UI Audit for the full audit and its layout checks. Saved scene, asset or structural code changes need a
fresh build, and a cached build always represents the Main files used when it was built.

### Runs, ports and start-up

- `player_start` refuses to launch unless at least 2 GiB of RAM is free.
- The player writes `.unity-pipeline-runtime-port` beside its executable: `{pid, port, evalToken, ...}`. Two copies
  started from one folder overwrite that file, so the broker starts one copy per folder at a time. Once its turn comes
  and the process is started, it waits up to 90 s until the file names the process it started, then keeps the port and token in the run record.
- Several players can run at once, each on its own port from the automatic range 7900-7949.
- A run record is `.runs/players/<run_id>/run.json`. It is local only (gitignored). The token is never returned by any
  tool. The player's log is `player.log` in the same folder.
- If no Pipeline server appears within 90 s, the player keeps running and the run record says `pipeline: false`, with a
  note on how to fix it.
- The player starts outside the broker's Windows job object. It tries a breakaway start first, then WMI's
  `Win32_Process.Create`, and only then a plain start. The run record's `outlives_broker` says which one worked. A player
  that outlives the broker keeps running after the chat or the broker that started it closes.
- No editor lock or lease is used. A player is its own process and keeps ticking while unfocused.

`player_list` lists the running players (add `include_stopped` for all). `player_log` returns the last lines of a
run's log (default 40, at most 400).

### Presets

A preset is a named launch in `project.json`, under `player.presets`:

```json
"presets": {
  "dev-solo": {
    "description": "a development build you drive with player_command",
    "arguments": ["-screen-fullscreen", "0", "-screen-width", "960", "-screen-height", "540", "-port", "{free_port}"],
    "env": {}
  }
}
```

- `arguments` come first on the command line, then the `arguments` given to `player_start`.
- Values in `arguments` and `env` can use two slots: `{free_port}` (a free local TCP port) and `{run}` (the run's folder).
- The broker always adds `-logFile <run>/player.log`.
- An unknown preset is refused, and the error lists the names that exist.

The existing `player` keys (`executable`, `arguments`, `host_arguments`, `ready_marker`, `bridge_*`) still serve
`bot_start`, and nothing about them changed.

### Stopping

`player_stop` sends `runtime quit`, waits 10 s for the process to exit, and ends it if it is still running. The result's
`how` says whether it quit through Pipeline or was terminated. Call it when you are done; the watchdog is a safety net.

**Automatic stop.** `player_start` and `preview_start` also start a hidden watchdog (`python players.py --watch <run id>`),
launched outside the broker's job like the player. Every 3 s it stops the player (the same way as `player_stop`) when:

- the chat that started it **finished its turn** (its Stop, Interrupt or SessionEnd hook ran, see
  [Turn end](shared-editor.md#turn-end-frees-the-editor-and-players)) and hasn't used the player since; or
- the broker that started it has exited, which means its chat closed; or
- as a safety net for a chat that breaks without its hooks: no `player_command`/`player_capture` for the idle limit. The
  chat sets it with `idle_minutes` (1-120) on `player_start`/`preview_start`; otherwise `player.idle_minutes` in
  `project.json` (default 10; `0` turns this check off).

`keep: true` on `player_start`/`preview_start` skips the turn-end and idle stops, for a player left open for the user to
play; it still stops when its chat closes. The watchdog writes the reason to `stopped.json` in the run folder, and
`player_command` on that run quotes it. A broker adopts, at start, every running player without a live watchdog (from
an older broker, or whose watchdog died). A run has one watchdog at most: each holds a lock on `watchdog.lock` in the
run folder, and a second one started for the same run exits at once. Players from an older broker have no recorded
owner, so only the idle check applies, and because an older broker never marks use, the player's own log being written
counts as use for them.

### Security

A development build with the Pipeline toggle on runs a localhost server that executes code (`script eval`). Never give
such a build to other people. Keep the toggle off for shipped and multiplayer builds.
