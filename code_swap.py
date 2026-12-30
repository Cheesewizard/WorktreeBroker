"""Run today's C# in the last build, without asking Unity for a new one (docs/code-swap.md).

Why: a player build takes minutes and the shared editor, and most builds chats asked for changed nothing but C#. A Mono
development player keeps its code as DLLs beside the executable, so the code can be replaced without rebuilding the rest.

How: Unity leaves the exact compiler command of every assembly of the last development player in
Library/Bee/artifacts/*PDevDbg.dag/<assembly>.rsp. `prepare()`
  1. takes the newest successful development build (never a preview) as the base and lists what changed since it (code, or anything else);
  2. compiles, with Unity's own compiler and that command, each project assembly whose sources changed, and those that use
     one whose public face changed. Results are cached by content;
  3. makes a copy of the base out of hard links (no time, no disk space) in <builds folder>/Swaps, with the new DLLs in it.
player_start does this when it is given no executable, and preview_start for its cached preview. `gate()` turns down a
development build that this would replace; `reason` on the request overrules it.

What it can't carry: assets (textures, shaders, stylesheets, scenes, prefabs), project settings, packages, a new assembly
or changed assembly references, a new [RuntimeInitializeOnLoadMethod], and changed serialized fields of a component or
asset in the build (Unity then logs a different serialization layout, which `layout_warning` looks for). IL post-processors
don't run on the swapped DLLs. Mono players only: IL2CPP has no DLLs to swap.
Considered and not chosen: reloading into the running process (needs tags or a second copy of every type, and loses to a
restart as soon as the game's own state is involved); patching the build in place (other chats run it).
"""
import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import broker_state
import build_stamp
import builds
from lease import locked_file

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WATCHED = ("Assets", "Packages", "ProjectSettings")
KEEP_SWAPS = 2
LISTED = 12
CACHE = broker_state.RUNS / "code-swap"
LAYOUT_ERROR = "different serialization layout"


class CannotSwap(RuntimeError):
    """This needs a real build (or there is none to start from)."""


def _settings():
    return broker_state.PROJECT.get("code_swap", {})


def enabled():
    return bool(_settings())


def _roots():
    return tuple(_settings().get("roots", ["Assets"]))


def _repository():
    return Path(broker_state.REPOSITORY).resolve()


def _project(checkout=None):
    """The Unity project's folder in a checkout: where Library, ProjectSettings and the compiler's paths start."""
    return broker_state.unity_root(checkout or _repository())


def _swappable(record):
    output = Path(record.get("output") or "")
    return bool(record.get("ok") and record.get("development") and output.is_file()
                and _managed(output).is_dir())  # IL2CPP has no Managed folder


def _newest_base():
    """The newest successful development build that still exists: (record, exe). Previews don't count: they are another
    player (a lighter scene, less content), so they neither stand in for a game build nor make one unnecessary."""
    directory = builds.folder()
    best = None
    for path in directory.glob("*.result.json") if directory.is_dir() else ():
        record = builds._record(path)
        if not _swappable(record) or builds.is_preview(record["output"]):
            continue
        if best is None or float(record.get("finished") or 0) > float(best[0].get("finished") or 0):
            best = (record, Path(record["output"]))
    return best


def _preview_base():
    """The preview preview_start would open now: (record, exe)."""
    path = builds._current_preview_result()
    record = builds._record(path) if path else {}
    return (record, Path(record["output"])) if _swappable(record) else None


def _managed(exe):
    return exe.parent / f"{exe.stem}_Data" / "Managed"


def _started(record):
    return float(record["finished"]) - float(record.get("seconds") or 0) - build_stamp.MARGIN_SECONDS


def _response_files():
    """{assembly: rsp path} of the last development player's compile."""
    artifacts = _project() / "Library" / "Bee" / "artifacts"
    folders = [path for path in artifacts.glob("*PDevDbg.dag") if path.is_dir()]
    if not folders:
        return {}
    folder = max(folders, key=lambda path: path.stat().st_mtime)
    return {path.name[:-4]: path for path in folder.glob("*.rsp") if not path.name.endswith(".mvfrm.rsp")}


def _assemblies(project, responses):
    """{assembly: (asmdef, [sources])} for the Unity project's own assemblies that the player has. A source belongs to the
    nearest assembly definition above it, as in Unity."""
    found = {}

    def walk(folder, owner):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            if entry.name.endswith(".asmdef"):
                try:
                    name = json.loads(Path(entry.path).read_text(encoding="utf-8-sig"))["name"]
                except (OSError, ValueError, KeyError):
                    continue
                owner = name
                found[name] = (Path(entry.path), [])
        for entry in entries:
            if entry.name.startswith(".") or entry.name.endswith("~"):
                continue
            if entry.is_dir(follow_symlinks=False):
                walk(entry.path, owner)
            elif owner and entry.name.endswith(".cs"):
                found[owner][1].append(Path(entry.path))

    for folder in _roots():
        walk(project / folder, None)
    return {name: pair for name, pair in found.items() if name in responses and pair[1]}, set(found)


