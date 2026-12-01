"""Bulk edits by filter (plan 4.0 F5): where= (the p6_query_activities filters), exclude= and set= on the batch edit
tools, on the synthetic database. DEMO-A: A1000 (completed milestone), A1010 (in progress), A1020, A1030, A1040,
A1060 (not started tasks) and A1050 (finish milestone, not started)."""

import pytest

from test_assignments_add_delete import setup
from test_codes_wbs import codes
from test_udfs import udfs

NOT_STARTED_TASKS = ["A1020", "A1030", "A1040", "A1060"]


def days(p6, code):
    return p6.sql("SELECT target_drtn_hr_cnt / 8.0 FROM TASK WHERE proj_id = 2 AND task_code = ?", code)[0][0]


def test_update_activities_by_filter(p6):
    where = {"status": "not_started", "code_prefix": "A10"}
    before = p6.hash()
    dry = p6.call("p6_update_activities", project="DEMO-A", where=where, exclude=["A1050", "A9999"],
                  set={"original_days": 12})
    assert dry["dry_run"] and p6.hash() == before
    f = dry["filter"]
    assert (f["matched"], f["excluded"], f["to_change"]) == (5, 1, 4), f
    assert f["exclude_not_matched"] == ["A9999"]
    assert [s.split(" - ")[0] for s in f["sample"]] == NOT_STARTED_TASKS
    assert "(where=: 5 activities matched, 1 excluded)" in dry["would_do"][0]
    assert all(c in str(dry["would_do"]) for c in NOT_STARTED_TASKS)  # every activity in the plan the token binds
    res = p6.apply("p6_update_activities", project="DEMO-A", where=where, exclude=["A1050", "A9999"],
                   set={"original_days": 12})
    assert res["applied"] and res["filter"]["to_change"] == 4, res
    assert [days(p6, c) for c in NOT_STARTED_TASKS] == [12, 12, 12, 12]
    assert days(p6, "A1010") == 20  # in progress: not matched


@pytest.mark.parametrize("kw, why", [
    ({"items": [{"task_code": "A1020", "original_days": 3}], "where": {"status": "not_started"},
      "set": {"original_days": 3}}, "not both"),
    ({"where": {"status": "not_started"}}, "set= .* is required"),
    ({"set": {"original_days": 3}}, "where= needs at least one filter"),
    ({"where": {"status": "not_started"}, "set": {"task_name": "Same name"}}, "set= takes"),
    ({"where": {"task_code": "A1020"}, "set": {"original_days": 3}}, "where= takes"),
    ({"where": {"name_contains": "no such name"}, "set": {"original_days": 3}}, "No activity of DEMO-A matches"),
    ({"where": {"status": "TK_NotStart"}, "set": {"original_days": 3}}, "takes names"),
    ({}, "Give items, or where="),
])
def test_filter_refusals(p6, kw, why):
    before = p6.hash()
    with pytest.raises(ValueError, match=why):
        p6.call("p6_update_activities", project="DEMO-A", **kw)
    assert p6.hash() == before


def test_cap(p6, monkeypatch):
    import p6mcp.core.writes as w
    monkeypatch.setattr(w, "MAX_BATCH", 3)  # _where_items reads the module's cap at call time
    with pytest.raises(ValueError, match="matches 4 activities of DEMO-A: at most 3 per call"):
        p6.call("p6_update_activities", project="DEMO-A", where={"status": "not_started", "code_prefix": "A10"},
                exclude=["A1050"], set={"original_days": 3})


def test_codes_moves_and_udfs_by_filter(p6):
    codes(p6)
    udfs(p6)
    res = p6.apply("p6_update_activity_codes", project="DEMO-A", where={"wbs_name_contains": "Construction"},
                   set={"code_type": "Discipline", "code_value": "Electrical"})
    assert res["applied"] and res["filter"]["to_change"] == 4, res  # A1030, A1040, A1050, A1060
    got = p6.sql("SELECT t.task_code FROM TASKACTV a JOIN TASK t ON t.task_id = a.task_id JOIN ACTVCODE c ON "
                 "c.actv_code_id = a.actv_code_id WHERE c.actv_code_name = 'Electrical' ORDER BY 1")
    assert [r[0] for r in got] == ["A1030", "A1040", "A1050", "A1060"]
    # the code filter of where= now finds them
    res = p6.apply("p6_update_udfs", project="DEMO-A",
                   where={"code_type": "Discipline", "code_value": "Electrical"}, set={"udf": "Weight", "value": 5})
    assert res["applied"] and res["filter"]["code_filter"], res
    assert p6.sql("SELECT COUNT(*) FROM UDFVALUE WHERE udf_type_id = 501 AND udf_number = 5") == [(4,)]
    res = p6.apply("p6_move_activities", project="DEMO-A", where={"udf_filter": [{"udf": "Weight", "value": 5}]},
                   exclude=["A1050"], set={"wbs": "ENG"})
    assert res["applied"] and res["filter"]["to_change"] == 3, res
    assert p6.sql("SELECT COUNT(*) FROM TASK WHERE wbs_id = 11 AND task_code IN ('A1030', 'A1040', 'A1060')") == [(3,)]


def test_assignments_by_filter(p6):
    setup(p6)  # ENG on A1010 and A1020
    res = p6.apply("p6_add_assignments", project="DEMO-A", where={"code_prefix": "A10"}, set={"resource": "ENG"})
    assert res["applied"], res
    skipped = {r["item"]["task_code"]: r["skipped"] for r in res["items"] if r.get("skipped")}
    # the completed milestone, the finish milestone and the two activities that already have ENG are left alone
    assert skipped == {"A1000": "completed", "A1050": "milestone", "A1010": "already assigned",
                       "A1020": "already assigned"}, skipped
    assert res["skipped"] == 4
    assert p6.sql("SELECT COUNT(*) FROM TASKRSRC WHERE rsrc_id = 301") == [(5,)]
    res = p6.apply("p6_update_assignments", project="DEMO-A", where={"status": "not_started"},
                   set={"resource": "ENG", "new_resource": "OPS"})
    assert res["applied"] and res["skipped"] == 1, res  # A1050 has no ENG assignment
    assert p6.sql("SELECT COUNT(*) FROM TASKRSRC WHERE rsrc_id = 302") == [(4,)]
    res = p6.apply("p6_delete_assignments", project="DEMO-A", where={"code_prefix": "A10"}, set={"resource": "OPS"})
    assert res["applied"] and res["filter"]["to_change"] == 7 and res["skipped"] == 3, res
    assert p6.sql("SELECT COUNT(*) FROM TASKRSRC WHERE rsrc_id = 302") == [(0,)]
