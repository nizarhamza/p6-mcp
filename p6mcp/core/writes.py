"""The write path (dry run, commit, edit log entry) and the edits: relationships, activities, assignments,
UDF values, activity and project deletes, EPS nodes."""

from __future__ import annotations

import difflib
import functools
import math
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from p6mcp.core import state as _state
from p6mcp.core.constants import (
    ACT_LINKS_CAP, ACT_TYPES, CSTR_FINISH, CSTR_LABELS, CSTR_TYPES, EPPM_NEXT, HPD_SQL, REL_TYPES, REL_TYPES_REV,
    SUMMARY_TYPES, TYPE_NAMES, UDF_INDICATOR, UDF_KINDS, UDF_TEXT_MAX, UDF_VALUE,
)
from p6mcp.registry import (
    ActEdit, _ActEditKeys, AsgEdit, AsgNew, AsgRef, CodeEdit, LinkEdit, LinkNew, LinkRef, NewActivity, NewLink, _plan_gate, UdfEdit,
    WbsMove,
)
from p6mcp.core.db import (
    _act_from, _alive, _backup, _cols, _connect, _days, _db_dt, _dict, _fmt_dt, _guard_write, _ids_sql, _insert, _next_key,
    _next_keys, _now_str, _num, _parse_dt, _prefer, _project_id, _stamp_cols, _task, _update, _write_refusal,
)
from p6mcp.core.props import _blob_text, _lag_hpd, _lag_info, _p6_dump, _p6_tree
from p6mcp.core.calendar import _calendars, _resolve_dt
from p6mcp.core.editlog import _caller_tool, _log_ts, _log_write
from p6mcp.core.wbs_codes import _code_tree, _code_type, _eps_nodes, _guid, _name_sep, _wbs_tree
from p6mcp.core.read import ACT_WHERE_KEYS, _act_where, _lag_arg, _rel_code, _udf_out, _udf_type
from p6mcp.messages import _join, _t
from p6mcp.deprecations import rename_item


# ----------------------------------------------------------------- write tools

def _commit(con: sqlite3.Connection, plan: list[str], confirm: bool, projects: Iterable[int] = (),
            log: Optional[Sequence[dict]] = None) -> dict:
    """Dry run (rollback) or commit. projects = proj_ids whose schedule the change makes stale.
    log = the edit log entries of the change, one per changed item: {operation, proj_id or project,
    table, keys, before, after, summary}; default one entry summarising plan[0]. A confirmed commit
    appends them (with tool, time, backup in force and the stale projects' last_schedule_date)."""
    mismatch = _plan_gate(plan, confirm)
    if not confirm:
        con.rollback()
        con.close()
        return {"dry_run": True, "would_do": plan,
                "next": _t("Call again with dry_run=false and the confirmation_token to apply (the local working copy only).")
                if _state.SETTINGS.eppm else _t("Call again with dry_run=false and the confirmation_token to apply (P6 must be closed).")}
    if mismatch:
        con.rollback()
        con.close()
        return {"applied": False, "error": mismatch}
    err = _guard_write()
    if err:
        con.rollback()
        con.close()
        return {"applied": False, "error": err}
    lsd = "last_schedule_date" if "last_schedule_date" in _cols(con, "PROJECT") else "NULL"
    snap = {}
    for p in sorted({int(p) for p in projects if p is not None}):
        r = con.execute(f"SELECT proj_short_name, {lsd} FROM PROJECT WHERE proj_id = ?" + _alive(con, "PROJECT"),
                        (p,)).fetchone()
        if r:
            snap[p] = (r[0], r[1])
    tool = _caller_tool()
    items = list(log) if log else [{"operation": tool[3:] if tool else "write",
                                    "proj_id": next(iter(snap), None), "summary": plan[0]}]
    names: dict[int, Optional[str]] = {p: v[0] for p, v in snap.items()}
    for it in items:  # project names now: a delete removes them at commit
        p = it.get("proj_id")
        if p is not None and p not in names:
            r = con.execute("SELECT proj_short_name FROM PROJECT WHERE proj_id = ?", (p,)).fetchone()
            names[p] = r[0] if r else None
    con.commit()
    con.close()
    _state._engine_cache_clear()  # the network cache would miss anyway (the file changed): free it at once
    ts, commit_id = _log_ts(), uuid.uuid4().hex[:12]
    stale = {str(p): v[1] for p, v in snap.items()}
    entries = [{"ts": ts, "commit": commit_id, "db": os.path.basename(_state.DB_PATH), "tool": tool,
                "operation": it.get("operation"), "project": it.get("project") or names.get(it.get("proj_id")),
                "proj_id": it.get("proj_id"), "table": it.get("table"), "keys": it.get("keys"),
                "before": it.get("before"), "after": it.get("after"), "summary": it.get("summary"),
                "change": plan[0][:160], "backup": _state._last_backup, "stale": stale,
                "stale_projects": [v[0] for v in snap.values()]} for it in items]
    res = {"applied": True, "done": plan,
           "next": EPPM_NEXT if _state.SETTINGS.eppm else _t("Open P6 and press F9 to reschedule.")}
    if snap:
        res["stale_projects"] = [v[0] for v in snap.values()]
    try:
        res["edit_log"] = {"file": _log_write(entries), "entries": len(entries)}
    except OSError as e:  # committed already: say so rather than fail
        res["edit_log"] = {"error": _t("edit log not written: {e}", e=e)}
    return res


def _open_for_write(confirm: bool) -> tuple[sqlite3.Connection, Optional[str]]:
    why = _write_refusal()  # dry runs too: a preview of a write that could never be applied misleads
    if why:
        raise RuntimeError(why)
    backup = None
    if confirm:
        err = _guard_write()
        if err:
            raise RuntimeError(err)
        if _state.SETTINGS.backup_before_write and (_state.SETTINGS.backup_scope == "every_write" or not _state._backup_done):
            backup = _backup()
    con = _connect(readonly=False)
    try:
        con.execute("BEGIN IMMEDIATE")  # fails fast if something else holds a write lock
    except BaseException:
        con.close()
        raise
    return con, backup


def _release(con: sqlite3.Connection) -> None:
    """Roll back anything uncommitted and close. Safe on an already closed connection."""
    try:
        con.rollback()
    except sqlite3.ProgrammingError:
        pass
    con.close()


@contextmanager
def _write_session(confirm: bool):
    """Open a write transaction that is always released, even if the tool raises."""
    con, backup = _open_for_write(confirm)
    try:
        yield con, backup
    finally:
        _release(con)


REL_LOG_COLS = ("pred_type", "lag_hr_cnt")  # TASKPRED values recorded in the edit log


def _rel_log(op: str, pred, succ, task_pred_id: int, before, after, summary: str) -> dict:
    """Edit log entry of one relationship change (before / after: TASKPRED rows or dicts)."""
    def pick(r) -> Optional[dict]:
        d = _dict(r) if isinstance(r, sqlite3.Row) else r
        return None if d is None else {k: d[k] for k in REL_LOG_COLS if k in d}
    return {"operation": op, "proj_id": succ["proj_id"], "table": "TASKPRED",
            "keys": {"task_pred_id": task_pred_id, "task_id": succ["task_id"], "pred_task_id": pred["task_id"],
                     "successor": succ["task_code"], "predecessor": pred["task_code"],
                     "pred_proj_id": pred["proj_id"]},
            "before": pick(before), "after": pick(after), "summary": summary}


def _find_rel(con, succ, pred, current_type: Optional[str]):
    """The one relationship pred -> succ (P6 allows one per type, e.g. an SS + FF pair).
    Returns (row, None) or (None, error)."""
    rows = con.execute("SELECT * FROM TASKPRED r WHERE r.task_id=? AND r.pred_task_id=?"
                       + _alive(con, "TASKPRED", "r"), (succ["task_id"], pred["task_id"])).fetchall()
    if current_type:
        if current_type.upper() not in REL_TYPES:
            raise ValueError(_t("current_type must be FS, SS, FF or SF"))
        rows = [r for r in rows if r["pred_type"] == REL_TYPES[current_type.upper()]]
    if not rows:
        return None, _t("Relationship not found.")
    if len(rows) > 1:
        return None, _t("Several relationships link these activities ({types}): pass current_type.",
                        types=[REL_TYPES_REV.get(r['pred_type']) for r in rows])
    return rows[0], None


class _Refused(ValueError):
    """A link item refused for a reason the single-link tools return as {applied: False, error}."""


MAX_BATCH = 500  # items per batch call


def _task_by_id(con, task_id: int) -> sqlite3.Row:
    r = con.execute(f"SELECT t.*, {HPD_SQL} AS hpd, p.proj_short_name AS proj_short_name FROM TASK t "
                    "LEFT JOIN CALENDAR c ON c.clndr_id = t.clndr_id JOIN PROJECT p ON p.proj_id = t.proj_id "
                    "WHERE t.task_id = ?" + _alive(con, "TASK", "t"), (task_id,)).fetchone()
    if r is None:
        raise ValueError(_t("Activity id {task_id} not found", task_id=task_id))
    return r


def _rel_ends(con, project: str, it: Mapping) -> tuple[sqlite3.Row, sqlite3.Row]:
    """(pred, succ) of a link item: successor in project, predecessor in other_project or project."""
    for k in ("predecessor_code", "successor_code"):
        if not isinstance(it.get(k), str) or not it[k]:
            raise ValueError(_t("{k} is required", k=k))
    succ = _task(con, project, it["successor_code"])
    pred = _task(con, it.get("other_project") or project, it["predecessor_code"])
    return pred, succ


def _rel_add(con, project: str, it: Mapping) -> dict:
    """Insert one link {predecessor_code, successor_code, rel_type='FS', lag_days=0, other_project}."""
    code = _rel_code(it.get("rel_type") or "FS", "rel_type")
    lag_days = _lag_arg(it.get("lag_days") or 0)
    pred, succ = _rel_ends(con, project, it)
    if pred["task_id"] == succ["task_id"]:
        raise ValueError(_t("An activity cannot be linked to itself."))
    if con.execute("SELECT 1 FROM TASKPRED r WHERE r.task_id=? AND r.pred_task_id=? AND r.pred_type=?"
                   + _alive(con, "TASKPRED", "r"), (succ["task_id"], pred["task_id"], code)).fetchone():
        raise _Refused(_t("This relationship already exists, use p6_update_relationships."))
    hpd, basis = _lag_hpd(con, pred, succ)
    new_id = _next_key(con, "TASKPRED", "task_pred_id")
    row = {"task_pred_id": new_id, "task_id": succ["task_id"], "pred_task_id": pred["task_id"],
           "proj_id": succ["proj_id"], "pred_proj_id": pred["proj_id"], "pred_type": code, "lag_hr_cnt": lag_days * hpd}
    row.update(_stamp_cols(con, "TASKPRED", _now_str(con), create=True))
    row = {k: v for k, v in row.items() if k in _cols(con, "TASKPRED")}
    con.execute(f"INSERT INTO TASKPRED ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    plan = _t("Add {type} {pred} -> {succ}, lag {lag:g} d = {hours:g} h ({basis}) (task_pred_id {id})",
              type=REL_TYPES_REV[code], pred=pred['task_code'], succ=succ['task_code'], lag=lag_days,
              hours=lag_days * hpd, basis=basis, id=new_id)
    return {"plan": plan, "projects": [succ["proj_id"], pred["proj_id"]], "task_pred_id": new_id,
            "log": [_rel_log("add_relationship", pred, succ, new_id, None, row, plan)]}


def _rel_update(con, project: str, it: Mapping) -> dict:
    """Change type and/or lag of one link {predecessor_code, successor_code, rel_type, lag_days,
    current_type, other_project}."""
    code = _rel_code(it["rel_type"], "rel_type") if it.get("rel_type") else None
    lag_days = None if it.get("lag_days") is None else _lag_arg(it["lag_days"])
    pred, succ = _rel_ends(con, project, it)
    r, err = _find_rel(con, succ, pred, it.get("current_type"))
    if err:
        raise _Refused(err)
    sets = _stamp_cols(con, "TASKPRED", _now_str(con), create=False)
    plan = []
    if code and code != r["pred_type"]:
        if con.execute("SELECT 1 FROM TASKPRED r WHERE r.task_id=? AND r.pred_task_id=? AND r.pred_type=?"
                       + _alive(con, "TASKPRED", "r"), (succ["task_id"], pred["task_id"], code)).fetchone():
            raise _Refused(_t("A {type} relationship already links these activities: change or delete that one "
                              "instead.", type=REL_TYPES_REV[code]))
        sets["pred_type"] = code
        plan.append(_t("type {old} -> {new}", old=REL_TYPES_REV.get(r['pred_type']), new=REL_TYPES_REV[code]))
    if lag_days is not None:
        hpd, basis = _lag_hpd(con, pred, succ)
        sets["lag_hr_cnt"] = lag_days * hpd
        plan.append(_t("lag {old} d -> {lag:g} d = {hours:g} h ({basis})",
                       old=_days(r['lag_hr_cnt'], hpd), lag=lag_days, hours=lag_days * hpd, basis=basis))
    if not plan:
        raise _Refused(_t("Nothing to change."))
    con.execute(f"UPDATE TASKPRED SET {', '.join(k + '=?' for k in sets)} WHERE task_pred_id=?",
                [*sets.values(), r["task_pred_id"]])
    plan = _t("{pred} -> {succ}: {changes}", pred=pred['task_code'], succ=succ['task_code'], changes=_join(", ", plan))
    return {"plan": plan, "projects": [succ["proj_id"], pred["proj_id"]], "task_pred_id": r["task_pred_id"],
            "log": [_rel_log("update_relationship", pred, succ, r["task_pred_id"], r, {**_dict(r), **sets}, plan)]}


def _rel_delete_row(con, r: sqlite3.Row, pred: sqlite3.Row, succ: sqlite3.Row) -> dict:
    """Hard-delete one TASKPRED row (as P6 and p6_delete_relationships do; P6's trigger logs REFRDEL).
    _pred / _succ: task_ids for side effects (not reported)."""
    con.execute("DELETE FROM TASKPRED WHERE task_pred_id=?", (r["task_pred_id"],))
    hpd = _lag_hpd(con, pred, succ)[0]
    plan = _t("Delete {type} {pred} -> {succ}",
              type=REL_TYPES_REV.get(r['pred_type']), pred=pred['task_code'], succ=succ['task_code'])
    return {"plan": plan, "projects": [succ["proj_id"], pred["proj_id"]], "task_pred_id": r["task_pred_id"],
            "predecessor": pred["task_code"], "successor": succ["task_code"],
            "type": REL_TYPES_REV.get(r["pred_type"], r["pred_type"]), "lag_d": _days(r["lag_hr_cnt"] or 0, hpd),
            "_pred": pred["task_id"], "_succ": succ["task_id"],
            "log": [_rel_log("delete_relationship", pred, succ, r["task_pred_id"], r, None, plan)]}


def _rel_delete(con, project: str, it: Mapping) -> dict:
    """Delete one link {predecessor_code, successor_code, rel_type (or current_type), other_project}."""
    pred, succ = _rel_ends(con, project, it)
    r, err = _find_rel(con, succ, pred, it.get("rel_type") or it.get("current_type"))
    if err:
        raise _Refused(err)
    return _rel_delete_row(con, r, pred, succ)


_ENDS = {"predecessor_code", "successor_code"}
LINK_KEYS = {"delete": set(LinkRef.__annotations__) | _ENDS | {"current_type"},
             "add": set(LinkNew.__annotations__) | _ENDS, "update": set(LinkEdit.__annotations__) | _ENDS}
# 3.x item keys renamed in 4.0 (old -> new): refused with the 4.0 name
LINK_RENAMES = {"delete": {"type": "rel_type", "predecessor_project": "other_project"},
                "add": {"predecessor_project": "other_project"}, "update": {"predecessor_project": "other_project"}}


def _items_arg(items: Any) -> list:
    if not isinstance(items, (list, tuple)):
        raise ValueError(_t("items: a list of objects"))
    if len(items) > MAX_BATCH:
        raise ValueError(_t("At most {n} items per call", n=MAX_BATCH))
    return list(items)


def _item_keys(it: Any, kind: str) -> Mapping:
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object with predecessor_code and successor_code"))
    it = rename_item(it, LINK_RENAMES[kind], "pairs[]." if kind == "delete" else "items[].")
    bad = sorted(set(it) - LINK_KEYS[kind])
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(LINK_KEYS[kind])))
    return it


def _side_effects(con, lost_pred: Iterable[int], lost_succ: Iterable[int], gone: Iterable[int] = ()) -> dict:
    """Open activities (not completed, not LOE or WBS summary) that lost a predecessor or a successor in
    this transaction and now have none (links to LOE and WBS summary activities do not count, as in
    p6_health_check). gone: deleted activities, left out."""
    gone = set(gone)
    out: dict[str, Any] = {}
    for key, ids, me, other in (("no_predecessor", lost_pred, "task_id", "pred_task_id"),
                                ("no_successor", lost_succ, "pred_task_id", "task_id")):
        ids = sorted(set(ids) - gone)
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += con.execute(
                "SELECT p.proj_short_name, t.task_code, t.task_name, t.task_type FROM TASK t JOIN PROJECT p ON "
                f"p.proj_id = t.proj_id WHERE t.task_id IN ({','.join('?' * len(chunk))})" + _alive(con, "TASK", "t")
                + f" AND t.status_code <> 'TK_Complete' AND t.task_type NOT IN {SUMMARY_TYPES} AND NOT EXISTS "
                f"(SELECT 1 FROM TASKPRED r JOIN TASK o ON o.task_id = r.{other} WHERE r.{me} = t.task_id"
                + _alive(con, "TASKPRED", "r") + _alive(con, "TASK", "o") + f" AND o.task_type NOT IN {SUMMARY_TYPES})",
                chunk).fetchall()
        out[key] = [{"project": r[0], "task_code": r[1], "task_name": r[2], "task_type": r[3]}
                    for r in sorted(rows, key=lambda r: (r[0], r[1]))]
    out["count"] = len(out["no_predecessor"]) + len(out["no_successor"])
    out["note"] = _t("open activities left without any predecessor or successor by this change (LOE and WBS "
                     "summary links do not count)")
    return out


def _link_batch(project: str, items: list, kind: str, confirm: bool, fn: Callable, head: str) -> dict:
    """Batch of link changes (one transaction, all or nothing) with side_effects and lag_rule. An item
    {'task_pred_id': n} deletes that link (it must touch the project)."""
    with _write_session(confirm) as (con, backup):
        pid = _project_id(con, project)
        lost_pred, lost_succ, done, removed = set(), set(), {}, []

        def apply_one(i: int, it) -> dict:
            if kind == "delete" and isinstance(it, Mapping) and set(it) == {"task_pred_id"}:
                tpid = it["task_pred_id"]
                if isinstance(tpid, bool) or not isinstance(tpid, int):
                    raise ValueError(_t("task_pred_id must be an integer, not {tpid!r}", tpid=tpid))
                if tpid in done:
                    return {"plan": _t("task_pred_id {tpid}: already removed by item {item}", tpid=tpid,
                                       item=done[tpid]), "projects": []}
                r = con.execute("SELECT * FROM TASKPRED WHERE task_pred_id = ?" + _alive(con, "TASKPRED"),
                                (tpid,)).fetchone()
                if r is None:
                    raise ValueError(_t("task_pred_id {tpid} not found", tpid=tpid))
                pred, succ = _task_by_id(con, r["pred_task_id"]), _task_by_id(con, r["task_id"])
                if pid not in (pred["proj_id"], succ["proj_id"]):
                    raise ValueError(_t("task_pred_id {tpid} links {pred_project} {pred} -> {succ_project} {succ}: "
                                        "not a link of {project}", tpid=tpid, pred_project=pred['proj_short_name'],
                                        pred=pred['task_code'], succ_project=succ['proj_short_name'],
                                        succ=succ['task_code'], project=project))
                x = _rel_delete_row(con, r, pred, succ)
            elif kind == "delete":
                keys = _item_keys(it, kind)
                try:
                    x = fn(con, project, keys)
                except ValueError:  # the same link named twice (by id, then by pair): already gone, not an error
                    pred, succ = _rel_ends(con, project, keys)
                    ty = keys.get("rel_type") or keys.get("current_type")
                    prior = [j for p, s, t, j in removed if p == pred["task_id"] and s == succ["task_id"]
                             and (ty is None or t == str(ty).upper())]
                    if not prior:
                        raise
                    return {"plan": _t("{pred} -> {succ}: already removed by item {item}",
                                       pred=pred['task_code'], succ=succ['task_code'], item=prior[0]),
                            "projects": []}
            else:
                x = fn(con, project, _item_keys(it, kind))
            if kind == "delete":
                removed.append((x["_pred"], x["_succ"], x["type"], i))
                done[x["task_pred_id"]] = i
                lost_pred.add(x["_succ"])
                lost_succ.add(x["_pred"])
            return x

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        side = _side_effects(con, lost_pred, lost_succ)
        lag = _lag_info(con, pid)
        res = _batch_commit(con, b, confirm, head, backup)
        res.update(side_effects=side, lag_rule=lag)
        return res


