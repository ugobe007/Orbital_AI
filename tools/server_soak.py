"""Whole-server soak: the real app, its background loops and plugins, on a virtual clock.

    ORBITAL_PLUGINS=pingcast_sim python3 tools/server_soak.py [hours] [seed]

Every ``asyncio.sleep`` jumps a virtual clock instead of waiting, and ``time.time`` /
``time.monotonic`` read it, so hours of floor time run in minutes with the code unchanged: the
simulator, the orchestrator, the demo rig and any plugin loops (Pingcast's 100 Hz loop). A
scripted visitor presses buttons through the real HTTP API, and a dashboard socket receives
every broadcast so the message building runs too.

It reports, per simulated hour: memory (RSS), how long each background loop's tick takes (wall
time, median and worst), every list / dict / set / deque reachable from the app's modules that
keeps growing, background tasks that died, HTTP errors, and broken invariants (a robot or person
inside a rack, a forklift touching a rack, a loop that stopped ticking).
"""
from __future__ import annotations

import asyncio
import collections
import gc
import heapq
import itertools
import json
import math
import os
import random
import statistics
import sys
import time
from typing import Any

sys.path.insert(0, ".")

# ── virtual clock ──────────────────────────────────────────────────────────────────────────────
_REAL_SLEEP = asyncio.sleep
_real_perf = time.perf_counter


class Clock:
    def __init__(self) -> None:
        self.v = time.time()
        self.mono0 = time.monotonic()
        self.t0 = self.v


clock = Clock()
_waiters: list = []
_seq = itertools.count()
# How long the event loop runs one piece of code without a break: everything else on the server
# (other loops, websockets, requests) waits that long. Keyed by the coroutine that ran.
class Slices:
    """Count, worst and a fixed-size random sample of slice times: enough for medians and
    99th percentiles without the harness itself growing by millions of floats an hour."""
    KEEP = 4000

    def __init__(self) -> None:
        self.n, self.worst, self.sample = 0, 0.0, []

    def append(self, dt: float) -> None:
        self.n += 1
        self.worst = max(self.worst, dt)
        if len(self.sample) < self.KEEP:
            self.sample.append(dt)
        else:
            i = random.randrange(self.n)
            if i < self.KEEP:
                self.sample[i] = dt


loop_wall: dict[str, Slices] = collections.defaultdict(Slices)
_orig_handle_run = asyncio.events.Handle._run


def _timed_run(self) -> None:          # type: ignore[no-untyped-def]
    t = _real_perf()
    _orig_handle_run(self)
    dt = _real_perf() - t
    cb = self._callback
    task = getattr(cb, "__self__", None)
    if isinstance(task, asyncio.Task):
        c = task.get_coro()
        name = getattr(c, "__qualname__", None) or task.get_name()
        if name == "TaskHandle._run_coro":
            name = "http request"
    else:
        name = getattr(cb, "__qualname__", None) or "callback"
    loop_wall[name].append(dt)


asyncio.events.Handle._run = _timed_run   # type: ignore[method-assign]


async def fake_sleep(delay: float, result: Any = None) -> Any:
    if delay <= 0:
        await _REAL_SLEEP(0)
    else:
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(_waiters, (clock.v + delay, next(_seq), fut))
        await fut
    return result


time.time = lambda: clock.v                                     # type: ignore[assignment]
time.monotonic = lambda: clock.mono0 + (clock.v - clock.t0)     # type: ignore[assignment]
asyncio.sleep = fake_sleep                                       # type: ignore[assignment]

# Import the app only now, so every module sees the virtual clock.
import httpx  # noqa: E402

from orbital_cloud.config import WAREHOUSE  # noqa: E402
from orbital_cloud.events import hub  # noqa: E402
from orbital_cloud.main import app  # noqa: E402


