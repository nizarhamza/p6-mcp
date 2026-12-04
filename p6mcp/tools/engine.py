"""CPM engine tools: validation against the last F9, what-if, schedule risk."""

from __future__ import annotations

import bisect
import copy
import json
from datetime import timedelta
from time import monotonic
from typing import Mapping, Optional, get_args

from p6mcp.core.constants import ACT_LINKS_CAP, CSTR_FINISH, _cstr_label, SQL_PAGE_BYTES, SUMMARY_TYPES
from p6mcp.registry import (
    ActivityId, CompareTo, CutPct, Explain, Limit, NonNegDays, Offset, ProjectId, RiskIterations, RiskPcts, RiskRanges,
    _tool, WhatIfEdits,
)
from p6mcp.registry import RiskCorrelations, RiskEvents, RiskTimeLimit, RiskWorkers
from p6mcp.core.db import _check_page, _connect, _days, _db_dt, _fmt_dt, _num, _prefer, _project_id, _slice
from p6mcp.core.editlog import _schedule_state
from p6mcp.core.read import _critical_clause
from p6mcp.core.engine import _cpm_load, _cpm_run, CPM_TF_TOL_H, CPM_TOL, CPM_TRUST, ENGINE_VERSION, _net_load
from p6mcp.core.analysis import HC_UNSCORED
from p6mcp.core.explain import (
    _cpm_compare, _cpm_context, _dcma_brief, _dcma_memory, _finish_ties, _fragnet_ctx, _fragnet_impact, _fragnet_items,
    _project_context, _stale_f9, _stale_view, _whatif_apply, _whatif_assumptions, WHATIF_CAVEAT, WHATIF_CUT_PCT,
)
from p6mcp.core.risk import (
    _pctl, RISK_CAVEAT, RISK_DEFAULT, RISK_ITERATIONS, _risk_pcts, _risk_ranges, RISK_SOURCES, _risk_udfs, RISK_WORK,
)
from p6mcp.core.reporting import _period_edges
from p6mcp.core.risk import (
    RISK_CAVEAT_MODEL, _risk_correlations, _risk_events, _risk_iterate, _risk_workers, _RiskSim,
)
from p6mcp.core.risk import _risk_deadline, _risk_time_limit, RISK_TIME_LIMIT
from p6mcp.messages import _t
# p6_out_of_sequence
import functools
from p6mcp.core.analysis import OOS_SQL
from p6mcp.core.constants import HPD_SQL, REL_TYPES, REL_TYPES_REV
from p6mcp.core.db import _alive, _cols
from p6mcp.core.engine import _h2m, LINK_FROM, LINK_TO, _shift_w, _wm
from p6mcp.core.explain import OOS_TEXT
from p6mcp.core.props import _sched_options
from p6mcp.core.leveling import LEVEL_TOL_H, _level_gaps, _remaining_delays
from p6mcp.tools.reporting import p6_resource_loading
from p6mcp.core.writes import (
    _act_update, _batch, _batch_commit, MAX_BATCH, _rel_delete, _rel_update, _write_session,
)
from p6mcp.messages import _join
from p6mcp.registry import OosFixAll, OosFixes


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_cpm_validate(project: ProjectId, offset: Offset = 0, limit: Limit = 50) -> dict:
    """Compare this server's CPM engine on the unchanged network with P6's last F9: early and late start and finish
    and total float of open activities (completed: early dates). match_rate = share of open activities identical on
    all five (dates within a minute, float within 3 minutes; a finish at a period end or the next work start is one
    instant, counts.finish_same_instant); trusted at >= 0.99 (p6_schedule_whatif and DCMA
    critical_path_test need it). Page of mismatched activities: differences (stored, engine; also as text),
    probable_cause, cause_class, evidence, inherited_from (the neighbour it inherits from), context (the inputs).
    cause_class: leveled (resource leveling moved the dates: p6_leveling_check), stale_f9 (changed after the last
    F9: dates out of date, not wrong), data (invalid input), engine
    (same inputs, another result: rule named), unknown (never guessed); cause_counts. stale_f9 / _detail: what
    changed since (press F9 or use a frozen copy before trusting it). Also project_context, other_fields (free
    float, longest path, float path; not in match_rate), rules, engine_version. Pages end early (page_note) past
    about 150 KB."""
    offset, limit = _check_page(offset, limit)
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")  # network, stored F9, update dates and links from one snapshot
    try:
        cpm, tk = _cpm_load(con, pid)  # copies of the cached network while the database is unchanged
        ev = _stale_f9(con, pid, cpm)
        net = _net_load(con, pid, tk)
    finally:
        con.rollback()
    state = _schedule_state(con, pid)
    t0 = monotonic()
    res = _cpm_run(cpm, tk)
    secs = round(monotonic() - t0, 2)
    cmp = _cpm_compare(cpm, res, state["stale"], not state["last_schedule_date"], ev)
    fm, end = cpm.finish(res)
    out = _slice(cmp.pop("rows"), offset, limit)
    if out["rows"]:
        net_e = copy.copy(net)  # the same network with the engine's dates: which link drives each engine date
        net_e.t = dict(net.t)
        for n in cpm.t:
            if n in net.t:
                net_e.t[n] = {**net.t[n], **{k: res[n][k] for k in ("es", "ef", "ls", "lf")}}
        size = 0
        for i, r in enumerate(out["rows"]):
            r["context"] = _cpm_context(cpm, res, net, net_e, r["_tid"], r["differences"])
            size += len(json.dumps(r, indent=2, default=str)) + 4
            if size > SQL_PAGE_BYTES and i:  # a page stays under the client budget: the next page continues
                out.update(rows=out["rows"][:i], returned=i, next_offset=offset + i,
                           page_note=_t("page ended after {n} rows (about {bytes} bytes with their context): pass "
                                        "next_offset for the next page", n=i, bytes=SQL_PAGE_BYTES))
                break
    for r in out["rows"]:
        r.pop("_tid", None)
    out.setdefault("page_note", None)
    out.update(project=project, **cmp, trusted=cmp["match_rate"] is not None and cmp["match_rate"] >= CPM_TRUST,
               stale_f9=ev["stale"], stale_f9_detail=_stale_view(ev, cpm), project_context=_project_context(cpm, ev),
               project_finish={"engine": _fmt_dt(end), "stored": cpm.prj["scd_end_date"],
                               "finish_activity": fm and fm["task_code"]},
               options={k: cpm.opts.get(k) for k in ("sched_retained_logic", "sched_progress_override",
                                                      "sched_lag_early_start_flag", "sched_calendar_on_relationship_lag",
                                                      "sched_float_type", "sched_use_project_end_date_for_float",
                                                      "sched_use_expect_end_flag", "sched_open_critical_flag")},
               seconds=secs, schedule_state=state, engine_version=ENGINE_VERSION,
               rules=_t("P6 25.12 rules measured on 107 parity cases (engine version 23): every status placed, "
                        "out-of-sequence modes, lag from progressed predecessors, calendars per activity and lag rule, "
                        "planned start and resume dates, constraints and pairs, ALAP, LOE, WBS summary, resource "
                        "dependent activities on their resources' calendars, expected finish, open ends, total float "
                        "per sched_float_type, free float, longest path, float paths; resource leveling not modelled"))
    return out


