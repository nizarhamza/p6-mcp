"""Resource leveling read from the stored schedule (plan F11: p6_leveling_check, and the 'leveled' cause of
p6_cpm_validate). This server's CPM engine does not level. P6 25.12 (private samples) stores no leveling date and keeps
its leveling options in the scheduling options whether or not a project was leveled, so leveling is read from the
dates it leaves:
- with "Preserve scheduled early and late dates" (P6's default) only the remaining early dates move: restart_date /
  reend_date later than the early dates;
- without it the early dates themselves move: an activity with resource assignments starts later than its logic,
  constraints and the data date allow from its predecessors' stored dates (a gap the engine's forward pass shows)."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from p6mcp.core.constants import SUMMARY_TYPES
from p6mcp.core.db import _alive, _db_dt

LEVEL_TOL_H = 0.5  # hours: shorter gaps are rounding, not a leveling delay


def _wh(cal, a: datetime, b: datetime) -> float:
    """Working hours from a to b on cal (calendar hours without a usable calendar)."""
    if cal is not None and not getattr(cal, "error", None):
        return cal.work_hours(a, b)
    return (b - a).total_seconds() / 3600


def _stored_res(cpm, run: dict, dates: Optional[dict] = None) -> dict:
    """The engine's results with the stored early dates of the open activities in place of its own (dates: {task_id:
    (start, finish)} to use instead, such as the remaining early dates): the dates successors link from, as P6's
    last F9 left them."""
    out = {}
    for n, r in run.items():
        d = cpm.t[n]
        es, ef = (dates or {}).get(n) or (d["early_start_date"], d["early_end_date"])
        if d["status_code"] == "TK_Complete" or es is None or ef is None:
            out[n] = r
        else:
            out[n] = {**r, "es": es, "ef": ef, "xs": es, "xf": ef, "ss": None, "sf": None}
    return out


def _level_gaps(cpm, run: dict, only: Optional[set] = None, dates: Optional[dict] = None) -> dict[int, float]:
    """{task_id: hours} of open activities with resource assignments that start (in progress: finish) later than
    their predecessors' stored dates, their constraints and the data date allow, by more than LEVEL_TOL_H: the
    leveling delays of a project leveled without "Preserve scheduled early and late dates". run: an engine run of
    cpm (for completed activities and the keys forward() keeps); only: the task_ids to look at; dates: {task_id:
    (start, finish)} in place of the stored early dates (the remaining early dates of a project leveled with the
    early dates preserved)."""
    with_asg = {a["task_id"] for a in cpm.asg}
    plan = cpm._plan_cache()
    stored = _stored_res(cpm, run, dates)
    out = {}
    for n in (only if only is not None else cpm.t):
        d = cpm.t.get(n)
        if d is None or n not in with_asg or d["status_code"] == "TK_Complete" or d["task_type"] in SUMMARY_TYPES \
                or d["task_type"] == "TT_LOE" or n not in run:
            continue
        own = cpm.forward(plan, fixed=(stored, [n]))[n]
        key, i = ("ef", 1) if d["status_code"] == "TK_Active" else ("es", 0)
        at = ((dates or {}).get(n) or (d["early_start_date"], d["early_end_date"]))[i]
        if own[key] is None or at is None or at <= own[key]:
            continue
        gap = _wh(cpm._time(d), own[key], at)
        if gap > LEVEL_TOL_H:
            out[n] = round(gap, 4)
    return out


def _remaining_delays(con, pid: int, cpm) -> dict[int, tuple]:
    """{task_id: (hours, restart, reend)} of open activities whose remaining early dates (restart_date / reend_date)
    are later than their early dates: the leveling delays of a project leveled with "Preserve scheduled early and
    late dates" (in progress: the remaining finish against the early finish)."""
    out = {}
    for tid, rs, re_ in con.execute("SELECT task_id, restart_date, reend_date FROM TASK WHERE proj_id = ? AND "
                                    "status_code <> 'TK_Complete'" + _alive(con, "TASK"), (pid,)):
        d = cpm.t.get(tid)
        if d is None:
            continue
        rs, re_ = _db_dt(rs), _db_dt(re_)
        a, b = ((d["early_end_date"], re_) if d["status_code"] == "TK_Active" else (d["early_start_date"], rs))
        if a is None or b is None or b <= a:
            continue
        h = _wh(cpm._time(d), a, b)
        if h > LEVEL_TOL_H:
            out[tid] = (round(h, 4), rs, re_)
    return out
