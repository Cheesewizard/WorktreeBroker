"""install.py, the default routes and commit.py --untrack, on throwaway folders and repos (never the real ones).
Run: python -m pytest tools/WorktreeBroker"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import broker_state
import commit
import install

IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True,
                          env=dict(os.environ, **IDENTITY), creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    main = tmp_path / "Game"
    (main / "Assets").mkdir(parents=True)
    git(main, "init", "-b", "dev")
    git(main, "config", "core.autocrlf", "false")
    (main / "Assets" / "A.cs").write_text("class A {}\n", encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "init")
    return main


def test_default_routes_follow_the_checkout(repo, monkeypatch):
    broker = repo / "tools" / "Broker"
    broker.mkdir(parents=True)
    monkeypatch.setattr(broker_state, "HERE", broker)
    monkeypatch.setattr(broker_state, "_DEFAULT_ROUTES", None)
    main = broker_state.main_route()
    assert Path(main["worktree"]) == repo.resolve()
    assert main["development_branch"] == "dev" and main["default"]


def test_default_routes_from_a_submodule_name_the_superproject(repo, tmp_path, monkeypatch):
    tool = tmp_path / "BrokerRepo"
    tool.mkdir()
    git(tool, "init", "-b", "main")
    (tool / "broker.py").write_text("", encoding="utf-8")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "broker")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tool), "tools/Broker")
    monkeypatch.setattr(broker_state, "HERE", repo / "tools" / "Broker")
    monkeypatch.setattr(broker_state, "_DEFAULT_ROUTES", None)
    main = broker_state.main_route()
    assert Path(main["worktree"]) == repo.resolve() and main["development_branch"] == "dev"


def test_default_routes_outside_git_say_what_to_do(tmp_path, monkeypatch):
    monkeypatch.setattr(broker_state, "HERE", tmp_path)
    monkeypatch.setattr(broker_state, "_DEFAULT_ROUTES", None)
    with pytest.raises(RuntimeError, match="install.py config"):
        broker_state.routes()


def test_config_writes_once(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "HERE", tmp_path)
    monkeypatch.setattr(broker_state, "default_routes",
                        lambda: [{"name": "main", "worktree": "C:/x", "development_branch": "dev", "default": True}])
    install.config()
    routes = json.loads((tmp_path / "routes.json").read_text(encoding="utf-8"))
    assert routes == [{"name": "main", "worktree": "C:/x", "development_branch": "dev"}]
    (tmp_path / "project.json").write_text('{"name": "Mine"}', encoding="utf-8")
    install.config()
    assert json.loads((tmp_path / "project.json").read_text(encoding="utf-8")) == {"name": "Mine"}


def test_claude_replaces_only_the_brokers_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "HERE", tmp_path / "broker")
    monkeypatch.setattr(install, "_state", lambda: (tmp_path, "unity_broker", "unityMCP"))
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"},
                                                                    "unity_broker": {"command": "old"}}}), encoding="utf-8")
    other_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "lint.py"}]}
    old_block = {"matcher": "mcp__unityMCP__.*", "hooks": [{"type": "command", "command": "python block_direct_unity.py"}]}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": []}, "hooks": {"PreToolUse": [other_hook, old_block]}}), encoding="utf-8")
    install.claude()
    install.claude()  # running it twice must not duplicate anything
    mcp = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert mcp["other"] == {"command": "x"}
    assert mcp["unity_broker"] == {"command": str(install.PYTHON), "args": [str(tmp_path / "broker" / "broker.py")]}
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre = settings["hooks"]["PreToolUse"]
    assert settings["permissions"] == {"allow": []} and pre[0] == other_hook and len(pre) == 2
    assert install.PYTHON.as_posix() in pre[1]["hooks"][0]["command"]


def test_claude_hooks_merge_keeps_other_hooks(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    mine = {"hooks": [{"type": "command", "command": "notify.exe"}]}
    old = {"hooks": [{"type": "command", "command": "python old/session_hook.py --source claude"}]}
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [mine, old]}}), encoding="utf-8")
    install.claude_hooks(write=True)
    hooks = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    assert hooks["Stop"][0] == mine and len(hooks["Stop"]) == 2
    assert set(hooks) == {*install.HOOK_EVENTS, "PostToolUse", "PreToolUse"}
    assert (tmp_path / ".claude" / "settings.json.bak").is_file()


def test_untrack_keeps_the_file_and_the_shared_index(repo):
    (repo / "routes.json").write_text("[]", encoding="utf-8")
    (repo / "other.txt").write_text("someone else's", encoding="utf-8")
    git(repo, "add", "routes.json", "other.txt")
    git(repo, "commit", "-q", "-m", "track")
    (repo / "other.txt").write_text("staged by another chat", encoding="utf-8")
    git(repo, "add", "other.txt")
    result = commit.commit(repo, [], "untrack routes", untrack=[str(repo / "routes.json")])
    assert result["committed"]
    assert (repo / "routes.json").is_file()
    assert "routes.json" not in git(repo, "ls-tree", "--name-only", "HEAD").split()
    assert git(repo, "diff", "--cached", "--name-only") == "other.txt"  # the other chat's staging is untouched
    assert "routes.json" not in git(repo, "ls-files").split()


# --- Other chats' edits (edit_owners.py) and --patch -----------------------------------------------------------------

import time as _time

import edit_owners

ME, THEM = {"pid": 10, "started": 100.0}, {"pid": 20, "started": 200.0}


def _shared_file(repo):
    log = repo / "LOG.md"
    log.write_text("# Log\n\n- old entry\n" + "".join(f"- filler {n}\n" for n in range(12)), encoding="utf-8")
    git(repo, "add", "LOG.md")
    git(repo, "commit", "-q", "-m", "log")
    text = log.read_text(encoding="utf-8")
    log.write_text(text.replace("# Log\n", "# Log\n\n- THEIR entry\n") + "- MY entry\n", encoding="utf-8")
    return log


def test_a_file_another_chat_edited_is_refused_and_named(repo, monkeypatch):
    log = _shared_file(repo)
    monkeypatch.setattr(edit_owners, "_edits", lambda: [
        {"time": _time.time() + 5, "session": "abcdef123456", "source": "claude", "file": str(log), "chat": THEM}])
    with pytest.raises(RuntimeError, match="abcdef12"):
        commit.commit(repo, ["LOG.md"], "mine", me=ME)
    assert "THEIR" not in git(repo, "show", "HEAD:LOG.md")
    result = commit.commit(repo, ["LOG.md"], "both, deliberately", include_others=True, me=ME)
    assert result["committed"] and result["included_others"]


def test_own_edits_old_records_and_terminal_commits_pass(repo, monkeypatch):
    log = _shared_file(repo)
    rows = [{"time": _time.time() + 5, "file": str(log), "chat": ME},
            {"time": _time.time() + 5, "file": str(log)},  # recorded before chats were tracked: unknown, not foreign
            {"time": 1.0, "file": str(log), "chat": THEM}]  # before the file's last commit: already committed
    monkeypatch.setattr(edit_owners, "_edits", lambda: rows)
    assert edit_owners.foreign_edits(repo, ["LOG.md"], ME) == []
    rows.append({"time": _time.time() + 5, "file": str(log), "chat": THEM})
    assert edit_owners.foreign_edits(repo, ["."], ME)  # a folder covers the files inside it
    assert edit_owners.foreign_edits(repo, ["LOG.md"], None) == []  # the owner's terminal


def test_a_patch_commits_only_my_hunk(repo, tmp_path):
    log = _shared_file(repo)
    full = subprocess.run(["git", "-C", str(repo), "diff", "--", "LOG.md"], capture_output=True, text=True,
                          check=True).stdout
    hunks = full.split("\n@@")
    mine = hunks[0] + "".join("\n@@" + h for h in hunks[1:] if "MY entry" in h)
    if not mine.endswith("\n"):
        mine += "\n"
    patch = tmp_path / "mine.patch"
    patch.write_text(mine, encoding="utf-8")
    result = commit.commit(repo, [], "my entry only", patch=patch, me=ME)
    assert result["committed"] and result["left_uncommitted"] == ["LOG.md"]
    committed = git(repo, "show", "HEAD:LOG.md")
    assert "MY entry" in committed and "THEIR" not in committed
    assert "THEIR entry" in log.read_text(encoding="utf-8")  # still on disk for the other chat


def test_the_skill_is_installed_into_the_project(tmp_path):
    install.install_skill(tmp_path)
    skill = (tmp_path / ".claude" / "skills" / "worktree-broker" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: worktree-broker\n")


def test_the_skill_installs_for_codex_too(tmp_path):
    install.install_skill(tmp_path / ".codex", "skills")
    assert (tmp_path / ".codex" / "skills" / "worktree-broker" / "SKILL.md").is_file()


def test_every_broker_route_sends_the_core_rules():
    import broker

    assert "commit_paths" in broker.INSTRUCTIONS and len(broker.INSTRUCTIONS) < 2000
    source = Path(broker.__file__).read_text(encoding="utf-8")
    assert source.count("instructions=INSTRUCTIONS") == 3


# --- Shell edits and interrupted turns (shell_edits.py) --------------------------------------------------------------

import shell_edits


def test_a_shell_commands_edits_are_recorded_as_this_chats(repo, tmp_path, monkeypatch):
    import compile_status

    monkeypatch.setattr(compile_status, "EDITS", tmp_path / "edits.jsonl")
    monkeypatch.setattr(shell_edits, "STAMPS", tmp_path / "shell")
    (repo / "old.txt").write_text("changed before the command", encoding="utf-8")
    import os as _os
    _os.utime(repo / "old.txt", (1, 1))
    shell_edits.before("s1")
    (repo / "Assets" / "A.cs").write_text("class A { int x; }\n", encoding="utf-8")
    (repo / "theirs.md").write_text("another chat's Write", encoding="utf-8")
    compile_status.record_edit("s2", "claude", repo, (repo / "theirs.md").resolve(), THEM)
    mine = shell_edits.after("s1", "claude", repo, ME)
    assert [p.name for p in mine] == ["A.cs"]  # not the older change, not the other chat's file
    rows = [json.loads(line) for line in compile_status.EDITS.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["via"] == "shell" and rows[-1]["chat"] == ME
    monkeypatch.setattr(edit_owners, "_edits", lambda: rows)
    assert "shell command" in edit_owners.describe(edit_owners.foreign_edits(repo, ["Assets"], THEM))[0]


def _transcript(tmp_path, *entries):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def test_an_esc_interrupt_is_seen_and_a_mid_turn_message_is_not(tmp_path):
    tool_result = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}
    assert shell_edits.was_interrupted(_transcript(tmp_path, _user("do it"), tool_result,
                                                   _user("[Request interrupted by user for tool use]")))
    assert shell_edits.was_interrupted(_transcript(tmp_path, _user("[Request interrupted by user]"), _user("next")))
    assert not shell_edits.was_interrupted(_transcript(tmp_path, _user("do it"), tool_result, _user("also this")))
    assert not shell_edits.was_interrupted(tmp_path / "missing.jsonl")
