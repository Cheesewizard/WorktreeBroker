"""What counts as use of the shared editor (activity.py), for the idle Play mode guard. No Unity."""
import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import activity
import broker

TAKES_THE_EDITOR = {*broker.UI_TOOLS, "editor_lease", "worktree_target", "worktree_editor_resource"}


@pytest.fixture
def marks(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "RUNS", tmp_path)
    monkeypatch.setattr(activity, "LOG", tmp_path / "activity.jsonl")
    monkeypatch.setattr(activity, "LAST_EDITOR", tmp_path / "Library" / "editor-last-activity")
    monkeypatch.setattr(broker.editor_holder, "HERE", tmp_path)
    monkeypatch.setattr(broker.lease, "blocking_lease", lambda: None)
    monkeypatch.setattr(broker.lease, "touch", lambda *_, **__: None)
    return tmp_path


def test_every_offered_tool_is_classified():
    groups = [getattr(broker, name) for name in dir(broker) if name.endswith("_tools") and callable(getattr(broker, name))
              and getattr(getattr(broker, name), "__module__", "") == "broker"]
    offered = {item.name for group in groups for item in group()} | {"verify", "verify_status"}
    assert len(groups) >= 7 and "player_command" in offered
    unknown = offered - activity.NON_EDITOR - TAKES_THE_EDITOR
    assert not unknown, f"add these to activity.NON_EDITOR, or here if they take the editor: {unknown}"
    assert not activity.NON_EDITOR & TAKES_THE_EDITOR


def test_only_taking_the_editor_counts_as_use(marks):
    @activity.logged("main", marks)
    async def call(name, arguments):
        if arguments.get("lock"):
            async with broker.editor_turn(marks / "main" / arguments["lock"], leased=arguments["leased"], tool=name):
                pass
        return {}

    asyncio.run(call("player_command", {}))
    asyncio.run(call("a_new_tool_nobody_listed", {}))
    asyncio.run(call("preview_patch", {"lock": "preview-patch.lock", "leased": False}))
    assert activity.last_editor_use() == (0.0, "")
    assert len(activity.LOG.read_text(encoding="utf-8").splitlines()) == 3  # the log still has every call
    asyncio.run(call("execute_code", {"lock": "editor.lock", "leased": True}))
    assert activity.last_editor_use()[1] == "main execute_code"


def test_a_call_refused_by_a_lease_is_no_use(marks, monkeypatch):
    monkeypatch.setattr(broker.lease, "blocking_lease", lambda: {"holder": "another chat"})
    monkeypatch.setattr(broker.lease, "seconds_left", lambda _: 600)
    monkeypatch.setattr(broker.lease, "describe", lambda _: "another chat")

    async def scenario():
        async with broker.editor_turn(marks / "main" / "editor.lock", tool="execute_code"):
            pass

    with pytest.raises(RuntimeError, match="leased by another chat"):
        asyncio.run(scenario())
    assert activity.last_editor_use() == (0.0, "")


def test_a_long_call_keeps_the_editor_in_use(marks, monkeypatch):
    monkeypatch.setattr(activity, "MARK_SECONDS", 0.05)

    async def scenario():
        async with broker.editor_turn(marks / "main" / "editor.lock", tool="run_tests"):
            started = activity.last_editor_use()[0]
            await asyncio.sleep(0.3)
            assert started < activity.last_editor_use()[0] <= time.time() + 0.001
        ended = activity.LAST_EDITOR.read_text(encoding="utf-8")
        await asyncio.sleep(0.2)
        assert activity.LAST_EDITOR.read_text(encoding="utf-8") == ended  # and no longer than that

    asyncio.run(scenario())
