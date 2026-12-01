"""p6_update_calendar (plan 4.0 F6): exceptions, work week, hours per period and holidays copied from another
calendar. Synthetic database: DEMO-A uses the global calendar 1 "Standard 5 day" (Monday to Friday 08:00-12:00 and
13:00-17:00, holiday 2026-04-06); the tests add a project calendar of DEMO-A, a resource calendar and the hours
columns. The expected CLNDR_DATA follows what P6 25.12 wrote for Enterprise > Calendars > Modify on the private test
database: a UTF-8 BLOB laid out with CRLF and two spaces per level, exceptions sorted by date and renumbered."""

import json
import sqlite3
from datetime import date

import pytest

from conftest import fingerprint

EPOCH = date(1899, 12, 30)
EIGHT = (("08:00", "12:00"), ("13:00", "17:00"))


def serial(d: date) -> int:
    return (d - EPOCH).days


def compact(week, exc) -> str:
    """clndr_data as stored before P6 rewrites it (no line breaks): week {P6 day: shifts}, exc [(date, shifts)]."""
    days = "(0||DaysOfWeek()(" + "".join(
        f"(0||{n}()(" + "".join(f"(0||{i}(s|{s}|f|{f})())" for i, (s, f) in enumerate(week.get(n, ()))) + "))"
        for n in range(1, 8)) + "))"
    ex = "".join(f"(0||{i}(d|{serial(d)})(" + "".join(f"(0||{j}(s|{s}|f|{f})())" for j, (s, f) in enumerate(sh))
                 + "))" for i, (d, sh) in enumerate(exc))
    return f"(0||CalendarData()({days}(0||VIEW(ShowTotal|Y)())(0||Exceptions()({ex}))))"


WEEK = {n: EIGHT for n in range(2, 7)}
HOLS = [date(2027, 1, 1), date(2027, 3, 29), date(2027, 5, 6)]


def enrich(p6) -> None:
    con = sqlite3.connect(p6.db)
    for col, typ in (("month_hr_cnt", "REAL"), ("year_hr_cnt", "REAL"), ("last_chng_date", "TEXT")):
        con.execute(f"ALTER TABLE CALENDAR ADD COLUMN {col} {typ}")
    con.execute("INSERT INTO CALENDAR (clndr_id, clndr_name, clndr_type, proj_id, day_hr_cnt, week_hr_cnt, "
                "month_hr_cnt, year_hr_cnt, last_chng_date, clndr_data) VALUES (20, 'Site 5 day', 'CA_Project', 2, 8, "
                "40, 172, 2000, '2026-01-15 00:00:00', ?)", (compact(WEEK, [(d, ()) for d in HOLS]),))
    con.execute("INSERT INTO CALENDAR (clndr_id, clndr_name, clndr_type, base_clndr_id, day_hr_cnt, week_hr_cnt, "
                "clndr_data) VALUES (21, 'Crew', 'CA_Rsrc', 1, 8, 40, '(0||CalendarData()((0||Exceptions()())))')")
    con.execute("INSERT INTO RSRC (rsrc_id, rsrc_short_name, rsrc_name, rsrc_type, clndr_id) VALUES "
                "(301, 'CREW', 'Crew', 'RT_Labor', 21)")
    con.execute("INSERT INTO TASKRSRC (taskrsrc_id, task_id, proj_id, rsrc_id, rsrc_type, target_qty, remain_qty) "
                "VALUES (401, 104, 2, 301, 'RT_Labor', 8, 8)")
    con.execute("UPDATE TASK SET clndr_id = 20 WHERE task_id IN (101, 102)")
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def cal(p6, cid):
    con = sqlite3.connect(p6.db)
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM CALENDAR WHERE clndr_id = ?", (cid,)).fetchone())
    finally:
        con.close()


