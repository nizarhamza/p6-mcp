"""p6_portfolio (3.8.0) on the public demo: EPS-DEMO holds DEMO-A (make_db, no baseline) and DEMO-SS225 (its
baseline DEMO-SS225_BL and the saved update DEMO-SS225_PREV are baselines, left out). Every row is checked against
the tools it says it follows (p6_project_summary, p6_health_check), the float against test SQL; then sorting,
paging, fields, totals, the projects= mode, a sub-EPS, templates left out, cross-project links, refusals and
nothing written."""

import os
import shutil
import sqlite3

import pytest

from conftest import fingerprint

import make_demo  # noqa: E402  (tests/fixtures is on sys.path, see conftest)

CUR, BL, PREV, EPS = make_demo.PROJ, make_demo.PROJ_BL, make_demo.PROJ_PREV, make_demo.EPS


@pytest.fixture(scope="module")
def demo_build(server, tmp_path_factory):
    work = tmp_path_factory.mktemp("demo_portfolio")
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


def write(demo, sql: str, *args) -> None:
    con = sqlite3.connect(demo.db)
    con.execute(sql, args)
    con.commit()
    con.close()


def test_rows_follow_the_tools(demo):
    before = demo.hash()
    health = os.path.join(demo.logs, "health")
    snaps = set(os.listdir(health)) if os.path.isdir(health) else set()
    r = demo.call("p6_portfolio", eps=EPS, dcma=True)
    assert demo.hash() == before  # read only
    assert (set(os.listdir(health)) if os.path.isdir(health) else set()) == snaps  # no health snapshot saved
    assert (r["total"], r["offset"], r["returned"], r["next_offset"]) == (2, 0, 2, None)
    assert [x["project"] for x in r["rows"]] == ["DEMO-A", CUR]  # baselines left out, EPS order then Project ID
    assert (r["source"], r["eps"], r["sort"], r["engine_version"]) == ("eps=", EPS, "eps", demo.s.ENGINE_VERSION)
    for row in r["rows"]:
        p = row["project"]
        sm = demo.call("p6_project_summary", project=p)
        hc = demo.call("p6_health_check", project=p, save_snapshot=False)
        d, b, cr, pc, cost = sm["dates"], sm["baseline"], sm["critical"], sm["percent_complete"], sm["cost"]
        assert (row["name"], row["eps_id"], row["eps_path"], row["status"]) == (
            sm["project"]["name"], EPS, "Demo EPS", "WS_Open")
        assert (row["data_date"], row["last_schedule_date"], row["start"], row["finish"], row["must_finish"]) == (
            d["data_date"], d["last_schedule_run"], d["activity_start"], d["scheduled_finish"], d["must_finish_by"])
        assert row["finish_vs_must_finish_wd"] == d["finish_vs_must_finish_by_wd"]
        assert (row["baseline"], row["baseline_finish"], row["finish_variance_wd"], row["finish_variance_cd"],
                row["spi"]) == (b["used"], b["finish"], b["finish_variance_wd"], b["finish_variance_cd"],
                                b["spi_units"])
        assert (row["critical"], row["negative_float"], row["open_activities"]) == (
            cr["critical"], cr["negative_float"], sm["activities"]["open"])
        assert (row["pct_complete"], row["pct_basis"]) == (pc["primary_pct"], pc["primary"])
        assert (row["spi_cost"], row["cpi"]) == (cost["spi"], cost["cpi"])
        assert row["stale"] is sm["schedule_state"]["stale"] is False
        assert (row["links_in"], row["links_out"], row["linked_projects"]) == (0, 0, [])
        assert row["dcma"] == {"points": hc["weighted_score"]["points"], "grade": hc["weighted_score"]["grade"],
                               "failed": hc["summary"]["failed"], "bei": hc["checks"]["bei"].get("value"),
                               "bei_pass": hc["checks"]["bei"]["pass"]}
        tf = demo.sql("SELECT MIN(t.total_float_hr_cnt / COALESCE(NULLIF(c.day_hr_cnt, 0), 8)) FROM TASK t "
                      "JOIN PROJECT p ON p.proj_id = t.proj_id LEFT JOIN CALENDAR c ON c.clndr_id = t.clndr_id "
                      "WHERE p.proj_short_name = ? AND t.status_code <> 'TK_Complete' AND t.task_type NOT IN "
                      "('TT_LOE', 'TT_WBS')", p)[0][0]
        assert row["min_float_d"] == round(tf, 2)
    a, cur = r["rows"]
    assert cur["baseline"] == BL and cur["finish_variance_wd"] > 0 and cur["min_float_d"] < 0
    assert a["baseline"] is None and a["finish_variance_wd"] is None and a["spi"] is None
    assert r["totals"] == {"projects": 2, "late_vs_baseline": 1, "no_baseline": 1, "late_vs_must_finish": 1,
                           "negative_float": 1, "behind_spi": 1, "behind_spi_cost": 1, "cpi_below_1": 1, "stale": 0,
                           "links_in": 0, "links_out": 0,
                           "worst_finish_variance": {"project": CUR, "finish_variance_wd": cur["finish_variance_wd"]},
                           "lowest_float": {"project": CUR, "min_float_d": cur["min_float_d"]}}
    assert r["notes"] == ["1 of 2 projects have no project baseline: their finish variance and SPI are null (set one "
                          "in P6)."]


