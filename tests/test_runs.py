"""Sprint K — recorded runs, Golden Run scoring, and dataset export."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from orbital_cloud import runs, simulator
from orbital_cloud.config import settings
from orbital_cloud.main import app
from orbital_cloud.models import RunIn
from orbital_cloud.runs import path_deviation, recorder, recoveries, run_store, score
from orbital_cloud.store import store
from scripts import export_dataset

client = TestClient(app)
FAC = settings.facility_id


def _samples(points, dt=0.5, halts=(), drift=0.02):
    """Straight-ish path through ``points`` with one sample per point; ``halts`` are sample
    indices where the robot is halted."""
    return [{"t": i * dt, "x": x, "y": y, "theta": 0.0, "ix": x + drift, "iy": y, "itheta": 0.0,
             "drift_m": drift, "speed_mps": 0.6, "state": "halted" if i in halts else "active"}
            for i, (x, y) in enumerate(points)]


LINE = [(2.0 + 0.5 * i, 5.0) for i in range(21)]   # 10 m east at y = 5


def _run(points=LINE, dt=0.5, halts=(), outcome="complete", task="Aisle AB → Dock", vendor="Unitree",
         robot="rbt-01"):
    samples = _samples(points, dt, halts)
    start = 1000.0
    return {"robot_id": robot, "vendor": vendor, "task_key": task, "started_at": start,
            "ended_at": start + samples[-1]["t"], "outcome": outcome, "samples": samples}


@pytest.fixture(autouse=True)
def _clean():
    run_store.clear()
    recorder.clear()
    yield
    run_store.clear()
    recorder.clear()


def test_scoring_pass_slow_deviated_unstable_failed():
    golden = run_store.add(RunIn(**_run()))
    assert score(RunIn(**_run()), golden).verdict == "pass"

    slow = score(RunIn(**_run(dt=0.7)), golden)
    assert slow.verdict == "slow" and slow.cycle_ratio == pytest.approx(1.4)
    assert "40% slower" in slow.reasons[0]

    detour = [(x, 5.0 + (1.2 if 8 <= i <= 12 else 0.0)) for i, (x, _) in enumerate(LINE)]
    dev = score(RunIn(**_run(points=detour)), golden)
    assert dev.verdict == "deviated" and dev.max_dev_m == pytest.approx(1.2, abs=0.01)

    shaky = score(RunIn(**_run(halts=(5, 6, 14))), golden)
    assert shaky.verdict == "unstable" and shaky.recoveries == 2

    assert score(RunIn(**_run(outcome="aborted")), golden).verdict == "aborted"
    assert score(RunIn(**_run(outcome="failed")), golden).verdict == "failed"
    assert score(RunIn(**_run()), None).verdict == "no_golden"


def test_deviation_catches_a_shortcut_too():
    golden = [RunIn(**_run(points=[(0, 0), (0, 4), (4, 4)])).samples][0]
    cut = RunIn(**_run(points=[(0, 0), (2, 2), (4, 4)])).samples
    _, worst = path_deviation(cut, golden)
    assert worst > 1.0


def test_recoveries_count_entries_into_halt():
    s = RunIn(**_run(halts=(2, 3, 4, 9))).samples
    assert recoveries(s) == 2


def test_first_clean_edge_run_becomes_golden_and_later_runs_are_scored():
    first = client.post(f"/api/v1/runs/{FAC}", json=_run(halts=(3,)))
    assert first.status_code == 201
    assert first.json()["golden"] is False                    # a run with a halt is not a reference
    assert first.json()["score"]["verdict"] == "no_golden"

    clean = client.post(f"/api/v1/runs/{FAC}", json=_run()).json()
    assert clean["golden"] is True and clean["score"]["verdict"] == "golden"

    slow = client.post(f"/api/v1/runs/{FAC}", json=_run(dt=0.8)).json()
    assert slow["score"]["verdict"] == "slow" and slow["score"]["golden_id"] == clean["id"]

    other_vendor = client.post(f"/api/v1/runs/{FAC}", json=_run(dt=0.8, vendor="AgiBot")).json()
    assert other_vendor["golden"] is True                     # goldens are per (vendor, task)

    listed = client.get("/api/dashboard/runs").json()
    assert [r["id"] for r in listed][:2] == [other_vendor["id"], slow["id"]]
    assert {r["vendor"] for r in client.get("/api/dashboard/runs/golden").json()} == {"Unitree", "AgiBot"}
    assert len(client.get("/api/dashboard/runs", params={"vendor": "AgiBot"}).json()) == 1


def test_operator_can_replace_the_golden_run():
    client.post(f"/api/v1/runs/{FAC}", json=_run())
    faster = client.post(f"/api/v1/runs/{FAC}", json=_run(dt=0.35)).json()
    assert faster["score"]["verdict"] == "pass"

    resp = client.post(f"/api/dashboard/runs/{faster['id']}/golden")
    assert resp.status_code == 200 and resp.json()["golden"] is True
    detail = client.get(f"/api/dashboard/runs/{faster['id']}").json()
    assert detail["golden"] is None and len(detail["run"]["samples"]) == 21

    original = client.get("/api/dashboard/runs").json()[-1]
    assert original["score"]["verdict"] == "slow"             # now judged against the faster golden

    aborted = client.post(f"/api/v1/runs/{FAC}", json=_run(outcome="aborted")).json()
    assert client.post(f"/api/dashboard/runs/{aborted['id']}/golden").status_code == 409
    assert client.post("/api/dashboard/runs/run-nope/golden").status_code == 404
    assert client.get("/api/dashboard/runs/run-nope").status_code == 404


def test_run_validation():
    bad = _run()
    bad["samples"] = bad["samples"][::-1]
    assert client.post(f"/api/v1/runs/{FAC}", json=bad).status_code == 422
    one = _run()
    one["samples"] = one["samples"][:1]
    assert client.post(f"/api/v1/runs/{FAC}", json=one).status_code == 422
    assert client.post("/api/v1/runs/bad id!", json=_run()).status_code == 422


def test_recent_runs_share_a_sample_budget(monkeypatch):
    monkeypatch.setattr(runs, "_MAX_TOTAL_SAMPLES", 50)
    ids = [run_store.add(RunIn(**_run(task=f"Leg {i}"))).id for i in range(5)]   # 21 samples each
    assert [r.id for r in run_store.list(limit=10)] == ids[:-3:-1]
    big = run_store.add(RunIn(**_run(points=LINE * 3)))                            # alone exceeds it
    assert [r.id for r in run_store.list(limit=10)] == [big.id]


def test_recorder_caps_a_run_left_open(monkeypatch):
    monkeypatch.setattr(runs, "_MAX_SAMPLES", 10)
    robot = next(iter(store.robots.values()))
    recorder.start(robot, "Aisle AB → Dock", now=0.0)
    for i in range(1, 100):
        recorder.sample(robot, now=i * 1.0)
    run = recorder.finish(robot, now=100.0)
    assert len(run.samples) == 10


def test_simulator_records_station_to_station_legs(monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    # This checks run recording and scoring. Robots giving way to each other (covered in
    # test_pathing) adds trip-to-trip variance that makes a 'pass' verdict a matter of luck in
    # 5 simulated minutes, so it is switched off here.
    monkeypatch.setattr(simulator, "_yield_to_robots", lambda robot, before: None)
    simulator.prime()

    async def go():
        for _ in range(1500):
            clock[0] += 0.2
            await simulator._tick(0.2)

    try:
        asyncio.run(go())
    finally:
        for robot in store.robots.values():
            robot.nav_queue = []
    runs = run_store.list(limit=500)
    assert len(runs) >= 20
    assert all(" → " in r.task_key and r.source == "sim" for r in runs)
    assert run_store.golden_runs()
    verdicts = {run_store.summary(r).score.verdict for r in runs}
    assert "pass" in verdicts and "golden" in verdicts
    sample = runs[0].samples
    assert sample[0].t == 0.0 and sample[-1].t > 1.0 and sample[0].ix is not None


def test_export_writes_lerobot_style_layout(tmp_path):
    client.post(f"/api/v1/runs/{FAC}", json=_run())
    client.post(f"/api/v1/runs/{FAC}", json=_run(dt=0.8))
    client.post(f"/api/v1/runs/{FAC}", json=_run(task="Dock → Bay G"))
    runs = []
    for s in client.get("/api/dashboard/runs").json():
        d = client.get(f"/api/dashboard/runs/{s['id']}").json()
        runs.append({**d["run"], "summary": d["summary"]})
    src = tmp_path / "runs.json"
    src.write_text(json.dumps(runs, ensure_ascii=False))
    out = tmp_path / "ds"
    assert export_dataset.main(["--input", str(src), "--out", str(out)]) == 0

    info = json.loads((out / "meta" / "info.json").read_text())
    assert info["total_episodes"] == 3 and info["total_frames"] == 63 and info["total_tasks"] == 2
    assert info["fps"] == pytest.approx(2.0)
    episodes = [json.loads(line) for line in (out / "meta" / "episodes.jsonl").read_text().splitlines()]
    assert [e["golden"] for e in episodes].count(True) == 2
    assert {e["verdict"] for e in episodes} >= {"golden", "slow"}
    tasks = [json.loads(line) for line in (out / "meta" / "tasks.jsonl").read_text().splitlines()]
    assert {t["task"] for t in tasks} == {"Aisle AB → Dock", "Dock → Bay G"}

    steps = [json.loads(line) for line in (out / "data" / "chunk-000" / "episode_000000.jsonl").read_text().splitlines()]
    assert len(steps) == 21
    assert steps[0]["observation.ground_truth"] == [2.0, 5.0, 0.0]
    assert steps[0]["observation.state"][0] == pytest.approx(2.02)
    assert steps[0]["action"][0] == pytest.approx(1.0)
    assert steps[-1]["next.done"] is True and steps[-1]["action"] == [0.0, 0.0, 0.0]

    assert export_dataset.main(["--input", str(src), "--out", str(tmp_path / "x"), "--task", "nope"]) == 1
    assert export_dataset.main(["--input", str(tmp_path / "missing.json"), "--out", str(tmp_path / "y")]) == 2


def test_golden_runs_are_thinned_but_score_the_same():
    long_line = [(2.0 + 0.05 * i, 5.0 + 0.3 * (i // 50 % 2)) for i in range(400)]
    body = RunIn(**_run(points=long_line))
    run = run_store.add(body)
    run_store.set_golden(run.id)
    golden = run_store.golden_for("Unitree", "Aisle AB → Dock")
    assert len(golden.samples) <= runs._GOLDEN_MAX_SAMPLES
    assert golden.samples[0] == run.samples[0] and golden.samples[-1] == run.samples[-1]
    halting = run_store.add(RunIn(**_run(points=long_line, halts=(120, 121, 122, 300), task="T")))
    run_store.set_golden(halting.id)
    assert recoveries(run_store.golden_for("Unitree", "T").samples) == recoveries(halting.samples) == 2
    again = score(body, golden)
    assert again.verdict == "pass" and again.max_dev_m < runs.MAX_DEV_M / 2
    assert again.cycle_ratio == 1.0


def test_only_operator_pinned_golden_runs_are_stored(monkeypatch, tmp_path):
    import sqlite3

    from orbital_cloud import persistence

    db = tmp_path / "orbital.db"
    old = sqlite3.connect(db)                         # the old layout: every auto golden on disk
    old.execute("CREATE TABLE golden_runs (key TEXT PRIMARY KEY, data TEXT)")
    old.executemany("INSERT INTO golden_runs VALUES (?, ?)", [(f"k{i}", "{}") for i in range(300)])
    old.commit()
    old.close()
    monkeypatch.setenv("ORBITAL_DB_PATH", str(db))

    store = runs.RunStore()
    assert store.golden_runs() == []
    store.add(RunIn(**_run(task="Auto → Dock")), auto_golden=True)
    long_line = [(2.0 + 0.02 * i, 5.0) for i in range(500)]
    pinned = store.add(RunIn(**_run(points=long_line, task="Pinned → Dock")))
    store.set_golden(pinned.id)
    assert len(store.golden_runs()) == 2

    tables = {r[0] for r in persistence._connect().execute("SELECT name FROM sqlite_master")}
    assert "golden_runs" not in tables
    again = runs.RunStore()                           # restart
    assert [g.task_key for g in again.golden_runs()] == ["Pinned → Dock"]
    assert len(again.golden_runs()[0].samples) <= runs._GOLDEN_MAX_SAMPLES
    again.clear()
    assert runs.RunStore().golden_runs() == []


def test_sim_stops_auto_promoting_golden_runs_past_the_cap(monkeypatch):
    monkeypatch.setattr(runs, "_MAX_AUTO_GOLDEN", 3)
    for i in range(6):
        run_store.add(RunIn(**_run(task=f"S{i} → Dock")), auto_golden=True)
    assert len(run_store.golden_runs()) == 3
    extra = run_store.add(RunIn(**_run(task="S9 → Dock")))
    run_store.set_golden(extra.id)                     # operators are not capped
    assert len(run_store.golden_runs()) == 4


def test_a_finished_run_is_scored_once_until_its_golden_changes(monkeypatch):
    calls = []
    real = runs.score
    monkeypatch.setattr(runs, "score", lambda r, g: calls.append(r) or real(r, g))
    first = run_store.add(RunIn(**_run()))
    run_store.set_golden(first.id)
    later = run_store.add(RunIn(**_run(dt=0.7)))
    for _ in range(5):
        runs.runs_message()
    assert len(calls) == 2                            # one per run, not one per message
    assert run_store.summary(later).score.verdict == "slow"
    newer = run_store.add(RunIn(**_run()))
    run_store.set_golden(newer.id)                    # a new golden → rescored against it
    calls.clear()
    runs.runs_message()
    assert len(calls) == 3
