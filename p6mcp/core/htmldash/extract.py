"""The HTML dashboard dataset of one P6 project (p6_export_html_dashboard, and the p6-dashboard command line):
activities, WBS, activity codes, milestones, links, costs, resources and the monthly curves, read with the same
readers as the other tools so every figure matches them (p6_project_summary, p6_progress_curve, the cost earned
value of p6_progress_check, p6_driving_path).

Weights: the budgeted quantity of each activity in one measure (`units`: labor and nonlabor units, `cost`:
budgeted cost of the assignments and expenses, as P6's budgeted total cost, or the units of one resource), or a weight of the activity itself (`duration`: original duration
in hours, milestones, LOE and WBS summary left out, as p6_project_summary's duration %; `equal`: 1 per
activity, LOE and WBS summary left out). Earned = budget x performance % complete under the WBS earned
value technique (p6_progress_curve's definition). Planned = the baseline's budget spread over the baseline's
planned dates, on the working time of each assignment's calendar and resource curve, as p6_progress_curve; the
planned value at the data date is linear over calendar time, as p6_project_summary.

Dates are day numbers (days since 1970-01-01, fractions kept); durations, float and variances are working days
of each activity's calendar (the project calendar for project and WBS figures).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from p6mcp import __version__ as P6MCP_VERSION
from p6mcp.core.calendar import _calendars
from p6mcp.core.db import (
    _act_from, _alive, _baseline_pid, _cols, _days, _db_dt, _dict, _project_hpd, _project_id,
)
from p6mcp.core.engine import GAP_TOL_H, _Net
from p6mcp.core.reporting import (
    ETC_FORMULAS, _cum, _curve_items, _etc_setting, _ev_map, _ev_pct, _expense_rows, _measure_rows, _period_edges,
    _Spread, _value_at,
)
from p6mcp.core.wbs_codes import _name_sep, _wbs_tree
from p6mcp.messages import _t

SCHEMA = 2
EPOCH = datetime(1970, 1, 1)
NEAR_CRITICAL_DAYS = 10.0
UNCODED = "(Not coded)"
TYPES = {"TT_Task": 0, "TT_Mile": 1, "TT_FinMile": 2, "TT_LOE": 3, "TT_WBS": 4, "TT_Rsrc": 5}
STATUS = {"TK_NotStart": 0, "TK_Active": 1, "TK_Complete": 2}
FIELDS = ["id", "name", "type", "status", "wbs", "codes", "crit", "w", "blw", "ev", "pv", "pct", "bs", "bf", "cs", "cf",
          "as", "af", "tf", "fvar", "svar", "od", "rd", "drv", "fp", "fo"]
REL = {"PR_FS": 0, "PR_SS": 1, "PR_FF": 2, "PR_SF": 3}  # link types as the page lists them: FS, SS, FF, SF


class ExtractError(ValueError):
    """The project cannot be read as asked (message for the user)."""


def day(d: Optional[datetime]) -> Optional[float]:
    return None if d is None else round((d - EPOCH).total_seconds() / 86400, 4)


def _r(v: float) -> float:
    return round(v, 4) if abs(v) < 1000 else round(v, 2)


def _sparse(cum: Sequence[float]) -> Optional[list]:
    """Cumulative values at the month edges -> [first index, increment, ...] without the zero ends (None if all 0)."""
    inc = [cum[0]] + [cum[k] - cum[k - 1] for k in range(1, len(cum))]
    nz = [k for k, v in enumerate(inc) if abs(v) > 1e-9]
    if not nz:
        return None
    return [nz[0]] + [_r(v) for v in inc[nz[0]:nz[-1] + 1]]


def _scaled(items: Sequence[tuple], total: float) -> list[tuple]:
    """Spread items rescaled so they add up to total (their shape kept)."""
    have = sum(it[0] for it in items)
    if not items or have <= 0:
        return []
    f = total / have
    return [(it[0] * f, *it[1:]) for it in items]


def list_projects(con) -> list[dict]:
    """Projects of the source (baselines included), for the p6-dashboard list command."""
    cols = _cols(con, "PROJECT")
    flag = "COALESCE(project_flag, 'Y')" if "project_flag" in cols else "'Y'"
    rows = con.execute(f"SELECT proj_id, proj_short_name, last_recalc_date, scd_end_date, {flag} AS flag, "
                       + ("orig_proj_id" if "orig_proj_id" in cols else "NULL") + " AS orig FROM PROJECT WHERE 1=1"
                       + _alive(con, "PROJECT") + " ORDER BY proj_short_name").fetchall()
    return [{"project": r["proj_short_name"], "data_date": r["last_recalc_date"], "finish": r["scd_end_date"],
             "is_baseline": r["orig"] is not None or r["flag"] == "N"} for r in rows]


WEIGHT_LABELS = {"units": "Budgeted units (labor and nonlabor)", "cost": "Budgeted cost",
                 "duration": "Original duration in hours (milestones, LOE and WBS summary left out)",
                 "equal": "One per activity (LOE and WBS summary left out)"}
ACTIVITY_WEIGHTS = ("duration", "equal")  # weights of the activity itself, not of its assignments
NO_WEIGHT_TYPES = ("TT_LOE", "TT_WBS")  # their dates and progress mirror other activities: never weighted alone


def _weight_measure(con, pid: int, weight: str) -> tuple[str, Optional[str], str]:
    """(measure, resource, label) of the weight option: 'auto' (units when the project has budgeted units, else
    cost), 'units', 'cost', 'duration', 'equal' or 'resource:<Resource ID>'."""
    if weight.startswith("resource:"):
        res = weight.split(":", 1)[1].strip()
        if not con.execute("SELECT 1 FROM RSRC WHERE rsrc_short_name = ?" + _alive(con, "RSRC"), (res,)).fetchone():
            raise ExtractError(_t("Resource not found: {resource}", resource=res))
        return "units", res, f"Units of resource {res}"
    if weight in WEIGHT_LABELS:
        return weight, None, WEIGHT_LABELS[weight]
    if weight != "auto":
        raise ExtractError(_t("weight: {weight!r} is not auto, units, cost, duration, equal or resource:<Resource ID>",
                                weight=weight))
    units = sum(float(r["target"]) for r in _measure_rows(con, pid, "units"))
    if units > 0:
        return "units", None, WEIGHT_LABELS["units"]
    cost = sum(float(r["target"] or 0) for r in [*_measure_rows(con, pid, "cost"), *_expense_rows(con, pid)])
    if cost > 0:  # assignments and expenses: the budgeted cost of the activities
        return "cost", None, WEIGHT_LABELS["cost"]
    raise ExtractError(_t("The project has no budgeted units or cost to weight its activities: pass weight duration, "
                          "equal or resource:<Resource ID>, or add resource assignments in P6."))


def _activity_rows(con, pid: int, measure: str) -> dict[int, list]:
    """Rows shaped as _measure_rows rows (what _curve_items, _ev_pct and the working time spread read), one
    per activity weighted by itself: target = original duration in hours ('duration') or 1 ('equal'); remain =
    the remaining share of it (remaining / original duration; a completed activity 0, one not started all of it);
    actual = the rest once started. Planned over the activity's planned dates, actual from its actual start,
    remaining over its remaining dates, on the activity's calendar, as an assignment without a resource curve."""
    out: dict[int, list] = {}
    for t in con.execute(_act_from(con), (pid,)):
        t = _dict(t)
        kind, st = t["task_type"], t["status_code"]
        if kind in NO_WEIGHT_TYPES or (measure == "duration" and kind in ("TT_Mile", "TT_FinMile")):
            continue
        od, rd = float(t["target_drtn_hr_cnt"] or 0), float(t["remain_drtn_hr_cnt"] or 0)
        q = od if measure == "duration" else 1.0
        if q <= 0:
            continue
        left = 0.0 if st == "TK_Complete" else 1.0 if st == "TK_NotStart" or od <= 0 else min(1.0, max(0.0, rd / od))
        out[t["task_id"]] = [{
            **_ev_row(t), "wbs_id": t["wbs_id"], "target": q, "remain": q * left,
            "actual": 0.0 if st == "TK_NotStart" else q * (1 - left),
            **{k: t.get(k) for k in ("target_start_date", "target_end_date", "act_start_date", "act_end_date",
                                     "restart_date", "reend_date")},
            "taskrsrc_id": None, "rsrc_id": None, "rsrc_type": None, "rsrc_kind": None, "curv_id": None,
            "task_type": kind, "task_clndr_id": t["clndr_id"], "rsrc_clndr_id": None}]
    return out


