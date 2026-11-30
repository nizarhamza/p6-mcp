"""The 4.0 refusals of removed forms (plan items B1 to B8), and the 3.8.0 deprecation notices still in force.

4.0 refuses, for one release, each form it removed, with the replacement in the message:
- the `confirm` argument (CONFIRM_REMOVED, in registry._gated);
- the singular write tools (REMOVED_TOOLS, answered by registry.refuse_removed for a client that still calls one);
- the renamed arguments (`pick`: target, sample_size, dates, predecessor_project, original_duration_days,
  remaining_duration_days) and item keys (`rename_item`: type, predecessor_project, project of new activity links,
  original_duration_days, remaining_duration_days): RENAMED_REMOVED names the 4.0 name. The old arguments stay in the
  tool signatures (left out of the published schema by registry.HIDDEN_OLD) and the item TypedDicts let unknown keys
  through (OLD_KEYS_PASS), so the client gets the refusal instead of a silent drop.

The notices that remain (p6_health_check_compare, B7) are collected in a context variable: `collecting` (run by
registry._gated for client calls and by the _tool wrapper for direct calls) starts the list unless an outer call
already did, and the outermost call adds it to its result as `deprecations` when the result is a dict.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, Mapping, Optional

from p6mcp.messages import _t

_NOTES: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("p6_deprecations", default=None)

RENAMED_REMOVED = "{old} was renamed {new} in 4.0: use {new}."
CONFIRM_REMOVED = ("confirm was removed in 4.0: apply a write with dry_run=false and the confirmation_token of its "
                   "dry run.")
TOOL_REMOVED = "{tool} was removed in 4.0: use {batch} with {arg}=[...] (one entry for a single edit)."

# The singular write tools 4.0 removed (B2): name -> (batch tool, its list argument)
REMOVED_TOOLS: dict[str, tuple[str, str]] = {
    "p6_add_relationship": ("p6_add_relationships", "items"),
    "p6_update_relationship": ("p6_update_relationships", "items"),
    "p6_delete_relationship": ("p6_delete_relationships", "pairs"),
    "p6_update_activity": ("p6_update_activities", "items"),
    "p6_update_assignment": ("p6_update_assignments", "items"),
    "p6_update_udf": ("p6_update_udfs", "items"),
}
HC_COMPARE = ("p6_health_check_compare is removed in 4.0: use p6_health_check(project, compare_with=...) with the "
              "same before and after values.")


def removed_tool(name: str):
    """The refusal of a tool 4.0 removed (a Msg naming its replacement), or None for any other name."""
    if name not in REMOVED_TOOLS:
        return None
    batch, arg = REMOVED_TOOLS[name]
    return _t(TOOL_REMOVED, tool=name, batch=batch, arg=arg)


def note(message: str) -> None:
    """Record a notice for the result of the current call (nothing outside a call)."""
    notes = _NOTES.get()
    if notes is not None and message not in notes:
        notes.append(message)


def collecting(run: Callable, *a: Any, **k: Any) -> Any:
    """run(*a, **k); when this is the outermost call, its notices go into a dict result as `deprecations`."""
    if _NOTES.get() is not None:
        return run(*a, **k)
    token = _NOTES.set([])
    try:
        res = run(*a, **k)
        notes = list(_NOTES.get() or ())
    finally:
        _NOTES.reset(token)
    if notes and isinstance(res, dict):
        res["deprecations"] = notes
    return res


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
