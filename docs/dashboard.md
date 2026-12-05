# The dashboard

Pages, chat states, the editor line, machine headroom and token usage. Part of [Worktree Broker for Unity](../README.md).

Run `python dashboard.py` or double-click `Open Dashboard.cmd`.

**Layout.** A docked page rail on the left (Overview, Worktrees, Activity, Machine, Usage), a header with four status chips (editor, chats,
CPU, memory; click one to open its page) and a status bar. Badges on the rail count chats that need you (working chats
are the chats chip's job), calls that failed or were cut off in the last hour, and low memory. Styling is `dashboard_ui.py` (one palette, ttk
styles on Tk's `clam` theme, cards, pills, meters; no third-party theme). The window is DPI aware, so pixel sizes go
through `dashboard_ui.px` to scale with the display.

- **Overview.** Answers, top to bottom, "does anything need me, who is doing what, can I use the editor or start a
  player". One coloured sentence on top ("Nothing needs you (2 working) · Editor free · Room for 1 more player, not
  another editor"; amber when a chat needs you, red when main doesn't compile). Below it every live chat (and any not
  closed in the last 6 h), named by its own title, with its state, worktree, last Unity call and when it last changed.
  At the bottom the shared editor (a state pill, only the lines that say something: a running call, the lease, Play
  mode, the compile, when it was last used; **Free the editor** appears only when there is Play mode or a lease to end)
  and memory (RAM, reserved memory and the discrete GPU's video memory; a warning only for a problem that stops work,
  and a red line for any part of the machine sample that couldn't be read).
  The header chips are hidden on Overview because the sentence says the same. Double-click a chat to open it on the
  Worktrees page.
- **Worktrees.** The table below, with a name/branch filter and **Show idle worktrees** (off by default: a worktree is
  idle without a Unity window or a chat in the last day; closed chats show only with it on). Chats show their own title (the
  last `custom-title` line of a Claude Code transcript, `broker_state.session_title`), else a short id
  (`Claude Code · pid 50228`, `Codex · 3f2a`). A details pane shows the selection with **Jump to window**, **Open
  folder**, **Start player** (and Pause / Resume / Recover with a Codex control host).
- **Activity.** The call log (`.runs/activity.jsonl`) and the guard's actions (`editor-guard.jsonl`, in `<project>/Library/WorktreeBroker/`), newest first:
  time, chat, worktree, tool, duration and result. Slow calls (60 s+) are amber; failed calls are red with the error
  message (the log now keeps it, never arguments or results); calls the broker cut off at their limit say so. Filter by
  editor calls, problems or guard actions; the summary gives the last hour's calls, failures and longest call. The logs
  are checked every 3 s but parsed only when their size or modification time changed, and the table is rebuilt only
  while the Activity page is showing; on other pages only the rail badge is recounted.
- **Machine.** First what can be started and what limits it, then CPU, memory and one card per GPU (copies of one GPU
  that DXGI lists under extra LUIDs without memory counters are folded; a GPU Windows reports as integrated has its
  always-full carve-out drawn grey, not red), the GPU caveat once, every Unity process with its helpers and GPU memory, and the largest
  process groups.

**Worktrees page.** One row per worktree of the project, with its AI chats under it, named by their MCP client (Claude Code,
Codex, Cursor, ...); a Claude chat and a Codex chat can work side by side in different worktrees. The most urgent rows
sort to the top:

| State | Colour | Meaning |
| --- | --- | --- |
| **Needs you** | bold amber | A Claude Code session is waiting on a permission prompt or a question. |
| **Working** | green | A turn is running. After 2 hours with no news it shows **Working? (quiet)**, and after 6 hours **Stopped** (the chat ended without its Stop hook). |
| **Your turn** | blue | The last turn finished; the chat is waiting for your next message. |
| **Connected** | teal | The chat's broker is running but no hook says more (any MCP client; no hooks needed). |
| **Stopped** | grey | The turn was interrupted, failed, or never recorded an end. |
| **Closed** | grey | The session ended (hidden after an hour). |

A worktree row shows its most urgent chat state, with a count when several share it. Rows with a chat that needs
you or is working open automatically. "Last activity" is relative ("3 min ago"). **Click any column header to sort by
it, and again to reverse**; an arrow marks the current sort (default: AI session, most urgent first). Double-click a row with a Unity window (or press **Jump to window**) to bring that window forward. It
checks first that the window still belongs to the same process.

Under the title, the **main editor line** says whether the shared editor is free: *free (not in Play mode)*,
*in Play mode N min*, *compiling*, or *not answering* (closed, busy or reloading). It adds when a broker call last used
the editor and the guard's last action. It turns amber when Play mode has gone 10 minutes without broker use.
**Free the editor** stops Play mode in the main editor (the same Pipeline call an agent would make) and leaves the
editor open. The editor answers on its main thread, which an unfocused editor ticks slowly (replies take 2-4 s), so this
line is read on its own thread every 5 s and never delays the worktree rows.

The footer says **Updated N s ago (refresh took X s)**, so stale data is never mistaken for live data. A refresh
normally takes 0.1-0.5 s.

**Where chat state comes from.** Two places, merged per worktree (`broker_state.chats`). Every broker process writes
`.runs/servers/<pid>.json` (`presence.py`): the client name from the MCP handshake (`clientInfo`), its parent processes,
the worktree, and whether a tool call is running. That alone lists a chat as **Connected** or **Working**, from any
client, with or without hooks; the file is removed when the broker exits and ignored once its process is gone. Hooks
(optional) write one small file per session in `.sessions/`: the session id, worktree, state, source, time and parent
processes, which match the session to its broker and add **Needs you** / **Your turn**. A hook session with no broker is
listed with no Unity call ("—"). The lease holder's chat says "holds the editor lease", and the lease holder
name is the client ("Codex in 857f (broker 1234)"). No prompts or transcripts are ever recorded; the
dashboard reads only a Claude Code transcript's `custom-title` lines, to name the chat.
- **Claude Code:** user-level hooks in `~/.claude/settings.json` (SessionStart, UserPromptSubmit, Notification, Stop,
  SessionEnd) run `session_hook.py --source claude` **asynchronously**, so they never slow a session. Sessions outside
  one of the project's worktrees are ignored: the hook checks that the folder's git common directory is the main checkout's.
- **Codex:** each worktree's `.codex/hooks.json` runs `session_hook.py --worktree <path>` (timeout 10 s). Codex asks you to review changed hooks once with `/hooks`.
- The hook never fails or blocks its session: every error is swallowed and it always exits 0.

**Start player** launches the bot route's match, with the same checks as `bot_start`.

**Machine page.** CPU, memory and dedicated and shared memory per GPU, then a line answering "can I start something?",
then one row per Unity editor or project player on the machine (not only the worktrees' own), with its helper processes
(import workers, shader compilers and similar) folded in. An editor whose project isn't a worktree is marked **not a
worktree** in amber. Every header sorts.

**Memory on each GPU.** Each hardware adapter enumerated by DXGI has its own card, including adapters with
zero dedicated memory and identical cards with different adapter LUIDs. Overview and Machine show dedicated and shared
usage separately against that adapter's reported capacities. No GPU type is inferred from its memory size (an integrated
GPU can have a large carve-out): integrated or discrete is Windows' own answer, DXCore's `IsIntegrated` adapter property
(`gpu_adapters.py`). A GPU DXCore can't answer for is marked **type unknown** and is never used as the Overview's
discrete GPU; with no GPU known to be discrete, the Overview shows no GPU meter.

Each GPU card lists processes with nonzero dedicated or shared usage, biggest first (six at most, then "+N more"),
with both counters shown separately in MiB. Each process includes what it runs: the model
file from `-m` / `--model` or a model-file argument (`.gguf`, `.safetensors`, `.onnx`, ...; a generic name such as
`model.gguf` gets its folder), the models a `--config` JSON lists (llama.cpp-style servers; a lazily loading server lists
what it may load), or the Python script. The command line is read once per process (`psutil`), only for listed processes.

**Shared usage** is system RAM accessible to the GPU. These counters cannot distinguish staging, normal integrated-GPU
usage or evicted model allocations, so the dashboard reports model residency / spill as **unverified**. It does not claim
"no spill", infer a slowdown or issue a spill warning from a fixed shared-memory threshold. Missing counters are shown
as unavailable rather than zero. Adapter totals come from `GPU Adapter Memory`; process figures come from `GPU Process
Memory` for the same LUID. Cross-process allocations (such as an imported VRAM pool) can be counted against both the
holder and model server: process figures must not be summed to estimate physical usage. See Microsoft's
[GPU counter explanation](https://devblogs.microsoft.com/directx/gpus-in-the-task-manager/).

Memory is measured two ways, because they answer different questions (the working set alone can look fine while
reserved memory grows the page file until its drive fills):

- **In RAM** is the working set: what sits in physical memory now. It decides whether things page.
- **Reserved** is private commit (Task Manager's *Commit size*): memory a process has reserved that RAM plus the page
  file must back. Windows refuses, or grows the page file, when the total reaches the commit limit. A parked editor
  can reserve 12 GB with a 3 GB working set, so the table and the "largest process groups" footer sort by reserved and
  show in-RAM next to it. Both come from the same process-table call (`procs.py`: `WorkingSetSize`, `PagefileUsage`).
That call uses the x64 layout; on a 32-bit Python, or when the call fails, `procs.py` reads the same table with psutil
instead (one open per process: seconds per sample on a busy machine), and the Machine page says so.

The **Memory card** shows RAM, reserved against the commit limit (with the headroom), the **page file** (size on disk,
in use, peak, system-managed or fixed; amber once it is bigger than RAM, red at twice RAM) and **free space on the page
file's drive** (amber under 25 GiB, red under 10 GiB). A system-managed page file only shrinks after a restart, so a
banner explains a page file that has grown past RAM. The page-file numbers come from one
`NtQuerySystemInformation(SystemPageFileInformation)` call (the same numbers as `Win32_PageFileUsage`, without WMI); the
system-managed flag from the `PagingFiles` registry value, read once.

**Room for more.** Two budgets, and the tighter one decides: spare RAM (available minus 2 GiB; an editor needs about
5 GiB, a player about 1) and spare commit (limit minus committed minus 4 GiB; an editor reserves about 10 GiB, a player
about 3). The line says which budget limited it and shows both.

**Leftover helpers.** Command-line helpers (dotnet, powershell, pwsh, python, claude, node, bash, git, uv) are counted per
name; a name with 10 or more instances, or 2 GiB or more reserved, is listed in amber under the table with its count, its
reservation and how many instances have lost their parent (the likeliest leftovers).

**Banners** at the top of the page (the most serious one also on the Overview card): RAM under 2 GiB free, commit at 90 %
of the limit or more, a grown page file, and a nearly full page-file drive.

**CPU** is a share of the whole machine (all logical processors), like Task Manager, averaged over the time since the
previous sample (5 s while the Overview or Machine page is open), so the first sample after opening shows "measuring".
A sample less than 0.5 s after the previous one (a page opened just as a poll was due) reuses the last figures.
It appears as a header chip, a meter on the Overview, a card on the Machine page (all processes, and the Unity editors
and players together), a **CPU with helpers** column, and the busiest process groups under the table. Per-process CPU
time comes from the same process-table call (user plus kernel time), keyed by pid and start time so a reused pid never
borrows another process's time; the machine total is Windows' own (psutil). The per-process sum runs below the total:
interrupt time and processes that exited during the interval belong to no running process. The process table, page files,
memory counters and disk free take about 0.1 s together, because the whole process table comes from one Windows call (`procs.py`,
`NtQuerySystemInformation`). The GPU memory counters use one PDH query kept open between samples, with a
wildcard-instance counter per category and field: PDH expands the wildcard at each collection, so GPU processes started
after the dashboard opened appear and exited ones drop out, and a sample reads them in a few milliseconds (opening the
query the first time takes about a second).

**Sampling failures.** Each part of a sample (GPU counters, process table, CPU, memory counters, page file) is read on
its own. A part that fails is shown as unavailable with a red line on the Overview memory card and the Machine page
naming it and the error, while the other figures stay live. If the whole sample fails, the same line says when the
figures shown were taken, and the next poll retries.

**Closing.** Closing the window cancels queued background work. Work already running (the first usage scan can take
minutes, a git or editor call seconds) isn't waited for: the process ends as soon as the window is gone.

**Refresh failures.** `git worktree list` has a 5 s limit. When it times out (the machine is busy or paging), the
dashboard keeps the last worktree list so editor and chat states stay live, retries the list every 2 s, and the status
bar says so with the attempt count and the time it started failing. When a refresh succeeds again the line changes to
"Refresh recovered at ..." instead of leaving a stale error.

**AI session controls** (Codex only; needs `BROKER_CODEX_URL` pointing at a loopback Codex App Server, optional
`BROKER_CODEX_TOKEN`). **Pause AI** interrupts a running turn. **Resume AI** continues an interrupted chat in its own
worktree, telling it to check existing results first. **Recover all** resumes unfinished or failed chats one at a time.
**Refresh** reads chat state without resuming anything.

### The Usage page (`usage.py`)

Token use per worktree and per chat. No hooks are needed: Claude Code and Codex already log exact usage for every model
call in their transcripts, and `usage.py` reads them.

- **Sources.** Claude Code: `~/.claude/projects/<folder>/<session>.jsonl`, plus `<session>/subagents/*.jsonl` counted
  toward their chat. Each assistant entry carries cwd, session, model and usage; a streamed reply is logged several times
  under one message id, so each call counts once. Codex: `~/.codex/sessions/YYYY/MM/DD/*.jsonl`, using the session's
  cwd and the change in its running `total_token_usage`. Only the project's folders count.
- **Cards.**
  - Tokens in the period, with the part that isn't cache reads (new input, cache writes and output are what use a plan
    up; cache reads are cheap).
  - Claude's plan limit: Claude logs a `quotaLimits` entry only when a call hits a limit, so the card shows "limit
    reached, resets at" or when it was last hit. It isn't a share of the allowance.
  - Codex's plan limit: Codex logs `used_percent` of its window and the reset time with every token count.
- **Tables.** One row per worktree (Codex worktrees are named by their folder, e.g. "codex 857f") and one per chat:
  title, worktree, total, cache writes, output, images received, calls, last call. The period is Today, Last 2 days or
  Last 7 days.
- **Cost of reading.** Incremental: `.runs/usage-cache.json` keeps each file's byte offset and per-day, per-model sums.
  The first read of a week of logs (often several GB) takes a few minutes in the background; a refresh, every minute,
  takes under a second. Lines are filtered by substring before JSON
  parsing, and files untouched for 7 days are skipped.
- **Command line:** `python usage.py [days]` prints the same per-worktree and per-chat totals and the latest limits.

The numbers come from the clients' own logs and aren't checked against a billing page.
