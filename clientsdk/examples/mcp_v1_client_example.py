#!/usr/bin/env python3
# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
SAJHA from the official MCP Python SDK, version 1.x (``pip install "mcp<2"``).

The 1.x SDK speaks the session-based protocol (MCP 2025-11-25 and earlier, ``initialize`` first) over
Streamable HTTP (``<url>/mcp``) or the older HTTP+SSE transport (``<url>/mcp/sse``). It is the SDK many
agent frameworks still use. Guide: docs/clients/Python MCP Clients.md.

    export SAJHA_URL=http://localhost:3002 SAJHA_API_KEY=sja_...      # or SAJHA_TOKEN=<a sign-in token>
    python mcp_v1_client_example.py            # Streamable HTTP
    python mcp_v1_client_example.py --sse      # the older HTTP+SSE transport
"""

import asyncio
import json
import os
import sys

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("SAJHA_URL", "http://localhost:3002").rstrip("/")
# an API key in X-API-Key, or a sign-in token (POST /api/auth/login) as a bearer token
HEADERS = ({"X-API-Key": os.environ["SAJHA_API_KEY"]} if os.environ.get("SAJHA_API_KEY")
           else {"Authorization": f"Bearer {os.environ['SAJHA_TOKEN']}"})


def data_of(result):
    """A tool result's JSON: structuredContent when the tool has an output schema, else its text."""
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


async def demo(session: ClientSession) -> None:
    init = await session.initialize()
    print("protocol", init.protocolVersion, "server", init.serverInfo.name, init.serverInfo.version)

    # tools/list is paginated (100 per page): follow nextCursor
    tools, cursor = [], None
    while True:
        page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
        tools += page.tools
        cursor = page.nextCursor
        if not cursor:
            break
    print(len(tools), "tools")

    # a call: failures of the tool come back as isError, not as an exception
    result = await session.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
    print("future value", data_of(result)["future_value"])
    bad = await session.call_tool("calc_future_value", {"present_value": "abc"})
    print("invalid arguments -> isError:", bad.isError, "-", bad.content[0].text[:80])

    # prompts and resources
    prompts = (await session.list_prompts()).prompts
    print(len(prompts), "prompts, e.g.", prompts[0].name if prompts else "-")
    catalog = await session.read_resource("sajha://tools/catalog")
    print("tool catalog resource:", len(catalog.contents[0].text), "characters")

    # a streaming tool (when streams are on): open, read with the cursor, close
    if any(t.name == "sajha_stream_read" for t in tools):
        opened = data_of(await session.call_tool("sajha_events_stream", {"mode": "events"}))
        read = data_of(await session.call_tool("sajha_stream_read", {
            "stream_id": opened["stream_id"], "cursor": opened["cursor"], "wait_ms": 2000}))
        print("stream read:", len(read.get("events", [])), "events, stop_reason", read["stop_reason"])
        await session.call_tool("sajha_stream_close", {"stream_id": opened["stream_id"]})


async def main() -> None:
    if "--sse" in sys.argv:
        async with sse_client(f"{URL}/mcp/sse", headers=HEADERS) as (read, write):
            async with ClientSession(read, write) as session:
                await demo(session)
    else:
        async with streamablehttp_client(f"{URL}/mcp", headers=HEADERS) as (read, write, _session_id):
            async with ClientSession(read, write) as session:
                await demo(session)


if __name__ == "__main__":
    asyncio.run(main())
