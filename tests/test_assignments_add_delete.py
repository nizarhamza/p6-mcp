"""p6_add_assignments, p6_delete_assignments, the resource swap of p6_update_assignments and p6_create_resource
(plan 4.0 F4) on the synthetic database, with the columns P6 uses added to the copy. The expected values follow
what P6 25.12 wrote in three sample rounds on the private test database (2026-12-01)."""

import sqlite3

import pytest

from conftest import fingerprint
from test_assignment_units import assignments

MORE = {"RSRC": [("def_qty_per_hr", "REAL"), ("auto_compute_act_flag", "TEXT"), ("def_cost_qty_link_flag", "TEXT"),
                 ("rsrc_seq_num", "INTEGER"), ("cost_qty_type", "TEXT"), ("active_flag", "TEXT"),
                 ("ot_flag", "TEXT"), ("timesheet_flag", "TEXT")],
        "RSRCRATE": [("start_date", "TEXT"), ("max_qty_per_hr", "REAL")],
        "TASKRSRC": [("cost_per_qty_source_type", "TEXT"), ("skill_level", "INTEGER"), ("rate_type", "TEXT"),
                     ("act_this_per_qty", "REAL"), ("act_this_per_cost", "REAL"), ("rem_late_start_date", "TEXT"),
                     ("rem_late_end_date", "TEXT")],
        "TASK": [("act_this_per_work_qty", "REAL")],
        "CALENDAR": [("default_flag", "TEXT")]}


def setup(p6, duration_type: str = "DT_FixedDUR2") -> None:
    """ENG (labor, 1/h, 50/unit stored) on A1020 and A1010 (test_assignment_units), plus OPS (labor, 2/h, rate 40,
    primary role LEAD 2) and CRANE (nonlabor, 1/h, rate 0), a parent resource CORP with calendar 1."""
    assignments(p6)
    con = sqlite3.connect(p6.db)
    for t, cols in MORE.items():
        have = {r[1].lower() for r in con.execute(f"PRAGMA table_info({t})")}
        for c, typ in cols:
            if c not in have:
                con.execute(f"ALTER TABLE {t} ADD COLUMN {c} {typ}")
    con.execute("UPDATE TASK SET duration_type = ?, act_this_per_work_qty = act_work_qty", (duration_type,))
    con.execute("UPDATE RSRC SET def_qty_per_hr = 1, auto_compute_act_flag = 'Y', def_cost_qty_link_flag = 'Y' "
                "WHERE rsrc_id = 301")
    con.execute("UPDATE TASK SET rsrc_id = 301 WHERE task_id IN (102, 103)")
    con.execute("INSERT INTO RSRC (rsrc_id, rsrc_short_name, rsrc_name, rsrc_type, clndr_id) VALUES "
                "(300, 'CORP', 'Corporate', 'RT_Labor', 1)")
    con.execute("INSERT INTO RSRC (rsrc_id, parent_rsrc_id, rsrc_short_name, rsrc_name, rsrc_type, role_id, "
                "def_qty_per_hr, auto_compute_act_flag, def_cost_qty_link_flag) VALUES "
                "(302, 300, 'OPS', 'Operators', 'RT_Labor', 2, 2, 'Y', 'Y')")
    con.execute("INSERT INTO RSRC (rsrc_id, rsrc_short_name, rsrc_name, rsrc_type, def_qty_per_hr, "
                "auto_compute_act_flag, def_cost_qty_link_flag) VALUES "
                "(303, 'CRANE', 'Crane', 'RT_Equip', 1, 'Y', 'Y')")
    con.execute("INSERT INTO RSRCRATE (rsrc_rate_id, rsrc_id, cost_per_qty, start_date) VALUES "
                "(501, 302, 40, '2020-01-01 00:00:00'), (502, 303, 0, '2020-01-01 00:00:00')")
    con.execute("INSERT INTO NEXTKEY (key_name, key_seq_num) VALUES ('rsrcrate_rsrc_rate_id', 600)")
    con.execute("UPDATE CALENDAR SET default_flag = 'Y' WHERE clndr_id = 1")
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def one(p6, q, *args):
    rows = p6.sql(q, *args)
    return rows[0] if rows else None


ASG = ("SELECT rsrc_id, role_id, target_qty, remain_qty, act_reg_qty, target_qty_per_hr, remain_qty_per_hr, "
       "cost_per_qty, target_cost, remain_cost, act_reg_cost, cost_per_qty_source_type, rsrc_type, skill_level "
       "FROM TASKRSRC WHERE taskrsrc_id = ?")
TASK = "SELECT rsrc_id, target_work_qty, remain_work_qty, act_work_qty, target_drtn_hr_cnt FROM TASK WHERE task_id = ?"


