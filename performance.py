"""Read lightweight process CPU and memory, and Windows GPU memory counters."""

import os
import re
import shutil
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import psutil
from broker_state import PROJECT, unity_root
from gpu_adapters import enumerate_adapters


MIB = 1024 * 1024
MEMORY_COUNTERS = {
    "committed": "Committed Bytes",
    "commit_limit": "Commit Limit",
    "paged": "Pool Paged Bytes",
    "nonpaged": "Pool Nonpaged Bytes",
    "paged_resident": "Pool Paged Resident Bytes",
}


@lru_cache(maxsize=1)
def adapters(counter_luids):
    # Windows can reassign LUIDs after a driver reset. Key DXGI's cache by the IDs PDH sees.
    return enumerate_adapters()


def matched_adapters(usage, process_luids=()):
    """Each GPU with its memory counters. DXGI can list one physical GPU under several LUIDs (an integrated GPU can
    show up several times, only one copy with counters); a copy without counters is dropped when a sibling with the
    same hardware id has them. Identical physical GPUs that each have counters stay separate."""
    luids = frozenset(usage).union(process_luids) - {None}
    devices = adapters(luids)
    if luids.difference(device["luid"] for device in devices):
        # DXGI may still be catching up. Retry on the next sample even if PDH stays unchanged.
        adapters.cache_clear()
    matched = [dict(adapter, usage=usage.get(adapter["luid"])) for adapter in devices]
    counted = {adapter["hardware"] for adapter in matched if adapter["usage"] is not None}
    kept, seen = [], set()
    for adapter in matched:
        if adapter["usage"] is None and adapter["hardware"] in counted:
            continue
        if adapter["usage"] is None and adapter["hardware"] in seen:
            continue  # several counterless copies and none counted: one card is enough
        seen.add(adapter["hardware"])
        kept.append(adapter)
    return kept


def system_counters():
    try:
        import win32pdh as pdh
    except ImportError:
        return {}
    query = pdh.OpenQuery()
    try:
        counters = {
            key: pdh.AddCounter(query, f"\\Memory\\{counter}")
            for key, counter in MEMORY_COUNTERS.items()
        }
        pdh.CollectQueryData(query)
        return {
            key: pdh.GetFormattedCounterValue(counter, pdh.PDH_FMT_LARGE)[1]
            for key, counter in counters.items()
        }
    except pdh.error:
        return {}
    finally:
        pdh.CloseQuery(query)


# GPU memory counters: one PDH query kept open between samples, with a wildcard-instance counter per category and field.
# PDH expands a wildcard instance at every CollectQueryData, so a GPU process started after the dashboard opened appears
# (and one that exited disappears) without re-enumerating. Enumerating instances (EnumObjectItems) returns a cached list
# unless refreshed, and adding a counter per instance on a fresh query every sample took ~1.7 s on a busy machine.
GPU_FIELDS = ("Dedicated Usage", "Shared Usage")
_gpu_query = {"query": None, "counters": []}


def _gpu_counters(pdh):
    if _gpu_query["query"] is None:
        query = pdh.OpenQuery()
        counters = []
        try:
            for category in ("GPU Adapter Memory", "GPU Process Memory"):
                for field in GPU_FIELDS:
                    path = pdh.MakeCounterPath((None, category, "*", None, -1, field))
                    counters.append((category, field, pdh.AddCounter(query, path)))
        except pdh.error:
            pdh.CloseQuery(query)
            raise
        _gpu_query.update(query=query, counters=counters)
    return _gpu_query["query"], _gpu_query["counters"]


def close_gpu_query():
    try:
        import win32pdh as pdh
    except ImportError:
        return
    if _gpu_query["query"] is not None:
        try:
            pdh.CloseQuery(_gpu_query["query"])
        except pdh.error:
            pass
    _gpu_query.update(query=None, counters=[])


