"""Start the real server over stdio and list its tools. No network needed."""

import asyncio
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"


async def list_tools(extra):
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=extra)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return (await session.list_tools()).tools


@pytest.mark.parametrize("extra, writable", [({}, False), ({"GITHUB_MCP_ALLOW_WRITE": "1"}, True)])
def test_stdio_list_tools(extra, writable):
    tools = asyncio.run(asyncio.wait_for(list_tools(extra), 30))
    names = {t.name for t in tools}
    assert len(names) == 6 + writable
    assert ("create_issue" in names) is writable
    assert all(t.annotations.read_only_hint for t in tools if t.name != "create_issue")
