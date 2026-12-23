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


@pytest.fixture(autouse=True)
def _private_patch_log(tmp_path, monkeypatch):
    """Patch commits made by tests are recorded in a throwaway file, never the broker's real .sessions."""
    monkeypatch.setattr(edit_owners, "PATCH_COMMITS", tmp_path / "patch-commits-default.jsonl")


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


# --- Staged deletions, path casing, -U0 patches, patch commits (commit.py, edit_owners.py) ----------------------------

def test_a_path_staged_as_deleted_stays_in_git_unless_untracked(repo, tmp_path):
    (repo / "local.json").write_text("{}", encoding="utf-8")
    tool = tmp_path / "Sub"
    tool.mkdir()
    git(tool, "init", "-b", "main")
    (tool / "x.py").write_text("", encoding="utf-8")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "sub")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tool), "tools/Sub")
    git(repo, "add", "local.json")
    git(repo, "commit", "-q", "-m", "track")
    git(repo, "rm", "-q", "--cached", "local.json", "tools/Sub")  # the user's staged deletions; files stay on disk
    (repo / "local.json").write_text("{1}", encoding="utf-8")
    result = commit.commit(repo, ["local.json", "tools/Sub"], "edit", me=None)
    assert result["committed"] and sorted(result["kept_tracked"]) == ["local.json", "tools/Sub"]
    assert "--untrack" in result["note"] and result["files"] == ["M\tlocal.json"]
    assert {"local.json", "tools/Sub"} <= set(git(repo, "ls-tree", "-r", "--name-only", "HEAD").split())
    result = commit.commit(repo, [], "drop them", untrack=["local.json", "tools/Sub"], me=None)
    assert result["committed"] and "kept_tracked" not in result
    tree = git(repo, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "local.json" not in tree and "tools/Sub" not in tree
    assert (repo / "local.json").is_file() and (repo / "tools" / "Sub" / "x.py").is_file()
    assert "local.json" not in git(repo, "ls-files").split()  # the shared index keeps the deletion


def test_a_path_in_another_case_commits_the_tracked_file(repo):
    (repo / "Assets" / "A.cs").write_text("class A { int changed; }\n", encoding="utf-8")
    result = commit.commit(repo, ["assets/a.cs"], "case", me=None)
    assert result["committed"] and result["case_resolved"] == {"assets/a.cs": "Assets/A.cs"}
    assert "changed" in git(repo, "show", "HEAD:Assets/A.cs")
    (repo / "Assets" / "A.cs").write_text("class A { int again; }\n", encoding="utf-8")
    assert commit.commit(repo, [str(repo / "ASSETS")], "folder", me=None)["committed"]


def test_a_zero_context_patch_applies(repo, tmp_path):
    log = _shared_file(repo)
    # A hunk in the middle of the file: git apply only takes a zero-context hunk there with --unidiff-zero.
    log.write_text(log.read_text(encoding="utf-8").replace("- filler 6\n", "- filler 6\n- MY entry mid\n"),
                   encoding="utf-8")
    full = subprocess.run(["git", "-C", str(repo), "diff", "-U0", "--", "LOG.md"], capture_output=True, text=True,
                          check=True).stdout
    hunks = full.split("\n@@")
    mine = hunks[0] + "".join("\n@@" + h for h in hunks[1:] if "MY entry" in h)
    patch = tmp_path / "mine0.patch"
    patch.write_text(mine if mine.endswith("\n") else mine + "\n", encoding="utf-8")
    result = commit.commit(repo, [], "my entry only, -U0", patch=patch, me=ME)
    committed = git(repo, "show", "HEAD:LOG.md")
    assert result["committed"] and "- filler 6\n- MY entry mid\n" in committed and "THEIR" not in committed
    assert "THEIR entry" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("context", ["-U3", "-U0"])
def test_single_lines_can_be_taken_out_of_a_patch(repo, tmp_path, context):
    log, other = repo / "LOG.md", repo / "OTHER.md"
    log.write_text("".join(f"- filler {number}\n" for number in range(20)), encoding="utf-8")
    other.write_text("one\n", encoding="utf-8")
    git(repo, "add", "LOG.md", "OTHER.md")
    git(repo, "commit", "-q", "-m", "log")
    both = (log.read_text(encoding="utf-8").replace("- filler 3\n", "- filler 3\n- MY entry\n- THEIR entry\n")
            .replace("- filler 12\n", "- THEIR 12\n").replace("- filler 18\n", "- filler 18\n- MY end\n"))
    log.write_text(both, encoding="utf-8")
    other.write_text("one\nTHEIR two\n", encoding="utf-8")
    full = subprocess.run(["git", "-C", str(repo), "diff", context], capture_output=True, text=True, check=True).stdout
    # Their added lines go, their replaced line becomes context; the hunk headers are left as git wrote them.
    mine = "".join(line for line in full.splitlines(keepends=True) if not line.startswith("+") or "THEIR" not in line)
    mine = mine.replace("\n-- filler 12\n", "\n - filler 12\n")
    patch = tmp_path / "mine.patch"
    patch.write_text(mine, encoding="utf-8")
    result = commit.commit(repo, [], "my lines", patch=patch, me=ME)
    assert result["files"] == ["M\tLOG.md"]  # OTHER.md had nothing of mine left in it
    assert [line for line in git(repo, "show", "--format=", "-U0", "HEAD").splitlines()
            if line[0] in "+-" and line[:3] not in ("+++", "---")] == ["+- MY entry", "+- MY end"]
    assert log.read_text(encoding="utf-8") == both  # their lines stay on disk, uncommitted
    patch.write_text(mine.replace("+- MY entry\n", "").replace("+- MY end\n", ""), encoding="utf-8")
    with pytest.raises(ValueError, match="no changes in the patch"):
        commit.commit(repo, [], "nothing", patch=patch, me=ME)


def test_a_patch_commit_keeps_the_other_chats_lines_protected(repo, tmp_path, monkeypatch):
    log = _shared_file(repo)
    monkeypatch.setattr(edit_owners, "PATCH_COMMITS", tmp_path / "patch-commits.jsonl")
    now = int(_time.time())
    rows = [{"time": now + 5, "session": "theirs12", "source": "claude", "file": str(log), "chat": THEM}]
    monkeypatch.setattr(edit_owners, "_edits", lambda: rows)
    full = subprocess.run(["git", "-C", str(repo), "diff", "--", "LOG.md"], capture_output=True, text=True,
                          check=True).stdout
    hunks = full.split("\n@@")
    patch = tmp_path / "mine.patch"
    patch.write_text(hunks[0] + "".join("\n@@" + h for h in hunks[1:] if "MY entry" in h) + "\n", encoding="utf-8")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{now + 10} +0000")  # the patch commit lands after their edit
    assert commit.commit(repo, [], "my hunk", patch=patch, me=ME)["committed"]
    with pytest.raises(RuntimeError, match="theirs12"):  # their leftover line is still theirs
        commit.commit(repo, ["LOG.md"], "whole file", me=ME)
    head = git(repo, "rev-parse", "HEAD")
    # The same patch commit made by them would have cleared their edit.
    assert edit_owners.foreign_edits(repo, ["LOG.md"], ME, patches={head: {"files": {"log.md"}, "chat": THEM}}) == []


def test_a_deleted_file_logged_in_another_case_finds_its_last_commit(repo, monkeypatch):
    now = int(_time.time())
    (repo / "Assets" / "Gone.cs").write_text("class Gone {}\n", encoding="utf-8")
    git(repo, "add", "-A")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{now + 10} +0000")
    git(repo, "commit", "-q", "-m", "gone")
    (repo / "Assets" / "Gone.cs").unlink()
    rows = [{"time": now + 5, "file": str(repo / "assets" / "gone.cs"), "chat": THEM}]
    assert edit_owners.foreign_edits(repo, ["Assets"], ME, edits=rows, patches={}) == []


# --- Shell edit attribution (shell_edits.py) ---------------------------------------------------------------------------

@pytest.fixture
def shell_log(tmp_path, monkeypatch):
    import compile_status

    monkeypatch.setattr(compile_status, "EDITS", tmp_path / "edits.jsonl")
    monkeypatch.setattr(shell_edits, "STAMPS", tmp_path / "shell")
    return compile_status


def test_parallel_shell_calls_keep_their_own_stamps(repo, shell_log):
    now = _time.time()
    shell_edits.before("s1", now=now - 100, tool_use_id="early")
    shell_edits.before("s1", now=now, tool_use_id="late")  # a parallel call doesn't overwrite the first stamp
    (repo / "mid.txt").write_text("written between the two starts", encoding="utf-8")
    os.utime(repo / "mid.txt", (now - 50, now - 50))
    assert shell_edits.after("s1", "claude", repo, ME, tool_use_id="late") == []
    assert [p.name for p in shell_edits.after("s1", "claude", repo, ME, tool_use_id="early")] == ["mid.txt"]


def test_looking_for_shell_edits_never_takes_the_index_lock(repo):
    import shell_edits

    tracked = repo / "Assets" / "A.cs"
    index = repo / ".git" / "index"
    os.utime(tracked, (1_000_000_000, 1_000_000_000))  # stale file times: a plain `git status` rewrites the index
    before = index.read_bytes()
    shell_edits.changed_since(repo, 0)
    assert index.read_bytes() == before
    plain = {key: value for key, value in os.environ.items() if key != "GIT_OPTIONAL_LOCKS"}
    subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], env=plain, check=True, capture_output=True)
    assert index.read_bytes() != before  # the case is real: without the setting git takes the lock and writes