def gpu_usage_from_instances(values):
    """{(category, field): {instance: bytes}} to (per adapter luid, per pid summed over adapters, per (pid, luid)).
    Pure: tested. An instance missing from one field's array leaves that field out ("unavailable", not zero)."""
    totals = {}
    for (category, field), instances in values.items():
        for instance, value in instances.items():
            match = re.match(r"pid_(\d+)_", instance)
            luid = re.search(r"luid_0x([0-9a-f]+)_0x([0-9a-f]+)", instance, re.I)
            if category == "GPU Process Memory" and not match:
                continue
            if category == "GPU Adapter Memory" and not luid:
                continue
            adapter = tuple(int(part, 16) for part in luid.groups()) if luid else None
            key = ("process", int(match[1]), adapter) if match else ("adapter", adapter)
            counts = totals.setdefault(key, {})
            counts[field] = counts.get(field, 0) + value
    adapters_usage, by_pid, by_pid_adapter = {}, {}, {}
    for key, value in totals.items():
        if key[0] == "process":
            _, pid, adapter = key
            by_pid_adapter[pid, adapter] = value
            summed = by_pid.setdefault(pid, {})
            for field, amount in value.items():
                summed[field] = summed.get(field, 0) + amount
        else:
            adapters_usage[key[1]] = value
    return adapters_usage, by_pid, by_pid_adapter


def gpu_memory():
    """(per adapter luid, per pid summed over adapters, per (pid, luid)) dedicated and shared usage in bytes. Raises
    pdh.error when the counters can't be read (the query is reopened on the next call)."""
    try:
        import win32pdh as pdh
    except ImportError:
        return {}, {}, {}
    try:
        query, counters = _gpu_counters(pdh)
        pdh.CollectQueryData(query)
        values = {}
        for category, field, counter in counters:
            try:
                values[category, field] = pdh.GetFormattedCounterArray(counter, pdh.PDH_FMT_LARGE)
            except pdh.error:
                values[category, field] = {}  # no instance right now (no GPU process, or counters still starting)
    except pdh.error:
        close_gpu_query()
        raise
    if not any(values["GPU Adapter Memory", field] for field in GPU_FIELDS):
        # CollectQueryData may succeed while the wildcard arrays have stopped updating.
        # Keep any process readings from this sample and reopen the query next time.
        close_gpu_query()
    return gpu_usage_from_instances(values)


GPU_USERS_SHOWN = 6
MODEL_SUFFIXES = (".gguf", ".safetensors", ".onnx", ".bin", ".pt", ".pth", ".ckpt", ".engine", ".plan")
_labels = {}


def _model_from_path(path):
    """A model file as 'folder/name' when the name alone is generic (model.gguf), else just the file name."""
    path = Path(str(path).strip('"'))
    if path.stem.lower() in {"model", "weights", "default"} and path.parent.name:
        return f"{path.parent.name}/{path.name}"
    return path.name


def model_label(cmdline):
    """What a GPU process is running, from its command line alone (pure: tested). Recognises -m / --model <file>,
    any argument that is a model file, a --config JSON that lists models (llama.cpp-style servers), and a Python
    script name. Returns '' when nothing is recognisable."""
    names = []
    for index, argument in enumerate(cmdline):
        lowered = argument.lower()
        value = None
        if lowered in {"-m", "--model", "--model-path", "--checkpoint"} and index + 1 < len(cmdline):
            value = cmdline[index + 1]
        elif lowered.startswith(("--model=", "--model-path=")):
            value = argument.split("=", 1)[1]
        elif lowered.strip('"').endswith(MODEL_SUFFIXES) and index and cmdline[index - 1].lower() not in {"--mmproj"}:
            value = argument
        if value and _model_from_path(value) not in names:
            names.append(_model_from_path(value))
        if lowered == "--config" and index + 1 < len(cmdline):
            names.extend(name for name in _config_models(cmdline[index + 1]) if name not in names)
    if not names:
        script = next((Path(argument).name for argument in cmdline[1:] if argument.lower().endswith(".py")), "")
        return script
    return ", ".join(names)


