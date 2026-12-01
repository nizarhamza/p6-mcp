"""p6mcp/data/since.json (plan 4.0, 7.3): the first release of every tool and argument, for the skill shop's check of
min_app_version. tools/gen_since.py writes it from the release tags (not available in a shallow CI checkout): here,
it must list exactly the tools and arguments of this code, with versions no later than the one being developed."""

from __future__ import annotations

import inspect
import json
import os
import re

import p6mcp

PATH = os.path.join(os.path.dirname(p6mcp.__file__), "data", "since.json")


def _v(s: str) -> tuple:
    assert re.fullmatch(r"\d+\.\d+\.\d+", s), s
    return tuple(int(x) for x in s.split("."))


def test_since_lists_every_tool_and_argument_of_this_code(server):
    with open(PATH, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["schema"] == 1 and _v(data["last_tag"]) < _v(data["next"])
    assert _v(data["next"]) >= _v(p6mcp.__version__)
    tools = data["tools"]
    module_fns = {n: getattr(server, n) for n in server.REGISTERED}
    assert set(tools) == set(module_fns), "run python tools/gen_since.py"
    for name, fn in module_fns.items():
        params = [p for p in inspect.signature(inspect.unwrap(fn)).parameters if p != "confirm"]
        entry = tools[name]
        assert sorted(entry["args"]) == sorted(params), (name, "run python tools/gen_since.py")
        assert all(_v(entry["since"]) <= _v(v) <= _v(data["next"]) for v in entry["args"].values()), name


def test_since_is_packaged():
    with open(os.path.join(os.path.dirname(os.path.dirname(PATH)), "..", "pyproject.toml"), encoding="utf-8") as fh:
        assert '"data/since.json"' in fh.read()
