"""Activity steps and expenses (3.8.0, read): p6_get_activity steps and expenses, p6_list_expenses, on the synthetic
database (DEMO-A: three steps on A1010, two expenses) and on the public demo (make_demo.add_details: steps and
expenses of DEMO-SS225 and its baseline, the resource calendar with its defects, max units and the crane
over-allocation, and seed_edit_log)."""

import os
import shutil
import sqlite3

import pytest

from conftest import fingerprint

import make_demo  # noqa: E402  (tests/fixtures is on sys.path, see conftest)

CUR, BL = make_demo.PROJ, make_demo.PROJ_BL


def write(p6, sql: str, *args) -> None:
    con = sqlite3.connect(p6.db)
    con.execute(sql, args)
    con.commit()
    con.close()


# ----------------------------------------------------------------- synthetic database (make_db)

def test_get_activity_steps_and_expenses(p6):
    a = p6.call("p6_get_activity", project="DEMO-A", task_code="A1010", detail="full")
    assert a["steps"] == [
        {"proc_id": 1, "seq": 10, "step": "Concept", "weight": 1.0, "pct_complete": 100.0, "completed": True,
         "description": "Agreed with the client", "description_truncated": False},  # HTML BLOB as plain text
        {"proc_id": 2, "seq": 20, "step": "Detail", "weight": 2.0, "pct_complete": 0.0, "completed": False,
         "description": None, "description_truncated": False},
        {"proc_id": 3, "seq": 30, "step": "Approval", "weight": 1.0, "pct_complete": 0.0, "completed": False,
         "description": None, "description_truncated": False}]
    assert "expenses" not in a  # only when the activity has some
    e = p6.call("p6_get_activity", project="DEMO-A", task_code="A1020", detail="full")
    assert "steps" not in e and e["expenses"] == [{
        "cost_item_id": 1, "expense": "Switchgear", "category": "Materials", "cost_account": None,
        "budgeted_cost": 10000.0, "actual_cost": 0.0, "remaining_cost": 10000.0, "at_completion_cost": 10000.0,
        "budgeted_units": 4.0, "actual_units": 0.0, "remaining_units": 4.0, "unit": "ea", "price_per_unit": 2500.0,
        "accrual": "uniform", "auto_compute_actuals": False, "vendor": "Vendor A", "po_number": "PO-17",
        "description": "Four panels", "description_truncated": False}]
    brief = p6.call("p6_get_activity", project="DEMO-A", task_code="A1010", detail="brief")
    assert brief["steps"][1] == {"proc_id": 2, "seq": 20, "step": "Detail", "weight": 2.0, "pct_complete": 0.0,
                                 "completed": False, "description_truncated": False}
    # a long description is cut at 500 characters
    write(p6, "UPDATE TASKPROC SET proc_descr = ? WHERE proc_id = 2", "<p>" + "x" * 600 + "</p>")
    s = p6.call("p6_get_activity", project="DEMO-A", task_code="A1010")["steps"][1]
    assert len(s["description"]) == 500 and s["description_truncated"] is True


def test_list_expenses(p6):
    r = p6.call("p6_list_expenses", project="DEMO-A")
    assert (r["total"], r["offset"], r["returned"], r["next_offset"]) == (2, 0, 2, None)
    assert [(x["task_code"], x["task_name"], x["expense"], x["category"], x["accrual"]) for x in r["rows"]] == [
        ("A1020", "Procurement", "Switchgear", "Materials", "uniform"), ("A1030", "Site works", "Site visits",
                                                                         "Travel", "end")]
    site = r["rows"][1]
    assert (site["price_per_unit"], site["actual_units"], site["remaining_units"], site["unit"]) == (
        0.0, None, None, None)
    assert r["totals"] == {"expenses": 2, "activities": 2, "budgeted_cost": 10800.0, "actual_cost": 0.0,
                           "remaining_cost": 10800.0, "at_completion_cost": 10800.0}
    assert [(c["category"], c["at_completion_cost"]) for c in r["by_category"]] == [("Materials", 10000.0),
                                                                                    ("Travel", 800.0)]
    one = p6.call("p6_list_expenses", project="DEMO-A", task_code="A1030")
    assert [x["expense"] for x in one["rows"]] == ["Site visits"] and one["totals"]["budgeted_cost"] == 800.0
    cat = p6.call("p6_list_expenses", project="DEMO-A", category=" materials ")
    assert [x["expense"] for x in cat["rows"]] == ["Switchgear"] and cat["by_category"][0]["category"] == "Materials"
    page = p6.call("p6_list_expenses", project="DEMO-A", offset=1, limit=1)
    assert page["rows"] == r["rows"][1:] and page["totals"] == r["totals"]
    assert p6.call("p6_list_expenses", project="DEMO-A", task_code="A1010")["rows"] == []
    with pytest.raises(ValueError, match="categories used: \\['Materials', 'Travel'\\]"):
        p6.s.p6_list_expenses(project="DEMO-A", category="Fuel")
    with pytest.raises(ValueError, match="not found"):
        p6.s.p6_list_expenses(project="DEMO-A", task_code="NOPE")
    with pytest.raises(ValueError, match="Project not found"):
        p6.s.p6_list_expenses(project="NOPE")
    # a logically deleted expense is left out
    write(p6, "UPDATE PROJCOST SET delete_session_id = 1 WHERE cost_item_id = 2")
    assert p6.call("p6_list_expenses", project="DEMO-A")["total"] == 1


