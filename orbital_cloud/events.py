"""WebSocket hub for live dashboard updates.

The simulator (and real edge ingest) push two message kinds to every connected
dashboard: `fleet` snapshots and `alert` events.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from typing import Any

from fastapi import WebSocket

SEND_TIMEOUT_S = 2.0
IDLE_PAUSE = os.getenv("ORBITAL_IDLE_PAUSE", "1").strip().lower() not in ("0", "false", "no", "off")
IDLE_AFTER_S = float(os.getenv("ORBITAL_IDLE_AFTER_S", "60"))


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self.last_seen = time.time()     # last time anyone looked: a dashboard or an API call

    def touch(self) -> None:
        self.last_seen = time.time()

    @property
    def watched(self) -> bool:
        """Someone is looking at the demo: a dashboard is connected, or the API was used in the
        last IDLE_AFTER_S. The simulated floor (and plugins such as Pingcast) pause otherwise,
        and pick up the moment someone opens the page. ORBITAL_IDLE_PAUSE=0 keeps it running."""
        if not IDLE_PAUSE or self._clients:
            return True
        return time.time() - self.last_seen < IDLE_AFTER_S

    async def connect(self, ws: WebSocket) -> None:
        self.touch()
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        self.touch()
        async with self._lock:
            self._clients.discard(ws)

    @property
    def has_clients(self) -> bool:
        return bool(self._clients)

    async def broadcast(self, message: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._clients)
        if not clients:
            return
        text = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
        dead: list[WebSocket] = []
        for ws in clients:
            try:
                # A half-open connection (laptop asleep, phone off wifi) would otherwise block
                # here and freeze the simulator loop for every dashboard.
                await asyncio.wait_for(ws.send_text(text), SEND_TIMEOUT_S)
            except Exception:  # noqa: BLE001 — client vanished mid-send or stopped reading
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(ws.close(), SEND_TIMEOUT_S)


hub = EventHub()
