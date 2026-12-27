"""Token usage of Claude Code and ChatGPT (Codex), per project folder and per chat, read from their own transcripts.

Sources (no hooks needed; both tools already log exact per-call usage):

- Claude Code: `~/.claude/projects/<folder>/<session>.jsonl` (+ `<session>/subagents/agent-*.jsonl`, rolled into the
  parent chat). Each `assistant` entry has `cwd`, `sessionId`, the model and `message.usage` (input, cache writes, cache
  reads, output). A streamed reply is logged several times with the same message id and the same usage, and a chat that is
  forked or resumed copies earlier replies into a new file, so a call counts once per id across all files. A `quotaLimits`
  entry appears when a call hits a plan limit (status, type, reset time). `custom-title` entries name the chat.
- Codex (the ChatGPT desktop app's Codex, its CLI and IDE extension): `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` and
  `archived_sessions`. The first line (`session_meta`) has the session id and cwd; a `token_usage_record` per reply has the
  model and exact usage. Older versions only wrote `token_count` events with a running total, counted as deltas. Those
  events also carry the plan's `rate_limits` (used percent of the window, reset time). `session_index.jsonl` names chats.

Not covered, because nothing about them is stored on this machine: ordinary chats on chatgpt.com and claude.ai or in their
apps, and API use by other programs.

Everything is read, whatever its folder; summarize() can narrow it to this project. (Reading only the project's files was
the earlier way: it left out most use, and the plan limits, which are per account, went stale.) Files untouched for
WINDOW_DAYS are skipped. Reading is incremental: `.runs/usage-cache-2.json` keeps each file's byte offset and per-day,
per-model sums, so a refresh reads only new lines (the first scan of a week of logs reads a few GB and takes minutes;
lines are prefiltered by substring before JSON parsing).

Cache reads are kept apart from the rest ("new" tokens: input, cache writes, output). A long chat sends its whole history
with every call, so cache reads are nearly all of any total and say little about use.
"""
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from broker_state import HERE, REPOSITORY

WINDOW_DAYS = 7
CACHE = HERE / ".runs" / "usage-cache-2.json"  # its own name: an older dashboard still open keeps writing the first
CACHE_VERSION = 2
CLAUDE_ROOT = Path.home() / ".claude" / "projects"
CODEX_HOME = Path.home() / ".codex"
TOOLS = ("claude", "codex")
INPUT, CACHE_WRITE, CACHE_READ, OUTPUT, CALLS, IMAGES = range(6)  # a bucket's fields
IMAGE = re.compile(r'"type":\s*"image"')
STAMP = re.compile(r'"timestamp":\s*"([^"]+)"')


@lru_cache(maxsize=4096)
def _local_day(minute):
    try:
        return datetime.fromisoformat(minute + "+00:00").astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return "unknown"


def _day(timestamp):
    """The day here, not in UTC, which the transcripts use."""
    return _local_day((timestamp or "")[:16])


def new_tokens(sums):
    return sums[INPUT] + sums[CACHE_WRITE] + sums[OUTPUT]


def _new_record(kind, path, number=0):
    return {"number": number, "kind": kind, "path": str(path), "offset": 0, "session": None, "title": None, "cwd": None, "model": None,
            "buckets": {}, "last": None, "prev_total": None, "limits": None, "parent": None, "origin": None}


def _add(record, day, model, values, calls=1, images=0):
    bucket = record["buckets"].setdefault(f"{day}|{model or '?'}", [0] * 6)
    for index, value in enumerate((*values, calls, images)):
        bucket[index] += int(value or 0)


def _complete_lines(path, offset):
    """New complete lines from offset; returns (lines, new offset). A half-written last line waits for next time."""
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    return data[:end + 1].decode("utf-8", errors="replace").splitlines(), offset + end + 1


def _read_claude(record, path, seen):
    """seen: {message id: number of the file it was counted in}, shared by all files."""
    lines, record["offset"] = _complete_lines(path, record["offset"])
    for line in lines:
        if '"custom-title"' in line and '"customTitle"' in line:
            try:
                record["title"] = json.loads(line).get("customTitle") or record["title"]
            except ValueError:
                pass
            continue
        if line.startswith('{"type":"user"') or '"type":"user"' in line[:200]:
            images = len(IMAGE.findall(line))
            stamp = STAMP.search(line) if images else None
            if stamp:
                _add(record, _day(stamp.group(1)), record["model"], (0, 0, 0, 0), calls=0, images=images)
            continue
        if '"type":"assistant"' not in line or '"usage"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") or {}
        usage, stamp = message.get("usage"), entry.get("timestamp")
        message_id = message.get("id") or entry.get("requestId")
        record["session"] = record["session"] or entry.get("sessionId")
        record["cwd"] = record["cwd"] or entry.get("cwd")  # where it started: a chat can cd into subfolders
        if entry.get("quotaLimits"):
            record["limits"] = {"source": "claude", "at": stamp, **entry["quotaLimits"]}
        if not usage or message_id in seen or message.get("model") == "<synthetic>":  # Claude Code's own error text
            continue
        if message_id:
            seen[message_id] = record["number"]
        record["model"] = message.get("model") or record["model"]
        record["last"] = stamp or record["last"]
        _add(record, _day(stamp), message.get("model"), (
            usage.get("input_tokens"), usage.get("cache_creation_input_tokens"),
            usage.get("cache_read_input_tokens"), usage.get("output_tokens")))