def _config_models(path):
    import json

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    found = []
    for model in models:
        if isinstance(model, dict):
            source = model.get("path") or model.get("model") or model.get("id")
            if source:
                found.append(_model_from_path(source))
    return found


def _label(pid, created):
    key = (pid, created)
    if key not in _labels:
        try:
            _labels[key] = model_label(psutil.Process(pid).cmdline())
        except (psutil.Error, OSError):
            _labels[key] = ""
        if len(_labels) > 256:
            _labels.pop(next(iter(_labels)))
    return _labels[key]


def gpu_users(by_pid_adapter, table, label=None):
    """Per adapter luid: the processes holding memory on it, biggest first, each {"pid", "name", "label",
    "dedicated", "shared"}. `label(pid, created)` names the model (the real one reads the command line)."""
    label = label or _label
    users = defaultdict(list)
    for (pid, adapter), usage in by_pid_adapter.items():
        dedicated, shared = usage.get("Dedicated Usage"), usage.get("Shared Usage")
        if (dedicated or 0) <= 0 and (shared or 0) <= 0:
            continue
        info = table.get(pid) or {}
        users[adapter].append({"pid": pid, "name": info.get("name") or f"pid {pid}",
                               "label": "",
                               "dedicated": dedicated, "shared": shared})
    for listed in users.values():
        listed.sort(key=lambda item: -((item["dedicated"] or 0) + (item["shared"] or 0)))
        for user in listed[:GPU_USERS_SHOWN]:
            info = table.get(user["pid"])
            if info:
                user["label"] = label(user["pid"], info.get("created"))
    return dict(users)


# Rough sizes for the "room for" line (a mid-sized Unity 6 project). Two budgets, because Windows pages or refuses on
# either: RAM in use (working set: an editor ~5 GiB with its workers, a player ~1 GiB) and reserved memory (private
# commit, which RAM plus the page file must back: a mid-sized project's editor was measured holding about 12 GB with a
# 3 GB working set, and its player about 3 GB). The broker's launch check keeps 2 GiB RAM free for a player; the commit
# budget keeps 4 GiB spare, because running out of commit is what grows the page file and fills the disk.
EDITOR_GIB = 5.0
PLAYER_GIB = 1.0
RESERVE_GIB = 2.0
EDITOR_COMMIT_GIB = 10.0
PLAYER_COMMIT_GIB = 3.0
COMMIT_RESERVE_GIB = 4.0
GIB = 2 ** 30

# Free space on the page file's drive: below these the Machine page warns in red / cautions. A full system drive
# breaks caches, compile checks and temp files, and a page file grown under commit pressure can fill it.
DISK_LOW_GIB = 10.0
DISK_CAUTION_GIB = 25.0
# A page file bigger than RAM has grown under commit pressure; it only shrinks after a restart.
PAGE_FILE_GROWN_RATIO = 1.0

# Command-line helpers that chats and tools start and sometimes leave behind. A group is flagged when it has many
# instances or reserves a lot, so leftovers show before they fill the page file.
HELPER_NAMES = {"dotnet.exe", "powershell.exe", "pwsh.exe", "python.exe", "pythonw.exe", "claude.exe", "node.exe",
                "bash.exe", "git.exe", "uv.exe", "uvx.exe"}
HELPER_COUNT = 10
HELPER_COMMIT_GIB = 2.0
UNITY_NAMES = {"unity.exe"}
PLAYER_NAMES = {name.lower() for name in PROJECT.get("process_names", {}).get("players", [])}


# CPU percentages need two samples: the previous process table's CPU times, keyed by (pid, start time) so a reused pid
# never counts another process's time. Percentages are of the whole machine (all logical processors), like Task
# Manager, and average over the time since the previous sample (5 s while the Overview or Machine page is open).
LOGICAL_CPUS = os.cpu_count() or 1
MIN_CPU_INTERVAL = 0.5  # closer samples (a page opened while a poll is due) reuse the last figures
_previous = {"at": None, "cpu": {}, "result": {}, "machine": None}