class FakeSocket:
    """A dashboard that reads everything: counts messages and bytes."""

    def __init__(self) -> None:
        self.messages = 0
        self.bytes = 0
        self.kinds: collections.Counter = collections.Counter()
        self.kind_bytes: collections.Counter = collections.Counter()
        self.kind_count: collections.Counter = collections.Counter()

    async def send_text(self, text: str) -> None:
        self.messages += 1
        self.bytes += len(text)
        k = text[9:text.index('"', 9)] if text.startswith('{"type":"') else "?"
        self.kind_bytes[k] += len(text)
        self.kind_count[k] += 1
        if self.messages % 50 == 0:      # parse some, as a browser would, to catch bad JSON
            self.kinds[json.loads(text).get("type", "?")] += 1

    async def close(self) -> None:
        pass


def rss_mb() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


# ── finding containers that grow ───────────────────────────────────────────────────────────────
_SKIP_TYPES = (type, type(sys), type(len), type(lambda: 0))


def containers() -> dict[str, int]:
    """len() of every list/dict/set/deque reachable (3 levels) from module globals of the app
    and its plugins."""
    out: dict[str, int] = {}
    seen: set[int] = set()

    def visit(path: str, v: Any, depth: int) -> None:
        if id(v) in seen or isinstance(v, _SKIP_TYPES) or isinstance(v, (str, bytes, int, float, bool)):
            return
        seen.add(id(v))
        if isinstance(v, (list, dict, set, frozenset, collections.deque, collections.OrderedDict, bytearray)):
            out[path] = len(v)
            if depth < 3 and isinstance(v, dict) and len(v) < 50:
                for k, x in list(v.items())[:50]:
                    if isinstance(x, (list, dict, set, collections.deque)):
                        visit(f"{path}[{k!r}]", x, depth + 1)
            return
        d = getattr(v, "__dict__", None)
        if d is None or depth >= 3:
            return
        for k, x in list(d.items()):
            if not k.startswith("__"):
                visit(f"{path}.{k}", x, depth + 1)

    for name, mod in list(sys.modules.items()):
        if not (name.startswith("orbital_cloud") or name.startswith("pingcast_sim")) or mod is None:
            continue
        for k, v in list(vars(mod).items()):
            if not k.startswith("__"):
                visit(f"{name}.{k}", v, 0)
    return out


# ── invariants ─────────────────────────────────────────────────────────────────────────────────
RACKS = WAREHOUSE.get("racks", [])


def in_rack(x: float, y: float, inset: float = 0.05) -> bool:
    return any(r["x"] + inset < x < r["x"] + r["w"] - inset and r["y"] + inset < y < r["y"] + r["h"] - inset
               for r in RACKS)


def check_invariants(problems: collections.Counter, examples: dict) -> None:
    from orbital_cloud.store import store
    from orbital_cloud.workers import worker_store

    def bad(kind: str, detail: str) -> None:
        problems[kind] += 1
        examples.setdefault(kind, detail)

    for r in store.robots.values():
        p = r.pose_external
        if in_rack(p.x, p.y):
            bad("robot inside a rack", f"{r.id} at ({p.x:.2f},{p.y:.2f})")
        if not (-0.1 <= p.x <= WAREHOUSE["width_m"] + 0.1 and -0.1 <= p.y <= WAREHOUSE["height_m"] + 0.1):
            bad("robot off the floor", f"{r.id} at ({p.x:.2f},{p.y:.2f})")
        if any(math.isnan(v) for v in (p.x, p.y)):
            bad("robot pose NaN", r.id)
    for w in worker_store.list():
        if in_rack(w.pose.x, w.pose.y):
            bad("person inside a rack", f"{w.id} at ({w.pose.x:.2f},{w.pose.y:.2f})")
    try:
        from orbital_cloud.objects import sim_objects, static_clearance
        for f in sim_objects.forklifts:
            c = static_clearance(f.box)
            if c < 0:
                bad("forklift touching a rack or wall", f"{f.id} {c:.2f} m, {f.activity}")
    except ImportError:
        pass


