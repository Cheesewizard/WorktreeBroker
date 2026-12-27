"""Look and small widgets for the broker dashboard: a light and a dark theme, ttk styles on 'clam', sections, meters.

No third-party theme: everything here is Tk 8.6 so the dashboard runs on any Python with tkinter.

Themes. The colours are module names (ui.BG, ui.TEXT...) that use_theme() sets from THEMES. ttk widgets follow their
style, which apply() sets. Plain Tk widgets keep the colours they were given, so give them through themed(), or draw them
in a recolour() method; recolour(root) then updates an open window. Building the window again instead was tried: it is
simpler, but took seconds on a busy machine and lost scroll positions. Never put a colour in a default argument, which
Python evaluates once.

Colour means something: teal is the selected page and live data, amber/red/green/blue are states. Meters are grey until
their figure is a problem. A state is always written out too, never shown by colour alone.
"""

import sys
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

THEME_CHOICES = ("Light", "Dark", "Match Windows")

# STATES: (text, soft background). MARKS: the small square beside a state, strong enough to see on either background.
THEMES = {
    "light": dict(
        BG="#ffffff", CARD="#ffffff", BORDER="#cfd3d7", TEXT="#1a1c1e", MUTED="#5a6066", FAINT="#6f757b",
        ACCENT="#00705c", ACCENT_DARK="#005746", ON_ACCENT="#ffffff",
        NAV="#ecedef", NAV_TEXT="#1a1c1e", NAV_ACTIVE="#00705c", ON_NAV_ACTIVE="#ffffff", NAV_HOVER="#dddfe2",
        HOVER="#f1f3f4", PRESSED="#e3e6e8", SELECT="#d5e9e4", TRACK="#e1e4e6", HEAD="#ecedef", FIELD="#ffffff",
        GRID="#e4e6e8", SCROLL="#c3c7cb", DANGER_BORDER="#d9a29d",
        GOOD="#858b91", WARN="#c98500", BAD="#c93a30",
        STATES={
            "needs": ("#7d4e00", "#fff1d6"), "working": ("#17692b", "#e2f3e6"), "quiet": ("#7d4e00", "#fff1d6"),
            "turn": ("#0a59a6", "#e2eefa"), "connected": ("#565c62", "#ecedef"), "stopped": ("#565c62", "#ecedef"),
            "idle": ("#565c62", "#ecedef"), "error": ("#a8241b", "#fbe7e5"), "ok": ("#00614f", "#e0f1ed"),
            "warn": ("#7d4e00", "#fff1d6"),
        },
        MARKS={"needs": "#c98500", "working": "#1f9a3c", "quiet": "#c98500", "turn": "#1f7fd6", "error": "#c93a30",
               "ok": "#00705c", "warn": "#c98500", "idle": "#8f959a"},
    ),
    "dark": dict(
        BG="#1b1c1e", CARD="#1b1c1e", BORDER="#3b3e42", TEXT="#ececec", MUTED="#a7abb0", FAINT="#8b9096",
        ACCENT="#3fb79f", ACCENT_DARK="#339883", ON_ACCENT="#0c1c18",
        NAV="#141516", NAV_TEXT="#ececec", NAV_ACTIVE="#14594d", ON_NAV_ACTIVE="#ffffff", NAV_HOVER="#222427",
        HOVER="#26282b", PRESSED="#303338", SELECT="#1d463e", TRACK="#36393d", HEAD="#292b2e", FIELD="#232527",
        GRID="#2d2f33", SCROLL="#484c51", DANGER_BORDER="#7a453f",
        GOOD="#878d93", WARN="#e8b04a", BAD="#f0766c",
        STATES={
            "needs": ("#f0c06a", "#352a17"), "working": ("#7ccf98", "#1d3325"), "quiet": ("#f0c06a", "#352a17"),
            "turn": ("#8fc0f0", "#1c2e40"), "connected": ("#b0b4b9", "#2c2e31"), "stopped": ("#b0b4b9", "#2c2e31"),
            "idle": ("#b0b4b9", "#2c2e31"), "error": ("#f59a92", "#402422"), "ok": ("#6fcdb8", "#1a352f"),
            "warn": ("#f0c06a", "#352a17"),
        },
        MARKS={"needs": "#e8b04a", "working": "#5fc07f", "quiet": "#e8b04a", "turn": "#5fa6ec", "error": "#f0766c",
               "ok": "#3fb79f", "warn": "#e8b04a", "idle": "#8b9096"},
    ),
}
THEME = "light"


def use_theme(name):
    """Make THEMES[name] the colours new widgets get."""
    globals().update(THEMES[name], THEME=name)


use_theme(THEME)


