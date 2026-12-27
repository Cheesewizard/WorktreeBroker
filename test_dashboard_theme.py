"""The dashboard's light and dark themes: readable colours, what the choice resolves to, and switching with a window open."""
import json

import pytest

import dashboard_ui as ui
from test_machine import tk_root


@pytest.fixture(autouse=True)
def restore_theme():
    before = ui.THEME
    yield
    ui.use_theme(before)


def contrast(one, other):
    def luminance(colour):
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        parts = [part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4 for part in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    light, dark = sorted((luminance(one), luminance(other)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize("name", ui.THEMES)
def test_text_and_marks_are_readable(name):
    theme = ui.THEMES[name]
    pairs = [("TEXT", "BG"), ("TEXT", "HEAD"), ("TEXT", "SELECT"), ("MUTED", "BG"), ("MUTED", "NAV"), ("FAINT", "BG"),
             ("NAV_TEXT", "NAV"), ("NAV_TEXT", "NAV_HOVER"), ("ON_NAV_ACTIVE", "NAV_ACTIVE"), ("ON_ACCENT", "ACCENT")]
    for text, background in pairs:
        assert contrast(theme[text], theme[background]) >= 4.5, (text, background)
    for state, (text, background) in theme["STATES"].items():
        assert contrast(text, background) >= 4.5, state
        assert contrast(theme["TEXT"], background) >= 4.5, state
    for state, mark in theme["MARKS"].items():
        assert contrast(mark, theme["BG"]) >= 3, state
    for meter in ("GOOD", "WARN", "BAD"):
        assert contrast(theme[meter], theme["BG"]) >= 3, meter


def test_both_themes_name_the_same_colours():
    light, dark = ui.THEMES.values()
    assert light.keys() == dark.keys()
    assert light["STATES"].keys() == dark["STATES"].keys() and light["MARKS"].keys() == dark["MARKS"].keys()


def test_match_windows_follows_windows(monkeypatch):
    monkeypatch.setattr(ui, "windows_theme", lambda: "dark")
    assert [ui.resolve_theme(choice) for choice in ui.THEME_CHOICES] == ["light", "dark", "dark"]


def test_saved_theme_falls_back_when_missing_or_unknown(tmp_path, monkeypatch):
    import dashboard

    monkeypatch.setattr(dashboard, "SETTINGS", tmp_path / "dashboard.json")
    assert dashboard.saved_theme() == "Match Windows"
    for text, expected in (('{"theme": "Dark"}', "Dark"), ('{"theme": "Pink"}', "Match Windows"), ("[]", "Match Windows"),
                           ("not json", "Match Windows")):
        dashboard.SETTINGS.write_text(text, encoding="utf-8")
        assert dashboard.saved_theme() == expected


def test_state_squares_are_drawn_again_on_a_page_hidden_during_the_switch():
    import tkinter as tk

    root = tk_root()
    try:
        ui.use_theme("light")
        ui.apply(root)
        root.deiconify()
        page = tk.Frame(root)
        page.pack()
        frame, tree = ui.scrolled_tree(page, (("state", "State", 100, "w"),), show="headings", marks="state")
        frame.pack()
        tree.insert("", "end", values=(ui.state_text("Working"),), tags=("working",))
        root.update()
        strip = next(child for child in tree.winfo_children() if isinstance(child, ui.RowMarks))
        assert strip.winfo_ismapped()
        page.pack_forget()
        ui.use_theme("dark")
        ui.apply(root)
        ui.recolour(root)
        root.update()
        page.pack()
        root.update()
        assert strip.winfo_ismapped()
        assert ui.mark_colour("working") in {strip.itemcget(item, "fill") for item in strip.find_all()}
    finally:
        root.destroy()


def test_a_selected_rows_strip_follows_even_when_the_page_binds_the_same_event():
    root = tk_root()
    try:
        ui.use_theme("light")
        ui.apply(root)
        root.deiconify()
        frame, tree = ui.scrolled_tree(root, (("state", "State", 100, "w"),), show="headings", marks="state")
        frame.pack()
        tree.bind("<<TreeviewSelect>>", lambda _: None)
        tree.insert("", "end", iid="a", tags=("needs",))
        root.update()
        strip = next(child for child in tree.winfo_children() if isinstance(child, ui.RowMarks))
        tree.selection_set("a")
        root.update()
        assert strip.itemcget(strip.find_all()[0], "fill") == ui.SELECT
    finally:
        root.destroy()


def test_a_page_too_tall_for_the_window_scrolls():
    import tkinter as tk

    root = tk_root()
    try:
        ui.apply(root)
        root.deiconify()
        root.geometry("400x300")
        view = ui.ScrollPage(root, width=200)
        content = tk.Frame(view.page, height=250)
        content.pack()
        view.watch()
        root.update()
        assert not view.vertical.winfo_ismapped()
        content.configure(height=900)
        root.update()
        assert view.vertical.winfo_ismapped() and view.yview()[1] < 1
    finally:
        root.destroy()


def test_switching_theme_keeps_page_filter_selection_and_history(tmp_path, monkeypatch):
    import dashboard

    monkeypatch.setattr(dashboard, "SETTINGS", tmp_path / "dashboard.json")
    dashboard.SETTINGS.write_text('{"theme": "Light"}', encoding="utf-8")
    monkeypatch.setattr(dashboard, "configured_routes", lambda: [])  # a fresh clone has no routes.json
    for poll in ("poll", "poll_editor", "poll_activity", "poll_graphs", "poll_usage", "poll_performance", "tick"):
        monkeypatch.setattr(dashboard.Dashboard, poll, lambda self, **_: None)
    root = tk_root()
    try:
        app = dashboard.Dashboard(root)
        chat = {"id": "session:1", "label": "Claude Code", "title": "Inventory", "state": "Needs you", "updated_at": 0,
                "detail": "", "busy": False, "last_tool": None, "last_call": None, "holds_lease": False, "session": None}
        app.show_idle.set(True)
        app.update_rows([{"path": "C:/game", "name": "game", "branch": "main", "is_main": True, "windows": [],
                          "sessions": [], "chats": [chat]}])
        app.show_page("worktrees")
        app.search.set("gam")
        app.tree.selection_set("chat:session:1")
        app.graph_history.append((1, {"cpu": 42}))
        before = app.tree

        app.theme.set("Dark")
        app.choose_theme()
        root.update_idletasks()

        assert ui.THEME == "dark" and str(app.rail["background"]) == ui.THEMES["dark"]["NAV"]
        assert app.tree is before  # recoloured, not built again
        assert json.loads(dashboard.SETTINGS.read_text(encoding="utf-8")) == {"theme": "Dark"}
        assert app.page == "worktrees" and app.search.get() == "gam"
        assert app.tree.selection() == ("chat:session:1",)
        assert list(app.graph_history) == [(1, {"cpu": 42})]

        # No plain Tk widget is left in a colour that only the light theme has.
        def palette(name):
            theme = ui.THEMES[name]
            values = [value for value in theme.values() if isinstance(value, str)] + list(theme["MARKS"].values())
            return set(values) | {colour for pair in theme["STATES"].values() for colour in pair}

        light_only, waiting = palette("light") - palette("dark") - {"#ffffff"}, [root]
        while waiting:
            widget = waiting.pop()
            waiting += widget.winfo_children()
            for option in ("background", "foreground", "highlightcolor", "highlightbackground"):
                if option in widget.keys():
                    assert str(widget.cget(option)) not in light_only, (str(widget), option)
    finally:
        root.destroy()
