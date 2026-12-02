"""Route planning for forklifts: where they can drive, and where they can turn.

The robot planner (``pathing``) treats a robot as a small disc that can turn anywhere. A
counterbalance forklift is a 2.25 m rectangle (body, forks and load) that turns about its front
axle, so the tail swings out about 1.3 m. An aisle it can drive straight down may be far too
narrow to turn in. This planner searches over position *and* heading on a 0.25 m grid:

* drive forward or back one cell, if the whole footprint stays clear of racks and walls there;
* turn 45 degrees in place, if the footprint stays clear all the way round (checked every 15).

So every route it returns can be driven as planned: it only turns where there is room, drives
straight into narrow aisles and backs straight out, the way a driver would. Keep-out zones,
obstacles the cameras see, and one-off rectangles to avoid (a person, another forklift) block
cells for the front axle.

Waypoints are ``Wp`` tuples ``(x, y)`` for the front axle. ``rev`` marks a leg driven in
reverse; a waypoint with ``yaw`` set is a turn in place to that heading, in direction ``spin``.
"""
from __future__ import annotations

import heapq
import math
from typing import Optional, Sequence

from .config import WAREHOUSE

CELL = 0.25
_W, _H = float(WAREHOUSE["width_m"]), float(WAREHOUSE["height_m"])
_COLS, _ROWS = int(math.ceil(_W / CELL)), int(math.ceil(_H / CELL))
_DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]   # heading k * 45°
TURN_COST_M = 0.9       # 45 degrees in place takes about as long as driving 0.9 m
REVERSE_COST = 1.6      # drivers prefer forwards, but reverse out of tight spots
MAX_EXPAND = 40_000
stats = {"expanded": 0}   # states the last plan() looked at (for budgeting and the soak)

Rect = tuple[float, float, float, float]


class Wp(tuple):
    """A waypoint for the front axle; see the module docstring."""
    rev: bool = False
    yaw: Optional[float] = None
    spin: int = 0

    @staticmethod
    def at(x: float, y: float, rev: bool = False, yaw: Optional[float] = None, spin: int = 0) -> "Wp":
        w = Wp((x, y))
        w.rev, w.yaw, w.spin = rev, yaw, spin
        return w


_clear: Optional[bytearray] = None     # [cell * 24 + k]: footprint clear at heading k * 15°


def _center(ci: int, cj: int) -> tuple[float, float]:
    return (ci + 0.5) * CELL, (cj + 0.5) * CELL


def _cell(x: float, y: float) -> tuple[int, int]:
    return min(max(int(x / CELL), 0), _COLS - 1), min(max(int(y / CELL), 0), _ROWS - 1)


def _table() -> bytearray:
    """Which (cell, heading) poses keep the footprint clear of racks and walls. Built once."""
    global _clear
    if _clear is not None:
        return _clear
    from .objects import STATIC_MARGIN_M, _RACK_BOXES, _clearance_at, FORKLIFT_SIZE, PIVOT_M
    reach = math.hypot(FORKLIFT_SIZE["length"] / 2 + PIVOT_M, FORKLIFT_SIZE["width"] / 2) + STATIC_MARGIN_M + 0.05
    t = bytearray(_COLS * _ROWS * 24)
    for ci in range(_COLS):
        for cj in range(_ROWS):
            x, y = _center(ci, cj)
            base = (ci * _ROWS + cj) * 24
            near = min(x, y, _W - x, _H - y)
            for r in _RACK_BOXES:
                near = min(near, math.hypot(max(abs(x - r.cx) - r.hl, 0.0), max(abs(y - r.cy) - r.hw, 0.0)))
            if near >= reach:
                t[base:base + 24] = b"\x01" * 24
                continue
            if near <= 0.0:
                continue
            for k in range(24):
                t[base + k] = _clearance_at((x, y), k * math.pi / 12) >= STATIC_MARGIN_M
    _clear = t
    return t


def pose_clear(x: float, y: float, yaw: float) -> bool:
    ci, cj = _cell(x, y)
    k = round(yaw / (math.pi / 12)) % 24
    return bool(_table()[(ci * _ROWS + cj) * 24 + k])


