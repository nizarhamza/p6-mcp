"""Timings of a fixed list of tool calls, for comparing versions on the same PC.

    python tools/bench.py                                   # the synthetic demo database (DEMO-SS225), this checkout
    python tools/bench.py --db C:\\path\\to\\a.db --project PRJ   # any database (a copy is used), one of its projects
    python tools/bench.py --product C:\\wt\\v370 --product .    # two checkouts side by side, with a comparison table
    python tools/bench.py --rounds 3 --only cpm_validate,schedule_risk_1000 --json out.json

Each round runs every product in a process of its own, one after the other (so both see the same state of the
PC; with --rounds the order alternates and the table shows the median). Every process works on its own copy of the
database made with the SQLite backup API in a temp folder (tools/tempwork.py: removed at the end, also on a
failure), with no config file and the full tool profile: the database given is opened read only and never written,
and the maintainer's production database file is refused (REFUSED: SHA-256 of its lower-case file name, so the name
is not written here). Without --db the demo database is built once with tests/fixtures/make_demo.py of the first
product (or this checkout). The calls are those of BENCH_CALLS; a call a product does not have, or that fails,
shows its error. The times include the first-call costs (imports, engine cache) where a call is the first of its
kind: cpm_validate and health_check run twice to show the cached call."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tempwork  # noqa: E402  (tools/tempwork.py: temp folders removed at the end, also on a failure)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REFUSED = {"83cb413c64525eb1f63b6d1d490967066b482a4a0c6086611e67e5d055e7c9b3"}  # never benchmarked, not even a copy
DEMO = "DEMO-SS225"
BENCH_CALLS = (  # (name, call): s = the server module, c = {project, activity, out}
    ("project_summary", lambda s, c: s.p6_project_summary(c["project"])),
    ("cpm_validate", lambda s, c: s.p6_cpm_validate(c["project"], limit=50)),
    ("cpm_validate_again", lambda s, c: s.p6_cpm_validate(c["project"], limit=50)),
    ("health_check", lambda s, c: s.p6_health_check(c["project"], save_snapshot=False)),
    ("health_check_again", lambda s, c: s.p6_health_check(c["project"], save_snapshot=False)),
    ("query_activities", lambda s, c: s.p6_query_activities(c["project"], limit=200)),
    ("critical_path", lambda s, c: s.p6_critical_path(c["project"], limit=200)),
    ("lookahead", lambda s, c: s.p6_lookahead(c["project"], limit=200)),
    ("progress_curve", lambda s, c: s.p6_progress_curve(c["project"])),
    ("schedule_whatif", lambda s, c: s.p6_schedule_whatif(c["project"], [
        {"op": "duration", "task_code": c["activity"], "add_remaining_days": 10}])),
    ("schedule_risk_100", lambda s, c: s.p6_schedule_risk(c["project"], iterations=100, seed=7, workers=1)),
    ("schedule_risk_1000", lambda s, c: s.p6_schedule_risk(c["project"], iterations=1000, seed=7)),
    ("export_dashboard", lambda s, c: s.p6_export_dashboard(c["project"], c["out"])),
)


def refuse(path: str) -> None:
    if hashlib.sha256(os.path.basename(path).lower().encode()).hexdigest() in REFUSED:
        sys.exit(f"Refusing {path}: the production database is never benchmarked.")


def backup_copy(src: str, dst: str) -> None:
    """dst = a copy of src through the SQLite backup API (src opened read only)."""
    refuse(src)
    s = sqlite3.connect("file:" + os.path.abspath(src).replace("\\", "/") + "?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        s.close()
        d.close()


def info(r) -> str:
    """A short note on a result: iterations and workers of a risk run."""
    if not isinstance(r, dict) or "iterations" not in r or "parallel" not in r:
        return ""
    done = r.get("iterations_done", r["iterations"])
    par = r.get("parallel") or {}
    return f"{done} it, {par.get('workers')} w"


def child(args) -> None:
    """One product, one process: time every call and print the result as JSON on the last line."""
    work = tempwork.make("p6_bench_")
    try:
        db = os.path.join(work, "bench.db")
        backup_copy(args.source, db)
        os.environ.update(P6_DB_PATH=db, P6_LOG_DIR=os.path.join(work, "logs"), P6_BACKUP_DIR=os.path.join(work, "bk"),
                          P6MCP_CONFIG=os.path.join(work, "no_config.json"), P6MCP_TOOL_PROFILE="full",
                          P6_SKIP_PROCESS_CHECK="1", P6MCP_TOOL_LANGUAGE="en")
        con = sqlite3.connect("file:" + db.replace("\\", "/") + "?mode=ro", uri=True)
        row = con.execute("SELECT proj_id FROM PROJECT WHERE proj_short_name = ?", (args.project,)).fetchone()
        if row is None:
            sys.exit(f"Project {args.project} not found in {args.source}")
        act = con.execute("SELECT t.task_code FROM TASK t JOIN TASKPRED p ON p.pred_task_id = t.task_id WHERE "
                          "t.proj_id = ? AND t.status_code <> 'TK_Complete' AND t.task_type IN ('TT_Task', 'TT_Rsrc') "
                          "GROUP BY t.task_id ORDER BY COUNT(*) DESC, t.task_id LIMIT 1", (row[0],)).fetchone()
        con.close()
        t0 = time.perf_counter()
        sys.path.insert(0, os.path.abspath(args.product[0]))
        import p6mcp.server as s
        s._refresh()
        out = {"server": s.__file__, "version": getattr(s, "SERVER_VERSION", "?"),
               "import_s": round(time.perf_counter() - t0, 3), "calls": {}}
        ctx = {"project": args.project, "activity": act and act[0], "out": os.path.join(work, "dashboard.xlsx")}
        for name, call in BENCH_CALLS:
            if args.only and name not in args.only:
                continue
            t = time.perf_counter()
            try:
                r = call(s, ctx)
                err = None
            except Exception as e:  # a call this version does not have, or a failure: shown, not fatal
                r, err = None, f"{type(e).__name__}: {e}"[:200]
            sec = time.perf_counter() - t
            out["calls"][name] = {"s": round(sec, 3), "error": err, "info": info(r)}
            print(f"  {name:22s} {sec:8.2f} s  {info(r) or err or ''}", file=sys.stderr, flush=True)
        print("BENCH_JSON " + json.dumps(out))
    finally:
        tempwork.remove(work)  # closes the server's connections and log files in it first


def build_demo(product: str, folder: str) -> str:
    """The synthetic demo database, built by product's tests/fixtures/make_demo.py in its own process (with a
    throwaway config file: never the user's settings)."""
    script = os.path.join(product, "tests", "fixtures", "make_demo.py")
    if not os.path.exists(script):
        sys.exit(f"No {script}: give --db, or a --product that has the demo fixture first")
    env = dict(os.environ, P6MCP_CONFIG=os.path.join(folder, "config.json"), P6MCP_TOOL_LANGUAGE="en")
    for k in ("P6_DB_PATH", "P6MCP_TOOL_PROFILE"):
        env.pop(k, None)
    subprocess.run([sys.executable, script, folder], check=True, env=env, cwd=product, stdout=subprocess.DEVNULL)
    return os.path.join(folder, "demo.db")


