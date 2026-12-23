"""broker.LazyUpstream against a stand-in for Unity's MCP server (never the real one, never the editor)."""
import asyncio
import sys
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import broker
from mcp import StdioServerParameters, types

STAND_IN = '''
import asyncio, os, sys, time
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

server = Server("stand-in")
time.sleep(float(sys.argv[1]))

@server.list_tools()
async def tools():
    return [types.Tool(name=name, inputSchema={"type": "object"}) for name in ("pid", "die", "fail", "hang")]

@server.call_tool()
async def call(name, arguments):
    if name == "die":
        os._exit(3)
    if name == "hang":
        await asyncio.sleep(60)
    if name == "fail":
        raise ValueError("an ordinary tool error")
    return [types.TextContent(type="text", text=str(os.getpid()))]

async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())

asyncio.run(main())
'''
MISSING = StdioServerParameters(command="C:/nowhere/uvx.exe", args=[])


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    monkeypatch.setattr(broker.LazyUpstream, "CACHE", tmp_path / "tools.json")
    monkeypatch.setattr(broker.LazyUpstream, "RETRY_SECONDS", 0.3)
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    return lambda delay=0: StdioServerParameters(command=sys.executable, args=[str(script), str(delay)])


async def use(upstream, name="pid"):
    async with upstream.use() as session:
        return (await session.call_tool(name, {})).content[0].text


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 45))


async def close(upstream):
    upstream.stop.set()
    await asyncio.wait([upstream.task], timeout=10)
    assert upstream.task.done()


def test_a_failed_start_is_tried_again_by_the_next_call(stand_in):
    async def scenario():
        upstream = broker.LazyUpstream(MISSING)
        upstream.start()
        for _ in range(2):
            with pytest.raises(RuntimeError, match="failed to start: .*cannot find.*tries again"):
                await upstream.session()
        attempts, start = [], upstream.start
        upstream.start = lambda: attempts.append(time.monotonic()) or start()
        failed_at = upstream.retry_at - upstream.RETRY_SECONDS
        upstream.params = stand_in()  # the cause is fixed
        pids = await asyncio.gather(use(upstream), use(upstream), use(upstream))
        assert len(set(pids)) == 1 and len(attempts) == 1  # calls at the same time share one attempt
        assert attempts[0] - failed_at >= upstream.RETRY_SECONDS - 0.05
        await close(upstream)
    run(scenario)


def test_a_server_that_died_while_idle_is_replaced(stand_in):
    async def scenario():
        upstream = broker.LazyUpstream(stand_in())
        upstream.start()
        first = await use(upstream)
        psutil.Process(int(first)).kill()
        while upstream.state != "down":
            await asyncio.sleep(0.05)
        assert "stopped" in str(upstream.error)
        assert await use(upstream) != first
        await close(upstream)
    run(scenario)


def test_a_server_that_dies_during_a_call_says_so_and_is_replaced(stand_in):
    async def scenario():
        upstream = broker.LazyUpstream(stand_in())
        upstream.start()
        first = await use(upstream)
        assert "ordinary" in await use(upstream, "fail")  # a tool's own error is no lost connection
        assert await use(upstream) == first
        with pytest.raises(RuntimeError, match="may or may not have run"):
            await use(upstream, "die")
        assert await use(upstream) != first
        await close(upstream)
    run(scenario)


def test_a_restart_replaces_a_live_connection_but_not_one_still_starting(stand_in):
    async def scenario():
        upstream = broker.LazyUpstream(stand_in(1))
        starting = upstream.start()
        await asyncio.sleep(0.2)
        await upstream.restart()
        assert upstream.task is starting
        first = await use(upstream)
        waiting = asyncio.create_task(use(upstream, "hang"))
        await asyncio.sleep(0.3)
        await upstream.restart()
        with pytest.raises(RuntimeError, match="may or may not have run"):
            await asyncio.wait_for(waiting, 5)  # another call on the old connection isn't left hanging
        assert upstream.calls == {} and starting.done() and await use(upstream) != first
        assert not psutil.pid_exists(int(first))
        await close(upstream)
    run(scenario)


def test_an_editor_call_recovers_through_the_broker(stand_in, tmp_path, monkeypatch):
    """The real call handler, with only the editor's identity and the files it writes replaced."""
    async def editor_id(session, root):
        return "Stand-in@1"

    monkeypatch.setattr(broker, "editor_id", editor_id)
    monkeypatch.setattr(broker, "check_development_branch", lambda route: None)
    monkeypatch.setattr(broker, "with_compile_note", lambda result: result)
    monkeypatch.setattr(broker.lease, "blocking_lease", lambda: None)
    for module in (broker, broker.editor_holder):
        monkeypatch.setattr(module, "HERE", tmp_path)
    monkeypatch.setattr(broker.activity, "RUNS", tmp_path / ".runs")
    monkeypatch.setattr(broker.activity, "LOG", tmp_path / ".runs" / "activity.jsonl")
    monkeypatch.setattr(broker.activity, "LAST_EDITOR", tmp_path / "editor-last-activity")

    async def scenario():
        upstream = broker.LazyUpstream(stand_in())
        upstream.start()
        handler = broker.create_editor_server(upstream, tmp_path, {"name": "main"}).request_handlers[types.CallToolRequest]

        async def call(name):
            result = (await handler(types.CallToolRequest(params={"name": name, "arguments": {}}))).root
            return result.isError, result.content[0].text

        failed, first = await call("pid")
        assert not failed and first.isdigit()
        failed, message = await call("die")
        assert failed and "may or may not have run" in message
        failed, second = await call("pid")  # the editor lock was freed, and the connection is new
        assert not failed and second.isdigit() and second != first
        await close(upstream)
    run(scenario)


def test_a_start_that_never_answers_is_given_up(stand_in, monkeypatch):
    monkeypatch.setattr(broker.LazyUpstream, "CONNECT_SECONDS", 0.5)
    monkeypatch.setattr(broker.LazyUpstream, "START_SECONDS", 1.5)

    async def scenario():
        upstream = broker.LazyUpstream(stand_in(30))
        upstream.start()
        with pytest.raises(RuntimeError, match="did not start within 0.5 s"):
            await upstream.session()
        assert upstream.state == "connecting"  # one impatient call doesn't end the attempt
        while upstream.state != "down":
            await asyncio.sleep(0.05)
        assert "did not answer within 1.5 s" in str(upstream.error)
        await asyncio.wait([upstream.task], timeout=10)
    run(scenario)