ACT_KEYS = set(ActEdit.__annotations__) | set(_ActEditKeys.__annotations__)
ACT_RENAMES = {"original_duration_days": "original_days", "remaining_duration_days": "remaining_days"}  # 3.x -> 4.0


def _act_check(it: Mapping) -> dict:
    """Checks of one activity edit that need no database (keys, durations, %, constraint, date formats).
    Returns {code: constraint code or None, dates: {field: (value, edge)}}; ValueError otherwise."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object with task_code"))
    it = rename_item(it, ACT_RENAMES, "items[].")
    bad = sorted(set(it) - ACT_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(ACT_KEYS)))
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code is required"))
    for name in ("original_days", "remaining_days"):
        v = it.get(name)
        if v is not None:
            f = _num(v)
            if f is None or not (math.isfinite(f) and f >= 0):
                raise ValueError(_t("{name}: a duration must be 0 or more", name=name))
    if it.get("physical_pct") is not None:
        f = _num(it["physical_pct"])
        if f is None or not 0 <= f <= 100:
            raise ValueError(_t("physical_pct must be between 0 and 100"))
    constraint = it.get("constraint")
    if constraint is not None and constraint not in CSTR_TYPES:
        raise ValueError(_t("constraint must be one of {allowed}", allowed=list(CSTR_TYPES)))
    code = CSTR_TYPES.get(constraint) if constraint is not None else None
    if code and code != "CS_ALAP" and not it.get("constraint_date"):
        raise ValueError(_t("constraint_date is required for this constraint"))
    dates = {"actual_start": (it.get("actual_start"), "start"), "actual_finish": (it.get("actual_finish"), "finish"),
             "constraint_date": (it.get("constraint_date") if code and code != "CS_ALAP" else None,
                                 "finish" if code in CSTR_FINISH else "start")}
    for k, (v, _) in dates.items():
        if v:
            _parse_dt(v, k)
    return {"code": code, "dates": dates}


def _act_update(con, project: str, it: Mapping) -> dict:
    """Change one activity (an ActEdit item) on an open write connection. Returns {plan (one line),
    _lines (plan line then notes), log, projects, task_code}; _Refused when there is nothing to change,
    ValueError for an edit P6 would refuse."""
    it = rename_item(it, ACT_RENAMES, "items[].") if isinstance(it, Mapping) else it
    chk = _act_check(it)
    code, dates = chk["code"], chk["dates"]
    task_code = it["task_code"]
    task_name = it.get("task_name")
    original_duration_days = None if it.get("original_days") is None else _num(it["original_days"])
    remaining_duration_days = None if it.get("remaining_days") is None else _num(it["remaining_days"])
    constraint = it.get("constraint")
    actual_start, actual_finish = it.get("actual_start"), it.get("actual_finish")
    physical_pct = None if it.get("physical_pct") is None else _num(it["physical_pct"])
    t = _task(con, project, task_code)
    hpd = float(t["hpd"])
    sets: dict[str, Any] = {}
    plan: list[str] = []
    notes: list[str] = []
    cal = _calendars(con, int(t["clndr_id"])).get(int(t["clndr_id"])) if t["clndr_id"] is not None else None
    cal = None if cal is None or cal.error else cal

    def norm(field: str) -> Optional[str]:
        v, edge = dates[field]
        if not v:
            return None
        out, n = _resolve_dt(cal, v, field, edge)
        notes.extend(n)
        return out

    if task_name:
        sets["task_name"] = task_name
        plan.append(_t("name -> {task_name}", task_name=task_name))
    if original_duration_days is not None:
        sets["target_drtn_hr_cnt"] = original_duration_days * hpd
        plan.append(_t("orig dur {old} -> {new} d",
                       old=_days(t['target_drtn_hr_cnt'], hpd), new=original_duration_days))
        if t["status_code"] == "TK_NotStart" and remaining_duration_days is None:
            sets["remain_drtn_hr_cnt"] = original_duration_days * hpd
            plan.append(_t("rem dur -> {new} d (not started: follows the original)", new=original_duration_days))
    if remaining_duration_days is not None:
        sets["remain_drtn_hr_cnt"] = remaining_duration_days * hpd
        plan.append(_t("rem dur {old} -> {new} d",
                       old=_days(t['remain_drtn_hr_cnt'], hpd), new=remaining_duration_days))
    if constraint is not None:
        sets["cstr_type"] = code
        sets["cstr_date"] = norm("constraint_date")
        plan.append(_t("constraint {old} -> {new} {date}", old=t['cstr_type'], new=code, date=sets['cstr_date'])
                    if sets['cstr_date'] else _t("constraint {old} -> {new}", old=t['cstr_type'], new=code))
    mile = {"TT_Mile": "start", "TT_FinMile": "finish"}.get(t["task_type"])
    if mile and (actual_start or actual_finish):  # one date: P6 stores actual start = actual finish
        got = [_resolve_dt(cal, dates[f][0], f, mile) for f in ("actual_start", "actual_finish") if dates[f][0]]
        if len({v for v, _ in got}) > 1:
            raise ValueError(_t("{task_code} is a {mile} milestone: its actual start and finish are one date, not "
                                "{first} and {second}", task_code=task_code, mile=mile, first=got[0][0],
                                second=got[1][0]))
        v = got[0][0]
        notes.extend(got[0][1])
        sets.update(act_start_date=v, act_end_date=v, status_code="TK_Complete", remain_drtn_hr_cnt=0)
        plan.append(_t("actual start and finish -> {date} ({mile} milestone, Completed)", date=v, mile=mile))
    if actual_start and not mile:
        sets["act_start_date"] = norm("actual_start")
        started = t["status_code"] == "TK_NotStart" and not actual_finish
        if t["status_code"] == "TK_NotStart":
            sets["status_code"] = "TK_Active"
        plan.append(_t("actual start -> {date} (In Progress)", date=sets['act_start_date']) if started
                    else _t("actual start -> {date}", date=sets['act_start_date']))
    if actual_finish and not mile:
        if not (actual_start or t["act_start_date"]):
            raise ValueError(_t("Set actual_start before (or together with) actual_finish."))
        sets["act_end_date"] = norm("actual_finish")
        sets["status_code"] = "TK_Complete"
        sets["remain_drtn_hr_cnt"] = 0
        plan.append(_t("actual finish -> {date} (Completed)", date=sets['act_end_date']))
    if physical_pct is not None:
        sets["phys_complete_pct"] = it["physical_pct"]
        plan.append(_t("physical % -> {pct}", pct=it['physical_pct']))
    if not sets:
        raise _Refused(_t("Nothing to change."))
    start = _db_dt(sets.get("act_start_date") or t["act_start_date"])
    finish = _db_dt(sets.get("act_end_date") or t["act_end_date"])
    if start and finish and finish < start:
        raise ValueError(_t("actual finish {finish} is before actual start {start}",
                            finish=_fmt_dt(finish), start=_fmt_dt(start)))
    dd = None
    if "last_recalc_date" in _cols(con, "PROJECT"):
        dd = _db_dt(con.execute("SELECT last_recalc_date FROM PROJECT WHERE proj_id = ?", (t["proj_id"],)).fetchone()[0])
    late = [f"{k} {sets[c]}" for k, c in (("actual_start", "act_start_date"), ("actual_finish", "act_end_date"))
            if c in sets and dd and _db_dt(sets[c]) > dd]
    if late and not it.get("allow_after_data_date"):
        raise ValueError(_t("{late} after the data date {dd}: actuals belong before it. Pass "
                            "allow_after_data_date=True if this is intended.",
                            late=late[0] if len(late) == 1 else _t("{first} and {second}", first=late[0],
                                                                   second=late[1]), dd=_fmt_dt(dd)))
    notes += [_t("{value} is after the data date {dd} (allowed)", value=x, dd=_fmt_dt(dd)) for x in late]
    if physical_pct is not None and float(physical_pct) == 100 and not finish:
        notes.append(_t("physical % 100 but no actual finish: the activity is not Completed until actual_finish is set",
                        ))
    sets.update(_stamp_cols(con, "TASK", _now_str(con), create=False))
    sets = {k: v for k, v in sets.items() if k in _cols(con, "TASK")}
    con.execute(f"UPDATE TASK SET {', '.join(k + '=?' for k in sets)} WHERE task_id=?",
                [*sets.values(), t["task_id"]])
    head = _t("{code}: {changes}", code=task_code, changes=_join("; ", plan))
    sched = set(sets) & {"target_drtn_hr_cnt", "remain_drtn_hr_cnt", "cstr_type", "cstr_date",
                         "act_start_date", "act_end_date", "status_code"}  # name and physical % do not move dates
    changed = [k for k in sets if k not in ("update_date", "update_user")]
    log = [{"operation": "update_activity", "proj_id": t["proj_id"], "table": "TASK",
            "keys": {"task_id": t["task_id"], "task_code": task_code},
            "before": {k: t[k] for k in changed}, "after": {k: sets[k] for k in changed}, "summary": head}]
    lines = [head] + [_t("Note: {note}", note=n) for n in notes]
    return {"plan": _join("; ", lines), "_lines": lines,
            "log": log, "projects": [t["proj_id"]] if sched else [], "task_code": task_code}


# ----------------------------------------------------------------- new activities (p6_add_activities)

NEW_ACT_KEYS = set(NewActivity.__required_keys__) | set(NewActivity.__optional_keys__)
NEW_LINK_KEYS = set(NewLink.__required_keys__) | set(NewLink.__optional_keys__)
NEW_ACT_RENAMES = {"original_duration_days": "original_days"}  # 3.x -> 4.0, refused with the 4.0 name
NEW_LINK_RENAMES = {"type": "rel_type", "project": "other_project"}
TASK_NAME_MAX = 120  # TASK.task_name is TEXT(120), as P6's Activity Name field
TASK_CODE_MAX = 40  # TASK.task_code is TEXT(40): the limit when PREFER has no task_code_len
NEW_LINKS_CAP = ACT_LINKS_CAP  # predecessors, and successors, per new activity
NO_DURATION_TYPES = ("TT_Mile", "TT_FinMile")  # P6 keeps 0
COMPUTED_DURATION_TYPES = ("TT_LOE", "TT_WBS")  # P6 computes the duration from the relationships at F9
# What a new TASK row gets beside the user's values (the values of P6's own rows and of the XER import): no primary
# resource, no units, no float until F9, normal priority, weight 1, nothing locked.
NEW_TASK_FIXED = {"phys_complete_pct": 0, "rev_fdbk_flag": "N", "est_wt": 1, "lock_plan_flag": "N",
                  "auto_compute_act_flag": "N", "status_code": "TK_NotStart", "rsrc_id": None,
                  "total_float_hr_cnt": None, "free_float_hr_cnt": None,
                  "act_work_qty": 0, "remain_work_qty": 0, "target_work_qty": 0, "act_equip_qty": 0,
                  "remain_equip_qty": 0, "target_equip_qty": 0, "act_this_per_work_qty": 0, "act_this_per_equip_qty": 0,
                  "priority_type": "PT_Normal", "driving_path_flag": "N", "scp_pct_complete": 0,
                  "control_updates_flag": "N"}
NEW_TASK_DEFAULTS = {"complete_pct_type": ("def_complete_pct_type", "CP_Drtn"),
                     "duration_type": ("def_duration_type", "DT_FixedDUR2")}  # PROJECT column, else this
NEW_DATES_NOTE = _t("New activities are placed at the data date (planned, early and remaining dates = data date + "
                    "duration on their calendar; late dates and float empty) until P6 schedules them: press F9.")


def _code_ok(code: Any, field: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError(_t("{field} is required", field=field))
    if code != code.strip() or any(ord(ch) < 32 for ch in code):
        raise ValueError(_t("{field} {code!r}: no leading or trailing spaces, tabs or line breaks",
                            field=field, code=code))
    return code


def _new_link_check(v: Any, field: str) -> list[dict]:
    if v is None:
        return []
    if not isinstance(v, (list, tuple)):
        raise ValueError(_t("{field}: a list of {{task_code, rel_type, lag_days, other_project}}", field=field))
    if len(v) > NEW_LINKS_CAP:
        raise ValueError(_t("{field}: at most {n} per activity", field=field, n=NEW_LINKS_CAP))
    out = []
    for k, x in enumerate(v):
        if not isinstance(x, Mapping):
            raise ValueError(_t("{field}[{k}]: an object with task_code", field=field, k=k))
        x = rename_item(x, NEW_LINK_RENAMES, f"items[].{field}[].")
        bad = sorted(set(x) - NEW_LINK_KEYS)
        if bad:
            raise ValueError(_t("{field}[{k}]: unknown key(s) {bad}; allowed: {allowed}",
                                field=field, k=k, bad=bad, allowed=sorted(NEW_LINK_KEYS)))
        _code_ok(x.get("task_code"), f"{field}[{k}].task_code")
        code = _rel_code(x.get("rel_type") or "FS", f"{field}[{k}].rel_type")
        lag = _lag_arg(x.get("lag_days") or 0)
        other = x.get("other_project")
        if other is not None and (not isinstance(other, str) or not other):
            raise ValueError(_t("{field}[{k}].other_project: a Project ID", field=field, k=k))
        out.append({"task_code": x["task_code"], "type": REL_TYPES_REV[code], "lag_days": lag,
                    "project": other or None})
    return out


def _new_act_check(it: Any) -> dict:
    """Checks of one new activity that need no database. Returns the item normalised: task_code, task_name, type
    (TT_ code), duration (days or None), cstr (code or None), cstr_date, wbs, calendar, predecessors, successors."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object with task_code and task_name"))
    it = rename_item(it, NEW_ACT_RENAMES, "items[].")
    bad = sorted(set(it) - NEW_ACT_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(NEW_ACT_KEYS)))
    code = _code_ok(it.get("task_code"), "task_code")
    name = it.get("task_name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(_t("{code}: task_name is required", code=code))
    if len(name) > TASK_NAME_MAX:
        raise ValueError(_t("{code}: task_name has {n} characters, P6 takes at most {max}",
                            code=code, n=len(name), max=TASK_NAME_MAX))
    raw = it.get("type") or "task"
    ttype = ACT_TYPES.get(raw) or (raw if raw in TYPE_NAMES else None)
    if ttype is None:
        raise ValueError(_t("{code}: type must be one of {allowed}", code=code, allowed=list(ACT_TYPES)))
    dur = it.get("original_days")
    if dur is not None:
        f = _num(dur)
        if isinstance(dur, bool) or f is None or f < 0:
            raise ValueError(_t("{code}: original_days must be 0 or more", code=code))
        dur = f
    if ttype in NO_DURATION_TYPES and dur:
        raise ValueError(_t("{code}: a {type} has no duration (leave original_days out or 0)",
                            code=code, type=TYPE_NAMES[ttype].lower()))
    if ttype in COMPUTED_DURATION_TYPES and dur:
        raise ValueError(_t("{code}: P6 computes the duration of a {type} activity from its relationships when it "
                            "schedules (F9): leave original_days out", code=code, type=TYPE_NAMES[ttype]))
    cname = it.get("constraint")
    if cname is not None and cname not in CSTR_TYPES:
        raise ValueError(_t("{code}: constraint must be one of {allowed}", code=code, allowed=list(CSTR_TYPES)))
    cstr = CSTR_TYPES.get(cname) if cname is not None else None
    if cstr and ttype in COMPUTED_DURATION_TYPES:
        raise ValueError(_t("{code}: P6 takes no constraint on a {type} activity", code=code, type=TYPE_NAMES[ttype]))
    cdate = it.get("constraint_date")
    if cstr and cstr != "CS_ALAP":
        if not cdate:
            raise ValueError(_t("{code}: constraint_date is required for this constraint", code=code))
        _parse_dt(cdate, "constraint_date")
    elif cdate:
        raise ValueError(_t("{code}: constraint_date needs a constraint that takes a date", code=code))
    for k in ("wbs", "calendar"):
        if it.get(k) is not None and (not isinstance(it[k], str) or not it[k].strip()):
            raise ValueError(_t("{code}: {k} must be a non-empty text", code=code, k=k))
    return {"task_code": code, "task_name": name, "type": ttype, "duration": dur, "cstr": cstr,
            "cstr_date": cdate if cstr and cstr != "CS_ALAP" else None, "wbs": it.get("wbs"),
            "calendar": it.get("calendar"), "predecessors": _new_link_check(it.get("predecessors"), "predecessors"),
            "successors": _new_link_check(it.get("successors"), "successors")}


class _NewActCtx:
    """What every new activity of one call needs from the project (read once, inside the write transaction)."""

    def __init__(self, con, project: str):
        self.project, self.pid = project, _project_id(con, project)
        pcols = _cols(con, "PROJECT")
        sel = ", ".join(c if c in pcols else f"NULL AS {c}" for c in (
            "clndr_id", "last_recalc_date", "plan_start_date", "def_complete_pct_type", "def_duration_type",
            "project_flag"))
        self.prj = con.execute(f"SELECT {sel} FROM PROJECT WHERE proj_id = ?", (self.pid,)).fetchone()
        if (self.prj["project_flag"] or "Y") != "Y":
            raise ValueError(_t("{project} is an EPS node, not a project", project=project))
        self.sep = _name_sep(con, self.pid)
        self.nodes = _wbs_tree(con, self.pid, self.sep)
        if not self.nodes:
            raise ValueError(_t("{project} has no project WBS node: P6 cannot hold activities there", project=project))
        self.code_max = _prefer(con, "task_code_len") or TASK_CODE_MAX
        self.dd = _db_dt(self.prj["last_recalc_date"]) or _db_dt(self.prj["plan_start_date"])
        self.dd_src = "data date" if _db_dt(self.prj["last_recalc_date"]) else "project planned start"
        self.cals = _calendars(con)
        has_type = "clndr_type" in _cols(con, "CALENDAR")
        self.cal_rows = con.execute(
            "SELECT clndr_id, clndr_name, proj_id, " + ("clndr_type" if has_type else "NULL AS clndr_type")
            + " FROM CALENDAR WHERE (proj_id IS NULL OR proj_id = ?)" + _alive(con, "CALENDAR")
            + " ORDER BY clndr_id", (self.pid,)).fetchall()
        self.batch: dict[str, int] = {}  # Activity IDs created by this call -> item index

    def wbs(self, value: Optional[str]) -> dict:
        """WBS node by code (full, or below the project node as p6_list_wbs shows it), else by a unique name."""
        if value is None:
            return self.nodes[0]
        top, p = self.nodes[0]["wbs_code"], value.strip()
        for n in self.nodes:
            if n["wbs_code"] in (p, top + self.sep + p):
                return n
        for same in (lambda n: n["wbs_name"] == p, lambda n: (n["wbs_name"] or "").casefold() == p.casefold()):
            hits = [n for n in self.nodes if same(n)]
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise ValueError(_t("WBS name {value!r} is used by {n} nodes: give its code, one of {codes}",
                                    value=value, n=len(hits), codes=[n['wbs_code'] for n in hits][:10]))
        rel = [n["wbs_code"][len(top) + len(self.sep):] for n in self.nodes[1:]]
        near = difflib.get_close_matches(p, rel, n=10) or [r for r, n in zip(rel, self.nodes[1:], strict=False)
                                                            if n["depth"] == 1][:10]
        raise ValueError(_t("WBS {value!r} not found in {project} (code or name). Close codes: {near}",
                            value=value, project=self.project, near=near))

    def calendar(self, value: Optional[str]) -> sqlite3.Row:
        """Activity calendar by name: a global calendar or one of this project's (not a resource calendar);
        default the project's calendar."""
        if value is None:
            cid = self.prj["clndr_id"]
            hit = [r for r in self.cal_rows if r["clndr_id"] == cid]
            if not hit:
                raise ValueError(_t("{project} has no default calendar: give calendar (p6_list_calendars)",
                                    project=self.project))
            return hit[0]
        name = value.strip()
        for same in (lambda r: r["clndr_name"] == name, lambda r: (r["clndr_name"] or "").casefold() == name.casefold()):
            hits = [r for r in self.cal_rows if same(r)]
            usable = [r for r in hits if r["clndr_type"] != "CA_Rsrc"]
            if len(usable) > 1:
                raise ValueError(_t("calendar {value!r} names {n} calendars (ids {ids}): rename one in P6",
                                    value=value, n=len(usable), ids=[r['clndr_id'] for r in usable]))
            if usable:
                return usable[0]
            if hits:
                raise ValueError(_t("calendar {value!r} is a resource calendar: activities take a global or project "
                                    "calendar", value=value))
        names = [r["clndr_name"] for r in self.cal_rows if r["clndr_type"] != "CA_Rsrc"]
        raise ValueError(_t("calendar {value!r} not found among the global calendars and those of {project}. Close "
                            "names: {near}", value=value, project=self.project,
                            near=difflib.get_close_matches(name, names, n=10) or names[:10]))


def _act_add(con, ctx: _NewActCtx, i: int, chk: dict) -> dict:
    """Insert one new activity (a _new_act_check result) on an open write connection. Returns {plan, log,
    projects, task_code, task_id, wbs_code, calendar, start, finish}; ValueError when P6 would refuse it."""
    code, ttype = chk["task_code"], chk["type"]
    if len(code) > ctx.code_max:
        raise ValueError(_t("{code}: an Activity ID has at most {max} characters in this database", code=code,
                            max=ctx.code_max))
    if code in ctx.batch:
        raise ValueError(_t("{code}: Activity ID already given by item {item}", code=code, item=ctx.batch[code]))
    if con.execute("SELECT 1 FROM TASK WHERE proj_id = ? AND task_code = ?" + _alive(con, "TASK"),
                   (ctx.pid, code)).fetchone():
        raise ValueError(_t("{code}: Activity ID already used in {project}", code=code, project=ctx.project))
    node, cal_row = ctx.wbs(chk["wbs"]), ctx.calendar(chk["calendar"])
    cal = ctx.cals.get(cal_row["clndr_id"])
    hpd = cal.hpd if cal is not None else 8.0
    days = chk["duration"]
    notes: list[str] = []
    if days is None and ttype in ("TT_Task", "TT_Rsrc"):
        dflt = con.execute("SELECT def_target_drtn_hr_cnt FROM PREFER").fetchone() \
            if "def_target_drtn_hr_cnt" in _cols(con, "PREFER") else None
        if not dflt or dflt[0] is None:
            raise ValueError(_t("{code}: original_days is required (no default duration in the admin "
                                "preferences)", code=code))
        days = float(dflt[0]) / hpd
        notes.append(_t("duration {days:g} d: default of the admin preferences ({hours:g} h)", days=days,
                        hours=float(dflt[0])))
    hours = (days or 0) * hpd
    usable = cal is not None and not cal.error
    start = finish = None
    if ctx.dd is not None:
        try:
            start = cal.next_work_start(ctx.dd) if usable else ctx.dd
            finish = cal.add_work_hours(start, hours) if usable else start + timedelta(hours=hours)
        except ValueError:  # a calendar without working time
            usable, start, finish = False, ctx.dd, ctx.dd + timedelta(hours=hours)
        if not usable:
            notes.append(_t("calendar {name!r} is unreadable or has no working time: dates placed in elapsed time",
                            name=cal_row['clndr_name']))
    cstr_date = None
    if chk["cstr_date"]:
        edge = "finish" if chk["cstr"] in CSTR_FINISH else "start"
        cstr_date, n = _resolve_dt(cal if usable else None, chk["cstr_date"], "constraint_date", edge)
        notes += n
    tid = _next_key(con, "TASK", "task_id")
    dates = {} if start is None else {
        "target_start_date": _fmt_dt(start), "target_end_date": _fmt_dt(finish), "early_start_date": _fmt_dt(start),
        "early_end_date": _fmt_dt(finish), "restart_date": _fmt_dt(start), "reend_date": _fmt_dt(finish)}
    row = {"task_id": tid, "proj_id": ctx.pid, "wbs_id": node["wbs_id"], "clndr_id": cal_row["clndr_id"],
           "task_code": code, "task_name": chk["task_name"], "task_type": ttype,
           **{k: ctx.prj[c] or d for k, (c, d) in NEW_TASK_DEFAULTS.items()}, **NEW_TASK_FIXED,
           "target_drtn_hr_cnt": hours, "remain_drtn_hr_cnt": hours, "cstr_type": chk["cstr"], "cstr_date": cstr_date,
           **dates, "guid": _guid(), **_stamp_cols(con, "TASK", _now_str(con), create=True)}
    _insert(con, "TASK", row)
    ctx.batch[code] = i
    wbs_code = node["wbs_code"]
    what = dict(code=code, name=chk['task_name'], type=TYPE_NAMES[ttype], days=days or 0, wbs=wbs_code,
                calendar=cal_row['clndr_name'], id=tid)
    if not chk["cstr"]:
        head = _t("Add {code} '{name}' ({type}, {days:g} d, WBS {wbs}, calendar {calendar}) task_id {id}", **what)
    elif cstr_date:
        head = _t("Add {code} '{name}' ({type}, {days:g} d, WBS {wbs}, calendar {calendar}, {constraint} {date}) "
                  "task_id {id}", constraint=CSTR_LABELS[chk['cstr']], date=cstr_date, **what)
    else:
        head = _t("Add {code} '{name}' ({type}, {days:g} d, WBS {wbs}, calendar {calendar}, {constraint}) task_id {id}",
                  constraint=CSTR_LABELS[chk['cstr']], **what)
    plan = _join("; ", [head] + [_t("Note: {note}", note=n) for n in notes])
    log = [{"operation": "add_activity", "proj_id": ctx.pid, "table": "TASK", "keys": {"task_id": tid, "task_code": code},
            "before": None, "after": {k: row[k] for k in ACT_SNAPSHOT if k in row}, "summary": head}]
    return {"plan": plan, "log": log, "projects": [ctx.pid], "task_code": code, "task_id": tid, "wbs_code": wbs_code,
            "calendar": cal_row["clndr_name"], "original_duration_days": days or 0,
            "start": dates.get("early_start_date"), "finish": dates.get("early_end_date")}


def _act_add_links(con, project: str, made: Mapping[int, dict]) -> tuple[dict[int, list[dict]], list[str], list[dict],
                                                                          set[int], int]:
    """The relationships of the new activities (made: item index -> {task_code, predecessors, successors}), each
    through _rel_add in its own savepoint. A link given twice (A's successor and B's predecessor) is added once.
    Returns (reports per item, plan lines, log entries, projects, failed links)."""
    reps: dict[int, list[dict]] = {}
    plan, log, projects, failed, seen = [], [], set(), 0, {}
    for i, m in made.items():
        for direction, specs in (("predecessor", m["predecessors"]), ("successor", m["successors"])):
            for s in specs:
                other = (s["project"] or project, s["task_code"])
                me = (project, m["task_code"])
                pred, succ = (other, me) if direction == "predecessor" else (me, other)
                rep = {"direction": direction, "task_code": s["task_code"], "project": s["project"],
                       "type": s["type"], "lag_days": s["lag_days"]}
                key = (pred, succ, s["type"])
                if key in seen:
                    j, lag = seen[key]
                    if lag == s["lag_days"]:
                        rep.update(ok=True, plan=_t("{pred} -> {succ} {type}: given twice, added once (item {item})",
                                                    pred=pred[1], succ=succ[1], type=s['type'], item=j))
                    else:
                        rep.update(ok=False, error=_t("{pred} -> {succ} {type} is given twice with lags {lag:g} and "
                                                      "{lag2:g} d", pred=pred[1], succ=succ[1], type=s['type'], lag=lag,
                                                      lag2=s['lag_days']))
                        failed += 1
                    reps.setdefault(i, []).append(rep)
                    continue
                seen[key] = (i, s["lag_days"])
                it = {"predecessor_code": pred[1], "successor_code": succ[1], "rel_type": s["type"],
                      "lag_days": s["lag_days"], "other_project": pred[0] if pred[0] != succ[0] else None}
                con.execute("SAVEPOINT p6_new_link")
                try:
                    x = _rel_add(con, succ[0], it)
                except ValueError as e:
                    con.execute("ROLLBACK TO p6_new_link")
                    con.execute("RELEASE p6_new_link")
                    rep.update(ok=False, error=str(e))
                    failed += 1
                    reps.setdefault(i, []).append(rep)
                    continue
                except BaseException:
                    con.execute("ROLLBACK TO p6_new_link")
                    con.execute("RELEASE p6_new_link")
                    raise
                con.execute("RELEASE p6_new_link")
                rep.update(ok=True, plan=x["plan"], task_pred_id=x["task_pred_id"])
                reps.setdefault(i, []).append(rep)
                plan.append(x["plan"])
                log += x["log"]
                projects |= {p for p in x["projects"] if p is not None}
    return reps, plan, log, projects, failed


def _new_loops(con, new_ids: Iterable[int]) -> list[list[int]]:
    """Logic loops through the new activities: one cycle (task_ids, first = last) per strongly connected group of
    the network reachable from them that holds a new activity. Every loop the new links close passes through a
    new activity (they are the only links added), so loops the network already had are not reported."""
    new = set(new_ids)
    succ: dict[int, list[int]] = {}
    for p, s in con.execute("SELECT r.pred_task_id, r.task_id FROM TASKPRED r JOIN TASK a ON a.task_id = r.pred_task_id "
                            "JOIN TASK b ON b.task_id = r.task_id WHERE 1=1" + _alive(con, "TASKPRED", "r")
                            + _alive(con, "TASK", "a") + _alive(con, "TASK", "b")):
        succ.setdefault(p, []).append(s)
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    on, stack, groups, n = set(), [], [], 0
    for root in sorted(new):  # Tarjan, iterative
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            v, k = work.pop()
            if k == 0:
                index[v] = low[v] = n
                n += 1
                stack.append(v)
                on.add(v)
            nxt = succ.get(v, [])
            if k < len(nxt):
                work.append((v, k + 1))
                w = nxt[k]
                if w not in index:
                    work.append((w, 0))
                elif w in on:
                    low[v] = min(low[v], index[w])
                continue
            if low[v] == index[v]:
                g = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    g.append(w)
                    if w == v:
                        break
                if (len(g) > 1 or v in succ.get(v, [])) and new & set(g):
                    groups.append(set(g))
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
    out = []
    for g in groups:  # one cycle per group, from its first new activity (BFS inside the group)
        s0 = min(new & g)
        prev, todo = {}, [s0]
        while todo and s0 not in prev:
            v = todo.pop(0)
            for w in succ.get(v, []):
                if w in g and w not in prev:
                    prev[w] = v
                    todo.append(w)
        path, v = [s0], prev[s0]
        while v != s0:
            path.append(v)
            v = prev[v]
        out.append([s0] + path[1:][::-1] + [s0])
    return out


def _act_add_batch(con, project: str, items: Sequence) -> dict:
    """p6_add_activities in an open write transaction: the activities (_batch), then their relationships, then the
    loop check. Returns a _batch result (items: one report per activity with its links) for _batch_commit."""
    ctx = _NewActCtx(con, project)
    made: dict[int, dict] = {}

    def apply_one(i: int, it) -> dict:
        chk = _new_act_check(it)
        x = _act_add(con, ctx, i, chk)
        made[i] = {"task_code": chk["task_code"], "predecessors": chk["predecessors"], "successors": chk["successors"],
                   "task_id": x["task_id"]}
        return x

    b = _batch(con, items, apply_one)
    reps, lplan, llog, lprojects, _ = _act_add_links(con, project, made)
    for rep in b["items"]:
        links = reps.get(rep["index"], [])
        if rep["ok"]:
            rep["links"] = links
            bad = [x for x in links if not x["ok"]]
            if bad:
                rep.update(ok=False, error=_t("{bad} of {n} relationship(s) refused (see links)", bad=len(bad),
                                              n=len(links)))
                b["failed"] += 1
    by_id = {m["task_id"]: i for i, m in made.items()}
    loops = _new_loops(con, by_id)
    if loops:
        ids = sorted({t for c in loops for t in c})
        name = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT t.task_id, t.task_code, p.proj_short_name FROM TASK t JOIN PROJECT p ON p.proj_id = t.proj_id "
            f"WHERE t.task_id IN {_ids_sql(ids)}")}

        def label(t: int) -> str:
            c, p = name.get(t, (str(t), None))
            return c if p == project else f"{p} {c}"
        for c in loops:
            txt = _t("logic loop: {path}", path=" -> ".join(label(t) for t in c))
            for t in set(c) & set(by_id):
                rep = b["items"][by_id[t]]
                if rep["ok"]:
                    rep.update(ok=False, error=txt)
                    b["failed"] += 1
                else:
                    rep["error"] = _join("; ", [rep["error"], txt])
    b["plan"] += lplan
    b["log"] += llog
    b["projects"] |= lprojects
    b["loops"] = len(loops)
    b["data_date"] = _fmt_dt(ctx.dd) if ctx.dd else None
    b["dates_from"] = ctx.dd_src if ctx.dd else None
    return b


