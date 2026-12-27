"""The Machine page's numbers and wording (performance.py) and the refresh failure line (dashboard.py), from made-up
samples; one smoke test reads the real process table and page file. Run from the repository folder:
python -m pytest -q -p no:cacheprovider test_machine.py"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import performance
import procs

GIB = 2 ** 30



def tk_root():
    """A hidden Tk root for the dashboard tests. Tk sometimes fails to read its own library files on Windows
    (`couldn't read file ... init.tcl` / `msgs/en_gb.msg`), locally and on CI runners, with nothing wrong in the
    dashboard; retry, then skip rather than fail, since these tests check dashboard logic, not the Tk install."""
    import tkinter as tk
    for attempt in range(3):
        try:
            root = tk.Tk()
            root.withdraw()
            return root
        except tk.TclError as error:
            last = error
            time.sleep(0.5)
    pytest.skip(f"Tk could not start: {str(last).splitlines()[0]}")

def proc(name, ws_gib, commit_gib, ppid=1, created=100.0):
    return {"name": name, "ppid": ppid, "ws": int(ws_gib * GIB), "commit": int(commit_gib * GIB), "created": created,
            "cpu": 0.0}


# ---------------------------------------------------------------- room

def test_room_uses_commit_headroom_when_it_is_tighter():
    # 2026-11-16: 12 GiB of RAM free but only 6.8 GiB of commit headroom (71.9 of 78.7).
    room = performance.room_for(available=12 * GIB, committed=71.9 * GIB, commit_limit=78.7 * GIB)
    assert room["limited_by"] == "commit"
    assert room["editor"] is False  # 2.8 GiB spare after the reserve: an editor reserves ~10
    assert room["players"] == 0


def test_room_uses_ram_when_commit_is_plentiful():
    room = performance.room_for(available=3 * GIB, committed=20 * GIB, commit_limit=64 * GIB)
    assert room["limited_by"] == "ram"
    assert room["players"] == 1 and room["editor"] is False


def test_room_without_commit_counters_falls_back_to_ram():
    room = performance.room_for(available=20 * GIB)
    assert room == {"players": 18, "editor": True, "limited_by": "ram", "ram_spare": 18.0, "commit_spare": None}


# ---------------------------------------------------------------- leftover helpers

def test_many_helpers_are_flagged_with_count_commit_and_orphans():
    table = {1: proc("explorer.exe", 0.1, 0.1, ppid=0, created=1.0)}
    for pid in range(100, 118):  # 18 powershells, 6 of them orphaned (parent 999 is gone)
        table[pid] = proc("powershell.exe", 0.01, 0.07, ppid=999 if pid < 106 else 1)
    table[200] = proc("dotnet.exe", 0.1, 0.2)
    flagged = performance.leftover_helpers(table)
    assert [group["name"] for group in flagged] == ["powershell.exe"]
    group = flagged[0]
    assert group["count"] == 18 and group["orphans"] == 6
    assert group["commit"] == pytest.approx(18 * 0.07 * GIB, rel=1e-6)


def test_a_few_helpers_with_a_big_reservation_are_flagged():
    table = {1: proc("explorer.exe", 0.1, 0.1, ppid=0, created=1.0),
             2: proc("claude.exe", 1.0, 3.0), 3: proc("claude.exe", 0.5, 1.0)}
    assert [group["name"] for group in performance.leftover_helpers(table)] == ["claude.exe"]


def test_a_reused_parent_id_counts_as_an_orphan():
    table = {1: proc("explorer.exe", 0.1, 0.1, ppid=0, created=500.0)}  # started after its "child": a reused pid
    for pid in range(10, 20):
        table[pid] = proc("python.exe", 0.01, 0.05, ppid=1, created=100.0)
    assert performance.leftover_helpers(table)[0]["orphans"] == 10


# ---------------------------------------------------------------- page file and disk

@pytest.mark.parametrize("entries, managed", [
    (["?:\\pagefile.sys"], True),
    (["C:\\pagefile.sys 0 0"], True),
    (["C:\\pagefile.sys"], True),
    (["C:\\pagefile.sys 16384 32768"], False),
    ([], False),
    ("C:\\pagefile.sys 0 0", True),
])
def test_paging_files_registry_value(entries, managed):
    assert performance.parse_paging_files(entries) is managed


def page_file(allocated, used, peak):
    return [{"path": "C:\\pagefile.sys", "allocated": int(allocated * GIB), "used": int(used * GIB),
             "peak": int(peak * GIB)}]


def test_grown_page_file_and_full_drive_warn():
    status = performance.page_file_status(page_file(47.4, 7.6, 10.6), 31.3 * GIB, True, 0, 1907 * GIB, "C:")
    levels = [level for level, _ in status["warnings"]]
    assert levels == ["warn", "error"]
    assert "47 GiB" in status["warnings"][0][1] and "restart" in status["warnings"][0][1]
    assert "C: has only 0.0 GiB free" in status["warnings"][1][1]


def test_page_file_at_ram_size_and_roomy_drive_is_quiet():
    status = performance.page_file_status(page_file(16, 1, 2), 32 * GIB, True, 200 * GIB, 1000 * GIB, "C:")
    assert status["warnings"] == []


def test_drive_under_caution_level_warns_amber():
    status = performance.page_file_status(page_file(16, 1, 2), 32 * GIB, True, 20 * GIB, 1000 * GIB, "C:")
    assert status["warnings"] == [("warn", "C: has 20.0 GiB free.")]


# ---------------------------------------------------------------- wording

def sample_like_2026_11_16():
    return {
        "total_ram": int(31.3 * GIB), "available_ram": int(3.26 * GIB),
        "system": {"committed": int(71.9 * GIB), "commit_limit": int(78.7 * GIB), "paged": int(3.7 * GIB),
                   "nonpaged": int(4.2 * GIB), "paged_resident": int(2.62 * GIB)},
        "room": dict(performance.room_for(int(3.26 * GIB), int(71.9 * GIB), int(78.7 * GIB)), editors_running=1),
        "page_file": performance.page_file_status(page_file(47.4, 7.6, 10.6), int(31.3 * GIB), True,
                                                  int(4 * GIB), 1907 * GIB, "C:"),
        "helpers": [{"name": "powershell.exe", "count": 18, "commit": int(1.2 * GIB), "ws": 0, "orphans": 3}],
        "top": [("Unity.exe", {"commit": int(16.7 * GIB), "ws": int(5.1 * GIB), "count": 3}),
                ("Game.exe", {"commit": int(2.9 * GIB), "ws": int(0.5 * GIB), "count": 1})],
        "top_cpu": [("Unity.exe", 21.0)],
    }


def test_describe_shows_reserved_page_file_disk_and_helpers():
    text = performance.describe(sample_like_2026_11_16())
    assert text["commit"].startswith("Reserved memory  71.9 of 78.7 GiB")
    assert "47.4 GiB on disk" in text["page_file"] and "system-managed" in text["page_file"]
    assert text["page_file_level"] == "warn"
    assert text["disk_level"] == "error" and text["disk"].startswith("Drive C:  4.0 GiB free")
    assert text["consumers"].startswith("Largest process groups by reserved memory  ·  Unity.exe ×3 16.7 GiB (5.1 in RAM)")
    assert "powershell.exe ×18 reserving 1.2 GiB (3 whose parent has exited)" in text["helpers"]
    assert "Limited by reserved memory" in text["capacity"] and text["room_short"].startswith(("Room for", "No room"))
    levels = [level for level, _ in text["banners"]]
    assert levels == ["warn", "warn", "error"]  # commit at 91 %, page file grown, drive nearly full


def test_describe_is_quiet_on_a_healthy_machine():
    sample = sample_like_2026_11_16()
    sample.update(available_ram=20 * GIB, helpers=[],
                  system=dict(sample["system"], committed=30 * GIB, commit_limit=100 * GIB),
                  page_file=performance.page_file_status(page_file(16, 1, 2), 32 * GIB, True, 300 * GIB, 1907 * GIB))
    sample["room"] = dict(performance.room_for(20 * GIB, 30 * GIB, 100 * GIB), editors_running=1)
    text = performance.describe(sample)
    assert text["banners"] == [] and text["helpers"] == ""
    assert "room for another editor" in text["capacity"] and "Limited by RAM" in text["capacity"]


# ---------------------------------------------------------------- refresh failure line

def test_git_timeout_message_says_why_and_that_it_retries():
    import dashboard

    error = subprocess.TimeoutExpired(["git", "-C", "C:\\Repo", "worktree", "list", "--porcelain", "-z"], 5)
    since = time.mktime((2026, 11, 16, 11, 5, 0, 0, 0, -1))
    text = dashboard.refresh_failure_text(error, since, 3, have_list=True)
    assert text.startswith("git worktree list took over 5 s (the machine is busy or paging")
    assert "Showing the last worktree list" in text
    assert "retrying every 2 s (attempt 3, failing since 11:05:00)" in text
    assert "--porcelain" not in text


def test_other_refresh_failures_keep_the_error_and_retry_note():
    import dashboard

    text = dashboard.refresh_failure_text(RuntimeError("boom"), time.time(), 1)
    assert text.startswith("Refresh failed: boom. Retrying every 2 s (attempt 1")


# ---------------------------------------------------------------- the real machine (Windows only)

@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows process table")
def test_real_process_table_has_commit_and_page_files_read_cheaply():
    started = time.perf_counter()
    table = procs.processes()
    files = procs.page_files()
    assert time.perf_counter() - started < 2
    me = table[__import__("os").getpid()]
    assert me["commit"] > 0 and me["ws"] > 0
    for item in files:
        assert item["path"].lower().endswith(".sys") and not item["path"].startswith("\\??")
        assert item["allocated"] >= item["used"] >= 0


# ---------------------------------------------------------------- models on the GPU and spill

MIB = 2 ** 20
RX = {"name": "Example(TM) Discrete X1", "dedicated_max": 8 * GIB, "shared_max": 16 * GIB, "luid": (0, 1),
      "integrated": False}
IGPU = {"name": "Example(TM) Integrated I1", "dedicated_max": 418 * MIB, "shared_max": 16 * GIB, "luid": (0, 2),
        "integrated": True}


def test_model_label_reads_model_flags_config_files_and_scripts(tmp_path):
    assert performance.model_label(["llama-server.exe", "-m", "C:/x/ChatModel/model.gguf", "--port", "1"]) == \
        "ChatModel/model.gguf"
    assert performance.model_label(["serve", "--model=C:/models/chat-8b-q4.gguf"]) == "chat-8b-q4.gguf"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"models": [{"id": "speech", "path": r"C:\models\speech-q8_0.gguf"}]}),
                      encoding="utf-8")
    assert performance.model_label(["audio_server.exe", "--config", str(config)]) == "speech-q8_0.gguf"
    assert performance.model_label(["python.exe", "tools/voice/voice_server.py", "--port", "5"]) == "voice_server.py"
    assert performance.model_label(["Unity.exe", "-projectpath", "C:/p"]) == ""
    assert performance.model_label(["x.exe", "--config", str(tmp_path / "missing.json")]) == ""


def test_gpu_users_keeps_small_shared_allocations_on_the_correct_adapter():
    table = {10: proc("audio_server.exe", 1, 1), 11: proc("llama-server.exe", 1, 1), 12: proc("tiny.exe", 0.1, 0.1)}
    usage = {(10, (0, 1)): {"Dedicated Usage": 1077 * MIB, "Shared Usage": 2997 * MIB},
             (11, (0, 1)): {"Dedicated Usage": 1580 * MIB, "Shared Usage": 380 * MIB},
             (11, (0, 2)): {"Dedicated Usage": 0, "Shared Usage": 900 * MIB},
             (12, (0, 1)): {"Dedicated Usage": 20 * MIB, "Shared Usage": 30 * MIB}}
    usage[(13, (0, 1))] = {"Dedicated Usage": 0, "Shared Usage": 1}
    usage[(14, (0, 1))] = {"Dedicated Usage": 0, "Shared Usage": 0}
    users = performance.gpu_users(usage, table, label=lambda pid, created: {10: "speech", 11: "model.gguf"}.get(pid, ""))
    assert [user["pid"] for user in users[(0, 1)]] == [10, 11, 12, 13]
    assert [user["pid"] for user in users[(0, 2)]] == [11]
    assert users[(0, 1)][-1]["shared"] == 1


@pytest.mark.parametrize("adapter", [RX, IGPU, dict(RX, dedicated_max=512 * MIB),
                                         dict(IGPU, dedicated_max=0)])
def test_gpu_memory_reporting_does_not_guess_architecture_or_residency(adapter):
    user = {"pid": 10, "name": "model.exe", "label": "model.gguf", "dedicated": 1077 * MIB,
            "shared": 380 * MIB}
    words = performance.describe_gpu(dict(adapter, users=[user]))
    assert "1,077.0 MiB dedicated" in words["users"][0]
    assert "380.0 MiB shared" in words["users"][0]
    assert "unverified" in words["memory_note"]
    assert "do not add" in words["memory_note"]
    assert "No spill" not in str(words)


def test_gpu_summary_does_not_derive_adapter_totals_from_the_visible_processes():
    user = {"name": "model.exe", "label": "", "dedicated": 4 * GIB, "shared": 200 * MIB}
    words = performance.describe_gpu(dict(RX, users=[user] * 8,
                                          usage={"Dedicated Usage": 7 * GIB, "Shared Usage": 1600 * MIB}))
    assert words["users"][-1] == "+2 more processes"
    assert "unverified" in words["memory_note"]
    assert "No spill" not in str(performance.describe_gpu(dict(RX, users=[])))


@pytest.mark.parametrize("process_only", [False, True])
def test_gpu_cards_recover_when_windows_reassigns_ids(monkeypatch, process_only):
    old = dict(RX, hardware=(1, 2, 3), luid=(0, 1))
    new = dict(old, luid=(0, 9))
    scans = iter([[old], [old], [new]])  # DXGI lags the counters by one sample
    monkeypatch.setattr(performance, "enumerate_adapters", lambda: next(scans))
    performance.adapters.cache_clear()
    try:
        counts = {"Dedicated Usage": GIB}
        assert performance.matched_adapters({old["luid"]: counts})[0]["usage"] == counts
        usage = {} if process_only else {new["luid"]: counts}
        users = {new["luid"]: [42]} if process_only else {}
        performance.matched_adapters(usage, users)
        for _ in range(2):  # steady state reuses the recovered device
            assert performance.matched_adapters(usage, users) == [dict(new, usage=usage.get(new["luid"]))]
    finally:
        performance.adapters.cache_clear()


def test_identical_physical_gpus_remain_separate_even_when_idle(monkeypatch):
    first = dict(RX, hardware=(1, 2, 3))
    second = dict(first, luid=(0, 9))
    monkeypatch.setattr(performance, "adapters", lambda ids: [first, second])
    # A real idle GPU still reports counters (zeros); only phantom LUIDs report none (see the next test).
    usage = {(0, 1): {"Dedicated Usage": GIB, "Shared Usage": 0}, (0, 9): {"Dedicated Usage": 0, "Shared Usage": 0}}
    matched = performance.matched_adapters(usage)
    assert len(matched) == 2
    assert matched[0]["usage"] == usage[(0, 1)]
    assert matched[1]["usage"] == usage[(0, 9)]


def test_copies_of_one_gpu_without_counters_are_folded(monkeypatch):
    # DXGI can list an integrated GPU under several LUIDs; only one has memory counters.
    igpu = dict(IGPU, hardware=(4098, 5567, 1), luid=(0, 1))
    copies = [dict(igpu, luid=(0, 2)), dict(igpu, luid=(0, 3))]
    monkeypatch.setattr(performance, "adapters", lambda ids: [*copies, igpu])
    matched = performance.matched_adapters({(0, 1): {"Dedicated Usage": GIB, "Shared Usage": 0}})
    assert [adapter["luid"] for adapter in matched] == [(0, 1)]
    monkeypatch.setattr(performance, "adapters", lambda ids: copies)
    assert len(performance.matched_adapters({})) == 1  # none counted: still one card, not two


def test_room_sentence_says_what_can_start():
    sample = sample_like_2026_11_16()
    sample["room"] = {"players": 2, "editor": False, "editors_running": 1, "ram_spare": 3.0, "commit_spare": 5.6,
                      "limited_by": "commit"}
    text = performance.describe(sample)
    assert text["room_short"] == "Room for 2 more players, not another editor" and text["room_level"] == "ok"
    sample["room"].update(players=0)
    text = performance.describe(sample)
    assert text["room_short"] == "No room for another player or editor" and text["room_level"] == "warn"


def test_missing_process_counter_is_reported_as_unavailable():
    usage = {(10, (0, 1)): {"Dedicated Usage": MIB}}
    users = performance.gpu_users(usage, {})[(0, 1)]
    words = performance.describe_gpu(dict(RX, users=users))
    assert "unavailable shared" in words["users"][0]
    assert "0.0 MiB shared" not in words["users"][0]


def test_live_graph_window_expires_by_elapsed_time():
    from collections import deque
    from concurrent.futures import Future
    from types import SimpleNamespace
    from dashboard import Dashboard

    dashboard = Dashboard.__new__(Dashboard)
    dashboard.page = "overview"
    dashboard.chip_cpu = SimpleNamespace(set=lambda *args: None)
    dashboard.graph_error = SimpleNamespace(pack_forget=lambda: None)
    dashboard.graph_history = deque([(0, {}), (1, {}), (2, {}), (57, {})])
    dashboard.graph_future = Future()
    dashboard.graph_future.set_result((62, {"cpu": 42}, ""))
    dashboard.finish_graphs()
    assert [stamp for stamp, _ in dashboard.graph_history] == [2, 57, 62]
    assert dashboard.graph_future is None


def test_graph_sampler_restarts_after_pause_and_isolates_gpu_errors(monkeypatch):
    from types import SimpleNamespace
    import dashboard
    import psutil

    sampler = dashboard.ActivitySampler()
    clock = iter([1, 2, 20, 21])
    monkeypatch.setattr(dashboard, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(psutil, "cpu_percent", lambda interval, percpu=False: [30, 40] if percpu else 35)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(total=100, available=27))
    monkeypatch.setattr(sampler.gpu, "sample", lambda: {(0, 4): 55})
    assert sampler.read() == (1, {"memory": 73}, "")
    live = {"memory": 73, "cpu": 35, ("cpu", "Logical processor 0"): 30, ("cpu", "Logical processor 1"): 40}
    assert sampler.read() == (2, {**live, (0, 4): 55}, "")
    assert sampler.read() == (20, {"memory": 73}, "")

    def unavailable():
        raise RuntimeError("counter offline")

    monkeypatch.setattr(sampler.gpu, "sample", unavailable)
    assert sampler.read() == (21, live, "GPU activity unavailable: counter offline")
    sampler.gpu.close()


def test_dashboard_renders_all_adapters_and_restores_cards_without_changing_focus():
    import tkinter as tk
    from tkinter import ttk
    from types import SimpleNamespace
    from dashboard import Dashboard
    import dashboard_ui as ui

    root = tk_root()
    try:
        dashboard = Dashboard.__new__(Dashboard)
        dashboard.fonts = ui.apply(root)
        dashboard.performance_sort, dashboard.performance_reverse = "commit", True
        dashboard.rail = SimpleNamespace(badge=lambda *args: None)
        dashboard.chip_memory = ui.Pill(root, "")
        dashboard.chip_cpu = ui.Pill(root, "")
        dashboard.chip_editor = ui.Pill(root, "")
        dashboard.chip_chats = ui.Pill(root, "")
        dashboard.build_overview(ttk.Frame(root))
        dashboard.build_machine(ttk.Frame(root))
        sample = sample_like_2026_11_16()
        sample.update(targets=[], logical_cpus=8, gpus=[
            dict(RX, users=[], usage={"Dedicated Usage": 7 * GIB, "Shared Usage": GIB}),
            dict(IGPU, users=[], usage={"Dedicated Usage": 0, "Shared Usage": 400 * MIB}),
            dict(RX, name="Another card", luid=(0, 3), users=[], usage=None, integrated=None),
        ])
        dashboard.render_performance(sample)
        assert len(dashboard.gpu_users) == 3
        # Overview shows the discrete GPU's video memory only; Machine has a card per GPU and the caveat once.
        assert dashboard.overview_meters["gpu"].text.startswith("Example Discrete X1 video memory  7.0 of")
        assert dashboard.machine_cards["gpu0"][0].title.cget("text") == "Example Discrete X1"
        assert "(integrated)" in dashboard.machine_cards["gpu1"][0].title.cget("text")
        assert "(type unknown)" in dashboard.machine_cards["gpu2"][0].title.cget("text")
        assert dashboard.machine_cards["gpu2"][0].outer.grid_info()["row"] == 1
        assert "unverified" in dashboard.gpu_note.cget("text")
        assert "Room for" in dashboard.room_line.cget("text") or "No room" in dashboard.room_line.cget("text")
        dashboard.graph_history.extend([(1, {"cpu": 30, "memory": 50, (0, 1): 77, (0, 2): 0}),
                                        (2, {"cpu": 40, "memory": 51, (0, 2): 5})])
        dashboard.draw_graphs()
        assert dashboard.graphs["gpu0"].points == [(1, 77), (2, None)]
        assert dashboard.graphs["gpu0"].value.cget("text") == "—"
        assert dashboard.graphs["gpu1"].points == [(1, 0), (2, 5)]
        assert dashboard.graphs["cpu"].value.cget("text") == "40%"
        assert dashboard.graphs["memory"].value.cget("text") == "51%"
        sample["gpus"].reverse()
        dashboard.render_performance(sample)
        assert dashboard.graphs["gpu0"].points == [(1, None), (2, None)]
        assert dashboard.graphs["gpu2"].points == [(1, 77), (2, None)]
        sample["gpus"].reverse()
        rows, detail = dashboard.gpu_users["gpu0"]
        users = sample["gpus"][0]["users"]
        users.append({"pid": 91, "name": "Speech.exe", "label": "voice.gguf", "dedicated": 512 * MIB, "shared": None})
        dashboard.render_performance(sample)
        assert [cell.cget("text") for cell in rows[0]] == ["Speech", "512.0", "—"]
        assert "voice.gguf" in detail.cget("text")
        assert [cell.cget("text") for cell in dashboard.cpu_rows[0]] == ["Unity", "21%"]
        dashboard.graph_history.append((3, {"cpu": 32, "memory": 49, (0, 1): 31, ((0, 1), "3D"): 24}))
        dashboard.open_resource("cpu")
        assert dashboard.resource_detail.graph.points[-1] == (3, 32)
        dashboard.switch_resource("memory")
        assert dashboard.resource_detail.graph.points[-1] == (3, 49)
        dashboard.switch_resource((0, 1))
        expanded = dashboard.resource_detail
        assert expanded.table.item("91", "text") == "Speech.exe"
        expanded.selector.set("3D")
        expanded.draw()
        assert expanded.graph.points[-1] == (3, 24)
        sample["gpus"].reverse()
        dashboard.render_performance(sample)
        assert expanded.graph.points[-1] == (3, 24)
        expanded.back.invoke()
        assert dashboard.resource_detail is None
        assert dashboard.graphs["gpu2"].points[-1] == (3, 31)
        sample["gpus"].reverse()
        users.clear()
        dashboard.render_performance(sample)
        assert not rows[0][0].grid_info()
        assert detail.cget("text") == "No process memory counters available"
        dashboard.open_resource("gpu0")
        sample["gpus"], original = [], sample["gpus"]
        dashboard.render_performance(sample)
        assert dashboard.resource_detail is None
        assert not dashboard.machine_cards["gpu0"][0].outer.grid_info()
        sample["gpus"] = original
        dashboard.render_performance(sample)
        assert dashboard.machine_cards["gpu0"][0].outer.grid_info()["column"] == 2
        assert root.state() == "withdrawn"
    finally:
        root.destroy()


# ---------------------------------------------------------------- GPU type, names and counters

def test_gpu_type_comes_from_windows_not_memory_size():
    import gpu_adapters

    big_igpu = {"name": "iGPU", "hardware": (1, 1, 1), "luid": (0, 1), "dedicated_max": 4 * GIB}
    copy = dict(big_igpu, luid=(0, 2))
    small_card = {"name": "card", "hardware": (2, 2, 2), "luid": (0, 3), "dedicated_max": 512 * MIB}
    unknown = {"name": "other", "hardware": (3, 3, 3), "luid": (0, 4), "dedicated_max": 16 * GIB}
    marked = gpu_adapters.with_integrated([big_igpu, copy, small_card, unknown], {(0, 1): True, (0, 3): False})
    assert [adapter["integrated"] for adapter in marked] == [True, True, False, None]  # the copy borrows its sibling's
    assert performance.describe_gpu(dict(marked[0], users=[]))["integrated"] is True
    assert performance.describe_gpu(dict(marked[3], users=[]))["integrated"] is None


@pytest.mark.parametrize("name, short", [
    ("AMD Radeon(TM) RX 7900 XT", "Radeon RX 7900 XT"),
    ("NVIDIA GeForce RTX 4070", "GeForce RTX 4070"),
    ("Intel(R) Arc(TM) A770 Graphics", "Arc A770 Graphics"),
    ("Microsoft Basic Render Driver", "Basic Render Driver"),
    ("NVIDIA", "NVIDIA"),
])
def test_gpu_names_drop_trademarks_and_vendor(name, short):
    import dashboard

    assert dashboard.short_gpu_name(name) == short


def test_empty_adapter_arrays_reopen_query_without_losing_process_usage(monkeypatch):
    from types import SimpleNamespace
    process = {"pid_42_luid_0x0_0x9_phys_0": GIB}
    counters = [(category, field, process if category == "GPU Process Memory" else {})
                for category in ("GPU Adapter Memory", "GPU Process Memory") for field in performance.GPU_FIELDS]
    closed = []
    pdh = SimpleNamespace(CollectQueryData=lambda q: None, PDH_FMT_LARGE=1,
                          GetFormattedCounterArray=lambda counter, fmt: counter, CloseQuery=closed.append)
    monkeypatch.setitem(sys.modules, "win32pdh", pdh)
    monkeypatch.setattr(performance, "_gpu_query", {"query": 7, "counters": counters})
    totals, processes, _ = performance.gpu_memory()
    assert totals == {} and processes[42]["Dedicated Usage"] == GIB
    assert closed == [7] and performance._gpu_query["query"] is None


def test_gpu_counter_arrays_are_split_per_adapter_and_process():
    luid = "luid_0x00000000_0x0001AE6F_phys_0"
    values = {
        ("GPU Adapter Memory", "Dedicated Usage"): {luid: 5 * GIB, "no luid here": 1},
        ("GPU Adapter Memory", "Shared Usage"): {luid: GIB},
        ("GPU Process Memory", "Dedicated Usage"): {f"pid_10_{luid}": 2 * GIB, "_Total": 9},
        ("GPU Process Memory", "Shared Usage"): {f"pid_10_{luid}": MIB, f"pid_11_{luid}": 3 * MIB},
    }
    adapters, by_pid, by_pid_adapter = performance.gpu_usage_from_instances(values)
    assert adapters == {(0, 0x1AE6F): {"Dedicated Usage": 5 * GIB, "Shared Usage": GIB}}
    assert by_pid[10] == {"Dedicated Usage": 2 * GIB, "Shared Usage": MIB}
    assert by_pid_adapter[11, (0, 0x1AE6F)] == {"Shared Usage": 3 * MIB}  # missing field stays missing


# ---------------------------------------------------------------- CPU and sampling failures

def test_samples_closer_than_half_a_second_reuse_the_last_cpu_figures(monkeypatch):
    clock = iter([100.0, 105.0, 105.2, 110.0])
    monkeypatch.setattr(performance.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(performance, "_previous", {"at": None, "cpu": {}, "result": {}, "machine": None})
    monkeypatch.setattr(performance, "LOGICAL_CPUS", 1)
    table = lambda cpu: {10: dict(proc("busy.exe", 0.1, 0.1), cpu=cpu)}
    assert performance._cpu_percents(table(0.0)) == ({}, True)  # first sample: measuring
    result, fresh = performance._cpu_percents(table(2.5))
    assert fresh and result[10] == pytest.approx(50.0)
    assert performance._cpu_percents(table(2.6)) == (result, False)  # 0.2 s later: the last figures
    result, fresh = performance._cpu_percents(table(5.0))  # measured from the 105.0 baseline, not 105.2
    assert fresh and result[10] == pytest.approx(50.0)


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows process table")
def test_a_failing_gpu_section_leaves_memory_and_processes_live(monkeypatch):
    def broken():
        raise RuntimeError("GPU counters broke")

    monkeypatch.setattr(performance, "gpu_memory", broken)
    monkeypatch.setattr(performance, "system_counters", lambda: {})
    result = performance.sample([])
    assert result["errors"] == {"GPU memory": "GPU counters broke"}
    assert result["total_ram"] > 0 and result["system"] and result["page_file"].get("drive")
    assert performance.describe(result)["commit"].startswith("Reserved memory  ")


def test_restricted_session_does_not_claim_zero_editors(monkeypatch):
    monkeypatch.setenv("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "sandbox")
    monkeypatch.setattr(procs, "processes", lambda: {})
    words = performance.describe(performance.sample([]))
    assert "0 Unity editors" not in words["capacity"]
    assert "Open Dashboard.cmd" in words["capacity"]
    assert words["room_level"] == "warn"


def test_process_table_falls_back_to_psutil(monkeypatch):
    def broken():
        raise OSError("NtQuerySystemInformation failed: 0xc0000001")

    monkeypatch.setattr(procs, "native_processes", broken)
    monkeypatch.setattr(procs, "psutil_processes", lambda: {1: proc("x.exe", 1, 1)})
    assert procs.processes() == {1: proc("x.exe", 1, 1)}
    assert "0xc0000001" in procs.fallback_reason
    monkeypatch.setattr(procs, "NATIVE", False)
    procs.processes()
    assert procs.fallback_reason == "Python is not 64-bit"


def test_psutil_process_table_has_the_native_fields(monkeypatch):
    from types import SimpleNamespace

    memory = SimpleNamespace(rss=5, vms=7, wset=5, private=7)
    fake = [SimpleNamespace(pid=4, info={"name": "a.exe", "ppid": 1, "create_time": 9.0, "memory_info": memory,
                                         "cpu_times": SimpleNamespace(user=1.0, system=0.5)}),
            SimpleNamespace(pid=8, info={"name": "locked.exe", "ppid": None, "create_time": None,
                                         "memory_info": None, "cpu_times": None})]
    monkeypatch.setattr(procs.psutil, "process_iter", lambda attrs: iter(fake))
    table = procs.psutil_processes()
    assert table[4] == {"name": "a.exe", "ppid": 1, "ws": 5, "commit": 7, "cpu": 1.5, "created": 9.0}
    assert table[8] == {"name": "locked.exe", "ppid": 0, "ws": 0, "commit": 0, "cpu": 0.0, "created": 0.0}


def test_window_identity_allows_start_time_rounding(monkeypatch):
    import windows
    from types import SimpleNamespace

    monkeypatch.setattr(windows.psutil, "Process", lambda pid: SimpleNamespace(create_time=lambda: 1000.4))
    assert windows.same_process(5, 1000.0) and not windows.same_process(5, 1002.0)


# ---------------------------------------------------------------- the dashboard's machine errors and Activity

def test_sample_errors_show_on_overview_and_machine_then_clear():
    import tkinter as tk
    from tkinter import ttk
    from types import SimpleNamespace
    from dashboard import Dashboard
    import dashboard_ui as ui

    root = tk_root()
    try:
        dashboard = Dashboard.__new__(Dashboard)
        dashboard.fonts = ui.apply(root)
        dashboard.performance_sort, dashboard.performance_reverse = "commit", True
        dashboard.rail = SimpleNamespace(badge=lambda *args: None)
        for name in ("chip_memory", "chip_cpu", "chip_editor", "chip_chats"):
            setattr(dashboard, name, ui.Pill(root, ""))
        dashboard.build_overview(ttk.Frame(root))
        dashboard.build_machine(ttk.Frame(root))
        sample = sample_like_2026_11_16()
        sample.update(targets=[], logical_cpus=8, gpus=[], errors={"GPU memory": "counters broke"})
        dashboard.render_performance(sample)
        assert "GPU memory unavailable: counters broke" in dashboard.sample_error.cget("text")
        assert dashboard.sample_error.winfo_manager() == "pack" and dashboard.machine_errors.winfo_manager() == "pack"
        sample["errors"] = {}
        dashboard.render_performance(sample)
        assert not dashboard.sample_error.winfo_manager() and not dashboard.machine_errors.winfo_manager()
    finally:
        root.destroy()


def test_activity_log_is_parsed_only_when_it_changes_and_drawn_only_when_shown(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    import dashboard as dashboard_module
    from dashboard import Dashboard
    import dashboard_ui as ui

    log, guard = tmp_path / "activity.jsonl", tmp_path / "guard.jsonl"
    log.write_text(json.dumps({"time": time.time(), "tool": "run_tests", "ok": False, "seconds": 2,
                               "error": "boom"}) + "\n", encoding="utf-8")
    root = tk_root()
    try:
        dashboard = Dashboard.__new__(Dashboard)
        dashboard.root, dashboard.fonts = root, ui.apply(root)
        dashboard.activity_filter = tk.StringVar(value="All calls")
        dashboard.activity_signature, dashboard.activity_shown, dashboard.recent_shown = None, None, None
        dashboard.activity_events, dashboard.activity_calls, dashboard.activity_problems = [], [], []
        badges = []
        dashboard.rail = type("Rail", (), {"badge": lambda self, *args: badges.append(args)})()
        dashboard.build_activity(ttk.Frame(root))
        dashboard.build_overview(ttk.Frame(root))
        monkeypatch.setattr(Dashboard, "activity_files", staticmethod(lambda: (log, guard)))
        reads = []
        original = dashboard_module.tail_jsonl
        monkeypatch.setattr(dashboard_module, "tail_jsonl", lambda *args: reads.append(args) or original(*args))
        dashboard.page = "overview"
        dashboard.fill_activity()
        dashboard.fill_activity()
        assert len(reads) == 2  # both files once, then nothing: unchanged size and mtime
        assert badges[-1] == ("activity", "1", "error")
        assert dashboard.activity_tree.get_children() == ()  # not drawn while another page shows
        assert len(dashboard.recent_tree.get_children()) == 1  # Overview's own short list is
        dashboard.page = "activity"
        dashboard.fill_activity()
        assert len(dashboard.activity_tree.get_children()) == 1 and len(reads) == 2
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"time": time.time(), "tool": "broker_status", "ok": True, "seconds": 0.1}) + "\n")
        dashboard.fill_activity()
        assert len(dashboard.activity_tree.get_children()) == 2 and len(reads) == 4
    finally:
        root.destroy()
