"""Simulated ARIA Edge Node.

Stands in for the hardware edge (cameras + CV pipeline + TF Hijack + safety halt) so
the cloud, dashboard, alerts, and Benchmark Library are fully exercised without a lab.

Per tick, for each robot it:
  1. advances the ground-truth (external) pose along a patrol loop,
  2. derives the robot's self-reported (internal) pose = external + odometric drift,
     where ARIA continuously decays the drift back toward zero (the correction loop),
  3. occasionally injects a degradation spike (SLAM drift),
  4. ingests the drift delta as telemetry (feeding MTBD/recovery/benchmark),
  5. runs the safety-halt rule: drift past the halt threshold -> E-Stop + alert.

Real edge nodes replace this by POSTing to /api/v1/telemetry and /api/v1/alerts —
the exact same store ingest path.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time

from . import pathing, persistence
from .config import LEAD_COUNT, SEQUENCE_PERIOD_S, SEQUENCE_THEMES, WAREHOUSE, settings
from .events import hub
from .kpis import kpis
from .objects import object_store, objects_message, sim_objects, vehicle_boxes, vehicle_speed_cap
from .models import (
    AlertIn,
    ObjectsIn,
    AlertSeverity,
    AlertType,
    BatteryTelemetry,
    ImuTelemetry,
    MotorTelemetry,
    RobotState,
    SpatialTelemetry,
    TelemetryIn,
)
from .runs import recorder, run_store, runs_message
from .store import RobotRuntime, store
from .workers import person_within_stop_radius, proximity_speed_cap, sim_crowd, worker_label, worker_store
from .zones import zone_store

logger = logging.getLogger("orbital.simulator")

_SPEED_MPS = 0.6
_DRIFT_DECAY = 0.90          # ARIA re-convergence per tick
_DRIFT_NOISE = 0.015         # baseline odometric noise (m)
_SPIKE_PROB = 0.004          # chance/tick a robot starts drifting badly (kept rare so the fleet stays live)
_DRIFT_HALT = "DRIFT_HALT"   # sim safety halt (auto-recovers immediately)
_AUTO_ESTOP = "AUTO_ESTOP"   # orchestrator auto-halt (auto-recovers after a cooldown)
HUMAN_STOP = "HUMAN_STOP"    # a person inside the stop radius (resumes once they step away)
# "E_STOP" (human/operator) is NOT in this set — it latches until an operator resumes.
DEMO_STOP = "DEMO_STOP"      # public-demo visitor stop on a simulated robot
DEMO_STOP_RELEASE_S = 120.0
_RECOVERABLE_HALTS = {_DRIFT_HALT, _AUTO_ESTOP, DEMO_STOP}
_HUMAN_ALERT_COOLDOWN_S = 60.0
_last_human_alert: dict[str, float] = {}
_JOINTS = ("hip_left", "hip_right", "knee_left", "knee_right")


def _sensors(robot: RobotRuntime) -> dict:
    """Synthesize a plausible multi-modal reading so the dashboard vitals panel is alive.

    Values track the robot's actual sim state: temps/currents climb with activity and
    drift, voltage tracks charge, and the spatial block mirrors the robot's *self-reported*
    (internal) pose — so it stays consistent with the drift shown elsewhere.
    """
    active = robot.state == RobotState.ACTIVE
    charging = robot.state == RobotState.CHARGING
    load = 1.0 if active else (0.3 if charging else 0.15)
    pct = robot.battery_pct

    battery = BatteryTelemetry(
        pct=round(pct, 1),
        temperature_c=round(30.0 + load * 8.0 + (100.0 - pct) * 0.03 + random.gauss(0, 0.4), 1),
        voltage_v=round(42.0 + (pct / 100.0) * 8.0, 1),                       # 42–50V pack
        current_a=round((-3.0 if charging else 6.5 if active else 0.8) + random.gauss(0, 0.3), 1),
        cycles=150 + (abs(hash(robot.id)) % 400),
    )

    motors = [
        MotorTelemetry(
            joint=joint,
            temperature_c=round(45.0 + j * 3.0 + load * 15.0 + robot.drift_delta_m * 12.0 + random.gauss(0, 0.6), 1),
            current_a=round((0.4 + load * 3.5) + random.gauss(0, 0.2), 2),
            torque_nm=round((0.4 + load * 3.5) * 3.2 + random.gauss(0, 0.4), 1),
            velocity_rad_s=round((_zone_speed(robot) * 2.0 if active else 0.0) + random.gauss(0, 0.05), 2),
        )
        for j, joint in enumerate(_JOINTS)
    ]

    imu = ImuTelemetry(
        accel=[round(random.gauss(0, 0.15), 3), round(random.gauss(0, 0.15), 3), round(9.81 + random.gauss(0, 0.05), 3)],
        gyro=[round(random.gauss(0, 0.02), 3) for _ in range(3)],
    )

    spatial = SpatialTelemetry(
        x=round(robot.pose_internal.x, 3), y=round(robot.pose_internal.y, 3), z=0.0,
        yaw=round(robot.pose_internal.theta, 3),
        linear_velocity_mps=round(_zone_speed(robot) if active else 0.0, 2),
        angular_velocity_rps=round(random.gauss(0, 0.05), 3),
    )

    temperatures_c = {
        "cpu": round(55.0 + load * 12.0 + random.gauss(0, 0.8), 1),
        "ambient": round(23.0 + random.gauss(0, 0.5), 1),
    }
    return dict(battery=battery, motors=motors, imu=imu, spatial=spatial, temperatures_c=temperatures_c)


def _patrol(i: int) -> list[tuple[float, float]]:
    """A rectangular patrol loop, offset per robot so the fleet spreads across the map."""
    cx = 6.0 * (i % 3)
    cy = 5.0 * (i // 3)
    w, h = 3.0, 2.0
    corners = [(cx, cy), (cx + w, cy), (cx + w, cy + h), (cx, cy + h)]
    # Densify each edge so motion is smooth at the patrol speed.
    path: list[tuple[float, float]] = []
    for a, b in zip(corners, corners[1:] + corners[:1]):
        for s in range(6):
            t = s / 6.0
            path.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return path


# Named work points (pickup/drop stations) sourced from the map config so the UI and the
# simulator agree on their coordinates. Missions shuttle payloads between these.
_STATIONS: list[tuple[str, float, float]] = [
    (s["id"], float(s["x"]), float(s["y"])) for s in WAREHOUSE.get("stations", [])
]
_STATION_XY: dict[str, tuple[float, float]] = {label: (x, y) for label, x, y in _STATIONS}

_WORK_DWELL_S = 3.0   # visible "performing task at the pickup" pause before carrying to drop


def _current_theme() -> dict:
    """The active fleet-sequence theme (defaults to the first if the store isn't primed)."""
    tid = store.sequence.get("theme")
    for theme in SEQUENCE_THEMES:
        if theme["id"] == tid:
            return theme
    return SEQUENCE_THEMES[0]


def _station_xy(label: str) -> tuple[float, float]:
    return _STATION_XY.get(label, (WAREHOUSE["width_m"] / 2, WAREHOUSE["height_m"] / 2))


def _theme_station_pool() -> list[tuple[str, float, float]]:
    """Stations available for lead waypoints under the current theme (pickup ∪ dropoff)."""
    theme = _current_theme()
    labels = list(dict.fromkeys([*theme.get("pickup", []), *theme.get("dropoff", [])]))
    pool = [(lab, *_station_xy(lab)) for lab in labels if lab in _STATION_XY]
    return pool or list(_STATIONS) or [("Center", WAREHOUSE["width_m"] / 2, WAREHOUSE["height_m"] / 2)]


def _ensure_fleet_roles() -> None:
    """Designate 2–3 lead robots; everyone else shuttles between lead waypoints."""
    robots = sorted(store.robots.values(), key=lambda r: r.id)
    n_lead = min(LEAD_COUNT, max(2, len(robots) - 1)) if len(robots) > 1 else len(robots)
    for i, robot in enumerate(robots):
        robot.fleet_role = "lead" if i < n_lead else "shuttle"


def _publish_relay_points() -> None:
    """Rebuild shared relay list from each lead's current published waypoint."""
    leads = [r for r in store.robots.values() if r.fleet_role == "lead"]
    points: list[tuple[str, float, float]] = []
    for lead in leads:
        if lead.lead_waypoint is not None:
            points.append(lead.lead_waypoint)
    store.relay_points = points


def _reroll_lead_waypoint(robot: RobotRuntime, *, avoid: str | None = None) -> None:
    """Lead picks a new random station waypoint (changes the shuttle network)."""
    pool = _theme_station_pool()
    choices = [p for p in pool if p[0] != avoid] or pool
    # Prefer a station not already claimed by another lead.
    claimed = {
        r.lead_waypoint[0]
        for r in store.robots.values()
        if r.fleet_role == "lead" and r.id != robot.id and r.lead_waypoint
    }
    free = [p for p in choices if p[0] not in claimed] or choices
    robot.lead_waypoint = random.choice(free)
    _publish_relay_points()


def _assign_lead_task(robot: RobotRuntime) -> None:
    """Lead travels to its published waypoint, then relocates to a new random one."""
    if robot.lead_waypoint is None:
        _reroll_lead_waypoint(robot)
    assert robot.lead_waypoint is not None
    pick_label, px, py = robot.lead_waypoint
    pool = [p for p in _theme_station_pool() if p[0] != pick_label] or _theme_station_pool()
    drop_label, dx, dy = random.choice(pool)
    robot.mission_pickup = (pick_label, px, py)
    robot.mission_dropoff = (drop_label, dx, dy)
    robot.mission_goal = f"Lead: hold {pick_label} → move relay to {drop_label}"
    robot.mission_phase = "en_route_pickup"
    robot.current_task = f"Lead en route to {pick_label}"
    robot.task_target = (px, py)
    robot.handoff_partner = None
    robot.pending_pickup = None
    robot.cooldown_until = None
    robot.work_until = None
    robot.route = []
    robot.route_goal = None
    robot.state = RobotState.ACTIVE


def _assign_shuttle_task(robot: RobotRuntime) -> None:
    """Shuttle oscillates between two lead-published relay waypoints."""
    if len(store.relay_points) < 2:
        for lead in store.robots.values():
            if lead.fleet_role == "lead" and lead.lead_waypoint is None:
                _reroll_lead_waypoint(lead)
        _publish_relay_points()
    pts = store.relay_points
    if not pts:
        # Degenerate: fall back to theme stations so the floor never stalls.
        pts = _theme_station_pool()[:2]
        store.relay_points = pts
    if len(pts) == 1:
        a = b = pts[0]
    else:
        idx = abs(hash(robot.id)) % len(pts)
        a, b = pts[idx], pts[(idx + 1) % len(pts)]
        if robot.shuttle_flip:
            a, b = b, a
    robot.mission_pickup = a
    robot.mission_dropoff = b
    robot.mission_goal = f"Shuttle: {a[0]} ↔ {b[0]}"
    robot.mission_phase = "en_route_pickup"
    robot.current_task = f"Shuttle → {a[0]}"
    robot.task_target = (a[1], a[2])
    robot.handoff_partner = None
    robot.pending_pickup = None
    robot.cooldown_until = None
    robot.work_until = None
    robot.route = []
    robot.route_goal = None
    robot.state = RobotState.ACTIVE


def _assign_task(robot: RobotRuntime) -> None:
    """Assign next mission: leads publish/move relay points; shuttles run between them."""
    recorder.abort(robot.id)
    if robot.fleet_role is None:
        _ensure_fleet_roles()
    if robot.fleet_role == "lead":
        _assign_lead_task(robot)
    else:
        robot.fleet_role = "shuttle"
        _assign_shuttle_task(robot)


def _begin_work(robot: RobotRuntime) -> None:
    """Arrived at the pickup — perform the task there for a visible dwell before carrying on."""
    label = robot.mission_pickup[0] if robot.mission_pickup else "station"
    robot.mission_phase = "working"
    if robot.fleet_role == "lead":
        robot.current_task = f"Lead holding waypoint {label}"
    else:
        robot.current_task = f"Working at {label}"
    robot.work_until = time.time() + _WORK_DWELL_S
    robot.task_target = None
    robot.route = []
    robot.route_goal = None


def _begin_carry(robot: RobotRuntime) -> None:
    """Task done at the pickup — carry the payload to the drop-off station."""
    if robot.mission_dropoff is None:
        _complete_task(robot)
        return
    label, dx, dy = robot.mission_dropoff
    robot.mission_phase = "carrying"
    if robot.fleet_role == "lead":
        # Lead publishes the *new* relay location as it relocates.
        robot.lead_waypoint = (label, dx, dy)
        _publish_relay_points()
        robot.current_task = f"Lead relocating relay → {label}"
    else:
        robot.current_task = f"Shuttle → {label}"
    robot.work_until = None
    robot.task_target = (dx, dy)
    robot.route = []
    robot.route_goal = None
    if robot.mission_pickup is not None and robot.mission_pickup[0] != label:
        recorder.start(robot, f"{robot.mission_pickup[0]} → {label}")


def _complete_task(robot: RobotRuntime) -> None:
    """Finish the current leg. Leads roll a new random waypoint; shuttles flip direction."""
    recorder.finish(robot)
    if robot.mission_phase == "carrying":
        kpis.deliveries += 1
    robot.handoff_partner = None
    robot.pending_pickup = None
    if robot.fleet_role == "lead":
        # Randomly change this lead's published waypoint for the next cycle.
        prev = robot.lead_waypoint[0] if robot.lead_waypoint else None
        _reroll_lead_waypoint(robot, avoid=prev)
        robot.current_task = (
            f"Lead set new relay {robot.lead_waypoint[0]}" if robot.lead_waypoint else "Lead idle"
        )
        pause = settings.task_pause_s * 0.6
    else:
        robot.shuttle_flip = not robot.shuttle_flip
        robot.current_task = "Shuttle turnaround"
        pause = settings.task_pause_s * 0.35
    robot.mission_phase = "idle"
    robot.task_target = None
    robot.work_until = None
    robot.route = []
    robot.route_goal = None
    robot.state = RobotState.COOLDOWN
    robot.cooldown_until = time.time() + pause


def _zone_speed(robot: RobotRuntime) -> float:
    """The robot's speed, capped by any slow zone it is inside and by people or forklifts nearby."""
    x, y = robot.pose_external.x, robot.pose_external.y
    caps = [c for c in (zone_store.speed_cap(x, y, robot.vendor), proximity_speed_cap(x, y),
                        vehicle_speed_cap(x, y)) if c is not None]
    return min([robot.speed_mps, *caps])


def _human_stop(robot: RobotRuntime) -> AlertIn | None:
    """Halt a robot that is about to move while a person is inside its stop radius. Returns
    an alert the first time in a while, so a busy aisle doesn't flood the alert feed."""
    hit = person_within_stop_radius(robot.pose_external.x, robot.pose_external.y)
    if hit is None:
        return None
    worker, dist = hit
    robot.state = RobotState.HALTED
    robot.error_code = HUMAN_STOP
    robot.halted_at = time.time()
    now = time.time()
    if now - _last_human_alert.get(robot.id, 0.0) < _HUMAN_ALERT_COOLDOWN_S:
        return None
    _last_human_alert[robot.id] = now
    kpis.safety_stops += 1
    return AlertIn(
        robot_id=robot.id, type=AlertType.HUMAN_PROXIMITY, severity=AlertSeverity.WARNING,
        message=(f"{robot.vendor} {robot.model} stopped: {worker_label(worker)} is {dist:.1f}m away, "
                 f"inside the {settings.human_stop_radius_m:.1f}m stop radius. Resumes when they step away."),
    )


def _advance_point(robot: RobotRuntime, dt: float, target: tuple[float, float]) -> bool:
    """Drive the camera-observed pose straight to a point; return True on arrival."""
    tx, ty = target
    x, y = robot.pose_external.x, robot.pose_external.y
    dx, dy = tx - x, ty - y
    dist = math.hypot(dx, dy)
    step = _zone_speed(robot) * dt
    if dist <= step or dist == 0.0:
        theta = math.atan2(dy, dx) if dist else robot.pose_external.theta
        robot.pose_external = robot.pose_external.model_copy(update={"x": tx, "y": ty, "theta": theta})
        return True
    nx, ny = x + dx / dist * step, y + dy / dist * step
    robot.pose_external = robot.pose_external.model_copy(update={"x": nx, "y": ny, "theta": math.atan2(dy, dx)})
    return False


def _drive_to_goal(robot: RobotRuntime, dt: float, goal: tuple[float, float]) -> bool:
    """Follow an obstacle-aware route to ``goal`` (routing around racks). Returns True on
    arrival at the final goal. Re-plans when the goal changes or the route is exhausted."""
    gx, gy = goal
    if (robot.route_goal is None
            or math.hypot(robot.route_goal[0] - gx, robot.route_goal[1] - gy) > 0.05
            or not robot.route):
        robot.route = pathing.plan((robot.pose_external.x, robot.pose_external.y), (gx, gy), robot.vendor)
        robot.route_goal = (gx, gy)
    if not robot.route:
        robot.route = [goal]
    if _advance_point(robot, dt, robot.route[0]):
        robot.route.pop(0)
        if not robot.route:
            robot.route_goal = None
            return True
    return False


VEHICLE_KEEP_M = 0.6   # a robot never closes to within this of a forklift's footprint (forks included)
VEHICLE_REROUTE_S = 2.0
_vehicle_wait: dict[str, float] = {}


def _vehicles_on() -> bool:
    """Forklifts, the truck, pallets and the cart: the warehouse has them, other venues don't."""
    return bool(settings.sim_objects and WAREHOUSE.get("vehicles", True))


def _yield_to_vehicles(robot: RobotRuntime, before) -> None:
    """Robots give way to forklifts: a step that would close on a forklift's footprint is
    taken back, so the robot waits until the forklift has passed. Moving away is always fine."""
    if not _vehicles_on():
        return
    x, y = robot.pose_external.x, robot.pose_external.y
    boxes = vehicle_boxes()
    for _, box in boxes:
        d = box.dist(x, y)
        if d < VEHICLE_KEEP_M and d < box.dist(before.x, before.y) - 1e-6:
            robot.pose_external = before
            waited = _vehicle_wait.get(robot.id, 0.0) + 1.0 / max(0.5, settings.sim_tick_hz)
            _vehicle_wait[robot.id] = waited
            # A forklift that isn't clearing the way (loading, parked, waiting itself): after a
            # short wait, route around it instead of waiting on it.
            if waited >= VEHICLE_REROUTE_S and robot.route_goal is not None:
                avoid = [b.bounds(VEHICLE_KEEP_M + 0.3) for _, b in boxes]
                route = pathing.plan((before.x, before.y), robot.route_goal, robot.vendor, avoid=avoid)
                if route:
                    robot.route = route
                _vehicle_wait[robot.id] = 0.0
            return
    _vehicle_wait.pop(robot.id, None)


ROBOT_GAP_M = 0.6          # robots keep their centres this far apart
ROBOT_REROUTE_S = 2.0
_robot_wait: dict[str, float] = {}


def _yield_to_robots(robot: RobotRuntime, before) -> None:
    """Robots don't drive through each other: a step that closes on another robot inside
    ROBOT_GAP_M is taken back. After a short wait the robot routes around; when two block each
    other, the higher id backs off a little so the other can pass."""
    x, y = robot.pose_external.x, robot.pose_external.y
    for other in store.robots.values():
        if other is robot:
            continue
        ox, oy = other.pose_external.x, other.pose_external.y
        d = math.hypot(x - ox, y - oy)
        if d < ROBOT_GAP_M and d < math.hypot(before.x - ox, before.y - oy) - 1e-6:
            robot.pose_external = before
            waited = _robot_wait.get(robot.id, 0.0) + 1.0 / max(0.5, settings.sim_tick_hz)
            _robot_wait[robot.id] = waited
            # Most meetings clear by waiting a moment; re-route only when they don't (a new
            # path makes the run deviate from its golden one).
            if waited >= ROBOT_REROUTE_S and robot.route_goal is not None and int(waited * 10) % 20 == 0:
                pad = ROBOT_GAP_M
                avoid = [(o.pose_external.x - pad, o.pose_external.y - pad, o.pose_external.x + pad, o.pose_external.y + pad)
                         for o in store.robots.values() if o is not robot
                         and math.hypot(o.pose_external.x - before.x, o.pose_external.y - before.y) < 3.0]
                route = pathing.plan((before.x, before.y), robot.route_goal, robot.vendor, avoid=avoid)
                if route:
                    robot.route = route
            if waited >= 4.0 and robot.id > other.id and _robot_wait.get(other.id, 0.0) > 0:
                # Face to face: the higher id steps straight back so the other can get by.
                bx, by = before.x - (ox - before.x) / max(d, 1e-6) * 0.25, before.y - (oy - before.y) / max(d, 1e-6) * 0.25
                if not pathing._point_blocked(bx, by) and not (
                        _vehicles_on() and any(b.dist(bx, by) < VEHICLE_KEEP_M for _, b in vehicle_boxes())):
                    robot.pose_external = before.model_copy(update={"x": bx, "y": by})
                    robot.route = []          # replan from the new spot
            return
    _robot_wait.pop(robot.id, None)


def _clear_route(robot: RobotRuntime) -> None:
    robot.route = []
    robot.route_goal = None


def _new_sequence() -> None:
    """Rotate theme, re-roll lead relay waypoints, and reassign the fleet."""
    cur = store.sequence.get("theme")
    choices = [t for t in SEQUENCE_THEMES if t["id"] != cur] or SEQUENCE_THEMES
    theme = random.choice(choices)
    store.set_sequence(
        id=int(store.sequence.get("id", 0)) + 1,
        theme=theme["id"], label=theme["label"], objective=theme["objective"],
        started_at=time.time(), period_s=SEQUENCE_PERIOD_S,
    )
    _ensure_fleet_roles()
    for lead in store.robots.values():
        if lead.fleet_role == "lead":
            _reroll_lead_waypoint(lead)
    _publish_relay_points()
    for robot in store.robots.values():
        # Never override a charging robot, an operator's waypoint/manual jog, or a human
        # E-Stop latch — but wake anything the sim itself parked (idle / cooldown / sim-halt).
        if robot.state == RobotState.CHARGING:
            continue
        if robot.nav_queue or robot.manual_heading is not None:
            continue
        if robot.error_code in ("E_STOP", DEMO_STOP):
            continue          # a commanded stop keeps its own clock; a new theme won't lift it
        if (robot.current_task or "").startswith("Pingcast:"):
            continue          # obeying a Pingcast call (waiting at the supervisor, docked)
        if robot.mission_phase == "carrying" and robot.state == RobotState.ACTIVE:
            continue          # finish the delivery; the new theme starts at its next assignment
        robot.error_code = None
        robot.halted_at = None
        robot.pending_pickup = None
        robot.shuttle_flip = False
        _assign_task(robot)   # → ACTIVE on the new theme's first leg


def prime() -> None:
    """Seed lead/shuttle roles and the first mission sequence."""
    _ensure_fleet_roles()
    _new_sequence()
    for idx, robot in enumerate(store.robots.values()):
        start = _STATIONS[idx % len(_STATIONS)] if _STATIONS else (robot.id, robot.pose_external.x, robot.pose_external.y)
        robot.pose_external = robot.pose_external.model_copy(update={"x": start[1], "y": start[2]})
        robot.pose_internal = robot.pose_external.model_copy()
        if robot.fleet_role == "shuttle" and idx % 5 == 4:
            # One shuttle starts idle so the IDLE state is represented on the floor.
            robot.state = RobotState.IDLE
            robot.mission_phase = "idle"
            robot.mission_goal = None
            robot.task_target = None
            robot.current_task = "Idle"
        elif robot.fleet_role == "shuttle" and idx % 3 == 0:
            # Stagger shuttle cooldowns so the floor rhythm is desynchronized.
            robot.state = RobotState.COOLDOWN
            robot.task_target = None
            robot.current_task = "Awaiting next shuttle"
            robot.cooldown_until = time.time() + (idx % 5) * 2.0
    # Re-apply any operator waypoints that were set before a restart.
    store.restore_waypoints()


def _advance_external(robot: RobotRuntime, dt: float) -> None:
    if not robot.trajectory:
        return
    tx, ty = robot.trajectory[robot.traj_index]
    x, y = robot.pose_external.x, robot.pose_external.y
    dx, dy = tx - x, ty - y
    dist = math.hypot(dx, dy)
    step = _zone_speed(robot) * dt
    if dist <= step or dist == 0.0:
        robot.traj_index = (robot.traj_index + 1) % len(robot.trajectory)
        nx, ny = tx, ty
        theta = math.atan2(dy, dx) if dist else robot.pose_external.theta
    else:
        nx, ny = x + dx / dist * step, y + dy / dist * step
        theta = math.atan2(dy, dx)
    robot.pose_external = robot.pose_external.model_copy(update={"x": nx, "y": ny, "theta": theta})


def _advance_nav(robot: RobotRuntime, dt: float) -> None:
    """Visual-control navigation: drive the camera-observed (external) pose to the operator's
    waypoint, routing AROUND the racks (Orbital's overhead cameras localize + steer, bending
    the path around obstacles). Deliberately ignores onboard SLAM, so odometric drift can't
    send it off course. Advances the queue on arrival; clears to patrol when it empties.
    """
    if _drive_to_goal(robot, dt, robot.nav_queue[0]):
        robot.nav_queue.pop(0)
        if not robot.nav_queue:
            robot.current_task = "Autonomous patrol"
            persistence.save_waypoints(robot.id, [])   # mission complete — drop persisted goal


def _advance_manual(robot: RobotRuntime, dt: float) -> None:
    """Operator jog: drive the external pose along the commanded heading at the set speed.
    Clamps to the warehouse bounds; if it reaches a wall it stops (drops back to idle)."""
    theta = robot.manual_heading or 0.0
    w = float(WAREHOUSE["width_m"]); h = float(WAREHOUSE["height_m"])
    step = _zone_speed(robot) * dt
    nx = robot.pose_external.x + math.cos(theta) * step
    ny = robot.pose_external.y + math.sin(theta) * step
    cx = min(max(nx, 0.0), w)
    cy = min(max(ny, 0.0), h)
    # Stop the jog at a wall, a rack face, or a keep-out edge so the robot never drives into
    # an obstacle. A robot already inside a keep-out may still jog out of it.
    entering_keepout = (zone_store.keepout_at(cx, cy, robot.vendor) is not None
                        and zone_store.keepout_at(robot.pose_external.x, robot.pose_external.y, robot.vendor) is None)
    if cx != nx or cy != ny or pathing._point_blocked(cx, cy) or entering_keepout:
        robot.manual_heading = None
        robot.current_task = "Idle"
        robot.state = RobotState.IDLE
        return
    robot.pose_external = robot.pose_external.model_copy(update={"x": cx, "y": cy, "theta": theta})


def _update_drift(robot: RobotRuntime) -> None:
    bx, by = robot.drift_bias
    # ARIA correction: decay drift toward zero, plus a little baseline noise.
    bx = bx * _DRIFT_DECAY + random.gauss(0, _DRIFT_NOISE)
    by = by * _DRIFT_DECAY + random.gauss(0, _DRIFT_NOISE)
    # Degradation spike: an impulse of SLAM drift the correction loop must recover from.
    if random.random() < _SPIKE_PROB:
        mag = random.uniform(0.25, 0.75)
        ang = random.uniform(0, 2 * math.pi)
        bx += mag * math.cos(ang)
        by += mag * math.sin(ang)
    robot.drift_bias = (bx, by)
    robot.pose_internal = robot.pose_external.model_copy(
        update={"x": robot.pose_external.x + bx, "y": robot.pose_external.y + by}
    )
    robot.drift_delta_m = math.hypot(bx, by)


async def _tick(dt: float) -> list[AlertIn]:
    alerts: list[AlertIn] = []
    for robot in store.robots.values():
        recorder.sample(robot)
        kpis.note_time(dt, robot.state == RobotState.ACTIVE)
        x, y = robot.pose_external.x, robot.pose_external.y
        kpis.note_slowed(robot.id, robot.state == RobotState.ACTIVE
                         and (proximity_speed_cap(x, y) is not None or vehicle_speed_cap(x, y) is not None))
        if robot.state == RobotState.CHARGING:
            robot.battery_pct = min(100.0, robot.battery_pct + 0.6)
            if robot.battery_pct >= 100.0:
                robot.state = RobotState.ACTIVE if robot.current_task else RobotState.IDLE
            continue

        if robot.state == RobotState.HALTED and robot.error_code == HUMAN_STOP:
            if person_within_stop_radius(robot.pose_external.x, robot.pose_external.y, release=True) is None:
                robot.error_code = None
                robot.halted_at = None
                robot.state = RobotState.ACTIVE if robot.current_task else RobotState.IDLE
            continue

        if robot.state == RobotState.HALTED:
            # Sim safety halts recover immediately; orchestrator auto-stops recover after a
            # cooldown (ARIA re-converges). A human E-Stop latches until an operator resumes.
            if robot.error_code in _RECOVERABLE_HALTS:
                hold_s = DEMO_STOP_RELEASE_S if robot.error_code == DEMO_STOP else settings.auto_recover_s
                cooled = (
                    robot.error_code == _DRIFT_HALT
                    or robot.halted_at is None
                    or (time.time() - robot.halted_at) >= hold_s
                )
                if cooled:
                    robot.drift_bias = (0.0, 0.0)
                    robot.drift_delta_m = 0.0
                    robot.error_code = None
                    robot.halted_at = None
                    robot.state = RobotState.ACTIVE if robot.current_task else RobotState.IDLE
            continue

        if robot.state == RobotState.COOLDOWN:
            # Task done — hold position (red) until the pause elapses, then take the next task.
            if robot.cooldown_until is None or time.time() >= robot.cooldown_until:
                _assign_task(robot)              # → ACTIVE (green); falls through to move below
            else:
                _update_drift(robot)
                store.ingest_telemetry(
                    TelemetryIn(
                        robot_id=robot.id, vendor=robot.vendor, model=robot.model,
                        facility_id=settings.facility_id, delta_meters=robot.drift_delta_m,
                        **_sensors(robot),
                    )
                )
                continue

        if robot.state == RobotState.ACTIVE and robot.mission_phase != "working":
            if robot.nav_queue or robot.manual_heading is not None or robot.task_target is not None:
                stopped = _human_stop(robot)
                if robot.state == RobotState.HALTED:
                    if stopped is not None:
                        alerts.append(stopped)
                    continue

        if robot.state == RobotState.ACTIVE:
            before = robot.pose_external
            if robot.nav_queue:
                _advance_nav(robot, dt)          # operator waypoint via visual control
            elif robot.manual_heading is not None:
                _advance_manual(robot, dt)       # operator manual jog (heading + speed)
            elif robot.mission_phase == "working":
                # Performing the task at the pickup — hold (green) until the dwell elapses,
                # then carry the payload on to the drop-off station.
                if robot.work_until is None or time.time() >= robot.work_until:
                    _begin_carry(robot)
            else:
                if robot.task_target is None:
                    _assign_task(robot)          # ensure an autonomous robot always has work
                if _drive_to_goal(robot, dt, robot.task_target):  # routed around racks to target
                    if robot.mission_phase == "en_route_pickup":
                        _begin_work(robot)       # arrived at pickup → perform the task here
                    else:
                        _complete_task(robot)    # dropped off → hand off + red cooldown pause
            _yield_to_vehicles(robot, before)
            _yield_to_robots(robot, before)
            robot.battery_pct = max(0.0, robot.battery_pct - 0.05)
            if robot.battery_pct < 15.0:
                robot.state = RobotState.CHARGING

        _update_drift(robot)
        store.ingest_telemetry(
            TelemetryIn(
                robot_id=robot.id, vendor=robot.vendor, model=robot.model,
                facility_id=settings.facility_id, delta_meters=robot.drift_delta_m,
                **_sensors(robot),
            )
        )

        # Safety-halt rule (mirrors the edge Safety Halt Controller).
        if robot.drift_delta_m > settings.halt_threshold_m and robot.state != RobotState.HALTED:
            robot.state = RobotState.HALTED
            robot.error_code = _DRIFT_HALT
            alerts.append(
                AlertIn(
                    robot_id=robot.id, type=AlertType.DRIFT_EXCEEDED, severity=AlertSeverity.CRITICAL,
                    delta_meters=round(robot.drift_delta_m, 3),
                    message=(f"{robot.vendor} {robot.model}: drift {robot.drift_delta_m:.2f}m exceeded "
                             f"halt threshold {settings.halt_threshold_m}m — E-Stop engaged."),
                )
            )
    return alerts


async def broadcast_resolved() -> None:
    """Close alerts whose cause has cleared and tell every dashboard how they were resolved."""
    closed = store.auto_resolve_alerts()
    if closed:
        await hub.broadcast({"type": "alerts_resolved", "alerts": [a.model_dump(mode="json") for a in closed]})


# Jam watchdog. Every robot, person and forklift keeps clear of the others on its own rules, and
# each rule is sound by itself, but together they can lock: a forklift waits for the people and
# robots around it, the robots wait for the people and the forklift, and the people shuffle
# back and forth on the forklift's horn. A floor lead would walk over and sort it out. A forklift
# that has been held up for JAM_STILL_S without getting JAM_MOVE_M anywhere is in such a jam:
# everyone within JAM_RADIUS_M drops what they were waiting for and starts afresh from where
# they stand (nobody is moved), people walk off to the station farthest from the forklift, and
# the forklift takes another job. The last few jams are kept for /health.
JAM_STILL_S = 45.0
JAM_MOVE_M = 0.5
JAM_RADIUS_M = 4.0
_jam_watch: dict[str, dict] = {}
jam_stats: dict = {"cleared": 0, "recent": []}


def _clear_jams(now: float) -> None:
    for f in sim_objects.forklifts:
        w = _jam_watch.get(f.id)
        moving = f.phase not in ("to_pick", "to_dock") or getattr(f, "dock_wait", False)
        if w is None or moving or math.hypot(f.x - w["x"], f.y - w["y"]) > JAM_MOVE_M:
            _jam_watch[f.id] = {"x": f.x, "y": f.y, "since": now, "held": False}
            continue
        w["held"] = w["held"] or bool(f.blocked_by) and f.blocked_by != "rack"
        if not w["held"] or now - w["since"] < JAM_STILL_S:
            continue
        _break_jam(f, now)
        _jam_watch[f.id] = {"x": f.x, "y": f.y, "since": now, "held": False}


def _break_jam(f, now: float) -> None:
    """Start everyone around a jammed forklift afresh from where they stand."""
    near = lambda x, y: math.hypot(x - f.x, y - f.y) <= JAM_RADIUS_M
    record = {"t": round(now), "forklift": f.id, "at": [round(f.x, 2), round(f.y, 2)],
              "activity": f.activity, "blocked_by": f.blocked_by, "people": [], "robots": []}
    stations = [(float(s["x"]), float(s["y"])) for s in WAREHOUSE.get("stations", [])]
    for walker in sim_crowd._walkers:            # noqa: SLF001 — the sim's own crowd
        cur = worker_store.get(walker.id, now)
        if cur is None or not near(cur.pose.x, cur.pose.y):
            continue
        x, y = cur.pose.x, cur.pose.y
        record["people"].append({"id": walker.id, "at": [round(x, 2), round(y, 2)],
                                 "escaping": walker.escaping, "held_s": round(max(0.0, walker.hold_until - now), 1),
                                 "route": [[round(a, 2), round(b, 2)] for a, b in walker.route[:3]],
                                 "goal": walker.goal and [round(walker.goal[0], 2), round(walker.goal[1], 2)]})
        goal = max(stations, key=lambda s: math.hypot(s[0] - f.x, s[1] - f.y)) if stations else None
        walker.escaping, walker.displaced = False, False
        walker.hold_until, walker.dwell_until, walker.blocked_s, walker.detour_at = 0.0, 0.0, 0.0, -1e9
        walker.goal = goal
        walker.route = (pathing.plan((x, y), goal) or [goal]) if goal else []
    for robot in store.robots.values():
        x, y = robot.pose_external.x, robot.pose_external.y
        if not near(x, y):
            continue
        record["robots"].append({"id": robot.id, "state": robot.state.value, "error": robot.error_code,
                                 "at": [round(x, 2), round(y, 2)]})
        robot.route = []                         # re-plan from here on the next step
        _vehicle_wait.pop(robot.id, None)
        _robot_wait.pop(robot.id, None)
    f.blocked_s = f.job_blocked_s = f.static_blocked_s = 0.0
    f.reverse_m, f.keep_route, f.hold_s, f.aside, f.blocked_by = 0.0, False, 0.0, False, None
    sim_objects._redispatch(f)                   # noqa: SLF001 — another job, as a dispatcher would
    jam_stats["cleared"] += 1
    jam_stats["recent"] = (jam_stats["recent"] + [record])[-5:]
    logger.warning("[simulator] cleared a jam around %s: %s", f.id, record)


def reset_floor() -> None:
    """The venue changed (``venues.apply``): re-read its work points, start the fleet and the
    crowd afresh at them, and drop what belonged to the old floor (zones, waypoints, routes,
    the vehicles, the jam watch and the running totals)."""
    _STATIONS[:] = [(s["id"], float(s["x"]), float(s["y"])) for s in WAREHOUSE.get("stations", [])]
    _STATION_XY.clear()
    _STATION_XY.update({label: (x, y) for label, x, y in _STATIONS})
    zone_store.clear()
    for robot in store.robots.values():
        store.clear_waypoints(robot.id)
        robot.route, robot.trajectory, robot.traj_index = [], [], 0
        robot.nav_queue, robot.manual_heading = [], None
        robot.task_target = robot.pending_pickup = robot.mission_goal = robot.route_goal = None
        robot.mission_pickup = robot.mission_dropoff = robot.work_until = robot.cooldown_until = None
        robot.mission_phase, robot.lead_waypoint = None, None
        robot.error_code, robot.halted_at = None, None
        robot.state = RobotState.ACTIVE
        robot.current_task = "Starting at the new venue"
        robot.fleet_role = None
        _vehicle_wait.pop(robot.id, None)
        _robot_wait.pop(robot.id, None)
    store.set_sequence(id=int(store.sequence.get("id", 0)), theme="", label="", objective="",
                       started_at=0.0, period_s=SEQUENCE_PERIOD_S)
    prime()
    if _vehicles_on():
        sim_objects.__init__()                   # fresh forklifts, truck and pallets (warehouse)
    loop_stats["vehicles_cleared"] = False
    worker_store.clear()
    sim_crowd.spawn(settings.sim_workers)
    _jam_watch.clear()
    kpis.reset()


# For /health: is the floor ticking, paused for want of viewers, or failing?
loop_stats: dict = {"ticks": 0, "errors": 0, "last_error": None, "last_tick": 0.0, "paused": False,
                    "runs_seen": None}


async def run() -> None:
    prime()
    sim_crowd.spawn(settings.sim_workers)
    hz = max(0.5, settings.sim_tick_hz)
    dt = 1.0 / hz
    loop_stats["runs_seen"] = run_store.version
    while True:
        # Nobody watching: hold the floor still (saves the CPU of a 24/7 machine) until someone
        # opens the page or calls the API; then carry on from where it stood.
        if not hub.watched:
            loop_stats["paused"] = True
            await asyncio.sleep(1.0)
            continue
        loop_stats["paused"] = False
        try:
            await _step(dt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad tick must not freeze the floor for everyone
            loop_stats["errors"] += 1
            loop_stats["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
            logger.exception("[simulator] tick failed")
        loop_stats["ticks"] += 1
        loop_stats["last_tick"] = time.time()
        await asyncio.sleep(dt)


async def _step(dt: float) -> None:
    """One tick of the simulated floor: people, the mission sequence, robots, alerts, the
    dashboard messages, and the forklifts / pallets / trucks."""
    sim_crowd.tick(dt, horns=sim_objects.horns() if _vehicles_on() else None)
    # Rotate the fleet mission sequence when its window elapses (keeps the floor alive).
    seq = store.sequence
    if time.time() - float(seq.get("started_at", 0)) >= float(seq.get("period_s", SEQUENCE_PERIOD_S)):
        _new_sequence()
    alerts = await _tick(dt)
    for a in alerts:
        saved = store.add_alert(a)
        await hub.broadcast({"type": "alert", "alert": saved.model_dump(mode="json")})
    await broadcast_resolved()
    # Building these messages costs real CPU on a shared-cpu machine; skip it while no
    # dashboard is connected (a runs update stays pending until one is).
    watching = hub.has_clients
    if watching:
        await hub.broadcast({
            "type": "fleet",
            "robots": [r.model_dump(mode="json") for r in store.fleet()],
            "workers": [w.model_dump(mode="json") for w in worker_store.list()],
            "sequence": store.sequence_public(),
            "kpis": kpis.snapshot(),
        })
    if watching and run_store.version != loop_stats["runs_seen"]:
        loop_stats["runs_seen"] = run_store.version
        await hub.broadcast(runs_message())
    if settings.sim_objects and not _vehicles_on():
        if not loop_stats.get("vehicles_cleared"):          # a venue without vehicles: none on the floor
            object_store.ingest(settings.facility_id, ObjectsIn(source="sim", replace=True, objects=[]))
            loop_stats["vehicles_cleared"] = True
            if watching:
                await hub.broadcast(objects_message())
    elif settings.sim_objects:
        loop_stats["vehicles_cleared"] = False
        people = [(w.id, w.pose.x, w.pose.y) for w in worker_store.list()]
        robots = [(r.id, r.pose_external.x, r.pose_external.y) for r in store.robots.values()]
        object_store.ingest(settings.facility_id, sim_objects.batch(dt, people=people, robots=robots))
        _clear_jams(time.time())
        kpis.pallets_shipped, kpis.trucks_loaded = sim_objects.shipped, sim_objects.trucks_loaded
        if watching:
            await hub.broadcast(objects_message())
