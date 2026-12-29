"""Drive running development players through Unity Pipeline's runtime server (docs/players.md, "Driving a player").

A development build made with Pipeline's "Enable in Development & Profiled Builds" toggle starts a localhost HTTP
server and writes `.unity-pipeline-runtime-port` beside its executable: {pid, port, evalToken, ...}. The broker launches
the player, waits until that file names its own process (two copies started from one folder overwrite each other's file,
so launches from one folder are serialized), keeps port and token in its run record, and passes any Pipeline command
through: Pipeline's own (`runtime status`, `runtime simulate_pointer`, `console get`, `script eval`, ...) and the
project's own `[CliGroupCommand]` methods. What the commands do is the project's business; the broker only carries them.

No editor lock is involved: a player is its own process, and it keeps running while unfocused.

Every player gets a watchdog (`python players.py --watch <run id>`, started outside the broker's job like the player).
It stops the player as soon as the chat that started it ends its turn (turn_end.py marks it from the chat's Stop hook),
when that chat's broker has exited, or, as a safety net for a chat that breaks without hooks, when no broker call has used
it for its idle limit: the `idle_minutes` the chat passed at start, else `player.idle_minutes` (project.json, default
10; 0 turns the idle stop off). `keep: true` at start skips the turn-end and idle stops (a player left open for the
user). Players otherwise outlive their chat on purpose, and chats forget `player_stop`: left-over players burned CPU
and kept the machine out of sleep. The
watchdog records why it stopped a player in `stopped.json`, and `player_command` on that run says so. A broker adopts, at
start, any running player that has no live watchdog (players from older brokers, or a watchdog that died).
"""

from hashlib import sha256
import json
import msvcrt
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

import psutil

import broker_state
import capture_view
import player_layout
import turn_end

DESCRIPTOR = ".unity-pipeline-runtime-port"
RUNS = broker_state.RUNS / "players"
PLAYER = broker_state.PROJECT.get("player", {})
START_SECONDS = 90
IDLE_SECONDS = float(PLAYER.get("idle_minutes", 10)) * 60
WATCH_SECONDS = 3
LAST_USE = "last_use"  # a file whose modification time is the player's last broker use


def presets():
    return PLAYER.get("presets", {})


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _run_dir(run_id):
    if not run_id or Path(run_id).name != run_id or not all(c.isalnum() or c == "-" for c in run_id):
        raise ValueError(f"Invalid run id: {run_id!r}")
    return RUNS / run_id


def _alive(info):
    try:
        return abs(psutil.Process(info["pid"]).create_time() - info["process_started_at"]) < 1  # same process, allowing rounding
    except (psutil.NoSuchProcess, KeyError):
        return False


def _memory_check():
    memory = psutil.virtual_memory()
    if memory.available < 2 * 1024 ** 3:
        raise RuntimeError(f"Free at least 2 GiB of RAM before launching a player (available: {memory.available // 2**20} MiB)")


