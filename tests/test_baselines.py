"""Baselines in the database (plan 4.0 F1): p6_create_baseline copies a project as a baseline, p6_set_baseline
sets the project baseline. Synthetic database: DEMO-A (proj_id 2) with WBS, activities, links, assignments,
notebooks, steps, expenses and risks; no baseline at first."""

import pytest


def rows(p6, q, *args):
    return p6.sql(q, *args)


def test_create_baseline_copies_the_project(p6):
    before = p6.hash()
    dry = p6.call("p6_create_baseline", project="DEMO-A")
    assert dry["dry_run"] and p6.hash() == before
    assert dry["baseline"]["project"] == "DEMO-A-B1"
    res = p6.apply("p6_create_baseline", project="DEMO-A")
    assert res["applied"] is True, res
    (bid, orig, flag), = rows(p6, "SELECT proj_id, orig_proj_id, project_flag FROM PROJECT WHERE proj_short_name = "
                                  "'DEMO-A-B1'")
    assert orig == 2 and flag == "Y" and bid != 2
    # same activities, links, assignments, with new ids
    for t in ("TASK", "TASKRSRC", "PROJWBS"):
        assert rows(p6, f"SELECT COUNT(*) FROM {t} WHERE proj_id = ?", bid) == \
            rows(p6, f"SELECT COUNT(*) FROM {t} WHERE proj_id = 2"), t
    a = rows(p6, "SELECT task_code, early_start_date, early_end_date, total_float_hr_cnt, target_drtn_hr_cnt "
                 "FROM TASK WHERE proj_id = 2 ORDER BY task_code")
    b = rows(p6, "SELECT task_code, early_start_date, early_end_date, total_float_hr_cnt, target_drtn_hr_cnt "
                 "FROM TASK WHERE proj_id = ? ORDER BY task_code", bid)
    assert a == b
    links = "SELECT p.task_code, s.task_code, r.pred_type, r.lag_hr_cnt FROM TASKPRED r JOIN TASK s ON s.task_id = " \
            "r.task_id JOIN TASK p ON p.task_id = r.pred_task_id WHERE s.proj_id = ? AND p.proj_id = ? ORDER BY 1, 2, 3"
    assert rows(p6, links, bid, bid) == rows(p6, links, 2, 2)
    # no copied row points back into the project, every copied activity sits in a copied WBS
    assert rows(p6, "SELECT COUNT(*) FROM TASK t WHERE t.proj_id = ? AND t.wbs_id NOT IN (SELECT wbs_id FROM "
                    "PROJWBS WHERE proj_id = ?)", bid, bid) == [(0,)]
    assert rows(p6, "SELECT COUNT(*) FROM TASKRSRC a WHERE a.proj_id = ? AND a.task_id NOT IN (SELECT task_id FROM "
                    "TASK WHERE proj_id = ?)", bid, bid) == [(0,)]
    node = rows(p6, "SELECT wbs_short_name, parent_wbs_id FROM PROJWBS WHERE proj_id = ? AND proj_node_flag = 'Y'", bid)
    orig_node = rows(p6, "SELECT parent_wbs_id FROM PROJWBS WHERE proj_id = 2 AND proj_node_flag = 'Y'")
    assert node == [("DEMO-A-B1", orig_node[0][0])]
    # details come along
    for t in ("TASKMEMO", "TASKPROC", "PROJCOST", "PROJRISK", "TASKRISK"):
        n = rows(p6, f"SELECT COUNT(*) FROM {t} WHERE " + ("proj_id = 2" if t in ("PROJCOST", "PROJRISK") else
                                                           "task_id IN (SELECT task_id FROM TASK WHERE proj_id = 2)"))
        assert n[0][0] and res["counts"].get(t) == n[0][0], t
    # a step and a notebook of the copy belong to copied activities
    for t in ("TASKMEMO", "TASKPROC"):
        assert rows(p6, f"SELECT COUNT(*) FROM {t} WHERE task_id IN (SELECT task_id FROM TASK WHERE proj_id = ?)",
                    bid)[0][0] == res["counts"][t], t
    # keys came from NEXTKEY, which moved past them
    nk = dict(rows(p6, "SELECT key_name, key_seq_num FROM NEXTKEY"))
    assert nk["task_task_id"] > rows(p6, "SELECT MAX(task_id) FROM TASK")[0][0]
    assert nk["project_proj_id"] > bid
    # hidden from the project list, listed with include_baselines
    assert "DEMO-A-B1" not in [p["proj_short_name"] for p in p6.call("p6_list_projects")["rows"]]
    listed = p6.call("p6_list_projects", include_baselines=True)["rows"]
    assert any(p["proj_short_name"] == "DEMO-A-B1" and p["baseline_of"] == "DEMO-A" for p in listed)
    # the project baseline is unchanged; the second default id is B2
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    assert p6.call("p6_create_baseline", project="DEMO-A")["baseline"]["project"] == "DEMO-A-B2"


