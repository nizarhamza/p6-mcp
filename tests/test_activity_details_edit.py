"""p6_update_steps, p6_update_notebooks and p6_update_expenses (plan 4.0 F7). Synthetic database: DEMO-A with steps
on A1010 (in progress: Concept weight 1 done, Detail weight 2, Approval weight 1), notebooks Scope on A1010 and Site
notes on A1030, expenses Switchgear on A1020 and Site visits on A1030 (not started). The expected rows follow what
P6 25.12 wrote on the private test database (steps by 100, hard deletes, the notebook HTML, physical % from weighted
steps, remaining cost rules)."""

import sqlite3

import pytest

from conftest import fingerprint

HEAD = ('﻿<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0 Transitional//EN">\r\n<HTML><HEAD>\r\n'
        '<META content="text/html; charset=unicode" http-equiv=Content-Type>\r\n'
        '<META name=GENERATOR content="MSHTML 11.00.10570.1001"></HEAD>\r\n')


def enrich(p6, steps_option="N", add_actual="N") -> None:
    con = sqlite3.connect(p6.db)
    con.execute("ALTER TABLE PROJECT ADD COLUMN step_complete_flag TEXT")
    con.execute("ALTER TABLE PROJECT ADD COLUMN add_act_remain_flag TEXT")
    con.execute("UPDATE PROJECT SET step_complete_flag = ?, add_act_remain_flag = ? WHERE proj_id = 2",
                (steps_option, add_actual))
    con.execute("CREATE TABLE ACCOUNT (acct_id INTEGER PRIMARY KEY, parent_acct_id INTEGER, acct_short_name TEXT, "
                "acct_name TEXT, delete_session_id INTEGER)")
    con.execute("INSERT INTO ACCOUNT VALUES (99, NULL, '00100', 'Site costs', NULL)")
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def one(p6, q, *args):
    r = p6.sql(q, *args)
    return r[0] if r else None


# ----------------------------------------------------------------- steps

def test_steps_add_update_delete_and_physical(p6):
    enrich(p6, steps_option="Y")
    items = [{"task_code": "A1010", "step": "Review", "action": "add", "weight": 2, "pct_complete": 50},
             {"task_code": "A1010", "step": "Detail", "completed": True},
             {"task_code": "A1010", "step": "Approval", "action": "delete"}]
    before = p6.hash()
    dry = p6.call("p6_update_steps", project="DEMO-A", items=items)
    assert dry["dry_run"] and p6.hash() == before and not dry["would_refuse"]
    assert dry["would_do"][1:4] == ["  A1010: add step 'Review' weight 2, 50 %",
                                    "  A1010: step 'Detail' weight 2, 0 % -> 'Detail' weight 2, 100 %",
                                    "  A1010: delete step 'Approval' weight 1, 0 %"]
    res = p6.apply("p6_update_steps", project="DEMO-A", items=items)
    assert res["applied"] and res["physical_pct_changed"] == 1 and "stale_projects" not in res
    rows = p6.sql("SELECT seq_num, proc_name, proc_wt, complete_pct, complete_flag FROM TASKPROC WHERE task_id = 102 "
                  "ORDER BY seq_num")
    assert rows == [(10, "Concept", 1.0, 100.0, "Y"), (20, "Detail", 2.0, 100.0, "Y"), (130, "Review", 2.0, 50.0, "N")]
    # (1 x 100 + 2 x 100 + 2 x 50) / 5
    assert one(p6, "SELECT phys_complete_pct FROM TASK WHERE task_id = 102") == (80.0,)


def test_steps_option_off_leaves_physical(p6):
    enrich(p6)
    phys = one(p6, "SELECT phys_complete_pct FROM TASK WHERE task_id = 102")
    res = p6.apply("p6_update_steps", project="DEMO-A",
                   items=[{"task_code": "A1010", "step": "Detail", "pct_complete": 100}])
    assert res["applied"] and res["physical_pct_changed"] == 0
    assert one(p6, "SELECT phys_complete_pct FROM TASK WHERE task_id = 102") == phys
    assert one(p6, "SELECT complete_flag FROM TASKPROC WHERE proc_id = 2") == ("Y",)  # 100 % marks it completed


def test_step_on_an_activity_without_steps_and_description(p6):
    enrich(p6)
    p6.apply("p6_update_steps", project="DEMO-A",
             items=[{"task_code": "A1020", "step": "Order", "action": "add", "description": "Tiles <a> & b"}])
    seq, descr = one(p6, "SELECT seq_num, proc_descr FROM TASKPROC WHERE task_id = 103")
    assert seq == 0  # the first step of an activity, as P6
    assert descr == (HEAD + "<BODY>Tiles &lt;a&gt; &amp; b</BODY></HTML>\r\n").encode("utf-8")


