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
import math
import random
import threading
from collections.abc import Callable, Iterable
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
    last persisted watermark, re-sent on every refresh as SEP-3415 requires.
    """

    id: str
    name: str
    callback_url: str
    secret: str = field(repr=False)
    refresh_before: str | None
    arguments: dict[str, Any] = field(default_factory=dict)
    ttl_ms: int | None = None
    no_expiry: bool = False
    cursor: str | None = None


def _default_transport(
    url: str, headers: dict[str, str], payload: dict[str, Any]
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib_request.urlopen(  # noqa: S310
            req, timeout=DEFAULT_REQUEST_TIMEOUT.total_seconds()
        ) as resp:
            if resp.headers.get_content_type() == "text/event-stream":
                # The server may keep the stream open after the response, so stop reading there.
                lines = (line.decode("utf-8") for line in resp)
                return _response_from_event_stream(lines, payload["id"])
            raw = resp.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        # Transport-level rejections (e.g. HeaderMismatch on 400) carry a JSON-RPC error body.
        try:
            error_body = json.loads(exc.read().decode("utf-8"))
        except ValueError:
            raise exc from None
        if not isinstance(error_body, dict) or "error" not in error_body:
            raise
        return error_body
    return json.loads(raw)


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

    Due subscriptions are refreshed on `concurrent_refreshes` workers, raised when a deeper
    queue would otherwise start a request at or after its deadline, assuming every request
    takes the full `request_timeout`.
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

    def _due_deadline(self, state: SubscriptionState, now: datetime) -> datetime | None:
        """Return the deadline of a subscription due for refresh, or None if it is not due."""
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
        lead = self._refresh_margin
        granted_at = self._granted_at.get(state.id)
        if granted_at is not None:
            lead = min(lead, (deadline - granted_at) / 2)
        return deadline if now >= deadline - lead else None

    def _worker_count(self, deadlines: list[datetime], now: datetime) -> int:
        """Return the workers needed so each queued request starts before its deadline.

        `deadlines` is the queue in order. With W workers and every request taking the full
        `request_timeout` T, the request at position i starts at now + (i // W) * T. A deadline
        that has already passed cannot be met, so it does not add workers.
        """
        workers = min(len(deadlines), self._concurrent_refreshes)
        for position, deadline in enumerate(deadlines):
            remaining = deadline - now
            if remaining <= timedelta(0):
                continue
            # Batches can start at 0, T, 2T, ... strictly before the deadline.
            batches = math.ceil(remaining / self._request_timeout)
            workers = max(workers, math.ceil((position + 1) / batches))
        return workers

    def refresh_due(self) -> list[str]:
        """Refresh subscriptions within `refresh_margin` of `refreshBefore`, blocking until done.

        Due subscriptions are refreshed concurrently, earliest deadline first, so one slow
        server response does not push the others past their deadlines.
        """
        now = self._now()
        due = sorted(
            (deadline, sub_id, state)
            for sub_id, state in list(self._subscriptions.items())
            if (deadline := self._due_deadline(state, now)) is not None
        )
        if not due:
            return []
        workers = self._worker_count([deadline for deadline, _, _ in due], now)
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
