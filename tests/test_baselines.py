"""Baselines in the database (plan 4.0 F1): p6_create_baseline copies a project as a baseline, p6_set_baseline
assigns the project baseline and the primary user baseline. Synthetic database: DEMO-A (proj_id 2) with WBS,
activities, links, assignments, notebooks, steps, expenses, risks and schedule options; no baseline at first.
The expected rows follow what P6 25.12 wrote for Maintain Baselines > Add on the private test database."""

import sqlite3

import pytest

from conftest import fingerprint


def rows(p6, q, *args):
    return p6.sql(q, *args)


def bl_id(p6, short):
    return rows(p6, "SELECT proj_id FROM PROJECT WHERE proj_short_name = ?", short)[0][0]


def add_users(p6, blob=None):
    """USERS and USERSET as P6 has them (one user ADMIN), optionally with a UserBaselines row."""
    con = sqlite3.connect(p6.db)
    con.execute("CREATE TABLE USERS (user_id INTEGER PRIMARY KEY, user_name TEXT, delete_session_id INTEGER)")
    con.execute("CREATE TABLE USERSET (namespace TEXT, setting_name TEXT, setting_value TEXT, user_id INTEGER, "
                "userset_blob BLOB, update_date TEXT, update_user TEXT, create_date TEXT, create_user TEXT, "
                "delete_session_id INTEGER, delete_date TEXT)")
    con.execute("INSERT INTO USERS VALUES (91, 'ADMIN', NULL)")
    if blob is not None:
        con.execute("INSERT INTO USERSET (namespace, setting_name, setting_value, user_id, userset_blob) VALUES "
                    "('Users', 'UserBaselines', '', 91, ?)", (blob,))
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def user_blob(p6):
    r = rows(p6, "SELECT userset_blob FROM USERSET WHERE namespace = 'Users' AND setting_name = 'UserBaselines' "
                 "AND user_id = 91")
    return r[0][0] if r else None


