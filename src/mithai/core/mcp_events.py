"""Last9-agnostic MCP Events client (protocol version 2026-07-28).

Supports:
- Negotiating `Mcp-Protocol-Version: 2026-07-28` on JSON-RPC HTTP requests, with the
  `Mcp-Method` / `Mcp-Name` routing headers SEP-3415 requires on Streamable HTTP.
- `events/list`, `events/poll`, `events/subscribe`, and `events/unsubscribe`.
- Automatic subscription refresh before `refreshBefore`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

logger = logging.getLogger(__name__)

MCP_EVENTS_PROTOCOL_VERSION = "2026-07-28"
MCP_PROTOCOL_VERSION_HEADER = "Mcp-Protocol-Version"
MCP_METHOD_HEADER = "Mcp-Method"
MCP_NAME_HEADER = "Mcp-Name"

DEFAULT_REQUEST_TIMEOUT = timedelta(seconds=30)
_READ_CHUNK_BYTES = 64 * 1024


def build_events_headers(extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    """Return HTTP headers negotiating MCP Events protocol version 2026-07-28."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        MCP_PROTOCOL_VERSION_HEADER: MCP_EVENTS_PROTOCOL_VERSION,
    }
    if extra_headers:
        headers.update(extra_headers)
    return headers


class MCPEventsError(RuntimeError):
    """Raised when an MCP Events JSON-RPC call returns an error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"MCP Events error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


@dataclass
class SubscriptionState:
    """Tracks one active webhook subscription for automatic refresh.

    `refresh_before` is the server's latest grant; `None` means no expiry. `cursor` is the
    last persisted watermark, re-sent on every refresh as SEP-3415 requires. `max_age_ms`
    is re-sent too, so a refresh from a stale cursor keeps the caller's replay bound.
    """

    id: str
    name: str
    callback_url: str
    secret: str = field(repr=False)
    refresh_before: str | None
    arguments: dict[str, Any] = field(default_factory=dict)
    max_age_ms: int | None = None
    ttl_ms: int | None = None
    no_expiry: bool = False
    cursor: str | None = None


def _default_transport(
    url: str, headers: dict[str, str], payload: dict[str, Any]
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(url, data=body, headers=headers, method="POST")
    timeout = DEFAULT_REQUEST_TIMEOUT.total_seconds()
    deadline = time.monotonic() + timeout
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return _read_response(resp, deadline, payload["id"])
    except urllib_error.HTTPError as exc:
        # Transport-level rejections (e.g. HeaderMismatch on 400) carry a JSON-RPC error body.
        with exc:
            try:
                error_body = _read_response(exc.fp, deadline, payload["id"])
            except ValueError:
                raise exc from None
        if not isinstance(error_body, dict) or "error" not in error_body:
            raise
        return error_body


def _read_response(resp: Any, deadline: float, request_id: Any) -> Any:
    """Parse a JSON or SSE response body, bounding the whole read by `deadline`."""
    chunks = _read_until(resp, deadline)
    if resp.headers.get_content_type() == "text/event-stream":
        # The server may keep the stream open after the response, so stop reading there.
        lines = (line.decode("utf-8") for line in _split_lines(chunks))
        return _response_from_event_stream(lines, request_id)
    return json.loads(b"".join(chunks).decode("utf-8"))


def _read_until(resp: Any, deadline: float) -> Iterator[bytes]:
    """Yield the response body in chunks, raising TimeoutError once `deadline` passes.

    urllib's timeout bounds each socket read, so a server trickling bytes (e.g. SSE keepalive
    comments) could hold the call open forever. Each read gets only the time left instead.
    """
    sock = resp.fp.raw._sock
    while not resp.isclosed():  # http.client closes it once Content-Length is read
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("MCP Events request exceeded its deadline")
        sock.settimeout(remaining)
        chunk = resp.read1(_READ_CHUNK_BYTES)
        if not chunk:
            return
        yield chunk


def _split_lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Re-split byte chunks into lines, each keeping its trailing newline."""
    pending = b""
    for chunk in chunks:
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            yield line + b"\n"
    if pending:
        yield pending


def _response_from_event_stream(lines: Iterable[str], request_id: Any) -> dict[str, Any]:
    """Return the JSON-RPC response to `request_id` from SSE lines, skipping notifications.

    Each event is parsed as soon as its terminating blank line arrives, so the caller can stop
    reading a stream the server leaves open.
    """
    data: list[str] = []
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
            continue
        if line or not data:
            continue
        message = json.loads("\n".join(data))
        data = []
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    raise ValueError(f"event stream ended without a response to request {request_id!r}")


