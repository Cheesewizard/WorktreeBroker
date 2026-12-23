"""Builds are refused while the drive is nearly full (builds.py), on throwaway folders and a made-up drive."""
import sys
from collections import namedtuple
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import builds

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def drive(tmp_path, monkeypatch):
    """drive["free"] in GB; each build folder that gets deleted adds 4."""
    state = {"free": 50.0, "asked": []}
    monkeypatch.setattr(builds.broker_state, "REPOSITORY", tmp_path)
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"preview": {"executable": "Game.exe"}, "builds": {"keep": 1}})
    monkeypatch.setattr(builds, "folder", lambda: tmp_path / "Library" / "WorktreeBroker" / "builds")
    monkeypatch.setattr(builds, "_busy_folders", set)

    def usage(place):
        state["asked"].append(Path(place))
        there = [path for bucket in (builds.previews_folder(), builds.players_folder()) if bucket.is_dir()
                 for path in bucket.iterdir() if path.is_dir()]
        return Usage(0, 0, int((state["free"] - 4 * len(there)) * builds.GB))

    monkeypatch.setattr(builds.shutil, "disk_usage", usage)
    return state


def _old_builds(count):
    for day in range(1, count + 1):
        (builds.previews_folder() / f"202611{day:02}-120000-abcdef").mkdir(parents=True)


def _queued():
    return list(builds.folder().glob("*.request.json"))


def test_a_nearly_full_drive_refuses_builds(drive, tmp_path):
    drive["free"] = 9.5
    for ask in (lambda: builds.request("Game.exe"), lambda: builds.preview("Chat A")):
        with pytest.raises(builds.LowDiskSpace, match=r"9\.5 GB free.*at least 10 GB"):
            ask()
    assert _queued() == []
    assert all(place.is_dir() and tmp_path.is_relative_to(place) or place.is_relative_to(tmp_path)
               for place in drive["asked"])  # a folder that exists, on the output's drive
    drive["free"] = 10
    assert builds.request("Game.exe") and len(_queued()) == 1


@pytest.mark.parametrize("ask", [lambda: builds.request("Game.exe"), lambda: builds.preview("Chat A")])
def test_old_builds_go_before_a_build_is_refused(drive, ask):
    _old_builds(3)
    drive["free"] = 16  # 4 left with three old builds, 12 with one
    ask()
    assert len(_queued()) == 1 and len([path for path in builds.previews_folder().iterdir() if path.is_dir()]) == 1


def test_a_finished_preview_still_opens(drive):
    build_id = "20261101-120000-abcdef"
    output = builds.previews_folder() / build_id / "Game.exe"
    output.parent.mkdir(parents=True)
    output.touch()
    builds.folder().mkdir(parents=True)
    builds.broker_state.write_json(builds.folder() / f"{build_id}.result.json",
                                   {"ok": True, "development": True, "output": str(output)})
    drive["free"] = 1
    assert builds.preview("Chat A")["state"] == "ready"
    with pytest.raises(builds.LowDiskSpace):
        builds.preview("Chat A", refresh=True)


def test_the_limit_can_be_changed_or_switched_off(drive):
    drive["free"] = 3
    builds.broker_state.PROJECT["builds"]["min_free_gb"] = 2
    assert builds.request("Game.exe")
    drive["free"] = 0
    builds.broker_state.PROJECT["builds"]["min_free_gb"] = 0
    assert builds.request("Game.exe")
