"""Venue templates: every venue lays out cleanly, runs, and switching back restores the warehouse."""
import asyncio
import math

import pytest

from orbital_cloud import pathing, simulator, venues
from orbital_cloud.config import SEQUENCE_THEMES, WAREHOUSE
from orbital_cloud.objects import object_store
from orbital_cloud.config import settings
from orbital_cloud.store import store
from orbital_cloud.workers import worker_store


@pytest.fixture(autouse=True)
def _back_to_the_warehouse():
    yield
    venues.apply("warehouse")
    # The crowd and the tracked objects belong to the running app, not to other tests (objects
    # stamped on the test's fast clock would otherwise linger a minute in real time).
    worker_store.clear()
    from orbital_cloud.models import ObjectsIn
    object_store.ingest(settings.facility_id, ObjectsIn(source="sim", replace=True, objects=[]))


def _inside(x, y):
    return any(r["x"] < x < r["x"] + r["w"] and r["y"] < y < r["y"] + r["h"] for r in WAREHOUSE["racks"])


@pytest.mark.parametrize("vid", venues.ORDER)
def test_each_venue_lays_out_cleanly(vid):
    v = venues.VENUES[vid]
    ids = {s["id"] for s in v["stations"]}
    for th in v["themes"]:
        assert set(th["pickup"]) | set(th["dropoff"]) <= ids, th["id"]
    venues.apply(vid)
    first = WAREHOUSE["stations"][0]
    for s in WAREHOUSE["stations"] + WAREHOUSE["charge_stations"]:
        assert not pathing._point_blocked(s["x"], s["y"]), (vid, s["id"])
        assert pathing.plan((first["x"], first["y"]), (s["x"], s["y"])), (vid, s["id"])
    if v.get("pingcast"):
        assert not pathing._point_blocked(*v["pingcast"]["handheld"])


@pytest.mark.parametrize("vid", [v for v in venues.ORDER if v != "warehouse"])
def test_each_venue_runs_with_robots_and_people_and_no_vehicles(vid, monkeypatch):
    import time as _time
    clock = {"t": _time.time()}
    monkeypatch.setattr(_time, "time", lambda: clock["t"])     # 30 s of floor, run in a moment
    simulator.prime()
    venues.apply(vid)
    assert WAREHOUSE["venue"] == vid and SEQUENCE_THEMES == venues.VENUES[vid]["themes"]
    start = {r.id: (r.pose_external.x, r.pose_external.y) for r in store.robots.values()}

    async def run():
        for _ in range(300):                       # 60 s of floor at 5 Hz
            clock["t"] += 0.2
            await simulator._step(0.2)
    asyncio.run(run())
    moved = sum(math.dist(start[r.id], (r.pose_external.x, r.pose_external.y)) > 1.0 for r in store.robots.values())
    assert moved >= 4, f"only {moved} robots got anywhere in the {vid}"
    for r in store.robots.values():
        assert not _inside(r.pose_external.x, r.pose_external.y), (vid, r.id)
    people = worker_store.list()
    assert people and all(w.role in venues.VENUES[vid]["people_roles"] for w in people)
    assert not [o for o in object_store.list(settings.facility_id) if o.label in ("forklift", "truck", "pallet")]


def test_switching_back_restores_the_warehouse_and_its_forklifts():
    venues.apply("hotel")
    venues.apply("warehouse")
    assert [r["id"] for r in WAREHOUSE["racks"]] == list("ABCDEFGHI")
    assert WAREHOUSE["vehicles"] and WAREHOUSE["dock"] and len(WAREHOUSE["dock_lanes"]) == 3
    assert [t["id"] for t in SEQUENCE_THEMES][:2] == ["inbound", "picking"]
    assert len(simulator.sim_objects.forklifts) == 2
    assert pathing._point_blocked(3.5, 4.0)          # inside rack A again


def test_unknown_venue_is_refused():
    with pytest.raises(KeyError):
        venues.apply("moon-base")