def _rows_by_task(con, rows: Sequence[sqlite3.Row]) -> dict[int, list]:
    if not rows:
        return {}
    ids = [r["taskrsrc_id"] for r in rows]
    owner: dict[int, int] = {}
    for k in range(0, len(ids), 900):
        part = ids[k:k + 900]
        owner.update(con.execute(f"SELECT taskrsrc_id, task_id FROM TASKRSRC WHERE taskrsrc_id IN "
                                 f"({', '.join('?' * len(part))})", part).fetchall())
    out: dict[int, list] = defaultdict(list)
    for r in rows:
        out[owner[r["taskrsrc_id"]]].append(r)
    return out


def _codes(con, pid: int, task_ids: Sequence[int], only: Optional[Sequence[str]]) -> tuple[list[dict], dict]:
    """Activity code types assigned in the project (only= names, in that order; else every type with an
    assignment, most assigned first): [{name, values}], {task_id: {type index: value index}}."""
    need = {"TASKACTV": {"task_id", "actv_code_type_id", "actv_code_id"},
            "ACTVCODE": {"actv_code_id", "short_name", "actv_code_name"},
            "ACTVTYPE": {"actv_code_type_id", "actv_code_type"}}
    if any(not cols <= _cols(con, t) for t, cols in need.items()):
        if only:
            raise ExtractError(_t("The source holds no activity codes."))
        return [], {}
    sql = ("SELECT ta.task_id, ty.actv_code_type, c.short_name, c.actv_code_name FROM TASKACTV ta "
           "JOIN ACTVCODE c ON c.actv_code_id = ta.actv_code_id" + _alive(con, "ACTVCODE", "c")
           + " JOIN ACTVTYPE ty ON ty.actv_code_type_id = ta.actv_code_type_id" + _alive(con, "ACTVTYPE", "ty")
           + " JOIN TASK t ON t.task_id = ta.task_id WHERE t.proj_id = ?" + _alive(con, "TASKACTV", "ta")
           + " ORDER BY ty.actv_code_type, c.short_name")
    by_type: dict[str, dict[int, str]] = defaultdict(dict)
    for r in con.execute(sql, (pid,)):
        label = f"{r['short_name']} - {r['actv_code_name']}" if r["actv_code_name"] else r["short_name"]
        by_type[r["actv_code_type"]][r["task_id"]] = label
    if only:
        missing = [n for n in only if n not in by_type]
        if missing:
            raise ExtractError(_t("Activity code types not assigned in this project: {types}", types=", ".join(missing)))
        names = list(only)
    else:
        names = sorted(by_type, key=lambda n: (-len(by_type[n]), n))
    types, of_task = [], defaultdict(dict)
    for k, n in enumerate(names):
        vals = sorted(set(by_type[n].values())) + [UNCODED]
        idx = {v: i for i, v in enumerate(vals)}
        types.append({"name": n, "values": vals})
        for t in task_ids:
            of_task[t][k] = idx[by_type[n].get(t, UNCODED)]
    return types, of_task


