"""p6_export_html_dashboard on the synthetic database: refusals and policy, the page (complete, offline, data embedded
safely, fonts and licences shipped, layout rules) and its figures against the product's own.

Fixture: DEMO-A enriched by test_cost_ev.setup (ENG labor on A1010 and A1020, a material and a nonlabor
assignment, expenses, baseline DEMO-A-BL one week earlier). Oracles: p6_project_summary (planned % and SPI in units,
finish variance, cost BAC, CPI and EAC), the TASK, TASKRSRC and TASKPRED rows, and the dataset's own totals (every
curve adds up to them).
"""

import base64
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess

import pytest

from conftest import fingerprint
from test_cost_ev import setup


def fields() -> dict:
    """Column index of each activity field (imported on use: p6mcp is imported after the session fixture set its
    configuration)."""
    from p6mcp.core.htmldash.extract import FIELDS
    return {f: i for i, f in enumerate(FIELDS)}


def embedded(page: str) -> dict:
    m = re.search(r"<script>window\.P6DASH = (.*?);</script>", page, re.S)
    assert m, "data script missing"
    value = json.loads(m.group(1).replace("<\\/", "</").replace("<\\!--", "<!--"))
    if isinstance(value, str):  # gzip + base64
        value = json.loads(gzip.decompress(base64.b64decode(value)).decode("utf-8"))
    return value


def export(p6, tmp_path, name="d.html", **kw) -> tuple[dict, str, dict]:
    path = str(tmp_path / name)
    res = p6.call("p6_export_html_dashboard", project="DEMO-A", path=path, **kw)
    page = open(path, encoding="utf-8").read()
    return res, page, embedded(page)


def add_codes(p6) -> None:
    """Activity code type Phase: A1010 = DES, A1020 = BLD, the others not coded."""
    con = sqlite3.connect(p6.db)
    con.execute("INSERT INTO ACTVTYPE (actv_code_type_id, seq_num, actv_code_type, proj_id, actv_code_type_scope) "
                "VALUES (1, 1, 'Phase', 2, 'AS_Project')")
    con.executemany("INSERT INTO ACTVCODE (actv_code_id, actv_code_type_id, short_name, actv_code_name, seq_num) "
                    "VALUES (?, 1, ?, ?, ?)", [(11, "DES", "Design", 1), (12, "BLD", "Build", 2)])
    con.executemany("INSERT INTO TASKACTV (task_id, actv_code_type_id, actv_code_id, proj_id) VALUES (?, 1, ?, 2)",
                    [(102, 11), (103, 12)])
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


def test_policy_and_refusals(p6, tmp_path):
    from p6mcp import policy
    assert policy.TOOL_KIND["p6_export_html_dashboard"] == policy.FILE
    assert "p6_export_html_dashboard" in policy.REVIEW_FILE_TOOLS | policy.LOCAL_PATH_TOOLS
    assert policy.REMOTE_DOWNLOAD_TOOLS["p6_export_html_dashboard"] == (".html",)
    assert policy.remote_kind("p6_export_html_dashboard") == "read"
    assert not policy.listed("p6_export_html_dashboard", "basic", True)
    out = tmp_path / "out"
    out.mkdir()
    for kw, why in (({"path": str(out / "d.xlsx")}, "must end with .html"),
                    ({"codes": [" "]}, "codes must list"),
                    ({"near_critical_days": float("nan")}, "0 or more"),
                    ({"project": "NOPE"}, "NOPE")):
        with pytest.raises(ValueError, match=why):
            p6.call("p6_export_html_dashboard", **{"project": "DEMO-A", "path": str(out / "d.html"), **kw})
    # the bare fixture has expenses and no budgeted units: auto weighs by cost (expenses are budgeted cost)
    side = tmp_path / "side"
    side.mkdir()
    assert p6.call("p6_export_html_dashboard", project="DEMO-A",
                   path=str(side / "d.html"))["weight"] == "Budgeted cost"
    # no budgeted units or cost at all: auto says which weights still work
    from test_cost_ev import sql
    sql(p6, "DELETE FROM PROJCOST")
    with pytest.raises(ValueError, match="pass weight duration, equal"):
        p6.call("p6_export_html_dashboard", project="DEMO-A", path=str(out / "d.html"))
    assert not os.listdir(out)
    before = p6.hash()
    path = str(out / "d.html")
    p6.call("p6_export_html_dashboard", project="DEMO-A", path=path, weight="equal")
    assert p6.hash() == before and os.listdir(out) == ["d.html"]  # no .tmp left, the database never written
    with pytest.raises(ValueError, match="already exists"):
        p6.call("p6_export_html_dashboard", project="DEMO-A", path=path, weight="equal")
    assert p6.call("p6_export_html_dashboard", project="DEMO-A", path=path, weight="equal",
                   overwrite=True)["path"] == path
    p6.set(tool_profile="basic")
    try:
        with pytest.raises(ValueError, match="not available in the Basic tool profile"):
            p6.call("p6_export_html_dashboard", project="DEMO-A", path=path, weight="equal", overwrite=True)
    finally:
        p6.set(tool_profile="full")  # the server is shared by the session: its prompts follow the profile


