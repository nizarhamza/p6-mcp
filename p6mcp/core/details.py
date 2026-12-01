"""Activity steps (TASKPROC), notebooks (TASKMEMO) and expenses (PROJCOST) writes (plan F7: p6_update_steps,
p6_update_notebooks, p6_update_expenses). The rows follow what P6 25.12 wrote on a private sample: ids from NEXTKEY,
step sequence numbers by 100, deletes are hard deletes (P6's triggers log REFRDEL), notebook and description text as
P6's MSHTML document (a UTF-8 BLOB with a BOM), and with the project option "Activity percent complete based on
activity steps" the activity's physical % = sum(weight x step %) / sum(weight)."""

from __future__ import annotations

import html
import math
import re
from typing import Any, Mapping, Optional

from p6mcp.core.db import _alive, _cols, _dict, _insert, _next_key, _now_str, _num, _stamp_cols, _task, _update
from p6mcp.core.props import _blob_text
from p6mcp.core.read import ACCRUAL, _memo_text
from p6mcp.messages import _t

STEP_SEQ = 100  # P6 numbers new steps 0, 100, 200...
TEXT_MAX = 100_000  # characters of a notebook or description
NAME_MAX = {"proc_name": 120, "cost_name": 120, "vendor_name": 100, "po_number": 60, "qty_name": 40}
ACCRUAL_CODE = {v: k for k, v in ACCRUAL.items()}  # 'uniform' -> 'CL_Uniform'
HTML_HEAD = ('﻿<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0 Transitional//EN">\r\n<HTML><HEAD>\r\n'
             '<META content="text/html; charset=unicode" http-equiv=Content-Type>\r\n'
             '<META name=GENERATOR content="MSHTML 11.00.10570.1001"></HEAD>\r\n')
STEP_KEYS = ("task_code", "step", "proc_id", "action", "new_name", "weight", "pct_complete", "completed", "description")
NOTE_KEYS = ("task_code", "topic", "text", "action")
EXPENSE_KEYS = ("task_code", "expense", "cost_item_id", "action", "new_name", "category", "cost_account",
                "budgeted_units", "price_per_unit", "budgeted_cost", "actual_cost", "remaining_cost", "unit", "accrual",
                "auto_compute_actuals", "vendor", "po_number", "description")


# ----------------------------------------------------------------- shared

def _keys_ok(it: Any, allowed) -> Mapping:
    if not isinstance(it, Mapping):
        raise ValueError(_t("an item must be an object"))
    bad = sorted(set(it) - set(allowed))
    if bad:
        raise ValueError(_t("unknown key(s) {bad}; allowed: {allowed}", bad=bad, allowed=list(allowed)))
    if not isinstance(it.get("task_code"), str) or not it["task_code"]:
        raise ValueError(_t("task_code is required"))
    return it


def _action(it: Mapping, allowed: tuple, default: str) -> str:
    a = it.get("action", default)
    if a not in allowed:
        raise ValueError(_t("action must be one of {allowed}", allowed=list(allowed)))
    return a


def _text(v: Any, field: str, limit: int = TEXT_MAX) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError(_t("{field} must be a text that is not empty", field=field))
    if len(v) > limit:
        raise ValueError(_t("{field} is limited to {n} characters", field=field, n=limit))
    return v


def _number(v: Any, field: str, lo: float = 0.0, hi: Optional[float] = None) -> float:
    n = None if isinstance(v, bool) else _num(v)
    if n is None or not math.isfinite(n) or n < lo or (hi is not None and n > hi):
        if hi is None:
            raise ValueError(_t("{field} must be a number, 0 or more (not {value!r})", field=field, value=v))
        raise ValueError(_t("{field} must be a number from {lo:g} to {hi:g} (not {value!r})", field=field, lo=lo,
                            hi=hi, value=v))
    return float(n)


def _flag(v: Any, field: str) -> bool:
    if not isinstance(v, bool):
        raise ValueError(_t("{field} must be true or false", field=field))
    return v


