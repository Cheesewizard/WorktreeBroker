"""The broker dashboard: the shared Unity editor, the AI chats and the machine at a glance. Run with pythonw.exe.

Layout: a docked page list on the left (Overview, Worktrees, Activity, Machine, Usage, and the theme menu), a header
with status chips, and a status bar. Light, dark or Windows' own theme (dashboard_ui.py); the choice is kept in SETTINGS. Overview answers "is the editor free, who is using it, does main compile,
which chats need me, is there memory to spare" on one screen. Activity is the broker's call log and the editor
guard's actions, newest first, with slow, failed and cut-off calls marked (editor_holder.py's limits).

Data comes from the same places as before: broker_state.snapshot (worktrees, chats, windows; every 2 s),
editor_state.read (the editor, lease, holder, compile; every 5 s on its own thread, since an unfocused editor
answers slowly), activity.jsonl / editor-guard.jsonl (Activity; every 3 s) and performance.sample (CPU and memory; every 5 s while
Overview or Machine is showing). Nothing here starts a console program, so nothing flashes (README, Troubleshooting).
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
import re
import subprocess
from pathlib import Path
import threading
import time

import tkinter as tk
from tkinter import ttk

import dashboard_ui as ui
import editor_state
import player_layout
from broker_state import EDITOR_FILES, HERE, PROJECT_NAME, routes as configured_routes, REPOSITORY, STATE_PRIORITY, ai_status, read_json, snapshot, worktrees, write_json
from session_control import inspect, pause, recover_next, resume, session_host
from windows import confirm_focus, jump_to_window

GIB = 1024 ** 3
SETTINGS = HERE / ".runs" / "dashboard.json"  # {"theme": one of ui.THEME_CHOICES}
GPU_USERS_ON_CARD = 4  # Machine page GPU cards: the biggest few processes, one line each


def chat_windows(row, chat):
    """Only players launched by this particular broker process, even on a shared checkout."""
    result = []
    for window in row["windows"]:
        owner = window.get("owner") or {}
        if (window["kind"] == "Player" and chat["id"] == f"pid:{owner.get('pid')}"
                and chat.get("broker_started") is not None and owner.get("started") is not None
                and abs(chat["broker_started"] - owner["started"]) < 1):
            result.append(window)
    if not result and chat["holds_lease"]:
        return [window for window in row["windows"] if window["kind"] == "Editor"]
    return result


def window_label(windows):
    return ", ".join(f"{w.get('preset') or w['kind']} {w['pid']}" for w in windows)


def refresh_failure_text(error, since, attempts, have_list=False):
    """The status bar line for a refresh that keeps failing: what failed, since when, and that it is retrying.
    A git timeout says why it usually happens (the machine is paging or busy) instead of quoting the command."""
    started = datetime.fromtimestamp(since).strftime("%H:%M:%S")
    retry = f"retrying every 2 s (attempt {attempts}, failing since {started})"
    if isinstance(error, subprocess.TimeoutExpired):
        command = error.cmd if isinstance(error.cmd, str) else " ".join(map(str, error.cmd or []))
        what = "git worktree list" if "worktree" in command else "git"
        kept = "Showing the last worktree list; editor and chat states are still live. " if have_list else ""
        return (f"{what} took over {error.timeout:g} s (the machine is busy or paging, see Machine). {kept}{retry}.")
    return f"Refresh failed: {error}. {retry[0].upper()}{retry[1:]}."
TRADEMARKS = re.compile(r"\s*(\((?:TM|R|C)\)|[™®©])", re.I)
GPU_VENDORS = re.compile(r"^(?:AMD|ATI|NVIDIA|Intel|Qualcomm|Microsoft)\s+(?=\S)", re.I)


def short_gpu_name(name):
    """A GPU's name without trademark marks or a leading vendor ("NVIDIA GeForce(R) RTX 4070" -> "GeForce RTX 4070",
    "Intel(R) Arc(TM) A770" -> "Arc A770"). The vendor stays when it is the whole name."""
    name = " ".join(TRADEMARKS.sub("", name or "").split())
    return GPU_VENDORS.sub("", name) or name


ACTIVE_STATES = {"Needs you", "Working", "Working? (quiet)", "Your turn", "Connected"}
RECENT_SECONDS = 6 * 3600  # Overview also lists chats that stopped within this window
IDLE_WORKTREE_SECONDS = 24 * 3600
SLOW_CALL_SECONDS = 60


def saved_theme():
    try:
        choice = read_json(SETTINGS).get("theme")
    except (OSError, ValueError, AttributeError):
        choice = None
    return choice if choice in ui.THEME_CHOICES else "Match Windows"


def ago(timestamp, now=None):
    if not timestamp:
        return "—"
    seconds = max(0, int((now or time.time()) - timestamp))
    if seconds < 45:
        return "just now"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return datetime.fromtimestamp(timestamp).strftime("%d %b %H:%M")


def span(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds / 3600:.1f} h"


def tail_jsonl(path, max_bytes=262144):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if size > max_bytes:
        lines = lines[1:]  # the first line is probably cut
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


class ActivitySampler:
    """Runs on its own thread so the one-second CPU baseline is independent of the process table."""

    def __init__(self):
        from gpu_activity import GpuActivity

        self.gpu = GpuActivity()
        self.previous = None

    def read(self):
        import psutil

        stamp = time.monotonic()
        cpu = psutil.cpu_percent(interval=None)
        processors = psutil.cpu_percent(interval=None, percpu=True)
        memory = psutil.virtual_memory()
        values = {"memory": 100 * (memory.total - memory.available) / memory.total}
        continuous = self.previous is not None and stamp - self.previous <= 2.5
        self.previous = stamp
        if continuous:
            values["cpu"] = cpu
            values.update({("cpu", f"Logical processor {index}"): load for index, load in enumerate(processors)})
        try:
            activity = self.gpu.sample()
        except Exception as error:
            return stamp, values, f"GPU activity unavailable: {error}"
        if continuous:
            values.update(activity)
            values.update(self.gpu.engine_values)
        return stamp, values, ""


class Dashboard:
    def __init__(self, root):
        self.root = root
        self.theme = tk.StringVar(value=saved_theme())
        self.rows = {}
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.controls = ThreadPoolExecutor(max_workers=1)
        self.activity_sampler = ActivitySampler()
        self.graph_executor = ThreadPoolExecutor(max_workers=1)
        self.graph_future = None
        self.performance_timer = None
        self.performance_executor = ThreadPoolExecutor(max_workers=1)
        self.editor_executor = ThreadPoolExecutor(max_workers=1)
        self.editor_future = self.future = self.performance_future = self.control_task = None
        self.recovery_queue, self.recovering = [], None
        self.sort_column, self.sort_reverse = "ai", False
        self.performance_sort, self.performance_reverse = "commit", True
        self.last_sample = None
        self.connected = bool(os.environ.get("BROKER_CODEX_URL"))
        self.player_routes = {
            str(Path(route["worktree"]).resolve()): route
            for route in configured_routes() if route["kind"] == "player"
        }
        self.worktree_cache, self.cache_until = [], 0
        self.editor, self.editor_until, self.play_since = None, 0, None
        self.updated_at, self.read_seconds = None, 0
        # A refresh that keeps failing: (first failure time, attempts), the last git timeout and the line shown for it.
        self.list_failure, self.list_timeout, self.failure_text, self.poll_failure = None, None, None, None
        self.message = tk.StringVar(value=f"Discovering {PROJECT_NAME} worktrees…")
        self.freshness = tk.StringVar(value="Waiting for the first refresh…")
        self.show_idle = tk.BooleanVar(value=False)
        self.search = tk.StringVar()
        self.activity_filter = tk.StringVar(value="All calls")
        self.usage_period = tk.StringVar(value="Today")
        self.usage_scope = tk.StringVar(value="All projects")
        self.usage_executor = ThreadPoolExecutor(max_workers=1)
        self.usage_future, self.usage_data = None, None
        # Activity: the logs are parsed only when their size or mtime changes, and the table is rebuilt only while the
        # Activity page is showing (the rail badge needs just the failure times).
        self.activity_signature, self.activity_shown, self.recent_shown = None, None, None
        self.activity_events, self.activity_calls, self.activity_problems = [], [], []
        self.page = None
        self.search.trace_add("write", lambda *_: self.update_rows(list(self.rows.values())))

        ui.use_theme(ui.resolve_theme(self.theme.get()))
        self.fonts = ui.apply(root)
        ui.window_icon(root)
        root.title(f"Worktree Broker for Unity  ·  {PROJECT_NAME}")
        height = min(ui.px(880), root.winfo_screenheight() - ui.px(90))
        root.geometry(f"{ui.px(1240)}x{height}")
        root.minsize(ui.px(980), ui.px(600))
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.build_window()
        self.show_page("overview")

        self.update_buttons()
        self.poll()
        self.poll_editor()
        self.poll_activity()
        self.poll_graphs()
        self.poll_usage()
        self.tick()

    def build_window(self):
        self.rail = ui.NavRail(self.root, self.show_page, PROJECT_NAME)
        self.rail.pack(side="left", fill="y")
        main = ttk.Frame(self.root)
        main.pack(side="left", fill="both", expand=True)
        self.build_header(main)
        self.build_status_bar(main)
        self.stack = ttk.Frame(main, padding=(ui.px(28), ui.px(4), ui.px(28), ui.px(14)))
        self.stack.pack(fill="both", expand=True)
        self.pages = {}
        for key, label, builder in (("overview", "Overview", self.build_overview),
                                    ("worktrees", "Worktrees", self.build_worktrees),
                                    ("activity", "Activity", self.build_activity),
                                    ("machine", "Machine", self.build_machine),
                                    ("usage", "Usage", self.build_usage)):
            page = ttk.Frame(self.stack)
            self.pages[key] = page
            self.rail.add(key, label)
            builder(page)
        self.rail.footer(self.freshness, self.theme, self.choose_theme)

    def choose_theme(self):
        self.rail.theme_button.configure(text=f"Theme: {self.theme.get()}")
        try:
            write_json(SETTINGS, {"theme": self.theme.get()})
        except OSError as error:
            self.message.set(f"The theme is used now but couldn't be saved: {error}")
        self.set_theme()

    def set_theme(self):
        """Show the chosen theme in the open window; nothing else about it changes."""
        name = ui.resolve_theme(self.theme.get())
        if name == ui.THEME:
            return
        ui.use_theme(name)
        ui.apply(self.root)
        ui.style_title_bar(self.root)
        ui.recolour(self.root)
        # Texts and meters coloured by their figures take their colours from the data again.
        if self.last_sample:
            self.render_performance(self.last_sample)
        self.show_editor()

    # ---------------------------------------------------------------- frame

    def build_header(self, parent):
        header = ttk.Frame(parent, padding=(ui.px(28), ui.px(18), ui.px(28), ui.px(12)))
        header.pack(fill="x")
        self.page_title = ttk.Label(header, text="", style="PageTitle.TLabel")
        self.page_title.pack(side="left")
        chips = self.chips = ttk.Frame(header)
        chips.pack(side="right")
        self.chip_memory = ui.Pill(chips, "RAM …")
        self.chip_memory.pack(side="right", padx=(ui.px(6), 0))
        self.chip_cpu = ui.Pill(chips, "CPU …")
        self.chip_cpu.pack(side="right", padx=(ui.px(6), 0))
        self.chip_chats = ui.Pill(chips, "Chats …")
        self.chip_chats.pack(side="right", padx=(ui.px(6), 0))
        self.chip_editor = ui.Pill(chips, "Editor …")
        self.chip_editor.pack(side="right", padx=(ui.px(6), 0))
        for chip, page in ((self.chip_editor, "overview"), (self.chip_chats, "worktrees"), (self.chip_memory, "machine"),
                           (self.chip_cpu, "machine")):
            chip.configure(cursor="hand2")
            chip.bind("<Button-1>", lambda _, page=page: self.show_page(page))

    def build_status_bar(self, parent):
        bar = ui.themed(tk.Frame(parent), background="CARD")
        bar.pack(side="bottom", fill="x")
        ui.themed(tk.Frame(bar, height=ui.px(1)), background="BORDER").pack(side="top", fill="x")
        ui.themed(tk.Label(bar, textvariable=self.message, anchor="w", font=(self.fonts["ui"], 9), padx=ui.px(28),
                           pady=ui.px(6)), background="CARD", foreground="MUTED").pack(side="left", fill="x", expand=True)

    def show_page(self, key):
        if self.page == "machine":
            self.close_resource()
        if self.page == key:
            return
        if self.page:
            self.pages[self.page].pack_forget()
        self.page = key
        self.pages[key].pack(fill="both", expand=True)
        self.rail.select(key)
        # Overview's status cells say what the chips say; the chips are for the other pages.
        if key == "overview":
            self.chips.pack_forget()
        else:
            self.chips.pack(side="right")
        self.page_title.configure(text={"overview": "Overview", "worktrees": "Worktrees", "activity": "Activity",
                                        "machine": "Machine", "usage": "Token usage"}[key])
        if key in {"overview", "machine"}:
            self.poll_performance()
        if key == "machine":
            self.draw_graphs()
        if key == "usage":
            self.poll_usage(reschedule=False)
        if key in {"activity", "overview"}:
            self.poll_activity(reschedule=False)

    # ---------------------------------------------------------------- overview

    def build_overview(self, page):
        """Overview answers, top to bottom: does anything need me, who is doing what, can I use the editor or start
        a player. Three status cells, the chats, then the editor and memory side by side."""
        self.overview_view = ui.ScrollPage(page, width=ui.px(700))
        page = self.overview_view.page
        cells = ttk.Frame(page)
        cells.pack(fill="x", pady=(0, ui.px(20)))
        cells.columnconfigure((0, 1, 2), weight=1, uniform="status")
        self.status_cells = {}
        for column, (key, target) in enumerate((("chats", "worktrees"), ("editor", "activity"), ("room", "machine"))):
            cell = ui.StatusCell(cells, self.fonts["display"], lambda target=target: self.show_page(target))
            cell.grid(row=0, column=column, sticky="nsew", padx=(ui.px(14) if column else 0, 0))
            self.status_cells[key] = cell

        chats = ui.Card(page, "Chats")
        chats.pack(fill="x")
        self.chat_jump = ttk.Button(chats.header, text="Jump to window", command=self.open_chat_worktree,
                                    state="disabled")
        self.chat_jump.pack(side="right", padx=(ui.px(12), 0))
        self.chats_count = ttk.Label(chats.header, text="", style="CardMuted.TLabel")
        self.chats_count.pack(side="right")
        frame, self.chat_tree = ui.scrolled_tree(chats, (
            ("chat", "Chat", 210, "w"), ("state", "State", 110, "w"), ("worktree", "Worktree", 110, "w"),
            ("unity", "Last Unity call", 190, "w"), ("when", "Updated", 80, "w"),
            ("window", "Window", 135, "w")), height=3, show="headings",
            marks="state")
        frame.pack(fill="x")
        self.chat_empty = ttk.Label(chats, text="No AI chat is active. Chats appear here as soon as they connect "
                                    "to the broker or a hook reports.", style="CardMuted.TLabel")
        self.chat_tree.bind("<Double-1>", self.open_chat_worktree)
        self.chat_tree.bind("<Return>", self.open_chat_worktree)
        self.chat_tree.bind("<<TreeviewSelect>>", self.update_chat_jump)

        # What the chats have been doing on the left; the two things they share, the editor and the machine, on the right.
        lower = ttk.Frame(page)
        lower.pack(fill="both", expand=True, pady=(ui.px(22), 0))
        lower.columnconfigure(0, weight=3, uniform="overview")
        lower.columnconfigure(1, weight=2, uniform="overview")
        lower.rowconfigure(0, weight=1)
        recent = ui.Card(lower, "Recent calls")
        recent.grid(row=0, column=0, sticky="nsew", padx=(0, ui.px(28)))
        self.recent_summary = ttk.Label(recent.header, text="", style="CardMuted.TLabel")
        self.recent_summary.pack(side="right")
        frame, self.recent_tree = ui.scrolled_tree(recent, (
            ("time", "Time", 74, "w"), ("tool", "Tool or event", 105, "w"), ("worktree", "Worktree", 85, "w"),
            ("took", "Took", 56, "e"), ("result", "Result", 80, "w")), height=3, show="headings",
            stretch=("tool", "worktree", "result"), marks="result")
        frame.pack(fill="both", expand=True)
        self.recent_tree.bind("<Double-1>", lambda _: self.show_page("activity"))
        side = ttk.Frame(lower)
        side.grid(row=0, column=1, sticky="nsew")

        # The editor: a pill for its state, then only the lines that say something (a running call, a lease, Play
        # mode, a broken compile). Free and idle is the pill, the compile line and when it was last used.
        editor = ui.Card(side, "Shared editor")
        editor.pack(fill="x")
        self.editor_pill = ui.Pill(editor.header, "Checking…")
        self.editor_pill.pack(side="left", padx=(ui.px(10), 0))
        self.free_button = ttk.Button(editor.header, text="Free the editor", style="Danger.TButton",
                                      command=self.free_editor)
        grid = ttk.Frame(editor, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1)
        self.editor_rows = {}
        for index, key in enumerate(("running", "lease", "play", "compile", "files", "used")):
            style = {"files": "Error.TLabel", "used": "CardMuted.TLabel"}.get(key, "Value.TLabel")
            value = ttk.Label(grid, text="", style=style, wraplength=ui.px(420), justify="left")
            value.grid(row=index * 2, column=0, sticky="w", pady=(ui.px(4), 0))
            meter = ui.Meter(grid, height=5, warn=0.6, bad=0.85)
            meter.grid(row=index * 2 + 1, column=0, sticky="ew", pady=(ui.px(3), ui.px(2)))
            meter.grid_remove()
            self.editor_rows[key] = (value, meter)
        grid.bind("<Configure>", lambda event: [value.configure(wraplength=max(ui.px(200), event.width - ui.px(8)))
                                                for value, _ in self.editor_rows.values()])

        # Memory: what can be started, then RAM, reserved memory and the discrete GPU. The rest is on Machine.
        machine = ui.Card(side, "Machine")
        machine.pack(fill="x", pady=(ui.px(22), 0))
        self.room_line = ttk.Label(machine, text="Sampling…", style="Value.TLabel", font=(self.fonts["ui"], 10, "bold"),
                                   wraplength=ui.px(420), justify="left")
        self.room_line.pack(anchor="w", pady=(0, ui.px(8)))
        self.machine_warning = ttk.Label(machine, text="", style="Error.TLabel", wraplength=ui.px(420), justify="left")
        # A section of the sample that failed (GPU counters, process table, page file...): the rest stays live.
        self.sample_error = ttk.Label(machine, text="", style="Error.TLabel", wraplength=ui.px(420), justify="left")
        self.overview_meters = {}
        for key in ("ram", "commit", "gpu"):
            row = ui.MeterRow(machine)
            row.pack(fill="x", pady=(0, ui.px(10)))
            self.overview_meters[key] = row
        machine.bind("<Configure>", lambda event: [label.configure(wraplength=max(ui.px(200), event.width - ui.px(40)))
                                                   for label in (self.room_line, self.machine_warning,
                                                                 self.sample_error)])
        self.overview_view.watch()

    def show_summary(self, part, text, level, detail=""):
        """One of the status cells at the top of Overview: chats, editor or room."""
        self.status_cells[part].set(text, level, detail)

    def show_editor(self):
        state = self.editor
        if state is None:
            return
        now = time.time()
        playing = state["reachable"] and state["play_mode"] in {"playing", "paused"}
        if playing and self.play_since is None:
            self.play_since = now
        elif not playing and state["reachable"]:
            self.play_since = None
        holder, held = state.get("holder"), state.get("lease")

        def row(key, text="", fraction=None, colour=None):
            value, meter = self.editor_rows[key]
            value.configure(text=text)
            if text:
                value.grid()
            else:
                value.grid_remove()
            if fraction is None:
                meter.grid_remove()
            else:
                meter.grid()
                meter.set(fraction, colour)

        # A running broker call wins: the editor's main thread is busy with it, so it can't answer the status ping.
        play_text = ""
        if holder:
            word, kind = "In use", "working"
        elif not state["reachable"]:
            word, kind = "Not answering", "stopped"
        elif state["compiling"]:
            word, kind = "Compiling", "warn"
        elif playing:
            minutes = int((now - self.play_since) // 60) if self.play_since else 0
            paused = " (paused)" if state["play_mode"] == "paused" else ""
            idle = now - max(state["last_use"] or 0, self.play_since or 0) > 600
            word, kind = ("In Play mode", "warn" if idle else "turn")
            play_text = f"In Play mode{paused} for {minutes} min" + (", unused for 10+ min" if idle else "")
        else:
            word, kind = "Free", "ok"
        if held and kind == "ok":
            word, kind = "Leased", "turn"
        self.editor_pill.set(word, kind)
        self.chip_editor.set(f"Editor · {word}", kind)

        if holder:
            elapsed, limit = now - holder["since"], holder["limit"]
            worktree = Path(holder["worktree"]).name
            row("running", f"{holder['client']} in {worktree} is running {holder['tool']} · {span(elapsed)} of its "
                           f"{span(limit)} limit", elapsed / max(1, limit))
        else:
            row("running")
        if held:
            left = max(0, held["expires"] - now)
            total = max(1, held["expires"] - held.get("granted", held["expires"] - 600))
            row("lease", f"Leased by {held['holder']} for “{held['reason']}” · {span(left)} left", left / total,
                ui.ACCENT)
        else:
            row("lease")
        if not state["reachable"] and not holder:
            play_text = "Closed, busy or reloading."
        row("play", play_text)

        broken = state.get("compile")
        if broken:
            row("compile", "Main doesn't compile. The editor runs the last good build; the usual cause is another "
                           "chat's unfinished edit, so tell whoever is editing it.")
            files = state.get("compile_files") or []
            row("files", "\n".join(f"• {line}" for line in files[:6]) or broken)
        else:
            row("compile", f"Main compiles (checked {ago(state['compiled_at'], now)})" if state.get("compiled_at")
                else "No compile recorded yet")
            row("files")

        last_tool = (state["last_use_by"] or "").split()[-1:]  # "main read_console" -> read_console
        used = (f"Last used {ago(state['last_use'], now)} ({last_tool[0]})" if state["last_use"] and last_tool
                else f"Last used {ago(state['last_use'], now)}" if state["last_use"] else "Not used yet")
        guard = state.get("guard")
        if guard and now - guard.get("time", 0) < RECENT_SECONDS:
            what = {"stop": "the guard stopped Play mode", "warn": "the guard warned it will stop Play mode"}.get(
                guard.get("action"), "the guard turned run-in-background on")
            reason = guard.get("reason", "").split(":")[0]
            used += f" · {time.strftime('%H:%M', time.localtime(guard['time']))} {what} ({reason})"
        row("used", used)

        can_free = (playing or held) and self.control_task is None
        if can_free and not self.free_button.winfo_ismapped():
            self.free_button.pack(side="right")
        elif not can_free:
            self.free_button.pack_forget()

        detail = f"Last used {ago(state['last_use'], now)}" if state["last_use"] else "Not used yet"
        if broken:
            self.show_summary("editor", "Main doesn't compile", "error", "The editor runs the last good build")
        elif holder:
            self.show_summary("editor", f"Editor in use by {holder['client']}", "working",
                              f"{holder['tool']} for {span(now - holder['since'])}")
        elif held:
            self.show_summary("editor", f"Editor leased by {held['holder']}", "turn", held["reason"])
        else:
            self.show_summary("editor", {"Free": "Editor free", "Not answering": "Editor not answering",
                                         "Compiling": "Editor compiling", "In Play mode": "Editor in Play mode"}[word],
                              "warn" if kind in {"warn", "stopped"} else "ok", play_text or detail)

    def all_chats(self):
        chats = []
        for row in self.rows.values():
            for chat in row["chats"]:
                chats.append(dict(chat, worktree=row["name"], worktree_path=row["path"]))
        return chats

    @staticmethod
    def unity_text(chat, now):
        """What the chat last did in Unity through the broker: 'running X', 'X · 4 min ago' or '—'."""
        if chat.get("busy"):
            text = f"running {chat.get('last_tool') or 'a tool'}"
        elif chat.get("last_tool") and chat.get("last_call"):
            text = f"{chat['last_tool']} · {ago(chat['last_call'], now)}"
        else:
            text = "—"
        return text + (" · holds the lease" if chat["holds_lease"] else "")

    def fill_overview_chats(self):
        now = time.time()
        chats = [chat for chat in self.all_chats() if chat["state"] != "Closed" and (
            chat["id"].startswith("pid:") or now - chat["updated_at"] < RECENT_SECONDS)]
        chats.sort(key=lambda chat: (STATE_PRIORITY.index(chat["state"]) if chat["state"] in STATE_PRIORITY else 99,
                                     -chat["updated_at"]))
        selected = self.chat_tree.selection()
        self.chat_tree.delete(*self.chat_tree.get_children())
        for chat in chats:
            self.chat_tree.insert("", "end", iid="ov:" + chat["id"], values=(
                self.chat_name(chat), ui.state_text(chat["state"]), chat["worktree"], self.unity_text(chat, now),
                ago(chat["updated_at"], now), window_label(chat_windows(self.rows[chat["worktree_path"]], chat))),
                tags=(ui.state_key(chat["state"]),))
        if selected and self.chat_tree.exists(selected[0]):
            self.chat_tree.selection_set(selected[0])
            self.chat_tree.focus(selected[0])
        if chats:
            self.chat_empty.pack_forget()
        else:
            self.chat_empty.pack(anchor="w", pady=(ui.px(10), 0))
        counts = {}
        for chat in chats:
            word = "working" if chat["state"].startswith("Working") else chat["state"].lower()
            counts[word] = counts.get(word, 0) + 1
        self.chats_count.configure(text="  ·  ".join(f"{count} {word}" for word, count in counts.items()))
        # As tall as its chats, up to what leaves room for the sections below; more chats scroll.
        room = (self.pages["overview"].winfo_height() - ui.px(530)) // ui.px(32) if hasattr(self, "pages") else 0
        height = max(3, min(len(chats), max(5, room)))
        if int(self.chat_tree.cget("height")) != height:
            self.chat_tree.configure(height=height)
        needs = counts.get("needs you", 0)
        working = counts.get("working", 0)
        if needs:
            self.chip_chats.set(f"{needs} need{'s' if needs == 1 else ''} you", "needs")
            self.show_summary("chats", f"{needs} chat{'s' if needs > 1 else ''} need{'s' if needs == 1 else ''} you",
                              "needs", ", ".join(self.chat_name(chat) for chat in chats if chat["state"] == "Needs you"))
        elif working:
            self.chip_chats.set(f"{working} working", "working")
            self.show_summary("chats", "Nothing needs you", "ok", f"{working} working")
        else:
            self.chip_chats.set(f"{len(chats)} chats" if chats else "No active chats", "idle")
            self.show_summary("chats", "Nothing needs you", "ok", "No chat is working")
        # The rail badge is for what needs you; how many are working is the chip's job.
        self.rail.badge("worktrees", str(needs) if needs else "", "needs")

    @staticmethod
    def chat_name(chat):
        """The chat's own title ('Road events in Core'), else 'Claude Code · 3f2a' or 'Codex · pid 4148'."""
        if chat.get("title"):
            return chat["title"]
        if chat["id"].startswith("pid:"):
            return f"{chat['label']} · pid {chat['id'][4:]}"
        return f"{chat['label']} · {chat['id'].split(':', 1)[-1][-4:]}"

    def overview_chat(self, event=None):
        selected = self.chat_tree.selection()
        item = selected[0] if selected else None
        if event and event.keysym != "Return":
            item = self.chat_tree.identify_row(event.y)
        return next((c for c in self.all_chats() if "ov:" + c["id"] == item), None)

    def update_chat_jump(self, event=None):
        chat = self.overview_chat()
        ready = chat and chat_windows(self.rows[chat["worktree_path"]], chat)
        self.chat_jump.configure(state="normal" if ready else "disabled")

    def open_chat_worktree(self, event=None):
        chat = self.overview_chat(event)
        if chat:
            windows = chat_windows(self.rows[chat["worktree_path"]], chat)
            if windows:
                self.jump_windows(windows)
                return
            self.show_idle.set(True)
            self.show_page("worktrees")
            self.update_rows(list(self.rows.values()))
            target = "chat:" + chat["id"]
            if self.tree.exists(target):
                self.tree.see(target)
                self.tree.selection_set(target)

    # ---------------------------------------------------------------- worktrees

    def build_worktrees(self, page):
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, ui.px(10)))
        entry = ttk.Entry(toolbar, textvariable=self.search, width=34)
        entry.pack(side="left")
        ttk.Label(toolbar, text="  Filter by name or branch", style="Muted.TLabel").pack(side="left")
        ttk.Checkbutton(toolbar, text="Show idle worktrees", variable=self.show_idle,
                        command=lambda: self.update_rows(list(self.rows.values()))).pack(side="left", padx=(ui.px(18), 0))
        self.refresh_button = ttk.Button(toolbar, text="Refresh", command=self.refresh_now)
        self.refresh_button.pack(side="right")
        self.worktree_count = ttk.Label(toolbar, text="", style="Muted.TLabel")
        self.worktree_count.pack(side="right", padx=(0, ui.px(12)))

        card = ui.Card(page)
        card.pack(fill="both", expand=True)
        columns = (("#0", "Worktree / chat", 220, "w"), ("branch", "Branch, or the chat's last Unity call", 230, "w"),
                   ("ai", "State", 110, "w"), ("last_seen", "Last activity", 90, "w"),
                   ("window", "Unity window", 84, "w"))
        frame, self.tree = ui.scrolled_tree(card, columns, marks="ai")
        frame.pack(fill="both", expand=True)
        self.column_titles = {key: title for key, title, *_ in columns}
        for key in self.column_titles:
            self.tree.heading(key, command=lambda column=key: self.sort_worktrees(column))
        self.show_sort_arrows()
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.selection_changed())
        self.tree.bind("<Double-1>", self.double_click)
        self.tree.bind("<Return>", lambda _: self.jump())

        details = ui.Card(page, padding=ui.px(14), border=True)
        details.pack(fill="x", pady=(ui.px(12), 0))
        top = ttk.Frame(details, style="Card.TFrame")
        top.pack(fill="x")
        self.detail_title = ttk.Label(top, text="Select a worktree or chat", style="CardTitle.TLabel")
        self.detail_title.pack(side="left")
        self.detail_pill = ui.Pill(top, "")
        self.detail_pill.pack(side="left", padx=(ui.px(10), 0))
        buttons = ttk.Frame(top, style="Card.TFrame")
        buttons.pack(side="right")
        self.jump_button = ttk.Button(buttons, text="Jump to window", style="Primary.TButton", command=self.jump)
        self.jump_button.pack(side="right")
        self.open_button = ttk.Button(buttons, text="Open folder", command=self.open_folder)
        self.open_button.pack(side="right", padx=(0, ui.px(6)))
        self.start_player_button = ttk.Button(buttons, text="Start player", command=self.start_player)
        self.start_player_button.pack(side="right", padx=(0, ui.px(6)))
        self.pause_button = ttk.Button(buttons, text="Pause AI", command=lambda: self.choose_session("pause"))
        self.resume_button = ttk.Button(buttons, text="Resume AI", command=lambda: self.choose_session("resume"))
        self.recover_button = ttk.Button(buttons, text="Recover all", command=self.recover_all)
        if self.connected:  # these need a Codex control host; hidden otherwise
            for button in (self.recover_button, self.resume_button, self.pause_button):
                button.pack(side="right", padx=(0, ui.px(6)))
        self.detail_text = ttk.Label(details, text="Double-click a row with a Unity window to bring it forward.",
                                     style="CardMuted.TLabel", justify="left")
        self.detail_text.pack(anchor="w", pady=(ui.px(8), 0))

    def is_idle(self, row, now):
        recent = any(chat["state"] in ACTIVE_STATES or now - chat["updated_at"] < IDLE_WORKTREE_SECONDS
                     for chat in row["chats"])
        return not (row.get("is_main") or row["windows"] or recent)

    def priority(self, row):
        state = ai_status(row["chats"]).split(" (")[0]
        rank = STATE_PRIORITY.index(state) if state in STATE_PRIORITY else len(STATE_PRIORITY)
        return (rank, -self.last_seen(row))

    def last_seen(self, row):
        return max((chat["updated_at"] for chat in row["chats"]), default=0)

    def worktree_sort_key(self, row):
        column = self.sort_column
        if column == "#0":
            return (not row.get("is_main"), row["name"].casefold())
        if column == "branch":
            return row["branch"].casefold()
        if column == "last_seen":
            return -self.last_seen(row)
        if column == "window":
            return (not row["windows"], ", ".join(item["kind"] for item in row["windows"]))
        return (not row.get("is_main"), *self.priority(row))

    def update_rows(self, rows):
        first = not self.rows
        self.rows = {row["path"]: row for row in rows}
        now = time.time()
        query = self.search.get().strip().casefold()
        shown = [row for row in rows if (self.show_idle.get() or not self.is_idle(row, now))
                 and (not query or query in row["name"].casefold() or query in row["branch"].casefold())]
        keep = {row["path"] for row in shown}
        for key in self.tree.get_children():
            if key not in keep:
                self.tree.delete(key)
        for index, row in enumerate(sorted(shown, key=self.worktree_sort_key, reverse=self.sort_reverse)):
            key = row["path"]
            status = ai_status(row["chats"])
            title = f"{row['name']}   ·   Main Unity" if row.get("is_main") else row["name"]
            values = (row["branch"], ui.state_text(status) if row["chats"] else status, ago(self.last_seen(row), now),
                      ", ".join(item["kind"] for item in row["windows"]) or "—")
            tags = (ui.state_key(status) if row["chats"] else "muted",)
            if self.tree.exists(key):
                self.tree.item(key, text=title, values=values, tags=tags)
                if self.tree.index(key) != index:
                    self.tree.move(key, "", index)
            else:
                self.tree.insert("", index, iid=key, text=title, values=values, tags=tags)
            children = set(self.tree.get_children(key))
            for chat in sorted(row["chats"], key=lambda item: item["updated_at"], reverse=True):
                if chat["state"] == "Closed" and not self.show_idle.get():
                    continue
                child = "chat:" + chat["id"]
                children.discard(child)
                details = (self.unity_text(chat, now), ui.state_text(chat["state"]), ago(chat["updated_at"], now),
                           window_label(chat_windows(row, chat)))
                tag = (ui.state_key(chat["state"]),)
                if self.tree.exists(child):
                    self.tree.item(child, text=self.chat_name(chat), values=details, tags=tag)
                else:
                    self.tree.insert(key, "end", iid=child, text=self.chat_name(chat), values=details, tags=tag)
                    self.tree.item(key, open=chat["state"] in {"Needs you", "Working"} or row.get("is_main"))
            for child in children:
                self.tree.delete(child)
        hidden = len(rows) - len(shown)
        self.worktree_count.configure(text=f"{len(shown)} shown" + (f" · {hidden} idle hidden" if hidden else ""))
        if first:
            self.message.set(f"Found {len(rows)} worktrees of {PROJECT_NAME}.")
        self.fill_overview_chats()
        self.selection_changed(quiet=True)

    def sort_worktrees(self, column):
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column, self.sort_reverse = column, False
        self.show_sort_arrows()
        self.update_rows(list(self.rows.values()))

    def show_sort_arrows(self):
        for key, title in self.column_titles.items():
            arrow = ("  ▲" if self.sort_reverse else "  ▼") if key == self.sort_column else ""
            self.tree.heading(key, text=title + arrow)

    def selected_row(self):
        selected = self.tree.selection()
        if not selected or not self.tree.exists(selected[0]):
            return None
        return self.rows.get(self.tree.parent(selected[0]) or selected[0])

    def selected_chat(self):
        selected = self.tree.selection()
        row = self.selected_row()
        if not row or not selected[0].startswith("chat:"):
            return None
        return next((chat for chat in row["chats"] if chat["id"] == selected[0][5:]), None)

    def selected_windows(self):
        row = self.selected_row()
        if not row:
            return []
        chat = self.selected_chat()
        return chat_windows(row, chat) if chat else row["windows"]

    def selected_sessions(self):
        row = self.selected_row()
        if not row:
            return []
        chat = self.selected_chat()
        if chat is not None:
            return [chat["session"]] if chat.get("session") else []
        return row["sessions"]

    def selection_changed(self, quiet=False):
        row, chat = self.selected_row(), self.selected_chat()
        if row is None:
            self.detail_title.configure(text="Select a worktree or chat")
            self.detail_pill.set("")
            self.detail_text.configure(text="Double-click a row with a Unity window to bring it forward.")
        elif chat is not None:
            self.detail_title.configure(text=f"{self.chat_name(chat)} in {row['name']}")
            self.detail_pill.set(chat["state"], ui.state_key(chat["state"]))
            lines = [chat["detail"], f"Last activity {ago(chat['updated_at'])}"]
            if chat["holds_lease"]:
                lines.append("Holds the editor lease")
            self.detail_text.configure(text="   ·   ".join(lines))
        else:
            status = ai_status(row["chats"])
            self.detail_title.configure(text=row["name"] + ("  (Main Unity)" if row.get("is_main") else ""))
            self.detail_pill.set(status, ui.state_key(status) if row["chats"] else "idle")
            windows = ", ".join(f"{item['kind']} (PID {item['pid']})" for item in row["windows"]) or "no Unity window"
            self.detail_text.configure(text=f"{row['path']}   ·   {row['branch']}   ·   {windows}")
        if not quiet and row is not None:
            self.message.set(row["path"])
        self.update_buttons()

    def update_buttons(self):
        row = self.selected_row()
        idle = self.control_task is None
        self.jump_button.configure(state="normal" if self.selected_windows() else "disabled")
        self.open_button.configure(state="normal" if row else "disabled")
        can_start = idle and row and row["path"] in self.player_routes and not any(
            item["kind"] == "Player" for item in row["windows"])
        self.start_player_button.configure(state="normal" if can_start else "disabled")
        self.refresh_button.configure(state="normal" if idle else "disabled")
        ready = self.connected and idle
        has_sessions = bool(self.selected_sessions())
        self.pause_button.configure(state="normal" if ready and has_sessions else "disabled")
        self.resume_button.configure(state="normal" if ready and has_sessions else "disabled")
        self.recover_button.configure(state="normal" if ready and not self.recovery_queue and not self.recovering
                                      and any(r["sessions"] for r in self.rows.values()) else "disabled")
        if self.editor is not None:
            self.show_editor()

    def open_folder(self):
        row = self.selected_row()
        if row:
            os.startfile(row["path"])  # Explorer, not a console program

    # ---------------------------------------------------------------- activity

    def build_activity(self, page):
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, ui.px(10)))
        box = ttk.Combobox(toolbar, textvariable=self.activity_filter, state="readonly", width=24,
                           values=("All calls", "Editor calls", "Slow, failed or cut off", "Editor guard"))
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda _: self.poll_activity(reschedule=False))
        self.activity_summary = ttk.Label(toolbar, text="", style="Muted.TLabel")
        self.activity_summary.pack(side="left", padx=(ui.px(16), 0))
        card = ui.Card(page)
        card.pack(fill="both", expand=True)
        frame, self.activity_tree = ui.scrolled_tree(card, (
            ("time", "Time", 90, "w"), ("who", "Chat", 130, "w"), ("worktree", "Worktree", 170, "w"),
            ("tool", "Tool or event", 200, "w"), ("took", "Took", 80, "e"), ("result", "Result", 300, "w")),
            show="headings",
            stretch=("worktree", "tool", "result"), marks="result")
        frame.pack(fill="both", expand=True)
        ttk.Label(page, text="Every broker call is logged (no arguments or results). Calls are cut off at their "
                  "limit: 4 min by default, longer for tests, builds and refreshes.", style="Muted.TLabel").pack(
            anchor="w", pady=(ui.px(8), 0))

    def poll_activity(self, reschedule=True):
        try:
            self.fill_activity()
        except Exception as error:  # noqa: BLE001 - shown, never fatal
            self.activity_summary.configure(text=f"Couldn't read the log: {error}")
        if reschedule:
            self.root.after(3000, self.poll_activity)

    @staticmethod
    def activity_files():
        import activity

        return activity.LOG, EDITOR_FILES / "editor-guard.jsonl"

    def read_activity(self):
        """Parse the call log and the guard log into events (newest first). Only called when a file changed."""
        import activity
        import editor_holder
        from presence import client_label

        log, guard_log = self.activity_files()
        calls = tail_jsonl(log)
        guard = tail_jsonl(guard_log, 65536)
        events = []
        for call in calls:
            limit = editor_holder.limit_for(call.get("tool", ""))
            seconds = call.get("seconds", 0)
            if call.get("ok"):
                result, kind = ("Slow" if seconds >= SLOW_CALL_SECONDS else "OK"), (
                    "warn" if seconds >= SLOW_CALL_SECONDS else "ok")
            elif seconds >= limit - 1:
                result, kind = "Cut off at its limit: the editor didn't answer", "error"
            else:
                reason = (call.get("error") or "").split("\n")[0]
                result, kind = (f"Failed: {reason}" if reason else "Failed"), "error"
            editor_call = call.get("tool") not in activity.NON_EDITOR
            events.append({"time": call.get("time", 0), "who": client_label(call.get("client")) if call.get("client")
                           else call.get("route", "—"), "worktree": Path(call.get("worktree") or "").name or "—",
                           "tool": call.get("tool", "?"), "took": span(seconds) if seconds >= 1 else f"{seconds:.2f} s",
                           "result": result, "kind": kind, "editor": editor_call, "guard": False})
        for item in guard:
            what = {"stop": "Stopped Play mode", "warn": "Warned it will stop Play mode"}.get(
                item.get("action"), "Turned run-in-background on")
            events.append({"time": item.get("time", 0), "who": "Editor guard", "worktree": "Main Unity",
                           "tool": what, "took": "", "result": item.get("reason", ""), "kind": "warn",
                           "editor": True, "guard": True})
        events.sort(key=lambda event: event["time"], reverse=True)
        self.activity_events, self.activity_calls = events, calls
        self.activity_problems = [event["time"] for event in events if event["kind"] == "error" and not event["guard"]]

    @staticmethod
    def event_time(event, now):
        stamp = datetime.fromtimestamp(event["time"])
        return stamp.strftime("%H:%M:%S") if now - event["time"] < 86400 else stamp.strftime("%d %b %H:%M")

    @staticmethod
    def event_tag(event):
        return "quiet" if event["kind"] == "warn" else event["kind"]  # "warn" would tint the whole row

    def fill_activity(self):
        signature = []
        for path in self.activity_files():
            try:
                stat = os.stat(path)
                signature.append((stat.st_size, stat.st_mtime_ns))
            except OSError:
                signature.append(None)
        signature = tuple(signature)
        if signature != self.activity_signature:
            self.read_activity()
            self.activity_signature = signature
        now = time.time()
        problems = sum(1 for stamp in self.activity_problems if now - stamp < 3600)
        self.rail.badge("activity", str(problems) if problems else "", "error")
        if self.page == "overview" and self.recent_shown != signature:
            self.recent_tree.delete(*self.recent_tree.get_children())
            for event in self.activity_events[:40]:
                self.recent_tree.insert("", "end", values=(self.event_time(event, now), event["tool"], event["worktree"],
                                                           event["took"], ui.state_text(event["result"])),
                                        tags=(self.event_tag(event),))
            self.recent_shown = signature
        self.recent_summary.configure(text=f"{problems} failed in the last hour" if problems else "")
        if self.page != "activity":
            return
        events, mode = self.activity_events, self.activity_filter.get()
        if self.activity_shown != (signature, mode):
            shown = [event for event in events if mode == "All calls"
                     or mode == "Editor calls" and event["editor"] and not event["guard"]
                     or mode == "Slow, failed or cut off" and event["kind"] in {"warn", "error"} and not event["guard"]
                     or mode == "Editor guard" and event["guard"]][:500]
            tree = self.activity_tree
            tree.delete(*tree.get_children())
            for event in shown:
                tree.insert("", "end", values=(self.event_time(event, now), event["who"], event["worktree"], event["tool"], event["took"],
                                               ui.state_text(event["result"])), tags=(self.event_tag(event),))
            self.activity_shown = (signature, mode)
        # The summary is about the last hour, so it is recounted every poll (cheap: no parsing, no table rebuild).
        hour = [event for event in events if now - event["time"] < 3600 and not event["guard"]]
        slowest = max((call for call in self.activity_calls if now - call.get("time", 0) < 3600),
                      key=lambda call: call.get("seconds", 0), default=None)
        parts = [f"Last hour: {len(hour)} calls", f"{problems} failed or cut off"]
        if slowest and slowest.get("seconds", 0) >= 1:
            parts.append(f"longest {span(slowest['seconds'])} ({slowest.get('tool')})")
        self.activity_summary.configure(text="  ·  ".join(parts))

    # ---------------------------------------------------------------- usage

    USAGE_PERIODS = {"Today": 1, "Last 2 days": 2, "Last 7 days": 7}

    USAGE_TOOLS = {"claude": "Claude Code", "codex": "ChatGPT (Codex)"}

    def build_usage(self, page):
        self.usage_view = ui.ScrollPage(page, width=ui.px(1020))
        page = self.usage_view.page
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, ui.px(10)))
        for variable, values, width in ((self.usage_period, tuple(self.USAGE_PERIODS), 14),
                                        (self.usage_scope, ("All projects", PROJECT_NAME), 22)):
            box = ttk.Combobox(toolbar, textvariable=variable, state="readonly", width=width, values=values)
            box.pack(side="left", padx=(0, ui.px(8)))
            box.bind("<<ComboboxSelected>>", lambda _: self.render_usage())
        self.usage_summary = ttk.Label(toolbar, text="Reading transcripts (the first time takes a few minutes)",
                                       style="Muted.TLabel")
        self.usage_summary.pack(side="left", padx=(ui.px(8), 0))
        # One card per tool: each has its own plan, and their tokens aren't worth the same.
        top = ttk.Frame(page)
        top.pack(fill="x", pady=(0, ui.px(18)))
        top.columnconfigure((0, 1), weight=1, uniform="usage")
        self.usage_cards = {}
        for column, (key, title) in enumerate(self.USAGE_TOOLS.items()):
            card = ui.Card(top, title, border=True)
            card.grid(row=0, column=column, sticky="nsew", padx=(ui.px(14) if column else 0, 0))
            figure = ttk.Frame(card, style="Card.TFrame")
            figure.pack(fill="x")
            big = ttk.Label(figure, text="—", style="Figure.TLabel")
            big.pack(side="left")
            ttk.Label(figure, text="new tokens", style="CardMuted.TLabel").pack(side="left", padx=(ui.px(6), 0),
                                                                             pady=(ui.px(8), 0))
            detail = ttk.Label(card, text="", style="CardMuted.TLabel", justify="left")
            detail.pack(anchor="w", pady=(ui.px(2), 0))
            limit = ui.MeterRow(card)
            limit.pack(fill="x", pady=(ui.px(12), 0))
            self.usage_cards[key] = (big, detail, limit)
        card = ui.Card(page, "By project")
        card.pack(fill="x", pady=(0, ui.px(18)))
        frame, self.usage_worktrees = ui.scrolled_tree(card, (
            ("worktree", "Folder", 260, "w"), ("claude", "Claude Code", 100, "e"), ("codex", "ChatGPT (Codex)", 130, "e"),
            ("read", "Cache reads", 100, "e"), ("calls", "Calls", 70, "e"), ("chats", "Chats", 60, "e")),
            height=3, show="headings")
        frame.pack(fill="x")
        card = ui.Card(page, "By chat")
        card.pack(fill="both", expand=True)
        frame, self.usage_chats = ui.scrolled_tree(card, (
            ("chat", "Chat", 160, "w"), ("tool", "App", 72, "w"), ("model", "Model", 120, "w"),
            ("worktree", "Folder", 105, "w"), ("new", "New tokens", 90, "e"), ("write", "Cache writes", 95, "e"),
            ("read", "Cache reads", 90, "e"), ("output", "Output", 62, "e"), ("images", "Images", 62, "e"),
            ("calls", "Calls", 62, "e"), ("last", "Last call", 104, "w")), height=3, show="headings",
            stretch=("chat", "model", "worktree"))
        frame.pack(fill="both", expand=True)
        note = ttk.Label(page, text="New tokens are input, cache writes and output. Cache reads are the chat's earlier "
                         "messages sent again with every call: many, but cheap. Counted from Claude Code's and Codex's own "
                         "records on this PC, subagents included. Chats on the ChatGPT and Claude websites and apps aren't "
                         "recorded here, so they can't be counted.", style="Muted.TLabel", justify="left")
        note.pack(anchor="w", fill="x", pady=(ui.px(8), 0))
        note.bind("<Configure>", lambda event: note.configure(wraplength=max(ui.px(300), event.width)))
        self.usage_view.watch()

    def usage_paths(self):
        return [row["path"] for row in self.worktree_cache] or [str(REPOSITORY)]

    def poll_usage(self, reschedule=True):
        # Once at the start, so the long first scan is under way, then only while the page is showing.
        if self.usage_future is None and (self.page == "usage" or self.usage_data is None):
            import usage
            self.usage_future = self.usage_executor.submit(usage.refresh_apart)
            self.root.after(300, self.finish_usage)
        if reschedule:
            self.root.after(60000, self.poll_usage)

    def finish_usage(self):
        if not self.usage_future.done():
            self.root.after(300, self.finish_usage)
            return
        try:
            self.usage_data = self.usage_future.result()
            self.render_usage()
        except Exception as error:  # noqa: BLE001 - shown, never fatal
            self.usage_summary.configure(text=f"Couldn't read the transcripts: {error}")
        self.usage_future = None

    @staticmethod
    def iso_time(stamp):
        try:
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            return None

    def render_usage(self):
        import usage
        if self.usage_data is None:
            return
        paths, short, now = self.usage_paths(), usage.short, time.time()
        report = usage.summarize(self.usage_data, paths, self.USAGE_PERIODS.get(self.usage_period.get(), 1),
                                 project_only=self.usage_scope.get() != "All projects")
        name = self.folder_names(report["folders"])
        for tool, (big, detail, _) in self.usage_cards.items():
            sums = report["tools"][tool]
            big.configure(text=short(usage.new_tokens(sums)))
            detail.configure(text=f"{short(sums[usage.INPUT])} input  ·  {short(sums[usage.CACHE_WRITE])} cache writes  ·  "
                                  f"{short(sums[usage.OUTPUT])} output\n{short(sums[usage.CACHE_READ])} cache reads  ·  "
                                  f"{sums[usage.CALLS]:,} calls")
        self.usage_cards["claude"][2].set(*self.claude_limit(report["limits"].get("claude"), now))
        self.usage_cards["codex"][2].set(*self.codex_limit(report["limits"].get("codex"), now))

        counts = {}
        for chat in report["chats"]:
            counts[chat["folder"]] = counts.get(chat["folder"], 0) + 1
        tree = self.usage_worktrees
        tree.delete(*tree.get_children())
        rows = sorted(report["folders"].items(), key=lambda item: -sum(map(usage.new_tokens, item[1].values())))
        tree.configure(height=max(1, min(5, len(rows))))
        for path, tools in rows:
            used = {tool: usage.new_tokens(sums) for tool, sums in tools.items()}
            tree.insert("", "end", values=(name(path), *(short(used[tool]) if used[tool] else "—" for tool in self.USAGE_TOOLS),
                                           short(sum(sums[usage.CACHE_READ] for sums in tools.values())),
                                           f"{sum(sums[usage.CALLS] for sums in tools.values()):,}", counts.get(path, 0)))
        tree = self.usage_chats
        tree.delete(*tree.get_children())
        for chat in report["chats"][:300]:
            sums, last = chat["sums"], self.iso_time(chat["last"])
            title = (f"Codex CLI runs ({chat['runs']:,})" if chat["runs"]
                     else chat["title"] or f"Untitled {chat['session'][-6:]}")
            if chat["subagent_tokens"]:
                title += f"  (subagents {short(chat['subagent_tokens'])})"
            tree.insert("", "end", values=(title, {"claude": "Claude", "codex": "ChatGPT"}[chat["tool"]], chat["model"],
                                           name(chat["folder"]), short(usage.new_tokens(sums)), short(sums[usage.CACHE_WRITE]),
                                           short(sums[usage.CACHE_READ]), short(sums[usage.OUTPUT]), sums[usage.IMAGES] or "",
                                           f"{sums[usage.CALLS]:,}", ago(last, now) if last else ""))
        scanned = report.get("scanned_at")
        self.usage_summary.configure(text=f"Since {report['since']}  ·  read {ago(scanned, now) if scanned else '—'}")

    @staticmethod
    def folder_names(folders):
        """A function from folder to its name; folders that share a name get their parent's too."""
        main, plain = str(REPOSITORY).lower(), {}
        for path in folders:
            plain[path] = f"{PROJECT_NAME} (main)" if path.lower() == main else Path(path).name or path
        shared = [text for text in plain.values() if list(plain.values()).count(text) > 1]
        return lambda path: "\\".join(Path(path).parts[-2:]) if plain.get(path) in shared else plain.get(path, path)

    def claude_limit(self, limit, now):
        """Claude Code only logs hitting a limit, never how much of it is used: (text, fraction, colour) for its row."""
        kinds = {"five_hour": "5-hour", "seven_day": "weekly", "seven_day_overage_included": "weekly"}
        if not limit:
            return "Plan limit  not reached this week  ·  Claude Code doesn't record how much is used", None
        kind = kinds.get(limit.get("rateLimitType"), (limit.get("rateLimitType") or "plan").replace("_", " "))
        resets, hit = limit.get("resetsAt") or 0, self.iso_time(limit.get("at"))
        if resets > now:
            return f"Plan limit  {kind} limit reached  ·  resets {self.when(resets, now)}", 1.0
        return (f"Plan limit  not reached now  ·  last hit the {kind} limit {ago(hit, now)}  ·  "
                "Claude Code doesn't record how much is used"), None

    def codex_limit(self, limit, now):
        window = (limit or {}).get("primary") or {}
        if not window:
            return "Plan limit  no reading this week", None
        minutes, resets = int(window.get("window_minutes") or 0), window.get("resets_at") or 0
        kind = "Weekly" if minutes >= 7 * 1440 else f"{minutes // 60}-hour" if minutes else "Plan"
        seen = self.iso_time(limit.get("at"))
        if resets and resets < now:
            return f"{kind} limit  has reset since the last reading  ·  read {ago(seen, now)}", 0.0
        used = float(window.get("used_percent") or 0)
        return (f"{kind} limit  {used:.0f}% used  ·  resets {self.when(resets, now) if resets else '?'}  ·  "
                f"read {ago(seen, now)}"), used / 100

    @staticmethod
    def when(stamp, now):
        return datetime.fromtimestamp(stamp).strftime("%H:%M" if stamp - now < 86400 else "%a %d %b %H:%M")

    # ---------------------------------------------------------------- machine

    def build_machine(self, parent):
        self.machine_parent = parent
        self.resource_detail = None
        parent.winfo_toplevel().bind("<Escape>", lambda _: self.close_resource(), add="+")
        view = ui.ScrollPage(parent, width=ui.px(968))
        view.enabled = lambda: self.resource_detail is None
        self.build_machine_content(view.page)
        view.watch()

    def build_machine_content(self, page):
        self.machine_banner = tk.Label(page, text="", anchor="w", justify="left", padx=ui.px(14), pady=ui.px(10),
                                       font=(self.fonts["ui"], 10, "bold"))
        self.machine_banner.bind("<Configure>", lambda event: self.machine_banner.configure(
            wraplength=max(ui.px(300), event.width - ui.px(30))))
        self.machine_errors = tk.Label(page, text="", anchor="w", justify="left", padx=ui.px(14), pady=ui.px(8),
                                       font=(self.fonts["ui"], 10, "bold"))
        ui.themed(self.machine_errors, foreground=lambda: ui.STATES["error"][0], background=lambda: ui.STATES["error"][1])
        self.machine_errors.bind("<Configure>", lambda event: self.machine_errors.configure(
            wraplength=max(ui.px(300), event.width - ui.px(30))))
        # First what can be started (and what limits it), then the cards, then every Unity process.
        self.capacity = ttk.Label(page, text="", style="TLabel", font=(self.fonts["display"], 13),
                                  wraplength=ui.px(900), justify="left")
        self.capacity.pack(anchor="w", fill="x")
        self.capacity_basis = ttk.Label(page, text="", style="Muted.TLabel", wraplength=ui.px(900), justify="left")
        self.capacity_basis.pack(anchor="w", fill="x", pady=(ui.px(2), ui.px(12)))
        for label in (self.capacity, self.capacity_basis):
            label.bind("<Configure>", lambda event, label=label: label.configure(wraplength=event.width))
        self.build_window_controls(page)
        self.disk_note = ""
        self.graph_history = deque(maxlen=65)
        self.graphs = {}
        self.graph_sources = {"cpu": "cpu", "memory": "memory"}
        self.graph_error = ttk.Label(page, style="Warn.TLabel", wraplength=ui.px(900))
        top = self.machine_top = ttk.Frame(page)
        top.pack(fill="x")
        self.machine_cards, self.gpu_users, self.gpu_sections = {}, {}, {}
        self.build_resource_card("cpu", "CPU", 0, 1)
        self.build_resource_card("memory", "Memory", 1, 2)
        self.build_unity_table(page)
        # Who uses each resource: one list per card above, in the same columns.
        lists = self.machine_lists = ttk.Frame(page)
        lists.pack(fill="x", pady=(ui.px(22), 0))
        self.cpu_rows = self.process_rows(self.build_resource_list("Busiest processes", 0), ("Process", "CPU"), 5)
        storage = self.build_resource_list("Storage", 1)
        for _ in range(2):  # the page file and its drive: shown with memory, since they back it
            self.machine_cards["memory"][1].append(self.meter_row(storage))
        self.fit_machine_columns(2)
        footer = ttk.Frame(page)
        footer.pack(fill="x", pady=(ui.px(20), 0))
        self.gpu_note = ttk.Label(footer, text="", style="Muted.TLabel", wraplength=ui.px(900), justify="left")
        self.gpu_note.pack(anchor="w", fill="x", pady=(0, ui.px(4)))
        self.gpu_note.bind("<Configure>", lambda event: self.gpu_note.configure(wraplength=event.width))
        self.consumers = ttk.Label(footer, text="", style="Muted.TLabel", wraplength=ui.px(900), justify="left")
        self.consumers.pack(anchor="w", fill="x")
        # Many leftover command-line helpers (dotnet, powershell, python, claude…), with their count and reservation.
        self.helper_warning = ttk.Label(footer, text="", style="Warn.TLabel", wraplength=ui.px(900), justify="left")
        for label in (self.consumers, self.helper_warning):
            label.bind("<Configure>", lambda event, label=label: label.configure(wraplength=max(ui.px(300), event.width)))

    def build_unity_table(self, page):
        card = ui.Card(page, "Unity processes")
        card.pack(fill="x", pady=(ui.px(22), 0))
        # "Reserved" is private commit (what RAM plus the page file must back, and what grows the page file); "in RAM" is
        # the working set. A parked editor can reserve 12 GB while only 3 GB is in RAM, so the table sorts by reserved.
        ttk.Label(card.header, text="Totals include helpers", style="CardMuted.TLabel").pack(side="right")
        columns = (("#0", "Project", 170, "w"), ("kind", "Process", 86, "w"), ("pid", "PID", 74, "w"),
                   ("cpu", "CPU", 72, "e"), ("commit", "Reserved", 103, "e"), ("ram", "In RAM", 94, "e"),
                   ("helpers", "Helpers (reserved)", 145, "e"), ("gpu", "GPU memory", 110, "e"),
                   ("note", "Note", 125, "w"))
        frame, self.performance_table = ui.scrolled_tree(card, columns, height=2)
        frame.pack(fill="x")
        self.performance_titles = {key: title for key, title, *_ in columns}
        for key in self.performance_titles:
            self.performance_table.heading(key, command=lambda column=key: self.sort_performance(column))
        self.show_performance_arrows()

    def build_resource_card(self, key, title, position, count):
        card = ui.Card(self.machine_top, title, padding=ui.px(14), border=True)
        card.grid(row=position // 4, column=position % 4, sticky="nsew",
                  padx=(ui.px(10) if position % 4 else 0, 0), pady=(ui.px(10) if position >= 4 else 0, 0))
        card.header.bind("<Configure>", lambda event: card.title.configure(wraplength=max(ui.px(100), event.width)))
        title = {"cpu": "Utilization", "memory": "RAM in use"}.get(key, "Busiest engine")
        graph = ui.HistoryGraph(card, title, command=lambda: self.open_resource(key))
        graph.pack(fill="x", pady=(0, ui.px(8)))
        self.graphs[key] = graph
        self.machine_cards[key] = (card, [self.meter_row(card) for _ in range(count)])
        return card

    @staticmethod
    def meter_row(parent):
        row = ui.MeterRow(parent)
        row.pack(fill="x", pady=(ui.px(10), 0))
        return row

    def build_resource_list(self, title, position):
        section = ui.Card(self.machine_lists, title)
        section.grid(row=position // 4, column=position % 4, sticky="new",
                     padx=(ui.px(24) if position % 4 else 0, 0), pady=(ui.px(18) if position >= 4 else 0, 0))
        section.header.bind("<Configure>", lambda event: section.title.configure(wraplength=max(ui.px(100), event.width)))
        return section

    def build_window_controls(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, ui.px(12)))
        ttk.Label(bar, text="Player windows · 2×2").pack(side="left")
        choices = {"Secondary monitor": "secondary", "Primary monitor": "primary", "Off": "off"}
        for display in player_layout.monitors():
            x, y, right, bottom = display["Monitor"]
            name = display["Device"].split("\\")[-1]
            role = "primary" if display["Flags"] & 1 else "secondary"
            choices[f"{name} · {right-x}×{bottom-y} · {role}"] = display["Device"]
        layout = player_layout.settings()
        if layout["monitor"] not in choices.values():
            choices[f"{layout['monitor']} (disconnected)"] = layout["monitor"]
        monitor = ttk.Combobox(bar, values=list(choices), width=34, state="readonly")
        monitor.current(list(choices.values()).index(layout["monitor"]))
        monitor.pack(side="left", padx=ui.px(10))
        overflow = tk.BooleanVar(bar, value=layout["overflow"])

        def save(event=None):
            choice = choices[monitor.get()]
            write_json(player_layout.SETTINGS, {"monitor": choice, "overflow": overflow.get()})
            checkbox.configure(state="disabled" if choice == "off" else "normal")
            self.message.set("Window layout saved for new broker players in all sessions.")

        checkbox = ttk.Checkbutton(bar, text="Use other monitors when full", variable=overflow, command=save,
                                   state="disabled" if layout["monitor"] == "off" else "normal")
        checkbox.pack(side="left")
        monitor.bind("<<ComboboxSelected>>", save)

    def fit_machine_columns(self, cards):
        """Share the width between the cards there are, so one GPU doesn't leave a quarter of the page empty."""
        for frame in (self.machine_top, self.machine_lists):
            for column in range(4):
                used = column < max(2, min(4, cards))
                frame.columnconfigure(column, weight=int(used), uniform="machine" if used else "")

    def process_rows(self, card, headings, count):
        grid = ttk.Frame(card, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1)
        rows = []
        for row in range(count + 1):
            cells = []
            for column, title in enumerate(headings):
                label = ttk.Label(grid, text=title if not row else "", anchor="e" if column else "w",
                                  style="CardMuted.TLabel" if not row else "Card.TLabel",
                                  font=(self.fonts["ui"], 9 if row else 8))
                label.grid(row=row, column=column, sticky="ew", padx=(ui.px(5) if column else 0, 0))
                if row and not column:
                    label.bind("<Configure>", lambda event: event.widget.configure(wraplength=max(ui.px(50), event.width)))
                cells.append(label)
            if row:
                rows.append(cells)
        return rows

    def build_gpu_card(self, index):
        key = f"gpu{index}"
        self.build_resource_card(key, "GPU", index + 2, 2)
        section = self.build_resource_list("GPU memory", index + 2)
        rows = self.process_rows(section, ("Process", "Ded. MiB", "Shared MiB"), GPU_USERS_ON_CARD)
        detail = ttk.Label(section, style="CardMuted.TLabel", font=(self.fonts["ui"], 8), justify="left")
        detail.pack(fill="x")
        detail.bind("<Configure>", lambda event: detail.configure(wraplength=max(ui.px(100), event.width)))
        self.gpu_users[key] = rows, detail
        self.gpu_sections[key] = section

    def render_gpu_processes(self, key, users):
        rows, detail = self.gpu_users[key]
        notes = []
        for index, (name, dedicated, shared) in enumerate(rows):
            if index >= len(users):
                for cell in (name, dedicated, shared):
                    cell.grid_remove()
                continue
            user = users[index]
            process = user["name"].removesuffix(".exe")
            name.configure(text=process)
            name.grid()
            for cell, field in ((dedicated, "dedicated"), (shared, "shared")):
                value = user[field]
                cell.configure(text=f"{value / (1024 ** 2):,.1f}" if value is not None else "—")
                cell.grid()
            if user["label"]:
                notes.append(f"{process} · {user['label']}")
        if len(users) > len(rows):
            notes.append(f"+{len(users) - len(rows)} more processes")
        detail.configure(text="\n".join(notes) if users else "No process memory counters available")

    def poll_graphs(self):
        if self.page in {"overview", "machine"} and self.graph_future is None:
            self.graph_future = self.graph_executor.submit(self.activity_sampler.read)
            self.root.after(50, self.finish_graphs)
        self.root.after(1000, self.poll_graphs)

    def finish_graphs(self):
        if not self.graph_future.done():
            self.root.after(50, self.finish_graphs)
            return
        try:
            stamp, values, error = self.graph_future.result()
        except Exception as problem:
            stamp, values, error = time.monotonic(), {}, f"Activity unavailable: {problem}"
        self.graph_future = None
        cpu = values.get("cpu")
        if cpu is None:
            self.chip_cpu.set("CPU —", "idle")
        else:
            self.chip_cpu.set(f"CPU {cpu:.0f}%", "ok" if cpu < 75 else "warn" if cpu < 90 else "error")
        if "memory" in values:
            self.chip_memory.configure(text=f"RAM {values['memory']:.0f}%{self.disk_note}")
        self.graph_history.append((stamp, values))
        while self.graph_history[0][0] < stamp - 60:
            self.graph_history.popleft()
        if error:
            self.graph_error.configure(text=error)
            self.graph_error.pack(fill="x", before=self.machine_top)
        else:
            self.graph_error.pack_forget()
        if self.page == "machine":
            self.draw_graphs()

    def open_resource(self, key):
        from resource_detail import ResourceDetail

        if key not in self.graph_sources:
            return
        self.close_resource()
        self.resource_detail = ResourceDetail(self.machine_parent, self.graph_sources[key],
                                              self.close_resource, self.switch_resource)
        self.resource_detail.place(relwidth=1, relheight=1)
        self.resource_detail.lift()
        self.resource_detail.back.focus_set()
        if self.last_sample:
            self.resource_detail.show_sample(self.last_sample)
        self.draw_graphs()

    def switch_resource(self, source):
        for key, current in self.graph_sources.items():
            if current == source:
                self.open_resource(key)
                break

    def close_resource(self):
        if self.resource_detail is None:
            return
        source = self.resource_detail.source
        self.resource_detail.destroy()
        self.resource_detail = None
        self.draw_graphs()
        for key, current in self.graph_sources.items():
            if current == source:
                self.graphs[key].plot.focus_set()
                break

    def draw_graphs(self):
        if self.resource_detail is not None:
            self.resource_detail.show_history(self.graph_history, self.graph_error.cget("text")
                                              if self.graph_error.winfo_manager() else "")
            return
        for key, source in self.graph_sources.items():
            self.graphs[key].update_history(self.graph_history, source)

    def poll_performance(self):
        if self.performance_timer is not None:
            self.root.after_cancel(self.performance_timer)
            self.performance_timer = None
        if self.performance_future is not None or self.page not in {"overview", "machine"}:
            return
        from performance import sample

        self.performance_future = self.performance_executor.submit(sample, list(self.rows.values()))
        self.root.after(150, self.finish_performance)

    def finish_performance(self):
        if not self.performance_future.done():
            self.root.after(150, self.finish_performance)
            return
        try:
            self.render_performance(self.performance_future.result())
        except Exception as error:  # noqa: BLE001 - shown on both pages; the next poll retries
            since = datetime.fromtimestamp(self.last_sample_at).strftime("%H:%M:%S") if getattr(
                self, "last_sample_at", None) else None
            self.show_sample_errors({"Machine sample": f"{error}. " + (
                f"Figures are from {since}; retrying every 5 s." if since else "Retrying every 5 s.")})
        self.performance_future = None
        self.performance_timer = self.root.after(5000, self.poll_performance)

    def show_sample_errors(self, errors):
        """A visible line on Overview's memory card and the Machine page for each part of the sample that failed."""
        text = "\n".join(f"{section} unavailable: {message}" for section, message in (errors or {}).items())
        self.sample_error.configure(text=text)
        self.machine_errors.configure(text=text)
        if text:
            self.sample_error.pack(anchor="w", fill="x", pady=(0, ui.px(8)), before=self.overview_meters["ram"])
            self.machine_errors.pack(fill="x", pady=(0, ui.px(12)), before=self.capacity)
        else:
            self.sample_error.pack_forget()
            self.machine_errors.pack_forget()

    def render_performance(self, sample):
        self.show_sample_errors(sample.get("errors"))
        total, free = sample["total_ram"] / GIB, sample["available_ram"] / GIB
        used = total - free
        low = free < 2.0
        ram_colour = ui.BAD if low else ui.WARN if free < 4.0 else ui.GOOD
        ram_text = f"RAM  {used:.1f} of {total:.1f} GiB  ·  {free:.1f} GiB free"
        from performance import describe

        words = describe(sample)
        levels = {"ok": ui.GOOD, "warn": ui.WARN, "error": ui.BAD}  # explicit: a 98 % full 2 TB drive is fine
        commit_text, commit_fraction = words["commit"], words["commit_fraction"]
        # Overview: what can be started, RAM, reserved memory and the discrete GPU (the one with the most VRAM among
        # GPUs Windows reports as not integrated; a GPU of unknown type is never shown as the discrete one).
        room_level = words.get("room_level", "ok")
        self.room_line.configure(text=words["room_short"], foreground=ui.STATES[room_level][0])
        # The summary already says it; the card repeats it only when it is a warning.
        if room_level == "ok":
            self.room_line.pack_forget()
        elif not self.room_line.winfo_ismapped():
            self.room_line.pack(anchor="w", pady=(0, ui.px(8)), before=self.overview_meters["ram"])
        short, _, more = words["room_short"].partition(", ")
        self.show_summary("room", short, room_level, (f"{more[0].upper()}{more[1:]}  ·  " if more else "") + f"{free:.1f} GiB of RAM free")
        overview = {"ram": (ram_text, used / max(1, total), ram_colour), "commit": (commit_text, commit_fraction, None)}
        gpus = sample["gpus"]
        discrete = max((adapter for adapter in gpus if adapter.get("integrated") is False),
                       key=lambda adapter: adapter["dedicated_max"], default=None)
        if discrete and (discrete["usage"] or {}).get("Dedicated Usage") is not None:
            value, capacity_bytes = discrete["usage"]["Dedicated Usage"], discrete["dedicated_max"]
            overview["gpu"] = (f"{short_gpu_name(discrete['name'])} video memory  "
                               f"{value / GIB:.1f} of {capacity_bytes / GIB:.1f} GiB", value / max(1, capacity_bytes), None)
        for key, row in self.overview_meters.items():
            if key in overview:
                row.set(*overview[key])
                row.pack(fill="x", pady=(0, ui.px(10)))
            else:
                row.pack_forget()
        banners = words["banners"]
        worst = "error" if any(level == "error" for level, _ in banners) else "warn" if banners else "ok"
        # Overview shows only a problem that stops work (low memory, reserved memory nearly full, a full drive);
        # amber notes such as a grown page file stay on the Machine page.
        serious = next((message for level, message in banners if level == "error"), None)
        if serious:
            self.machine_warning.configure(text=serious)
            # Before the RAM row (always packed): room_line is unpacked when there is room, so it can't anchor this.
            self.machine_warning.pack(anchor="w", fill="x", pady=(0, ui.px(8)), before=self.overview_meters["ram"])
        else:
            self.machine_warning.pack_forget()
        ram_level = "error" if low else "warn" if free < 4.0 else "ok"
        chip_level = max(ram_level, worst, key=["ok", "warn", "error"].index)
        self.disk_note = f"  ·  {words['disk'].split('  ')[0]} low" if words["disk_level"] == "error" else ""
        ram_percent = self.graph_history[-1][1].get("memory") if self.graph_history else None
        if ram_percent is None:
            ram_percent = 100 * used / total
        self.chip_memory.set(f"RAM {ram_percent:.0f}%{self.disk_note}", chip_level)
        self.rail.badge("machine", "!" if worst == "error" or low else "", "error")

        # Machine page
        _, cpu_fields = self.machine_cards["cpu"]
        unity_cpu = [item["cpu"] for item in sample["targets"] if item.get("cpu") is not None]
        self.machine_cards["cpu"][0].title.configure(text=f"CPU  ·  {sample['logical_cpus']} threads")
        cpu_fields[0].set(f"Unity editors and players  {sum(unity_cpu):.0f}%" if unity_cpu
                          else "Unity editors and players  —", sum(unity_cpu) / 100 if unity_cpu else 0)
        busiest = sample.get("top_cpu", [])
        for index, (name, share) in enumerate(self.cpu_rows):
            if index < len(busiest):
                process, percent = busiest[index]
                name.configure(text=process.removesuffix(".exe"))
                share.configure(text=f"{percent:.0f}%")
            else:
                name.configure(text="")
                share.configure(text="—" if not busiest and index == 0 else "")
        _, memory_fields = self.machine_cards["memory"]
        memory_fields[0].set(ram_text, used / max(1, total), ram_colour)
        memory_fields[1].set(commit_text, commit_fraction)
        memory_fields[2].set(words["page_file"], words["page_file_fraction"], levels[words["page_file_level"]])
        memory_fields[3].set(words["disk"], words["disk_fraction"], levels[words["disk_level"]])
        self.fit_machine_columns(2 + len(sample["gpus"]))
        for index in range(max(len(sample["gpus"]), len(self.gpu_users))):
            if f"gpu{index}" not in self.machine_cards:
                self.build_gpu_card(index)
            card, fields = self.machine_cards[f"gpu{index}"]
            if index >= len(sample["gpus"]):
                card.outer.grid_remove()
                self.gpu_sections[f"gpu{index}"].outer.grid_remove()
                self.graph_sources.pop(f"gpu{index}", None)
                continue
            adapter = sample["gpus"][index]
            self.graph_sources[f"gpu{index}"] = adapter["luid"]
            gpu_words = words["gpus"][index]
            kind = {True: "  (integrated)", False: "", None: "  (type unknown)"}[gpu_words.get("integrated")]
            card.title.configure(text=short_gpu_name(adapter["name"]) + kind)
            section = self.gpu_sections[f"gpu{index}"]
            section.title.configure(text=f"{short_gpu_name(adapter['name'])} memory")
            section.outer.grid()
            usage = adapter["usage"] or {}
            for row, field, title, capacity_bytes in zip(
                    fields, ("Dedicated Usage", "Shared Usage"), ("Dedicated", "Shared"),
                    (adapter["dedicated_max"], adapter["shared_max"])):
                value = usage.get(field)
                # An integrated GPU's "dedicated" is a small carve-out that is always nearly full: not a warning.
                row.set(f"{title}  {value / GIB:.2f} of {capacity_bytes / GIB:.2f} GiB" if value is not None
                        else f"{title}  —", (value or 0) / max(1, capacity_bytes),
                        ui.GOOD if gpu_words.get("integrated") else None)
            card.outer.grid()
            self.render_gpu_processes(f"gpu{index}", adapter.get("users") or [])
        self.gpu_note.configure(text="GPU process totals can overlap. Shared memory uses system RAM. "
                                     "Model spill into RAM is unverified." if sample["gpus"] else "")
        if banners:
            fg, bg = ui.STATES[worst]
            self.machine_banner.configure(text="\n".join(message for _, message in banners),
                                          foreground=fg, background=bg)
            self.machine_banner.pack(fill="x", pady=(0, ui.px(12)), before=self.capacity)
        else:
            self.machine_banner.pack_forget()
        headline, _, basis = words["capacity"].partition("\n")
        self.capacity.configure(text=headline, foreground=ui.TEXT if room_level == "ok" else ui.STATES[room_level][0])
        self.capacity_basis.configure(text=basis)
        self.consumers.configure(text=words["consumers"])
        if words["helpers"]:
            self.helper_warning.configure(text=words["helpers"])
            if not self.helper_warning.winfo_ismapped():
                self.helper_warning.pack(anchor="w", fill="x", pady=(ui.px(6), 0))
        else:
            self.helper_warning.pack_forget()
        self.last_sample, self.last_sample_at = sample, time.time()
        if self.resource_detail is not None:
            if self.resource_detail.source not in self.graph_sources.values():
                self.close_resource()
            else:
                self.resource_detail.show_sample(sample)
        self.draw_graphs()
        self.fill_performance_table()

    def fill_performance_table(self):
        if not self.last_sample:
            return
        keys = {"#0": lambda item: item["name"].casefold(), "kind": lambda item: item["kind"].casefold(),
                "pid": lambda item: item["pid"], "cpu": lambda item: item.get("cpu") or 0, "ram": lambda item: item["ram"],
                "commit": lambda item: item.get("commit", 0),
                "helpers": lambda item: item.get("helper_commit", 0), "gpu": lambda item: item["gpu"] or 0,
                "note": lambda item: item.get("note", "")}
        self.performance_table.configure(height=max(2, min(8, len(self.last_sample["targets"]))))
        ordered = sorted(self.last_sample["targets"], key=keys[self.performance_sort], reverse=self.performance_reverse)
        table = self.performance_table
        table.delete(*table.get_children())
        for item in ordered:
            gpu = f"{item['gpu'] / GIB:.2f} GiB" if item["gpu"] is not None else "—"
            helpers = (f"{item['helpers']}  ·  {item.get('helper_commit', 0) / GIB:.2f} GiB" if item.get("helpers")
                       else "—")
            cpu = f"{item['cpu']:.1f}%" if item.get("cpu") is not None else "—"
            table.insert("", "end", text=Path(item["name"]).name, values=(
                item["kind"], item["pid"], cpu, f"{item.get('commit', 0) / GIB:.2f} GiB", f"{item['ram'] / GIB:.2f} GiB",
                helpers, gpu, item.get("note", "")),
                tags=("warn",) if item.get("note") else ())

    def sort_performance(self, column):
        if self.performance_sort == column:
            self.performance_reverse = not self.performance_reverse
        else:
            self.performance_sort, self.performance_reverse = column, column in {"cpu", "commit", "ram", "helpers", "gpu", "pid"}
        self.show_performance_arrows()
        self.fill_performance_table()

    def show_performance_arrows(self):
        for key, title in self.performance_titles.items():
            arrow = ("  ▼" if self.performance_reverse else "  ▲") if key == self.performance_sort else ""
            self.performance_table.heading(key, text=title + arrow)

    # ---------------------------------------------------------------- polling

    def read(self):
        started = time.monotonic()
        if started >= self.cache_until:
            try:
                self.worktree_cache = worktrees()
                self.cache_until = started + 10
                self.list_failure = None
            except subprocess.TimeoutExpired as error:
                # git is slow when the machine is paging. Keep the last list (worktrees rarely change) so editor and
                # chat states stay fresh, and retry the list on the next poll instead of in 10 s.
                since, attempts = self.list_failure or (time.time(), 0)
                self.list_failure = (since, attempts + 1)
                self.cache_until = started
                if not self.worktree_cache:
                    raise
                self.list_timeout = error
        rows = snapshot(self.worktree_cache)
        self.read_seconds = time.monotonic() - started
        return rows

    def poll(self):
        if self.future is None:
            self.future = self.executor.submit(self.read)
        if not self.future.done():
            self.root.after(100, self.poll)
            return
        error = None
        try:
            self.update_rows(self.future.result())
            self.updated_at = time.time()
            self.poll_failure = None
        except Exception as failure:  # noqa: BLE001
            error = failure
            if not isinstance(failure, subprocess.TimeoutExpired):
                since, attempts = self.poll_failure or (time.time(), 0)
                self.poll_failure = (since, attempts + 1)
        # A whole refresh that failed, or one that only fell back to the last worktree list after a git timeout.
        failing = self.poll_failure if error is not None and self.poll_failure else self.list_failure
        if failing:
            text = refresh_failure_text(error or self.list_timeout, *failing, have_list=error is None)
            self.failure_text = text
            self.message.set(text)
        elif self.failure_text:
            # Recovered: drop the failure line unless something else has replaced it since.
            if self.message.get() == self.failure_text:
                self.message.set(f"Refresh recovered at {datetime.now():%H:%M:%S}.")
            self.failure_text = None
        self.future = None
        self.root.after(2000, self.poll)

    def poll_editor(self):
        if self.editor_future is None and time.monotonic() >= self.editor_until:
            self.editor_future = self.editor_executor.submit(editor_state.read)
        if self.editor_future is not None and self.editor_future.done():
            try:
                self.editor = self.editor_future.result()
                self.show_editor()
            except Exception as error:  # noqa: BLE001
                self.editor_rows["play"][0].configure(text=f"Couldn't read the editor: {error}")
            self.editor_future = None
            self.editor_until = time.monotonic() + 5
        self.root.after(250, self.poll_editor)

    def tick(self):
        """Once a second: the freshness line and the running call's clock."""
        if self.updated_at:
            age = max(0, int(time.time() - self.updated_at))
            slow = "  ·  slow refresh" if self.read_seconds > 3 else ""
            self.freshness.set(f"Updated {age} s ago\nRefresh took {self.read_seconds:.1f} s{slow}")
        if self.editor and self.editor.get("holder"):
            self.show_editor()
        if self.theme.get() == "Match Windows":
            self.set_theme()  # does nothing until Windows' own setting changes
        self.root.after(1000, self.tick)

    # ---------------------------------------------------------------- actions

    def free_editor(self):
        def done(result):
            self.message.set(result)
            self.editor_until = 0

        self.submit(editor_state.stop_play_mode, done, local=True)

    def start_player(self):
        row = self.selected_row()
        if row is None or row["path"] not in self.player_routes:
            return
        root = Path(row["path"])
        route = self.player_routes[row["path"]]

        def launch():
            from broker import start_match
            from broker_state import RUNS

            run = start_match(root, route, RUNS / route["name"])
            label = f"Started player for {row['name']} · PID {run['pid']}"
            if "startup_patch_error" in run:
                return f"{label}. Startup patch failed: {run['startup_patch_error']}"
            if "startup_patch" in run:
                return f"{label}. Applied the worktree's configured C# and PNG patch."
            return label

        self.message.set(f"Starting player for {row['name']}…")
        self.submit(launch, local=True)

    def refresh_now(self):
        from session_refresh import refresh_sessions

        def refresh():
            try:
                return refresh_sessions()
            except RuntimeError as error:
                if "Codex CLI was not found" in str(error):
                    return "Refreshed. (Codex isn't installed here, so Codex chats keep their last hook state.)"
                raise

        self.cache_until = self.editor_until = 0
        self.message.set("Refreshing worktrees and Codex activity…")
        self.submit(refresh, local=True)

    def choose_session(self, action):
        sessions = self.selected_sessions()
        if len(sessions) == 1:
            self.submit(lambda client: self.act(client, sessions[0], action))
        elif sessions:
            menu = tk.Menu(self.root, tearoff=False)
            for session in sorted(sessions, key=lambda item: item["updated_at"], reverse=True):
                menu.add_command(label=f"{session['state']} · {session['id']}",
                                 command=lambda session=session: self.submit(
                                     lambda client: self.act(client, session, action)))
            menu.post(self.root.winfo_pointerx(), self.root.winfo_pointery())

    @staticmethod
    def act(client, session, action):
        if action == "pause":
            return pause(client, session)
        return "Resume sent to the original chat." if resume(client, session) else "No interrupted turn to resume."

    def submit(self, operation, on_result=None, *, local=False):
        def work():
            if local:
                return operation()
            with session_host() as client:
                return operation(client)

        if self.control_task is not None:
            return
        self.control_task = self.controls.submit(work)
        self.update_buttons()
        self.root.after(100, lambda: self.finish_control(on_result))

    def finish_control(self, on_result):
        if not self.control_task.done():
            self.root.after(100, lambda: self.finish_control(on_result))
            return
        task, self.control_task = self.control_task, None
        try:
            result = task.result()
            if on_result is not None:
                on_result(result)
            elif result:
                self.message.set(result)
        except Exception as error:  # noqa: BLE001
            self.recovery_queue, self.recovering = [], None
            self.message.set(f"Action failed: {error}")
        self.update_buttons()

    def recover_all(self):
        self.recovery_queue = [session for row in self.rows.values() for session in row["sessions"]]
        self.recover_step()

    def recover_step(self):
        if self.control_task is not None:
            self.root.after(2000, self.recover_step)
        elif self.recovering:
            session = self.recovering
            self.submit(lambda client: inspect(client, session), self.recovery_progress)
        elif self.recovery_queue:
            self.submit(lambda client: recover_next(client, self.recovery_queue), self.recovery_started)
        else:
            self.message.set("Recovery queue complete.")
            self.update_buttons()

    def recovery_started(self, result):
        session, errors = result
        if session is None:
            self.recovery_queue = []
            self.message.set("; ".join(errors) if errors else "No more interrupted chats to recover.")
            return
        self.recovering = session
        index = self.recovery_queue.index(session)
        del self.recovery_queue[:index + 1]
        self.message.set(f"Recovering {Path(session['worktree']).name} · {len(self.recovery_queue)} remaining to check")
        self.root.after(3000, self.recover_step)

    def recovery_progress(self, state):
        if state not in {"Working", "Pausing"}:
            self.recovering = None
        self.root.after(3000, self.recover_step)

    def double_click(self, event):
        row = self.tree.identify_row(event.y)
        if row:
            self.tree.selection_set(row)
            self.jump()

    def jump(self):
        self.jump_windows(self.selected_windows())

    def jump_windows(self, windows):
        if len(windows) == 1:
            self.activate(windows[0])
        elif windows:
            menu = tk.Menu(self.root, tearoff=False)
            for window in windows:
                menu.add_command(label=f"{window.get('preset') or window['kind']} · {window['title']} · PID {window['pid']}",
                                 command=lambda window=window: self.activate(window))
            menu.post(self.root.winfo_pointerx(), self.root.winfo_pointery())

    def activate(self, window):
        try:
            jump_to_window(window)
            self.root.after(200, lambda: self.show_jump_result(window))
        except Exception as error:  # noqa: BLE001
            self.message.set(str(error))

    def show_jump_result(self, window):
        if confirm_focus(window):
            self.message.set(f"Opened {window['kind']} · PID {window['pid']}")
        else:
            self.message.set("Windows kept another window focused. Check the target on the taskbar.")

    def close(self):
        self.graph_executor.submit(self.activity_sampler.gpu.close)
        self.graph_executor.shutdown(wait=False)
        for pool in (self.executor, self.controls, self.performance_executor, self.editor_executor,
                     self.usage_executor):
            pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def exit_after_window_closed():
    """Executor workers are not daemon threads: a running first usage scan (minutes) or a slow git or editor call
    would keep a windowless pythonw alive after the window closed. Nothing left needs finishing (the usage cache is
    written to a temporary file and renamed), so end the process at once if any worker is still running."""
    if any(thread.is_alive() and not thread.daemon for thread in threading.enumerate()
           if thread is not threading.main_thread()):
        os._exit(0)


if __name__ == "__main__":
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on scaled displays
    except Exception:  # noqa: BLE001 - not Windows, or already set
        pass
    root = tk.Tk()
    Dashboard(root)
    root.mainloop()
    exit_after_window_closed()
