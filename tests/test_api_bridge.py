"""The bridge to 4.0: the 4.0 refusals of removed forms (B1, B2), the 3.8.0 deprecation notices still in force (B3
to B7), the 4.0 argument names accepted as aliases, detail= and fields= on every activity-row tool (B5 preparation),
the Review tool profile (O2) and the published schemas (O1).

A call with an old form keeps working and gets `deprecations`; a call without one gets exactly what it got before
(the real-data golden check compares the read tools with 3.7.0 byte for byte)."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import sys

import pytest

from conftest import fingerprint
from p6mcp import config, deprecations, policy, settings_logic

import make_demo  # noqa: E402  (tests/fixtures is on sys.path, see conftest)

UPD, PREV = make_demo.PROJ, make_demo.PROJ_PREV


def keys(server, name: str) -> tuple:
    """A row key tuple of a tool module, read through the server fixture (importing p6mcp.tools at collection would
    build the server's startup settings before conftest points them at the test configuration)."""
    module, attr = name.split(".")
    return getattr(sys.modules[f"p6mcp.tools.{module}"], attr)


@pytest.fixture(scope="module")
def demo_db(server, tmp_path_factory):
    work = tmp_path_factory.mktemp("demo_bridge")
    db = str(work / "demo.db")
    make_demo.build_db(db, str(work))
    return db


@pytest.fixture
def demo(p6, demo_db):
    """The public demo: an update and its previous update (p6_compare_projects, p6_update_integrity)."""
    shutil.copyfile(demo_db, p6.db)
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    return p6


def sdk_error(server, tool: str, args: dict) -> str:
    """The message of the error a client gets for this call through the SDK."""
    with pytest.raises(Exception) as e:
        asyncio.run(server.mcp.call_tool(tool, args))
    assert type(e.value).__name__ == "ToolError"
    return str(e.value)


# ----------------------------------------------------------------- B1: the confirm alias, refused in 4.0

def test_confirm_is_refused_and_writes_nothing(p6):
    args = {"project": "DEMO-A", "items": [{"task_code": "A1020", "task_name": "Renamed once"}]}
    dry = p6.call("p6_update_activities", **args)
    assert "deprecations" not in dry
    for value in (True, False):
        with pytest.raises(ValueError, match="confirm was removed in 4.0: apply a write with dry_run=false"):
            p6.call("p6_update_activities", **args, confirm=value, confirmation_token=dry["confirmation_token"])
    assert p6.call("p6_get_activity", project="DEMO-A", task_code="A1020")["task_name"] != "Renamed once"
    done = p6.apply("p6_update_activities", **args)
    assert done["applied"] is True and "deprecations" not in done


def test_confirm_is_refused_through_the_sdk_and_left_out_of_the_schema(server, p6):
    assert all("confirm" not in sc.get("properties", {}) for sc in _schemas(server).values())
    assert "confirm was removed in 4.0" in sdk_error(server, "p6_update_activities", {
        "project": "DEMO-A", "items": [{"task_code": "A1020", "task_name": "X"}], "confirm": True})


def test_no_docstring_or_message_teaches_confirm(server):
    for name, fn in server.REGISTERED.items():
        assert "confirm=" not in (fn.__doc__ or ""), name
    with open(deprecations.__file__.replace("deprecations.py", "locales/tools/fr.json"), encoding="utf-8") as fh:
        fr = json.load(fh)
    assert [k for k in fr if "confirm=" in k] == []


# ----------------------------------------------------------------- B2: the singular write tools, removed in 4.0

@pytest.mark.parametrize("tool,batch,arg", [
    ("p6_add_relationship", "p6_add_relationships", "items"),
    ("p6_update_relationship", "p6_update_relationships", "items"),
    ("p6_delete_relationship", "p6_delete_relationships", "pairs"),
    ("p6_update_activity", "p6_update_activities", "items"),
    ("p6_update_assignment", "p6_update_assignments", "items"),
    ("p6_update_udf", "p6_update_udfs", "items"),
])
def test_removed_tools_answer_with_their_batch_tool(server, p6, tool, batch, arg):
    assert tool not in server.REGISTERED and tool not in server.LISTED
    assert tool not in {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert sdk_error(server, tool, {"project": "DEMO-A"}) == (
        f"{tool} was removed in 4.0: use {batch} with {arg}=[...] (one entry for a single edit).")


def test_removed_tool_refusal_follows_the_language(server, p6, monkeypatch):
    monkeypatch.setenv("P6MCP_TOOL_LANGUAGE", "fr")
    assert sdk_error(server, "p6_update_udf", {}).startswith("p6_update_udf a été supprimé en 4.0 : utilisez "
                                                           "p6_update_udfs avec items=[...]")


def test_an_unknown_tool_still_gets_the_sdk_answer(server, p6):
    assert "Unknown tool" in sdk_error(server, "p6_nope", {})


# ----------------------------------------------------------------- B3: one argument vocabulary, old names refused

def gone(old: str, new: str) -> str:
    return f"{old} was renamed {new} in 4.0: use {new}."


def test_link_items_take_other_project_and_rel_type_only(p6):
    new = p6.call("p6_add_relationships", project="DEMO-A",
                  items=[{"predecessor_code": "A1010", "successor_code": "A1050", "rel_type": "SS",
                          "other_project": "DEMO-A"}])
    assert not new.get("would_refuse") and "deprecations" not in new
    old = p6.call("p6_add_relationships", project="DEMO-A",
                  items=[{"predecessor_code": "A1010", "successor_code": "A1050", "rel_type": "SS",
                          "predecessor_project": "DEMO-A"}])
    assert old["would_refuse"] and "confirmation_token" not in old
    assert gone("items[].predecessor_project", "items[].other_project") in old["items"][0]["error"]
    old = p6.call("p6_delete_relationships", project="DEMO-A",
                  pairs=[{"predecessor_code": "A1010", "successor_code": "A1020", "type": "FS"}])
    assert old["would_refuse"] and gone("pairs[].type", "pairs[].rel_type") in old["items"][0]["error"]


def test_activity_items_take_original_and_remaining_days_only(p6):
    new = p6.call("p6_update_activities", project="DEMO-A",
                  items=[{"task_code": "A1020", "original_days": 12, "remaining_days": 11}])
    assert not new.get("would_refuse")
    for key, name in (("original_duration_days", "original_days"), ("remaining_duration_days", "remaining_days")):
        old = p6.call("p6_update_activities", project="DEMO-A", items=[{"task_code": "A1020", key: 12}])
        assert old["would_refuse"] and gone(f"items[].{key}", f"items[].{name}") in old["items"][0]["error"]


def test_new_activities_take_the_4_0_keys_only(p6):
    item = {"task_code": "N1", "task_name": "New", "original_days": 2,
            "predecessors": [{"task_code": "A1010", "rel_type": "SS", "lag_days": 1}]}
    assert not p6.call("p6_add_activities", project="DEMO-A", items=[item]).get("would_refuse")
    olds = (({"task_code": "N1", "task_name": "New", "original_duration_days": 2},
             gone("items[].original_duration_days", "items[].original_days")),
            ({**item, "predecessors": [{"task_code": "A1010", "type": "SS"}]},
             gone("items[].predecessors[].type", "items[].predecessors[].rel_type")))
    for old_item, why in olds:
        try:
            res = p6.call("p6_add_activities", project="DEMO-A", items=[old_item])
        except ValueError as e:
            assert why in str(e)
        else:
            assert res["would_refuse"] and why in json.dumps(res, ensure_ascii=False)


def test_driving_path_takes_activity_only(p6):
    new = p6.call("p6_driving_path", project="DEMO-A", activity="A1060")
    assert "deprecations" not in new
    assert p6.s.REGISTERED["p6_driving_path"]("DEMO-A", "A1060") == new  # positional: the second one is activity
    with pytest.raises(ValueError, match="target was renamed activity in 4.0: use activity"):
        p6.call("p6_driving_path", project="DEMO-A", target="A1060")
    with pytest.raises(ValueError, match="activity is required"):
        p6.call("p6_driving_path", project="DEMO-A")


def test_status_and_fragnet_type_take_names(p6):
    res = p6.call("p6_query_activities", project="DEMO-A", status="in_progress")
    assert res["total"] == 1 and {r["status_code"] for r in res["rows"]} == {"TK_Active"}  # codes out
    with pytest.raises(ValueError, match='status takes names in 4.0: use status="in_progress" for TK_Active'):
        p6.call("p6_query_activities", project="DEMO-A", status="TK_Active")
    edit = {"op": "add_activity", "task_code": "F1", "task_name": "Gate", "task_type": "start_milestone"}
    assert "F1 (TT_Mile" in json.dumps(p6.call("p6_schedule_whatif", project="DEMO-A", edits=[edit]))
    with pytest.raises(ValueError, match='task_type takes names in 4.0: use task_type="finish_milestone"'):
        p6.call("p6_schedule_whatif", project="DEMO-A", edits=[{**edit, "task_type": "TT_FinMile"}])


# ----------------------------------------------------------------- B4: days by default, hours with explain=True

HOUR_TOOLS = [  # detail="full": the keys are there even when null
    ("p6_get_activity", {"task_code": "A1020", "detail": "full"}, ("lag_h",)),
    ("p6_get_relationships", {"task_code": "A1020", "detail": "full"}, ("lag_h",)),
    ("p6_critical_path", {"detail": "full"}, ("threshold_h",)),
    ("p6_project_summary", {}, ("threshold_h",)),
    ("p6_driving_path", {"activity": "A1060", "detail": "full"}, ("gap_h", "tolerance_h")),
    ("p6_float_origin", {"task_code": "A1020", "detail": "full"}, ("tolerance_h",)),
]


def _keys(obj) -> set:
    if isinstance(obj, dict):
        return set(obj) | {k for v in obj.values() for k in _keys(v)}
    if isinstance(obj, list):
        return {k for v in obj for k in _keys(v)}
    return set()


@pytest.mark.parametrize("tool,kw,hours", HOUR_TOOLS)
def test_hour_fields_only_with_explain(p6, tool, kw, hours):
    days = _keys(p6.call(tool, project="DEMO-A", **kw))
    both = _keys(p6.call(tool, project="DEMO-A", explain=True, **kw))
    assert not days & set(hours) and set(hours) <= both
    assert {h[:-2] + "_d" for h in hours} <= days  # each hour field has its day field by default


def test_brief_rows_keep_the_hours_asked_for(p6):
    act = p6.call("p6_get_activity", project="DEMO-A", task_code="A1020", explain=True)
    assert act["predecessors"] and all("lag_h" in r and "direction" not in r for r in act["predecessors"])


def test_threshold_and_tolerance_in_days(p6):
    con = sqlite3.connect(p6.db)
    con.execute("UPDATE PROJECT SET critical_path_type = 'CT_TotFloat', critical_drtn_hr_cnt = 16 "
                "WHERE proj_short_name = 'DEMO-A'")
    con.commit()
    con.close()
    cp = p6.call("p6_critical_path", project="DEMO-A", explain=True)
    assert cp["threshold_h"] == 16 and cp["threshold_d"] == 2
    assert p6.call("p6_project_summary", project="DEMO-A")["critical"]["threshold_d"] == 2
    assert p6.call("p6_driving_path", project="DEMO-A", activity="A1060")["tolerance_d"] == round(5 / 60 / 8, 4)


# ----------------------------------------------------------------- B6: paging, defaults, baseline choice, timestamps

def test_compare_projects_takes_baseline_dates_only(demo):
    new = demo.call("p6_compare_projects", project=UPD, other=PREV, baseline_dates="planned")
    assert "deprecations" not in new and new["dates"] == "planned"
    assert demo.call("p6_compare_projects", project=UPD, other=PREV)["dates"] == "current"
    with pytest.raises(ValueError, match="dates was renamed baseline_dates in 4.0"):
        demo.call("p6_compare_projects", project=UPD, other=PREV, dates="planned")


@pytest.mark.parametrize("tool,kw,lists", [
    ("p6_progress_check", {}, lambda r: [v["sample"] for v in r["status_checks"].values()]
     + [v["sample"] for v in r["out_of_sequence"].values()]),
    ("p6_float_analysis", {}, lambda r: [b["tf_sample"] for b in r["buckets"]]),
    ("p6_update_integrity", {"other": PREV}, lambda r: [f["sample"] for f in r["flags"].values()]),
])
def test_samples_take_offset_and_limit_only(demo, tool, kw, lists):
    new = demo.call(tool, project=UPD, limit=2, **kw)
    assert "deprecations" not in new and all(len(x) <= 2 for x in lists(new))
    skip = demo.call(tool, project=UPD, offset=1, limit=2, **kw)
    assert [x[:1] for x in lists(skip)] == [x[1:2] for x in lists(new)]
    with pytest.raises(ValueError, match="sample_size was renamed limit in 4.0: use limit"):
        demo.call(tool, project=UPD, sample_size=2, **kw)


def test_group_summary_leaves_completed_out_by_default(p6):
    default = p6.call("p6_group_summary", project="DEMO-A")
    every = p6.call("p6_group_summary", project="DEMO-A", include_completed=True)
    assert "TK_Complete" not in {r["group"] for r in default["rows"]}
    assert every["totals"]["activities"] == default["totals"]["activities"] + 1


def test_server_timestamps_are_iso_with_t(p6):
    p6.apply("p6_update_activities", project="DEMO-A", items=[{"task_code": "A1020", "task_name": "Stamped"}])
    rows = p6.call("p6_edit_log", limit=5)["rows"]
    assert rows and all(r["ts"][10] == "T" for r in rows)
    backups = p6.call("p6_list_backups")["rows"]
    assert backups and all(b["taken_at"][10] == "T" for b in backups)
    act = p6.call("p6_get_activity", project="DEMO-A", task_code="A1020")
    assert act["early_start_date"][10] == " "  # P6's own dates keep P6's form
    edited = p6.call("p6_project_summary", project="DEMO-A")["schedule_state"]["edited_since_last_schedule"]
    assert edited is None or edited["at"][10] == "T"


# ----------------------------------------------------------------- B7: health check comparison

def test_health_check_compare_with(p6):
    first = p6.call("p6_health_check", project="DEMO-A")
    assert "compare" not in first and "deprecations" not in first
    res = p6.call("p6_health_check", project="DEMO-A", compare_with="previous")
    cmp_ = res["compare"]
    assert cmp_["before"]["id"] == first["snapshot"]["id"] and cmp_["after"]["id"] == res["snapshot"]["id"]
    assert sdk_error(p6.s, "p6_health_check_compare", {"project": "DEMO-A"}).startswith(
        "p6_health_check_compare was removed in 4.0: use p6_health_check(project, compare_with=...)")
    snap_id = first["snapshot"]["id"]
    bad = p6.call("p6_health_check", project="DEMO-A", compare_with="nope")  # the check stands, compare says why
    assert bad["score"] and list(bad["compare"]) == ["error"]
    assert re.search(f"no health snapshot 'nope'; the latest ones of DEMO-A: .*{snap_id}", bad["compare"]["error"])
    with pytest.raises(ValueError, match="leave check out"):
        p6.call("p6_health_check", project="DEMO-A", check="logic", compare_with="latest")
    assert "reference" in p6.call("p6_health_check", project="DEMO-A", save_snapshot=False, explain=True)


# ----------------------------------------------------------------- B5 preparation: detail= and fields=

ROW_TOOLS = [
    ("p6_driving_path", {"activity": "A1060"}, "analysis.DRIVING_ROW", ("task_code",)),
    ("p6_float_origin", {"task_code": "A1020"}, "analysis.FLOAT_ORIGIN_ROW", ("task_code",)),
    ("p6_get_relationships", {"task_code": "A1020"}, "read.REL_ROW", ("task_pred_id",)),
    ("p6_dangling", {"sql": "UPDATE TASKPRED SET pred_type = 'PR_SS' WHERE task_pred_id = 207"},
     "analysis.DANGLING_ROW", ("kind", "task_code")),
    ("p6_compare_projects", {"other": PREV}, "compare.COMPARE_ACT_ROW", ("change", "task_code")),
    ("p6_compare_projects", {"other": PREV, "section": "relationships"}, "compare.COMPARE_REL_ROW",
     ("change", "pred_code", "succ_code", "type")),
    ("p6_redundant_links", {}, "analysis.REDUNDANT_ROW", ("task_pred_id",)),
    ("p6_milestones", {}, "reporting.MILESTONE_ROW", ("task_code",)),
]


@pytest.mark.parametrize("tool,kw,allowed,ids", ROW_TOOLS)
def test_detail_and_fields_on_every_activity_row_tool(request, server, p6, tool, kw, allowed, ids):
    """Rows of the synthetic project (the demo update for the comparison): every key declared, brief = full rows
    without nulls, fields= = the ID keys plus the keys named, nothing else of the result changes."""
    allowed = keys(server, allowed)
    project = "DEMO-A"
    if "other" in kw:
        request.getfixturevalue("demo")
        project = UPD
    if "sql" in kw:  # a dangling finish (as tests/test_network_reports.py makes one)
        con = sqlite3.connect(p6.db)
        con.execute(kw["sql"])
        con.commit()
        con.close()
    kw = {k: v for k, v in kw.items() if k != "sql"}
    full = p6.call(tool, project=project, **kw)
    assert full["rows"] and "deprecations" not in full
    for r in full["rows"]:
        assert set(r) <= set(allowed), set(r) - set(allowed)
    brief = p6.call(tool, project=project, detail="brief", **kw)
    assert brief["rows"] == [{k: v for k, v in r.items() if v is not None} for r in full["rows"]]
    pick = [k for k in allowed if k not in ids][-2:]
    some = p6.call(tool, project=project, fields=pick, **kw)
    assert some["rows"] == [{k: r[k] for k in [*ids, *pick] if k in r} for r in full["rows"]]
    rest = lambda r: {k: v for k, v in r.items() if k != "rows"}  # noqa: E731
    assert rest(some) == rest(full)
    with pytest.raises(ValueError, match="Unknown field"):
        p6.call(tool, project=project, fields=["nope"], **kw)


def test_detail_and_fields_on_update_integrity(server, demo):
    row, ids = keys(server, "compare.INTEGRITY_ROW"), keys(server, "compare.INTEGRITY_IDS")
    full = demo.call("p6_update_integrity", project=UPD, other=PREV)
    rows = [r for f in full["flags"].values() for r in f["sample"]]
    assert rows and all(set(r) <= set(row) for r in rows)
    brief = demo.call("p6_update_integrity", project=UPD, other=PREV, detail="brief")
    assert [r for f in brief["flags"].values() for r in f["sample"]] == [
        {k: v for k, v in r.items() if v is not None} for r in rows]
    some = demo.call("p6_update_integrity", project=UPD, other=PREV, fields=["before"])
    assert [r for f in some["flags"].values() for r in f["sample"]] == [
        {k: r[k] for k in [*ids, "before"] if k in r} for r in rows]
    page = demo.call("p6_update_integrity", project=UPD, other=PREV, flag="duration_cut", fields=["critical_before"])
    assert page["rows"] and all(set(r) == {"task_code", "critical_before"} for r in page["rows"])


# ----------------------------------------------------------------- O2: the Review profile

def test_review_profile_lists_read_and_report_tools_only():
    assert config.TOOL_PROFILES == policy.PROFILES == ("basic", "review", "full")
    listed = {t for t in policy.TOOL_KIND if policy.listed(t, "review", True)}
    assert listed == policy.REVIEW_TOOLS
    assert {"p6_health_check", "p6_compare_projects", "p6_schedule_risk", "p6_export_dashboard",
            "p6_export_lookahead", "p6_diagnose"} <= listed
    assert not listed & {"p6_sql_select", "p6_export_xer", "p6_inspect_xer", "p6_use_database", "p6_list_backups",
                         "p6_edit_log", "p6_eppm_status", "p6_eppm_pull", "p6_pmdb_refresh"}
    assert not listed & policy.SHOP_TOOLS
    assert all(policy.kind(t) in (policy.READ, policy.FILE) for t in listed)
    assert "Review tool profile" in policy.refusal("p6_sql_select", "review", True)
    assert "Review tool profile" in policy.refusal("p6_update_activities", "review", True)
    assert policy.write_refusal("review", True) == policy.write_refusal("basic", True)
    assert policy.refusal("p6_export_dashboard", "review", False) is None
    rows = settings_logic.tool_rows("review", True)
    assert {r["tool"] for r in rows if r["available"]} == policy.REVIEW_TOOLS


def test_review_profile_in_config_and_the_server(p6, tmp_path):
    raw = config.validate(dict(config.DEFAULTS, tool_profile="review"))
    assert raw["tool_profile"] == "review"
    p6.set(tool_profile="review")
    assert p6.call("p6_health_check", project="DEMO-A", save_snapshot=False)["project"] == "DEMO-A"
    with pytest.raises(ValueError, match="Review tool profile"):
        p6.call("p6_sql_select", sql="SELECT 1")
    with pytest.raises(ValueError, match="Review tool profile"):
        p6.call("p6_update_activities", project="DEMO-A", items=[{"task_code": "A1020", "task_name": "X"}])


# ----------------------------------------------------------------- O1: the published schemas

def _schemas(server) -> dict:
    return {t.name: t.model_dump(by_alias=True, exclude_none=True)["inputSchema"]
            for t in asyncio.run(server.mcp.list_tools())}


def test_schemas_teach_the_4_0_names_and_the_old_ones_get_the_refusal(server, p6):
    s = _schemas(server)
    for name, props in ((n, sc.get("properties", {})) for n, sc in s.items()):
        for old, new in sys.modules["p6mcp.registry"].HIDDEN_OLD.items():
            assert not (old in props and new in props), (name, old)
    assert "activity" in s["p6_driving_path"]["properties"] and "target" not in s["p6_driving_path"]["properties"]
    assert "limit" in s["p6_progress_check"]["properties"]
    assert "baseline_dates" in s["p6_compare_projects"]["properties"]
    link = s["p6_add_relationships"]["$defs"]["LinkNew"]["properties"]
    assert "other_project" in link and "predecessor_project" not in link
    # the SDK still passes the hidden argument and the old item keys to the tool, which refuses them by name
    assert sdk_error(server, "p6_driving_path", {"project": "DEMO-A", "target": "A1060"}).endswith(
        "target was renamed activity in 4.0: use activity.")
    res = asyncio.run(server.mcp.call_tool("p6_update_activities", {
        "project": "DEMO-A", "items": [{"task_code": "A1020", "original_duration_days": 3}]}))
    body = json.loads(res.content[0].text)
    assert body["would_refuse"] and gone("items[].original_duration_days", "items[].original_days") in json.dumps(
        body["items"])


def test_calls_without_old_forms_have_no_deprecations(p6):
    for tool, kw in (("p6_project_summary", {}), ("p6_query_activities", {}), ("p6_critical_path", {}),
                     ("p6_lookahead", {}), ("p6_milestones", {}), ("p6_progress_check", {}),
                     ("p6_float_analysis", {}), ("p6_health_check", {"save_snapshot": False}),
                     ("p6_dangling", {}), ("p6_redundant_links", {}), ("p6_float_origin", {"task_code": "A1020"}),
                     ("p6_driving_path", {"activity": "A1060"}),
                     ("p6_get_relationships", {"task_code": "A1020"})):
        assert "deprecations" not in p6.call(tool, project="DEMO-A", **kw), tool


def test_rename_helpers():
    for new in (None, 2):
        with pytest.raises(ValueError, match="old was renamed new in 4.0: use new."):
            deprecations.pick("new", new, "old", 2)
    assert deprecations.pick("new", None, "old", None, 5) == 5 and deprecations.pick("new", 3, "old", None, 5) == 3
    assert deprecations.rename_item("x", {"a": "b"}) == "x"
    assert deprecations.rename_item({"b": 1}, {"a": "b"}) == {"b": 1}
    with pytest.raises(ValueError, match=r"items\[\]\.a was renamed items\[\]\.b in 4.0"):
        deprecations.rename_item({"a": 1}, {"a": "b"}, "items[].")
    assert not hasattr(deprecations, "collecting") and not hasattr(deprecations, "note")  # no notices in 4.0


def test_schemas_have_no_null_branch_and_optional_stays_optional(server, p6):
    s = _schemas(server)
    assert '{"type":"null"}' not in json.dumps(s, separators=(",", ":"))
    risk = s["p6_schedule_risk"]
    assert risk["required"] == ["project"] and "default" not in risk["properties"]["ranges"]
    assert risk["properties"]["ranges"]["items"] == {"$ref": "#/$defs/RiskRange"}
    # the SDK still accepts an explicit null for an optional argument
    res = asyncio.run(server.mcp.call_tool("p6_float_analysis", {"project": "DEMO-A", "limit": 5, "wbs": None}))
    assert json.loads(res.content[0].text)["project"] == "DEMO-A"