def start(executable, preset=None, arguments=(), started_by="", worktree=None, preview=False, idle_minutes=None,
          keep=False):
    """Launch a built player and wait for its Pipeline server. Returns the run record (without the token)."""
    exe = Path(executable)
    if not exe.is_absolute():
        raise ValueError("executable must be an absolute path to a built player")
    exe = exe.resolve(strict=True)
    if preset is not None and preset not in presets():
        raise ValueError(f"Unknown preset {preset!r}. project.json player.presets has: {sorted(presets()) or 'none'}")
    spec = presets().get(preset, {}) if preset else {}
    _memory_check()

    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
    directory = _run_dir(run_id)
    directory.mkdir(parents=True)
    log = directory / "player.log"
    values = {"free_port": _free_port(), "run": str(directory)}
    command = [str(exe), "-logFile", str(log), *(broker_state.fill(part, **values) for part in spec.get("arguments", [])),
               *arguments]
    env = {**os.environ, **{key: broker_state.fill(str(value), **values) for key, value in spec.get("env", {}).items()}}

    if preview:
        preview_spec = broker_state.PROJECT["preview"]
        for name, source in preview_spec.get("seed_files", {}).items():
            if not name or Path(name).name != name or name in {".", ".."}:
                raise ValueError(f"Invalid preview seed filename: {name!r}")
            fixture = broker_state.unity_root() / source
            if not fixture.is_file():
                raise FileNotFoundError(f"project.json preview.seed_files names {source!r} for {name!r}, "
                                        "but that file is gone; remove or replace the entry")
            shutil.copyfile(fixture, directory / name)
        env.update({key: broker_state.fill(str(value), **values) for key, value in preview_spec.get("env", {}).items()})

    # One launch per folder at a time, so this process's descriptor can't be overwritten before we read it.
    RUNS.mkdir(parents=True, exist_ok=True)
    # A stable name per folder across broker processes (hash() is salted per process).
    lock_path = RUNS / f"launch-{sha256(str(exe.parent).casefold().encode()).hexdigest()[:16]}.lock"
    with lock_path.open("a+b") as lock:
        lock_deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > lock_deadline:
                    raise RuntimeError("Another player from this folder is still starting; try again shortly") from None
                time.sleep(0.25)
        try:
            command = player_layout.launch_arguments(command)
            process = _launch(command, exe.parent, env)
            info = {"run_id": run_id, "pid": process.pid, "process_started_at": psutil.Process(process.pid).create_time(),
                    "executable": str(exe), "preset": preset, "arguments": command[1:], "log": str(log),
                    "started_by": started_by, "started": time.time(), "preview": preview,
                    "worktree": str(worktree) if worktree else None,
                    "outlives_broker": getattr(process, "outlives_broker", False),
                    "owner": _owner(), "keep": bool(keep),
                    "idle_minutes": None if idle_minutes is None else float(idle_minutes)}
            broker_state.write_json(directory / "run.json", info)
            _touch(directory)
            # The player's own start-up budget starts now: time spent waiting for the folder lock behind another
            # player's start must not eat it, or this player is wrongly marked pipeline: false.
            descriptor = _wait_for_descriptor(exe.parent / DESCRIPTOR, process, time.monotonic() + START_SECONDS)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    if descriptor is None:
        info["pipeline"] = False
        info["note"] = ("The player is running but no Pipeline server appeared. Drive it only from a development build "
                        "made with Project Settings > Pipeline > Runtime 'Enable in Development & Profiled Builds' on.")
    else:
        info["pipeline"] = True
        info["port"] = descriptor["port"]
        info["token"] = descriptor["evalToken"]
    info["window"] = player_layout.place(info, directory)
    broker_state.write_json(directory / "run.json", info)
    watch_note = _start_watchdog(run_id)
    if watch_note:
        info["watchdog"] = watch_note
    return _public(info)


class _Pid:
    """A started process known only by its id (WMI launches), with the bit of the Popen interface start() uses."""

    def __init__(self, pid):
        self.pid, self.returncode, self.outlives_broker = pid, None, True

    def poll(self):
        if self.returncode is None and not psutil.pid_exists(self.pid):
            self.returncode = -1
        return self.returncode


def _launch(command, cwd, env, show=True):
    """Start the player outside the broker's job object, so it outlives the chat (and the broker) that started it: a
    chat's MCP client usually runs the broker in a job that kills every child when it closes. First a breakaway start;
    where the job forbids that, WMI's Win32_Process.Create, which starts the process outside any job; as a last resort
    a plain start (the player then ends with the broker), and the run record says which."""
    detached = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    with open(os.devnull, "r+b") as null:
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=null, stdout=null, stderr=null,
                                       creationflags=detached | subprocess.CREATE_BREAKAWAY_FROM_JOB)
            process.outlives_broker = True
            return process
        except OSError:
            pass
        try:
            return _launch_wmi(command, cwd, env, show)
        except Exception:  # noqa: BLE001 - WMI unavailable or refused: fall back, the run record says so
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=null, stdout=null, stderr=null,
                                       creationflags=detached)
            process.outlives_broker = False
            return process