def test_a_shell_call_without_its_stamp_records_nothing(repo, shell_log):
    shell_edits.before("s2", tool_use_id="other")
    (repo / "new.txt").write_text("x", encoding="utf-8")
    assert shell_edits.after("s2", "claude", repo, ME, tool_use_id="mine", wait=0) == []
    shell_edits.before("s2")
    assert [p.name for p in shell_edits.after("s2", "claude", repo, ME)] == ["new.txt"]
    assert shell_edits.after("s2", "claude", repo, ME, wait=0) == []  # a stamp is used once


def test_unity_churn_is_never_attributed(repo, shell_log):
    shell_edits.before("s3", tool_use_id="t")
    for relative in ("Assets/A.cs.meta", "Library/x.txt", "ProjectSettings/p.asset", "Packages/packages-lock.json",
                     "Temp/t.txt", "Logs/l.log", "UserSettings/u.asset", "Assets/Mine.cs"):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text("x", encoding="utf-8")
    assert [p.name for p in shell_edits.after("s3", "claude", repo, ME, tool_use_id="t")] == ["Mine.cs"]


def test_many_shell_edits_are_written_under_one_lock(repo, shell_log, monkeypatch):
    locks = []

    class Counted(shell_log._EditLogLock):
        def __enter__(self):
            locks.append(1)
            return super().__enter__()

    monkeypatch.setattr(shell_log, "_EditLogLock", Counted)
    shell_edits.before("many")
    for number in range(300):
        (repo / f"{number}.txt").write_text("x", encoding="utf-8")
    assert len(shell_edits.after("many", "claude", repo, ME)) == 300
    assert len(shell_log.EDITS.read_text(encoding="utf-8").splitlines()) == 300 and len(locks) == 1
    assert not list(shell_edits.STAMPS.glob("*.json"))


