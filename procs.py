"""Every process's name, parent, working set, private commit and CPU time from one Windows call.

psutil opens each process separately; with ~1,000 processes that took 6-17 s per refresh and starved the dashboard.
NtQuerySystemInformation(SystemProcessInformation) returns the whole table in one system call (a few milliseconds).
Offsets are the documented x64 SYSTEM_PROCESS_INFORMATION layout, so processes() reads the table with psutil instead
(slower, same fields) when Python isn't 64-bit or the system call fails. page_files() has no psutil equivalent: it
raises OSError and the caller shows the page file as unavailable.
"""

import ctypes
from ctypes import wintypes

import psutil

NATIVE = ctypes.sizeof(ctypes.c_void_p) == 8  # the offsets below are the x64 layout
fallback_reason = None  # why the last processes() call used psutil, or None; the dashboard shows it

SYSTEM_PROCESS_INFORMATION = 5
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
EPOCH_AS_FILETIME = 116444736000000000  # 1970-01-01 in 100 ns ticks since 1601

_ntdll = ctypes.WinDLL("ntdll")
_ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
_ntdll.NtQuerySystemInformation.restype = ctypes.c_ulong


class PerformanceInformation(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable",
            "SystemCache", "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")
    ] + [(name, wintypes.DWORD) for name in ("HandleCount", "ProcessCount", "ThreadCount")]


def memory_snapshot():
    """GetPerformanceInfo reports page counts, without a resident subset for the paged pool."""
    info = PerformanceInformation()
    if not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError()
    return {"committed": info.CommitTotal * info.PageSize, "commit_limit": info.CommitLimit * info.PageSize,
            "paged": info.KernelPaged * info.PageSize, "nonpaged": info.KernelNonpaged * info.PageSize}


def _read(buffer, offset, kind):
    return kind.from_buffer(buffer, offset).value


def processes():
    """{pid: {"name", "ppid", "ws", "commit" (bytes), "created" (epoch seconds), "cpu" (user + kernel seconds)}}.

    "ws" is the working set (what sits in RAM now). "commit" is PagefileUsage, the process's private commit charge
    (Task Manager's "Commit size", .NET's PagedMemorySize64): memory it has reserved that RAM or the page file must
    back. A parked editor can hold 12 GB of commit with a 3 GB working set, so commit is what fills the page file.
    One system call on 64-bit Python; psutil (one open per process) when that isn't possible or fails.
    """
    global fallback_reason
    if NATIVE:
        try:
            table = native_processes()
            fallback_reason = None
            return table
        except OSError as error:
            fallback_reason = str(error)
    else:
        fallback_reason = "Python is not 64-bit"
    return psutil_processes()


def psutil_processes():
    """The same table as native_processes from psutil. Processes it may not read keep zeros. Slow: psutil opens every
    process (seconds per call with ~1,000 processes), so it is only the fallback."""
    result = {}
    for process in psutil.process_iter(["name", "ppid", "create_time", "cpu_times", "memory_info"]):
        info = process.info
        memory, times = info.get("memory_info"), info.get("cpu_times")
        result[process.pid] = {
            "name": info.get("name") or ("Idle" if process.pid == 0 else ""), "ppid": info.get("ppid") or 0,
            # On Windows psutil's rss is the working set and vms is PagefileUsage (private commit).
            "ws": getattr(memory, "wset", getattr(memory, "rss", 0)) if memory else 0,
            "commit": getattr(memory, "private", getattr(memory, "vms", 0)) if memory else 0,
            "cpu": (times.user + times.system) if times else 0.0,
            "created": info.get("create_time") or 0.0,
        }
    return result


