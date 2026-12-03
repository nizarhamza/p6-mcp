"""Tool classification and the rules that gate each call (enforced by the server, not the UI).

kind:
  read         reads the database only (read-only connection)
  file         reads the database and writes a file the caller names (export_xer, export_dashboard): Full profile
  write        changes the database: Full profile + allow_writes + dry run + confirmation token
  destructive  write that deletes or replaces data: also needs the exact confirmation text
  config       changes the app's own settings, never the database (p6_shop_install; p6_use_database, for this
               server process only): Full profile + dry run + confirmation token, not gated by allow_writes

The skill shop tools (SHOP_TOOLS) read github.com: they are listed only when shop_enabled is on.

Profiles: Basic lists only BASIC_TOOLS (a small read-only set), Review only REVIEW_TOOLS (the read and report tools
and the report exports to Excel: no settings, backups, edit log, SQL, XER file, P6 EPPM, shop, database switch or
write tool), Full every tool (writes when allow_writes is on). The tool list is fixed when the server starts (clients
cache it); the rules are checked again on every call, so turning writes off takes effect at once, while turning a
tool on needs a restart of the server (reported by p6_diagnose).
"""

from __future__ import annotations

from typing import Iterable, Optional
from p6mcp.messages import _t

READ, FILE, WRITE, DESTRUCTIVE, CONFIG = "read", "file", "write", "destructive", "config"
KINDS = (READ, FILE, WRITE, DESTRUCTIVE, CONFIG)

TOOL_KIND: dict[str, str] = {
    # read
    "p6_list_projects": READ, "p6_list_eps": READ, "p6_list_wbs": READ, "p6_list_calendars": READ,
    "p6_project_summary": READ, "p6_query_activities": READ, "p6_get_activity": READ,
    "p6_get_relationships": READ, "p6_critical_path": READ, "p6_driving_path": READ,
    "p6_float_analysis": READ, "p6_float_paths": READ, "p6_float_origin": READ, "p6_lookahead": READ,
    "p6_milestones": READ, "p6_schedule_risk": READ, "p6_update_integrity": READ, "p6_trend": READ,
    "p6_progress_check": READ, "p6_progress_curve": READ, "p6_resource_summary": READ, "p6_resource_loading": READ,
    "p6_group_summary": READ, "p6_health_check": READ,
    "p6_compare_projects": READ, "p6_cpm_validate": READ, "p6_dangling": READ, "p6_redundant_links": READ,
    "p6_schedule_options": READ, "p6_schedule_whatif": READ, "p6_inspect_xer": READ,
    "p6_list_backups": READ, "p6_edit_log": READ, "p6_diagnose": READ, "p6_sql_select": READ,
    "p6_list_udfs": READ, "p6_shop_search": READ, "p6_shop_get": READ,
    "p6_eppm_projects": READ, "p6_eppm_status": READ, "p6_calendar_check": READ,
    "p6_out_of_sequence": READ, "p6_leveling_check": READ,
    "p6_portfolio": READ, "p6_list_expenses": READ,  # 3.8.0
    # file output (p6_eppm_pull: the local working copy, the server is only read)
    "p6_export_xer": FILE, "p6_export_dashboard": FILE, "p6_export_lookahead": FILE, "p6_eppm_pull": FILE,
    "p6_export_report": FILE,  # 4.2.0 (F8): a Markdown report as a Word document
    "p6_export_html_dashboard": FILE,  # 4.3.0: the interactive HTML dashboard
    "p6_pmdb_refresh": FILE,  # the local copy of a P6 Professional SQL Server / Oracle database (read with SELECT only)
    # write
    "p6_update_activities": WRITE, "p6_add_activities": WRITE, "p6_update_assignments": WRITE,
    "p6_update_udfs": WRITE,
    "p6_add_assignments": WRITE, "p6_delete_assignments": WRITE, "p6_create_resource": WRITE,  # 4.1.0 (F4)
    "p6_update_activity_codes": WRITE, "p6_move_activities": WRITE,
    "p6_import_progress": WRITE,  # a progress update read from a CSV or Excel file (the p6_update_activities path)
    "p6_add_relationships": WRITE, "p6_update_relationships": WRITE, "p6_delete_relationships": WRITE,
    "p6_create_eps": WRITE, "p6_import_xer": WRITE,
    "p6_set_schedule_options": WRITE, "p6_backup_database": WRITE,
    "p6_create_baseline": WRITE, "p6_set_baseline": WRITE,  # 4.1.0: baseline copy, project baseline
    "p6_update_calendar": WRITE,  # 4.1.0 (F6): exceptions, work week, hours per period of one calendar
    "p6_update_steps": WRITE, "p6_update_notebooks": WRITE, "p6_update_expenses": WRITE,  # 4.1.0 (F7)
    "p6_fix_out_of_sequence": WRITE,  # 4.1.0 (F9): applies p6_out_of_sequence proposals through the edit functions
    "p6_eppm_schedule": WRITE,  # schedules on the P6 EPPM server (two-step flow), then pulls
    "p6_eppm_discard": WRITE,  # drops pending changes of the local working copy (the server is not touched)
    # destructive
    "p6_delete_activity": DESTRUCTIVE, "p6_delete_project": DESTRUCTIVE, "p6_restore_backup": DESTRUCTIVE,
    "p6_eppm_push": DESTRUCTIVE,  # writes to the P6 EPPM server
    # MCP for Primavera P6 settings (p6_use_database: the data source of this server process only, never saved)
    "p6_shop_install": CONFIG, "p6_use_database": CONFIG,
}

