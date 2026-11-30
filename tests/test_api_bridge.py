"""The bridge to 4.0: the 4.0 refusals of removed forms (B1, B2), the 3.8.0 deprecation notices still in force (B3
to B7), the 4.0 argument names accepted as aliases, detail= and fields= on every activity-row tool (B5 preparation),
the Review tool profile (O2) and the published schemas (O1).

A call with an old form keeps working and gets `deprecations`; a call without one gets exactly what it got before
(the real-data golden check compares the read tools with 3.7.0 byte for byte)."""

from __future__ import annotations

import asyncio
import json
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

RENAMED = "{old} is renamed {new} in 4.0, where {old} stops working: use {new}."


def renamed(old: str, new: str) -> str:
    return RENAMED.format(old=old, new=new)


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


# ----------------------------------------------------------------- B3: one argument vocabulary

def _strip(res: dict) -> dict:
    return {k: v for k, v in res.items() if k not in ("deprecations", "confirmation_token")}


def test_link_items_take_other_project_and_rel_type(p6):
    new = p6.call("p6_add_relationships", project="DEMO-A",
                  items=[{"predecessor_code": "A1010", "successor_code": "A1050", "rel_type": "SS",
                          "other_project": "DEMO-A"}])
    old = p6.call("p6_add_relationships", project="DEMO-A",
                  items=[{"predecessor_code": "A1010", "successor_code": "A1050", "rel_type": "SS",
                          "predecessor_project": "DEMO-A"}])
    assert "deprecations" not in new and old["deprecations"] == [
        renamed("items[].predecessor_project", "items[].other_project")]
    assert _strip(new)["would_do"] == _strip(old)["would_do"]
    both = p6.call("p6_add_relationships", project="DEMO-A",
                   items=[{"predecessor_code": "A1010", "successor_code": "A1050", "other_project": "DEMO-A",
                           "predecessor_project": "DEMO-B"}])
    assert both["would_refuse"] and "differ: give items[].other_project only" in both["items"][0]["error"]
    old = p6.call("p6_delete_relationships", project="DEMO-A",
                  pairs=[{"predecessor_code": "A1010", "successor_code": "A1020", "type": "FS"}])
    new = p6.call("p6_delete_relationships", project="DEMO-A",
                  pairs=[{"predecessor_code": "A1010", "successor_code": "A1020", "rel_type": "FS"}])
    assert old["deprecations"] == [renamed("pairs[].type", "pairs[].rel_type")] and "deprecations" not in new
    assert old["would_do"] == new["would_do"]


def test_activity_items_take_original_and_remaining_days(p6):
    new = p6.call("p6_update_activities", project="DEMO-A",
                  items=[{"task_code": "A1020", "original_days": 12, "remaining_days": 11}])
    old = p6.call("p6_update_activities", project="DEMO-A",
                  items=[{"task_code": "A1020", "original_duration_days": 12, "remaining_duration_days": 11}])
    assert "deprecations" not in new and new["would_do"] == old["would_do"]
    assert old["deprecations"] == [renamed("items[].original_duration_days", "items[].original_days"),
                                   renamed("items[].remaining_duration_days", "items[].remaining_days")]
    same = p6.call("p6_update_activities", project="DEMO-A",
                   items=[{"task_code": "A1020", "original_days": 12, "original_duration_days": 12}])
    assert not same.get("would_refuse")
    both = p6.call("p6_update_activities", project="DEMO-A",
                   items=[{"task_code": "A1020", "original_days": 12, "original_duration_days": 13}])
    assert both["would_refuse"] and "original_days and items[].original_duration_days" in both["items"][0]["error"]


def test_new_activities_take_the_4_0_keys(p6):
    item = {"task_code": "N1", "task_name": "New", "original_days": 2,
            "predecessors": [{"task_code": "A1010", "rel_type": "SS", "lag_days": 1}]}
    old_item = {"task_code": "N1", "task_name": "New", "original_duration_days": 2,
                "predecessors": [{"task_code": "A1010", "type": "SS", "lag_days": 1}]}
    new, old = (p6.call("p6_add_activities", project="DEMO-A", items=[i]) for i in (item, old_item))
    assert "deprecations" not in new and new["would_do"] == old["would_do"]
    assert old["deprecations"] == [renamed("items[].original_duration_days", "items[].original_days"),
                                   renamed("items[].predecessors[].type", "items[].predecessors[].rel_type")]


def test_driving_path_takes_activity(p6):
    new = p6.call("p6_driving_path", project="DEMO-A", activity="A1060")
    old = p6.call("p6_driving_path", project="DEMO-A", target="A1060")
    assert "deprecations" not in new and old.pop("deprecations") == [renamed("target", "activity")]
    assert old == new
    same = p6.call("p6_driving_path", project="DEMO-A", activity="A1060", target="A1060")
    assert same.pop("deprecations") == [renamed("target", "activity")] and same == new
    assert p6.s.REGISTERED["p6_driving_path"]("DEMO-A", "A1060") == new  # positional: the second one is activity
    with pytest.raises(ValueError, match="give activity only"):
        p6.call("p6_driving_path", project="DEMO-A", activity="A1060", target="A1050")
    with pytest.raises(ValueError, match="activity is required"):
        p6.call("p6_driving_path", project="DEMO-A")


# ----------------------------------------------------------------- B6: paging and the baseline choice

def test_compare_projects_takes_baseline_dates(demo):
    new = demo.call("p6_compare_projects", project=UPD, other=PREV, baseline_dates="planned")
    old = demo.call("p6_compare_projects", project=UPD, other=PREV, dates="planned")
    assert "deprecations" not in new and old.pop("deprecations") == [renamed("dates", "baseline_dates")]
    assert old == new and new["dates"] == "planned"
    assert "deprecations" not in demo.call("p6_compare_projects", project=UPD, other=PREV)


