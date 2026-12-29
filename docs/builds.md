# Player builds (build queue)

Part of [Worktree Broker for Unity](../README.md).

The build queue lets any chat ask for a player build without opening Unity itself. The main checkout's editor builds the
requests, one at a time, and the chat gets the result back. It is available on every route: the editor route, every
source (worktree) route and the player route.

## What it is and why

A player build takes minutes, and only one editor can build. Each request is its own file, so two chats asking at once
can't overwrite each other's request. A single shared request file did lose one of two requests in practice.

The editor picks up the oldest request while it is idle: not in Play mode, not compiling and not already building. It
refreshes the asset database and waits for two quiet polls in a row before it starts, then builds from the main
checkout's files as they are on disk. A worktree's own edits are not included, so merge them into the development branch
first.

Builds that you want to drive afterwards use `development: true`. See [Driving a development player](players.md#driving-a-development-player-unity-pipeline).

## Tools

These tools are on every route (main editor, source and player).

| Tool | Arguments | What it does |
| --- | --- | --- |
| `build_player` | `output` (the player's file name alone, for example `MyGame.exe`, which builds into `Builds/Players/<build id>~<session>[-label]/`; or an absolute path outside `Builds`, which is never cleaned up), `label` (optional folder suffix), `development` (bool, default false), `target` (optional Unity `BuildTarget` name, for example `StandaloneWindows64`) | Queues a build. Waits up to 50 s, then returns the `build_id` and the current state. |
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

A finished build also has `contents`: what is in it and what isn't.

| Field | Meaning |
| --- | --- |
| `commit` | The commit that was checked out when the build started. |
| `unsaved_changes_included` | How many files under `Assets` and `Packages` were changed but not committed at that moment. |
| `changed_since`, `changed_files` | How many files there have changed since, and the newest 8 of them. They are not in the build. |
| `built`, `minutes_ago`, `summary` | When it finished, and all of this in one sentence. |

`preview_start` returns the same for the cached preview it opens. Nothing is stored for it: it is worked out from the
result's times, git's reflog and the files' modification times (`build_stamp.py`), so it also works for older builds. Files
that Unity rewrites itself (`*.meta`, `ProjectSettings/`) aren't counted. A change made in the 30 s before the start counts
as not included, to be on the safe side. An unsaved change that was undone after the build isn't noticed.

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

This example handler pins the target and calls Unity's build itself. The signature must be exactly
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

Player builds are large, and chats build often: left wherever each chat chose, with nothing deleting them, they fill a
disk within days. So the broker manages two folders under `builds.folder` (`project.json`, default `<Unity project>/Builds`), each with one folder per build named by its
build id, so they sort by time and match `build_status`:

| Folder | Holds |
| --- | --- |
| `Previews/<build id>~<session>/` | `preview_start`'s cached development players. |
| `Players/<build id>~<session>[-label]/` | `build_player` requests whose `output` is a file name alone. |

The project's `project.json` controls retention. The defaults are:

```json
{
  "builds": {
    "keep": 1,
    "delete_on_session_end": true
  }
}
```

Each session keeps its newest `keep` unmarked builds across both folders combined (minimum 1).
A queued or failed replacement does not displace the latest completed build. Put a file named `KEEP` in a build folder to exempt it from both
rotation and session cleanup. Removing that file makes the build eligible for normal rotation again.

On the host's `SessionEnd` event the broker removes all that session's unmarked builds, including the newest.
Set `delete_on_session_end` to `false` to retain the normal allowance after closing. Finishing or interrupting
a turn does not close the session. Clients without a host chat ID use the broker instance as their session
and expire its builds on orderly shutdown. If the host sends no close event, normal rotation still applies.

The suffix after `~` identifies the creator. Reusing a preview does not transfer ownership.
Untagged builds share a rotation group and cannot be attributed to a closing session.
Running, queued and in-progress outputs are protected. The next request or hourly housekeeping retries
deferred cleanup by build name, even if the same chat has since reopened.

A folder you put in `Previews/` or `Players/` by hand (any name that isn't a build id), and anything else you put
under the builds folder, are never touched. An absolute `output` anywhere inside the builds folder is refused, because
nothing would ever delete it; pass the file name alone, with a `label` to tell it apart. An absolute `output` elsewhere
is allowed and never cleaned up.

**Nearly full drive.** A build is refused while the drive it goes to has less than `builds.min_free_gb` free (default 10;
`0` switches the check off). Builds that may go are deleted first, so the refusal only comes when that wasn't enough. It
says how much is free. `preview_start` without `refresh` still opens a finished preview. The check happens when the build
is queued, not when it starts.

The hourly housekeeping also deletes queue result files (`<id>.result.json`, below) older than 7 days, except the one
behind the preview `preview_start` would hand out.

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