def themed(widget, **colours):
    """Colour a plain Tk widget by name (background="CARD") or function, and remember it for recolour()."""
    widget.theme_colours = {**getattr(widget, "theme_colours", {}), **colours}
    widget.configure(**{option: colour() if callable(colour) else globals()[colour] for option, colour in colours.items()})
    return widget


def recolour(root):
    """Bring every widget under root to the current theme. Call apply(root) first, for the ttk styles."""
    waiting = [root]
    while waiting:
        widget = waiting.pop()
        if colours := getattr(widget, "theme_colours", None):
            themed(widget, **colours)
        if hasattr(widget, "recolour"):
            widget.recolour()
        if isinstance(widget, ttk.Combobox):  # its list is made once, on first use
            popdown = widget.tk.call("ttk::combobox::PopdownWindow", widget)
            widget.tk.call(f"{popdown}.f.l", "configure", "-background", FIELD, "-foreground", TEXT,
                           "-selectbackground", SELECT, "-selectforeground", TEXT)
        waiting += widget.winfo_children()


def windows_theme():
    """The app mode chosen in Windows' Settings: "light" or "dark"."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return "light" if winreg.QueryValueEx(key, "AppsUseLightTheme")[0] else "dark"
    except (ImportError, OSError):
        return "light"


def resolve_theme(choice):
    return {"Light": "light", "Dark": "dark"}.get(choice) or windows_theme()


def mark_colour(kind):
    return MARKS.get(kind, MARKS["idle"])


# Pixel sizes are written for 96 dpi and scaled by apply(): the dashboard is DPI aware (crisp text), so Tk draws
# fonts at the display's scale while plain pixel numbers would stay small.
SCALE = 1.0


def px(value):
    return int(round(value * SCALE))


def state_key(state):
    """Map a chat state ("Needs you", "Working (3)", "Working? (quiet)") to a palette key."""
    word = (state or "").split(" (")[0]
    return {"Needs you": "needs", "Working": "working", "Working?": "quiet", "Your turn": "turn",
            "Connected": "connected", "Stopped": "stopped"}.get(word, "idle")


def fonts(root):
    families = set(tkfont.families(root))
    # Tk 8.6 can't pick weights from Windows 11's variable fonts, so titles use the static Semibold cut.
    ui = "Segoe UI"
    display = "Segoe UI Semibold" if "Segoe UI Semibold" in families else "Segoe UI"
    mono = next((name for name in ("Cascadia Mono", "Consolas") if name in families), "Courier New")
    return {"ui": ui, "display": display, "mono": mono}


def window_icon(root):
    """A plain square in the accent colour, instead of Tk's feather."""
    icon = tk.PhotoImage(master=root, width=32, height=32)
    icon.put("#0a8f76", to=(2, 2, 30, 30))
    root.iconphoto(True, icon)
    root.broker_icon = icon  # Tk drops an image nothing refers to


def style_title_bar(root):
    if sys.platform != "win32" or sys.getwindowsversion().build < 22000:
        return
    import ctypes

    # Tk owns the client window. Windows draws the caption on its enclosing frame.
    frame = ctypes.c_void_p(int(root.wm_frame(), 0))
    caption = ctypes.c_uint32(int.from_bytes(bytes.fromhex(NAV[1:]), "little"))
    dark = ctypes.c_int(THEME == "dark")
    set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
    set_attribute(frame, 20, ctypes.byref(dark), ctypes.sizeof(dark))  # DWMWA_USE_IMMERSIVE_DARK_MODE
    set_attribute(frame, 35, ctypes.byref(caption), ctypes.sizeof(caption))  # DWMWA_CAPTION_COLOR


