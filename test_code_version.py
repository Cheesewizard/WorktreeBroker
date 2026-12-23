"""A broker notices that its code was updated (code_version.py), on throwaway files."""
import os
import sys
import types as python_types
from pathlib import Path

import pytest
from mcp import types

sys.path.insert(0, str(Path(__file__).parent))
import broker
import code_version


@pytest.fixture
def installed(tmp_path, monkeypatch):
    for name in ("loaded_part.py", "later_part.py", "dashboard.py", "project.json"):
        (tmp_path / name).write_text("1", encoding="utf-8")
    monkeypatch.setattr(code_version, "HERE", tmp_path)
    monkeypatch.setattr(code_version, "SETTINGS", tmp_path / "project.json")
    monkeypatch.setattr(code_version, "CHECK_SECONDS", 0)

    def load(name):
        module = python_types.ModuleType(name)
        module.__file__ = str(tmp_path / f"{name}.py")
        monkeypatch.setitem(sys.modules, name, module)

    load("loaded_part")
    code_version.remember()
    yield tmp_path, load
    code_version._at_start.clear()
    code_version._changed = []


def test_only_changed_contents_of_loaded_files_count(installed):
    folder, load = installed
    (folder / "dashboard.py").write_text("2", encoding="utf-8")
    (folder / "later_part.py").write_text("2", encoding="utf-8")
    os.utime(folder / "loaded_part.py", (1, 1))  # touched, same contents
    assert code_version.changed() == [] and code_version.note() is None
    (folder / "loaded_part.py").write_text("22", encoding="utf-8")
    (folder / "project.json").write_text("22", encoding="utf-8")
    assert code_version.changed() == ["loaded_part.py", "project.json"]
    load("later_part")  # loaded after its file changed: new code between old
    assert "later_part.py" in code_version.changed()
    for name in ("loaded_part.py", "later_part.py", "project.json"):
        (folder / name).write_text("1", encoding="utf-8")
    assert code_version.changed() == []  # back to what this broker runs


def test_the_note_comes_once_then_rarely(installed):
    folder, _ = installed
    text = [types.TextContent(type="text", text="{}")]
    assert code_version.with_note(text) == text
    (folder / "loaded_part.py").write_text("22", encoding="utf-8")
    noted = code_version.with_note(text)
    assert len(noted) == 2 and "loaded_part.py" in noted[1].text
    assert code_version.with_note(text) == text
    now = code_version._noted_at + code_version.NOTE_SECONDS
    assert "older than the installed one" in code_version.note(now)
    code_version._noted_at = float("-inf")
    result = code_version.with_note(types.CallToolResult(content=text, isError=False))
    assert len(result.content) == 2 and result.isError is False


def test_broker_status_names_older_brokers(installed, monkeypatch):
    folder, _ = installed
    for name in ("loaded_part.py", "project.json"):
        os.utime(folder / name, (1000, 1000))
    records = [{"pid": 1, "started": 999.0, "client": "codex", "worktree": "C:/Game"}, {"pid": 2, "started": 1001.0}]
    monkeypatch.setattr(broker.presence, "live", lambda: records)
    monkeypatch.setattr(broker, "snapshot", lambda: [])
    monkeypatch.setattr(broker.lease, "current", lambda: None)
    monkeypatch.setattr(broker.compile_status, "summary", lambda _: None)
    status = broker.dashboard_status()
    assert status["brokers_started_before_the_last_update"] == [{"who": "Codex", "worktree": "Game", "pid": 1}]
    assert "this_broker_is_outdated" not in status
    (folder / "loaded_part.py").write_text("22", encoding="utf-8")
    assert broker.dashboard_status()["this_broker_is_outdated"] == {"changed_since_it_started": ["loaded_part.py"]}