# ── the visitor ────────────────────────────────────────────────────────────────────────────────
PINGCAST_ACTIONS = [
    ("post", "/api/pingcast/send", {"word": "STOP", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "RESUME", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "HOLD", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "SLOW", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "NORMAL", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "COME_HERE", "target": "nearest"}),
    ("post", "/api/pingcast/send", {"word": "GO_DOCK", "target": "all"}),
    ("post", "/api/pingcast/send", {"word": "REPORT_NOW", "target": "all"}),
    ("post", "/api/pingcast/repeaters", {"on": True}),
    ("post", "/api/pingcast/repeaters", {"on": False}),
    ("post", "/api/pingcast/beacons", {"on": False}),
    ("post", "/api/pingcast/beacons", {"on": True}),
    ("post", "/api/pingcast/handheld", {"x": 14.0, "y": 8.0}),
    ("post", "/api/pingcast/handheld", {"x": 4.0, "y": 1.0}),
    ("post", "/api/pingcast/wifi", {"up": False}),
    ("post", "/api/pingcast/wifi", {"up": True}),
    ("post", "/api/pingcast/physics", {"temp_c": 35.0, "noise_db": 80.0}),
    ("post", "/api/pingcast/physics", {"temp_c": 20.0, "noise_db": 60.0}),
    ("post", "/api/pingcast/attack", {"mode": "replay"}),
    ("post", "/api/pingcast/attack", {"mode": "jam"}),
    ("post", "/api/pingcast/attack", {"mode": "forge"}),
    ("get", "/api/pingcast/state", None),
    ("get", "/api/pingcast/traces", None),
    ("get", "/api/pingcast/report", None),
    ("get", "/api/pingcast/coverage", None),
]
CORE_ACTIONS = [
    ("get", "/health", None),
    ("get", "/api/dashboard/fleet", None),
    ("get", "/api/dashboard/tasks", None),
]


async def visitor(client: httpx.AsyncClient, rng: random.Random, errors: collections.Counter,
                  examples: dict, pingcast: bool) -> None:
    actions = CORE_ACTIONS + (PINGCAST_ACTIONS if pingcast else [])
    while True:
        await asyncio.sleep(rng.uniform(5, 30))
        verb, path, body = rng.choice(actions)
        if path == "/api/pingcast/attack" and body["mode"] == "forge":
            body = {"mode": rng.choice(["forge", "spoof", "replay"])}
        try:
            r = await (client.post(path, json=body) if verb == "post" else client.get(path))
            if r.status_code >= 500 or (r.status_code >= 400 and r.status_code not in (400, 401, 403, 404, 409, 429)):
                errors[f"{verb.upper()} {path} {r.status_code}"] += 1
                examples.setdefault(f"{verb.upper()} {path} {r.status_code}", r.text[:200])
            if path.endswith("/traces") and r.status_code == 200:
                calls = r.json()
                calls = calls.get("traces", calls) if isinstance(calls, dict) else calls
                if calls:
                    cid = calls[0].get("id") if isinstance(calls[0], dict) else calls[0]
                    t = await client.get(f"/api/pingcast/trace/{cid}")
                    if t.status_code >= 500:
                        errors[f"GET trace {t.status_code}"] += 1
        except Exception as exc:  # noqa: BLE001
            errors[f"{verb.upper()} {path} raised {type(exc).__name__}"] += 1
            examples.setdefault(f"{verb.upper()} {path} raised", repr(exc)[:300])