def test_edit_matches_p6_bytes(p6):
    """The P6 sample: a new holiday, a working Saturday, a holiday back to standard, Friday 10:00-14:00, 7.5 h/day."""
    enrich(p6)
    kw = dict(calendar="Site 5 day", project="DEMO-A", add_holidays=["2027-03-15"],
              add_work_days=[{"date": "2027-03-20"}], remove_exceptions=["2027-03-29"],
              work_week={"Fri": ["10:00-14:00"]}, hours_per_day=7.5)
    before = p6.hash()
    dry = p6.call("p6_update_calendar", **kw)
    assert dry["dry_run"] and p6.hash() == before
    assert dry["would_do"][0] == "Update calendar 'Site 5 day' (project DEMO-A): 5 change(s)"
    assert "Holidays added: 2027-03-15" in dry["would_do"]
    assert "Work days 08:00-16:00: 2027-03-20" in dry["would_do"]
    res = p6.apply("p6_update_calendar", **kw)
    assert res["applied"] is True and res["stale_projects"] == ["DEMO-A"], res
    r = cal(p6, 20)
    shifts = "\r\n      (0||0(s|08:00|f|12:00)())\r\n      (0||1(s|13:00|f|17:00)())))"
    days = "".join(f"\r\n    (0||{n}()({shifts}" for n in range(2, 6))
    want = ("(0||CalendarData()(\r\n  (0||DaysOfWeek()(\r\n    (0||1()())" + days
            + "\r\n    (0||6()(\r\n      (0||0(s|10:00|f|14:00)())))\r\n    (0||7()())))"
            + "\r\n  (0||VIEW(ShowTotal|Y)())\r\n  (0||Exceptions()("
            + f"\r\n    (0||0(d|{serial(date(2027, 1, 1))})())"
            + f"\r\n    (0||1(d|{serial(date(2027, 3, 15))})())"
            + f"\r\n    (0||2(d|{serial(date(2027, 3, 20))})(\r\n      (0||0(s|08:00|f|16:00)())))"
            + f"\r\n    (0||3(d|{serial(date(2027, 5, 6))})())))))")
    assert isinstance(r["clndr_data"], bytes) and r["clndr_data"].decode("utf-8") == want
    assert (r["day_hr_cnt"], r["week_hr_cnt"], r["month_hr_cnt"], r["year_hr_cnt"]) == (7.5, 40, 172, 2000)
    assert r["last_chng_date"].endswith(" 00:00:00") and r["last_chng_date"] != "2026-01-15 00:00:00"
    # the calendar reads back as edited
    row = p6.call("p6_list_calendars", name_contains="Site", from_date="2027-03-15", to_date="2027-03-21",
                  include_exceptions=True)["rows"][0]
    assert row["work_week"]["Fri"] == ["10:00-14:00"] and row["hours_per_day"] == 7.5
    assert row["window"]["work_hours"] == 8 * 3 + 4 + 8  # Mon off, Tue to Thu, Fri 4 h, Sat 8 h
    # one edit log entry with the data before
    log = [json.loads(x) for x in open(res["edit_log"]["file"], encoding="utf-8") if x.strip()]
    e = [x for x in log if x["tool"] == "p6_update_calendar"][-1]
    assert e["table"] == "CALENDAR" and e["keys"] == {"clndr_id": 20, "calendar": "Site 5 day"}
    assert e["before"]["clndr_data"].startswith("(0||CalendarData()((0||DaysOfWeek()")
    assert e["before"]["day_hr_cnt"] == 8 and e["stale_projects"] == ["DEMO-A"]


def test_unchanged_and_skipped(p6):
    enrich(p6)
    before = p6.hash()
    res = p6.call("p6_update_calendar", calendar="20", add_holidays=["2027-01-01", "2027-01-02"],
                  remove_exceptions=["2027-02-01"], work_week={"Mon": ["08:00-12:00", "13:00-17:00"]})
    assert res["unchanged"] is True and "dry_run" not in res and p6.hash() == before
    assert res["skipped"] == ["remove_exceptions: 2027-02-01 are not exceptions",
                              "add_holidays: 2027-01-01 to 2027-01-02 (2 days) are non-work days already"]


def test_shared_calendar_needs_allow_shared(p6):
    enrich(p6)
    with pytest.raises(ValueError, match="global calendar .*allow_shared=true"):
        p6.call("p6_update_calendar", calendar="Standard 5 day", add_holidays=["2026-05-01"])
    dry = p6.call("p6_update_calendar", calendar="Standard 5 day", add_holidays=["2026-05-01"], allow_shared=True)
    used = dry["used_by"]
    assert [u["project"] for u in used["projects"]] == ["DEMO-A"]
    (u,) = used["projects"]
    assert u["project_calendar"] is True and u["activities"] == 5  # A1000 and A1010 moved to calendar 20
    assert u["resource_assignments"] == 1 and used["resources"] == 1  # CREW, on Crew, based on calendar 1
    assert used["derived_calendars"] == ["Crew"]
    assert any(line.startswith("Calendars based on it") for line in dry["would_do"])
    res = p6.apply("p6_update_calendar", calendar="Standard 5 day", add_holidays=["2026-05-01"], allow_shared=True)
    assert res["applied"] and res["stale_projects"] == ["DEMO-A"]
    # the resource calendar inherits the new holiday
    crew = p6.call("p6_list_calendars", name_contains="Crew", from_date="2026-05-01", to_date="2026-05-01")["rows"][0]
    assert crew["window"]["work_hours"] == 0


