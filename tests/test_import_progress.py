"""p6_import_progress: a progress update read from a CSV or Excel file, written through the p6_update_activities
path. Files are written by each test; the database is the synthetic DEMO-A (data date 2 Mar 2026, 8 h days,
A1000 completed milestone, A1010 in progress since 2 Feb 2026, the others not started)."""

import json
import sys
from datetime import datetime

import pytest

from p6mcp import messages, policy
from p6mcp.core.constants import EPPM_EDIT_TOOLS


@pytest.fixture
def progress(server):
    """The tool module, imported once the server fixture has set up the test settings (an import at collection
    would read the user's own settings)."""
    import p6mcp.tools.progress as module
    return module


@pytest.fixture(autouse=True)
def local_data(server, monkeypatch, tmp_path):
    """The remembered mappings go to the test's own folder, never the user's profile."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    return tmp_path / "local"


def task(p6, code):
    return p6.sql("SELECT act_start_date, act_end_date, remain_drtn_hr_cnt, phys_complete_pct, status_code "
                  "FROM TASK WHERE task_code = ?", code)[0]


def csv_file(tmp_path, text, name="update.csv", encoding="utf-8"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return str(path)


def xlsx_file(tmp_path, sheets, name="update.xlsx"):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows, formats in sheets:
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
        for ref, fmt in (formats or {}).items():
            ws[ref].number_format = fmt
    path = str(tmp_path / name)
    wb.save(path)
    return path


UPDATE = ("Activity ID,Activity Name,Actual Start,Actual Finish,Remaining Duration,Physical % Complete\n"
          "A1010,Detailed design,2026-02-02,2026-02-27,0,100\n"
          "A1020,Procurement,2026-02-23,,12,20\n"
          "A1030,Site works,,,25,0\n"
          "A1060 - Permits,,,,,50\n")


def test_csv_auto_match_dry_run_then_apply(p6, tmp_path):
    path = csv_file(tmp_path, UPDATE)
    before = p6.hash()
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path)
    assert dry["dry_run"] and not dry["would_refuse"] and dry["confirmation_token"]
    assert p6.hash() == before  # a dry run writes nothing
    assert dry["mapping_source"] == "auto" and dry["mapping"] == {
        "task_code": "Activity ID", "actual_start": "Actual Start", "actual_finish": "Actual Finish",
        "remaining_days": "Remaining Duration", "physical_pct": "Physical % Complete"}
    assert dry["file"] == {"name": "update.csv", "kind": "csv", "header_row": 1, "encoding": "utf-8",
                           "delimiter": ","}
    assert dry["counts"] == {"rows": 4, "to_update": 3, "unchanged": 1, "skipped": 0}
    assert dry["would_do"][0] == "Import progress from update.csv into DEMO-A: 3 activities"
    assert dry["would_do"][1].startswith("  A1010: actual finish -> 2026-02-27 17:00:00 (Completed); physical % -> 100")
    assert "actual start" not in dry["would_do"][1]  # equal to the database: left out
    assert dry["would_do"][2].startswith("  A1020: rem dur 15.0 -> 12.0 d; actual start -> 2026-02-23 08:00:00")
    assert dry["would_do"][3].startswith("  A1060: physical % -> 50")
    assert [(x["row"], x["task_code"], x["ok"]) for x in dry["items"]] == [
        (2, "A1010", True), (3, "A1020", True), (5, "A1060", True)]
    assert dry["items"][1]["item"] == {"task_code": "A1020", "actual_start": "2026-02-23",
                                       "remaining_days": 12.0, "physical_pct": 20.0}
    res = p6.call("p6_import_progress", project="DEMO-A", path=path, dry_run=False,
                  confirmation_token=dry["confirmation_token"])
    assert res["applied"] and res["edit_log"]["entries"] == 3 and "F9" in res["next"]
    assert "mapping_saved" not in res  # nothing given, nothing remembered
    assert task(p6, "A1010") == ("2026-02-02 08:00:00", "2026-02-27 17:00:00", 0, 100, "TK_Complete")
    assert task(p6, "A1020") == ("2026-02-23 08:00:00", None, 96.0, 20, "TK_Active")
    assert task(p6, "A1060")[3] == 50
    es = [e for e in p6.s._log_entries() if e.get("tool") == "p6_import_progress"]
    assert [e["keys"]["task_code"] for e in es] == ["A1010", "A1020", "A1060"] and len({e["commit"] for e in es}) == 1
    assert all(e["operation"] == "update_activity" for e in es)  # what the EPPM push and the discard read
    again = p6.call("p6_import_progress", project="DEMO-A", path=path)  # the same file once more: nothing left
    assert again["would_refuse"] and again["counts"]["unchanged"] == 4 and "confirmation_token" not in again
    assert again["refuse_reasons"] == ["Nothing to import: every row is skipped or unchanged."]


def test_xlsx_in_the_layout_of_p6s_export(p6, tmp_path):
    rows = [["task_code", "task_name", "act_start_date", "remain_drtn_hr_cnt", "phys_complete_pct", "complete_pct",
             "suspend_date"],
            ["Activity ID", "Activity Name", "Actual Start", "Remaining Duration(d)", "Physical % Complete",
             "Duration % Complete", "Suspend Date"],
            ["A1020", "Procurement", datetime(2026, 2, 24), 10, 0.25, 0.3, None],
            [1040.0, "Commissioning", "25-Feb-26 A", "8d", None, None, datetime(2026, 2, 27)],
            ["A1030", "Site works", 46078, None, None, None, None],  # Excel serial 46078 = 25 Feb 2026
            [None, None, None, None, None, None, None]]
    path = xlsx_file(tmp_path, [("Notes", [["Weekly update"], ["prepared by the contractor"]], None),
                                ("TASK", rows, {"E3": "0%"})])
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path)
    assert dry["file"] == {"name": "update.xlsx", "kind": "xlsx", "header_row": 2, "sheet": "TASK"}
    assert dry["mapping"]["remaining_days"] == "Remaining Duration(d)"
    assert [(u["column"], u["field"], u["values"]) for u in dry["unsupported"]] == [
        ("Duration % Complete", "duration_pct", 1), ("Suspend Date", "suspend_date", 1)]
    assert "Remaining Duration" in dry["unsupported"][0]["reason"]
    items = {x["task_code"]: x for x in dry["items"]}
    assert items["A1020"]["item"] == {"task_code": "A1020", "actual_start": "2026-02-24",
                                      "remaining_days": 10.0, "physical_pct": 25.0}
    assert dry["skipped"] == [{"row": 4, "task_code": "1040", "reason": "unknown activity '1040' in this project"}]
    assert items["A1030"]["item"]["actual_start"] == "2026-02-25"
    with pytest.raises(ValueError, match="Sheet 'Nope' not found"):
        p6.call("p6_import_progress", project="DEMO-A", path=path, sheet="Nope")


def test_explicit_mapping_is_remembered_per_project(p6, tmp_path, local_data, progress):
    text = "Code;Started;Done %;Days left\nA1020;23/02/2026;10;14\n"
    path = csv_file(tmp_path, text)
    with pytest.raises(ValueError, match="Activity ID column"):
        p6.call("p6_import_progress", project="DEMO-A", path=path)
    mapping = {"Activity ID": "code", "actual_start": "STARTED", "physical_pct": "Done %",
               "Remaining Duration": "Days left"}
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path, mapping=mapping)
    assert dry["mapping_source"] == "given" and dry["file"]["delimiter"] == ";" and dry["date_order"] == "day_first"
    assert dry["mapping"] == {"task_code": "Code", "actual_start": "Started", "actual_finish": None,
                              "remaining_days": "Days left", "physical_pct": "Done %"}
    res = p6.call("p6_import_progress", project="DEMO-A", path=path, mapping=mapping, dry_run=False,
                  confirmation_token=dry["confirmation_token"])
    assert res["applied"] and res["mapping_saved"] is True
    saved = json.loads((local_data / "P6MCP" / progress.MAPPINGS_FILE).read_text(encoding="utf-8"))
    assert saved["DEMO-A"]["mapping"]["task_code"] == "Code"
    # next week's file, same columns in another order: the remembered mapping is used
    nxt = csv_file(tmp_path, "Days left;Code;Done %;Started\n10;A1020;30;\n", name="next.csv")
    dry = p6.call("p6_import_progress", project="DEMO-A", path=nxt)
    assert dry["mapping_source"] == "remembered" and dry["items"][0]["item"] == {
        "task_code": "A1020", "remaining_days": 10.0, "physical_pct": 30.0}
    # columns that differ: the remembered mapping is not used
    other = csv_file(tmp_path, "Activity ID,Physical % Complete\nA1020,40\n", name="other.csv")
    assert p6.call("p6_import_progress", project="DEMO-A", path=other)["mapping_source"] == "auto"
    with pytest.raises(ValueError, match="unknown field 'Bogus'"):
        p6.call("p6_import_progress", project="DEMO-A", path=path, mapping={"Bogus": "Code"})
    with pytest.raises(ValueError, match="no column 'Missing'"):
        p6.call("p6_import_progress", project="DEMO-A", path=path, mapping={"task_code": "Missing"})


def test_french_headers_cp1252_semicolons_and_decimal_commas(p6, tmp_path):
    text = "ID activité;Début réel;Durée restante;% physique\r\nA1020;25/02/2026;12,5;15\r\n"
    dry = p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, text, encoding="cp1252"))
    assert dry["file"]["encoding"] == "cp1252" and dry["file"]["delimiter"] == ";"
    assert dry["mapping"]["task_code"] == "ID activité" and dry["date_order"] == "day_first"
    assert dry["items"][0]["item"] == {"task_code": "A1020", "actual_start": "2026-02-25",
                                       "remaining_days": 12.5, "physical_pct": 15.0}
    bom = csv_file(tmp_path, "Activity ID\tPhysical % Complete\nA1020\t5\n", name="tab.txt", encoding="utf-8-sig")
    dry = p6.call("p6_import_progress", project="DEMO-A", path=bom)
    assert dry["file"]["encoding"] == "utf-8-sig" and dry["file"]["delimiter"] == "tab"


def test_ambiguous_dates_are_refused_until_the_order_is_given(p6, tmp_path):
    path = csv_file(tmp_path, "Activity ID,Actual Start\nA1020,02/03/2026\nA1030,03/02/2026\n")
    with pytest.raises(ValueError, match="day first and month first.*date_order"):
        p6.call("p6_import_progress", project="DEMO-A", path=path)
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path, date_order="day_first")
    assert [x["item"]["actual_start"] for x in dry["items"]] == ["2026-03-02", "2026-02-03"]
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path, date_order="month_first")
    assert [x["item"]["actual_start"] for x in dry["items"]] == ["2026-02-03", "2026-03-02"]
    # one value that only reads one way decides for the whole file
    clear = csv_file(tmp_path, "Activity ID,Actual Start\nA1020,02/03/2026\nA1030,02/25/2026\n", name="us.csv")
    dry = p6.call("p6_import_progress", project="DEMO-A", path=clear)
    assert dry["date_order"] == "month_first" and dry["items"][0]["item"]["actual_start"] == "2026-02-03"
    mixed = csv_file(tmp_path, "Activity ID,Actual Start\nA1020,25/02/2026\nA1030,02/25/2026\n", name="mix.csv")
    with pytest.raises(ValueError, match="mix day first and month first"):
        p6.call("p6_import_progress", project="DEMO-A", path=mixed)


def test_skipped_rows_with_their_reasons(p6, tmp_path):
    text = ("Activity ID,Actual Start,Actual Finish,Remaining Duration,Physical % Complete\n"
            "A1020,,,10,\n"
            ",,,,\n"
            "NOPE,,,5,\n"
            "A1000,,,5,\n"  # completed milestone with a remaining duration
            "A1010,,2026-01-15,,\n"  # finish before its actual start (2 Feb 2026)
            ",2026-02-23,,,\n"
            "A1020,,,10,\n"  # the same row again
            "A1030,,,,\n"
            "A1040,2026-02-24,,,10\n")
    dry = p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, text))
    assert [(s["row"], s["task_code"], s["reason"]) for s in dry["skipped"]] == [
        (3, None, "empty row"),
        (4, "NOPE", "unknown activity 'NOPE' in this project"),
        (5, "A1000", "completed activity with a remaining duration of 5 d"),
        (6, "A1010", "actual finish 2026-01-15 is before actual start 2026-02-02"),
        (7, None, "no Activity ID"),
        (8, "A1020", "same activity as row 2 (only the first row is read)"),
        (9, "A1030", "no progress value")]
    assert dry["counts"] == {"rows": 8, "to_update": 2, "unchanged": 0, "skipped": 7}
    assert dry["would_do"][-1] == "7 row(s) skipped, 0 unchanged" and not dry["would_refuse"]
    res = p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, text), dry_run=False,
                  confirmation_token=dry["confirmation_token"])
    assert res["applied"] and task(p6, "A1020")[2] == 80.0 and task(p6, "A1040")[4] == "TK_Active"


def test_an_invalid_row_stops_the_whole_import(p6, tmp_path, progress):
    text = ("Activity ID,Actual Start,Remaining Duration,Physical % Complete\n"
            "A1020,2026-02-23,10,\n"
            "A1030,TBD,4h,\n"
            "A1040,,,150\n"
            "A1060,2026-03-20,,\n")  # after the data date
    path = csv_file(tmp_path, text)
    before = p6.hash()
    dry = p6.call("p6_import_progress", project="DEMO-A", path=path)
    assert dry["would_refuse"] and "3 of 4 item(s)" in dry["refuse_reasons"][0]
    assert "confirmation_token" not in dry
    errs = {x["task_code"]: x["error"] for x in dry["items"] if not x["ok"]}
    assert errs["A1030"] == ("row 3: Actual Start 'TBD' is not a date; Remaining Duration '4h' is in hours: give "
                             "days of the activity calendar")
    assert "physical_pct must be between 0 and 100" in errs["A1040"] and "after the data date" in errs["A1060"]
    res = progress.p6_import_progress(project="DEMO-A", path=path, confirm=True)  # past the two-step flow
    assert res["applied"] is False and "all or nothing" in res["error"] and p6.hash() == before
    ok = p6.call("p6_import_progress", project="DEMO-A", path=csv_file(
        tmp_path, "Activity ID,Actual Start\nA1060,2026-03-20\n", name="late.csv"), allow_after_data_date=True)
    assert not ok["would_refuse"] and ok["items"][0]["item"]["allow_after_data_date"] is True


def test_limits_and_bad_files(p6, tmp_path, monkeypatch, progress):
    monkeypatch.setattr(progress, "MAX_BATCH", 2)
    with pytest.raises(ValueError, match="changes 3 activities; one import takes at most 2"):
        p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, UPDATE))
    with pytest.raises(ValueError, match="File not found"):
        p6.call("p6_import_progress", project="DEMO-A", path=str(tmp_path / "none.csv"))
    old = tmp_path / "old.xls"
    old.write_bytes(b"\xd0\xcf\x11\xe0")
    with pytest.raises(ValueError, match=r"old Excel format \(.xls\)"):
        p6.call("p6_import_progress", project="DEMO-A", path=str(old))
    with pytest.raises(ValueError, match="No progress column"):
        p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, "Activity ID,Name\nA1020,x\n",
                                                                       name="ids.csv"))
    with pytest.raises(ValueError, match="Project not found"):
        p6.call("p6_import_progress", project="NOPE", path=csv_file(tmp_path, UPDATE, name="u2.csv"))


def test_policy_eppm_and_remote_decisions(p6, tmp_path):
    assert policy.TOOL_KIND["p6_import_progress"] == policy.WRITE
    assert "p6_import_progress" in EPPM_EDIT_TOOLS and policy.remote_kind("p6_import_progress") == "never"
    assert not policy.listed("p6_import_progress", "full", False) and not policy.listed("p6_import_progress",
                                                                                       "basic", True)
    p6.set(allow_writes=False)
    with pytest.raises(ValueError, match="Write operations are disabled"):
        p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, UPDATE))


def test_messages_in_french(p6, tmp_path, monkeypatch):
    monkeypatch.delenv(messages.ENV_LANGUAGE, raising=False)
    p6.set(language="fr")
    text = "Activity ID,Physical % Complete,Duration % Complete\nA1020,10,5\n,,\nNOPE,5,\n"
    dry = p6.call("p6_import_progress", project="DEMO-A", path=csv_file(tmp_path, text))
    assert dry["would_do"][0] == "Importer l'avancement de update.csv dans DEMO-A : 1 activité"
    assert [s["reason"] for s in dry["skipped"]] == ["ligne vide", "activité 'NOPE' inconnue dans ce projet"]
    assert dry["unsupported"][0]["reason"].startswith("Le % d'avancement de la durée est calculé par P6")
    assert "Montrez" in dry["next"]
    with pytest.raises(ValueError, match="se lisent à la fois"):
        p6.call("p6_import_progress", project="DEMO-A",
                path=csv_file(tmp_path, "Activity ID,Actual Start\nA1020,02/03/2026\n", name="d.csv"))


@pytest.mark.parametrize("cell, out", [
    ("2026-02-25", "2026-02-25"), ("2026-02-25T13:30", "2026-02-25 13:30"), ("2026/02/25 08:00:00", "2026-02-25 08:00"),
    ("25-Feb-26", "2026-02-25"), ("25-Feb-26 A", "2026-02-25"), ("25-févr.-26 A", "2026-02-25"),
    ("25 juillet 2026", "2026-07-25"), ("25-Jun-2026 1:30 PM", "2026-06-25 13:30"), ("Feb 25, 2026", "2026-02-25"),
    (46078, "2026-02-25"), (46078.5, "2026-02-25 12:00"), ("46078", "2026-02-25"),
    (datetime(2026, 2, 25, 9), "2026-02-25 09:00"),
    ("25/02/2026", ("dm", 25, 2, 2026, None)), ("2.3.26 17:00", ("dm", 2, 3, 2026, (17, 0))),
])
def test_date_cells(cell, out, progress):
    assert progress._date_cell(cell) == out


@pytest.mark.parametrize("cell", ["TBD", "2026-02-30", "31-Foo-26", 12, "25:00"])
def test_cells_that_are_not_dates(cell, progress):
    with pytest.raises(progress._CellError):
        progress._date_cell(cell)


def test_the_3_8_0_field_name_is_refused_in_a_mapping_and_read_in_a_remembered_one(p6, tmp_path, monkeypatch):
    progress = sys.modules["p6mcp.tools.progress"]
    with pytest.raises(ValueError, match="mapping.remaining_duration_days was renamed mapping.remaining_days in 4.0"):
        progress._given({"task_code": "Code", "remaining_duration_days": "Days left"})
    monkeypatch.setattr(progress, "_load_mappings", lambda: {"DEMO-A": {"mapping": {
        "task_code": "Code", "remaining_duration_days": "Days left"}}})
    assert progress._remembered("DEMO-A") == {"task_code": "Code", "remaining_days": "Days left"}
