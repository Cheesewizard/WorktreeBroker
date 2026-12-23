"""build_stamp.py: which commit and unsaved changes a build holds, on a throwaway repository. No Unity."""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import broker
import build_stamp
import builds

NOW = int(time.time())
START, END = NOW - 1000, NOW - 800  # the build: 200 s, finished 13 min ago


@pytest.fixture
def game(tmp_path, monkeypatch):
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "t")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "t@example.com")

    def git(*args, at=None):
        env = dict(os.environ, **({"GIT_COMMITTER_DATE": f"{at} +0000"} if at else {}))
        return subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True, check=True,
                              env=env).stdout.strip()

    def write(name, at, text="x"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (at, at))

    git("init", "-q", "-b", "main")
    git("config", "core.autocrlf", "false")
    for name in ("A", "B", "Old"):
        write(f"Assets/{name}.cs", NOW - 9000)
    git("add", "-A", at=NOW - 9000)
    git("commit", "-q", "-m", "first", at=NOW - 9000)
    return tmp_path, git, write


def _stamp(root):
    return build_stamp.stamp(root, {"finished": END, "seconds": END - START})


def test_nothing_changed_since(game):
    root, git, _ = game
    stamp = _stamp(root)
    assert stamp["commit"] == f"{git('rev-parse', '--short', 'HEAD')} first"
    assert stamp["changed_since"] == stamp["unsaved_changes_included"] == 0 and "changed_files" not in stamp
    assert 13 <= stamp["minutes_ago"] <= (time.time() - END) // 60 and "nothing in Assets and Packages has changed since" in stamp["summary"]


def test_changes_before_and_after_the_start_are_told_apart(game):
    root, git, write = game
    first = git("rev-parse", "--short", "HEAD")
    write("Assets/A.cs", START - 500, "unsaved, in the build")
    write("Assets/B.cs", START + 50, "saved while it was building")
    write("Assets/New.cs", END + 60)
    write("Assets/New.cs.meta", END + 60)  # Unity's own churn
    write("Docs/notes.md", END + 60)  # not in a build
    stamp = _stamp(root)
    assert stamp["commit"].startswith(first) and stamp["unsaved_changes_included"] == 1
    assert stamp["changed_since"] == 2 and stamp["changed_files"] == ["Assets/New.cs", "Assets/B.cs"]
    assert "plus 1 unsaved change;" in stamp["summary"] and "2 files" in stamp["summary"]
    # Committing them later changes neither the build's commit nor what was in it.
    git("add", "-A")
    git("commit", "-q", "-m", "later", at=END + 100)
    after = _stamp(root)
    assert {key: after[key] for key in ("commit", "unsaved_changes_included", "changed_files")} == {
        key: stamp[key] for key in ("commit", "unsaved_changes_included", "changed_files")}


def test_the_margin_before_the_start_counts_as_after_it(game):
    root, _, write = game
    write("Assets/A.cs", START - build_stamp.MARGIN_SECONDS + 5, "maybe too late")
    assert _stamp(root)["changed_files"] == ["Assets/A.cs"]


def test_deleted_files(game):
    root, _, _ = game
    (root / "Assets" / "Old.cs").unlink()
    os.utime(root / "Assets", (START - 500, START - 500))
    assert _stamp(root)["changed_since"] == 0  # gone before the build
    os.utime(root / "Assets", (END + 5, END + 5))
    assert _stamp(root)["changed_files"] == ["Assets/Old.cs"]


def test_what_git_cannot_say(game, monkeypatch):
    root, _, write = game
    write("Assets/A.cs", END + 5, "changed")
    old = build_stamp.stamp(root, {"finished": NOW - 20000, "seconds": 100})  # before the first reflog entry
    assert "commit" not in old and "older than git's log" in old["summary"] and old["changed_since"] >= 1
    assert build_stamp.stamp(root, {"finished": END}) is None and build_stamp.stamp(root, {}) is None

    def slow(*_, **__):
        raise subprocess.TimeoutExpired("git", 10)

    monkeypatch.setattr(build_stamp.subprocess, "run", slow)
    summary = _stamp(root)["summary"]
    assert summary.startswith("Built ") and summary.endswith(" ago. Git could not say what has changed since.")


def test_build_status_and_preview_start_say_it(game, monkeypatch):
    root, _, write = game
    monkeypatch.setattr(builds.broker_state, "REPOSITORY", root)
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"preview": {"executable": "Game.exe"}})
    monkeypatch.setattr(broker, "PROJECT", {"preview": {"executable": "Game.exe"}})
    monkeypatch.setattr(builds, "folder", lambda: root / "Library" / "builds")
    output = builds.previews_folder() / "20261101-120000-abcdef" / "Game.exe"
    output.parent.mkdir(parents=True)
    output.touch()
    builds.folder().mkdir(parents=True)
    record = {"ok": True, "development": True, "output": str(output), "finished": END, "seconds": END - START}
    builds.broker_state.write_json(builds.folder() / "20261101-120000-abcdef.result.json", record)
    write("Assets/New.cs", END + 60)
    assert builds.wait("20261101-120000-abcdef")["contents"]["changed_files"] == ["Assets/New.cs"]
    monkeypatch.setattr(broker.players, "start", lambda *_, **__: {"run_id": "r1"})
    result = asyncio.run(broker.call_player_tool("preview_start", {}, root))
    assert result["run_id"] == "r1" and result["contents"]["changed_since"] == 1
    assert "1 file in Assets and Packages changed since and is not in it" in result["source"] and "refresh=true" in result["source"]
    assert "finished" not in result and "seconds" not in result