# ----------------------------------------------------------------- resource assignment units

FIXED_DRTN_TYPES = ("DT_FixedDrtn", "DT_FixedDUR2")  # P6 keeps the duration when units change: units/time follow
ASG_QTY = (("budgeted_units", "target_qty"), ("actual_units", "act_reg_qty"), ("remaining_units", "remain_qty"))
ASG_COST = {"target_qty": "target_cost", "act_reg_qty": "act_reg_cost", "remain_qty": "remain_cost"}
ASG_RATE = {"target_qty": ("target_qty_per_hr", "target_drtn_hr_cnt"),
            "remain_qty": ("remain_qty_per_hr", "remain_drtn_hr_cnt")}
ASG_TASK = {"target_qty": "target", "act_reg_qty": "act", "remain_qty": "remain"}  # TASK.<x>_work_qty / <x>_equip_qty
ASG_TASK_KIND = {"RT_Labor": "work", "RT_Equip": "equip"}  # material units are not rolled up to the activity
ASG_KEYS = set(AsgEdit.__annotations__)


def _asg_find(con, project: str, it: Mapping) -> tuple[sqlite3.Row, sqlite3.Row, str]:
    """(TASKRSRC row with rsrc_short_name and role_short_name, its activity, label) of an assignment item."""
    al = functools.partial(_alive, con)
    has_role = bool(_cols(con, "ROLES")) and "role_id" in _cols(con, "TASKRSRC")
    sql = ("SELECT a.*, r.rsrc_short_name AS rsrc_short_name, "
           + ("ro.role_short_name" if has_role else "NULL") + " AS role_short_name FROM TASKRSRC a "
           "LEFT JOIN RSRC r ON r.rsrc_id = a.rsrc_id" + al("RSRC", "r")
           + (" LEFT JOIN ROLES ro ON ro.role_id = a.role_id" + al("ROLES", "ro") if has_role else ""))
    label = lambda a: (a["rsrc_short_name"] or f"role {a['role_short_name'] or '?'}") + f" (taskrsrc_id {a['taskrsrc_id']})"  # noqa: E731
    tid = it.get("taskrsrc_id")
    if tid is not None:
        if isinstance(tid, bool) or not isinstance(tid, int):
            raise ValueError(_t("taskrsrc_id must be an integer, not {tid!r}", tid=tid))
        a = con.execute(sql + " WHERE a.taskrsrc_id = ?" + al("TASKRSRC", "a"), (tid,)).fetchone()
        if a is None:
            raise ValueError(_t("Assignment taskrsrc_id {tid} not found", tid=tid))
        t = _task_by_id(con, a["task_id"])
        if t["proj_id"] != _project_id(con, project) or it.get("task_code") not in (None, t["task_code"]):
            raise ValueError(_t("taskrsrc_id {tid} is an assignment of {owner} {owner_code}, not of {project} {code}",
                                tid=tid, owner=t['proj_short_name'], owner_code=t['task_code'], project=project,
                                code=it['task_code']) if it.get('task_code') else
                             _t("taskrsrc_id {tid} is an assignment of {owner} {owner_code}, not of {project}",
                                tid=tid, owner=t['proj_short_name'], owner_code=t['task_code'], project=project))
        return a, t, label(a)
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code (with resource or role) or taskrsrc_id is required"))
    t = _task(con, project, it["task_code"])
    rows = con.execute(sql + " WHERE a.task_id = ?" + al("TASKRSRC", "a") + " ORDER BY a.taskrsrc_id",
                       (t["task_id"],)).fetchall()
    if not rows:
        raise ValueError(_t("{task_code} has no resource assignment", task_code=t['task_code']))
    if not it.get("resource") and not it.get("role"):
        raise ValueError(_t("resource or role is required; assignments of {task_code}: {labels}",
                            task_code=t['task_code'], labels=[label(a) for a in rows]))
    hits = rows
    for key, col in (("resource", "rsrc_short_name"), ("role", "role_short_name")):
        if it.get(key):
            want = str(it[key])
            exact = [a for a in hits if a[col] == want]
            hits = exact or [a for a in hits if (a[col] or "").casefold() == want.casefold()]
    if len(hits) != 1:
        given = {k: it[k] for k in ('resource', 'role') if it.get(k)}
        if hits:
            raise ValueError(_t("Several assignment(s) of {task_code} match {given}: {labels} (pass taskrsrc_id)",
                                task_code=t['task_code'], given=given, labels=[label(a) for a in hits]))
        raise ValueError(_t("No assignment(s) of {task_code} match {given}: {labels}",
                            task_code=t['task_code'], given=given, labels=[label(a) for a in rows]))
    return hits[0], t, label(hits[0])


SUM_TABLES = ("SUMTASK", "SUMTASKSPREAD", "SUMTRSRC")  # P6 summary tables (Tools > Summarize)
SUMMARIZE_ADVICE = _t("In P6 choose Tools > Summarize > Open Projects (or All Projects: only that one refreshes the "
                      "global resource summaries) to refresh them.")


