"""fix_items of p6_dangling and fix_ids of p6_redundant_links (4.0, for the schedule-fix-apply skill): one batch call
each, on the public demo update DEMO-SS225 with an open finish seeded."""

from __future__ import annotations

import shutil
import sqlite3

import pytest

from conftest import fingerprint

import make_demo  # noqa: E402  (tests/fixtures is on sys.path, see conftest)


@pytest.fixture(scope="module")
def demo_db(server, tmp_path_factory):
    work = tmp_path_factory.mktemp("demo_fix")
    db = str(work / "src.db")
    make_demo.build_db(db, str(work))
    return db


@pytest.fixture
def demo(p6, demo_db):
    shutil.copyfile(demo_db, p6.db)
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    return p6


def _open_finish(p6) -> str:
    """Turn the FS successor links of one open activity into SS: an open finish (driving only SS)."""
    con = sqlite3.connect(p6.db)
    row = con.execute("SELECT t.task_id, t.task_code FROM TASK t JOIN TASKPRED r ON r.pred_task_id = t.task_id "
                      "JOIN PROJECT p ON p.proj_id = t.proj_id WHERE p.proj_short_name = ? AND t.status_code = "
                      "'TK_NotStart' AND t.task_type = 'TT_Task' GROUP BY t.task_id HAVING COUNT(*) = 1 "
                      "ORDER BY t.task_code LIMIT 1", (make_demo.PROJ,)).fetchone()
    con.execute("UPDATE TASKPRED SET pred_type = 'PR_SS' WHERE pred_task_id = ?", (row[0],))
    con.commit()
    con.close()
    return row[1]


def test_fix_items_are_every_suggestion_once_and_add_cleanly(demo):
    code = _open_finish(demo)
    res = demo.call("p6_dangling", project=make_demo.PROJ, limit=1, detail="full")
    rows = demo.call("p6_dangling", project=make_demo.PROJ, limit=200, detail="full")["rows"]
    assert code in [r["task_code"] for r in rows if r["kind"] == "finish"]
    want, seen = [], set()
    for r in rows:
        for it in (r["suggestion"] or {}).get("items") or []:
            k = (it.get("predecessor_code"), it.get("successor_code"), it.get("rel_type"), it.get("other_project"))
            if k not in seen:
                seen.add(k)
                want.append(it)
    assert want and res["fix_items"] == want  # every page, not only the one returned
    dry = demo.call("p6_add_relationships", project=make_demo.PROJ, items=res["fix_items"])
    assert dry["dry_run"] and not dry.get("would_refuse") and dry["confirmation_token"]


def test_fix_ids_never_drive_and_leave_no_open_end(demo):
    res = demo.call("p6_redundant_links", project=make_demo.PROJ, categories=["transitive", "duplicate"], limit=1)
    rows = demo.call("p6_redundant_links", project=make_demo.PROJ, categories=["transitive", "duplicate"],
                     limit=200, detail="full")["rows"]
    by = {r["task_pred_id"]: r for r in rows}
    assert res["fix_ids"] and set(res["fix_ids"]) <= set(by)
    assert [i for i in by if i in res["fix_ids"]] == res["fix_ids"]  # in the order listed
    assert not any(by[i]["drives"] for i in res["fix_ids"])
    dry = demo.call("p6_delete_relationships", project=make_demo.PROJ, ids=res["fix_ids"])
    assert dry["dry_run"] and not dry.get("would_refuse")
    assert not dry["side_effects"]["no_predecessor"] and not dry["side_effects"]["no_successor"]


def test_no_finding_gives_empty_lists(p6):
    dg = p6.call("p6_dangling", project="DEMO-A")
    assert dg["fix_items"] == [] if dg["with_suggestion"] == 0 else dg["fix_items"]
    res = p6.call("p6_redundant_links", project="DEMO-A", categories=["duplicate"])
    assert res["fix_ids"] == [] and res["total"] == 0