def test_create_baseline_set_as_project_baseline_then_compare(p6):
    res = p6.apply("p6_create_baseline", project="DEMO-A", baseline_id="DEMO-A BL1", name="DEMO-A target",
                   set_as_project_baseline=True)
    assert res["applied"] is True
    bid = rows(p6, "SELECT proj_id FROM PROJECT WHERE proj_short_name = 'DEMO-A BL1'")[0][0]
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(bid,)]
    assert rows(p6, "SELECT wbs_name FROM PROJWBS WHERE proj_id = ? AND proj_node_flag = 'Y'", bid) == \
        [("DEMO-A target",)]
    # a fresh copy: no activity moved against it
    s = p6.call("p6_compare_projects", project="DEMO-A")["summary"]  # other= defaults to the project baseline
    a, r = s["activities"], s["relationships"]
    assert (a["matched"], a["same_finish"], a["added"], a["removed"], a["orig_dur_changed"]) == (7, 7, 0, 0, 0), s
    assert (r["matched"], r["added"], r["removed"], r["lag_changed"]) == (7, 0, 0, 0), s


def test_create_baseline_refusals(p6):
    with pytest.raises(ValueError, match="already exists"):
        p6.call("p6_create_baseline", project="DEMO-A", baseline_id="DEMO-A")
    with pytest.raises(ValueError, match="Baseline type not found"):
        p6.call("p6_create_baseline", project="DEMO-A", baseline_type="No such type")
    p6.apply("p6_create_baseline", project="DEMO-A")
    with pytest.raises(ValueError, match="is a baseline of DEMO-A"):
        p6.call("p6_create_baseline", project="DEMO-A-B1")
    with pytest.raises(ValueError, match="limited to"):
        p6.call("p6_create_baseline", project="DEMO-A", baseline_id="X" * 41)


def test_set_baseline(p6):
    p6.apply("p6_create_baseline", project="DEMO-A")
    p6.apply("p6_create_baseline", project="DEMO-A")
    b1, b2 = (rows(p6, "SELECT proj_id FROM PROJECT WHERE proj_short_name = ?", n)[0][0]
              for n in ("DEMO-A-B1", "DEMO-A-B2"))
    res = p6.apply("p6_set_baseline", project="DEMO-A", baseline="DEMO-A-B2")
    assert res["applied"] is True and res["project_baseline"] == "DEMO-A-B2"
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(b2,)]
    p6.apply("p6_set_baseline", project="DEMO-A", baseline="DEMO-A-B1")
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(b1,)]
    same = p6.call("p6_set_baseline", project="DEMO-A", baseline="DEMO-A-B1")
    assert same["unchanged"] is True and "confirmation_token" not in same
    p6.apply("p6_set_baseline", project="DEMO-A", baseline="current")
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    with pytest.raises(ValueError, match="is not a baseline of DEMO-A"):
        p6.call("p6_set_baseline", project="DEMO-A", baseline="DEMO-A")


def test_delete_project_removes_its_baseline_copy(p6):
    p6.apply("p6_create_baseline", project="DEMO-A", set_as_project_baseline=True)
    res = p6.apply("p6_delete_project", project="DEMO-A-B1")
    assert res["applied"] is True, res
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    assert rows(p6, "SELECT COUNT(*) FROM TASK WHERE proj_id NOT IN (SELECT proj_id FROM PROJECT)") == [(0,)]