def _expenses_by_task(con, pid: int) -> tuple[dict[int, list], Optional[str]]:
    """Expenses (PROJCOST) of the project's activities as the product reads them (_expense_rows), by task_id;
    the rows carry no task_id, so it is read in the same order (a count mismatch leaves them out, with a note)."""
    rows = _expense_rows(con, pid)
    if not rows:
        return {}, None
    order = "e.cost_item_id" if "cost_item_id" in _cols(con, "PROJCOST") else "e.rowid"
    ids = [r[0] for r in con.execute("SELECT e.task_id FROM PROJCOST e JOIN TASK t ON t.task_id = e.task_id "
                                     "WHERE t.proj_id = ?" + _alive(con, "PROJCOST", "e") + _alive(con, "TASK", "t")
                                     + " ORDER BY " + order, (pid,))]
    if len(ids) != len(rows):
        return {}, _t("Expenses left out of the costs: they could not be matched to their activities.")
    out: dict[int, list] = defaultdict(list)
    for t, r in zip(ids, rows, strict=True):
        out[t].append(r)
    return out, None


def _merge(a: dict, b: dict) -> dict:
    """Two _curve_items results as one (budget, earned, actual and remaining quantities and items)."""
    keys = ("planned", "actual", "remaining", "budget", "earned", "actual_qty", "remain_qty")
    return {k: a[k] + b[k] for k in keys}