def _summaries_stale(con, keys: Iterable[tuple]) -> dict:
    """Summary rows that assignment unit changes leave out of date, keys = (proj_id, rsrc_id, role_id) of
    the changed assignments: SUMTASK and SUMTASKSPREAD rows of the projects, SUMTRSRC rows of the
    projects or of the resources and roles (enterprise rows have no project). They are never written:
    no recompute matched P6's stored rows (time-phased spreads; the test database's SUMTRSRC rows match
    no current assignment). {stale, tables {table: rows}, refreshed [], advice}."""
    keys = list(keys)
    ids = {k: sorted({x[i] for x in keys if x[i] is not None}) for i, k in enumerate(("proj_id", "rsrc_id", "role_id"))}
    tables: dict[str, int] = {}
    for t in SUM_TABLES:
        cols = _cols(con, t)
        conds, args = [], []
        for c in ("proj_id",) + (("rsrc_id", "role_id") if t == "SUMTRSRC" else ()):
            if c in cols and ids[c]:
                conds.append(f"{c} IN ({', '.join('?' * len(ids[c]))})")
                args += ids[c]
        if conds:
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE ({' OR '.join(conds)})" + _alive(con, t), args).fetchone()[0]
            if n:
                tables[t] = n
    return {"stale": bool(tables), "tables": tables, "refreshed": [], "advice": SUMMARIZE_ADVICE if tables else None}


def _sum_plan(s: dict) -> list[str]:
    """Plan line of _summaries_stale (none when no summary row is affected)."""
    if not s["stale"]:
        return []
    rows = _join(", ", [_t("{table} {n} row(s)", table=t, n=n) for t, n in s["tables"].items()])
    return [_t("Summaries not refreshed ({rows}): {advice}", rows=rows, advice=s['advice'])]


def _asg_update(con, project: str, it: Mapping) -> dict:
    """Set the budgeted, actual and/or remaining (or at completion) units of one assignment, with P6's
    recalculation: linked costs, units/time (fixed duration), remaining = budget for a not started
    activity when the project links them, the activity's labor / nonlabor totals."""
    bad = sorted(set(it) - ASG_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(ASG_KEYS)))
    vals: dict[str, float] = {}
    for k in ("budgeted_units", "actual_units", "remaining_units", "at_completion_units"):
        if it.get(k) is not None:
            f = None if isinstance(it[k], bool) else _num(it[k])
            if f is None or f < 0:
                raise ValueError(_t("{k} must be a number, 0 or more (not {value!r})", k=k, value=it[k]))
            vals[k] = f
    if "remaining_units" in vals and "at_completion_units" in vals:
        raise ValueError(_t("Give remaining_units or at_completion_units (= actual + remaining), not both."))
    if not vals:
        raise _Refused(_t("Nothing to change: give budgeted_units, actual_units, remaining_units or "
                          "at_completion_units."))
    a, t, label = _asg_find(con, project, it)
    code, st = t["task_code"], t["status_code"]
    dt = t["duration_type"] if "duration_type" in _cols(con, "TASK") else None
    if dt is not None and dt not in FIXED_DRTN_TYPES:
        raise ValueError(_t("{code} has duration type {dt}: P6 would recompute its duration from the units, and this "
                            "tool never changes durations. Only Fixed Duration types are handled; edit it in P6.",
                            code=code, dt=dt))
    acols = _cols(con, "TASKRSRC")
    old = {c: float(a[c] or 0) for _, c in ASG_QTY}
    ot = float(a["act_ot_qty"] or 0) if "act_ot_qty" in acols else 0.0
    new = dict(old)
    notes: list[str] = []
    if "actual_units" in vals:
        if st == "TK_NotStart" and vals["actual_units"] > 0:
            raise ValueError(_t("{code} is not started: set its actual start first (p6_update_activities), then actual "
                                "units.", code=code))
        if vals["actual_units"] < ot:
            raise ValueError(_t("actual_units {actual:g} is less than the overtime actual {ot:g}",
                                actual=vals['actual_units'], ot=ot))
        new["act_reg_qty"] = vals["actual_units"] - ot
    actual = new["act_reg_qty"] + ot
    if "at_completion_units" in vals:
        if vals["at_completion_units"] < actual:
            raise ValueError(_t("at_completion_units {at_completion:g} is less than the actual units {actual:g}",
                                at_completion=vals['at_completion_units'], actual=actual))
        new["remain_qty"] = vals["at_completion_units"] - actual
    if "remaining_units" in vals:
        new["remain_qty"] = vals["remaining_units"]
    if st == "TK_Complete" and new["remain_qty"] > 0:
        raise ValueError(_t("{code} is completed: its remaining units stay 0 (at completion = actual {actual:g}).",
                            code=code, actual=actual))
    if "budgeted_units" in vals:
        new["target_qty"] = vals["budgeted_units"]
    link = None
    if st == "TK_NotStart" and "rem_target_link_flag" in _cols(con, "PROJECT"):
        link = con.execute("SELECT rem_target_link_flag FROM PROJECT WHERE proj_id = ?", (t["proj_id"],)).fetchone()[0]
    if link == "Y":  # P6 option "Link Budget and At Completion for not started activities"
        given_rem = "remaining_units" in vals or "at_completion_units" in vals
        if "budgeted_units" in vals and given_rem and abs(new["remain_qty"] - new["target_qty"]) > 1e-9:
            raise ValueError(_t("{code} is not started and its project links budget and at completion units: give one "
                                "value (budget {budget:g} and at completion {at_completion:g} differ).",
                                code=code, budget=new['target_qty'], at_completion=new['remain_qty']))
        if "budgeted_units" in vals and not given_rem:
            new["remain_qty"] = new["target_qty"]
            notes.append(_t("remaining follows the budget (not started, budget and at completion linked)"))
        elif given_rem and "budgeted_units" not in vals:
            new["target_qty"] = new["remain_qty"]
            notes.append(_t("budget follows at completion (not started, budget and at completion linked)"))
    changed = [c for _, c in ASG_QTY if abs(new[c] - old[c]) > 1e-9]
    if not changed:
        raise _Refused(_t("Nothing to change: {code} {label} already has these units.", code=code, label=label))
    sets: dict[str, Any] = {c: new[c] for c in changed}
    price = _asg_price(con, a)  # the current price, as P6 (the stored cost_per_qty can be stale)
    linked = "cost_qty_link_flag" in acols and a["cost_qty_link_flag"] == "Y" and price is not None
    if linked:
        sets.update({ASG_COST[c]: new[c] * float(price) for c in changed if ASG_COST[c] in acols})
    elif any(ASG_COST[c] in acols for c in changed):
        notes.append(_t("costs unchanged (cost not linked to units on this assignment)"))
    for c in changed:
        rate, drtn = ASG_RATE.get(c, (None, None))
        if rate in acols:  # fixed duration: the units/time absorb the change (resource calendar hours kept)
            hrs = float(t[drtn] or 0)
            sets[rate] = (float(a[rate]) * new[c] / old[c] if old[c] > 0 and a[rate] is not None
                          else new[c] / hrs if hrs > 0 else 0.0)
    kind = ASG_TASK_KIND.get(a["rsrc_type"]) if "rsrc_type" in acols else None
    tsets = {}
    for c in changed:
        col = f"{ASG_TASK[c]}_{kind}_qty"
        if kind and col in _cols(con, "TASK"):
            tsets[col] = float(t[col] or 0) + new[c] - old[c]
    if not kind:
        notes.append(_t("resource type {type}: not rolled up to the activity's labor or nonlabor units",
                        type=a['rsrc_type']))
    now = _now_str(con)
    full = {**sets, **_stamp_cols(con, "TASKRSRC", now, create=False)}
    con.execute(f"UPDATE TASKRSRC SET {', '.join(k + '=?' for k in full)} WHERE taskrsrc_id=?",
                [*full.values(), a["taskrsrc_id"]])
    if tsets:
        full = {**tsets, **_stamp_cols(con, "TASK", now, create=False)}
        con.execute(f"UPDATE TASK SET {', '.join(k + '=?' for k in full)} WHERE task_id=?", [*full.values(), t["task_id"]])
    fmt = lambda v: f"{v:.6g}"  # noqa: E731

    def qty(c: str) -> str:
        o, n = fmt(old[c] + (ot if c == 'act_reg_qty' else 0)), fmt(new[c] + (ot if c == 'act_reg_qty' else 0))
        if c == "target_qty":
            return _t("budget {old} -> {new}", old=o, new=n)
        if c == "act_reg_qty":
            return _t("actual {old} -> {new}", old=o, new=n)
        return _t("remaining {old} -> {new}", old=o, new=n)
    parts = [qty(c) for c in changed]
    parts.append(_t("at completion {old} -> {new}", old=fmt(old['act_reg_qty'] + ot + old['remain_qty']),
                    new=fmt(actual + new['remain_qty'])))
    costs = [f"{ASG_COST[c].replace('_', ' ')} {fmt(float(a[ASG_COST[c]] or 0))} -> {fmt(sets[ASG_COST[c]])}"
             for c in changed if ASG_COST[c] in sets]
    if costs:
        parts.append(_t("{costs} ({price}/unit)", costs=", ".join(costs), price=fmt(float(price))))
    plan = _join("; ", [_t("{code} {label}: {changes}", code=code, label=label, changes=_join(", ", parts))] + notes)
    view = lambda q: {"budgeted_units": q["target_qty"], "actual_units": q["act_reg_qty"] + ot,  # noqa: E731
                      "remaining_units": q["remain_qty"], "at_completion_units": q["act_reg_qty"] + ot + q["remain_qty"]}
    log = [{"operation": "update_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
            "keys": {"taskrsrc_id": a["taskrsrc_id"], "task_id": t["task_id"], "task_code": code,
                     "resource": a["rsrc_short_name"], "role": a["role_short_name"]},
            "before": {**{k: a[k] for k in sets}, **{f"TASK.{k}": t[k] for k in tsets}},
            "after": {**sets, **{f"TASK.{k}": v for k, v in tsets.items()}}, "summary": plan}]
    return {"plan": plan, "projects": [], "log": log,
            "_sum": (t["proj_id"], a["rsrc_id"] if "rsrc_id" in acols else None, a["role_id"] if "role_id" in acols else None),
            "assignment": {"taskrsrc_id": a["taskrsrc_id"], "task_code": code, "resource": a["rsrc_short_name"],
                           "role": a["role_short_name"], "before": view(old), "after": view(new)}}


UDF_KEYS = set(UdfEdit.__required_keys__) | set(UdfEdit.__optional_keys__)


def _udf_store(con, y: sqlite3.Row, value: Any) -> tuple[str, Any, Any, list[str]]:
    """(UDFVALUE column, value to store, value as shown, notes) of a user value for UDF type y."""
    lt, label = y["logical_data_type"], y["udf_type_label"]
    kind = UDF_KINDS.get(lt)
    if kind is None:
        raise ValueError(_t("{label!r}: UDF data type {lt} is not supported", label=label, lt=lt))
    if kind == "text":
        if not isinstance(value, str):
            raise ValueError(_t("{label!r} is a text UDF: give a string, not {value!r}", label=label, value=value))
        if len(value) > UDF_TEXT_MAX:
            raise ValueError(_t("{label!r}: text longer than {max} characters ({n})",
                                label=label, max=UDF_TEXT_MAX, n=len(value)))
        return "udf_text", value, value, []
    if kind == "indicator":
        v = value.strip().upper() if isinstance(value, str) else None
        if not v or not UDF_INDICATOR.fullmatch(v):
            raise ValueError(_t("{label!r} is an indicator UDF: give UDF_G0 to UDF_G4 as P6 stores the icons, not "
                                "{value!r}", label=label, value=value))
        return "udf_text", v, v, []
    if kind in ("start_date", "finish_date"):
        if not isinstance(value, str):
            raise ValueError(_t("{label!r} is a date UDF: give 'YYYY-MM-DD[ HH:MM]', not {value!r}", label=label,
                                value=value))
        s = _fmt_dt(_parse_dt(value, label)[0])
        return "udf_date", s, s, []
    if kind == "code":
        if "udf_code_id" not in _cols(con, "UDFVALUE") or "udf_type_id" not in _cols(con, "UDFCODE"):
            raise ValueError(_t("{label!r} is a code UDF and this database has no UDFCODE table", label=label))
        rows = con.execute("SELECT udf_code_id, short_name, udf_code_name FROM UDFCODE WHERE udf_type_id = ?"
                           + _alive(con, "UDFCODE") + " ORDER BY udf_code_id", (y["udf_type_id"],)).fetchall()
        v = str(value).strip()
        hit = ([r for r in rows if r["short_name"] == v] or [r for r in rows if (r["short_name"] or "").casefold() == v.casefold()]
               or [r for r in rows if (r["udf_code_name"] or "").casefold() == v.casefold()])
        if len(hit) != 1:
            codes = [r['short_name'] for r in (hit or rows)][:30]
            raise ValueError(_t("{label!r}: several codes match {value!r}; codes: {codes}", label=label, value=value,
                                codes=codes) if hit else
                             _t("{label!r}: no code {value!r}; codes: {codes}", label=label, value=value, codes=codes))
        return "udf_code_id", hit[0]["udf_code_id"], hit[0]["short_name"], []
    f = None if isinstance(value, bool) else _num(value)
    if f is None:
        raise ValueError(_t("{label!r} is an integer UDF: give a number, not {value!r}", label=label, value=value)
                         if kind == "integer" else
                         _t("{label!r} is a {kind} UDF: give a number, not {value!r}", label=label, kind=kind,
                            value=value))
    if kind == "integer":
        if not f.is_integer():
            raise ValueError(_t("{label!r} is an integer UDF: {value!r} is not a whole number", label=label,
                                value=value))
        return "udf_number", f, int(f), []
    if kind == "number" and round(f, 2) != f:
        return "udf_number", round(f, 2), round(f, 2), [_t("rounded to 2 decimals as P6 stores it ({value!r})",
                                                            value=f)]
    return "udf_number", f, f, []


def _udf_shown(con, y: sqlite3.Row, r: Optional[sqlite3.Row]) -> Any:
    """Value of a UDFVALUE row as shown (code short name), None for no row."""
    if r is None:
        return None
    lt = y["logical_data_type"]
    if lt == "FT_CODE":
        if r["udf_code_id"] is None or "udf_type_id" not in _cols(con, "UDFCODE"):
            return None
        c = con.execute("SELECT short_name FROM UDFCODE WHERE udf_code_id = ?", (r["udf_code_id"],)).fetchone()
        return c[0] if c else f"udf_code_id {r['udf_code_id']}"
    return _udf_out(lt, r[UDF_VALUE.get(lt, "udf_text")])


def _udf_set(con, project: str, it: Mapping) -> dict:
    """Set or clear one activity UDF value (UDFVALUE row of udf_type_id + task_id): insert, update (a
    soft-deleted row is revived) or delete (hard, as P6; its trigger logs REFRDEL)."""
    bad = sorted(set(it) - UDF_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(UDF_KEYS)))
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code is required"))
    clear = it.get("clear", False)
    if not isinstance(clear, bool):
        raise ValueError(_t("clear must be true or false"))
    value = it.get("value")
    if clear and value is not None:
        raise ValueError(_t("Give value or clear=True, not both."))
    if not clear and (value is None or value == ""):
        raise ValueError(_t("value is required (clear=True removes the value)"))
    t = _task(con, project, it["task_code"])
    y = _udf_type(con, "TASK", it.get("udf"))
    label, code, tid, uid = y["udf_type_label"], t["task_code"], t["task_id"], y["udf_type_id"]
    if "formula" in _cols(con, "UDFTYPE") and y["formula"]:
        raise ValueError(_t("{label!r} is a formula UDF ({formula}): P6 computes its value", label=label,
                            formula=y['formula']))
    vcols = _cols(con, "UDFVALUE")
    old = con.execute("SELECT * FROM UDFVALUE WHERE udf_type_id = ? AND fk_id = ?", (uid, tid)).fetchone()
    dead = old is not None and "delete_session_id" in vcols and old["delete_session_id"] is not None
    live = None if dead else old
    before = _udf_shown(con, y, live)
    keys = {"udf_type_id": uid, "fk_id": tid, "task_code": code, "udf": label}
    now = _now_str(con)
    if clear:
        if live is None:
            raise _Refused(_t("Nothing to clear: {code} has no {label!r} value.", code=code, label=label))
        col = "udf_code_id" if y["logical_data_type"] == "FT_CODE" else UDF_VALUE.get(y["logical_data_type"], "udf_text")
        con.execute("DELETE FROM UDFVALUE WHERE udf_type_id = ? AND fk_id = ?", (uid, tid))
        plan = _t("{code} {label!r}: {before!r} -> cleared", code=code, label=label, before=before)
        log = [{"operation": "clear_udf", "proj_id": t["proj_id"], "table": "UDFVALUE", "keys": keys,
                "before": {col: live[col]}, "after": None, "summary": plan}]
        after = None
    else:
        col, stored, after, notes = _udf_store(con, y, value)
        if live is not None:
            cur = live[col]
            same = (cur is not None and abs(float(cur) - float(stored)) <= 1e-9 if col == "udf_number"
                    else _db_dt(cur) == _db_dt(stored) if col == "udf_date" else cur == stored)
            if same:
                raise _Refused(_t("Nothing to change: {code} {label!r} is already {after!r}.", code=code, label=label,
                                  after=after))
        if old is not None:
            sets = {col: stored, "proj_id": t["proj_id"], **_stamp_cols(con, "UDFVALUE", now, create=False)}
            if dead:
                sets.update({c: None for c in ("delete_session_id", "delete_date") if c in vcols})
            con.execute(f"UPDATE UDFVALUE SET {', '.join(k + ' = ?' for k in sets)} WHERE udf_type_id = ? AND fk_id = ?",
                        [*sets.values(), uid, tid])
        else:
            row = {"udf_type_id": uid, "fk_id": tid, "proj_id": t["proj_id"], col: stored,
                   **_stamp_cols(con, "UDFVALUE", now, create=True)}
            con.execute(f"INSERT INTO UDFVALUE ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        plan = _join("; ", [_t("{code} {label!r}: {before!r} -> {after!r}", code=code, label=label, before=before,
                               after=after)] + notes)
        log = [{"operation": "update_udf", "proj_id": t["proj_id"], "table": "UDFVALUE", "keys": keys,
                "before": None if live is None else {col: live[col]}, "after": {col: stored}, "summary": plan}]
    return {"plan": plan, "projects": [], "log": log,
            "udf": {"task_code": code, "udf": label, "data_type": UDF_KINDS.get(y["logical_data_type"]),
                    "before": before, "after": after}}


def _udf_next(res: dict) -> dict:
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the values (UDFs do not move dates: no F9 needed).")
    return res


# ----------------------------------------------------------------- activity code values and WBS moves

CODE_KEYS = set(CodeEdit.__required_keys__) | set(CodeEdit.__optional_keys__)
MOVE_KEYS = set(WbsMove.__required_keys__)
CODES_NOTE = _t("Activity codes do not move dates: no project is marked stale and no F9 is needed.")


def _code_value(tree: Mapping[int, dict], type_name: str, value: str) -> dict:
    """Code of a type (_code_tree) a user value names: short name, then path, then name; at each step the
    exact text first, then case ignored. Several codes at the first step that matches raise with their paths."""
    v = value.strip()
    order = sorted(tree.values(), key=lambda c: c["sort"])
    for key in ("short_name", "path", "name"):
        for same in (lambda x: x == v, lambda x: x.casefold() == v.casefold()):
            hit = [c for c in order if same(c[key] or "")]
            if len(hit) > 1:
                raise ValueError(_t("Several {type_name} codes match {value!r}: {codes}; give the code path.",
                                    type_name=type_name, value=value, codes=[c['path'] for c in hit][:30]))
            if hit:
                return hit[0]
    raise ValueError(_t("No {type_name} code {value!r}; codes: {codes}",
                        type_name=type_name, value=value, codes=[c['path'] for c in order][:30]))