WHATIF_REFERENCE = {  # explain=True: the reference text of the what-if (English, as the tool descriptions)
    "edits": "applied in order: add, delete or update links, durations, constraints, new activities; lag days and "
             "durations in days of the lag rule and activity calendars.",
    "compare_to": "'current' (P6's last F9 as stored) or 'engine' (the engine on the unchanged network: isolates the "
                  "edits from any engine difference).",
    "project_finish": "{before, after, delta_cd (calendar days), delta_wd (working days of the finish activity)}.",
    "milestones": "given, else the finish activity and every constrained activity, with finish and total float before "
                  "/ after.",
    "float_change": "open activities (LOE and WBS summary left out) critical and with negative float before and after "
                    "under the project's critical definition (total float threshold, or the longest path the engine "
                    "computes), became_critical (count and up to 50 rows by float after) and no_longer_critical.",
    "longest_path_change": "open activities that joined (up to 50 rows) or left the longest path.",
    "rows": "page of changed activities (early dates or total float moved by more than a minute), largest finish "
            "change first.",
    "engine": "match rate of the unchanged network against the F9 (trusted at 0.99); engine_version.",
    "assumptions": "flags only, the run is never refused: duration_cuts (cut by more than max_cut_pct, default 30, of "
                   "the original or remaining duration), open_ends (open activities left without a predecessor or "
                   "successor, or without a link to their start or from their finish, by a deleted or retyped link), "
                   "hard_constraints (new mandatory, must or no later than constraints), negative_lags, ss_zero_lag "
                   "(with starts_together and overlap_d), near_critical (became near critical: total float within "
                   "near_critical_days, default 10, of the critical limit), finish_convergence (links driving the "
                   "activities on the project finish, before and after), flag_count, and dcma: p6_health_check's "
                   "DCMA checks before and after the edits, in memory with no snapshot (failed_before, failed_after, "
                   "newly_failed, no_longer_failed, changed; dcma=False skips them). The caveat says the dates are "
                   "calculated the way P6 would, not checked against crews, materials or access.",
    "fragnet": "add_activity edits add new activities in memory only (a new Activity ID, name, original_days in days "
               "of calendar (default the project calendar), task_type TT_Task / TT_Mile / TT_FinMile, wbs code "
               "(default the project node), optional constraint); add_link then links them to each other or to "
               "existing activities (a link that closes a loop is refused with the loop). The result adds fragnet: "
               "activities (engine dates, total and free float, critical, links, driven_by, drives_finish), impact "
               "(project finish and milestones before / after, delay_cd and delay_wd in working days of the project "
               "calendar; milestones given, else every open milestone) and driving_path (the chain whose "
               "relationships set the dates, from the fragnet to the project finish). Fragnet activities count as "
               "new activities in the assumptions and DCMA blocks; the changed rows and float_change cover the "
               "existing activities.",
}


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_schedule_whatif(project: ProjectId, edits: WhatIfEdits, compare_to: CompareTo = "current",
                       milestones: Optional[list[ActivityId]] = None, offset: Offset = 0, limit: Limit = 50,
                       max_cut_pct: CutPct = WHATIF_CUT_PCT, near_critical_days: NonNegDays = 10,
                       dcma: bool = True, explain: Explain = False) -> dict:
    """What-if scheduling in memory (the database is never written): applies the edits in order, runs this
    server's CPM engine and compares with compare_to: 'current' (P6's last F9) or 'engine' (the engine on the
    unchanged network: isolates the edits). Result: project_finish {before, after, delta_cd, delta_wd}; milestones
    (given, else the finish activity and the constrained ones) before / after; float_change (became and no longer
    critical, negative float); longest_path_change; a page of changed activities, largest finish change first;
    engine match rate (trusted at 0.99); assumptions a reviewer would question (duration cuts above max_cut_pct,
    open ends, hard constraints, negative lags, SS zero lag, near critical within near_critical_days, finish
    convergence; DCMA checks before and after unless dcma=False); caveat. add_activity edits make a fragnet (time
    impact analysis): fragnet {activities, impact, driving_path, insert_items: the fragnet as p6_add_activities
    items, to write it once approved}. explain=True adds reference: the definition of every output. Changes for
    real: the write tools, then F9 in P6."""
    if compare_to not in get_args(CompareTo):
        raise ValueError(_t("compare_to must be current or engine"))
    if not isinstance(edits, (list, tuple)) or not edits:
        raise ValueError(_t("edits: a list of at least one edit"))
    cut, near = _num(max_cut_pct), _num(near_critical_days)
    if cut is None or not 0 <= cut <= 100:
        raise ValueError(_t("max_cut_pct must be a number from 0 to 100"))
    if near is None or near < 0:
        raise ValueError(_t("near_critical_days must be 0 or more"))
    frag = any(isinstance(e, Mapping) and e.get("op") == "add_activity" for e in edits)
    need_ctx = frag or any(isinstance(e, Mapping) and e.get("op") == "calendar" for e in edits)
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")
    try:
        base, tk = _cpm_load(con, pid)
        thr_h, used = _critical_clause(con, pid, "project", None)[3:5]
        ctx = {**_fragnet_ctx(con, pid), "fragnet": frag} if need_ctx else None
    finally:
        con.rollback()
    state = _schedule_state(con, pid)
    d0: dict = {}
    r0 = _cpm_run(base, tk, d0)
    chk = _cpm_compare(base, r0, state["stale"])
    trial = base.copy()
    if ctx is not None:
        trial.code, trial.frag_ctx = dict(base.code), ctx  # fragnet activities: in the trial network only
    done, trace = [], []
    for i, e in enumerate(edits):
        if not isinstance(e, Mapping):
            raise ValueError(_t("edit {i}: an object with op", i=i))
        k = len(trace)
        try:
            done.append(_whatif_apply(trial, e, trace))
        except ValueError as err:
            raise ValueError(_t("edit {i} ({op}): {err}", i=i, op=e.get("op"), err=str(err))) from None
        for t in trace[k:]:
            t["edit"] = done[-1]
    d1: dict = {}
    r1 = trial.run(d1)
    T = base.t
    if compare_to == "current":
        before = {n: {"es": d["early_start_date"], "ef": d["early_end_date"], "tf_h": None if d["total_float_hr_cnt"] is None
                      else float(d["total_float_hr_cnt"])} for n, d in T.items()}
        fin_before = _db_dt(base.prj["scd_end_date"])
    else:
        before = r0
        fin_before = base.finish(r0)[1]
    fm, fin_after = trial.finish(r1)
    fcal = fm["cal"] if fm and fm["cal"] and not fm["cal"].error else None
    delta = lambda a, b: None if a is None or b is None else round((b - a).total_seconds() / 86400, 2)  # noqa: E731
    wd = lambda a, b: None if a is None or b is None or fcal is None else round(fcal.work_days(a, b), 2)  # noqa: E731
    fm0 = base.finish(r0)[0]
    keys = list(dict.fromkeys(milestones or [c for c in [x["task_code"] for x in (fm0, fm) if x] + sorted(
        d["task_code"] for d in trial.t.values() if d["cstr_type"] and d["status_code"] != "TK_Complete")
        if c in base.code]))
    ms = []
    for code in keys:
        if code not in base.code:
            raise ValueError(_t("milestones: activity {code} is a fragnet activity: its dates are in "
                                "fragnet.activities", code=code) if code in trial.code else
                             _t("milestones: activity {code} not found in project {project}", code=code, project=project))
        n = base.code[code]
        b, a = before[n], r1[n]
        ms.append({"task_code": code, "task_name": T[n]["task_name"], "finish_before": b["ef"] and _fmt_dt(b["ef"]),
                   "finish_after": _fmt_dt(a["ef"]), "delta_cd": delta(b["ef"], a["ef"]),
                   "total_float_d_before": _days(b["tf_h"], T[n]["hpd"]), "total_float_d_after": _days(a["tf_h"], T[n]["hpd"])})
    changed = []
    for n, d in T.items():
        b, a = before[n], r1[n]
        moved = any(b[k] is None or abs(a[k] - b[k]) > CPM_TOL for k in ("es", "ef"))
        tfm = (b["tf_h"] is None) != (a["tf_h"] is None) or (b["tf_h"] is not None and abs(a["tf_h"] - b["tf_h"]) > CPM_TF_TOL_H)
        if moved or tfm:
            changed.append({"task_code": d["task_code"], "task_name": d["task_name"], "status_code": d["status_code"],
                            "early_start_before": b["es"] and _fmt_dt(b["es"]), "early_start_after": _fmt_dt(a["es"]),
                            "early_finish_before": b["ef"] and _fmt_dt(b["ef"]), "early_finish_after": _fmt_dt(a["ef"]),
                            "finish_delta_cd": delta(b["ef"], a["ef"]),
                            "total_float_d_before": _days(b["tf_h"], d["hpd"]), "total_float_d_after": _days(a["tf_h"], d["hpd"])})
    changed.sort(key=lambda r: (-abs(r["finish_delta_cd"] or 0), r["task_code"]))
    lim = float(thr_h or 0) if used == "total_float" else 0.0
    is_open = lambda d: d["status_code"] != "TK_Complete" and d["task_type"] not in SUMMARY_TYPES  # noqa: E731
    lp_before = (lambda n: T[n].get("driving_path_flag") == "Y") if compare_to == "current" \
        else (lambda n: r0[n]["longest"])  # noqa: E731
    if used == "total_float":
        crit_b = lambda n: before[n]["tf_h"] is not None and before[n]["tf_h"] <= lim + CPM_TF_TOL_H  # noqa: E731
        crit_a = lambda n: r1[n]["tf_h"] is not None and r1[n]["tf_h"] <= lim + CPM_TF_TOL_H  # noqa: E731
    else:
        crit_b, crit_a = lp_before, (lambda n: r1[n]["longest"])
    neg = lambda tf: tf is not None and tf < -CPM_TF_TOL_H  # noqa: E731
    opn = [n for n, d in T.items() if is_open(d)]
    row = lambda n: {"task_code": T[n]["task_code"], "task_name": T[n]["task_name"],  # noqa: E731
                     "total_float_d_before": _days(before[n]["tf_h"], T[n]["hpd"]),
                     "total_float_d_after": _days(r1[n]["tf_h"], T[n]["hpd"])}
    tf_key = lambda r: (r["total_float_d_after"] if r["total_float_d_after"] is not None else 0, r["task_code"])  # noqa: E731
    became = sorted((row(n) for n in opn if crit_a(n) and not crit_b(n)), key=tf_key)
    joined = sorted((row(n) for n in opn if r1[n]["longest"] and not lp_before(n)), key=tf_key)
    float_change = {"definition": _t("total float <= {limit:g} h; open activities, LOE and WBS summary left out",
                                     limit=lim) if used == "total_float" else
                    _t("on the longest path (the project's critical definition); open activities, LOE and WBS summary "
                       "left out"),
                    "critical_before": sum(bool(crit_b(n)) for n in opn),
                    "critical_after": sum(bool(crit_a(n)) for n in opn),
                    "negative_float_before": sum(neg(before[n]["tf_h"]) for n in opn),
                    "negative_float_after": sum(neg(r1[n]["tf_h"]) for n in opn),
                    "became_critical": len(became), "became_critical_rows": became[:ACT_LINKS_CAP],
                    "no_longer_critical": sum(bool(crit_b(n)) and not crit_a(n) for n in opn)}
    longest_change = {"joined": len(joined), "joined_rows": joined[:ACT_LINKS_CAP],
                      "left": sum(bool(lp_before(n)) and not r1[n]["longest"] for n in opn),
                      "on_path_after": sum(bool(r1[n]["longest"]) for n in opn)}
    assumptions = _whatif_assumptions(base, trial, before, r1, trace, crit_b, crit_a, opn, cut, near, lim,
                                      _finish_ties(base, r0, d0), _finish_ties(trial, r1, d1))
    if dcma:
        cb, src = _dcma_memory(pid, base, r0) if compare_to == "engine" else \
            _dcma_memory(pid, stored=(base, r0, chk["match_rate"]))
        ca = _dcma_memory(pid, trial, r1)[0]
        fb, fa = ([k for k, v in c.items() if v["pass"] is False and k not in HC_UNSCORED] for c in (cb, ca))
        assumptions["dcma"] = {
            "before": _dcma_brief(cb), "after": _dcma_brief(ca), "failed_before": fb, "failed_after": fa,
            "newly_failed": [k for k in fa if k not in fb], "no_longer_failed": [k for k in fb if k not in fa],
            "changed": [k for k in ca if k in cb and any(ca[k].get(f) != cb[k].get(f) for f in ("count", "pct", "value", "pass"))],
            "threshold_source": src,
            "note": _t("p6_health_check's DCMA checks (project settings, project baseline, remaining durations) run "
                       "in memory, no snapshot saved: before = P6's last F9 as stored, after = the edited network "
                       "with the engine's dates (critical path test rerun on it)") if compare_to == "current" else
                    _t("p6_health_check's DCMA checks (project settings, project baseline, remaining durations) run "
                       "in memory, no snapshot saved: before = the engine on the unchanged network, after = the "
                       "edited network with the engine's dates (critical path test rerun on it)")}
    else:
        assumptions["dcma"] = None
    out = _slice(changed, offset, limit)
    if frag:
        out["fragnet"] = _fragnet_impact(base, trial, before, fin_before, r1, d1, crit_a, milestones,
                                         _t("P6's last F9 as stored") if compare_to == "current"
                                         else _t("the engine on the unchanged network"))
        out["fragnet"]["insert_items"] = _fragnet_items(edits, out["fragnet"]["activities"])
    out.update(project=project, edits=done, compare_to=compare_to,
               project_finish={"before": fin_before and _fmt_dt(fin_before), "after": _fmt_dt(fin_after),
                               "delta_cd": delta(fin_before, fin_after), "delta_wd": wd(fin_before, fin_after),
                               "finish_activity": fm and fm["task_code"]},
               milestones=ms, float_change=float_change, longest_path_change=longest_change,
               assumptions=assumptions, caveat=WHATIF_CAVEAT,
               engine={"match_rate": chk["match_rate"], "trusted": chk["match_rate"] is not None
                                      and chk["match_rate"] >= CPM_TRUST, "open_mismatched": chk["counts"]["open_mismatched"]},
               engine_version=ENGINE_VERSION, schedule_state=state,
               note=_t("In memory only: nothing was written. ") if compare_to == "engine" else
               _t("In memory only: nothing was written. Before = P6's last F9; with an engine mismatch, "
                  "compare_to='engine' isolates the edits."))
    if explain:
        out["reference"] = WHATIF_REFERENCE
    return out


