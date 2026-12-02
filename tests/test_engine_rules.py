"""Engine rules found on real P6 schedules that the synthetic parity cases do not cover: how a finish bound is
laid on the successor's calendar, and how multiple float paths break ties. Small hand-built networks."""

from datetime import datetime, timedelta

import pytest

DAY = ((8 * 60, 16 * 60),)
E = SIX = SEVEN = H24 = None


@pytest.fixture(autouse=True)
def _engine(server):
    """p6mcp is imported through the server fixture (its environment set first), never at collection: an
    import here would load the package with this PC's own configuration for the tests that follow."""
    global E, SIX, SEVEN, H24
    from p6mcp.core import engine
    from p6mcp.core.calendar import _Cal
    E = engine
    SIX = _Cal(1, "6-day 08-16", 8, (DAY, DAY, DAY, DAY, DAY, DAY, ()), {})  # Monday to Saturday
    SEVEN = _Cal(2, "7-day 08-16", 8, (DAY,) * 7, {})
    H24 = _Cal(3, "24 hours", 24, (((0, 24 * 60),),) * 7, {})


SAT = datetime(2026, 1, 24)
SUN = SAT + timedelta(days=1)
MON = SAT + timedelta(days=2)


def test_a_bound_ending_a_period_is_laid_back_on_the_successor_day_off():
    # an FF from a 7-day predecessor that finishes on Sunday 16:00: the 6-day successor finishes on Saturday 16:00
    b = SUN.replace(hour=16)
    assert E._ends(SEVEN, b)
    assert E._fbz(SIX, b) == SAT.replace(hour=16)
    assert E._fbo(SIX, b) == MON.replace(hour=8)  # the rule kept for bounds inside a period


def test_a_bound_ending_a_period_inside_successor_work_time_is_kept():
    b = SAT.replace(hour=12)
    assert E._fbz(SIX, b) == b


def test_a_bound_inside_a_period_of_its_calendar_is_not_an_end():
    # a lag on a 24-hour calendar ends in the middle of its work: the bound goes to the successor's next start
    assert not E._ends(H24, SUN.replace(hour=3))
    assert not E._ends(SEVEN, SUN.replace(hour=12))
    assert E._ends(SEVEN, SUN.replace(hour=16))


def _day(k: int, start: int = 8, finish: int = 16):
    d = SAT + timedelta(days=k)
    return d.replace(hour=start), d.replace(hour=finish)


def _network(acts: dict, links: list, total: bool = True, tf: dict = None):
    """acts {code: (es, ef)} with late dates equal to early ones; links [(pred, succ, type)]; tf {code: total
    float hours} (default 0)."""
    cpm = object.__new__(E._Cpm)
    ids = {c: i for i, c in enumerate(acts, 1)}
    cpm.t = {i: {"task_id": i, "task_code": c, "status_code": "TK_NotStart"} for c, i in ids.items()}
    cpm.fp = {"max": 10, "end": -99, "total": total, "limit": True}
    cpm._time = lambda d: SEVEN
    tf = tf or {}
    res = {ids[c]: {"es": es, "ef": ef, "ls": es, "lf": ef, "tf_h": tf.get(c, 0.0)} for c, (es, ef) in acts.items()}
    by_s, all_links = {}, []
    for k, (p, s, ty) in enumerate(links):
        lk = {"pred": ids[p], "succ": ids[s], "type": ty}
        e = (lk, SEVEN, 0.0, k, 0, False, E.LINK_FROM[ty] == "f", E.LINK_TO[ty] == "s")
        by_s.setdefault(ids[s], []).append(e)
        all_links.append(e)
    path, order = cpm._float_paths({"by_s": by_s, "links": all_links}, res)
    return {c: (path.get(i), order.get(i)) for c, i in ids.items()}


def test_the_next_path_starts_from_the_later_of_two_tied_candidates():
    # D ends path 1 through A; C and M (a finish milestone after C) both drive D: P6 starts path 2 at M, the
    # later one, and traces M back through C
    c = _day(1)
    acts = {"A": c, "C": c, "M": (c[1], c[1]), "B1": _day(0), "B2": _day(0), "D": _day(2)}
    links = [("A", "D", "PR_FS"), ("C", "D", "PR_FS"), ("M", "D", "PR_FS"), ("C", "M", "PR_FF"),
             ("B1", "C", "PR_FS"), ("B2", "C", "PR_FS")]
    got = _network(acts, links)
    assert got["A"] == (1, 1) and got["D"] == (1, 2)
    assert (got["B1"], got["C"], got["M"]) == ((2, 1), (2, 2), (2, 3))
    assert got["B2"] == (3, 1)


def test_a_path_follows_an_untraced_predecessor_among_tied_drivers():
    # B1 already holds path 1; C is driven as much by B1 as by B2: path 2 goes on through B2
    acts = {"B1": _day(0), "B2": _day(0), "AX": _day(1), "C": _day(1), "D": _day(2)}
    links = [("B1", "AX", "PR_FS"), ("AX", "D", "PR_FS"), ("C", "D", "PR_FS"), ("B1", "C", "PR_FS"),
             ("B2", "C", "PR_FS")]
    got = _network(acts, links)
    assert (got["B1"], got["AX"], got["D"]) == ((1, 1), (1, 2), (1, 3))
    assert (got["B2"], got["C"]) == ((2, 1), (2, 2))


def test_free_float_paths_start_from_the_latest_early_finish():
    # free float mode: path 1 is the longest path, the chain that finishes last, even with more total float
    acts = {"L1": _day(0), "L2": _day(3), "S1": _day(1)}
    got = _network(acts, [("L1", "L2", "PR_FS")], total=False, tf={"S1": -8.0})
    assert got["L2"] == (1, 2) and got["L1"] == (1, 1) and got["S1"] == (2, 1)