def test_git_only_gets_the_time_the_hook_has_left(repo, shell_log, monkeypatch):
    given = []
    monkeypatch.setattr(shell_edits, "changed_since", lambda root, since, timeout: given.append(timeout) or [])
    shell_edits.before("late")
    shell_edits.after("late", "claude", repo, ME, deadline=_time.time() + 5)
    assert 2 < given[0] <= 5 - shell_edits.RECORD_SECONDS
    import psutil

    assert shell_edits.hook_deadline() == psutil.Process().create_time() + shell_edits.HOOK_SECONDS
    timeouts = {item["timeout"] for entry in install._session_hooks()["PostToolUse"] for item in entry["hooks"]}
    assert min(timeouts) > shell_edits.HOOK_SECONDS


def _slow_git(*_, **__):
    raise subprocess.TimeoutExpired("git", 1)


def test_a_command_whose_edits_are_unknown_is_warned_about(repo, shell_log, monkeypatch):
    shell_edits.before("theirs56")
    (repo / "Assets" / "A.cs").write_text("class Theirs {}\n", encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(shell_edits, "changed_since", _slow_git)
        assert shell_edits.after("theirs56", "claude", repo, THEM) == []
    assert not list(shell_edits.STAMPS.glob("*.json"))
    old = repo / "old.txt"
    old.write_text("x", encoding="utf-8")
    os.utime(old, (1_000_000_000, 1_000_000_000))  # untouched since long before their command
    names = ["Assets/A.cs", "old.txt"]
    for warned in (commit.commit(repo, names, "dry", dry_run=True, me=ME), commit.commit(repo, names, "mine", me=ME)):
        assert len(warned["unknown_edits"]) == 1 and "theirs56" in warned["unknown_edits"][0]
        assert "Assets/A.cs" in warned["unknown_edits"][0] and "old.txt" not in warned["unknown_edits"][0]
    rows = [json.loads(line) for line in shell_log.EDITS.read_text(encoding="utf-8").splitlines()]
    head = git(repo, "rev-parse", "HEAD")
    assert edit_owners.unknown_edits(repo, ["Assets/A.cs"], THEM, head + "~1", rows)[:1] == []  # their own command
    monkeypatch.setattr(edit_owners, "_git_lines", lambda *_: ["\x01abc " + str(_time.time() + 9), "Assets/A.cs"])
    assert edit_owners.unknown_edits(repo, ["Assets/A.cs"], ME, head, rows) == []  # committed whole since


def test_a_hook_killed_while_recording_leaves_its_mark(repo, shell_log, monkeypatch):
    def killed(*_, **__):
        raise KeyboardInterrupt

    shell_edits.before("theirs78")
    (repo / "Assets" / "A.cs").write_text("class Theirs {}\n", encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(shell_edits, "changed_since", killed)
        with pytest.raises(KeyboardInterrupt):
            shell_edits.after("theirs78", "claude", repo, THEM)
    assert "theirs78" in commit.commit(repo, ["Assets/A.cs"], "dry", dry_run=True, me=ME)["unknown_edits"][0]
    shell_edits.before("next", now=_time.time() + 120)  # a later command's hook moves the mark into the log
    assert [row["session"] for row in edit_owners._edits()] == ["theirs78"] and shell_edits.unfinished() == []


def test_edits_are_written_before_the_log_is_trimmed(tmp_path, shell_log, monkeypatch):
    seen = []
    monkeypatch.setattr(shell_log, "MAX_EDIT_LOG", 10)
    monkeypatch.setattr(shell_log, "TRIM_MARK", tmp_path / "trimmed")
    monkeypatch.setattr(shell_log, "_trim", lambda deadline: seen.append(shell_log.EDITS.read_text(encoding="utf-8")))
    shell_log.record_edit("s", "claude", tmp_path, "a.txt", ME)
    assert "a.txt" in seen[0]
    shell_log.record_edit("s", "claude", tmp_path, "b.txt", ME, deadline=_time.time())  # no time left to trim
    assert len(seen) == 1 and "b.txt" in shell_log.EDITS.read_text(encoding="utf-8")


def test_a_trim_keeps_rows_written_meanwhile_and_recent_unknown_ones(tmp_path, shell_log, monkeypatch):
    now = _time.time()
    monkeypatch.setattr(shell_log, "TRIM_MARK", tmp_path / "trimmed")
    monkeypatch.setattr(shell_log, "KEEP_NEWEST", 1)
    rows = [{"unknown": True, "time": now - 9 * 86400, "session": "old", "chat": THEM},
            {"unknown": True, "time": now - 60, "session": "recent", "chat": THEM}, {"session": "newest"}]
    shell_log.EDITS.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    needed = shell_log._still_needed

    def meanwhile(older, deadline):
        with shell_log.EDITS.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"session": "meanwhile"}) + "\n")
        return needed(older, deadline)

    monkeypatch.setattr(shell_log, "_still_needed", meanwhile)
    shell_log._trim(now + 5)
    assert [row["session"] for row in edit_owners._edits()] == ["recent", "newest", "meanwhile"]