def _cpu_percents(table):
    """({pid: percent of the machine since the previous sample}, fresh). Empty on the first sample. A sample under
    MIN_CPU_INTERVAL after the last one returns the last figures (fresh False) and keeps the older baseline, so opening
    a page right after a poll doesn't turn CPU back into "measuring"."""
    now = time.monotonic()
    before, at = _previous["cpu"], _previous["at"]
    if at is not None and now - at < MIN_CPU_INTERVAL:
        return _previous["result"], False
    current = {pid: (info["created"], info.get("cpu", 0.0)) for pid, info in table.items()}
    _previous.update(at=now, cpu=current)
    if at is None:
        _previous["result"] = {}
        return {}, True
    budget = (now - at) * LOGICAL_CPUS
    result = {}
    for pid, (created, cpu) in current.items():
        old = before.get(pid)
        used = cpu - old[1] if old and old[0] == created else cpu if created and created >= time.time() - (now - at) else 0.0
        result[pid] = max(0.0, min(100.0, used / budget * 100))
    _previous["result"] = result
    return result, True


def _project(pid):
    """The -projectPath of a Unity process (only Unity processes are opened, so this stays cheap)."""
    try:
        args = psutil.Process(pid).cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    lowered = [item.casefold() for item in args]
    if "-projectpath" in lowered:
        index = lowered.index("-projectpath")
        if index + 1 < len(args):
            return args[index + 1].replace("\\", "/").rstrip("/")
    return None