def test_create_baseline_copies_the_project(p6):
    before = p6.hash()
    dry = p6.call("p6_create_baseline", project="DEMO-A")
    assert dry["dry_run"] and p6.hash() == before
    assert dry["baseline"]["project"] == "DEMO-A - B1"  # P6's name
    res = p6.apply("p6_create_baseline", project="DEMO-A")
    assert res["applied"] is True, res
    bid = bl_id(p6, "DEMO-A - B1")
    assert rows(p6, "SELECT orig_proj_id, project_flag FROM PROJECT WHERE proj_id = ?", bid) == [(2, "Y")]
    # same activities, links, assignments, with new ids and the same GUIDs (as P6)
    for t in ("TASK", "TASKRSRC", "PROJWBS"):
        assert rows(p6, f"SELECT COUNT(*) FROM {t} WHERE proj_id = ?", bid) == \
            rows(p6, f"SELECT COUNT(*) FROM {t} WHERE proj_id = 2"), t
    cols = "task_code, guid, early_start_date, early_end_date, total_float_hr_cnt, target_drtn_hr_cnt"
    assert rows(p6, f"SELECT {cols} FROM TASK WHERE proj_id = 2 ORDER BY task_code") == \
        rows(p6, f"SELECT {cols} FROM TASK WHERE proj_id = ? ORDER BY task_code", bid)
    links = "SELECT p.task_code, s.task_code, r.pred_type, r.lag_hr_cnt FROM TASKPRED r JOIN TASK s ON s.task_id = " \
            "r.task_id JOIN TASK p ON p.task_id = r.pred_task_id WHERE s.proj_id = ? AND p.proj_id = ? ORDER BY 1, 2, 3"
    assert rows(p6, links, bid, bid) == rows(p6, links, 2, 2)
    # no copied row points back into the project, every copied activity sits in a copied WBS
    assert rows(p6, "SELECT COUNT(*) FROM TASK t WHERE t.proj_id = ? AND t.wbs_id NOT IN (SELECT wbs_id FROM "
                    "PROJWBS WHERE proj_id = ?)", bid, bid) == [(0,)]
    assert rows(p6, "SELECT COUNT(*) FROM TASKRSRC a WHERE a.proj_id = ? AND a.task_id NOT IN (SELECT task_id FROM "
                    "TASK WHERE proj_id = ?)", bid, bid) == [(0,)]
    # the project node keeps its short name and parent, its name gets ' - B1' (as P6)
    node = rows(p6, "SELECT wbs_short_name, wbs_name, parent_wbs_id FROM PROJWBS WHERE proj_id = ? AND "
                    "proj_node_flag = 'Y'", bid)
    orig_node = rows(p6, "SELECT wbs_short_name, wbs_name, parent_wbs_id FROM PROJWBS WHERE proj_id = 2 AND "
                         "proj_node_flag = 'Y'")[0]
    assert node == [(orig_node[0], orig_node[1] + " - B1", orig_node[2])]
    assert res["baseline"]["name"] == orig_node[1] + " - B1"
    # details come along; the schedule options do not (as P6)
    for t in ("TASKMEMO", "TASKPROC", "PROJCOST", "PROJRISK", "TASKRISK"):
        n = rows(p6, f"SELECT COUNT(*) FROM {t} WHERE " + ("proj_id = 2" if t in ("PROJCOST", "PROJRISK") else
                                                           "task_id IN (SELECT task_id FROM TASK WHERE proj_id = 2)"))
        assert n[0][0] and res["counts"].get(t) == n[0][0], t
    for t in ("TASKMEMO", "TASKPROC"):
        assert rows(p6, f"SELECT COUNT(*) FROM {t} WHERE task_id IN (SELECT task_id FROM TASK WHERE proj_id = ?)",
                    bid)[0][0] == res["counts"][t], t
    assert rows(p6, "SELECT COUNT(*) FROM PROJPROP WHERE proj_id = ?", bid) == [(0,)]
    assert res["not_copied"].get("PROJPROP") == 1
    # keys came from NEXTKEY, which moved past them
    nk = dict(rows(p6, "SELECT key_name, key_seq_num FROM NEXTKEY"))
    assert nk["task_task_id"] > rows(p6, "SELECT MAX(task_id) FROM TASK")[0][0]
    assert nk["project_proj_id"] > bid
    # hidden from the project list, listed with include_baselines
    assert "DEMO-A - B1" not in [p["proj_short_name"] for p in p6.call("p6_list_projects")["rows"]]
    listed = p6.call("p6_list_projects", include_baselines=True)["rows"]
    assert any(p["proj_short_name"] == "DEMO-A - B1" and p["baseline_of"] == "DEMO-A" for p in listed)
    # the project baseline is unchanged; the next default name is B2
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    assert p6.call("p6_create_baseline", project="DEMO-A")["baseline"]["project"] == "DEMO-A - B2"


def test_create_baseline_set_as_project_baseline_then_compare(p6):
    res = p6.apply("p6_create_baseline", project="DEMO-A", baseline_id="DEMO-A BL1", name="DEMO-A target",
                   set_as_project_baseline=True)
    assert res["applied"] is True
    bid = bl_id(p6, "DEMO-A BL1")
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
    with pytest.raises(ValueError, match="P6 user 'ADMIN' not found"):  # no USERS table in the fixture
        p6.call("p6_create_baseline", project="DEMO-A", set_as_user_baseline=True)
    p6.apply("p6_create_baseline", project="DEMO-A")
    with pytest.raises(ValueError, match="is a baseline of DEMO-A"):
        p6.call("p6_create_baseline", project="DEMO-A - B1")
    with pytest.raises(ValueError, match="limited to"):
        p6.call("p6_create_baseline", project="DEMO-A", baseline_id="X" * 41)


def test_set_project_baseline(p6):
    p6.apply("p6_create_baseline", project="DEMO-A")
    p6.apply("p6_create_baseline", project="DEMO-A")
    b1, b2 = bl_id(p6, "DEMO-A - B1"), bl_id(p6, "DEMO-A - B2")
    res = p6.apply("p6_set_baseline", project="DEMO-A", baseline="DEMO-A - B2")
    assert res["applied"] is True and res["project_baseline"] == "DEMO-A - B2"
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(b2,)]
    p6.apply("p6_set_baseline", project="DEMO-A", baseline="DEMO-A - B1")
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(b1,)]
    same = p6.call("p6_set_baseline", project="DEMO-A", baseline="DEMO-A - B1")
    assert same["unchanged"] is True and "confirmation_token" not in same
    p6.apply("p6_set_baseline", project="DEMO-A", baseline="current")
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    with pytest.raises(ValueError, match="is not a baseline of DEMO-A"):
        p6.call("p6_set_baseline", project="DEMO-A", baseline="DEMO-A")
    with pytest.raises(ValueError, match="give baseline, user_baseline or both"):
        p6.call("p6_set_baseline", project="DEMO-A")


