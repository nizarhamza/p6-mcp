"""Export tools: the dashboard (Excel or Word), the look-ahead (Excel), Markdown reports (Word)."""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta
from typing import Optional, get_args

from p6mcp.core import state as _state
from p6mcp.core.constants import LA_AUTO_DAYS, LA_DAY_GRID_MAX, LA_EXPORT_CAP
from p6mcp.registry import (
    ActivityIds, BaselineDates, CodeTypeNames, DateTimeStr, HtmlWeight, LaGrid, NonNegDays, Period, ProjectId, _tool,
    TrendProjects, WindowWeeks,
)
from p6mcp.core.db import (_act_view, _alive, _all_rows, _baseline_pid, _cols, _connect, _db_dt, _parse_dt,
                          _project_id)
from p6mcp.core.calendar import _calendars
from p6mcp.core.editlog import _schedule_state
from p6mcp.core.wbs_codes import _wbs_tree
from p6mcp.core.analysis import HC_UNSCORED
from p6mcp.core.reporting import _la_query, _trend, _trend_series
from p6mcp.core.xer import _export_target
from p6mcp.core.dashboard import (
    DASH_ACT_CAP, _dash_book, _dash_brand, DASH_MILESTONES_MAX, _dash_read, DASH_WBS_ROWS, _la_book, _openpyxl,
)
from p6mcp.core.htmldash.extract import (EPOCH as EPOCH_HTML, ExtractError as _HtmlError,
                                         build_dataset as _html_dataset)