def _paras(text: str) -> list[str]:
    """Plain text -> HTML paragraphs as P6's editor writes them: blank lines split paragraphs, a line break is <BR>."""
    out = []
    for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip()):
        lines = [html.escape(x.strip(), quote=False) for x in p.split("\n") if x.strip()]
        if lines:
            out.append("<BR>".join(lines))
    return out


def _html_body(paras: list[str]) -> str:
    """One paragraph is written bare (<BODY>text</BODY>), several as <P> blocks on their own lines (P6 25.12)."""
    if len(paras) == 1:
        return paras[0]
    return "".join(f"\r\n<P>{p}</P>" for p in paras)


def _html_doc(text: str) -> bytes:
    """Plain text -> the notebook / description BLOB P6 stores (UTF-8 with a BOM, CRLF, final CRLF)."""
    return (HTML_HEAD + "<BODY>" + _html_body(_paras(text)) + "</BODY></HTML>\r\n").encode("utf-8")


def _html_append(old: Any, text: str) -> bytes:
    """Existing notebook + new paragraphs, added before </BODY>; a document without a body is rewritten."""
    s = _blob_text(old)
    add = "".join(f"\r\n<P>{p}</P>" for p in _paras(text))
    m = re.search(r"</BODY>", s, re.I)
    if not m:
        return _html_doc((_memo_text(old) + "\n\n" + text) if _memo_text(old) else text)
    body = s[:m.start()]
    if not re.search(r"<P[\s>]", body, re.I):  # a bare one-paragraph body becomes its first <P>
        b = re.search(r"<BODY[^>]*>", body, re.I)
        if b and body[b.end():].strip():
            body = body[:b.end()] + "\r\n<P>" + body[b.end():].strip() + "</P>"
    out = body + add + s[m.start():]
    if not out.startswith("﻿"):
        out = "﻿" + out
    return out.encode("utf-8")


def _short(v: Optional[str], n: int = 60) -> str:
    v = " ".join((v or "").split())
    return v if len(v) <= n else v[:n - 3] + "..."


# ----------------------------------------------------------------- steps

def _step_rows(con, task_id: int) -> list:
    return con.execute("SELECT * FROM TASKPROC WHERE task_id = ?" + _alive(con, "TASKPROC") + " ORDER BY seq_num, proc_id",
                       (task_id,)).fetchall()


def _step_pick(rows, it: Mapping, code: str):
    if it.get("proc_id") is not None:
        hit = [r for r in rows if r["proc_id"] == it["proc_id"]]
        if not hit:
            raise ValueError(_t("{code} has no step with proc_id {id}", code=code, id=it["proc_id"]))
        return hit[0]
    name = it.get("step")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(_t("step (the step name) or proc_id is required"))
    hit = [r for r in rows if r["proc_name"] == name] or [r for r in rows if (r["proc_name"] or "").lower() == name.strip().lower()]
    if not hit:
        raise ValueError(_t("{code} has no step {name!r} (steps: {steps})", code=code, name=name,
                            steps=", ".join(repr(r["proc_name"]) for r in rows) or "-"))
    if len(hit) > 1:
        raise ValueError(_t("{code} has {n} steps named {name!r}: give proc_id ({ids})", code=code, n=len(hit),
                            name=name, ids=", ".join(str(r["proc_id"]) for r in hit)))
    return hit[0]


def _step_values(it: Mapping, cur: Optional[Mapping]) -> dict:
    """The TASKPROC columns an item sets: completed true = 100 % and flag Y, false = 0 % unless pct_complete is given;
    a % of 100 marks the step completed (as P6's Completed box)."""
    out: dict[str, Any] = {}
    if "new_name" in it:
        out["proc_name"] = _text(it["new_name"], "new_name", NAME_MAX["proc_name"]).strip()
    if "weight" in it:
        out["proc_wt"] = _number(it["weight"], "weight")
    pct = _number(it["pct_complete"], "pct_complete", 0, 100) if "pct_complete" in it else None
    if "completed" in it:
        done = _flag(it["completed"], "completed")
        if pct is not None and done != (pct >= 100):
            raise ValueError(_t("completed={done} contradicts pct_complete={pct:g}", done=done, pct=pct))
        pct = 100.0 if done else (pct if pct is not None else 0.0)
    if pct is not None:
        out["complete_pct"], out["complete_flag"] = pct, "Y" if pct >= 100 else "N"
    if "description" in it:
        d = it["description"]
        out["proc_descr"] = None if d is None or d == "" else _html_doc(_text(d, "description"))
    return out