def _launch_wmi(command, cwd, env, show=True):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        wmi = win32com.client.GetObject(r"winmgmts:\\.\root\cimv2")
        startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
        startup.EnvironmentVariables = [f"{key}={value}" for key, value in env.items()]
        startup.ShowWindow = 1 if show else 0  # SW_SHOWNORMAL for a player window, SW_HIDE for the watchdog
        method = wmi.Get("Win32_Process").Methods_("Create")
        parameters = method.InParameters.SpawnInstance_()
        parameters.CommandLine = subprocess.list2cmdline(command)
        parameters.CurrentDirectory = str(cwd)
        parameters.ProcessStartupInformation = startup
        result = wmi.Get("Win32_Process").ExecMethod_("Create", parameters)
        if result.ReturnValue != 0:
            raise OSError(f"Win32_Process.Create returned {result.ReturnValue}")
        return _Pid(int(result.ProcessId))
    finally:
        pythoncom.CoUninitialize()


def _wait_for_descriptor(path, process, deadline):
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"The player exited during start-up (exit code {process.returncode}); see its log")
        try:
            descriptor = json.loads(path.read_text(encoding="utf-8"))
            if descriptor.get("pid") == process.pid and descriptor.get("port") and descriptor.get("evalToken"):
                return descriptor
        except (OSError, ValueError):
            pass
        time.sleep(0.25)
    return None


def _public(info):
    return {key: value for key, value in info.items() if key != "token"}


def _mine(info):
    """True if this broker process started the run (its owner record is this process)."""
    owner = info.get("owner") or {}
    me = _owner()
    return owner.get("pid") == me["pid"] and abs((owner.get("started") or 0) - me["started"]) < 1


def _load(run_id=None):
    """The named run, or the newest running non-preview player this broker process started. Never another chat's: a
    default that reached across chats let player_stop() end someone else's player."""
    if run_id:
        path = _run_dir(run_id) / "run.json"
        if not path.is_file():
            raise ValueError(f"No player run {run_id}")
        return broker_state.read_json(path)
    running = []
    for path in RUNS.glob("*/run.json"):
        try:
            info = broker_state.read_json(path)
        except (OSError, ValueError):
            continue
        if _alive(info):
            running.append(info)
    mine = [info for info in running if _mine(info) and not info.get("preview")]
    if not mine:
        names = ", ".join(sorted(info["run_id"] for info in running)) or "none"
        raise RuntimeError(f"This chat has no running player of its own (previews need run_id too). Pass run_id. "
                           f"Running players: {names}.")
    return max(mine, key=lambda info: info.get("started", 0))


