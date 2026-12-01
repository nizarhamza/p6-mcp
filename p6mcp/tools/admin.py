"""Database administration tools: backups and restore, edit log, EPS, schedule options, project delete,
baselines."""

from __future__ import annotations

import os
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timedelta
from time import monotonic
from typing import Optional, get_args

from p6mcp.core import state as _state
from p6mcp.core.state import _cols_cache, _engine_cache_clear, _schema_cache
from p6mcp.registry import (
    DateTimeStr, EpsOrder, LevelPriority, Limit, Offset, _plan_gate, ProjectId, ProjectList, SchedValues, _tool,
)
from p6mcp.core.db import (
    _alive, _backup, _backup_dir, _backup_file, BACKUP_NAME, _backup_taken_at, _check_page, _cols, _connect, _fmt_dt,
    _guard_write, _now_str, _parse_dt, _prefer, _project_id, _projects_of, _ro_uri, _slice, _stamp_cols, _update,
    _write_refusal,
)
from p6mcp.core.props import (
    CHECK_SPEC, _lpl_arg, _norm_opt, _opt_rows, _project_row, _props, _sched_write, _set_props, _task_id_by_code,
    _xer_project, _xer_sched,
)
from p6mcp.core.editlog import _log_dir, _log_entries, _log_ts, _log_write, _schedule_state, _undone_fn
from p6mcp.core.wbs_codes import _eps_nodes, _eps_tree, _eps_wbs_id
from p6mcp.core.writes import (
    _baselines_of, _bl_copy, _commit, _create_eps, _p6_user_id, _set_user_baseline, _user_baseline, _cross_links, DEL_CLEAR, _del_sets, _delete_rows, _delete_targets,
    _empty_eps, _eps_ancestors, _orphans, _write_session,
)
from p6mcp.core.xer import _xer_read
from p6mcp.tools.database import p6_schedule_options
from p6mcp.messages import _join, _t


