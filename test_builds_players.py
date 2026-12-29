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
    output = Path(body["output"])
    assert output.name == "Game.exe"
    assert output.parent.parent == builds.players_folder()
    assert output.parent.name.startswith(f"{build_id}~")
    assert output.parent.name.endswith("-voice-timing")
    assert builds.state(build_id)["output"] == body["output"]
    with pytest.raises(ValueError):
        builds.request(r"C:\Out\A\Game.exe", label="x")


def _fake_build(parent, build_id, *files):
    folder = parent / build_id
    folder.mkdir(parents=True)
    for name in files or ("Game.exe",):
        (folder / name).touch()
    return folder


def _complete_request(build_id):
    request = builds.folder() / f"{build_id}.request.json"
    body = json.loads(request.read_text(encoding="utf-8"))
    output = Path(body["output"])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.touch()
    request.unlink()
    return output.parent


def _completed_player(monkeypatch, session, output="Game.exe", build_id=None):
    monkeypatch.setattr(builds, "_session_key", lambda: session)
    if build_id:
        monkeypatch.setattr(builds, "_new_id", lambda: build_id)
    build_id = builds.request(output, prune_now=False)
    return build_id, _complete_request(build_id)


def test_prune_keeps_at_most_keep_per_session_and_shared_buckets(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 2}})
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    first, first_folder = _completed_player(monkeypatch, "session-a", build_id="20261101-120000-aaaaaa")
    second, second_folder = _completed_player(monkeypatch, "session-a", build_id="20261102-120000-bbbbbb")
    third, third_folder = _completed_player(monkeypatch, "session-a", build_id="20261103-120000-cccccc")
    _completed_player(monkeypatch, "session-b", build_id="20261104-120000-dddddd")

    report = builds.prune()

    assert first_folder.name in report["players"]
    assert first_folder.parent == builds.players_folder()
    assert not first_folder.exists()
    assert second_folder.exists() and third_folder.exists()


def test_prune_preserves_latest_completed_build_while_replacement_is_pending(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 1}})
    old_id, old_folder = _completed_player(monkeypatch, "session-a", build_id="20261101-120000-aaaaaa")
    new_id, new_folder = _completed_player(monkeypatch, "session-a", build_id="20261102-120000-bbbbbb")

    incoming = builds.request("Game.exe", build_id="20261103-120000-cccccc", prune_now=False)
    incoming_folder = Path(builds.state(incoming)["output"]).parent
    monkeypatch.setattr(builds, "_busy_folders", lambda: {builds._key(old_folder), builds._key(incoming_folder)})
    assert builds.prune()["players"] == []
    assert old_folder.exists() and new_folder.exists()
    assert builds.state(incoming)["state"] == "queued"
    _complete_request(incoming)
    monkeypatch.setattr(builds, "_busy_folders", set)
    assert builds.prune()["players"] == [old_folder.name, new_folder.name]
    assert incoming_folder.is_dir()


def test_failed_replacement_does_not_displace_working_player(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {})
    monkeypatch.setattr(builds, "_busy_folders", set)
    _, working = _completed_player(monkeypatch, "chat", build_id="20261101-120000-aaaaaa")
    failed, partial = _completed_player(monkeypatch, "chat", build_id="20261102-120000-bbbbbb")
    (queue / f"{failed}.result.json").write_text(json.dumps({"ok": False}))
    assert not builds.wait(failed)["ok"]
    assert working.exists() and not partial.exists()


def test_default_keeps_latest_unmarked_and_every_pin(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {})
    monkeypatch.setattr(builds, "_busy_folders", set)
    paths = [_fake_build(builds.players_folder(), f"2026110{day}-120000-abcdef") for day in range(1, 5)]
    for path in (paths[0], paths[3]):
        (path / builds.PIN).touch()
    assert builds.prune()["players"] == [paths[1].name]
    assert [path.exists() for path in paths] == [True, False, True, True]


