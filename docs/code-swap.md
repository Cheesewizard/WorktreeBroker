# Code swap: today's C# in the last build

Part of [Worktree Broker for Unity](../README.md).

A player build takes minutes and the shared editor. When only C# changed, none of that is needed: a Mono development
player keeps its code as DLLs beside the executable. `player_start` **without `executable`** therefore starts the newest
development build with the C# as it is on disk now.

1. Edit and save.
2. `player_stop`, then `player_start` (with the preset you need).
3. Look, repeat.

The result's `swap` says which build it stands on, what was recompiled, how long it took, and `assets_not_in_it`: assets
changed since that build, which this player does **not** show. `preview_start` swaps the code into its cached preview too.

## When a build is still right

`build_player` with `development: true`, and `preview_start` with `refresh: true`, are turned down (`state: "not queued"`)
when nothing but C# changed since the last build of the same kind: a preview is compared with the current preview, and
`build_player` with the newest development build that isn't a preview (also the one `player_start` starts). Builds with changed assets go through, and so do release builds. To
overrule it, pass `reason`. These need a real build:

- assets: textures, shaders, stylesheets, scenes, prefabs, project settings, packages;
- changed serialized fields of a component or asset that is in the build. The player then misreads its data or crashes;
  the broker looks for Unity's message about it and says so;
- a new assembly, or changed references of one (refused with the names);
- a new `[RuntimeInitializeOnLoadMethod]`: the build holds the list of those;
- code an IL post-processor has to rewrite;
- IL2CPP players.

## How it works

Unity leaves the compiler command of every assembly of the last development player in
`Library/Bee/artifacts/*PDevDbg.dag/<assembly>.rsp`. The broker lists the sources afresh, keeps Unity's order (it decides
how a class split over several files is laid out; in another order the player crashes) and compiles with Unity's own
compiler. Only assemblies whose sources changed are compiled, and those using one whose public face changed. The build is
then copied with hard links into `Builds/Swaps`, which takes no time or space, and the new DLLs are put in the copy. The
build itself is never touched. Two swaps are kept; one holds the disk space of its build if that has been cleaned up.

The copy is made in its final folder and the executable is put in last, so a folder without one is an unfinished swap: it
is made again when it is needed, or deleted by the next new swap. Renaming a finished copy into place would be simpler,
but Windows refuses that while any program, such as a virus scanner, has something in the folder open. Players running
from the same build don't get in the way.

Measured on a project of ten assemblies and a 4.9 GB build: 1 s when nothing changed, 25 to 28 s for every assembly.

## Settings

`project.json`:

```json
"code_swap": { "roots": ["Assets/MyGame"] }
```

`roots`: the folders whose assembly definitions are the project's own code. Without a `code_swap` section it is off:
`player_start` needs `executable` and no build is turned down. `editors` (optional): Unity's install folder.