def room_for(available, committed=None, commit_limit=None):
    """Room for more players / another editor under the tighter of two budgets: free RAM, and commit headroom (limit
    minus committed). "limited_by" says which one decided ("ram" or "commit"); without commit counters, RAM alone."""
    ram_spare = max(0.0, available / GIB - RESERVE_GIB)
    room = {"players": int(ram_spare // PLAYER_GIB), "editor": ram_spare >= EDITOR_GIB, "limited_by": "ram",
            "ram_spare": ram_spare, "commit_spare": None}
    if committed is None or not commit_limit:
        return room
    commit_spare = max(0.0, (commit_limit - committed) / GIB - COMMIT_RESERVE_GIB)
    room["commit_spare"] = commit_spare
    commit_players, commit_editor = int(commit_spare // PLAYER_COMMIT_GIB), commit_spare >= EDITOR_COMMIT_GIB
    # The budget that allows less decides: fewer players first, then no editor, then the smaller share of an editor.
    if (commit_players, commit_editor, commit_spare / EDITOR_COMMIT_GIB) < (
            room["players"], room["editor"], ram_spare / EDITOR_GIB):
        room["limited_by"] = "commit"
    room["players"] = min(room["players"], commit_players)
    room["editor"] = room["editor"] and commit_editor
    return room


def leftover_helpers(table):
    """[{"name", "count", "commit", "ws", "orphans"}] for helper groups with many instances or a big reservation, the
    biggest reservation first. "orphans" counts instances whose parent has exited: the likeliest leftovers."""
    groups = {}
    for pid, info in table.items():
        if not pid or (info.get("name") or "").lower() not in HELPER_NAMES:
            continue
        group = groups.setdefault(info["name"].lower(),
                                  {"name": info["name"], "count": 0, "commit": 0, "ws": 0, "orphans": 0})
        group["count"] += 1
        group["commit"] += info.get("commit", 0)
        group["ws"] += info.get("ws", 0)
        parent = table.get(info.get("ppid"))
        # A reused parent id doesn't count as the parent: a real parent started before its child.
        if parent is None or (parent.get("created") and info.get("created") and parent["created"] > info["created"]):
            group["orphans"] += 1
    flagged = [group for group in groups.values()
               if group["count"] >= HELPER_COUNT or group["commit"] >= HELPER_COMMIT_GIB * GIB]
    return sorted(flagged, key=lambda group: -group["commit"])


def parse_paging_files(entries):
    """True when Windows sizes a page file itself: "?:\\pagefile.sys" (all drives automatic), a bare path, or
    "<path> 0 0" (system managed size). False for fixed sizes or no page file."""
    if isinstance(entries, str):
        entries = [entries]
    for entry in (item.split() for item in entries or [] if item and item.strip()):
        if entry[0].startswith("?:") or len(entry) == 1 or entry[1:3] == ["0", "0"]:
            return True
    return False


@lru_cache(maxsize=1)
def page_file_system_managed():
    """parse_paging_files of the registry's PagingFiles, or None if unreadable. Only changes after a restart: read once."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management") as key:
            return parse_paging_files(winreg.QueryValueEx(key, "PagingFiles")[0])
    except OSError:
        return None


def page_file_status(files, total_ram, system_managed, disk_free, disk_total, drive="C:"):
    """Page file totals and the free space on its drive, plus warnings as (level, text), level "error" or "warn"."""
    allocated = sum(item["allocated"] for item in files)
    used, peak = sum(item["used"] for item in files), sum(item["peak"] for item in files)
    warnings = []
    if files and allocated > PAGE_FILE_GROWN_RATIO * total_ram:
        warnings.append(("warn", (
            f"The page file has grown to {allocated / GIB:.0f} GiB ({allocated / max(1, total_ram):.1f}× RAM) while it "
            f"holds {used / GIB:.1f} GiB (peak {peak / GIB:.1f} GiB). Windows grew it when reserved memory ran short; "
            f"it only shrinks after a restart.")))
    if disk_free is not None and disk_free < DISK_LOW_GIB * GIB:
        warnings.append(("error", (
            f"{drive} has only {disk_free / GIB:.1f} GiB free. When it fills, writes fail (voice cache, compile check, "
            f"temp files)" + (" and the page file can't grow, so programs fail to reserve memory." if files else "."))))
    elif disk_free is not None and disk_free < DISK_CAUTION_GIB * GIB:
        warnings.append(("warn", f"{drive} has {disk_free / GIB:.1f} GiB free."))
    return {"allocated": allocated, "used": used, "peak": peak, "system_managed": system_managed,
            "paths": [item["path"] for item in files], "drive": drive, "disk_free": disk_free,
            "disk_total": disk_total, "warnings": warnings}


def page_file_sample(total_ram):
    import procs

    try:
        files = procs.page_files()
    except OSError:
        files = []
    path = files[0]["path"] if files else ""
    drive = path[:2] if path[1:3] == ":\\" else os.environ.get("SystemDrive", "C:")
    try:
        disk = shutil.disk_usage(drive + "\\")
        disk_free, disk_total = disk.free, disk.total
    except OSError:
        disk_free = disk_total = None
    return page_file_status(files, total_ram, page_file_system_managed(), disk_free, disk_total, drive)


def sample(rows):
    """Memory snapshot for the Machine page. One process-table call (working set and commit of every process), one
    page-file call, a few perf counters and a disk-free call: no per-process opens and no WMI.

    Each section is read on its own: a section that fails is left empty (shown as unavailable) and its error goes in
    "errors" ({section: message}), so a GPU counter failure doesn't stop RAM, commit or CPU from updating."""
    import procs

    errors = {}

    def section(name, read, empty):
        try:
            return read()
        except Exception as error:  # noqa: BLE001 - reported per section, never fatal for the rest
            errors[name] = str(error) or type(error).__name__
            return empty

    memory = psutil.virtual_memory()
    gpu, gpu_by_pid, gpu_by_pid_adapter = section("GPU memory", gpu_memory, ({}, {}, {}))
    table = section("Processes", procs.processes, {})
    if table and procs.fallback_reason:
        errors["Processes"] = f"read with psutil (slow) because the fast call failed: {procs.fallback_reason}"
    cpu, fresh = section("CPU", lambda: _cpu_percents(table) if table else ({}, False), ({}, False))
    # psutil keeps its own previous reading; its first call only primes it, so the first sample shows no number. It is
    # read only when the per-process figures are new, so both cover the same interval.
    if fresh:
        _previous["machine"] = section("CPU", lambda: psutil.cpu_percent(interval=None), None)
    machine_cpu = _previous["machine"] if cpu else None

    groups, cpu_groups = defaultdict(lambda: {"ws": 0, "commit": 0, "count": 0}), defaultdict(float)
    for pid, info in table.items():
        if info["name"] and pid:  # pid 0 is the Idle process: its "CPU" is free time
            group = groups[info["name"]]
            group["ws"] += info["ws"]
            group["commit"] += info.get("commit", 0)
            group["count"] += 1
            cpu_groups[info["name"]] += cpu.get(pid, 0.0)

    def dedicated(pids):
        values = [gpu_by_pid[pid]["Dedicated Usage"] for pid in pids
                  if gpu_by_pid.get(pid, {}).get("Dedicated Usage") is not None]
        return sum(values) if values else None

    targets, claimed = [], set()

    def add(name, kind, pid, note=""):
        helpers = [child for child in procs.descendants(table, pid) if child not in claimed]
        claimed.update([pid, *helpers])
        own = table[pid]["ws"]
        helper_ram = sum(table[child]["ws"] for child in helpers)
        own_commit = table[pid].get("commit", 0)
        helper_commit = sum(table[child].get("commit", 0) for child in helpers)
        targets.append({
            "name": name, "kind": kind, "pid": pid, "ram": own + helper_ram, "own": own,
            "commit": own_commit + helper_commit, "own_commit": own_commit, "helper_commit": helper_commit,
            "cpu": sum(cpu.get(item, 0.0) for item in (pid, *helpers)) if cpu else None,
            "helpers": len(helpers), "helper_ram": helper_ram, "gpu": dedicated([pid, *helpers]), "note": note,
        })

    # Windows the dashboard already knows (editor per worktree, registered players).
    for row in rows:
        for window in row["windows"]:
            pid = window["pid"]
            info = table.get(pid)
            if info is None or abs(info["created"] - window["started_at"]) > 1:
                continue
            add(row["name"], window["kind"], pid)

    # Every other Unity editor or project player: extra editors are the RAM problem this tab exists to show.
    known = {str(unity_root(row["path"])).replace("\\", "/").casefold(): row["name"] for row in rows}
    for pid, info in sorted(table.items(), key=lambda item: -item[1].get("commit", item[1]["ws"])):
        lowered = info["name"].lower()
        if pid in claimed or (lowered not in UNITY_NAMES and lowered not in PLAYER_NAMES):
            continue
        parent = table.get(info["ppid"])
        if parent and parent["name"].lower() in UNITY_NAMES and info["ppid"] in claimed:
            continue
        if lowered in UNITY_NAMES:
            project = _project(pid) or "unknown project"
            name = known.get(project.casefold(), project)
            note = "" if project.casefold() in known else "not a worktree"
            add(name, "Editor" if info["ws"] > 512 * 2 ** 20 else "Unity worker", pid, note)
        else:
            add("Standalone player", info["name"], pid, "not registered")

    users = gpu_users(gpu_by_pid_adapter, table)
    gpus = section("GPU memory", lambda: [dict(adapter, users=users.get(adapter["luid"], []))
                                          for adapter in matched_adapters(gpu, users)], [])
    system = section("Memory counters", lambda: system_counters() or procs.memory_snapshot(), {})
    room = room_for(memory.available, system.get("committed"), system.get("commit_limit"))
    # The Windows sandbox can return a successful process scan limited to the launcher's children.
    # The host System process (PID 4) is absent in that view.
    if os.environ.get("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY") and 4 not in table:
        room["editors_running"] = None
    else:
        room["editors_running"] = sum(1 for item in targets if item["kind"] == "Editor")
    return {
        "total_ram": memory.total, "available_ram": memory.available,
        "gpus": gpus, "targets": targets, "system": system, "room": room, "errors": errors,
        "page_file": section("Page file", lambda: page_file_sample(memory.total), {}),
        "helpers": leftover_helpers(table),
        "process_groups": [(name, group["count"], cpu_groups[name] if cpu else None, group["ws"], group["commit"])
                           for name, group in groups.items()],
        "top": sorted(groups.items(), key=lambda item: item[1]["commit"], reverse=True)[:6],
        "cpu": machine_cpu, "logical_cpus": LOGICAL_CPUS,
        "top_cpu": sorted(cpu_groups.items(), key=lambda item: item[1], reverse=True)[:5] if cpu else [],
    }


# ---------------------------------------------------------------- wording for the Machine page (pure: tested)

def _plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def describe(sample):
    """The Machine page's text from a sample: {"commit", "page_file", "disk", "capacity", "room_short", "consumers",
    "helpers", "banners": [(level, text)]} plus meter fractions and levels. Kept apart from Tk so tests can read it."""
    gib = GIB
    system = sample.get("system") or {}
    total, available = sample["total_ram"], sample["available_ram"]
    out = {"banners": []}
    if system:
        committed, limit = system["committed"], system["commit_limit"]
        # "Reserved" is Windows' commit charge: memory promised to programs, backed by RAM plus the page file.
        out["commit"] = (f"Reserved memory  {committed / gib:.1f} of {limit / gib:.1f} GiB  ·  "
                         f"{max(0, limit - committed) / gib:.1f} GiB left")
        out["commit_fraction"] = committed / max(1, limit)
    else:
        out["commit"], out["commit_fraction"] = "Reserved memory  unavailable", 0.0

    page = sample.get("page_file") or {}
    if page.get("paths"):
        managed = {True: "system-managed", False: "fixed size", None: "sizing unknown"}[page.get("system_managed")]
        out["page_file"] = (f"Page file  {page['allocated'] / gib:.1f} GiB on disk  ·  {page['used'] / gib:.1f} in use  ·  "
                            f"peak {page['peak'] / gib:.1f}  ·  {managed}")
        out["page_file_fraction"] = page["used"] / max(1, page["allocated"])
        # The bar is how big the file is next to RAM: amber once it's grown past RAM, red at twice RAM.
        grown = page["allocated"] / max(1, total)
        out["page_file_level"] = "error" if grown >= 2 else "warn" if grown > PAGE_FILE_GROWN_RATIO else "ok"
    elif page:
        out["page_file"], out["page_file_fraction"], out["page_file_level"] = "Page file  none", 0.0, "ok"
    else:
        out["page_file"], out["page_file_fraction"], out["page_file_level"] = "Page file  unavailable", 0.0, "ok"
    if page.get("disk_free") is not None:
        free, size = page["disk_free"], page["disk_total"]
        out["disk"] = f"Drive {page['drive']}  {free / gib:.1f} GiB free of {size / gib:.0f} GiB"
        out["disk_fraction"] = 1 - free / max(1, size)
        out["disk_level"] = ("error" if free < DISK_LOW_GIB * gib else "warn" if free < DISK_CAUTION_GIB * gib
                             else "ok")
    else:
        out["disk"], out["disk_fraction"], out["disk_level"] = "Drive  unavailable", 0.0, "ok"

    room = sample.get("room") or {}
    players, editor, running = room.get("players", 0), room.get("editor", False), room.get("editors_running", 0)
    # Both budgets are net of what the broker keeps free (RESERVE_GIB of RAM, COMMIT_RESERVE_GIB of commit).
    ram_basis = (f"{room.get('ram_spare', 0):.1f} GiB of RAM to spare (an editor needs ~{EDITOR_GIB:.0f}, "
                 f"a player ~{PLAYER_GIB:.0f})")
    commit_basis = (f"{room['commit_spare']:.1f} GiB of reserved memory to spare (an editor needs "
                    f"~{EDITOR_COMMIT_GIB:.0f}, a player ~{PLAYER_COMMIT_GIB:.0f})"
                    if room.get("commit_spare") is not None else None)
    if room.get("limited_by") == "commit":
        basis = f"by reserved memory: {commit_basis}; {ram_basis}"
    else:
        basis = f"by RAM: {ram_basis}" + (f"; {commit_basis}" if commit_basis else "")
    out["capacity"] = (f"{_plural(running, 'Unity editor')} running  ·  room for {players} more "
                       f"player{'' if players == 1 else 's'}  ·  {'room' if editor else 'no room'} for another editor\n"
                       f"Limited {basis}")
    # One sentence for the Overview: what can be started, nothing about how it was worked out.
    plural = "" if players == 1 else "s"
    if players:
        out["room_short"] = f"Room for {players} more player{plural}" + (
            " and another editor" if editor else ", not another editor")
    else:
        out["room_short"] = "No room for another player or editor"
    out["room_level"] = "ok" if players else "warn"
    if running is None:
        out["room_short"] = "Restricted session: Unity and GPU readings may be missing"
        out["capacity"] = out["room_short"] + "\nClose this window and run Open Dashboard.cmd from File Explorer."
        out["room_level"] = "warn"

    top = "  ·  ".join(
        f"{name}{' ×' + str(group['count']) if group['count'] > 1 else ''} {group['commit'] / gib:.1f} GiB "
        f"({group['ws'] / gib:.1f} in RAM)" for name, group in sample.get("top", []))
    lines = [f"Largest process groups by reserved memory  ·  {top}"]
    if system:
        if "paged" in system:
            paged = f"{system['paged'] / gib:.2f} GiB paged"
            if "paged_resident" in system:
                paged += f" ({system['paged_resident'] / gib:.2f} in RAM)"
        else:
            paged = f"{system['paged_resident'] / gib:.2f} GiB paged resident"
        lines.append(f"Kernel pools  ·  {system['nonpaged'] / gib:.2f} GiB nonpaged  ·  {paged}")
    out["consumers"] = "\n".join(lines)

    helpers = sample.get("helpers") or []
    out["helpers"] = ("Many helper processes, possibly left behind  ·  " + "  ·  ".join(
        f"{group['name']} ×{group['count']} reserving {group['commit'] / gib:.1f} GiB"
        + (f" ({group['orphans']} whose parent has exited)" if group["orphans"] else "")
        for group in helpers)) if helpers else ""

    out["gpus"] = [describe_gpu(adapter) for adapter in sample.get("gpus", [])]

    free_ram = available / gib
    if free_ram < 2.0:
        out["banners"].append(("error", f"Memory is low: {free_ram:.2f} GiB free. Unity editors and players need about "
                                        "5 GiB and 1 GiB. Close something before starting more."))
    if system and out["commit_fraction"] >= 0.9:
        out["banners"].append(("error" if out["commit_fraction"] >= 0.95 else "warn", (
            f"Reserved memory is at {out['commit_fraction']:.0%} of the limit. Windows grows the page file to make room, "
            "which takes disk space; close an editor, a player or leftover helpers.")))
    out["banners"].extend(page.get("warnings", []))
    return out


def describe_gpu(adapter):
    """Report measured counters without inferring residency, eviction or memory architecture."""
    users = []
    listed = adapter.get("users") or []
    for user in listed[:GPU_USERS_SHOWN]:
        name = user["name"].removesuffix(".exe")
        what = f"{name} · {user['label']}" if user["label"] else name
        dedicated = f"{user['dedicated'] / MIB:,.1f} MiB" if user["dedicated"] is not None else "unavailable"
        shared = f"{user['shared'] / MIB:,.1f} MiB" if user["shared"] is not None else "unavailable"
        users.append(f"{what}\n  {dedicated} dedicated · {shared} shared")
    if len(listed) > GPU_USERS_SHOWN:
        users.append(f"+{len(listed) - GPU_USERS_SHOWN} more processes")
    # Integrated or discrete is Windows' answer (gpu_adapters, DXCore); None means unknown, never guessed from memory.
    return {"users": users, "integrated": adapter.get("integrated"), "memory_note": (
        "Model residency / spill: unverified.\n"
        "Shared memory is system RAM accessible to this GPU; it does not prove eviction.\n"
        "Process figures can count the same allocation more than once; do not add them together.")}