@pytest.mark.parametrize("source,variable", [("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID")])
def test_session_end_only_expires_own_unmarked_outputs(queue, monkeypatch, source, variable):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {})
    monkeypatch.setattr(builds, "_busy_folders", set)
    monkeypatch.setattr(builds.subprocess, "Popen", lambda *args, **kwargs: None)
    tag = builds._session_tag(f"{variable}:chat")
    preview = _fake_build(builds.previews_folder(), f"20261101-120000-aaaaaa~{tag}")
    pin = _fake_build(builds.players_folder(), f"20261102-120000-bbbbbb~{tag}", "KEEP")
    other = _fake_build(builds.players_folder(), "20261103-120000-cccccc~1111111111111111")
    player = _fake_build(builds.players_folder(), f"20261104-120000-dddddd~{tag}-test")
    builds.session_ended(source, "chat")
    assert not preview.exists() and not player.exists()
    assert pin.exists() and other.exists()
    builds.prune()
    assert not list(builds.previews_folder().iterdir())


def test_session_end_defers_busy_and_queued_without_expiring_reopened_chat(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 3}})
    key = "CODEX_THREAD_ID:chat"
    _, busy = _completed_player(monkeypatch, key, build_id="20261101-120000-aaaaaa")
    incoming = builds.request("Game.exe", build_id="20261102-120000-bbbbbb", prune_now=False)
    queued = Path(builds.state(incoming)["output"]).parent
    monkeypatch.setattr(builds, "_busy_folders", lambda: {builds._key(busy), builds._key(queued)})
    builds.session_ended("codex", "chat")
    assert busy.exists() and builds.state(incoming)["state"] == "queued"
    _complete_request(incoming)
    _, resumed = _completed_player(monkeypatch, key, build_id="20261103-120000-cccccc")
    monkeypatch.setattr(builds, "_busy_folders", set)
    builds.prune()
    assert not busy.exists() and not queued.exists() and resumed.exists()
    assert not (builds.root() / ".expired-builds.json").exists()


def test_only_anonymous_brokers_expire_builds_on_disconnect(queue, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(builds.presence, "current", lambda: {"pid": 321, "started": 123})
    calls = []
    monkeypatch.setattr(builds, "prune", lambda *, ended: calls.append(ended))
    builds.server_ended()
    monkeypatch.setenv("CODEX_THREAD_ID", "chat")
    builds.server_ended()
    assert calls == [builds._session_tag("broker:321:123")]


def test_project_can_disable_close_cleanup(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"delete_on_session_end": False}})
    _, player = _completed_player(monkeypatch, "CODEX_THREAD_ID:chat", build_id="20261101-120000-aaaaaa")
    builds.session_ended("codex", "chat")
    builds.prune()
    assert player.exists()


def test_hook_expires_builds_only_on_session_end(queue, monkeypatch):
    import io
    import session_hook
    import turn_end

    root = queue.parents[2]
    monkeypatch.setattr(builds.broker_state, "SESSIONS", root / ".sessions")
    monkeypatch.setattr(turn_end, "finish", lambda chain: None)
    monkeypatch.setattr(builds.presence, "ancestors", list)
    calls = []
    monkeypatch.setattr(builds, "session_ended", lambda *args: calls.append(args))
    monkeypatch.setattr(sys, "argv", ["session_hook.py", "--worktree", str(root)])
    for event in ("Stop", "Interrupt", "SessionEnd"):
        payload = {"hook_event_name": event, "session_id": "chat", "cwd": str(root)}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        session_hook.main()
    assert calls == [("codex", "chat")]


def test_prune_unattributed_folders_share_one_group(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 2}})
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    folders = [_fake_build(builds.players_folder(), f"2026110{day}-120000-abcdef") for day in range(1, 4)]

    builds.prune()

    assert not folders[0].exists()
    assert folders[1].exists() and folders[2].exists()