def test_overlapping_shell_commands_only_warn(repo, monkeypatch):
    log = _shared_file(repo)
    now = _time.time() + 5
    mine = {"time": now + 4, "since": now, "file": str(log), "chat": ME, "via": "shell"}
    theirs = {"time": now + 3, "since": now + 1, "session": "theirs34", "file": str(log), "chat": THEM, "via": "shell"}
    monkeypatch.setattr(edit_owners, "_edits", lambda: [theirs, mine])
    result = commit.commit(repo, ["LOG.md"], "overlap", me=ME)
    assert result["committed"] and "theirs34" in result["ambiguous_edits"][0]
    later = dict(theirs, since=now + 20, time=now + 21)  # their command ran after mine: theirs alone
    (repo / "LOG.md").write_text("changed again\n", encoding="utf-8")
    monkeypatch.setattr(edit_owners, "_edits", lambda: [theirs, mine, later])
    with pytest.raises(RuntimeError, match="theirs34"):
        commit.commit(repo, ["LOG.md"], "not this time", me=ME)



def test_a_long_command_does_not_claim_another_chats_shorter_script(repo, shell_log):
    import json as _json

    now = _time.time()
    shell_edits.before("long", now=now - 100, tool_use_id="test-run")  # my long test run starts
    (repo / "theirs.md").write_text("their script's edit", encoding="utf-8")
    (repo / "mine.txt").write_text("my run's output", encoding="utf-8")
    row = {"time": now - 10, "since": now - 20, "file": str(repo / "theirs.md"), "chat": THEM, "via": "shell"}
    shell_log.EDITS.write_text(_json.dumps(row) + "\n", encoding="utf-8")  # their whole command ran inside mine
    assert [p.name for p in shell_edits.after("long", "claude", repo, ME, tool_use_id="test-run")] == ["mine.txt"]