@pytest.mark.parametrize("tool,kw,lists", [
    ("p6_progress_check", {}, lambda r: [v["sample"] for v in r["status_checks"].values()]
     + [v["sample"] for v in r["out_of_sequence"].values()]),
    ("p6_float_analysis", {}, lambda r: [b["tf_sample"] for b in r["buckets"]]),
    ("p6_update_integrity", {"other": PREV}, lambda r: [f["sample"] for f in r["flags"].values()]),
])
def test_samples_take_offset_and_limit(demo, tool, kw, lists):
    base = demo.call(tool, project=UPD, **kw)
    assert "deprecations" not in base
    old = demo.call(tool, project=UPD, sample_size=2, **kw)
    new = demo.call(tool, project=UPD, limit=2, **kw)
    assert old.pop("deprecations") == [renamed("sample_size", "limit")] and old == new
    assert all(len(x) <= 2 for x in lists(new))
    skip = demo.call(tool, project=UPD, offset=1, limit=2, **kw)
    assert [x[:1] for x in lists(skip)] == [x[1:2] for x in lists(new)]
    with pytest.raises(ValueError, match="give limit only"):
        demo.call(tool, project=UPD, sample_size=2, limit=3, **kw)


# ----------------------------------------------------------------- B7: health check comparison

def test_health_check_compare_with(p6):
    first = p6.call("p6_health_check", project="DEMO-A")
    assert "compare" not in first and "deprecations" not in first
    res = p6.call("p6_health_check", project="DEMO-A", compare_with="previous")
    cmp_ = res["compare"]
    assert cmp_["before"]["id"] == first["snapshot"]["id"] and cmp_["after"]["id"] == res["snapshot"]["id"]
    old = p6.call("p6_health_check_compare", project="DEMO-A", before=first["snapshot"]["id"],
                  after=res["snapshot"]["id"])
    assert old.pop("deprecations") == [deprecations.HC_COMPARE] and old == cmp_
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


def test_schemas_teach_the_4_0_names_and_keep_the_old_ones_working(server, p6):
    s = _schemas(server)
    for name, props in ((n, sc.get("properties", {})) for n, sc in s.items()):
        for old, new in sys.modules["p6mcp.registry"].HIDDEN_OLD.items():
            assert not (old in props and new in props), (name, old)
    assert "activity" in s["p6_driving_path"]["properties"] and "target" not in s["p6_driving_path"]["properties"]
    assert "limit" in s["p6_progress_check"]["properties"]
    assert "baseline_dates" in s["p6_compare_projects"]["properties"]
    link = s["p6_add_relationships"]["$defs"]["LinkNew"]["properties"]
    assert "other_project" in link and "predecessor_project" not in link
    # the SDK still passes the hidden argument and the old item keys to the tool
    res = asyncio.run(server.mcp.call_tool("p6_driving_path", {"project": "DEMO-A", "target": "A1060"}))
    body = json.loads(res.content[0].text)
    assert body["deprecations"] == [renamed("target", "activity")]
    res = asyncio.run(server.mcp.call_tool("p6_update_activities", {
        "project": "DEMO-A", "items": [{"task_code": "A1020", "original_duration_days": 3}]}))
    body = json.loads(res.content[0].text)
    assert body["deprecations"] == [renamed("items[].original_duration_days", "items[].original_days")]
    assert "orig dur" in body["would_do"][1] or "3" in json.dumps(body["would_do"])


def test_calls_without_old_forms_have_no_deprecations(p6):
    for tool, kw in (("p6_project_summary", {}), ("p6_query_activities", {}), ("p6_critical_path", {}),
                     ("p6_lookahead", {}), ("p6_milestones", {}), ("p6_progress_check", {}),
                     ("p6_float_analysis", {}), ("p6_health_check", {"save_snapshot": False}),
                     ("p6_dangling", {}), ("p6_redundant_links", {}), ("p6_float_origin", {"task_code": "A1020"}),
                     ("p6_driving_path", {"activity": "A1060"}),
                     ("p6_get_relationships", {"task_code": "A1020"})):
        assert "deprecations" not in p6.call(tool, project="DEMO-A", **kw), tool


def test_rename_helpers():
    with pytest.raises(ValueError, match="give new only"):
        deprecations.pick("new", 1, "old", 2)
    assert deprecations.pick("new", None, "old", None, 5) == 5
    assert deprecations.rename_item("x", {"a": "b"}) == "x"
    assert deprecations.rename_item({"b": 1}, {"a": "b"}) == {"b": 1}
    assert deprecations.collecting(lambda: {"x": 1}) == {"x": 1}

    def old_form():
        deprecations.note("n")
        deprecations.note("n")
        return {"x": 1}
    assert deprecations.collecting(old_form) == {"x": 1, "deprecations": ["n"]}
    assert deprecations.collecting(lambda: [1]) == [1]


def test_schemas_have_no_null_branch_and_optional_stays_optional(server, p6):
    s = _schemas(server)
    assert '{"type":"null"}' not in json.dumps(s, separators=(",", ":"))
    risk = s["p6_schedule_risk"]
    assert risk["required"] == ["project"] and "default" not in risk["properties"]["ranges"]
    assert risk["properties"]["ranges"]["items"] == {"$ref": "#/$defs/RiskRange"}
    # the SDK still accepts an explicit null for an optional argument
    res = asyncio.run(server.mcp.call_tool("p6_float_analysis", {"project": "DEMO-A", "limit": 5, "wbs": None}))
    assert json.loads(res.content[0].text)["project"] == "DEMO-A"