def test_shared_pending_preview_keeps_creator_ownership_after_queue_files_expire(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {
        "builds": {"keep": 1}, "preview": {"executable": "Preview.exe"}})
    monkeypatch.setattr(builds, "_session_key", lambda: "session-a")
    monkeypatch.setattr(builds, "_new_id", lambda: "20261101-120000-aaaaaa")
    first = builds.preview("Chat A")
    monkeypatch.setattr(builds, "_session_key", lambda: "session-b")
    monkeypatch.setattr(builds, "_new_id", lambda: "20261102-120000-bbbbbb")
    assert builds.preview("Chat B")["build_id"] == first["build_id"]
    preview = _complete_request(first["build_id"])
    _, other_folder = _completed_player(monkeypatch, "session-b", build_id="20261102-120000-bbbbbb")
    assert builds.prune() == {"players": [], "previews": []}
    _, replacement = _completed_player(monkeypatch, "session-a", build_id="20261103-120000-cccccc")
    assert builds.prune()["previews"] == [preview.name]
    assert other_folder.exists() and replacement.exists()


def test_an_absolute_output_elsewhere_in_the_builds_folder_is_refused(queue):
    with pytest.raises(ValueError, match="build limit"):
        builds.request(str(builds.root() / "Release-1" / "Windows" / "Game.exe"))


def test_prune_leaves_folders_the_broker_did_not_make(queue, monkeypatch):
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"builds": {"keep": 1}})
    monkeypatch.setattr(builds, "_busy_folders", lambda: set())
    session = builds.sha256("session-a".encode()).hexdigest()[:16]
    old = _fake_build(builds.previews_folder(), f"20200101-000000-aaaaaa~{session}")
    labelled = _fake_build(builds.players_folder(), f"20200101-000000-bbbbbb~{session}-voice-timing")
    newest = _fake_build(builds.players_folder(), f"20991231-235959-ffffff~{session}")
    by_hand = [_fake_build(builds.players_folder(), name) for name in ("my-experiment", "0123456789abcdef")]
    by_hand.append(_fake_build(builds.previews_folder(), "release-candidate"))
    report = builds.prune()
    assert report == {"previews": [old.name], "players": [labelled.name]}
    assert newest.is_dir() and not old.exists() and not labelled.exists()
    assert all(folder.is_dir() for folder in by_hand)


def test_an_absolute_output_inside_a_managed_bucket_is_refused(queue):
    for bucket in (builds.players_folder(), builds.previews_folder()):
        with pytest.raises(ValueError, match="file name alone"):
            builds.request(str(bucket / "20261101-000000-aaaaaa~1111111111111111" / "Game.exe"))
    assert builds.request(str(builds.root().parent / "Experiments" / "Game.exe"))  # outside Builds is fine


def test_preview_prunes_after_releasing_the_queue_lock(queue, monkeypatch):
    from contextlib import contextmanager

    monkeypatch.setattr(builds.broker_state, "PROJECT", {"preview": {"executable": "Preview.exe"}})
    held = {"lock": False, "pruned_while_held": None}

    @contextmanager
    def fake_lock(path):
        held["lock"] = True
        try:
            yield
        finally:
            held["lock"] = False

    def fake_prune(keep=None):
        held["pruned_while_held"] = held["lock"]
        return {}

    monkeypatch.setattr(builds, "locked_file", fake_lock)
    monkeypatch.setattr(builds, "prune", fake_prune)
    assert builds.preview("Chat A")["state"] == "queued"
    assert held["pruned_while_held"] is False