def _step_txt(r: Mapping) -> str:
    return _t("{name!r} weight {w:g}, {pct:g} %", name=r.get("proc_name"), w=float(r.get("proc_wt") or 0),
              pct=float(r.get("complete_pct") or 0))


def _step_set(con, project: str, it: Any) -> dict:
    """Add, change or delete one step of an activity."""
    it = _keys_ok(it, STEP_KEYS)
    act = _action(it, ("add", "update", "delete"), "update")
    t = _task(con, project, it["task_code"])
    code, now = t["task_code"], _now_str(con)
    rows = _step_rows(con, t["task_id"])
    keys = {"task_id": t["task_id"], "task_code": code}
    if act == "add":
        if it.get("proc_id") is not None or "new_name" in it:
            raise ValueError(_t("action add takes step (the new name), not proc_id or new_name"))
        name = _text(it.get("step"), "step", NAME_MAX["proc_name"]).strip()
        vals = _step_values({k: v for k, v in it.items() if k != "step"}, None)
        seq = max((int(r["seq_num"] or 0) for r in rows), default=-STEP_SEQ) + STEP_SEQ
        row = {"proc_id": _next_key(con, "TASKPROC", "proc_id"), "task_id": t["task_id"], "proj_id": t["proj_id"],
               "seq_num": seq, "proc_name": name, "complete_flag": "N", "proc_wt": 1.0, "complete_pct": 0.0, **vals,
               **_stamp_cols(con, "TASKPROC", now, create=True)}
        _insert(con, "TASKPROC", row)
        plan = _t("{code}: add step {step}", code=code, step=_step_txt(row))
        log = {"operation": "add_step", "before": None, "after": {k: row[k] for k in ("proc_id", "seq_num", "proc_name",
                                                                                        "proc_wt", "complete_pct")}}
        keys["proc_id"] = row["proc_id"]
    else:
        cur = _step_pick(rows, it, code)
        keys["proc_id"] = cur["proc_id"]
        before = {k: cur[k] for k in ("proc_name", "proc_wt", "complete_pct", "complete_flag")}
        if act == "delete":
            if set(it) - {"task_code", "step", "proc_id", "action"}:
                raise ValueError(_t("action delete takes task_code and step (or proc_id) only"))
            con.execute("DELETE FROM TASKPROC WHERE proc_id = ?", (cur["proc_id"],))
            plan = _t("{code}: delete step {step}", code=code, step=_step_txt(_dict(cur)))
            log = {"operation": "delete_step", "before": before, "after": None}
        else:
            vals = _step_values(it, cur)
            if not vals:
                raise ValueError(_t("nothing to change: give new_name, weight, pct_complete, completed or description"))
            changed = {k: v for k, v in vals.items() if cur[k] != v}
            if not changed:
                raise ValueError(_t("Nothing to change: step {name!r} of {code} already has those values.",
                                    name=cur["proc_name"], code=code))
            _update(con, "TASKPROC", {"proc_id": cur["proc_id"]}, {**changed, **_stamp_cols(con, "TASKPROC", now, create=False)})
            plan = _t("{code}: step {old} -> {new}", code=code, old=_step_txt(_dict(cur)),
                      new=_step_txt({**_dict(cur), **changed}))
            if "proc_descr" in changed:
                plan += _t(" (description changed)")
            log = {"operation": "update_step", "before": before,
                   "after": {k: v for k, v in changed.items() if k != "proc_descr"}}
    return {"plan": plan, "projects": [], "_task": (t["task_id"], code, t["proj_id"]),
            "log": [{**log, "proj_id": t["proj_id"], "table": "TASKPROC", "keys": keys, "summary": plan}]}


