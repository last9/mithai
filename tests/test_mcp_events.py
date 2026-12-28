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


def test_events_client_negotiates_protocol_version_and_rpcs():
    calls: list[dict] = []
    client = MCPEventsClient(
        "https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer tok"},
        transport=_recording_transport(calls, {"jsonrpc": "2.0", "id": 1, "result": {"events": []}}),
    )

    client.events_list()
    client.events_poll("example.alert", arguments={"severity": "high"}, since="2026-12-28T09:30:00Z")
    client.events_subscribe(
        "example.alert",
        callback_url="https://agent.example.com/hook",
        secret="whsec_abc",
        arguments={"service": "api"},
        ttl_ms=3600000,
        subscription_id="sub-1",
    )
    client.events_unsubscribe("sub-1")

    assert len(calls) == 4
    for call in calls:
        assert call["headers"][MCP_PROTOCOL_VERSION_HEADER] == MCP_EVENTS_PROTOCOL_VERSION
        assert call["headers"]["Authorization"] == "Bearer tok"

    assert calls[0]["payload"]["method"] == "events/list"
    assert calls[1]["payload"]["method"] == "events/poll"
    assert calls[1]["payload"]["params"]["since"] == "2026-12-28T09:30:00Z"
    assert calls[2]["payload"]["method"] == "events/subscribe"
    assert calls[2]["payload"]["params"]["id"] == "sub-1"
    assert calls[2]["payload"]["params"]["delivery"]["mode"] == "webhook"
    assert calls[3]["payload"]["method"] == "events/unsubscribe"
    assert calls[3]["payload"]["params"] == {"id": "sub-1"}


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
    assert calls[0]["payload"]["params"]["id"] == "sub-due"