def test_status_and_list_survive_files_moving_under_them(queue, monkeypatch):
    first = builds.request(r"C:\Out\A\Game.exe")
    time.sleep(0.02)
    second = builds.request(r"C:\Out\B\Game.exe")
    vanished = queue / f"{first}.request.json"
    real_stat = Path.stat

    def racing_stat(self, *args, **kwargs):
        # The editor claimed the first request between our directory listing and its stat().
        if self == vanished:
            raise FileNotFoundError(str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", racing_stat)
    assert builds.state(second)["state"] == "queued"
    assert [row["build_id"] for row in builds.recent()] == [second]
    monkeypatch.setattr(builds.broker_state, "PROJECT", {"preview": {"executable": "Preview.exe"}})
    assert builds.preview("Chat A")["state"] == "queued"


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
    assert executable.parent.name.startswith(first["build_id"] + "~")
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



def test_a_missing_preview_seed_file_names_the_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(players, "RUNS", tmp_path / "players")
    monkeypatch.setattr(players, "_memory_check", lambda: None)
    monkeypatch.setattr(players.broker_state, "REPOSITORY", tmp_path)
    monkeypatch.setattr(players.broker_state, "PROJECT",
                        {"preview": {"seed_files": {"game.save": "Fixtures/deleted.save"}}})
    exe = tmp_path / "Game.exe"
    exe.write_bytes(b"")
    with pytest.raises(FileNotFoundError, match="preview.seed_files.*Fixtures/deleted.save"):
        players.start(str(exe), preview=True)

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
    monkeypatch.setattr(turn_end, "TURNS", tmp_path / "turns")
    run = players.RUNS / "20260101-000000-abc123"
    run.mkdir(parents=True)
    info = {"run_id": run.name, "pid": 1, "process_started_at": 0, "pipeline": True, "port": server.server_port,
            "token": "secret", "log": str(run / "player.log"), "started": 1, "owner": players._owner()}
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


def test_without_run_id_only_this_chats_player_is_used(running_player):
    other = players.RUNS / "20260102-000000-def456"
    other.mkdir()
    # Newer, but another chat's broker started it.
    (other / "run.json").write_text(json.dumps({**running_player, "run_id": other.name, "started": 2,
                                                "owner": {"pid": 1, "started": 0}}), encoding="utf-8")
    assert players.command("runtime status")["run_id"] == running_player["run_id"]
    mine = players.RUNS / running_player["run_id"] / "run.json"
    mine.write_text(json.dumps({**running_player, "owner": {"pid": 1, "started": 0}}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Pass run_id") as error:
        players.stop()
    assert other.name in str(error.value) and running_player["run_id"] in str(error.value)


def test_the_descriptor_wait_starts_after_the_launch_lock(tmp_path, monkeypatch):
    import msvcrt
    from hashlib import sha256

    monkeypatch.setattr(players, "RUNS", tmp_path / "players")
    monkeypatch.setattr(players, "START_SECONDS", 1.0)
    monkeypatch.setattr(players, "_memory_check", lambda: None)
    monkeypatch.setattr(players, "_start_watchdog", lambda run_id: None)
    monkeypatch.setattr(players, "_launch", lambda command, cwd, env: FakeProcess(players.os.getpid()))
    budgets = []

    def fake_wait(path, process, deadline):
        budgets.append(deadline - time.monotonic())
        return None

    monkeypatch.setattr(players, "_wait_for_descriptor", fake_wait)
    exe = tmp_path / "Game.exe"
    exe.write_bytes(b"")
    players.RUNS.mkdir(parents=True)
    lock_path = players.RUNS / f"launch-{sha256(str(exe.resolve().parent).casefold().encode()).hexdigest()[:16]}.lock"
    other = lock_path.open("a+b")
    msvcrt.locking(other.fileno(), msvcrt.LK_NBLCK, 1)  # another player from this folder is still starting

    def let_go():
        time.sleep(0.6)
        other.seek(0)
        msvcrt.locking(other.fileno(), msvcrt.LK_UNLCK, 1)
        other.close()

    threading.Thread(target=let_go).start()
    assert players.start(str(exe))["pipeline"] is False
    assert budgets and budgets[0] > 0.9  # the full budget, not what the lock wait left over


def test_a_second_watchdog_for_the_same_run_exits(running_player, monkeypatch):
    import msvcrt

    checks = []
    monkeypatch.setattr(players, "watch_once", lambda run_id, now=None: checks.append(run_id) or "gone")
    run = players.RUNS / running_player["run_id"]
    with (run / "watchdog.lock").open("a+b") as first:
        msvcrt.locking(first.fileno(), msvcrt.LK_NBLCK, 1)
        players.watch(running_player["run_id"])
        assert checks == [] and not (run / "watchdog.json").exists()
        first.seek(0)
        msvcrt.locking(first.fileno(), msvcrt.LK_UNLCK, 1)
    players.watch(running_player["run_id"])
    assert checks == [running_player["run_id"]]


# --- Automatic stop (watchdog) ---------------------------------------------------------------------------------------

def test_a_player_whose_chat_closed_is_stopped():
    info = {"owner": {"pid": 1, "started": 0}}
    assert "closed" in players.stop_reason(info, last_use=100, now=101, owner_alive=False, idle_seconds=600)


def test_an_idle_player_is_stopped_and_a_used_one_is_kept():
    info = {"owner": {"pid": 1, "started": 0}}
    assert players.stop_reason(info, last_use=0, now=599, owner_alive=True, idle_seconds=600) is None
    assert "10 minutes" in players.stop_reason(info, last_use=0, now=600, owner_alive=True, idle_seconds=600)


def test_idle_stop_can_be_turned_off():
    info = {"owner": {"pid": 1, "started": 0}}
    assert players.stop_reason(info, last_use=0, now=10 ** 9, owner_alive=True, idle_seconds=0) is None


def test_a_player_from_an_older_broker_has_no_owner_and_only_idles_out():
    assert players.stop_reason({}, last_use=0, now=10, owner_alive=False, idle_seconds=600) is None
    assert players.stop_reason({}, last_use=0, now=600, owner_alive=False, idle_seconds=600) is not None


def test_commands_count_as_use(running_player):
    last_use = players.RUNS / running_player["run_id"] / players.LAST_USE
    assert not last_use.exists()
    players.command("runtime status", run_id=running_player["run_id"])
    assert last_use.exists()


def test_watchdog_stops_an_idle_player_and_says_why(running_player, monkeypatch):
    stopped = {}

    def fake_stop(run_id=None, reason=None):
        stopped["reason"] = reason
        (players.RUNS / run_id / "stopped.json").write_text(json.dumps({"reason": reason}), encoding="utf-8")

    monkeypatch.setattr(players, "stop", fake_stop)
    monkeypatch.setattr(players, "IDLE_SECONDS", 600)
    run_id = running_player["run_id"]
    assert players.watch_once(run_id, now=running_player["started"] + 10) is None
    assert players.watch_once(run_id, now=running_player["started"] + 601).startswith("stopped")
    assert "automatically" in stopped["reason"]

    monkeypatch.setattr(players, "_alive", lambda info: False)
    with pytest.raises(RuntimeError, match="automatically"):
        players.command("runtime status", run_id=run_id)
    assert players.watch_once(run_id) == "gone"


def test_adopt_gives_unwatched_players_a_watchdog(running_player, monkeypatch):
    started = []
    monkeypatch.setattr(players, "_start_watchdog", lambda run_id: started.append(run_id))
    assert players.adopt_orphans() == [running_player["run_id"]]
    monkeypatch.setattr(players, "_watchdog_alive", lambda run_id: True)
    assert players.adopt_orphans() == []


# --- Turn end (turn_end.py) ------------------------------------------------------------------------------------------

import turn_end


def test_a_finished_turn_stops_the_player_unless_used_since():
    info = {"owner": {"pid": 1, "started": 0}}
    assert "finished its turn" in players.stop_reason(info, last_use=100, now=105, owner_alive=True, turn_ended=101)
    assert players.stop_reason(info, last_use=102, now=105, owner_alive=True, turn_ended=101) is None


def test_keep_survives_turn_end_and_idle_but_not_a_closed_chat():
    info = {"owner": {"pid": 1, "started": 0}, "keep": True}
    assert players.stop_reason(info, last_use=0, now=10 ** 6, owner_alive=True, turn_ended=5) is None
    assert players.stop_reason(info, last_use=0, now=1, owner_alive=False) is not None


def test_the_chat_sets_its_own_idle_limit():
    info = {"owner": {"pid": 1, "started": 0}, "idle_minutes": 2}
    assert players.stop_reason(info, last_use=0, now=119, owner_alive=True) is None
    assert "2 minutes" in players.stop_reason(info, last_use=0, now=120, owner_alive=True)


def test_a_hook_finds_only_its_own_chats_broker():
    desktop, chat_a, chat_b, chat_c = 50, 10, 20, 30  # the desktop app is claude.exe too
    names = {desktop: "claude.exe", chat_a: "claude.exe", chat_b: "claude.exe", chat_c: "claude.exe", 99: "uv.exe",
             70: "python.exe", 71: "bash.exe"}
    servers = [{"pid": 1, "ancestors": [chat_a, desktop]}, {"pid": 2, "ancestors": [chat_b, desktop]},
               {"pid": 3, "ancestors": [99, chat_a, desktop]}]  # launched through uv under chat A
    assert [s["pid"] for s in turn_end.brokers_for([70, 71, chat_a, desktop], servers, names)] == [1, 3]
    # a chat with no broker of its own must not reach the others through the desktop app
    assert turn_end.brokers_for([70, chat_c, desktop], servers, names) == []
    assert turn_end.brokers_for([70, 71], servers, names) == []


def test_finish_releases_the_lease_and_marks_the_turn(tmp_path, monkeypatch):
    import presence

    monkeypatch.setattr(turn_end, "TURNS", tmp_path / "turns")
    monkeypatch.setattr(lease, "FILE", tmp_path / "lease.json")
    monkeypatch.setattr(lease, "GUARD", tmp_path / "lease.lock")
    monkeypatch.setattr(presence, "live", lambda: [{"pid": 4242, "ancestors": [10, 50]}])
    names = {10: "claude.exe", 11: "claude.exe", 50: "claude.exe"}
    real = turn_end.brokers_for
    monkeypatch.setattr(turn_end, "brokers_for", lambda hook, servers: real(hook, servers, names))
    lease.acquire("chat A", tmp_path, "test", 5, pid=4242)
    assert turn_end.finish([70, 10, 50], now=123.0, stop_play_mode=False) == [{"broker": 4242, "lease_released": True}]
    assert lease._read() is None
    assert turn_end.turn_ended_at(4242) == 123.0
    assert turn_end.finish([70, 11, 51], stop_play_mode=False) == []


def test_turn_end_stops_play_mode_only_for_a_live_lease(tmp_path, monkeypatch):
    import presence

    monkeypatch.setattr(turn_end, "TURNS", tmp_path / "turns")
    monkeypatch.setattr(lease, "FILE", tmp_path / "lease.json")
    monkeypatch.setattr(lease, "GUARD", tmp_path / "lease.lock")
    monkeypatch.setattr(lease, "_pid_alive", lambda _: True)
    monkeypatch.setattr(lease, "_holder_busy", lambda _: False)
    monkeypatch.setattr(presence, "live", lambda: [{"pid": 4242, "ancestors": [10, 50]}])
    names = {10: "claude.exe", 50: "claude.exe"}
    real = turn_end.brokers_for
    monkeypatch.setattr(turn_end, "brokers_for", lambda hook, servers: real(hook, servers, names))
    stops = []
    monkeypatch.setattr(turn_end, "_stop_play_mode_if_playing", lambda: stops.append(1))

    # Lapsed as idle: the record is cleared, but Play mode may be another chat's now.
    lease.acquire("chat A", tmp_path, "test", 20, pid=4242, now=time.time() - lease.IDLE_SECONDS - 5)
    assert turn_end.finish([70, 10, 50], stop_play_mode=True) == [{"broker": 4242, "lease_released": True}]
    assert lease._read() is None and stops == []

    # Expired: the same.
    lease.acquire("chat A", tmp_path, "test", 1, pid=4242, now=time.time() - 120)
    turn_end.finish([70, 10, 50], stop_play_mode=True)
    assert lease._read() is None and stops == []

    # Still live: Play mode is this chat's, so it stops.
    lease.acquire("chat A", tmp_path, "test", 5, pid=4242)
    turn_end.finish([70, 10, 50], stop_play_mode=True)
    assert lease._read() is None and stops == [1]


def test_an_adopted_player_counts_its_log_as_use(tmp_path):
    (tmp_path / "player.log").write_text("busy", encoding="utf-8")
    legacy = {"started": 1, "log": str(tmp_path / "player.log")}
    assert players._last_use(tmp_path, legacy) > 1000
    owned = {**legacy, "owner": {"pid": 1, "started": 0}}
    assert players._last_use(tmp_path, owned) == 1  # a chatty log never keeps an owned player alive
