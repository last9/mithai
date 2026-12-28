"""Last9-agnostic MCP Events client (protocol version 2026-07-28).

Supports:
- Negotiating `Mcp-Protocol-Version: 2026-07-28` on JSON-RPC HTTP requests.
- `events/list`, `events/poll`, `events/subscribe`, and `events/unsubscribe`.
- Automatic subscription refresh before `refreshBefore`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib import request as urllib_request

logger = logging.getLogger(__name__)

MCP_EVENTS_PROTOCOL_VERSION = "2026-07-28"
MCP_PROTOCOL_VERSION_HEADER = "Mcp-Protocol-Version"


def build_events_headers(extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    """Return HTTP headers negotiating MCP Events protocol version 2026-07-28."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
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
    """Tracks one active webhook subscription for automatic refresh."""

    id: str
    name: str
    callback_url: str
    secret: str
    refresh_before: str
    arguments: dict[str, Any] = field(default_factory=dict)
    ttl_ms: int | None = None


def _default_transport(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(url, data=body, headers=headers, method="POST")
    with urllib_request.urlopen(req, timeout=30) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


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

    def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        envelope: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params or {},
        }
        response = self._transport(self._endpoint_url, dict(self._headers), envelope)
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
        since: str | None = None,
    ) -> dict[str, Any]:
        """Poll occurrences for an event type."""
        params: dict[str, Any] = {"name": name}
        if arguments:
            params["arguments"] = arguments
        if cursor:
            params["cursor"] = cursor
        if since:
            params["since"] = since
        return self._call("events/poll", params)

    def events_subscribe(
        self,
        name: str,
        callback_url: str,
        secret: str,
        arguments: dict[str, Any] | None = None,
        ttl_ms: int | None = None,
        subscription_id: str | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        """Create or refresh a webhook subscription."""
        params: dict[str, Any] = {
            "name": name,
            "delivery": {
                "mode": "webhook",
                "url": callback_url,
                "secret": secret,
            },
        }
        if subscription_id:
            params["id"] = subscription_id
        if arguments:
            params["arguments"] = arguments
        if ttl_ms is not None and ttl_ms > 0:
            params["ttlMs"] = ttl_ms
        if since:
            params["since"] = since
        return self._call("events/subscribe", params)

    def events_unsubscribe(self, subscription_id: str) -> dict[str, Any]:
        """Remove an active webhook subscription."""
        return self._call("events/unsubscribe", {"id": subscription_id})


def _parse_iso8601(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class SubscriptionRefresher:
    """Refreshes active MCP Event subscriptions before their `refreshBefore` deadline."""

    def __init__(
        self,
        client: MCPEventsClient,
        now_fn: Callable[[], datetime] | None = None,
        jitter_seconds: float = 5.0,
    ) -> None:
        self._client = client
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._jitter_seconds = jitter_seconds
        self._subscriptions: dict[str, SubscriptionState] = {}

    def track(self, state: SubscriptionState) -> None:
        self._subscriptions[state.id] = state

    def untrack(self, subscription_id: str) -> None:
        self._subscriptions.pop(subscription_id, None)

    def refresh_due(self) -> list[str]:
        """Synchronously refresh any subscription whose `refreshBefore` has passed."""
        now = self._now()
        refreshed: list[str] = []
        for sub_id, state in list(self._subscriptions.items()):
            deadline = _parse_iso8601(state.refresh_before)
            if deadline is None or now < deadline:
                continue
            try:
                res = self._client.events_subscribe(
                    name=state.name,
                    callback_url=state.callback_url,
                    secret=state.secret,
                    arguments=state.arguments,
                    ttl_ms=state.ttl_ms,
                    subscription_id=state.id,
                )
                if new_refresh := res.get("refreshBefore"):
                    state.refresh_before = str(new_refresh)
                refreshed.append(sub_id)
            except Exception:
                logger.warning("Failed to refresh MCP event subscription %s", sub_id, exc_info=True)
        return refreshed

    async def run_forever(self, stop_event: asyncio.Event, poll_interval_seconds: float = 15.0) -> None:
        """Background loop that periodically refreshes due subscriptions with jitter."""
        while not stop_event.is_set():
            self.refresh_due()
            delay = poll_interval_seconds + random.uniform(0, self._jitter_seconds)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