def _read_codex(record, path, seen):
    lines, record["offset"] = _complete_lines(path, record["offset"])
    for line in lines:
        head = line[:400]
        exact = '"token_usage_record"' in head
        if not exact and not any(word in head for word in ('"session_meta"', '"turn_context"', '"token_count"')):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        payload, stamp = entry.get("payload") or {}, entry.get("timestamp")
        if entry.get("type") == "session_meta":
            if record["session"] is None:
                record["session"], record["cwd"] = payload.get("id"), payload.get("cwd")
                record["origin"] = payload.get("originator")
                root = payload.get("session_id")
                record["parent"] = root if root and root != payload.get("id") else None  # a subagent's thread
            continue
        if entry.get("type") == "turn_context":
            record["model"] = payload.get("model") or record["model"]
            continue
        if exact:
            total, used, model = payload.get("thread_token_usage"), payload.get("usage"), payload.get("model")
            response = payload.get("response_id")
            if response and response in seen:
                record["prev_total"] = total or record["prev_total"]
                continue
            if response:
                seen[response] = record["number"]
        else:
            total, used, model = (payload.get("info") or {}).get("total_token_usage"), None, record["model"]
            if payload.get("rate_limits"):
                record["limits"] = {"source": "codex", "at": stamp, **payload["rate_limits"]}
        if total and not used:
            previous = record["prev_total"] or {}
            used = {key: int(total.get(key) or 0) - int(previous.get(key) or 0) for key in total}
        record["prev_total"] = total or record["prev_total"]  # the token_count after a record then adds nothing
        if not used or used.get("total_tokens", 0) <= 0:
            continue
        record["last"] = stamp or record["last"]
        cached, written = used.get("cached_input_tokens") or 0, used.get("cache_write_input_tokens") or 0
        # Codex's input_tokens includes both; Claude's doesn't.
        _add(record, _day(stamp), model or record["model"], (
            max(0, (used.get("input_tokens") or 0) - cached - written), written, cached, used.get("output_tokens")))


def _files():
    for path in CLAUDE_ROOT.glob("*/*.jsonl"):
        yield "claude", path, None
    for path in CLAUDE_ROOT.glob("*/*/subagents/**/*.jsonl"):
        yield "claude", path, path.relative_to(CLAUDE_ROOT).parts[1]
    for folder in ("sessions", "archived_sessions"):
        for path in (CODEX_HOME / folder).rglob("*.jsonl"):
            yield "codex", path, None


def _codex_titles():
    titles = {}
    try:
        with open(CODEX_HOME / "session_index.jsonl", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                    titles[row["id"]] = row.get("thread_name")
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return titles


def _load():
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        if data.get("version") == CACHE_VERSION:
            return data
    except (OSError, ValueError):
        pass
    return {"version": CACHE_VERSION, "files": {}, "seen": {}, "titles": {}, "next": 0}


def _save(data):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    temp = CACHE.with_name(f"{CACHE.name}.{uuid4().hex}.tmp")  # two dashboards can save at once
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, CACHE)
    except OSError:
        temp.unlink(missing_ok=True)  # the next refresh saves again


def refresh_apart():
    """refresh() in a process of its own, then its data. The first scan reads for minutes, and in a thread it would hold
    up the dashboard's window the whole time."""
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--refresh"], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError((result.stderr or "the scan stopped").strip().splitlines()[-1])
    return _load()


def refresh(window_days=WINDOW_DAYS):
    """Read new transcript lines; returns the cache data."""
    data = _load()
    files, seen = data["files"], data["seen"]
    cutoff = time.time() - window_days * 86400
    found = []
    for kind, path, parent in _files():
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime >= cutoff:
            found.append((stat.st_ctime, str(path), kind, path, parent, stat.st_size))
    live = {key for _, key, *_ in found}

    def forget(gone):
        for message_id in [message_id for message_id, owner in seen.items() if owner in gone]:
            del seen[message_id]

    stale = {key for _, key, *_, size in found if key in files and size < files[key]["offset"]}  # rewritten: read again
    if dropped := (set(files) - live) | stale:
        forget({files[key]["number"] for key in dropped})
        for key in dropped:
            files.pop(key, None)
    # Oldest first, so a reply copied into a later chat counts for the chat that made it.
    for _, key, kind, path, parent, size in sorted(found, key=lambda item: item[:2]):
        record = files.get(key)
        if record is None:
            record = files[key] = _new_record(kind, path, data["next"])
            record["parent"] = parent
            data["next"] += 1
        if size == record["offset"]:
            continue
        try:
            (_read_claude if kind == "claude" else _read_codex)(record, path, seen)
        except OSError:
            continue
    data["titles"] = _codex_titles()
    data["scanned_at"] = time.time()
    _save(data)
    return data


