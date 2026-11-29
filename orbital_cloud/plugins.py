"""Optional add-ons, loaded only when the operator names them.

ORBITAL_PLUGINS is a comma-separated list of importable module names. Each module
exposes ``setup(app) -> dict | None``; the dict may contain:

  scripts: list[str]   URLs of dashboard scripts the add-on serves (loaded by /app)
  tasks:   list[Callable[[], Awaitable]]   background coroutines started with the app

Nothing is loaded by default, so the public build is unchanged.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
from typing import Awaitable, Callable

from fastapi import FastAPI

log = logging.getLogger("orbital.plugins")

_scripts: list[str] = []
_task_factories: list[Callable[[], Awaitable]] = []
_running: list[asyncio.Task] = []
loaded: list[str] = []


def names() -> list[str]:
    return [n.strip() for n in os.environ.get("ORBITAL_PLUGINS", "").split(",") if n.strip()]


def load(app: FastAPI) -> None:
    """Call before the catch-all StaticFiles mount so add-on routes are reachable."""
    for name in names():
        try:
            mod = importlib.import_module(name)
            info = mod.setup(app) or {}
        except Exception:                      # one bad add-on must not take the app down
            log.exception("plugin %s failed to load", name)
            continue
        _scripts.extend(info.get("scripts", []))
        _task_factories.extend(info.get("tasks", []))
        loaded.append(name)
        log.info("plugin %s loaded", name)

    @app.get("/api/plugins")
    async def list_plugins() -> dict:
        return {"plugins": loaded, "scripts": list(_scripts)}


def start() -> None:
    for factory in _task_factories:
        _running.append(asyncio.create_task(factory()))


async def stop() -> None:
    for task in _running:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    _running.clear()
