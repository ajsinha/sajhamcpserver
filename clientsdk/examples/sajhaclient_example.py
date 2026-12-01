#!/usr/bin/env python3
# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
SAJHA from its own Python client, ``sajhaclient`` (``pip install 'sajhaclient[mcp]'``, or from this
checkout: ``pip install -e clientsdk[mcp]``).

``SajhaMCPClient`` (async) and ``SajhaMCPSyncClient`` (blocking) run the official MCP SDK underneath and
negotiate the protocol era themselves; they add SAJHA extras: stream helpers (``open_stream``,
``watch``), health, tool schemas and metrics, and the REST and A2A clients on the same credentials.
``SajhaClient`` is the plain REST client. Guides: docs/clients/Python MCP Clients.md (side by side with the
standard clients) and docs/clients/Client SDK Guide.md (every member).

    export SAJHA_URL=http://localhost:3002 SAJHA_API_KEY=sja_...      # or SAJHA_TOKEN=<a sign-in token>
    python sajhaclient_example.py
"""

import asyncio
import os

from sajhaclient import SajhaClient, SajhaConfig, SajhaMCPClient, SajhaMCPSyncClient

URL = os.environ.get("SAJHA_URL", "http://localhost:3002").rstrip("/")
AUTH = ({"api_key": os.environ["SAJHA_API_KEY"]} if os.environ.get("SAJHA_API_KEY")
        else {"jwt_token": os.environ.get("SAJHA_TOKEN", "")})


async def async_demo() -> None:
    async with SajhaMCPClient(URL, **AUTH) as client:
        print("protocol", client.negotiated_protocol_version)
        tools = await client.list_all_tools()                    # follows pagination
        print(len(tools), "tools")

        result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
        print("future value", result.structured_content["future_value"])
        try:
            bad = await client.call_tool("calc_future_value", {"present_value": "abc"})
            print("invalid arguments -> isError:", bad.is_error)     # 2025-11-25: a tool error
        except Exception as e:                                       # 2026-07-28: -32602, raised
            print("invalid arguments ->", type(e).__name__, str(e)[:80])

        prompts = await client.list_all_prompts()
        print(len(prompts), "prompts")
        catalog = await client.read_resource("sajha://tools/catalog")
        print("tool catalog resource:", len(catalog.contents[0].text), "characters")

        # SAJHA extras on the same object
        print("health", (await client.health()).get("status"))

        # streaming tools: the helper keeps the cursor and closes the stream
        if any(t.name == "sajha_stream_read" for t in tools):
            async with await client.open_stream("sajha_events_stream", mode="events") as stream:
                r = await stream.read(wait_ms=2000)
                print("stream read:", len(r.get("events", [])), "events, stop_reason", r["stop_reason"])


def sync_demo() -> None:
    with SajhaMCPSyncClient(URL, **AUTH) as client:              # the same, blocking
        print("sync protocol", client.negotiated_protocol_version)
        if any(s["tool"] == "sajha_events_stream" for s in client.stream_sources()):
            with client.open_stream("sajha_events_stream", mode="digest") as stream:
                print("digest of SAJHA's own events:", stream.first.get("digest", {}).get("count"), "events")


def rest_demo() -> None:
    rest = SajhaClient(SajhaConfig(base_url=URL, **AUTH))        # plain REST, no MCP
    out = rest.execute_tool("calc_future_value", present_value=1000, rate=5, years=10)
    print("REST future value", (out.get("result") or out).get("future_value"))


if __name__ == "__main__":
    asyncio.run(async_demo())
    sync_demo()
    rest_demo()
