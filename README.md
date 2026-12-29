# Worktree Broker for Unity

**Live UI edits in under a second. Changed scripts in a running game in under a minute. Several AI chats on one Unity
editor.**

Claude Code and Codex write Unity code quickly, then wait: for a compile, for a build, for the editor another chat is using.
The broker takes the waiting out. It hot reloads UI styles and scripts into the running game, runs changed C# without a new
build, and lets several chats share one open editor instead of each opening their own and filling your memory.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img alt="The dashboard's Overview page: three status cells, the AI chats with their states, recent calls, the shared editor and the machine's memory" src="docs/images/dashboard-light.png">
</picture>

> Version 1.0.0 ([changelog](CHANGELOG.md)). Windows only; tested on Windows 11 with Unity 6000.4.

## See a change in seconds, not minutes

The chat picks the quickest way to get its change on screen, looks at a screenshot, and goes again. With a screenshot, a live
edit takes up to 2 seconds.

| What changed | How it gets into the game | How long it takes |
| --- | --- | --- |
| **UI styles** (`.uss`) | Hot reloaded into the running game | **under half a second** |
| **UI scripts** (methods you tag) | Hot reloaded into the running game, keeping its state | **0.1 to 0.2 seconds** (about 2 the first time) |
| **Most other C#** | Compiled into a copy of the last build, which starts straight away | **10 to 50 seconds** |
| **Art, scenes, prefabs** | A queued build | minutes |

- **Live editing.** Nudge a colour, a layout or a view's code and see it in the game that is already running: no recompile, no
  restart, no lost progress. The game has to be in Play mode in the
  editor. One call undoes it all.
  [Live reload](docs/live-reload.md)
- **No build for a code change.** In a real project with a 4.9 GB build, a full build takes about 3½ minutes and needs the editor. Running
  changed C# in the last build needs neither. [Code swap](docs/code-swap.md)
- **Chats that check their own work.** A chat plays the real game: it clicks, types, runs C# inside it and takes screenshots,
  several copies at once, without taking the editor. [Players](docs/players.md)

## Many chats, one editor

Open several chats in the same project folder. You don't need git worktrees or a second editor.

- **One editor's worth of memory.** An open Unity 6 editor often takes 2 to 3 GB, plus most of a gigabyte for each import worker. With the
  broker, another chat adds about 300 MB instead of another editor. It also won't start a player when memory is nearly full, and it
  stops the ones a chat leaves behind.
- **They take turns by themselves.** Editor calls run one after another, so two chats never fight over Play mode. A chat with
  several steps to do reserves the editor, and it is freed when the chat finishes, even if it crashes.
  [The shared editor](docs/shared-editor.md)
