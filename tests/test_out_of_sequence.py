"""p6_out_of_sequence (3.8.0): out-of-sequence links with fix proposals and the effect of the three P6 options,
read only, on the synthetic project DEMO-A: A1000 (completed) -> A1010 Detailed design (in progress since 2 Feb,
10 days left) -> A1020 Procurement (15 d) -> A1030 Site works (25 d) -> A1040 Commissioning (10 d) -> A1050 finish
milestone, A1060 Permits (5 d, 20 days of float) from A1000 to A1030; calendar Monday to Friday 08:00-12:00 and
13:00-17:00 with a holiday on Monday 6 Apr; data date Monday 2 Mar 2026; retained logic.

Case FS: A1020 started on 23 Feb while A1010 is not finished. By hand:
- the link allows A1020 to start after A1010's finish (13 Mar 17:00), on 16 Mar 08:00: 15 working days after 23 Feb
  (out of sequence by 15 d);
- retained logic: A1020's 15 days wait for A1010: 16 Mar to 3 Apr, the project finish stays 25 May;
- progress override: A1020 ignores A1010 and runs 2 to 20 Mar, A1030 then 23 Mar to 27 Apr (25 days, 6 Apr off),
  A1040 28 Apr to 11 May: the finish moves 14 calendar days (10 working days) earlier; A1010 loses its successor
  (the link is dropped backward too) and its late finish is the project finish, 11 May: 40 days of float (16 Mar
  to 11 May); Permits keeps 10 days (6 Mar to 20 Mar);
- actual dates: dates as retained logic, but A1010 must finish before A1020's actual start: late finish 20 Feb
  17:00, float -15 days;
- proposals: record A1010's finish at the latest 20 Feb 17:00; FS to SS with lag 15 d (2 Feb to 23 Feb); delete the
  link (A1020's only predecessor). The SS link with 15 d lag from A1010's actual start loses the 20 working days
  elapsed to the data date, so what-if gives the progress override finish, 11 May.

Case SS: a new link A1020 -> A1060 SS lag 2 d, A1060 started on 25 Feb while A1020 has not started. By hand:
- the link allows A1060 to start 2 days after A1020's early start (16 Mar): 18 Mar 08:00, 15 working days after
  25 Feb;
- retained logic: A1060's 5 days wait: 18 to 24 Mar; its late finish is A1030's late start, 3 Apr 17:00: 8 days
  of float (25 Mar to 3 Apr);
- progress override: A1060 runs 2 to 6 Mar, 20 days of float; A1020 keeps 0;
- actual dates: A1020's late start is bounded by A1060's actual start less 2 days, 23 Feb: -15 days of float;
- proposals: record A1020's start at the latest 23 Feb 08:00; SS to FF (lag kept); remove the 2 d lag; delete.
Nothing is written."""

import sqlite3

import pytest

OVERRIDE = ("(0||(sched_calendar_on_relationship_lag|rcal_Predecessor|sched_retained_logic|N|"
            "sched_progress_override|Y|sched_lag_early_start_flag|Y|sched_float_type|FT_TotFloat)())")


def write(p6, *statements: str) -> None:
    con = sqlite3.connect(p6.db)
    try:
        for q in statements:
            con.execute(q)
        con.commit()
    finally:
        con.close()


FS_CASE = "UPDATE TASK SET status_code = 'TK_Active', act_start_date = '2026-02-23 08:00:00' WHERE task_id = 103"
SS_CASE = ("UPDATE TASK SET status_code = 'TK_Active', act_start_date = '2026-02-25 08:00:00' WHERE task_id = 107",
           "INSERT INTO TASKPRED (task_pred_id, task_id, pred_task_id, proj_id, pred_proj_id, pred_type, lag_hr_cnt) "
           "VALUES (208, 107, 103, 2, 2, 'PR_SS', 16)")


def oos(p6, **kw):
    return p6.call("p6_out_of_sequence", project="DEMO-A", **kw)


def test_nothing_out_of_sequence(p6):
    res = oos(p6)
    assert (res["total"], res["rows"], res["next_offset"], res["modes"], res["engine"]) == (0, [], None, [], None)
    assert res["counts"] == {"FS": 0, "FS_lead": 0, "SS": 0, "FF": 0, "SF": 0} and res["successors"] == 0
    assert res["logic_option"]["current"] == "retained_logic"
    assert res["note"] == "No out-of-sequence link: nothing to propose."