def command(command_name, parameters=None, run_id=None, timeout=60):
    """Run one Pipeline command in the player and return Pipeline's reply ({success, result | error, ...})."""
    info = _load(run_id)
    if not _alive(info):
        stopped = _stopped_note(info["run_id"])
        raise RuntimeError(f"Player run {info['run_id']} is no longer running" + (f": {stopped}" if stopped else ""))
    _touch(_run_dir(info["run_id"]))
    if not info.get("pipeline"):
        raise RuntimeError(info.get("note", "This player has no Pipeline server"))
    # Pipeline reads a request's top-level timeout in MILLISECONDS (connectivity.md, "Timeouts"); ours is in seconds.
    body = json.dumps({"command": command_name, "parameters": parameters or {},
                       "timeout": int(timeout * 1000)}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/exec", data=body, method="POST",
                                     headers={"Authorization": "Bearer " + info["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout + 10) as reply:
            answer = json.loads(reply.read() or b"null")
    except urllib.error.HTTPError as error:
        text = error.read().decode("utf-8", errors="replace")
        try:
            answer = json.loads(text)
        except ValueError:
            raise RuntimeError(f"Pipeline HTTP {error.code}: {text[:500]}") from error
    return {"run_id": info["run_id"], "command": command_name, **(answer if isinstance(answer, dict) else {"result": answer})}


def capture(run_id, view="fit", region=None):
    shot = _run_dir(run_id) / f"capture-{uuid4().hex}.png"
    code = f"ScreenCapture.CaptureScreenshot({json.dumps(str(shot))});"
    reply = command("script eval", {"code": code}, run_id, timeout=15)
    if not reply.get("success"):
        raise RuntimeError(f"Player capture failed: {reply}")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if shot.is_file():
            try:
                image, facts = capture_view.shape(shot, view, region, None)
                return {"run_id": run_id, "capture": str(shot), **facts}, image
            except OSError:
                pass  # Unity writes the PNG asynchronously.
        time.sleep(0.1)
    raise RuntimeError(f"Player {run_id} did not finish writing its screenshot within 10 seconds.")


def listing(include_stopped=False, limit=20):
    rows = []
    for path in sorted(RUNS.glob("*/run.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        info = broker_state.read_json(path)
        info["running"] = _alive(info)
        if info["running"] or include_stopped:
            rows.append({key: info.get(key) for key in ("run_id", "running", "pid", "executable", "preset", "port",
                                                       "pipeline", "started_by", "worktree", "preview", "log")})
        if len(rows) >= limit:
            break
    return rows


def stop(run_id=None, reason=None):
    """Ask the player to quit through Pipeline (`runtime quit`); end the process if it hasn't gone after 10 s."""
    info = _load(run_id)
    if not _alive(info):
        return {"run_id": info["run_id"], "stopped": True, "note": "already stopped"}
    if reason:
        broker_state.write_json(_run_dir(info["run_id"]) / "stopped.json", {"reason": reason, "at": time.time()})
    how = "runtime quit"
    try:
        command("runtime quit", run_id=info["run_id"], timeout=10)
    except (OSError, RuntimeError, ValueError):
        how = "terminated"
    try:
        process = psutil.Process(info["pid"])
        process.wait(10)
    except psutil.TimeoutExpired:
        process.terminate()
        how = "terminated"
    except psutil.NoSuchProcess:
        pass
    return {"run_id": info["run_id"], "stopped": True, "how": how}


def log_tail(run_id=None, lines=40):
    info = _load(run_id)
    path = Path(info["log"])
    text = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    return {"run_id": info["run_id"], "running": _alive(info), "log": str(path), "tail": text[-lines:]}


# --- Automatic stop: the watchdog -------------------------------------------------------------------------------------

def _owner():
    """This broker process, which lives exactly as long as the chat (MCP client) that started the player."""
    return {"pid": os.getpid(), "started": psutil.Process().create_time()}


def _process_alive(record):
    try:
        return abs(psutil.Process(record["pid"]).create_time() - record["started"]) < 1
    except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, TypeError):
        return False


def _touch(directory):
    (directory / LAST_USE).touch()


def _last_use(directory, info):
    """The player's last broker use. A player from an older broker (no owner recorded) is driven by code that never
    marks use, so its own log being written counts too; otherwise an adopted player in active use would idle out."""
    stamps = [info.get("started", 0)]
    files = [directory / LAST_USE] + ([] if info.get("owner") else [Path(info.get("log") or directory / "player.log")])
    for file in files:
        try:
            stamps.append(file.stat().st_mtime)
        except OSError:
            pass
    return max(stamps)


def _stopped_note(run_id):
    try:
        return broker_state.read_json(_run_dir(run_id) / "stopped.json").get("reason")
    except (OSError, ValueError, AttributeError):
        return None


def stop_reason(info, last_use, now, owner_alive, idle_seconds=None, turn_ended=0):
    """Why the watchdog should stop this player now, or None to leave it running."""
    if info.get("owner") and not owner_alive:
        return "the chat (broker) that started it has closed"
    if info.get("keep"):
        return None
    if turn_ended and turn_ended >= last_use:
        return "the chat that started it finished its turn"
    if idle_seconds is None:
        idle_seconds = info["idle_minutes"] * 60 if info.get("idle_minutes") is not None else IDLE_SECONDS
    if idle_seconds > 0 and now - last_use >= idle_seconds:
        return f"no broker call used it for {idle_seconds / 60:g} minutes (its idle limit)"
    return None


def watch_once(run_id, now=None):
    """One watchdog check. Returns 'gone' (player already exited), 'stopped: <reason>' or None (still wanted)."""
    try:
        info = _load(run_id)
    except ValueError:  # the run record was pruned or never written
        return "gone"
    if not _alive(info):
        return "gone"
    directory = _run_dir(run_id)
    owner = info.get("owner") or {}
    reason = stop_reason(info, _last_use(directory, info), time.time() if now is None else now,
                         _process_alive(owner), turn_ended=turn_end.turn_ended_at(owner.get("pid")) if owner else 0)
    if not reason:
        return None
    stop(run_id, reason=f"stopped automatically: {reason}")
    return f"stopped: {reason}"


def watch(run_id):
    """The watchdog loop: check every WATCH_SECONDS until the player is gone or stopped.

    One watchdog per run: it holds a lock on `watchdog.lock` for its whole life (Windows drops it when the process
    ends), so a second one, e.g. from two brokers adopting the same player at once, sees the lock and exits."""
    directory = _run_dir(run_id)
    with (directory / "watchdog.lock").open("a+b") as guard:
        try:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return  # another watchdog already watches this run
        broker_state.write_json(directory / "watchdog.json", _owner())
        # Already-connected brokers launch this file afresh for each new player.
        if not (directory / "window.json").exists():
            info = _load(run_id)
            if "arguments" in info and time.time() - info["started"] < START_SECONDS + 10:
                player_layout.place(info, directory)
        while True:
            try:
                if watch_once(run_id):
                    return
            except Exception:  # noqa: BLE001 - a transient read or stop failure: try again next round
                pass
            time.sleep(WATCH_SECONDS)


def _watchdog_alive(run_id):
    try:
        return _process_alive(broker_state.read_json(_run_dir(run_id) / "watchdog.json"))
    except (OSError, ValueError, AttributeError):
        return False


def _start_watchdog(run_id):
    """Start the watchdog for one run. Returns None, or a note when it could only start inside the broker's job (it then
    ends with the broker, and the owner check can't fire; the idle check still can while the broker lives)."""
    command = [sys.executable, str(Path(__file__).resolve()), "--watch", run_id]
    try:
        process = _launch(command, Path(__file__).resolve().parent, dict(os.environ), show=False)
    except Exception as error:  # noqa: BLE001 - a player without a watchdog still works; say so
        return f"no watchdog: {error}; stop this player with player_stop"
    return None if getattr(process, "outlives_broker", False) else "watchdog ends with this broker"


def adopt_orphans():
    """Give every running player without a live watchdog a new one. Brokers call this at start."""
    adopted = []
    for path in RUNS.glob("*/run.json"):
        try:
            info = broker_state.read_json(path)
            if _alive(info) and not _watchdog_alive(info["run_id"]):
                _start_watchdog(info["run_id"])
                adopted.append(info["run_id"])
        except Exception:  # noqa: BLE001 - one unreadable run must not stop the others
            continue
    return adopted


START_SCHEMA = {"type": "object", "properties": {
    "executable": {"type": "string", "description": "Absolute path to a built development player (e.g. from build_player)."},
    "preset": {"type": "string", "description": "A launch preset from project.json player.presets (arguments and env)."},
    "arguments": {"type": "array", "items": {"type": "string"}, "description": "Extra command-line arguments."},
    **(LIFETIME := {
        "idle_minutes": {"type": "number", "minimum": 1, "maximum": 120,
                         "description": "Safety net if this chat breaks: stop the player after this many minutes with "
                                        "no player_command/player_capture (default from project.json, 10). The player "
                                        "is stopped anyway when this chat's turn ends."},
        "keep": {"type": "boolean", "description": "Leave the player running after this chat's turn ends and when "
                                                   "idle, e.g. when the user asked to play it. It still stops when "
                                                   "this chat closes."}}),
}, "required": ["executable"], "additionalProperties": False}

COMMAND_SCHEMA = {"type": "object", "properties": {
    "command": {"type": "string", "description": "Pipeline command, 'group name', e.g. 'runtime status', 'console get', "
                                                 "'runtime simulate_pointer', or one of the project's own commands."},
    "parameters": {"type": "object", "description": "The command's parameters by name, e.g. {\"x\": 100, \"y\": 50}."},
    "run_id": {"type": "string", "description": "Which player (default: the newest running non-preview player this chat "
                                                "started; pass it for previews and other chats' players)."},
    "timeout": {"type": "number", "minimum": 1, "maximum": 120},
}, "required": ["command"], "additionalProperties": False}

RUN_SCHEMA = {"type": "object", "properties": {"run_id": {"type": "string"}}, "additionalProperties": False}

LIST_SCHEMA = {"type": "object", "properties": {"include_stopped": {"type": "boolean"}}, "additionalProperties": False}

LOG_SCHEMA = {"type": "object", "properties": {"run_id": {"type": "string"}, "lines": {"type": "integer", "minimum": 1,
                                                                                     "maximum": 400}},
              "additionalProperties": False}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--watch":
        watch(sys.argv[2])
    else:
        raise SystemExit("usage: players.py --watch <run id>")