@pytest.mark.parametrize("item, msg", [
    ({"task_code": "A1010", "step": "Nope"}, "has no step 'Nope'"),
    ({"task_code": "A1010", "step": "Detail"}, "nothing to change"),
    ({"task_code": "A1010", "step": "Detail", "pct_complete": 120}, "from 0 to 100"),
    ({"task_code": "A1010", "step": "Detail", "completed": True, "pct_complete": 40}, "contradicts"),
    ({"task_code": "A1010", "step": "Concept", "completed": True}, "Nothing to change"),
    ({"task_code": "A1010", "step": "X", "action": "add", "proc_id": 3}, "action add takes step"),
    ({"task_code": "A1010", "step": "Detail", "action": "delete", "weight": 1}, "action delete takes"),
    ({"task_code": "A1010", "step": "Detail", "colour": "red"}, "unknown key"),
])
def test_step_refusals(p6, item, msg):
    enrich(p6)
    dry = p6.call("p6_update_steps", project="DEMO-A", items=[item])
    assert dry["would_refuse"] and msg in dry["items"][0]["error"], dry["items"]


def test_steps_where_adds_to_every_matched_activity(p6):
    enrich(p6)
    dry = p6.call("p6_update_steps", project="DEMO-A", where={"status": "not_started"},
                  set={"step": "QA check", "action": "add"})
    assert dry["filter"]["to_change"] == len(dry["items"]) >= 3
    p6.apply("p6_update_steps", project="DEMO-A", where={"status": "not_started"},
             set={"step": "QA check", "action": "add"})
    assert one(p6, "SELECT COUNT(*) FROM TASKPROC WHERE proc_name = 'QA check'") == (dry["filter"]["to_change"],)


# ----------------------------------------------------------------- notebooks

def test_notebook_html_as_p6(p6):
    enrich(p6)
    res = p6.apply("p6_update_notebooks", project="DEMO-A", items=[
        {"task_code": "A1020", "topic": "Scope", "text": "Line one\nLine two\n\nSecond paragraph."},
        {"task_code": "A1020", "topic": "site notes", "text": "Short note."}])
    assert res["applied"], res
    rows = dict(p6.sql("SELECT memo_type_id, task_memo FROM TASKMEMO WHERE task_id = 103"))
    assert rows[1] == (HEAD + "<BODY>\r\n<P>Line one<BR>Line two</P>\r\n<P>Second paragraph.</P></BODY></HTML>\r\n"
                       ).encode("utf-8")
    assert rows[2] == (HEAD + "<BODY>Short note.</BODY></HTML>\r\n").encode("utf-8")
    act = p6.call("p6_get_activity", project="DEMO-A", task_code="A1020")
    assert {n["topic"]: n["text"] for n in act["notebooks"]} == {"Scope": "Line one Line two Second paragraph.",
                                                                 "Site notes": "Short note."}


def test_notebook_append_replace_delete(p6):
    enrich(p6)
    p6.apply("p6_update_notebooks", project="DEMO-A",
             items=[{"task_code": "A1030", "topic": "Site notes", "text": "Gate B from May.", "action": "append"}])
    act = p6.call("p6_get_activity", project="DEMO-A", task_code="A1030")
    assert act["notebooks"][0]["text"] == "Access by the north gate Gate B from May."
    p6.apply("p6_update_notebooks", project="DEMO-A",
             items=[{"task_code": "A1030", "topic": "Site notes", "text": "Only this."}])
    assert p6.call("p6_get_activity", project="DEMO-A", task_code="A1030")["notebooks"][0]["text"] == "Only this."
    p6.apply("p6_update_notebooks", project="DEMO-A",
             items=[{"task_code": "A1030", "topic": "Site notes", "action": "delete"}])
    assert one(p6, "SELECT COUNT(*) FROM TASKMEMO WHERE task_id = 104") == (0,)


def test_notebook_unknown_topic(p6):
    enrich(p6)
    dry = p6.call("p6_update_notebooks", project="DEMO-A",
                  items=[{"task_code": "A1020", "topic": "Risks", "text": "x"}])
    assert "topics: Scope, Site notes" in dry["items"][0]["error"]


# ----------------------------------------------------------------- expenses