def test_fs_out_of_sequence_by_hand(p6):
    write(p6, FS_CASE)
    before = p6.hash()
    res = oos(p6)
    assert p6.hash() == before
    assert res["total"] == 1 and res["counts"]["FS"] == 1 and res["successors"] == 1
    pc = p6.call("p6_progress_check", project="DEMO-A")
    assert {k: v["links"] for k, v in pc["out_of_sequence"].items()} == res["counts"]
    (row,) = res["rows"]
    assert {k: row[k] for k in ("kind", "task_pred_id", "predecessor", "predecessor_status", "predecessor_actual_start",
                                "predecessor_actual_finish", "successor", "successor_status", "successor_actual_start",
                                "rel_type", "lag_d", "link_allows", "out_of_sequence_d")} == {
        "kind": "FS", "task_pred_id": 202, "predecessor": "A1010", "predecessor_status": "TK_Active",
        "predecessor_actual_start": "2026-02-02 08:00:00", "predecessor_actual_finish": None, "successor": "A1020",
        "successor_status": "TK_Active", "successor_actual_start": "2026-02-23 08:00:00", "rel_type": "FS",
        "lag_d": 0.0, "link_allows": "2026-03-16 08:00:00", "out_of_sequence_d": 15.0}
    assert row["effect"] == {
        "retained_logic": {"successor_finish": "2026-04-03 17:00:00", "successor_float_d": 0.0,
                           "predecessor_float_d": 0.0},
        "progress_override": {"successor_finish": "2026-03-20 17:00:00", "successor_float_d": 0.0,
                              "predecessor_float_d": 40.0},
        "actual_dates": {"successor_finish": "2026-04-03 17:00:00", "successor_float_d": 0.0,
                         "predecessor_float_d": -15.0}}
    modes = {m["mode"]: m for m in res["modes"]}
    assert list(modes) == ["retained_logic", "progress_override", "actual_dates"]
    assert [(m["current"], m["project_finish"], m["delta_cd"], m["delta_wd"]) for m in res["modes"]] == [
        (True, "2026-05-25 17:00:00", 0.0, 0.0), (False, "2026-05-11 17:00:00", -14.0, -10.0),
        (False, "2026-05-25 17:00:00", 0.0, 0.0)]
    # critical (total float <= 0): A1010 to A1050 under retained logic; A1010 leaves under progress override
    assert [(m["critical"], m["negative_float"], m["float_changed"]) for m in res["modes"]] == [
        (5, 0, 0), (4, 0, 2), (5, 1, 1)]
    assert modes["retained_logic"]["proposal"] is None
    assert modes["progress_override"]["proposal"] == {
        "fix": "schedule_option", "tool": "p6_set_schedule_options",
        "text": "Schedule the project with progress override (P6 Tools > Schedule > Options, or this call), then "
                "press F9 in P6.",
        "arguments": {"project": "DEMO-A", "options": {"sched_retained_logic": "N", "sched_progress_override": "Y"}}}
    assert modes["actual_dates"]["proposal"]["arguments"]["options"] == {"sched_retained_logic": "N",
                                                                        "sched_progress_override": "N"}
    rec, typ, dele = row["proposals"]
    assert (rec["fix"], rec["tool"], rec["whatif"]) == ("record_predecessor_progress", "p6_update_activities", None)
    assert rec["arguments"] == {"project": "DEMO-A", "items": [{"task_code": "A1010",
                                                                "actual_finish": "2026-02-20 17:00:00"}]}
    assert "record its actual finish" in rec["text"]
    item = {"predecessor_code": "A1010", "successor_code": "A1020", "current_type": "FS", "rel_type": "SS",
            "lag_days": 15.0}
    assert (typ["fix"], typ["tool"], typ["arguments"]) == ("change_type", "p6_update_relationships",
                                                           {"project": "DEMO-A", "items": [item]})
    assert typ["whatif"] == [{"op": "update_link", **item}]
    assert (dele["fix"], dele["tool"], dele["arguments"]) == ("delete_link", "p6_delete_relationships",
                                                             {"project": "DEMO-A", "ids": [202]})
    assert "only predecessor of A1020" in dele["text"]
    assert res["engine"]["trusted"] is True and res["data_date"] == "2026-03-02 08:00:00"
    assert "not of that link alone" in res["method"]
    # one fix alone, measured with the what-if edits it carries: the SS lag is used up by the data date
    for prop in (typ, dele):
        w = p6.call("p6_schedule_whatif", project="DEMO-A", edits=prop["whatif"], compare_to="engine", dcma=False)
        assert w["project_finish"]["after"] == "2026-05-11 17:00:00" and w["project_finish"]["delta_wd"] == -10.0
    assert p6.hash() == before


