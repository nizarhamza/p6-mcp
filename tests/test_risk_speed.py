"""p6_schedule_risk time limit and adaptive worker pool (3.8.0) on the synthetic project DEMO-A, with a fake clock
(core.risk._clock) so every count is exact: the limit stops the run after a whole iteration and the figures are
those of the same run without a limit for that many iterations; the calibration slice decides on worker processes
for the default worker count only (an explicit workers= keeps the old rule); with a deadline, only the pool slices
back in an unbroken run from the first one are kept; refusals."""

import json
from concurrent.futures import Future

import pytest

CHANGED = ("iterations_requested", "time_limit", "time_limit_note", "parallel")


def risk(p6, **kw):
    return p6.call("p6_schedule_risk", project="DEMO-A", **kw)


def without(r: dict, *keys) -> str:
    return json.dumps({k: v for k, v in r.items() if k not in keys}, sort_keys=True, default=str)


class Clock:
    """A clock that moves `step` seconds every time it is read."""

    def __init__(self, step: float):
        self.t, self.step, self.reads = 1000.0, step, 0

    def __call__(self) -> float:
        self.reads += 1
        self.t += self.step
        return self.t


@pytest.fixture
def clock(monkeypatch):
    from p6mcp.core import risk as core

    def make(step: float) -> Clock:
        c = Clock(step)
        monkeypatch.setattr(core, "_clock", c)
        return c
    return make


@pytest.fixture
def sim(p6, monkeypatch):
    """The _RiskSim of a 300-iteration run (seed 3)."""
    from p6mcp.tools import engine
    got = {}
    real = engine._risk_iterate

    def spy(s, n, w, **kw):
        got["sim"] = s
        return real(s, n, w, **kw)
    monkeypatch.setattr(engine, "_risk_iterate", spy)
    risk(p6, iterations=300, seed=3, workers=1, time_limit=0)
    monkeypatch.setattr(engine, "_risk_iterate", real)
    return got["sim"]


def same_runs(a: dict, b: dict) -> bool:
    return (a["ends"] == b["ends"] and a["crit"] == b["crit"] and a["ms"] == b["ms"] and a["fired"] == b["fired"])


def test_the_limit_stops_after_whole_iterations_and_keeps_the_first_ones(p6, clock):
    # one clock read sets the deadline (1 s per read), then one read after each iteration: 150 iterations
    clock(1.0)
    lim = risk(p6, iterations=300, seed=3, workers=1, time_limit=150)
    assert (lim["iterations"], lim["iterations_done"], lim["iterations_requested"]) == (150, 150, 300)
    assert lim["time_limit"] == 150.0 and lim["iterations_note"] is None
    note = lim["time_limit_note"]
    assert note.startswith("The time limit of 150 s stopped the run after 150 of 300 iterations")
    assert "time_limit=0" in note
    assert sum(h["count"] for h in lim["histogram"]) == 150 and lim["histogram"][-1]["cum_pct"] == 100.0
    # the same seed without a limit for 150 iterations: the same figures
    full = risk(p6, iterations=150, seed=3, workers=1, time_limit=0)
    assert full["iterations_done"] == 150 and full["time_limit"] == 0.0 and full["time_limit_note"] is None
    assert without(lim, *CHANGED) == without(full, *CHANGED)
    # a limit the run stays within changes nothing but the echo
    clock(0.0)
    assert without(risk(p6, iterations=150, seed=3, workers=1), *CHANGED) == without(full, *CHANGED)


def test_default_limit_and_refusals(p6):
    from p6mcp.core import risk as core
    r = risk(p6, iterations=100, workers=1)
    assert core.RISK_TIME_LIMIT == 45 and r["time_limit"] == 45.0 and r["time_limit_note"] is None
    for bad in (-1, "fast", True, float("nan")):
        with pytest.raises(ValueError, match="time_limit must be a number of seconds"):
            risk(p6, iterations=100, time_limit=bad)


