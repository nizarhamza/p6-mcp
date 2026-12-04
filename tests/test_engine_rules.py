"""Engine rules found on real P6 schedules that the synthetic parity cases do not cover: how a finish bound is
laid on the successor's calendar, and how multiple float paths break ties. Small hand-built networks."""

from datetime import datetime, timedelta

import pytest

DAY = ((8 * 60, 16 * 60),)
E = E_cal = SIX = SEVEN = H24 = None


@pytest.fixture(autouse=True)
def _engine(server):
    """p6mcp is imported through the server fixture (its environment set first), never at collection: an
    import here would load the package with this PC's own configuration for the tests that follow."""
    global E, E_cal, SIX, SEVEN, H24
    from p6mcp.core import engine
    from p6mcp.core.calendar import _Cal
    E, E_cal = engine, _Cal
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


def test_a_bound_inside_a_predecessor_period_is_laid_back_when_counted_on_its_calendar():
    # an FF lag on the predecessor's calendar (08:00 to 17:00) ends Monday 16:15, after the successor's day
    # (08:00 to 16:00) ends: P6 finishes the successor Monday 16:00 (real update, P6 15.2 export), not Tuesday
    nine = E_cal(4, "5-day 08-17", 9, ((((8 * 60, 17 * 60),),) * 5) + ((), ()), {})
    b = MON.replace(hour=16, minute=15)
    assert not E._ends(nine, b)
    assert E._fbo(SIX, E._lfb(SIX, nine, nine, b)) == MON.replace(hour=16)
    # the same instant counted on a 24-hour lag calendar keeps the next work start (P6 25.12 rel-lagcal-24h)
    assert E._lfb(SIX, H24, nine, b) == b
    assert E._fbo(SIX, E._lfb(SIX, H24, nine, b)) == MON.replace(hour=8) + timedelta(days=1)
    # a lag calendar that is not the predecessor's still lays back a bound ending one of its periods
    assert E._lfb(SIX, SEVEN, nine, SUN.replace(hour=16)) == SAT.replace(hour=16)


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


# ---------------------------------------------------------------- assignment dates (D10 gate G3, P6 sample G2)
def _asg(task_type: str = "TT_Task", status: str = "TK_NotStart", res: dict = None, cals: dict = None, **a):
    """assignment_dates of one activity on SIX with one assignment (keys of a: TASKRSRC columns)."""
    cpm = object.__new__(E._Cpm)
    cpm.t = {1: {"task_id": 1, "task_code": "A", "status_code": status, "task_type": task_type, "cal": SIX,
                 "rem": 16.0}}
    cpm.cals = cals or {}
    row = {"taskrsrc_id": 10, "task_id": 1, "rsrc_clndr_id": None, "remain_qty": 16, "remain_qty_per_hr": 1,
           "relag_drtn_hr_cnt": 0, "restart_date": None, "reend_date": None, "target_start_date": None,
           "target_end_date": None, "act_start_date": None}
    row.update(a)
    cpm.asg = [row]
    r = res or {"rs": MON.replace(hour=8), "rf": MON.replace(hour=8) + timedelta(days=1, hours=8),
                "rls": MON.replace(hour=8) + timedelta(days=3), "rlf": MON.replace(hour=16) + timedelta(days=4)}
    return cpm.assignment_dates({1: r})[10]


def test_an_assignment_runs_its_units_per_hour_from_the_activity_start():
    # 8 units at 2 per hour: 4 hours of the activity's 16; late start = the activity's late finish less 4 hours
    o = _asg(remain_qty=8, remain_qty_per_hr=2)
    assert (o["rs"], o["rf"]) == (MON.replace(hour=8), MON.replace(hour=12))
    assert (o["ps"], o["pf"]) == (o["rs"], o["rf"])
    fri = MON + timedelta(days=4)
    assert (o["rls"], o["rlf"]) == (fri.replace(hour=12), fri.replace(hour=16))


def test_an_assignment_lag_delays_its_start_and_finish():
    o = _asg(relag_drtn_hr_cnt=8)
    assert (o["rs"], o["rf"]) == ((MON + timedelta(days=1)).replace(hour=8), (MON + timedelta(days=2)).replace(hour=16))
    # the late start does not count the lag
    assert o["rls"] == (MON + timedelta(days=3)).replace(hour=8)


def test_an_assignment_without_units_per_hour_keeps_its_stored_span():
    # zero units: P6 keeps the 7 hours it stored (Monday 08:00 to 15:00) when the activity moves to Tuesday
    tue = MON + timedelta(days=1)
    o = _asg(remain_qty=0, remain_qty_per_hr=0, restart_date=MON.replace(hour=8), reend_date=MON.replace(hour=15),
             res={"rs": tue.replace(hour=8), "rf": tue.replace(hour=16), "rls": None, "rlf": None})
    assert (o["rs"], o["rf"]) == (tue.replace(hour=8), tue.replace(hour=15))


def test_a_started_assignment_with_a_lag_ends_with_its_activity():
    wed = MON + timedelta(days=2)
    res = {"rs": MON.replace(hour=8), "rf": wed.replace(hour=16), "rls": None, "rlf": None}
    o = _asg("TT_Task", "TK_Active", res, remain_qty=8, relag_drtn_hr_cnt=40, act_start_date=SAT)
    assert (o["rs"], o["rf"]) == (wed.replace(hour=8), wed.replace(hour=16))
    o = _asg("TT_Task", "TK_Active", res, remain_qty=40, relag_drtn_hr_cnt=40, act_start_date=SAT)
    assert (o["rs"], o["rf"]) == (MON.replace(hour=8), wed.replace(hour=16))  # more work than the span
    assert "ps" not in o


def test_a_resource_dependent_assignment_runs_on_its_resource_calendar():
    o = _asg("TT_Rsrc", rsrc_clndr_id=3, cals={3: H24}, remain_qty=30)
    assert (o["rs"], o["rf"]) == (MON.replace(hour=8), (MON + timedelta(days=1)).replace(hour=14))


def test_an_assignment_late_start_on_the_activity_late_start_takes_its_value():
    # the activity's late start is Saturday 16:00 (a period end); the assignment's lands on the same work instant
    res = {"rs": MON.replace(hour=8), "rf": MON.replace(hour=16), "rls": SAT.replace(hour=16),
           "rlf": MON.replace(hour=16)}
    o = _asg(res=res, remain_qty=8)
    assert o["rls"] == SAT.replace(hour=16)