def _blocked_cells(avoid: Sequence[Rect], polys, seen: frozenset) -> set[int]:
    from .zones import point_in_polygon
    out: set[int] = set()
    for x0, y0, x1, y1 in avoid:
        i0, j0 = _cell(x0, y0)
        i1, j1 = _cell(x1, y1)
        for ci in range(i0, i1 + 1):
            for cj in range(j0, j1 + 1):
                cx, cy = _center(ci, cj)
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    out.add(ci * _ROWS + cj)
    for ci, cj in seen:
        out.add(ci * _ROWS + cj)
    for poly in polys:
        xs, ys = [p[0] for p in poly], [p[1] for p in poly]
        i0, j0 = _cell(min(xs), min(ys))
        i1, j1 = _cell(max(xs), max(ys))
        for ci in range(i0, i1 + 1):
            for cj in range(j0, j1 + 1):
                if point_in_polygon(*_center(ci, cj), poly):
                    out.add(ci * _ROWS + cj)
    return out


def plan(start: tuple[float, float], start_yaw: float, goal: tuple[float, float], goal_yaw: Optional[float],
         avoid: Sequence[Rect] = (), solids: Sequence = (), max_expand: int = MAX_EXPAND) -> Optional[list[Wp]]:
    """Front-axle waypoints from ``start`` (heading ``start_yaw``) to ``goal``, arriving with
    heading ``goal_yaw`` (a multiple of 45 degrees, or None for any). ``solids`` are
    ``(objects.Box, gap)`` pairs the whole forklift keeps ``gap`` from, turning included: a
    pallet, a stopped forklift, a person (a box of size zero). None if there is no way through."""
    from .objects import STATIC_MARGIN_M, _box_from_axle, _line_clear, _turn_clear
    from .pathing import _camera_cells, _keepout_polys
    t = _table()
    _, _, seen = _camera_cells()
    blocked = _blocked_cells(avoid, _keepout_polys(None), seen)
    sc, gc = _cell(*start), _cell(*goal)
    s_id, g_id = sc[0] * _ROWS + sc[1], gc[0] * _ROWS + gc[1]
    blocked.discard(s_id)
    gh = None if goal_yaw is None else round(goal_yaw / (math.pi / 4)) % 8
    if g_id in blocked or (gh is not None and not t[g_id * 24 + gh * 3]):
        return None
    gx, gy = _center(*gc)
    reach = 1.6
    solid_ok_cache: dict[int, bool] = {}

    def solid_ok(cid: int, k: int) -> bool:
        if not solids:
            return True
        key = cid * 24 + k
        v = solid_ok_cache.get(key)
        if v is None:
            x, y = _center(*divmod(cid, _ROWS))
            near = [(b, g) for b, g in solids if math.hypot(b.cx - x, b.cy - y) < reach + g + b.hl + b.hw]
            v = True
            if near:
                box = _box_from_axle((x, y), k * math.pi / 12)
                v = all(box.gap(b) >= g for b, g in near)
            solid_ok_cache[key] = v
        return v

    def pose_ok_exact(axle, yaw) -> bool:
        if not solids:
            return True
        box = _box_from_axle(axle, yaw)
        return all(box.gap(b) >= g - 1e-6 for b, g in solids)

    def turn_ok_exact(axle, y0, y1) -> bool:
        n = max(1, int(math.ceil(abs(y1 - y0) / math.radians(5))))
        return _turn_clear(axle, y0, y1, STATIC_MARGIN_M) and all(
            pose_ok_exact(axle, y0 + (y1 - y0) * i / n) for i in range(n + 1))

    def h(cid: int) -> float:
        x, y = _center(cid // _ROWS, cid % _ROWS)
        return math.hypot(x - gx, y - gy)

    # Somebody or something standing on the goal: no route, and no need to search the whole
    # floor to find that out.
    if gh is not None and not solid_ok(g_id, gh * 3):
        stats["expanded"] = 0
        return None

    # Where the forklift can start from: squared up to a 45-degree heading where it stands, or
    # after a short straight move forward or back if it can't turn right here.
    starts: dict[int, tuple[float, list[Wp]]] = {}

    def squares(axle, yaw, cost0, prefix):
        q = yaw / (math.pi / 4)
        found = False
        for hd in dict.fromkeys((round(q), math.floor(q), math.ceil(q))):
            target = hd * math.pi / 4
            diff = (target - yaw + math.pi) % (2 * math.pi) - math.pi
            cid = _cell(*axle)
            cid = cid[0] * _ROWS + cid[1]
            if cid in blocked and cid != s_id:
                continue
            if abs(diff) < math.radians(3):
                cost, pre = cost0, prefix
            elif turn_ok_exact(axle, yaw, yaw + diff):
                cost = cost0 + abs(diff) / (math.pi / 4) * TURN_COST_M
                pre = [*prefix, Wp.at(*axle, yaw=target, spin=1 if diff > 0 else -1)]
            else:
                continue
            st = cid * 8 + hd % 8
            if st not in starts or starts[st][0] > cost:
                starts[st] = (cost, pre)
                found = True
        return found

    if not squares(start, start_yaw, 0.0, []):
        c, s_ = math.cos(start_yaw), math.sin(start_yaw)
        for k in range(1, 13):
            for sign in (-1, 1):
                d = sign * k * 0.25
                if not _line_clear(start, start_yaw, d, STATIC_MARGIN_M):
                    continue
                p = (start[0] + c * d, start[1] + s_ * d)
                if not pose_ok_exact(p, start_yaw):
                    continue
                squares(p, start_yaw, abs(d) * (REVERSE_COST if d < 0 else 1.0), [Wp.at(*p, rev=d < 0)])
            if starts:
                break
    if not starts:
        return None

    dist: dict[int, float] = {}
    came: dict[int, tuple[int, int]] = {}       # state → (previous state, move: 0 fwd, 1 rev, 2/3 turn)
    heap = []
    for st, (cost, _) in starts.items():
        dist[st] = cost
        heapq.heappush(heap, (cost + h(st // 8), cost, st))
    n, end = 0, None
    while heap:
        _, d, st = heapq.heappop(heap)
        if d > dist.get(st, math.inf) + 1e-9:
            continue
        cid, hd = divmod(st, 8)
        if cid == g_id and (gh is None or hd == gh):
            end = st
            break
        n += 1
        if n > max_expand:
            stats["expanded"] = n
            return None
        ci, cj = divmod(cid, _ROWS)
        dx, dy = _DIRS[hd]
        step = CELL * (1.4142135623730951 if dx and dy else 1.0)
        moves = []
        for sign, kind, cost in ((1, 0, step), (-1, 1, step * REVERSE_COST)):
            ni, nj = ci + sign * dx, cj + sign * dy
            if 0 <= ni < _COLS and 0 <= nj < _ROWS:
                nid = ni * _ROWS + nj
                if t[nid * 24 + hd * 3] and nid not in blocked and solid_ok(nid, hd * 3):
                    moves.append((nid * 8 + hd, kind, cost))
        base = cid * 24
        for sp in (1, -1):
            k0 = hd * 3
            if all(t[base + (k0 + sp * i) % 24] and solid_ok(cid, (k0 + sp * i) % 24) for i in range(4)):
                moves.append((cid * 8 + (hd + sp) % 8, 2 if sp > 0 else 3, TURN_COST_M))
        for nst, kind, cost in moves:
            nd = d + cost
            if nd < dist.get(nst, math.inf) - 1e-9:
                dist[nst] = nd
                came[nst] = (st, kind)
                heapq.heappush(heap, (nd + h(nst // 8), nd, nst))
    stats["expanded"] = n
    if end is None:
        return None
    # Walk back, then turn the moves into legs: straight runs and turns in place.
    seq: list[tuple[int, int]] = []
    st = end
    while st not in starts or st in came and dist[st] != starts[st][0]:
        prev, kind = came[st]
        seq.append((st, kind))
        st = prev
    seq.reverse()
    out: list[Wp] = list(starts[st][1])
    i = 0
    while i < len(seq):
        st, kind = seq[i]
        while i + 1 < len(seq) and seq[i + 1][1] == kind:
            i += 1
            st = seq[i][0]
        x, y = _center(*divmod(st // 8, _ROWS))
        if kind >= 2:
            out.append(Wp.at(x, y, yaw=(st % 8) * math.pi / 4, spin=1 if kind == 2 else -1))
        else:
            out.append(Wp.at(x, y, rev=(kind == 1)))
        i += 1
    return out
