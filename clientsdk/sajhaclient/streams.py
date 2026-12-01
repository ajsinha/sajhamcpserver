"""
sajhaclient — streaming tools from Python (the server side is docs/architecture/Streaming Tools.md).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A stream is opened by calling a streaming tool and read with ``sajha_stream_read`` and the cursor of
the last result. :class:`Stream` does the bookkeeping: it keeps the cursor, iterates events across
waits, reports gaps, and closes the stream::

    async with SajhaMCPClient(url, api_key=key) as client:
        stream = await client.open_stream("hazards_earthquakes_stream", {"min_magnitude": 6}, mode="events")
        async for event in stream.events(wait_ms=15000, limit=10):
            print(event["data"]["place"])
        await stream.close()

    with SajhaMCPSyncClient(url, api_key=key) as client:      # the same, blocking
        stream = client.open_stream("sajha_events_stream", mode="digest")
        print(stream.first["digest"])
        stream.close()

Everything goes through ordinary MCP ``tools/call``, so it works on both protocol eras; the server
never pushes data. A result's ``gap`` (events that aged out before they were read) is surfaced in
:attr:`Stream.gaps` and, with ``on_gap="raise"``, raises :class:`StreamGap`.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional


class StreamError(RuntimeError):
    """The server refused a stream call (an ``isError`` result)."""


class StreamGap(StreamError):
    """Events were missed: the cursor was older than the topic's retention."""

    def __init__(self, gap: Dict[str, Any]):
        super().__init__(f"events {gap.get('from')}..{gap.get('to')} were missed ({gap.get('reason')})")
        self.gap = gap


def result_data(result: Any) -> Dict[str, Any]:
    """A ``CallToolResult`` (an SDK object or a plain dict) as the tool's JSON object; raises
    :class:`StreamError` for an error result."""
    get = (lambda k: result.get(k)) if isinstance(result, dict) else (lambda k: getattr(result, k, None))
    is_error = get("isError") if isinstance(result, dict) else get("isError") or get("is_error")
    content = get("content") or []
    text = ""
    for c in content:
        t = c.get("text") if isinstance(c, dict) else getattr(c, "text", None)
        if t:
            text = t
            break
    if is_error:
        raise StreamError(text or "the stream call failed")
    structured = get("structuredContent") if isinstance(result, dict) else (
        get("structuredContent") or get("structured_content"))
    if isinstance(structured, dict):
        return structured
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        raise StreamError(f"not a stream result: {text[:200]}")
    if isinstance(data, dict) and "result" in data and "stream_id" not in data and "cursor" not in data:
        data = data["result"] if isinstance(data["result"], dict) else data
    return data if isinstance(data, dict) else {"value": data}


class Stream:
    """An open stream on an async client (:meth:`SajhaMCPClient.open_stream`)."""

    def __init__(self, client: Any, opened: Dict[str, Any], on_gap: str = "report"):
        self.client = client
        self.first = opened                      # the open's own result (state, digest or events)
        self.stream_id: str = opened["stream_id"]
        self.cursor: str = opened["cursor"]
        self.mode: str = opened.get("mode", "")
        self.topic: str = opened.get("topic", "")
        self.gaps: List[Dict[str, Any]] = []
        self.on_gap = on_gap
        self.closed = False
        self._note(opened)

    def _note(self, result: Dict[str, Any]) -> None:
        if result.get("cursor"):
            self.cursor = result["cursor"]
        gap = result.get("gap")
        if gap:
            self.gaps.append(gap)
            if self.on_gap == "raise":
                raise StreamGap(gap)

    async def read(self, wait_ms: int = 0, **options: Any) -> Dict[str, Any]:
        """One bounded result from the current cursor (``mode``, ``max_events``, ``filter``, ``fields``,
        ``window_seconds`` ... as ``sajha_stream_read`` takes them); the cursor moves on."""
        args = dict(options, stream_id=self.stream_id, cursor=self.cursor)
        if wait_ms:
            args["wait_ms"] = int(wait_ms)
        result = result_data(await self.client.call_tool("sajha_stream_read", args))
        self._note(result)
        return result

    async def events(self, wait_ms: int = 15000, limit: Optional[int] = None,
                     max_reads: Optional[int] = None) -> AsyncIterator[Dict[str, Any]]:
        """Events as they arrive (events mode), waiting up to ``wait_ms`` per read; stops after ``limit``
        events or ``max_reads`` reads (None: until the stream ends or the caller stops iterating)."""
        if self.mode == "events":
            for ev in self.first.get("events") or []:
                yield ev
                if limit is not None:
                    limit -= 1
                    if limit <= 0:
                        return
        reads = 0
        while not self.closed:
            r = await self.read(wait_ms=wait_ms, mode="events")
            reads += 1
            for ev in r.get("events") or []:
                yield ev
                if limit is not None:
                    limit -= 1
                    if limit <= 0:
                        return
            if max_reads is not None and reads >= max_reads:
                return
            if r.get("stop_reason") == "source_error" and not r.get("events"):
                raise StreamError((r.get("source") or {}).get("error") or "the stream's source failed")

    async def state(self, **options: Any) -> List[Dict[str, Any]]:
        """The state view's rows (the latest event per key)."""
        return (await self.read(mode="state", **options)).get("rows") or []

    async def digest(self, **options: Any) -> Dict[str, Any]:
        """A window digest of the events since the cursor (``window_seconds`` for tumbling windows)."""
        r = await self.read(mode="digest", **options)
        return r.get("windows") if options.get("window_seconds") else r.get("digest") or {}

    async def close(self) -> Dict[str, Any]:
        if self.closed:
            return {}
        self.closed = True
        return result_data(await self.client.call_tool("sajha_stream_close", {"stream_id": self.stream_id}))

    async def __aenter__(self) -> "Stream":
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self.close()
        except Exception:
            pass


class SyncStream:
    """The blocking twin of :class:`Stream` (:meth:`SajhaMCPSyncClient.open_stream`)."""

    def __init__(self, sync_client: Any, opened: Dict[str, Any], on_gap: str = "report"):
        self._c = sync_client
        self._s = Stream(_SyncCaller(sync_client), opened, on_gap)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._s, name)

    def read(self, wait_ms: int = 0, **options: Any) -> Dict[str, Any]:
        return self._c._run(self._s.read, wait_ms, **options)

    def state(self, **options: Any) -> List[Dict[str, Any]]:
        return self._c._run(self._s.state, **options)

    def digest(self, **options: Any) -> Dict[str, Any]:
        return self._c._run(self._s.digest, **options)

    def close(self) -> Dict[str, Any]:
        return self._c._run(self._s.close)

    def events(self, wait_ms: int = 15000, limit: Optional[int] = None,
               max_reads: Optional[int] = None) -> Iterator[Dict[str, Any]]:
        count = 0
        if self._s.mode == "events":
            for ev in self._s.first.get("events") or []:
                yield ev
                count += 1
                if limit is not None and count >= limit:
                    return
        reads = 0
        while not self._s.closed:
            r = self.read(wait_ms=wait_ms, mode="events")
            reads += 1
            for ev in r.get("events") or []:
                yield ev
                count += 1
                if limit is not None and count >= limit:
                    return
            if max_reads is not None and reads >= max_reads:
                return

    def __enter__(self) -> "SyncStream":
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.close()
        except Exception:
            pass


class _SyncCaller:
    """Lets :class:`Stream` (async) call tools through a sync client's async twin."""

    def __init__(self, sync_client: Any):
        self._async = sync_client._async

    async def call_tool(self, name: str, arguments: Dict[str, Any]):
        return await self._async.call_tool(name, arguments)
