"""A Unity project in a subfolder of its repository (project.json `project_path`): git paths start at the checkout's top,
Unity's at the project. On a throwaway repository with a server folder beside the game. No Unity."""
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
import build_stamp
import builds
import code_swap
import compile_status
import install
import integrate
import live_reload_tool
import shell_edits
import verify
import worktree_sync

GAME = "client/MyGame"
NOW = int(time.time())
START, END = NOW - 1000, NOW - 800
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
           GIT_COMMITTER_EMAIL="t@example.com", GIT_COMMITTER_DATE=f"{NOW - 9000} +0000")


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, env=ENV, text=True).stdout.strip()


def write(root, name, text="x\n", at=NOW - 9000):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    os.utime(path, (at, at))
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """The main checkout, with a worktree of it in tmp_path / "feature"."""
    root = (tmp_path / "main").resolve()
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "core.autocrlf", "false")
    write(root, ".gitignore", "Library/\nBuilds/\n")
    write(root, "server/Program.cs", "class Program {}\n")
    write(root, f"{GAME}/ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.4.0f1\n")
    write(root, f"{GAME}/Packages/manifest.json", "{}\n")
    write(root, f"{GAME}/Assets/Game/Core/Core.asmdef", json.dumps({"name": "Game.Core"}))
    write(root, f"{GAME}/Assets/Game/Core/Alpha.cs", "class Alpha {}\n")
    write(root, f"{GAME}/Assets/Game/Art/rock.png")
    write(root, f"{GAME}/Assets/Game/Ui/Main.uss", "a {}\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    git(root, "worktree", "add", "-q", "-b", "feature", str(tmp_path / "feature"))
    route = {"name": "main", "kind": "editor", "worktree": str(root), "development_branch": "main"}
    monkeypatch.setattr(broker_state, "REPOSITORY", root)
    monkeypatch.setattr(broker_state, "PROJECT_PATH", GAME)
    monkeypatch.setattr(broker_state, "routes", lambda: [dict(route)])
    monkeypatch.setattr(broker, "configured_routes", lambda: [dict(route)])
    monkeypatch.setattr(broker, "worktrees", lambda: [{"path": str(root)}, {"path": str(tmp_path / "feature")}])
    return root


def test_the_setting_is_checked_and_takes_the_folders_own_spelling(repo):
    read = lambda value: broker_state._project_path(value, repo)
    assert read(None) == read("") == read(".") == ""
    assert read(GAME) == read("client\\MyGame\\") == read("CLIENT/mygame") == GAME
    assert read("not/there") == "not/there"  # load_route names it
    for wrong in ("../other", "C:/Game", "/Game", 5):
        with pytest.raises(RuntimeError, match="project_path"):
            read(wrong)


def test_a_path_may_start_at_either_root(repo, monkeypatch):
    full = f"{GAME}/Assets/A.cs"
    assert broker_state.checkout_path("Assets/A.cs") == broker_state.checkout_path(full) == full
    assert broker_state.checkout_path("server/Program.cs") == "server/Program.cs"
    assert broker_state.in_project(full) == "Assets/A.cs" and broker_state.in_project("server/a") == "server/a"
    monkeypatch.setattr(broker_state, "PROJECT_PATH", "Assets")  # a project in a folder called Assets
    assert broker_state.checkout_path("Assets/Packages/p.cs") == "Assets/Packages/p.cs"
    assert broker_state.checkout_path("Assets/Scripts/A.cs") == "Assets/Assets/Scripts/A.cs"


def test_routes_load_for_the_main_checkout_a_worktree_and_from_inside_the_project(repo, tmp_path, monkeypatch):
    assert broker.load_route(repo)[0] == broker.load_route(repo / GAME)[0] == repo
    root, route = broker.load_route(tmp_path / "feature" / GAME / "Assets")
    assert root == (tmp_path / "feature").resolve() and route["kind"] == "source"
    editors = [{"id": "server", "status": "running", "path": str(repo / "Assets")},
               {"id": "game", "status": "running", "path": (repo / GAME / "Assets").as_posix()}]
    assert broker.matching_editor(repo, editors) == "game"
    monkeypatch.setattr(broker_state, "PROJECT_PATH", "")
    with pytest.raises(RuntimeError, match="set project_path"):
        broker.load_route(repo)


def test_snapshots_take_either_spelling_and_stay_inside_the_project(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(worktree_sync, "SYNC", tmp_path / "sync")
    feature = (tmp_path / "feature").resolve()
    write(feature, f"{GAME}/Assets/Game/Core/Alpha.cs", "class Alpha { int fresh; }\n")
    first = worktree_sync.publish(feature, ["Assets/Game"])
    second = worktree_sync.publish(feature, [f"{GAME}/Assets/Game"])
    assert first["files"] == second["files"] == [f"{GAME}/Assets/Game/Core/Alpha.cs"] and first["tree"] == second["tree"]
    seen = worktree_sync.preview(repo, first["id"], ["Assets/Game/Core/Alpha.cs"])
    assert seen["status"] == "ready"
    combined = Path(seen["directory"]) / "files" / GAME / "Assets/Game/Core/Alpha.cs"
    assert "fresh" in combined.read_text(encoding="utf-8")
    for outside in ("server/Program.cs", f"{GAME}/Library/x", "client", "Assets/../../../server/Program.cs"):
        with pytest.raises(ValueError):
            worktree_sync.publish(feature, [outside])


def test_integrate_takes_the_project_and_reload_finds_files_in_it(repo, tmp_path):
    feature = (tmp_path / "feature").resolve()
    write(feature, f"{GAME}/Assets/Game/Ui/Main.uss", "a { color: red }\n")
    write(feature, "server/Program.cs", "class Changed {}\n")  # not Unity's: left out unless extra_paths names it
    precious = write(repo, f"{GAME}/Library/ScriptAssemblies/Game.Core.dll")
    runs = tmp_path / "runs"
    manifest = integrate.integrate("all", "main", main=repo, runs=runs)
    assert manifest["changed_vs_base"] == [f"{GAME}/Assets/Game/Ui/Main.uss"]
    tree = integrate.integration_tree(manifest["id"], runs)
    assert (tree / GAME / "Library/ScriptAssemblies/Game.Core.dll").is_file()  # main's, linked
    for spelling in ("Assets/Game/Ui/Main.uss", f"{GAME}/Assets/Game/Ui/Main.uss"):
        asset, file = live_reload_tool.checked_style(tree, spelling)
        assert asset == "Assets/Game/Ui/Main.uss" and "red" in file.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="under Assets"):
        write(tree, "server/site.uss")
        live_reload_tool.checked_style(tree, "server/site.uss")
    integrate._remove_tree(runs / manifest["id"])
    assert precious.is_file()  # the link went, not what it points to


@pytest.fixture
def built(repo, monkeypatch):
    monkeypatch.setitem(broker_state.PROJECT, "code_swap", {"roots": ["Assets/Game"]})
    monkeypatch.setitem(broker_state.PROJECT, "builds", {})
    write(repo, f"{GAME}/Library/Bee/artifacts/1PDevDbg.dag/Game.Core.rsp",
          '-target:library\n-out:"x.dll"\n"Assets/Game/Core/Alpha.cs"\n')
    exe = write(repo, f"{GAME}/Builds/Players/20260101-000000-abcdef/Game.exe")
    write(exe.parent, "Game_Data/Managed/Game.Core.dll")
    record = {"id": "20260101-000000-abcdef", "ok": True, "development": True, "output": str(exe),
              "finished": END, "seconds": END - START}
    write(repo, f"{GAME}/Library/WorktreeBroker/builds/20260101-000000-abcdef.result.json", json.dumps(record))
    return record


def test_builds_and_the_queue_sit_in_the_unity_project(repo, built):
    assert builds.folder() == repo / GAME / "Library/WorktreeBroker/builds"
    assert builds.root() == repo / GAME / "Builds"
    with pytest.raises(ValueError, match="inside"):
        builds.request(str(repo / GAME / "Library/x/Game.exe"))


def test_what_changed_since_a_build_is_the_projects_and_named_from_the_top(repo, built):
    write(repo, "server/Program.cs", "class New {}\n", at=NOW)
    assert code_swap.changes(built) == {"code": [], "other": []}
    assert build_stamp.stamp(repo, built)["changed_since"] == 0
    code = write(repo, f"{GAME}/Assets/Game/Core/Alpha.cs", "class Alpha { int fresh; }\n", at=NOW)
    assert code_swap.changes(built) == {"code": [f"{GAME}/Assets/Game/Core/Alpha.cs"], "other": []}
    assert build_stamp.stamp(repo, built)["changed_files"] == [f"{GAME}/Assets/Game/Core/Alpha.cs"]
    assert code_swap.gate(True, None)["use_instead"].startswith("player_start")
    project = code_swap._project()
    assert code_swap._needs("Game.Core", code_swap._response_files()["Game.Core"], [code], code_swap._started(built), project)
    os.utime(code, (START - 500, START - 500))  # Unity's command names the same file: nothing to compile
    assert not code_swap._needs("Game.Core", code_swap._response_files()["Game.Core"], [code], code_swap._started(built), project)
    write(repo, f"{GAME}/Assets/Game/Art/rock.png", "new\n", at=NOW)
    assert code_swap.changes(built)["other"] == [f"{GAME}/Assets/Game/Art/rock.png"]
    assert code_swap.gate(True, None) is None


def test_a_worktrees_code_is_compared_too(repo, built, tmp_path):
    feature = (tmp_path / "feature").resolve()
    write(feature, f"{GAME}/Assets/Game/Core/Alpha.cs", "class Alpha { int theirs; }\n", at=NOW)
    assert code_swap.changes(built, feature)["code"] == [f"{GAME}/Assets/Game/Core/Alpha.cs"]


def test_compile_errors_are_matched_to_git_and_the_chat_that_edited(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(compile_status, "EDITS", tmp_path / "edits.jsonl")
    name = f"{GAME}/Assets/Game/Core/Alpha.cs"
    file = write(repo, name, "class Alpha {\n", at=NOW)
    compile_status.EDITS.write_text(json.dumps({"time": NOW, "file": str(file), "session": "abc", "source": "claude"}) + "\n",
                                    encoding="utf-8")
    status = {"ok": False, "errors": [{"file": "Assets/Game/Core/Alpha.cs", "line": 1, "message": "} expected"}]}
    row, = compile_status.broken_files(repo, status)
    assert row["file"] == name and row["uncommitted"] and row["changed"] and row["last_edit"]["session"] == "abc"


def test_checks_can_name_the_project(repo, tmp_path):
    spec = {"steps": [{"command": [sys.executable, "-c", "import sys; print(*sys.argv[1:], sep='\\n')", "{project}",
                                   "{main_project}", "{worktree}"]}]}
    feature = (tmp_path / "feature").resolve()
    work = tmp_path / "work"
    work.mkdir()
    verify._run_check("where", spec, feature, work, None)
    said = (work / "where.log").read_text(encoding="utf-8")
    for path in (feature / GAME, repo / GAME, feature):
        assert str(path) in said.splitlines()


def test_a_parent_folder_called_logs_does_not_make_the_project_churn(monkeypatch):
    monkeypatch.setattr(broker_state, "PROJECT_PATH", "logs/Game")
    assert not shell_edits.is_tool_churn("logs/Game/Assets/A.cs")
    assert shell_edits.is_tool_churn("logs/Game/Library/x") and shell_edits.is_tool_churn("logs/Game/Assets/A.cs.meta")


@pytest.mark.parametrize("given", ["", GAME])
def test_config_finds_the_project(repo, tmp_path, monkeypatch, given):
    monkeypatch.setattr(install, "HERE", tmp_path / "broker")
    monkeypatch.delitem(sys.modules, "broker_state")  # config rereads the real one's settings after writing
    install.config(repo / given)
    assert json.loads((tmp_path / "broker/project.json").read_text(encoding="utf-8"))["project_path"] == GAME
    route, = json.loads((tmp_path / "broker/routes.json").read_text(encoding="utf-8"))
    assert route["worktree"] == repo.as_posix()


def test_config_asks_which_of_several_projects(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(install, "HERE", tmp_path / "broker")
    monkeypatch.delitem(sys.modules, "broker_state")
    write(repo, "tools/Editor/ProjectSettings/ProjectVersion.txt")
    write(repo, "tools/Editor/Assets/a.txt")
    git(repo, "add", "-A")
    with pytest.raises(SystemExit, match="client/MyGame, tools/Editor"):
        install.config(repo)
    assert not (tmp_path / "broker").exists()
    install.config(repo / GAME)
    assert json.loads((tmp_path / "broker/project.json").read_text(encoding="utf-8"))["project_path"] == GAME
