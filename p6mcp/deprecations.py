"""Deprecation notices of 3.8.0, the bridge to 4.0 (plan items B1 to B8), and the 4.0 refusals of the removed forms.

4.0 refuses, for one release, each form it removed, with the replacement in the message: the `confirm` argument
(CONFIRM_REMOVED, in registry._gated) and the singular write tools (REMOVED_TOOLS, answered by registry.refuse_removed
for a client that still calls one). The 3.8.0 notices below stay for the forms 4.0 has not removed yet.

A call that uses a form 4.0 removes (the `confirm` alias, a singular write tool, an argument or item key renamed in
4.0, such as sample_size for limit, p6_health_check_compare) still works and gets a `deprecations` key in its
result: a list of short messages (English and French, through the tool message catalog) naming the replacement. The
key is there only when an old form was used, so every other result stays byte for byte what 3.7.0 returned.

B4 (hours behind explain=True) and B8 (compatibility code dropped) have no argument to detect: README "Coming in
4.0" documents them.

The notices of one call are collected in a context variable: `collecting` (run by registry._gated for client calls
and by the _tool wrapper for direct calls) starts the list unless an outer call already did, and the outermost
call adds it to its result when the result is a dict. Nested tool calls (the dashboard runs p6_health_check) add
their notices to the outer call's list.

Renamed arguments (`pick`) and item keys (`rename_item`): the new name and the old one are both accepted; the old
one adds a notice; both given with different values are refused.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, Mapping, Optional

from p6mcp.messages import _t

_NOTES: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("p6_deprecations", default=None)

RENAMED = "{old} is renamed {new} in 4.0, where {old} stops working: use {new}."
CONFLICT = "{new} and {old} (its old name) differ: give {new} only."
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
    """Value of an argument renamed in 4.0: new (the 4.0 name) or old (with a notice); both given and different is
    refused; neither gives default."""
    if old is None:
        return default if new is None else new
    if new is not None and new != old:
        raise ValueError(_t(CONFLICT, new=new_name, old=old_name))
    note(_t(RENAMED, old=old_name, new=new_name))
    return old


def rename_item(it: Any, renames: Mapping[str, str], where: str = "") -> Any:
    """A copy of an item (dict) with each 3.x key of renames {old: new} moved to its 4.0 name, the one the code reads
    (an old key adds a notice; both keys with different values are refused). Anything but a mapping is returned as
    it is (the caller's own checks refuse it)."""
    if not isinstance(it, Mapping):
        return it
    out = dict(it)
    for old, new in renames.items():
        if old in out:
            value = out.pop(old)
            if new in out and out[new] != value:
                raise ValueError(_t(CONFLICT, new=where + new, old=where + old))
            note(_t(RENAMED, old=where + old, new=where + new))
            out[new] = value
    return out
