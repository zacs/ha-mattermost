"""Thin transport layer for Mattermost's WebSocket event API."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

MIN_BACKOFF_SECONDS = 5
MAX_BACKOFF_SECONDS = 60

# Ping the server after this long without traffic, and treat the connection as
# dead if no pong arrives within half this time.
HEARTBEAT_SECONDS = 30

# Sequence number of the authentication request, echoed in the server's reply.
AUTH_SEQ = 1


def _websocket_url(base_url: str) -> str:
    """Derive the wss://.../api/v4/websocket URL from an http(s) base URL."""
    if base_url.startswith("https://"):
        host = base_url[len("https://") :]
        scheme = "wss://"
    elif base_url.startswith("http://"):
        host = base_url[len("http://") :]
        scheme = "ws://"
    else:
        host = base_url
        scheme = "wss://"
    return f"{scheme}{host}/api/v4/websocket"


class MattermostWebSocketClient:
    """Maintains a persistent connection to Mattermost's WebSocket event API."""

    def __init__(
        self,
        hass: HomeAssistant,
        base_url: str,
        token: str,
        on_message: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Initialize the websocket client."""
        self._hass = hass
        self._base_url = base_url
        self._token = token
        self._on_message = on_message
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._worker: asyncio.Task | None = None
        self._stopping = False

    def async_start(self) -> None:
        """Start the background connection loop and the event worker."""
        self._stopping = False
        self._task = self._hass.async_create_background_task(
            self._run_forever(), name="mattermost_websocket"
        )
        self._worker = self._hass.async_create_background_task(
            self._process_events(), name="mattermost_websocket_events"
        )

    async def async_stop(self) -> None:
        """Stop the background tasks and wait for them to exit."""
        self._stopping = True
        tasks = [task for task in (self._task, self._worker) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._worker = None

    async def _process_events(self) -> None:
        """Pass queued events to the callback, one at a time and in order.

        This is separate from the read loop because the callback can wait a long
        time for a conversation agent. aiohttp only notices pongs while the
        socket is being read, so handling events in the read loop would make the
        heartbeat drop a healthy connection.
        """
        while True:
            event = await self._events.get()
            try:
                await self._on_message(event)
            except Exception:
                _LOGGER.exception("Error handling Mattermost websocket event")

    async def _run_forever(self) -> None:
        """Connect, authenticate, and forward posted events, reconnecting on drop."""
        backoff = MIN_BACKOFF_SECONDS
        url = _websocket_url(self._base_url)

        while not self._stopping:
            reason: object = "connection closed"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(
                        url, ssl=False, heartbeat=HEARTBEAT_SECONDS
                    ) as ws:
                        _LOGGER.debug("Connected to Mattermost websocket at %s", url)
                        await ws.send_json(
                            {
                                "seq": AUTH_SEQ,
                                "action": "authentication_challenge",
                                "data": {"token": self._token},
                            }
                        )

                        async for msg in ws:
                            if self._stopping:
                                break
                            if msg.type == aiohttp.WSMsgType.ERROR:
                                reason = msg.data
                                continue
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                event = json.loads(msg.data)
                            except ValueError:
                                _LOGGER.debug("Ignoring non-JSON websocket message")
                                continue
                            if (
                                event.get("status") == "OK"
                                and event.get("seq_reply") == AUTH_SEQ
                            ):
                                # Only a successful login resets the backoff: with
                                # a rejected token the server accepts the
                                # connection, then closes it without an error.
                                backoff = MIN_BACKOFF_SECONDS
                                continue
                            if event.get("event") == "posted":
                                self._events.put_nowait(event)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                reason = err

            # Reached after an error and after a clean close alike, so that a
            # server that keeps closing the connection is not hammered.
            if self._stopping:
                break
            _LOGGER.warning(
                "Mattermost websocket connection lost (%s); reconnecting in %ds",
                reason,
                backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