def apply(root):
    """Set the window's colours and every ttk style the dashboard uses. Returns the font names."""
    global SCALE
    SCALE = max(1.0, root.winfo_fpixels("1i") / 96)
    names = fonts(root)
    ui = names["ui"]
    root.configure(background=BG)
    root.bind("<Map>", lambda event: style_title_bar(root) if event.widget is root else None)
    # No "*Font" option: it would also override every ttk style's font (ttk widgets read it as their -font).
    root.option_add("*TCombobox*Listbox.font", (ui, 10))
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=BG, foreground=TEXT, font=(ui, 10), bordercolor=BORDER,
                    lightcolor=BORDER, darkcolor=BORDER, focuscolor=SELECT)
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=CARD)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Card.TLabel", background=CARD, foreground=TEXT)
    style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(ui, 9))
    style.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=(ui, 9))
    style.configure("CardFaint.TLabel", background=CARD, foreground=FAINT, font=(ui, 9))
    style.configure("CardTitle.TLabel", background=CARD, foreground=TEXT, font=(names["display"], 12))
    style.configure("Section.TLabel", background=BG, foreground=TEXT, font=(names["display"], 13))
    style.configure("Figure.TLabel", background=CARD, foreground=TEXT, font=(names["display"], 17))
    style.configure("PageTitle.TLabel", background=BG, foreground=TEXT, font=(names["display"], 20))
    style.configure("Value.TLabel", background=CARD, foreground=TEXT, font=(ui, 10))
    style.configure("Big.TLabel", background=CARD, foreground=TEXT, font=(names["display"], 13))
    style.configure("Error.TLabel", background=CARD, foreground=STATES["error"][0], font=(ui, 9))
    style.configure("Warn.TLabel", background=BG, foreground=STATES["warn"][0], font=(ui, 9, "bold"))
    style.configure("CardWarn.TLabel", background=CARD, foreground=STATES["warn"][0], font=(ui, 9, "bold"))
    style.configure("TCheckbutton", background=BG, foreground=TEXT, indicatorbackground=TRACK,
                    indicatorforeground=ACCENT, indicatormargin=(0, 0, px(5), 0))
    style.map("TCheckbutton", background=[("active", BG)])

    style.configure("TButton", background=CARD, foreground=TEXT, padding=(px(14), px(5)), relief="solid",
                    borderwidth=1, bordercolor=BORDER, lightcolor=CARD, darkcolor=CARD)
    style.map("TButton", background=[("disabled", BG), ("pressed", PRESSED), ("active", HOVER)],
              foreground=[("disabled", FAINT)], bordercolor=[("focus", ACCENT), ("active", ACCENT)])
    style.configure("Primary.TButton", background=ACCENT, foreground=ON_ACCENT, bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT, font=(ui, 10, "bold"))
    style.map("Primary.TButton", background=[("disabled", BG), ("pressed", ACCENT_DARK), ("active", ACCENT_DARK)],
              foreground=[("disabled", FAINT)], bordercolor=[("disabled", BORDER)],
              lightcolor=[("disabled", BG)], darkcolor=[("disabled", BG)])
    style.configure("Danger.TButton", background=CARD, foreground=STATES["error"][0], bordercolor=DANGER_BORDER)
    style.map("Danger.TButton", background=[("disabled", BG), ("active", STATES["error"][1])],
              foreground=[("disabled", FAINT)])
    style.configure("Nav.TMenubutton", background=NAV, foreground=NAV_TEXT, font=(ui, 9), padding=(px(18), px(6)),
                    borderwidth=0, relief="flat", arrowcolor=NAV_TEXT, arrowsize=px(4))
    style.map("Nav.TMenubutton", background=[("active", NAV_HOVER), ("focus", NAV_HOVER)])

    style.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=ACCENT,
                    padding=(px(8), px(5)), bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD)
    style.map("TEntry", bordercolor=[("focus", ACCENT)])
    style.configure("TCombobox", fieldbackground=FIELD, foreground=TEXT, background=CARD,
                    padding=(px(8), px(4)), arrowsize=14, arrowcolor=MUTED, bordercolor=BORDER,
                    lightcolor=FIELD, darkcolor=FIELD)
    style.map("TCombobox", fieldbackground=[("readonly", FIELD)], bordercolor=[("focus", ACCENT)],
              foreground=[("disabled", FAINT)])

    style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT, rowheight=px(32),
                    borderwidth=0, relief="flat", font=(ui, 10))
    style.configure("Treeview.Cell", padding=(px(6), 0))  # in line with the headings: Tk adds 4
    style.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", TEXT)])
    style.configure("Treeview.Heading", background=HEAD, foreground=TEXT, relief="flat", padding=(px(8), px(7)),
                    font=(names["display"], 9), bordercolor=HEAD, lightcolor=HEAD, darkcolor=HEAD)
    style.map("Treeview.Heading", background=[("active", PRESSED)], foreground=[("active", TEXT)])
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    # A hairline under every row, as part of the row's own style: Tk 8.6 has no option for it.
    line = f"{THEME}.rowline"
    if line not in style.element_names():
        image = tk.PhotoImage(master=root, name=f"rowline_{THEME}", width=4096, height=1)
        image.put(GRID, to=(0, 0, 4096, 1))  # wide: a narrow one is repeated along every row, slowly
        style.element_create(line, "image", image, sticky="ew")
        root.row_lines = [*getattr(root, "row_lines", ()), image]  # Tk drops an image nothing refers to
    style.layout("Treeview.Row", [("Treeitem.row", {"sticky": "nswe"}), (line, {"side": "bottom", "sticky": "ew"})])
    style.configure("TScrollbar", background=SCROLL, troughcolor=BG, bordercolor=BG, arrowsize=12, arrowcolor=MUTED,
                    lightcolor=SCROLL, darkcolor=SCROLL, gripcount=0)
    style.map("TScrollbar", background=[("disabled", BG), ("pressed", FAINT), ("active", FAINT)])
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", SELECT)
    root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
    return names


