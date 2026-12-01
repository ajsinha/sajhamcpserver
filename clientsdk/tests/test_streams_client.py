# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
sajhaclient streaming helpers (sajhaclient/streams.py). Offline tests drive :class:`Stream` with a fake
client; the live test runs against a SAJHA server at SAJHA_TEST_URL (default http://127.0.0.1:3092) with
streams on (SAJHA_STREAMS_ENABLED=true, SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED=true) and is skipped when
it is not reachable or streaming is off there.
"""

import json
import os
import sys
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sajhaclient.streams import Stream, StreamError, StreamGap, result_data  # noqa: E402

BASE_URL = os.environ.get("SAJHA_TEST_URL", "http://127.0.0.1:3092").rstrip("/")


class FakeClient:
    """Answers sajha_stream_read with queued results and records the calls."""

    def __init__(self, reads):
        self.reads = list(reads)
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "sajha_stream_close":
            return {"content": [{"type": "text", "text": json.dumps({"closed": True})}]}
        return {"structuredContent": self.reads.pop(0)}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_result_data_reads_structured_text_and_errors():
    assert result_data({"structuredContent": {"a": 1}}) == {"a": 1}
    assert result_data({"content": [{"type": "text", "text": '{"b": 2}'}]}) == {"b": 2}
    with pytest.raises(StreamError, match="nope"):
        result_data({"isError": True, "content": [{"type": "text", "text": "nope"}]})


@pytest.mark.anyio
async def test_stream_tracks_the_cursor_iterates_and_reports_gaps():
    opened = {"stream_id": "st_1", "cursor": "c1.a", "mode": "events", "events": [{"seq": 1}]}
    client = FakeClient([
        {"cursor": "c1.b", "events": [{"seq": 2}, {"seq": 3}], "stop_reason": "caught_up"},
        {"cursor": "c1.c", "events": [], "gap": {"from": 4, "to": 9, "reason": "retention"},
         "stop_reason": "gap"},
        {"cursor": "c1.d", "events": [{"seq": 10}], "stop_reason": "caught_up"},
    ])
    s = Stream(client, opened)
    got = [e["seq"] async for e in s.events(wait_ms=100, limit=4)]
    assert got == [1, 2, 3, 10]
    assert [c[1]["cursor"] for c in client.calls] == ["c1.a", "c1.b", "c1.c"]     # each read uses the last cursor
    assert s.cursor == "c1.d" and s.gaps[0]["from"] == 4
    await s.close()
    assert client.calls[-1][0] == "sajha_stream_close" and s.closed


@pytest.mark.anyio
async def test_on_gap_raise():
    s = Stream(FakeClient([{"cursor": "c2", "gap": {"from": 1, "to": 2, "reason": "retention"}}]),
               {"stream_id": "st_2", "cursor": "c1", "mode": "events"}, on_gap="raise")
    with pytest.raises(StreamGap):
        await s.read()


def _streams_on() -> bool:
    try:
        with urllib.request.urlopen(BASE_URL + "/health", timeout=2) as r:
            return (json.load(r).get("streams") or {}).get("state") == "available"
    except Exception:
        return False


@pytest.mark.skipif(not _streams_on(), reason=f"no SAJHA server with streams on at {BASE_URL}")
def test_live_open_read_watch_close():
    pytest.importorskip("mcp")
    from sajhaclient import SajhaMCPSyncClient
    with urllib.request.urlopen(urllib.request.Request(
            BASE_URL + "/api/auth/login", data=json.dumps({"user_id": os.environ.get("SAJHA_TEST_USER", "admin"),
                                                            "password": os.environ.get("SAJHA_TEST_PASSWORD", "admin123")}).encode(),
            headers={"Content-Type": "application/json"})) as r:
        token = json.load(r)["token"]
    with SajhaMCPSyncClient(BASE_URL, jwt_token=token) as c:
        tools = {s["tool"] for s in c.stream_sources()}
        assert "sajha_events_stream" in tools
        assert c.describe_stream("sajha_events_stream")["modes"]
        with c.open_stream("sajha_events_stream", mode="events") as s:
            assert s.stream_id.startswith("st_") and s.mode == "events"
            r = s.read(wait_ms=200)
            assert "cursor" in r and r["stop_reason"] in ("caught_up", "wait_elapsed")
        assert s.closed
        w = c.watch("sajha_events_stream", {"on": "event", "match": {"kind": {"eq": "tools"}}})
        assert c.watch_status(w["watch_id"])["state"] == "armed"