def test_a_deletion_staged_under_a_named_folder_is_refused(repo):
    (repo / "Docs").mkdir()
    (repo / "Docs" / "a.md").write_text("a", encoding="utf-8")
    (repo / "Docs" / "b.md").write_text("b", encoding="utf-8")
    git(repo, "add", "Docs")
    git(repo, "commit", "-q", "-m", "docs")
    git(repo, "rm", "-q", "--cached", "Docs/b.md")  # another chat's staged removal under my folder
    (repo / "Docs" / "a.md").write_text("mine", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Docs/b.md"):
        commit.commit(repo, ["Docs"], "my docs", me=None)
    assert "Docs/b.md" not in git(repo, "ls-files").split()  # their staged deletion is untouched
    result = commit.commit(repo, ["Docs/a.md", "Docs/b.md"], "named", me=None)
    assert result["committed"] and result["kept_tracked"] == ["Docs/b.md"]
    assert "Docs/b.md" in git(repo, "ls-tree", "-r", "--name-only", "HEAD").split()


def test_a_staged_deletion_gone_from_disk_is_committed(repo):
    git(repo, "rm", "-q", "Assets/A.cs")
    result = commit.commit(repo, ["Assets/A.cs"], "gone", me=None)
    assert result["files"] == ["D\tAssets/A.cs"] and "kept_tracked" not in result


def test_staged_deletion_can_be_set_to_refuse(repo, monkeypatch):
    monkeypatch.setitem(broker_state.PROJECT, "commit", {"staged_deletion": "refuse"})
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "-q", "--cached", "Assets/A.cs")
    with pytest.raises(RuntimeError, match="--untrack"):
        commit.commit(repo, ["Assets/A.cs"], "edit", me=None)
    assert git(repo, "rev-parse", "HEAD") == head
    # Naming the folder and untracking the file inside it is explicit enough (absolute, as the command line passes it).
    result = commit.commit(repo, ["Assets"], "drop", untrack=[str(repo / "Assets" / "A.cs")], me=None)
    assert result["files"] == ["D\tAssets/A.cs"] and (repo / "Assets" / "A.cs").is_file()
    monkeypatch.setitem(broker_state.PROJECT, "commit", {"staged_deletion": "ask"})
    with pytest.raises(ValueError, match="keep, refuse"):
        commit.commit(repo, ["Assets/A.cs"], "typo", me=None)


