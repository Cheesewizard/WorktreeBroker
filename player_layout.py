"""One shared 2x2 grid per Windows display, reserved by live game windows across brokers."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time

import win32api
import win32con
import win32event
import win32gui

import broker_state
from windows import owner, same_process

SETTINGS = broker_state.RUNS / "player-layout.json"
DEFAULT = {"monitor": "secondary", "overflow": True}
PROPERTY = "WorktreeBroker.PlayerTile"
USER = ctypes.WinDLL("user32", use_last_error=True)
USER.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
USER.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
USER.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
USER.GetPropW.restype = wintypes.HANDLE
USER.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
USER.SetPropW.restype = wintypes.BOOL
DWM = ctypes.WinDLL("dwmapi")
DWM.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]


def settings():
    if not SETTINGS.is_file():
        return DEFAULT.copy()
    data = broker_state.read_json(SETTINGS)
    if not isinstance(data.get("monitor"), str) or not isinstance(data.get("overflow"), bool):
        raise ValueError(f"Invalid window layout in {SETTINGS}")
    return data


def launch_arguments(arguments):
    if any(arg.lower() in ("-batchmode", "-nographics", "-screen-fullscreen") for arg in arguments):
        return arguments
    if settings()["monitor"] == "off":
        return arguments
    return [*arguments, "-screen-fullscreen", "0"]


@contextmanager
def physical_pixels():
    previous = USER.SetThreadDpiAwarenessContext(-4)  # per-monitor aware v2
    if not previous:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        USER.SetThreadDpiAwarenessContext(previous)


def monitors():
    with physical_pixels():
        return [win32api.GetMonitorInfo(handle) for handle, _, _ in win32api.EnumDisplayMonitors()]


def ordered_displays(displays, monitor, overflow):
    if monitor == "off":
        return []
    if monitor in ("primary", "secondary"):
        selected = next((d for d in displays if bool(d["Flags"] & 1) == (monitor == "primary")), None)
    else:
        selected = next((d for d in displays if d["Device"] == monitor), None)
    if not selected:
        return displays if overflow and len(displays) > 1 else []
    return [selected] + ([d for d in displays if d != selected] if overflow else [])


def quadrant(work, index):
    left, top, right, bottom = work
    x, y = (left + right) // 2, (top + bottom) // 2
    return (x if index % 2 else left, y if index >= 2 else top,
            right if index % 2 else x, bottom if index >= 2 else y)


def fitted_rect(cell, frame, invisible):
    """Fit a 16:9 client and its visible frame, allowing invisible resize margins outside the cell."""
    x, y, right, bottom = cell
    left_pad, top_pad, right_pad, bottom_pad = invisible
    width = right - x + left_pad + right_pad - frame[0]
    height = bottom - y + top_pad + bottom_pad - frame[1]
    scale = min(width // 16, height // 9)
    if scale < 1:
        raise ValueError("Display work area is too small for the player's window frame")
    return (x + (width - scale * 16) // 2 - left_pad, y + (height - scale * 9) // 2 - top_pad,
            scale * 16 + frame[0], scale * 9 + frame[1])


def _fit(hwnd, cell):
    # Crossing a DPI boundary can change the title bar and resize borders after the first move.
    for attempt in range(3):
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        _, _, width, height = win32gui.GetClientRect(hwnd)
        frame = (right - left - width, bottom - top - height)
        bounds = wintypes.RECT()
        invisible = (0, 0, 0, 0)
        if DWM.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(bounds), ctypes.sizeof(bounds)) == 0:
            if left <= bounds.left < bounds.right <= right and top <= bounds.top < bounds.bottom <= bottom:
                invisible = (bounds.left - left, bounds.top - top, right - bounds.right, bottom - bounds.bottom)
        target = fitted_rect(cell, frame, invisible)
        if target == (left, top, right - left, bottom - top):
            return
        win32gui.SetWindowPos(hwnd, 0, *target, win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER |
                              win32con.SWP_NOOWNERZORDER | win32con.SWP_ASYNCWINDOWPOS)
        time.sleep(0.08)


def _find_window(pid):
    found = []

    def visit(hwnd, _):
        if (owner(hwnd) == pid and win32gui.IsWindowVisible(hwnd) and
                win32gui.GetClassName(hwnd) == "UnityWndClass" and not win32gui.GetWindow(hwnd, win32con.GW_OWNER)):
            found.append(hwnd)
        return True

    win32gui.EnumWindows(visit, None)
    return found[0] if found else None


def _reserve(hwnd, displays):
    # Window properties vanish on destruction, including after a crash. Only reservation needs serialization.
    mutex = win32event.CreateMutex(None, False, r"Local\WorktreeBroker.PlayerTile")
    if win32event.WaitForSingleObject(mutex, 2000) not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
        raise TimeoutError("Player tile reservation timed out")
    try:
        occupied = set()
        for display in displays:
            key = PROPERTY + display["Device"]
            if USER.GetPropW(hwnd, key):
                return None

            def collect(other, _):
                slot = USER.GetPropW(other, key)
                if slot:
                    occupied.add(slot - 1)
                return True

            occupied.clear()
            win32gui.EnumWindows(collect, None)
            for slot in range(4):
                if slot not in occupied:
                    if not USER.SetPropW(hwnd, key, slot + 1):
                        raise ctypes.WinError(ctypes.get_last_error())
                    return display, slot
        return None
    finally:
        win32event.ReleaseMutex(mutex)


def tile(info):
    args = [arg.lower() for arg in info["arguments"]]
    if "-batchmode" in args or "-nographics" in args:
        return "headless"
    fullscreen = [value for flag, value in zip(args, args[1:]) if flag == "-screen-fullscreen"]
    if fullscreen and fullscreen[-1] == "1":
        return "explicit fullscreen"
    choices = ordered_displays(monitors(), **settings())
    if not choices:
        return "tiling off or selected monitor unavailable"
    with physical_pixels():
        for _ in range(40):
            if not same_process(info["pid"], info["process_started_at"]):
                return "player exited"
            hwnd = _find_window(info["pid"])
            if hwnd:
                break
            time.sleep(0.1)
        else:
            return "no visible Unity window"
        if win32gui.IsIconic(hwnd) or win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_MAXIMIZE:
            return "minimized or maximized"
        reservation = _reserve(hwnd, choices)
        if not reservation:
            return "already placed or grid full"
        display, slot = reservation
        cell = quadrant(display["Work"], slot)
        _fit(hwnd, cell)
        return {"monitor": display["Device"], "slot": slot + 1, "cell": cell}


def place(info, directory):
    """A placement error must never strand a running player without its watchdog."""
    try:
        result = tile(info)
    except Exception as error:
        result = {"error": str(error)}
    try:
        broker_state.write_json(directory / "window.json", result)
    except OSError as error:
        print(f"Could not record player window placement: {error}", flush=True)
    return result