# Basic profile: a small read-only set that small local models handle well
BASIC_TOOLS = frozenset({
    "p6_diagnose", "p6_list_projects", "p6_list_wbs", "p6_project_summary", "p6_query_activities",
    "p6_get_activity", "p6_get_relationships", "p6_critical_path", "p6_float_analysis", "p6_lookahead",
    "p6_health_check",
})
# Review profile (3.8.0): the read and report tools a reviewer needs, nothing that changes settings, data or the
# database choice. Every read tool except the ones below (a new read tool is in Review unless left out here), plus
# the report exports (an Excel workbook at a path the caller names; never p6_export_xer, a full data copy).
REVIEW_LEFT_OUT = frozenset({"p6_list_backups", "p6_edit_log", "p6_sql_select", "p6_inspect_xer",
                             "p6_eppm_projects", "p6_eppm_status", "p6_shop_search", "p6_shop_get"})
REVIEW_FILE_TOOLS = frozenset({"p6_export_dashboard", "p6_export_lookahead", "p6_export_report",
                               "p6_export_html_dashboard"})
REVIEW_TOOLS = (frozenset(t for t, k in TOOL_KIND.items() if k == READ and t not in REVIEW_LEFT_OUT)
                | REVIEW_FILE_TOOLS)
PROFILES = ("basic", "review", "full")  # config.TOOL_PROFILES
PROFILE_TOOLS = {"basic": BASIC_TOOLS, "review": REVIEW_TOOLS}  # full: every tool
# Tools that do not need a database (the rest refuse with the "No database configured" message)
NO_DB_TOOLS = frozenset({"p6_diagnose", "p6_inspect_xer", "p6_shop_search", "p6_shop_get", "p6_shop_install",
                         "p6_export_report",  # needs the database only with project=
                         "p6_eppm_projects", "p6_eppm_pull", "p6_eppm_status", "p6_pmdb_refresh",
                         "p6_use_database"})
# The skill shop (p6mcp.shop): GitHub reads, offered only while the setting shop_enabled is on
SHOP_TOOLS = frozenset({"p6_shop_search", "p6_shop_get", "p6_shop_install"})
SHOP_OFF = (_t("The skill shop is turned off. Turn on 'Allow the skill shop' in MCP for Primavera P6 Settings (Tools "
               "and safety), then restart your MCP client."))

assert BASIC_TOOLS <= {t for t, k in TOOL_KIND.items() if k == READ}
assert REVIEW_FILE_TOOLS <= {t for t, k in TOOL_KIND.items() if k == FILE}
assert set(TOOL_KIND.values()) <= set(KINDS)


