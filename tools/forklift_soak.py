"""Forklift soak: run the simulated forklifts (with or without the walking crowd) for a long
stretch and measure what an investor would notice.

    python3 tools/forklift_soak.py [minutes] [seed] [crowd]

Reports how deep any footprint (body + forks + pallet) ever cut into a rack or a wall, how
often, pallets shipped, time spent stopped, the longest single stop, deadlocks, the closest a
person came, how many times a forklift itself moved closer to someone already inside its stop
distance (people do walk up to a stopped forklift; a forklift must never close in), the
smallest forklift-to-forklift gap, moves let through into a rack (forced) and routes the
forklift planner couldn't make (fallback).
"""
from __future__ import annotations

import math
import random
import sys
import time

sys.path.insert(0, ".")

from orbital_cloud import objects as om  # noqa: E402
from orbital_cloud.config import WAREHOUSE  # noqa: E402
from orbital_cloud.objects import Box, SimObjects  # noqa: E402

RACKS = [Box(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2, 0.0, r["w"] / 2, r["h"] / 2) for r in WAREHOUSE["racks"]]
W, H = float(WAREHOUSE["width_m"]), float(WAREHOUSE["height_m"])


def depth_into(box: Box, rack: Box) -> float:
    """How far the footprint reaches into the rack: the deepest corner inside it, or the
    deepest rack corner inside the footprint (0 when they don't overlap)."""
    if not box.overlaps(rack):
        return 0.0
    best = 0.0
    for a, b in ((box, rack), (rack, box)):
        for x, y in a.corners():
            dx, dy = x - b.cx, y - b.cy
            lx, ly = dx * b._c + dy * b._s, -dx * b._s + dy * b._c
            if abs(lx) < b.hl and abs(ly) < b.hw:
                best = max(best, min(b.hl - abs(lx), b.hw - abs(ly)))
    return best or 0.01   # edges cross without a corner inside: shallow


def wall_depth(box: Box) -> float:
    return max([0.0] + [max(-x, -y, x - W, y - H) for x, y in box.corners()])


def run(minutes: float, seed: int, crowd_on: bool) -> dict:
    random.seed(seed)
    sim = SimObjects(seed=seed)
    crowd = None
    if crowd_on:
        from orbital_cloud.workers import SimCrowd, worker_store
        worker_store.clear()
        crowd = SimCrowd()
        crowd.spawn(8)
    now, dt = 1_000_000.0, 0.2
    if crowd:
        for w in crowd._walkers:
            w.dwell_until = now + 2
    steps = int(minutes * 60 / dt)
    deepest, cut_s, wall = 0.0, 0.0, 0.0
    stopped = {f.id: 0.0 for f in sim.forklifts}
    run_len = {f.id: 0.0 for f in sim.forklifts}
    longest = 0.0
    closest, gap, dead = 99.0, 99.0, 0.0
    where = ""
    fault = [0]
    t0 = time.time()
    for i in range(steps):
        now += dt
        people = []
        if crowd:
            from orbital_cloud.workers import worker_store
            crowd.tick(dt, now=now, horns=sim.horns())
            people = [(w.id, w.pose.x, w.pose.y) for w in worker_store.list(now)]
        before = {f.id: f.box for f in sim.forklifts}
        sim.batch(dt, people=people)
        for f in sim.forklifts:
            for _, x, y in people:
                d1, d0 = f.box.dist(x, y), before[f.id].dist(x, y)
                if d1 < om.PERSON_STOP_M - 1e-6 and d1 < d0 - 1e-6:
                    fault[0] += 1
        a, b = sim.forklifts
        gap = min(gap, a.box.gap(b.box))
        dead = max(dead, sim.deadlock_s)
        for f in sim.forklifts:
            box = f.box
            d = max(depth_into(box, r) for r in RACKS)
            if d > 0:
                cut_s += dt
                if d > deepest:
                    deepest, where = d, f"{f.id} at ({f.x:.1f},{f.y:.1f}) yaw {math.degrees(f.yaw):.0f}° {f.activity}"
            wall = max(wall, wall_depth(box))
            if f.blocked_by and f.blocked_by != "rack":
                stopped[f.id] += dt
                run_len[f.id] += dt
                longest = max(longest, run_len[f.id])
            else:
                run_len[f.id] = 0.0
            for _, x, y in people:
                closest = min(closest, box.dist(x, y))
    if crowd:
        from orbital_cloud.workers import worker_store
        worker_store.clear()
    return {"minutes": minutes, "seed": seed, "crowd": crowd_on, "shipped": sim.shipped,
            "deepest_rack_cut_m": round(deepest, 2), "rack_cut_s": round(cut_s, 1), "where": where,
            "wall_cut_m": round(wall, 2),
            "stopped_pct": round(100 * sum(stopped.values()) / (2 * minutes * 60), 1),
            "longest_stop_s": round(longest, 1), "worst_deadlock_s": round(dead, 1),
            "closest_person_m": round(closest, 2) if crowd_on else None,
            "forklift_moved_into_stop_zone": fault[0] if crowd_on else None, "min_forklift_gap_m": round(gap, 2),
            "forced_moves": sim.forced_moves, "fallback_routes": sim.fallback_routes, "wall_s": round(time.time() - t0, 1)}


if __name__ == "__main__":
    mins = float(sys.argv[1]) if len(sys.argv) > 1 else 20
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    crowd = (sys.argv[3] if len(sys.argv) > 3 else "1") == "1"
    print(run(mins, seed, crowd))
