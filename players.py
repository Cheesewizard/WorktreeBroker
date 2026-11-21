"""Drive running development players through Unity Pipeline's runtime server (docs/players.md, "Driving a player").

A development build made with Pipeline's "Enable in Development & Profiled Builds" toggle starts a localhost HTTP
server and writes `.unity-pipeline-runtime-port` beside its executable: {pid, port, evalToken, ...}. The broker launches
the player, waits until that file names its own process (two copies started from one folder overwrite each other's file,
so launches from one folder are serialized), keeps port and token in its run record, and passes any Pipeline command
through: Pipeline's own (`runtime status`, `runtime simulate_pointer`, `console get`, `script eval`, ...) and the
project's own `[CliGroupCommand]` methods. What the commands do is the project's business; the broker only carries them.

No editor lock is involved: a player is its own process, and it keeps running while unfocused.
"""

from hashlib import sha256
import json
import msvcrt
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

import psutil

import broker_state
import capture_view

DESCRIPTOR = ".unity-pipeline-runtime-port"
RUNS = broker_state.RUNS / "players"
PLAYER = broker_state.PROJECT.get("player", {})
START_SECONDS = 90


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
        return psutil.Process(info["pid"]).create_time() == info["process_started_at"]
    except (psutil.NoSuchProcess, KeyError):
        return False


def _memory_check():
    memory = psutil.virtual_memory()
    if memory.available < 2 * 1024 ** 3:
        raise RuntimeError(f"Free at least 2 GiB of RAM before launching a player (available: {memory.available // 2**20} MiB)")


def start(executable, preset=None, arguments=(), started_by="", worktree=None, preview=False):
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
            shutil.copyfile(broker_state.REPOSITORY / source, directory / name)
        env.update({key: broker_state.fill(str(value), **values) for key, value in preview_spec.get("env", {}).items()})

    # One launch per folder at a time, so this process's descriptor can't be overwritten before we read it.
    RUNS.mkdir(parents=True, exist_ok=True)
    # A stable name per folder across broker processes (hash() is salted per process).
    lock_path = RUNS / f"launch-{sha256(str(exe.parent).casefold().encode()).hexdigest()[:16]}.lock"
    with lock_path.open("a+b") as lock:
        deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError("Another player from this folder is still starting; try again shortly") from None
                time.sleep(0.25)
        try:
            process = _launch(command, exe.parent, env)
            info = {"run_id": run_id, "pid": process.pid, "process_started_at": psutil.Process(process.pid).create_time(),
                    "executable": str(exe), "preset": preset, "arguments": command[1:], "log": str(log),
                    "started_by": started_by, "started": time.time(), "preview": preview,
                    "worktree": str(worktree) if worktree else None,
                    "outlives_broker": getattr(process, "outlives_broker", False)}
            broker_state.write_json(directory / "run.json", info)
            descriptor = _wait_for_descriptor(exe.parent / DESCRIPTOR, process, deadline)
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
    broker_state.write_json(directory / "run.json", info)
    return _public(info)


class _Pid:
    """A started process known only by its id (WMI launches), with the bit of the Popen interface start() uses."""

    def __init__(self, pid):
        self.pid, self.returncode, self.outlives_broker = pid, None, True

    def poll(self):
        if self.returncode is None and not psutil.pid_exists(self.pid):
            self.returncode = -1
        return self.returncode


def _launch(command, cwd, env):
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
            return _launch_wmi(command, cwd, env)
        except Exception:  # noqa: BLE001 - WMI unavailable or refused: fall back, the run record says so
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=null, stdout=null, stderr=null,
                                       creationflags=detached)
            process.outlives_broker = False
            return process


def _launch_wmi(command, cwd, env):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        wmi = win32com.client.GetObject(r"winmgmts:\\.\root\cimv2")
        startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
        startup.EnvironmentVariables = [f"{key}={value}" for key, value in env.items()]
        startup.ShowWindow = 1  # SW_SHOWNORMAL: a visible player window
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


def _load(run_id=None):
    """The named run, or the newest running one."""
    if run_id:
        path = _run_dir(run_id) / "run.json"
        if not path.is_file():
            raise ValueError(f"No player run {run_id}")
        return broker_state.read_json(path)
    running = [info for info in (broker_state.read_json(path) for path in RUNS.glob("*/run.json")) if not info.get("preview") and _alive(info)]
    if not running:
        raise RuntimeError("No regular player is running. Pass run_id explicitly for a preview.")
    return max(running, key=lambda info: info.get("started", 0))


def command(command_name, parameters=None, run_id=None, timeout=60):
    """Run one Pipeline command in the player and return Pipeline's reply ({success, result | error, ...})."""
    info = _load(run_id)
    if not _alive(info):
        raise RuntimeError(f"Player run {info['run_id']} is no longer running")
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


def stop(run_id=None):
    """Ask the player to quit through Pipeline (`runtime quit`); end the process if it hasn't gone after 10 s."""
    info = _load(run_id)
    if not _alive(info):
        return {"run_id": info["run_id"], "stopped": True, "note": "already stopped"}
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


START_SCHEMA = {"type": "object", "properties": {
    "executable": {"type": "string", "description": "Absolute path to a built development player (e.g. from build_player)."},
    "preset": {"type": "string", "description": "A launch preset from project.json player.presets (arguments and env)."},
    "arguments": {"type": "array", "items": {"type": "string"}, "description": "Extra command-line arguments."},
}, "required": ["executable"], "additionalProperties": False}

COMMAND_SCHEMA = {"type": "object", "properties": {
    "command": {"type": "string", "description": "Pipeline command, 'group name', e.g. 'runtime status', 'console get', "
                                                 "'runtime simulate_pointer', or one of the project's own commands."},
    "parameters": {"type": "object", "description": "The command's parameters by name, e.g. {\"x\": 100, \"y\": 50}."},
    "run_id": {"type": "string", "description": "Which player (default: the newest running non-preview player)."},
    "timeout": {"type": "number", "minimum": 1, "maximum": 120},
}, "required": ["command"], "additionalProperties": False}

RUN_SCHEMA = {"type": "object", "properties": {"run_id": {"type": "string"}}, "additionalProperties": False}

LIST_SCHEMA = {"type": "object", "properties": {"include_stopped": {"type": "boolean"}}, "additionalProperties": False}

LOG_SCHEMA = {"type": "object", "properties": {"run_id": {"type": "string"}, "lines": {"type": "integer", "minimum": 1,
                                                                                     "maximum": 400}},
              "additionalProperties": False}