RISK_REFERENCE = {  # explain=True: the reference text of the risk tool (English, as the tool descriptions)
    "draws": "each iteration draws the remaining duration of every open activity (not completed, not a milestone, LOE "
             "or WBS summary) from a triangular range, then runs the forward pass of this server's CPM engine (the "
             "one of p6_schedule_whatif: activity calendars, link types, lag calendar rule, constraints, data date, "
             "progress). Activities whose duration cannot move (expected finish in use, mandatory finish) are not "
             "drawn.",
    "ranges": "in % of the remaining duration: default_range (default min 85, mode 100, max 135), ranges= by task_code, "
              "activity code value (code_type + code_value) or WBS (deepest node wins), and udf_optimistic / "
              "udf_most_likely / udf_pessimistic (number UDFs in days of the activity calendar, used for the "
              "activities that have all three); precedence UDF, task, code, WBS, default.",
    "correlations": "groups (task_codes, wbs, or code_type + code_value) with a coefficient 0 to 1: the draws of a "
                    "group share one normal factor per iteration (Gaussian copula, the rank correlation of two members "
                    "is close to the coefficient; 1 = the same percentile of each range; an activity in two groups "
                    "keeps the first).",
    "risks": "discrete events {id, name, probability 0 to 1, impact {add_days (a number or min / likely / max, days of "
             "each activity's calendar, negative for an opportunity), task_codes, wbs or code_type + code_value}}: "
             "when one fires (independently, each iteration) its days are added to the remaining duration of its "
             "activities. use_p6_risks: list the project's P6 risks (P6 stores their probability and impact as scale "
             "levels): one is simulated when risks= quantifies its Risk ID, on its assigned activities when the "
             "impact has no selector.",
    "iterations": "default 1000, clamped to 100..5000, then to at most 1,500,000 activity passes (iterations_requested "
                  "and iterations_note say so); seed (default 1) makes the run repeatable: the same project, "
                  "arguments and seed give the same output, whatever workers is. workers: processes sharing the "
                  "iterations (default min(4, CPUs - 1), 1 = none); with the default, a short calibration in the "
                  "server process decides whether workers would finish sooner (parallel says how many ran and "
                  "why). time_limit: seconds for the whole call (default 45, 0 = no limit); when it is reached "
                  "the run stops after a whole iteration and every figure uses the iterations done "
                  "(iterations_done, time_limit_note); they are the first iterations of the unlimited run.",
    "deterministic": "the engine on unchanged durations (finish, finish_activity and its name, stored_finish = P6's "
                     "last F9).",
    "finish": "p10, p50, p80, p90, min, max of the project finish (latest early finish, LOE and WBS summary left "
              "out; nearest-rank percentiles).",
    "on_time_probability": "deterministic_pct (finish at or before the deterministic one) and must_finish_pct (at or "
                           "before the must finish by date; None without one). p80_buffer_wd: working days of the "
                           "project calendar from the deterministic finish to p80.",
    "milestones": "given, else the finish activity and every open constrained activity: deterministic, p10 to p90 of "
                  "its finish, on_time_pct, constraint, constraint_date, by_constraint_pct (its constrained date, "
                  "start or finish, at or before the constraint date), p80_buffer_wd (its calendar).",
    "histogram": "weeks (P6 week start day) with count, pct, cum_pct.",
    "risk_events": "ranked: fired / fired_pct, mean finish delay in working days (from the deterministic finish) when "
                   "it fired and when not, finish_impact_wd (their difference), expected_delay_wd (impact x fired "
                   "share) and share_pct (of the positive expected delays).",
    "rows": "page of drivers by criticality: open activities that sat on the critical path of at least one iteration "
            "(the walk back from the project finish along the links that set each start or finish), "
            "criticality_index (share of iterations, 0 to 1) and criticality_pct, on_deterministic_path, "
            "total_float_d and rem_dur_d (stored), min_d / mode_d / max_d drawn (days of its calendar) and "
            "range_source.",
    "engine": "match rate of the unchanged network against the last F9 and a warning below 0.99 (see "
              "p6_cpm_validate); engine_version; distribution: what was drawn and the correlation groups; caveat: what "
              "this estimate leaves out. A logic loop is refused, as P6 does.",
}


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_schedule_risk(project: ProjectId, iterations: RiskIterations = 1000, seed: int = 1,
                     milestones: Optional[list[ActivityId]] = None, default_range: Optional[RiskPcts] = None,
                     ranges: Optional[RiskRanges] = None, udf_optimistic: Optional[str] = None,
                     udf_most_likely: Optional[str] = None, udf_pessimistic: Optional[str] = None,
                     correlations: Optional[RiskCorrelations] = None, risks: Optional[RiskEvents] = None,
                     use_p6_risks: bool = False, workers: Optional[RiskWorkers] = None,
                     time_limit: RiskTimeLimit = RISK_TIME_LIMIT, offset: Offset = 0, limit: Limit = 50, explain: Explain = False) -> dict:
    """Monte Carlo schedule risk in memory (the database is never written): each iteration draws the remaining
    duration of every open activity from a triangular range and runs this server's CPM engine forward. Ranges in %
    of the remaining duration: default_range (default 85 / 100 / 135), ranges, or three number UDFs in days
    (udf_optimistic, udf_most_likely, udf_pessimistic); precedence UDF, task, code, WBS, default. correlations, and
    risks (events whose days are added when they fire); use_p6_risks lists the project's P6 risks (simulated when
    risks= quantifies their Risk ID). seed makes the output repeatable whatever workers. time_limit (seconds, default 45, 0 = none) stops the run after a whole iteration: every figure then uses iterations_done. Result: deterministic
    finish, finish p10 to p90, on_time_probability, p80_buffer_wd, milestones (given, else the finish and the open
    constrained activities), histogram, ranked risk_events, a page of drivers by criticality index, engine match
    rate, caveat. explain=True adds reference: every definition. A logic loop is refused."""
    offset, limit = _check_page(offset, limit)
    try:
        n_req, seed = int(iterations), int(seed)
    except (TypeError, ValueError):
        raise ValueError(_t("iterations and seed must be whole numbers")) from None
    labels = [udf_optimistic, udf_most_likely, udf_pessimistic]
    if any(labels) and not all(labels):
        raise ValueError(_t("udf_optimistic, udf_most_likely and udf_pessimistic go together: give all three or none"))
    dflt = RISK_DEFAULT if default_range is None else _risk_pcts(default_range, "default_range")
    n_workers = _risk_workers(workers)
    t_limit = _risk_time_limit(time_limit)
    deadline = _risk_deadline(t_limit)
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")  # network, ranges, groups, risks and UDF values from one snapshot
    try:
        cpm, tk = _cpm_load(con, pid)
        assign, echo = _risk_ranges(con, pid, cpm, ranges)
        uvals, uinfo = _risk_udfs(con, pid, labels) if all(labels) else ({}, None)
        cache: dict = {}
        member, coef, cecho = _risk_correlations(con, pid, cpm, correlations, cache)
        events, p6_block = _risk_events(con, pid, cpm, risks, bool(use_p6_risks), cache)
        week_day = _prefer(con, "week_start_day_num") or 1
    finally:
        con.rollback()
    state = _schedule_state(con, pid)
    full = _cpm_run(cpm, tk)  # refuses a logic loop and a missing data date
    chk = _cpm_compare(cpm, full, state["stale"])
    plan, T = cpm.plan(), cpm.t
    dist: dict[int, tuple] = {}  # task_id -> (low, high, mode hours, source)
    fixed = 0
    for n in sorted(T):
        d = T[n]
        if d["status_code"] == "TK_Complete" or d["task_type"] in ("TT_LOE", "TT_WBS", "TT_Mile", "TT_FinMile"):
            continue
        if cpm.duration_fixed(d):
            fixed += 1
            continue
        hpd = d["hpd"] or 8.0
        if n in uvals:
            lo, mo, hi = (x * hpd for x in uvals[n])
            src = "udf"
        else:
            src, pcts, i = assign.get(n, ("default", dflt, None))
            if i is not None:
                echo[i]["applied"] += 1
            lo, mo, hi = (d["rem"] * x / 100 for x in pcts)
        dist[n] = (lo, hi, mo, src)
        if n in member:
            cecho[member[n]]["applied"] += 1
    sampled = list(dist)
    affected, stack = set(sampled), list(sampled)  # what a draw can move: the drawn activities and their successors
    while stack:
        for lk, *_ in plan["by_p"].get(stack.pop(), ()):
            if lk["succ"] not in affected:
                affected.add(lk["succ"])
                stack.append(lk["succ"])
    sub = [n for n in plan["order"] if n in affected]
    cap = max(RISK_ITERATIONS[0], RISK_WORK // max(1, len(sub)))
    n_iter = min(max(n_req, RISK_ITERATIONS[0]), RISK_ITERATIONS[1], cap)
    base_drv: dict = {}
    base = cpm.forward(plan, drivers=base_drv)
    own = [n for n in T if T[n]["task_type"] not in ("TT_LOE", "TT_WBS")]
    own_sub = [n for n in own if n in affected]
    own_fixed = [n for n in own if n not in affected]
    fixed_end = max((base[n]["ef"] for n in own_fixed), default=cpm.dd)
    fixed_top = [n for n in own_fixed if base[n]["ef"] >= fixed_end - CPM_TOL]
    counted = {n for n in own if T[n]["status_code"] != "TK_Complete"}  # open activities get a criticality index
    det_end = max(fixed_end, max((base[n]["ef"] for n in own_sub), default=fixed_end))
    fm0 = cpm.finish(full)[0]
    keys = list(dict.fromkeys(milestones or ([fm0["task_code"]] if fm0 else []) + sorted(
        d["task_code"] for d in T.values() if d["cstr_type"] and d["status_code"] != "TK_Complete")))
    for code in keys:
        if code not in cpm.code:
            raise ValueError(_t("milestones: activity {code} not found in project {project}", code=code, project=project))
    mids = [cpm.code[c] for c in keys]
    sim = _RiskSim(cpm, plan, base, base_drv, dist, affected, sub, own_sub, fixed_end, fixed_top, counted, mids, seed,
                   member, coef, events)
    det_path = sim.path(base, base_drv, det_end)
    runs, par = _risk_iterate(sim, n_iter, n_workers, chosen=workers is not None, deadline=deadline)
    ends, crit, ms_vals, fired = runs["ends"], runs["crit"], runs["ms"], runs["fired"]
    n_done = len(ends)  # fewer than n_iter when the time limit stopped the run: every figure uses these
    pct = lambda k: round(100 * k / n_done, 2)  # noqa: E731
    pcal = cpm.pcal if cpm.pcal is not None and not cpm.pcal.error else None
    ev_rows = []
    if events:
        slip = [None if pcal is None else pcal.work_days(det_end, e) for e in ends]
        mean = lambda xs: None if not xs or pcal is None else sum(xs) / len(xs)  # noqa: E731
        r2 = lambda x: None if x is None else round(x, 2) + 0.0  # noqa: E731
        for k, e in enumerate(events):
            hit = [(f >> k) & 1 for f in fired]
            nf = sum(hit)
            m_f = mean([s for s, h in zip(slip, hit, strict=True) if h])
            m_n = mean([s for s, h in zip(slip, hit, strict=True) if not h])
            impact = None if m_f is None or m_n is None else m_f - m_n
            applied = len(e["ids"] & dist.keys())
            lo, mo, hi = e["days"]
            ev_rows.append({"id": e["id"], "name": e["name"], "source": e["source"], "probability": e["probability"],
                            "add_days": {"min": lo, "likely": mo, "max": hi}, "selector": e["selector"],
                            "activities": applied, "activities_not_drawn": len(e["ids"]) - applied,
                            "fired": nf, "fired_pct": pct(nf), "mean_delay_fired_wd": r2(m_f),
                            "mean_delay_not_fired_wd": r2(m_n), "finish_impact_wd": r2(impact),
                            "expected_delay_wd": r2(None if impact is None else impact * nf / n_done),
                            "_x": None if impact is None else impact * nf / n_done})
        pos = sum(x["_x"] for x in ev_rows if x["_x"] is not None and x["_x"] > 0)
        ev_rows.sort(key=lambda x: (x["_x"] is None, -(x["_x"] or 0.0), x["id"]))
        for rank, x in enumerate(ev_rows, 1):
            v = x.pop("_x")
            x["share_pct"] = None if v is None or pos <= 0 else round(100 * max(v, 0.0) / pos, 2) + 0.0
            x["rank"] = rank
    ends.sort()
    p80 = _pctl(ends, 80)
    ms_rows = []
    for m in mids:
        d, v = T[m], ms_vals[m]
        fins = sorted(x[1] for x in v)
        det = base[m]["ef"]
        cal = d["cal"] if d["cal"] is not None and not d["cal"].error else None
        cdt = d["cstr_date"] if d["cstr_type"] and d["status_code"] != "TK_Complete" else None
        side = 1 if d["cstr_type"] in CSTR_FINISH else 0
        ms_rows.append({"task_code": d["task_code"], "task_name": d["task_name"], "task_type": d["task_type"],
                        "deterministic": _fmt_dt(det), **{f"p{p}": _fmt_dt(_pctl(fins, p)) for p in (10, 50, 80, 90)},
                        "on_time_pct": pct(sum(x <= det + CPM_TOL for x in fins)),
                        "constraint": _cstr_label(d["cstr_type"]) if cdt else None,
                        "constraint_date": cdt and _fmt_dt(cdt),
                        "by_constraint_pct": None if cdt is None else pct(sum(x[side] <= cdt + CPM_TOL for x in v)),
                        "p80_buffer_wd": None if cal is None else round(cal.work_days(det, _pctl(fins, 80)), 2) + 0.0})
    edges = _period_edges(ends[0], ends[-1], "week", week_day)
    hist, cum = [], 0
    for a, b in zip(edges, edges[1:], strict=False):
        k = bisect.bisect_left(ends, b) - bisect.bisect_left(ends, a)
        cum += k
        hist.append({"week_start": a.date().isoformat(), "week_end": (b - timedelta(days=1)).date().isoformat(),
                     "count": k, "pct": pct(k), "cum_pct": pct(cum)})
    rows = []
    for n, k in sorted(crit.items(), key=lambda e: (-e[1], T[e[0]]["task_code"], e[0])):
        d, hpd = T[n], T[n]["hpd"] or 8.0
        lo, hi, mo, src = dist.get(n, (None, None, None, "milestone" if d["task_type"] in ("TT_Mile", "TT_FinMile")
                                       else "duration_fixed"))
        rows.append({"task_code": d["task_code"], "task_name": d["task_name"], "task_type": d["task_type"],
                     "status_code": d["status_code"], "criticality_index": round(k / n_done, 4),
                     "criticality_pct": pct(k), "on_deterministic_path": n in det_path,
                     "total_float_d": _days(d["total_float_hr_cnt"], hpd), "rem_dur_d": _days(d["rem"], hpd),
                     "min_d": _days(lo, hpd), "mode_d": _days(mo, hpd), "max_d": _days(hi, hpd), "range_source": src})
    must = cpm.must
    out = _slice(rows, offset, limit)
    out.update(project=project, iterations=n_done, iterations_done=n_done, iterations_requested=n_req, seed=seed,
               time_limit=t_limit, time_limit_note=None, engine_version=ENGINE_VERSION,
               engine={"match_rate": chk["match_rate"], "trusted": chk["match_rate"] is not None
                       and chk["match_rate"] >= CPM_TRUST, "open_mismatched": chk["counts"]["open_mismatched"],
                       "warning": None if chk["match_rate"] is not None and chk["match_rate"] >= CPM_TRUST else (
                           _t("The engine matches the last F9 on {match_rate} of the open activities (needs "
                              "{CPM_TRUST}): the simulated dates may not follow P6's; see p6_cpm_validate.",
                              match_rate=chk['match_rate'], CPM_TRUST=CPM_TRUST))},
               distribution={"default": dict(zip(("min_pct", "mode_pct", "max_pct"), dflt, strict=False)), "ranges": echo,
                             "udfs": uinfo, "counts": {"drawn": len(dist), **{s: sum(1 for x in dist.values()
                                                                                      if x[3] == s) for s in RISK_SOURCES},
                                                       "duration_fixed": fixed, "recomputed_per_iteration": len(sub),
                                                       "correlated": sum(1 for c in sim.corr if c is not None)},
                             "correlations": cecho},
               deterministic={"finish": _fmt_dt(det_end), "finish_activity": fm0 and fm0["task_code"],
                              "finish_activity_name": fm0 and fm0["task_name"], "stored_finish": cpm.prj["scd_end_date"]},
               finish={**{f"p{p}": _fmt_dt(_pctl(ends, p)) for p in (10, 50, 80, 90)}, "min": _fmt_dt(ends[0]),
                       "max": _fmt_dt(ends[-1])},
               must_finish=cpm.prj["plan_end_date"],
               on_time_probability={"deterministic_pct": pct(sum(e <= det_end + CPM_TOL for e in ends)),
                                    "must_finish_pct": None if must is None else pct(sum(e <= must + CPM_TOL for e in ends))},
               p80_buffer_wd=None if pcal is None else round(pcal.work_days(det_end, p80), 2) + 0.0,
               milestones=ms_rows, histogram=hist, risk_events=ev_rows, p6_risks=p6_block,
               caveat=RISK_CAVEAT_MODEL if correlations or risks else RISK_CAVEAT, iterations_note=None,
               parallel={"workers_requested": n_workers, **par}, schedule_state=state)
    if n_iter < min(max(n_req, RISK_ITERATIONS[0]), RISK_ITERATIONS[1]):
        out["iterations_note"] = _t("{n} iterations instead of {requested}: {acts} activities are recomputed per "
                                    "iteration and a run is capped at {cap:,} activity passes", n=n_iter,
                                    requested=n_req, acts=len(sub), cap=RISK_WORK)
    elif n_iter != n_req:
        out["iterations_note"] = _t("iterations clamped to {min}..{max}", min=RISK_ITERATIONS[0],
                                    max=RISK_ITERATIONS[1])
    if n_done < n_iter:
        out["time_limit_note"] = _t("The time limit of {limit:g} s stopped the run after {done} of {n} iterations: "
                                    "every figure uses those {done}. Give a larger time_limit, or time_limit=0 for no "
                                    "limit, to run them all.", limit=t_limit, done=n_done, n=n_iter)
    if explain:
        out["reference"] = RISK_REFERENCE
    return out


# ----------------------------------------------------------------- out-of-sequence proposals (p6_out_of_sequence)
# The P6 out-of-sequence options as (sched_retained_logic, sched_progress_override), in result order. A project that
# stores both flags Y is shown as its own current option ("both") beside the three.
OOS_MODES = {"retained": ("Y", "N"), "override": ("N", "Y"), "actual": ("N", "N")}
OOS_KEYS = {"retained": "retained_logic", "override": "progress_override", "actual": "actual_dates",
            "both": "both_flags_y"}
OOS_METHOD = ("One engine run of the whole project per option (the current option and the others), in memory. A row "
              "reads its two activities in those runs: its effect is the effect of the option on the whole project, "
              "with every out-of-sequence link at once, not of that link alone. To measure one fix alone, pass its "
              "whatif edits to p6_schedule_whatif.")
OOS_NOTE = ("Proposals only: nothing was written. Each proposal gives the write tool and the arguments that would "
            "apply it (dry run first, then F9 in P6). The dates of record_predecessor_progress are the latest the "
            "link allows: replace them with the real dates.")
OOS_ROW_KEYS = ("_x", "_p", "_s", "_lc")


def _oos_links(con, pid: int) -> list[dict]:
    """The out-of-sequence links of p6_progress_check (OOS_SQL, summary activities at neither end) with the
    predecessor's columns (it may be in another project), in task_pred_id order."""
    al = functools.partial(_alive, con)
    orig = "p.target_drtn_hr_cnt" if "target_drtn_hr_cnt" in _cols(con, "TASK") else "NULL"
    frm = ("FROM TASKPRED r JOIN TASK t ON t.task_id = r.task_id JOIN TASK p ON p.task_id = r.pred_task_id "
           "LEFT JOIN PROJECT pp ON pp.proj_id = p.proj_id LEFT JOIN CALENDAR c ON c.clndr_id = p.clndr_id "
           "WHERE t.proj_id = :pid"
           f" AND t.task_type NOT IN {SUMMARY_TYPES} AND p.task_type NOT IN {SUMMARY_TYPES}"
           + al("TASKPRED", "r") + al("TASK", "t") + al("TASK", "p"))
    out = []
    for kind, cond in OOS_SQL.items():
        for r in con.execute(
                "SELECT r.task_pred_id, r.task_id, r.pred_task_id, r.pred_type, COALESCE(r.lag_hr_cnt, 0) AS lag, "
                "p.proj_id, pp.proj_short_name, p.task_code, p.task_name, p.status_code, p.clndr_id, "
                f"p.act_start_date, p.act_end_date, p.early_start_date, p.early_end_date, {orig} AS orig_h, "
                f"{HPD_SQL} AS hpd {frm} AND {cond}", {"pid": pid}):
            out.append({"kind": kind, **{k.lower(): r[k] for k in r.keys()}})
    out.sort(key=lambda x: x["task_pred_id"])
    return out


def _oos_mode(base, key: str):
    """A copy of base scheduled with the out-of-sequence option key (OOS_MODES)."""
    c = base.copy()
    rl, po = OOS_MODES[key]
    c.opts = {**base.opts, "sched_retained_logic": rl, "sched_progress_override": po}
    c._derive()
    return c


def _oos_proposals(cpm, project: str, x: dict, p: dict, s: dict, lc, lag_d: float, others: int) -> list[dict]:
    """Typical fixes of one out-of-sequence link x (predecessor p, successor s, lag calendar lc), each with the write
    tool and arguments that would apply it and, for a link inside the project, the p6_schedule_whatif edits."""
    pc, sc, ty = p["task_code"], s["task_code"], REL_TYPES_REV[x["pred_type"]]
    inside = x["proj_id"] == cpm.pid
    pproj = None if inside else x["proj_short_name"]
    ends = {"predecessor_code": pc, "successor_code": sc, **({"other_project": pproj} if pproj else {})}

    def wi(op: str, **kw):
        return [{"op": op, "predecessor_code": pc, "successor_code": sc, "current_type": ty, **kw}] if inside else None
    out = []
    # 1. the predecessor's progress may be missing: its actual dates, at the latest the link allows
    act = s["act_start_date"] if LINK_TO[x["pred_type"]] == "s" else s["act_end_date"]
    ptime = cpm._time(p)
    latest = _shift_w(lc, act, -_h2m(x["lag"]))
    item, what = {"task_code": pc}, None
    if LINK_FROM[x["pred_type"]] == "f":
        fin = ptime.prev_work_end(latest)
        if p["act_start_date"] is None:
            item["actual_start"] = _fmt_dt(ptime.next_work_start(_shift_w(ptime, fin, -_h2m(p["orig_h"] or 0))))
            what = _t("its actual start and finish")
        elif fin >= p["act_start_date"]:  # else it started after the successor's date: no finish fits
            what = _t("its actual finish")
        item["actual_finish"] = _fmt_dt(fin)
    else:
        item["actual_start"] = _fmt_dt(latest)
        what = _t("its actual start")
    if what is not None:
        out.append({"fix": "record_predecessor_progress",
                    "text": _t("If {pred} really progressed before {succ} did, record {what} (at the latest the link "
                               "allows; replace with the real dates).", pred=pc, succ=sc, what=what),
                    "tool": "p6_update_activities", "arguments": {"project": pproj or project, "items": [item]},
                    "whatif": None})
    # 2. a link type that the recorded progress satisfies
    new = text = None
    if x["pred_type"] in ("PR_FS", "PR_FF") and p["act_start_date"] is not None and s["act_start_date"] is not None             and s["act_start_date"] >= p["act_start_date"]:
        lag = round(_wm(lc, p["act_start_date"], s["act_start_date"]) / 60 / cpm.lag_hpd(p, s), 2) + 0.0
        new = ("SS", lag)
        text = _t("Change {type} to SS with lag {lag:g} d (the offset of the actual starts) when {succ} only needs "
                  "{pred} under way; also add an FF link (p6_add_relationships) when {succ} cannot finish before "
                  "{pred}.", type=ty, lag=lag, pred=pc, succ=sc)
    elif x["pred_type"] == "PR_SS" and s["status_code"] != "TK_Complete":  # completed: an FF is out of sequence too
        new = ("FF", lag_d)
        text = _t("Change SS to FF (lag kept) when only the finishes depend on each other: the start of {succ} no "
                  "longer waits for {pred}.", pred=pc, succ=sc)
    if new and not any(lk["pred"] == x["pred_task_id"] and lk["succ"] == x["task_id"]
                       and lk["type"] == REL_TYPES[new[0]] for lk in cpm.links):
        out.append({"fix": "change_type", "text": text, "tool": "p6_update_relationships",
                    "arguments": {"project": project, "items": [{**ends, "current_type": ty, "rel_type": new[0],
                                                                 "lag_days": new[1]}]},
                    "whatif": wi("update_link", rel_type=new[0], lag_days=new[1])})
    # 3. a positive lag holds the remaining work back under retained logic
    if x["lag"] > 0:
        out.append({"fix": "relax_lag",
                    "text": _t("Remove the lag of {lag:g} d if it no longer applies: under retained logic the "
                               "remaining work of {succ} then waits {lag:g} d less (the link stays out of sequence "
                               "until {pred} has progressed).", lag=lag_d, pred=pc, succ=sc),
                    "tool": "p6_update_relationships",
                    "arguments": {"project": project, "items": [{**ends, "current_type": ty, "lag_days": 0}]},
                    "whatif": wi("update_link", lag_days=0)})
    # 4. the link itself may be wrong
    out.append({"fix": "delete_link",
                "text": _t("Delete the link if {succ} does not depend on {pred}.", pred=pc, succ=sc) if others else
                _t("Delete the link if {succ} does not depend on {pred}: it is the only predecessor of {succ}, "
                   "so give it another one (an open start otherwise).", pred=pc, succ=sc),
                "tool": "p6_delete_relationships", "arguments": {"project": project, "ids": [x["task_pred_id"]]},
                "whatif": wi("delete_link")})
    return out


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_out_of_sequence(project: ProjectId, offset: Offset = 0, limit: Limit = 25) -> dict:
    """Out-of-sequence progress with fix proposals, read only. Rows: the out-of-sequence links of p6_progress_check,
    lowest successor float first: both activities, rel_type, lag_d, link_allows (the successor's actual start, or
    finish for FF and SF, that the link allows from the predecessor's engine dates), out_of_sequence_d (working days
    of the successor's calendar from its actual date to link_allows); effect: successor early finish and float and
    predecessor float under each out-of-sequence option (retained logic, progress override, actual dates), from this
    server's CPM engine in memory; proposals: typical fixes, each with the write tool and arguments that apply it,
    and whatif edits for p6_schedule_whatif. modes: per option, project finish and its delta (calendar and working
    days), critical and negative float counts, float changes and the p6_set_schedule_options call that selects it.
    engine: match rate against the last F9 (trusted at 0.99)."""
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")
    try:
        oos = _oos_links(con, pid)
        opts, src = _sched_options(con, pid)
        base, tk = _cpm_load(con, pid) if oos else (None, None)
    finally:
        con.rollback()
    state = _schedule_state(con, pid)
    rl, po = opts.get("sched_retained_logic", "Y") != "N", opts.get("sched_progress_override", "N") == "Y"
    cur = "both" if po and rl else "override" if po else "retained" if rl else "actual"
    counts = {k: sum(x["kind"] == k for x in oos) for k in OOS_SQL}
    logic = {"current": OOS_KEYS[cur], "label": OOS_TEXT[cur], "sched_retained_logic": opts.get("sched_retained_logic"),
             "sched_progress_override": opts.get("sched_progress_override"), "source": src}
    out = _slice([], offset, limit) if not oos else None
    if out is not None:
        out.update(project=project, data_date=None, logic_option=logic, counts=counts, successors=0, modes=[],
                   method=None, engine=None, engine_version=ENGINE_VERSION, schedule_state=state, caveat=None,
                   note=_t("No out-of-sequence link: nothing to propose."))
        return out
    runs = {cur: _cpm_run(base, tk)}
    chk = _cpm_compare(base, runs[cur], state["stale"])
    nets = {cur: base}
    for key in OOS_MODES:
        if key != cur:
            nets[key] = _oos_mode(base, key)
            runs[key] = nets[key].run()
    order = [k for k in OOS_MODES if k in runs] + (["both"] if cur == "both" else [])
    T, r0 = base.t, runs[cur]
    fm, fin0 = base.finish(r0)
    fcal = fm["cal"] if fm and fm["cal"] and not fm["cal"].error else None
    opn = [n for n, d in T.items() if d["status_code"] != "TK_Complete" and d["task_type"] not in SUMMARY_TYPES]
    differs = lambda a, b: (a is None) != (b is None) or (a is not None and abs(a - b) > CPM_TF_TOL_H)  # noqa: E731
    modes = []
    for key in order:
        r = runs[key]
        fin = nets[key].finish(r)[1]
        m = {"mode": OOS_KEYS[key], "label": OOS_TEXT[key], "current": key == cur, "project_finish": _fmt_dt(fin),
             "delta_cd": round((fin - fin0).total_seconds() / 86400, 2) + 0.0,
             "delta_wd": None if fcal is None else round(fcal.work_days(fin0, fin), 2) + 0.0,
             "critical": sum(bool(r[n].get("critical")) for n in opn),
             "negative_float": sum(r[n]["tf_h"] is not None and r[n]["tf_h"] < -CPM_TF_TOL_H for n in opn),
             "float_changed": sum(differs(r[n]["tf_h"], r0[n]["tf_h"]) for n in opn), "proposal": None}
        if key != cur and key in OOS_MODES:
            m["proposal"] = {"fix": "schedule_option",
                             "text": _t("Schedule the project with {label} (P6 Tools > Schedule > Options, or this "
                                        "call), then press F9 in P6.", label=OOS_TEXT[key]),
                             "tool": "p6_set_schedule_options",
                             "arguments": {"project": project, "options": dict(zip(
                                 ("sched_retained_logic", "sched_progress_override"), OOS_MODES[key], strict=True))}}
        modes.append(m)
    preds: dict = {}
    for lk in base.links + base.ext_pred:
        preds[lk["succ"]] = preds.get(lk["succ"], 0) + 1
    rows = []
    for x in oos:
        s = T[x["task_id"]]
        p = T.get(x["pred_task_id"])
        if p is None:  # predecessor in another project: its stored early dates, as the engine uses them
            p = {"task_code": x["task_code"], "act_start_date": _db_dt(x["act_start_date"]),
                 "act_end_date": _db_dt(x["act_end_date"]), "cal": base.cals.get(x["clndr_id"]),
                 "hpd": x["hpd"], "status_code": x["status_code"]}
            frm = _db_dt(x["early_end_date"] if LINK_FROM[x["pred_type"]] == "f" else x["early_start_date"])
        else:
            frm = r0[p["task_id"]]["xf" if LINK_FROM[x["pred_type"]] == "f" else "xs"]
        p = {**p, "orig_h": x["orig_h"]}
        lc = base._lc(p["cal"], s["cal"])
        allows = None if frm is None else _shift_w(lc, frm, _h2m(base.eff_lag(
            {"type": x["pred_type"], "lag": float(x["lag"])}, p, lc)))
        to_s = LINK_TO[x["pred_type"]] == "s"
        if to_s and allows is not None:
            allows = base._time(s).next_work_start(allows)  # a start, as the forward pass lays it
        act = s["act_start_date"] if to_s else s["act_end_date"]
        by = None if allows is None or act is None else \
            round(_wm(base._time(s), act, allows) / 60 / float(s["hpd"] or 8), 2) + 0.0
        eff = {OOS_KEYS[k]: {"successor_finish": _fmt_dt(runs[k][s["task_id"]]["ef"]),
                             "successor_float_d": _days(runs[k][s["task_id"]]["tf_h"], s["hpd"]),
                             "predecessor_float_d": _days(runs[k][p["task_id"]]["tf_h"], p["hpd"])
                             if "task_id" in p else None} for k in order}
        rows.append({"_x": x, "_p": p, "_s": s, "_lc": lc, "kind": x["kind"], "task_pred_id": x["task_pred_id"],
                     "predecessor": p["task_code"], "predecessor_name": x["task_name"],
                     "predecessor_project": None if x["proj_id"] == pid else x["proj_short_name"],
                     "predecessor_status": x["status_code"],
                     "predecessor_actual_start": p["act_start_date"] and _fmt_dt(p["act_start_date"]),
                     "predecessor_actual_finish": p["act_end_date"] and _fmt_dt(p["act_end_date"]),
                     "successor": s["task_code"], "successor_name": s["task_name"], "successor_status": s["status_code"],
                     "successor_actual_start": s["act_start_date"] and _fmt_dt(s["act_start_date"]),
                     "successor_actual_finish": s["act_end_date"] and _fmt_dt(s["act_end_date"]),
                     "rel_type": REL_TYPES_REV[x["pred_type"]], "lag_d": _days(x["lag"], base.lag_hpd(p, s)),
                     "link_allows": allows and _fmt_dt(allows), "out_of_sequence_d": by, "effect": eff})
    tf = lambda r: r["effect"][OOS_KEYS[cur]]["successor_float_d"]  # noqa: E731
    rows.sort(key=lambda r: (tf(r) is None, tf(r) or 0, -(r["out_of_sequence_d"] or 0), r["successor"],
                             r["predecessor"], r["task_pred_id"]))
    out = _slice(rows, offset, limit)
    for r in out["rows"]:
        x, p, s, lc = (r[k] for k in OOS_ROW_KEYS)
        r["proposals"] = _oos_proposals(base, project, x, p, s, lc, r["lag_d"], preds.get(x["task_id"], 0) - 1)
    for r in rows:
        for k in OOS_ROW_KEYS:
            r.pop(k, None)
    out.update(project=project, data_date=_fmt_dt(base.dd), logic_option=logic, counts=counts,
               successors=len({x["task_id"] for x in oos}), modes=modes, method=_t(OOS_METHOD),
               engine={"match_rate": chk["match_rate"], "trusted": chk["match_rate"] is not None
                       and chk["match_rate"] >= CPM_TRUST, "open_mismatched": chk["counts"]["open_mismatched"]},
               engine_version=ENGINE_VERSION, schedule_state=state, caveat=WHATIF_CAVEAT, note=_t(OOS_NOTE))
    return out


# ----------------------------------------------------------------- out-of-sequence fixes applied (4.1.0, plan F9)

OOS_FIXES = ("record_predecessor_progress", "change_type", "relax_lag", "delete_link")
OOS_FIX_ALL = ("change_type", "relax_lag", "delete_link")  # fix= for every link: never the dates fix (they are guesses)


def _oos_ends(base, x: dict) -> tuple[dict, dict, object]:
    """(predecessor, successor, lag calendar) of out-of-sequence link x in network base; a predecessor in another
    project is built from the link's columns (its stored dates, as the engine uses them)."""
    s = base.t[x["task_id"]]
    p = base.t.get(x["pred_task_id"])
    if p is None:
        p = {"task_code": x["task_code"], "act_start_date": _db_dt(x["act_start_date"]),
             "act_end_date": _db_dt(x["act_end_date"]), "cal": base.cals.get(x["clndr_id"]),
             "hpd": x["hpd"], "status_code": x["status_code"]}
    p = {**p, "orig_h": x["orig_h"]}
    return p, s, base._lc(p["cal"], s["cal"])


def _oos_measure(net, run) -> dict:
    """Project finish, critical and negative float counts of open activities of one engine run."""
    opn = [n for n, d in net.t.items() if d["status_code"] != "TK_Complete" and d["task_type"] not in SUMMARY_TYPES]
    return {"finish": net.finish(run)[1], "critical": sum(bool(run[n].get("critical")) for n in opn),
            "negative_float": sum(run[n]["tf_h"] is not None and run[n]["tf_h"] < -CPM_TF_TOL_H for n in opn)}


def _oos_fix_list(oos: list[dict], fixes, fix) -> list[dict]:
    """The chosen fixes [{x, fix, dates, by_all}] from fixes= (one per link) or fix= (every link)."""
    if (fixes is None) == (fix is None):
        raise ValueError(_t("Give fixes (a list of {{task_pred_id, fix}}) or fix (one fix for every link), not both "
                            "and not neither."))
    by_id = {x["task_pred_id"]: x for x in oos}
    if fix is not None:
        if fix not in OOS_FIX_ALL:
            raise ValueError(_t("fix= applies {allowed} to every link (record_predecessor_progress needs the real "
                                "dates of each activity: use fixes)", allowed=list(OOS_FIX_ALL)))
        return [{"x": x, "fix": fix, "dates": {}, "by_all": True} for x in oos]
    if not isinstance(fixes, (list, tuple)) or not fixes:
        raise ValueError(_t("fixes: a list of {{task_pred_id, fix}}"))
    if len(fixes) > MAX_BATCH:
        raise ValueError(_t("At most {n} items per call", n=MAX_BATCH))
    out, seen = [], set()
    for f in fixes:
        if not isinstance(f, Mapping) or set(f) - {"task_pred_id", "fix", "actual_start", "actual_finish"}:
            raise ValueError(_t("a fix is {{task_pred_id, fix, actual_start, actual_finish}}"))
        tid, name = f.get("task_pred_id"), f.get("fix")
        if name not in OOS_FIXES:
            raise ValueError(_t("fix must be one of {allowed}", allowed=list(OOS_FIXES)))
        if tid in seen:
            raise ValueError(_t("link {id} is given twice: one fix per link", id=tid))
        seen.add(tid)
        if tid not in by_id:
            raise ValueError(_t("link {id} is not an out-of-sequence link of the project now (p6_out_of_sequence "
                                "lists them)", id=tid))
        dates = {k: f[k] for k in ("actual_start", "actual_finish") if f.get(k) is not None}
        if dates and name != "record_predecessor_progress":
            raise ValueError(_t("actual_start / actual_finish go with fix record_predecessor_progress only"))
        out.append({"x": by_id[tid], "fix": name, "dates": dates, "by_all": False})
    return out


def _oos_fix_one(con, project: str, base, others: dict, c: dict) -> dict:
    """Apply one chosen fix through the edit functions of the batch tools; the proposal of p6_out_of_sequence gives
    the arguments. ValueError when it does not apply (the call is then refused, all or nothing)."""
    x = c["x"]
    p, s, lc = _oos_ends(base, x)
    lag_d = _days(x["lag"], base.lag_hpd(p, s))
    props = {q["fix"]: q for q in _oos_proposals(base, project, x, p, s, lc, lag_d,
                                                 others.get(x["task_id"], 0) - 1)}
    q = props.get(c["fix"])
    label = f"{p['task_code']} -> {s['task_code']}"
    if q is None:
        raise ValueError(_t("{link}: fix {fix} does not apply (possible: {possible})", link=label, fix=c["fix"],
                            possible=", ".join(props) or "-"))
    args = q["arguments"]
    if c["fix"] == "record_predecessor_progress":
        need = sorted(k for k in args["items"][0] if k != "task_code")
        if sorted(c["dates"]) != need:
            raise ValueError(_t("{link}: give the real {need} of {pred} (the proposal's dates are only the latest "
                                "the link allows)", link=label, need=" and ".join(need), pred=p["task_code"]))
        r = _act_update(con, args["project"], {"task_code": p["task_code"], **c["dates"]})
    elif c["fix"] == "delete_link":
        ends = {"predecessor_code": p["task_code"], "successor_code": s["task_code"],
                "current_type": REL_TYPES_REV[x["pred_type"]],
                **({"other_project": x["proj_short_name"]} if x["proj_id"] != base.pid else {})}
        r = _rel_delete(con, project, ends)
    else:
        r = _rel_update(con, project, args["items"][0])
    r["plan"] = _join(" ", [_t("Link {id} ({kind}):", id=x["task_pred_id"], kind=x["kind"]), r["plan"]])
    return {**r, "task_pred_id": x["task_pred_id"], "fix": c["fix"]}


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_fix_out_of_sequence(project: ProjectId, fixes: Optional[OosFixes] = None, fix: Optional[OosFixAll] = None,
                           confirm: bool = False) -> dict:
    """Apply fixes of out-of-sequence links (p6_out_of_sequence lists the links and their proposals) in one
    transaction, all or nothing. fixes: [{task_pred_id, fix, actual_start, actual_finish}], one per link; fix:
    change_type, relax_lag or delete_link: one fix for every out-of-sequence link that it fits (the others are
    reported in skipped). Fixes: change_type (FS or FF to SS with the lag of the actual starts; SS to FF),
    relax_lag (lag 0), delete_link, record_predecessor_progress (the predecessor's actual dates: only with the real
    dates given in the fix, never with fix=). The proposals are recomputed at the call, so a link that is no longer
    out of sequence is refused. effect: this server's CPM engine on the edited network, in the same transaction:
    project finish, out-of-sequence links, critical and negative float counts before and after. The projects are
    stale: press F9 in P6, then run p6_out_of_sequence again."""
    with _write_session(confirm) as (con, backup):
        pid = _project_id(con, project)
        oos = _oos_links(con, pid)
        if not oos:
            return {"applied": False, "unchanged": True,
                    "next": _t("No out-of-sequence link in {project}: nothing to fix.", project=project)}
        chosen = _oos_fix_list(oos, fixes, fix)
        base, tk = _cpm_load(con, pid)
        before = _oos_measure(base, _cpm_run(base, tk))
        others: dict = {}
        for lk in base.links + base.ext_pred:
            others[lk["succ"]] = others.get(lk["succ"], 0) + 1
        skipped = []
        if fix is not None:  # fix= keeps the links it fits; the others are reported
            fits = []
            for c in chosen:
                p, s, lc = _oos_ends(base, c["x"])
                lag_d = _days(c["x"]["lag"], base.lag_hpd(p, s))
                names = [q["fix"] for q in _oos_proposals(base, project, c["x"], p, s, lc, lag_d,
                                                          others.get(c["x"]["task_id"], 0) - 1)]
                (fits if fix in names else skipped).append(c)
            skipped = [{"task_pred_id": c["x"]["task_pred_id"], "kind": c["x"]["kind"],
                        "reason": _t("{fix} does not fit this link", fix=fix)} for c in skipped]
            if not fits:
                return {"applied": False, "unchanged": True, "skipped": skipped,
                        "next": _t("Fix {fix} fits none of the {n} out-of-sequence links of {project}.", fix=fix,
                                   n=len(oos), project=project)}
            chosen = fits
        b = _batch(con, chosen, lambda i, c: _oos_fix_one(con, project, base, others, c))
        tail, effect = [], None
        if not b["failed"]:
            net, _ = _cpm_load(con, pid)  # the edited network, in this transaction (a write connection: no cache)
            after = _oos_measure(net, net.run())
            left = len(_oos_links(con, pid))
            effect = {"engine": "this server's CPM engine on the network before and after the fixes",
                      "project_finish": {"before": _fmt_dt(before["finish"]), "after": _fmt_dt(after["finish"]),
                                         "delta_cd": round((after["finish"] - before["finish"]).total_seconds()
                                                           / 86400, 2) + 0.0},
                      "out_of_sequence_links": {"before": len(oos), "after": left},
                      "critical": {"before": before["critical"], "after": after["critical"]},
                      "negative_float": {"before": before["negative_float"], "after": after["negative_float"]}}
            tail = [_t("Effect (engine, in memory): project finish {a} -> {b} ({d:+g} d), out-of-sequence links "
                       "{n0} -> {n1}, critical {c0} -> {c1}, negative float {f0} -> {f1}",
                       a=effect["project_finish"]["before"], b=effect["project_finish"]["after"],
                       d=effect["project_finish"]["delta_cd"], n0=len(oos), n1=left, c0=before["critical"],
                       c1=after["critical"], f0=before["negative_float"], f1=after["negative_float"])]
        res = _batch_commit(con, b, confirm, _t("Fix {n} out-of-sequence link(s) of {project}", n=len(chosen),
                                                project=project), backup, tail=tail)
        res.update(effect=effect, skipped=skipped)
        if res.get("applied"):
            res["next"] = _t("Open P6 and press F9, then run p6_out_of_sequence again to see what is left.")
        return res


# ----------------------------------------------------------------- leveling check (4.1.0, plan F11)

PRIORITY_LABELS = {"PT_Top": "top", "PT_High": "high", "PT_Normal": "normal", "PT_Low": "low", "PT_Lowest": "lowest"}
LEVEL_OPTIONS = {"level_all_rsrc_flag": "level_all_resources", "level_keep_sched_date_flag": "preserve_early_late_dates",
                 "level_within_float_flag": "level_within_total_float", "level_float_thrs_cnt": "preserve_min_float_h",
                 "level_over_alloc_pct": "max_over_allocation_pct", "level_outer_assign_flag": "consider_other_projects",
                 "level_outer_assign_priority": "other_projects_priority", "levelprioritylist": "priorities"}
LEVEL_NOTE = ("P6 stores no leveling date and keeps its leveling options whether or not leveling ran, so leveling is "
              "read from the dates: remaining early dates later than the early dates (leveled with \"Preserve "
              "scheduled early and late dates\", P6's default), or early dates later than the logic, constraints and "
              "data date allow from the predecessors' stored dates on activities with resources (leveled without it). "
              "own_delay_d: the delay leveling gave the activity itself; delay_d also counts what it inherits from "
              "its predecessors. This server's CPM engine does not level: p6_cpm_validate classes the differences "
              "leveling leaves as cause leveled.")


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_leveling_check(project: ProjectId, offset: Offset = 0, limit: Limit = 50) -> dict:
    """Resource leveling of a project, read only: whether it was leveled and how (mode: remaining_dates when P6
    preserved the early and late dates, early_dates when it moved them), one page of the activities leveling moved
    (largest delay first: delay_d in days of the activity's calendar, own_delay_d the part leveling gave the
    activity itself, unleveled and leveled start and finish, total float, beyond_late_finish_d, leveling priority,
    resources); finish (unleveled and leveled, delta in calendar and working days); counts (moved, own, beyond late
    finish, activities by leveling priority); project_priority; options (the stored leveling options and priority
    list); over_allocation (p6_resource_loading per week on the stored remaining dates: periods and resources over
    their limit, resources without a limit); note."""
    _check_page(offset, limit)
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")
    try:
        cpm, tk = _cpm_load(con, pid)
        run = _cpm_run(cpm, tk)
        rem = _remaining_delays(con, pid, cpm)
        opts, src = _sched_options(con, pid)
        pc = _cols(con, "PROJECT")
        prio = con.execute("SELECT priority_num FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone()[0] \
            if "priority_num" in pc else None
        tcols = _cols(con, "TASK")
        pt = dict(con.execute("SELECT task_id, priority_type FROM TASK WHERE proj_id = ?" + _alive(con, "TASK"),
                              (pid,)).fetchall()) if "priority_type" in tcols else {}
        rsrc: dict = {}
        if _cols(con, "TASKRSRC") and _cols(con, "RSRC"):
            for tid, code in con.execute("SELECT a.task_id, r.rsrc_short_name FROM TASKRSRC a JOIN RSRC r ON "
                                         "r.rsrc_id = a.rsrc_id JOIN TASK t ON t.task_id = a.task_id WHERE t.proj_id = ?"
                                         + _alive(con, "TASKRSRC", "a") + _alive(con, "TASK", "t")
                                         + " ORDER BY r.rsrc_short_name", (pid,)):
                rsrc.setdefault(tid, []).append(code)
    finally:
        con.rollback()
    T = cpm.t
    if rem:  # early dates preserved: the remaining early dates carry the leveling
        mode = "remaining_dates"
        dates = {n: (v[1], v[2]) for n, v in rem.items()}
        own = _level_gaps(cpm, run, dates=dates)
        moved = {n: (v[0], T[n]["early_start_date"], T[n]["early_end_date"], v[1], v[2]) for n, v in rem.items()}
    else:
        own = _level_gaps(cpm, run)
        mode = "early_dates" if own else None
        moved = {}
        if own:  # every open activity the leveled early dates moved past the engine's unleveled ones
            for n, d in T.items():
                r = run.get(n)
                if r is None or d["status_code"] == "TK_Complete" or d["task_type"] in SUMMARY_TYPES:
                    continue
                key, col = ("ef", "early_end_date") if d["status_code"] == "TK_Active" else ("es", "early_start_date")
                if r[key] is None or d[col] is None or d[col] <= r[key]:
                    continue
                h = cpm._time(d).work_hours(r[key], d[col]) if cpm._time(d) is not None else 0
                if h > LEVEL_TOL_H:
                    moved[n] = (round(h, 4), r["es"], r["ef"], d["early_start_date"], d["early_end_date"])
    rows = []
    for n, (h, us, uf, ls, lf) in moved.items():
        d = T[n]
        late = d["late_end_date"]
        beyond = None
        if lf is not None and late is not None and lf > late:
            beyond = _days(cpm._time(d).work_hours(late, lf), d["hpd"])
        rows.append({"task_code": d["task_code"], "task_name": d["task_name"], "status_code": d["status_code"],
                     "leveling_priority": PRIORITY_LABELS.get(pt.get(n), pt.get(n)), "resources": rsrc.get(n, []),
                     "delay_d": _days(h, d["hpd"]), "own_delay_d": _days(own.get(n, 0.0), d["hpd"]),
                     "unleveled_start": _fmt_dt(us), "unleveled_finish": _fmt_dt(uf),
                     "leveled_start": _fmt_dt(ls), "leveled_finish": _fmt_dt(lf),
                     "total_float_d": _days(d["total_float_hr_cnt"], d["hpd"]), "beyond_late_finish_d": beyond})
    rows.sort(key=lambda r: (-(r["delay_d"] or 0), r["task_code"]))
    finish = None
    if moved:
        unl = max((v[2] for v in moved.values() if v[2] is not None), default=None)
        unl = max([x for x in [unl, cpm.finish(run)[1]] if x is not None]) if mode == "early_dates" else \
            max([x for x in [unl] + [T[n]["early_end_date"] for n in T if T[n]["status_code"] != "TK_Complete"]
                 if x is not None])
        lev = max([x for x in [v[4] for v in moved.values()] + [T[n]["early_end_date"] for n in T
                                                                  if T[n]["status_code"] != "TK_Complete"]
                   if x is not None])
        cal = cpm.pcal if cpm.pcal is not None and not getattr(cpm.pcal, "error", None) else None
        finish = {"unleveled": _fmt_dt(unl), "leveled": _fmt_dt(lev),
                  "delta_cd": round((lev - unl).total_seconds() / 86400, 2) + 0.0,
                  "delta_wd": None if cal is None else round(cal.work_days(unl, lev), 2) + 0.0}
    by_prio: dict = {}
    for n, d in T.items():
        if d["status_code"] != "TK_Complete" and d["task_type"] not in SUMMARY_TYPES:
            k = PRIORITY_LABELS.get(pt.get(n), pt.get(n) or "normal")
            by_prio[k] = by_prio.get(k, 0) + 1
    load = p6_resource_loading(project=project, period="week", limit=1)["counts"]
    out = _slice(rows, offset, limit)
    out.update(project=project, leveled=bool(moved), mode=mode, finish=finish,
               counts={"moved": len(moved), "own_delay": sum(1 for n in moved if n in own),
                       "beyond_late_finish": sum(1 for r in rows if r["beyond_late_finish_d"]),
                       "open_by_priority": by_prio},
               project_priority=prio,
               options={"source": src, **{v: opts.get(k) for k, v in LEVEL_OPTIONS.items()}},
               over_allocation={"period": "week", "over_allocated_periods": load.get("over_allocated_periods"),
                                "resources_over": load.get("resources_over"), "no_limit": load.get("no_limit")},
               note=_t(LEVEL_NOTE))
    return out
