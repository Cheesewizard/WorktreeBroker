"""Token counting from Claude Code's and Codex's transcripts (usage.py), on made-up files."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import usage

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def stamp(ago=0):
    return (NOW - timedelta(seconds=ago)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "CLAUDE_ROOT", tmp_path / "claude")
    monkeypatch.setattr(usage, "CODEX_HOME", tmp_path / "codex")
    monkeypatch.setattr(usage, "CACHE", tmp_path / "cache" / "usage.json")
    monkeypatch.setattr(usage, "REPOSITORY", tmp_path / "Game")

    def write(name, *rows):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
        time.sleep(0.02)  # creation times order the files
        return path

    return tmp_path, write


def reply(message_id, cwd, new=10, read=1000, output=5, model="claude-opus-5-6", session="s1", ago=0, **more):
    return {"type": "assistant", "timestamp": stamp(ago), "cwd": str(cwd), "sessionId": session, "message": {
        "id": message_id, "model": model, "usage": {"input_tokens": new, "cache_creation_input_tokens": 20,
                                                   "cache_read_input_tokens": read, "output_tokens": output}}, **more}


def meta(session, cwd, origin="Codex Desktop", root=None):
    return {"type": "session_meta", "timestamp": stamp(), "payload": {
        "id": session, "session_id": root or session, "cwd": str(cwd), "originator": origin}}


def totals(new, cached, output):
    return {"input_tokens": new + cached, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
            "output_tokens": output, "total_tokens": new + cached + output}


def codex_reply(response, used, running, model="gpt-6.3-astra", percent=25):
    """A reply as Codex logs it: the exact record, then the running total with the plan's limit."""
    return ({"timestamp": stamp(), "type": "token_usage_record", "payload": {
                "response_id": response, "model": model, "usage": used, "thread_token_usage": running}},
            {"timestamp": stamp(), "type": "event_msg", "payload": {
                "type": "token_count", "info": {"total_token_usage": running},
                "rate_limits": {"primary": {"used_percent": percent, "window_minutes": 10080, "resets_at": 1}}}})


def test_each_tool_is_counted_on_its_own_and_cache_reads_apart(home):
    root, write = home
    write("claude/p/s1.jsonl", reply("m1", root / "Game"), reply("m1", root / "Game"), reply("m2", root / "Game"))
    write("codex/sessions/2026/12/26/a.jsonl", meta("c1", root / "Game"),
          *codex_reply("r1", totals(7, 100, 3), totals(7, 100, 3)), *codex_reply("r2", totals(2, 200, 1), totals(9, 300, 4)))
    tools = usage.summarize(usage.refresh(), [root / "Game"])["tools"]
    assert tools["claude"] == [20, 40, 2000, 10, 2, 0]  # the streamed repeat of m1 adds nothing
    assert tools["codex"] == [9, 0, 300, 4, 2, 0]       # neither does the running total after each record
    assert usage.new_tokens(tools["claude"]) == 70


def test_a_forked_chats_copied_replies_count_once_for_the_original(home):
    root, write = home
    write("claude/p/old.jsonl", reply("m1", root / "Game", session="old"))
    write("claude/p/fork.jsonl", reply("m1", root / "Game", session="fork"), reply("m2", root / "Game", session="fork"))
    report = usage.summarize(usage.refresh(), [root / "Game"])
    assert {chat["session"]: chat["sums"][usage.CALLS] for chat in report["chats"]} == {"old": 1, "fork": 1}


def test_other_projects_count_unless_narrowed_and_limits_are_the_accounts(home):
    root, write = home
    write("claude/a/s1.jsonl", reply("m1", root / "Game"))
    write("claude/b/s2.jsonl", reply("m2", root / "Other", session="s2"))
    write("codex/archived_sessions/b.jsonl", meta("c1", root / "Other"), *codex_reply("r1", totals(1, 0, 1), totals(1, 0, 1), percent=61))
    data = usage.refresh()
    everything, project = (usage.summarize(data, [root / "Game"], project_only=only) for only in (False, True))
    assert everything["tools"]["claude"][usage.CALLS] == 2 and project["tools"]["claude"][usage.CALLS] == 1
    assert project["tools"]["codex"] == [0] * 6
    assert project["limits"]["codex"]["primary"]["used_percent"] == 61


