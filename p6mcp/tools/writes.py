"""Edit tools: relationships, activities, assignments, UDF values, activity code values, WBS moves,
activity delete, calendars, steps, notebooks and expenses."""

from __future__ import annotations

import builtins
from typing import Mapping, Optional

from p6mcp.core import state as _state
from p6mcp.core.calendar_edit import (
    CAL_USERS_LISTED, SHARED_TYPES, _cal_edit, _cal_target, _cal_users, _type_label,
)
from p6mcp.core.details import _expense_set, _note_set, _step_set, _steps_physical
from p6mcp.core.constants import ACT_LINKS_CAP, MAX_ROWS, STATUS_NAMES, TYPE_NAMES
from p6mcp.registry import (
    ActEdits, CalDays, ExpenseEdits, ExpenseSet, NoteEdits, NoteSet, StepEdits, StepSet, CalWorkDays, HoursPer, WorkWeek, Year, ActivityId, ActSet, ActWhere, AsgEdits, AsgNews, AsgPick, AsgRefs, AsgSet, CodeSet, ExcludeCodes,
    LinkEdits, LinkIds, LinkNews, LinkRefs, NewActivities, ProjectId, ResourceType, _tool, UdfEdits, UdfSet, WbsSet,
)
from p6mcp.core.db import _alive, _cols, _connect, _now_str, _project_id, _task
from p6mcp.core.props import _sched_options
from p6mcp.core.read import _act_details, _rel_row_fn, _rel_sql
from p6mcp.core.writes import (
    _act_add_batch, _act_delete_rows, ACT_SNAPSHOT, _act_update, _asg_add, _asg_delete, _asg_skip, ASG_SWAP_KEYS,
    _asg_swap, _asg_update, _batch, _batch_commit, _rsrc_create, _skip, _where_head, _where_items,
    _commit, _items_arg, _link_batch, MAX_BATCH, NEW_DATES_NOTE, _rel_add, _rel_delete, _rel_update,
    _side_effects, _sum_plan, _summaries_stale, _udf_next, _udf_set, _write_session,
)
from p6mcp.registry import CodeEdits, WbsMoves  # activity code values and WBS moves
from p6mcp.core.writes import _act_move, _code_set, _codes_next, _moves_next
from p6mcp.messages import _join, _t


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_delete_relationships(project: ProjectId, ids: Optional[LinkIds] = None, pairs: Optional[LinkRefs] = None,
                            confirm: bool = False) -> dict:
    """Delete relationships in one transaction (all or nothing). ids: task_pred_id values of links that touch the
    project (either end); pairs: {predecessor_code, successor_code, rel_type (needed when several types link the
    pair), other_project (the predecessor's project)}. items: one report per id, then per pair (the link removed:
    task_pred_id, predecessor, successor, type, lag_d; or why it cannot be resolved, and then the apply writes
    nothing). side_effects: open activities left without any predecessor or successor (LOE and WBS summary links
    do not count). Hard delete, as P6 does. One edit log entry per link."""
    items = [{"task_pred_id": n} for n in _items_arg(ids or [])] + _items_arg(pairs or [])
    if len(items) > MAX_BATCH:
        raise ValueError(_t("At most {n} items per call", n=MAX_BATCH))
    return _link_batch(project, items, "delete", confirm, _rel_delete,
                       _t("Delete {n} relationship(s)", n=len(items)))


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_add_relationships(project: ProjectId, items: LinkNews, confirm: bool = False) -> dict:
    """Add relationships predecessor -> successor in one transaction (all or nothing). Item: {predecessor_code,
    successor_code, rel_type FS/SS/FF/SF (default FS), lag_days (default 0, converted to hours with the calendar
    the project's relationship lag option names, the predecessor's when none is stored), other_project (the
    predecessor's project, for a cross-project link)}. Two activities may be linked once per type (e.g. SS and FF
    together). items: one report per item (task_pred_id from NEXTKEY, or the error); side_effects as in
    p6_delete_relationships (empty for additions). One edit log entry per link."""
    items = _items_arg(items)
    return _link_batch(project, items, "add", confirm, _rel_add, _t("Add {n} relationship(s)", n=len(items)))


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_relationships(project: ProjectId, items: LinkEdits, confirm: bool = False) -> dict:
    """Change the type and/or lag of relationships in one transaction (all or nothing). Item: {predecessor_code,
    successor_code, rel_type, lag_days (lag calendar rule as p6_add_relationships), current_type (picks the link
    when several types link the pair), other_project}; a type that already links the pair is refused. items: one
    report per item; side_effects as in p6_delete_relationships (empty: no link is removed). One edit log entry
    per link."""
    items = _items_arg(items)
    return _link_batch(project, items, "update", confirm, _rel_update,
                       _t("Change {n} relationship(s)", n=len(items)))


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_activities(project: ProjectId, items: Optional[ActEdits] = None, where: Optional[ActWhere] = None,
                         exclude: Optional[ExcludeCodes] = None, set: Optional[ActSet] = None,
                         confirm: bool = False) -> dict:
    """Edit activities in one transaction (all or nothing), e.g. a progress update. Item: {task_code, task_name,
    original_days, remaining_days (days of the activity calendar, 0 or more), constraint, constraint_date,
    actual_start, actual_finish, physical_pct (0 to 100), allow_after_data_date}. Planned dates are not editable:
    move work with durations, logic or constraints, then F9 in P6. Dates 'YYYY-MM-DD HH:MM' ('T' and seconds
    accepted); a date alone takes the first shift start of the activity calendar (actual start, start
    constraints) or its last shift end (actual finish, finish constraints) and is refused on a non-work day. The
    actual finish is not before the actual start; actual dates after the data date need
    allow_after_data_date=True. actual_start makes it In Progress, actual_finish Completed; a milestone has one
    date: either actual date sets both and completes it. items: one report per item (its plan or the error); one
    edit log entry per activity. At most 500 items. Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter). set= takes durations, constraint and
    physical_pct (names and actual dates differ per activity)."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, set, ActSet.__annotations__)
        b = _batch(con, items, lambda i, it: _act_update(con, project, it))
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        head = _t("Update 1 activity") if len(items) == 1 else _t("Update {n} activities", n=len(items))
        return _with_filter(_batch_commit(con, b, confirm, _where_head(head, flt), backup), flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_add_activities(project: ProjectId, items: NewActivities, confirm: bool = False) -> dict:
    """Create activities (Not Started) with their relationships in one transaction (all or nothing). Item:
    {task_code (a new Activity ID), task_name, wbs (WBS code as p6_list_wbs shows it, or a unique WBS name; default
    the project node), type (default task), original_days (days of the activity calendar; task and resource
    dependent default to the admin preference; none for milestones, level of effort and WBS summary), calendar
    (a global or project calendar name; default the project calendar), constraint and constraint_date,
    predecessors and successors [{task_code (also of the same call), rel_type, lag_days, other_project}]}.
    Remaining = original duration, physical % 0, duration and % complete types from the project defaults; dates
    sit at the data date until F9 (late dates and float empty). Refused: an Activity ID already used or too long,
    an unknown WBS or calendar, a relationship P6 would refuse, a logic loop. items: one report per activity
    (task_id, links with task_pred_id, or the errors). One edit log entry per activity and per relationship. At
    most 500 items. Then press F9 in P6."""
    items = _items_arg(items)
    with _write_session(confirm) as (con, backup):
        b = _act_add_batch(con, project, items)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        head = (_t("Add 1 activity to {project}", project=project) if len(items) == 1 else
                _t("Add {n} activities to {project}", n=len(items), project=project))
        res = _batch_commit(con, b, confirm, head, backup, tail=[NEW_DATES_NOTE])
        res.update(data_date=b["data_date"], dates_from=b["dates_from"], loops=b["loops"])
        return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_assignments(project: ProjectId, items: Optional[AsgEdits] = None, where: Optional[ActWhere] = None,
                          exclude: Optional[ExcludeCodes] = None, set: Optional[AsgSet] = None,
                          confirm: bool = False) -> dict:
    """Set the units of resource assignments, or swap their resource or role, in one transaction (all or nothing),
    as P6 recalculates them. Item: {taskrsrc_id (p6_get_activity assignments), or task_code with resource
    (Resource ID) or role, then budgeted_units, actual_units, remaining_units, at_completion_units (= actual +
    remaining), or new_resource / new_role}. Units: Fixed Duration activities only; actual units need a started
    activity; costs = units x the current price when linked; units/time follow. Swap (not started activities):
    units/time reset to the new resource's default; units follow the duration, or on Fixed Units the units stay
    and the duration follows (F9 in P6). One edit log entry per assignment. summaries_stale: P6's summary tables
    are never written (run Summarize in P6). Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter). set= names the resource and/or role;
    activities without that assignment are skipped."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, set, AsgSet.__annotations__)
        keys: list[tuple] = []
        now = _now_str(con)

        def apply_one(i: int, it) -> dict:
            if not isinstance(it, Mapping):
                raise ValueError(_t("an item must be an object"))
            why = _asg_skip(con, project, it, "update") if flt else None
            if why:
                return _skip(it["task_code"], why)
            x = _asg_swap(con, project, it, now) if any(it.get(k) for k in ASG_SWAP_KEYS) else \
                _asg_update(con, project, it)
            keys.append(x["_sum"])
            return x

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        sums = _summaries_stale(con, keys)
        res = _batch_commit(con, b, confirm, _where_head(_t("Update units of {n} assignment(s)", n=len(items)), flt),
                            backup, tail=_sum_plan(sums))
        res["summaries_stale"] = sums
        return _with_filter(res, flt)


