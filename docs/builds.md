# Player builds (build queue)

Part of [Worktree Broker for Unity](../README.md).

The build queue lets any chat ask for a player build without opening Unity itself. The main checkout's editor builds the
requests, one at a time, and the chat gets the result back. It is available on the editor route and on every source
(worktree) route. The player route doesn't have these tools.

## What it is and why

A player build takes minutes, and only one editor can build. Each request is its own file, so two chats asking at once
can't overwrite each other's request. A single shared request file did lose one of two requests in practice.

The editor picks up the oldest request while it is idle: not in Play mode, not compiling and not already building. It
refreshes the asset database and waits for two quiet polls in a row before it starts, then builds from the main
checkout's files as they are on disk. A worktree's own edits are not included, so merge them into the development branch
first.

Builds that you want to drive afterwards use `development: true`. See [Driving a development player](players.md#driving-a-development-player-unity-pipeline).

## Tools

These tools are on the main editor route and on every source route.

| Tool | Arguments | What it does |
| --- | --- | --- |
| `build_player` | `output` (the player's file name alone, for example `MyGame.exe`, which builds into `Builds/Players/<build id>[-label]/`; or an absolute path, which is never cleaned up), `label` (optional folder suffix), `development` (bool, default false), `target` (optional Unity `BuildTarget` name, for example `StandaloneWindows64`) | Queues a build. Waits up to 50 s, then returns the `build_id` and the current state. |
| `build_status` | `build_id` | Waits up to 50 s for the build and returns its state. Call it again to keep waiting. |
| `build_list` | none | Lists the ten most recent builds and their states. |
| `build_withdraw` | `build_id` | Removes a request that hasn't started yet. |

A build moves through these states:

| State | Fields |
| --- | --- |
| `queued` | `ahead`: how many builds run before it (including any that are building). |
| `building` | Nothing more. |
| `done` | `ok`, `result`, `output`, `target`, `development`, `handler`, `bytes`, `seconds`, `errors` (up to 50 messages). |

`result` is Unity's build result (for example `Succeeded` or `Failed`), `Failed` when the queue itself hit an error, or
`Interrupted` when the editor stopped in the middle of the build. `handler` names the project's `[BuildHandler]` method,
if there is one.

`build_withdraw` only removes a request that is still queued. A running build can't be stopped from outside the editor.
Once it has started, it runs to the end.

## The project hook

A project marks one static method as its build method. The queue calls it instead of `BuildPipeline.BuildPlayer`.

```csharp
using UnityEditor;
using UnityEditor.Build.Reporting;
using WorktreeBroker.Editor;

static class ProjectBuild
{
    [BuildHandler]
    static BuildReport Build(BuildPlayerOptions options)
    {
        options.target = BuildTarget.StandaloneWindows64;
        options.targetGroup = BuildTargetGroup.Standalone;
        return BuildPipeline.BuildPlayer(options);
    }
}
```

This is Landgrab's handler. It pins the target and calls Unity's build itself. The signature must be exactly
`static BuildReport Build(BuildPlayerOptions options)`. Any other shape is reported as a failed build.

- The queue fills in `options` before the call: the enabled scenes from Build Settings, the output path, the requested
  target (or the editor's active target when none was asked for), and `BuildOptions.Development` when `development` is
  true. The handler may change any of them, for example pin a target, add defines, copy extra files or run steps after
  the build.
- The result's `target` is the target the queue chose before the handler ran. If the handler changes the target, the
  result still shows the requested one.
- Mark exactly one method. Two or more `[BuildHandler]` methods make every build fail with a list of them.
- With no handler, the queue calls `BuildPipeline.BuildPlayer(options)` itself.

## Where builds go

Builds used to land wherever each chat chose (one folder per experiment, plus a random-hex folder per preview build), and
nothing deleted them: about 65 GB of 3.8 GB preview players piled up in a day and a half. Now the broker manages two
folders under `builds.folder` (`project.json`, default `<repo>/Builds`), each with one folder per build named by its
build id, so they sort by time and match `build_status`:

| Folder | Holds |
| --- | --- |
| `Previews/<build id>/` | `preview_start`'s cached development players. |
| `Players/<build id>[-label]/` | `build_player` requests whose `output` is a file name alone. |

Each keeps the newest `builds.keep` folders (default 5). The rest are deleted whenever a build is queued and by the hourly
housekeeping, except:

- a build that is still queued or building;
- the preview `preview_start` would hand out now, even if newer preview builds failed;
- a folder a running process started from (the process list, and as a backstop the folder is renamed before it is
  deleted, which Windows refuses while a file in it is open);
- any folder with a file named `KEEP` in it. Pinned folders don't count toward the limit.

An absolute `output` anywhere else, and anything else under the builds folder, is never touched. Previews from before this
change (`Builds/WorktreeBroker/previews/<hex>`) count toward the preview limit, so that folder empties itself.

## The exchange files

The queue's files are in `<project>/Library/WorktreeBroker/builds/`. The `<id>` is a timestamp and six random hex digits,
for example `20261117-131502-a1b2c3`.

| File | Written by | Meaning |
| --- | --- | --- |
| `<id>.request.json` | The broker (through a `.tmp` file renamed into place) | A queued request. The editor only looks at these, so it never sees a half-written one. |
| `<id>.building.json` | The editor (it renames the request) | The build is running. |
| `<id>.result.json` | The editor | The build's result, read by `build_status`. |

If the editor stops in the middle of a build, the `.building.json` file stays behind. The editor's next load turns it into
a result with `result: "Interrupted"`.

## Limits

- Builds use the main checkout's saved files. A worktree's own edits are not built until they are merged.
- A running build can't be cancelled from outside. `build_withdraw` only works on a queued request.
- Play mode or a compile holds the queue. Requests wait until the editor is idle again.
- The queue is one editor's queue. Each request waits for the ones before it, so a long build delays every chat's build.
- Windows only, like the rest of the broker.
