"""p6_leveling_check and the 'leveled' cause of p6_cpm_validate (plan 4.0 F11). Synthetic database: DEMO-A, A1020
Procurement (16 Mar to 3 Apr) -> A1030 Site works (7 Apr to 11 May, holiday 6 Apr) -> A1040 Commissioning (12 to 25
May) -> A1050 finish milestone, FS without lag. The tests assign a crew to A1030 and A1040 and write the dates P6 25.12
leaves after leveling (private samples): with "Preserve scheduled early and late dates" only the remaining early
dates move; without it the early dates move. Here leveling holds A1030 back 5 working days (start 14 Apr), which pushes
A1040 to 19 May to 1 Jun and the finish milestone to 1 Jun 17:00."""

import sqlite3

from conftest import fingerprint

LEVELED = {104: ("2026-04-14 08:00:00", "2026-05-18 17:00:00"), 105: ("2026-05-19 08:00:00", "2026-06-01 17:00:00"),
           106: ("2026-06-01 17:00:00", "2026-06-01 17:00:00")}


def crew(p6, preserve: bool = True, priority: str = "PT_Normal") -> None:
    """A crew on A1030 and A1040, remaining early dates as P6 stores them (= early dates), then the leveled dates:
    in the remaining early dates (preserve) or in the early dates themselves."""
    con = sqlite3.connect(p6.db)
    con.execute("INSERT INTO RSRC (rsrc_id, rsrc_short_name, rsrc_name, rsrc_type) VALUES (301, 'CREW', 'Crew', "
                "'RT_Labor')")
    for aid, tid in ((401, 104), (402, 105)):
        con.execute("INSERT INTO TASKRSRC (taskrsrc_id, task_id, proj_id, rsrc_id, rsrc_type, target_qty, remain_qty) "
                    "VALUES (?, ?, 2, 301, 'RT_Labor', 8, 8)", (aid, tid))
    con.execute("UPDATE TASK SET restart_date = early_start_date, reend_date = early_end_date WHERE proj_id = 2 AND "
                "status_code <> 'TK_Complete'")
    con.execute("UPDATE TASK SET priority_type = ? WHERE task_id = 104", (priority,))
    cols = ("restart_date", "reend_date") if preserve else ("early_start_date", "early_end_date")
    for tid, (s, f) in LEVELED.items():
        con.execute(f"UPDATE TASK SET {cols[0]} = ?, {cols[1]} = ? WHERE task_id = ?", (s, f, tid))
        if not preserve:
            con.execute("UPDATE TASK SET restart_date = ?, reend_date = ? WHERE task_id = ?", (s, f, tid))
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def check(p6, **kw):
    return p6.call("p6_leveling_check", project="DEMO-A", **kw)


def test_not_leveled(p6):
    res = check(p6)
    assert res["leveled"] is False and res["mode"] is None and res["rows"] == [] and res["finish"] is None
    assert res["counts"]["moved"] == 0 and res["counts"]["open_by_priority"] == {"normal": 6}


def test_leveled_with_early_dates_preserved(p6):
    crew(p6, preserve=True, priority="PT_Top")
    res = check(p6)
    assert res["leveled"] is True and res["mode"] == "remaining_dates"
    assert res["counts"]["moved"] == 3 and res["counts"]["own_delay"] == 1
    assert res["finish"] == {"unleveled": "2026-05-25 17:00:00", "leveled": "2026-06-01 17:00:00", "delta_cd": 7.0,
                             "delta_wd": 5.0}
    rows = {r["task_code"]: r for r in res["rows"]}
    a = rows["A1030"]
    assert (a["delay_d"], a["own_delay_d"], a["leveling_priority"], a["resources"]) == (5.0, 5.0, "top", ["CREW"])
    assert (a["unleveled_start"], a["leveled_start"]) == ("2026-04-07 08:00:00", "2026-04-14 08:00:00")
    assert (rows["A1040"]["delay_d"], rows["A1040"]["own_delay_d"]) == (5.0, 0.0)  # inherited through the link
    assert rows["A1040"]["beyond_late_finish_d"] == 5.0  # late finish 25 May
    assert res["counts"]["open_by_priority"] == {"normal": 5, "top": 1}
    # the early dates are untouched: the engine still matches the stored F9
    val = p6.call("p6_cpm_validate", project="DEMO-A")
    assert val["match_rate"] == 1.0 and val["cause_counts"]["leveled"] == 0


def test_leveled_without_preserving_early_dates(p6):
    crew(p6, preserve=False)
    res = check(p6)
    assert res["leveled"] is True and res["mode"] == "early_dates"
    assert res["counts"]["moved"] == 3 and res["counts"]["own_delay"] == 1
    assert res["finish"]["unleveled"] == "2026-05-25 17:00:00" and res["finish"]["leveled"] == "2026-06-01 17:00:00"
    a = next(r for r in res["rows"] if r["task_code"] == "A1030")
    assert (a["delay_d"], a["own_delay_d"]) == (5.0, 5.0)
    # p6_cpm_validate explains every difference as leveling: A1030's own delay, inherited by its successors
    val = p6.call("p6_cpm_validate", project="DEMO-A")
    assert val["cause_counts"]["leveled"] == val["counts"]["open_mismatched"] > 0
    rows = {r["task_code"]: r for r in val["rows"]}
    assert rows["A1030"]["cause_class"] == "leveled" and rows["A1030"]["inherited_from"] is None
    assert "resource leveling" in rows["A1030"]["probable_cause"]
    assert rows["A1040"]["inherited_from"]["task_code"] == "A1030"


def test_delay_without_resources_is_not_leveling(p6):
    """An activity that starts later than its logic allows but has no resource: not a leveling delay."""
    con = sqlite3.connect(p6.db)
    con.execute("UPDATE TASK SET early_start_date = '2026-03-09 08:00:00', early_end_date = '2026-03-13 17:00:00' "
                "WHERE task_id = 107")
    con.commit()
    con.close()
    res = check(p6)
    assert res["leveled"] is False
    val = p6.call("p6_cpm_validate", project="DEMO-A")
    assert val["cause_counts"]["leveled"] == 0
