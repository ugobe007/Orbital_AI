"""In-memory state for the Orbital AI Cloud.

For v0 this is a process-local store (no external DB) so the whole stack runs with
one command. It is the single source of truth for fleet state, drift telemetry,
alerts, and tasks, and it encapsulates the Benchmark Library math (MTBD, recovery
latency, environmental degradation) so the API and simulator share one code path.

A real deployment swaps this for Postgres + InfluxDB behind the same methods.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from collections import deque
from typing import Optional

from .config import SEED_FLEET, VENDOR_BRIEFS, WAREHOUSE, settings
from . import persistence
from .recommendations import RecommendationQueue
from .telemetry_store import TelemetryStore, build_telemetry_store
from fleet_adapters.oem_apis.audit import (
    OemCallAuditSink,
    build_oem_call_audit,
    register_sink,
)
from .models import (
    Alert,
    AlertIn,
    Point,
    Pose,
    RobotDetail,
    RobotState,
    RobotSummary,
    SensorSnapshot,
    Task,
    TaskIn,
    TaskStatus,
    TelemetryIn,
    VendorBenchmark,
)


class RobotRuntime:
    """Mutable per-robot state — superset of the API RobotSummary."""

    def __init__(self, seed: dict):
        self.id: str = seed["id"]
        self.vendor: str = seed["vendor"]
        self.model: str = seed["model"]
        self.industry: str = seed["industry"]
        self.state: RobotState = RobotState.IDLE
        self.battery_pct: float = 100.0
        self.pose_external = Pose(x=0.0, y=0.0, theta=0.0)
        self.pose_internal = Pose(x=0.0, y=0.0, theta=0.0)
        self.drift_delta_m: float = 0.0
        self.current_task: Optional[str] = None
        self.error_code: Optional[str] = None
        self.halted_at: Optional[float] = None
        self.created_at: float = time.time()
        # Cleared the moment a real edge posts telemetry for this robot.
        self.simulated: bool = False

        # Simulator internals (ignored when driven by real edge telemetry).
        self.trajectory: list[tuple[float, float]] = []
        self.traj_index: int = 0
        self.drift_bias: tuple[float, float] = (0.0, 0.0)
        self.spike_ticks: int = 0

        # Autonomous task cycle: a discrete delivery target, the peer a finished payload was
        # handed to, an inbound pickup handed from a peer, and the timestamp the between-task
        # cooldown (state=COOLDOWN, shown red) ends.
        self.task_target: Optional[tuple[float, float]] = None
        self.handoff_partner: Optional[str] = None
        self.pending_pickup: Optional[tuple[float, float]] = None
        self.cooldown_until: Optional[float] = None

        # Mission: the current fleet-sequence assignment. A mission is pick-up → work →
        # drop-off between two named stations; mission_goal is the human sentence shown in
        # the UI, mission_phase tracks the leg, and work_until times the dwell at the pickup.
        self.mission_goal: Optional[str] = None
        self.mission_phase: Optional[str] = None   # en_route_pickup | working | carrying | idle
        self.mission_pickup: Optional[tuple[str, float, float]] = None
        self.mission_dropoff: Optional[tuple[str, float, float]] = None
        self.work_until: Optional[float] = None

        # Fleet choreography: leads publish relay waypoints; shuttles oscillate between them.
        self.fleet_role: Optional[str] = None  # "lead" | "shuttle"
        self.lead_waypoint: Optional[tuple[str, float, float]] = None
        self.shuttle_flip: bool = False

        # Visual-nav: operator waypoints (map coords). When non-empty, the robot is driven
        # to them via Orbital's camera-based control, overriding the patrol/SLAM path.
        self.nav_queue: list[tuple[float, float]] = []

        # Obstacle-aware route the robot is currently following to its immediate goal
        # (task target or the next operator waypoint), planned around the racks. Transient.
        self.route: list[tuple[float, float]] = []
        self.route_goal: Optional[tuple[float, float]] = None

        # Operator drive controls: commanded speed and (optional) manual jog heading (rad).
        self.speed_mps: float = settings.base_speed_mps
        self.manual_heading: Optional[float] = None

        # Benchmark tracking.
        self.degradation_events: int = 0
        self._degraded_since: Optional[float] = None
        self.recovery_latencies: deque[float] = deque(maxlen=100)

    @property
    def uptime_seconds(self) -> float:
        return max(0.0, time.time() - self.created_at)

    @property
    def control_mode(self) -> str:
        if self.state == RobotState.HALTED:
            return "halted"
        if self.state == RobotState.COOLDOWN:
            return "cooldown"
        if self.state == RobotState.CHARGING:
            return "charging"
        if self.nav_queue:
            return "visual_nav"
        if self.manual_heading is not None:
            return "manual"
        if self.state == RobotState.IDLE:
            return "idle"
        return "patrol"

    def summary(self) -> RobotSummary:
        return RobotSummary(
            id=self.id,
            vendor=self.vendor,
            model=self.model,
            industry=self.industry,
            state=self.state,
            battery_pct=round(self.battery_pct, 1),
            pose_external=self.pose_external,
            pose_internal=self.pose_internal,
            drift_delta_m=round(self.drift_delta_m, 4),
            current_task=self.current_task,
            mission=self.mission_goal,
            mission_phase=self.mission_phase,
            fleet_role=self.fleet_role,
            error_code=self.error_code,
            handoff_partner=self.handoff_partner,
            visual_nav=bool(self.nav_queue),
            nav_goal=Point(x=self.nav_queue[0][0], y=self.nav_queue[0][1]) if self.nav_queue else None,
            waypoints=[Point(x=x, y=y) for x, y in self.nav_queue],
            path=[Point(x=x, y=y) for x, y in self.route],
            speed_mps=round(self.speed_mps, 2),
            manual_drive=self.manual_heading is not None,
            control_mode=self.control_mode,
            simulated=self.simulated,
        )



def _took(seconds: float) -> str:
    s = max(0, round(seconds))
    return f"{s} s" if s < 90 else f"{round(s / 60)} min"


def _cleared(alert, robot, settings, now: float) -> Optional[str]:
    """Why an open alert no longer applies, or None while it still does."""
    from .models import AlertType, RobotState
    secs = now - (alert.ts or now)
    after = _took(secs)
    went_on = "it went on at once" if secs < 1 else f"it went on after {after}"
    if robot is None:
        return "The robot has left the fleet."
    halted = robot.state == RobotState.HALTED
    if alert.type == AlertType.HUMAN_PROXIMITY:
        if not (halted and robot.error_code == "HUMAN_STOP"):
            return f"The person stepped away; {went_on}."
    elif alert.type == AlertType.DRIFT_EXCEEDED:
        if robot.drift_delta_m < settings.halt_threshold_m and not (halted and robot.error_code in ("DRIFT_HALT", "AUTO_ESTOP")):
            return f"Its position re-converged with the cameras; {went_on}."
    elif alert.type == AlertType.LOW_BATTERY:
        if robot.state == RobotState.CHARGING:
            return f"It went to charge ({after} later)."
        if robot.battery_pct >= settings.low_battery_pct:
            return f"Battery back to {robot.battery_pct:.0f}%."
    return None

class Store:
    def __init__(
        self,
        telemetry_backend: TelemetryStore | None = None,
        oem_audit: OemCallAuditSink | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.robots: dict[str, RobotRuntime] = {}
        self._telemetry: TelemetryStore = telemetry_backend or build_telemetry_store()
        # Back-compat: tests/code may still read ``store.telemetry`` as a dict of deques.
        self.telemetry = self._telemetry.as_dict()
        self.oem_audit: OemCallAuditSink = oem_audit or build_oem_call_audit()
        register_sink(self.oem_audit)
        self.sensors: dict[str, SensorSnapshot] = {}
        self.alerts: list[Alert] = []
        self.tasks: dict[str, Task] = {}
        self.actions = RecommendationQueue()
        self.control_audit: deque[dict] = deque(maxlen=500)
        # Current fleet mission sequence (the simulator rotates this every ~30s).
        self.sequence: dict = {"id": 0, "theme": "boot", "label": "Warming up",
                               "objective": "Bringing the fleet online…", "started_at": time.time(),
                               "period_s": 30.0}
        # Shared relay waypoints published by lead robots (label, x, y).
        self.relay_points: list[tuple[str, float, float]] = []
        self._seed()

    def oem_audit_recent(self, *, limit: int = 100, robot_id: str | None = None) -> list[dict]:
        """Security Phase 5 — recent OEM API call audit trail."""
        return [e.as_dict() for e in self.oem_audit.recent(limit=limit, robot_id=robot_id)]

    def record_control(self, *, actor: str, role: str, action: str, robot_id: Optional[str],
                       ok: bool, detail: str = "", dry_run: bool = False) -> None:
        """Who issued which control/proposal call, and what happened (Sprint F attribution)."""
        with self._lock:
            self.control_audit.appendleft({
                "ts": time.time(), "actor": actor, "role": role, "action": action,
                "robot_id": robot_id, "ok": ok, "detail": detail, "dry_run": dry_run,
            })

    def control_audit_recent(self, *, limit: int = 100, actor: Optional[str] = None) -> list[dict]:
        with self._lock:
            rows = [r for r in self.control_audit if actor is None or r["actor"] == actor]
            return [dict(r) for r in rows[:limit]]

    def set_sequence(self, *, id: int, theme: str, label: str, objective: str,
                     started_at: float, period_s: float) -> None:
        with self._lock:
            self.sequence = {"id": id, "theme": theme, "label": label, "objective": objective,
                             "started_at": started_at, "period_s": period_s}

    def sequence_public(self) -> dict:
        """The current sequence + a live per-robot assignment list for the UI narration."""
        with self._lock:
            seq = dict(self.sequence)
            now = time.time()
            seq["ends_in_s"] = max(0.0, round(seq["started_at"] + seq["period_s"] - now, 1))
            seq["relay_points"] = [
                {"id": label, "x": x, "y": y} for label, x, y in self.relay_points
            ]
            seq["assignments"] = [
                {
                    "robot_id": r.id,
                    "goal": r.mission_goal,
                    "phase": r.mission_phase,
                    "role": r.fleet_role,
                }
                for r in self.robots.values() if r.mission_goal
            ]
            return seq

    def _seed(self) -> None:
        for seed in SEED_FLEET:
            self.robots[seed["id"]] = RobotRuntime(seed)
            self.robots[seed["id"]].simulated = settings.simulator_enabled
            self._telemetry.ensure_robot(seed["id"])
        self.telemetry = self._telemetry.as_dict()

    # ── Telemetry ingest (shared by simulator + POST /api/v1/telemetry) ──────────
    def ingest_telemetry(self, t: TelemetryIn) -> None:
        with self._lock:
            robot = self.robots.get(t.robot_id)
            ts = t.ts or time.time()
            self._telemetry.append(t.robot_id, ts, t.delta_meters)
            self.telemetry = self._telemetry.as_dict()

            # Capture the multi-modal snapshot (battery/motors/imu/spatial/temps) if present.
            if any([t.battery, t.motors, t.imu, t.spatial, t.temperatures_c, t.extra]):
                self.sensors[t.robot_id] = SensorSnapshot(
                    ts=ts,
                    battery=t.battery,
                    motors=list(t.motors),
                    imu=t.imu,
                    spatial=t.spatial,
                    temperatures_c=dict(t.temperatures_c),
                    extra=dict(t.extra),
                )

            if robot is None:
                return
            robot.drift_delta_m = t.delta_meters
            # A real edge can drive battery + floor pose straight from its sensor stream.
            if t.battery and t.battery.pct is not None:
                robot.battery_pct = t.battery.pct
            if t.spatial is not None:
                robot.pose_internal = Pose(x=t.spatial.x, y=t.spatial.y, theta=t.spatial.yaw)
            self._track_degradation(robot, t.delta_meters, ts)

    def latest_sensors(self, robot_id: str) -> Optional[SensorSnapshot]:
        with self._lock:
            return self.sensors.get(robot_id)

    def _track_degradation(self, robot: RobotRuntime, delta: float, ts: float) -> None:
        """MTBD/recovery bookkeeping: a degradation event starts when drift crosses
        the degraded threshold and ends (recording recovery latency) when it clears."""
        degraded = delta > settings.drift_degraded_m
        if degraded and robot._degraded_since is None:
            robot._degraded_since = ts
            robot.degradation_events += 1
        elif not degraded and robot._degraded_since is not None:
            robot.recovery_latencies.append(max(0.0, ts - robot._degraded_since))
            robot._degraded_since = None

    # ── Alerts ───────────────────────────────────────────────────────────────────
    def add_alert(self, a: AlertIn) -> Alert:
        with self._lock:
            alert = Alert(id=f"alr-{uuid.uuid4().hex[:10]}", ts=a.ts or time.time(), **a.model_dump(exclude={"ts"}))
            self.alerts.insert(0, alert)
            del self.alerts[200:]  # keep the last 200
            return alert

    def acknowledge_alert(self, alert_id: str, actor: Optional[str] = None) -> bool:
        """An operator marks an alert handled. One the floor already resolved keeps its reason."""
        with self._lock:
            for alert in self.alerts:
                if alert.id == alert_id:
                    alert.acknowledged = True
                    if alert.resolved_at is None:
                        alert.resolved_at = time.time()
                        alert.resolution = f"Marked handled by {actor or 'an operator'}."
                        alert.resolved_by = actor or "operator"
                    return True
            return False

    def auto_resolve_alerts(self, now: Optional[float] = None) -> list[Alert]:
        """Close the alerts whose cause has cleared, saying how: the person stepped away, the
        position re-converged with the cameras, the robot went to charge. Hijack and ghost
        alerts stay open for a person to look at. Returns the alerts closed this time."""
        from .config import settings
        now = time.time() if now is None else now
        closed: list[Alert] = []
        with self._lock:
            for alert in self.alerts:
                if alert.resolved_at is not None or alert.acknowledged:
                    continue
                robot = self.robots.get(alert.robot_id)
                why = _cleared(alert, robot, settings, now)
                if why:
                    alert.resolved_at, alert.resolution, alert.resolved_by = now, why, "floor"
                    closed.append(alert)
        return closed

    def recent_alerts(self, limit: int = 50) -> list[Alert]:
        with self._lock:
            return list(self.alerts[:limit])

    def unacknowledged_alerts(self) -> list[Alert]:
        with self._lock:
            return [a for a in self.alerts if not a.acknowledged and a.resolved_at is None]

    # ── Tasks ──────────────────────────────────────────────────────────────────
    def create_task(self, t: TaskIn, actor: Optional[str] = None) -> Task:
        with self._lock:
            task = Task(id=f"tsk-{uuid.uuid4().hex[:10]}", created_at=time.time(), actor=actor, **t.model_dump())
            self.tasks[task.id] = task
            robot = self.robots.get(t.robot_id)
            if robot is not None:
                task.status = TaskStatus.ACTIVE
                robot.current_task = t.description
                robot.state = RobotState.ACTIVE
                if t.waypoints:
                    robot.trajectory = [(w.x, w.y) for w in t.waypoints]
                    robot.traj_index = 0
            return task

    def active_tasks(self) -> list[Task]:
        with self._lock:
            return [t for t in self.tasks.values() if t.status in (TaskStatus.QUEUED, TaskStatus.ACTIVE)]

    # ── Control (monitor+control) ────────────────────────────────────────────────
    def estop(self, robot_id: str, *, auto: bool = False, demo: bool = False) -> bool:
        """Halt a robot. Operator E-Stops latch until a human resumes; orchestrator/auto stops
        use a distinct code the simulator re-converges from after a cooldown. Demo-visitor
        stops (simulated robots only) also self-release so a shared demo never stays frozen."""
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return False
            robot.state = RobotState.HALTED
            robot.error_code = "AUTO_ESTOP" if auto else ("DEMO_STOP" if demo else "E_STOP")
            robot.halted_at = time.time()
            return True

    def resume(self, robot_id: str) -> bool:
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return False
            robot.state = RobotState.ACTIVE if robot.current_task else RobotState.IDLE
            robot.error_code = None
            robot.halted_at = None
            robot.drift_bias = (0.0, 0.0)  # ARIA re-converges on resume
            return True

    # ── Visual-nav waypoints ─────────────────────────────────────────────────────
    def set_speed(self, robot_id: str, speed_mps: float) -> Optional[float]:
        """Set a robot's commanded speed (m/s), clamped to [0.05, max]. Returns the applied
        value, or None for unknown robots."""
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return None
            robot.speed_mps = min(max(float(speed_mps), 0.05), settings.max_speed_mps)
            return round(robot.speed_mps, 2)

    def set_manual_drive(self, robot_id: str, heading_rad: float, speed_mps: Optional[float] = None) -> bool:
        """Jog a robot along a fixed heading via visual control. Clears any waypoint queue,
        wakes it to ACTIVE, and (optionally) updates speed. Refuses halted robots."""
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None or robot.state == RobotState.HALTED:
                return False
            robot.nav_queue = []
            persistence.save_waypoints(robot_id, [])
            robot.manual_heading = float(heading_rad)
            if speed_mps is not None:
                robot.speed_mps = min(max(float(speed_mps), 0.05), settings.max_speed_mps)
            robot.state = RobotState.ACTIVE
            robot.current_task = "Manual drive (operator)"
            return True

    def stop_manual_drive(self, robot_id: str) -> bool:
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return False
            robot.manual_heading = None
            if robot.current_task == "Manual drive (operator)":
                robot.current_task = "Autonomous patrol"
            return True

    def set_waypoints(self, robot_id: str, points: list[tuple[float, float]], persist: bool = True) -> bool:
        """Queue operator waypoints and put the robot into visual-nav (active) state.
        Coordinates are clamped to the warehouse bounds. Returns False for unknown robots."""
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return False
            w = float(WAREHOUSE["width_m"]); h = float(WAREHOUSE["height_m"])
            clamped = [(min(max(x, 0.0), w), min(max(y, 0.0), h)) for x, y in points]
            robot.nav_queue = clamped
            robot.manual_heading = None  # waypoints take over from a manual jog
            if clamped and robot.state in (RobotState.IDLE, RobotState.ACTIVE):
                robot.state = RobotState.ACTIVE
                robot.current_task = "Visual waypoint nav (SLAM bypass)"
            if persist:
                persistence.save_waypoints(robot_id, [[x, y] for x, y in clamped])
            return True

    def clear_waypoints(self, robot_id: str, persist: bool = True) -> bool:
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return False
            robot.nav_queue = []
            if robot.current_task and "Visual waypoint nav" in robot.current_task:
                robot.current_task = "Autonomous patrol"
            if persist:
                persistence.save_waypoints(robot_id, [])
            return True

    def restore_waypoints(self) -> None:
        """Re-apply operator waypoints saved before a restart (no re-persist)."""
        for robot_id, pts in persistence.load_waypoints().items():
            self.set_waypoints(robot_id, [(float(x), float(y)) for x, y in pts], persist=False)

    def dispatch_charge(self, robot_id: str) -> bool:
        """Send a robot to charge. Idempotent; refuses halted robots (operator owns those)."""
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None or robot.state == RobotState.HALTED:
                return False
            robot.state = RobotState.CHARGING
            return True

    # ── Reads ────────────────────────────────────────────────────────────────────
    def fleet(self) -> list[RobotSummary]:
        with self._lock:
            return [r.summary() for r in self.robots.values()]

    def robot_detail(self, robot_id: str) -> Optional[RobotDetail]:
        with self._lock:
            robot = self.robots.get(robot_id)
            if robot is None:
                return None
            deltas = [d for _, d in self._telemetry.series(robot_id)]
            return RobotDetail(
                **robot.summary().model_dump(),
                facility_id=settings.facility_id,
                mtbd_seconds=self._mtbd(robot),
                recovery_latency_seconds=_mean(list(robot.recovery_latencies)),
                env_degradation_score=self._env_score(deltas),
                oem_brief=VENDOR_BRIEFS.get(robot.vendor, ""),
                uptime_seconds=round(robot.uptime_seconds, 1),
                sensors=self.sensors.get(robot_id),
                control=self._control_grants(robot.vendor),
            )

    @staticmethod
    def _control_grants(vendor: str) -> "ControlGrants":
        # Lazy import avoids a circular import (scope_guard imports store).
        from . import scope_guard
        from .models import APIScope, ControlGrants
        return ControlGrants(
            managed=scope_guard.check_vendor(vendor, APIScope.ESTOP).managed,
            estop=scope_guard.check_vendor(vendor, APIScope.ESTOP).allowed,
            velocity=scope_guard.check_vendor(vendor, APIScope.VELOCITY).allowed,
            mission=scope_guard.check_vendor(vendor, APIScope.MISSION).allowed,
        )

    def benchmark(self, vendor: str) -> VendorBenchmark:
        with self._lock:
            robots = [r for r in self.robots.values() if r.vendor.lower() == vendor.lower()]
            deltas: list[float] = []
            for r in robots:
                deltas.extend(d for _, d in self._telemetry.series(r.id))
            total_uptime = sum(r.uptime_seconds for r in robots)
            total_events = sum(r.degradation_events for r in robots)
            recoveries: list[float] = []
            for r in robots:
                recoveries.extend(r.recovery_latencies)
            return VendorBenchmark(
                vendor=vendor,
                samples=len(deltas),
                mean_drift_m=round(_mean(deltas) or 0.0, 4),
                p95_drift_m=round(_p95(deltas), 4),
                mtbd_seconds=round(total_uptime / total_events, 1) if total_events else None,
                mean_recovery_latency_seconds=round(_mean(recoveries), 2) if recoveries else None,
                env_degradation_score=self._env_score(deltas),
                robots=len(robots),
            )

    def vendors(self) -> list[str]:
        with self._lock:
            seen: list[str] = []
            for r in self.robots.values():
                if r.vendor not in seen:
                    seen.append(r.vendor)
            return seen

    def _mtbd(self, robot: RobotRuntime) -> Optional[float]:
        return round(robot.uptime_seconds / robot.degradation_events, 1) if robot.degradation_events else None

    def _env_score(self, deltas: list[float]) -> Optional[float]:
        m = _mean(deltas)
        if m is None:
            return None
        baseline = settings.drift_degraded_m or 0.1
        return round(m / baseline, 3)


def _mean(values: list[float]) -> Optional[float]:
    return (sum(values) / len(values)) if values else None


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


# Process-wide singleton.
store = Store()