def test_figures_match_the_product(p6, tmp_path):
    setup(p6)
    con = sqlite3.connect(p6.db)  # the scheduled finishes P6 writes at F9 (the fixture leaves them empty)
    con.execute("UPDATE PROJECT SET scd_end_date = (SELECT MAX(early_end_date) FROM TASK t WHERE t.proj_id = "
                "PROJECT.proj_id) WHERE proj_id IN (2, 3)")
    con.commit()
    con.close()
    res, page, d = export(p6, tmp_path)
    s = p6.call("p6_project_summary", project="DEMO-A")
    b, c, h = s["baseline"], s["cost"], res["headline"]
    t = d["totals"]
    assert d["meta"]["weight"]["measure"] == "units" and res["weight"] == d["meta"]["weight"]["label"]
    assert res["baseline"] == d["baseline"]["id"] == "DEMO-A-BL"
    assert 100 * t["pv"] / t["bl_budget"] == pytest.approx(b["planned_units_pct_at_data_date"], abs=1e-3)
    assert t["earned"] / t["pv"] == pytest.approx(b["spi_units"], abs=1e-3)
    assert d["project"]["slip_wd"] == b["finish_variance_wd"] == h["finish_variance_wd"]
    assert h["planned_pct"] == pytest.approx(b["planned_units_pct_at_data_date"], abs=0.05)
    assert h["spi"] == pytest.approx(b["spi_units"], abs=0.005)
    assert h["data_date"] == "2026-03-02"
    assert h["cost"]["bac"] == pytest.approx(c["bac"], abs=0.05)
    assert h["cost"]["cpi"] == pytest.approx(c["cpi"], abs=0.005)
    assert h["cost"]["eac"] == pytest.approx(c["eac"], abs=0.05)
    assert h["cost"]["currency"] == c["currency"] == "USD"
    assert res["counts"]["activities"] == len(d["acts"]) == s["activities"]["total"]
    assert res["size_bytes"] == len(page.encode("utf-8"))
    assert res["schedule_state"]["data_date"] and res["warnings"] == []
    assert d["meta"]["source_kind"] == "sqlite" and d["meta"]["source"] == "demo.db"
    assert d["meta"]["generator"].startswith("MCP for Primavera P6 ")


def test_dataset_adds_up(p6, tmp_path):
    setup(p6)
    _, _, d = export(p6, tmp_path)
    t = d["totals"]

    def total(curves, k):
        return sum(sum(cv[k][1:]) for cv in curves if cv and cv[k])
    assert total(d["curves"], 0) == pytest.approx(t["bl_budget"], rel=1e-6)  # planned: the whole baseline
    assert total(d["curves"], 1) == pytest.approx(t["earned"], rel=1e-6)  # earned: up to the data date
    assert total(d["curves"], 2) == pytest.approx(t["budget"] - t["earned"], rel=1e-6)  # forecast: the rest
    X = fields()
    assert all(len(a) == len(X) for a in d["acts"])
    assert d["wbs"][0][2] == 0 and all(w[3] < i for i, w in enumerate(d["wbs"]))  # parents first
    for a in d["acts"]:
        if a[X["status"]] == 2:
            assert a[X["crit"]] == 3 and a[X["tf"]] is None
        elif a[X["tf"]] is not None and a[X["tf"]] <= 0:
            assert a[X["crit"]] == 0
    cost = d["cost"]
    acts = [a for a in cost["acts"] if a]
    f = {k: i for i, k in enumerate(cost["fields"])}
    assert [total(cost["curves"], j) for j in range(4)] == pytest.approx(
        [sum(a[f[k]] for a in acts) for k in ("blbac", "ev", "ac", "rem")], rel=1e-6)
    pid = 2
    budget, = p6.sql("SELECT SUM(tr.target_qty) FROM TASKRSRC tr JOIN TASK t ON t.task_id = tr.task_id "
                     "WHERE t.proj_id = ?", pid)[0]
    per = {}
    for ra in d["assign"]:
        for r in ra or []:
            per[d["rsrc"][r[0]][0]] = per.get(d["rsrc"][r[0]][0], 0) + r[1]
    assert sum(per.values()) == pytest.approx(budget)
    n, = p6.sql("SELECT COUNT(*) FROM TASKPRED r JOIN TASK s ON s.task_id = r.task_id JOIN TASK p ON "
                "p.task_id = r.pred_task_id WHERE s.proj_id = ? AND p.proj_id = ?", pid, pid)[0]
    assert len(d["links"]) == n