def test_user_baseline_as_p6_writes_it(p6):
    # the row P6 had before (other projects listed, none with a baseline)
    add_users(p6, b"(0||UserSettings()((0||Projects()((0||305()())(0||4049()())))))")
    res = p6.apply("p6_create_baseline", project="DEMO-A", set_as_user_baseline=True)
    assert res["applied"] is True and res["baseline"]["user_baseline"] is True
    b1 = bl_id(p6, "DEMO-A - B1")
    # P6 25.12 wrote exactly this shape: the project node with 'Current Baseline|<baseline proj_id>'
    assert user_blob(p6) == (b"(0||UserSettings()((0||Projects()((0||305()())(0||4049()())(0||2(Current Baseline|"
                             + str(b1).encode() + b")())))))")
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]  # project baseline kept
    p6.apply("p6_create_baseline", project="DEMO-A")
    res = p6.apply("p6_set_baseline", project="DEMO-A", user_baseline="DEMO-A - B2", baseline="DEMO-A - B1")
    assert (res["user_baseline"], res["project_baseline"]) == ("DEMO-A - B2", "DEMO-A - B1")
    assert b"(0||2(Current Baseline|" + str(bl_id(p6, "DEMO-A - B2")).encode() + b")())" in user_blob(p6)
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(b1,)]
    p6.apply("p6_set_baseline", project="DEMO-A", user_baseline="current")
    assert user_blob(p6) == b"(0||UserSettings()((0||Projects()((0||305()())(0||4049()())(0||2()())))))"


def test_user_baseline_row_created_when_missing(p6):
    add_users(p6)
    p6.apply("p6_create_baseline", project="DEMO-A")
    p6.apply("p6_set_baseline", project="DEMO-A", user_baseline="DEMO-A - B1")
    assert user_blob(p6) == (b"(0||UserSettings()((0||Projects()((0||2(Current Baseline|"
                             + str(bl_id(p6, "DEMO-A - B1")).encode() + b")())))))")
    assert p6.call("p6_set_baseline", project="DEMO-A", user_baseline="DEMO-A - B1")["unchanged"] is True


def test_baseline_type(p6):
    con = sqlite3.connect(p6.db)
    con.execute("CREATE TABLE BASETYPE (base_type_id INTEGER PRIMARY KEY, base_type_seq_num INTEGER, base_type TEXT, "
                "delete_session_id INTEGER)")
    con.executemany("INSERT INTO BASETYPE VALUES (?, ?, ?, ?)", [(103, 10, "Management Sign-Off Baseline", None),
                                                                 (107, 20, "Mid Project Status Baseline", None),
                                                                 (108, 30, "Old type", 5)])
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    res = p6.apply("p6_create_baseline", project="DEMO-A", baseline_type="mid project status baseline")
    assert res["baseline"]["base_type"] == "Mid Project Status Baseline"
    assert rows(p6, "SELECT base_type_id FROM PROJECT WHERE proj_short_name = 'DEMO-A - B1'") == [(107,)]
    with pytest.raises(ValueError, match="Baseline type not found"):  # a deleted type is not offered
        p6.call("p6_create_baseline", project="DEMO-A", baseline_type="Old type")


def test_delete_project_removes_its_baseline_copy(p6):
    p6.apply("p6_create_baseline", project="DEMO-A", set_as_project_baseline=True)
    res = p6.apply("p6_delete_project", project="DEMO-A - B1")
    assert res["applied"] is True, res
    assert rows(p6, "SELECT sum_base_proj_id FROM PROJECT WHERE proj_id = 2") == [(None,)]
    assert rows(p6, "SELECT COUNT(*) FROM TASK WHERE proj_id NOT IN (SELECT proj_id FROM PROJECT)") == [(0,)]