@_tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False})
def p6_backup_database() -> dict:
    """Take a manual backup copy of the P6 database now (kept apart from the automatic retention)."""
    why = _write_refusal()
    if why:
        raise RuntimeError(why)
    return {"backup": _backup("manual")}


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_edit_log(project: Optional[ProjectId] = None, since: Optional[DateTimeStr] = None,
                offset: Offset = 0, limit: Limit = 50) -> dict:
    """Confirmed writes of this server on this database, newest first, from the persistent edit log
    (editlog/edits_YYYYMMDD.jsonl in the app's folder, kept across restarts): {total, offset,
    returned, next_offset, rows, log_dir}. Row: ts, tool, operation, project, table, keys (task_id,
    task_pred_id...), before, after (changed values as stored: hours, codes), summary, backup in
    force, commit (one id per confirmed call), stale_projects, undone (made after a backup that
    p6_restore_backup copied back). project= keeps its entries (also where it is a stale project;
    restores are always listed) and adds schedule_state; since='YYYY-MM-DD[ HH:MM]' keeps entries
    at or after it."""
    offset, limit = _check_page(offset, limit)
    lo = _fmt_dt(_parse_dt(since, "since")[0]) if since else None
    es = _log_entries()
    undone = _undone_fn(es)
    state, keep = None, None
    if project:
        con = _connect()
        try:
            pid = _project_id(con, project)
            state = _schedule_state(con, pid)
        except ValueError:
            pid = None  # deleted or renamed: match the name recorded in the log
        finally:
            con.close()
        key = None if pid is None else str(pid)
        keep = lambda e: (e.get("operation") == "restore_backup" or (pid is not None and e.get("proj_id") == pid)  # noqa: E731
                          or (key is not None and key in (e.get("stale") or {}))
                          or e.get("project") == project or project in (e.get("stale_projects") or ()))
    rows = [{**{k: e.get(k) for k in ("ts", "tool", "operation", "project", "table", "keys", "before", "after",
                                      "summary", "backup", "commit", "stale_projects")}, "undone": undone(e)}
            for e in reversed(es) if (keep is None or keep(e)) and (lo is None or e["ts"] >= lo)]
    res = _slice(rows, offset, limit)
    res["log_dir"] = _log_dir()
    if state is not None:
        res["schedule_state"] = state
    return res


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_list_backups(offset: Offset = 0, limit: Limit = 200) -> dict:
    """Backup files (.db) in the backup folder, newest first: {total, offset, returned, next_offset,
    rows, folder}. Row: name (pass it to p6_restore_backup), taken_at (from the file name, else the
    file time), size_bytes, size_mb, kind ('backup', 'pre_restore' = safety copy taken by a
    restore), this_database (named after the current database file)."""
    folder = _backup_dir()
    stem = os.path.splitext(os.path.basename(_state.DB_PATH))[0].lower()
    rows = []
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if not name.lower().endswith(".db") or not os.path.isfile(path):
                continue
            m = BACKUP_NAME.search(name)
            size = os.path.getsize(path)
            rows.append({"name": name, "taken_at": _backup_taken_at(path), "size_bytes": size,
                         "size_mb": round(size / 1048576, 1), "kind": (m and m[2]) or "backup",
                         "this_database": name.lower().startswith(stem + "_")})
    rows.sort(key=lambda r: (r["taken_at"], r["name"]), reverse=True)
    res = _slice(rows, offset, limit)
    res["folder"] = folder
    return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_restore_backup(name: str, confirm: bool = False) -> dict:
    """Replace the database with a backup from the backup folder (name as p6_list_backups shows it).
    Dry run: the backup's projects compared with the current ones (only_in_backup, only_in_database,
    changed data date or last schedule date). The apply: refused while P6 is running; checks the
    backup (PRAGMA quick_check), takes a safety backup of the current database (kind pre_restore),
    copies the backup in with the SQLite backup API and logs the restore in the edit log (logged
    edits made after the backup was taken become undone). Afterwards open P6 and check the projects."""
    why = _write_refusal()
    if why:
        raise RuntimeError(why)
    path = _backup_file(name)
    taken = _backup_taken_at(path)
    # the copy's end in milliseconds (file time) when it matches the name: a commit made earlier in the same
    # second as the backup is in it, a commit made after it is undone by the restore
    mt = datetime.fromtimestamp(os.path.getmtime(path))
    copied = (mt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
              if timedelta(0) <= mt - datetime.strptime(taken, "%Y-%m-%d %H:%M:%S") < timedelta(minutes=10) else taken)
    cur, old = _projects_of(_state.DB_PATH), _projects_of(path)
    changed = sorted(p for p in set(cur) & set(old) if cur[p] != old[p])
    diff = {"only_in_backup": sorted(set(old) - set(cur))[:50], "only_in_database": sorted(set(cur) - set(old))[:50],
            "changed": [{"project": p, "database": {"data_date": cur[p][0], "last_schedule_date": cur[p][1]},
                         "backup": {"data_date": old[p][0], "last_schedule_date": old[p][1]}} for p in changed[:50]],
            "counts": {"backup_projects": len(old), "database_projects": len(cur),
                       "only_in_backup": len(set(old) - set(cur)), "only_in_database": len(set(cur) - set(old)),
                       "changed": len(changed)}}
    if os.path.splitext(name)[0].lower().startswith(os.path.splitext(os.path.basename(_state.DB_PATH))[0].lower() + "_"):
        warn = []
    else:
        warn = [_t("{name} is not named after {database}: it may come from another database", name=name,
                   database=os.path.basename(_state.DB_PATH))]
    plan = [_t("Restore {name} (taken {taken}, {mb:.1f} MB) over {database}",
               name=name, taken=taken, mb=os.path.getsize(path) / 1048576, database=_state.DB_PATH),
            _t("Projects: {only_in_backup} only in the backup, {only_in_database} only in the database (lost), "
               "{changed} with another data date or last schedule date",
               only_in_backup=diff['counts']['only_in_backup'], only_in_database=diff['counts']['only_in_database'],
               changed=diff['counts']['changed']),
            _t("A safety backup of the current database is taken first.")]
    base = {"backup": {"name": name, "taken_at": taken, "size_bytes": os.path.getsize(path)}, "projects": diff,
            "warnings": warn}
    mismatch = _plan_gate(plan, confirm)
    if mismatch:
        return {"applied": False, "error": mismatch, **base}
    if not confirm:
        return {"dry_run": True, "would_do": plan, **base,
                "next": _t("Call again with dry_run=false and the confirmation_token to restore (the local working copy only).")
                if _state.SETTINGS.eppm else _t("Call again with dry_run=false and the confirmation_token to restore (P6 must be closed).")}
    err = _guard_write()
    if err:
        raise RuntimeError(err)
    src = sqlite3.connect(_ro_uri(path), uri=True, timeout=5)
    try:
        bad = src.execute("PRAGMA quick_check(5)").fetchall()
        if [r[0] for r in bad] != ["ok"]:
            raise ValueError(_t("Backup {name} fails PRAGMA quick_check: {errors} (nothing restored)", name=name,
                                errors=[r[0] for r in bad]))
        safety = _backup("pre_restore")
        err = _guard_write()  # P6 may have been opened during the safety copy
        if err:
            raise RuntimeError(_t("{err} Nothing restored (safety backup {safety} kept).", err=err, safety=safety))
        dst = sqlite3.connect(_state.DB_PATH, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    _state._backup_done = False  # the next write backs up the restored state
    _cols_cache.clear()
    _schema_cache.clear()
    _engine_cache_clear()
    entry = {"ts": _log_ts(), "commit": uuid.uuid4().hex[:12], "db": os.path.basename(_state.DB_PATH),
             "tool": "p6_restore_backup", "operation": "restore_backup", "project": None, "proj_id": None,
             "table": None, "keys": {"backup": name}, "before": None, "after": None, "backup_taken_at": taken,
             "backup_copied_at": copied,
             "summary": plan[0], "change": plan[0][:160], "backup": safety, "stale": {}, "stale_projects": []}
    res = {"applied": True, "done": plan + [_t("Safety backup: {path}", path=safety)], **base, "safety_backup": safety,
           "next": _t("Open P6 and check the projects (press F9 where the data needs it).")}
    try:
        res["edit_log"] = {"file": _log_write([entry]), "entries": 1}
    except OSError as e:
        res["edit_log"] = {"error": _t("edit log not written: {e}", e=e)}
    return res


@_tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def p6_list_eps(order: EpsOrder = "seq", offset: Offset = 0, limit: Limit = 200) -> dict:
    """EPS nodes, one page: {total, offset, returned, next_offset, rows}. eps_id is the short name
    used by p6_import_xer and p6_create_eps; parent_wbs_id links a node to its parent EPS; depth (0 = top
    level) and path (EPS names from the top, joined with ' > '), projects (projects directly under the
    node) and projects_subtree (under the node and every EPS below it); baselines and template projects
    (status WS_Template) are not counted. order: 'seq' (P6 sequence, then EPS ID) or 'tree' (each node
    before its children, siblings in 'seq' order)."""
    if order not in get_args(EpsOrder):
        raise ValueError(_t("order must be one of {allowed}", allowed=list(get_args(EpsOrder))))
    con = _connect()
    con.execute("BEGIN")  # nodes, tree and counts from one snapshot
    try:
        nodes, tree = _eps_nodes(con), _eps_tree(con)
        status = "w.status_code" if "status_code" in _cols(con, "PROJWBS") else "NULL"
        direct = Counter(r[0] for r in con.execute(
            "SELECT w.parent_wbs_id FROM PROJECT p JOIN PROJWBS w ON w.proj_id = p.proj_id AND w.proj_node_flag = 'Y'"
            + _alive(con, "PROJWBS", "w") + " WHERE COALESCE(p.project_flag, 'Y') = 'Y' AND p.orig_proj_id IS NULL"
            + _alive(con, "PROJECT", "p") + f" AND {status} IS NOT 'WS_Template'"))
    finally:
        con.rollback()
    sub = {n["wbs_id"]: direct.get(n["wbs_id"], 0) for n in tree}
    for n in reversed(tree):  # children come after their parent: add them up from the bottom
        if n["parent_wbs_id"] in sub:
            sub[n["parent_wbs_id"]] += sub[n["wbs_id"]]
    tree = [{**n, "projects": direct.get(n["wbs_id"], 0), "projects_subtree": sub[n["wbs_id"]]} for n in tree]
    if order == "seq":
        at = {n["wbs_id"]: n for n in tree}
        tree = [at[n["wbs_id"]] for n in nodes if n["wbs_id"] in at]
    return _slice(tree, offset, limit)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_create_eps(eps_id: str, eps_name: str, parent_eps: Optional[str] = None,
                  confirm: bool = False) -> dict:
    """Create an EPS node (top level, or under parent_eps).
    Check the result in P6 (Enterprise > EPS) after the first use."""
    with _write_session(confirm) as (con, backup):
        if any(n["eps_id"] == eps_id for n in _eps_nodes(con)):
            return {"applied": False, "error": _t("EPS {eps_id!r} already exists.", eps_id=eps_id)}
        if con.execute("SELECT 1 FROM PROJECT WHERE proj_short_name = ?" + _alive(con, "PROJECT"), (eps_id,)).fetchone():
            return {"applied": False, "error": _t("{eps_id!r} is already a Project ID: choose another EPS ID.",
                                                  eps_id=eps_id)}
        parent = _eps_wbs_id(con, parent_eps) if parent_eps else None
        _create_eps(con, eps_id, eps_name, parent, _now_str(con))
        plan = [_t("Create EPS {eps_id} '{eps_name}' under {parent}",
                   eps_id=eps_id, eps_name=eps_name, parent=parent_eps)
                if parent_eps else _t("Create EPS {eps_id} '{eps_name}' (top level)", eps_id=eps_id, eps_name=eps_name)]
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        return _commit(con, plan, confirm, log=[{"operation": "create_eps", "table": "PROJECT", "keys": {"eps_id": eps_id},
                                                 "after": {"eps_name": eps_name, "parent_eps": parent_eps},
                                                 "summary": plan[0]}])


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_set_schedule_options(project: ProjectId, options: Optional[SchedValues] = None,
                            from_xer: Optional[str] = None, xer_project: Optional[str] = None,
                            key_activity: Optional[str] = None, level_priority_list: Optional[LevelPriority] = None,
                            check_options: Optional[SchedValues] = None, confirm: bool = False) -> dict:
    """Write a project's schedule options (P6 Tools > Schedule > Options, stored in PROJPROP
    'scheduling'). The result lists old and new values, changes first.
    from_xer: take every option from that XER's SCHEDOPTIONS (xer_project picks the project); the
    XER key activity is mapped by Activity ID, -99 (none) with a warning when it has no match.
    options: {name: value} with the names p6_schedule_options shows (Y/N flags, numbers, enumerations
    such as sched_float_type FT_FF/FT_SS/FT_Min, sched_calendar_on_relationship_lag rcal_Predecessor/
    rcal_Successor/rcal_24Hour/rcal_ProjDefault, sched_outer_depend_type SD_Both/SD_None), applied
    after from_xer. key_activity: Activity ID of the key activity for multiple float paths ('none'
    clears it). level_priority_list: leveling priorities, e.g. ['priority_type:ASC'].
    check_options: Check Schedule thresholds (PROJPROP 'schedule_check', read by p6_health_check),
    e.g. {'logic_target': 5, 'check_cpli': 'N', 'large_float_constraint': 352} (limits in hours).
    Options not given keep their stored value (P6 defaults for a project that stores none); keys this
    server does not know are kept. With from_xer, a confirmed run returns verify (the
    p6_schedule_options summary, 0 different expected). Open P6, check the options, then press F9."""
    if all(v is None for v in (options, from_xer, key_activity, level_priority_list, check_options)):
        raise ValueError(_t("give options, from_xer, key_activity, level_priority_list or check_options"))
    opts = {str(k).strip().lower(): v for k, v in (options or {}).items()}
    lpl = _lpl_arg(level_priority_list)
    if "levelprioritylist" in opts:
        if lpl is not None:
            raise ValueError(_t("give the level priority list once: level_priority_list or "
                                "options['levelprioritylist']"))
        lpl = _lpl_arg(str(opts.pop("levelprioritylist")).split(";"))
    chk_in = {str(k).strip().lower(): v for k, v in (check_options or {}).items()}
    xer = None
    if from_xer:
        _, x = _xer_read(from_xer)
        xp = _xer_project(x, xer_project)
        if not _xer_sched(x, xp):
            raise ValueError(_t("{file} has no SCHEDOPTIONS row for project {project}",
                                file=from_xer, project=xp['proj_short_name']))
        xer = (x, xp)
    with _write_session(confirm) as (con, backup):
        pid = _project_row(con, project)["proj_id"]
        now = _now_str(con)
        xarg = None
        if xer:
            xcode = {t["task_id"]: t["task_code"] for t in xer[0].get("TASK", []) if t.get("proj_id") == xer[1]["proj_id"]}
            xarg = (*xer, lambda xid: _task_id_by_code(con, pid, xcode.get(xid)))
        sched, warnings = _sched_write(con, pid, xarg, opts, key_activity, lpl, now)
        chk = None
        if chk_in:
            stored = (_props(con, pid, "schedule_check") or {}).get("attrs", {})
            bad = [k for k in chk_in if k not in CHECK_SPEC and k not in stored]
            if bad:
                raise ValueError(_t("Unknown check_options {bad}: {allowed}", bad=bad, allowed=sorted(CHECK_SPEC)))
            chk = _set_props(con, pid, "schedule_check", {k: _norm_opt("schedule_check", k, v)[0]
                                                          for k, v in chk_in.items()}, None, now)
        plan, counts, shown = [], Counter(), {}
        for label, prop, r in (("Schedule options", "scheduling", sched),
                               ("Check Schedule thresholds", "schedule_check", chk)):
            if r is None:
                continue
            counts[r["action"]] += 1
            shown[prop] = _opt_rows(con, r["options"])
            ch = [o for o in shown[prop] if o["changed"]]
            what = dict(project=project, prop=prop, changed=len(ch), n=len(r['options']), action=r['action'])
            plan.append(_t("Schedule options of {project} (PROJPROP {prop}): {changed} of {n} values change, row "
                           "{action}", **what) if label == "Schedule options" else
                        _t("Check Schedule thresholds of {project} (PROJPROP {prop}): {changed} of {n} values change, "
                           "row {action}", **what))
            plan += [f"  {o['option']}: {o['old']} -> {o['new']}" for o in ch]
        if xer:
            plan.append(_t("Source: {file} (project {project}), then the options given",
                           file=os.path.basename(from_xer), project=xer[1]['proj_short_name']))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        log = [{"operation": "set_schedule_options", "proj_id": pid, "table": "PROJPROP",
                "keys": {"proj_id": pid, "prop_name": prop},
                "before": {o["option"]: o["old"] for o in rows if o["changed"]},
                "after": {o["option"]: o["new"] for o in rows if o["changed"]},
                "summary": f"PROJPROP {prop}: {sum(o['changed'] for o in rows)} values change"}
               for prop, rows in shown.items()]
        res = _commit(con, plan, confirm, projects=(pid,) if sched and sched["action"] != "unchanged" else (),
                      log=log)
        res.update(counts={"PROJPROP": dict(counts)}, warnings=warnings,
                   options=shown.get("scheduling"), check_options=shown.get("schedule_check"))
        if res.get("applied"):
            if xer:
                res["verify"] = p6_schedule_options(project, from_xer, xer_project)["summary"]
            res["next"] = _t("Open P6, check Tools > Schedule > Options, then press F9.")
        return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_delete_project(project: ProjectList, include_baselines: bool = True, allow_templates: bool = False,
                      delete_empty_eps: bool = False, confirm: bool = False) -> dict:
    """Delete one or more projects (Project IDs, a list deletes them in one transaction with one
    backup) and everything that belongs to them, as P6 does: WBS, activities, relationships (links to
    or from other projects too, listed in cross_project_links), assignments, activity code
    assignments, project activity code types and codes, UDF values, notebooks, steps, issues,
    thresholds, documents, PROJPROP rows, project calendars and every other table with a proj_id,
    task_id, wbs_id or assignment id of the project. Rows are hard-deleted like a P6 GUI delete
    (P6's triggers log them in REFRDEL). The dry run performs the delete in a transaction, returns
    rows per table, and rolls back.
    include_baselines: also delete the baselines of these projects (False: they are detached and
    become ordinary projects in the same EPS). Projects whose project baseline is deleted lose that
    link (sum_base_proj_id cleared). Templates (WS_Template) are refused unless allow_templates=True.
    delete_empty_eps: remove the EPS nodes above these projects that are left without any project
    or child EPS (eps.would_delete). orphan_check compares rows pointing to missing parents before
    and after (new must be 0); new orphans or rows of other projects (other than links) refuse the
    confirmed run. Close P6 first; activities of other projects linked to these need F9."""
    names = [project] if isinstance(project, str) else list(dict.fromkeys(project or []))
    if not names or not all(isinstance(n, str) and n for n in names):
        raise ValueError(_t("project: a Project ID or a list of Project IDs"))
    con = _connect()
    try:  # names checked before any lock or backup
        _delete_targets(con, names, include_baselines, allow_templates)
    finally:
        con.close()
    with _write_session(confirm) as (con, backup):
        t0 = monotonic()
        named, bls = _delete_targets(con, names, include_baselines, allow_templates)
        targets = named + (bls if include_baselines else [])
        pids = [p["proj_id"] for p in targets]
        before = _orphans(con)
        eps_cand = _eps_ancestors(con, pids) if delete_empty_eps else []
        _del_sets(con, pids)
        cross = _cross_links(con)
        plan = [_t("Delete {n} project(s): {projects}", n=len(named),
                   projects=_join(", ", [_t("{project} ({n} activities)", project=p['project'], n=p['activities'])
                                         for p in named]))]
        cleared, warnings = Counter(), []
        if bls and include_baselines:
            plan.append(_t("Delete {n} baseline(s): {baselines}", n=len(bls),
                           baselines=_join(", ", [_t("{baseline} of {project}", baseline=b['project'], project=b['of'])
                                                  for b in bls])))
        elif bls:
            now = _now_str(con)
            for b in bls:
                node = con.execute("SELECT w.wbs_id, w.parent_wbs_id, o.parent_wbs_id FROM PROJWBS w JOIN PROJECT bp ON "
                                   "bp.proj_id = w.proj_id JOIN PROJWBS o ON o.proj_id = bp.orig_proj_id AND "
                                   "o.proj_node_flag = 'Y' WHERE w.proj_id = ? AND w.proj_node_flag = 'Y'",
                                   (b["proj_id"],)).fetchone()
                _update(con, "PROJECT", {"proj_id": b["proj_id"]},
                        {"orig_proj_id": None, **_stamp_cols(con, "PROJECT", now, create=False)})
                if node and (node[1] is None or node[1] in {r[0] for r in con.execute(
                        "SELECT id FROM temp._dw")} or not con.execute("SELECT 1 FROM PROJWBS WHERE wbs_id = ?",
                                                                       (node[1],)).fetchone()):
                    _update(con, "PROJWBS", {"wbs_id": node[0]}, {"parent_wbs_id": node[2]})
                cleared["PROJECT.orig_proj_id"] += 1
            plan.append(_t("Keep {n} baseline(s) as ordinary projects (include_baselines=False): {baselines}",
                           n=len(bls), baselines=", ".join(b["project"] for b in bls)))
        for t, c in DEL_CLEAR:
            if c in _cols(con, t):
                where = f"{c} IN (SELECT id FROM temp._dp)" + (" AND proj_id NOT IN (SELECT id FROM temp._dp)"
                                                               if "proj_id" in _cols(con, t) else "")
                n = con.execute(f"UPDATE {t} SET {c} = NULL WHERE {where}").rowcount
                if n:
                    cleared[f"{t}.{c}"] += n
        counts, foreign = _delete_rows(con, pids)
        if cross["count"]:
            plan.append(_t("Delete {n} relationship(s) with activities of other projects", n=cross['count']))
        eps_rows, eps_left = [], None
        if delete_empty_eps:
            empty = _empty_eps(con, eps_cand)
            if empty:
                more, more_foreign = _delete_rows(con, [n["proj_id"] for n in empty])
                for t, n in more.items():
                    counts[t] = counts.get(t, 0) + n
                for t, n in more_foreign.items():
                    foreign[t] = foreign.get(t, 0) + n
                eps_rows = [n["eps_id"] for n in empty]
                plan.append(_t("Delete {n} EPS node(s) left empty: {nodes}", n=len(empty), nodes=", ".join(eps_rows)))
            eps_left = len(_eps_nodes(con))
            if not eps_left:
                warnings.append(_t("No EPS node is left: p6_import_xer needs create_eps= for a new project, and P6 "
                                   "asks for an EPS before creating one."))
        after = _orphans(con)
        new = {k: n - before.get(k, 0) for k, n in after.items() if n > before.get(k, 0)}
        foreign_bad = {t: n for t, n in foreign.items() if t != "TASKPRED"}
        reasons = []
        if new:
            reasons.append(_t("The delete would leave rows pointing to deleted rows: {new}", new=new))
        if foreign_bad:
            reasons.append(_t("The delete would remove rows of other projects: {rows} (for example project "
                              "calendars or code types used elsewhere): fix them in P6 first", rows=foreign_bad))
        plan.append(_t("Rows deleted: {rows}",
                       rows=", ".join(f"{t} {n}" for t, n in sorted(counts.items(), key=lambda kv: -kv[1]))))
        if cleared:
            plan.append(_t("References cleared: {rows}", rows=", ".join(f"{k} {n}" for k, n in cleared.items())))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        extra = {"projects": named, "baselines": {"included": include_baselines, "rows": bls},
                 "counts": {t: {"deleted": n} for t, n in counts.items()}, "cleared": dict(cleared),
                 "cross_project_links": cross,
                 "eps": {"would_delete" if not confirm else "deleted": eps_rows, "eps_nodes_left": eps_left}
                 if delete_empty_eps else None,
                 "orphan_check": {"new": new, "total_new": sum(new.values()), "existing_before": before,
                                  "note": _t("rows whose proj_id, task_id, wbs_id, assignment, code, calendar or UDF "
                                             "fk_id names a missing row; existing_before were there already")},
                 "warnings": warnings, "seconds": round(monotonic() - t0, 1)}
        if reasons and confirm:
            raise ValueError(_t("Delete refused (nothing written). {reasons}", reasons=_join(" ", reasons)))
        log = [{"operation": "delete_project", "proj_id": p["proj_id"], "project": p["project"], "table": "PROJECT",
                "keys": {"proj_id": p["proj_id"]}, "before": {"activities": p.get("activities")}, "after": None,
                "summary": plan[0][:300]} for p in targets]
        res = _commit(con, plan, confirm, projects=cross["other_proj_ids"], log=log)
        res.update(extra)
        if not confirm:
            res.update(would_refuse=bool(reasons), refuse_reasons=reasons)
            if reasons:
                res["next"] = _t("The apply (dry_run=false) would be refused: {reasons}", reasons=_join(" ", reasons))
        elif res.get("applied"):
            res["next"] = _t("Open P6: the projects are gone. Reschedule (F9) the projects listed in "
                             "cross_project_links.")
        return res


# ----------------------------------------------------------------- baselines (plan 4.0 F1)

BL_CURRENT = ("current", "<current project>", "none")  # P6's "<Current Project>": no separate project baseline


def _bl_target(con, project: str) -> dict:
    """PROJECT row of the project a baseline tool works on: a project, not a baseline or an EPS node."""
    row = _project_row(con, project)
    if row.get("orig_proj_id"):
        of = con.execute("SELECT proj_short_name FROM PROJECT WHERE proj_id = ?", (row["orig_proj_id"],)).fetchone()
        raise ValueError(_t("{project} is a baseline of {of}: give the project itself", project=project,
                            of=of[0] if of else row["orig_proj_id"]))
    return row


def _bl_base_type(con, baseline_type: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    """(base_type_id, name) of a BASETYPE name (exact, then case ignored); (None, None) when not given."""
    if baseline_type is None:
        return None, None
    if not {"base_type_id", "base_type"} <= _cols(con, "BASETYPE"):
        raise ValueError(_t("Baseline type not found: {baseline_type!r}: {types}", baseline_type=baseline_type,
                            types=[]))
    rows = con.execute("SELECT base_type_id, base_type FROM BASETYPE WHERE 1 = 1" + _alive(con, "BASETYPE")).fetchall()
    hit = [r for r in rows if r[1] == baseline_type] or [r for r in rows if str(r[1]).lower() == baseline_type.lower()]
    if len(hit) != 1:
        raise ValueError(_t("Baseline type not found: {baseline_type!r}: {types}", baseline_type=baseline_type,
                            types=[r[1] for r in rows]))
    return hit[0][0], hit[0][1]


def _bl_resolve(bls: list[dict], project: str, value: str) -> tuple[Optional[int], Optional[str]]:
    """(proj_id, Project ID) of a baseline of the project named by value; (None, None) for the current project."""
    if str(value).strip().lower() in BL_CURRENT:
        return None, None
    hit = next((b for b in bls if b["project"] == value), None)
    if hit is None:
        raise ValueError(_t("{baseline!r} is not a baseline of {project}: {baselines}", baseline=value,
                            project=project, baselines=[b["project"] for b in bls] or _t("none")))
    return hit["proj_id"], hit["project"]


def _bl_name(bls: list[dict], proj_id: Optional[int]) -> Optional[str]:
    return next((b["project"] for b in bls if b["proj_id"] == proj_id), None)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_create_baseline(project: ProjectId, baseline_id: Optional[str] = None, name: Optional[str] = None,
                       baseline_type: Optional[str] = None, set_as_project_baseline: bool = False,
                       set_as_user_baseline: bool = False, confirm: bool = False) -> dict:
    """Save a copy of the project as a new baseline, as P6 Project > Maintain Baselines > Add (copy of the current
    project) does: WBS, activities with their dates and float, relationships inside the project, assignments,
    codes, UDF values, notebooks, steps, expenses and project calendars, GUIDs kept; not copied: links to other
    projects and the schedule options (as P6). Stored like P6 baselines (hidden from the EPS, listed by
    p6_list_projects include_baselines=True). baseline_id: its Project ID (default '<Project ID> - B<n>', the
    first free n, as P6); name: its project name (default '<project name> - B<n>'); baseline_type: a BASETYPE
    name; set_as_project_baseline / set_as_user_baseline make it the project baseline / the primary user baseline
    of the P6 user (p6_set_baseline changes them later). Refused beyond the database's maximum baselines per
    project. p6_delete_project deletes a baseline."""
    with _write_session(confirm) as (con, backup):
        row = _bl_target(con, project)
        pid = row["proj_id"]
        bls = _baselines_of(con, pid)
        cap = _prefer(con, "max_base_cnt")
        if cap and len(bls) >= cap:
            raise ValueError(_t("{project} already has {n} baselines, the maximum this database allows "
                                "(Admin Preferences): delete one first.", project=project, n=len(bls)))
        bt_id, bt_name = _bl_base_type(con, baseline_type)
        uid = _p6_user_id(con) if set_as_user_baseline else None
        n = 1  # P6 names a baseline '<Project ID> - B<n>', the first free n
        while con.execute("SELECT 1 FROM PROJECT WHERE proj_short_name = ?", (f"{project} - B{n}",)).fetchone():
            n += 1
        short = (baseline_id or "").strip() or f"{project} - B{n}"
        if con.execute("SELECT 1 FROM PROJECT WHERE proj_short_name = ?" + _alive(con, "PROJECT"), (short,)).fetchone():
            raise ValueError(_t("Project ID {short!r} already exists: pass another baseline_id.", short=short))
        limit = _prefer(con, "proj_short_len") or 40
        if len(short) > limit:
            raise ValueError(_t("Project ID is limited to {limit} characters in this database: pass a shorter "
                                "baseline_id.", limit=limit))
        pname = con.execute("SELECT wbs_name FROM PROJWBS WHERE proj_id = ? AND proj_node_flag = 'Y'"
                            + _alive(con, "PROJWBS"), (pid,)).fetchone()
        title = (name or "").strip() or f"{pname[0] if pname and pname[0] else project} - B{n}"
        now = _now_str(con)
        new_pid, counts, left = _bl_copy(con, pid, short, title, bt_id, now)
        before = _bl_name(bls, row.get("sum_base_proj_id"))
        if set_as_project_baseline:
            _update(con, "PROJECT", {"proj_id": pid},
                    {"sum_base_proj_id": new_pid, **_stamp_cols(con, "PROJECT", now, create=False)})
        ub_before = _bl_name(bls, _user_baseline(con, uid, pid)) if uid is not None else None
        if uid is not None:
            _set_user_baseline(con, uid, pid, new_pid, now)
        plan = [_t("Copy {project} as baseline {baseline} ({acts} activities, {links} relationships, {asg} "
                   "assignments)", project=project, baseline=short, acts=counts.get("TASK", 0),
                   links=counts.get("TASKPRED", 0), asg=counts.get("TASKRSRC", 0)),
                _t("Baseline name: {name}", name=title)]
        if bt_name:
            plan.append(_t("Baseline type: {baseline_type}", baseline_type=bt_name))
        if set_as_project_baseline:
            plan.append(_t("Project baseline of {project}: {old} -> {new}", project=project,
                           old=before or _t("current project"), new=short))
        if uid is not None:
            plan.append(_t("Primary user baseline of {project} for P6 user {user}: {old} -> {new}", project=project,
                           user=_state.P6_USER, old=ub_before or _t("current project"), new=short))
        plan.append(_t("Rows copied: {rows}", rows=", ".join(f"{t} {k}" for t, k in sorted(counts.items()))))
        if left.get("TASKPRED other projects"):
            plan.append(_t("Not copied: {n} relationships to or from other projects", n=left["TASKPRED other projects"]))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        log = [{"operation": "create_baseline", "proj_id": pid, "table": "PROJECT",
                "keys": {"proj_id": new_pid, "baseline": short, "of": project},
                "before": {"project_baseline": before, "user_baseline": ub_before}
                if set_as_project_baseline or uid is not None else None,
                "after": {"rows": counts, "base_type": bt_name, "name": title,
                          **({"project_baseline": short} if set_as_project_baseline else {}),
                          **({"user_baseline": short} if uid is not None else {})},
                "summary": plan[0]}]
        res = _commit(con, plan, confirm, log=log)
        res.update(baseline={"project": short, "name": title, "of": project, "base_type": bt_name,
                             "project_baseline": bool(set_as_project_baseline),
                             "user_baseline": bool(set_as_user_baseline)},
                   counts=counts, not_copied=left, baselines={"count": len(bls) + 1, "max": cap})
        if res.get("applied"):
            res["next"] = _t("Open P6: the baseline is listed in Project > Maintain Baselines.")
        return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_set_baseline(project: ProjectId, baseline: Optional[str] = None, user_baseline: Optional[str] = None,
                    confirm: bool = False) -> dict:
    """Assign baselines of a project (P6 Project > Assign Baselines). baseline: the project baseline (read by
    baseline variance and earned value, for every user); user_baseline: the primary user baseline of the P6 user
    this server writes as (setting p6_user). Each is the Project ID of one of the project's baselines
    (p6_list_projects include_baselines=True) or 'current' for P6's <Current Project>. No F9 is needed."""
    if baseline is None and user_baseline is None:
        raise ValueError(_t("give baseline, user_baseline or both"))
    with _write_session(confirm) as (con, backup):
        row = _bl_target(con, project)
        pid = row["proj_id"]
        bls = _baselines_of(con, pid)
        now = _now_str(con)
        cur = lambda v: v or _t("current project")  # noqa: E731
        plan, before, after, state = [], {}, {}, {}
        if baseline is not None:
            new_id, new = _bl_resolve(bls, project, baseline)
            old = _bl_name(bls, row.get("sum_base_proj_id"))
            state["project_baseline"] = cur(new)
            if row.get("sum_base_proj_id") != new_id:
                _update(con, "PROJECT", {"proj_id": pid},
                        {"sum_base_proj_id": new_id, **_stamp_cols(con, "PROJECT", now, create=False)})
                plan.append(_t("Project baseline of {project}: {old} -> {new}", project=project, old=cur(old),
                               new=cur(new)))
                before["project_baseline"], after["project_baseline"] = old, new
        if user_baseline is not None:
            uid = _p6_user_id(con)
            new_id, new = _bl_resolve(bls, project, user_baseline)
            old_id = _user_baseline(con, uid, pid)
            old = _bl_name(bls, old_id)
            state["user_baseline"] = cur(new)
            if old_id != new_id:
                _set_user_baseline(con, uid, pid, new_id, now)
                plan.append(_t("Primary user baseline of {project} for P6 user {user}: {old} -> {new}",
                               project=project, user=_state.P6_USER, old=cur(old), new=cur(new)))
                before["user_baseline"], after["user_baseline"] = old, new
        if not plan:
            return {"applied": False, "unchanged": True, **state,
                    "next": _t("Nothing to change: the baselines of {project} are already set that way.",
                               project=project)}
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        res = _commit(con, plan, confirm, log=[{"operation": "set_baseline", "proj_id": pid, "table": "PROJECT",
                                                "keys": {"proj_id": pid}, "before": before, "after": after,
                                                "summary": plan[0]}])
        res.update(state)
        if res.get("applied"):
            res["next"] = _t("Open P6: Project > Assign Baselines shows it; no F9 is needed.")
        return res