def _commit_with_a_busy_index(repo, monkeypatch, *names):
    """A commit whose shared index refresh fails, as when another git command holds index.lock."""
    lock = repo / ".git" / "index.lock"
    lock.touch()
    with monkeypatch.context() as patched:
        patched.setattr(commit.time, "sleep", lambda _: None)
        result = commit.commit(repo, list(names), "add", me=ME)
    lock.unlink()
    assert result["committed"] and "warning" in result


@pytest.mark.parametrize("choice", commit.STAGED_DELETION_CHOICES)
def test_a_failed_index_refresh_is_redone_by_the_next_commit(repo, monkeypatch, choice):
    monkeypatch.setitem(broker_state.PROJECT, "commit", {"staged_deletion": choice})
    name = "Assets/n\u00e9w [1].txt"
    (repo / name).write_text("1", encoding="utf-8")
    _commit_with_a_busy_index(repo, monkeypatch, name)
    assert git(repo, "diff", "--cached", "--name-status").startswith("D")  # what used to become a removal
    (repo / "Assets" / "A.cs").write_text("class B {}\n", encoding="utf-8")
    assert commit.commit(repo, ["Assets"], "dry", dry_run=True, me=ME)["files"] == ["M\tAssets/A.cs"]
    assert commit.commit(repo, ["Assets"], "edit", me=ME)["files"] == ["M\tAssets/A.cs"]
    assert git(repo, "status", "--porcelain") == ""
    assert not (repo / ".git" / "worktree-broker-refresh.json").exists()


def test_redoing_a_refresh_leaves_what_was_staged_since(repo, monkeypatch):
    for name in ("one.txt", "two.txt"):
        (repo / name).write_text("1", encoding="utf-8")
    _commit_with_a_busy_index(repo, monkeypatch, "one.txt", "two.txt")
    (repo / "one.txt").write_text("2", encoding="utf-8")
    git(repo, "add", "one.txt")  # another chat stages its edit before the next commit
    (repo / "Assets" / "A.cs").write_text("class B {}\n", encoding="utf-8")
    assert commit.commit(repo, ["Assets/A.cs"], "edit", me=ME)["committed"]
    assert git(repo, "status", "--porcelain") == "M  one.txt"


def test_commit_paths_passes_untrack_on():
    import inspect

    import broker

    assert "untrack" in broker.commit_tools()[0].inputSchema["properties"]
    assert inspect.getsource(broker).count('arguments.get("untrack", ())') == 2


# --- Large commits (commit.py, edit_owners.py) ------------------------------------------------------------------------

def test_more_paths_than_a_command_line_holds(repo, tmp_path, monkeypatch, capsys):
    names = [f"Assets/Set{number % 9}/{'long' * 12} {number}.txt" for number in range(700)]
    assert sum(map(len, names)) > 32_767
    for number in range(9):
        (repo / "Assets" / f"Set{number}").mkdir()
    for name in names:
        (repo / name).write_text("1", encoding="utf-8")
    listed = tmp_path / "paths.txt"
    listed.write_text("\n".join(names), encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["commit.py", "-m", "add", "--paths-from", str(listed)])
    commit.main()
    assert len(json.loads(capsys.readouterr().out)["files"]) == 700
    for name in names[:300]:
        (repo / name).unlink()
    (repo / names[-1]).write_text("2", encoding="utf-8")
    calls, real = [], commit._git
    monkeypatch.setattr(commit, "_git", lambda *args, **kwargs: calls.append(args[1:3]) or real(*args, **kwargs))
    result = commit.commit(repo, [*names, "Assets/never-existed.txt"], "change", me=ME)
    assert sorted({line[0] for line in result["files"]}) == ["D", "M"] and len(result["files"]) == 301
    assert "still_changed" not in result and "warning" not in result
    assert len(calls) < 40, calls  # not one git run per path
    result = commit.commit(repo, [], "drop", untrack=names[300:], me=ME)
    assert len(result["files"]) == 400 and (repo / names[-1]).is_file()
    git(repo, "reset", "-q")
    assert len(commit._changed(repo, names[300:] * 2)) == 400  # the look at everything, for more than one batch