def kind(tool: str) -> str:
    try:
        return TOOL_KIND[tool]
    except KeyError:
        raise KeyError(f"{tool} has no classification in p6mcp.policy.TOOL_KIND") from None


def is_write(tool: str) -> bool:
    return kind(tool) in (WRITE, DESTRUCTIVE)


def listed(tool: str, profile: str, allow_writes: bool, shop: bool = True) -> bool:
    """Is the tool offered to clients when the server starts with these settings?"""
    k = kind(tool)
    if tool in SHOP_TOOLS and not shop:
        return False
    if profile != "full":
        return tool in PROFILE_TOOLS.get(profile, BASIC_TOOLS)
    if k in (WRITE, DESTRUCTIVE):
        return allow_writes
    return True


WRITES_OFF = (_t("Write operations are disabled. Turn on 'Allow write operations' in MCP for Primavera P6 Settings "
                 "(Tools and safety) to use this tool."))


def write_refusal(profile: str, allow_writes: bool) -> Optional[str]:
    """Why no database write may run under these settings (None = writes allowed)."""
    if profile != "full":
        return (_t("Writes need the Full tool profile. Switch the tool profile to Full in MCP for Primavera P6 "
                   "Settings, then restart your MCP client."))
    if not allow_writes:
        return WRITES_OFF
    return None


def refusal(tool: str, profile: str, allow_writes: bool, shop: bool = True) -> Optional[str]:
    """Why this call is refused under the current settings (None = allowed)."""
    k = kind(tool)
    if tool in SHOP_TOOLS and not shop:
        return SHOP_OFF
    if profile == "review" and tool not in REVIEW_TOOLS:
        return (_t("{tool} is not available in the Review tool profile. Switch the tool profile to Full in MCP for "
                   "Primavera P6 Settings, then restart your MCP client.", tool=tool))
    if profile != "full" and tool not in PROFILE_TOOLS.get(profile, BASIC_TOOLS):
        return (_t("{tool} is not available in the Basic tool profile. Switch the tool profile to Full in MCP for "
                   "Primavera P6 Settings, then restart your MCP client.", tool=tool))
    if k in (WRITE, DESTRUCTIVE):
        return write_refusal(profile, allow_writes)
    return None


# ----------------------------------------------------------------- remote clients (claude.ai, ChatGPT)
# A remote client reaches the server through the remote access server (p6mcp.remote), approved on this PC with
# OAuth. It is exposed to prompt injection from whatever it reads, so it gets less than a local client:
# - tools that take or write a path on this PC are never offered (the remote user has no access to that folder),
#   except the file handoff tools below;
# - destructive and config tools and the skill shop are never offered;
# - writes, p6_eppm_pull and p6_pmdb_refresh (they rewrite a local copy), need the remote switch remote_allow_writes
#   on top of the local rules, and a grant approved with edits (scope p6:write);
# - file handoff (remote_allow_files, off by default): the exports write into a private folder of the connection and
#   give a one-time download link; p6_inspect_xer and p6_import_xer read an XER the user uploaded through a one-time
#   upload page (upload_id instead of a path). p6_import_xer stays a write (remote edits switch and p6:write).
REMOTE_READ_SCOPE, REMOTE_WRITE_SCOPE = "p6:read", "p6:write"
LOCAL_PATH_TOOLS = frozenset({"p6_import_xer", "p6_inspect_xer", "p6_export_xer", "p6_export_dashboard",
                              "p6_export_lookahead", "p6_import_progress", "p6_export_report",
                              "p6_export_html_dashboard"})
# file handoff (p6mcp.remote.files): export tool -> file extension; tools that read an uploaded XER
# (allowed extensions, the first the default: a file_name ending with another one picks it)
REMOTE_DOWNLOAD_TOOLS = {"p6_export_xer": (".xer",), "p6_export_dashboard": (".xlsx", ".docx"),
                         "p6_export_lookahead": (".xlsx",), "p6_export_report": (".docx",),
                         "p6_export_html_dashboard": (".html",)}