def test_resource_calendar_gets_its_own_week(p6):
    """A resource calendar without DaysOfWeek works its base calendar's week; a work_week edit writes the whole week."""
    enrich(p6)
    res = p6.apply("p6_update_calendar", calendar="Crew", work_week={"Sat": ["08:00-12:00"]}, allow_shared=True)
    assert res["applied"], res
    text = cal(p6, 21)["clndr_data"].decode("utf-8")
    assert text.startswith("(0||CalendarData()(\r\n  (0||DaysOfWeek()(\r\n    (0||1()())\r\n    (0||2()(")
    assert "(0||7()(\r\n      (0||0(s|08:00|f|12:00)())))" in text  # P6 day 7 = Saturday
    row = p6.call("p6_list_calendars", name_contains="Crew")["rows"][0]
    assert row["week_inherited"] is False and row["week_hours"] == 44


def test_remove_inherited_exception_is_skipped(p6):
    enrich(p6)
    res = p6.call("p6_update_calendar", calendar="Crew", remove_exceptions=["2026-04-06"], allow_shared=True)
    assert res["unchanged"] and res["skipped"] == [
        "remove_exceptions: 2026-04-06 come from the base calendar (edit that calendar)"]


def test_copy_holidays_clears_calendar_check(p6):
    enrich(p6)
    found = p6.call("p6_calendar_check", project="DEMO-A", from_year=2026, to_year=2026)
    assert any(f["kind"] == "project_holiday_worked" and f["date"] == "2026-04-06" for f in found["rows"])
    dry = p6.call("p6_update_calendar", calendar="Site 5 day", copy_holidays_from="Standard 5 day", from_year=2026)
    assert dry["changes"]["holidays_copied"]["copied"] == ["2026-04-06"]
    p6.apply("p6_update_calendar", calendar="Site 5 day", copy_holidays_from="Standard 5 day", from_year=2026)
    found = p6.call("p6_calendar_check", project="DEMO-A", from_year=2026, to_year=2026)
    assert not any(f["kind"] == "project_holiday_worked" for f in found["rows"])
    again = p6.call("p6_update_calendar", calendar="Site 5 day", copy_holidays_from="Standard 5 day", from_year=2026)
    assert again["unchanged"] and again["skipped"][0].startswith("copy_holidays_from: the 1 holidays")


def test_hours_from_work_week(p6):
    enrich(p6)
    p6.apply("p6_update_calendar", calendar="20", work_week={"Fri": ["08:00-12:00"]})
    assert cal(p6, 20)["week_hr_cnt"] == 40  # P6 does not recompute the hours
    res = p6.apply("p6_update_calendar", calendar="20", hours_from_work_week=True)
    r = cal(p6, 20)
    assert (r["day_hr_cnt"], r["week_hr_cnt"], r["month_hr_cnt"]) == (7.2, 36, 172)
    assert res["changes"]["hours"] == {"day_hr_cnt": [8.0, 7.2], "week_hr_cnt": [40.0, 36.0]}


@pytest.mark.parametrize("kw, msg", [
    (dict(work_week={"Fri": ["08:00-12:00", "11:00-13:00"]}), "shifts overlap"),
    (dict(work_week={"Fri": ["17:00-08:00"]}), "within one day"),
    (dict(work_week={day: [] for day in ("Mon", "Tue", "Wed", "Thu", "Fri")}), "no working day"),
    (dict(add_holidays=["2027-03-15"], remove_exceptions=["2027-03-15"]), "given twice"),
    (dict(add_holidays=[{"from_date": "2027-01-01", "to_date": "2028-06-01"}]), "366 days at most"),
    (dict(add_holidays=["2027-03-15 08:00"]), "without time"),
    (dict(add_work_days=[{"date": "2027-03-20", "shifts": []}]), "use add_holidays"),
    (dict(hours_per_day=25), "24 at most"),
    (dict(hours_from_work_week=True, hours_per_day=8), "do not also give hours_per_day"),
    (dict(copy_holidays_from="Site 5 day", from_year=2026), "the calendar itself"),
    (dict(copy_holidays_from="Standard 5 day"), "needs from_year"),
])
def test_refusals(p6, kw, msg):
    enrich(p6)
    before = p6.hash()
    with pytest.raises(ValueError, match=msg):
        p6.call("p6_update_calendar", calendar="Site 5 day", **kw)
    assert p6.hash() == before


def test_ambiguous_name(p6):
    enrich(p6)
    con = sqlite3.connect(p6.db)
    con.execute("INSERT INTO CALENDAR (clndr_id, clndr_name, clndr_type, day_hr_cnt, clndr_data) VALUES "
                "(22, 'Site 5 day', 'CA_Base', 8, ?)", (compact(WEEK, []),))
    con.commit()
    con.close()
    with pytest.raises(ValueError, match="used 2 times .*give project= or the clndr_id"):
        p6.call("p6_update_calendar", calendar="Site 5 day", add_holidays=["2027-03-15"])
    dry = p6.call("p6_update_calendar", calendar="Site 5 day", project="DEMO-A", add_holidays=["2027-03-15"])
    assert dry["calendar"]["clndr_id"] == 20  # the project's own calendar wins
