"""The Machine page's numbers and wording (performance.py) and the refresh failure line (dashboard.py), from made-up
samples; one smoke test reads the real process table and page file. Run: python -m pytest tools/WorktreeBroker"""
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
                ("Landgrab.exe", {"commit": int(2.9 * GIB), "ws": int(0.5 * GIB), "count": 1})],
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
RX = {"name": "AMD Radeon(TM) RX 7700S", "dedicated_max": 8 * GIB, "shared_max": 16 * GIB, "luid": (0, 1)}
IGPU = {"name": "AMD Radeon(TM) 780M", "dedicated_max": 418 * MIB, "shared_max": 16 * GIB, "luid": (0, 2)}


def test_model_label_reads_model_flags_config_files_and_scripts(tmp_path):
    assert performance.model_label(["llama-server.exe", "-m", "C:/x/RoyalCourt/model.gguf", "--port", "1"]) == \
        "RoyalCourt/model.gguf"
    assert performance.model_label(["serve", "--model=D:/m/qwen3-8b-q4.gguf"]) == "qwen3-8b-q4.gguf"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"models": [{"id": "voxcpm2", "path": r"D:\models\voxcpm2-q8_0.gguf"}]}),
                      encoding="utf-8")
    assert performance.model_label(["audiocpp_server.exe", "--config", str(config)]) == "voxcpm2-q8_0.gguf"
    assert performance.model_label(["python.exe", "tools/CastVoices/cast_server.py", "--port", "5"]) == "cast_server.py"
    assert performance.model_label(["Unity.exe", "-projectpath", "C:/p"]) == ""
    assert performance.model_label(["x.exe", "--config", str(tmp_path / "missing.json")]) == ""


def test_gpu_users_keeps_small_shared_allocations_on_the_correct_adapter():
    table = {10: proc("audiocpp_server.exe", 1, 1), 11: proc("llama-server.exe", 1, 1), 12: proc("tiny.exe", 0.1, 0.1)}
    usage = {(10, (0, 1)): {"Dedicated Usage": 1077 * MIB, "Shared Usage": 2997 * MIB},
             (11, (0, 1)): {"Dedicated Usage": 1580 * MIB, "Shared Usage": 380 * MIB},
             (11, (0, 2)): {"Dedicated Usage": 0, "Shared Usage": 900 * MIB},
             (12, (0, 1)): {"Dedicated Usage": 20 * MIB, "Shared Usage": 30 * MIB}}
    usage[(13, (0, 1))] = {"Dedicated Usage": 0, "Shared Usage": 1}
    usage[(14, (0, 1))] = {"Dedicated Usage": 0, "Shared Usage": 0}
    users = performance.gpu_users(usage, table, label=lambda pid, created: {10: "voxcpm2", 11: "model.gguf"}.get(pid, ""))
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


def test_identical_physical_gpus_remain_separate_even_when_idle(monkeypatch):
    first = dict(RX, hardware=(1, 2, 3))
    second = dict(first, luid=(0, 9))
    monkeypatch.setattr(performance, "adapters", lambda: [first, second])
    # A real idle GPU still reports counters (zeros); only phantom LUIDs report none (see the next test).
    usage = {(0, 1): {"Dedicated Usage": GIB, "Shared Usage": 0}, (0, 9): {"Dedicated Usage": 0, "Shared Usage": 0}}
    matched = performance.matched_adapters(usage)
    assert len(matched) == 2
    assert matched[0]["usage"] == usage[(0, 1)]
    assert matched[1]["usage"] == usage[(0, 9)]


def test_copies_of_one_gpu_without_counters_are_folded(monkeypatch):
    # DXGI lists the 780M iGPU under four LUIDs; only one has memory counters.
    igpu = dict(RX, name="AMD Radeon(TM) 780M", hardware=(4098, 5567, 1), luid=(0, 1))
    copies = [dict(igpu, luid=(0, 2)), dict(igpu, luid=(0, 3))]
    monkeypatch.setattr(performance, "adapters", lambda: [*copies, igpu])
    matched = performance.matched_adapters({(0, 1): {"Dedicated Usage": GIB, "Shared Usage": 0}})
    assert [adapter["luid"] for adapter in matched] == [(0, 1)]
    monkeypatch.setattr(performance, "adapters", lambda: copies)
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


def test_dashboard_renders_all_adapters_and_restores_cards_without_changing_focus():
    import tkinter as tk
    from tkinter import ttk
    from types import SimpleNamespace
    from dashboard import Dashboard
    import dashboard_ui as ui

    root = tk.Tk()
    root.withdraw()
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
            dict(RX, name="Another card", luid=(0, 3), users=[], usage=None),
        ])
        dashboard.render_performance(sample)
        assert len(dashboard.gpu_users) == 3
        # Overview shows the discrete GPU's video memory only; Machine has a card per GPU and the caveat once.
        assert "video memory  7.0 of" in dashboard.overview_meters["gpu"][1].cget("text")
        assert "(integrated)" in dashboard.machine_cards["gpu1"][0].title.cget("text")
        assert dashboard.machine_cards["gpu2"][0].outer.grid_info()["row"] == 1
        assert "unverified" in dashboard.gpu_note.cget("text")
        assert "Room for" in dashboard.room_line.cget("text") or "No room" in dashboard.room_line.cget("text")
        sample["gpus"], original = [], sample["gpus"]
        dashboard.render_performance(sample)
        assert not dashboard.machine_cards["gpu0"][0].outer.grid_info()
        sample["gpus"] = original
        dashboard.render_performance(sample)
        assert dashboard.machine_cards["gpu0"][0].outer.grid_info()["column"] == 2
        assert root.state() == "withdrawn"
    finally:
        root.destroy()