def _code_set(con, project: str, it: Mapping) -> dict:
    """Assign (insert or replace) or clear one activity code value: the TASKACTV row of task_id + code type
    (P6 keeps one value per type per activity: its primary key). The type is the one the activity's project
    sees (_code_type: project, EPS, global); a soft-deleted row is revived; clear is a hard delete, as P6
    (its trigger logs REFRDEL). Codes move no date: projects stays empty."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object with task_code and code_type"))
    bad = sorted(set(it) - CODE_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(CODE_KEYS)))
    for k in ("task_code", "code_type"):
        if not isinstance(it.get(k), str) or not it[k].strip():
            raise ValueError(_t("{k} is required", k=k))
    clear = it.get("clear", False)
    if not isinstance(clear, bool):
        raise ValueError(_t("clear must be true or false"))
    value = it.get("code_value")
    if clear and value is not None:
        raise ValueError(_t("Give code_value or clear=True, not both."))
    if not clear and (not isinstance(value, str) or not value.strip()):
        raise ValueError(_t("code_value is required (clear=True removes the value)"))
    t = _task(con, project, it["task_code"])
    info = _code_type(con, t["proj_id"], it["code_type"])
    type_id, tname = info["type_id"], info["type"]
    tree = _code_tree(con, type_id)
    cols = _cols(con, "TASKACTV")
    rows = con.execute("SELECT * FROM TASKACTV WHERE task_id = ? AND actv_code_type_id = ?",
                       (t["task_id"], type_id)).fetchall()
    live = [r for r in rows if "delete_session_id" not in cols or r["delete_session_id"] is None]
    old_id = live[0]["actv_code_id"] if live else None
    shown = lambda cid: None if cid is None else tree[cid]["path"] if cid in tree else f"actv_code_id {cid}"  # noqa: E731
    before = shown(old_id)
    code = t["task_code"]
    keys = {"task_id": t["task_id"], "actv_code_type_id": type_id, "task_code": code, "code_type": tname}
    if clear:
        if not live:
            raise _Refused(_t("Nothing to clear: {code} has no {code_type!r} code.", code=code, code_type=tname))
        con.execute("DELETE FROM TASKACTV WHERE task_id = ? AND actv_code_type_id = ?", (t["task_id"], type_id))
        plan = _t("{code} {code_type!r}: {before!r} -> cleared", code=code, code_type=tname, before=before)
        log = [{"operation": "clear_activity_code", "proj_id": t["proj_id"], "table": "TASKACTV", "keys": keys,
                "before": {"actv_code_id": old_id}, "after": None, "summary": plan}]
        after = None
    else:
        c = _code_value(tree, tname, value)
        after = c["path"]
        if old_id == c["id"] and len(rows) == 1:
            raise _Refused(_t("Nothing to change: {code} {code_type!r} is already {after!r}.", code=code,
                              code_type=tname, after=after))
        now = _now_str(con)
        if rows:  # replace the value (one row per type and activity), reviving a soft-deleted row
            sets = {"actv_code_id": c["id"], "proj_id": t["proj_id"], **_stamp_cols(con, "TASKACTV", now, create=False),
                    "delete_session_id": None, "delete_date": None}
            sets = {k: v for k, v in sets.items() if k in cols}
            con.execute(f"UPDATE TASKACTV SET {', '.join(k + ' = ?' for k in sets)} "
                        "WHERE task_id = ? AND actv_code_type_id = ?", [*sets.values(), t["task_id"], type_id])
        else:
            row = {"task_id": t["task_id"], "actv_code_type_id": type_id, "actv_code_id": c["id"],
                   "proj_id": t["proj_id"], **_stamp_cols(con, "TASKACTV", now, create=True)}
            row = {k: v for k, v in row.items() if k in cols}
            con.execute(f"INSERT INTO TASKACTV ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        plan = _t("{code} {code_type!r}: {before!r} -> {after!r}", code=code, code_type=tname, before=before,
                  after=after)
        log = [{"operation": "update_activity_code", "proj_id": t["proj_id"], "table": "TASKACTV", "keys": keys,
                "before": None if old_id is None else {"actv_code_id": old_id}, "after": {"actv_code_id": c["id"]},
                "summary": plan}]
    return {"plan": plan, "projects": [], "log": log,
            "code": {"task_code": code, "code_type": tname, "scope": info["scope"], "before": before, "after": after}}


def _codes_next(res: dict) -> dict:
    """Result note of p6_update_activity_codes: codes move no date."""
    res["schedule_effect"] = CODES_NOTE
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the codes. {note}", note=CODES_NOTE)
    return res


def _wbs_find(con, tree: list[dict], pid: int, project: str, wbs: Any) -> dict:
    """WBS node of the project (a _wbs_tree row) named by wbs: its WBS code as _wbs_tree writes it (project node
    first), then the code without the project's own segment, then its name when one node of the project has it;
    exact text first, then case ignored. The project node itself is a valid target (P6 keeps activities there).
    A WBS code that starts with another project's ID raises with that project."""
    if not isinstance(wbs, str) or not wbs.strip():
        raise ValueError(_t("wbs is required (a WBS code as p6_list_wbs shows it, or a WBS name)"))
    v = wbs.strip()
    sep = _name_sep(con, pid)
    head = tree[0]["wbs_code"] + sep if tree else None
    rel = lambda n: n["wbs_code"][len(head):] if head and n["wbs_code"].startswith(head) else None  # noqa: E731
    for get in (lambda n: n["wbs_code"], rel, lambda n: n["wbs_name"]):
        for same in (lambda x: x == v, lambda x: x.casefold() == v.casefold()):
            hit = [n for n in tree if get(n) is not None and same(get(n))]
            if len(hit) > 1:
                raise ValueError(_t("Several WBS nodes of {project} match {wbs!r}: {codes}; give the WBS code.",
                                    project=project, wbs=wbs, codes=[n['wbs_code'] for n in hit][:30]))
            if hit:
                return hit[0]
    other = con.execute("SELECT proj_short_name FROM PROJECT WHERE proj_short_name = ? AND proj_id <> ? "
                        "AND project_flag = 'Y'" + _alive(con, "PROJECT"), (v.split(sep, 1)[0], pid)).fetchone()
    if other:
        raise ValueError(_t("WBS {wbs!r} belongs to project {other}: activities move only within their project here "
                            "(in P6, with both projects open, giving an activity a WBS of the other project moves it "
                            "there with its links, assignments and codes).", wbs=wbs, other=other[0]))
    raise ValueError(_t("WBS {wbs!r} not found in {project}; WBS codes: {codes}",
                        wbs=wbs, project=project, codes=[n['wbs_code'] for n in tree][:30]))


def _wbs_summaries(con, pid: int, tree: list[dict], nodes: Iterable[int]) -> list[str]:
    """Activity IDs of the WBS summary activities (TT_WBS) whose span covers one of the nodes: those in the node
    or one of its ancestors (P6 spans a WBS summary over its WBS node and every node below)."""
    parent = {n["wbs_id"]: n["parent_wbs_id"] for n in tree}
    up: set = set()
    for w in nodes:
        while w in parent and w not in up:
            up.add(w)
            w = parent[w]
    if not up:
        return []
    return [r[0] for r in con.execute(
        f"SELECT task_code FROM TASK WHERE proj_id = ? AND task_type = 'TT_WBS' AND wbs_id IN {_ids_sql(up)}"
        + _alive(con, "TASK") + " ORDER BY task_code, task_id", (pid,))]


def _act_move(con, project: str, it: Mapping, trees: dict) -> dict:
    """Move one activity to another WBS node of its project (TASK.wbs_id). Dates depend on the WBS only through
    WBS summary activities: the project is stale when one spans the old or the new node (or the activity is one),
    else there is nothing to reschedule. trees: per-call cache of _wbs_tree by proj_id."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object with task_code and wbs"))
    bad = sorted(set(it) - MOVE_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(MOVE_KEYS)))
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code is required"))
    t = _task(con, project, it["task_code"])
    pid, code = t["proj_id"], t["task_code"]
    if pid not in trees:
        trees[pid] = _wbs_tree(con, pid)
    tree = trees[pid]
    node = _wbs_find(con, tree, pid, project, it.get("wbs"))
    old = next((n for n in tree if n["wbs_id"] == t["wbs_id"]), None)
    old_code = old["wbs_code"] if old else f"wbs_id {t['wbs_id']}"
    if node["wbs_id"] == t["wbs_id"]:
        raise _Refused(_t("Nothing to change: {code} is already in {wbs}.", code=code, wbs=node['wbs_code']))
    sets = {"wbs_id": node["wbs_id"], **_stamp_cols(con, "TASK", _now_str(con), create=False)}
    con.execute(f"UPDATE TASK SET {', '.join(k + ' = ?' for k in sets)} WHERE task_id = ?", [*sets.values(), t["task_id"]])
    spans = _wbs_summaries(con, pid, tree, [w for w in (t["wbs_id"], node["wbs_id"]) if w is not None])
    if t["task_type"] == "TT_WBS" and code not in spans:
        spans.append(code)
    what = dict(code=code, name=t['task_name'], old=old_code, new=node['wbs_code'])
    if not spans:
        plan = _t("{code} '{name}': WBS {old} -> {new}", **what)
    elif len(spans) > 10:
        plan = _t("{code} '{name}': WBS {old} -> {new} (WBS summary activities to reschedule: {summaries} ...)",
                  summaries=", ".join(spans[:10]), **what)
    else:
        plan = _t("{code} '{name}': WBS {old} -> {new} (WBS summary activities to reschedule: {summaries})",
                  summaries=", ".join(spans), **what)
    log = [{"operation": "move_activity", "proj_id": pid, "table": "TASK",
            "keys": {"task_id": t["task_id"], "task_code": code},
            "before": {"wbs_id": t["wbs_id"]}, "after": {"wbs_id": node["wbs_id"]}, "summary": plan}]
    return {"plan": plan, "projects": [pid] if spans else [], "log": log, "_pid": pid,
            "move": {"task_code": code, "task_name": t["task_name"], "from_wbs": old_code, "to_wbs": node["wbs_code"],
                     "wbs_summaries": spans}}


def _moves_next(res: dict, stale: bool) -> dict:
    """Result note of p6_move_activities: what the user must do in P6."""
    res["schedule_effect"] = (
        _t("A WBS summary activity spans the old or the new WBS: press F9 in P6 to reschedule it.") if stale else
        _t("Dates do not depend on the WBS here (no WBS summary activity spans the old or the new WBS): no F9 "
           "needed."))
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the activities under their new WBS. {effect} WBS rollups (p6_list_wbs, P6's "
                         "WBS bands) follow at once; P6's summary tables only after Tools > Summarize.",
                         effect=res["schedule_effect"])
    return res


# ----------------------------------------------------------------- delete one activity

# Rows that only point at an activity (an issue raised on it): kept, the link cleared. Every other
# table with a task_id, pred_task_id or taskrsrc_id column holds rows of the activity and loses them.
ACT_DEL_CLEAR = (("PROJISSU", "task_id"),)
ACT_DEL_ORDER = ("TASKACTV", "UDFVALUE", "TASKPROC", "PROJCOST", "TASKRSRC", "TASKPRED",
                 "TASK")  # children first, as DEL_ORDER
ACT_DEL_OWN = {"task_id": "_dt", "pred_task_id": "_dt", "taskrsrc_id": "_dr"}  # as DEL_OWN, activities only
ACT_DEL_UDF = {"TASK": "_dt", "TASKRSRC": "_dr", "TASKPROC": ("proc_id", "task_id", "_dt"),
               "PROJCOST": ("cost_item_id", "task_id", "_dt")}
ACT_SNAPSHOT = ("task_code", "task_name", "task_type", "status_code", "wbs_id", "clndr_id", "target_drtn_hr_cnt",
                "remain_drtn_hr_cnt", "cstr_type", "cstr_date", "act_start_date", "act_end_date", "phys_complete_pct")


def _act_del_where(con, t: str) -> list[str]:
    return _owned_where(con, t, ACT_DEL_OWN, ACT_DEL_UDF)


def _act_delete_rows(con, task_ids: Iterable[int]) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Hard-delete activities and every row of the schema that belongs to them: rows carrying their
    task_id or pred_task_id (links both ways, codes, notebooks, steps, expenses, documents, risks...),
    their assignments and the assignments' rows (taskrsrc_id: period actuals, timesheet hours, codes),
    UDF values of both, and the read marks of their discussions. ACT_DEL_CLEAR rows stay with the link
    cleared. Returns (deleted per table, cleared per column, rows still naming them: must be empty)."""
    _temp_id_sets(con, ("_dt", "_dr"))
    con.executemany("INSERT OR IGNORE INTO temp._dt VALUES (?)", [(int(i),) for i in task_ids])
    con.execute("INSERT OR IGNORE INTO temp._dr SELECT taskrsrc_id FROM TASKRSRC WHERE task_id IN (SELECT id FROM temp._dt)")
    cleared, counts = {}, {}
    for t, c in ACT_DEL_CLEAR:
        if c in _cols(con, t):
            n = con.execute(f"UPDATE {t} SET {c} = NULL WHERE {c} IN (SELECT id FROM temp._dt)").rowcount
            if n:
                cleared[f"{t}.{c}"] = n
    if "discussion_id" in _cols(con, "DISCUSSION_READ") and {"discussion_id", "task_id"} <= _cols(con, "DISCUSSION"):
        n = con.execute("DELETE FROM DISCUSSION_READ WHERE discussion_id IN (SELECT discussion_id FROM DISCUSSION "
                        "WHERE task_id IN (SELECT id FROM temp._dt))").rowcount
        if n:
            counts["DISCUSSION_READ"] = n
    tables = _db_tables(con)
    for t in [t for t in tables if t not in ACT_DEL_ORDER] + [t for t in ACT_DEL_ORDER if t in tables]:
        conds = _act_del_where(con, t)
        if conds:
            n = con.execute(f"DELETE FROM {t} WHERE {' OR '.join(conds)}").rowcount
            if n:
                counts[t] = n
    left = {}
    for t in tables:
        conds = _act_del_where(con, t)
        if conds:
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE {' OR '.join(conds)}").fetchone()[0]
            if n:
                left[t] = n
    return counts, cleared, left


# ----------------------------------------------------------------- batch writes

def _batch(con, items: Sequence, apply_one: Callable[[int, Any], dict]) -> dict:
    """Apply apply_one(index, item) to every item inside the open write transaction, each in its own
    savepoint. apply_one changes the database and returns {plan: str, log: [entries], projects:
    [proj_ids], **extra}, or raises ValueError: that item alone is rolled back and reported. Ids of
    inserts come from _next_key in the same transaction. Returns {items (one report per item: index,
    ok, plan or error, extra keys), plan, log, projects, failed}."""
    out: dict[str, Any] = {"items": [], "plan": [], "log": [], "projects": set(), "failed": 0}
    for i, item in enumerate(items):
        con.execute("SAVEPOINT p6_batch_item")
        try:
            r = apply_one(i, item)
        except ValueError as e:
            con.execute("ROLLBACK TO p6_batch_item")
            con.execute("RELEASE p6_batch_item")
            out["items"].append({"index": i, "ok": False, "error": str(e)})
            out["failed"] += 1
            continue
        except BaseException:
            con.execute("ROLLBACK TO p6_batch_item")
            con.execute("RELEASE p6_batch_item")
            raise
        con.execute("RELEASE p6_batch_item")
        extra = {k: v for k, v in r.items() if k not in ("plan", "log", "projects") and not k.startswith("_")}
        out["items"].append({"index": i, "ok": True, "plan": r["plan"], **extra})
        out["plan"].append(r["plan"])
        out["log"] += r.get("log") or []
        out["projects"] |= {p for p in r.get("projects") or () if p is not None}
    return out


def _batch_commit(con, b: dict, confirm: bool, head: str, backup: Optional[str], tail: Sequence[str] = ()) -> dict:
    """All or nothing: commit every item of _batch result b (one edit log entry per item), or, when an
    item failed, nothing (a dry run reports would_refuse; confirm returns applied False). The report
    per item is under items."""
    n, bad = len(b["items"]), b["failed"]
    plan = [head] + [_join("", ["  ", p]) for p in b["plan"]] + list(tail)
    reasons = [_t("{bad} of {n} item(s) cannot be applied (see items): nothing is written",
                  bad=bad, n=n)] if bad else []
    if not n:
        reasons = [_t("no items")]
    if reasons and confirm:
        return {"applied": False, "error": _t("{reasons} (all or nothing).", reasons=_join(" ", reasons)),
                "items": b["items"]}
    if backup:
        plan.append(_t("Backup: {path}", path=backup))
    res = _commit(con, plan, confirm, projects=b["projects"], log=b["log"])
    res["items"] = b["items"]
    if not confirm:
        res.update(would_refuse=bool(reasons), refuse_reasons=reasons)
        if reasons:
            res["next"] = _t("The apply (dry_run=false) would be refused: {reasons}", reasons=_join(" ", reasons))
    return res


def _create_eps(con, eps_id: str, eps_name: str, parent_wbs: Optional[int], now: str) -> int:
    """Insert an EPS node (PROJECT row with project_flag N plus its PROJWBS node); returns the node wbs_id.
    Refuses a name already used by a project, baseline or EPS node (tools look PROJECT up by name)."""
    if con.execute("SELECT 1 FROM PROJECT WHERE proj_short_name = ?" + _alive(con, "PROJECT"), (eps_id,)).fetchone():
        raise ValueError(_t("{eps_id!r} is already used by a project or EPS node: choose another EPS ID.",
                            eps_id=eps_id))
    root_obs = con.execute("SELECT obs_id FROM OBS WHERE parent_obs_id IS NULL"
                           + _alive(con, "OBS") + " ORDER BY seq_num, obs_id").fetchone()
    pid = _next_key(con, "PROJECT", "proj_id")
    _insert(con, "PROJECT", {"proj_id": pid, "proj_short_name": eps_id, "project_flag": "N",
                             "guid": _guid(), **_stamp_cols(con, "PROJECT", now, create=True)})
    wid = _next_key(con, "PROJWBS", "wbs_id")
    _insert(con, "PROJWBS", {"wbs_id": wid, "proj_id": pid, "parent_wbs_id": parent_wbs,
                             "obs_id": root_obs[0] if root_obs else None, "seq_num": 0,
                             "proj_node_flag": "Y", "sum_data_flag": "N", "status_code": "WS_Open",
                             "wbs_short_name": eps_id, "wbs_name": eps_name, "guid": _guid(),
                             **_stamp_cols(con, "PROJWBS", now, create=True)})
    return wid


# ----------------------------------------------------------------- delete projects

# A P6 GUI delete (compared on this database, 116 projects and their EPS on 2026-10-19) hard-deletes
# the rows, children first, in this order per project; the AFTER DELETE triggers log each row in
# REFRDEL. Nothing is soft-deleted (delete_session_id stays unused) and NEXTKEY is not touched.
DEL_ORDER = ("TASKACTV", "UDFVALUE", "TASKPROC", "PROJCOST", "TASKRISK", "PROJRISK", "TASKRSRC", "TASKPRED", "TASK",
             "ACTVCODE", "ACTVTYPE", "PROJWBS", "CALENDAR", "PROJECT")
# (steps, expenses and risks after UDFVALUE, so that their UDF values are still found: placed, not measured)
# Never deleted from: delete logs, key counters, cross references and P6 sessions.
DEL_SKIP = {"REFRDEL", "NEXTKEY", "PKXREF", "USESSION"}
# Column -> set of deleted ids it belongs to (temp tables built per run). Every table of the schema
# that has one of these columns loses the matching rows: TASKPRED by either end (links to or from
# other projects), ACTVCODE and TASKACTV through the project's activity code types.
DEL_OWN = {"proj_id": "_dp", "task_id": "_dt", "pred_task_id": "_dt", "wbs_id": "_dw", "taskrsrc_id": "_dr",
           "actv_code_type_id": "_dct"}