def is_project(cwd, worktrees):
    low = (cwd or "").lower()
    return REPOSITORY.name.lower() in low or any(low.startswith(str(path).lower().rstrip("\\/")) for path in worktrees)


def _worktree_of(cwd, worktrees):
    low = (cwd or "").lower()
    best = None
    for path in worktrees:
        root = str(path).lower().rstrip("\\/")
        if (low == root or low.startswith(root + "\\") or low.startswith(root + "/")) and (
                best is None or len(root) > len(str(best))):
            best = path
    return str(best) if best else (cwd or "?")


def summarize(data, worktrees, days=1, project_only=False):
    """Totals for the last `days` calendar days (1 = today). Every sum is a list indexed by INPUT ... IMAGES.
    {"tools": {tool: sums}, "folders": {path: {tool: sums}}, "chats": [...], "limits": {tool: ...}, "since", "scanned_at"}.
    The limits are the account's, whatever the scope."""
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - (days - 1) * 86400))
    titles = data.get("titles", {})
    chats, limits = {}, {}
    for record in data["files"].values():
        tool, limit = record["kind"], record["limits"]
        if limit and (tool not in limits or (limit.get("at") or "") > (limits[tool].get("at") or "")):
            limits[tool] = limit
        if project_only and not is_project(record["cwd"], worktrees):
            continue
        sums, models = [0] * 6, defaultdict(int)
        for key, values in record["buckets"].items():
            day, model = key.split("|", 1)
            if day >= since and day != "unknown":
                sums = [one + other for one, other in zip(sums, values)]
                models[model] += new_tokens(values)
        if not any(sums):
            continue
        folder = _worktree_of(record["cwd"], worktrees)
        session = record["parent"] or record["session"] or Path(record["path"]).stem
        runs = record["origin"] == "codex_exec"  # `codex exec` starts a session per run: one row per folder, not thousands
        chat = chats.setdefault((tool, folder, "exec") if runs else (tool, session), {
            "tool": tool, "session": session, "title": None, "folder": None, "sums": [0] * 6, "runs": 0,
            "models": defaultdict(int), "last": None, "subagent_tokens": 0})
        chat["runs"] += int(runs)
        if record["parent"] and not runs:
            chat["subagent_tokens"] += new_tokens(sums)
        else:
            chat["title"] = titles.get(session) or record["title"] or chat["title"]
            chat["folder"] = folder
        chat["fallback"] = folder
        chat["sums"] = [one + other for one, other in zip(chat["sums"], sums)]
        for model, value in models.items():
            chat["models"][model] += value
        chat["last"] = max(filter(None, [chat["last"], record["last"]]), default=None)
    tools = {tool: [0] * 6 for tool in TOOLS}
    folders = defaultdict(lambda: {tool: [0] * 6 for tool in TOOLS})
    for chat in chats.values():
        chat["folder"] = chat["folder"] or chat.pop("fallback")
        chat["model"] = max(chat["models"], key=chat["models"].get, default="?")
        chat["models"] = dict(chat["models"])
        for target in (tools, folders[chat["folder"]]):
            target[chat["tool"]] = [one + other for one, other in zip(target[chat["tool"]], chat["sums"])]
    return {"since": since, "chats": sorted(chats.values(), key=lambda chat: -new_tokens(chat["sums"])), "tools": tools,
            "folders": dict(folders), "limits": limits, "scanned_at": data.get("scanned_at")}


def short(number):
    number = float(number or 0)
    for unit, size in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(number) >= size:
            return f"{number / size:.1f}{unit}"
    return str(int(number))


if __name__ == "__main__":
    if sys.argv[1:] == ["--refresh"]:  # the dashboard's first scan, in a process of its own
        refresh()
        sys.exit()
    from broker_state import worktrees as list_worktrees
    paths = [row["path"] for row in list_worktrees()]
    started = time.time()
    data = refresh()
    days = next((int(value) for value in sys.argv[1:] if value.isdigit()), 1)
    report = summarize(data, paths, days, project_only="--project" in sys.argv)
    print(f"scan {time.time() - started:.1f} s; since {report['since']}; new tokens (cache reads)")
    for tool, sums in report["tools"].items():
        print(f"{short(new_tokens(sums)):>8} ({short(sums[CACHE_READ])})  {tool}, {sums[CALLS]} calls")
    for path, by_tool in sorted(report["folders"].items(), key=lambda item: -sum(map(new_tokens, item[1].values()))):
        print(f"{short(sum(map(new_tokens, by_tool.values()))):>8}  {path}")
    for chat in report["chats"][:15]:
        print(f"{short(new_tokens(chat['sums'])):>8} {chat['tool']:<6} {chat['model']:<18} {str(chat['title'])[:40]:<40} "
              f"{chat['runs'] or ''}")
    print(json.dumps(report["limits"], indent=1)[:800])
