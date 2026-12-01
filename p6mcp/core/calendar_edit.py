"""Calendar edits (plan F6, p6_update_calendar): exceptions, work week, hours per period and holidays copied from
another calendar. CLNDR_DATA is written as P6 25.12 saves an edited calendar: a UTF-8 BLOB laid out by _p6_pretty,
exceptions sorted by date and numbered from 0, a non-work day without shifts. Hours per period are written only
when asked (P6 does not recompute them when the work week changes)."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from typing import Any, Mapping, Optional, Sequence

from p6mcp.core.calendar import CAL_EPOCH, WEEKDAYS, _calendar, _cal_parse
from p6mcp.core.db import _alive, _cols, _parse_dt, _project_id, _stamp_cols, _update
from p6mcp.core.props import _blob_text, _p6_dump, _p6_find, _p6_pretty, _p6_tree
from p6mcp.core.reporting import _holidays
from p6mcp.messages import _join, _t

CAL_RANGE_DAYS = 366  # one from_date / to_date range at most
CAL_EDIT_DAYS = 1000  # dates one call may change at most
CAL_COPY_YEARS = 10  # copy_holidays_from: years at most
CAL_USERS_LISTED = 20  # projects named in the plan
WORK_DEFAULT = ((480, 960),)  # P6's Work button on a day: 08:00 to 16:00
HOURS = {"day": ("day_hr_cnt", 24.0), "week": ("week_hr_cnt", 168.0), "month": ("month_hr_cnt", 744.0),
         "year": ("year_hr_cnt", 8784.0)}
SHARED_TYPES = ("CA_Base", "CA_Rsrc")
_SHIFT = re.compile(r"\s*(\d{1,2}):(\d\d)\s*-\s*(\d{1,2}):(\d\d)\s*\Z")


def _type_label(typ: Optional[str]) -> str:
    return {"CA_Base": _t("global"), "CA_Project": _t("project"), "CA_Rsrc": _t("resource")}.get(typ or "", typ or "?")


def _period(k: str) -> str:
    return {"day": _t("day"), "week": _t("week"), "month": _t("month"), "year": _t("year")}[k]


# ----------------------------------------------------------------- arguments

def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _shift_list(v: Any, field: str) -> tuple:
    """['08:00-12:00', '13:00-17:00'] -> ((480, 720), (780, 1020)); [] = no work. 24:00 ends a day."""
    if isinstance(v, str) or not isinstance(v, (list, tuple)):
        raise ValueError(_t("{field}: a list of shifts such as ['08:00-12:00', '13:00-17:00'] ([] for no work)",
                            field=field))
    out = []
    for s in v:
        m = _SHIFT.match(str(s))
        if not m:
            raise ValueError(_t("{field}: {value!r} is not a shift 'HH:MM-HH:MM'", field=field, value=s))
        a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
        if int(m[2]) > 59 or int(m[4]) > 59 or a >= 1440 or b > 1440 or b <= a:
            raise ValueError(_t("{field}: {value!r} is not a shift 'HH:MM-HH:MM' within one day (end after start, "
                                "24:00 at most)", field=field, value=s))
        out.append((a, b))
    out.sort()
    for (_, f), (s, _) in zip(out, out[1:], strict=False):
        if s < f:
            raise ValueError(_t("{field}: shifts overlap", field=field))
    return tuple(out)


def _day(v: Any, field: str) -> date:
    dt, has_time = _parse_dt(v, field)
    if has_time:
        raise ValueError(_t("{field}: a date 'YYYY-MM-DD' without time (not {value!r})", field=field, value=v))
    return dt.date()


def _days_of(v: Any, field: str) -> list[date]:
    """A date 'YYYY-MM-DD' or {from_date, to_date} (both included) -> the dates."""
    if isinstance(v, Mapping):
        bad = set(v) - {"from_date", "to_date", "shifts"}
        if bad or "from_date" not in v or "to_date" not in v:
            raise ValueError(_t("{field}: a date 'YYYY-MM-DD' or {{from_date, to_date}}", field=field))
        a, b = _day(v["from_date"], field), _day(v["to_date"], field)
        if b < a:
            raise ValueError(_t("{field}: to_date is before from_date", field=field))
        if (b - a).days + 1 > CAL_RANGE_DAYS:
            raise ValueError(_t("{field}: a range covers {days} days at most", field=field, days=CAL_RANGE_DAYS))
        return [a + timedelta(days=i) for i in range((b - a).days + 1)]
    return [_day(v, field)]


def _date_list(v: Optional[Sequence], field: str) -> list[date]:
    if v is None:
        return []
    if isinstance(v, (str, Mapping)):
        v = [v]
    out: list[date] = []
    for x in v:
        out += _days_of(x, field)
    return out


def _ranges(days) -> list[tuple[date, date]]:
    """Sorted dates -> runs of consecutive days."""
    out: list[list[date]] = []
    for d in sorted(days):
        if out and d - out[-1][1] == timedelta(days=1):
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def _ranges_txt(days) -> str:
    return ", ".join(a.isoformat() if a == b else _t("{first} to {last} ({n} days)", first=a, last=b,
                                                     n=(b - a).days + 1) for a, b in _ranges(days))


def _shifts_txt(sh: tuple) -> str:
    return ", ".join(f"{_hhmm(s)}-{_hhmm(f)}" for s, f in sh) or _t("no work")


# ----------------------------------------------------------------- the calendar and its users

def _cal_rows(con, where: str, args: tuple) -> list[sqlite3.Row]:
    return con.execute("SELECT c.*, p.proj_short_name AS cal_project FROM CALENDAR c LEFT JOIN PROJECT p ON "
                       "p.proj_id = c.proj_id WHERE " + where + _alive(con, "CALENDAR", "c")
                       + " ORDER BY c.clndr_id", args).fetchall()


def _cal_target(con, calendar: Any, project: Optional[str], field: str = "calendar") -> sqlite3.Row:
    """A calendar by clndr_id or by name; project= scopes the project calendars to that project (its own calendar
    wins over a global or resource calendar of the same name)."""
    v = str(calendar).strip() if calendar is not None else ""
    if not v:
        raise ValueError(_t("{field}: a calendar name or clndr_id (p6_list_calendars)", field=field))
    pid = _project_id(con, project) if project else None
    if v.isdigit():
        rows = _cal_rows(con, "c.clndr_id = ?", (int(v),))
        if not rows:
            raise ValueError(_t("Calendar not found: {clndr_id}", clndr_id=v))
        return rows[0]
    rows = _cal_rows(con, "c.clndr_name = ?", (v,)) or _cal_rows(con, "lower(c.clndr_name) = lower(?)", (v,))
    if pid is not None:
        rows = [r for r in rows if r["proj_id"] in (None, pid)]
        own = [r for r in rows if r["proj_id"] == pid]
        rows = own or rows
    if not rows:
        raise ValueError(_t("Calendar {calendar!r} not found{scope} (p6_list_calendars lists them)", calendar=v,
                            scope=_t(" for project {project}", project=project) if project else ""))
    if len(rows) > 1:
        raise ValueError(_t("Calendar name {calendar!r} is used {n} times ({which}): give project= or the clndr_id",
                            calendar=v, n=len(rows), which=_join(", ", [
                                f"{r['clndr_id']} {_type_label(r['clndr_type'])}"
                                + (f" {r['cal_project']}" if r["cal_project"] else "") for r in rows])))
    return rows[0]


def _cal_users(con, cid: int) -> dict:
    """What uses calendar cid, directly or through the calendars based on it: projects (activities, project
    calendar, assignments of resources on it; baselines counted apart), resources and derived calendars."""
    ids, derived = [cid], []
    i = 0
    while i < len(ids) and len(ids) < 500:
        for (k, n) in con.execute("SELECT clndr_id, clndr_name FROM CALENDAR WHERE base_clndr_id = ?"
                                  + _alive(con, "CALENDAR"), (ids[i],)).fetchall():
            if k not in ids:
                ids.append(k)
                derived.append(n)
        i += 1
    q = ",".join(str(int(k)) for k in ids)
    pc = _cols(con, "PROJECT")
    base = "p.orig_proj_id IS NOT NULL" if "orig_proj_id" in pc else "0"
    eps = " AND COALESCE(p.project_flag, 'Y') = 'Y'" if "project_flag" in pc else ""
    per: dict[int, dict] = {}

    def at(pid: int, name: str, bl: bool) -> dict:
        return per.setdefault(pid, {"project": name, "proj_id": pid, "baseline": bool(bl), "activities": 0,
                                    "project_calendar": False, "resource_assignments": 0})
    for pid, name, bl, n in con.execute(
            f"SELECT t.proj_id, p.proj_short_name, {base}, COUNT(*) FROM TASK t JOIN PROJECT p ON p.proj_id = t.proj_id "
            f"WHERE t.clndr_id IN ({q})" + _alive(con, "TASK", "t") + _alive(con, "PROJECT", "p")
            + " GROUP BY t.proj_id"):
        at(pid, name, bl)["activities"] = n
    for pid, name, bl in con.execute(f"SELECT p.proj_id, p.proj_short_name, {base} FROM PROJECT p WHERE p.clndr_id IN "
                                     f"({q})" + eps + _alive(con, "PROJECT", "p")):
        at(pid, name, bl)["project_calendar"] = True
    rsrc = con.execute(f"SELECT COUNT(*) FROM RSRC WHERE clndr_id IN ({q})" + _alive(con, "RSRC")).fetchone()[0] \
        if "clndr_id" in _cols(con, "RSRC") else 0
    if rsrc:
        for pid, name, bl, n in con.execute(
                f"SELECT a.proj_id, p.proj_short_name, {base}, COUNT(*) FROM TASKRSRC a JOIN RSRC r ON "
                f"r.rsrc_id = a.rsrc_id JOIN PROJECT p ON p.proj_id = a.proj_id WHERE r.clndr_id IN ({q})"
                + _alive(con, "TASKRSRC", "a") + _alive(con, "PROJECT", "p") + " GROUP BY a.proj_id"):
            at(pid, name, bl)["resource_assignments"] = n
    rows = sorted(per.values(), key=lambda r: (r["baseline"], -r["activities"], r["project"] or ""))
    return {"projects": [r for r in rows if not r["baseline"]], "baselines": sum(1 for r in rows if r["baseline"]),
            "resources": rsrc, "derived_calendars": derived}


# ----------------------------------------------------------------- the edit

def _week_nodes(tree: dict, week: tuple) -> dict:
    """The DaysOfWeek node (created from week, P6 day '1' = Sunday, when missing)."""
    node = _p6_find(tree, "DaysOfWeek")
    if node is None:
        node = {"name": "DaysOfWeek", "attrs": {}, "num": "0", "kids": []}
        tree["kids"].insert(0, node)
    have = {k["name"]: k for k in node["kids"]}
    node["kids"] = [have.get(str(n)) or _day_node(str(n), week[(n + 5) % 7]) for n in range(1, 8)]
    return node


def _shift_nodes(sh: tuple) -> list[dict]:
    return [{"name": str(i), "attrs": {"s": _hhmm(s), "f": _hhmm(f % 1440)}, "num": "0", "kids": []}
            for i, (s, f) in enumerate(sh)]


def _day_node(name: str, sh: tuple) -> dict:
    return {"name": name, "attrs": {}, "num": "0", "kids": _shift_nodes(sh)}


def _cal_edit(con, row: sqlite3.Row, project: Optional[str], add_holidays, add_work_days, remove_exceptions,
              work_week: Optional[Mapping], hours: Mapping[str, Optional[float]], hours_from_work_week: bool,
              copy_from: Optional[str], from_year: Optional[int], to_year: Optional[int], now: str) -> dict:
    """Apply the edits to calendar row in the transaction. Returns {plan (one line per change), notes, changes,
    skipped, before, after}; plan is empty when nothing changes."""
    cid, name = row["clndr_id"], row["clndr_name"]
    text = _blob_text(row["clndr_data"])
    try:
        tree = _p6_tree(text, strict=True) if text.strip() else {"name": "CalendarData", "attrs": {}, "num": "0",
                                                                 "kids": []}
        week0, exc0 = _cal_parse(text) if text.strip() else (None, ())
    except ValueError as e:
        raise ValueError(_t("Calendar {name!r} cannot be read ({e}): it is not changed.", name=name, e=e)) from None
    if tree["name"] != "CalendarData":
        raise ValueError(_t("Calendar {name!r} cannot be read (no CalendarData node): it is not changed.", name=name))
    full = _calendar(con, cid)  # base calendar merged: inherited exceptions, a resource calendar's week
    own = dict(exc0)
    inherited = {d: full.exc[d] for d in full.inherited}
    week = list(week0 if week0 is not None else full.week)
    changes: dict[str, Any] = {}
    skipped: list[str] = []
    plan: list[str] = []
    notes: list[str] = []  # plan lines that are not changes

    def works(d: date) -> tuple:
        return own[d] if d in own else inherited[d] if d in inherited else week[d.weekday()]

    # 1. work week
    if work_week:
        bad = [k for k in work_week if k not in WEEKDAYS]
        if bad:
            raise ValueError(_t("work_week: days are {days}, not {bad}", days=list(WEEKDAYS), bad=bad))
        ww = {}
        for k, v in work_week.items():
            sh = _shift_list(v, f"work_week.{k}")
            i = WEEKDAYS.index(k)
            if sh != week[i]:
                ww[k] = [_shifts_txt(week[i]), _shifts_txt(sh)]
                plan.append(_t("Work week {day}: {old} -> {new}", day=k, old=ww[k][0], new=ww[k][1]))
                week[i] = sh
        if ww:
            changes["work_week"] = ww
        if not any(week):
            raise ValueError(_t("work_week: the work week would have no working day"))
    # 2. to 4. exception dates
    rem = _date_list(remove_exceptions, "remove_exceptions")
    hol = _date_list(add_holidays, "add_holidays")
    wd: list[tuple[date, tuple]] = []
    for x in ([add_work_days] if isinstance(add_work_days, (str, Mapping)) else add_work_days or []):
        sh = _shift_list(x["shifts"], "add_work_days.shifts") if isinstance(x, Mapping) and "shifts" in x \
            else WORK_DEFAULT
        if not sh:
            raise ValueError(_t("add_work_days: shifts [] is a holiday (use add_holidays)"))
        if isinstance(x, Mapping) and "date" in x:
            if set(x) - {"date", "shifts"}:
                raise ValueError(_t("add_work_days: {{date or from_date and to_date, shifts}}"))
            wd += [(_day(x["date"], "add_work_days"), sh)]
        else:
            wd += [(d, sh) for d in _days_of({k: v for k, v in x.items() if k != "shifts"} if isinstance(x, Mapping)
                                             else x, "add_work_days")]
    seen: dict[date, str] = {}
    for field, ds in (("remove_exceptions", rem), ("add_holidays", hol), ("add_work_days", [d for d, _ in wd])):
        for d in ds:
            if d in seen:
                raise ValueError(_t("{date} is given twice ({a} and {b})", date=d, a=seen[d], b=field))
            seen[d] = field
    if len(seen) > CAL_EDIT_DAYS:
        raise ValueError(_t("At most {n} dates per call", n=CAL_EDIT_DAYS))
    removed, gone_inh, not_exc = [], [], []
    for d in rem:
        if d in own:
            del own[d]
            removed.append(d)
        elif d in inherited:
            gone_inh.append(d)
        else:
            not_exc.append(d)
    if gone_inh:
        skipped.append(_t("remove_exceptions: {dates} come from the base calendar (edit that calendar)",
                          dates=_ranges_txt(gone_inh)))
    if not_exc:
        skipped.append(_t("remove_exceptions: {dates} are not exceptions", dates=_ranges_txt(not_exc)))
    if removed:
        changes["exceptions_removed"] = [d.isoformat() for d in removed]
        plan.append(_t("Exceptions removed (back to the work week): {dates}", dates=_ranges_txt(removed)))
    added, already = [], []
    for d in hol:
        if works(d):
            own[d] = ()
            added.append(d)
        else:
            already.append(d)
    if already:
        skipped.append(_t("add_holidays: {dates} are non-work days already", dates=_ranges_txt(already)))
    if added:
        changes["holidays_added"] = [d.isoformat() for d in added]
        plan.append(_t("Holidays added: {dates}", dates=_ranges_txt(added)))
    by_shift: dict[tuple, list[date]] = {}
    same = []
    for d, sh in wd:
        if works(d) == sh:
            same.append(d)
        else:
            own[d] = sh
            by_shift.setdefault(sh, []).append(d)
    if same:
        skipped.append(_t("add_work_days: {dates} work those hours already", dates=_ranges_txt(same)))
    if by_shift:
        changes["work_days_added"] = [{"date": d.isoformat(), "shifts": _shifts_txt(sh).split(", ")}
                                      for sh, ds in by_shift.items() for d in ds]
        for sh, ds in by_shift.items():
            plan.append(_t("Work days {shifts}: {dates}", shifts=_shifts_txt(sh), dates=_ranges_txt(ds)))
    # 5. holidays copied from another calendar
    src_info = None
    if copy_from is not None:
        if from_year is None:
            raise ValueError(_t("copy_holidays_from needs from_year (and to_year, default from_year)"))
        y0, y1 = int(from_year), int(to_year if to_year is not None else from_year)
        if y1 < y0:
            raise ValueError(_t("to_year is before from_year"))
        if y1 - y0 + 1 > CAL_COPY_YEARS:
            raise ValueError(_t("at most {years} years (from_year to to_year)", years=CAL_COPY_YEARS))
        src = _cal_target(con, copy_from, project, "copy_holidays_from")
        if src["clndr_id"] == cid:
            raise ValueError(_t("copy_holidays_from is the calendar itself"))
        scal = _calendar(con, src["clndr_id"])
        if scal.error:
            raise ValueError(_t("Calendar {name!r} cannot be read ({e})", name=src["clndr_name"], e=scal.error))
        hs = _holidays(scal, y0, y1)
        new = [d for d in hs if works(d) and d not in seen]
        for d in new:
            own[d] = ()
        src_info = {"calendar": src["clndr_name"], "clndr_id": src["clndr_id"], "from_year": y0, "to_year": y1,
                    "holidays": len(hs), "copied": [d.isoformat() for d in new]}
        changes["holidays_copied"] = src_info
        if new:
            plan.append(_t("Holidays copied from {source!r} ({first} to {last}): {dates}", source=src["clndr_name"],
                           first=y0, last=y1, dates=_ranges_txt(new)))
        else:
            skipped.append(_t("copy_holidays_from: the {n} holidays of {source!r} in {first} to {last} are non-work "
                              "days here already", n=len(hs), source=src["clndr_name"], first=y0, last=y1))
    # 6. hours per period
    hrs = {}
    if hours_from_work_week:
        given = [k for k in ("day", "week") if hours.get(k) is not None]
        if given:
            raise ValueError(_t("hours_from_work_week sets hours per day and per week: do not also give {given}",
                                given=", ".join(f"hours_per_{k}" for k in given)))
        week_h = sum(f - s for sh in week for s, f in sh) / 60
        n = sum(1 for sh in week if sh)
        hours = {**hours, "day": round(week_h / n, 4), "week": round(week_h, 4)}
    cols = _cols(con, "CALENDAR")
    for k, (col, top) in HOURS.items():
        v = hours.get(k)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) <= top:
            raise ValueError(_t("hours_per_{period} must be more than 0 and {top:g} at most", period=k, top=top))
        if col not in cols:
            raise ValueError(_t("This database has no {col} column", col=col))
        old = row[col]
        if old is None or abs(float(old) - float(v)) > 1e-9:
            hrs[col] = float(v)
            plan.append(_t("Hours per {period}: {old} -> {new:g}", period=_period(k),
                           old="-" if old is None else f"{float(old):g}", new=float(v)))
    if hrs:
        changes["hours"] = {c: [row[c], v] for c, v in hrs.items()}
        if "day_hr_cnt" in hrs:
            notes.append(_t("Durations are stored in hours: P6 shows them in days of {new:g} h from now on.",
                           new=hrs["day_hr_cnt"]))
    if not plan:
        return {"plan": [], "notes": [], "changes": changes, "skipped": skipped, "copied": src_info}
    # rewrite CLNDR_DATA as P6 does
    if "work_week" in changes:
        days = _week_nodes(tree, tuple(week))
        for n in range(1, 8):
            days["kids"][n - 1]["kids"] = _shift_nodes(week[(n + 5) % 7])
    if own != dict(exc0):
        node = _p6_find(tree, "Exceptions")
        if node is None:
            node = {"name": "Exceptions", "attrs": {}, "num": "0", "kids": []}
            tree["kids"].append(node)
        orig, kept = dict(exc0), {}
        for k in node["kids"]:  # an unchanged exception keeps its node (P6 renumbers it)
            d = CAL_EPOCH + timedelta(days=int(float(k["attrs"]["d"])))
            if d in own and own[d] == orig.get(d):
                kept[d] = k
        node["kids"] = []
        for i, d in enumerate(sorted(own)):
            k = kept.get(d) or {"name": "", "attrs": {"d": str((d - CAL_EPOCH).days)}, "num": "0",
                                "kids": _shift_nodes(own[d])}
            k["name"] = str(i)
            node["kids"].append(k)
    upd: dict[str, Any] = {**hrs}
    if "work_week" in changes or own != dict(exc0):
        data = _p6_pretty(tree)
        _cal_parse(data)  # P6 must read it back
        upd["clndr_data"] = data.encode("utf-8")
    if "last_chng_date" in cols:
        upd["last_chng_date"] = now[:10] + now[10:11] + "00:00:00"
    upd.update(_stamp_cols(con, "CALENDAR", now, create=False))
    _update(con, "CALENDAR", {"clndr_id": cid}, upd)
    before = {"clndr_data": _p6_dump(_p6_tree(text)) if text.strip() else None,
              **{c: row[c] for c in hrs}}
    return {"plan": plan, "notes": notes, "changes": changes, "skipped": skipped, "copied": src_info,
            "before": before,
            "after": {"changes": changes}}