@pytest.mark.parametrize("file_logs", [0, 25])
def test_one_log_for_many_files_finds_the_same_edits(repo, monkeypatch, file_logs):
    monkeypatch.setattr(edit_owners, "FILE_LOGS", file_logs)
    for name in ("cleared", "patched", "open"):
        (repo / "Assets" / f"{name}.txt").write_text("x", encoding="utf-8")
    now = _time.time()
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(now) + 10} +0000")
    git(repo, "add", "Assets/cleared.txt")
    git(repo, "commit", "-q", "-m", "whole file")
    git(repo, "add", "Assets/patched.txt")
    git(repo, "commit", "-q", "-m", "a patch")
    patches = {git(repo, "rev-parse", "HEAD"): {"files": {"assets/patched.txt"}, "chat": ME}}
    rows = [{"time": now, "file": str(repo / "Assets" / f"{name}.txt"), "chat": THEM}
            for name in ("cleared", "patched", "open")]
    found = edit_owners.foreign_edits(repo, ["Assets"], ME, edits=rows, patches=patches)
    assert [item["file"] for item in found] == ["Assets/open.txt", "Assets/patched.txt"]


def test_the_guard_stays_fast_with_many_paths_and_a_long_log(repo):
    paths = [f"Assets/Mine/{number}.txt" for number in range(300)]
    rows = [{"time": 1.0, "file": str(repo / "Assets" / "Theirs" / f"{number}.txt"), "chat": THEM}
            for number in range(5000)]
    started = _time.perf_counter()
    assert edit_owners.foreign_edits(repo, paths, ME, edits=rows, patches={}) == []
    assert _time.perf_counter() - started < 20  # comparing every pair took over 100 s


# --- install.py claude-hooks keeps other hooks ------------------------------------------------------------------------

def test_claude_hooks_replace_only_this_brokers_and_stale_items(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    other = tmp_path / "OtherBroker" / "session_hook.py"
    other.parent.mkdir()
    other.write_text("", encoding="utf-8")
    ours = f"\"python\" \"{(install.HERE / 'session_hook.py').as_posix()}\" --source claude"
    entry = {"matcher": "x", "hooks": [{"type": "command", "command": "notify.exe"},
                                      {"type": "command", "command": f"python \"{other.as_posix()}\""},
                                      {"type": "command", "command": "python C:/Gone/Broker/session_hook.py"},
                                      {"type": "command", "command": ours}]}
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [entry]}}), encoding="utf-8")
    install.claude_hooks(write=True)
    stop = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]["Stop"]
    assert stop[0] == {"matcher": "x", "hooks": entry["hooks"][:2]}  # the user's hook and a live other copy stay
    assert len(stop) == 2 and "session_hook.py" in stop[1]["hooks"][0]["command"]


# --- The edit log trim (compile_status.py) ----------------------------------------------------------------------------

def test_the_edit_log_trim_keeps_rows_the_guard_needs(repo, tmp_path, monkeypatch):
    import compile_status

    monkeypatch.setattr(compile_status, "EDITS", tmp_path / "edits.jsonl")
    monkeypatch.setattr(compile_status, "TRIM_MARK", tmp_path / "edits.trimmed")
    monkeypatch.setattr(compile_status, "MAX_EDIT_LOG", 100)
    monkeypatch.setattr(compile_status, "KEEP_NEWEST", 1)
    monkeypatch.setattr(edit_owners, "PATCH_COMMITS", tmp_path / "patch-commits.jsonl")
    now = _time.time()
    old = [{"time": now - 3600, "file": str(repo / "Assets" / "A.cs"), "chat": THEM, "worktree": str(repo)},  # committed
           {"time": now + 60, "file": str(repo / "Assets" / "B.cs"), "chat": THEM, "worktree": str(repo)},  # still open
           {"time": now - 3600, "file": str(repo / "Assets" / "C.cs"), "worktree": str(repo)}]  # no chat
    compile_status.EDITS.write_text("".join(json.dumps(row) + "\n" for row in old) + "{\"newest\": 1}\n",
                                    encoding="utf-8")
    compile_status.record_edit("s", "claude", repo, repo / "Assets" / "D.cs", ME)
    rows = [json.loads(line) for line in compile_status.EDITS.read_text(encoding="utf-8").splitlines()]
    assert [row.get("file", "").rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for row in rows] == ["B.cs", "D.cs"]