- **Builds line up.** Every chat adds to one queue, and the editor works through it while it is idle. [Player builds](docs/builds.md)
- **Commits stay separate.** A chat commits only the files it names, and is stopped before it takes another Claude Code chat's
  edits. (Codex's edits aren't tracked, so it can't warn about those.)
  [Safe commits](docs/checks-and-git.md)
- **You can see all of it.** The dashboard shows which chat needs you, who has the editor and whether there is room for more.
  [The dashboard](docs/dashboard.md)

It is just as useful for **one chat with a long list of tasks**. It builds, tests, commits and moves on to the next, for hours or
overnight, while the broker stops old players and deletes old builds and screenshots behind it.

Want changes kept apart until you merge them? Give a chat its own **git worktree**. It still uses the one editor: its live UI
edits show up there without touching the main checkout's files.

## Quick start

You need:

- Windows 10 or 11, git 2.26+, Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- Unity 6, with the project in a git repository, at the top or [in a subfolder](docs/configuration.md#a-project-in-a-subfolder)
- Claude Code or Codex
- two packages in the Unity project: [`com.coplaydev.unity-mcp`](https://github.com/CoplayDev/unity-mcp), and
  `com.unity.pipeline` (1.0.0), which live reload, screenshots and testing in players all go through

**1. Add the broker to your game's repository.** From its root:

```powershell
git submodule add https://github.com/Cheesewizard/WorktreeBroker.git tools/WorktreeBroker
```

```powershell
python -m pip install -r tools/WorktreeBroker/requirements.txt
```

**2. Add its Unity package** to `Packages/manifest.json`, under `dependencies`:

```json
"com.philipigo.worktreebroker": "file:../tools/WorktreeBroker/unity-package"
```

**3. Connect your chats.** This writes the configuration for Claude Code and Codex, with your machine's own paths:

```powershell
python tools/WorktreeBroker/install.py all
```

**4. Try it.** Open the project in Unity, start a new chat in it (Claude Code asks once whether to trust the new server) and ask: *"Call `worktree_capabilities` and tell me what you
can do here."*

**5. Open the dashboard** with `tools/WorktreeBroker/Open Dashboard.cmd`. So that it can show which chats are waiting for you, add the Claude Code
hooks (it keeps a backup of your settings):

```powershell
python tools/WorktreeBroker/install.py claude-hooks --write
```

**6. To let chats test in players**, turn on Project Settings > Pipeline > Runtime > *Enable in Development & Profiled Builds*, and
set `preview` and `code_swap` in `tools/WorktreeBroker/project.json` ([every setting](docs/configuration.md#project-configuration)).

For a clone outside the game, or to see what
each command writes, read [Installing, step by step](docs/configuration.md#installing-step-by-step).

## Using it

Talk to your chat as usual. It picks the tools.

| You say | What happens |
| --- | --- |
| "Open a preview and check the inventory screen" | It starts a cached build, goes to the screen and takes a screenshot. |
| "Make this panel narrower and show me" | It hot reloads the style into the running game and sends a screenshot. |
| "Test the code you just changed" | It runs the new C# in the last build. |
| "Make a new build with the new art and test it" | It queues a build, waits for it and opens it. The editor has to be out of Play mode. |
| "Enter Play mode and step through it" | It leases the editor, does the steps and gives it back. |
| "Show me this worktree's UI in the game" | It loads the worktree's styles and views into the running game. |
| "Commit your work" | It commits its own files only. The broker never pushes. |
| "Work through this list overnight" | It does one task after another: change, run, look, commit. The broker cleans up behind it. |

**Cleaning up.** Players stop when a chat's turn ends or after 10 idle minutes. By default each chat keeps its latest
build until the session closes. A `KEEP` file inside a build folder protects it indefinitely. Projects can change
[build retention](docs/builds.md#where-builds-go). The broker also keeps the latest 500 screenshots. See
[what is kept](docs/shared-editor.md#activity-log-and-the-editor-guard) for the full list.

**Updating.** Run `git submodule update --remote tools/WorktreeBroker`, then `install.py all` again. Chats that are already open keep
the old version and say so: reconnect the broker in each (Claude Code: `/mcp`).

## The dashboard

**Machine** says whether there is room to start another player or editor, and what is using the memory:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/machine-dark.png">
  <img alt="The Machine page: live CPU, memory and GPU graphs above a table of Unity's processes" src="docs/images/machine-light.png">
</picture>

**Usage** counts the tokens Claude Code and ChatGPT (Codex) use, per project and per chat:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/usage-dark.png">
  <img alt="The Usage page: Claude Code and ChatGPT side by side, then tokens by project and by chat" src="docs/images/usage-light.png">
</picture>

It has a light and a dark theme, and also lists every worktree and every call to the broker.
[More about the dashboard](docs/dashboard.md). The pictures show made-up data.

## Good to know

- **Windows only** for now.
- **Hot reload covers UI Toolkit views**: stylesheets that already exist, and the bodies of methods you tag with `[MethodReload]`.
  New files, new fields, scenes and prefabs need a normal compile or build ([what a view
  needs](docs/live-reload.md#ui-live-reload-ui_live_reload-ui_revert-ui_capture)).
- **Code swap is for C# in Mono development builds.** Changed assets, packages, assemblies and serialized fields need
  a real build.
- **Times were measured in one real project** (ten assemblies, a 4.9 GB build) and depend on the project and the computer.
- **If a chat only makes a few editor calls** and never builds, runs or commits, Unity's own MCP server is simpler.
- **Never ship a test build.** Development builds with Unity Pipeline turned on accept commands and C# code from other programs
  on the same computer, which is how a chat drives them. Release builds don't ([security](docs/players.md#security)).

The [full list of limits](docs/how-it-works.md#known-limitations) also says what the automated tests don't cover.

## Documentation

| Page | What's in it |
| --- | --- |
| [How it works](docs/how-it-works.md) | Why one editor, which tools each chat gets, every part in detail, the limits |
| [Setup and configuration](docs/configuration.md) | Installing step by step, `routes.json`, `project.json` and every setting |
| [Players](docs/players.md) | Starting and driving players, presets, previews, bot matches |
| [Code swap](docs/code-swap.md) | Running changed C# in the last build, and when a real build is needed |
| [Player builds](docs/builds.md) | The build queue, where builds go, your own `[BuildHandler]` |
| [The shared editor](docs/shared-editor.md) | The lock, leases, time limits, compile status, what is cleaned up |
| [UI live reload and captures](docs/live-reload.md) | Live styles and views, screenshots, what a view needs |
| [Checks and git tools](docs/checks-and-git.md) | `verify`, safe commits, worktree drift, combining worktrees |
| [The dashboard](docs/dashboard.md) | Its pages, chat states, memory figures and token use |
| [Reference](docs/reference.md) | Troubleshooting, what the broker costs in tokens, every file |
| [Unity package](unity-package/README.md) | The editor side |
| [Standalone player patch](live-reload/README.md) | A prototype that patches a running player |

## Licence

[MIT](LICENSE): free to use, change and share, in commercial projects too. Keep the copyright notice with any copy of the
code. It comes without a warranty.
