"""Tests for the Last9-agnostic MCP Events client."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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
