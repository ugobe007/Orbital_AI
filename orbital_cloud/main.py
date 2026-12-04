"""Orbital AI Cloud — FastAPI entrypoint.

Run locally:
    uvicorn orbital_cloud.main:app --reload --port 8090

Then open http://localhost:8090 for the Fleet Management Dashboard.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, contact, demo_rig, inbox, orchestrator, simulator
from .config import settings
from .events import hub
from . import plugins
from .models import APIScope, ControlTransport
from .oem_store import oem_store
from .routers import auth, dashboard, edge, oem
from .store import store

# Demo OEM partners with deliberately different grant levels so the governance table and
# scope-aware controls are visibly meaningful: full control, monitor+command, monitor-only.
_DEMO_OEMS = [
    ("Unitree Robotics (demo)", "Unitree", ControlTransport.ROS2,
     [APIScope.TELEMETRY, APIScope.STATE, APIScope.VELOCITY, APIScope.ESTOP, APIScope.MISSION, APIScope.MAP]),
    ("Deep Robotics (demo)", "Deep Robotics", ControlTransport.ROS2,
     [APIScope.TELEMETRY, APIScope.STATE, APIScope.ESTOP, APIScope.MISSION]),
    ("Agility Robotics (demo)", "Agility Robotics", ControlTransport.CLOUD_REST,
     [APIScope.TELEMETRY, APIScope.STATE]),
    # The rest of the demo floor's makers. Production runs strict scope mode, where a maker
    # with no partner record is refused everything but safety stops, so without these only
    # Unitree and Deep Robotics robots answered COME HERE / GO TO DOCK. Agility stays the
    # one deliberately limited partner, to show a maker's limits being respected.
    ("AgiBot (demo)", "AgiBot", ControlTransport.ROS2,
     [APIScope.TELEMETRY, APIScope.STATE, APIScope.ESTOP, APIScope.MISSION]),
    ("Fourier Robotics (demo)", "Fourier Robotics", ControlTransport.ROS2,
     [APIScope.TELEMETRY, APIScope.STATE, APIScope.ESTOP, APIScope.MISSION]),
    ("MagicLab (demo)", "MagicLab", ControlTransport.ROS2,
     [APIScope.TELEMETRY, APIScope.STATE, APIScope.ESTOP, APIScope.MISSION]),
]

_sim_task: asyncio.Task | None = None
_orch_task: asyncio.Task | None = None
_rig_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _sim_task, _orch_task, _rig_task
    if settings.seed_oems:
        oem_store.seed_demo(_DEMO_OEMS)
    if settings.simulator_enabled:
        _sim_task = asyncio.create_task(simulator.run())
        if settings.sim_rig:
            _rig_task = asyncio.create_task(demo_rig.run())
    if settings.orchestrator_enabled:
        _orch_task = asyncio.create_task(orchestrator.run())
    plugins.start()
    try:
        yield
    finally:
        await plugins.stop()
        for task in (_sim_task, _orch_task, _rig_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


app = FastAPI(title="Orbital AI Cloud", version=__version__, lifespan=lifespan)

# StageGate (TS) and ReadyForRobots (Py) frontends embed this dashboard/API cross-origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def _canonical_and_cache(request, call_next):
    """Canonical host + cache control.

    - 301 the www subdomain to the apex so search engines see a single canonical URL.
    - Always revalidate the SPA entry so a redeploy's cache-busted asset URLs are picked
      up immediately (StaticFiles has no cache-control by default, so browsers cache
      heuristically)."""
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host == "www.orbital-ai.io":
        target = f"https://orbital-ai.io{request.url.path}"
        if request.url.query:
            target += f"?{request.url.query}"
        return RedirectResponse(url=target, status_code=301)
    response = await call_next(request)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(edge.router)
app.include_router(oem.router)
app.include_router(contact.router)
app.include_router(inbox.router)

# Optional add-ons (ORBITAL_PLUGINS); none by default. Before the "/" mount below.
plugins.load(app)


@app.middleware("http")
async def _note_viewers(request, call_next):
    """Anyone using the dashboard or the API keeps the simulated floor running (see
    ``EventHub.watched``). Fly's health check and the marketing site don't."""
    p = request.url.path
    if p.startswith(("/api/", "/app", "/plugins/", "/v1/")):
        hub.touch()
    return await call_next(request)


_STARTED = time.time()


def _rss_mb() -> Optional[float]:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


@app.get("/health")
async def health() -> dict:
    """Liveness for Fly, plus what an operator needs to see the demo is healthy: is the floor
    ticking (or paused with nobody watching), has a tick failed, memory, viewers."""
    from .simulator import jam_stats, loop_stats
    now = time.time()
    sim = None
    if settings.simulator_enabled:
        sim = {"paused": loop_stats["paused"], "ticks": loop_stats["ticks"], "errors": loop_stats["errors"],
               "last_error": loop_stats["last_error"],
               "since_last_tick_s": None if not loop_stats["last_tick"] else round(now - loop_stats["last_tick"], 1),
               "jams_cleared": jam_stats["cleared"], "recent_jams": jam_stats["recent"]}
    return {
        "ok": True,
        "version": __version__,
        "facility": settings.facility_id,
        "robots": len(store.robots),
        "simulator": settings.simulator_enabled,
        "uptime_s": round(now - _STARTED),
        "memory_mb": _rss_mb(),
        "viewers": len(hub._clients),  # noqa: SLF001
        "idle_s": round(now - hub.last_seen),
        "floor": sim,
    }


# Static asset roots. The dashboard SPA and its assets (styles.css, app.js,
# orbital-logo.png) are referenced by absolute "/…" URLs, so those assets stay served
# from root. The public marketing site lives at "/" and the dashboard moves to "/app".
_DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"
_SITE_DIR = Path(__file__).resolve().parent.parent / "site"
_SITE_INDEX = _SITE_DIR / "index.html"
_DASHBOARD_INDEX = _DASHBOARD_DIR / "index.html"


@app.get("/", include_in_schema=False)
async def marketing_home():
    """Public marketing landing page (falls back to the dashboard if the site is absent)."""
    if _SITE_INDEX.is_file():
        return FileResponse(str(_SITE_INDEX))
    return FileResponse(str(_DASHBOARD_INDEX))


@app.get("/setup", include_in_schema=False)
@app.get("/setup/", include_in_schema=False)
async def setup_guide():
    """Install and deployment guide for the Digital Net camera system."""
    return FileResponse(str(_SITE_DIR / "setup.html"))


@app.get("/app", include_in_schema=False)
@app.get("/app/", include_in_schema=False)
async def dashboard_app():
    """The live fleet-control dashboard (its absolute asset URLs resolve at root)."""
    return FileResponse(str(_DASHBOARD_INDEX))


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await hub.connect(websocket)
    # Prime the newly-connected dashboard with the current fleet immediately.
    await websocket.send_json({"type": "fleet", "robots": [r.model_dump(mode="json") for r in store.fleet()]})
    try:
        while True:
            # We don't expect inbound messages; this keeps the socket open and
            # detects disconnects.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect(websocket)


# Marketing images live with the site. Mount before the dashboard catch-all so
# /assets/… is not swallowed by StaticFiles at "/".
_SITE_ASSETS = _SITE_DIR / "assets"
if _SITE_ASSETS.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_SITE_ASSETS)), name="site-assets")

# Serve dashboard assets (styles.css, app.js, orbital-logo.png) from root, registered
# last so it doesn't shadow the API or the explicit "/" and "/app" routes above. The
# marketing site reuses /orbital-logo.png from here.
if _DASHBOARD_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(_DASHBOARD_DIR), html=True), name="dashboard")
