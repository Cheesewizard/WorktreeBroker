"""The build queue's file protocol (builds.py) and the player route's Pipeline plumbing (players.py), on throwaway
folders and a fake Pipeline server. No Unity, no real player. Run: python -m pytest tools/WorktreeBroker"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import builds
import players
import lease


@pytest.fixture
def queue(tmp_path, monkeypatch):
    folder = tmp_path / "Library" / "WorktreeBroker" / "builds"
    monkeypatch.setattr(builds.broker_state, "REPOSITORY", tmp_path)
    monkeypatch.setattr(builds, "folder", lambda: folder)
    return folder


def test_each_request_is_its_own_file(queue):
    first = builds.request(r"C:\Out\A\Game.exe", development=True)
    second = builds.request(r"C:\Out\B\Game.exe")
    assert first != second
    assert sorted(path.name for path in queue.iterdir()) == sorted([f"{first}.request.json", f"{second}.request.json"])
    body = json.loads((queue / f"{first}.request.json").read_text(encoding="utf-8"))
    assert body["output"] == r"C:\Out\A\Game.exe" and body["development"] is True


def test_relative_output_is_refused(queue):
    with pytest.raises(ValueError):
        builds.request("Builds/Game.exe")
    with pytest.raises(ValueError):
        builds.request("Game")


def test_bare_file_name_builds_into_players_by_id(queue):
    build_id = builds.request("Game.exe", label="voice timing!")
    body = json.loads((queue / f"{build_id}.request.json").read_text(encoding="utf-8"))
    assert Path(body["output"]) == builds.players_folder() / f"{build_id}-voice-timing" / "Game.exe"
    assert builds.state(build_id)["output"] == body["output"]
    with pytest.raises(ValueError):
        builds.request(r"C:\Out\A\Game.exe", label="x")


def _fake_build(parent, build_id, *files):
    folder = parent / build_id
    folder.mkdir(parents=True)
    for name in files or ("Game.exe",):
        (folder / name).touch()
    return folder


def test_prune_keeps_newest_pinned_and_busy(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 2}})
    monkeypatch.setattr(builds, "_busy_folders", lambda: {builds._key(players / "20261101-000000-aaaaaa")})
    players = builds.players_folder()
    ids = [f"202611{day:02}-120000-abcdef" for day in range(2, 8)]
    for build_id in ids:
        _fake_build(players, build_id)
    _fake_build(players, "20261101-000000-aaaaaa")             # busy: a running player uses it
    _fake_build(players, "20261101-000000-bbbbbb", "KEEP")     # pinned
    _fake_build(players, ".deleting-old")                       # interrupted delete
    (players / "notes.txt").touch()

    report = builds.prune()
    assert sorted(report["players"]) == sorted(ids[:-2])
    left = sorted(path.name for path in players.iterdir())
    assert left == sorted([*ids[-2:], "20261101-000000-aaaaaa", "20261101-000000-bbbbbb", "notes.txt"])


def test_prune_counts_legacy_previews_in_the_preview_bucket(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 1}})
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    legacy = _fake_build(builds._legacy_previews(), "0123456789abcdef0123456789abcdef")
    newest = _fake_build(builds.previews_folder(), "20991231-235959-ffffff")
    assert builds.prune()["previews"] == [legacy.name]
    assert newest.is_dir() and not legacy.exists()


def test_library_output_is_refused(queue):
    with pytest.raises(ValueError, match="Unity refuses player builds"):
        builds.request(str(builds.broker_state.REPOSITORY / "Library" / "Game.exe"))


def test_states_follow_the_editor(queue):
    first = builds.request(r"C:\Out\A\Game.exe")
    time.sleep(0.02)
    second = builds.request(r"C:\Out\B\Game.exe")
    assert builds.state(second) == {**builds.state(second), "state": "queued", "ahead": 1}
    # The editor claims the oldest request by renaming it, then writes the result.
    (queue / f"{first}.request.json").rename(queue / f"{first}.building.json")
    assert builds.state(first)["state"] == "building"
    assert builds.state(second)["ahead"] == 1
    (queue / f"{first}.building.json").unlink()
    (queue / f"{first}.result.json").write_text(json.dumps({"id": first, "ok": True, "result": "Succeeded"}),
                                                encoding="utf-8")
    done = builds.state(first)
    assert done["state"] == "done" and done["ok"] is True
    assert builds.state(second)["ahead"] == 0
    assert {row["build_id"]: row["state"] for row in builds.recent()} == {first: "done", second: "queued"}


def test_withdraw_only_removes_a_queued_request(queue):
    build_id = builds.request(r"C:\Out\A\Game.exe")
    assert builds.withdraw(build_id)["withdrawn"]
    with pytest.raises(ValueError):
        builds.withdraw(build_id)


def test_ids_cannot_escape_the_folder(queue):
    for bad in ("..", "../x", "a/b", ""):
        with pytest.raises(ValueError):
            builds.state(bad)


def test_preview_reuses_pending_and_last_good_build(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"preview": {"executable": "Preview.exe"}})
    first = builds.preview("Chat A")
    assert first["state"] == "queued"
    assert builds.preview("Chat B")["build_id"] == first["build_id"]

    record = queue / f"{first['build_id']}.request.json"
    body = json.loads(record.read_text())
    executable = Path(body["output"])
    assert executable.parent.parent == builds.previews_folder()
    assert executable.parent.name == first["build_id"]
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    record.rename(queue / f"{first['build_id']}.result.json")
    (queue / f"{first['build_id']}.result.json").write_text(json.dumps({**body, "ok": True}))

    second = builds.preview("Chat B", refresh=True)
    assert first["build_id"] != second["build_id"]
    assert builds.preview("Chat C", refresh=True)["build_id"] == second["build_id"]
    assert builds.preview("Chat D")["output"] == str(executable)


def test_after_capture_lease_yields_when_idle(tmp_path, monkeypatch):
    monkeypatch.setattr(lease, "FILE", tmp_path / "lease.json")
    monkeypatch.setattr(lease, "GUARD", tmp_path / "lease.lock")
    monkeypatch.setattr(lease, "_pid_alive", lambda _: True)
    monkeypatch.setattr(lease, "_holder_busy", lambda _: False)
    lease.acquire("Chat A", tmp_path, "capture", 5, pid=42, now=1000)
    lease.touch(pid=42, now=1010, captured=True)

    assert lease.current(now=1039)["holder_pid"] == 42
    assert lease.current(now=1040) is None

    monkeypatch.setattr(lease, "_holder_busy", lambda _: True)
    assert lease.current(now=1040)["holder_pid"] == 42
    lease.touch(pid=42, now=1041)
    monkeypatch.setattr(lease, "_holder_busy", lambda _: False)
    assert lease.current(now=1072)["holder_pid"] == 42
    assert lease.release(pid=43) is False
    assert lease.release(pid=42) is True
    assert lease.current(now=1072) is None


def test_player_capture_targets_the_requested_run(tmp_path, monkeypatch):
    from PIL import Image

    run_dir = tmp_path / "preview"
    run_dir.mkdir()
    monkeypatch.setattr(players, "RUNS", tmp_path)

    def fake_command(command, parameters, run_id, timeout):
        assert command == "script eval" and run_id == "preview"
        code = parameters["code"]
        filename = json.loads(code.removeprefix("ScreenCapture.CaptureScreenshot(").removesuffix(");"))
        Image.new("RGB", (1280, 720)).save(filename)
        return {"success": True}

    monkeypatch.setattr(players, "command", fake_command)
    summary, image = players.capture("preview")
    assert summary["run_id"] == "preview"
    assert Path(summary["capture"]).parent == run_dir
    assert image.startswith(b"\x89PNG")


class FakeProcess:
    def __init__(self, pid, exited=None):
        self.pid, self.returncode = pid, exited

    def poll(self):
        return self.returncode


def test_descriptor_must_name_our_process(tmp_path):
    path = tmp_path / players.DESCRIPTOR
    path.write_text(json.dumps({"pid": 111, "port": 7900, "evalToken": "other"}), encoding="utf-8")
    # Another copy's file: not ours, so keep waiting (here: time out).
    assert players._wait_for_descriptor(path, FakeProcess(222), time.monotonic() + 0.3) is None
    path.write_text(json.dumps({"pid": 222, "port": 7901, "evalToken": "mine"}), encoding="utf-8")
    assert players._wait_for_descriptor(path, FakeProcess(222), time.monotonic() + 1)["port"] == 7901


def test_a_player_that_exits_during_start_up_is_reported(tmp_path):
    with pytest.raises(RuntimeError):
        players._wait_for_descriptor(tmp_path / players.DESCRIPTOR, FakeProcess(5, exited=1), time.monotonic() + 1)


def test_unknown_preset_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(players, "PLAYER", {"presets": {"solo": {"arguments": []}}})
    exe = tmp_path / "Game.exe"
    exe.write_bytes(b"")
    with pytest.raises(ValueError, match="solo"):
        players.start(str(exe), preset="nope")


class FakePipeline(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):  # noqa: N802 - http.server's naming
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakePipeline.seen.append((self.headers.get("Authorization"), body))
        if self.headers.get("Authorization") != "Bearer secret":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"success": false, "error": "unauthorized"}')
            return
        reply = json.dumps({"success": True, "result": {"echo": body["command"], "parameters": body["parameters"]}})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(reply.encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def running_player(tmp_path, monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakePipeline)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(players, "RUNS", tmp_path / "players")
    monkeypatch.setattr(players, "_alive", lambda info: True)
    run = players.RUNS / "20260101-000000-abc123"
    run.mkdir(parents=True)
    info = {"run_id": run.name, "pid": 1, "process_started_at": 0, "pipeline": True, "port": server.server_port,
            "token": "secret", "log": str(run / "player.log"), "started": 1}
    (run / "run.json").write_text(json.dumps(info), encoding="utf-8")
    yield info
    server.shutdown()


def test_commands_reach_the_player_with_its_token(running_player):
    reply = players.command("landgrab.table prompt", {"tail": 3})
    assert reply["success"] and reply["result"] == {"echo": "landgrab.table prompt", "parameters": {"tail": 3}}
    assert FakePipeline.seen[-1][0] == "Bearer secret"
    # Pipeline reads the top-level timeout in milliseconds; 60 here once meant a 0.06 s timeout.
    assert FakePipeline.seen[-1][1]["timeout"] == 60000
    assert "token" not in players.listing()[0]


def test_a_player_without_pipeline_says_how_to_fix_it(running_player):
    path = players.RUNS / running_player["run_id"] / "run.json"
    path.write_text(json.dumps({**running_player, "pipeline": False, "note": "make a development build"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="development build"):
        players.command("runtime status")