def changes(record, root=None):
    """What differs between the base build and the files on disk: {"code": [...], "other": [...]}, newest first, as paths
    from the checkout's top. `root` is a checkout."""
    root = Path(root or _repository())
    main = _repository()
    started = _started(record)
    from shell_edits import is_tool_churn

    watched = [broker_state.in_checkout(folder) for folder in WATCHED]
    commit = build_stamp._commit_at(main, started)
    status, _ = build_stamp._git(root, "status", "--porcelain", "-uall", "-z", "--no-renames", "--", *watched)
    names = {entry[3:] for entry in status.split("\0") if len(entry) > 3}
    if commit:
        committed, _ = build_stamp._git(root, "diff", "--name-only", "-z", "--no-renames", commit, "HEAD", "--", *watched)
        names |= {name for name in committed.split("\0") if name}
    responses = _response_files()
    assemblies, known = _assemblies(_project(root), responses)
    folders = sorted(((path.parent, name) for name, (path, _) in assemblies.items()), key=lambda pair: -len(str(pair[0])))
    code, other = [], []
    for name in names:
        if is_tool_churn(name) or name.endswith((".md", ".meta")):
            continue
        modified = build_stamp._modified(root, name)
        if root == main and modified is not None and modified < started:
            continue  # it was in the build already
        path = root / name
        if name.endswith(".cs"):
            if any(path.is_relative_to(folder) for folder, _ in folders):
                code.append((modified or 0, name))
            elif not any(broker_state.in_project(name).startswith(folder.rstrip("/") + "/") for folder in _roots()):
                other.append((modified or 0, name))
            continue  # else an assembly that is not in the player: editor code, tests
        parts = {part.lower() for part in Path(broker_state.in_project(name)).parts}
        if "editor" in parts or "tests" in parts:
            continue
        other.append((modified or 0, name))
    return {"code": [name for _, name in sorted(code, reverse=True)], "other": [name for _, name in sorted(other, reverse=True)]}