def test_sort_paging_and_fields(demo):
    full = demo.call("p6_portfolio", eps=EPS)
    assert all(x["dcma"] is None for x in full["rows"]) and full["engine_version"] is None  # dcma opt-in
    by = {x["project"]: x for x in full["rows"]}
    def order(sort: str) -> list:
        return [x["project"] for x in demo.call("p6_portfolio", eps=EPS, sort=sort)["rows"]]
    assert order("float") == order("finish_variance") == order("spi") == [CUR, "DEMO-A"]  # nulls last
    assert order("project") == ["DEMO-A", CUR]
    page = demo.call("p6_portfolio", eps=EPS, sort="float", offset=1, limit=1, dcma=True)
    assert (page["total"], page["offset"], page["returned"], page["next_offset"]) == (2, 1, 1, None)
    assert page["rows"][0]["project"] == "DEMO-A" and page["rows"][0]["dcma"]["grade"]  # DCMA for the page rows
    assert page["totals"] == full["totals"]  # totals cover every project, any page
    first = demo.call("p6_portfolio", eps=EPS, limit=1)
    assert first["next_offset"] == 1 and first["rows"] == full["rows"][:1]
    slim = demo.call("p6_portfolio", eps=EPS, fields=["finish_variance_wd", "spi"])
    assert slim["rows"] == [{"project": p, "finish_variance_wd": by[p]["finish_variance_wd"], "spi": by[p]["spi"]}
                            for p in ("DEMO-A", CUR)]
    assert demo.call("p6_portfolio", eps=EPS, fields="stale")["rows"][0] == {"project": "DEMO-A", "stale": False}


def test_projects_mode_sub_eps_templates_and_links(demo):
    # projects=: any project named, baselines included, one row each in EPS order
    r = demo.call("p6_portfolio", projects=[CUR, BL])
    assert r["source"] == "projects=" and r["eps"] is None and [x["project"] for x in r["rows"]] == [CUR, BL]
    assert r["rows"][1]["baseline"] is None  # a baseline has no baseline of its own
    # a sub-EPS: DEMO-A moves under EPS-SUB, below EPS-DEMO
    write(demo, "INSERT INTO PROJECT (proj_id, project_flag, proj_short_name, clndr_id) VALUES (50, 'N', 'EPS-SUB', 1)")
    write(demo, "INSERT INTO PROJWBS (wbs_id, proj_id, obs_id, seq_num, proj_node_flag, wbs_short_name, wbs_name, "
                "parent_wbs_id, status_code) VALUES (900, 50, 1, 5, 'Y', 'EPS-SUB', 'Sub EPS', 1, 'WS_Open')")
    write(demo, "UPDATE PROJWBS SET parent_wbs_id = 900 WHERE proj_id = 2 AND proj_node_flag = 'Y'")
    r = demo.call("p6_portfolio", eps=EPS)
    assert [(x["project"], x["eps_id"], x["eps_path"]) for x in r["rows"]] == [
        (CUR, EPS, "Demo EPS"), ("DEMO-A", "EPS-SUB", "Demo EPS > Sub EPS")]  # EPS tree order
    assert [x["project"] for x in demo.call("p6_portfolio", eps="EPS-SUB")["rows"]] == ["DEMO-A"]
    # a cross-project link: DEMO-A's last activity drives the first milestone of DEMO-SS225
    ms = demo.sql("SELECT t.task_id FROM TASK t JOIN PROJECT p ON p.proj_id = t.proj_id WHERE p.proj_short_name = ? "
                  "AND t.task_code = 'MS-1000'", CUR)[0][0]
    write(demo, "INSERT INTO TASKPRED (task_pred_id, task_id, pred_task_id, proj_id, pred_proj_id, pred_type, "
                "lag_hr_cnt) VALUES (9001, ?, 106, (SELECT proj_id FROM TASK WHERE task_id = ?), 2, 'PR_FS', 0)",
          ms, ms)
    rows = {x["project"]: x for x in demo.call("p6_portfolio", eps=EPS)["rows"]}
    assert (rows["DEMO-A"]["links_out"], rows["DEMO-A"]["links_in"], rows["DEMO-A"]["linked_projects"]) == (1, 0, [CUR])
    assert (rows[CUR]["links_in"], rows[CUR]["links_out"], rows[CUR]["linked_projects"]) == (1, 0, ["DEMO-A"])
    assert demo.call("p6_portfolio", eps=EPS)["totals"]["links_in"] == 1
    # a template project is left out of an EPS, as p6_list_projects exclude_templates; named, it is shown
    write(demo, "UPDATE PROJWBS SET status_code = 'WS_Template' WHERE proj_id = 2 AND proj_node_flag = 'Y'")
    assert [x["project"] for x in demo.call("p6_portfolio", eps=EPS)["rows"]] == [CUR]
    assert demo.call("p6_portfolio", projects=["DEMO-A"])["rows"][0]["status"] == "WS_Template"


def test_refusals(demo):
    def bad(match, **kw):
        with pytest.raises(ValueError, match=match):
            demo.s.p6_portfolio(**kw)
    bad("one of them")
    bad("one of them", eps=EPS, projects=[CUR])
    bad("given twice", projects=[CUR, CUR])
    bad("Project not found", projects=[CUR, "NOPE"])
    bad("EPS node", projects=[EPS])
    bad("a list of Project IDs", projects=CUR)
    bad("is empty", projects=[])
    bad("sort must be one of", eps=EPS, sort="name")
    bad("Unknown fields", eps=EPS, fields=["nope"])
    bad("not found", eps="NOPE")
    bad("offset", eps=EPS, offset=-1)
    empty = demo.call("p6_portfolio", projects=[CUR], offset=5)
    assert (empty["total"], empty["returned"], empty["rows"], empty["next_offset"]) == (1, 0, [], None)


def test_portfolio_cap(demo, monkeypatch):
    import p6mcp.tools.reporting as rep
    monkeypatch.setattr(rep, "PORTFOLIO_MAX", 1)
    with pytest.raises(ValueError, match="at most 1 projects"):
        demo.s.p6_portfolio(eps=EPS)
    assert demo.call("p6_portfolio", projects=[CUR])["total"] == 1