REMOTE_UPLOAD_TOOLS = frozenset({"p6_inspect_xer", "p6_import_xer"})
REMOTE_FILE_TOOLS = frozenset(REMOTE_DOWNLOAD_TOOLS) | REMOTE_UPLOAD_TOOLS
assert REMOTE_FILE_TOOLS <= LOCAL_PATH_TOOLS
REMOTE_NEVER = ((LOCAL_PATH_TOOLS - REMOTE_FILE_TOOLS) | SHOP_TOOLS
                | frozenset(t for t, k in TOOL_KIND.items() if k in (DESTRUCTIVE, CONFIG)))
REMOTE_AS_WRITE = frozenset({"p6_eppm_pull", "p6_pmdb_refresh"})
REMOTE_NO_PATH_ARGS = {"p6_schedule_options": ("xer_path",), "p6_export_dashboard": ("template",),
                       "p6_export_report": ("template",)}  # listed remotely, but these arguments are refused
REMOTE_OFF = ("{tool} is not available to remote clients (claude.ai, ChatGPT): it works with files or settings on "
              "the PC, or deletes data. Use it from a local client on the PC.")
REMOTE_PATH_ARG = ("{arg} is not available to remote clients: it names a file on the PC. Use this tool from a local "
                   "client on the PC for that.")
REMOTE_NO_GRANT = _t("This connection has no access to P6 data. Connect again and approve it on the PC.")
REMOTE_WRITES_OFF = (_t("Edits from remote clients are off. Turn on 'Allow edits from remote clients' in MCP for "
                        "Primavera P6 Settings (Remote access) on the PC."))
REMOTE_FILES_OFF = ("{tool} needs file downloads and uploads, which are off for remote clients. Turn on 'Allow file "
                    "downloads and uploads' in MCP for Primavera P6 Settings (Remote access) on the PC, then restart "
                    "remote access.")
REMOTE_SCOPE_OFF = (_t("This connection was approved read only. To edit, remove the connector in your AI app, connect "
                       "again and approve it on the PC with 'Allow edits' ticked."))


def remote_kind(tool: str) -> str:
    """'never', 'write' or 'read' for a remote client."""
    if tool in REMOTE_NEVER:
        return "never"
    if is_write(tool) or tool in REMOTE_AS_WRITE:
        return "write"
    return "read"


def remote_listed(tool: str, profile: str, allow_writes: bool, remote_writes: bool, shop: bool = True,
                  files: bool = False) -> bool:
    """Is the tool offered to remote clients when the remote access server starts with these settings? files: the
    remote switch remote_allow_files (file downloads and uploads)."""
    rk = remote_kind(tool)
    if rk == "never" or (rk == "write" and not remote_writes) or (tool in REMOTE_FILE_TOOLS and not files):
        return False
    return listed(tool, profile, allow_writes, shop)


def remote_refusal(tool: str, profile: str, allow_writes: bool, remote_writes: bool,
                   scopes: Optional[Iterable[str]], shop: bool = True, args: Optional[dict] = None,
                   files: bool = False) -> Optional[str]:
    """Why a remote client's call is refused (None = allowed); the local rules apply on top. scopes: the scopes
    of the OAuth grant of the call (None or empty: no grant, refused). args: the call's arguments. files: the remote
    switch remote_allow_files."""
    rk = remote_kind(tool)
    if rk == "never":
        return _t(REMOTE_OFF, tool=tool)
    scopes = set(scopes or ())
    if REMOTE_READ_SCOPE not in scopes:
        return REMOTE_NO_GRANT
    if tool in REMOTE_FILE_TOOLS and not files:
        return _t(REMOTE_FILES_OFF, tool=tool)
    for arg in REMOTE_NO_PATH_ARGS.get(tool, ()):
        if (args or {}).get(arg) not in (None, ""):
            return _t(REMOTE_PATH_ARG, arg=arg)
    if rk == "write":
        if not remote_writes:
            return REMOTE_WRITES_OFF
        if REMOTE_WRITE_SCOPE not in scopes:
            return REMOTE_SCOPE_OFF
    return refusal(tool, profile, allow_writes, shop)