def test_without_step_and_expense_tables(p6):
    con = sqlite3.connect(p6.db)
    con.execute("DROP TABLE TASKPROC")
    con.execute("DROP TABLE PROJCOST")
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    a = p6.call("p6_get_activity", project="DEMO-A", task_code="A1010")
    assert "steps" not in a and "expenses" not in a
    with pytest.raises(ValueError, match="no expenses table"):
        p6.s.p6_list_expenses(project="DEMO-A")


# ----------------------------------------------------------------- the public demo (make_demo.add_details)

@pytest.fixture(scope="module")
def demo_build(server, tmp_path_factory):
    work = tmp_path_factory.mktemp("demo_details")
    db = str(work / "demo.db")
    info = make_demo.build_db(db, str(work))
    return db, info


@pytest.fixture
def demo(p6, demo_build):
    shutil.copyfile(demo_build[0], p6.db)
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    return p6


def test_demo_steps_and_expenses(demo, demo_build):
    for code, steps in make_demo.STEPS.items():
        got = demo.call("p6_get_activity", project=CUR, task_code=code)["steps"]
        assert [(s["step"], s["weight"], s["pct_complete"], s["completed"]) for s in got] == [
            (n, w, p, p >= 100) for n, w, p, _d in steps]
    runway = demo.call("p6_get_activity", project=CUR, task_code="CON-BLD-1000")["steps"][3]
    assert runway["description"] == "Survey the runway level before the GIS erection & record it"
    for p in (CUR, BL):
        r = demo.call("p6_list_expenses", project=p)
        want = sorted(make_demo.EXPENSES, key=lambda e: (e[0], e[1]))
        assert [(x["task_code"], x["expense"], x["category"], x["budgeted_cost"]) for x in r["rows"]] == [
            (e[0], e[1], e[2], e[3]) for e in want]
        assert r["totals"]["budgeted_cost"] == sum(e[3] for e in make_demo.EXPENSES)
        spent = sum(e[4] for e in make_demo.EXPENSES) if p == CUR else 0.0
        assert r["totals"]["actual_cost"] == spent
        # cost earned value counts them (BAC = assignments + expenses)
        cost = demo.call("p6_project_summary", project=p)["cost"]
        assert cost["by_source"]["expenses"]["bac"] == r["totals"]["budgeted_cost"]
        assert cost["by_source"]["expenses"]["ac"] == r["totals"]["actual_cost"]
    cabins = demo.call("p6_list_expenses", project=CUR, category="Site facilities")["rows"][0]
    assert (cabins["actual_units"], cabins["remaining_units"], cabins["description"]) == (
        6.6, 0.0, "Two office cabins, one welfare unit & one store")
    # written after the imports: the XER files hold none of it, and nothing reads as changed since the last F9
    with open(demo_build[1][CUR], encoding="cp1252") as fh:
        text = fh.read()
    assert "%T\tTASKPROC" not in text and "%T\tPROJCOST" not in text and "%T\tRSRCRATE" not in text
    assert demo.call("p6_project_summary", project=CUR)["schedule_state"]["stale"] is False
    cpm = demo.call("p6_cpm_validate", project=CUR, limit=1)
    assert cpm["stale_f9"] is False and cpm["stale_f9_detail"]["calendars_changed"] == []


def test_demo_calendar_defect_and_over_allocation(demo):
    cc = demo.call("p6_calendar_check", project=CUR)
    assert {k: v for k, v in cc["counts"].items() if v} == {"project_holiday_worked": 6, "no_exceptions_in_year": 1,
                                                            "day_hours_stale": 1}
    assert {r["calendar"] for r in cc["rows"]} == {make_demo.RSRC_CAL_NAME}
    worked = [r["date"] for r in cc["rows"] if r["kind"] == "project_holiday_worked"]
    assert worked == [h for h in make_demo.HOLIDAYS if h >= "2027"]
    rl = demo.call("p6_resource_loading", project=CUR, limit=200)
    assert (rl["counts"]["resources_over"], rl["counts"]["over_allocated_periods"]) == (1, 1)
    assert not set(make_demo.MAX_UNITS) & set(rl["counts"]["no_limit"])
    res = {r["resource"]: r for r in rl["resources"]}
    assert (res["DM-CRANE"]["max_units_per_hour"], res["DM-CRANE"]["over_periods"]) == (1.0, 1)
    assert (res["DM-PM"]["max_units_per_hour"], res["DM-PM"]["over_periods"]) == (3.0, 0)
    over = [r for r in rl["rows"] if r["over"]]
    assert [(r["resource"], r["period"]) for r in over] == [("DM-CRANE", "2027-06")]
    assert over[0]["load"] > over[0]["available"] == 176.0  # 22 working days of 8 h, one crane


def test_demo_seed_edit_log(demo):
    assert demo.call("p6_edit_log", project=CUR)["total"] == 0
    entries = make_demo.seed_edit_log()
    log = demo.call("p6_edit_log", project=CUR)
    assert [(e["tool"], e["operation"], e["table"]) for e in log["rows"]] == [
        ("p6_add_relationships", "add_relationship", "TASKPRED"), ("p6_update_activities", "update_activity", "TASK")]
    assert log["rows"][1]["after"]["remain_drtn_hr_cnt"] - log["rows"][1]["before"]["remain_drtn_hr_cnt"] == 16.0
    assert log["schedule_state"]["stale"] is True and log["schedule_state"]["edited_since_last_schedule"]["writes"] == 2
    assert len(entries) == 2 and os.path.isdir(demo.logs)
