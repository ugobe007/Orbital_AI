"""Obstacle-aware pathing: routes bend around racks and the sim never drives through one."""
import asyncio
import math

from orbital_cloud import pathing, simulator
from orbital_cloud.config import WAREHOUSE
from orbital_cloud.store import store


def _in_any_rack(x: float, y: float) -> bool:
    """Point inside a *raw* rack rectangle (no inflation) — a true collision."""
    for r in WAREHOUSE["racks"]:
        if r["x"] <= x <= r["x"] + r["w"] and r["y"] <= y <= r["y"] + r["h"]:
            return True
    return False


def test_direct_path_when_clear_is_a_single_segment():
    route = pathing.plan((1.0, 15.0), (23.0, 15.0))  # along the top, no racks
    assert route == [(23.0, 15.0)]


def test_route_bends_around_a_blocking_rack():
    start, goal = (2.0, 4.5), (9.0, 4.5)  # straight line crosses racks A and B
    assert pathing._segment_clear(start, goal) is False
    route = pathing.plan(start, goal)
    assert route[-1] == goal
    # Every leg of the followed path clears the inflated racks, and no waypoint is inside one.
    pts = [start, *route]
    assert all(pathing._segment_clear(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
    assert not any(pathing._point_blocked(x, y) for x, y in route[:-1])


def test_simulator_never_drives_a_robot_through_a_rack():
    simulator.prime()
    for _ in range(400):                      # ~80s of sim at 5Hz
        asyncio.run(simulator._tick(0.2))
        for r in store.robots.values():
            assert not _in_any_rack(r.pose_external.x, r.pose_external.y), (
                f"{r.id} drove into a rack at ({r.pose_external.x:.2f}, {r.pose_external.y:.2f})"
            )


def test_operator_waypoint_routes_around_obstacle():
    simulator.prime()
    rid = next(iter(store.robots))
    robot = store.robots[rid]
    robot.pose_external = robot.pose_external.model_copy(update={"x": 2.0, "y": 4.5})
    robot.pose_internal = robot.pose_external.model_copy()
    store.set_waypoints(rid, [(9.0, 4.5)], persist=False)
    robot.state = store.robots[rid].state
    for _ in range(600):
        asyncio.run(simulator._tick(0.2))
        assert not _in_any_rack(robot.pose_external.x, robot.pose_external.y)
        if not robot.nav_queue:
            break
    assert math.hypot(robot.pose_external.x - 9.0, robot.pose_external.y - 4.5) < 0.5


def test_route_goes_around_an_avoid_rectangle():
    blocker = (11.5, 14.0, 12.5, 15.4)        # a vehicle parked across the top aisle
    route = pathing.plan((8.0, 15.0), (16.0, 15.0), avoid=[blocker])
    pts = [(8.0, 15.0), *route]
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        for i in range(41):
            x, y = ax + (bx - ax) * i / 40, ay + (by - ay) * i / 40
            assert not (blocker[0] <= x <= blocker[2] and blocker[1] <= y <= blocker[3])
            assert not _in_any_rack(x, y)
    assert route[-1] == (16.0, 15.0)


def test_unreachable_goal_with_avoid_gives_no_route():
    # Fence the goal in completely: the caller keeps its current route instead of a straight
    # line through the racks.
    fence = [(14.0, 0.0, 24.0, 2.5), (14.0, 0.0, 15.0, 16.0), (14.0, 13.5, 24.0, 16.0)]
    assert pathing.plan((5.0, 15.0), (20.0, 5.0), avoid=fence) == []


def test_a_start_against_a_rack_corner_does_not_snap_across_it():
    route = pathing.plan((11.24, 13.44), (9.0, 15.0))
    pts = [(11.24, 13.44), *route]
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        for i in range(41):
            x, y = ax + (bx - ax) * i / 40, ay + (by - ay) * i / 40
            assert not (10.0 < x < 11.2 and 9.0 < y < 14.0)     # rack F


def test_robots_do_not_drive_through_each_other():
    """Robots take back a step that would close on another robot inside ROBOT_GAP_M, route
    around after a short wait, and the higher id backs off when two are face to face."""
    simulator.prime()
    bad = 0
    ticks = 600
    for _ in range(ticks):
        asyncio.run(simulator._tick(0.2))
        rs = list(store.robots.values())
        if any(math.hypot(a.pose_external.x - b.pose_external.x, a.pose_external.y - b.pose_external.y) < 0.35
               for i, a in enumerate(rs) for b in rs[i + 1:]):
            bad += 1
    assert bad / ticks < 0.03, f"robots overlapping in {bad} of {ticks} ticks"
