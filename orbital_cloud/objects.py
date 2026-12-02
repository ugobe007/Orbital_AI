"""Tracked objects on the Global Spatial Map (Sprint J3/J4).

The camera rig sees more than robots: pallets, carts, forklifts, a dropped tote. The edge (or a
partner's shape/orientation/motion stack) publishes each one with a label, footprint, yaw and
velocity; the cloud keeps the live set per facility, expires what stops being reported, and
shows it on the map and to agents through MCP ``get_map``.
"""
from __future__ import annotations

import math
import random
import threading
import time
from typing import Optional, Sequence

from .config import WAREHOUSE, settings
from .models import ObjectsIn, TrackedObject

_MAX_PER_FACILITY = 2000
_MAX_FACILITIES = 64


class ObjectStoreFull(RuntimeError):
    pass


class ObjectStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_facility: dict[str, dict[tuple[str, str], TrackedObject]] = {}

    def ingest(self, facility_id: str, batch: ObjectsIn, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            if facility_id not in self._by_facility and len(self._by_facility) >= _MAX_FACILITIES:
                for fid in list(self._by_facility):
                    self._expire(self._by_facility[fid], now)
                    if not self._by_facility[fid]:
                        del self._by_facility[fid]
                if len(self._by_facility) >= _MAX_FACILITIES:
                    raise ObjectStoreFull(f"tracking objects for {_MAX_FACILITIES} facilities already")
            live = self._by_facility.setdefault(facility_id, {})
            self._expire(live, now)
            if batch.replace:
                keep = {o.id for o in batch.objects}
                for key in [k for k in live if k[0] == batch.source and k[1] not in keep]:
                    del live[key]
            for o in batch.objects:
                key = (batch.source, o.id)
                prev = live.get(key)
                ttl = o.ttl_s or settings.object_ttl_s
                live[key] = TrackedObject(
                    **o.model_dump(), source=batch.source, facility_id=facility_id,
                    first_seen=prev.first_seen if prev else now, updated_at=now, expires_at=now + ttl,
                )
            if len(live) > _MAX_PER_FACILITY:
                for key in sorted(live, key=lambda k: live[k].updated_at)[:len(live) - _MAX_PER_FACILITY]:
                    del live[key]
        return len(batch.objects)

    def list(self, facility_id: str, now: Optional[float] = None) -> list[TrackedObject]:
        now = time.time() if now is None else now
        with self._lock:
            live = self._by_facility.get(facility_id, {})
            self._expire(live, now)
            return sorted(live.values(), key=lambda o: (o.label, o.id))

    def clear(self) -> None:
        with self._lock:
            self._by_facility.clear()

    @staticmethod
    def _expire(live: dict[tuple[str, str], TrackedObject], now: float) -> None:
        for key in [k for k, o in live.items() if o.expires_at <= now]:
            del live[key]


object_store = ObjectStore()


def objects_json(facility_id: Optional[str] = None) -> list[dict]:
    return [o.model_dump(mode="json") for o in object_store.list(facility_id or settings.facility_id)]


VEHICLE_LABELS = {"forklift"}
VEHICLE_SLOW_RADIUS_M = 2.5


class Box:
    """A rotated rectangle on the floor: centre, heading, half length (along the heading) and
    half width. Used for vehicle footprints."""

    __slots__ = ("cx", "cy", "yaw", "hl", "hw", "_c", "_s")

    def __init__(self, cx: float, cy: float, yaw: float, hl: float, hw: float) -> None:
        self.cx, self.cy, self.yaw, self.hl, self.hw = cx, cy, yaw, hl, hw
        self._c, self._s = math.cos(yaw), math.sin(yaw)

    def dist(self, x: float, y: float) -> float:
        """Distance from a point to the rectangle; 0 inside."""
        dx, dy = x - self.cx, y - self.cy
        lx, ly = dx * self._c + dy * self._s, -dx * self._s + dy * self._c
        return math.hypot(max(abs(lx) - self.hl, 0.0), max(abs(ly) - self.hw, 0.0))

    def overlaps(self, other: "Box", pad: float = 0.0) -> bool:
        """True when the two rectangles come within ``pad`` of each other (separating axes)."""
        dx, dy = other.cx - self.cx, other.cy - self.cy
        for ax, ay in ((self._c, self._s), (-self._s, self._c), (other._c, other._s), (-other._s, other._c)):
            r1 = self.hl * abs(self._c * ax + self._s * ay) + self.hw * abs(-self._s * ax + self._c * ay)
            r2 = other.hl * abs(other._c * ax + other._s * ay) + other.hw * abs(-other._s * ax + other._c * ay)
            if abs(dx * ax + dy * ay) > r1 + r2 + pad:
                return False
        return True

    def corners(self) -> list[tuple[float, float]]:
        out = []
        for sl, sw in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
            lx, ly = sl * self.hl, sw * self.hw
            out.append((self.cx + lx * self._c - ly * self._s, self.cy + lx * self._s + ly * self._c))
        return out

    def gap(self, other: "Box") -> float:
        """Clearance between two rectangles; 0 when they touch. For convex shapes that don't
        overlap, the closest pair always includes a corner of one of them."""
        if self.overlaps(other):
            return 0.0
        return min(min(other.dist(x, y) for x, y in self.corners()),
                   min(self.dist(x, y) for x, y in other.corners()))

    def bounds(self, pad: float = 0.0) -> tuple[float, float, float, float]:
        ex = self.hl * abs(self._c) + self.hw * abs(self._s) + pad
        ey = self.hl * abs(self._s) + self.hw * abs(self._c) + pad
        return self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey


def forklift_box(x: float, y: float, yaw: float, length: float, width: float) -> Box:
    """Body plus forks: the forks (and any pallet on them) reach about 0.47 body lengths
    past the front, so the footprint is shifted forward to cover them."""
    front, back = length / 2 + length * 0.5, length / 2
    off = (front - back) / 2
    return Box(x + math.cos(yaw) * off, y + math.sin(yaw) * off, yaw, (front + back) / 2, width / 2)


_RACK_BOXES = [Box(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2, 0.0, r["w"] / 2, r["h"] / 2)
               for r in WAREHOUSE.get("racks", [])]
_FLOOR_W, _FLOOR_H = float(WAREHOUSE["width_m"]), float(WAREHOUSE["height_m"])


def _depth(a: Box, b: Box) -> float:
    """How far two overlapping rectangles reach into each other (a small positive number when
    their edges cross with no corner inside)."""
    best = 0.0
    for p, q in ((a, b), (b, a)):
        for x, y in p.corners():
            dx, dy = x - q.cx, y - q.cy
            lx, ly = dx * q._c + dy * q._s, -dx * q._s + dy * q._c
            if abs(lx) < q.hl and abs(ly) < q.hw:
                best = max(best, min(q.hl - abs(lx), q.hw - abs(ly)))
    return best or 0.01


def static_clearance(box: Box) -> float:
    """Clearance from the footprint to the nearest rack or wall; negative when it cuts in."""
    best = min(min(x, y, _FLOOR_W - x, _FLOOR_H - y) for x, y in box.corners())
    x0, y0, x1, y1 = box.bounds()
    for r in _RACK_BOXES:
        if x1 < r.cx - r.hl - best or x0 > r.cx + r.hl + best or y1 < r.cy - r.hw - best or y0 > r.cy + r.hw + best:
            continue
        best = min(best, -_depth(box, r) if box.overlaps(r) else box.gap(r))
    return best


def vehicle_boxes(facility_id: Optional[str] = None, now: Optional[float] = None) -> list[tuple[str, Box]]:
    """Footprints of the camera-tracked vehicles on the floor, for anyone who must keep clear."""
    return [(o.id, forklift_box(o.x, o.y, o.yaw, o.size.length, o.size.width))
            for o in object_store.list(facility_id or settings.facility_id, now)
            if o.label in VEHICLE_LABELS]


def vehicle_speed_cap(x: float, y: float, facility_id: Optional[str] = None) -> Optional[float]:
    """Speed cap for a robot at (x, y) because a camera-tracked vehicle is close by."""
    for o in object_store.list(facility_id or settings.facility_id):
        if o.label in VEHICLE_LABELS and math.hypot(o.x - x, o.y - y) <= VEHICLE_SLOW_RADIUS_M:
            return settings.human_slow_speed_mps
    return None


def objects_message(facility_id: Optional[str] = None) -> dict:
    fid = facility_id or settings.facility_id
    return {"type": "objects", "facility_id": fid, "now": time.time(), "objects": objects_json(fid)}


PALLET_SIZE = {"length": 0.9, "width": 0.75, "height": 1.0}
FORKLIFT_SIZE = {"length": 1.5, "width": 0.85, "height": 2.0}
FORKLIFT_SPEED = 1.1        # m/s
TURN_RATE = 1.0             # rad/s at full steering lock
# A counterbalance forklift steers with its rear wheels, so at full lock it turns about a point
# on its front (drive) axle: the tail swings wide, the forks swing much less than they would
# turning about the middle. The axle is this far ahead of the body's centre.
PIVOT_M = 0.45
REVERSE_FRACTION = 0.6      # reversing, a driver goes slower
LIFT_S = 2.5                # forks up / down
# Centre of the forklift to the centre of the pallet on its forks.
FORK_REACH = FORKLIFT_SIZE["length"] / 2 + PALLET_SIZE["length"] / 2 - 0.15

# Where forklifts pull pallets from: (name, pallet x, pallet y, side x, side y). The forklift
# parks on that side of the pallet, one fork reach away, facing it.
def _on_row(v: float) -> float:
    """The nearest row of the forklift planner's grid (``forklift_path.CELL`` = 0.25 m, rows
    through cell centres). Forklifts drive straight into a rack face or dock lane and back
    straight out, so the line they do it on sits on a row and they leave it without a sidestep."""
    return round((v - 0.125) / 0.25) * 0.25 + 0.125


PICK_FACES: list[tuple[str, float, float, float, float]] = [
    ("Rack G", 18.0, _on_row(5.1), 1, 0), ("Rack H", 18.0, _on_row(8.1), 1, 0), ("Rack E", 7.1, _on_row(8.0), 1, 0),
    ("Rack C", 11.8, _on_row(4.0), 1, 0), ("Rack F", 11.8, _on_row(10.0), 1, 0),
]
DOCK_LANES: list[tuple[str, float, float]] = [(d["id"], _on_row(d["x"]), d["y"]) for d in WAREHOUSE["dock_lanes"]]

# The outbound truck backs its trailer up to the dock door from the yard beyond the north wall.
TRAILER_SIZE = {"length": 7.0, "width": 2.5, "height": 3.8}
DOCK_DOOR_X = WAREHOUSE["dock"]["x"] + WAREHOUSE["dock"]["w"] / 2
TRUCK_DOCKED_Y = WAREHOUSE["height_m"] + TRAILER_SIZE["length"] / 2
TRUCK_APPROACH_M = 7.0
TRUCK_SPEED = 1.2           # m/s backing in / pulling out
TRUCK_LOAD_S = 2.5          # one pallet from a dock lane into the trailer
TRUCK_CAPACITY = 6
TRUCK_MAX_WAIT_S = 45.0     # leave with a part load rather than wait forever
TRUCK_GAP_S = (12.0, 20.0)  # yard time between trucks

# Keeping clear. A forklift never moves closer to a person than PERSON_STOP_M or to a robot than
# ROBOT_STOP_M (measured from its footprint, forks included), never moves its footprint within
# FORKLIFT_GAP_M of another forklift's, and slows to CREEP_MPS with anyone within SLOW_NEAR_M.
PERSON_STOP_M = 0.7
ROBOT_STOP_M = 0.5
FORKLIFT_GAP_M = 0.3
PALLET_GAP_M = 0.15       # forks and body keep this clear of a pallet that isn't theirs
SLOW_NEAR_M = 2.5
CREEP_MPS = 0.45
DETOUR_AFTER_S = 1.5        # blocked this long: plan a way around whatever is in the way
PERSON_DETOUR_PADS = (1.4, 1.1, 0.8)     # widest that leaves the forklift's goal reachable
FORKLIFT_DETOUR_PADS = (0.9, 0.5, 0.25)
DETOUR_NEAR_M = 4.0
GIVE_WAY_AFTER_S = 4.0      # still stuck on a forklift: pull aside off its path and let it by
GIVE_WAY_HOLD_S = 2.5
REDISPATCH_AFTER_S = 20.0   # a person or robot still in the way: pick somewhere else
SWAP_AFTER_S = 10.0         # two forklifts stuck on each other this long: the other one gives way
REVERSE_M = 1.5             # straight-line move away from a forklift before pulling aside
BACK_OUT_M = (0.8, 1.0)     # back straight out of a rack face / dock lane before turning
HORN_M = 2.0   # people this close to a stuck forklift step out of its way
# Racks and walls. The whole footprint (body, forks, load) keeps STATIC_MARGIN_M clear of them,
# driving and turning. Routes keep the front axle this far from racks and walls, so straight runs
# have room either side; turns that still won't fit are made a little earlier or later along the
# forklift's heading (a three-point turn), up to TURN_SHIFT_MAX_M away.
STATIC_MARGIN_M = 0.1
ROUTE_RACK_PAD_M = 0.75
ROUTE_WALL_PAD_M = 0.9
TURN_SHIFT_MAX_M = 4.0
STAGE_MAX_M = 5.0           # how far back from a rack face or dock lane to look for room to turn
# The dock lanes are closer together than a forklift's tail swing, so the dock is one forklift at
# a time, as a dispatcher would run it: the next one holds its pallet at the rack until the dock
# is clear (no other forklift carrying to it, setting down, or still within DOCK_CLEAR_M of it).
DOCK_ZONE = (WAREHOUSE["dock"]["x"] - 0.3, 11.6, WAREHOUSE["dock"]["x"] + WAREHOUSE["dock"]["w"] + 0.3, 16.0)
DOCK_CLEAR_M = 1.0

_ROUTE_PADS = [(r.cx - r.hl - ROUTE_RACK_PAD_M, r.cy - r.hw - ROUTE_RACK_PAD_M,
                r.cx + r.hl + ROUTE_RACK_PAD_M, r.cy + r.hw + ROUTE_RACK_PAD_M) for r in _RACK_BOXES] + [
    (-1.0, -1.0, _FLOOR_W + 1.0, ROUTE_WALL_PAD_M), (-1.0, _FLOOR_H - ROUTE_WALL_PAD_M, _FLOOR_W + 1.0, _FLOOR_H + 1.0),
    (-1.0, -1.0, ROUTE_WALL_PAD_M, _FLOOR_H + 1.0), (_FLOOR_W - ROUTE_WALL_PAD_M, -1.0, _FLOOR_W + 1.0, _FLOOR_H + 1.0)]


def _box_from_axle(axle: tuple[float, float], yaw: float) -> Box:
    c, s = math.cos(yaw), math.sin(yaw)
    return forklift_box(axle[0] - c * PIVOT_M, axle[1] - s * PIVOT_M, yaw,
                        FORKLIFT_SIZE["length"], FORKLIFT_SIZE["width"])


def _clearance_at(axle: tuple[float, float], yaw: float) -> float:
    return static_clearance(_box_from_axle(axle, yaw))


def _turn_clear(axle: tuple[float, float], yaw0: float, yaw1: float, floor: float) -> bool:
    """Turning about the front axle from ``yaw0`` to ``yaw1`` keeps the footprint ``floor``
    clear of racks and walls (checked every 5 degrees)."""
    n = max(1, int(math.ceil(abs(yaw1 - yaw0) / math.radians(5))))
    return all(_clearance_at(axle, yaw0 + (yaw1 - yaw0) * i / n) >= floor - 1e-6 for i in range(n + 1))


def _line_clear(axle: tuple[float, float], yaw: float, dist: float, floor: float) -> bool:
    """Driving ``dist`` metres straight along ``yaw`` (negative: backwards) keeps the footprint
    ``floor`` clear of racks and walls (checked every 0.2 m)."""
    n = max(1, int(math.ceil(abs(dist) / 0.2)))
    c, s = math.cos(yaw), math.sin(yaw)
    return all(_clearance_at((axle[0] + c * dist * i / n, axle[1] + s * dist * i / n), yaw) >= floor - 1e-6
               for i in range(n + 1))
CART_Y, CART_X, CART_SPEED = 0.9, (2.0, 13.0), 0.5


class _Forklift:
    def __init__(self, fid: str, x: float, y: float) -> None:
        self.id, self.x, self.y, self.yaw = fid, x, y, 0.0
        self.vx = self.vy = 0.0
        self.phase = "idle"           # idle | to_pick | lifting | holding | to_dock | lowering
        self.job_blocked_s = 0.0      # time blocked on the current pick or drop, across backing off
        self.last_drop: Optional[str] = None   # pallet it just set down, until the forks are clear
        self.route: list[tuple[float, float]] = []
        self.pick: Optional[tuple[str, float, float, float, float]] = None
        self.lane: Optional[tuple[str, float, float]] = None
        self.pallet: Optional[str] = None
        self.wait = 0.0
        self.target: Optional[tuple[tuple[float, float], tuple[float, float]]] = None   # (park, face)
        self.blocked_by: Optional[str] = None      # "forklift-2", "person wkr-01", "robot rbt-03"
        self.blocked_s = 0.0
        self.detour_at = -1e9
        self.reverse_m = 0.0           # metres left to drive straight, no turning...
        self.reverse_dir = -1          # ...backwards (-1) or forwards (+1)
        self.aside = False             # driving to a spot off another forklift's path
        self.yield_to: Optional[str] = None   # the forklift we're backing up / pulling aside for
        self.hold_s = 0.0              # pulled aside, letting it by
        self.keep_route = False        # the straight move is a three-point turn: carry on after it
        self.force_static = False      # last resort after a long wait: let one move graze a rack
        self.static_blocked_s = 0.0
        self.stage: Optional[tuple[float, float]] = None   # room to turn in front of the rack face / lane
        self.planned = False           # the route came from the forklift planner
        self.dock_wait = False         # waiting its turn for the dock

    @property
    def box(self) -> Box:
        return forklift_box(self.x, self.y, self.yaw, FORKLIFT_SIZE["length"], FORKLIFT_SIZE["width"])

    @property
    def activity(self) -> str:
        if self.reverse_m > 0:
            if self.keep_route:
                return "Backing up to make the turn" if self.reverse_dir < 0 else "Pulling forward to make the turn"
            return "Backing up" if self.reverse_dir < 0 else "Pulling forward to make room"
        if self.blocked_by == "rack":
            return "Lining up to turn"
        if self.phase == "holding" and self.dock_wait:
            return "Holding a pallet: waiting for the dock to clear"
        if self.aside or self.hold_s > 0:
            return "Pulling aside to let a forklift by"
        if self.blocked_by and self.blocked_s > 0.3:
            who = self.blocked_by.split(" ")[0]
            return {"person": "Stopped: a person is in the way", "robot": "Stopped: a robot is in the way"}.get(
                who, f"Giving way to {self.blocked_by}")
        if self.phase == "to_pick" and self.pick:
            return f"Heading to {self.pick[0]} for a pallet"
        if self.phase == "lifting" and self.pick:
            return f"Lifting a pallet at {self.pick[0]}"
        if self.phase == "to_dock" and self.lane:
            return f"Carrying a pallet to {self.lane[0]}"
        if self.phase == "lowering" and self.lane:
            return f"Setting the pallet down at {self.lane[0]}"
        if self.phase == "holding":
            return "Holding a pallet: every dock lane is full"
        return "Waiting for its next pick"

    @property
    def pivot(self) -> tuple[float, float]:
        """The middle of the front axle: what turns in place, and what follows the route."""
        return self.x + math.cos(self.yaw) * PIVOT_M, self.y + math.sin(self.yaw) * PIVOT_M

    def turn_to(self, yaw: float) -> None:
        """Turn about the front axle: it stays put, the body swings round it."""
        px, py = self.pivot
        self.yaw = (yaw + math.pi) % (2 * math.pi) - math.pi
        self.x, self.y = px - math.cos(yaw) * PIVOT_M, py - math.sin(yaw) * PIVOT_M

    def drive(self, dt: float, speed: float = FORKLIFT_SPEED) -> bool:
        """Advance the front axle along the route: turn at full lock toward each waypoint, then
        drive straight to it (in reverse for a leg marked ``rev``, slower). A waypoint with a
        ``yaw`` is a planned turn in place, made in its ``spin`` direction. True once the last
        waypoint is reached."""
        left = dt
        self.vx = self.vy = 0.0
        while self.route and left > 1e-9:
            w = self.route[0]
            want = getattr(w, "yaw", None)
            if want is not None:
                err = (want - self.yaw + math.pi) % (2 * math.pi) - math.pi
                spin = getattr(w, "spin", 0)
                need = err if (spin == 0 or err * spin >= 0 or abs(err) < 1e-9) else err + spin * 2 * math.pi
                if abs(need) > TURN_RATE * left:
                    self.turn_to(self.yaw + math.copysign(TURN_RATE * left, need))
                    return False
                self.turn_to(want)
                left -= abs(need) / TURN_RATE
                self.route.pop(0)
                continue
            rev = getattr(w, "rev", False)
            tx, ty = w
            px, py = self.pivot
            dx, dy = tx - px, ty - py
            dist = math.hypot(dx, dy)
            if dist <= 1e-6:
                self.route.pop(0)
                continue
            heading = math.atan2(dy, dx) + (math.pi if rev else 0.0)
            err = (heading - self.yaw + math.pi) % (2 * math.pi) - math.pi
            if abs(err) > TURN_RATE * left:
                self.turn_to(self.yaw + math.copysign(TURN_RATE * left, err))
                return False
            self.turn_to(self.yaw + err)
            left -= abs(err) / TURN_RATE
            v = speed * (REVERSE_FRACTION if rev else 1.0)
            step = min(dist, v * left)
            c, s = dx / dist, dy / dist
            self.x, self.y = self.x + c * step, self.y + s * step
            left -= step / v
            self.vx, self.vy = v * c, v * s
            if step >= dist - 1e-9:
                self.route.pop(0)
        if not self.route:
            self.vx = self.vy = 0.0
        return not self.route

    @property
    def fork_tip(self) -> tuple[float, float]:
        return self.x + math.cos(self.yaw) * FORK_REACH, self.y + math.sin(self.yaw) * FORK_REACH


class _Truck:
    """away → arriving (backs in) → loading → leaving → away."""

    def __init__(self, first_gap_s: float) -> None:
        self.phase = "away"
        self.wait = first_gap_s
        self.y = TRUCK_DOCKED_Y + TRUCK_APPROACH_M
        self.vy = 0.0
        self.load = 0
        self.docked_s = 0.0
        self.loading: Optional[str] = None     # pallet moving from its lane into the trailer

    @property
    def activity(self) -> str:
        if self.phase == "arriving":
            return "Backing up to the dock door"
        if self.phase == "loading":
            return f"Loading: {self.load} of {TRUCK_CAPACITY} pallets aboard"
        return f"Pulling out with {self.load} pallet{'s' if self.load != 1 else ''}"


class SimObjects:
    """Forklifts running pallets from the racks to the dock, the pallets themselves (waiting at a
    rack, on the forks, or delivered and waiting for a truck), the truck that backs up to the
    dock and loads them, and a cart crossing the back aisle. Routes go around the racks with
    the same planner the robots use."""

    def __init__(self, seed: int = 7) -> None:
        from . import forklift_path
        forklift_path._table()   # about a second, once: at start-up, not in the middle of a tick
        self._stages: dict = {}
        self.forced_moves = 0          # moves let through into a rack or wall (should stay 0)
        self.fallback_routes = 0       # routes the forklift planner couldn't make (should stay 0)
        self.t = 0.0
        self.rng = random.Random(seed)
        self.forklifts = [_Forklift("forklift-1", 21.5, 8.125), _Forklift("forklift-2", 14.0, 2.125)]
        self.pallets: dict[str, dict] = {}     # id → {x, y, yaw, state, since}
        self._next_pallet = 1
        self.truck = _Truck(first_gap_s=8.0)
        self.shipped = 0
        self.trucks_loaded = 0
        self.people: list[tuple[str, float, float]] = []
        self.robots: list[tuple[str, float, float]] = []
        self.cart_x, self.cart_dir, self.cart_v = 6.0, 1, 0.0
        self.deadlock_s = 0.0     # how long the two forklifts have been stuck on each other

    def _new_pallet(self, x: float, y: float, state: str) -> str:
        pid = f"pallet-{self._next_pallet}"
        self._next_pallet += 1
        self.pallets[pid] = {"x": x, "y": y, "yaw": 0.0, "state": state, "since": self.t}
        return pid

    def _pallets_in_way(self, f: _Forklift) -> list[tuple[str, float, float]]:
        """Pallets standing on the floor that this forklift must not drive through: everyone
        else's, waiting at a rack face or a dock lane (not its own, not one a truck is taking)."""
        mine = {f.pallet, f.last_drop}
        out = [(pid, p["x"], p["y"]) for pid, p in self.pallets.items()
               if pid not in mine and p["state"] in ("ready", "delivered")]
        if f.last_drop in self.pallets and f.box.dist(self.pallets[f.last_drop]["x"], self.pallets[f.last_drop]["y"]) >= 0.6:
            f.last_drop = None          # forks are clear of the pallet it set down: it's just a pallet now
        return out

    def _route(self, f: _Forklift, goal: tuple[float, float], avoid=()) -> list[tuple[float, float]]:
        """Waypoints for the front axle. Keeps a forklift's clearance from racks and walls where
        it can, then a robot's, then goes straight."""
        from .pathing import plan  # lazy: pathing pulls in zones + occupancy
        start = f.pivot
        return (plan(start, goal, avoid=[*avoid, *_ROUTE_PADS]) or
                (plan(start, goal, avoid=avoid) if avoid else []) or plan(start, goal) or [goal])

    def _pallet_rects(self, f: _Forklift, park: tuple[float, float]) -> list[tuple[float, float, float, float]]:
        """Floor pallets to route around, padded for the forklift's half-width and a gap; not
        one sitting on ``park`` (the forklift is going there)."""
        pad = PALLET_SIZE["length"] / 2 + FORKLIFT_SIZE["width"] / 2 + PALLET_GAP_M
        return [(x - pad, y - pad, x + pad, y + pad) for _, x, y in self._pallets_in_way(f)
                if math.hypot(x - park[0], y - park[1]) > pad + 0.2
                and math.hypot(x - f.x, y - f.y) > pad]

    def _approach(self, f: _Forklift, park: tuple[float, float],
                  face: tuple[float, float], avoid=()) -> list[tuple[float, float]]:
        """Route so the body ends on ``park`` with the forks pointing at ``face``: to a spot in
        line with the face with room to turn (the stage), square up there, then straight in."""
        f.target, f.aside, f.hold_s, f.planned = (park, face), False, 0.0, False
        dx, dy = face[0] - park[0], face[1] - park[1]
        d = math.hypot(dx, dy) or 1.0
        ux, uy = dx / d, dy / d
        axle = (park[0] + ux * PIVOT_M, park[1] + uy * PIVOT_M)
        tail = [axle, (axle[0] + ux * 0.01, axle[1] + uy * 0.01)]
        planned = self._plan(f, axle, (ux, uy), avoid)
        if planned is not None:
            f.planned, f.stage = True, None
            return [*planned, *tail]
        stage = self._stage(axle, (ux, uy))
        f.stage = stage
        if stage is None:
            return [*self._route(f, axle, avoid), tail[1]]
        # Already lined up between the stage and the face (say, re-planning on the way in): go on in.
        px, py = f.pivot
        along = (px - stage[0]) * ux + (py - stage[1]) * uy
        off = abs(-(px - stage[0]) * uy + (py - stage[1]) * ux)
        heading_ok = math.cos(f.yaw) * ux + math.sin(f.yaw) * uy > math.cos(math.radians(8))
        if off < 0.25 and -0.05 <= along <= math.hypot(axle[0] - stage[0], axle[1] - stage[1]) and heading_ok:
            return tail
        return [*self._route(f, stage, avoid), *tail]

    def _plan(self, f: _Forklift, axle: tuple[float, float], u: tuple[float, float], avoid=()) -> Optional[list]:
        """A drivable route (see ``forklift_path``) to a point squarely in line with the face,
        a little back from ``axle``; the rest is straight in. Tries going round people and
        stopped forklifts first; if they leave no way through, plans through them (the forklift
        still stops for them, and they move). None if there is no route at all."""
        from . import forklift_path
        yaw = math.atan2(u[1], u[0])
        px, py = f.pivot
        pallets, still, others = self._solids(f)
        pres = []
        for back in (1.0, 1.5):
            pre = (axle[0] - u[0] * back, axle[1] - u[1] * back)
            # Already in line, square and in front of ``pre``: just go on in.
            along = (px - pre[0]) * u[0] + (py - pre[1]) * u[1]
            off = abs(-(px - pre[0]) * u[1] + (py - pre[1]) * u[0])
            if off < 0.2 and -0.3 <= along <= back + 0.05 and \
                    math.cos(f.yaw) * u[0] + math.sin(f.yaw) * u[1] > math.cos(math.radians(8)):
                return []
            if _line_clear(pre, yaw, back, min(STATIC_MARGIN_M, _clearance_at(axle, yaw))):
                pres.append(pre)
        # Round everyone first; then round pallets and stopped forklifts only (people move, and
        # it stops for them anyway); then pallets only; then nothing but racks and walls.
        tries = [(avoid, pallets + still + others), ((), pallets + still), ((), pallets), ((), [])]
        for av, so in tries:
            for pre in pres:
                route = forklift_path.plan((px, py), f.yaw, pre, yaw, av, solids=so)
                if route is not None:
                    return [*route, pre]
        self.fallback_routes += 1
        return None

    def _solids(self, f: _Forklift) -> tuple[list, list, list]:
        """What the whole forklift must keep clear of when planning, turning included, as
        ``(Box, gap)`` pairs in three groups: pallets on the floor (the one it is going for too,
        but not one on its forks or just set down); forklifts standing still; and people and
        robots nearby, at their stop distances."""
        pg = PALLET_GAP_M
        pallets = [(Box(x, y, self.pallets[pid]["yaw"], PALLET_SIZE["length"] / 2, PALLET_SIZE["width"] / 2), pg)
                   for pid, x, y in self._pallets_in_way(f)]
        # The pallet it's going for is solid too, until the last straight run in with the forks.
        mine = self.pallets.get(f.pallet) if f.pallet else None
        if mine and mine["state"] == "ready":
            pallets.append((Box(mine["x"], mine["y"], mine["yaw"], PALLET_SIZE["length"] / 2, PALLET_SIZE["width"] / 2), pg))
        still = [(o.box, FORKLIFT_GAP_M) for o in self.forklifts if o is not f and
                 (math.hypot(o.vx, o.vy) < 0.05 or o.phase in ("lifting", "lowering", "holding", "idle"))]
        others = [(Box(x, y, 0.0, 0.0, 0.0), (PERSON_STOP_M if kind == "person" else ROBOT_STOP_M) + 0.1)
                  for kind, _, x, y in self._others() if math.hypot(x - f.x, y - f.y) < 8.0]
        return pallets, still, others

    def _stage(self, axle: tuple[float, float], u: tuple[float, float]) -> Optional[tuple[float, float]]:
        """The nearest point straight back from ``axle`` (against direction ``u``) where the
        forklift can turn all the way round without touching a rack or wall, and from which it
        can drive straight in."""
        key = (round(axle[0], 2), round(axle[1], 2), round(u[0], 3), round(u[1], 3))
        if key in self._stages:
            return self._stages[key]
        yaw = math.atan2(u[1], u[0])
        end = _clearance_at(axle, yaw)
        found = None
        k = 0
        while k * 0.25 <= STAGE_MAX_M:
            st = (axle[0] - u[0] * k * 0.25, axle[1] - u[1] * k * 0.25)
            if _turn_clear(st, yaw, yaw + 2 * math.pi, STATIC_MARGIN_M) and \
                    _line_clear(st, yaw, k * 0.25, min(STATIC_MARGIN_M, end)):
                found = st
                break
            k += 1
        self._stages[key] = found
        return found

    def _back_out(self, f: _Forklift, least: float) -> float:
        """How far to back straight out of a rack face or dock lane: to where it lined up on
        the way in, where there is room to turn."""
        if f.stage is None:
            return least
        px, py = f.pivot
        return max(least, min(STAGE_MAX_M + 0.5, math.hypot(px - f.stage[0], py - f.stage[1])))

    def _three_point(self, f: _Forklift) -> bool:
        """A turn (or the forks, driving on) would touch a rack or wall: find a spot a little
        back or ahead along the current heading where the turn fits, toward the next waypoint
        or the one after it, and drive straight there first. False if there is none."""
        if not f.route:
            return False
        now = static_clearance(f.box)
        floor = min(STATIC_MARGIN_M, now)
        px, py = f.pivot
        c, s = math.cos(f.yaw), math.sin(f.yaw)
        shifts = sorted((k * 0.25 * sign for k in range(0, int(TURN_SHIFT_MAX_M / 0.25) + 1) for sign in (-1, 1)),
                        key=lambda v: (abs(v), v > 0))
        for k in range(min(2, len(f.route))):
            wx, wy = f.route[k]
            for sh in dict.fromkeys(shifts):
                if not _line_clear((px, py), f.yaw, sh, floor):
                    continue
                st = (px + c * sh, py + s * sh)
                dist = math.hypot(wx - st[0], wy - st[1])
                if dist < 0.05:
                    continue
                b = math.atan2(wy - st[1], wx - st[0])
                err = (b - f.yaw + math.pi) % (2 * math.pi) - math.pi
                start = _clearance_at(st, f.yaw)
                if not _turn_clear(st, f.yaw, f.yaw + err, min(STATIC_MARGIN_M, start)):
                    continue
                if not _line_clear(st, b, dist, min(STATIC_MARGIN_M, _clearance_at(st, b))):
                    continue
                if sh == 0 and k == 0:
                    continue          # that's the move that was just refused
                f.route = f.route[k:]
                if sh != 0:
                    f.reverse_m, f.reverse_dir, f.keep_route, f.aside = abs(sh), (1 if sh > 0 else -1), True, False
                return True
        return False

    def _assign(self, f: _Forklift, avoid_face: Optional[str] = None) -> None:
        if avoid_face and f.pallet and self.pallets.get(f.pallet, {}).get("state") == "ready":
            f.pallet = None     # can't reach it: leave it where it stands for the next forklift
        taken = {o.pick[0] for o in self.forklifts
                 if o is not f and o.pick and o.phase in ("to_pick", "lifting", "holding")}
        claimed = {o.pallet for o in self.forklifts if o is not f and o.pallet}
        faces = {p[0]: p for p in PICK_FACES}
        # A pallet left waiting at a rack face goes first, oldest first.
        waiting = sorted((p["since"], pid) for pid, p in self.pallets.items()
                         if p["state"] == "ready" and pid not in claimed and p.get("face") in faces
                         and p["face"] != avoid_face and p["face"] not in taken)
        if waiting:
            pid = waiting[0][1]
            f.pick, f.pallet = faces[self.pallets[pid]["face"]], pid
        else:
            stocked = {p.get("face") for p in self.pallets.values() if p["state"] == "ready"}
            # A new pallet never appears under another forklift (or a person or robot) passing
            # by, nor on a face that already has one waiting.
            occupied = lambda p: any(o.box.dist(p[1], p[2]) < 1.0 for o in self.forklifts if o is not f) or \
                any(math.hypot(x - p[1], y - p[2]) < 0.9 for _, _, x, y in self._others())
            ok = lambda p: p[0] not in taken and p[0] != avoid_face and p[0] not in stocked
            free = [p for p in PICK_FACES if ok(p) and not occupied(p)] or [p for p in PICK_FACES if ok(p)] or \
                [p for p in PICK_FACES if p[0] not in taken and p[0] not in stocked] or PICK_FACES
            f.pick = self.rng.choice(free)
            f.pallet = self._new_pallet(f.pick[1], f.pick[2], "ready")
            self.pallets[f.pallet]["face"] = f.pick[0]
        _, px, py, sx, sy = f.pick
        f.route = self._approach(f, (px + sx * FORK_REACH, py + sy * FORK_REACH), (px, py))
        f.phase = "to_pick"

    def _free_lane(self, f: _Forklift, exclude: Optional[str] = None) -> Optional[tuple[str, float, float]]:
        busy = {o.lane[0] for o in self.forklifts if o is not f and o.lane and o.phase in ("to_dock", "lowering")}
        busy |= {p["lane"] for p in self.pallets.values() if p["state"] == "delivered"}
        busy |= {exclude} if exclude else set()
        free = [lane for lane in DOCK_LANES if lane[0] not in busy]
        return self.rng.choice(free) if free else None

    def _others(self) -> list[tuple[str, str, float, float]]:
        """People and robots on the floor: (kind, id, x, y)."""
        return [("person", pid, x, y) for pid, x, y in self.people] + \
               [("robot", rid, x, y) for rid, x, y in self.robots]

    def _speed(self, f: _Forklift) -> float:
        box = f.box
        if any(box.dist(x, y) < SLOW_NEAR_M for _, _, x, y in self._others()):
            return CREEP_MPS
        if any(o is not f and box.overlaps(o.box, SLOW_NEAR_M / 2) for o in self.forklifts):
            return CREEP_MPS
        return FORKLIFT_SPEED

    def _blocker(self, f: _Forklift, before: Box) -> Optional[str]:
        """What the move from ``before`` to the forklift's current pose would hit, if anything.
        Inside a stop zone only moves that open up distance are allowed: no sliding past people."""
        after = f.box
        if not f.force_static:
            ca = static_clearance(after)
            if ca < STATIC_MARGIN_M and ca < static_clearance(before) - 1e-6:
                return "rack"
        for kind, oid, x, y in self._others():
            stop = PERSON_STOP_M if kind == "person" else ROBOT_STOP_M
            d = after.dist(x, y)
            if d < stop and d <= before.dist(x, y) + 1e-3:
                return f"{kind} {oid}"
        for pid, x, y in self._pallets_in_way(f):
            d = after.dist(x, y)
            if d < PALLET_SIZE["length"] / 2 + PALLET_GAP_M and d <= before.dist(x, y) + 1e-3:
                return f"pallet {pid}"
        for o in self.forklifts:
            if o is f:
                continue
            ob = o.box
            if not after.overlaps(ob, FORKLIFT_GAP_M):
                continue
            g = after.gap(ob)
            if g < FORKLIFT_GAP_M and g <= before.gap(ob) + 1e-3:
                return o.id
        return None

    def _obstacles_near(self, f: _Forklift, park: tuple[float, float]) -> list[tuple[float, float, float, float]]:
        """Everyone within a few metres, as rectangles to route around: padded generously, or
        less when that would fence off ``park`` (whoever stands right there will move)."""
        # Pads are from the obstacle to the forklift's centre line: half its width plus the stop
        # distance for a person, half its width plus the gap for another forklift.
        boxes = [(Box(x, y, 0.0, 0.0, 0.0), PERSON_DETOUR_PADS) for _, _, x, y in self._others()
                 if math.hypot(x - f.x, y - f.y) < DETOUR_NEAR_M]
        boxes += [(o.box, FORKLIFT_DETOUR_PADS) for o in self.forklifts
                  if o is not f and math.hypot(o.x - f.x, o.y - f.y) < DETOUR_NEAR_M]
        rects = []
        for b, pads in boxes:
            for pad in pads:
                r = b.bounds(pad)
                if not (r[0] <= park[0] <= r[2] and r[1] <= park[1] <= r[3]):
                    rects.append(r)
                    break
        return rects

    def _should_detour(self, f: _Forklift) -> bool:
        """Go around whatever is in the way, except a forklift that is still moving (it will
        clear the way) and, when two forklifts block each other, only the higher id goes round."""
        o = next((o for o in self.forklifts if o.id == f.blocked_by), None)
        if o is None:
            return True
        if o.blocked_by == f.id:
            # Higher id gives way; if it's boxed in and nothing has moved for a while, swap.
            return (f.id > o.id) != (int(self.deadlock_s // SWAP_AFTER_S) % 2 == 1)
        return not (o.phase in ("to_pick", "to_dock") and o.blocked_s == 0.0 and not o.dock_wait)

    def _detour(self, f: _Forklift) -> None:
        if f.target is None or self.t - f.detour_at < 3.0:
            return
        park, face = f.target
        rects = self._obstacles_near(f, park)
        if (f.blocked_by or "").startswith("pallet"):
            rects = [*rects, *self._pallet_rects(f, park)]   # a pallet in the aisle: take another
        if rects:
            f.detour_at = self.t
            f.route = self._approach(f, park, face, avoid=rects)

    def _replan(self, f: _Forklift) -> None:
        if f.target is not None:
            park, face = f.target
            f.detour_at = self.t
            f.route = self._approach(f, park, face, avoid=self._obstacles_near(f, park))

    def _pull_aside(self, f: _Forklift, o: _Forklift) -> bool:
        """Drive to a nearby clear spot well off ``o``'s remaining path. False if there is none."""
        from . import forklift_path
        from .pathing import _dist_to_segment, _point_blocked
        path = [[o.x, o.y], *[[x, y] for x, y in o.route]]
        w, h = float(WAREHOUSE["width_m"]), float(WAREHOUSE["height_m"])
        spots: list[tuple[float, tuple[float, float]]] = []
        for r in (1.5, 2.5, 3.5):
            for k in range(16):
                a = k * math.pi / 8
                px, py = f.x + math.cos(a) * r, f.y + math.sin(a) * r
                if not (1.0 <= px <= w - 1.0 and 1.0 <= py <= h - 1.0):
                    continue
                if any(_point_blocked(f.x + (px - f.x) * t / 6, f.y + (py - f.y) * t / 6) for t in range(1, 7)):
                    continue
                clear = (min(_dist_to_segment(px, py, path[i], path[i + 1]) for i in range(len(path) - 1))
                         if len(path) > 1 else math.hypot(px - o.x, py - o.y))
                if clear < 1.8 or any(math.hypot(px - x, py - y) < 1.5 for _, _, x, y in self._others()):
                    continue
                score = min(clear, 3.0) - 0.4 * r
                # Somewhere it can turn round again afterwards.
                if not all(forklift_path.pose_clear(px, py, k * math.pi / 12) for k in range(24)):
                    continue
                spots.append((score, (px, py)))
        px0, py0 = f.pivot
        for _, spot in sorted(spots, reverse=True)[:4]:
            route = forklift_path.plan((px0, py0), f.yaw, spot, None, solids=sum(self._solids(f), []))
            if route:
                f.route, f.aside, f.blocked_s = route, True, 0.0
                return True
        return False

    def _straight_step(self, f: _Forklift, sign: int, d: float) -> bool:
        """Move ``d`` metres straight back (-1) or ahead (+1) if nothing is in the way. Straight
        moves never swing the forks, so they're how a boxed-in forklift makes room."""
        before, saved = f.box, (f.x, f.y)
        c, s = math.cos(f.yaw), math.sin(f.yaw)
        f.x, f.y = f.x + sign * c * d, f.y + sign * s * d
        if self._blocker(f, before):
            f.x, f.y = saved
            return False
        return True

    def _make_room(self, f: _Forklift, ox: float, oy: float, yield_to: Optional[str] = None) -> bool:
        """Start driving straight away from (ox, oy): back up if it's in front, else pull
        forward; the other way if that one is blocked."""
        ahead = math.cos(f.yaw) * (ox - f.x) + math.sin(f.yaw) * (oy - f.y) > 0
        for sign in ((-1, 1) if ahead else (1, -1)):
            x, y = f.x, f.y
            if self._straight_step(f, sign, 0.05):
                f.x, f.y = x, y
                f.reverse_m, f.reverse_dir, f.yield_to, f.aside = REVERSE_M, sign, yield_to, False
                return True
        return False

    def _reverse(self, f: _Forklift, dt: float) -> None:
        """Drive straight (see ``_straight_step``), then pull aside or re-plan."""
        d = min(CREEP_MPS * dt, f.reverse_m)
        if self._straight_step(f, f.reverse_dir, d):
            f.reverse_m -= d
            f.blocked_by = None
            c, s = math.cos(f.yaw), math.sin(f.yaw)
            f.vx, f.vy = f.reverse_dir * c * CREEP_MPS, f.reverse_dir * s * CREEP_MPS
        else:
            f.reverse_m = 0.0
        if f.reverse_m <= 1e-6 and f.keep_route:
            f.reverse_m, f.reverse_dir, f.blocked_s, f.keep_route = 0.0, -1, 0.0, False
            return                      # lined up for the turn: carry on along the route
        if f.reverse_m <= 1e-6:
            f.reverse_m, f.reverse_dir, f.blocked_s = 0.0, -1, 0.0
            o = next((o for o in self.forklifts if o.id == f.yield_to), None)
            f.yield_to = None
            if o is None or f.box.gap(o.box) > 2.0 or not self._pull_aside(f, o):
                self._replan(f)

    def _redispatch(self, f: _Forklift) -> None:
        """Someone has been standing in the way too long: go for a different pick, or to a
        different dock lane, the way a dispatcher would rather than leave the forklift idle."""
        f.blocked_s, f.detour_at, f.job_blocked_s = 0.0, self.t, 0.0
        if f.phase == "to_pick" and f.pick:
            self._assign(f, avoid_face=f.pick[0])
        elif f.phase == "to_dock" and f.lane:
            lane = self._free_lane(f, exclude=f.lane[0])
            if lane is not None:
                f.lane = lane
                f.route = self._approach(f, (lane[1], lane[2] - FORK_REACH), (lane[1], lane[2]))

    @staticmethod
    def _in_dock(box: Box, pad: float = 0.0) -> bool:
        x0, y0, x1, y1 = DOCK_ZONE
        return box.overlaps(Box((x0 + x1) / 2, (y0 + y1) / 2, 0.0, (x1 - x0) / 2, (y1 - y0) / 2), pad)

    def _dock_busy(self, f: _Forklift) -> Optional[str]:
        """Another forklift working the dock: carrying to it, setting down, or not yet clear."""
        for o in self.forklifts:
            if o is not f and (o.phase in ("to_dock", "lowering") or self._in_dock(o.box, DOCK_CLEAR_M)):
                return o.id
        return None

    def _drive(self, f: _Forklift, dt: float) -> bool:
        """Drive along the route unless that would hit someone; True on arrival."""
        if f.reverse_m > 0:
            self._reverse(f, dt)
            return False
        if f.hold_s > 0:
            f.hold_s -= dt
            if f.hold_s <= 0:
                self._replan(f)
            return False
        before, saved = f.box, (f.x, f.y, f.yaw, list(f.route))
        arrived = f.drive(dt, self._speed(f))
        hit = self._blocker(f, before)

        f.force_static = False
        if hit is None:
            f.blocked_by, f.blocked_s, f.static_blocked_s = None, 0.0, 0.0
            if arrived and f.aside:
                f.aside, f.hold_s = False, GIVE_WAY_HOLD_S
                return False
            return arrived
        f.x, f.y, f.yaw, f.route = saved
        f.vx = f.vy = 0.0
        if hit == "rack":
            # A turn or the forks would touch a rack or wall. A driver makes it a three-point
            # turn; failing that, takes another route; and only as a last resort squeezes by.
            f.static_blocked_s += dt
            if self._three_point(f):
                f.static_blocked_s = 0.0
                return False
            if f.static_blocked_s >= 1.0 and self.t - f.detour_at >= 3.0:
                self._replan(f)
            if f.static_blocked_s >= 6.0:
                self.forced_moves += 1
                f.force_static, f.static_blocked_s = True, 0.0
            f.blocked_by = "rack"
            return False
        f.static_blocked_s = 0.0
        f.blocked_s += dt
        f.job_blocked_s += dt          # not reset by backing away: the job itself is stuck
        f.blocked_by = hit
        if f.blocked_s >= DETOUR_AFTER_S and self._should_detour(f):
            o = next((o for o in self.forklifts if o.id == hit), None)
            if o is None and (f.blocked_s >= REDISPATCH_AFTER_S or f.job_blocked_s >= REDISPATCH_AFTER_S):
                self._redispatch(f)
            elif o is None:
                # Someone inside the circle the forks sweep pins a forklift that needs to turn:
                # back away from them in a straight line, then route around.
                who = next(((x, y) for kind, oid, x, y in self._others() if f"{kind} {oid}" == hit), None) or \
                    next(((x, y) for pid, x, y in self._pallets_in_way(f) if f"pallet {pid}" == hit), None)
                if who and f.blocked_s >= GIVE_WAY_AFTER_S and self.t - f.detour_at >= 3.0:
                    f.detour_at = self.t
                    self._make_room(f, *who)
                else:
                    self._detour(f)
            elif f.blocked_s >= GIVE_WAY_AFTER_S:
                # Close up, any turn swings the forks into the other one: drive straight away
                # from it first, then pull aside off its path.
                if not self._make_room(f, o.x, o.y, o.id) and not self._pull_aside(f, o):
                    f.blocked_s = DETOUR_AFTER_S
            elif not f.aside:
                self._detour(f)
        return False

    def _step(self, f: _Forklift, dt: float) -> None:
        if f.phase == "idle":
            self._assign(f)
        elif f.phase == "to_pick":
            if self._drive(f, dt):
                f.phase, f.wait, f.job_blocked_s = "lifting", LIFT_S, 0.0
        elif f.phase in ("lifting", "holding"):
            f.wait -= dt
            if f.wait <= 0:
                self.pallets[f.pallet]["state"] = "carried"
                f.dock_wait = self._dock_busy(f) is not None
                f.lane = None if f.dock_wait else self._free_lane(f)
                if f.lane is None:
                    f.phase, f.wait = "holding", 1.0   # every lane full: wait for the truck to clear one
                else:
                    back = self._back_out(f, BACK_OUT_M[0])
                    f.route = self._approach(f, (f.lane[1], f.lane[2] - FORK_REACH), (f.lane[1], f.lane[2]))
                    f.phase, f.reverse_m = "to_dock", back
        elif f.phase == "to_dock":
            if self._drive(f, dt):
                f.phase, f.wait, f.job_blocked_s = "lowering", LIFT_S, 0.0
        elif f.phase == "lowering":
            f.wait -= dt
            if f.wait <= 0:
                p = self.pallets[f.pallet]
                p.update(state="delivered", since=self.t, lane=f.lane[0], x=f.lane[1], y=f.lane[2])
                f.last_drop = f.pallet
                f.pallet, f.lane, f.pick, f.target = None, None, None, None
                f.phase, f.reverse_m = "idle", self._back_out(f, BACK_OUT_M[1])
        self._carry(f)

    def _carry(self, f: _Forklift) -> None:
        """Keep a carried pallet on the forks wherever the forklift has moved."""
        if f.pallet and self.pallets[f.pallet]["state"] == "carried":
            p = self.pallets[f.pallet]
            p["x"], p["y"] = f.fork_tip
            p["yaw"] = f.yaw

    def _step_truck(self, dt: float) -> None:
        tr = self.truck
        tr.vy = 0.0
        if tr.phase == "away":
            tr.wait -= dt
            if tr.wait <= 0:
                tr.phase, tr.load, tr.docked_s = "arriving", 0, 0.0
                tr.y = TRUCK_DOCKED_Y + TRUCK_APPROACH_M
        elif tr.phase == "arriving":
            tr.y = max(TRUCK_DOCKED_Y, tr.y - TRUCK_SPEED * dt)
            tr.vy = -TRUCK_SPEED
            if tr.y <= TRUCK_DOCKED_Y:
                tr.phase, tr.wait = "loading", TRUCK_LOAD_S
        elif tr.phase == "loading":
            tr.docked_s += dt
            if tr.loading:
                p = self.pallets[tr.loading]
                tx, ty = DOCK_DOOR_X, WAREHOUSE["height_m"] + 0.4
                dx, dy = tx - p["x"], ty - p["y"]
                d = math.hypot(dx, dy)
                step = d / max(tr.wait, dt) * dt
                tr.wait -= dt
                if tr.wait <= 0 or d <= step:
                    del self.pallets[tr.loading]
                    tr.loading = None
                    tr.load += 1
                    self.shipped += 1
                else:
                    p["x"], p["y"] = p["x"] + dx / d * step, p["y"] + dy / d * step
                return
            waiting = sorted((p["since"], pid) for pid, p in self.pallets.items() if p["state"] == "delivered")
            if waiting and tr.load < TRUCK_CAPACITY:
                tr.loading = waiting[0][1]
                self.pallets[tr.loading]["state"] = "loading"
                tr.wait = TRUCK_LOAD_S
            elif tr.load >= TRUCK_CAPACITY or (tr.docked_s >= TRUCK_MAX_WAIT_S and tr.load > 0):
                tr.phase = "leaving"
        elif tr.phase == "leaving":
            tr.y += TRUCK_SPEED * dt
            tr.vy = TRUCK_SPEED
            if tr.y >= TRUCK_DOCKED_Y + TRUCK_APPROACH_M:
                self.trucks_loaded += 1
                tr.phase, tr.wait = "away", self.rng.uniform(*TRUCK_GAP_S)

    def _step_cart(self, dt: float) -> None:
        """The cart runs the back aisle and stops for anyone in front of it."""
        ahead_x = self.cart_x + self.cart_dir * 0.9
        blocked = any(abs(x - ahead_x) < 0.7 and abs(y - CART_Y) < 0.9 for _, _, x, y in self._others()) or \
            any(f.box.dist(ahead_x, CART_Y) < 0.6 for f in self.forklifts)
        self.cart_v = 0.0 if blocked else CART_SPEED * self.cart_dir
        self.cart_x += self.cart_v * dt
        if not CART_X[0] <= self.cart_x <= CART_X[1]:
            self.cart_x = min(max(self.cart_x, CART_X[0]), CART_X[1])
            self.cart_dir = -self.cart_dir

    def horns(self) -> dict[str, Box]:
        """People a stopped forklift is waiting on, with its footprint: the sim's horn, so the
        crowd steps aside instead of standing in a forklift's way forever."""
        horns: dict[str, Box] = {}
        for f in self.forklifts:
            if f.blocked_by and f.blocked_s >= 1.0:
                box = f.box
                horns.update({pid: box for pid, x, y in self.people if box.dist(x, y) < HORN_M})
        return horns

    def batch(self, dt: float, people: Sequence[tuple[str, float, float]] = (),
              robots: Sequence[tuple[str, float, float]] = ()) -> ObjectsIn:
        """Advance ``dt`` seconds. ``people`` and ``robots`` are ``(id, x, y)`` of everyone else
        on the floor, so forklifts and the cart can keep clear of them."""
        self.people, self.robots = list(people), list(robots)
        self.t += dt
        steps = max(1, math.ceil(dt / 0.25))
        for _ in range(steps):
            for f in self.forklifts:
                self._step(f, dt / steps)
            self._step_truck(dt / steps)
            self._step_cart(dt / steps)
            a, b = self.forklifts[0], self.forklifts[1]
            stuck = a.blocked_by == b.id and b.blocked_by == a.id
            self.deadlock_s = self.deadlock_s + dt / steps if stuck else 0.0

        objects: list[dict] = []
        for f in self.forklifts:
            objects.append({"id": f.id, "label": "forklift", "x": f.x, "y": f.y, "yaw": f.yaw,
                            "vx": f.vx, "vy": f.vy, "size": FORKLIFT_SIZE, "confidence": 0.93,
                            "activity": f.activity})
        tr = self.truck
        if tr.phase != "away":
            objects.append({"id": "truck-1", "label": "truck", "x": DOCK_DOOR_X, "y": tr.y,
                            "yaw": math.pi / 2, "vy": tr.vy, "size": TRAILER_SIZE, "confidence": 0.9,
                            "activity": tr.activity})
        for pid, p in self.pallets.items():
            activity = {"ready": "Ready for pickup", "carried": "On the forks",
                        "delivered": "Delivered, waiting for the truck",
                        "loading": "Going onto the truck"}[p["state"]]
            objects.append({"id": pid, "label": "pallet", "x": p["x"], "y": p["y"], "yaw": p["yaw"],
                            "size": PALLET_SIZE, "confidence": 0.97, "activity": activity})
        objects.append({"id": "cart-1", "label": "cart", "x": self.cart_x, "y": CART_Y,
                        "yaw": 0.0 if self.cart_dir > 0 else math.pi, "vx": self.cart_v,
                        "size": {"length": 1.0, "width": 0.6, "height": 1.0}, "confidence": 0.88,
                        "activity": "Moving parts along the back aisle" if self.cart_v else "Stopped: someone is in the way"})
        return ObjectsIn(source="sim", replace=True, objects=objects)


sim_objects = SimObjects()