@pytest.mark.parametrize("weight", ["cost", "duration", "equal", "resource:ENG"])
def test_weight_options(p6, tmp_path, weight):
    setup(p6)
    res, _, d = export(p6, tmp_path, weight=weight)
    measure = {"resource:ENG": "units"}.get(weight, weight)
    assert d["meta"]["weight"]["measure"] == measure and res["weight"] == d["meta"]["weight"]["label"]
    t = d["totals"]
    if weight == "equal":
        n, = p6.sql("SELECT COUNT(*) FROM TASK WHERE proj_id = 2 AND task_type NOT IN ('TT_LOE', 'TT_WBS')")[0]
        assert t["budget"] == n
    if weight == "resource:ENG":
        eng, = p6.sql("SELECT SUM(target_qty) FROM TASKRSRC WHERE proj_id = 2 AND rsrc_id = 301")[0]
        assert t["budget"] == pytest.approx(eng)
    assert total_ok(d)


def test_cost_weight_counts_expenses_as_the_cost_view(p6, tmp_path):
    """weight=cost weighs each activity by its budgeted cost, assignments and expenses (P6's budgeted total cost):
    the progress totals are the Cost view's BAC, EV, PV and baseline BAC, expenses included."""
    setup(p6)
    _res, _, d = export(p6, tmp_path, weight="cost")
    cost, t = d["cost"], d["totals"]
    f = {k: cost["fields"].index(k) for k in ("bac", "ev", "pv", "blbac")}
    acts = [a for a in cost["acts"] if a]
    exp, = p6.sql("SELECT SUM(target_cost) FROM PROJCOST WHERE proj_id = 2")[0]
    assigned, = p6.sql("SELECT SUM(tr.target_cost) FROM TASKRSRC tr JOIN TASK x ON x.task_id = tr.task_id "
                       "WHERE x.proj_id = 2")[0]
    assert exp > 0
    assert t["budget"] == pytest.approx(assigned + exp, abs=0.05)
    for tot, key in (("budget", "bac"), ("earned", "ev"), ("pv", "pv"), ("bl_budget", "blbac")):
        assert t[tot] == pytest.approx(sum(a[f[key]] for a in acts), abs=0.05), tot
    assert total_ok(d)


def upper_case_columns(p6) -> None:
    """Rebuild every table of the fixture with its column names in upper case, as P6 declares them in a real
    database (the fixture declares them in lower case)."""
    con = sqlite3.connect(p6.db)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert not con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('index', 'view', 'trigger') "
                           "AND sql IS NOT NULL").fetchone()[0]  # nothing else to rebuild
    for t in tables:
        cols = [(r[1], r[2]) for r in con.execute(f"PRAGMA table_info({t})")]
        con.execute(f"CREATE TABLE {t}__up ({', '.join(f'{c.upper()} {k}' for c, k in cols)})")
        con.execute(f"INSERT INTO {t}__up SELECT * FROM {t}")
        con.execute(f"DROP TABLE {t}")
        con.execute(f"ALTER TABLE {t}__up RENAME TO {t}")
    con.commit()
    con.close()
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])


@pytest.mark.parametrize("weight", ["auto", "equal"])
def test_upper_case_columns_as_p6(p6, tmp_path, weight):
    """A real P6 database declares its columns in upper case: rows read as dicts must still find the data date,
    the project calendar and the activity fields (4.3.0 and 4.4.0 refused every real project: 'no data date')."""
    setup(p6)
    _, _, lower = export(p6, tmp_path, "lower.html", weight=weight)
    upper_case_columns(p6)
    assert p6.sql("SELECT name FROM pragma_table_info('PROJECT') WHERE name = 'LAST_RECALC_DATE'")
    res, _, upper = export(p6, tmp_path, "upper.html", weight=weight)
    assert res["headline"]["data_date"] == "2026-03-02" and res["baseline"] == "DEMO-A-BL"
    for k in ("project", "totals", "acts", "wbs", "links", "curves", "cost"):
        assert upper[k] == lower[k], k


def total_ok(d) -> bool:
    t = d["totals"]
    got = sum(sum(c[0][1:]) for c in d["curves"] if c[0])
    return got == pytest.approx(t["bl_budget"], rel=1e-6, abs=0.01)


def test_weight_and_code_refusals(p6, tmp_path):
    setup(p6)
    for kw, why in (({"weight": "hours"}, "duration, equal"), ({"weight": "resource:NOPE"}, "NOPE"),
                    ({"codes": ["Nope"]}, "Nope")):
        with pytest.raises(ValueError, match=why):
            p6.call("p6_export_html_dashboard", project="DEMO-A", path=str(tmp_path / "x.html"), **kw)
    assert not os.path.exists(tmp_path / "x.html")


