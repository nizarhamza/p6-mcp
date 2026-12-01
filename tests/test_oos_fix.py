"""p6_fix_out_of_sequence (plan 4.0 F9): applies the proposals of p6_out_of_sequence in one transaction, with the
engine's effect. Same synthetic cases as tests/test_out_of_sequence.py (see its docstring for the dates by hand):
FS case, link 202 A1010 -> A1020 with A1020 started on 23 Feb while A1010 runs to 13 Mar; SS case, link 208 A1020 ->
A1060 SS 2 d with A1060 started on 25 Feb before A1020."""

import pytest

from test_out_of_sequence import FS_CASE, SS_CASE, write


def fix(p6, **kw):
    return p6.call("p6_fix_out_of_sequence", project="DEMO-A", **kw)


def link(p6, tpid):
    r = p6.sql("SELECT pred_type, lag_hr_cnt FROM TASKPRED WHERE task_pred_id = ?", tpid)
    return r[0] if r else None


def test_nothing_to_fix(p6):
    res = fix(p6, fix="delete_link")
    assert res["unchanged"] and res["next"] == "No out-of-sequence link in DEMO-A: nothing to fix."


def test_change_type_fs_to_ss_with_effect(p6):
    write(p6, FS_CASE)
    before = p6.hash()
    dry = fix(p6, fixes=[{"task_pred_id": 202, "fix": "change_type"}])
    assert dry["dry_run"] and not dry["would_refuse"] and p6.hash() == before
    assert dry["would_do"][1].startswith("  Link 202 (FS): ") and "FS -> SS" in dry["would_do"][1]
    eff = dry["effect"]
    # the SS 15 d link from A1010's actual start gives the progress override finish: 14 calendar days earlier
    assert eff["project_finish"]["delta_cd"] == -14.0
    assert eff["out_of_sequence_links"] == {"before": 1, "after": 0}
    assert dry["would_do"][-1].startswith("Effect (engine, in memory): project finish ")
    res = p6.apply("p6_fix_out_of_sequence", project="DEMO-A", fixes=[{"task_pred_id": 202, "fix": "change_type"}])
    assert res["applied"] and res["stale_projects"] == ["DEMO-A"], res
    assert link(p6, 202) == ("PR_SS", 120.0)  # 15 d of 8 h
    assert p6.call("p6_out_of_sequence", project="DEMO-A")["total"] == 0


def test_dates_fix_needs_real_dates(p6):
    write(p6, FS_CASE)
    dry = fix(p6, fixes=[{"task_pred_id": 202, "fix": "record_predecessor_progress"}])
    assert dry["would_refuse"] and "give the real actual_finish of A1010" in dry["items"][0]["error"]
    with pytest.raises(ValueError, match="needs the real dates"):
        fix(p6, fix="record_predecessor_progress")
    res = p6.apply("p6_fix_out_of_sequence", project="DEMO-A",
                   fixes=[{"task_pred_id": 202, "fix": "record_predecessor_progress",
                           "actual_finish": "2026-02-20 17:00"}])
    assert res["applied"] and res["effect"]["out_of_sequence_links"] == {"before": 1, "after": 0}, res
    assert p6.sql("SELECT status_code, act_end_date FROM TASK WHERE task_id = 102") == [
        ("TK_Complete", "2026-02-20 17:00:00")]


def test_fix_for_every_link_skips_the_links_it_does_not_fit(p6):
    write(p6, FS_CASE)
    res = fix(p6, fix="relax_lag")  # the FS link has no lag
    assert res["unchanged"] and [s["task_pred_id"] for s in res["skipped"]] == [202]
    assert res["next"] == "Fix relax_lag fits none of the 1 out-of-sequence links of DEMO-A."


def test_fix_for_every_link(p6):
    write(p6, *SS_CASE)
    dry = fix(p6, fix="relax_lag")
    assert dry["skipped"] == [] and [i["task_pred_id"] for i in dry["items"]] == [208]
    assert dry["effect"]["out_of_sequence_links"] == {"before": 1, "after": 1}  # a lag removed leaves the link
    res = p6.apply("p6_fix_out_of_sequence", project="DEMO-A", fix="delete_link")
    assert res["applied"] and res["effect"]["out_of_sequence_links"] == {"before": 1, "after": 0}
    assert link(p6, 208) is None and link(p6, 202) is not None


@pytest.mark.parametrize("kw, msg", [
    (dict(), "not both and not neither"),
    (dict(fix="delete_link", fixes=[{"task_pred_id": 202, "fix": "delete_link"}]), "not both"),
    (dict(fixes=[{"task_pred_id": 999, "fix": "delete_link"}]), "link 999 is not an out-of-sequence link"),
    (dict(fixes=[{"task_pred_id": 202, "fix": "delete_link"}, {"task_pred_id": 202, "fix": "change_type"}]),
     "given twice"),
    (dict(fixes=[{"task_pred_id": 202, "fix": "delete_link", "actual_start": "2026-02-02"}]),
     "go with fix record_predecessor_progress only"),
    (dict(fixes=[{"task_pred_id": 202, "fix": "squash"}]), "fix must be one of"),
])
def test_refusals(p6, kw, msg):
    write(p6, FS_CASE)
    before = p6.hash()
    with pytest.raises(ValueError, match=msg):
        fix(p6, **kw)
    assert p6.hash() == before


def test_link_from_another_project(p6):
    """A predecessor in DEMO-B (B100, in progress, early finish 13 Mar): the proposals name its project with
    other_project (the 4.0 key of the relationship tools), and the fix goes through."""
    write(p6, FS_CASE,
          "INSERT INTO PROJECT (proj_id, project_flag, proj_short_name, clndr_id) VALUES (3, 'Y', 'DEMO-B', 1)",
          "INSERT INTO TASK (task_id, proj_id, clndr_id, task_code, task_name, task_type, status_code, "
          "complete_pct_type, act_start_date, early_start_date, early_end_date, target_drtn_hr_cnt, "
          "remain_drtn_hr_cnt) VALUES (901, 3, 1, 'B100', 'Other works', 'TT_Task', 'TK_Active', 'CP_Drtn', "
          "'2026-02-02 08:00:00', '2026-03-02 08:00:00', '2026-03-13 17:00:00', 160, 80)",
          "INSERT INTO TASKPRED (task_pred_id, task_id, pred_task_id, proj_id, pred_proj_id, pred_type, lag_hr_cnt) "
          "VALUES (209, 103, 901, 2, 3, 'PR_FS', 0)")
    row = next(r for r in p6.call("p6_out_of_sequence", project="DEMO-A")["rows"] if r["task_pred_id"] == 209)
    assert row["predecessor_project"] == "DEMO-B"
    q = next(q for q in row["proposals"] if q["fix"] == "change_type")
    assert q["arguments"]["items"][0]["other_project"] == "DEMO-B"
    assert not p6.call("p6_update_relationships", **q["arguments"]).get("would_refuse")
    res = p6.apply("p6_fix_out_of_sequence", project="DEMO-A", fixes=[{"task_pred_id": 209, "fix": "change_type"}])
    assert res["applied"] and link(p6, 209)[0] == "PR_SS", res


def test_fix_that_does_not_apply(p6):
    write(p6, FS_CASE)
    dry = fix(p6, fixes=[{"task_pred_id": 202, "fix": "relax_lag"}])  # an FS link without lag
    assert dry["would_refuse"] and "fix relax_lag does not apply (possible: record_predecessor_progress, " \
        "change_type, delete_link)" in dry["items"][0]["error"]
    assert dry["effect"] is None