class MCPEventsClient:
    """Generic JSON-RPC client for MCP Events (SEP-3415 / 2026-07-28)."""

    def __init__(
        self,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        transport: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._endpoint_url = endpoint_url
        self._headers = build_events_headers(headers)
        self._transport = transport or _default_transport
        self._request_id = 0
        # The refresher calls concurrently; ids must stay unique to match SSE replies.
        self._request_id_lock = threading.Lock()

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._request_id_lock:
            self._request_id += 1
            request_id = self._request_id
        envelope: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        headers = {**self._headers, MCP_METHOD_HEADER: method}
        if "name" in params:
            headers[MCP_NAME_HEADER] = _name_header_value(params["name"])
        response = self._transport(self._endpoint_url, headers, envelope)
        if "error" in response and response["error"] is not None:
            err = response["error"]
            raise MCPEventsError(
                int(err.get("code", -32603)),
                str(err.get("message", "unknown error")),
                err.get("data"),
            )
        return response.get("result", {})

    def events_list(self, cursor: str | None = None) -> dict[str, Any]:
        """List event descriptors advertised by the MCP server."""
        params: dict[str, Any] = {}
        if cursor:
            params["cursor"] = cursor
        return self._call("events/list", params)

    def events_poll(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        cursor: str | None = None,
        max_age_ms: int | None = None,
        max_events: int | None = None,
    ) -> dict[str, Any]:
        """Poll occurrences for an event type; a `None` cursor starts from now."""
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}, "cursor": cursor}
        if max_age_ms is not None:
            params["maxAgeMs"] = max_age_ms
        if max_events is not None:
            params["maxEvents"] = max_events
        return self._call("events/poll", params)

    def events_subscribe(
        self,
        name: str,
        callback_url: str,
        secret: str,
        arguments: dict[str, Any] | None = None,
        cursor: str | None = None,
        max_age_ms: int | None = None,
        ttl_ms: int | None = None,
        no_expiry: bool = False,
    ) -> dict[str, Any]:
        """Create or refresh the webhook subscription keyed by (name, arguments, callback_url).

        `ttl_ms` suggests a lifetime (omitted: server default); `no_expiry` requests none.
        """
        if no_expiry and ttl_ms is not None:
            raise ValueError("ttl_ms and no_expiry are mutually exclusive")
        params: dict[str, Any] = {
            "name": name,
            "arguments": arguments or {},
            "delivery": {
                "mode": "webhook",
                "url": callback_url,
                "secret": secret,
            },
            "cursor": cursor,
        }
        if max_age_ms is not None:
            params["maxAgeMs"] = max_age_ms
        if no_expiry:
            params["ttlMs"] = None
        elif ttl_ms is not None:
            params["ttlMs"] = ttl_ms
        return self._call("events/subscribe", params)

    def events_unsubscribe(
        self,
        name: str,
        callback_url: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Remove the webhook subscription keyed by (name, arguments, callback_url)."""
        params = {"name": name, "arguments": arguments or {}, "delivery": {"url": callback_url}}
        return self._call("events/unsubscribe", params)


def _name_header_value(name: str) -> str:
    # SEP-2243 defines a Base64 sentinel for names that are not plain ASCII; until it is
    # implemented here, refuse rather than send a header the server would reject.
    if not name.isascii() or not name.isprintable():
        raise ValueError(f"event name {name!r} cannot be sent as a plain ASCII Mcp-Name header")
    return name


# Sorts an unparseable grant ahead of every real deadline.
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


def _parse_iso8601(raw: str) -> datetime | None:
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class SubscriptionRefresher:
    """Refreshes active MCP Event subscriptions before their `refreshBefore` deadline.

    `refresh_margin` is how far ahead of the deadline a refresh fires; keep it above the
    loop's poll interval plus jitter plus `request_timeout`, so a slow cycle still lands
    before the subscription lapses. A grant this refresher received is refreshed at the latest
    halfway through its lifetime, so a grant shorter than the margin is not due on every poll.

    Due subscriptions are refreshed on at most `concurrent_refreshes` workers. To keep that
    cap, a subscription comes due earlier by the time it would queue behind every subscription
    with an earlier deadline, assuming every request takes the full `request_timeout`.
    """

    def __init__(
        self,
        client: MCPEventsClient,
        now_fn: Callable[[], datetime] | None = None,
        jitter_seconds: float = 5.0,
        refresh_margin: timedelta = timedelta(minutes=2),
        concurrent_refreshes: int = 8,
        request_timeout: timedelta = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        if concurrent_refreshes < 1:
            raise ValueError("concurrent_refreshes must be at least 1")
        if request_timeout <= timedelta(0):
            raise ValueError("request_timeout must be positive")
        self._client = client
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._jitter_seconds = jitter_seconds
        self._refresh_margin = refresh_margin
        self._concurrent_refreshes = concurrent_refreshes
        self._request_timeout = request_timeout
        self._subscriptions: dict[str, SubscriptionState] = {}
        # When each subscription's current grant was received; unknown for tracked grants.
        self._granted_at: dict[str, datetime] = {}

    def track(self, state: SubscriptionState) -> None:
        self._subscriptions[state.id] = state
        self._granted_at.pop(state.id, None)

    def untrack(self, subscription_id: str) -> None:
        self._subscriptions.pop(subscription_id, None)
        self._granted_at.pop(subscription_id, None)

    def _deadline(self, state: SubscriptionState) -> datetime | None:
        """Return the subscription's refresh deadline, or None if its grant never expires."""
        if state.refresh_before is None:
            return None
        deadline = _parse_iso8601(state.refresh_before)
        if deadline is None:
            # Refreshing is idempotent, so an unreadable grant is refreshed rather than lapsed.
            logger.warning(
                "Unparseable refreshBefore %r for MCP event subscription %s",
                state.refresh_before,
                state.id,
            )
            return _EARLIEST
        return deadline

    def _lead(self, sub_id: str, deadline: datetime) -> timedelta:
        """Return how long before `deadline` a lone refresh of `sub_id` becomes due."""
        granted_at = self._granted_at.get(sub_id)
        if granted_at is None:
            return self._refresh_margin
        return min(self._refresh_margin, (deadline - granted_at) / 2)

    def _queue_wait(self, position: int) -> timedelta:
        """Return the worst-case wait before the request at `position` gets a worker.

        With W workers and every request taking the full `request_timeout` T, the request at
        position i starts (i // W) * T after the first.
        """
        return (position // self._concurrent_refreshes) * self._request_timeout

    def _due(self, now: datetime) -> list[tuple[datetime, str, SubscriptionState]]:
        """Return the subscriptions due for refresh, earliest deadline first.

        Each subscription's lead is extended by the time it would queue behind every
        subscription with an earlier deadline, so a deep queue starts early instead of
        needing more workers than `concurrent_refreshes`.
        """
        scheduled = sorted(
            (deadline, sub_id, state)
            for sub_id, state in list(self._subscriptions.items())
            if (deadline := self._deadline(state)) is not None
        )
        return [
            (deadline, sub_id, state)
            for position, (deadline, sub_id, state) in enumerate(scheduled)
            if deadline - now <= self._lead(sub_id, deadline) + self._queue_wait(position)
        ]

    def _warn_if_late(self, deadlines: list[datetime], now: datetime) -> None:
        """Log when the worker cap leaves queued requests unable to start before deadline."""
        late = sum(
            1
            for position, deadline in enumerate(deadlines)
            if now < deadline <= now + self._queue_wait(position)
        )
        if late:
            logger.warning(
                "%d of %d due MCP event subscriptions may start refreshing after their deadline "
                "with %d concurrent refreshes",
                late,
                len(deadlines),
                self._concurrent_refreshes,
            )

    def refresh_due(self) -> list[str]:
        """Refresh due subscriptions (see `_due`), blocking until done.

        Due subscriptions are refreshed on at most `concurrent_refreshes` workers, earliest
        deadline first, so one slow server response does not push the others past their
        deadlines.
        """
        now = self._now()
        due = self._due(now)
        if not due:
            return []
        self._warn_if_late([deadline for deadline, _, _ in due], now)
        workers = min(len(due), self._concurrent_refreshes)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                (sub_id, state, pool.submit(self._refresh, state)) for _, sub_id, state in due
            ]
        refreshed: list[str] = []
        for sub_id, state, future in futures:
            try:
                res, granted_at = future.result()
            except Exception:
                logger.warning("Failed to refresh MCP event subscription %s", sub_id, exc_info=True)
                continue
            if "refreshBefore" in res:
                state.refresh_before = res["refreshBefore"]
            if "cursor" in res:
                state.cursor = res["cursor"]
            self._granted_at[sub_id] = granted_at
            refreshed.append(sub_id)
        return refreshed

    def _refresh(self, state: SubscriptionState) -> tuple[dict[str, Any], datetime]:
        """Re-send `state`'s subscription; return the grant and when it was received."""
        res = self._client.events_subscribe(
            name=state.name,
            callback_url=state.callback_url,
            secret=state.secret,
            arguments=state.arguments,
            cursor=state.cursor,
            max_age_ms=state.max_age_ms,
            ttl_ms=state.ttl_ms,
            no_expiry=state.no_expiry,
        )
        return res, self._now()

    async def run_forever(
        self, stop_event: asyncio.Event, poll_interval_seconds: float = 15.0
    ) -> None:
        """Background loop that periodically refreshes due subscriptions with jitter."""
        while not stop_event.is_set():
            # The transport is synchronous HTTP; keep it off the event loop.
            await asyncio.to_thread(self.refresh_due)
            delay = poll_interval_seconds + random.uniform(0, self._jitter_seconds)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