def test_add_resource_as_p6(p6):
    setup(p6)
    before = p6.hash()
    dry = p6.call("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1020", "resource": "OPS"}])
    assert dry["dry_run"] and p6.hash() == before
    res = p6.apply("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1020", "resource": "OPS"}])
    assert res["applied"] and "stale_projects" not in res, res
    new = res["items"][0]["taskrsrc_id"]
    # 2/h x 120 h, primary role LEAD, price 40 from RSRCRATE, P6's defaults
    assert one(p6, ASG, new) == (302, 2, 240, 240, 0, 2, 2, 40, 9600, 9600, 0, "ST_Rsrc", "RT_Labor", 3)
    # the activity: labor units + 240, duration and primary resource (ENG) kept
    assert one(p6, TASK, 103) == (301, 360, 360, 0, 120)


def test_add_on_a_started_activity_splits_actual_and_remaining(p6):
    setup(p6)
    res = p6.apply("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1010", "resource": "OPS"}])
    new = res["items"][0]["taskrsrc_id"]
    # A1010: 160 h planned, 80 h left -> budget 320, remaining 160, actual 160 (budget - remaining)
    assert one(p6, ASG, new)[2:5] == (320, 160, 160)
    assert one(p6, "SELECT act_start_date FROM TASKRSRC WHERE taskrsrc_id = ?", new) == ("2026-02-02 08:00:00",)
    assert one(p6, TASK, 102)[1:4] == (120 + 320, 60 + 160, 60 + 160)


def test_add_role_and_first_resource(p6):
    setup(p6)
    res = p6.apply("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1030", "role": "ENG"},
                                                                   {"task_code": "A1030", "resource": "CRANE"}])
    role_id, crane_id = (i["taskrsrc_id"] for i in res["items"])
    # a role alone: no resource, no price, costs 0, priced by role
    assert one(p6, ASG, role_id)[:4] == (None, 1, 200, 200)
    assert one(p6, ASG, role_id)[7:12] == (None, 0, 0, 0, "ST_Role")
    # the first resource becomes the primary resource; nonlabor units go to the nonlabor totals
    assert one(p6, ASG, crane_id)[0] == 303 and one(p6, TASK, 104)[0] == 303
    assert one(p6, "SELECT target_equip_qty, target_work_qty FROM TASK WHERE task_id = 104") == (200, 200)


def test_costs_of_the_activity_follow_the_current_price(p6):
    setup(p6)
    con = sqlite3.connect(p6.db)  # ENG's rate is now 60 (50 still stored on its assignments)
    con.execute("INSERT INTO RSRCRATE (rsrc_rate_id, rsrc_id, cost_per_qty, start_date) VALUES "
                "(503, 301, 60, '2020-01-01 00:00:00')")
    con.commit()
    con.close()
    res = p6.apply("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1020", "resource": "OPS"}])
    assert "costs of 1 other assignment(s) at the current price" in str(res["done"])
    assert one(p6, "SELECT target_cost, remain_cost, cost_per_qty FROM TASKRSRC WHERE taskrsrc_id = 401") == \
        (7200, 7200, 50)


def test_delete(p6):
    setup(p6)
    with pytest.raises(AssertionError):  # A1010's ENG assignment has 60 actual units
        p6.apply("p6_delete_assignments", project="DEMO-A", items=[{"taskrsrc_id": 402}])
    dry = p6.call("p6_delete_assignments", project="DEMO-A", items=[{"taskrsrc_id": 402}])
    assert dry["would_refuse"] and "allow_actuals=True" in dry["items"][0]["error"]
    res = p6.apply("p6_delete_assignments", project="DEMO-A", items=[{"taskrsrc_id": 402}], allow_actuals=True)
    assert res["applied"] and "60 actual units lost" in str(res["done"])
    assert one(p6, "SELECT COUNT(*) FROM TASKRSRC WHERE taskrsrc_id = 402") == (0,)
    # duration kept, units dropped, the primary resource left with it
    assert one(p6, TASK, 102) == (None, 0, 0, 0, 160)
    res = p6.apply("p6_delete_assignments", project="DEMO-A", items=[{"task_code": "A1020", "resource": "ENG"}])
    assert res["applied"] and one(p6, TASK, 103) == (None, 0, 0, 0, 120)


def test_swap_on_fixed_duration_recomputes_units(p6):
    setup(p6)
    res = p6.apply("p6_update_assignments", project="DEMO-A",
                   items=[{"taskrsrc_id": 401, "new_resource": "OPS"}])
    assert res["applied"] and "stale_projects" not in res, res
    # units/time reset to OPS's 2/h, units = 2 x 120 h, price 40, role kept, primary resource follows
    assert one(p6, ASG, 401)[:10] == (302, None, 240, 240, 0, 2, 2, 40, 9600, 9600)
    assert one(p6, TASK, 103) == (302, 240, 240, 0, 120)


