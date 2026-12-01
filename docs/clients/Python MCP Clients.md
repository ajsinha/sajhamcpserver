# SAJHA MCP Server — Python MCP Clients

SAJHA is a standard MCP server, so the MCP clients the Python ecosystem already uses work with it
unchanged. This guide shows, side by side, how to connect the three most common ones (the official MCP
Python SDK in its 1.x line, which most agent frameworks still depend on, its 2.x line, and FastMCP's
client) and SAJHA's own client, `sajhaclient`, which runs the official SDK underneath and adds SAJHA
extras. Every member of `sajhaclient` is in the [Client SDK Guide](Client%20SDK%20Guide.md); the command
line is [Command Line](Command%20Line.md).

Each section has a runnable example in `clientsdk/examples/`. Every example was run as written
against a live SAJHA server, and each one does the same things: connect, list every tool (following
pagination), call a tool, show how a refused call comes back, list prompts, read a resource, and open,
read and close a [streaming tool](../architecture/Streaming%20Tools.md) when streams are on.

---

## 1. What you need

- A running SAJHA server ([Quick Start](../getting-started/Quick%20Start.md)); its MCP endpoint is
  `<server>/mcp`.
- A credential. Either an API key (from `/account/apikeys`), sent as `X-API-Key: sja_...`, or a
  sign-in token from `POST /api/auth/login`, sent as `Authorization: Bearer <token>`
  ([API Reference](../protocol/API%20Reference.md), "Authentication"). SAJHA runs `tools/call` only
  for an authenticated caller.
- The examples read `SAJHA_URL` and `SAJHA_API_KEY` (or `SAJHA_TOKEN`) from the environment:

```bash
export SAJHA_URL=http://localhost:3002
export SAJHA_API_KEY=sja_...
```

## 2. Which protocol each client speaks

SAJHA serves both MCP protocol eras on one endpoint and picks per request
([MCP Protocol Guide](../protocol/MCP%20Protocol%20Guide.md)).

| Client | Package | Protocol it uses with SAJHA | Transports |
|---|---|---|---|
| Official SDK 1.x | `mcp<2` | 2025-11-25 (session: `initialize` first) | Streamable HTTP (`/mcp`), HTTP+SSE (`/mcp/sse`), stdio |
| Official SDK 2.x | `mcp>=2` | 2026-07-28 (stateless) with `mode="auto"`; 2025-11-25 with `mode="legacy"` | Streamable HTTP, HTTP+SSE, stdio |
| FastMCP | `fastmcp` | as the official SDK it runs on | Streamable HTTP, stdio |
| SAJHA's client (`SajhaMCPClient`, `SajhaMCPSyncClient`) | `sajhaclient[mcp]` (in `clientsdk/`) | as the official 2.x SDK it runs on; `mode="auto"` by default | Streamable HTTP; REST (`SajhaClient`), A2A and WebSocket clients beside it |

Two differences between the eras show in client code:

- **Arguments that do not fit a tool's input schema.** On 2026-07-28 the call is refused with a
  protocol error (`-32602`), which the SDKs raise; on 2025-11-25 it is a tool result with `isError`.
- **`ping` and `logging/setLevel`** were removed in 2026-07-28 (logging is asked per request there);
  SAJHA answers them with "Method not found" on that protocol and normally on 2025-11-25.

A tool's result carries its JSON as `structuredContent` when the tool declares an output schema, and
as text otherwise (the streaming tools return text). Each example has a small `data_of` helper that
reads either.

## 3. Official MCP Python SDK 1.x

`pip install "mcp<2"` — example `clientsdk/examples/mcp_v1_client_example.py`
(`--sse` for the older transport).

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

headers = {"X-API-Key": os.environ["SAJHA_API_KEY"]}
async with streamablehttp_client(f"{url}/mcp", headers=headers) as (read, write, _session_id):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools, cursor = [], None
        while True:                                     # tools/list is paginated
            page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
            tools += page.tools
            cursor = page.nextCursor
            if not cursor:
                break
        result = await session.call_tool("calc_future_value",
                                         {"present_value": 1000, "rate": 5, "years": 10})
        print(result.structuredContent["future_value"])           # 1628.89
```

For the older HTTP+SSE transport use `sse_client(f"{url}/mcp/sse", headers=headers)`, which yields
`(read, write)`. A failed tool call is a result with `isError: True`, not an exception.

## 4. Official MCP Python SDK 2.x

`pip install "mcp>=2"` — example `clientsdk/examples/mcp_v2_client_example.py`
(`--legacy` for 2025-11-25, `--stdio <checkout>` for stdio).

```python
import mcp
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

http = create_mcp_http_client(headers={"X-API-Key": os.environ["SAJHA_API_KEY"]})
async with mcp.Client(streamable_http_client(f"{url}/mcp", http_client=http), mode="auto") as client:
    print(client.protocol_version)                       # 2026-07-28
    page = await client.list_tools()                     # then follow page.next_cursor
    result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
    try:
        await client.call_tool("calc_future_value", {"present_value": "abc"})
    except mcp.MCPError as e:                            # -32602 on 2026-07-28
        print(e)
