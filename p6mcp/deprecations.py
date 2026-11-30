"""The 4.0 refusals of removed forms (plan items B1 to B7), each with the replacement in the message, for one
release (then this module goes):
- the `confirm` argument (CONFIRM_REMOVED, in registry._gated);
- the removed tools (REMOVED_TOOLS: the singular write tools, B2, and p6_health_check_compare, B7), answered by
  registry.refuse_removed for a client that still calls one, and reported by the skill checks (skills.removed_note);
- the renamed arguments (`pick`: target, sample_size, dates) and item keys (`rename_item`: original_duration_days,
  remaining_duration_days, predecessor_project, type and project of links): RENAMED_REMOVED names the 4.0 name. The
  old arguments stay in the tool signatures (left out of the published schema by registry.HIDDEN_OLD) and the item
  TypedDicts let unknown keys through (OLD_KEYS_PASS), so the client gets the refusal instead of a silent drop.

The 3.8.0 deprecation notices (a `deprecations` key in results) are gone: 4.0 refuses every form they announced.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from p6mcp.messages import _t


RENAMED_REMOVED = "{old} was renamed {new} in 4.0: use {new}."
CONFIRM_REMOVED = ("confirm was removed in 4.0: apply a write with dry_run=false and the confirmation_token of its "
                   "dry run.")
TOOL_REMOVED = "{tool} was removed in 4.0: use {batch} with {arg}=[...] (one entry for a single edit)."

HC_COMPARE_REMOVED = ("p6_health_check_compare was removed in 4.0: use p6_health_check(project, compare_with=...): "
                      "it runs the check and compares it with that snapshot ('latest', 'previous' or an id).")

# The tools 4.0 removed: the singular write tools (B2): name -> (batch tool, its list argument), and
# p6_health_check_compare (B7): name -> (replacement, None)
REMOVED_TOOLS: dict[str, tuple[str, Optional[str]]] = {
    "p6_add_relationship": ("p6_add_relationships", "items"),
    "p6_update_relationship": ("p6_update_relationships", "items"),
    "p6_delete_relationship": ("p6_delete_relationships", "pairs"),
    "p6_update_activity": ("p6_update_activities", "items"),
    "p6_update_assignment": ("p6_update_assignments", "items"),
    "p6_update_udf": ("p6_update_udfs", "items"),
    "p6_health_check_compare": ("p6_health_check", None),
}


def removed_tool(name: str):
    """The refusal of a tool 4.0 removed (a Msg naming its replacement), or None for any other name."""
    if name not in REMOVED_TOOLS:
        return None
    batch, arg = REMOVED_TOOLS[name]
    return _t(TOOL_REMOVED, tool=name, batch=batch, arg=arg) if arg else _t(HC_COMPARE_REMOVED)


def pick(new_name: str, new: Any, old_name: str, old: Any, default: Any = None) -> Any:
    """Value of an argument renamed in 4.0: new (the 4.0 name), or default when it is not given; the old name is
    refused with the new one in the message."""
    if old is not None:
        raise ValueError(_t(RENAMED_REMOVED, old=old_name, new=new_name))
    return default if new is None else new


def rename_item(it: Any, renames: Mapping[str, str], where: str = "") -> Any:
    """The item as it is when it has none of the 3.x keys of renames {old: new}; an old key is refused with its 4.0
    name in the message. Anything but a mapping is returned as it is (the caller's own checks refuse it)."""
    if isinstance(it, Mapping):
        for old, new in renames.items():
            if old in it:
                raise ValueError(_t(RENAMED_REMOVED, old=where + old, new=where + new))
    return it