def native_processes():
    """processes() from one NtQuerySystemInformation call (x64 layout only)."""
    size = 1 << 20
    for _ in range(8):
        buffer = (ctypes.c_byte * size)()
        needed = ctypes.c_ulong()
        status = _ntdll.NtQuerySystemInformation(SYSTEM_PROCESS_INFORMATION, buffer, size, ctypes.byref(needed))
        if status == STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, needed.value + (1 << 16))
            continue
        if status != 0:
            raise OSError(f"NtQuerySystemInformation failed: 0x{status:08x}")
        break
    else:
        raise OSError("NtQuerySystemInformation: process table kept growing")
    result = {}
    offset = 0
    base = ctypes.addressof(buffer)
    while True:
        next_entry = _read(buffer, offset, ctypes.c_ulong)
        created = _read(buffer, offset + 0x20, ctypes.c_longlong)
        cpu_ticks = _read(buffer, offset + 0x28, ctypes.c_longlong) + _read(buffer, offset + 0x30, ctypes.c_longlong)
        name_length = _read(buffer, offset + 0x38, ctypes.c_ushort)
        name_pointer = _read(buffer, offset + 0x40, ctypes.c_void_p)
        pid = _read(buffer, offset + 0x50, ctypes.c_void_p) or 0
        ppid = _read(buffer, offset + 0x58, ctypes.c_void_p) or 0
        working_set = _read(buffer, offset + 0x90, ctypes.c_size_t)
        private_commit = _read(buffer, offset + 0xB8, ctypes.c_size_t)  # PagefileUsage
        name = ctypes.wstring_at(name_pointer, name_length // 2) if name_pointer else ("Idle" if pid == 0 else "")
        result[pid] = {
            "name": name, "ppid": ppid, "ws": working_set, "commit": private_commit, "cpu": cpu_ticks / 1e7,
            "created": (created - EPOCH_AS_FILETIME) / 1e7 if created else 0.0,
        }
        if not next_entry:
            break
        offset += next_entry
    del base
    return result


SYSTEM_PAGEFILE_INFORMATION = 18
PAGE_SIZE = 4096


def page_files():
    """[{"path", "allocated", "used", "peak"} (bytes)] for each page file, from one cheap system call.

    The same numbers as Win32_PageFileUsage without starting WMI. SYSTEM_PAGEFILE_INFORMATION (x64): NextEntryOffset,
    TotalSize, TotalInUse, PeakUsage (ULONGs, in pages), then the file name as a UNICODE_STRING at 0x10.
    """
    if not NATIVE:
        raise OSError("page files are read with the x64 layout only")
    size = 4096
    for _ in range(4):
        buffer = (ctypes.c_byte * size)()
        needed = ctypes.c_ulong()
        status = _ntdll.NtQuerySystemInformation(SYSTEM_PAGEFILE_INFORMATION, buffer, size, ctypes.byref(needed))
        if status == STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, needed.value)
            continue
        if status != 0:
            raise OSError(f"NtQuerySystemInformation(page files) failed: 0x{status:08x}")
        break
    else:
        return []
    if not needed.value:
        return []  # no page file at all
    result, offset = [], 0
    while True:
        next_entry = _read(buffer, offset, ctypes.c_ulong)
        total, in_use, peak = (_read(buffer, offset + delta, ctypes.c_ulong) for delta in (4, 8, 12))
        name_length = _read(buffer, offset + 0x10, ctypes.c_ushort)
        name_pointer = _read(buffer, offset + 0x18, ctypes.c_void_p)
        name = ctypes.wstring_at(name_pointer, name_length // 2) if name_pointer else ""
        result.append({"path": name.removeprefix(r"\??" + "\\"), "allocated": total * PAGE_SIZE,
                       "used": in_use * PAGE_SIZE, "peak": peak * PAGE_SIZE})
        if not next_entry:
            break
        offset += next_entry
    return result


def descendants(table, pid):
    """All processes started (directly or indirectly) by pid that are still running."""
    children = {}
    for child, info in table.items():
        children.setdefault(info["ppid"], []).append(child)
    found, stack = [], list(children.get(pid, []))
    while stack:
        child = stack.pop()
        if child == pid or child in found:
            continue
        # A reused parent id can make an old process look like a child: a real child starts after its parent.
        if table[child]["created"] and table[pid]["created"] and table[child]["created"] < table[pid]["created"]:
            continue
        found.append(child)
        stack.extend(children.get(child, []))
    return found