```

Over stdio the client starts SAJHA itself, as a desktop client does
([Command Line](Command%20Line.md), "Desktop clients"):

```python
from mcp.client.stdio import StdioServerParameters

server = StdioServerParameters(command=".venv/bin/python",
                               args=["run_sajha_web.py", "--stdio", "--user", "admin"], cwd=checkout)
async with mcp.Client(server) as client:
    ...
```

## 5. FastMCP

`pip install fastmcp` — example `clientsdk/examples/fastmcp_client_example.py`.

```python
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

transport = StreamableHttpTransport(f"{url}/mcp", headers={"X-API-Key": os.environ["SAJHA_API_KEY"]})
async with Client(transport) as client:
    tools = await client.list_tools()                    # FastMCP follows pagination itself
    result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
    print(result.structured_content["future_value"])
```

FastMCP raises when a call is refused; `raise_on_error=False` on `call_tool` returns a tool error as a
result instead.

## 6. SAJHA's own client: sajhaclient

`pip install 'sajhaclient[mcp]'` (from this repository: `pip install -e 'clientsdk[mcp]'`) — example
`clientsdk/examples/sajhaclient_example.py`.

`SajhaMCPClient` (async) and `SajhaMCPSyncClient` (blocking) take the credential as a keyword
(`api_key=`, `jwt_token=`, or `username=` and `password=`), negotiate the protocol era themselves, follow
pagination for you, and add SAJHA extras on the same object: the stream helpers, `health()`,
`tool_schema()`, `tool_metrics()`, and the REST and A2A clients as `client.rest` and `client.a2a`.

```python
from sajhaclient import SajhaMCPClient, SajhaMCPSyncClient, SajhaClient, SajhaConfig

async with SajhaMCPClient(url, api_key=os.environ["SAJHA_API_KEY"]) as client:
    print(client.negotiated_protocol_version)            # 2026-07-28
    tools = await client.list_all_tools()                # every page
    result = await client.call_tool("calc_future_value", {"present_value": 1000, "rate": 5, "years": 10})
    print(result.structured_content["future_value"])     # 1628.89
    print((await client.health())["status"])
    async with await client.open_stream("sajha_events_stream", mode="events") as stream:
        r = await stream.read(wait_ms=2000)              # the cursor is kept for you

with SajhaMCPSyncClient(url, api_key=key) as client:     # the same, blocking
    with client.open_stream("sajha_events_stream", mode="digest") as stream:
        print(stream.first["digest"])

rest = SajhaClient(SajhaConfig(base_url=url, api_key=key))   # plain REST, no MCP
rest.execute_tool("calc_future_value", present_value=1000, rate=5, years=10)
```

The stream helpers (`open_stream`, `Stream.read`, `Stream.events`, `Stream.state`, `Stream.digest`,
`watch`) are described in the [Client SDK Guide](Client%20SDK%20Guide.md) §3.6a; the CLI's
`sajha streams` commands use them.

## 7. Streaming tools from any client

Streaming tools are ordinary tool calls, so every client above uses them the same way: call the
streaming tool to open a stream, pass its `stream_id` and the latest `cursor` to `sajha_stream_read`,
and end with `sajha_stream_close` ([Streaming Tools](../architecture/Streaming%20Tools.md) §5, §12).

```python
opened = data_of(await client.call_tool("sajha_events_stream", {"mode": "events"}))
read = data_of(await client.call_tool("sajha_stream_read",
                                      {"stream_id": opened["stream_id"], "cursor": opened["cursor"],
                                       "wait_ms": 2000}))
# ... pass read["cursor"] to the next read ...
await client.call_tool("sajha_stream_close", {"stream_id": opened["stream_id"]})
```

SAJHA's own client wraps this as `open_stream()` (section 6).

## 8. Verified

The examples were run against a live SAJHA (streams on) when this guide was written:

| Client | Runs |
|---|---|
| `mcp` 1.30.0 | Streamable HTTP and HTTP+SSE, protocol 2025-11-25 |
| `mcp` 2.3.0 | Streamable HTTP on 2026-07-28 and on 2025-11-25; stdio on 2026-07-28 |
| `fastmcp` 4.2.6 (on `mcp` 2.3.0) | Streamable HTTP |
| `sajhaclient` 8.20.0 (on `mcp` 2.3.0) | `SajhaMCPClient` and `SajhaMCPSyncClient` over Streamable HTTP on 2026-07-28, with the stream helpers; `SajhaClient` over REST |

Each run listed the whole catalog across its pages, called the calculator, saw the refused call as
described in section 2, listed prompts, read `sajha://tools/catalog`, and opened, read and closed a
stream. Other frameworks that connect through the official SDK (for example LangChain's MCP adapters
or agent SDKs that accept an MCP server) work through the same transports; they were not run here.

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