def _with_filter(res: dict, flt: Optional[dict]) -> dict:
    """The filter report and the count of skipped items on a where= result."""
    if flt:
        res["filter"] = flt
        skipped = sum(1 for r in res.get("items", ()) if r.get("skipped"))
        if skipped:
            res["skipped"] = skipped
    return res


def _asg_batch(project: str, items, where, exclude, values, confirm: bool, one, mode: str) -> dict:
    """Shared body of the add and delete assignment tools: a _batch with the summary tables reported stale; with
    where=, the activities _asg_skip leaves alone are reported as skipped."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, values, AsgPick.__annotations__)
        keys: list[tuple] = []
        now = _now_str(con)

        def apply_one(i: int, it) -> dict:
            why = _asg_skip(con, project, it, mode) if flt and isinstance(it, Mapping) else None
            x = _skip(it["task_code"], why) if why else one(con, it, now)
            keys.append(x["_sum"])
            return x

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        sums = _summaries_stale(con, keys)
        head = _t("Add {n} assignment(s)", n=len(items)) if mode == "add" else \
            _t("Delete {n} assignment(s)", n=len(items))
        res = _batch_commit(con, b, confirm, _where_head(head, flt), backup, tail=_sum_plan(sums))
        res["summaries_stale"] = sums
        return _with_filter(res, flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_add_assignments(project: ProjectId, items: Optional[AsgNews] = None, where: Optional[ActWhere] = None,
                       exclude: Optional[ExcludeCodes] = None, set: Optional[AsgPick] = None,
                       confirm: bool = False) -> dict:
    """Assign resources or roles to activities in one transaction (all or nothing), as P6's Resources tab does.
    Item: {task_code, resource (Resource ID) and/or role (Role ID)}. Units = the resource's default units/time x
    the activity's durations (on a started activity, actual = budget - remaining), the resource's primary role
    and current price; the activity's duration never changes; the first resource becomes the primary resource;
    costs of the activity's other assignments are recalculated at the current price, as P6 does. Completed
    activities and milestones are refused. items: one report per item (taskrsrc_id of the new assignment).
    summaries_stale: P6's summary tables are never written (run Summarize in P6). Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter).
    Completed activities, milestones and activities that already have the resource are skipped."""
    return _asg_batch(project, items, where, exclude, set, confirm,
                      lambda con, it, now: _asg_add(con, project, it, now), "add")


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_delete_assignments(project: ProjectId, items: Optional[AsgRefs] = None, where: Optional[ActWhere] = None,
                          exclude: Optional[ExcludeCodes] = None, set: Optional[AsgPick] = None,
                          allow_actuals: bool = False, confirm: bool = False) -> dict:
    """Remove resource or role assignments in one transaction (all or nothing), as P6 does. Item: {taskrsrc_id
    (p6_get_activity assignments), or task_code with resource and/or role}. The activity's duration never changes;
    its unit totals drop; it loses its primary resource when that resource leaves; the other assignments' costs
    are recalculated at the current price. An assignment with actual units is refused unless allow_actuals=True
    (P6 warns that the actuals are lost). Hard delete, with its UDF values and cost, hour and code rows.
    summaries_stale: P6's summary tables are never written (run Summarize in P6). Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter).
    Activities without the assignment are skipped."""
    return _asg_batch(project, items, where, exclude, set, confirm,
                      lambda con, it, now: _asg_delete(con, project, it, allow_actuals, now), "delete")


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_create_resource(resource_id: str, name: str, resource_type: ResourceType = "labor", parent: Optional[str] = None,
                       calendar: Optional[str] = None, price_per_unit: Optional[float] = None,
                       max_units_per_hour: float = 1.0, default_units_per_hour: float = 1.0, role: Optional[str] = None,
                       confirm: bool = False) -> dict:
    """Create a resource (P6 Enterprise > Resources > Add), global to every project: resource_id (Resource ID),
    name, resource_type labor / nonlabor / material, parent (a Resource ID; default the top level), calendar (a
    global or resource calendar name; default the parent's, else the default calendar), price_per_unit and
    max_units_per_hour (one price row from 1 January of this year, as P6), default_units_per_hour (units/time of
    new assignments), role (primary Role ID). Then p6_add_assignments can assign it."""
    with _write_session(confirm) as (con, backup):
        row, rate, plan = _rsrc_create(con, resource_id, name, resource_type, parent, calendar, price_per_unit,
                                       max_units_per_hour, default_units_per_hour, role, _now_str(con))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        res = _commit(con, plan, confirm, log=[{"operation": "create_resource", "table": "RSRC",
                                                "keys": {"rsrc_id": row["rsrc_id"], "resource": row["rsrc_short_name"]},
                                                "before": None, "after": {"resource": row, "rate": rate},
                                                "summary": plan[0]}])
        res["resource"] = {"resource_id": row["rsrc_short_name"], "rsrc_id": row["rsrc_id"], "type": resource_type}
        return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_udfs(project: ProjectId, items: Optional[UdfEdits] = None, where: Optional[ActWhere] = None,
                   exclude: Optional[ExcludeCodes] = None, set: Optional[UdfSet] = None, confirm: bool = False) -> dict:
    """Set or clear activity UDF values ('User Defined' columns of P6, labels in p6_list_udfs) in one transaction
    (all or nothing). Item: {task_code, udf, value} or {task_code, udf, clear: true}. value per data type: text
    (255 characters max), number (2 decimals), integer, cost, start_date / finish_date 'YYYY-MM-DD[ HH:MM]' (a date
    alone is stored at 00:00), indicator UDF_G0..UDF_G4, code (short name or name of a UDF code). Formula UDFs are
    refused. Dates and float are not affected (no F9 needed). items: one report per item (udf before / after, or
    the error). One edit log entry per value. Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter)."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, set, UdfSet.__annotations__)

        def apply_one(i: int, it) -> dict:
            if not isinstance(it, Mapping):
                raise ValueError(_t("an item must be an object"))
            return _udf_set(con, project, it)

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        head = _where_head(_t("Set {n} activity UDF value(s) in {project}", n=len(items), project=project), flt)
        return _with_filter(_udf_next(_batch_commit(con, b, confirm, head, backup)), flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_activity_codes(project: ProjectId, items: Optional[CodeEdits] = None, where: Optional[ActWhere] = None,
                             exclude: Optional[ExcludeCodes] = None, set: Optional[CodeSet] = None,
                             confirm: bool = False) -> dict:
    """Assign or clear activity code values in one transaction (all or nothing). Item: {task_code, code_type, code_value} assigns the value (it replaces the activity's
    current value of that type: P6 keeps one per type), {task_code, code_type, clear: true} removes it.
    code_type: the type name as the project sees it (its own project codes, then its EPS codes, then
    global codes; case ignored). code_value: the code's short name, else its path (e.g. 'CON.MEC'), else
    its name; several matches are refused with their paths. items: one report per item (code type,
    scope, value before / after, or the error). One edit log entry per value. Codes do not move dates:
    no project is marked stale, no F9 needed (schedule_effect). At most 500 items. Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter)."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, set, CodeSet.__annotations__)
        b = _batch(con, items, lambda i, it: _code_set(con, project, it))
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        head = _where_head(_t("Set {n} activity code value(s) in {project}", n=len(items), project=project), flt)
        return _with_filter(_codes_next(_batch_commit(con, b, confirm, head, backup)), flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_move_activities(project: ProjectId, items: Optional[WbsMoves] = None, where: Optional[ActWhere] = None,
                       exclude: Optional[ExcludeCodes] = None, set: Optional[WbsSet] = None,
                       confirm: bool = False) -> dict:
    """Move activities to another WBS node of the same project in one transaction (all or nothing). Item: {task_code, wbs}; wbs: the WBS code as p6_list_wbs shows it (with or
    without the leading Project ID, e.g. 'DEMO-A.CON' or 'CON'), else the WBS name when one node of the
    project has it. The project node itself is allowed (P6 keeps activities directly under the project);
    a WBS of another project is refused. items: one report per item (move: from_wbs, to_wbs,
    wbs_summaries = WBS summary activities whose span changes, or the error). Dates depend on the WBS only
    through WBS summary activities: the project is marked stale (F9) only when one spans the old or the
    new WBS (schedule_effect says which). WBS rollups follow at once; P6's summary tables only after Tools
    > Summarize (summaries_stale). One edit log entry per activity. At most 500 items. Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter)."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, set, WbsSet.__annotations__)
        trees: dict = {}
        pids: builtins.set = builtins.set()

        def apply_one(i: int, it) -> dict:
            x = _act_move(con, project, it, trees)
            pids.add(x["_pid"])
            return x

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        sums = _summaries_stale(con, [(p, None, None) for p in sorted(pids)])
        head = (_t("Move 1 activity to another WBS in {project}", project=project) if len(items) == 1 else
                _t("Move {n} activities to another WBS in {project}", n=len(items), project=project))
        res = _batch_commit(con, b, confirm, _where_head(head, flt), backup, tail=_sum_plan(sums))
        res["summaries_stale"] = sums
        return _with_filter(_moves_next(res, bool(b["projects"])), flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_delete_activity(project: ProjectId, task_code: ActivityId, force: bool = False, confirm: bool = False) -> dict:
    """Delete one activity and everything that belongs to it, as P6 does (hard delete; P6's triggers
    log REFRDEL): relationships both ways, resource assignments (with their period actuals, timesheet
    hours and codes), activity code assignments, UDF values, notebooks, steps, expenses, documents,
    risks, feedback, discussions and any other table of the schema with its task_id; an issue raised
    on it is kept with the activity cleared. The dry run lists what would be removed
    (would_remove: every relationship with type and lag; assignments, codes, UDFs, notebooks first 50;
    steps and expenses), rows per table (counts) and side_effects (open activities left without any
    predecessor or successor). Refused when the activity has an actual start or finish unless
    force=True (the dry run says would_refuse). Activities linked to it need F9."""
    con = _connect()
    try:
        t = _task(con, project, task_code)
        actual = {k: t[k] for k in ("act_start_date", "act_end_date") if t[k]}
    finally:
        con.close()
    reasons = ([_t("{task_code} has actual dates {actual}: progress would be lost. Pass force=True to delete it "
                   "anyway.", task_code=task_code, actual=actual)] if actual and not force else [])
    if reasons and confirm:
        raise ValueError(_t("Delete refused (nothing written). {reason}", reason=reasons[0]))
    with _write_session(confirm) as (con, backup):
        t = _task(con, project, task_code)
        actual = {k: t[k] for k in ("act_start_date", "act_end_date") if t[k]}  # again, under the write lock
        if actual and not force and not reasons:
            reasons = [_t("{task_code} has actual dates {actual}: progress would be lost. Pass force=True to delete "
                          "it anyway.", task_code=task_code, actual=actual)]
            if confirm:
                raise ValueError(_t("Delete refused (nothing written). {reason}", reason=reasons[0]))
        tid, pid = t["task_id"], t["proj_id"]
        links = [_rel_row_fn(con, pid)(r) for r in con.execute(_rel_sql(con, "both"), {"tid": tid})]
        ends = con.execute("SELECT task_id, pred_task_id FROM TASKPRED WHERE (task_id = ? OR pred_task_id = ?)"
                           + _alive(con, "TASKPRED"), (tid, tid)).fetchall()
        lost_pred = {r[0] for r in ends if r[1] == tid}  # its successors lose a predecessor
        lost_succ = {r[1] for r in ends if r[0] == tid}
        other_pids = {r[0] for r in con.execute(
            f"SELECT proj_id FROM TASK WHERE task_id IN ({','.join('?' * len(lost_pred | lost_succ)) or 'NULL'})",
            sorted(lost_pred | lost_succ))}
        details, cut = _act_details(con, tid)
        steps = ([r[0] for r in con.execute("SELECT proc_name FROM TASKPROC WHERE task_id = ?" + _alive(con, "TASKPROC")
                                            + " ORDER BY seq_num, proc_id", (tid,))]
                 if {"proc_name", "seq_num", "proc_id"} <= _cols(con, "TASKPROC") else [])
        expenses = ([{"name": r[0], "target_cost": r[1], "actual_cost": r[2]} for r in con.execute(
                     "SELECT cost_name, target_cost, act_cost FROM PROJCOST WHERE task_id = ?" + _alive(con, "PROJCOST")
                     + " ORDER BY cost_item_id", (tid,))]
                    if {"cost_name", "target_cost", "act_cost", "cost_item_id"} <= _cols(con, "PROJCOST") else [])
        warnings = []
        if _sched_options(con, pid)[0].get("key_activity_for_multiple_longest_paths") == str(tid):
            warnings.append(_t("It is the key activity of the project's schedule options (multiple float paths): pick "
                               "another one in P6 or with p6_set_schedule_options."))
        snap = {k: t[k] for k in ACT_SNAPSHOT if k in _cols(con, "TASK")}
        counts, cleared, left = _act_delete_rows(con, [tid])
        if left:
            raise RuntimeError(_t("Rows still naming the activity after the delete: {left} (nothing written)",
                                  left=left))
        side = _side_effects(con, lost_pred, lost_succ, gone={tid})
        npred = sum(1 for x in links if x["direction"] == "predecessor")
        plan = [_t("Delete activity {task_code} '{task_name}' ({type}, {status}) from {project}",
                   task_code=task_code, task_name=t['task_name'], type=TYPE_NAMES.get(t['task_type'], t['task_type']),
                   status=STATUS_NAMES.get(t['status_code'], t['status_code']), project=project),
                _t("Relationships removed: {n} ({preds} predecessors, {succs} successors)",
                   n=len(links), preds=npred, succs=len(links) - npred),
                _t("Rows deleted: {rows}",
                   rows=", ".join(f"{k} {n}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1])))]
        if cleared:
            plan.append(_t("Kept, activity cleared: {rows}", rows=", ".join(f"{k} {n}" for k, n in cleared.items())))
        if actual:
            plan.append(_t("Actual dates {actual} deleted with it (force=True)", actual=actual) if force
                        else _t("Note: actual dates {actual}", actual=actual))
        if side["count"]:
            plan.append(_t("Left without predecessor: {no_pred}, without successor: {no_succ} (side_effects)",
                           no_pred=len(side['no_predecessor']), no_succ=len(side['no_successor'])))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        log = [{"operation": "delete_activity", "proj_id": pid, "table": "TASK",
                "keys": {"task_id": tid, "task_code": task_code},
                "before": {"task": snap, "rows": counts, "cleared": cleared,
                           "relationships": [{k: x[k] for k in ("direction", "task_pred_id", "other_code", "other_project",
                                                                "type", "lag_h")} for x in links]},
                "after": None, "summary": plan[0]}]
        res = _commit(con, plan, confirm, projects={pid} | other_pids, log=log)
        res.update(activity={"task_code": task_code, "task_name": t["task_name"], "task_type": t["task_type"],
                             "status_code": t["status_code"], "actual": actual or None},
                   would_remove={"relationships": links, **details, "steps": steps, "expenses": expenses},
                   counts={k: {"deleted": n} for k, n in counts.items()}, cleared=cleared, side_effects=side,
                   warnings=warnings)
        if cut:
            res["details_note"] = _t("Only the first {n} rows listed of: {tables} (counts has all).", n=ACT_LINKS_CAP,
                                     tables=", ".join(cut))
        if not confirm:
            res.update(would_refuse=bool(reasons), refuse_reasons=reasons)
            if reasons:
                res["next"] = _t("The apply (dry_run=false) would be refused: {reasons}", reasons=_join(" ", reasons))
        return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_update_calendar(calendar: str, project: Optional[ProjectId] = None, add_holidays: Optional[CalDays] = None,
                       add_work_days: Optional[CalWorkDays] = None, remove_exceptions: Optional[CalDays] = None,
                       work_week: Optional[WorkWeek] = None, hours_per_day: Optional[HoursPer] = None,
                       hours_per_week: Optional[HoursPer] = None, hours_per_month: Optional[HoursPer] = None,
                       hours_per_year: Optional[HoursPer] = None, hours_from_work_week: bool = False,
                       copy_holidays_from: Optional[str] = None, from_year: Optional[Year] = None,
                       to_year: Optional[Year] = None, allow_shared: bool = False, confirm: bool = False) -> dict:
    """Edit one calendar (P6 Enterprise > Calendars > Modify). calendar: its name or clndr_id (p6_list_calendars);
    project= picks that project's calendar when names repeat. add_holidays: non-work dates or ranges {from_date,
    to_date}; add_work_days: [{date or from_date and to_date, shifts ['08:00-12:00', ...], default 08:00-16:00 as
    P6's Work button}]; remove_exceptions: dates back to the work week; work_week: shifts per weekday {'Fri':
    ['08:00-12:00'], 'Sat': []}; hours_per_day / week / month / year (P6 Time Periods; never recomputed unless
    asked: hours_from_work_week sets day = work week hours / work days and week = work week hours);
    copy_holidays_from: another calendar whose holidays in from_year to to_year become non-work days here where
    this calendar works (fixes p6_calendar_check holiday_not_in_project and project_holiday_worked). A global or
    resource calendar needs allow_shared=true; the result lists what uses the calendar (used_by: projects with
    their activities, project calendar and resource assignments, derived calendars) and those projects are stale
    (press F9). Durations are stored in hours, so a new hours per day changes the days P6 shows."""
    if _state.SETTINGS.eppm:
        raise ValueError(_t("Calendar edits are not pushed to the P6 EPPM server: change the calendar in P6 EPPM, "
                            "then pull the project again."))
    with _write_session(confirm) as (con, backup):
        row = _cal_target(con, calendar, project)
        typ = row["clndr_type"]
        users = _cal_users(con, row["clndr_id"])
        acts = sum(u["activities"] for u in users["projects"])
        if typ in SHARED_TYPES and not allow_shared:
            raise ValueError(_t("{name!r} is a {kind} calendar ({projects} projects, {acts} activities, {rsrc} "
                                "resources, {derived} calendars based on it): pass allow_shared=true to change it "
                                "for all of them.", name=row["clndr_name"], kind=_type_label(typ),
                                projects=len(users["projects"]), acts=acts, rsrc=users["resources"],
                                derived=len(users["derived_calendars"])))
        hours = {"day": hours_per_day, "week": hours_per_week, "month": hours_per_month, "year": hours_per_year}
        ed = _cal_edit(con, row, project, add_holidays, add_work_days, remove_exceptions, work_week, hours,
                       hours_from_work_week, copy_holidays_from, from_year, to_year, _now_str(con))
        cal = {"clndr_id": row["clndr_id"], "name": row["clndr_name"], "type": typ, "project": row["cal_project"]}
        used = {**users, "projects": users["projects"][:MAX_ROWS], "projects_total": len(users["projects"])}
        if not ed["plan"]:
            return {"applied": False, "unchanged": True, "calendar": cal, "skipped": ed["skipped"], "used_by": used,
                    "next": _t("Nothing to change in calendar {name!r}.", name=row["clndr_name"])}
        where = _type_label(typ) + (f" {row['cal_project']}" if row["cal_project"] else "")
        plan = [_t("Update calendar {name!r} ({where}): {n} change(s)", name=row["clndr_name"], where=where,
                   n=len(ed["plan"]))] + ed["plan"] + ed["notes"]
        named = [f"{u['project']} ({_t('{n} activities', n=u['activities'])})" for u in users["projects"]]
        plan.append(_t("Used by {n} project(s): {projects}", n=len(named), projects=_join(", ", named[:CAL_USERS_LISTED]))
                    + (_t(" and {n} more", n=len(named) - CAL_USERS_LISTED) if len(named) > CAL_USERS_LISTED else "")
                    if named else _t("No project uses it yet."))
        if users["derived_calendars"]:
            plan.append(_t("Calendars based on it (they inherit its exceptions): {names}",
                           names=_join(", ", users["derived_calendars"][:CAL_USERS_LISTED])))
        if backup:
            plan.append(_t("Backup: {path}", path=backup))
        res = _commit(con, plan, confirm, projects=[u["proj_id"] for u in users["projects"]],
                      log=[{"operation": "update_calendar", "proj_id": row["proj_id"], "table": "CALENDAR",
                            "keys": {"clndr_id": row["clndr_id"], "calendar": row["clndr_name"]},
                            "before": ed["before"], "after": ed["after"], "summary": plan[0]}])
        res.update(calendar=cal, changes=ed["changes"], skipped=ed["skipped"], used_by=used)
        if res.get("applied"):
            res["next"] = _t("Open P6 and press F9 in the projects that use the calendar ({projects}); "
                             "p6_calendar_check shows what is left.",
                             projects=_join(", ", [u["project"] for u in users["projects"][:CAL_USERS_LISTED]])
                             or "-")
        return res


# ----------------------------------------------------------------- steps, notebooks and expenses (4.1.0, plan F7)

def _detail_batch(project: str, items, where, exclude, values, keys, confirm: bool, one, head, after=None) -> dict:
    """Shared body of the step, notebook and expense tools: a _batch (all or nothing) whose items come from items or
    where= / exclude= / set=; after(con, results) -> (plan tail, log entries, extra result keys) runs inside it."""
    with _write_session(confirm) as (con, backup):
        _project_id(con, project)
        items, flt = _where_items(con, project, items, where, exclude, values, keys)
        done: list[dict] = []

        def apply_one(i: int, it) -> dict:
            r = one(con, project, it)
            done.append(r)
            return r

        b = _batch(con, items, apply_one)
        for rep, it in zip(b["items"], items, strict=False):
            rep["item"] = it
        tail, log, extra = after(con, done) if after else ([], [], {})
        b["log"] += log
        res = _batch_commit(con, b, confirm, _where_head(head(len(items)), flt), backup, tail=tail)
        res.update(extra)
        return _with_filter(res, flt)


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_update_steps(project: ProjectId, items: Optional[StepEdits] = None, where: Optional[ActWhere] = None,
                    exclude: Optional[ExcludeCodes] = None, set: Optional[StepSet] = None,
                    confirm: bool = False) -> dict:
    """Add, change or delete activity steps (P6's Steps tab) in one transaction (all or nothing). Item: {task_code,
    step (name; the new name with action add) or proc_id (p6_get_activity steps), action add / update (default) /
    delete, new_name, weight (default 1), pct_complete (0 to 100), completed (true = 100 %), description (plain
    text)}. A new step goes last. When the project computes physical % from steps (P6 option "Activity percent
    complete based on activity steps"), each touched activity's physical % becomes sum(weight x step %) /
    sum(weight), as P6 does. Deletes are hard deletes, as in P6. Steps move no date: no F9 needed. Or where= (the
    p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys without task_code): one item per
    matched activity, at most 500; the dry run lists them (filter)."""
    def after(con, done):
        tasks = {r["_task"][0]: r["_task"][1:] for r in done}
        plan, log = _steps_physical(con, tasks)
        return plan, log, {"physical_pct_changed": len(plan)}
    res = _detail_batch(project, items, where, exclude, set, StepSet.__annotations__, confirm, _step_set,
                        lambda n: _t("Change {n} step(s)", n=n), after)
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the steps (no F9 needed: steps move no date).")
    return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_update_notebooks(project: ProjectId, items: Optional[NoteEdits] = None, where: Optional[ActWhere] = None,
                        exclude: Optional[ExcludeCodes] = None, set: Optional[NoteSet] = None,
                        confirm: bool = False) -> dict:
    """Write, append to or delete activity notebook topics (P6's Notebook tab) in one transaction (all or nothing).
    Item: {task_code, topic (a notebook topic for activities, as in P6 Admin > Admin Categories), text (plain
    text: a blank line starts a paragraph, a line break is kept), action set (default: write, replacing any text) /
    append (new paragraphs after the text) / delete}. The text is stored as P6's notebook HTML. Notebooks move no
    date: no F9 needed. Or where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys
    without task_code): one item per matched activity, at most 500; the dry run lists them (filter)."""
    res = _detail_batch(project, items, where, exclude, set, NoteSet.__annotations__, confirm, _note_set,
                        lambda n: _t("Change {n} notebook topic(s)", n=n))
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the notebooks (no F9 needed).")
    return res


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
def p6_update_expenses(project: ProjectId, items: Optional[ExpenseEdits] = None, where: Optional[ActWhere] = None,
                       exclude: Optional[ExcludeCodes] = None, set: Optional[ExpenseSet] = None,
                       confirm: bool = False) -> dict:
    """Add, change or delete activity expenses (P6's Expenses tab) in one transaction (all or nothing). Item:
    {task_code, expense (name; the new name with action add) or cost_item_id (p6_list_expenses), action add /
    update (default) / delete, new_name, category (cost type), cost_account, budgeted_units, price_per_unit,
    budgeted_cost (two of the three give the third; a cost alone keeps the units, 1 on an add), actual_cost,
    remaining_cost, unit, accrual start / end / uniform (default uniform), auto_compute_actuals (default false),
    vendor, po_number, description (plain text)}. Remaining cost when not given, as P6: on a not started activity it
    follows the budget (budget - actual); on a started activity a budget change leaves it and an actual cost change
    takes it from the at completion cost (or adds to it with the project option "Add Actual to Remaining"). Deletes
    are hard deletes, as in P6. summaries_stale: P6's summary tables are never written (run Summarize in P6). Or
    where= (the p6_query_activities filters), exclude= (Activity IDs) and set= (the item keys without task_code):
    one item per matched activity, at most 500; the dry run lists them (filter)."""
    def after(con, done):
        sums = _summaries_stale(con, [r["_sum"] for r in done])
        return _sum_plan(sums), [], {"summaries_stale": sums}
    res = _detail_batch(project, items, where, exclude, set, ExpenseSet.__annotations__, confirm, _expense_set,
                        lambda n: _t("Change {n} expense(s)", n=n), after)
    if res.get("applied"):
        res["next"] = _t("Open P6 to see the expenses; costs and earned value use them at once (no F9 needed for "
                         "dates).")
    return res
