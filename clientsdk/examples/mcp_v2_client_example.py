#!/usr/bin/env python3
# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
SAJHA from the official MCP Python SDK, version 2.x (``pip install "mcp>=2"``).

``mcp.Client`` negotiates the protocol: ``mode="auto"`` uses the stateless MCP 2026-07-28 when the
server offers it (SAJHA does), ``mode="legacy"`` the session-based 2025-11-25. It also runs SAJHA over
stdio, as a desktop client would. Guide: docs/clients/Python MCP Clients.md.

    export SAJHA_URL=http://localhost:3002 SAJHA_API_KEY=sja_...      # or SAJHA_TOKEN=<a sign-in token>
    python mcp_v2_client_example.py                 # Streamable HTTP, MCP 2026-07-28
    python mcp_v2_client_example.py --legacy        # Streamable HTTP, MCP 2025-11-25
    python mcp_v2_client_example.py --stdio /path/to/sajhamcpserver      # SAJHA over stdio, as admin
"""

import asyncio
import json
import os
import sys

import mcp
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

URL = os.environ.get("SAJHA_URL", "http://localhost:3002").rstrip("/")
HEADERS = ({"X-API-Key": os.environ["SAJHA_API_KEY"]} if os.environ.get("SAJHA_API_KEY")
           else {"Authorization": f"Bearer {os.environ.get('SAJHA_TOKEN', '')}"})


def data_of(result):
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


async def demo(client: mcp.Client) -> None:
    print("protocol", client.protocol_version)

    tools, cursor = [], None
    while True:
        page = await client.list_tools(cursor=cursor)
        tools += page.tools
        cursor = page.next_cursor
        if not cursor:
            break
    print(len(tools), "tools")

    result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
    print("future value", data_of(result)["future_value"])
    # Arguments that do not fit the input schema: on 2026-07-28 a protocol error (-32602, raised),
    # on 2025-11-25 a tool error (isError)
    try:
        bad = await client.call_tool("calc_future_value", {"present_value": "abc"})
        print("invalid arguments -> isError:", bad.is_error)
    except mcp.MCPError as e:
        print("invalid arguments -> error", e.error.code if hasattr(e, "error") else "", str(e)[:80])

    prompts = (await client.list_prompts()).prompts
    print(len(prompts), "prompts")
    catalog = await client.read_resource("sajha://tools/catalog")
    print("tool catalog resource:", len(catalog.contents[0].text), "characters")
    # ping and logging/setLevel were removed in MCP 2026-07-28 (logging is per request there); the
    # 2.x SDK still offers send_ping() for 2025-11-25 sessions, with a deprecation warning

    if any(t.name == "sajha_stream_read" for t in tools):
        opened = data_of(await client.call_tool("sajha_events_stream", {"mode": "events"}))
        read = data_of(await client.call_tool("sajha_stream_read", {
            "stream_id": opened["stream_id"], "cursor": opened["cursor"], "wait_ms": 2000}))
        print("stream read:", len(read.get("events", [])), "events, stop_reason", read["stop_reason"])
        await client.call_tool("sajha_stream_close", {"stream_id": opened["stream_id"]})


async def main() -> None:
    if "--stdio" in sys.argv:
        repo = sys.argv[sys.argv.index("--stdio") + 1]
        server = StdioServerParameters(command=os.path.join(repo, ".venv", "bin", "python"),
                                       args=["run_sajha_web.py", "--stdio", "--user", "admin"], cwd=repo)
        async with mcp.Client(server) as client:
            await demo(client)
        return
    mode = "legacy" if "--legacy" in sys.argv else "auto"
    http = create_mcp_http_client(headers=HEADERS)
    async with mcp.Client(streamable_http_client(f"{URL}/mcp", http_client=http), mode=mode) as client:
        await demo(client)


if __name__ == "__main__":
    asyncio.run(main())
