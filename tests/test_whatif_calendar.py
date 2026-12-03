"""Calendar edits of p6_schedule_whatif on the synthetic project DEMO-A (chain A1000 -> A1010 -> A1020 -> A1030 ->
A1040 -> A1050, Permits A1060 beside it, calendar "Standard 5 day": Monday to Friday 08:00-12:00 and 13:00-17:00,
holiday Monday 2026-04-06). Test SQL adds the global calendar "Seven day" (every day 08:00-12:00 and 13:00-17:00, no
holiday).

By hand: A1020 Procurement ends Friday 2026-04-03 17:00. On the 7-day calendar A1030 Site works (200 h = 25 days of
8 h, kept in hours as P6 does) starts Saturday 4 Apr 08:00 and ends 25 days later on Tuesday 28 Apr 17:00 (instead of
7 Apr to 11 May). A1040 Commissioning (5-day calendar, 10 days) then runs Wednesday 29 Apr to Tuesday 12 May 17:00
and the finish milestone A1050 follows: the project finish moves from Monday 25 May 17:00 to 12 May 17:00, 13
calendar days and 9 working days earlier. Nothing is written."""

import sqlite3

import pytest

CAL7 = ("(0||CalendarData()((0||DaysOfWeek()("
        + "".join(f"(0||{d}()((0||0(s|08:00|f|12:00)())(0||1(s|13:00|f|17:00)())))" for d in range(1, 8))
        + "))(0||Exceptions()())))")


@pytest.fixture
def seven(p6):
    con = sqlite3.connect(p6.db)
    con.execute("INSERT INTO CALENDAR (clndr_id, clndr_name, clndr_type, day_hr_cnt, week_hr_cnt, clndr_data) "
                "VALUES (90, 'Seven day', 'CA_Base', 8, 56, ?)", (CAL7.encode("utf-8"),))
    con.commit()
    con.close()
    return p6


def whatif(p6, edits, **kw):
    return p6.call("p6_schedule_whatif", project="DEMO-A", edits=edits, **kw)


@pytest.mark.parametrize("compare_to", ["engine", "current"])
def test_calendar_edit_computed_by_hand(seven, compare_to):
    before = seven.hash()
    w = whatif(seven, [{"op": "calendar", "task_code": "A1030", "calendar": "seven DAY"}], compare_to=compare_to)
    assert seven.hash() == before
    assert w["edits"] == ["A1030: calendar Standard 5 day -> Seven day"]
    assert w["project_finish"] == {"before": "2026-05-25 17:00:00", "after": "2026-05-12 17:00:00", "delta_cd": -13.0,
                                   "delta_wd": -9.0, "finish_activity": "A1050"}
    rows = {r["task_code"]: r for r in w["rows"]}
    assert (rows["A1030"]["early_start_after"], rows["A1030"]["early_finish_after"]) == (
        "2026-04-04 08:00:00", "2026-04-28 17:00:00")
    assert (rows["A1040"]["early_start_after"], rows["A1040"]["early_finish_after"]) == (
        "2026-04-29 08:00:00", "2026-05-12 17:00:00")
    assert "fragnet" not in w  # the calendars are read, but no fragnet block without add_activity
    assert w["assumptions"]["flag_count"] == 0 and w["assumptions"]["dcma"] is not None


def test_calendar_edit_back_and_with_other_edits(seven):
    there = whatif(seven, [{"op": "calendar", "task_code": "A1030", "calendar": "Seven day"},
                           {"op": "calendar", "task_code": "A1030", "calendar": "Standard 5 day"}], compare_to="engine")
    assert there["project_finish"]["delta_cd"] == 0.0 and there["rows"] == []
    both = whatif(seven, [{"op": "calendar", "task_code": "A1030", "calendar": "Seven day"},
                          {"op": "duration", "task_code": "A1030", "remaining_days": 30}], compare_to="engine")
    # 30 days of the 7-day calendar from Saturday 4 Apr: Sunday 3 May 17:00; A1040 then 4 to 15 May
    assert both["project_finish"]["after"] == "2026-05-15 17:00:00"
    done = whatif(seven, [{"op": "calendar", "task_code": "A1000", "calendar": "Seven day"}], compare_to="engine")
    assert done["edits"] == ["A1000: calendar Standard 5 day -> Seven day (completed: no effect on its dates)"]
    assert done["project_finish"]["delta_cd"] == 0.0


def test_calendar_edit_refusals(seven):
    def refused(edit) -> str:
        with pytest.raises(ValueError) as e:
            whatif(seven, [edit])
        return str(e.value)
    assert "calendar 'Nope' not found" in refused({"op": "calendar", "task_code": "A1030", "calendar": "Nope"})
    assert "give the name" in refused({"op": "calendar", "task_code": "A1030"})
    msg = refused({"op": "calendar", "task_code": "X9", "calendar": "Seven day"})
    assert "Activity X9 not found" in msg and "fragnet" not in msg
    assert "op must be one of" in refused({"op": "calendars", "task_code": "A1030"})
