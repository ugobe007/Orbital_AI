"""The demo pauses when nobody is watching, picks up when someone is, survives a bad tick, and
says how it is doing on /health."""
import asyncio
import time

from fastapi.testclient import TestClient

from orbital_cloud import events, simulator
from orbital_cloud.events import hub
from orbital_cloud.main import app

client = TestClient(app)


def test_watched_means_a_dashboard_or_recent_api_use(monkeypatch):
    monkeypatch.setattr(events, "IDLE_PAUSE", True)
    monkeypatch.setattr(hub, "last_seen", time.time() - events.IDLE_AFTER_S - 5)
    assert not hub.watched
    hub.touch()
    assert hub.watched
    monkeypatch.setattr(events, "IDLE_PAUSE", False)
    monkeypatch.setattr(hub, "last_seen", 0.0)
    assert hub.watched                       # ORBITAL_IDLE_PAUSE=0: always running


def test_the_api_wakes_the_floor_but_fly_health_checks_do_not(monkeypatch):
    monkeypatch.setattr(hub, "last_seen", 0.0)
    client.get("/health")
    assert hub.last_seen == 0.0
    client.get("/api/dashboard/fleet")
    assert time.time() - hub.last_seen < 5


def test_health_reports_memory_viewers_and_the_floor():
    body = client.get("/health").json()
    assert body["ok"] is True
    for key in ("uptime_s", "memory_mb", "viewers", "idle_s", "floor"):
        assert key in body


def test_a_failing_tick_does_not_stop_the_floor(monkeypatch):
    calls = {"n": 0}

    async def flaky(dt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(simulator, "_step", flaky)
    monkeypatch.setattr(simulator, "prime", lambda: None)
    monkeypatch.setattr(simulator.sim_crowd, "spawn", lambda n: None)
    monkeypatch.setattr(events, "IDLE_PAUSE", False)
    before = dict(simulator.loop_stats)

    async def go():
        task = asyncio.create_task(simulator.run())
        await asyncio.sleep(1.0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert simulator.loop_stats["errors"] == before["errors"] + 1
    assert "boom" in simulator.loop_stats["last_error"]
    assert calls["n"] >= 3                   # kept ticking after the failure


def test_the_floor_holds_still_with_nobody_watching(monkeypatch):
    calls = {"n": 0}

    async def step(dt):
        calls["n"] += 1

    monkeypatch.setattr(simulator, "_step", step)
    monkeypatch.setattr(simulator, "prime", lambda: None)
    monkeypatch.setattr(simulator.sim_crowd, "spawn", lambda n: None)
    monkeypatch.setattr(events, "IDLE_PAUSE", True)
    monkeypatch.setattr(hub, "last_seen", 0.0)

    async def go():
        task = asyncio.create_task(simulator.run())
        await asyncio.sleep(0.6)
        paused_calls = calls["n"]
        hub.touch()                               # someone opens the page
        await asyncio.sleep(1.6)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return paused_calls

    paused_calls = asyncio.run(go())
    assert paused_calls == 0
    assert calls["n"] >= 2 and simulator.loop_stats["paused"] is False
