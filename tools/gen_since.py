"""Write p6mcp/data/since.json: the first release that had each tool and each of its arguments, read from the release
tags of this repository (plan 4.0, 7.3). The skill shop's catalog check refuses a skill whose calls need a newer app
than its min_app_version.

    python tools/gen_since.py               # rewrite since.json (needs the v* tags: git fetch --tags)
    python tools/gen_since.py --next 4.1.0  # the version being developed: what no tag has yet gets it
    python tools/gen_since.py --check       # exit 1 when since.json is not what the tags and the code give

A tool is a function named p6_* with a decorator naming tool (@_tool(...), @mcp.tool()) in p6mcp/server.py or
p6mcp/tools/*.py of a tag; its arguments are the function's parameters (confirm, the internal apply flag, left out).
The working tree is the next version: a tool or argument no tag has gets "next". Only the current tools and arguments
are listed (a removed one is simply absent).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "p6mcp", "data", "since.json")
SKIP_ARGS = {"confirm"}  # the internal apply flag of the write tools, never a client argument


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          check=True).stdout


def _version(tag: str) -> tuple:
    return tuple(int(x) for x in re.match(r"v(\d+)\.(\d+)\.(\d+)$", tag).groups())


def _tools(sources: list[str]) -> dict[str, list[str]]:
    """{tool: [argument names]} of the source texts."""
    out: dict[str, list[str]] = {}
    for text in sources:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("p6_") and any(
                    "tool" in ast.unparse(d) for d in node.decorator_list):
                a = node.args
                out[node.name] = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs if x.arg not in SKIP_ARGS]
    return out


def _tag_sources(tag: str) -> list[str]:
    names = [n for n in _git("ls-tree", "-r", "--name-only", tag, "p6mcp").splitlines()
             if n == "p6mcp/server.py" or re.fullmatch(r"p6mcp/tools/\w+\.py", n)]
    return [_git("show", f"{tag}:{n}") for n in names]


def _tree_sources() -> list[str]:
    paths = [os.path.join(ROOT, "p6mcp", "server.py")]
    tools = os.path.join(ROOT, "p6mcp", "tools")
    paths += sorted(os.path.join(tools, n) for n in os.listdir(tools) if n.endswith(".py"))
    out = []
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            out.append(fh.read())
    return out


def build(next_version: str) -> dict:
    tags = sorted((t for t in _git("tag", "--list", "v*").split() if re.fullmatch(r"v\d+\.\d+\.\d+", t)), key=_version)
    if not tags:
        raise SystemExit("no v* tag in this checkout: run git fetch --tags")
    first_tool: dict[str, str] = {}
    first_arg: dict[tuple, str] = {}
    for tag in tags:
        for tool, args in _tools(_tag_sources(tag)).items():
            first_tool.setdefault(tool, tag[1:])
            for a in args:
                first_arg.setdefault((tool, a), tag[1:])
    now = _tools(_tree_sources())
    out = {tool: {"since": first_tool.get(tool, next_version),
                  "args": {a: first_arg.get((tool, a), next_version) for a in args}}
           for tool, args in sorted(now.items())}
    return {"schema": 1, "next": next_version, "last_tag": tags[-1][1:], "tools": out}


def _text(data: dict) -> str:
    return json.dumps(data, indent=1, sort_keys=True) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--next", help="the version being developed (default: the next of since.json, else this version)")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    nxt = a.next
    if not nxt and os.path.isfile(OUT):
        with open(OUT, encoding="utf-8") as fh:
            nxt = json.load(fh).get("next")
    if not nxt:
        sys.path.insert(0, ROOT)
        from p6mcp import __version__
        nxt = __version__
    text = _text(build(nxt))
    old = open(OUT, encoding="utf-8").read() if os.path.isfile(OUT) else None
    if a.check:
        if old != text:
            print("p6mcp/data/since.json is out of date: run python tools/gen_since.py", file=sys.stderr)
            return 1
        return 0
    if old != text:
        with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print("written: p6mcp/data/since.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