class Card(ttk.Frame):
    """A body frame with an optional title. With a title and no border it reads as a section: heading, rule, content.
    border=True draws a thin box around it."""

    def __init__(self, parent, title=None, padding=None, border=False, **kwargs):
        outer = themed(tk.Frame(parent), background="BORDER" if border else "BG")
        padding = (px(16) if border else 0) if padding is None else padding
        super().__init__(outer, style="Card.TFrame", padding=padding, **kwargs)
        edge = px(1) if border else 0
        super().pack(fill="both", expand=True, padx=edge, pady=edge)
        self.outer = outer
        self.header = None
        if title:
            self.header = ttk.Frame(self, style="Card.TFrame")
            self.header.pack(fill="x", pady=(0, px(4 if border else 6)))
            self.title = ttk.Label(self.header, text=title, style="CardTitle.TLabel" if border else "Section.TLabel")
            self.title.pack(side="left")
            if not border:
                themed(tk.Frame(self, height=px(1)), background="BORDER").pack(fill="x", pady=(0, px(10)))

    # The card's geometry is managed through its border frame.
    def grid(self, **kwargs):
        self.outer.grid(**kwargs)

    def pack(self, **kwargs):
        self.outer.pack(**kwargs)


class StatusCell(tk.Frame):
    """One answer at the top of Overview: a sentence in a thin box whose left edge has the state's colour."""

    def __init__(self, parent, font, command):
        super().__init__(parent, cursor="hand2")
        themed(self, background="BORDER")
        self.edge = tk.Frame(self, width=px(5))
        self.edge.pack(side="left", fill="y")
        # width=1: the grid sets the width. If the text did, wrapping would change the width that decides the wrapping.
        self.body = tk.Frame(self)
        self.body.pack(side="left", fill="both", expand=True, padx=(0, px(1)), pady=px(1))
        # width=1: the grid sets the width. If the text did, wrapping would change the width that decides the wrapping.
        self.label = tk.Label(self.body, text="Checking…", font=(font, 12), width=1, anchor="w", justify="left")
        self.label.pack(fill="x", padx=px(14), pady=(px(10), 0))
        self.detail = tk.Label(self.body, text="", font=("Segoe UI", 9), width=1, anchor="w")
        self.detail.pack(fill="x", padx=px(14), pady=(px(1), px(10)))
        self.label.bind("<Configure>", lambda event: self.label.configure(wraplength=max(px(120), event.width)))
        for widget in (self, self.edge, self.body, self.label, self.detail):
            widget.bind("<Button-1>", lambda _: command())
        self.kind = "idle"
        self.recolour()

    def set(self, text, kind="idle", detail=""):
        self.kind = kind
        self.label.configure(text=text)
        self.detail.configure(text=detail)
        self.recolour()

    def recolour(self):
        self.edge.configure(background=mark_colour(self.kind))
        # A problem also tints the cell; "all is well" stays plain.
        background = STATES[self.kind][1] if self.kind in {"needs", "warn", "error"} else CARD
        for widget in (self.body, self.label, self.detail):
            widget.configure(background=background)
        self.label.configure(foreground=TEXT)
        self.detail.configure(foreground=MUTED if background == CARD else TEXT)


class Pill(tk.Label):
    """A small state badge: coloured text on a soft background."""

    def __init__(self, parent, text="", kind="idle", font=None, **kwargs):
        super().__init__(parent, text=text, padx=px(9), pady=px(2), borderwidth=0,
                         font=font or ("Segoe UI", 9, "bold"), **kwargs)
        self.set(text, kind)

    def set(self, text, kind="idle"):
        self.kind = kind
        self.configure(text=text)
        self.recolour()

    def recolour(self):
        fg, bg = STATES.get(self.kind, STATES["idle"]) if self.cget("text") else (TEXT, CARD)
        self.configure(foreground=fg, background=bg)


