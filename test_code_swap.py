"""code_swap.py: what counts as code, the order of sources, hard-linked copies and when a build is turned down. No Unity."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import broker
import broker_state
import builds
import code_swap

NOW = int(time.time())
START, END = NOW - 1000, NOW - 800


@pytest.fixture
def game(tmp_path, monkeypatch):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_EMAIL="t@example.com",
               GIT_COMMITTER_DATE=f"{NOW - 9000} +0000")

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, check=True, env=env)

    def write(name, text="x", at=NOW - 9000):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (at, at))
        return path

    monkeypatch.setattr(broker_state, "REPOSITORY", tmp_path)
    monkeypatch.setitem(broker_state.PROJECT, "code_swap", {"roots": ["Assets/Game"]})
    git("init", "-q", "-b", "main")
    git("config", "core.autocrlf", "false")
    write("Assets/Game/Core/Core.asmdef", json.dumps({"name": "Game.Core"}))
    write("Assets/Game/Core/Zeta.cs")
    write("Assets/Game/Core/Alpha.cs")
    write("Assets/Game/Editor/Editor.asmdef", json.dumps({"name": "Game.Editor"}))
    write("Assets/Game/Editor/Tool.cs")
    write("Assets/Game/Art/rock.png")
    dag = "Library/Bee/artifacts/1PDevDbg.dag"
    write(f"{dag}/Game.Core.rsp", '-target:library\n-out:"x.dll"\n"Assets/Game/Core/Zeta.cs"\n"Assets/Game/Core/Alpha.cs"\n')
    write(".gitignore", "Library/\nBuilds/\n")
    git("add", "-A")
    git("commit", "-q", "-m", "first")
    exe = write("Builds/Players/20260101-000000-abcdef/Game.exe")
    write("Builds/Players/20260101-000000-abcdef/Game_Data/Managed/Game.Core.dll", "old")
    record = {"id": "20260101-000000-abcdef", "ok": True, "development": True, "output": str(exe), "finished": END, "seconds": END - START}
    write("Library/WorktreeBroker/builds/20260101-000000-abcdef.result.json", json.dumps(record))
    monkeypatch.setattr(builds, "folder", lambda: tmp_path / "Library/WorktreeBroker/builds")
    monkeypatch.setattr(builds, "root", lambda: tmp_path / "Builds")
    return tmp_path, write, record


def test_code_and_assets_are_told_apart_and_editor_files_left_out(game):
    root, write, record = game
    write("Assets/Game/Core/Alpha.cs", "new", NOW)
    write("Assets/Game/Editor/Tool.cs", "new", NOW)
    assert code_swap.changes(record) == {"code": ["Assets/Game/Core/Alpha.cs"], "other": []}
    write("Assets/Game/Art/rock.png", "new", NOW)
    assert code_swap.changes(record)["other"] == ["Assets/Game/Art/rock.png"]


def test_sources_keep_unitys_order_and_new_files_come_last(game):
    root, write, _ = game
    write("Assets/Game/Core/Aardvark.cs", at=NOW)
    responses = code_swap._response_files()
    assemblies, _ = code_swap._assemblies(root, responses)
    order = code_swap._in_order(responses["Game.Core"], assemblies["Game.Core"][1], root)
    assert [path.name for path in order] == ["Zeta.cs", "Alpha.cs", "Aardvark.cs"]


def test_a_swap_is_a_copy_and_leaves_the_build_alone(game, monkeypatch, tmp_path):
    root, write, record = game
    made = tmp_path / "made"
    made.mkdir()
    (made / "Game.Core.dll").write_text("new")
    monkeypatch.setattr(code_swap, "_compile", lambda *_: {"Game.Core": made})
    monkeypatch.setattr(code_swap, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    exe = Path(code_swap.prepare()["executable"])
    assert (exe.parent / "Game_Data/Managed/Game.Core.dll").read_text() == "new"
    assert (Path(record["output"]).parent / "Game_Data/Managed/Game.Core.dll").read_text() == "old"
    assert os.path.samefile(exe, record["output"])


def test_only_code_only_development_builds_are_turned_down(game):
    root, write, _ = game
    write("Assets/Game/Core/Alpha.cs", "new", NOW)
    assert "player_start" in code_swap.gate(True, None)["use_instead"]
    assert code_swap.gate(False, None) is None
    assert code_swap.gate(True, "new serialized fields") is None
    write("Assets/Game/Art/rock.png", "new", NOW)
    assert code_swap.gate(True, None) is None


def test_build_player_answers_with_the_quicker_way(game, monkeypatch):
    root, write, _ = game
    write("Assets/Game/Core/Alpha.cs", "new", NOW)
    monkeypatch.setattr(builds, "request", lambda **_: pytest.fail("queued a build"))
    answer = asyncio.run(broker.call_build_tool("build_player", {"output": "Game.exe", "development": True}, root))
    assert answer["state"] == "not queued"


def test_a_changed_layout_is_noticed(tmp_path):
    log = tmp_path / "player.log"
    log.write_text("fine\nA scripted object (probably X?) has a different serialization layout when loading. (Read 1 bytes but expected 2)\n")
    assert "real build" in code_swap.layout_warning(log)
    log.write_text("fine\n")
    assert code_swap.layout_warning(log) is None
