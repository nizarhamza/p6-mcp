"""Tool tables of README.md and site/llms.txt, generated from the code: the tool list and the access of each tool
come from p6mcp.server (TOOL_HINTS) and p6mcp.policy (kind, Basic and Review profiles); the one-line summaries and the
groups below are written for people (the docstrings are written for the model). tests/test_docs.py fails when a
tool has no group or summary, or when a generated block is out of date.

    python tools/gen_docs.py          # rewrite the blocks
    python tools/gen_docs.py --check  # exit 1 when a block is out of date
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("P6MCP_CONFIG", os.path.join(ROOT, "no-config.json"))  # never read the user's settings

from p6mcp import policy  # noqa: E402
from p6mcp import server  # noqa: E402

GROUPS: list[tuple[str, list[str]]] = [
    ("Projects and structure", ["p6_list_projects", "p6_list_eps", "p6_project_summary", "p6_portfolio", "p6_list_wbs",
                                "p6_list_calendars", "p6_calendar_check", "p6_list_udfs",
                                "p6_schedule_options"]),
    ("Activities and relationships", ["p6_query_activities", "p6_get_activity", "p6_get_relationships",
                                      "p6_lookahead", "p6_milestones"]),
    ("Critical path and float", ["p6_critical_path", "p6_driving_path", "p6_float_paths", "p6_float_origin",
                                 "p6_float_analysis"]),
    ("Schedule quality", ["p6_health_check", "p6_dangling", "p6_redundant_links",
                          "p6_progress_check", "p6_out_of_sequence", "p6_leveling_check"]),
    ("Progress and reporting", ["p6_progress_curve", "p6_group_summary", "p6_resource_summary",
                                "p6_resource_loading", "p6_list_expenses", "p6_export_dashboard",
                                "p6_export_lookahead", "p6_export_report", "p6_export_html_dashboard"]),
    ("Comparison, what-if and risk", ["p6_compare_projects", "p6_update_integrity", "p6_trend", "p6_cpm_validate",
                                      "p6_schedule_whatif", "p6_schedule_risk"]),
    ("XER files", ["p6_inspect_xer", "p6_import_xer", "p6_export_xer"]),
    ("P6 EPPM server", ["p6_eppm_projects", "p6_eppm_pull", "p6_eppm_status", "p6_eppm_discard",
                        "p6_eppm_push", "p6_eppm_schedule"]),
    ("P6 Professional on SQL Server or Oracle", ["p6_pmdb_refresh"]),
    ("Edits (off by default)", ["p6_update_activities", "p6_import_progress", "p6_add_activities",
                                "p6_update_assignments", "p6_add_assignments", "p6_delete_assignments",
                                "p6_create_resource", "p6_update_calendar", "p6_update_steps", "p6_update_notebooks",
                                "p6_update_expenses", "p6_fix_out_of_sequence", "p6_update_udfs",
                                "p6_update_activity_codes",
                                "p6_move_activities", "p6_add_relationships", "p6_update_relationships",
                                "p6_delete_relationships", "p6_set_schedule_options", "p6_create_eps",
                                "p6_create_baseline", "p6_set_baseline", "p6_delete_activity", "p6_delete_project"]),
    ("Backups, log and diagnostics", ["p6_backup_database", "p6_list_backups", "p6_restore_backup", "p6_edit_log",
                                      "p6_diagnose", "p6_use_database", "p6_sql_select"]),
    ("Skill shop", ["p6_shop_search", "p6_shop_get", "p6_shop_install"]),
]

SUMMARY = {
    "p6_list_projects": "Projects with data date, start, finish, status, baseline and EPS; filter by EPS",
    "p6_list_eps": "EPS tree with depth, path and project counts",
    "p6_project_summary": "One-call overview: dates, activity counts, critical counts, % complete by units, physical "
                          "and duration, baseline variance and SPI",
    "p6_portfolio": "Portfolio view of an EPS or a list of projects: one row per project with finish variance, "
                    "float, critical count, % complete, SPI, CPI, stale flag, cross-project links and optional DCMA "
                    "score, with totals",
    "p6_list_wbs": "WBS tree in P6 order with roll-ups: activities, dates, float, units % and baseline planned %",
    "p6_list_calendars": "Calendars with work week, hours per day and holiday exceptions",
    "p6_calendar_check": "Checks the calendars a project uses: holidays one calendar works and another does not, "
                         "years without holidays, stale hours per day or week, unreadable or missing calendars",
    "p6_list_udfs": "User defined fields (UDF columns) with how much each one is used",
    "p6_schedule_options": "Schedule options of a project, of an XER file, or both side by side",
    "p6_query_activities": "Search activities by name, Activity ID, WBS, status, total float, dates, activity "
                           "code or UDF, with chosen columns",
    "p6_get_activity": "Everything about one activity: dates, durations, float, constraints, logic, resources, "
                       "codes, UDFs, notebooks, steps and expenses",
    "p6_get_relationships": "Predecessors and successors of an activity, lags in hours and days",
    "p6_lookahead": "What starts, finishes or is in progress in the next weeks, critical work flagged",
    "p6_milestones": "Milestones against the baseline: variance in working and calendar days, float, critical",
    "p6_critical_path": "Critical activities as the project defines them (total float or longest path)",
    "p6_driving_path": "The chain of driving predecessors behind an activity's dates, back to its root cause",
    "p6_float_paths": "Float paths of the last P6 schedule run, in P6 order",
    "p6_float_origin": "Where an activity's total float comes from: the successor chain that sets its late dates",
    "p6_float_analysis": "Total and free float distribution by range",
    "p6_health_check": "DCMA 14-point check (the project's own P6 thresholds when set), critical path test, "
                       "CPLI, BEI and a weighted score",
    "p6_dangling": "Open starts and open finishes, each with a suggested link to close it",
    "p6_redundant_links": "Links that are candidates for removal (transitive, duplicate, to completed work)",
    "p6_progress_check": "Out-of-sequence progress and status inconsistencies",
    "p6_out_of_sequence": "Out-of-sequence links with fix proposals and the effect of retained logic, progress "
                          "override and actual dates on the finish and float (read only)",
    "p6_progress_curve": "S-curve by month or week (units or cost) over working time and resource curves, against "
                         "the baseline, earned value at the data date",
    "p6_group_summary": "Activities, units and dates grouped by status, type, WBS level or activity code",
    "p6_resource_summary": "Units and costs per resource, and activities per status",
    "p6_resource_loading": "Units per resource and month or week against max units: over-allocated periods and peaks",
    "p6_list_expenses": "Activity expenses of a project: budgeted, actual and remaining cost and units, accrual, with "
                        "totals by expense category",
    "p6_export_dashboard": "Project controls dashboard: Excel (one A3 page with charts, plus detail sheets) or Word "
                           "(an A4 report with native charts, optionally on your own template)",
    "p6_export_lookahead": "Printable Excel look-ahead: activities by WBS with a day or week bar chart, critical "
                           "work in red, data date marked",
    "p6_export_html_dashboard": "Interactive performance dashboard as one HTML page that opens offline: S-curves, "
                                "schedule, WBS, codes, cost, resources, critical path, light and dark themes",
    "p6_export_report": "A report written in Markdown (a skill's report, a review, minutes) as a Word document, "
                        "optionally on your own template",
    "p6_compare_projects": "Two updates or a baseline compared activity by activity and link by link, with slip "
                           "causes and float erosion",
    "p6_update_integrity": "Review of an update against the previous one: changes a reviewer should question",
    "p6_trend": "Trend across a series of updates: finish, variances, progress, SPI, critical counts, float, DCMA "
                "score, milestone slips and what changed between updates",
    "p6_cpm_validate": "Runs the built-in CPM engine against P6's last F9 and explains each difference: changed "
                       "since the F9, bad input, an engine rule or unknown",
    "p6_schedule_whatif": "What-if in memory: add or remove links, change durations or constraints, insert a "
                          "fragnet of new activities, see the new finish and what a reviewer would question",
    "p6_schedule_risk": "Monte Carlo schedule risk in memory: finish percentiles, on-time probability, "
                        "criticality index, correlated durations and ranked risk events",
    "p6_inspect_xer": "Reads an XER file without importing it and runs the import pre-flight checks",
    "p6_import_xer": "Imports an XER as a new project, a baseline or an update of an existing project",
    "p6_export_xer": "Exports a project to an XER file, schedule options included",
    "p6_eppm_projects": "Lists the projects the P6 user can read on the P6 EPPM server",
    "p6_eppm_pull": "Copies projects and their baselines from the P6 EPPM server into the local working copy",
    "p6_eppm_status": "Working copy of the P6 EPPM server: projects, pull time, pending local changes, changes on "
                      "the server since",
    "p6_eppm_discard": "Drops pending local changes of the P6 EPPM working copy, one by one or all, without a new "
                       "pull",
    "p6_eppm_push": "Sends the pending local changes to the P6 EPPM server after a conflict check and your yes",
    "p6_eppm_schedule": "Schedules projects on the P6 EPPM server (P6's own F9), returns its log, then pulls them "
                        "again",
    "p6_pmdb_refresh": "Copies the chosen projects and their baselines again from the SQL Server or Oracle database "
                       "into the local read-only copy (the server is only read)",
    "p6_update_activities": "Edits one or many activities in one all-or-nothing change: name, durations, constraint, "
                            "actual dates, physical % complete (a progress update)",
    "p6_import_progress": "Progress update from a CSV or Excel file (actual dates, remaining duration, physical "
                          "%), columns matched automatically or mapped, the mapping remembered per project",
    "p6_add_activities": "Creates activities with their relationships in one all-or-nothing change (F9 afterwards)",
    "p6_update_assignments": "Sets budgeted, actual or remaining units of resource assignments, or swaps their "
                             "resource or role, in one all-or-nothing change",
    "p6_add_assignments": "Assigns resources or roles to activities in one change, with P6's units, prices and "
                          "primary resource",
    "p6_delete_assignments": "Removes resource or role assignments in one change, as P6 does",
    "p6_create_resource": "Creates a resource (labor, nonlabor or material) with its calendar and price",
    "p6_update_udfs": "Sets or clears one or many activity UDF values in one change",
    "p6_update_activity_codes": "Assigns, replaces or clears activity code values of many activities in one "
                                "change",
    "p6_move_activities": "Moves activities to another WBS of their project in one change",
    "p6_add_relationships": "Adds one or many relationships (FS, SS, FF, SF, with lag) in one all-or-nothing change",
    "p6_update_relationships": "Changes the type or lag of one or many relationships in one change",
    "p6_delete_relationships": "Deletes one or many relationships in one change",
    "p6_set_schedule_options": "Writes a project's schedule options, or copies them from an XER file",
    "p6_create_eps": "Creates an EPS node",
    "p6_create_baseline": "Saves a copy of a project as a new baseline, as P6 does, optionally assigned as its "
                          "project or user baseline",
    "p6_leveling_check": "Whether a project was resource leveled, the activities leveling moved and by how much, the "
                         "leveled finish, priorities, options and the over-allocation left",
    "p6_fix_out_of_sequence": "Applies chosen out-of-sequence fixes in one transaction, with the engine's effect "
                              "on the finish",
    "p6_update_steps": "Adds, changes or deletes activity steps, with the physical % P6 derives from them",
    "p6_update_notebooks": "Writes, appends to or deletes activity notebook topics from plain text",
    "p6_update_expenses": "Adds, changes or deletes activity expenses (costs, units, category, account, vendor)",
    "p6_update_calendar": "Edits one calendar: holidays and other exceptions, work week, hours per period, "
                          "holidays copied from another calendar",
    "p6_set_baseline": "Assigns the project baseline and the primary user baseline of a project",
    "p6_delete_activity": "Deletes an activity and everything attached to it, as P6 does",
    "p6_delete_project": "Deletes one or more projects, as P6 does",
    "p6_backup_database": "Takes a backup of the P6 database now",
    "p6_list_backups": "Lists the backups, automatic (before writes) and manual",
    "p6_restore_backup": "Puts a backup back in place, after a safety backup of the current database",
    "p6_edit_log": "Every confirmed write, with its parameters, before and after values",
    "p6_diagnose": "Configuration, database, P6 version and P6 running state at a glance",
    "p6_use_database": "Switches this server to another database, XER set, P6 EPPM or SQL Server / Oracle copy "
                       "already confirmed in Settings, for this session only (never saved), after your confirmation",
    "p6_sql_select": "Read-only SQL on the P6 database, as a last resort",
    "p6_shop_search": "Searches the skill shop (ready-made P6 workflows shared on GitHub)",
    "p6_shop_get": "Shows one skill of the shop in full",
    "p6_shop_install": "Installs or updates a skill from the shop, after your confirmation",
}

ACCESS = {policy.READ: "Read", policy.FILE: "Writes a file", policy.WRITE: "Write",
          policy.DESTRUCTIVE: "Delete or replace", policy.CONFIG: "App settings"}


def problems() -> list[str]:
    tools = set(server.TOOL_HINTS)
    grouped = [t for _g, names in GROUPS for t in names]
    out = [f"{t}: no group" for t in sorted(tools - set(grouped))]
    out += [f"{t}: grouped but not a tool" for t in sorted(set(grouped) - tools)]
    out += [f"{t}: listed twice" for t in sorted({t for t in grouped if grouped.count(t) > 1})]
    out += [f"{t}: no summary" for t in sorted(tools - set(SUMMARY))]
    out += [f"{t}: summary but not a tool" for t in sorted(set(SUMMARY) - tools)]
    return out


def counts() -> dict[str, int]:
    kinds = [policy.TOOL_KIND[t] for t in server.TOOL_HINTS]
    return {"total": len(kinds), "read": kinds.count(policy.READ), "basic": len(policy.BASIC_TOOLS),
            "review": len(policy.REVIEW_TOOLS),
            "file": kinds.count(policy.FILE), "write": kinds.count(policy.WRITE) + kinds.count(policy.DESTRUCTIVE),
            "config": kinds.count(policy.CONFIG)}


def readme_block() -> str:
    c = counts()
    lines = [f"{c['total']} tools: {c['read']} read-only ({c['basic']} of them in the Basic profile), {c['file']} "
             f"that write a file, {c['write']} write tools (off by default; a dry run, then your confirmation; a "
             f"backup first) and {c['config']} that changes the app's own settings. The Review profile offers "
             f"{c['review']} of them: the read and report tools and the Excel report exports. Generated from the code "
             "by `tools/gen_docs.py`.", ""]
    for group, names in GROUPS:
        lines += [f"**{group}**", "", "| Tool | What it does | Access | Basic | Review |", "|---|---|---|---|---|"]
        for t in names:
            basic = "yes" if t in policy.BASIC_TOOLS else ""
            review = "yes" if t in policy.REVIEW_TOOLS else ""
            lines.append(f"| `{t}` | {SUMMARY[t]} | {ACCESS[policy.TOOL_KIND[t]]} | {basic} | {review} |")
        lines.append("")
    return "\n".join(lines).rstrip("\n")


def llms_block() -> str:
    lines = []
    for group, names in GROUPS:
        lines += [f"### {group}", ""]
        lines += [f"- `{t}`: {SUMMARY[t]} ({ACCESS[policy.TOOL_KIND[t]].lower()})" for t in names]
        lines.append("")
    return "\n".join(lines).rstrip("\n")


TARGETS = {"README.md": readme_block, os.path.join("site", "llms.txt"): llms_block}
BLOCK = re.compile(r"(<!-- tools:start -->\n).*?(<!-- tools:end -->)", re.S)


def render(path: str, text: str) -> str:
    if not BLOCK.search(text):
        raise ValueError(f"{path}: no <!-- tools:start --> ... <!-- tools:end --> block")
    return BLOCK.sub(lambda m: m[1] + TARGETS[path]() + "\n" + m[2], text, count=1)


def main(check: bool) -> int:
    errs = problems()
    if errs:
        print("\n".join(errs))
        return 1
    stale = []
    for rel in TARGETS:
        path = os.path.join(ROOT, rel)
        with open(path, encoding="utf-8", newline="") as fh:
            raw = fh.read()
        text = raw.replace("\r\n", "\n")
        new = render(rel, text)
        if new != text:
            stale.append(rel)
            if not check:
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new.replace("\n", "\r\n") if "\r\n" in raw else new)
    if stale:
        print(("out of date: " if check else "updated: ") + ", ".join(stale))
    return 1 if check and stale else 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv[1:]))
