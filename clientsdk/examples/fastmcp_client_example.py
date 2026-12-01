#!/usr/bin/env python3
# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
SAJHA from FastMCP's client (``pip install fastmcp``).

``fastmcp.Client`` over Streamable HTTP: it follows tools/list pagination itself and raises on a failed
tool call (``raise_on_error=False`` returns the result instead). Guide: docs/clients/Python MCP Clients.md.

    export SAJHA_URL=http://localhost:3002 SAJHA_API_KEY=sja_...      # or SAJHA_TOKEN=<a sign-in token>
    python fastmcp_client_example.py
"""

import asyncio
import json
import os

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

URL = os.environ.get("SAJHA_URL", "http://localhost:3002").rstrip("/")
HEADERS = ({"X-API-Key": os.environ["SAJHA_API_KEY"]} if os.environ.get("SAJHA_API_KEY")
           else {"Authorization": f"Bearer {os.environ.get('SAJHA_TOKEN', '')}"})


def data_of(result):
    """A tool result's JSON: structured_content when the tool has an output schema, else its text."""
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


async def main() -> None:
    async with Client(StreamableHttpTransport(f"{URL}/mcp", headers=HEADERS)) as client:
        tools = await client.list_tools()                       # every page
        print(len(tools), "tools")

        result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
        print("future value", data_of(result)["future_value"])
        try:
            await client.call_tool("calc_future_value", {"present_value": "abc"})
        except Exception as e:                                    # a refused call raises
            print("invalid arguments ->", type(e).__name__, str(e)[:80])

        prompts = await client.list_prompts()
        print(len(prompts), "prompts")
        catalog = await client.read_resource("sajha://tools/catalog")
        print("tool catalog resource:", len(catalog[0].text), "characters")

        if any(t.name == "sajha_stream_read" for t in tools):
            opened = data_of(await client.call_tool("sajha_events_stream", {"mode": "events"}))
            read = data_of(await client.call_tool("sajha_stream_read", {
                "stream_id": opened["stream_id"], "cursor": opened["cursor"], "wait_ms": 2000}))
            print("stream read:", len(read.get("events", [])), "events, stop_reason", read["stop_reason"])
            await client.call_tool("sajha_stream_close", {"stream_id": opened["stream_id"]})


if __name__ == "__main__":
    asyncio.run(main())
