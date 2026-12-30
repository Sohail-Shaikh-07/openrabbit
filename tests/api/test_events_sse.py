"""Unit and integration tests for PlatformEventBus and `/api/v1/events` SSE routes (OP-208)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import (
    PlatformAuthStore,
    PlatformEventBus,
    SubscriberLimitReachedError,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _make_client(
    tmp_path: Path,
    *,
    bus: PlatformEventBus | None = None,
    enabled: bool = True,
) -> tuple[TestClient, PlatformEventBus, str]:
    boot_tok = "boot-sse-" + "token-123"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=enabled,
            bootstrap_token_env="TEST_SSE_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    event_bus = bus or PlatformEventBus(max_history=20, max_queue_size=4, max_subscribers=2)
    store = PlatformAuthStore(tmp_path / "auth.db")
    app = create_app(
        settings,
        auth_store=store,
        auth_env={"TEST_SSE_BOOT": boot_tok},
        event_bus=event_bus,
    )
    client = TestClient(app)
    if enabled:
        resp = client.post(
            "/api/v1/auth/token-login",
            json={"token": boot_tok, "login": "sse-admin"},
        )
        assert resp.status_code == 200
    return client, event_bus, boot_tok


def test_event_bus_publish_validation_backpressure_and_subscriber_cap() -> None:
    bus = PlatformEventBus(max_history=5, max_queue_size=4, max_subscribers=1)

    with pytest.raises(ValueError, match="Invalid SSE event_type"):
        bus.publish("bad\nevent:injected", {})

    with bus.subscribe() as queue:
        assert bus.subscriber_count == 1
        with pytest.raises(SubscriberLimitReachedError), bus.subscribe():
            pass

        for idx in range(7):
            bus.publish(
                "review.completed",
                {"pr": idx},
                repository="Sohail-Shaikh-07/openrabbit\r\ninjected",
            )

        # Bounded queue drops oldest without blocking; max_queue_size == 4
        drained = []
        while not queue.empty():
            drained.append(queue.get_nowait())
        assert len(drained) == 4
        assert [e.payload["pr"] for e in drained] == [3, 4, 5, 6]
        assert "\n" not in (drained[-1].repository or "")
        frame = drained[-1].to_sse_frame()
        assert frame.startswith("id: evt-7\nevent: review.completed\ndata: {")
        assert frame.endswith("\n\n")

    assert bus.subscriber_count == 0
    assert len(bus.recent_events(limit=10)) == 5


def test_events_recent_and_sse_stream_auth_and_last_event_id_replay(tmp_path: Path) -> None:
    unauth_client, _, _ = _make_client(tmp_path / "disabled", enabled=False)
    assert unauth_client.get("/api/v1/events/recent").status_code == 503
    assert unauth_client.get("/api/v1/events/stream?max_events=1").status_code == 503

    client, bus, _ = _make_client(tmp_path / "enabled", enabled=True)
    bus.publish("review.completed", {"pr_number": 379}, repository="org/alpha")
    bus.publish("quality_gate.evaluated", {"grade": "A"}, repository="org/beta")
    bus.publish("approvability.evaluated", {"verdict": "approved"}, repository="org/alpha")

    recent_all = client.get("/api/v1/events/recent").json()
    assert len(recent_all["events"]) == 3

    recent_alpha = client.get(
        "/api/v1/events/recent",
        params={"repository": "org/alpha"},
    ).json()
    assert [e["event_type"] for e in recent_alpha["events"]] == [
        "review.completed",
        "approvability.evaluated",
    ]

    # Stream with Last-Event-ID=evt-1 and max_events=3 yields connected + evt-2 + evt-3 cleanly
    stream_resp = client.get(
        "/api/v1/events/stream",
        params={"max_events": 3},
        headers={"Last-Event-ID": "evt-1"},
    )
    assert stream_resp.status_code == 200
    assert stream_resp.headers["content-type"].startswith("text/event-stream")
    body = stream_resp.text
    assert "event: connected" in body
    assert "id: evt-1" not in body
    assert "id: evt-2\nevent: quality_gate.evaluated" in body
    assert "id: evt-3\nevent: approvability.evaluated" in body
    # Subscriber cleaned up after stream finished
    assert bus.subscriber_count == 0