def _steps_physical(con, tasks: dict) -> tuple[list[str], list[dict]]:
    """Physical % of the activities whose steps changed, when their project computes it from steps (P6:
    sum(weight x step %) / sum(weight), no step or no weight leaves it alone). Returns (plan lines, log entries)."""
    if "step_complete_flag" not in _cols(con, "PROJECT"):
        return [], []
    plan, log = [], []
    for tid, (code, pid) in sorted(tasks.items(), key=lambda kv: kv[1][0]):
        on = con.execute("SELECT step_complete_flag FROM PROJECT WHERE proj_id = ?", (pid,)).fetchone()
        if not on or on[0] != "Y":
            continue
        rows = _step_rows(con, tid)
        w = sum(float(r["proc_wt"] or 0) for r in rows)
        if not rows or w <= 0:
            continue
        pct = round(sum(float(r["proc_wt"] or 0) * float(r["complete_pct"] or 0) for r in rows) / w, 6)
        old = con.execute("SELECT phys_complete_pct FROM TASK WHERE task_id = ?", (tid,)).fetchone()[0]
        if old is not None and abs(float(old) - pct) < 1e-9:
            continue
        _update(con, "TASK", {"task_id": tid}, {"phys_complete_pct": pct,
                                                **_stamp_cols(con, "TASK", _now_str(con), create=False)})
        line = _t("{code}: physical % {old} -> {new:g} (from its steps, project option)", code=code,
                  old="-" if old is None else f"{float(old):g}", new=pct)
        plan.append(line)
        log.append({"operation": "update_activity", "proj_id": pid, "table": "TASK",
                    "keys": {"task_id": tid, "task_code": code}, "before": {"phys_complete_pct": old},
                    "after": {"phys_complete_pct": pct}, "summary": line})
    return plan, log


# ----------------------------------------------------------------- notebooks

def _topic(con, name: Any):
    if not isinstance(name, str) or not name.strip():
        raise ValueError(_t("topic (a notebook topic name) is required"))
    flag = " AND task_flag = 'Y'" if "task_flag" in _cols(con, "MEMOTYPE") else ""
    rows = con.execute("SELECT * FROM MEMOTYPE WHERE lower(memo_type) = lower(?)" + flag + _alive(con, "MEMOTYPE"),
                       (name.strip(),)).fetchall()
    if len(rows) != 1:
        names = [r[0] for r in con.execute("SELECT memo_type FROM MEMOTYPE WHERE 1 = 1" + flag + _alive(con, "MEMOTYPE")
                                           + " ORDER BY seq_num, memo_type")]
        raise ValueError(_t("Notebook topic {name!r} not found for activities (topics: {topics})", name=name,
                            topics=", ".join(names) or "-") if not rows else
                         _t("Notebook topic {name!r} is defined {n} times", name=name, n=len(rows)))
    return rows[0]