# ── the run ────────────────────────────────────────────────────────────────────────────────────
def growth(series: list[tuple[float, int]]) -> tuple[int, int, int, bool]:
    """(first-half value, end value, max, still rising over the last half)."""
    if len(series) < 4:
        return 0, 0, 0, False
    vals = [v for _, v in series]
    half = vals[len(vals) // 2:]
    rising = all(b >= a for a, b in zip(half, half[1:])) and half[-1] > half[0]
    return vals[len(vals) // 2], vals[-1], max(vals), rising


async def main(hours: float, seed: int) -> dict:
    rng = random.Random(seed)
    random.seed(seed)
    sock = FakeSocket()
    hub._clients.add(sock)   # noqa: SLF001 — a reading dashboard, so broadcasts are built
    problems: collections.Counter = collections.Counter()
    examples: dict = {}
    errors: collections.Counter = collections.Counter()
    pingcast = "pingcast_sim" in os.environ.get("ORBITAL_PLUGINS", "")
    samples: dict[str, list[tuple[float, int]]] = collections.defaultdict(list)
    rss: list[tuple[float, float]] = []
    hourly: list[dict] = []
    end = clock.v + hours * 3600
    t_wall = _real_perf()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://soak") as client:
            vis = asyncio.create_task(visitor(client, rng, errors, examples, pingcast), name="visitor")
            next_sample = clock.v + 60
            next_hour = clock.v + 3600
            while clock.v < end:
                for _ in range(4):
                    await _REAL_SLEEP(0)
                if not _waiters:
                    await _REAL_SLEEP(0)
                    continue
                wake, _, fut = heapq.heappop(_waiters)
                clock.v = max(clock.v, wake)
                if not fut.done():
                    fut.set_result(None)
                if clock.v >= next_sample:
                    next_sample += 300
                    check_invariants(problems, examples)
                    gc.collect()
                    rss.append((clock.v, rss_mb()))
                    for k, n in containers().items():
                        samples[k].append((clock.v, n))
                    dead = [t for t in asyncio.all_tasks() if t.done() and t is not vis]
                    for t in dead:
                        exc = t.exception() if not t.cancelled() else None
                        problems[f"task died: {t.get_name()}"] += 1
                        examples.setdefault(f"task died: {t.get_name()}", repr(exc))
                if clock.v >= next_hour:
                    next_hour += 3600
                    h = len(hourly) + 1
                    row = {"hour": h, "rss_mb": round(rss_mb(), 1), "wall_s": round(_real_perf() - t_wall, 1),
                           "ws_messages": sock.messages, "ws_mb": round(sock.bytes / 1e6, 1)}
                    for name, sl in list(loop_wall.items()):
                        if name.startswith("Task-") or (sl.n < 50 and sl.worst < 0.005) or not sl.sample:
                            continue
                        xs = sorted(sl.sample)
                        row[name] = {"slices": sl.n, "median_ms": round(statistics.median(xs) * 1000, 2),
                                     "p99_ms": round(xs[max(0, int(len(xs) * 0.99) - 1)] * 1000, 1),
                                     "max_ms": round(sl.worst * 1000, 1)}
                    hourly.append(row)
                    loop_wall.clear()      # this hour's slices are summarised; don't hold them
                    print(json.dumps(row), flush=True)
            vis.cancel()
    grown = []
    for k, s in samples.items():
        mid, last, top, rising = growth(s)
        if rising and last - mid >= 50 and last >= 1.3 * max(mid, 1):
            grown.append((k, mid, last))
    grown.sort(key=lambda g: g[2] - g[1], reverse=True)
    return {
        "hours": hours, "seed": seed, "pingcast": pingcast,
        "wall_minutes": round((_real_perf() - t_wall) / 60, 1),
        "rss_mb": {"start": round(rss[0][1], 1) if rss else None,
                   "middle": round(rss[len(rss) // 2][1], 1) if rss else None,
                   "end": round(rss[-1][1], 1) if rss else None},
        "still_growing": [{"what": k, "mid_run": m, "end": e} for k, m, e in grown[:15]],
        "problems": dict(problems), "problem_examples": examples,
        "http_errors": dict(errors),
        "ws": {"messages": sock.messages, "mb": round(sock.bytes / 1e6, 1), "sampled_types": dict(sock.kinds),
               "by_type": {k: {"msgs": sock.kind_count[k], "mb": round(b / 1e6, 1),
                               "kb_each": round(b / sock.kind_count[k] / 1e3, 1)}
                           for k, b in sock.kind_bytes.most_common()}},
    }


if __name__ == "__main__":
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 2.0
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    result = asyncio.run(main(hours, seed))
    print(json.dumps(result, indent=1))