def test_a_refresh_reads_only_what_is_new_and_a_deleted_file_leaves(home):
    root, write = home
    write("claude/p/s1.jsonl", reply("m1", root / "Game"))
    usage.refresh()
    path = write("claude/p/s1.jsonl", reply("m2", root / "Game"))
    assert usage.summarize(usage.refresh(), [])["tools"]["claude"][usage.CALLS] == 2
    path.unlink()
    write("claude/p/s3.jsonl", reply("m1", root / "Game", session="s3"))
    assert usage.summarize(usage.refresh(), [])["tools"]["claude"][usage.CALLS] == 1  # m1 is free to count again


def test_older_codex_files_without_records_use_the_running_total(home):
    root, write = home
    events = [event for total in (totals(5, 0, 1), totals(5, 0, 1), totals(9, 10, 2)) for event in codex_reply("", total, total)[1:]]
    write("codex/sessions/2026/12/26/a.jsonl", meta("c1", root / "Game"),
          {"type": "turn_context", "timestamp": stamp(), "payload": {"model": "gpt-6-luna"}}, *events)
    report = usage.summarize(usage.refresh(), [])
    assert report["tools"]["codex"] == [9, 0, 10, 2, 2, 0]
    assert report["chats"][0]["model"] == "gpt-6-luna"


def test_command_line_runs_are_one_row_and_subagents_join_their_chat(home):
    root, write = home
    write("codex/session_index.jsonl", {"id": "c1", "thread_name": "Road art"})
    write("codex/sessions/2026/12/26/main.jsonl", meta("c1", root / "Game"), *codex_reply("r1", totals(1, 0, 1), totals(1, 0, 1)))
    write("codex/sessions/2026/12/26/sub.jsonl", meta("c2", root / "Game", root="c1"), *codex_reply("r2", totals(4, 0, 1), totals(4, 0, 1)))
    for index in range(3):
        write(f"codex/sessions/2026/12/26/run{index}.jsonl", meta(f"x{index}", root / "Game", "codex_exec"),
              *codex_reply(f"x{index}", totals(1, 0, 0), totals(1, 0, 0)))
    chats = usage.summarize(usage.refresh(), [root / "Game"])["chats"]
    assert [(chat["title"], chat["runs"], usage.new_tokens(chat["sums"]), chat["subagent_tokens"]) for chat in chats] == [
        ("Road art", 0, 7, 5), (None, 3, 3, 0)]


def test_days_are_the_local_ones():
    local = datetime.now().astimezone().replace(hour=0, minute=5, second=0, microsecond=0)
    assert usage._day(local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")) == local.strftime("%Y-%m-%d")


def test_the_limit_lines_say_only_what_is_known():
    from dashboard import Dashboard

    page, now = Dashboard.__new__(Dashboard), time.time()
    codex = {"at": stamp(60), "primary": {"used_percent": 25.0, "window_minutes": 10080, "resets_at": now + 90000}}
    text, fraction = page.codex_limit(codex, now)
    assert text.startswith("Weekly limit  25% used") and fraction == 0.25
    codex["primary"]["resets_at"] = now - 5
    assert "has reset" in page.codex_limit(codex, now)[0]
    text, fraction = page.claude_limit({"at": stamp(60), "rateLimitType": "five_hour", "resetsAt": now + 600}, now)
    assert "5-hour limit reached" in text and fraction == 1.0
    assert page.claude_limit(None, now)[1] is None  # no share is known, so no bar is drawn