def _note_set(con, project: str, it: Any) -> dict:
    """Write (replace), append to or delete one notebook topic of an activity."""
    it = _keys_ok(it, NOTE_KEYS)
    act = _action(it, ("set", "append", "delete"), "set")
    t = _task(con, project, it["task_code"])
    mt = _topic(con, it.get("topic"))
    code, topic, now = t["task_code"], mt["memo_type"], _now_str(con)
    cur = con.execute("SELECT * FROM TASKMEMO WHERE task_id = ? AND memo_type_id = ?" + _alive(con, "TASKMEMO")
                      + " ORDER BY memo_id", (t["task_id"], mt["memo_type_id"])).fetchall()
    if len(cur) > 1:
        raise ValueError(_t("{code} has {n} {topic!r} notebooks: edit them in P6", code=code, n=len(cur), topic=topic))
    cur = cur[0] if cur else None
    keys = {"task_id": t["task_id"], "task_code": code, "topic": topic}
    old = _memo_text(cur["task_memo"]) if cur is not None else None
    if act == "delete":
        if "text" in it:
            raise ValueError(_t("action delete takes no text"))
        if cur is None:
            raise ValueError(_t("Nothing to delete: {code} has no {topic!r} notebook.", code=code, topic=topic))
        con.execute("DELETE FROM TASKMEMO WHERE memo_id = ?", (cur["memo_id"],))
        plan = _t("{code}: delete notebook {topic!r} ({text!r})", code=code, topic=topic, text=_short(old))
        keys["memo_id"] = cur["memo_id"]
        log = {"operation": "delete_notebook", "before": {"text": old}, "after": None}
    else:
        text = _text(it.get("text"), "text")
        if not _paras(text):
            raise ValueError(_t("text must be a text that is not empty"))
        if cur is None:
            blob = _html_doc(text)
            row = {"memo_id": _next_key(con, "TASKMEMO", "memo_id"), "task_id": t["task_id"],
                   "memo_type_id": mt["memo_type_id"], "proj_id": t["proj_id"], "task_memo": blob,
                   **_stamp_cols(con, "TASKMEMO", now, create=True)}
            _insert(con, "TASKMEMO", row)
            keys["memo_id"] = row["memo_id"]
            plan = _t("{code}: add notebook {topic!r}: {text!r}", code=code, topic=topic, text=_short(text))
        else:
            blob = _html_append(cur["task_memo"], text) if act == "append" else _html_doc(text)
            if _memo_text(blob) == old:
                raise ValueError(_t("Nothing to change: the {topic!r} notebook of {code} already has that text.",
                                    topic=topic, code=code))
            _update(con, "TASKMEMO", {"memo_id": cur["memo_id"]},
                    {"task_memo": blob, **_stamp_cols(con, "TASKMEMO", now, create=False)})
            keys["memo_id"] = cur["memo_id"]
            plan = (_t("{code}: append to notebook {topic!r}: {text!r}", code=code, topic=topic, text=_short(text))
                    if act == "append" else
                    _t("{code}: replace notebook {topic!r}: {old!r} -> {text!r}", code=code, topic=topic,
                       old=_short(old, 40), text=_short(text, 40)))
        log = {"operation": "set_notebook", "before": None if old is None else {"text": old},
               "after": {"text": _memo_text(blob)}}
    return {"plan": plan, "projects": [],
            "log": [{**log, "proj_id": t["proj_id"], "table": "TASKMEMO", "keys": keys, "summary": plan}]}


# ----------------------------------------------------------------- expenses

def _named_id(con, table: str, idcol: str, cols: tuple, value: Any, label: str) -> Optional[int]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(_t("{label} must be a name", label=label))
    have = [c for c in cols if c in _cols(con, table)]
    for c in have:
        rows = con.execute(f"SELECT {idcol} FROM {table} WHERE lower({c}) = lower(?)" + _alive(con, table),
                           (value.strip(),)).fetchall()
        if len(rows) == 1:
            return rows[0][0]
        if len(rows) > 1:
            raise ValueError(_t("{label} {value!r} matches {n} rows", label=label, value=value, n=len(rows)))
    raise ValueError(_t("{label} {value!r} not found", label=label, value=value))


def _expense_rows(con, task_id: int) -> list:
    return con.execute("SELECT * FROM PROJCOST WHERE task_id = ?" + _alive(con, "PROJCOST") + " ORDER BY cost_item_id",
                       (task_id,)).fetchall()


def _expense_pick(rows, it: Mapping, code: str):
    if it.get("cost_item_id") is not None:
        hit = [r for r in rows if r["cost_item_id"] == it["cost_item_id"]]
        if not hit:
            raise ValueError(_t("{code} has no expense with cost_item_id {id}", code=code, id=it["cost_item_id"]))
        return hit[0]
    name = it.get("expense")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(_t("expense (the expense item name) or cost_item_id is required"))
    hit = [r for r in rows if r["cost_name"] == name] or [r for r in rows if (r["cost_name"] or "").lower() == name.strip().lower()]
    if not hit:
        raise ValueError(_t("{code} has no expense {name!r} (expenses: {names})", code=code, name=name,
                            names=", ".join(repr(r["cost_name"]) for r in rows) or "-"))
    if len(hit) > 1:
        raise ValueError(_t("{code} has {n} expenses named {name!r}: give cost_item_id ({ids})", code=code, n=len(hit),
                            name=name, ids=", ".join(str(r["cost_item_id"]) for r in hit)))
    return hit[0]


def _money(v) -> str:
    return "-" if v is None else f"{float(v):,.2f}"