def test_activity_codes(p6, tmp_path):
    setup(p6)
    add_codes(p6)
    from p6mcp.core.htmldash.extract import UNCODED
    X = fields()
    res, _, d = export(p6, tmp_path)
    assert [c["name"] for c in d["codes"]] == ["Phase"] and res["counts"]["code_types"] == 1
    values = d["codes"][0]["values"]
    assert values[-1] == UNCODED and "DES - Design" in values
    by_id = {a[X["id"]]: values[a[X["codes"]][0]] for a in d["acts"]}
    assert by_id["A1010"] == "DES - Design" and by_id["A1020"] == "BLD - Build" and by_id["A1030"] == UNCODED
    _, _, again = export(p6, tmp_path, "codes.html", codes=["Phase"])
    assert again["codes"] == d["codes"]


def test_page_is_complete_offline_and_safe(p6, tmp_path):
    from p6mcp.core.htmldash import render
    X = fields()
    setup(p6)
    _, page, _ = export(p6, tmp_path, "clean.html")
    for key in ("__TITLE__", "/*__CSS__*/", "/*__JS__*/", '"__DATA__"'):
        assert key not in page
    assert "<title>DEMO-A · performance dashboard</title>" in page
    assert ":root{" in page and "function renderView()" in page
    con = sqlite3.connect(p6.db)
    con.execute("UPDATE TASK SET task_name = '</script><script>alert(1)</script><!-- /*__JS__*/' "
                "WHERE task_code = 'A1060' AND proj_id = 2")
    con.commit()
    con.close()
    _, page, d = export(p6, tmp_path)
    assert page.count("</script>") == 3  # theme bootstrap, data, app, and nothing more
    assert "alert(1)</script>" not in page
    assert any(a[X["name"]].startswith("</script>") for a in d["acts"])
    assert not re.search(r"""(?:src|href)\s*=\s*["']?https?:""", page, re.I)  # no external script, style or font
    faces = re.findall(r'@font-face\{font-family:"([^"]+)";font-style:normal;font-weight:(\d+)', page)
    assert len(faces) == sum(len(w) for _, _, w in render.FONTS) == 8
    assert page.count("src:url(data:font/woff2;base64,d09GMg") == 8  # "wOF2" magic


def test_compressed_embedding(p6, tmp_path, monkeypatch):
    from p6mcp.core.htmldash import render
    setup(p6)
    _, plain, d = export(p6, tmp_path)
    monkeypatch.setattr(render, "COMPRESS_OVER", 1000)
    _, packed, again = export(p6, tmp_path, "packed.html")
    assert re.search(r'window\.P6DASH = "[A-Za-z0-9+/=]+";', packed) and not re.search(
        r'window\.P6DASH = "', plain)
    again["meta"]["built"] = d["meta"]["built"]
    assert again == d


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_page_script_parses(p6, tmp_path):
    setup(p6)
    _, page, _ = export(p6, tmp_path)
    app = page[page.rindex("<script>") + len("<script>"):page.rindex("</script>")]
    f = tmp_path / "app.js"
    f.write_text(app, encoding="utf-8")
    r = subprocess.run([shutil.which("node"), "--check", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_font_files_and_licences_ship(server):
    from p6mcp.core.htmldash import render
    fonts = os.path.join(os.path.dirname(render.__file__), "web", "fonts")
    for _, stem, weights in render.FONTS:
        for w in weights:
            with open(os.path.join(fonts, f"{stem}-latin-{w}.woff2"), "rb") as f:
                assert f.read(4) == b"wOF2"
    for name in ("LICENSE-ibm-plex.txt", "LICENSE-source-serif-4.txt"):
        with open(os.path.join(fonts, name), encoding="utf-8") as f:
            assert "SIL Open Font License" in f.read()


def test_layout_rules_for_phone_and_print(server):
    """The view's grid column may shrink below its content (wide tables scroll inside their own box instead of
    widening the page at phone width), and print keeps the wide layout with headings kept with what follows."""
    from p6mcp.core.htmldash import render
    css = open(os.path.join(os.path.dirname(render.__file__), "web", "styles.css"), encoding="utf-8").read()
    view = re.search(r"^\.view\{([^}]*)\}", css, re.M)[1]
    assert "grid-template-columns:minmax(0,1fr)" in view
    printing = css[css.index("@media print{"):]
    assert ".kpis{grid-template-columns:repeat(6,1fr)}" in printing and "break-after:avoid" in printing
    assert ".sec{break-inside:avoid}" not in printing