def test_ss_out_of_sequence_with_lag_by_hand(p6):
    write(p6, *SS_CASE)
    res = oos(p6)
    assert res["total"] == 1 and res["counts"]["SS"] == 1
    (row,) = res["rows"]
    assert (row["kind"], row["predecessor"], row["predecessor_status"], row["successor"], row["lag_d"],
            row["link_allows"], row["out_of_sequence_d"]) == ("SS", "A1020", "TK_NotStart", "A1060", 2.0,
                                                              "2026-03-18 08:00:00", 15.0)
    assert row["effect"] == {
        "retained_logic": {"successor_finish": "2026-03-24 17:00:00", "successor_float_d": 8.0,
                           "predecessor_float_d": 0.0},
        "progress_override": {"successor_finish": "2026-03-06 17:00:00", "successor_float_d": 20.0,
                              "predecessor_float_d": 0.0},
        "actual_dates": {"successor_finish": "2026-03-24 17:00:00", "successor_float_d": 8.0,
                         "predecessor_float_d": -15.0}}
    assert [m["delta_cd"] for m in res["modes"]] == [0.0, 0.0, 0.0]
    assert [p["fix"] for p in row["proposals"]] == ["record_predecessor_progress", "change_type", "relax_lag",
                                                    "delete_link"]
    rec, typ, lag, dele = row["proposals"]
    assert rec["arguments"]["items"] == [{"task_code": "A1020", "actual_start": "2026-02-23 08:00:00"}]
    ends = {"predecessor_code": "A1020", "successor_code": "A1060", "current_type": "SS"}
    assert typ["arguments"]["items"] == [{**ends, "rel_type": "FF", "lag_days": 2.0}]
    assert lag["arguments"]["items"] == [{**ends, "lag_days": 0}] and lag["whatif"] == [{"op": "update_link",
                                                                                         **ends, "lag_days": 0}]
    assert "only predecessor" not in dele["text"]  # A1060 keeps A1000
    # the relaxed lag measured alone: A1060 then runs 16 to 20 Mar
    w = p6.call("p6_schedule_whatif", project="DEMO-A", edits=lag["whatif"], compare_to="engine", dcma=False)
    assert {r["task_code"]: r["early_finish_after"] for r in w["rows"]}["A1060"] == "2026-03-20 17:00:00"


def test_rows_by_float_paging_and_current_option(p6):
    """SS case plus A1040 started on 27 Feb while A1030 has not started (FS, A1040 has no float). Under progress
    override A1040 runs 2 to 13 Mar and A1030, without successor backward, ends the project on 11 May; retained
    logic keeps 25 May: 14 calendar days (10 working days) later."""
    write(p6, *SS_CASE, "UPDATE TASK SET status_code = 'TK_Active', act_start_date = '2026-02-27 08:00:00' "
                        "WHERE task_id = 105")
    res = oos(p6)
    assert [(r["successor"], r["kind"]) for r in res["rows"]] == [("A1040", "FS"), ("A1060", "SS")]  # 0 d, then 8 d
    page = oos(p6, offset=1, limit=1)
    assert (page["total"], page["returned"], page["next_offset"]) == (2, 1, None)
    assert page["rows"][0]["successor"] == "A1060" and page["rows"][0]["proposals"]
    first = oos(p6, limit=1)
    assert first["next_offset"] == 1 and first["rows"][0]["successor"] == "A1040"
    write(p6, f"UPDATE PROJPROP SET prop_value = '{OVERRIDE}' WHERE proj_id = 2 AND prop_name = 'scheduling'")
    res = oos(p6)
    assert res["logic_option"]["current"] == "progress_override"
    cur = [m for m in res["modes"] if m["current"]]
    assert [m["mode"] for m in cur] == ["progress_override"] and cur[0]["proposal"] is None
    ret = next(m for m in res["modes"] if m["mode"] == "retained_logic")
    assert (ret["delta_cd"], ret["delta_wd"]) == (14.0, 10.0)  # from the override finish, 11 May, back to 25 May
    assert ret["proposal"]["arguments"]["options"] == {"sched_retained_logic": "Y", "sched_progress_override": "N"}
    with pytest.raises(ValueError):
        oos(p6, offset=-1)


def test_ff_completed_successor_needs_both_actual_dates(p6):
    """A1060 completed 23 to 27 Feb with a new link A1020 -> A1060 FF, A1020 not started: the link allows A1060 to
    finish with A1020, 3 Apr 17:00, 25 working days after 27 Feb 17:00. Recording A1020's progress needs both dates:
    finish at the latest 27 Feb 17:00, start 15 working days earlier, 9 Feb 08:00. No link type fits (A1020 has not
    started) and there is no lag."""
    write(p6, "UPDATE TASK SET status_code = 'TK_Complete', act_start_date = '2026-02-23 08:00:00', "
              "act_end_date = '2026-02-27 17:00:00', remain_drtn_hr_cnt = 0 WHERE task_id = 107",
          "INSERT INTO TASKPRED (task_pred_id, task_id, pred_task_id, proj_id, pred_proj_id, pred_type, lag_hr_cnt) "
          "VALUES (208, 107, 103, 2, 2, 'PR_FF', 0)")
    res = oos(p6)
    assert res["counts"]["FF"] == 1 and res["total"] == 1
    (row,) = res["rows"]
    assert (row["kind"], row["successor_status"], row["successor_actual_finish"], row["link_allows"],
            row["out_of_sequence_d"]) == ("FF", "TK_Complete", "2026-02-27 17:00:00", "2026-04-03 17:00:00", 25.0)
    assert all(e["successor_float_d"] is None for e in row["effect"].values())  # completed: no float
    assert [p["fix"] for p in row["proposals"]] == ["record_predecessor_progress", "delete_link"]
    assert row["proposals"][0]["arguments"]["items"] == [{"task_code": "A1020", "actual_start": "2026-02-09 08:00:00",
                                                          "actual_finish": "2026-02-27 17:00:00"}]
    assert "its actual start and finish" in row["proposals"][0]["text"]
