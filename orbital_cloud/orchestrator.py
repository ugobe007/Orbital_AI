"""Orbital AI Orchestrator — the autonomous supervisory brain of the Cloud
Orchestration Layer (Module 6).

It runs on a fixed cadence and, from the fleet snapshot + open alerts, decides and
executes *safety-first* supervisory actions:

  1. Auto E-Stop on a critical, unhandled anomaly (drift/hijack/ghost-command).
  2. Proactive charge dispatch for a low-battery robot before it strands mid-task.
  3. Advisory "operator review" recommendations for degraded-but-safe drift.
  4. Ranked next-best-action proposals (resume, handover, pre-charge, reliability review)
     into the store's action queue. These never execute until an operator accepts them.

The decision policy is deterministic and testable — it is the source of truth and
the *only* thing that ever takes an action. An optional LLM produces a human-readable
narrative on top (env-gated, fail-open); it is advisory and never gates a safety action.

Real deployments swap the in-memory store for Postgres/InfluxDB behind the same reads;
the policy code is unchanged.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from typing import Optional

from .config import settings
from .events import hub
from .models import (
    AlertSeverity,
    AlertType,
    APIScope,
    AssigneeType,
    FleetSummary,
    OrchestratorAction,
    OrchestratorDecision,
    OrchestratorStatus,
    Recommendation,
    RecommendationKind,
    RobotState,
)
from .store import RobotRuntime, Store, store
from .workers import worker_label, worker_store

logger = logging.getLogger(__name__)

# Critical alert types the orchestrator will auto-halt on if the robot is still moving.
_AUTO_HALT_TYPES = {AlertType.DRIFT_EXCEEDED, AlertType.HIJACK_SUSPECTED, AlertType.GHOST_COMMAND}

# Don't re-recommend review for the same robot more often than this.
_REVIEW_COOLDOWN_S = 30.0

# Policy 4 thresholds.
_RESUME_AFTER_S = 60.0           # give the operator a minute before suggesting they undo their E-Stop
_HANDOVER_AFTER_S = 30.0         # floor; also at least 2× auto-recover so self-healing halts don't trigger it
_ASSIST_MAX_DISTANCE_M = 25.0    # don't send someone across the whole site
_PRECHARGE_BAND_PCT = 15.0       # band above low_battery_pct where charging early is worth suggesting
_RELIABILITY_MIN_EVENTS = 3
_RELIABILITY_OUTLIER_RATIO = 2.0  # flag robots degrading this many times more often than the fleet median
# Simulator placeholder tasks that aren't real work to hand over.
_NON_TRANSFERABLE_TASKS = {"Idle", "Autonomous patrol", "Awaiting next shuttle", "Shuttle turnaround"}


class Orchestrator:
    def __init__(self, st: Store) -> None:
        self._store = st
        self._decisions: list[OrchestratorDecision] = []
        self._processed_alert_ids: set[str] = set()
        self._last_review_ts: dict[str, float] = {}
        self._last_run_ts: Optional[float] = None
        self._last_summary: Optional[FleetSummary] = None
        self._last_narrative: str = ""

    # ── Public API ────────────────────────────────────────────────────────────
    def evaluate(self) -> OrchestratorStatus:
        """Run one supervisory pass. Executes safety actions and records decisions."""
        now = time.time()
        new_decisions: list[OrchestratorDecision] = []

        fleet = {r.id: r for r in self._store.fleet()}
        summary = self._summarize(list(fleet.values()))

        # Policy 1 — auto E-Stop on a critical, not-yet-handled anomaly.
        for alert in self._store.unacknowledged_alerts():
            if alert.id in self._processed_alert_ids:
                continue
            if alert.severity != AlertSeverity.CRITICAL or alert.type not in _AUTO_HALT_TYPES:
                continue
            self._processed_alert_ids.add(alert.id)
            robot = fleet.get(alert.robot_id or "")
            if robot is None:
                continue
            if robot.state == RobotState.HALTED:
                # Edge safety controller already halted it; log that we concur.
                new_decisions.append(self._decision(
                    now, alert.robot_id, OrchestratorAction.MONITOR, AlertSeverity.WARNING,
                    f"Confirmed edge halt on {robot.vendor} {robot.model}: {alert.type.value}.",
                    auto_executed=False,
                ))
                continue
            executed = self._store.estop(alert.robot_id or "", auto=True)
            new_decisions.append(self._decision(
                now, alert.robot_id, OrchestratorAction.AUTO_ESTOP, AlertSeverity.CRITICAL,
                f"Auto E-Stop {robot.vendor} {robot.model}: critical {alert.type.value}"
                + (f" (Δ {alert.delta_meters:.2f}m)" if alert.delta_meters is not None else "")
                + " — auto-clears once ARIA re-converges.",
                auto_executed=executed,
            ))

        # Policy 2 — proactive charge dispatch before a low battery strands the robot.
        for robot in fleet.values():
            if robot.state in (RobotState.CHARGING, RobotState.HALTED, RobotState.OFFLINE):
                continue
            if robot.battery_pct < settings.low_battery_pct:
                executed = self._store.dispatch_charge(robot.id)
                if executed:
                    new_decisions.append(self._decision(
                        now, robot.id, OrchestratorAction.DISPATCH_CHARGE, AlertSeverity.WARNING,
                        f"Battery {robot.battery_pct:.0f}% < {settings.low_battery_pct:.0f}% — "
                        f"dispatched {robot.vendor} {robot.model} to charge.",
                        auto_executed=True,
                    ))

        # Policy 3 — advisory review for degraded-but-safe drift (no action taken).
        for robot in fleet.values():
            if robot.state == RobotState.HALTED:
                continue
            if settings.drift_degraded_m < robot.drift_delta_m <= settings.halt_threshold_m:
                last = self._last_review_ts.get(robot.id, 0.0)
                if now - last >= _REVIEW_COOLDOWN_S:
                    self._last_review_ts[robot.id] = now
                    new_decisions.append(self._decision(
                        now, robot.id, OrchestratorAction.RECOMMEND_REVIEW, AlertSeverity.INFO,
                        f"{robot.vendor} {robot.model} drift {robot.drift_delta_m:.2f}m is degraded "
                        f"but under the halt threshold — operator review suggested.",
                        auto_executed=False,
                    ))

        # Policy 4 — propose ranked next actions; nothing here executes.
        self._propose_actions(now)

        if new_decisions:
            self._decisions = (new_decisions + self._decisions)[:50]

        # Bound the processed-alert set so it can't grow without limit.
        if len(self._processed_alert_ids) > 500:
            live = {a.id for a in self._store.recent_alerts(200)}
            self._processed_alert_ids &= live

        self._last_run_ts = now
        self._last_summary = summary
        self._last_narrative = self._template_narrative(summary, new_decisions)
        return self.status()

    def status(self) -> OrchestratorStatus:
        return OrchestratorStatus(
            enabled=settings.orchestrator_enabled,
            llm_enabled=settings.llm_enabled,
            last_run_ts=self._last_run_ts,
            summary=self._last_summary,
            narrative=self._last_narrative,
            decisions=list(self._decisions[:25]),
        )

    async def refresh_narrative(self) -> None:
        """Optionally upgrade the templated narrative with an LLM summary (fail-open)."""
        if not settings.llm_enabled or self._last_summary is None:
            return
        llm = await self._llm_narrative(self._last_summary)
        if llm:
            self._last_narrative = llm

    def top_actions(self, limit: int = 3) -> list[Recommendation]:
        return self._store.actions.ranked(limit=limit)

    # ── Internals ───────────────────────────────────────────────────────────────
    def _propose_actions(self, now: float) -> None:
        q = self._store.actions
        live: set[tuple[RecommendationKind, str]] = set()
        low = settings.low_battery_pct
        precharge_ceiling = low + _PRECHARGE_BAND_PCT
        handover_after = max(_HANDOVER_AFTER_S, 2.0 * settings.auto_recover_s)

        with self._store._lock:
            robots = list(self._store.robots.values())
            idle_peers = [r for r in robots if r.state == RobotState.IDLE and r.battery_pct >= precharge_ceiling]
            # A robot with no events has gone at least its whole uptime without one.
            mtbds = sorted(
                r.uptime_seconds / max(r.degradation_events, 1)
                for r in robots if r.state != RobotState.OFFLINE
            )
            fleet_mtbd = mtbds[len(mtbds) // 2] if mtbds else None

            for r in robots:
                halted_for = (now - r.halted_at) if (r.state == RobotState.HALTED and r.halted_at) else 0.0
                name = f"{r.vendor} {r.model} ({r.id})"

                if (r.state == RobotState.HALTED and r.error_code == "E_STOP"
                        and halted_for >= _RESUME_AFTER_S
                        and r.drift_delta_m <= settings.drift_degraded_m):
                    live.add((RecommendationKind.RESUME, r.id))
                    q.propose(
                        RecommendationKind.RESUME, robot_id=r.id, scope=APIScope.ESTOP,
                        score=min(90.0, 60.0 + halted_for / 10.0),
                        rationale=(f"{name} has been held by an operator E-Stop for {halted_for:.0f}s and "
                                   f"its drift is {r.drift_delta_m:.2f}m (under {settings.drift_degraded_m:.2f}m). "
                                   f"Safe to resume."),
                        now=now,
                    )

                if (r.state == RobotState.HALTED and halted_for >= handover_after
                        and r.current_task and r.current_task not in _NON_TRANSFERABLE_TASKS
                        and idle_peers):
                    peer = min(idle_peers, key=lambda p: _distance(p, r))
                    live.add((RecommendationKind.HANDOVER, r.id))
                    q.propose(
                        RecommendationKind.HANDOVER, robot_id=r.id, target_robot_id=peer.id,
                        task=r.current_task, scope=APIScope.MISSION,
                        score=min(90.0, 70.0 + halted_for / 15.0),
                        rationale=(f"{name} has been halted mid-task for {halted_for:.0f}s. Idle "
                                   f"{peer.vendor} {peer.model} ({peer.id}) is {_distance(peer, r):.1f}m away "
                                   f"and can take over '{r.current_task}'."),
                        now=now,
                    )

                if (r.state == RobotState.HALTED and halted_for >= handover_after
                        and r.error_code != "HUMAN_STOP"):
                    worker, dist = worker_store.nearest(
                        r.pose_external.x, r.pose_external.y, on_shift_only=True, now=now)
                    if worker is not None and dist <= _ASSIST_MAX_DISTANCE_M:
                        live.add((RecommendationKind.ASSIST, r.id))
                        q.propose(
                            RecommendationKind.ASSIST, robot_id=r.id,
                            assignee_type=AssigneeType.PERSON, assignee_id=worker.id,
                            score=min(85.0, 55.0 + halted_for / 10.0),
                            rationale=(f"{name} has been halted for {halted_for:.0f}s. "
                                       f"{worker_label(worker)} is {dist:.1f}m away and can check it "
                                       f"in person."),
                            now=now,
                        )

                if r.state == RobotState.ACTIVE and low <= r.battery_pct < precharge_ceiling:
                    live.add((RecommendationKind.PRECHARGE, r.id))
                    q.propose(
                        RecommendationKind.PRECHARGE, robot_id=r.id, scope=APIScope.MISSION,
                        score=40.0 + (precharge_ceiling - r.battery_pct) * 2.0,
                        rationale=(f"{name} is at {r.battery_pct:.0f}% battery. Charging now avoids a "
                                   f"forced dispatch at {low:.0f}% in the middle of a task."),
                        now=now,
                    )

                events = r.degradation_events
                if r.state != RobotState.OFFLINE and events >= _RELIABILITY_MIN_EVENTS and fleet_mtbd:
                    mtbd = r.uptime_seconds / events
                    ratio = fleet_mtbd / mtbd if mtbd > 0 else float("inf")
                    if ratio >= _RELIABILITY_OUTLIER_RATIO:
                        live.add((RecommendationKind.RELIABILITY_REVIEW, r.id))
                        q.propose(
                            RecommendationKind.RELIABILITY_REVIEW, robot_id=r.id,
                            assignee_type=AssigneeType.OPERATOR,
                            score=min(50.0, 30.0 + ratio * 5.0),
                            rationale=(f"{name} drifts past {settings.drift_degraded_m:.2f}m about once every "
                                       f"{mtbd:.0f}s, versus once every {fleet_mtbd:.0f}s for the fleet median. "
                                       f"Check camera coverage and floor conditions along its route."),
                            now=now,
                        )

        q.sync_policy(live, now)

    def _decision(self, ts: float, robot_id: Optional[str], action: OrchestratorAction,
                  severity: AlertSeverity, rationale: str, *, auto_executed: bool) -> OrchestratorDecision:
        return OrchestratorDecision(
            id=f"dec-{uuid.uuid4().hex[:10]}", ts=ts, robot_id=robot_id,
            action=action, severity=severity, rationale=rationale, auto_executed=auto_executed,
        )

    def _summarize(self, robots: list) -> FleetSummary:
        by_state = {s: 0 for s in ("active", "idle", "charging", "halted", "offline")}
        worst_id: Optional[str] = None
        worst_drift = 0.0
        for r in robots:
            by_state[r.state.value] = by_state.get(r.state.value, 0) + 1
            if r.drift_delta_m > worst_drift:
                worst_drift, worst_id = r.drift_delta_m, r.id
        return FleetSummary(
            total=len(robots),
            active=by_state["active"], idle=by_state["idle"], charging=by_state["charging"],
            halted=by_state["halted"], offline=by_state["offline"],
            unacked_alerts=len(self._store.unacknowledged_alerts()),
            worst_drift_robot=worst_id, worst_drift_m=round(worst_drift, 3),
        )

    def _template_narrative(self, s: FleetSummary, decisions: list[OrchestratorDecision]) -> str:
        parts = [
            f"{s.active}/{s.total} active, {s.charging} charging, {s.halted} halted; "
            f"{s.unacked_alerts} open alert(s)."
        ]
        if s.worst_drift_robot:
            parts.append(f"Worst drift: {s.worst_drift_robot} at {s.worst_drift_m:.2f}m.")
        acted = [d for d in decisions if d.auto_executed]
        top = self.top_actions(limit=1)
        if acted:
            parts.append("Actions: " + "; ".join(d.rationale for d in acted))
        elif not decisions and not top:
            parts.append("No action required — fleet nominal.")
        if top:
            parts.append(f"Suggested next: {top[0].rationale}")
        return " ".join(parts)

    async def _llm_narrative(self, s: FleetSummary) -> str:
        """Best-effort OpenAI narrative. Never raises; returns '' on any problem."""
        import os

        api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
        if not api_key:
            return ""
        try:
            import httpx

            suggested = "; ".join(
                f"[{a.kind.value}, score {a.score:.0f}] {a.rationale}" for a in self.top_actions(limit=3)
            ) or "none"
            prompt = (
                "You are the Orbital AI fleet supervisor. In two sentences, give an operator a "
                "calm, factual status read and the single most important thing to watch. "
                f"Fleet: total={s.total}, active={s.active}, charging={s.charging}, halted={s.halted}, "
                f"open_alerts={s.unacked_alerts}, worst_drift_robot={s.worst_drift_robot}, "
                f"worst_drift_m={s.worst_drift_m}. "
                f"Suggested next actions awaiting the operator: {suggested}."
            )
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": settings.llm_model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.3,
                        "max_tokens": 120,
                    },
                )
            resp.raise_for_status()
            return (resp.json()["choices"][0]["message"]["content"] or "").strip()
        except Exception as exc:  # noqa: BLE001 — narrative is advisory; never break the loop
            logger.debug("[orchestrator] LLM narrative unavailable: %s", exc)
            return ""


def _distance(a: RobotRuntime, b: RobotRuntime) -> float:
    return math.hypot(a.pose_external.x - b.pose_external.x, a.pose_external.y - b.pose_external.y)


# Process-wide singleton bound to the shared store.
orchestrator = Orchestrator(store)


def actions_message(st: Store) -> dict:
    return {"type": "actions", "actions": [a.model_dump(mode="json") for a in st.actions.ranked()]}


async def run() -> None:
    """Background supervisory loop — evaluate, (optionally) narrate, broadcast."""
    interval = max(1.0, settings.orchestrator_interval_s)
    last_actions: tuple = ()
    while True:
        if not hub.watched:          # the floor is paused: nothing new to supervise
            await asyncio.sleep(interval)
            continue
        try:
            status = orchestrator.evaluate()
            closed = store.auto_resolve_alerts()       # also when the floor is a real one, not the sim
            if closed:
                await hub.broadcast({"type": "alerts_resolved", "alerts": [a.model_dump(mode="json") for a in closed]})
            await orchestrator.refresh_narrative()
            status = orchestrator.status()
            await hub.broadcast({"type": "orchestrator", "status": status.model_dump(mode="json")})
            sig = store.actions.signature()
            if sig != last_actions:
                last_actions = sig
                await hub.broadcast(actions_message(store))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad tick must not kill the loop
            logger.warning("[orchestrator] tick failed: %s", exc)
        await asyncio.sleep(interval)