def test_calibration_decides_on_worker_processes(p6, clock, monkeypatch):
    from p6mcp.core import risk as core
    monkeypatch.setattr(core, "RISK_WORKERS_DEFAULT", 2)
    pooled = []

    def fake_pool(s, start, n, workers, deadline, per_iter):
        pooled.append((start, n, workers, per_iter))
        return [s.iterate(start, n)]
    monkeypatch.setattr(core, "_risk_pool", fake_pool)
    ref = risk(p6, iterations=300, seed=3, workers=1, time_limit=0)
    # 1 s per read: the calibration slice is one iteration of 2 s, 299 more = 598 s in one process: the pool
    clock(1.0)
    big = risk(p6, iterations=300, seed=3, time_limit=0)
    assert pooled == [(1, 300, 2, 2.0)]
    assert big["parallel"] == {"workers_requested": 2, "workers": 2, "note": None, "calibration_s": 2.0}
    assert without(big, "parallel") == without(ref, "parallel")
    # 1 ms per read and no calibration time: 299 iterations predicted at 0.6 s, the pool is not started
    clock(0.001)
    monkeypatch.setattr(core, "RISK_CALIBRATION_S", 0.0)
    small = risk(p6, iterations=300, seed=3, time_limit=0)
    assert len(pooled) == 1 and small["parallel"]["workers"] == 1 and small["parallel"]["calibration_s"] == 0.002
    assert small["parallel"]["note"] == ("no worker process: the other 299 iterations should take about 0.6 s in this "
                                         "process, too little for 2 worker processes that take about 3 s to start")
    assert without(small, "parallel") == without(ref, "parallel")
    # a long calibration slice runs every iteration
    clock(0.001)
    monkeypatch.setattr(core, "RISK_CALIBRATION_S", 10.0)
    whole = risk(p6, iterations=300, seed=3, time_limit=0)
    assert whole["parallel"]["workers"] == 1 and whole["parallel"]["note"].startswith(
        "no worker process: the 300 iterations ran within the calibration slice")
    assert without(whole, "parallel") == without(ref, "parallel")
    # an explicit worker count is not calibrated: the old size rule (too small here)
    explicit = risk(p6, iterations=300, seed=3, workers=2, time_limit=0)
    passes = 300 * explicit["distribution"]["counts"]["recomputed_per_iteration"]
    assert explicit["parallel"]["calibration_s"] is None and len(pooled) == 1
    assert explicit["parallel"]["note"].startswith(f"no worker process: {passes:,} activity passes")


class FakeExecutor:
    """Runs each slice at once in this process, except the slices listed in `late` (never back)."""
    late: set = set()

    def __init__(self, max_workers, mp_context, initializer, initargs):
        initializer(*initargs)
        self.k = 0

    def submit(self, fn, a, b):
        f: Future = Future()
        if self.k not in self.late:
            f.set_result(fn(a, b))
        self.k += 1
        return f

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def test_pool_keeps_the_unbroken_first_slices(sim, clock, monkeypatch):
    from p6mcp.core import risk as core
    clock(0.0)
    monkeypatch.setattr(core, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(core, "wait", lambda fs, timeout=None: None)
    monkeypatch.setattr(core, "RISK_POOL_MIN_WORK", 0)
    # explicit 2 workers with a deadline: 2 x RISK_POOL_CHUNKS_TIMED = 16 slices; slice 2 is late, 3 and 4 are
    # back but come after it: the first two slices (0 .. 36) are kept
    monkeypatch.setattr(FakeExecutor, "late", {2})
    runs, par = core._risk_iterate(sim, 300, 2, chosen=True, deadline=5.0)
    assert len(runs["ends"]) == 300 * 2 // 16 == 37 and par["workers"] == 2
    assert same_runs(runs, sim.iterate(0, 37))
    # nothing back before the deadline: one iteration in this process
    monkeypatch.setattr(FakeExecutor, "late", set(range(16)))
    runs, par = core._risk_iterate(sim, 300, 2, chosen=True, deadline=5.0)
    assert len(runs["ends"]) == 1 and same_runs(runs, sim.iterate(0, 1))
    # without a deadline: RISK_POOL_CHUNKS slices per worker, all kept
    monkeypatch.setattr(FakeExecutor, "late", set())
    runs, par = core._risk_iterate(sim, 300, 2, chosen=True, deadline=None)
    assert same_runs(runs, sim.iterate(0, 300))
    # after a calibration: slices of about RISK_CHUNK_S seconds from the measured cost (1 s an iteration)
    cuts = []
    real = core._risk_pool

    def spy(s, start, n, workers, deadline, per_iter):
        out = real(s, start, n, workers, deadline, per_iter)
        cuts.extend(len(p["ends"]) for p in out)
        return out
    monkeypatch.setattr(core, "_risk_pool", spy)
    clock(0.5)  # calibration: one iteration, 2 reads = 1 s; 299 left = 299 s: the pool
    runs, par = core._risk_iterate(sim, 300, 2, chosen=False, deadline=10_000.0)
    assert par["workers"] == 2 and par["calibration_s"] == 1.0 and same_runs(runs, sim.iterate(0, 300))
    assert len(cuts) == 150 and sum(cuts) == 299  # ceil(299 x 1 / 2.0) slices of 1 or 2 iterations
