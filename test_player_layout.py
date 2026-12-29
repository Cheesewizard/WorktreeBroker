"""Windows layout tests use hidden disposable windows, never an existing game."""

import os
from types import SimpleNamespace
from uuid import uuid4

import psutil
import pytest
import win32con
import win32gui

import dashboard
import player_layout as layout
from test_machine import tk_root


PRIMARY = dict(Device="A", Flags=1, Work=(0, 0, 2560, 1392), Monitor=(0, 0, 2560, 1440))
SECONDARY = dict(Device="B", Flags=0, Work=(-2560, 0, 0, 1528), Monitor=(-2560, 0, 0, 1600))


def test_selection_and_overflow():
    both = [PRIMARY, SECONDARY]
    assert layout.ordered_displays(both, **layout.DEFAULT) == both[::-1]
    assert layout.ordered_displays(both, "primary", True) == both
    assert layout.ordered_displays(both, "B", False) == [SECONDARY]
    assert layout.ordered_displays(both, "off", True) == []
    assert layout.ordered_displays([PRIMARY], "secondary", True) == []
    assert layout.ordered_displays([PRIMARY], "primary", False) == [PRIMARY]


@pytest.mark.parametrize("work", [PRIMARY["Work"], SECONDARY["Work"], (-1901, -501, -6, 552)])
def test_visible_frames_fit_exactly_inside_quadrants(work):
    cells = [layout.quadrant(work, i) for i in range(4)]
    assert cells[0][2:] == cells[3][:2]
    assert cells[0][:2] == work[:2] and cells[-1][2:] == work[2:]
    for left, top, right, bottom in cells:
        x, y, w, h = layout.fitted_rect((left, top, right, bottom), (24, 59), (11, 0, 11, 11))
        assert x + 11 >= left and y >= top and x + w - 11 <= right and y + h - 11 <= bottom
        assert (w - 24) * 9 == (h - 59) * 16


def test_native_reservation_overflow_and_reuse(monkeypatch):
    monkeypatch.setattr(layout, "PROPERTY", "Test." + uuid4().hex)
    windows = []
    try:
        for _ in range(9):
            windows.append(win32gui.CreateWindow("STATIC", "", win32con.WS_OVERLAPPEDWINDOW,
                                                 0, 0, 300, 240, 0, 0, 0, None))
        displays = [SECONDARY, PRIMARY]
        for i in range(4):
            assert layout._reserve(windows[i], displays) == (SECONDARY, i)
        assert layout._reserve(windows[4], [SECONDARY]) is None
        for i in range(4):
            assert layout._reserve(windows[i + 4], displays) == (PRIMARY, i)
        assert layout._reserve(windows[8], displays) is None
        win32gui.DestroyWindow(windows.pop(1))
        assert layout._reserve(windows[-1], displays) == (SECONDARY, 1)
    finally:
        for hwnd in windows:
            win32gui.DestroyWindow(hwnd)


def test_native_placement_on_real_work_area(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "PROPERTY", "Test." + uuid4().hex)
    monkeypatch.setattr(layout, "SETTINGS", tmp_path / "settings.json")
    layout.broker_state.write_json(layout.SETTINGS, {"monitor": "primary", "overflow": False})
    with layout.physical_pixels():
        hwnd = win32gui.CreateWindow("STATIC", "", win32con.WS_OVERLAPPEDWINDOW,
                                     0, 0, 300, 240, 0, 0, 0, None)
        try:
            monkeypatch.setattr(layout, "_find_window", lambda pid: hwnd)
            info = {"pid": os.getpid(), "process_started_at": psutil.Process().create_time(), "arguments": []}
            result = layout.tile(info)
            assert result["slot"] == 1
            assert layout.tile(info) == "already placed or grid full"
            _, _, w, h = win32gui.GetClientRect(hwnd)
            assert w * 9 == h * 16 and w > 300
            assert not win32gui.IsWindowVisible(hwnd)
        finally:
            win32gui.DestroyWindow(hwnd)


def test_explicit_fullscreen_and_batch_are_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "SETTINGS", tmp_path / "settings.json")
    assert layout.launch_arguments(["Game.exe"]) == ["Game.exe", "-screen-fullscreen", "0"]
    for args in [["-batchmode"], ["-nographics"], ["-screen-fullscreen", "1"]]:
        assert layout.launch_arguments(args) == args
        assert isinstance(layout.tile({"arguments": args}), str)


def test_chat_jump_uses_exact_process_identity():
    chat = {"id": "pid:41", "broker_started": 40, "holds_lease": False}
    editor = {"kind": "Editor", "pid": 1}
    players = [{"kind": "Player", "pid": i, "owner": {"pid": pid, "started": start}}
               for i, (pid, start) in enumerate([(41, 40), (41, 40), (42, 40), (41, 20)], 2)]
    row = {"windows": [editor, *players]}
    assert dashboard.chat_windows(row, chat) == players[:2]
    chat["id"] = "pid:43"
    assert dashboard.chat_windows(row, chat) == []
    chat["holds_lease"] = True
    assert dashboard.chat_windows(row, chat) == [editor]


def test_machine_preferences_persist(tmp_path, monkeypatch):
    root = tk_root()
    try:
        monkeypatch.setattr(layout, "SETTINGS", tmp_path / "settings.json")
        monkeypatch.setattr(layout, "monitors", lambda: [PRIMARY, SECONDARY])
        dashboard.Dashboard.build_window_controls(SimpleNamespace(message=dashboard.tk.StringVar(root)), root)
        _, box, overflow = root.winfo_children()[0].winfo_children()
        box.current(3)
        overflow.invoke()
        assert layout.settings() == {"monitor": "A", "overflow": False}
    finally:
        root.destroy()


def test_dashboard_jumps_only_to_selected_chat_and_preserves_selection(monkeypatch):
    for poll in ("poll", "poll_editor", "poll_activity", "poll_graphs", "poll_usage", "poll_performance", "tick"):
        monkeypatch.setattr(dashboard.Dashboard, poll, lambda self, **_: None)
    monkeypatch.setattr(dashboard, "configured_routes", lambda: [])
    root = tk_root()
    try:
        app = dashboard.Dashboard(root)
        chats = layout.broker_state.chats(
            [{"pid": p, "started": 123, "client": "codex"} for p in (100, 101, 102)], [])
        windows = [{"kind": "Player", "pid": p, "title": "Game", "owner": {"pid": owner, "started": 123}}
                   for p, owner in [(23, 100), (24, 101), (25, 101)]]
        row = {"path": "C:/game", "name": "game", "branch": "main", "is_main": True,
               "windows": windows, "sessions": [], "chats": chats}
        app.update_rows([row])
        chosen = []
        monkeypatch.setattr(app, "activate", chosen.append)
        app.chat_tree.selection_set("ov:pid:100")
        app.update_rows([row])
        app.update_chat_jump()
        app.chat_jump.invoke()
        assert chosen == windows[:1]
        app.tree.selection_set("chat:pid:101")
        assert app.selected_windows() == windows[1:]
        app.tree.selection_set("chat:pid:102")
        assert not app.selected_windows()
        app.tree.selection_set("C:/game")
        assert app.selected_windows() == windows
    finally:
        root.destroy()