class Meter(tk.Canvas):
    """A thin horizontal bar: grey, amber from `warn`, red from `bad`, or the colour given."""

    def __init__(self, parent, height=8, warn=0.75, bad=0.9, colour=None):
        super().__init__(parent, height=px(height), highlightthickness=0, borderwidth=0)
        themed(self, background="TRACK")
        self.fraction, self.warn, self.bad, self.colour = 0.0, warn, bad, colour
        self.bind("<Configure>", lambda _: self.draw())

    def set(self, fraction, colour=None):
        self.fraction = max(0.0, min(1.0, fraction or 0.0))
        self.colour = colour
        self.draw()

    def recolour(self):
        self.draw()

    def draw(self):
        self.delete("all")
        width, height = self.winfo_width(), int(self["height"])
        if width <= 2:
            return
        colour = self.colour or (BAD if self.fraction >= self.bad else WARN if self.fraction >= self.warn else GOOD)
        filled = round(width * self.fraction)
        if filled:
            self.create_rectangle(0, 0, filled, height, fill=colour, width=0)


class MeterRow(ttk.Frame):
    """A figure with its bar: name on the left, value on the right, the bar, then what else there is to say about it."""

    def __init__(self, parent, height=6, **meter):
        super().__init__(parent, style="Card.TFrame")
        self.columnconfigure(0, weight=1)
        self.name = ttk.Label(self, style="Value.TLabel")
        self.name.grid(row=0, column=0, sticky="w")
        self.value = ttk.Label(self, style="Value.TLabel")
        self.value.grid(row=0, column=1, sticky="e")
        self.meter = Meter(self, height=height, **meter)
        self.meter.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(4), 0))
        self.note = ttk.Label(self, style="CardMuted.TLabel", justify="left")
        self.note.bind("<Configure>", lambda event: self.note.configure(wraplength=max(px(100), event.width)))
        self.text = ""

    def set(self, text, fraction, colour=None):
        """text: "Name  value  ·  more  ·  more", as performance.describe writes its lines (two spaces after the name)."""
        self.text = text
        name, _, rest = text.partition("  ")
        value, _, note = rest.partition("  ·  ")
        self.name.configure(text=name)
        self.value.configure(text=value)
        self.note.configure(text=note)
        if note:
            self.note.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(px(2), 0))
        else:
            self.note.grid_remove()
        if fraction is None:  # there is no figure to draw
            self.meter.grid_remove()
        else:
            self.meter.grid()
            self.meter.set(fraction, colour)