def test_expense_add_as_p6(p6):
    enrich(p6)
    res = p6.apply("p6_update_expenses", project="DEMO-A", items=[
        {"task_code": "A1030", "expense": "Rental", "action": "add", "category": "Materials", "cost_account": "00100",
         "budgeted_units": 2, "price_per_unit": 1500, "vendor": "ACME", "po_number": "PO-1"},
        {"task_code": "A1010", "expense": "Scaffolding", "action": "add", "budgeted_cost": 5000, "actual_cost": 2000}])
    assert res["applied"] and res["summaries_stale"] is not None, res
    cols = ("cost_type_id, acct_id, target_qty, cost_per_qty, target_cost, act_cost, remain_cost, cost_load_type, "
            "auto_compute_act_flag, vendor_name, po_number")
    assert one(p6, f"SELECT {cols} FROM PROJCOST WHERE cost_name = 'Rental'") == (
        1, 99, 2.0, 1500.0, 3000.0, 0.0, 3000.0, "CL_Uniform", "N", "ACME", "PO-1")
    # a started activity: the budget does not reach the remaining cost (P6)
    assert one(p6, f"SELECT {cols} FROM PROJCOST WHERE cost_name = 'Scaffolding'") == (
        None, None, 1.0, 5000.0, 5000.0, 2000.0, 0.0, "CL_Uniform", "N", None, None)
    assert "give remaining_cost" in res["done"][2]


def test_expense_remaining_rules(p6):
    enrich(p6)
    # not started: remaining follows the budget
    p6.apply("p6_update_expenses", project="DEMO-A", items=[{"task_code": "A1030", "expense": "Site visits",
                                                             "budgeted_cost": 1200}])
    assert one(p6, "SELECT target_cost, remain_cost FROM PROJCOST WHERE cost_item_id = 2") == (1200.0, 1200.0)
    # a cost alone keeps the units: 4 x 3000
    p6.apply("p6_update_expenses", project="DEMO-A", items=[{"task_code": "A1020", "expense": "Switchgear",
                                                             "budgeted_cost": 12000}])
    assert one(p6, "SELECT target_qty, cost_per_qty FROM PROJCOST WHERE cost_item_id = 1") == (4.0, 3000.0)
    # started: an actual comes out of the at completion cost
    con = sqlite3.connect(p6.db)
    con.execute("UPDATE TASK SET status_code = 'TK_Active' WHERE task_id = 104")
    con.commit()
    con.close()
    p6.apply("p6_update_expenses", project="DEMO-A", items=[{"task_code": "A1030", "expense": "Site visits",
                                                             "actual_cost": 500}])
    assert one(p6, "SELECT act_cost, remain_cost FROM PROJCOST WHERE cost_item_id = 2") == (500.0, 700.0)


def test_expense_add_actual_to_remaining_option(p6):
    enrich(p6, add_actual="Y")
    con = sqlite3.connect(p6.db)
    con.execute("UPDATE TASK SET status_code = 'TK_Active' WHERE task_id = 104")
    con.commit()
    con.close()
    p6.apply("p6_update_expenses", project="DEMO-A", items=[{"task_code": "A1030", "expense": "Site visits",
                                                             "actual_cost": 500}])
    assert one(p6, "SELECT act_cost, remain_cost FROM PROJCOST WHERE cost_item_id = 2") == (500.0, 800.0)


def test_expense_delete(p6):
    enrich(p6)
    res = p6.apply("p6_update_expenses", project="DEMO-A",
                   items=[{"task_code": "A1020", "expense": "switchgear", "action": "delete"}])
    assert res["applied"] and one(p6, "SELECT COUNT(*) FROM PROJCOST WHERE cost_item_id = 1") == (0,)


@pytest.mark.parametrize("item, msg", [
    ({"task_code": "A1020", "expense": "Switchgear", "budgeted_units": 2, "price_per_unit": 10, "budgeted_cost": 30},
     "is not budgeted_cost"),
    ({"task_code": "A1020", "expense": "Switchgear", "category": "Food"}, "category 'Food' not found"),
    ({"task_code": "A1020", "expense": "Switchgear", "accrual": "monthly"}, "accrual must be one of"),
    ({"task_code": "A1020", "expense": "Switchgear", "actual_cost": -1}, "0 or more"),
    ({"task_code": "A1020", "expense": "Nope", "vendor": "x"}, "has no expense 'Nope'"),
    ({"task_code": "A1020", "expense": "Switchgear", "vendor": "Vendor A"}, "Nothing to change"),
])
def test_expense_refusals(p6, item, msg):
    enrich(p6)
    before = p6.hash()
    dry = p6.call("p6_update_expenses", project="DEMO-A", items=[item])
    assert dry["would_refuse"] and msg in dry["items"][0]["error"], dry["items"]
    assert p6.hash() == before