def test_swap_on_fixed_units_stretches_the_duration(p6):
    setup(p6, "DT_FixedQty")
    con = sqlite3.connect(p6.db)  # ENG works 2/h on A1020: 120 units in 60 h ... and CRANE 0.5/h
    con.execute("UPDATE TASKRSRC SET target_qty_per_hr = 2, remain_qty_per_hr = 2 WHERE taskrsrc_id = 401")
    con.execute("UPDATE RSRC SET def_qty_per_hr = 0.5 WHERE rsrc_id = 303")
    con.commit()
    con.close()
    res = p6.apply("p6_update_assignments", project="DEMO-A", items=[{"taskrsrc_id": 401, "new_resource": "CRANE"}])
    assert res["applied"] and res["stale_projects"] == ["DEMO-A"], res
    # units kept (120), 0.5/h -> 240 h: the activity duration follows; units move to the nonlabor totals
    assert one(p6, ASG, 401)[2:7] == (120, 120, 0, 0.5, 0.5)
    assert one(p6, "SELECT target_drtn_hr_cnt, remain_drtn_hr_cnt, target_work_qty, target_equip_qty FROM TASK "
                   "WHERE task_id = 103") == (240, 240, 0, 120)
    assert "duration 15 -> 30 days" in str(res["done"])


def test_swap_refusals(p6):
    setup(p6, "DT_FixedRate")
    dry = p6.call("p6_update_assignments", project="DEMO-A", items=[{"taskrsrc_id": 401, "new_resource": "OPS"}])
    assert dry["would_refuse"] and "Fixed Units/Time" in dry["items"][0]["error"]
    same_rate = p6.call("p6_update_assignments", project="DEMO-A",
                        items=[{"taskrsrc_id": 401, "new_resource": "CRANE"}])
    assert not same_rate["would_refuse"], same_rate  # 1/h -> 1/h: measured in P6, units and duration kept
    dry = p6.call("p6_update_assignments", project="DEMO-A", items=[{"taskrsrc_id": 402, "new_resource": "OPS"}])
    assert "is started" in dry["items"][0]["error"]
    dry = p6.call("p6_update_assignments", project="DEMO-A",
                  items=[{"taskrsrc_id": 401, "new_resource": "OPS", "budgeted_units": 5}])
    assert "not both" in dry["items"][0]["error"]


@pytest.mark.parametrize("item, why", [
    ({"task_code": "A1000", "resource": "OPS"}, "completed"),
    ({"task_code": "A1020"}, "resource \\(Resource ID\\) or role"),
    ({"task_code": "A1020", "resource": "NOPE"}, "Resource 'NOPE' not found"),
    ({"task_code": "A1020", "role": "LEAD"}, "matches 2 rows"),
    ({"task_code": "A1020", "resource": "OPS", "units": 3}, "unknown key"),
])
def test_add_refusals(p6, item, why):
    setup(p6)
    before = p6.hash()
    dry = p6.call("p6_add_assignments", project="DEMO-A", items=[item])
    assert dry["would_refuse"] and __import__("re").search(why, dry["items"][0]["error"]), dry
    assert p6.hash() == before


def test_create_resource(p6):
    setup(p6)
    res = p6.apply("p6_create_resource", resource_id="RIG", name="Test rig", resource_type="nonlabor", parent="CORP",
                   price_per_unit=50, role="ENG")
    assert res["applied"] and res["resource"]["resource_id"] == "RIG", res
    r = one(p6, "SELECT rsrc_id, parent_rsrc_id, clndr_id, role_id, rsrc_type, def_qty_per_hr, rsrc_seq_num, "
                "cost_qty_type, active_flag, auto_compute_act_flag, def_cost_qty_link_flag, ot_flag, timesheet_flag, "
                "curr_id FROM RSRC WHERE rsrc_short_name = 'RIG'")
    assert r[1:] == (300, 1, 1, "RT_Equip", 1, 0, "QT_Hour", "Y", "Y", "Y", "N", "N", 1)
    rate = one(p6, "SELECT cost_per_qty, max_qty_per_hr, start_date FROM RSRCRATE WHERE rsrc_id = ?", r[0])
    assert rate[:2] == (50, 1) and rate[2].endswith("-01-01 00:00:00")
    # then it can be assigned: its price comes from the new rate
    res = p6.apply("p6_add_assignments", project="DEMO-A", items=[{"task_code": "A1040", "resource": "RIG"}])
    assert one(p6, ASG, res["items"][0]["taskrsrc_id"])[7:9] == (50, 4000)
    with pytest.raises(ValueError, match="already exists"):
        p6.call("p6_create_resource", resource_id="rig", name="Again")
    with pytest.raises(ValueError, match="limited to"):
        p6.call("p6_create_resource", resource_id="X" * 21, name="Too long")
    with pytest.raises(ValueError, match="resource_type"):
        p6.call("p6_create_resource", resource_id="Y", name="Y", resource_type="robot")