def _expense_txt(r: Mapping) -> str:
    return _t("{name!r} budget {budget}, actual {actual}, remaining {remaining}", name=r.get("cost_name"),
              budget=_money(r.get("target_cost")), actual=_money(r.get("act_cost")), remaining=_money(r.get("remain_cost")))


def _expense_values(con, it: Mapping, cur: Optional[Mapping], started: bool, add_actual: bool) -> tuple[dict, list[str]]:
    """PROJCOST columns of an item (cur: the row before; None for an add) and notes. Budget: units x price = cost
    (two of the three give the third; one cost alone keeps the units, 1 on an add). Remaining when not given (P6):
    a not started activity links it to the budget (budget - actual); on a started activity a budget change leaves it
    and an actual change takes it from the at completion cost (or adds to it, project option 'Add Actual to
    Remaining')."""
    out: dict[str, Any] = {}
    notes: list[str] = []
    for key, col in (("new_name", "cost_name"), ("vendor", "vendor_name"), ("po_number", "po_number"), ("unit", "qty_name")):
        if key in it:
            v = it[key]
            out[col] = None if v is None or v == "" else _text(v, key, NAME_MAX[col]).strip()
    if "category" in it:
        out["cost_type_id"] = _named_id(con, "COSTTYPE", "cost_type_id", ("cost_type",), it["category"], "category")
    if "cost_account" in it:
        out["acct_id"] = _named_id(con, "ACCOUNT", "acct_id", ("acct_short_name", "acct_name"), it["cost_account"],
                                   "cost_account")
    if "accrual" in it:
        if it["accrual"] not in ACCRUAL_CODE:
            raise ValueError(_t("accrual must be one of {allowed}", allowed=list(ACCRUAL_CODE)))
        out["cost_load_type"] = ACCRUAL_CODE[it["accrual"]]
    if "auto_compute_actuals" in it:
        out["auto_compute_act_flag"] = "Y" if _flag(it["auto_compute_actuals"], "auto_compute_actuals") else "N"
    if "description" in it:
        d = it["description"]
        out["cost_descr"] = None if d is None or d == "" else _html_doc(_text(d, "description"))
    # budget: units x price = cost
    q = _number(it["budgeted_units"], "budgeted_units") if "budgeted_units" in it else None
    p = _number(it["price_per_unit"], "price_per_unit") if "price_per_unit" in it else None
    c = _number(it["budgeted_cost"], "budgeted_cost") if "budgeted_cost" in it else None
    if q is not None and p is not None and c is not None and abs(q * p - c) > 0.005:
        raise ValueError(_t("budgeted_units x price_per_unit ({q:g} x {p:g}) is not budgeted_cost {c:g}", q=q, p=p, c=c))
    cq = float(cur["target_qty"]) if cur is not None and cur["target_qty"] is not None else None
    cp = float(cur["cost_per_qty"]) if cur is not None and cur["cost_per_qty"] is not None else None
    if c is not None and q is None and p is None:
        q = cq if cq else 1.0
        p = c / q if q else c
    elif c is None and (q is not None or p is not None):
        q = q if q is not None else (cq if cq is not None else 1.0)
        p = p if p is not None else (cp if cp is not None else 0.0)
        c = q * p
    elif c is not None:
        if q is None:
            q = c / p if p else (cq or 1.0)
        if p is None:
            p = c / q if q else 0.0
    if c is not None:
        out.update(target_qty=round(q, 6), cost_per_qty=round(p, 6), target_cost=round(c, 2))
    act = _number(it["actual_cost"], "actual_cost") if "actual_cost" in it else None
    rem = _number(it["remaining_cost"], "remaining_cost") if "remaining_cost" in it else None
    if act is not None:
        out["act_cost"] = act
    old_b = float(cur["target_cost"] or 0) if cur is not None else 0.0
    old_a = float(cur["act_cost"] or 0) if cur is not None else 0.0
    old_r = float(cur["remain_cost"] or 0) if cur is not None else 0.0
    if rem is not None:
        out["remain_cost"] = rem
    elif not started:
        if c is not None or act is not None:
            out["remain_cost"] = round(max(0.0, out.get("target_cost", old_b) - out.get("act_cost", old_a)), 2)
    else:
        r = old_r
        if act is not None and not add_actual:
            r = max(0.0, old_a + old_r - act)
        if cur is None or r != old_r:
            out["remain_cost"] = round(r, 2)
        if cur is None and c and not r:
            notes.append(_t("remaining cost 0: the activity has started, so P6 does not link the budget to it "
                            "(give remaining_cost)"))
    return out, notes