from p6mcp.core.htmldash.render import render as _html_render
from p6mcp.core.word import REPORT_MAX_CHARS, _dash_docx, _docx, _report_doc, _save_docx, _template_bytes
from p6mcp.tools.read import p6_critical_path
from p6mcp.tools.analysis import p6_health_check
from p6mcp.tools.reporting import p6_progress_curve, p6_project_summary, _trend_names
from p6mcp.messages import _t


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_export_dashboard(project: ProjectId, path: str, baseline: Optional[ProjectId] = None,
                        baseline_dates: BaselineDates = "planned", milestones: Optional[ActivityIds] = None,
                        near_critical_days: NonNegDays = 10, period: Period = "month",
                        prepared_by: Optional[str] = None, revision: Optional[str] = None,
                        company: Optional[str] = None, colors: Optional[str] = None,
                        trend: Optional[TrendProjects] = None, template: Optional[str] = None,
                        overwrite: bool = False) -> dict:
    """Write a project controls dashboard to path: Excel (.xlsx) or Word (.docx), in an existing folder; an existing
    file only with overwrite=True; the database is never written. Excel sheets: Dashboard (one A3 page of cards and
    charts), Schedule Overview, Critical Path (float paths of the last F9, else total float up to
    near_critical_days), Reports (DCMA 14, definitions). Word: an A4 report of the same cards, native charts,
    milestones, critical and delayed activities, float paths, DCMA 14 and notes; template= a .docx/.dotx whose styles,
    headers and footers are used. Status: Critical (project definition), Delayed (over near_critical_days working
    days after the baseline), At risk, On track. Reschedule in P6 first. baseline= Project ID (default the project
    baseline); baseline_dates 'planned' or 'current'. milestones= Activity IDs (at most 30). trend= earlier updates
    add a Trend part. Result: cards, dcma_failed, trend."""
    if baseline_dates not in get_args(BaselineDates):
        raise ValueError(_t("baseline_dates must be one of {choices}", choices=list(get_args(BaselineDates))))
    if period not in get_args(Period):
        raise ValueError(_t("period must be one of {periods}", periods=list(get_args(Period))))
    near = float(near_critical_days)
    if not math.isfinite(near) or near < 0:
        raise ValueError(_t("near_critical_days must be 0 or more"))
    codes = None
    if milestones is not None:
        codes = list(dict.fromkeys(str(c).strip() for c in ([milestones] if isinstance(milestones, str) else milestones)))
        if not codes or not all(codes):
            raise ValueError(_t("milestones must list Activity IDs"))
        if len(codes) > DASH_MILESTONES_MAX:
            raise ValueError(_t("milestones: at most {n} Activity IDs", n=DASH_MILESTONES_MAX))
    texts = {k: (str(v).strip() or None) if v is not None else None
             for k, v in (("prepared_by", prepared_by), ("revision", revision))}
    for k, v in texts.items():
        if v and len(v) > 100:
            raise ValueError(_t("{k}: at most 100 characters", k=k))
    brand = _dash_brand(company, colors)
    series = None
    if trend is not None:
        names = _trend_names(trend, None)
        series = _trend_series(names + ([] if project in names else [project]))
        if series[-1]["project"] != project:
            raise ValueError(_t("trend=: {project} must be the latest update by data date; the latest is {latest} "
                                "({data_date})",
                                project=project, latest=series[-1]['project'], data_date=series[-1]['data_date']))
    word = isinstance(path, str) and path.lower().endswith(".docx")
    if not word and not (isinstance(path, str) and path.lower().endswith(".xlsx")):
        raise ValueError(_t("Export path must end with .xlsx (Excel) or .docx (Word): {path!r}", path=path))
    if template is not None and not word:
        raise ValueError(_t("template= is for a Word dashboard: give a path ending with .docx"))
    path = _export_target(path, ".docx" if word else ".xlsx")
    if os.path.exists(path) and not overwrite:
        raise ValueError(_t("{path} already exists: pass overwrite=True to replace it, or choose another path.",
                            path=path))
    _openpyxl()  # the Word dashboard's charts carry their data as a workbook too
    if word:
        _docx()
        if template:
            _template_bytes(template)  # refused before any work
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")  # project, WBS, activities and milestones from one snapshot
    try:
        bid = _baseline_pid(con, pid, baseline)
        rd = _dash_read(con, pid, bid, codes, baseline_dates)
        name = con.execute("SELECT wbs_name FROM PROJWBS WHERE proj_id = ? AND proj_node_flag = 'Y'"
                           + _alive(con, "PROJWBS"), (pid,)).fetchone()
    finally:
        con.rollback()
    warnings: list[str] = [_t("Working days: {note}.", note=n) for n in rd["wd_notes"]]
    if rd["rows_cut"]:
        warnings.append(_t("More than {n} WBS nodes: the first {n} are shown.", n=DASH_WBS_ROWS))
    if rd["ms_note"]:
        warnings.append(rd["ms_note"])
    if len(rd["acts"]) > DASH_ACT_CAP:
        warnings.append(_t("{n:,} activities: the Schedule Overview shows the first {cap:,}.",
                           n=len(rd['acts']), cap=DASH_ACT_CAP))
    summary = p6_project_summary(project, baseline)
    curve, curve_error = None, None
    for measure in ("units", "cost"):
        try:
            curve = p6_progress_curve(project, period=period, baseline=baseline, measure=measure)
            break
        except ValueError as e:
            curve_error = str(e)
    if curve is None:
        warnings.append(_t("S-curve not drawn: {error}", error=curve_error))
    elif curve["measure"]["kind"] == "cost":
        warnings.append(_t("No planned units on labor or nonlabor assignments: the S-curve uses cost."))
    crit = {r["task_code"] for r in _all_rows(p6_critical_path, 10 ** 7, project=project, fields=["task_code"])[1]}
    hc = p6_health_check(project, baseline=baseline, baseline_dates=baseline_dates, save_snapshot=False)
    state = hc["schedule_state"]
    seen = {(rd["project"]["last_recalc_date"], rd["project"]["last_schedule_date"]),
            (summary["dates"]["data_date"], summary["dates"]["last_schedule_run"]),
            (state["data_date"], state["last_schedule_date"])}
    tr = None
    if series:  # every update of the series, the exported project last
        tr = _trend(series, baseline, codes, "matched", near, True, range(len(series)))
        seen.add((tr["rows"][-1]["data_date"], tr["rows"][-1]["last_schedule_date"]))
        warnings += [_t("Trend: {note}", note=n) for n in tr["notes"]]
        warnings += [_t("Trend: {project} was changed by this server after its last F9: its values are those of that "
                        "F9.", project=u["project"]) for u in tr["rows"] if u["stale"]]
    if len(seen) > 1:
        raise ValueError(_t("The schedule of {project} changed during the export (data date or last F9): run it again.",
                            project=project))
    source = (", ".join(os.path.basename(f) for f in _state.SETTINGS.xer_files) if _state.SETTINGS.xer_files  # XER-only mode
              else os.path.basename(_state.DB_PATH))
    data = {"project": project, "name": name and name[0], "db": source, "now": datetime.now(),
            "rd": rd, "summary": summary, "curve": curve, "curve_error": curve_error, "crit": crit, "hc": hc,
            "state": state, "near": near, "baseline_dates": baseline_dates, "baseline_arg": baseline,
            "warnings": warnings, "brand": brand, **texts, **({"trend": tr} if tr else {})}
    if word:
        doc, counts, cards = _dash_docx(data, template)
        _save_docx(doc, path)
        return {"path": path, "format": "docx", "project": project, "data_date": rd["project"]["last_recalc_date"],
                "baseline": rd["baseline"] and rd["baseline"]["proj_short_name"], "sections": counts,
                "counts": {"wbs": len(rd["rows"]), "activities": len(rd["acts"]), "milestones": len(rd["milestones"]),
                           "critical": len(crit)},
                "cards": cards, "dcma_failed": [k for k, c in hc["checks"].items()
                                                if c.get("pass") is False and k not in HC_UNSCORED],
                **({"trend": {"updates": len(tr["rows"]), "projects": [u["project"] for u in tr["rows"]]}} if tr else {}),
                "warnings": warnings, "schedule_state": state,
                "note": _t("Values of the last F9 in P6. A4 portrait Word document with native charts (Edit Data in "
                           "Word); the full activity list is in the Excel dashboard (.xlsx).")}
    wb, counts, cards = _dash_book(data)
    tmp = path + ".tmp"
    try:  # written beside the target, then swapped in: a failed export leaves the old file intact
        wb.save(tmp)
        os.replace(tmp, path)
    except PermissionError as e:
        raise ValueError(_t("Cannot write {path}: close it in Excel, then export again ({strerror})",
                            path=path, strerror=e.strerror)) from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return {"path": path, "format": "xlsx", "project": project, "data_date": rd["project"]["last_recalc_date"],
            "baseline": rd["baseline"] and rd["baseline"]["proj_short_name"], "sheets": counts,
            "counts": {"wbs": len(rd["rows"]), "activities": len(rd["acts"]), "milestones": len(rd["milestones"]),
                       "critical": len(crit)},
            "cards": cards, "dcma_failed": [k for k, c in hc["checks"].items()
                                            if c.get("pass") is False and k not in HC_UNSCORED],
            **({"trend": {"updates": len(tr["rows"]), "projects": [u["project"] for u in tr["rows"]]}} if tr else {}),
            "warnings": warnings, "schedule_state": state,
            "note": _t("Values of the last F9 in P6. The Dashboard sheet is protected (no password) and prints on one "
                       "A3 landscape page.")}


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_export_lookahead(project: ProjectId, path: str, weeks: WindowWeeks = 3, from_date: Optional[DateTimeStr] = None,
                        grid: LaGrid = "auto", include_in_progress: bool = True, include_completed: bool = False,
                        critical_only: bool = False, wbs_name_contains: Optional[str] = None,
                        code_type: Optional[str] = None, code_value: Optional[str] = None,
                        include_child_codes: bool = True, overwrite: bool = False) -> dict:
    """Write the p6_lookahead window of a project as a printable Excel sheet to path (.xlsx in an existing folder;
    an existing file is refused unless overwrite=True; never writes the database). Same window, activities,
    categories and critical flag as p6_lookahead with weeks= (default 3) and the same filters. The sheet: title
    with project, data date and window; activities grouped by WBS (P6 order, one band per WBS holding listed
    activities) with Activity ID, name, start, finish (actual dates marked A), remaining duration and total float
    in days of each calendar, critical, status; then a grid of the window, days (grid='day', at most 92 days) or
    weeks (grid='week'; 'auto' = days up to 6 weeks), with a bar per activity (critical red, completed gray,
    others blue, milestones as a diamond), non-work days of the project calendar shaded and the data date marked.
    Landscape A3, fit to width, header rows repeated on every page, panes frozen. Result: path, rows written
    (activities, wbs_bands, grid_columns, bars), counts per category (as p6_lookahead), window, warnings."""
    weeks = int(weeks)
    if not 1 <= weeks <= 52:
        raise ValueError(_t("weeks must be 1 to 52"))
    if grid not in get_args(LaGrid):
        raise ValueError(_t("grid must be one of {grids}", grids=list(get_args(LaGrid))))
    days = 7 * weeks
    use = grid if grid != "auto" else "day" if days <= LA_AUTO_DAYS else "week"
    if use == "day" and days > LA_DAY_GRID_MAX:
        raise ValueError(_t("grid='day' covers at most {days} days ({weeks} weeks): use grid='week' or fewer weeks",
                            days=LA_DAY_GRID_MAX, weeks=LA_DAY_GRID_MAX // 7))
    if from_date:
        _parse_dt(from_date, "from_date")
    path = _export_target(path, ".xlsx")
    if os.path.exists(path) and not overwrite:
        raise ValueError(_t("{path} already exists: pass overwrite=True to replace it, or choose another path.",
                            path=path))
    _openpyxl()
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")  # window, activities, counts, WBS tree and calendar from one snapshot
    try:
        la = _la_query(con, pid, project, days, from_date, include_in_progress, include_completed, wbs_name_contains,
                       code_type, code_value, include_child_codes, critical_only)
        rows = con.execute(f"{la['sql']}\nLIMIT {LA_EXPORT_CAP + 1}", la["args"]).fetchall()
        counts = la["counts"]()
        tree = _wbs_tree(con, pid)
        pcols = _cols(con, "PROJECT")
        prj = con.execute("SELECT " + ", ".join(c if c in pcols else f"NULL AS {c}" for c in ("clndr_id", "last_schedule_date"))
                          + " FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone()
        cal = _calendars(con).get(prj["clndr_id"]) if prj["clndr_id"] is not None else None
        state = _schedule_state(con, pid)
    finally:
        con.rollback()
    warnings: list[str] = []
    cut = len(rows) > LA_EXPORT_CAP
    if cut:
        rows = rows[:LA_EXPORT_CAP]
        warnings.append(_t("More than {cap:,} activities: the first {cap:,} in look-ahead order are written; narrow "
                           "with wbs_name_contains, code_type / code_value or critical_only.", cap=LA_EXPORT_CAP))
    if cal is None or cal.error:
        warnings.append(_t("The project calendar is missing or unreadable: non-work days are not shaded."))
        cal = None
    if state["stale"]:
        warnings.append(_t("This server changed the schedule after the last F9: open P6 and press F9, then export "
                           "again."))
    order = {n["wbs_id"]: i for i, n in enumerate(tree)}
    node = {n["wbs_id"]: n for n in tree}
    acts = [{**_act_view(r), **la["extra"](r), "wbs_id": r["wbs_id"]} for r in rows]
    nodates = sum(1 for a in acts if not a["fcst_start"] or not a["fcst_finish"])
    if nodates:
        warnings.append(_t("{nodates} activities have no start or finish date: no bar is drawn for them.",
                           nodates=nodates))
    groups: dict = {}
    for a in acts:  # look-ahead order kept inside each WBS
        groups.setdefault(a["wbs_id"] if a["wbs_id"] in order else None, []).append(a)
    bands = [(f"{node[w]['wbs_code']}  {node[w]['wbs_name'] or ''}".rstrip() if w is not None
              else "(not in the WBS tree)", items)
             for w, items in sorted(groups.items(), key=lambda kv: order.get(kv[0], len(order)))]
    name = next((n["wbs_name"] for n in tree if n["depth"] == 0), None)
    source = (", ".join(os.path.basename(f) for f in _state.SETTINGS.xer_files) if _state.SETTINGS.xer_files  # XER-only mode
              else os.path.basename(_state.DB_PATH))
    data = {"project": project, "name": name, "db": source, "frm": la["frm"], "to": la["to"], "days": days,
            "weeks": la["weeks"], "grid": use, "cal": cal, "data_date": la["data_date"],
            "last_schedule_date": prj["last_schedule_date"], "groups": bands}
    wb, written = _la_book(data)
    if written["data_date_column"] is None:
        warnings.append(_t("The data date is outside the window: no data date line."))
    tmp = path + ".tmp"
    try:  # written beside the target, then swapped in: a failed export leaves the old file intact
        wb.save(tmp)
        os.replace(tmp, path)
    except PermissionError as e:
        raise ValueError(_t("Cannot write {path}: close it in Excel, then export again ({strerror})",
                            path=path, strerror=e.strerror)) from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    res = {"path": path, "project": project, "data_date": la["data_date"], "window": la["window"],
           "weeks": la["weeks"], "grid": use, "rows": written, "counts": counts, "truncated": cut,
           "critical_definition": la["critical_definition"], "warnings": warnings, "schedule_state": state,
           "note": _t("Values of the last F9 in P6. One sheet, landscape A3 fit to width, header rows repeated.")}
    if la["code_filter"]:
        res["code_filter"] = la["code_filter"]
    return res


def _html_headline(d: dict) -> dict:
    """Headline figures of a dashboard dataset, as the page shows them."""
    t, p = d["totals"], d["project"]

    def pct(a: float, b: float) -> Optional[float]:
        return round(100 * a / b, 1) if b else None

    head = {"planned_pct": pct(t["pv"], t["bl_budget"]), "earned_pct": pct(t["earned"], t["budget"]),
            "spi": round(t["earned"] / t["pv"], 2) if t["pv"] else None,
            "finish_variance_wd": p["slip_wd"], "must_finish_variance_wd": p["must_wd"]}
    day = {k: (EPOCH_HTML + timedelta(days=p[k])).strftime("%Y-%m-%d") if p[k] is not None else None
           for k in ("dd", "finish", "bl_finish", "must_finish")}
    head.update(data_date=day["dd"], forecast_finish=day["finish"], baseline_finish=day["bl_finish"],
                must_finish=day["must_finish"])
    if d["cost"]:
        f = d["cost"]["fields"]
        tot = {k: sum(a[f.index(k)] for a in d["cost"]["acts"] if a) for k in ("bac", "ev", "ac", "rem")}
        head["cost"] = {"currency": d["cost"]["currency"], "bac": round(tot["bac"], 2),
                        "cpi": round(tot["ev"] / tot["ac"], 2) if tot["ac"] else None,
                        "eac": round(tot["ac"] + tot["rem"], 2)}
    return head


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_export_html_dashboard(project: ProjectId, path: str, baseline: Optional[ProjectId] = None,
                             weight: HtmlWeight = "auto", codes: Optional[CodeTypeNames] = None,
                             near_critical_days: NonNegDays = 10, overwrite: bool = False) -> dict:
    """Write an interactive performance dashboard of a project to path (.html, in an existing folder; an existing
    file only with overwrite=True); the database is never written. One self-contained page that opens offline in
    any browser: overview, S-curves, schedule, WBS, activity codes, cost and labor, resources, critical path and
    relationships, light and dark themes, printable. baseline= Project ID (default the project baseline). weight:
    auto (budgeted units, else cost), units, cost, duration, equal or resource:<Resource ID>. codes= activity code
    type names to show (default every type assigned). Reschedule in P6 first. Result: headline figures, notes."""
    near = float(near_critical_days)
    if not math.isfinite(near) or near < 0:
        raise ValueError(_t("near_critical_days must be 0 or more"))
    names = None
    if codes is not None:
        names = list(dict.fromkeys(str(c).strip() for c in ([codes] if isinstance(codes, str) else codes)))
        if not names or not all(names):
            raise ValueError(_t("codes must list activity code type names"))
    if not (isinstance(path, str) and path.lower().endswith((".html", ".htm"))):
        raise ValueError(_t("Export path must end with .html: {path!r}", path=path))
    path = _export_target(path, os.path.splitext(path)[1].lower())
    if os.path.exists(path) and not overwrite:
        raise ValueError(_t("{path} already exists: pass overwrite=True to replace it, or choose another path.",
                            path=path))
    xer = bool(_state.SETTINGS.xer_files)  # XER-only mode
    source = (", ".join(os.path.basename(f) for f in _state.SETTINGS.xer_files) if xer
              else os.path.basename(_state.DB_PATH))
    con = _connect()
    pid = _project_id(con, project)
    con.execute("BEGIN")  # every figure of the page from one snapshot
    try:
        try:
            data = _html_dataset(con, project, baseline, weight, names, near, source=source,
                                 source_kind="xer" if xer else "sqlite")
        except _HtmlError as e:
            raise ValueError(str(e)) from None
        state = _schedule_state(con, pid)
    finally:
        con.rollback()
    text = _html_render(data)
    tmp = path + ".tmp"
    try:  # written beside the target, then swapped in: a failed export leaves the old file intact
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except PermissionError as e:
        raise ValueError(_t("Cannot write {path}: close it, then export again ({strerror})",
                            path=path, strerror=e.strerror)) from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    warnings = []
    if state.get("stale"):
        warnings.append(_t("{project} was changed by this server after its last F9: the page shows the values of "
                           "that F9.", project=project))
    return {"path": path, "format": "html", "size_bytes": len(text.encode("utf-8")), "project": project,
            "baseline": data["baseline"] and data["baseline"]["id"],
            "weight": data["meta"]["weight"]["label"],
            "counts": {"activities": len(data["acts"]), "wbs": len(data["wbs"]), "relationships": len(data["links"]),
                       "code_types": len(data["codes"]), "resources": len(data["rsrc"] or [])},
            "headline": _html_headline(data), "notes": data["meta"]["notes"], "warnings": warnings,
            "schedule_state": state,
            "note": _t("Values of the last F9 in P6. The page needs no server or internet connection: open it in a "
                       "browser, or share the file.")}


@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_export_report(markdown: str, path: str, title: Optional[str] = None, project: Optional[ProjectId] = None,
                     prepared_by: Optional[str] = None, revision: Optional[str] = None, company: Optional[str] = None,
                     colors: Optional[str] = None, template: Optional[str] = None, overwrite: bool = False) -> dict:
    """Write a report written in Markdown (a skill's report, a review, minutes) as a Word document to path (.docx in an
    existing folder; an existing file only with overwrite=True; the database is never written). Headings, paragraphs,
    bullet and numbered lists, pipe tables (header row in the brand color, repeated on each page), block quotes,
    code, bold, italic and http/https/mailto links. title= the document title (default the first '# ' heading);
    project= adds the project name and data date under it; prepared_by, revision, company and colors
    ('primary,accent' hex) as p6_export_dashboard. A4 portrait with page numbers, or template= a .docx/.dotx whose
    styles, headers and footers are used. Result: path, title, counts of headings, paragraphs, list items, tables."""
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError(_t("markdown is empty: pass the report text"))
    if len(markdown) > REPORT_MAX_CHARS:
        raise ValueError(_t("markdown: at most {n:,} characters", n=REPORT_MAX_CHARS))
    texts = {k: (str(v).strip() or None) if v is not None else None
             for k, v in (("title", title), ("prepared_by", prepared_by), ("revision", revision))}
    for k, v in texts.items():
        if v and len(v) > (200 if k == "title" else 100):
            raise ValueError(_t("{k}: at most {n} characters", k=k, n=200 if k == "title" else 100))
    brand = _dash_brand(company, colors)
    path = _export_target(path, ".docx")
    if os.path.exists(path) and not overwrite:
        raise ValueError(_t("{path} already exists: pass overwrite=True to replace it, or choose another path.",
                            path=path))
    _docx()
    if template:
        _template_bytes(template)
    meta: list[str] = []
    state = None
    if project is not None:
        con = _connect()
        try:
            pid = _project_id(con, project)
            prj = con.execute("SELECT last_recalc_date FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone()
            name = con.execute("SELECT wbs_name FROM PROJWBS WHERE proj_id = ? AND proj_node_flag = 'Y'"
                               + _alive(con, "PROJWBS"), (pid,)).fetchone()
            state = _schedule_state(con, pid)
        finally:
            con.close()
        meta.append(f"{project}" + (f" - {name[0]}" if name and name[0] else ""))
        dd = _db_dt(prj[0]) if prj else None
        meta.append(f"Data date {dd:%d %b %Y %H:%M}" if dd else "No data date")
    meta += [x for x in (texts["prepared_by"] and f"Prepared by {texts['prepared_by']}",
                         texts["revision"] and f"Revision {texts['revision']}",
                         f"Generated {datetime.now():%d %b %Y %H:%M}") if x]
    doc, counts, doc_title = _report_doc(markdown, texts["title"], meta, brand, template)
    _save_docx(doc, path)
    out = {"path": path, "format": "docx", "title": doc_title, "project": project, "counts": counts,
           "note": _t("A4 portrait Word document (or the template's page setup); edit it in Word.")}
    if state is not None:
        out["schedule_state"] = state
    return out
