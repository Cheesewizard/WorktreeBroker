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


@pytest.fixture
def swap(game, monkeypatch, tmp_path):
    """prepare() with one recompiled assembly, "new", instead of Unity's compiler."""
    root, write, record = game
    write("Builds/Players/20260101-000000-abcdef/Game_Data/resources.assets", "art")
    made = tmp_path / "made"
    made.mkdir()
    (made / "Game.Core.dll").write_text("new")
    monkeypatch.setattr(code_swap, "_compile", lambda *_: {"Game.Core": made})
    monkeypatch.setattr(code_swap, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    return Path(record["output"])


def _check_swap(exe, base):
    assert (exe.parent / "Game_Data/Managed/Game.Core.dll").read_text() == "new"
    assert (base.parent / "Game_Data/Managed/Game.Core.dll").read_text() == "old"
    for name in ("Game.exe", "Game_Data/resources.assets"):
        assert os.path.samefile(exe.parent / name, base.parent / name)
    assert [path.name for path in code_swap.folder().iterdir()] == [exe.parent.name]


def test_a_swap_is_a_copy_and_leaves_the_build_alone(swap):
    _check_swap(Path(code_swap.prepare()["executable"]), swap)


def test_a_file_held_open_in_the_new_folder_does_not_stop_a_swap(swap, monkeypatch):
    """A virus scanner or indexer opens the files as they appear, and Windows renames no folder with an open file in it."""
    link, held = code_swap._link, [(swap.parent / "Game_Data/resources.assets").open("rb")]  # as a player of the build does

    def link_and_hold(base, target, *args):
        link(base, target, *args)
        held.append((target / "Game_Data/resources.assets").open("rb"))

    monkeypatch.setattr(code_swap, "_link", link_and_hold)
    try:
        _check_swap(Path(code_swap.prepare()["executable"]), swap)
        assert len(held) == 2
    finally:
        for file in held:
            file.close()


def test_a_half_made_swap_is_made_again(swap, monkeypatch):
    copy = code_swap.shutil.copyfile
    monkeypatch.setattr(code_swap.shutil, "copyfile", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        code_swap.prepare()
    monkeypatch.setattr(code_swap.shutil, "copyfile", copy)
    left, = code_swap.folder().iterdir()
    assert not (left / "Game.exe").exists()  # never taken for a finished one
    (left / "Game_Data/Managed/Game.Core.dll").write_text("ne")
    with (left / "Game_Data/resources.assets").open("rb"):  # can't be cleared away
        exe = Path(code_swap.prepare()["executable"])
    assert exe.parent == left
    _check_swap(exe, swap)


def test_leftovers_of_failed_swaps_go_and_do_not_count_as_kept(swap):
    folder = code_swap.folder()
    for name, file in ((".making-20260101-000000-abcdef-1", "Game.exe"), ("20260101-000000-abcdef-2", "UnityPlayer.dll"),
                       ("20260101-000000-abcdef-3", "Game.exe")):
        (folder / name / "Game_Data").mkdir(parents=True)
        (folder / name / file).write_text("x")
    os.utime(folder / "20260101-000000-abcdef-3", (NOW - 100, NOW - 100))
    exe = Path(code_swap.prepare()["executable"])
    assert {path.name for path in folder.iterdir()} == {exe.parent.name, "20260101-000000-abcdef-3"}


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


def _add_build(write, record, output, finished, name="20260102-000000-abcdef"):
    exe = write(output)
    write(f"{Path(output).parent.as_posix()}/{exe.stem}_Data/Managed/Game.Core.dll", "old")
    write(f"Library/WorktreeBroker/builds/{name}.result.json",
          json.dumps({**record, "id": name, "output": str(exe), "finished": finished, "seconds": 100}))
    return exe


def test_a_preview_older_than_the_art_may_be_refreshed_after_a_newer_game_build(game, monkeypatch):
    root, write, record = game
    monkeypatch.setitem(broker_state.PROJECT, "preview", {"executable": "GamePreview.exe"})
    monkeypatch.setattr(broker.presence, "current", lambda: None)
    monkeypatch.setattr(builds, "preview", lambda requester, refresh: {"state": "queued", "refresh": refresh})
    _add_build(write, record, "Builds/Previews/20260102-000000-abcdef/GamePreview.exe", END)
    write("Assets/Game/Art/rock.png", "new", NOW - 600)
    _add_build(write, record, "Builds/Players/20260103-000000-abcdef/Game.exe", NOW - 300, "20260103-000000-abcdef")

    def refresh():
        return asyncio.run(broker.call_player_tool("preview_start", {"refresh": True}, root))

    assert code_swap.gate(True, None) is not None  # the newest game build has the art
    assert refresh() == {"state": "queued", "refresh": True}
    _add_build(write, record, "Builds/Previews/20260104-000000-abcdef/GamePreview.exe", NOW - 100, "20260104-000000-abcdef")
    answer = refresh()
    assert answer["state"] == "not queued" and answer["use_instead"] == "preview_start without `refresh`"


def test_a_newer_preview_neither_replaces_nor_blocks_a_game_build(game):
    root, write, record = game
    write("Assets/Game/Art/rock.png", "new", NOW - 600)
    _add_build(write, record, "Builds/Previews/20260102-000000-abcdef/GamePreview.exe", NOW - 100)
    assert code_swap._newest_base()[1] == Path(record["output"])
    assert code_swap.gate(True, None) is None


def test_with_only_a_preview_a_game_build_is_queued_and_player_start_says_so(game):
    root, write, record = game
    write("Library/WorktreeBroker/builds/20260101-000000-abcdef.result.json", json.dumps({**record, "ok": False}))
    _add_build(write, record, "Builds/Previews/20260102-000000-abcdef/GamePreview.exe", END)
    assert code_swap.gate(True, None) is None
    with pytest.raises(code_swap.CannotSwap, match="build_player"):
        code_swap.prepare()


def test_a_changed_layout_is_noticed(tmp_path):
    log = tmp_path / "player.log"
    log.write_text("fine\nA scripted object (probably X?) has a different serialization layout when loading. (Read 1 bytes but expected 2)\n")
    assert "real build" in code_swap.layout_warning(log)
    log.write_text("fine\n")
    assert code_swap.layout_warning(log) is None