def run_one(product: str, source: str, project: str, only) -> dict:
    cmd = [sys.executable, os.path.abspath(__file__), "--child", "--product", product, "--source", source,
           "--project", project] + (["--only", ",".join(only)] if only else [])
    print(f"{product}", file=sys.stderr, flush=True)
    p = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, cwd=product)
    lines = [x for x in p.stdout.splitlines() if x.startswith("BENCH_JSON ")]
    if p.returncode or not lines:
        sys.exit(f"The bench process of {product} failed (exit {p.returncode})")
    return json.loads(lines[-1][len("BENCH_JSON "):])


def table(products: list, runs: dict, names: list) -> str:
    labels = [os.path.basename(os.path.normpath(p)) or p for p in products]
    width = max(10, *(len(x) for x in labels))
    head = f"{'call':22s}" + "".join(f" {x:>{width}s}" for x in labels) + ("    B/A" if len(products) == 2 else "")
    lines = [head, "-" * len(head)]
    for name in names + ["total"]:
        cells, vals = [], []
        for p in products:
            got = runs[p]
            if name == "total":
                per = [sum(r["calls"][n]["s"] for n in names if n in r["calls"]) for r in got]
            else:
                per = [r["calls"][name]["s"] for r in got if name in r["calls"] and not r["calls"][name]["error"]]
            v = statistics.median(per) if per else None
            vals.append(v)
            cells.append(f" {'error':>{width}s}" if v is None else f" {v:{width}.2f}")
        ratio = ""
        if len(products) == 2 and None not in vals and vals[0]:
            ratio = f" {vals[1] / vals[0]:6.2f}"
        lines.append(f"{name:22s}" + "".join(cells) + ratio)
    for p, lab in zip(products, labels, strict=True):
        notes = {n: c["info"] or c["error"] for n, c in runs[p][-1]["calls"].items() if c["info"] or c["error"]}
        if notes:
            lines.append(f"{lab}: " + "; ".join(f"{n} {v}" for n, v in notes.items()))
        lines.append(f"{lab}: version {runs[p][-1]['version']}, {runs[p][-1]['server']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", help="database to copy (default: the synthetic demo database, built in a temp folder)")
    ap.add_argument("--project", help=f"Project ID (default {DEMO} with the demo database; required with --db)")
    ap.add_argument("--product", action="append", help="a checkout to time (at most two; default this one)")
    ap.add_argument("--rounds", type=int, default=1, help="rounds of every product (the table shows the median)")
    ap.add_argument("--only", help="comma-separated call names: " + ", ".join(n for n, _ in BENCH_CALLS))
    ap.add_argument("--json", help="write every run's timings to this file")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--source", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    args.only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    unknown = set(args.only or ()) - {n for n, _ in BENCH_CALLS}
    if unknown:
        ap.error(f"unknown call names: {', '.join(sorted(unknown))}")
    if args.child:
        refuse(args.source)
        child(args)
        return 0
    products = [os.path.abspath(p) for p in (args.product or [ROOT])]
    if len(products) > 2:
        ap.error("--product is given once or twice")
    if args.db:
        refuse(args.db)
        if not os.path.isfile(args.db):
            ap.error(f"no such database: {args.db}")
        if not args.project:
            ap.error("--project is required with --db")
    folder = tempwork.make("p6_bench_src_")
    try:
        source = os.path.abspath(args.db) if args.db else build_demo(products[0], folder)
        project = args.project or DEMO
        runs: dict = {p: [] for p in products}
        for k in range(max(1, args.rounds)):
            for p in (products if k % 2 == 0 else products[::-1]):
                runs[p].append(run_one(p, source, project, args.only))
        names = [n for n, _ in BENCH_CALLS if not args.only or n in args.only]
        print(f"\n{project} on {'a copy of ' + source if args.db else 'the synthetic demo database'}, "
              f"{max(1, args.rounds)} round(s), seconds")
        print(table(products, runs, names))
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump({"project": project, "db": source if args.db else "demo", "runs": runs}, f, indent=1)
    finally:
        tempwork.remove(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