def _code_map(con, pid: int) -> dict[int, str]:
    return dict(con.execute("SELECT task_id, task_code FROM TASK WHERE proj_id = ?" + _alive(con, "TASK"), (pid,)))


def _by_code(con, bid: Optional[int], rows_by_task: dict[int, list]) -> dict[str, list]:
    """Baseline rows (by task_id) by the Activity ID of their activity."""
    if bid is None:
        return {}
    code_of = _code_map(con, bid)
    out: dict[str, list] = {}
    for tid, rs in rows_by_task.items():
        out.setdefault(code_of.get(tid), []).extend(rs)
    return out


def _links(con, pid: int, index: dict[int, int]) -> list[list]:
    """Relationships between the project's activities: [predecessor, successor (activity indexes), type (REL),
    lag (working days, the lag calendar rule), driving (1: no gap on the early dates of the last F9, as
    p6_driving_path)]."""
    net = _Net(con, pid)
    out = []
    for lk in net.links:
        p, s = index.get(lk["pred"]), index.get(lk["succ"])
        if p is None or s is None:
            continue
        gap = net.gap(lk)
        lag = _days(lk["lag"], net.lag_hpd(net.t[lk["pred"]], net.t[lk["succ"]]))
        out.append([p, s, REL.get(lk["type"], 0), lag, 1 if gap is not None and abs(gap) <= GAP_TOL_H else 0])
    return out


def _currency(con) -> Optional[str]:
    if not {"curr_short_name", "base_exch_rate"} <= set(_cols(con, "CURRTYPE")):
        return None
    r = con.execute("SELECT curr_short_name FROM CURRTYPE WHERE base_exch_rate = 1"
                    + _alive(con, "CURRTYPE")).fetchone()
    return r and r[0]


def _resources(con, ids: Sequence[int]) -> tuple[list[list], dict[int, int]]:
    """[[Resource ID, name, type (0 labor, 1 nonlabor, 2 material)]] of rsrc_ids, one row per Resource ID (a
    baseline from another XER file may repeat one), and rsrc_id -> row index."""
    found: dict[int, tuple] = {}
    for k in range(0, len(ids), 900):
        part = list(ids[k:k + 900])
        for r in con.execute("SELECT rsrc_id, rsrc_short_name, rsrc_name, rsrc_type FROM RSRC WHERE rsrc_id IN ("
                             + ", ".join("?" * len(part)) + ")", part):
            found[r[0]] = (r[1], r[2], r[3])
    rows: list[list] = []
    names: dict[str, int] = {}
    of: dict[int, int] = {}
    for i in ids:
        short, name, kind = found.get(i, (f"#{i}", None, None))
        if short not in names:
            names[short] = len(rows)
            rows.append([short, name or short, {"RT_Labor": 0, "RT_Equip": 1, "RT_Mat": 2}.get(kind, 1)])
        of[i] = names[short]
    return rows, of