def _expense_set(con, project: str, it: Any) -> dict:
    """Add, change or delete one expense of an activity."""
    it = _keys_ok(it, EXPENSE_KEYS)
    act = _action(it, ("add", "update", "delete"), "update")
    t = _task(con, project, it["task_code"])
    code, now = t["task_code"], _now_str(con)
    started = t["status_code"] != "TK_NotStart"
    pr = con.execute("SELECT add_act_remain_flag FROM PROJECT WHERE proj_id = ?", (t["proj_id"],)).fetchone() \
        if "add_act_remain_flag" in _cols(con, "PROJECT") else None
    add_actual = bool(pr and pr[0] == "Y")
    rows = _expense_rows(con, t["task_id"])
    keys = {"task_id": t["task_id"], "task_code": code}
    shown = ("cost_name", "target_cost", "act_cost", "remain_cost")
    if act == "add":
        if it.get("cost_item_id") is not None or "new_name" in it:
            raise ValueError(_t("action add takes expense (the new name), not cost_item_id or new_name"))
        name = _text(it.get("expense"), "expense", NAME_MAX["cost_name"]).strip()
        vals, notes = _expense_values(con, {k: v for k, v in it.items() if k != "expense"}, None, started, add_actual)
        row = {"cost_item_id": _next_key(con, "PROJCOST", "cost_item_id"), "proj_id": t["proj_id"],
               "task_id": t["task_id"], "cost_name": name, "act_cost": 0.0, "remain_cost": 0.0, "target_cost": 0.0,
               "cost_per_qty": 0.0, "target_qty": 1.0, "cost_load_type": "CL_Uniform", "auto_compute_act_flag": "N",
               **vals, **_stamp_cols(con, "PROJCOST", now, create=True)}
        _insert(con, "PROJCOST", row)
        keys["cost_item_id"] = row["cost_item_id"]
        plan = _t("{code}: add expense {expense}", code=code, expense=_expense_txt(row))
        log = {"operation": "add_expense", "before": None, "after": {k: row[k] for k in shown}}
    else:
        cur = _expense_pick(rows, it, code)
        keys["cost_item_id"] = cur["cost_item_id"]
        before = {k: cur[k] for k in shown}
        notes = []
        if act == "delete":
            if set(it) - {"task_code", "expense", "cost_item_id", "action"}:
                raise ValueError(_t("action delete takes task_code and expense (or cost_item_id) only"))
            con.execute("DELETE FROM PROJCOST WHERE cost_item_id = ?", (cur["cost_item_id"],))
            plan = _t("{code}: delete expense {expense}", code=code, expense=_expense_txt(_dict(cur)))
            log = {"operation": "delete_expense", "before": before, "after": None}
        else:
            vals, notes = _expense_values(con, it, cur, started, add_actual)
            changed = {k: v for k, v in vals.items() if cur[k] != v}
            if not changed:
                raise ValueError(_t("Nothing to change: expense {name!r} of {code} already has those values.",
                                    name=cur["cost_name"], code=code))
            _update(con, "PROJCOST", {"cost_item_id": cur["cost_item_id"]},
                    {**changed, **_stamp_cols(con, "PROJCOST", now, create=False)})
            plan = _t("{code}: expense {old} -> {new}", code=code, old=_expense_txt(_dict(cur)),
                      new=_expense_txt({**_dict(cur), **changed}))
            log = {"operation": "update_expense", "before": before,
                   "after": {k: v for k, v in changed.items() if k != "cost_descr"}}
    if notes:
        plan += " (" + "; ".join(notes) + ")"
    return {"plan": plan, "projects": [], "_sum": (t["proj_id"], None, None),
            "log": [{**log, "proj_id": t["proj_id"], "table": "PROJCOST", "keys": keys, "summary": plan}]}