# UDFVALUE.fk_id per UDFTYPE.table_name: a temp set, or (id column, owner column, temp set) for the rows of
# a table owned by those ids (steps and expenses of the activities, risks of the projects).
DEL_UDF = {"PROJECT": "_dp", "PROJWBS": "_dw", "TASK": "_dt", "TASKRSRC": "_dr",
           "TASKPROC": ("proc_id", "task_id", "_dt"), "PROJCOST": ("cost_item_id", "proj_id", "_dp"),
           "PROJRISK": ("risk_id", "proj_id", "_dp")}
# Columns of rows that stay but may name a deleted project: cleared (project baseline, copy source...).
DEL_CLEAR = (("PROJECT", "sum_base_proj_id"), ("PROJECT", "source_proj_id"), ("PROJISSU", "base_proj_id"))
# Orphan check: column -> (parent table, key). UDFVALUE.fk_id is checked per UDFTYPE.table_name.
ORPHAN_REFS = {"proj_id": ("PROJECT", "proj_id"), "orig_proj_id": ("PROJECT", "proj_id"),
               "sum_base_proj_id": ("PROJECT", "proj_id"), "pred_proj_id": ("PROJECT", "proj_id"),
               "base_proj_id": ("PROJECT", "proj_id"), "task_id": ("TASK", "task_id"),
               "pred_task_id": ("TASK", "task_id"), "wbs_id": ("PROJWBS", "wbs_id"),
               "parent_wbs_id": ("PROJWBS", "wbs_id"), "taskrsrc_id": ("TASKRSRC", "taskrsrc_id"),
               "actv_code_type_id": ("ACTVTYPE", "actv_code_type_id"), "actv_code_id": ("ACTVCODE", "actv_code_id"),
               "parent_actv_code_id": ("ACTVCODE", "actv_code_id"), "clndr_id": ("CALENDAR", "clndr_id"),
               "base_clndr_id": ("CALENDAR", "clndr_id")}


def _db_tables(con) -> list[str]:
    """Tables of the database that may hold project data (not the delete logs and key counters)."""
    return [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                                      "'sqlite_%' ORDER BY name") if r[0] not in DEL_SKIP and not r[0].startswith("DLT")]


def _orphans(con) -> dict[str, int]:
    """Rows whose id column names a row that does not exist: {'TABLE.col -> PARENT': count}, non-zero
    only. Covers every table with a column of ORPHAN_REFS and UDFVALUE.fk_id per UDFTYPE.table_name."""
    out = {}
    for t in _db_tables(con):
        for c in sorted(_cols(con, t)):
            if c in ORPHAN_REFS and ORPHAN_REFS[c] != (t, c):
                pt, pk = ORPHAN_REFS[c]
                n = con.execute(f"SELECT COUNT(*) FROM {t} x WHERE x.{c} IS NOT NULL AND NOT EXISTS "
                                f"(SELECT 1 FROM {pt} p WHERE p.{pk} = x.{c})").fetchone()[0]
                if n:
                    out[f"{t}.{c} -> {pt}"] = n
    if {"fk_id", "udf_type_id"} <= _cols(con, "UDFVALUE") and _cols(con, "UDFTYPE"):
        for tn, pk in (("PROJECT", "proj_id"), ("PROJWBS", "wbs_id"), ("TASK", "task_id"), ("TASKRSRC", "taskrsrc_id"),
                       ("RSRC", "rsrc_id"), ("TASKPROC", "proc_id"), ("PROJCOST", "cost_item_id"), ("PROJRISK", "risk_id")):
            if pk not in _cols(con, tn):
                continue
            n = con.execute(f"SELECT COUNT(*) FROM UDFVALUE v JOIN UDFTYPE u ON u.udf_type_id = v.udf_type_id "
                            f"WHERE u.table_name = ? AND NOT EXISTS (SELECT 1 FROM {tn} p WHERE p.{pk} = v.fk_id)",
                            (tn,)).fetchone()[0]
            if n:
                out[f"UDFVALUE.fk_id -> {tn}"] = n
    return out


def _del_sets(con, pids: Iterable[int]) -> None:
    """Temp tables of the ids a delete removes: projects, their activities, WBS, assignments, code types."""
    _temp_id_sets(con, ("_dp", "_dt", "_dw", "_dr", "_dct"))
    con.executemany("INSERT OR IGNORE INTO temp._dp VALUES (?)", [(int(p),) for p in pids])
    con.execute("INSERT OR IGNORE INTO temp._dt SELECT task_id FROM TASK WHERE proj_id IN (SELECT id FROM temp._dp)")
    con.execute("INSERT OR IGNORE INTO temp._dw SELECT wbs_id FROM PROJWBS WHERE proj_id IN (SELECT id FROM temp._dp)")
    con.execute("INSERT OR IGNORE INTO temp._dr SELECT taskrsrc_id FROM TASKRSRC WHERE proj_id IN "
                "(SELECT id FROM temp._dp) OR task_id IN (SELECT id FROM temp._dt)")
    if "proj_id" in _cols(con, "ACTVTYPE"):
        con.execute("INSERT OR IGNORE INTO temp._dct SELECT actv_code_type_id FROM ACTVTYPE WHERE proj_id IN "
                    "(SELECT id FROM temp._dp)")


def _temp_id_sets(con, names: Iterable[str]) -> None:
    """Empty temp tables of ids (id INTEGER PRIMARY KEY) for a delete."""
    for t in names:
        con.execute(f"DROP TABLE IF EXISTS temp.{t}")
        con.execute(f"CREATE TEMP TABLE {t} (id INTEGER PRIMARY KEY)")


def _owned_where(con, t: str, own: Mapping[str, str], udf: Mapping[str, str]) -> list[str]:
    """Conditions (OR) that select the rows of table t belonging to the ids in the temp sets: a column
    of own (column -> temp set), or a UDFVALUE whose UDF type is on a table of udf (table -> temp set)."""
    conds = [f"{c} IN (SELECT id FROM temp.{s})" for c, s in own.items()
             if c in _cols(con, t) and not (c == "actv_code_type_id" and t == "ACTVTYPE")]
    if t == "UDFVALUE" and _cols(con, "UDFTYPE"):
        for tn, s in udf.items():
            if isinstance(s, tuple):  # rows of tn owned by the ids: the UDF values go before them (DEL_ORDER)
                pk, owner, s = s
                if not {pk, owner} <= _cols(con, tn):
                    continue
                ids = f"SELECT {pk} FROM {tn} WHERE {owner} IN (SELECT id FROM temp.{s})"
            else:
                ids = f"SELECT id FROM temp.{s}"
            conds.append(f"(fk_id IN ({ids}) AND udf_type_id IN (SELECT udf_type_id FROM UDFTYPE "
                         f"WHERE table_name = '{tn}'))")
    return conds


def _del_where(con, t: str) -> list[str]:
    """Conditions (OR) that select the rows of table t belonging to the deleted projects' ids."""
    return _owned_where(con, t, DEL_OWN, DEL_UDF)


def _delete_rows(con, pids: Iterable[int]) -> tuple[dict[str, int], dict[str, int]]:
    """Hard-delete the projects pids and every row of the schema that belongs to them, children first
    (P6's order, then the other tables). Returns (rows deleted per table, rows deleted per table that
    carry the proj_id of a project not deleted)."""
    _del_sets(con, pids)
    tables = _db_tables(con)
    order = [t for t in tables if t not in DEL_ORDER] + [t for t in DEL_ORDER if t in tables]
    counts, foreign = {}, {}
    for t in order:
        conds = _del_where(con, t)
        if not conds:
            continue
        where = " OR ".join(conds)
        if "proj_id" in _cols(con, t):
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE ({where}) AND proj_id IS NOT NULL AND proj_id NOT IN "
                            "(SELECT id FROM temp._dp)").fetchone()[0]
            if n:
                foreign[t] = n
        n = con.execute(f"DELETE FROM {t} WHERE {where}").rowcount
        if n:
            counts[t] = n
    return counts, foreign


def _cross_links(con) -> dict:
    """Relationships between a deleted activity and one that stays (temp sets of _del_sets)."""
    q = ("FROM TASKPRED r JOIN TASK s ON s.task_id = r.task_id JOIN TASK p ON p.task_id = r.pred_task_id "
         "JOIN PROJECT sp ON sp.proj_id = s.proj_id JOIN PROJECT pp ON pp.proj_id = p.proj_id WHERE "
         "(r.task_id IN (SELECT id FROM temp._dt)) <> (r.pred_task_id IN (SELECT id FROM temp._dt))")
    n = con.execute("SELECT COUNT(*) " + q).fetchone()[0]
    kept = sorted({r[0] for r in con.execute(
        "SELECT CASE WHEN r.task_id IN (SELECT id FROM temp._dt) THEN p.proj_id ELSE s.proj_id END " + q)})
    rows = con.execute("SELECT pp.proj_short_name AS pp, p.task_code AS pc, sp.proj_short_name AS sp, "
                       "s.task_code AS sc, r.pred_type AS ty " + q + " ORDER BY r.task_pred_id LIMIT 15").fetchall()
    return {"count": n, "sample": [f"{r['pp']} {r['pc']} -> {r['sp']} {r['sc']} {REL_TYPES_REV.get(r['ty'], r['ty'])}"
                                   for r in rows],
            "other_proj_ids": kept,
            "note": _t("deleted with the project (P6 does the same); the other project needs F9")}


def _eps_ancestors(con, pids: Iterable[int]) -> list[dict]:
    """EPS nodes above the projects pids, deepest first: {wbs_id, proj_id, eps_id, depth}."""
    nodes = {n["wbs_id"]: n for n in _eps_nodes(con)}
    out: dict[int, dict] = {}
    for (parent,) in con.execute("SELECT parent_wbs_id FROM PROJWBS WHERE proj_node_flag = 'Y' AND proj_id IN "
                                 f"{_ids_sql(pids)}").fetchall():
        chain, w = [], parent
        while w in nodes and w not in chain and len(chain) < 100:
            chain.append(w)
            w = nodes[w]["parent_wbs_id"]
        for d, w in enumerate(reversed(chain)):
            out[w] = {**nodes[w], "depth": d}
    return sorted(out.values(), key=lambda n: -n["depth"])


def _empty_eps(con, candidates: list[dict]) -> list[dict]:
    """Candidate EPS nodes (deepest first) left without any project or child EPS node, counting the
    nodes this pass removes as gone."""
    gone: set[int] = set()
    for n in candidates:
        kids = {r[0] for r in con.execute("SELECT wbs_id FROM PROJWBS WHERE parent_wbs_id = ?"
                                          + _alive(con, "PROJWBS"), (n["wbs_id"],))}
        if not kids - gone:
            gone.add(n["wbs_id"])
    return [n for n in candidates if n["wbs_id"] in gone]


def _delete_targets(con, names: list[str], include_baselines: bool, allow_templates: bool) -> tuple[list[dict], list[dict]]:
    """(projects named, their baselines) as {proj_id, project, kind, activities, status}; ValueError for
    unknown names, EPS nodes and templates (unless allowed)."""
    found, missing, errs = [], [], []
    for name in names:
        r = con.execute("SELECT p.proj_id, p.project_flag, p.orig_proj_id, w.status_code FROM PROJECT p LEFT JOIN "
                        "PROJWBS w ON w.proj_id = p.proj_id AND w.proj_node_flag = 'Y'" + _alive(con, "PROJWBS", "w")
                        + " WHERE p.proj_short_name = ?" + _alive(con, "PROJECT", "p"), (name,)).fetchone()
        if r is None:
            missing.append(name)
        elif (r["project_flag"] or "Y") != "Y":
            errs.append(_t("{name} is an EPS node (delete_empty_eps removes EPS nodes left empty)", name=name))
        elif r["status_code"] == "WS_Template" and not allow_templates:
            errs.append(_t("{name} is a template (status WS_Template): pass allow_templates=True to delete it",
                           name=name))
        else:
            found.append({"proj_id": r["proj_id"], "project": name,
                          "kind": "baseline" if r["orig_proj_id"] else "project", "status": r["status_code"]})
    if missing:
        errs.insert(0, _t("Project not found: {missing}", missing=missing))
    if errs:
        raise ValueError(_join("; ", errs))
    ids = {p["proj_id"] for p in found}
    bls = [{"proj_id": r[0], "project": r[1], "kind": "baseline", "of": r[2], "status": None} for r in con.execute(
        "SELECT b.proj_id, b.proj_short_name, o.proj_short_name FROM PROJECT b JOIN PROJECT o ON o.proj_id = "
        f"b.orig_proj_id WHERE b.orig_proj_id IN {_ids_sql(ids)}" + _alive(con, "PROJECT", "b")
        + " ORDER BY b.proj_short_name") if r[0] not in ids]
    for p in found + bls:
        p["activities"] = con.execute("SELECT COUNT(*) FROM TASK WHERE proj_id = ?" + _alive(con, "TASK"),
                                      (p["proj_id"],)).fetchone()[0]
    return found, bls


# ----------------------------------------------------------------- baselines (plan 4.0 F1)

# A baseline is a copy of its project stored as P6 stores baselines: a PROJECT row with orig_proj_id = the
# project, hidden from the EPS. The copy takes the rows p6_delete_project would remove (DEL_OWN / DEL_UDF:
# every table with a proj_id, task_id, wbs_id, assignment id or project code type of the project), gives each
# row with its own key a new id from NEXTKEY and maps the ids between copied rows; ids of rows outside the
# project (global calendars, resources, roles, code types, UDF types, the EPS node) are kept. Links to or from
# other projects are not copied (as an XER export). Measured against P6 25.12 (Maintain Baselines > Add, copy of the
# current project, 2026-12-01): P6 keeps every GUID, copies the project calendar, does not copy PROJPROP (schedule
# options), names the copy '<Project ID> - B<n>' and its project node '<name> - B<n>' (node short name kept), sets
# add_date (today 00:00) and last_baseline_update_date (now) and stamps create and update dates.
BL_SKIP = frozenset({"PROJSHAR", "TSDELEGATE", "PROJPROP"})  # locks, timesheet delegates, options (P6 leaves them)
# Column -> the key column it refers to when the names differ (P6 names most foreign ids like the key itself;
# parent_<key> is mapped too: parent_wbs_id, parent_actv_code_id).
BL_ALIAS = {"pred_task_id": "task_id", "pred_proj_id": "proj_id", "base_clndr_id": "clndr_id"}
BL_KEEP = frozenset({"orig_proj_id", "source_proj_id", "sum_base_proj_id", "delete_session_id"})  # set apart


def _bl_ref(col: str) -> str:
    """The key column a copied column refers to (itself for a key)."""
    return BL_ALIAS.get(col) or (col[7:] if col.startswith("parent_") else col)


def _bl_keys(con) -> dict[str, str]:
    """{table: its key column} for the tables whose key comes from NEXTKEY (<TABLE>_<column>)."""
    names = {r[0].lower() for r in con.execute("SELECT key_name FROM NEXTKEY")}
    out = {}
    for t in _db_tables(con):
        hit = sorted(c for c in _cols(con, t) if f"{t.lower()}_{c}" in names)
        if hit:
            out[t] = hit[0]
    return out