class HistoryGraph(ttk.Frame):
    """A minute of utilization on a fixed 0–100% scale. Missing intervals stay blank."""

    AXIS = 36  # room for the scale left of the plot

    def __init__(self, parent, title, *, command=None, expanded=False):
        super().__init__(parent, style="Card.TFrame")
        self.command, self.expanded = command, expanded
        self.points = []
        self.hover_x = None
        header = ttk.Frame(self, style="Card.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text=title, style="CardMuted.TLabel").pack(side="left")
        if command is not None and not expanded:
            ttk.Label(header, text="↗", style="CardFaint.TLabel").pack(side="left", padx=(px(5), 0))
        self.value = ttk.Label(header, text="—", style="Figure.TLabel")
        self.value.pack(side="right")
        self.plot = tk.Canvas(self, width=1, height=px(220 if expanded else 84), highlightthickness=0,
                              borderwidth=0, takefocus=1)
        themed(self.plot, background="CARD", highlightbackground="ACCENT", highlightcolor="ACCENT")
        self.plot.pack(fill="both" if expanded else "x", expand=expanded, pady=(px(3), 0))
        self.plot.bind("<Configure>", lambda _: self.draw())
        axis = ttk.Frame(self, style="Card.TFrame")
        axis.pack(fill="x")
        for text, side in (("60 seconds", "left"), ("Now", "right")):
            ttk.Label(axis, text=text, style="CardMuted.TLabel", font=("Segoe UI", 8)).pack(
                side=side, padx=(px(self.AXIS) if side == "left" else 0, 0))
        if command is not None and not expanded:
            self.configure(cursor="hand2")
            self._bind_clickable(self)
            self.plot.bind("<Return>", self._activate)
            self.plot.bind("<space>", self._activate)
            self.plot.bind("<FocusIn>", lambda _: self._draw_focus(True), add="+")
            self.plot.bind("<FocusOut>", lambda _: self._draw_focus(False), add="+")
        if expanded:
            self.plot.bind("<Enter>", self._hover_enter, add="+")
            self.plot.bind("<Leave>", self._hover_leave, add="+")
            self.plot.bind("<Motion>", self._hover_motion, add="+")

    def _bind_clickable(self, widget):
        widget.bind("<Button-1>", self._activate, add="+")
        widget.configure(cursor="hand2")
        for child in widget.winfo_children():
            self._bind_clickable(child)

    def _activate(self, event=None):
        self.plot.focus_set()
        if self.command is not None:
            self.command()
        return "break"

    def _draw_focus(self, focused):
        self.plot.configure(highlightthickness=px(2) if focused else 0)

    def recolour(self):
        self.draw()

    def _hover_enter(self, event):
        self.hover_x = event.x
        self.draw()

    def _hover_leave(self, _event):
        self.hover_x = None
        self.draw()

    def _hover_motion(self, event):
        self.hover_x = event.x
        self.draw()

    def update_history(self, history, key):
        self.points = [(stamp, values.get(key)) for stamp, values in history]
        latest = self.points[-1][1] if self.points else None
        self.value.configure(text="—" if latest is None else f"{latest:.0f}%")
        self.draw()

    def draw(self):
        canvas = self.plot
        left, right = px(self.AXIS), canvas.winfo_width() - 1
        top, bottom = px(7), canvas.winfo_height() - px(7)  # half a line of scale text above and below
        width = right - left
        if width < 2 or bottom - top < 2:
            return
        canvas.delete("all")
        now = self.points[-1][0] if self.points else 0

        def at(stamp, value):
            return (left + width * (1 - (now - stamp) / 60),
                    top + (bottom - top) * (1 - min(100, max(0, value)) / 100))

        for percent in (0, 25, 50, 75, 100) if self.expanded else (0, 50, 100):
            y = round(at(now, percent)[1])
            canvas.create_line(left, y, right, y, fill=GRID if percent else BORDER)
            canvas.create_text(left - px(6), y, anchor="e", text=f"{percent}%", fill=MUTED, font=("Segoe UI", 8))
        segments, previous = [], None
        for stamp, value in self.points:
            if value is None:
                previous = None
                continue
            if previous is None or stamp - previous > 2.5:
                segments.append([])
            segments[-1].extend(at(stamp, value))
            previous = stamp
        for line in segments:
            if len(line) >= 4:
                canvas.create_line(*line, fill=ACCENT, width=px(1.8), joinstyle="round")
            else:
                x, y = line
                canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=ACCENT, outline="")
        if self.hover_x is None or not self.points:
            return
        hover_stamp = now - (1 - (self.hover_x - left) / width) * 60
        stamp, value = min(self.points, key=lambda point: abs(point[0] - hover_stamp))
        if value is None or abs(stamp - hover_stamp) > 0.9:
            return
        point_x, point_y = at(stamp, value)
        canvas.create_line(point_x, top, point_x, bottom, fill=MUTED, dash=(3, 3))
        canvas.create_oval(point_x - px(3), point_y - px(3), point_x + px(3), point_y + px(3),
                           fill=ACCENT, outline=BG, width=px(1))
        age = max(0, now - stamp)
        age_text = "now" if age < 0.5 else f"{age:.0f}s ago"
        on_right = point_x > left + width / 2
        text = canvas.create_text(point_x + px(-9 if on_right else 9), top + px(4), anchor="ne" if on_right else "nw",
                                  text=f"{age_text} · {value:.1f}%", fill=TEXT, font=("Segoe UI", 9, "bold"))
        x0, y0, x1, y1 = canvas.bbox(text)
        box = canvas.create_rectangle(x0 - px(4), y0 - px(3), x1 + px(4), y1 + px(3), fill=CARD, outline=BORDER)
        canvas.tag_lower(box, text)