def _compiler():
    version = None
    for line in (_project() / "ProjectSettings" / "ProjectVersion.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("m_EditorVersion:"):
            version = line.split(":", 1)[1].strip()
    editors = Path(_settings().get("editors") or Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Unity" / "Hub" / "Editor")
    data = editors / str(version) / "Editor" / "Data"
    dotnet, csc = data / "NetCoreRuntime" / "dotnet.exe", data / "DotNetSdkRoslyn" / "csc.dll"
    if not dotnet.is_file() or not csc.is_file():
        raise CannotSwap(f"Unity {version}'s own compiler was not found under {data}")
    return dotnet, csc


def _parse(response):
    """(options, references, own output) of a response file; the sources are dropped (they are listed afresh)."""
    options, references = [], []
    for line in response.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("-r:"):
            references.append(line[3:].strip('"'))
        elif line.startswith(("-out:", "-refout:")):
            continue
        elif line.startswith(("-", "/")):
            options.append(line)
    return options, references


def _digest(*parts):
    total = sha256()
    for part in parts:
        total.update(part if isinstance(part, bytes) else str(part).encode())
        total.update(b"\0")
    return total.hexdigest()


def _listed(response):
    """The sources of a response file, in its order, as lower-case paths from the project folder."""
    lines = (line.strip().strip('"') for line in response.read_text(encoding="utf-8-sig").splitlines())
    return [line.replace("\\", "/").casefold() for line in lines if line.endswith(".cs") and not line.startswith(("-", "/"))]


def _in_order(response, sources, project):
    """The sources in Unity's own order, new files last. The order is part of the result: the serialized fields of a class
    split over several files are laid out in it, and in another order the player crashes reading its first scene."""
    place = {name: at for at, name in enumerate(_listed(response))}
    return sorted(sources, key=lambda path: (place.get(name := path.relative_to(project).as_posix().casefold(), len(place)), name))


def _needs(name, response, sources, started, project):
    """Whether an assembly's sources differ from what the build was made of."""
    listed = set(_listed(response))
    now = {path.relative_to(project).as_posix().casefold() for path in sources}
    if listed != now:
        return True
    return project != _project() or any(path.stat().st_mtime >= started for path in sources)


def _compile(record, exe, root):
    """{assembly: folder with its new .dll and .pdb} for what has to be replaced in the build."""
    responses = _response_files()
    if not responses:
        raise CannotSwap("Unity's compiler commands for a development player are gone (Library/Bee). One build brings them back.")
    main, project = _project(), _project(root)  # Unity's command files name everything from here
    assemblies, _ = _assemblies(project, responses)
    started = _started(record)
    stale = [path.relative_to(root).as_posix() for path, _ in assemblies.values() if path.stat().st_mtime >= started]
    if stale and root == _repository():
        committed = changes(record, root)["other"]
        stale = [name for name in stale if name in committed]
        if stale:
            raise CannotSwap(f"Assembly definitions changed since the build: {', '.join(stale)}")
    dotnet, csc = _compiler()
    parsed = {name: _parse(responses[name]) for name in assemblies}
    uses = {name: {Path(reference).name[:-8] for reference in parsed[name][1] if reference.endswith(".ref.dll")} & set(assemblies)
            for name in assemblies}
    order, levels = [], []
    while len(order) < len(assemblies):
        ready = [name for name in assemblies if name not in order and uses[name] <= set(order)]
        if not ready:
            raise CannotSwap("The project's assemblies refer to each other in a circle")
        levels.append(ready)
        order += ready
    done, faces = {}, {}

    def one(name):
        options, references = parsed[name]
        sources = _in_order(responses[name], assemblies[name][1], project)
        fresh = [used for used in uses[name] if used in faces]
        if not fresh and not _needs(name, responses[name], sources, started, project):
            return None
        lines = []
        for option in options:
            head, _, value = option.partition(":")
            path = value.strip('"')
            if head in ("-analyzer", "/additionalfile", "-additionalfile") and path and not Path(path).is_absolute():
                option = f'{head}:"{(main / path).as_posix()}"'
            lines.append(option)
        for reference in references:
            used = Path(reference).name[:-8] if reference.endswith(".ref.dll") else None
            path = faces[used] if used in faces else Path(reference) if Path(reference).is_absolute() else main / reference
            lines.append(f'-r:"{Path(path).as_posix()}"')
        key = _digest(*lines, *(part for path in sources for part in (path.relative_to(project).as_posix(), path.read_bytes())),
                      *(Path(faces[used]).read_bytes() for used in fresh))[:24]
        folder = CACHE / "compiled" / f"{name}-{key}"
        face = folder / f"{name}.ref.dll"
        if not (folder / "ok").is_file():
            folder.mkdir(parents=True, exist_ok=True)
            response = folder / f"{name}.rsp"
            response.write_text("\n".join([*lines, f'-out:"{(folder / (name + ".dll")).as_posix()}"', f'-refout:"{face.as_posix()}"',
                                           *(f'"{path.as_posix()}"' for path in sources)]), encoding="utf-8")
            result = subprocess.run([str(dotnet), "exec", str(csc), "/noconfig", f"@{response}"], cwd=str(main), capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=300, creationflags=NO_WINDOW)
            if result.returncode != 0:
                errors = [line for line in result.stdout.splitlines() if ": error " in line] or [result.stdout[-800:] + result.stderr[-800:]]
                raise RuntimeError(f"{name} does not compile ({len(errors)} error(s)):\n" + "\n".join(errors[:15]))
            (folder / "ok").write_text("", encoding="utf-8")
        os.utime(folder)
        done[name] = folder
        old = main / next((reference for reference in _references_to(name, parsed)), "")
        if not old.is_file() or old.read_bytes() != face.read_bytes():
            faces[name] = face
        return name

    with ThreadPoolExecutor(max_workers=3) as pool:
        for level in levels:
            list(pool.map(one, level))
    return done


def _references_to(name, parsed):
    for _, references in parsed.values():
        for reference in references:
            if Path(reference).name == f"{name}.ref.dll":
                yield reference


def _link(base, target, last):
    """A copy of a folder made of hard links, without `last`: the file in it that the caller adds when the rest is ready."""
    for folder, _, files in os.walk(base):
        there = target / Path(folder).relative_to(base)
        there.mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(folder, name)
            if name not in (".unity-pipeline-runtime-port", builds.PIN) and source != last:
                _link_file(source, there / name)


def _link_file(source, target):
    if target.exists():  # left by a swap that was not finished, and could not be cleared away
        if os.path.samefile(source, target):
            return
        target.unlink()  # never write into it: it may be a link to a build's file
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def folder():
    return builds.root() / "Swaps"


def _finished(swap):
    """Whether a swap has its executable, which is put in last. Older brokers made swaps under a `.making-` name."""
    return not swap.name.startswith(".making-") and any((swap / f"{data.name[:-5]}.exe").is_file() for data in swap.glob("*_Data"))


def _remove(swap):
    """Delete a swap, executables first: what is left if a file is in use must not pass for a finished swap."""
    for exe in swap.glob("*.exe"):
        exe.unlink()
    shutil.rmtree(swap, ignore_errors=True)


def _prune(but):
    """Old swaps and compile results, and swaps that were never finished. A swap of a build that is gone holds its space,
    so few are kept. The caller holds swap.lock, so no other broker is making one now."""
    try:
        busy = builds._busy_folders()
        swaps = sorted((path for path in folder().iterdir() if path.is_dir() and path != but), key=lambda path: path.stat().st_mtime, reverse=True)
        finished = [path for path in swaps if _finished(path)]
        for path in swaps:
            if path not in finished[:KEEP_SWAPS - 1] and builds._key(path) not in busy:
                try:
                    _remove(path)
                except OSError:
                    pass  # in use; the next swap tries again
        compiled = sorted((CACHE / "compiled").iterdir(), key=lambda path: path.stat().st_mtime, reverse=True)
        for path in compiled[40:]:
            shutil.rmtree(path, ignore_errors=True)
    except (OSError, RuntimeError):
        pass


def prepare(root=None, exe=None):
    """A player with the code as it is on disk: {executable, base, code, seconds, assets_not_in_it}. With `exe`, that
    build is the base instead of the newest."""
    root = Path(root or _repository()).resolve()
    began = time.monotonic()
    if exe:
        record = next((entry for entry in (builds._record(path) for path in builds.folder().glob("*.result.json"))
                       if entry.get("output") and builds._key(entry["output"]) == builds._key(exe)), None)
        base = (record, Path(exe)) if record else None
    else:
        base = _newest_base()
    if not base:
        raise CannotSwap("There is no development build to put the code into yet (previews don't count: preview_start opens those). "
                         "Queue one with build_player, development=true")
    record, exe = base
    found = changes(record, root)
    with locked_file(CACHE / "swap.lock", seconds=240):
        made = _compile(record, exe, root)
        if made:
            key = _digest(str(exe), *(path.name for path in sorted(made.values())))[:10]
            target = folder() / f"{record.get('id') or exe.parent.name[:22]}-{key}"
            if not (target / exe.name).is_file():
                # Made in place, with the executable last to mark it finished. Making it under another name and renaming it
                # failed at random (WinError 5): Windows renames no folder while any program (a virus scanner, an indexer)
                # has a file or folder in it open. A player of the same build doesn't matter: its handles belong to its own
                # links. Retrying the rename was the other option, but nothing says how long such a program takes.
                shutil.rmtree(target, ignore_errors=True)
                _link(exe.parent, target, exe)
                managed = target / f"{exe.stem}_Data" / "Managed"
                for name, compiled in made.items():
                    for suffix in (".dll", ".pdb"):
                        file = managed / (name + suffix)
                        if file.exists():
                            file.unlink()  # the link, not the build's file
                        if (compiled / (name + suffix)).is_file():
                            shutil.copyfile(compiled / (name + suffix), file)
                _link_file(exe, target / exe.name)
            os.utime(target)
            _prune(target)
            exe = target / exe.name
    other = found["other"]
    report = {"executable": str(exe), "base": Path(record["output"]).parent.name, "code": f"{len(found['code'])} changed file(s), in "
              + (", ".join(sorted(made)) if made else "no assembly that differs"), "seconds": round(time.monotonic() - began, 1)}
    if other:
        report["assets_not_in_it"] = other[:LISTED] + ([f"and {len(other) - LISTED} more"] if len(other) > LISTED else [])
    return report


def layout_warning(log):
    """A warning when Unity could not read a component or asset because its serialized fields changed."""
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    line = next((line for line in text.splitlines() if LAYOUT_ERROR in line), None)
    return f"Serialized fields changed since the build, so this player misreads its data; a real build is needed: {line.strip()[:240]}" if line else None


def gate(development, reason, root=None, preview=False):
    """None when a build may be queued, else the answer to give instead of one. A preview is compared with the current
    preview and a game build with the newest game build: assets that went into one are not in the other."""
    if not enabled() or not development or (reason or "").strip():
        return None
    try:
        base = _preview_base() if preview else _newest_base()
        if not base:
            return None
        found = changes(base[0], root)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        return None  # never stand in the way because something could not be read
    if found["other"]:
        return None
    last, instead = ("preview", "preview_start without `refresh`") if preview else ("build", "player_start without `executable`")
    what = f"Only C# changed since the last {last} ({len(found['code'])} file(s))" if found["code"] else f"Nothing the player uses changed since the last {last}"
    return {"state": "not queued", "use_instead": instead,
            "why": f"{what}. {instead} runs the code as it is on disk in that {last}, in seconds and without the shared "
                   "editor. Queue a build only for what a swap can't carry (changed serialized fields, a new assembly, a new "
                   "[RuntimeInitializeOnLoadMethod], a build to hand over): pass `reason` saying which."}


if __name__ == "__main__":
    print(json.dumps(prepare(), indent=2))
