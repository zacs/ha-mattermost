"""Tests for custom_components.mattermost.websocket."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web

from custom_components.mattermost.websocket import (
    MattermostWebSocketClient,
    _websocket_url,
)


def _text_msg(payload: dict) -> MagicMock:
    msg = MagicMock()
    msg.type = aiohttp.WSMsgType.TEXT
    msg.data = json.dumps(payload)
    return msg


class FakeWebSocket:
    """Fake ClientWebSocketResponse: async context manager + async iterator.

    Stops the owning client's reconnect loop on exit, so a test only has to
    reason about a single connection pass instead of an infinite retry loop.
    """

    def __init__(
        self, messages: list[MagicMock], client: MattermostWebSocketClient
    ) -> None:
        self._messages = list(messages)
        self._client = client
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._client._stopping = True
        return False


def _patched_session(fake_ws: FakeWebSocket) -> MagicMock:
    session = MagicMock()
    session.ws_connect = MagicMock(return_value=fake_ws)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class TestWebSocketUrl:
    def test_https_to_wss(self) -> None:
        assert (
            _websocket_url("https://mm.example.com")
            == "wss://mm.example.com/api/v4/websocket"
        )

    def test_http_to_ws(self) -> None:
        assert (
            _websocket_url("http://localhost:8065")
            == "ws://localhost:8065/api/v4/websocket"
        )


async def test_sends_auth_challenge_first(hass) -> None:
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )
    fake_ws = FakeWebSocket([], client)

    with patch("aiohttp.ClientSession", return_value=_patched_session(fake_ws)):
        await client._run_forever()

    assert fake_ws.sent == [
        {"seq": 1, "action": "authentication_challenge", "data": {"token": "tok"}}
    ]
    on_message.assert_not_awaited()


async def test_posted_events_forwarded(hass) -> None:
    event = {"event": "posted", "data": {"post": "{}"}}
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )
    fake_ws = FakeWebSocket([_text_msg(event)], client)

    handled = asyncio.Event()
    on_message.side_effect = lambda _: handled.set()

    with patch("aiohttp.ClientSession", return_value=_patched_session(fake_ws)):
        client.async_start()
        await asyncio.wait_for(handled.wait(), timeout=5)
        await client.async_stop()

    on_message.assert_awaited_once_with(event)


async def test_non_posted_events_ignored(hass) -> None:
    event = {"event": "typing", "data": {}}
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )
    fake_ws = FakeWebSocket([_text_msg(event)], client)

    with patch("aiohttp.ClientSession", return_value=_patched_session(fake_ws)):
        await client._run_forever()

    assert client._events.empty()


async def test_reconnects_with_backoff_on_drop(hass) -> None:
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )

    call_count = 0

    class BrokenSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise aiohttp.ClientConnectionError("boom")

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            client._stopping = True

    with (
        patch("aiohttp.ClientSession", return_value=BrokenSession()),
        patch("asyncio.sleep", side_effect=fake_sleep),
    ):
        await client._run_forever()

    assert call_count == 2
    assert sleep_calls == [5, 10]


async def _run_with_clean_closes(hass, messages: list[MagicMock], closes: int):
    """Run against a server that sends messages, then closes, every time.

    Returns the delays slept between connections, stopping after `closes`.
    """
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", AsyncMock()
    )
    connections = 0

    class CleanlyClosingWebSocket(FakeWebSocket):
        async def __aexit__(self, exc_type, exc, tb):
            return False

    def new_session():
        nonlocal connections
        connections += 1
        if connections > closes:
            # Reconnected without sleeping: end the loop instead of hanging.
            client._stopping = True
        return _patched_session(CleanlyClosingWebSocket(messages, client))

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        if len(sleep_calls) >= closes:
            client._stopping = True

    with (
        patch("aiohttp.ClientSession", side_effect=new_session),
        patch("asyncio.sleep", side_effect=fake_sleep),
    ):
        await client._run_forever()

    assert connections == closes, "reconnected without backing off"
    return sleep_calls


async def test_backs_off_when_server_closes_before_auth(hass) -> None:
    """A rejected token is a clean close with no reply; keep backing off."""
    assert await _run_with_clean_closes(hass, [], closes=3) == [5, 10, 20]


async def test_successful_auth_resets_backoff(hass) -> None:
    auth_ok = _text_msg({"status": "OK", "seq_reply": 1})
    assert await _run_with_clean_closes(hass, [auth_ok], closes=3) == [5, 5, 5]


async def test_stop_prevents_further_reconnects(hass) -> None:
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )
    client._stopping = True

    call_count = 0

    class BrokenSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise aiohttp.ClientConnectionError("boom")

    with patch("aiohttp.ClientSession", return_value=BrokenSession()):
        await client._run_forever()

    assert call_count == 0


async def test_async_stop_cancels_background_task(hass) -> None:
    on_message = AsyncMock()
    client = MattermostWebSocketClient(
        hass, "https://mm.example.com", "tok", on_message
    )
    fake_ws = FakeWebSocket([], client)

    with patch("aiohttp.ClientSession", return_value=_patched_session(fake_ws)):
        client.async_start()
        await client.async_stop()

    assert client._task is None
    assert client._worker is None


@pytest.fixture
def fast_heartbeat():
    """Shorten the heartbeat (pong deadline 0.25s) and skip the backoff delay."""
    module = "custom_components.mattermost.websocket"
    with (
        patch(f"{module}.HEARTBEAT_SECONDS", 0.5),
        patch(f"{module}.MIN_BACKOFF_SECONDS", 0),
    ):
        yield


async def test_heartbeat_reconnects_when_server_goes_silent(
    hass, socket_enabled, aiohttp_server, fast_heartbeat
) -> None:
    """A connection that dies without being closed is noticed and replaced."""
    reconnected = asyncio.Event()
    connections = 0

    async def handler(request):
        nonlocal connections
        connections += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if connections == 1:
            await reconnected.wait()  # Not reading, so pings go unanswered.
        else:
            reconnected.set()
            await ws.receive()
        return ws

    app = web.Application()
    app.router.add_get("/api/v4/websocket", handler)
    server = await aiohttp_server(app)

    client = MattermostWebSocketClient(
        hass, str(server.make_url("")).rstrip("/"), "tok", AsyncMock()
    )
    client.async_start()
    try:
        await asyncio.wait_for(reconnected.wait(), timeout=10)
    finally:
        reconnected.set()
        await client.async_stop()


async def test_slow_handler_keeps_connection_and_order(
    hass, socket_enabled, aiohttp_server, fast_heartbeat
) -> None:
    """Waiting on a slow conversation agent must not trip the heartbeat."""
    connections = 0

    async def handler(request):
        nonlocal connections
        connections += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        for number in (1, 2):
            await ws.send_json({"event": "posted", "data": {"number": number}})
        async for _ in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_get("/api/v4/websocket", handler)
    server = await aiohttp_server(app)

    handled = []
    done = asyncio.Event()

    async def on_message(event):
        number = event["data"]["number"]
        if number == 1:
            await asyncio.sleep(1.5)  # Three heartbeat intervals.
        handled.append(number)
        if number == 2:
            done.set()

    client = MattermostWebSocketClient(
        hass, str(server.make_url("")).rstrip("/"), "tok", on_message
    )
    client.async_start()
    try:
        await asyncio.wait_for(done.wait(), timeout=10)
    finally:
        await client.async_stop()

    assert handled == [1, 2]
    assert connections == 1