class NavRail(tk.Frame):
    """The docked page list on the left, the active page filled with the accent colour."""

    def __init__(self, parent, on_select, title):
        super().__init__(parent, width=px(190))
        themed(self, background="NAV")
        self.pack_propagate(False)
        self.on_select = on_select
        self.items, self.active, self.kinds = {}, None, {}
        themed(tk.Label(self, text=title, font=("Segoe UI", 9), anchor="w"), background="NAV", foreground="MUTED").pack(
            fill="x", padx=px(18), pady=(px(20), px(10)))

    def add(self, key, label):
        row = tk.Frame(self, cursor="hand2")
        row.pack(fill="x")
        text = tk.Label(row, text=label, font=("Segoe UI", 10), anchor="w")
        text.pack(side="left", fill="x", expand=True, padx=(px(18), 0), pady=px(9))
        badge = tk.Label(row, text="", font=("Segoe UI", 8, "bold"), padx=px(6))
        badge.pack(side="right", padx=(0, px(12)))
        self.items[key] = (row, text, badge)
        for widget in self.items[key]:
            widget.bind("<Button-1>", lambda _, key=key: self.on_select(key))
            widget.bind("<Enter>", lambda _, key=key: self.hover(key, True))
            widget.bind("<Leave>", lambda _, key=key: self.hover(key, False))
        self.paint(key)

    def footer(self, variable, theme, on_theme):
        """The refresh line and, above it, the theme menu. theme: the StringVar with the choice."""
        line = tk.Label(self, textvariable=variable, font=("Segoe UI", 8), justify="left", wraplength=px(160), anchor="w")
        themed(line, background="NAV", foreground="MUTED").pack(side="bottom", fill="x", padx=px(18),
                                                                pady=(px(4), px(14)))
        self.theme_button = ttk.Menubutton(self, text=f"Theme: {theme.get()}", style="Nav.TMenubutton",
                                           direction="above", cursor="hand2")
        menu = themed(tk.Menu(self.theme_button, tearoff=False, font=("Segoe UI", 9)), background="CARD",
                      foreground="TEXT", activebackground="SELECT", activeforeground="TEXT", selectcolor="TEXT")
        for choice in THEME_CHOICES:
            menu.add_radiobutton(label=choice, value=choice, variable=theme, command=on_theme)
        self.theme_button.configure(menu=menu)
        self.theme_button.pack(side="bottom", fill="x")

    def hover(self, key, inside):
        if key != self.active:
            self.paint(key, inside)

    def paint(self, key, hovered=False):
        row, text, badge = self.items[key]
        active = key == self.active
        background = NAV_ACTIVE if active else NAV_HOVER if hovered else NAV
        row.configure(background=background)
        text.configure(background=background, foreground=ON_NAV_ACTIVE if active else NAV_TEXT,
                       font=("Segoe UI", 10, "bold" if active else "normal"))
        fill, colour = STATES.get(self.kinds.get(key), STATES["idle"])
        badge.configure(background=fill if badge.cget("text") else background, foreground=colour)

    def recolour(self):
        for key in self.items:
            self.paint(key)

    def select(self, key):
        before, self.active = self.active, key
        if before:
            self.paint(before)
        self.paint(key)

    def badge(self, key, text, kind=None):
        self.kinds[key] = kind
        self.items[key][2].configure(text=text)
        self.paint(key)


class RowMarks(tk.Canvas):
    """The coloured squares in a Treeview's state column. Tk 8.6 can only colour a whole row, so they are drawn on one
    narrow strip over that column, which repeats each row's background and line. One strip per table: a widget per
    square made pages twice as slow to open."""

    def __init__(self, tree, column):
        super().__init__(tree, width=px(18), highlightthickness=0, borderwidth=0)
        themed(self, background="CARD")
        self.tree, self.column, self.pending, self.drawn = tree, column, None, None
        # On a bind tag of its own: a later tree.bind() for the same event would replace a binding on the tree itself.
        tag = f"marks{tree}"
        tree.bindtags((tag, *tree.bindtags()))
        for event in ("<Configure>", "<Map>", "<<TreeviewOpen>>", "<<TreeviewClose>>", "<<TreeviewSelect>>", "<ButtonRelease-1>",
                      "<B1-Motion>"):
            tree.bind_class(tag, event, lambda _: self.schedule())
        self.bind("<Button-1>", self.click)
        self.bind("<Double-1>", lambda event: self.forward("<Double-1>", event))
        self.bind("<MouseWheel>", lambda event: tree.event_generate("<MouseWheel>", delta=event.delta))

    def schedule(self):
        if self.pending is None:
            self.pending = self.after_idle(self.draw)

    def recolour(self):
        self.drawn = None
        self.schedule()

    def rows(self):
        """The rows on screen, top first: (y, height, selected, state)."""
        tree, found = self.tree, []
        item = next(filter(None, map(tree.identify_row, range(0, px(60), 2))), "")
        selected = set(tree.selection())
        while item:
            box = tree.bbox(item, self.column)
            if not box:
                break
            state = next((tag for tag in tree.item(item, "tags") if tag in STATES), None)
            found.append((box[1], box[3], item in selected, state, box[0]))
            below = tree.identify_row(box[1] + box[3] + 1)
            item = below if below != item else ""
        return found

    def draw(self):
        self.pending = None
        rows = self.rows() if self.tree.winfo_ismapped() else []
        if rows == self.drawn:
            return
        self.drawn = rows
        self.delete("all")
        if not rows:
            self.place_forget()
            return
        top, width, size = rows[0][0], px(18), px(9)
        for y, height, selected, state, _ in rows:
            y -= top
            tint = STATES[state][1] if state in TINTED else CARD
            self.create_rectangle(0, y, width, y + height, fill=SELECT if selected else tint, width=0)
            self.create_line(0, y + height - 1, width, y + height - 1, fill=GRID)
            if state:
                middle = y + (height - size) // 2
                self.create_rectangle(px(4), middle, px(4) + size, middle + size, fill=mark_colour(state), width=0)
        self.place(x=rows[0][4] + px(6), y=top, height=rows[-1][0] + rows[-1][1] - top)

    def click(self, event):
        item = self.tree.identify_row(self.winfo_y() + event.y)
        if item:
            self.tree.focus_set()
            self.tree.focus(item)
            self.tree.selection_set(item)

    def forward(self, name, event):
        self.tree.event_generate(name, x=self.winfo_x() + event.x, y=self.winfo_y() + event.y)