def _baselines_of(con, pid: int) -> list[dict]:
    """Live baselines of project pid: {proj_id, project, name, base_type, project_baseline}."""
    cur = con.execute("SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone()
    bt = "(SELECT base_type FROM BASETYPE t WHERE t.base_type_id = b.base_type_id)" \
        if _cols(con, "BASETYPE") and "base_type_id" in _cols(con, "PROJECT") else "NULL"
    rows = con.execute(f"SELECT b.proj_id, b.proj_short_name, w.wbs_name, {bt} AS base_type FROM PROJECT b LEFT JOIN "
                       "PROJWBS w ON w.proj_id = b.proj_id AND w.proj_node_flag = 'Y'" + _alive(con, "PROJWBS", "w")
                       + " WHERE b.orig_proj_id = ?" + _alive(con, "PROJECT", "b") + " ORDER BY b.proj_id",
                       (pid,)).fetchall()
    return [{"proj_id": r[0], "project": r[1], "name": r[2], "base_type": r[3],
             "project_baseline": bool(cur and cur[0] == r[0])} for r in rows]


def _bl_copy(con, pid: int, short: str, name: str, base_type_id: Optional[int], now: str
             ) -> tuple[int, dict[str, int], dict[str, int]]:
    """Copy project pid as a baseline with Project ID short and project name name (the project WBS node's name).
    Returns (new proj_id, rows copied per table, rows left out per reason)."""
    _del_sets(con, [pid])
    keys = _bl_keys(con)
    udf_tab = {r[0]: r[1] for r in con.execute("SELECT udf_type_id, table_name FROM UDFTYPE")} \
        if {"udf_type_id", "table_name"} <= _cols(con, "UDFTYPE") else {}
    rows: dict[str, tuple[list[str], list[list]]] = {}
    left: dict[str, int] = {}
    for t in _db_tables(con):
        conds = _del_where(con, t)
        if not conds:
            continue
        where = " OR ".join(conds)
        if t == "TASKPRED":  # both ends in the project
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE ({where})" + _alive(con, t)).fetchone()[0]
            where = "task_id IN (SELECT id FROM temp._dt) AND pred_task_id IN (SELECT id FROM temp._dt)"
        cur = con.execute(f"SELECT * FROM {t} WHERE ({where})" + _alive(con, t))
        got = cur.fetchall()
        if t == "TASKPRED" and n > len(got):
            left["TASKPRED other projects"] = n - len(got)
        if not got:
            continue
        if t in BL_SKIP:
            left[t] = len(got)
            continue
        rows[t] = ([d[0].lower() for d in cur.description], [list(r) for r in got])
    idmap: dict[str, dict[Any, int]] = {}  # key column -> {old id: new id}, one NEXTKEY update per table
    for t, (cols, data) in rows.items():
        k = keys.get(t)
        if k is None:
            continue
        i = cols.index(k)
        first = _next_keys(con, t, k, len(data))
        m = idmap.setdefault(k, {})
        for n, r in enumerate(data):
            m[r[i]] = first + n
    for t in rows:  # a declared key needs a new id: its NEXTKEY counter, or a copied row it belongs to (TASKNOTE)
        pk = [r[1].lower() for r in con.execute(f"PRAGMA table_info({t})") if r[5]]
        if len(pk) == 1 and t not in keys and _bl_ref(pk[0]) not in idmap:
            raise RuntimeError(_t("No NEXTKEY entry found for {table}.{id_col}; run p6_diagnose.", table=t,
                                  id_col=pk[0]))
    new_pid = idmap["proj_id"][pid]
    count = {}
    for t, (cols, data) in rows.items():
        fix = [(i, idmap[_bl_ref(c)]) for i, c in enumerate(cols) if c not in BL_KEEP and _bl_ref(c) in idmap]
        fk = cols.index("fk_id") if t == "UDFVALUE" and "fk_id" in cols else None
        ti = cols.index("udf_type_id") if fk is not None and "udf_type_id" in cols else None
        sets = {c: v for c, v in _stamp_cols(con, t, now, create=True).items()}
        sets.update({c: None for c in ("delete_session_id", "delete_date")})
        if t == "PROJECT":
            sets.update({"proj_short_name": short, "orig_proj_id": pid, "sum_base_proj_id": None,
                         "source_proj_id": None, "base_type_id": base_type_id, "checkout_flag": "N",
                         "checkout_user_id": None, "checkout_date": None, "last_baseline_update_date": now,
                         "add_date": now[:10] + now[10] + "00:00:00"})
        sets = [(cols.index(c), v) for c, v in sets.items() if c in cols]
        node = cols.index("proj_node_flag") if t == "PROJWBS" and "proj_node_flag" in cols else None
        cal = cols.index("clndr_data") if t == "CALENDAR" and "clndr_data" in cols else None  # P6 writes UTF-8 bytes
        out = []
        for r in data:
            for i, m in fix:
                if r[i] in m:
                    r[i] = m[r[i]]
            if ti is not None:
                m = idmap.get(keys.get(udf_tab.get(r[ti]), ""), {})
                if r[fk] in m:
                    r[fk] = m[r[fk]]
            for i, v in sets:
                r[i] = v
            if node is not None and r[node] == "Y" and "wbs_name" in cols:
                r[cols.index("wbs_name")] = name
            if cal is not None and isinstance(r[cal], str):
                r[cal] = r[cal].encode("utf-8")
            out.append(r)
        con.executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", out)
        count[t] = len(out)
    return new_pid, count, left


# Primary user baseline (P6 Project > Assign Baselines): a per-user setting, USERSET row (namespace 'Users',
# setting 'UserBaselines', user_id) whose BLOB is a P6 text tree UserSettings > Projects > '<proj_id>' with the
# attribute 'Current Baseline|<baseline proj_id>' (measured 2026-12-01; a project without one keeps an empty node).
# Secondary and tertiary user baselines were not measured: not written.
UB_NS, UB_NAME, UB_KEY = "Users", "UserBaselines", "Current Baseline"
UB_COLS = {"namespace", "setting_name", "user_id", "userset_blob"}


def _p6_user_id(con) -> int:
    """USERS id of the P6 user this server writes as (setting p6_user; case ignored), else the only user."""
    rows = con.execute("SELECT user_id, user_name FROM USERS WHERE 1 = 1" + _alive(con, "USERS")).fetchall() \
        if {"user_id", "user_name"} <= _cols(con, "USERS") else []
    hit = [r for r in rows if str(r[1]).lower() == str(_state.P6_USER).lower()] or (rows if len(rows) == 1 else [])
    if len(hit) != 1:
        raise ValueError(_t("P6 user {user!r} not found in this database (users: {users}): set the P6 user name in "
                            "Settings.", user=_state.P6_USER, users=[r[1] for r in rows]))
    return hit[0][0]


def _ub_row(con, uid: int):
    """(blob, deleted) of the user's UserBaselines row, None when there is none."""
    dele = "delete_session_id" if "delete_session_id" in _cols(con, "USERSET") else "NULL"
    return con.execute(f"SELECT userset_blob, {dele} FROM USERSET WHERE namespace = ? AND setting_name = ? AND "
                       "user_id = ?", (UB_NS, UB_NAME, uid)).fetchone()


def _ub_node(tree: Optional[dict], pid: int, create: bool = False) -> Optional[dict]:
    """The Projects > '<pid>' node of a UserBaselines tree (created when asked)."""
    if tree is None:
        return None
    projects = next((k for k in tree["kids"] if k["name"] == "Projects"), None)
    if projects is None and create:
        projects = {"name": "Projects", "attrs": {}, "kids": [], "num": "0"}
        tree["kids"].append(projects)
    node = next((k for k in (projects or {}).get("kids", []) if k["name"] == str(pid)), None)
    if node is None and create:
        node = {"name": str(pid), "attrs": {}, "kids": [], "num": "0"}
        projects["kids"].append(node)
    return node


def _user_baseline(con, uid: int, pid: int) -> Optional[int]:
    """Primary user baseline (proj_id) of project pid for P6 user uid, None when not set."""
    if not UB_COLS <= _cols(con, "USERSET"):
        return None
    r = _ub_row(con, uid)
    try:
        tree = _p6_tree(_blob_text(r[0])) if r and r[0] and r[1] is None else None
    except ValueError:
        return None
    v = str((_ub_node(tree, pid) or {}).get("attrs", {}).get(UB_KEY) or "")
    return int(v) if v.isdigit() else None


def _set_user_baseline(con, uid: int, pid: int, bid: Optional[int], now: str) -> None:
    """Write the primary user baseline of project pid for user uid (None clears it), keeping the rest of the tree."""
    if not UB_COLS <= _cols(con, "USERSET"):
        raise ValueError(_t("This database has no USERSET table: user baselines cannot be written."))
    r = _ub_row(con, uid)
    tree = _p6_tree(_blob_text(r[0]), strict=True) if r and r[0] and r[1] is None else \
        {"name": "UserSettings", "attrs": {}, "kids": [], "num": "0"}
    node = _ub_node(tree, pid, create=True)
    node["attrs"].pop(UB_KEY, None)
    if bid is not None:
        node["attrs"][UB_KEY] = str(bid)
    blob = _p6_dump(tree).encode("utf-8")
    if r is None:
        _insert(con, "USERSET", {"namespace": UB_NS, "setting_name": UB_NAME, "setting_value": "", "user_id": uid,
                                 "userset_blob": blob, **_stamp_cols(con, "USERSET", now, create=True)})
    else:
        _update(con, "USERSET", {"namespace": UB_NS, "setting_name": UB_NAME, "user_id": uid},
                {"userset_blob": blob, "delete_session_id": None, "delete_date": None,
                 **_stamp_cols(con, "USERSET", now, create=False)})


# ----------------------------------------------------------------- assignments added, deleted, swapped; new resources

# Measured against P6 25.12 (2026-12-01, three rounds on a copy of the private test database): adding or removing an
# assignment never changes the activity duration (every duration type); a new assignment takes the resource's
# default units/time x the activity's durations, its primary role, its price, the activity's dates; on a started
# activity actual = budget - remaining; a swap resets units/time to the new resource's default and recomputes the
# units (Fixed Duration types) or keeps them and stretches the duration (Fixed Units); the activity's primary
# resource follows a swap, is set by the first resource added and cleared when removed; P6 then recalculates the
# costs of every assignment of the activity from the current price (RSRCRATE / ROLERATE); deleting actual units is
# allowed after a warning.
ASG_NEW_KEYS = set(AsgNew.__annotations__)
ASG_REF_KEYS = set(AsgRef.__annotations__)
ASG_SWAP_KEYS = ("new_resource", "new_role")
FIXED_UNITS_TYPES = ("DT_FixedQty",)  # a swap keeps the units: the duration follows (units / units per hour)
FIXED_RATE_TYPES = ("DT_FixedRate",)  # a swap that changes units/time is not measured on this type: refused
ASG_DEFAULTS = {"skill_level": 3, "rollup_dates_flag": "Y", "ts_pend_act_end_flag": "N", "rate_type": "COST_PER_QTY",
                "target_lag_drtn_hr_cnt": 0.0, "relag_drtn_hr_cnt": 0.0, "act_ot_qty": 0.0, "act_ot_cost": 0.0}
RSRC_TYPES = {"labor": "RT_Labor", "nonlabor": "RT_Equip", "material": "RT_Mat"}


def _rate_at(con, table: str, key_col: str, key: Any, when: Optional[str]) -> Optional[float]:
    """Price per unit of a resource (RSRCRATE) or role (ROLERATE) in force at when: the row with the latest
    start_date not after it, else the first row; None without a rate row."""
    cols = _cols(con, table)
    if not {key_col, "cost_per_qty"} <= cols:
        return None
    order = "start_date" if "start_date" in cols else "rowid"
    rows = con.execute(f"SELECT cost_per_qty, {order} FROM {table} WHERE {key_col} = ?" + _alive(con, table)
                       + f" ORDER BY {order}", (key,)).fetchall()
    if not rows:
        return None
    hit = rows[0]
    if order == "start_date" and when:
        for r in rows:
            if r[1] is None or str(r[1])[:19] <= str(when)[:19]:
                hit = r
    return None if hit[0] is None else float(hit[0])


def _asg_price(con, a: Mapping) -> Optional[float]:
    """Price per unit P6 uses for an assignment's costs: the resource's (or, for a role assignment priced by role,
    the role's) rate in force at its start, else the price stored on the assignment."""
    g = functools.partial(_row_get, a)
    when = g("act_start_date") or g("restart_date") or g("target_start_date")
    src = g("cost_per_qty_source_type")
    if g("rsrc_id") is not None and src in (None, "ST_Rsrc"):
        p = _rate_at(con, "RSRCRATE", "rsrc_id", g("rsrc_id"), when)
        if p is not None:
            return p
    if g("role_id") is not None and (src == "ST_Role" or g("rsrc_id") is None):
        p = _rate_at(con, "ROLERATE", "role_id", g("role_id"), when)
        if p is not None:
            return p
    v = g("cost_per_qty")
    return None if v is None else float(v)


def _asg_reprice(con, task_id: int, now: str) -> list[dict]:
    """P6 recalculates the costs of every assignment of an activity whose resources change: linked costs = units x
    the current price (TASKRSRC.cost_per_qty is left as stored). Returns [{taskrsrc_id, before, after}] of the rows
    whose costs moved."""
    acols = _cols(con, "TASKRSRC")
    out = []
    for a in con.execute("SELECT * FROM TASKRSRC WHERE task_id = ?" + _alive(con, "TASKRSRC") + " ORDER BY taskrsrc_id",
                         (task_id,)).fetchall():
        if "cost_qty_link_flag" in acols and a["cost_qty_link_flag"] != "Y":
            continue
        price = _asg_price(con, a)
        if price is None:
            continue
        sets = {ASG_COST[q]: float(a[q] or 0) * price for q in ASG_COST if ASG_COST[q] in acols and q in acols}
        if "act_this_per_cost" in acols and "act_reg_cost" in sets and a["act_this_per_cost"] is not None \
                and abs(float(a["act_this_per_cost"]) - float(a["act_reg_cost"] or 0)) < 1e-6:
            sets["act_this_per_cost"] = sets["act_reg_cost"]
        changed = {k: v for k, v in sets.items() if a[k] is None or abs(float(a[k]) - v) > 1e-6}
        if changed:
            _update(con, "TASKRSRC", {"taskrsrc_id": a["taskrsrc_id"]},
                    {**changed, **_stamp_cols(con, "TASKRSRC", now, create=False)})
            out.append({"taskrsrc_id": a["taskrsrc_id"], "before": {k: a[k] for k in changed}, "after": changed})
    return out


def _task_units(con, t, kind: Optional[str], delta: Mapping[str, float]) -> dict:
    """TASK labor / nonlabor unit totals moved by delta {target, remain, act} (material is not rolled up): the
    new values, for the columns this database has."""
    tc, out = _cols(con, "TASK"), {}
    if not kind:
        return out
    for x, d in delta.items():
        cols = [f"{x}_{kind}_qty"] + ([f"act_this_per_{kind}_qty"] if x == "act" else [])
        for col in cols:
            if col in tc and abs(d) > 1e-12:
                out[col] = float(t[col] or 0) + d
    return out


def _named(con, table: str, key_col: str, name_col: str, value: str, what: str) -> sqlite3.Row:
    """The one live row of RSRC or ROLES with this short name (exact, then case ignored)."""
    if not _cols(con, table):
        raise ValueError(_t("{what} {value!r} not found: this database has no {table} table", what=what, value=value,
                            table=table))
    rows = con.execute(f"SELECT * FROM {table} WHERE {name_col} = ?" + _alive(con, table), (value,)).fetchall() or \
        con.execute(f"SELECT * FROM {table} WHERE lower({name_col}) = lower(?)" + _alive(con, table), (value,)).fetchall()
    if len(rows) != 1:
        raise ValueError(_t("{what} {value!r} not found", what=what, value=value) if not rows else
                         _t("{what} {value!r} matches {n} rows: ids {ids}", what=what, value=value, n=len(rows),
                            ids=[r[key_col] for r in rows]))
    return rows[0]


def _row_get(r, k: str, default=None):
    """r[k] of a sqlite3.Row (names case-insensitive: P6 declares them in upper case) or a dict with lowercase keys;
    default when the column is missing or NULL."""
    if r is None:
        return default
    try:
        v = r[k] if isinstance(r, sqlite3.Row) else r.get(k)
    except IndexError:
        return default
    return default if v is None else v


def _asg_add(con, project: str, it: Mapping, now: str) -> dict:
    """Add one assignment (resource, role or both) to an activity, as P6 does."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object"))
    bad = sorted(set(it) - ASG_NEW_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(ASG_NEW_KEYS)))
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code is required"))
    if not it.get("resource") and not it.get("role"):
        raise ValueError(_t("resource (Resource ID) or role (Role ID) is required"))
    t = _task(con, project, it["task_code"])
    code, st = t["task_code"], t["status_code"]
    if st == "TK_Complete":
        raise ValueError(_t("{code} is completed: add its resources in P6.", code=code))
    if t["task_type"] in ("TT_Mile", "TT_FinMile"):
        raise ValueError(_t("{code} is a milestone: P6 assigns no resources to milestones.", code=code))
    r = _named(con, "RSRC", "rsrc_id", "rsrc_short_name", str(it["resource"]), _t("Resource")) \
        if it.get("resource") else None
    ro = _named(con, "ROLES", "role_id", "role_short_name", str(it["role"]), _t("Role")) if it.get("role") else None
    acols = _cols(con, "TASKRSRC")
    rate = float(_row_get(r, "def_qty_per_hr", 1.0))
    tdr, rdr = float(t["target_drtn_hr_cnt"] or 0), float(t["remain_drtn_hr_cnt"] or 0)
    target, remain = rate * tdr, rate * rdr
    auto = _row_get(r, "auto_compute_act_flag", "Y") == "Y"
    act = max(target - remain, 0.0) if st == "TK_Active" and auto else 0.0
    role_id = ro["role_id"] if ro is not None else _row_get(r, "role_id")
    row = {**ASG_DEFAULTS, "task_id": t["task_id"], "proj_id": t["proj_id"],
           "rsrc_id": r["rsrc_id"] if r is not None else None, "role_id": role_id,
           "rsrc_type": _row_get(r, "rsrc_type", "RT_Labor"),
           "cost_qty_link_flag": _row_get(r, "def_cost_qty_link_flag", "Y"),
           "cost_per_qty_source_type": "ST_Rsrc" if r is not None else "ST_Role",
           "target_qty": target, "remain_qty": remain, "act_reg_qty": act, "act_this_per_qty": act,
           "target_qty_per_hr": rate, "remain_qty_per_hr": rate,
           "target_start_date": t["target_start_date"], "target_end_date": t["target_end_date"],
           "restart_date": t["restart_date"], "reend_date": t["reend_date"],
           "rem_late_start_date": _row_get(t, "rem_late_start_date", t["late_start_date"]),
           "rem_late_end_date": _row_get(t, "rem_late_end_date", t["late_end_date"]),
           "act_start_date": t["act_start_date"] if st == "TK_Active" else None, "guid": _guid()}
    price = _asg_price(con, row)
    row["cost_per_qty"] = price
    p = price if price is not None and row["cost_qty_link_flag"] == "Y" else 0.0  # no price: costs 0, as P6
    row.update(target_cost=target * p, remain_cost=remain * p, act_reg_cost=act * p, act_this_per_cost=act * p)
    row["taskrsrc_id"] = _next_key(con, "TASKRSRC", "taskrsrc_id")
    _insert(con, "TASKRSRC", {**{k: v for k, v in row.items() if k in acols},
                              **_stamp_cols(con, "TASKRSRC", now, create=True)})
    kind = ASG_TASK_KIND.get(row["rsrc_type"])
    tsets = _task_units(con, t, kind, {"target": target, "remain": remain, "act": act})
    if r is not None and t["rsrc_id"] is None:
        tsets["rsrc_id"] = r["rsrc_id"]  # the first resource becomes the primary resource
    if tsets:
        _update(con, "TASK", {"task_id": t["task_id"]}, {**tsets, **_stamp_cols(con, "TASK", now, create=False)})
    repriced = [x for x in _asg_reprice(con, t["task_id"], now) if x["taskrsrc_id"] != row["taskrsrc_id"]]
    who = r["rsrc_short_name"] if r is not None else _t("role {role}", role=ro["role_short_name"])
    fmt = lambda v: f"{v:.6g}"  # noqa: E731
    parts = [_t("{code}: add {who} (taskrsrc_id {id}), {units} units at {rate}/h", code=code, who=who,
                id=row["taskrsrc_id"], units=fmt(target), rate=fmt(rate))]
    if act:
        parts.append(_t("actual {actual}, remaining {remaining}", actual=fmt(act), remaining=fmt(remain)))
    if price is not None and row["cost_qty_link_flag"] == "Y":
        parts.append(_t("cost {cost} ({price}/unit)", cost=fmt(target * price), price=fmt(price)))
    if "rsrc_id" in tsets:
        parts.append(_t("primary resource of the activity"))
    if repriced:
        parts.append(_t("costs of {n} other assignment(s) at the current price", n=len(repriced)))
    plan = _join("; ", parts)
    log = [{"operation": "add_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
            "keys": {"taskrsrc_id": row["taskrsrc_id"], "task_id": t["task_id"], "task_code": code,
                     "resource": r["rsrc_short_name"] if r is not None else None,
                     "role": ro["role_short_name"] if ro is not None else None},
            "before": None, "after": {k: row[k] for k in ("target_qty", "remain_qty", "act_reg_qty", "cost_per_qty")},
            "summary": plan}]
    log += [{"operation": "reprice_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
             "keys": {"taskrsrc_id": x["taskrsrc_id"], "task_code": code}, "before": x["before"], "after": x["after"],
             "summary": _t("{code}: costs at the current price", code=code)} for x in repriced]
    return {"plan": plan, "projects": [], "log": log, "taskrsrc_id": row["taskrsrc_id"],
            "_sum": (t["proj_id"], row["rsrc_id"], role_id)}


def _asg_delete(con, project: str, it: Mapping, allow_actuals: bool, now: str) -> dict:
    """Delete one assignment, its UDF values, cost, hour and code rows, as P6 does."""
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object"))
    bad = sorted(set(it) - ASG_REF_KEYS)
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=sorted(ASG_REF_KEYS)))
    a, t, label = _asg_find(con, project, it)
    acols = _cols(con, "TASKRSRC")
    act = float(a["act_reg_qty"] or 0) + (float(a["act_ot_qty"] or 0) if "act_ot_qty" in acols else 0.0)
    if act > 0 and not allow_actuals:
        raise ValueError(_t("{code} {label} has {actual:g} actual units, which would be lost (P6 asks the same): pass "
                            "allow_actuals=True to delete it.", code=t["task_code"], label=label, actual=act))
    tid = a["taskrsrc_id"]
    deps = {}
    if {"fk_id", "udf_type_id"} <= _cols(con, "UDFVALUE") and _cols(con, "UDFTYPE"):
        n = con.execute("DELETE FROM UDFVALUE WHERE fk_id = ? AND udf_type_id IN (SELECT udf_type_id FROM UDFTYPE "
                        "WHERE table_name = 'TASKRSRC')", (tid,)).rowcount
        if n:
            deps["UDFVALUE"] = n
    for dt in ("TRSRCFIN", "RSRCHOUR", "ASGNMNTACAT"):
        if "taskrsrc_id" in _cols(con, dt):
            n = con.execute(f"DELETE FROM {dt} WHERE taskrsrc_id = ?", (tid,)).rowcount
            if n:
                deps[dt] = n
    con.execute("DELETE FROM TASKRSRC WHERE taskrsrc_id = ?", (tid,))
    kind = ASG_TASK_KIND.get(a["rsrc_type"]) if "rsrc_type" in acols else None
    tsets = _task_units(con, t, kind, {"target": -float(a["target_qty"] or 0), "remain": -float(a["remain_qty"] or 0),
                                       "act": -float(a["act_reg_qty"] or 0)})
    primary = a["rsrc_id"] is not None and t["rsrc_id"] == a["rsrc_id"] and not con.execute(
        "SELECT 1 FROM TASKRSRC WHERE task_id = ? AND rsrc_id = ?" + _alive(con, "TASKRSRC"),
        (t["task_id"], a["rsrc_id"])).fetchone()
    if primary:
        tsets["rsrc_id"] = None  # P6 leaves the activity without a primary resource
    if tsets:
        _update(con, "TASK", {"task_id": t["task_id"]}, {**tsets, **_stamp_cols(con, "TASK", now, create=False)})
    repriced = _asg_reprice(con, t["task_id"], now)
    fmt = lambda v: f"{v:.6g}"  # noqa: E731
    parts = [_t("{code}: delete {label}, {units} units", code=t["task_code"], label=label,
                units=fmt(float(a["target_qty"] or 0)))]
    if act:
        parts.append(_t("{actual} actual units lost", actual=fmt(act)))
    if deps:
        parts.append(_t("with {rows}", rows=", ".join(f"{k} {v}" for k, v in deps.items())))
    if primary:
        parts.append(_t("the activity has no primary resource any more"))
    if repriced:
        parts.append(_t("costs of {n} other assignment(s) at the current price", n=len(repriced)))
    plan = _join("; ", parts)
    keep = ("rsrc_id", "role_id", "target_qty", "remain_qty", "act_reg_qty", "target_cost", "remain_cost", "act_reg_cost")
    log = [{"operation": "delete_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
            "keys": {"taskrsrc_id": tid, "task_id": t["task_id"], "task_code": t["task_code"],
                     "resource": a["rsrc_short_name"], "role": a["role_short_name"]},
            "before": {k: a[k] for k in keep if k in acols}, "after": None, "summary": plan}]
    log += [{"operation": "reprice_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
             "keys": {"taskrsrc_id": x["taskrsrc_id"], "task_code": t["task_code"]}, "before": x["before"],
             "after": x["after"], "summary": _t("{code}: costs at the current price", code=t["task_code"])}
            for x in repriced]
    return {"plan": plan, "projects": [], "log": log,
            "_sum": (t["proj_id"], a["rsrc_id"], a["role_id"] if "role_id" in acols else None)}


def _asg_swap(con, project: str, it: Mapping, now: str) -> dict:
    """Put another resource (new_resource) or role (new_role) on an assignment, as P6 does when the Resource ID
    of an assignment is changed."""
    if any(it.get(k) is not None for k in ("budgeted_units", "actual_units", "remaining_units", "at_completion_units")):
        raise ValueError(_t("Give new units or new_resource / new_role, not both, in one item."))
    a, t, label = _asg_find(con, project, it)
    code, acols = t["task_code"], _cols(con, "TASKRSRC")
    if t["status_code"] != "TK_NotStart":
        raise ValueError(_t("{code} is started: swapping the resource of a started activity is not handled (P6's "
                            "rules for its actual units were not measured); do it in P6.", code=code))
    sets: dict[str, Any] = {}
    tsets: dict[str, Any] = {}
    notes, projects = [], []
    fmt = lambda v: f"{v:.6g}"  # noqa: E731
    if it.get("new_role"):
        ro = _named(con, "ROLES", "role_id", "role_short_name", str(it["new_role"]), _t("Role"))
        if "role_id" not in acols:
            raise ValueError(_t("This database has no role column on assignments."))
        if a["role_id"] != ro["role_id"]:
            sets["role_id"] = ro["role_id"]
            notes.append(_t("role {old} -> {new}", old=a["role_short_name"] or "-", new=ro["role_short_name"]))
    if it.get("new_resource"):
        r2 = _named(con, "RSRC", "rsrc_id", "rsrc_short_name", str(it["new_resource"]), _t("Resource"))
        if a["rsrc_id"] != r2["rsrc_id"]:
            rate = float(_row_get(r2, "def_qty_per_hr", 1.0))
            old_rate = float(_row_get(a, "remain_qty_per_hr", _row_get(a, "target_qty_per_hr", rate)))
            dt = t["duration_type"] if "duration_type" in _cols(con, "TASK") else None
            tq, rq = float(a["target_qty"] or 0), float(a["remain_qty"] or 0)
            if dt in FIXED_RATE_TYPES and abs(rate - old_rate) > 1e-9:
                raise ValueError(_t("{code} has duration type Fixed Units/Time and {new} works {rate:g} units/h instead "
                                    "of {old:g}: P6's rule for this case was not measured; do it in P6.", code=code,
                                    new=r2["rsrc_short_name"], rate=rate, old=old_rate))
            sets.update(rsrc_id=r2["rsrc_id"], target_qty_per_hr=rate, remain_qty_per_hr=rate,
                        rsrc_type=_row_get(r2, "rsrc_type", _row_get(a, "rsrc_type")),
                        cost_per_qty_source_type="ST_Rsrc")
            if dt in FIXED_UNITS_TYPES:  # units kept, the duration follows
                if rate <= 0:
                    raise ValueError(_t("{new} works 0 units/h: a Fixed Units activity would get no duration.",
                                        new=r2["rsrc_short_name"]))
                hours = [rq / rate] + [float(o["remain_qty"] or 0) / float(o["remain_qty_per_hr"])
                                       for o in con.execute("SELECT remain_qty, remain_qty_per_hr FROM TASKRSRC WHERE "
                                                            "task_id = ? AND taskrsrc_id <> ?" + _alive(con, "TASKRSRC"),
                                                            (t["task_id"], a["taskrsrc_id"]))
                                       if "remain_qty_per_hr" in acols and o["remain_qty_per_hr"]]
                drtn = max(hours)
                if abs(drtn - float(t["remain_drtn_hr_cnt"] or 0)) > 1e-9:
                    tsets.update(target_drtn_hr_cnt=drtn, remain_drtn_hr_cnt=drtn)
                    projects.append(t["proj_id"])
                    hpd = float(t["hpd"] or 8) or 8.0
                    notes.append(_t("Fixed Units: duration {old} -> {new} days (press F9 in P6)",
                                    old=fmt(float(t["remain_drtn_hr_cnt"] or 0) / hpd), new=fmt(drtn / hpd)))
            else:  # Fixed Duration types (and Fixed Units/Time at the same rate): units = rate x duration
                sets.update(target_qty=rate * float(t["target_drtn_hr_cnt"] or 0),
                            remain_qty=rate * float(t["remain_drtn_hr_cnt"] or 0))
            price = _asg_price(con, {**{k.lower(): a[k] for k in a.keys()}, **sets})
            sets["cost_per_qty"] = price
            ok, nk = ASG_TASK_KIND.get(_row_get(a, "rsrc_type")), ASG_TASK_KIND.get(sets["rsrc_type"])
            tq2, rq2 = sets.get("target_qty", tq), sets.get("remain_qty", rq)
            if ok == nk:
                tsets.update(_task_units(con, t, nk, {"target": tq2 - tq, "remain": rq2 - rq}))
            else:
                tsets.update(_task_units(con, t, ok, {"target": -tq, "remain": -rq}))
                tsets.update(_task_units(con, t, nk, {"target": tq2, "remain": rq2}))
            if t["rsrc_id"] == a["rsrc_id"]:
                tsets["rsrc_id"] = r2["rsrc_id"]  # the primary resource follows
            notes.insert(0, _t("{old} -> {new}, {units} units at {rate}/h", old=a["rsrc_short_name"] or "-",
                               new=r2["rsrc_short_name"], units=fmt(tq2), rate=fmt(rate)))
    sets = {k: v for k, v in sets.items() if k in acols}
    if not sets:
        raise _Refused(_t("Nothing to change: {code} {label} already has that resource and role.", code=code,
                          label=label))
    _update(con, "TASKRSRC", {"taskrsrc_id": a["taskrsrc_id"]}, {**sets, **_stamp_cols(con, "TASKRSRC", now, create=False)})
    if tsets:
        _update(con, "TASK", {"task_id": t["task_id"]}, {**tsets, **_stamp_cols(con, "TASK", now, create=False)})
    repriced = _asg_reprice(con, t["task_id"], now)
    if repriced:
        notes.append(_t("costs of {n} assignment(s) at the current price", n=len(repriced)))
    plan = _join("; ", [_t("{code} {label}: {changes}", code=code, label=label, changes=_join("; ", notes))])
    log = [{"operation": "swap_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
            "keys": {"taskrsrc_id": a["taskrsrc_id"], "task_id": t["task_id"], "task_code": code},
            "before": {**{k: a[k] for k in sets}, **{f"TASK.{k}": t[k] for k in tsets}},
            "after": {**sets, **{f"TASK.{k}": v for k, v in tsets.items()}}, "summary": plan}]
    log += [{"operation": "reprice_assignment", "proj_id": t["proj_id"], "table": "TASKRSRC",
             "keys": {"taskrsrc_id": x["taskrsrc_id"], "task_code": code}, "before": x["before"], "after": x["after"],
             "summary": _t("{code}: costs at the current price", code=code)} for x in repriced
            if x["taskrsrc_id"] != a["taskrsrc_id"]]
    return {"plan": plan, "projects": projects, "log": log,
            "_sum": (t["proj_id"], sets.get("rsrc_id", a["rsrc_id"]), sets.get("role_id", a["role_id"] if "role_id" in acols else None))}


def _rsrc_create(con, resource_id: str, name: str, resource_type: str, parent: Optional[str], calendar: Optional[str],
                 price: Optional[float], max_units_per_hour: float, units_per_hour: float, role: Optional[str],
                 now: str) -> tuple[dict, dict, list[str]]:
    """Insert a resource as P6's Enterprise > Resources > Add does: RSRC under parent (else at the top), the
    parent's calendar unless one is named (else the default global calendar), one RSRCRATE row from 1 January of
    this year. Returns (RSRC row, RSRCRATE row or None, plan lines)."""
    rid = (resource_id or "").strip()
    if not rid or rid != resource_id or any(ord(ch) < 32 for ch in rid):
        raise ValueError(_t("resource_id: a Resource ID without surrounding spaces or control characters"))
    limit = _prefer(con, "rsrc_short_len") or 20
    if len(rid) > limit:
        raise ValueError(_t("Resource ID is limited to {limit} characters in this database.", limit=limit))
    if not (name or "").strip():
        raise ValueError(_t("name is required"))
    if resource_type not in RSRC_TYPES:
        raise ValueError(_t("resource_type must be one of {allowed}", allowed=list(RSRC_TYPES)))
    for v, k in ((price, "price_per_unit"), (max_units_per_hour, "max_units_per_hour"),
                 (units_per_hour, "default_units_per_hour")):
        if v is not None and (isinstance(v, bool) or _num(v) is None or _num(v) < 0):
            raise ValueError(_t("{k} must be a number, 0 or more (not {value!r})", k=k, value=v))
    if con.execute("SELECT 1 FROM RSRC WHERE lower(rsrc_short_name) = lower(?)" + _alive(con, "RSRC"), (rid,)).fetchone():
        raise ValueError(_t("Resource ID {rid!r} already exists.", rid=rid))
    par = _named(con, "RSRC", "rsrc_id", "rsrc_short_name", parent, _t("Parent resource")) if parent else None
    rc = _cols(con, "RSRC")
    if calendar:
        cals = con.execute("SELECT clndr_id, clndr_type FROM CALENDAR WHERE clndr_name = ? AND proj_id IS NULL"
                           + _alive(con, "CALENDAR"), (calendar,)).fetchall()
        if len(cals) != 1:
            raise ValueError(_t("Calendar {calendar!r} not found among the global and resource calendars",
                                calendar=calendar) if not cals else
                             _t("Calendar name {calendar!r} is used {n} times", calendar=calendar, n=len(cals)))
        clndr = cals[0][0]
    elif par is not None and _row_get(par, "clndr_id") is not None:
        clndr = par["clndr_id"]
    else:
        d = con.execute("SELECT clndr_id FROM CALENDAR WHERE default_flag = 'Y'" + _alive(con, "CALENDAR")).fetchone() \
            if "default_flag" in _cols(con, "CALENDAR") else None
        clndr = d[0] if d else None
    ro = _named(con, "ROLES", "role_id", "role_short_name", role, _t("Role")) if role else None
    base = con.execute("SELECT curr_id FROM CURRTYPE WHERE base_exch_rate = 1" + _alive(con, "CURRTYPE")).fetchone() \
        if "base_exch_rate" in _cols(con, "CURRTYPE") else None
    row = {"rsrc_id": _next_key(con, "RSRC", "rsrc_id"), "parent_rsrc_id": par["rsrc_id"] if par is not None else None,
           "clndr_id": clndr, "role_id": ro["role_id"] if ro is not None else None, "guid": _guid(), "rsrc_seq_num": 0,
           "rsrc_name": name.strip(), "rsrc_short_name": rid,
           "def_qty_per_hr": float(_num(units_per_hour) if units_per_hour is not None else 1.0),
           "cost_qty_type": "QT_Hour", "active_flag": "Y", "auto_compute_act_flag": "Y", "def_cost_qty_link_flag": "Y",
           "ot_flag": "N", "curr_id": base[0] if base else None, "rsrc_type": RSRC_TYPES[resource_type],
           "timesheet_flag": "N"}
    _insert(con, "RSRC", {**{k: v for k, v in row.items() if k in rc}, **_stamp_cols(con, "RSRC", now, create=True)})
    rate = None
    if _cols(con, "RSRCRATE"):
        rate = {"rsrc_rate_id": _next_key(con, "RSRCRATE", "rsrc_rate_id"), "rsrc_id": row["rsrc_id"],
                "cost_per_qty": float(_num(price) if price is not None else 0.0),
                "max_qty_per_hr": float(_num(max_units_per_hour) if max_units_per_hour is not None else 1.0),
                "start_date": now[:4] + "-01-01 00:00:00"}
        _insert(con, "RSRCRATE", {**{k: v for k, v in rate.items() if k in _cols(con, "RSRCRATE")},
                                  **_stamp_cols(con, "RSRCRATE", now, create=True)})
    cal_name = con.execute("SELECT clndr_name FROM CALENDAR WHERE clndr_id = ?", (clndr,)).fetchone() if clndr else None
    plan = [_t("Create resource {rid} '{name}' ({kind}) under {parent}", rid=rid, name=row["rsrc_name"],
               kind=resource_type, parent=par["rsrc_short_name"] if par is not None else _t("the top level")),
            _t("Calendar: {calendar}; default units/time {rate}/h", calendar=cal_name[0] if cal_name else _t("none"),
               rate=f"{row['def_qty_per_hr']:g}")]
    if rate is not None:
        plan.append(_t("Price {price}/unit, max units/time {max}/h, from {start}", price=f"{rate['cost_per_qty']:g}",
                       max=f"{rate['max_qty_per_hr']:g}", start=rate["start_date"][:10]))
    if ro is not None:
        plan.append(_t("Primary role: {role}", role=ro["role_short_name"]))
    return row, rate, plan


# ----------------------------------------------------------------- bulk edits by filter (plan 4.0 F5)

WHERE_SAMPLE = 20  # activities listed by name in the filter report (the plan lists every one)


def _where_items(con, project: str, items: Any, where: Any, exclude: Any, values: Any,
                 keys: Iterable[str]) -> tuple[list, Optional[dict]]:
    """The items of a batch edit tool: items as given, or one item {task_code, **set} per activity that where= (the
    p6_query_activities filters) matches, exclude= (Activity IDs) left out, at most MAX_BATCH. Returns (items,
    filter report {matched, excluded, to_change, sample, exclude_not_matched, code_filter, udf_filter} or None)."""
    if where is None and values is None and not exclude:
        if items is None:
            raise ValueError(_t("Give items, or where= (the activities) with set= (the values)."))
        return _items_arg(items), None
    if items is not None:
        raise ValueError(_t("Give items, or where= with set=, not both."))
    if not isinstance(where, Mapping) or not where:
        raise ValueError(_t("where= needs at least one filter of {keys}", keys=list(ACT_WHERE_KEYS)))
    bad = sorted(k for k in where if k not in ACT_WHERE_KEYS)
    if bad:
        raise ValueError(_t("where= takes {allowed}, not {bad}", allowed=list(ACT_WHERE_KEYS), bad=bad))
    keys = sorted(keys)
    if not isinstance(values, Mapping) or not values:
        raise ValueError(_t("set= (the values for every matched activity) is required with where=: {keys}", keys=keys))
    bad = sorted(k for k in values if k not in keys)
    if bad:
        raise ValueError(_t("set= takes {allowed}, not {bad} (per-activity values go in items)", allowed=keys, bad=bad))
    if exclude is not None and (not isinstance(exclude, (list, tuple)) or not all(isinstance(x, str) for x in exclude)):
        raise ValueError(_t("exclude= takes a list of Activity IDs"))
    pid = _project_id(con, project)
    flt, args, info = _act_where(con, pid, **dict(where))
    rows = [(r["task_code"], r["task_name"]) for r in con.execute(_act_from(con) + flt + " ORDER BY t.task_code, t.task_id",
                                                                  [pid, *args])]
    ex = {str(x) for x in exclude or ()}
    chosen = [r for r in rows if r[0] not in ex]
    report = {"matched": len(rows), "excluded": len(rows) - len(chosen), "to_change": len(chosen),
              "sample": [f"{c} - {n}" for c, n in chosen[:WHERE_SAMPLE]], **info}
    missing = sorted(ex - {r[0] for r in rows})
    if missing:
        report["exclude_not_matched"] = missing
    if not chosen:
        raise ValueError(_t("No activity of {project} matches where={where} (after exclude=).", project=project,
                            where=dict(where)))
    if len(chosen) > MAX_BATCH:
        raise ValueError(_t("where= matches {n} activities of {project}: at most {max} per call. Narrow the filter or "
                            "split it (exclude=, start_after, code_prefix...).", n=len(chosen), project=project,
                            max=MAX_BATCH))
    return [{"task_code": c, **dict(values)} for c, _ in chosen], report


def _where_head(head: str, report: Optional[dict]) -> str:
    """The plan's first line, with the filter's counts when where= chose the activities."""
    if not report:
        return head
    return _join(" ", [head, _t("(where=: {matched} activities matched, {excluded} excluded)",
                                matched=report["matched"], excluded=report["excluded"])])


def _skip(code: str, reason: str, sum_key: tuple = (None, None, None)) -> dict:
    """A batch item left alone by a filtered call (reported, nothing written)."""
    return {"plan": _t("{code}: skipped ({reason})", code=code, reason=reason), "log": [], "projects": [],
            "skipped": reason, "_sum": sum_key}


def _asg_skip(con, project: str, it: Mapping, mode: str) -> Optional[str]:
    """Why a where= item of an assignment tool is left alone, None to apply it. add: completed activities,
    milestones and activities that already have that resource (and role); delete / update: activities without a
    matching assignment (several matches still refuse, as with items)."""
    t = _task(con, project, it["task_code"])
    if mode == "add":
        if t["status_code"] == "TK_Complete":
            return _t("completed")
        if t["task_type"] in ("TT_Mile", "TT_FinMile"):
            return _t("milestone")
    al = functools.partial(_alive, con)
    has_role = bool(_cols(con, "ROLES")) and "role_id" in _cols(con, "TASKRSRC")
    rows = con.execute("SELECT r.rsrc_short_name, " + ("ro.role_short_name" if has_role else "NULL")
                       + " FROM TASKRSRC a LEFT JOIN RSRC r ON r.rsrc_id = a.rsrc_id" + al("RSRC", "r")
                       + (" LEFT JOIN ROLES ro ON ro.role_id = a.role_id" + al("ROLES", "ro") if has_role else "")
                       + " WHERE a.task_id = ?" + al("TASKRSRC", "a"), (t["task_id"],)).fetchall()
    want = [(i, str(it[k]).casefold()) for i, k in ((0, "resource"), (1, "role")) if it.get(k)]
    hits = [r for r in rows if all((r[i] or "").casefold() == v for i, v in want)]
    if mode == "add":
        return _t("already assigned") if hits and it.get("resource") else None
    return None if hits else _t("no matching assignment")
