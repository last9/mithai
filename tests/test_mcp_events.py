"""Tests for the Last9-agnostic MCP Events client."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mithai.core.mcp_events import (
    MCP_EVENTS_PROTOCOL_VERSION,
    MCP_PROTOCOL_VERSION_HEADER,
    MCPEventsClient,
    MCPEventsError,
    SubscriptionRefresher,
    SubscriptionState,
)


def _recording_transport(calls: list[dict], response: dict):
    def transport(url: str, headers: dict[str, str], payload: dict) -> dict:
        calls.append({"url": url, "headers": headers, "payload": payload})
        return response

    return transport


def _client(calls: list[dict], result: dict | None = None) -> MCPEventsClient:
    return MCPEventsClient(
        "https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer tok"},
        transport=_recording_transport(calls, {"jsonrpc": "2.0", "id": 1, "result": result or {}}),
    )


def test_events_client_negotiates_protocol_version_and_routing_headers():
    calls: list[dict] = []
    client = _client(calls)

    client.events_list()
    client.events_poll("example.alert")
    client.events_subscribe("example.alert", "https://agent.example.com/hook", "whsec_abc")
    client.events_unsubscribe("example.alert", "https://agent.example.com/hook")

    for call in calls:
        assert call["headers"][MCP_PROTOCOL_VERSION_HEADER] == MCP_EVENTS_PROTOCOL_VERSION
        assert call["headers"]["Authorization"] == "Bearer tok"
        assert call["headers"]["Mcp-Method"] == call["payload"]["method"]
    assert [c["payload"]["method"] for c in calls] == [
        "events/list",
        "events/poll",
        "events/subscribe",
        "events/unsubscribe",
    ]
    # SEP-3415: events/list carries no Mcp-Name; every name-bearing request mirrors params.name.
    assert "Mcp-Name" not in calls[0]["headers"]
    assert [c["headers"]["Mcp-Name"] for c in calls[1:]] == ["example.alert"] * 3


def test_events_client_rejects_non_ascii_event_name_header():
    client = _client([])
    with pytest.raises(ValueError, match="Mcp-Name"):
        client.events_poll("alerte.créée")


def test_events_poll_sends_cursor_and_limits():
    calls: list[dict] = []
    client = _client(calls)

    client.events_poll("example.alert")
    client.events_poll(
        "example.alert",
        arguments={"severity": "high"},
        cursor="c-42",
        max_age_ms=300000,
        max_events=50,
    )

    # A null cursor means "start from now", so it is sent explicitly.
    assert calls[0]["payload"]["params"] == {
        "name": "example.alert",
        "arguments": {},
        "cursor": None,
    }
    assert calls[1]["payload"]["params"] == {
        "name": "example.alert",
        "arguments": {"severity": "high"},
        "cursor": "c-42",
        "maxAgeMs": 300000,
        "maxEvents": 50,
    }


def test_events_subscribe_sends_key_cursor_and_ttl_without_client_id():
    calls: list[dict] = []
    client = _client(calls)

    client.events_subscribe(
        "example.alert",
        callback_url="https://agent.example.com/hook",
        secret="whsec_abc",
        arguments={"service": "api"},
        cursor="c-7",
        max_age_ms=300000,
        ttl_ms=3600000,
    )
    client.events_subscribe("example.alert", "https://agent.example.com/hook", "whsec_abc")
    client.events_subscribe(
        "example.alert", "https://agent.example.com/hook", "whsec_abc", no_expiry=True
    )

    assert calls[0]["payload"]["params"] == {
        "name": "example.alert",
        "arguments": {"service": "api"},
        "delivery": {
            "mode": "webhook",
            "url": "https://agent.example.com/hook",
            "secret": "whsec_abc",
        },
        "cursor": "c-7",
        "maxAgeMs": 300000,
        "ttlMs": 3600000,
    }
    # Omitted ttlMs asks for the server default; explicit null asks for no expiry.
    assert "ttlMs" not in calls[1]["payload"]["params"]
    assert calls[1]["payload"]["params"]["cursor"] is None
    assert calls[2]["payload"]["params"]["ttlMs"] is None


def test_events_subscribe_rejects_ttl_with_no_expiry():
    client = _client([])
    with pytest.raises(ValueError):
        client.events_subscribe(
            "example.alert", "https://agent.example.com/hook", "whsec_abc", ttl_ms=1, no_expiry=True
        )


def test_events_unsubscribe_addresses_subscription_key_not_id():
    calls: list[dict] = []
    client = _client(calls)

    client.events_unsubscribe(
        "example.alert", "https://agent.example.com/hook", arguments={"service": "api"}
    )

    assert calls[0]["payload"]["params"] == {
        "name": "example.alert",
        "arguments": {"service": "api"},
        "delivery": {"url": "https://agent.example.com/hook"},
    }


def test_events_client_raises_on_jsonrpc_error():
    client = MCPEventsClient(
        "https://mcp.example.com/mcp",
        transport=lambda *_args: {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32026, "message": "requires Mcp-Protocol-Version: 2026-07-28"},
        },
    )
    with pytest.raises(MCPEventsError) as exc:
        client.events_list()
    assert exc.value.code == -32026


def test_subscription_refresher_refreshes_only_due_subscriptions():
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    calls: list[dict] = []
    new_deadline = (now + timedelta(minutes=58)).isoformat().replace("+00:00", "Z")
    client = MCPEventsClient(
        "https://mcp.example.com/mcp",
        transport=_recording_transport(
            calls,
            {"jsonrpc": "2.0", "id": 1, "result": {"id": "sub-due", "refreshBefore": new_deadline}},
        ),
    )
    refresher = SubscriptionRefresher(client, now_fn=lambda: now)
    refresher.track(
        SubscriptionState(
            id="sub-due",
            name="example.alert",
            callback_url="https://agent.example.com/hook",
            secret="whsec_abc",
            refresh_before=(now - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
        )
    )
    refresher.track(
        SubscriptionState(
            id="sub-later",
            name="example.alert",
            callback_url="https://agent.example.com/hook",
            secret="whsec_abc",
            refresh_before=(now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        )
    )

    refreshed = refresher.refresh_due()
    assert refreshed == ["sub-due"]
    assert len(calls) == 1
    # The refresh re-sends the subscription key; the server-derived id is never input.
    assert "id" not in calls[0]["payload"]["params"]
    assert calls[0]["payload"]["params"]["name"] == "example.alert"


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _state(refresh_before: str | None, **kwargs) -> SubscriptionState:
    return SubscriptionState(
        id="sub-1",
        name="example.alert",
        callback_url="https://agent.example.com/hook",
        secret="whsec_abc",
        refresh_before=refresh_before,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("seconds_left", "due"),
    [(61, False), (60, True), (59, True), (-1, True)],
)
def test_subscription_refresher_refreshes_ahead_of_refresh_before(seconds_left, due):
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    calls: list[dict] = []
    client = _client(calls, {"id": "sub-1", "refreshBefore": _iso(now + timedelta(hours=1))})
    refresher = SubscriptionRefresher(
        client, now_fn=lambda: now, refresh_margin=timedelta(seconds=60)
    )
    refresher.track(_state(_iso(now + timedelta(seconds=seconds_left))))

    assert refresher.refresh_due() == (["sub-1"] if due else [])


def test_subscription_refresher_refreshes_unparseable_deadline():
    calls: list[dict] = []
    refresher = SubscriptionRefresher(_client(calls, {"refreshBefore": None}))
    refresher.track(_state("not-a-timestamp"))

    assert refresher.refresh_due() == ["sub-1"]


def test_subscription_refresher_resends_and_advances_cursor():
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    calls: list[dict] = []
    client = _client(
        calls, {"id": "sub-1", "refreshBefore": _iso(now + timedelta(hours=1)), "cursor": "c-2"}
    )
    refresher = SubscriptionRefresher(client, now_fn=lambda: now)
    state = _state(_iso(now), cursor="c-1", ttl_ms=3600000)
    refresher.track(state)

    refresher.refresh_due()

    assert calls[0]["payload"]["params"]["cursor"] == "c-1"
    assert calls[0]["payload"]["params"]["ttlMs"] == 3600000
    assert state.cursor == "c-2"
    assert state.refresh_before == _iso(now + timedelta(hours=1))


def test_subscription_refresher_resends_replay_limit():
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    calls: list[dict] = []
    client = _client(calls, {"id": "sub-1", "refreshBefore": _iso(now + timedelta(hours=1))})
    client.events_subscribe(
        "example.alert",
        "https://agent.example.com/hook",
        "whsec_abc",
        cursor="c-stale",
        max_age_ms=300000,
    )
    refresher = SubscriptionRefresher(client, now_fn=lambda: now)
    refresher.track(_state(_iso(now), cursor="c-stale", max_age_ms=300000))

    refresher.refresh_due()

    # A refresh from a stale cursor must keep the caller's replay bound, not the server default.
    assert [c["payload"]["params"]["maxAgeMs"] for c in calls] == [300000, 300000]


def test_subscription_refresher_stops_refreshing_after_no_expiry_grant():
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    calls: list[dict] = []
    client = _client(calls, {"id": "sub-1", "refreshBefore": None, "cursor": None})
    refresher = SubscriptionRefresher(client, now_fn=lambda: now)
    state = _state(_iso(now), no_expiry=True)
    refresher.track(state)

    assert refresher.refresh_due() == ["sub-1"]
    assert calls[0]["payload"]["params"]["ttlMs"] is None
    assert state.refresh_before is None
    assert refresher.refresh_due() == []
    assert len(calls) == 1


def test_subscription_refresher_schedules_short_grant_from_issuance():
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    clock = [now]
    calls: list[dict] = []
    # A 60-second grant sits inside the 2-minute margin from the moment it is issued.
    client = _client(calls, {"refreshBefore": _iso(now + timedelta(seconds=60))})
    refresher = SubscriptionRefresher(client, now_fn=lambda: clock[0])
    refresher.track(_state(_iso(now)))

    assert refresher.refresh_due() == ["sub-1"]
    assert refresher.refresh_due() == []
    clock[0] = now + timedelta(seconds=29)
    assert refresher.refresh_due() == []
    clock[0] = now + timedelta(seconds=30)
    assert refresher.refresh_due() == ["sub-1"]
    assert len(calls) == 2


def _tracked_refresher(transport, count: int, **kwargs) -> SubscriptionRefresher:
    client = MCPEventsClient("https://mcp.example.com/mcp", transport=transport)
    refresher = SubscriptionRefresher(client, **kwargs)
    # Tracked latest deadline first, so call order shows whether the earliest goes first.
    for i in reversed(range(count)):
        refresher.track(
            SubscriptionState(
                id=f"sub-{i}",
                name=f"example.alert{i}",
                callback_url="https://agent.example.com/hook",
                secret="whsec_abc",
                refresh_before=_iso(datetime(2000, 1, 1, 0, i, tzinfo=timezone.utc)),
            )
        )
    return refresher


def test_subscription_refresher_does_not_wait_on_one_slow_refresh():
    count = 5
    # Each request blocks until all have started: a serial refresher breaks the barrier.
    all_started = threading.Barrier(count, timeout=5)

    def transport(url, headers, payload):
        all_started.wait()
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {"refreshBefore": None}}

    refresher = _tracked_refresher(transport, count)

    assert sorted(refresher.refresh_due()) == [f"sub-{i}" for i in range(count)]


def test_subscription_refresher_bounds_concurrent_refreshes():
    lock = threading.Lock()
    in_flight = [0]
    peak = [0]

    def transport(url, headers, payload):
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        time.sleep(0.05)
        with lock:
            in_flight[0] -= 1
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {"refreshBefore": None}}

    refresher = _tracked_refresher(transport, 6, concurrent_refreshes=2)

    assert len(refresher.refresh_due()) == 6
    assert peak[0] == 2


def test_subscription_refresher_refreshes_earliest_deadline_first():
    names: list[str] = []

    def transport(url, headers, payload):
        names.append(payload["params"]["name"])
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {"refreshBefore": None}}

    refresher = _tracked_refresher(transport, 3, concurrent_refreshes=1)
    refresher.refresh_due()

    assert names == ["example.alert0", "example.alert1", "example.alert2"]


class _FullTimeoutExecutor:
    """Runs tasks inline as if each took the full 30 s timeout on `max_workers` workers.

    Task k starts `(k // max_workers) * 30 s` after the pool opens, and the clock is left at the
    end of the last batch when the pool closes.
    """

    def __init__(self, clock: list[datetime], pools: list, max_workers: int) -> None:
        self.clock = clock
        self.opened_at = clock[0]
        self.max_workers = max_workers
        self.submitted = 0
        pools.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        batches = -(-self.submitted // self.max_workers)
        self.clock[0] = self.opened_at + timedelta(seconds=30) * batches

    def submit(self, fn, *args):
        self.clock[0] = self.opened_at + timedelta(seconds=30) * (
            self.submitted // self.max_workers
        )
        self.submitted += 1
        future: Future = Future()
        future.set_result(fn(*args))
        return future


def _full_timeout_refresher(monkeypatch, count: int, deadline: datetime, clock: list[datetime]):
    """Track `count` subscriptions due at `deadline`; each refresh is granted another hour."""
    pools: list[_FullTimeoutExecutor] = []
    monkeypatch.setattr(
        "mithai.core.mcp_events.ThreadPoolExecutor",
        lambda max_workers: _FullTimeoutExecutor(clock, pools, max_workers),
    )
    first_starts: dict[str, datetime] = {}

    def transport(url, headers, payload):
        first_starts.setdefault(payload["params"]["name"], clock[0])
        grant = _iso(clock[0] + timedelta(hours=1))
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {"refreshBefore": grant}}

    client = MCPEventsClient("https://mcp.example.com/mcp", transport=transport)
    refresher = SubscriptionRefresher(client, now_fn=lambda: clock[0])
    for i in range(count):
        refresher.track(
            SubscriptionState(
                id=f"sub-{i}",
                name=f"example.alert{i}",
                callback_url="https://agent.example.com/hook",
                secret="whsec_abc",
                refresh_before=_iso(deadline),
            )
        )
    return refresher, pools, first_starts


@pytest.mark.parametrize("count", [1, 8, 9, 32, 33, 100])
@pytest.mark.parametrize("horizon", [timedelta(minutes=10), timedelta(hours=1)])
def test_subscription_refresher_starts_queued_refreshes_early_within_worker_cap(
    monkeypatch, count, horizon
):
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    deadline = now + horizon
    clock = [now]
    refresher, pools, first_starts = _full_timeout_refresher(monkeypatch, count, deadline, clock)

    # Poll every 15 s, as `run_forever` does, with every request taking the full 30 s timeout.
    while len(first_starts) < count and clock[0] < deadline:
        refresher.refresh_due()
        clock[0] += timedelta(seconds=15)

    assert len(first_starts) == count
    assert max(first_starts.values()) < deadline
    assert max(pool.max_workers for pool in pools) <= 8


def test_subscription_refresher_keeps_worker_cap_when_deadlines_cannot_be_met(monkeypatch, caplog):
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
    clock = [now]
    refresher, pools, first_starts = _full_timeout_refresher(
        monkeypatch, 100, now + timedelta(seconds=1), clock
    )

    with caplog.at_level("WARNING", logger="mithai.core.mcp_events"):
        assert len(refresher.refresh_due()) == 100

    assert [pool.max_workers for pool in pools] == [8]
    assert "92 of 100" in caplog.text


def test_subscription_state_repr_hides_secret():
    assert "whsec_abc" not in repr(_state(None))


async def test_subscription_refresher_runs_refresh_off_the_event_loop():
    loop_thread = threading.current_thread()
    refresh_threads: list[threading.Thread] = []
    stop = asyncio.Event()

    def transport(url, headers, payload):
        refresh_threads.append(threading.current_thread())
        return {"jsonrpc": "2.0", "id": 1, "result": {"refreshBefore": None}}

    client = MCPEventsClient("https://mcp.example.com/mcp", transport=transport)
    refresher = SubscriptionRefresher(client, jitter_seconds=0)
    refresher.track(_state("2000-01-01T00:00:00Z"))

    task = asyncio.create_task(refresher.run_forever(stop, poll_interval_seconds=0.01))
    while not refresh_threads:
        await asyncio.sleep(0.01)
    stop.set()
    await task

    assert refresh_threads[0] is not loop_thread


@pytest.fixture
def mcp_http_server():
    """Serve one canned (status, content type, body) reply per test over real HTTP.

    With `hold_open` set, the body is sent without a length and the stream stays open until
    teardown, like an SSE server that does not close after the final response. With `trickle`
    set to `(count, interval)`, the body is written again every `interval` seconds, `count`
    times, before the stream is held open.
    """
    reply: dict = {}
    seen: list[dict] = []
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            seen.append(
                {"headers": dict(self.headers), "body": json.loads(self.rfile.read(length))}
            )
            body = reply["body"].encode()
            self.send_response(reply["status"])
            self.send_header("Content-Type", reply["content_type"])
            if not reply.get("hold_open"):
                self.send_header("Content-Length", str(reply.get("content_length", len(body))))
            self.end_headers()
            self.wfile.write(body)
            count, interval = reply.get("trickle", (0, 0))
            for _ in range(count):
                self.wfile.flush()
                if release.wait(timeout=interval):
                    return
                self.wfile.write(body)
            if reply.get("hold_open"):
                self.wfile.flush()
                release.wait(timeout=10)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/mcp", reply, seen
    release.set()
    server.shutdown()
    server.server_close()


def test_default_transport_accepts_json_and_event_stream(mcp_http_server):
    url, reply, seen = mcp_http_server
    reply.update(status=200, content_type="application/json", body='{"id": 1, "result": {}}')

    MCPEventsClient(url).events_list()

    accept = {part.strip() for part in seen[0]["headers"]["Accept"].split(",")}
    assert {"application/json", "text/event-stream"} <= accept


def test_default_transport_reads_response_from_event_stream(mcp_http_server):
    url, reply, _ = mcp_http_server
    reply.update(
        status=200,
        content_type="text/event-stream",
        body=(
            'event: message\ndata: {"jsonrpc": "2.0", "method": "notifications/progress"}\n\n'
            'event: message\ndata: {"jsonrpc": "2.0", "id": 1,\n'
            'data: "result": {"events": [], "cursor": "c-1"}}\n\n'
        ),
    )

    assert MCPEventsClient(url).events_poll("example.alert")["cursor"] == "c-1"


def test_default_transport_returns_before_event_stream_closes(mcp_http_server, monkeypatch):
    # A hang fails fast instead of waiting out the 30 s default.
    monkeypatch.setattr("mithai.core.mcp_events.DEFAULT_REQUEST_TIMEOUT", timedelta(seconds=2))
    url, reply, _ = mcp_http_server
    reply.update(
        status=200,
        content_type="text/event-stream",
        hold_open=True,
        body='data: {"jsonrpc": "2.0", "id": 1, "result": {"cursor": "c-1"}}\n\n',
    )

    assert MCPEventsClient(url).events_poll("example.alert")["cursor"] == "c-1"


@pytest.mark.parametrize(
    "trickle",
    [
        pytest.param((6, 0.05), id="keepalive-every-50ms"),
        pytest.param((0, 0), id="silent"),
    ],
)
def test_default_transport_bounds_whole_event_stream_exchange(
    mcp_http_server, monkeypatch, trickle
):
    # Keepalives arriving faster than the timeout must not reset it.
    monkeypatch.setattr(
        "mithai.core.mcp_events.DEFAULT_REQUEST_TIMEOUT", timedelta(milliseconds=100)
    )
    url, reply, _ = mcp_http_server
    reply.update(
        status=200,
        content_type="text/event-stream",
        hold_open=True,
        trickle=trickle,
        body=": keepalive\n\n",
    )

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        MCPEventsClient(url).events_list()
    assert time.monotonic() - started < 0.3


def test_default_transport_bounds_slow_json_body(mcp_http_server, monkeypatch):
    monkeypatch.setattr(
        "mithai.core.mcp_events.DEFAULT_REQUEST_TIMEOUT", timedelta(milliseconds=100)
    )
    url, reply, _ = mcp_http_server
    # Content-Length covers seven copies of a line, but one arrives every 50 ms.
    line = '{"id": 1}  \n'
    reply.update(status=200, content_type="application/json", body=line, trickle=(6, 0.05))
    reply["content_length"] = len(line) * 7

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        MCPEventsClient(url).events_list()
    assert time.monotonic() - started < 0.3


def test_default_transport_surfaces_jsonrpc_error_from_http_400(mcp_http_server):
    url, reply, _ = mcp_http_server
    reply.update(
        status=400,
        content_type="application/json",
        body='{"jsonrpc": "2.0", "id": 1, "error": {"code": -32020, "message": "HeaderMismatch"}}',
    )

    with pytest.raises(MCPEventsError) as exc:
        MCPEventsClient(url).events_poll("example.alert")
    assert exc.value.code == -32020


_ERROR_JSON = '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32020, "message": "HeaderMismatch"}}'
_RESULT_JSON = '{"jsonrpc": "2.0", "id": 1, "result": {"cursor": "c-1"}}'


@pytest.mark.parametrize(
    ("status", "content_type", "body"),
    [
        pytest.param(200, "application/json", _RESULT_JSON, id="json-200"),
        pytest.param(400, "application/json", _ERROR_JSON, id="json-400"),
        pytest.param(200, "text/event-stream", f"data: {_RESULT_JSON}\n\n", id="sse-200"),
        pytest.param(400, "text/event-stream", f"data: {_ERROR_JSON}\n\n", id="sse-400"),
    ],
)
def test_default_transport_reads_complete_body(mcp_http_server, status, content_type, body):
    url, reply, _ = mcp_http_server
    reply.update(status=status, content_type=content_type, body=body)

    client = MCPEventsClient(url)
    if status == 200:
        assert client.events_poll("example.alert")["cursor"] == "c-1"
    else:
        with pytest.raises(MCPEventsError) as exc:
            client.events_poll("example.alert")
        assert exc.value.code == -32020


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize(
    ("content_type", "chunk"),
    [
        pytest.param("application/json", "  ", id="json"),
        pytest.param("text/event-stream", ": keepalive\n\n", id="sse"),
    ],
)
@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("silent", id="silent"),
        pytest.param("trickling", id="trickling"),
    ],
)
def test_default_transport_bounds_every_body_by_one_deadline(
    mcp_http_server, monkeypatch, status, content_type, chunk, shape
):
    # A slow error body must not hold a request (e.g. an automatic refresh) past its deadline.
    monkeypatch.setattr(
        "mithai.core.mcp_events.DEFAULT_REQUEST_TIMEOUT", timedelta(milliseconds=100)
    )
    url, reply, _ = mcp_http_server
    if shape == "silent":
        reply.update(body="", trickle=(1, 5))
    else:
        # Every 25 ms is well inside the 100 ms timeout, so only a total deadline stops it.
        reply.update(body=chunk, trickle=(20, 0.025))
    reply.update(status=status, content_type=content_type)
    if content_type == "text/event-stream":
        reply["hold_open"] = True
    else:
        reply["content_length"] = 1000

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        MCPEventsClient(url).events_list()
    assert time.monotonic() - started < 0.3