TINTED = ("needs", "warn")  # rows of these states also get their state's soft background


class ScrollPage(tk.Canvas):
    """A page's contents (self.page), at least as large as the view: scrollbars appear when the window is too small."""

    def __init__(self, parent, width):
        super().__init__(parent, highlightthickness=0, borderwidth=0, yscrollincrement=px(30))
        themed(self, background="BG")
        self.least = width
        self.vertical = ttk.Scrollbar(parent, command=self.yview)
        self.horizontal = ttk.Scrollbar(parent, orient="horizontal", command=self.xview)
        self.configure(yscrollcommand=self.vertical.set, xscrollcommand=self.horizontal.set)
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        self.grid(row=0, column=0, sticky="nsew")
        self.page = ttk.Frame(self)
        self.window = self.create_window(0, 0, window=self.page, anchor="nw")
        self.enabled, self.pending = lambda: True, None
        self.bind("<Configure>", self.fit)
        parent.winfo_toplevel().bind("<MouseWheel>", self.wheel, add="+")

    def watch(self):
        """Call once the page is built. The page is given its size here, so Tk doesn't report that its contents want more
        room; the frames inside it that grow do."""
        waiting = [self.page]
        while waiting:
            widget = waiting.pop()
            if isinstance(widget, (tk.Frame, ttk.Frame)):
                widget.bind("<Configure>", self.schedule, add="+")
                waiting += widget.winfo_children()

    def schedule(self, _event=None):
        if self.pending is None:
            self.pending = self.after_idle(self.fit)

    def fit(self, _event=None):
        self.pending = None
        width, height = self.winfo_width(), self.winfo_height()
        content_width, content_height = max(width, self.least), max(height, self.page.winfo_reqheight())
        self.itemconfigure(self.window, width=content_width, height=content_height)
        self.configure(scrollregion=(0, 0, content_width, content_height))
        if content_width > width:
            self.horizontal.grid(row=1, column=0, sticky="ew")
        else:
            self.horizontal.grid_remove()
        if content_height > height:
            self.vertical.grid(row=0, column=1, sticky="ns")
        else:
            self.vertical.grid_remove()

    def wheel(self, event):
        table = event.widget.tree if isinstance(event.widget, RowMarks) else event.widget
        if isinstance(table, ttk.Treeview) and table.yview() != (0.0, 1.0):
            return  # it scrolls itself
        if self.enabled() and self.winfo_ismapped():
            self.yview_scroll(-int(event.delta / 120), "units")


class Table(ttk.Treeview):
    """A Treeview whose row tags follow the theme."""

    def __init__(self, parent, **options):
        super().__init__(parent, **options)
        self.recolour()

    def recolour(self):
        for kind in TINTED:
            self.tag_configure(kind, background=STATES[kind][1])
        self.tag_configure("muted", foreground=FAINT)


def scrolled_tree(parent, columns, height=None, show="tree headings", stretch=None, marks=None):
    """A Treeview with a vertical scrollbar in a themed frame. columns: [(key, title, width, anchor)].
    stretch: the columns that share spare width (default: all of them, so a wide window has no
    single huge gap). marks: the column that shows a row's state;
    give its text through state_text() and the row's kind as a tag."""
    frame = ttk.Frame(parent, style="Card.TFrame")
    keys = [key for key, *_ in columns if key != "#0"]
    tree = Table(frame, columns=keys, show=show, selectmode="browse", **({"height": height} if height else {}))
    for key, title, width, anchor in columns:
        tree.heading(key, text=title, anchor=anchor)
        tree.column(key, width=px(width), minwidth=px(50), anchor=anchor,
                    stretch=stretch is None or key in stretch)
    scrollbar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    row_marks = RowMarks(tree, marks) if marks else None

    def scrolled(first, last):
        # Tk calls this whenever rows are added, removed or scrolled, so the squares follow every change.
        scrollbar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.pack_forget()
        elif not scrollbar.winfo_manager():
            scrollbar.pack(side="right", fill="y", before=tree)
        if row_marks:
            row_marks.schedule()

    tree.configure(yscrollcommand=scrolled)
    tree.pack(side="left", fill="both", expand=True)
    return frame, tree


def state_text(text):
    """Text for a state cell, indented to leave room for its square."""
    return "     " + text