def build_dataset(con, project: str, baseline: Optional[str] = None, weight: str = "auto",
                  codes: Optional[Sequence[str]] = None, near_days: float = NEAR_CRITICAL_DAYS, *,
                  source: str = "", source_kind: str = "sqlite", renames: Optional[Mapping[str, str]] = None,
                  generator: Optional[str] = None) -> dict[str, Any]:
    """The dataset of project (Project ID) against baseline (a Project ID; default: the project baseline set in
    P6, none when there is none), read on con (one snapshot: the caller holds the transaction). source: the
    source line of the page (file names); source_kind 'xer' takes the other project of the files as the baseline
    when none is linked; renames: Project IDs an XER store renamed ({XER name: stored name}); generator: what
    built the page (default MCP for Primavera P6 and its version)."""
    renames = renames or {}
    project = renames.get(project, project)
    try:
        pid = _project_id(con, project)
        bid = _baseline_pid(con, pid, renames.get(baseline, baseline) if baseline else None)
    except ValueError as e:
        raise ExtractError(str(e)) from None
    notes: list[str] = []
    if bid is None and not baseline and source_kind == "xer":
        # XER files rarely carry the baseline link: with one other project in the files, it is the baseline
        others = [r[0] for r in con.execute("SELECT proj_id FROM PROJECT WHERE proj_id <> ?", (pid,))]
        if len(others) == 1:
            bid = others[0]
            notes.append(_t("Baseline: the other project of the XER files (no baseline link in the files)."))
    if bid is None:
        notes.append(_t("No baseline: planned values use the project's own planned dates."))
    # _dict: lowercase keys (P6 declares its columns in upper case; dict() would keep that case)
    prj = _dict(con.execute("SELECT * FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone())
    bprj = (_dict(con.execute("SELECT * FROM PROJECT WHERE proj_id = ?", (bid,)).fetchone()) if bid is not None
            else None)
    dd = _db_dt(prj.get("last_recalc_date"))
    if dd is None:
        raise ExtractError(_t("{project} has no data date: schedule it in P6 (F9) first.", project=project))
    cals = _calendars(con)
    pcal = cals.get(prj.get("clndr_id"))
    hpd = _project_hpd(con, pid)

    def wd(cal, a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
        if a is None or b is None:
            return None
        if cal is None or cal.error:
            return round((b - a).total_seconds() / 86400, 1)
        return round(cal.work_days(a, b), 1) + 0.0

    measure, resource, wlabel = _weight_measure(con, pid, weight)
    by_activity = measure in ACTIVITY_WEIGHTS
    pids = [pid] + ([bid] if bid is not None else [])
    sp = _Spread(con, pids, "units" if by_activity else measure)
    ev_map = _ev_map(con, pid)
    cur_rows = (_activity_rows(con, pid, measure) if by_activity
                else _rows_by_task(con, _measure_rows(con, pid, measure, resource)))

    def bl_by_code(measure_: str, resource_: Optional[str] = None, every_type: bool = False) -> dict[str, list]:
        if bid is None:
            return {}
        return _by_code(con, bid, _rows_by_task(con, _measure_rows(con, bid, measure_, resource_, every_type)))
    bl_rows = (_by_code(con, bid, _activity_rows(con, bid, measure)) if by_activity and bid is not None
               else bl_by_code(measure, resource))
    if by_activity and not any(cur_rows.values()):
        raise ExtractError(_t("{project} has no activity to weight by {measure}.", project=project, measure=measure))

    # costs (every assignment plus expenses, as p6_progress_check's cost earned value) and units of every
    # resource type (labor for the histogram, every type for the resource table)
    csp = sp if measure == "cost" else _Spread(con, pids, "cost")
    usp = sp if measure == "units" or by_activity else _Spread(con, pids, "units")
    cost_rows = _rows_by_task(con, _measure_rows(con, pid, "cost"))
    cost_bl = bl_by_code("cost")
    exp_rows, exp_note = _expenses_by_task(con, pid)
    exp_bl = _by_code(con, bid, _expenses_by_task(con, bid)[0]) if bid is not None else {}
    if exp_note:
        notes.append(exp_note)
    unit_list = _measure_rows(con, pid, "units", None, True)
    unit_rows = _rows_by_task(con, unit_list)
    unit_bl = bl_by_code("units", None, True)
    rsrc, rsrc_of = _resources(con, sorted({r["rsrc_id"] for r in unit_list if r["rsrc_id"] is not None}
                                           | {r["rsrc_id"] for rs in unit_bl.values() for r in rs
                                              if r["rsrc_id"] is not None}))

    # baseline dates by Activity ID (actual else early: the baseline as it was scheduled, as the product's dashboard)
    bl_dates: dict[str, tuple] = {}
    if bid is not None:
        for r in con.execute("SELECT task_code, COALESCE(act_start_date, early_start_date) AS s, "
                             "COALESCE(act_end_date, early_end_date) AS f FROM TASK WHERE proj_id = ?"
                             + _alive(con, "TASK") + " ORDER BY task_id DESC", (bid,)):
            bl_dates[r["task_code"]] = (_db_dt(r["s"]), _db_dt(r["f"]))

    tasks = [_dict(r) for r in con.execute(_act_from(con) + " ORDER BY COALESCE(t.act_start_date, "
                                           "t.early_start_date), t.task_code, t.task_id", (pid,))]
    if not tasks:
        raise ExtractError(_t("{project} has no activities.", project=project))
    nodes = _wbs_tree(con, pid, _name_sep(con, pid))
    if not nodes:
        raise ExtractError(_t("{project} has no project WBS node.", project=project))
    widx = {n["wbs_id"]: i for i, n in enumerate(nodes)}
    wbs = [[n["wbs_short_name"], n["wbs_name"], n["depth"],
            widx.get(n["parent_wbs_id"], -1) if n["depth"] else -1] for n in nodes]
    code_types, code_of_task = _codes(con, pid, [t["task_id"] for t in tasks], codes)

    # month edges over every date of both projects
    lo, hi = dd, dd
    for t in tasks:
        for k in ("act_start_date", "early_start_date", "target_start_date", "act_end_date", "early_end_date",
                  "target_end_date"):
            v = _db_dt(t.get(k))
            if v:
                lo, hi = min(lo, v), max(hi, v)
    for s, f in bl_dates.values():
        lo, hi = min(lo, s or lo), max(hi, f or hi)
    for rows in [*bl_rows.values(), *cost_bl.values(), *unit_bl.values()]:
        for r in rows:
            for k in ("target_start_date", "target_end_date"):
                v = _db_dt(r[k])
                if v:
                    lo, hi = min(lo, v), max(hi, v)
    edges = _period_edges(lo, hi, "month")

    acts, curves = [], []
    cost_acts: list = []
    cost_curves: list = []
    labor_acts: list = []
    labor_curves: list = []
    assigns: list = []
    totals = {"budget": 0.0, "bl_budget": 0.0, "earned": 0.0, "actual": 0.0, "pv": 0.0}
    for t in tasks:
        tid, code = t["task_id"], t["task_code"]
        st = STATUS.get(t["status_code"], 0)
        cal = cals.get(t["clndr_id"])
        cur = _curve_items(cur_rows.get(tid, []), dd, ev_map, sp)
        if measure == "cost" and tid in exp_rows:  # an activity's budgeted cost includes its expenses (as in P6)
            cur = _merge(cur, _curve_items(exp_rows[tid], dd, ev_map, None))
        if bid is not None:
            bl = _curve_items(bl_rows.get(code, []), dd, None, sp)
            if measure == "cost" and code in exp_bl:
                bl = _merge(bl, _curve_items(exp_bl[code], dd, None, None))
        else:
            bl = cur
        budget, earned, blw = cur["budget"], cur["earned"], bl["budget"]
        pv_dd = _value_at(bl["planned"], dd) if bl["planned"] else 0.0
        totals["budget"] += budget
        totals["bl_budget"] += blw
        totals["earned"] += earned
        totals["actual"] += cur["actual_qty"]
        totals["pv"] += pv_dd
        # earned spread: the actual curve's shape scaled to the earned quantity (linear from the actual start to
        # the data date when there is earned value but no actual quantity); forecast: the rest of the budget on
        # the remaining curve's shape (linear over the remaining dates without one)
        s_cur = _db_dt(t["act_start_date"] or t["early_start_date"])
        f_cur = _db_dt(t["act_end_date"] or t["early_end_date"])
        earned_items = _scaled(cur["actual"], earned)
        if earned > 0 and not earned_items and s_cur:
            earned_items = [(earned, min(s_cur, dd), min(f_cur or dd, dd))]
        rest = max(0.0, budget - earned)
        fc_items = _scaled(cur["remaining"], rest)
        if rest > 0 and not fc_items:
            s = max(dd, _db_dt(t["restart_date"]) or s_cur or dd)
            fc_items = [(rest, s, max(s, _db_dt(t["reend_date"]) or f_cur or s))]
        curves.append([
            _sparse(_cum(bl["planned"], edges)) if bl["planned"] else None,
            _sparse(_cum(earned_items, edges)) if earned_items else None,
            _sparse(_cum(fc_items, edges)) if fc_items else None,
        ])
        # cost: current against the baseline's (the project itself without a baseline)
        c = _curve_items(cost_rows.get(tid, []), dd, ev_map, csp)
        if tid in exp_rows:
            c = _merge(c, _curve_items(exp_rows[tid], dd, ev_map, None))
        if bid is not None:
            cb = _curve_items(cost_bl.get(code, []), dd, None, csp)
            if code in exp_bl:
                cb = _merge(cb, _curve_items(exp_bl[code], dd, None, None))
        else:
            cb = c
        cost_pv = _value_at(cb["planned"], dd) if cb["planned"] else 0.0
        if any(abs(v) > 1e-9 for v in (c["budget"], c["actual_qty"], c["remain_qty"], cb["budget"])):
            c_earned = _scaled(c["actual"], c["earned"])
            if c["earned"] > 0 and not c_earned and s_cur:
                c_earned = [(c["earned"], min(s_cur, dd), min(f_cur or dd, dd))]
            cost_acts.append([_r(c["budget"]), _r(c["earned"]), _r(c["actual_qty"]), _r(cost_pv), _r(c["remain_qty"]),
                              _r(cb["budget"])])
            cost_curves.append([_sparse(_cum(x, edges)) if x else None
                                for x in (cb["planned"], c_earned, c["actual"], c["remaining"])])
        else:
            cost_acts.append(None)
            cost_curves.append(None)
        # units by resource [budget, actual, remaining, baseline budget] and the labor curves
        ra: dict[int, list] = {}
        lab, lab_bl = [], []
        for r in unit_rows.get(tid, []):
            if r["rsrc_id"] is None:
                continue
            row = ra.setdefault(rsrc_of[r["rsrc_id"]], [0.0, 0.0, 0.0, 0.0])
            row[0] += float(r["target"])
            row[1] += float(r["actual"])
            row[2] += float(r["remain"])
            if r["rsrc_kind"] == "RT_Labor":
                lab.append(r)
        for r in (unit_bl.get(code, []) if bid is not None else unit_rows.get(tid, [])):
            if r["rsrc_id"] is None:
                continue
            ra.setdefault(rsrc_of[r["rsrc_id"]], [0.0, 0.0, 0.0, 0.0])[3] += float(r["target"])
            if r["rsrc_kind"] == "RT_Labor":
                lab_bl.append(r)
        assigns.append([[i, *(_r(v) for v in q)] for i, q in sorted(ra.items())] or None)
        if lab or lab_bl:
            lc, lb = _curve_items(lab, dd, None, usp), _curve_items(lab_bl, dd, None, usp)
            labor_acts.append([_r(lb["budget"]), _r(lc["budget"]), _r(lc["actual_qty"]), _r(lc["remain_qty"])])
            labor_curves.append([_sparse(_cum(x, edges)) if x else None
                                 for x in (lb["planned"], lc["actual"], lc["remaining"])])
        else:
            labor_acts.append(None)
            labor_curves.append(None)
        bs, bf = bl_dates.get(code, (None, None)) if bid is not None else (
            _db_dt(t["target_start_date"]), _db_dt(t["target_end_date"]))
        tf = _days(t["total_float_hr_cnt"], t["hpd"]) if st != 2 else None
        crit = 3 if st == 2 else 0 if tf is not None and tf <= 0 else 1 if tf is not None and tf <= near_days else 2
        pct = _ev_pct({**_ev_row(t), "wbs_id": t["wbs_id"]}, ev_map)
        acts.append([
            code, t["task_name"], TYPES.get(t["task_type"], 0), st, widx.get(t["wbs_id"], 0),
            [code_of_task[tid].get(k, len(c["values"]) - 1) for k, c in enumerate(code_types)], crit,
            _r(budget), _r(blw), _r(earned), _r(pv_dd), round(pct, 2),
            day(bs), day(bf), day(s_cur), day(f_cur), 1 if t["act_start_date"] else 0, 1 if t["act_end_date"] else 0,
            tf, wd(cal, bf, f_cur), wd(cal, bs, s_cur),
            _days(t["target_drtn_hr_cnt"], t["hpd"]), _days(t["remain_drtn_hr_cnt"], t["hpd"]),
            1 if t.get("driving_path_flag") == "Y" else 0, t.get("float_path"), t.get("float_path_order"),
        ])

    finish = _db_dt(prj.get("scd_end_date")) or max((_db_dt(t["early_end_date"]) for t in tasks
                                                      if t["early_end_date"]), default=None)
    bl_finish = max((f for _, f in bl_dates.values() if f), default=None) if bid is not None else None
    must = _db_dt(prj.get("plan_end_date"))
    if bid is not None and totals["bl_budget"] > 0 and abs(totals["budget"] / totals["bl_budget"] - 1) > 0.1:
        notes.append(_t("The baseline weighs {baseline:,.0f} in all and the project {project:,.0f} ({change:+.0f} %): "
                        "planned uses the baseline's weights and earned the project's, so the SPI also reflects that "
                        "change.", baseline=totals["bl_budget"], project=totals["budget"],
                        change=100 * (totals["budget"] / totals["bl_budget"] - 1)))
    if sp.counts.get("calendar_time"):
        notes.append(_t("{spans} spans without working time on their calendar are spread over calendar time.",
                        spans=sp.counts["calendar_time"]))
    if ev_map.get("unknown"):
        notes.append(_t("Unknown earned value techniques read as activity percent complete: {tokens}",
                        tokens=", ".join(ev_map["unknown"])))
    root = nodes[0]
    etc = _etc_setting(con, pid)
    if etc["unknown"]:
        notes.append(_t("Unknown estimate to complete technique {technique}: EAC uses AC + remaining cost.",
                        technique=etc["unknown"]))
    links = _links(con, pid, {t["task_id"]: k for k, t in enumerate(tasks)})
    return {
        "schema": SCHEMA,
        "meta": {"generator": generator or f"MCP for Primavera P6 {P6MCP_VERSION}", "p6mcp": P6MCP_VERSION,
                 "built": datetime.now().strftime("%Y-%m-%d %H:%M"), "source": source, "source_kind": source_kind,
                 "weight": {"measure": measure, "resource": resource, "label": wlabel},
                 "near_days": near_days, "notes": notes},
        "project": {"id": project, "name": root["wbs_name"], "dd": day(dd), "start": day(lo),
                    "finish": day(finish), "must_finish": day(must), "bl_finish": day(bl_finish),
                    "slip_wd": wd(pcal, bl_finish, finish), "must_wd": wd(pcal, must, finish),
                    "calendar": pcal.name if pcal else None, "hpd": hpd},
        "baseline": None if bprj is None else {"id": bprj["proj_short_name"],
                                               "dd": day(_db_dt(bprj.get("last_recalc_date")))},
        "totals": {k: _r(v) for k, v in totals.items()},
        "months": [day(e) for e in edges],
        "wbs": wbs,
        "codes": code_types,
        "fields": FIELDS,
        "acts": acts,
        "curves": curves,
        "cost": None if all(a is None for a in cost_acts) else {
            "currency": _currency(con), "technique": etc["technique"], "pf": etc["pf"],
            "formula": ETC_FORMULAS[etc["technique"]],
            "fields": ["bac", "ev", "ac", "pv", "rem", "blbac"], "acts": cost_acts, "curves": cost_curves},
        "labor": None if all(a is None for a in labor_acts) else {
            "unit": "h", "fields": ["blbudget", "budget", "actual", "remain"], "acts": labor_acts,
            "curves": labor_curves},
        "rsrc": rsrc,
        "assign": assigns,
        "links": links,
    }


def _ev_row(t: dict) -> dict:
    """The fields of an activity that _ev_pct reads (as a _measure_rows row), for its own % complete."""
    act = sum(float(t.get(f"act_{u}_qty") or 0) for u in ("work", "equip"))
    rem = sum(float(t.get(f"remain_{u}_qty") or 0) for u in ("work", "equip"))
    return {"pct_type": t.get("complete_pct_type"), "status_code": t["status_code"],
            "phys_complete_pct": t.get("phys_complete_pct"), "target_drtn_hr_cnt": t.get("target_drtn_hr_cnt"),
            "remain_drtn_hr_cnt": t.get("remain_drtn_hr_cnt"), "task_act": act, "task_remain": rem,
            "has_curve": False}
