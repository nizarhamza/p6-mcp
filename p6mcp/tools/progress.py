"""Progress update from a spreadsheet: p6_import_progress reads a CSV or Excel file (one row per activity), matches
its columns to the progress fields, and writes the rows that change something through the same path as
p6_update_activities (_act_update in _batch, _batch_commit: one transaction, all or nothing, one edit log entry per
activity, the backup before the first write).

Reading: CSV with the encoding (UTF-8 with or without BOM, UTF-16 with BOM, else cp1252) and the delimiter
(, ; tab |) found from the file; .xlsx / .xlsm through openpyxl in read-only mode with the cached values (never the
formulas). The header row is the row of the first HEADER_SCAN rows that names the most known columns (on a tie the
later one: P6's Excel export puts its field names on row 1 and the column titles on row 2).

Columns: matched case, accent, space and punctuation insensitive against ALIASES (English names, the titles P6
uses, French equivalents); mapping= overrides field by field. A mapping given by the caller is remembered per
Project ID (MAPPINGS_FILE under the app's local data folder) once an import with it is applied, and reused when the
file has every column it names.

Fields written: the ones p6_update_activities takes for progress (actual start and finish, remaining duration in
days of the activity calendar, physical % complete). Columns P6 has but this edit path does not write (duration,
activity and units % complete, suspend, resume, expected finish) are reported as unsupported, never written.
"""

from __future__ import annotations

import codecs
import csv
import io
import json
import math
import os
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Optional

from p6mcp import config as _config
from p6mcp.core.constants import HPD_SQL
from p6mcp.registry import DateOrder, ProgressMapping, ProjectId, _tool
from p6mcp import deprecations as _dep
from p6mcp.core.db import _alive, _db_dt, _project_id
from p6mcp.core.writes import MAX_BATCH, _act_update, _batch, _batch_commit, _write_session
from p6mcp.messages import _join, _t

EXTENSIONS_CSV = (".csv", ".txt", ".tsv")
EXTENSIONS_XLSX = (".xlsx", ".xlsm")
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILE_ROWS = 20000  # data rows read from one file
HEADER_SCAN = 15  # rows searched for the header row
SKIPPED_SHOWN = 200  # skipped rows listed in the result (all are counted)
MAPPINGS_FILE = "progress_mappings.json"

FIELDS = ("task_code", "actual_start", "actual_finish", "remaining_days", "physical_pct")
LABELS = {"task_code": "Activity ID", "actual_start": "Actual Start", "actual_finish": "Actual Finish",
          "remaining_days": "Remaining Duration", "physical_pct": "Physical % Complete"}
DATE_FIELDS = ("actual_start", "actual_finish")
# Header names per field, in priority order (the first one present wins). English, P6's column titles and field
# names, French.
ALIASES: dict[str, tuple[str, ...]] = {
    "task_code": ("Activity ID", "ActivityID", "Act ID", "Activity Code", "Task ID", "Task Code", "task_code",
                  "ID activité", "ID de l'activité", "Code activité", "Code de l'activité", "Identifiant activité",
                  "Identifiant de l'activité"),
    "actual_start": ("Actual Start", "Actual Start Date", "Act Start", "Actual Begin", "Start Actual",
                     "act_start_date", "Début réel", "Date de début réel", "Date de début réelle", "Début effectif",
                     "Date de début effective"),
    "actual_finish": ("Actual Finish", "Actual Finish Date", "Actual End", "Actual End Date", "Act Finish",
                      "Act End", "Finish Actual", "act_end_date", "Fin réelle", "Date de fin réelle",
                      "Fin effective", "Date de fin effective"),
    "remaining_days": ("Remaining Duration", "Rem Duration", "Remaining Dur", "Rem Dur", "Remaining Days",
                       "Days Remaining", "Durée restante", "Durée rest", "Jours restants",
                       "remaining_duration_days"),  # the 3.8.0 field name, as a column header
    "physical_pct": ("Physical % Complete", "Physical Percent Complete", "Physical Pct Complete", "Physical %",
                     "% Physical", "Physical Complete", "phys_complete_pct", "% physique", "% physique achevé",
                     "% achevé physique", "Pourcentage physique", "% Complete", "Percent Complete", "Pct Complete",
                     "% Progress", "Progress %", "Progress", "% avancement", "% d'avancement", "Avancement",
                     "% achevé"),
}
# Columns P6 has that this edit path does not write: reported, never written
UNSUPPORTED_ALIASES: dict[str, tuple[str, ...]] = {
    "duration_pct": ("Duration % Complete", "Duration Percent Complete", "Duration %", "% Duration", "% durée",
                     "% achevé durée", "% durée achevé"),
    "activity_pct": ("Activity % Complete", "Activity Percent Complete", "% achevé de l'activité",
                     "% activité achevé", "% achevé activité"),
    "units_pct": ("Units % Complete", "Units Percent Complete", "% unités", "% achevé unités"),
    "suspend_date": ("Suspend Date", "Suspend", "Date de suspension", "Suspension"),
    "resume_date": ("Resume Date", "Resume", "Date de reprise", "Reprise"),
    "expected_finish": ("Expected Finish", "Expected Finish Date", "Expected End", "Fin attendue",
                        "Date de fin attendue"),
}
WHY_DURATION_PCT = ("Duration % Complete is computed by P6 from the original and remaining durations: give the "
                    "Remaining Duration instead.")
WHY_ACTIVITY_PCT = ("Activity % Complete follows each activity's percent complete type: if the column holds physical "
                    "percents, map it with mapping={{\"physical_pct\": \"{column}\"}}.")
WHY_UNITS_PCT = "Units % Complete comes from the resource assignments: p6_update_assignments changes their units."
WHY_SUSPEND = ("Suspend dates are not written by the activity edit path of this server (p6_update_activities): enter "
               "them in P6.")
WHY_RESUME = ("Resume dates are not written by the activity edit path of this server (p6_update_activities): enter "
              "them in P6.")
WHY_EXPECTED = ("Expected finish dates are not written by the activity edit path of this server "
                "(p6_update_activities): enter them in P6.")
UNIT_WORDS = {"d", "day", "days", "j", "jour", "jours"}  # trailing unit words a header may carry: "(d)", "(days)"
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
          "oct": 10, "nov": 11, "dec": 12, "janv": 1, "fev": 2, "fevr": 2, "mars": 3, "avr": 4, "mai": 5, "juin": 6,
          "juil": 7, "aou": 8, "aout": 8}
_TIME = r"(?:[ T]+(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*([AaPp][Mm])?)?"
_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})" + _TIME + r"$")
_NUMERIC = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})" + _TIME + r"$")
_NAMED = re.compile(r"^(\d{1,2})[\s\-./]+([^\W\d_]+)\.?[\s\-./]+(\d{4}|\d{2})" + _TIME + r"$")
_NAMED_US = re.compile(r"^([^\W\d_]+)\.?\s+(\d{1,2}),?\s+(\d{4})" + _TIME + r"$")
_FLAGS = re.compile(r"(?:\s+A|\s*\*)+\s*$")  # P6 marks actual dates with " A" and constrained dates with "*"
_DAYS = re.compile(r"^(-?\d+(?:[.,]\d+)?)\s*(d|days?|j|jours?)?$", re.I)
_HOURS = re.compile(r"^-?\d+(?:[.,]\d+)?\s*(h|hrs?|hours?|heures?)$", re.I)
_PCT = re.compile(r"^(-?\d+(?:[.,]\d+)?)\s*%?$")
EXCEL_EPOCH = datetime(1899, 12, 30)
SERIAL_RANGE = (20000, 80000)  # Excel serial dates accepted from a number cell: 1954 to 2119


class _CellError(ValueError):
    """A cell this import cannot read (the row is reported as an error: nothing is written)."""


def _norm(text: Any) -> str:
    """Header key: accents, case, spaces and punctuation dropped, '%' kept as 'pct', a trailing unit word dropped."""
    s = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower().replace("%", " pct ")
    words = re.findall(r"[a-z0-9]+", s)
    while len(words) > 1 and words[-1] in UNIT_WORDS:
        words.pop()
    return "".join(words)


_ALIAS_KEYS = {f: [_norm(a) for a in names] for f, names in {**ALIASES, **UNSUPPORTED_ALIASES}.items()}
_seen: dict[str, str] = {}
for _f, _keys in _ALIAS_KEYS.items():
    for _k in _keys:
        assert _seen.setdefault(_k, _f) == _f, f"header alias {_k} given to {_seen[_k]} and {_f}"
_FIELD_KEYS = {**{_norm(f): f for f in FIELDS}, **{_norm(LABELS[f]): f for f in FIELDS}}


# ----------------------------------------------------------------- reading the file

def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8):].decode("utf-8", errors="replace"), "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace"), "cp1252"


def _delimiter(text: str) -> str:
    """The delimiter that splits the first lines into the most rows of one width (2 columns at least)."""
    lines = [ln for ln in text.splitlines()[:40] if ln.strip()]
    best, score = ",", (0, 0)
    for d in (",", ";", "\t", "|"):
        widths = [len(r) for r in csv.reader(lines, delimiter=d)]
        if not widths:
            continue
        width, n = Counter(widths).most_common(1)[0]
        if width >= 2 and (n, width) > score:
            best, score = d, (n, width)
    return best


def _read_csv(path: str) -> dict:
    with open(path, "rb") as fh:
        text, encoding = _decode(fh.read())
    delim = _delimiter(text)
    rows = [[(v, None) for v in r] for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim)]
    return {"kind": "csv", "encoding": encoding, "delimiter": {"\t": "tab"}.get(delim, delim), "rows": rows}


def _openpyxl():
    try:
        import openpyxl
    except ImportError:
        raise ValueError(_t("Reading Excel files needs the openpyxl package, missing here: save the sheet as .csv, "
                            "or reinstall MCP for Primavera P6.")) from None
    return openpyxl


def _sheet_rows(ws) -> list:
    rows = []
    for r in ws.iter_rows():
        rows.append([(c.value, getattr(c, "number_format", None)) for c in r])
        if len(rows) > MAX_FILE_ROWS + HEADER_SCAN:
            break
    return rows


def _read_xlsx(path: str, sheet: Optional[str], keys: set) -> dict:
    openpyxl = _openpyxl()
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as e:  # a damaged or protected workbook: zipfile, KeyError, InvalidFileException...
        raise ValueError(_t("{name} cannot be read as an Excel workbook: {error}", name=os.path.basename(path),
                            error=f"{type(e).__name__}: {e}")) from None
    try:
        if sheet is not None:
            if sheet not in wb.sheetnames:
                raise ValueError(_t("Sheet {sheet!r} not found in {name}; sheets: {sheets}", sheet=sheet,
                                    name=os.path.basename(path), sheets=wb.sheetnames))
            return {"kind": "xlsx", "sheet": sheet, "rows": _sheet_rows(wb[sheet])}
        first = None
        for name in wb.sheetnames:  # the first sheet with an Activity ID column (P6's export: TASK first)
            rows = _sheet_rows(wb[name])
            first = first or (name, rows)
            if any(_norm(v) in keys for row in rows[:HEADER_SCAN] for v, _f in row if not _blank(v)):
                return {"kind": "xlsx", "sheet": name, "rows": rows}
        if first is None:
            raise ValueError(_t("{name} has no sheet", name=os.path.basename(path)))
        return {"kind": "xlsx", "sheet": first[0], "rows": first[1]}
    finally:
        wb.close()


def _read_table(path: Any, sheet: Optional[str], id_keys: set) -> dict:
    if not isinstance(path, str) or not path.strip():
        raise ValueError(_t("path is required: the CSV or Excel file to import"))
    p = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isfile(p):
        raise ValueError(_t("File not found: {path}", path=p))
    ext = os.path.splitext(p)[1].lower()
    if ext == ".xls":
        raise ValueError(_t("{name} is in the old Excel format (.xls), which is not read: save it as .xlsx or .csv.",
                            name=os.path.basename(p)))
    if ext not in EXTENSIONS_CSV + EXTENSIONS_XLSX:
        raise ValueError(_t("{name}: give a .csv or .xlsx file (also .txt, .tsv, .xlsm).", name=os.path.basename(p)))
    if os.path.getsize(p) > MAX_FILE_BYTES:
        raise ValueError(_t("{name} is larger than {mb} MB.", name=os.path.basename(p), mb=MAX_FILE_BYTES // 1048576))
    if ext in EXTENSIONS_XLSX:
        f = _read_xlsx(p, sheet, id_keys)
    else:
        if sheet is not None:
            raise ValueError(_t("sheet applies to Excel files only; {name} is a text file.", name=os.path.basename(p)))
        f = _read_csv(p)
    f["name"], f["path"] = os.path.basename(p), p
    return f


# ----------------------------------------------------------------- columns

def _field_of(key: Any) -> str:
    f = _FIELD_KEYS.get(_norm(key)) if isinstance(key, str) else None
    if f is None:
        raise ValueError(_t("mapping: unknown field {key!r}; fields: {fields} (or their P6 titles: {labels})",
                            key=key, fields=list(FIELDS), labels=[LABELS[f] for f in FIELDS]))
    return f


def _given(mapping: Any) -> dict:
    """mapping= as {field: header or None}."""
    if mapping is None:
        return {}
    if not isinstance(mapping, dict):
        raise ValueError(_t("mapping: an object {{field: column header}}"))
    out: dict[str, Optional[str]] = {}
    for k, v in mapping.items():
        if v is not None and not isinstance(v, str):
            raise ValueError(_t("mapping: the column of {key!r} must be its header text, or null", key=k))
        if k == "remaining_duration_days":  # the 3.8.0 field name
            raise ValueError(_t(_dep.RENAMED_REMOVED, old="mapping.remaining_duration_days",
                                new="mapping.remaining_days"))
        out[_field_of(k)] = None if _blank(v) else v
    return out


def _remembered(project: str) -> Optional[dict]:
    m = _load_mappings().get(project)
    if not (isinstance(m, dict) and isinstance(m.get("mapping"), dict)):
        return None
    # a mapping remembered by 3.8.0 names the remaining duration field remaining_duration_days
    return {("remaining_days" if k == "remaining_duration_days" else k): v for k, v in m["mapping"].items()}


def _header_row(rows: list, keys: set) -> int:
    best, score = -1, 0
    for i, row in enumerate(rows[:HEADER_SCAN]):
        s = len({_norm(v) for v, _f in row if not _blank(v)} & keys)
        if s and s >= score:  # a tie goes to the later row (P6's export: field names, then titles)
            best, score = i, s
    return best


def _why(field: str, column: str) -> Any:
    if field == "duration_pct":
        return _t(WHY_DURATION_PCT)
    if field == "activity_pct":
        return _t(WHY_ACTIVITY_PCT, column=column)
    if field == "units_pct":
        return _t(WHY_UNITS_PCT)
    if field == "suspend_date":
        return _t(WHY_SUSPEND)
    if field == "resume_date":
        return _t(WHY_RESUME)
    return _t(WHY_EXPECTED)


def _columns(f: dict, given: dict, remembered: Optional[dict]) -> dict:
    """Header row, field -> column index, the source of the mapping and the unsupported columns."""
    rows = f["rows"]
    alias_keys = {k for ks in _ALIAS_KEYS.values() for k in ks}
    keys = alias_keys | {_norm(v) for v in list(given.values()) + list((remembered or {}).values()) if v}
    h = _header_row(rows, keys)
    if h < 0:
        field, header = next(((k, v) for k, v in given.items() if v), (None, None))
        if header:
            raise ValueError(_t("mapping: no column {header!r} for {field} in the first {n} rows of {name}",
                                header=header, field=field, n=HEADER_SCAN, name=f["name"]))
        raise ValueError(_t("No header row with an Activity ID column in the first {n} rows of {name}: name the "
                            "column with mapping={{\"task_code\": \"<header>\"}}.", n=HEADER_SCAN, name=f["name"]))
    headers = [("" if _blank(v) else str(v).strip()) for v, _f in rows[h]]
    where: dict[str, int] = {}
    for i, text in enumerate(headers):
        if text:
            where.setdefault(_norm(text), i)

    def col(field: str, header: str) -> int:
        i = where.get(_norm(header))
        if i is None:
            raise ValueError(_t("mapping: no column {header!r} for {field} in {name}; columns: {columns}",
                                header=header, field=field, name=f["name"], columns=[x for x in headers if x]))
        return i

    usable = remembered is not None and not given and all(
        _norm(v) in where for v in remembered.values() if isinstance(v, str) and v)
    source = "given" if given else "remembered" if usable else "auto"
    cols: dict[str, Optional[int]] = {}
    named: dict[str, Optional[str]] = {}  # the mapping to remember: field -> header text or None
    for field in FIELDS:
        pick = given if field in given else remembered if usable and field in remembered else None
        if pick is not None:
            v = pick[field]
            cols[field] = None if not v else col(field, v)
        else:
            cols[field] = next((where[k] for k in _ALIAS_KEYS[field] if k in where), None)
        named[field] = None if cols[field] is None else headers[cols[field]]
    if cols["task_code"] is None:
        raise ValueError(_t("No Activity ID column in {name}: name it with mapping={{\"task_code\": \"<header>\"}}; "
                            "columns: {columns}", name=f["name"], columns=[x for x in headers if x]))
    if all(cols[x] is None for x in FIELDS[1:]):
        raise ValueError(_t("No progress column in {name} (Actual Start, Actual Finish, Remaining Duration, Physical "
                            "% Complete): name them with mapping=; columns: {columns}", name=f["name"],
                            columns=[x for x in headers if x]))
    used = {i for i in cols.values() if i is not None}
    unsupported = []
    for field, ks in _ALIAS_KEYS.items():
        if field in FIELDS:
            continue
        i = next((where[k] for k in ks if k in where and where[k] not in used), None)
        if i is not None:
            n = sum(1 for row in rows[h + 1:] if i < len(row) and not _blank(row[i][0]))
            unsupported.append({"column": headers[i], "field": field, "values": n,
                                "reason": _why(field, headers[i])})
    return {"header_row": h, "headers": headers, "cols": cols, "named": named, "source": source,
            "unsupported": unsupported}


# ----------------------------------------------------------------- cell values

def _year(y: str) -> int:
    n = int(y)
    return n if len(y) == 4 else 2000 + n if n < 70 else 1900 + n


def _clock(hh: Optional[str], mm: Optional[str], ampm: Optional[str]) -> Optional[tuple[int, int]]:
    if hh is None:
        return None
    h, m = int(hh), int(mm)
    if ampm:
        if not 1 <= h <= 12:
            raise _CellError("hour")
        h = h % 12 + (12 if ampm.lower() == "pm" else 0)
    if h > 23 or m > 59:
        raise _CellError("hour")
    return h, m


def _month(word: str) -> int:
    w = unicodedata.normalize("NFKD", word).encode("ascii", "ignore").decode().lower()
    for k in (w, w[:4], w[:3] if w[:3] != "jui" else ""):
        if k in MONTHS:
            return MONTHS[k]
    raise _CellError("month")


def _text(y: int, m: int, d: int, clock: Optional[tuple[int, int]]) -> str:
    day = date(y, m, d)  # ValueError for 31 February
    return day.isoformat() if clock is None else f"{day.isoformat()} {clock[0]:02d}:{clock[1]:02d}"


def _from_datetime(v: datetime) -> str:
    return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M")


def _date_cell(v: Any) -> Any:
    """A date cell -> 'YYYY-MM-DD[ HH:MM]', or ('dm', a, b, year, clock) for a numeric a/b/year date whose order
    the whole file decides, or None when empty. _CellError when it is not a date."""
    if _blank(v):
        return None
    if isinstance(v, datetime):
        return _from_datetime(v)
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if not (math.isfinite(v) and SERIAL_RANGE[0] <= v <= SERIAL_RANGE[1]):
            raise _CellError("serial")
        return _from_datetime(EXCEL_EPOCH + timedelta(minutes=round(v * 1440)))
    s = _FLAGS.sub("", str(v).strip())
    try:
        if re.fullmatch(r"\d+(?:[.,]\d+)?", s):
            return _date_cell(float(s.replace(",", ".")))
        m = _ISO.match(s)
        if m:
            return _text(int(m[1]), int(m[2]), int(m[3]), _clock(m[4], m[5], m[6]))
        m = _NUMERIC.match(s)
        if m:
            return ("dm", int(m[1]), int(m[2]), _year(m[3]), _clock(m[4], m[5], m[6]))
        m = _NAMED.match(s)
        if m:
            return _text(_year(m[3]), _month(m[2]), int(m[1]), _clock(m[4], m[5], m[6]))
        m = _NAMED_US.match(s)
        if m:
            return _text(int(m[3]), _month(m[1]), int(m[2]), _clock(m[4], m[5], m[6]))
    except ValueError:
        pass
    raise _CellError("date")


def _number(v: Any, fmt: Optional[str], pct: bool) -> Optional[float]:
    """A duration (days) or a percent cell. _CellError when it is not a number."""
    if _blank(v):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        f = float(v) * (100 if pct and fmt and "%" in fmt else 1)  # a 45 % Excel cell holds 0.45
    else:
        s = str(v).strip()
        if not pct and _HOURS.match(s):
            raise _CellError("hours")
        m = (_PCT if pct else _DAYS).match(s.replace(" ", " "))
        if not m:
            raise _CellError("number")
        f = float(m[1].replace(",", "."))
    if not math.isfinite(f):
        raise _CellError("number")
    return round(f, 6)


def _code_cell(v: Any) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return "" if _blank(v) else str(v).strip()


def _cell_error(kind: str, field: str, value: Any) -> Any:
    label = LABELS[field]
    if kind == "hours":
        return _t("{label} {value!r} is in hours: give days of the activity calendar", label=label, value=str(value))
    if kind in ("date", "month", "hour", "serial"):
        return _t("{label} {value!r} is not a date", label=label, value=str(value))
    return _t("{label} {value!r} is not a number", label=label, value=str(value))


def _order(cells: list, date_order: str) -> str:
    """day_first or month_first for the numeric dates of the file (all date columns together)."""
    if date_order in ("day_first", "month_first"):
        return date_order
    if date_order not in (None, "auto"):
        raise ValueError(_t("date_order must be auto, day_first or month_first"))
    day_ok = all(b <= 12 for _x, a, b, _y, _c in cells)
    month_ok = all(a <= 12 for _x, a, b, _y, _c in cells)
    if day_ok and not month_ok:
        return "day_first"
    if month_ok and not day_ok:
        return "month_first"
    if day_ok and month_ok and all(a == b for _x, a, b, _y, _c in cells):
        return "day_first"
    sample = next(c for c in cells if c[1] != c[2] and c[1] <= 12 and c[2] <= 12) if day_ok else None
    if sample:
        raise ValueError(_t("The dates of this file read both day first and month first (for example "
                            "{a:02d}/{b:02d}/{y}): pass date_order=\"day_first\" (31/12/2026) or "
                            "date_order=\"month_first\" (12/31/2026).", a=sample[1], b=sample[2], y=sample[3]))
    raise ValueError(_t("The dates of this file mix day first and month first values: use one order, or ISO dates "
                        "(2026-12-31)."))


def _rows(f: dict, cm: dict, date_order: str) -> tuple[list, str]:
    """Data rows: {row (1-based in the file), code, values {field: value}, errors [msg]}, without the trailing
    empty rows; and the date order used (iso when no numeric a/b/year date was found)."""
    out = []
    pending = []  # (record, field, ('dm', ...), raw value)
    start = cm["header_row"] + 1
    for n, row in enumerate(f["rows"][start:], start=start + 1):
        cells = {field: row[i] if i is not None and i < len(row) else (None, None) for field, i in cm["cols"].items()}
        rec = {"row": n, "code": _code_cell(cells["task_code"][0]), "values": {}, "errors": [],
               "empty": all(_blank(v) for v, _f in row)}
        for field in FIELDS[1:]:
            v, fmt = cells[field]
            try:
                x = _date_cell(v) if field in DATE_FIELDS else _number(v, fmt, field == "physical_pct")
            except _CellError as e:
                rec["errors"].append(_cell_error(str(e), field, v))
                continue
            if isinstance(x, tuple):
                pending.append((rec, field, x, v))
            elif x is not None:
                rec["values"][field] = x
        out.append(rec)
    while out and out[-1]["empty"]:
        out.pop()
    if len(out) > MAX_FILE_ROWS:
        raise ValueError(_t("{name} has more than {n} rows: split it.", name=f["name"], n=MAX_FILE_ROWS))
    order = _order([p[2] for p in pending], date_order) if pending else "iso"
    for rec, field, (_x, a, b, y, clock), raw in pending:
        d, m = (a, b) if order == "day_first" else (b, a)
        try:
            rec["values"][field] = _text(y, m, d, clock)
        except ValueError:
            rec["errors"].append(_cell_error("date", field, raw))
    return out, order


# ----------------------------------------------------------------- rows -> activity edits

def _acts(con, pid: int) -> dict:
    rows = con.execute(f"SELECT t.task_code, t.task_type, t.status_code, t.act_start_date, t.act_end_date, "
                       f"t.remain_drtn_hr_cnt, t.phys_complete_pct, {HPD_SQL} AS hpd FROM TASK t "
                       "LEFT JOIN CALENDAR c ON c.clndr_id = t.clndr_id WHERE t.proj_id = ?"
                       + _alive(con, "TASK", "t"), (pid,)).fetchall()
    return {r[0]: r for r in rows}


def _same_day(cell: str, stored: Any) -> bool:
    """A date cell equals the stored date: same day for a date alone, same minute with a time."""
    d = _db_dt(stored)
    if d is None:
        return False
    return cell == (d.date().isoformat() if len(cell) == 10 else d.strftime("%Y-%m-%d %H:%M"))


def _resolve(code: str, acts: dict) -> Optional[str]:
    """The Activity ID of a cell: the ID itself, or 'Activity ID - Activity name'."""
    if code in acts:
        return code
    for sep in (" - ", " -", "- ", " : ", "\t"):
        if sep in code:
            left = code.split(sep, 1)[0].strip()
            if left in acts:
                return left
    return None


def _skip(rec: dict, code: Optional[str], reason: Any) -> dict:
    return {"row": rec["row"], "task_code": code or rec["code"] or None, "reason": reason}


def _entries(recs: list, acts: dict, allow_after: bool) -> tuple[list, list, list]:
    """(entries for _batch: {row, task_code, item} or {row, task_code, error}, skipped rows, unchanged codes)."""
    entries, skipped, unchanged = [], [], []
    first: dict[str, tuple[int, dict]] = {}
    for rec in recs:
        if rec["empty"]:
            skipped.append(_skip(rec, None, _t("empty row")))
            continue
        if not rec["code"]:
            skipped.append(_skip(rec, None, _t("no Activity ID")))
            continue
        code = _resolve(rec["code"], acts)
        if code is None:
            skipped.append(_skip(rec, None, _t("unknown activity {code!r} in this project", code=rec["code"])))
            continue
        if code in first:
            n, vals = first[code]
            skipped.append(_skip(rec, code, _t("same activity as row {n} (only the first row is read)", n=n)
                                 if vals == rec["values"] else
                                 _t("same activity as row {n} with other values: the first row is used, this one is "
                                    "left out", n=n)))
            continue
        first[code] = (rec["row"], rec["values"])
        if rec["errors"]:
            entries.append({"row": rec["row"], "task_code": code, "error": _t("row {n}: {errors}", n=rec["row"],
                                                                               errors=_join("; ", rec["errors"]))})
            continue
        a, vals = acts[code], dict(rec["values"])
        if not vals:
            skipped.append(_skip(rec, code, _t("no progress value")))
            continue
        start, finish = vals.get("actual_start"), vals.get("actual_finish")
        done = a["status_code"] == "TK_Complete" or bool(finish)
        rem = vals.get("remaining_days")
        if rem is not None and rem > 0 and done:
            skipped.append(_skip(rec, code, _t("completed activity with a remaining duration of {rem:g} d",
                                               rem=rem)))
            continue
        s_day = start[:10] if start else (_db_dt(a["act_start_date"]).date().isoformat()
                                          if _db_dt(a["act_start_date"]) else None)
        f_day = finish[:10] if finish else (_db_dt(a["act_end_date"]).date().isoformat()
                                            if _db_dt(a["act_end_date"]) else None)
        if s_day and f_day and (start or finish) and f_day < s_day:
            skipped.append(_skip(rec, code, _t("actual finish {finish} is before actual start {start}",
                                               finish=f_day, start=s_day)))
            continue
        hpd = float(a["hpd"] or 8)
        if start and _same_day(start, a["act_start_date"]):
            del vals["actual_start"]
        if finish and _same_day(finish, a["act_end_date"]):
            del vals["actual_finish"]
        if rem is not None and (done or a["task_type"] in ("TT_Mile", "TT_FinMile")) and rem == 0:
            del vals["remaining_days"]  # P6 keeps 0 there anyway
        elif rem is not None and abs((a["remain_drtn_hr_cnt"] or 0) / hpd - rem) < 0.005:
            del vals["remaining_days"]
        pct = vals.get("physical_pct")
        if pct is not None and abs(float(a["phys_complete_pct"] or 0) - pct) < 0.005:
            del vals["physical_pct"]
        if not vals:
            unchanged.append(code)
            continue
        item = {"task_code": code, **vals}
        if allow_after:
            item["allow_after_data_date"] = True
        entries.append({"row": rec["row"], "task_code": code, "item": item})
    return entries, skipped, unchanged


def _apply(con, project: str, e: dict) -> dict:
    if "error" in e:
        raise ValueError(e["error"])
    return _act_update(con, project, e["item"])


# ----------------------------------------------------------------- remembered mappings

def _mappings_path() -> str:
    return os.path.join(_config.localdata_dir(), MAPPINGS_FILE)


def _load_mappings() -> dict:
    try:
        with open(_mappings_path(), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save_mapping(project: str, named: dict) -> bool:
    """Remember the mapping of an applied import for this Project ID (temp file, then os.replace)."""
    path = _mappings_path()
    d = _load_mappings()
    d[project] = {"mapping": dict(named), "saved": datetime.now().isoformat(timespec="seconds")}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


# ----------------------------------------------------------------- the tool

@_tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False})
def p6_import_progress(project: ProjectId, path: str, mapping: Optional[ProgressMapping] = None,
                       sheet: Optional[str] = None, date_order: DateOrder = "auto",
                       allow_after_data_date: bool = False, confirm: bool = False) -> dict:
    """Progress update from a CSV or Excel file (.csv, .xlsx; path on this PC), one row per activity, written as
    p6_update_activities writes it (one transaction, all or nothing). Columns are
    matched from their headers (English, P6's column titles, French): Activity ID (cells 'A1010 - Name' too),
    Actual Start, Actual Finish, Remaining Duration (days of the activity calendar), Physical % Complete (or
    % Complete). mapping={field or P6 title: header} overrides (fields task_code, actual_start, actual_finish,
    remaining_days, physical_pct; null leaves one out); a given mapping is remembered for the project once
    the import is applied, and reused when the headers match (mapping_source says given / remembered / auto).
    sheet: Excel sheet (default the first with an Activity ID column). Dates: ISO, Excel dates or serials,
    31/12/2026 or 12/31/2026 (the order comes from the whole file; ambiguous: pass date_order), 31-Dec-26 (P6's
    ' A' flag ignored). Empty cells change nothing; values equal to the database are left out (unchanged).
    skipped: rows not imported, with the reason (empty, no or unknown Activity ID, repeated activity, completed
    activity with remaining duration, finish before start). unsupported: columns P6 has but this path does not
    write (duration, activity or units % complete, suspend, resume, expected finish). A cell that cannot be read
    makes its row an error: nothing is written. At most 500 changed activities. Then press F9 in P6."""
    given = _given(mapping)
    remembered = None if given else _remembered(project)
    id_keys = set(_ALIAS_KEYS["task_code"]) | {_norm(v) for v in (given.get("task_code"),
                                                                  (remembered or {}).get("task_code")) if v}
    f = _read_table(path, sheet, id_keys)
    cm = _columns(f, given, remembered)
    recs, order = _rows(f, cm, date_order)
    with _write_session(confirm) as (con, backup):
        acts = _acts(con, _project_id(con, project))
        entries, skipped, unchanged = _entries(recs, acts, allow_after_data_date)
        if len(entries) > MAX_BATCH:
            raise ValueError(_t("{name} changes {n} activities; one import takes at most {max}: split the file (for "
                                "example by WBS) and import each part.", name=f["name"], n=len(entries),
                                max=MAX_BATCH))
        head = (_t("Import progress from {name} into {project}: 1 activity", name=f["name"], project=project)
                if len(entries) == 1 else
                _t("Import progress from {name} into {project}: {n} activities", name=f["name"], project=project,
                   n=len(entries)))
        tail = [_t("Columns: {columns}", columns=", ".join(f"{k} = {v!r}" for k, v in cm["named"].items() if v))]
        if skipped or unchanged:
            tail.append(_t("{s} row(s) skipped, {u} unchanged", s=len(skipped), u=len(unchanged)))
        if entries:
            b = _batch(con, entries, lambda i, e: _apply(con, project, e))
            for rep, e in zip(b["items"], entries, strict=True):
                rep.update(row=e["row"], task_code=e["task_code"])
                if "item" in e:
                    rep["item"] = e["item"]
            res = _batch_commit(con, b, confirm, head, backup, tail=tail)
        else:
            why = _t("Nothing to import: every row is skipped or unchanged.")
            res = ({"applied": False, "error": why} if confirm else
                   {"dry_run": True, "would_do": [head, *tail], "would_refuse": True, "refuse_reasons": [why],
                    "next": why})
    info = {"name": f["name"], "kind": f["kind"], "header_row": cm["header_row"] + 1}
    info.update({k: f[k] for k in ("sheet", "encoding", "delimiter") if k in f})
    res.update(file=info, mapping=cm["named"], mapping_source=cm["source"], date_order=order,
               counts={"rows": sum(1 for r in recs if not r["empty"]), "to_update": len(entries),
                       "unchanged": len(unchanged), "skipped": len(skipped)},
               skipped=skipped[:SKIPPED_SHOWN], unsupported=cm["unsupported"])
    if len(skipped) > SKIPPED_SHOWN:
        res["skipped_total"] = len(skipped)
    if confirm and res.get("applied") and given:
        res["mapping_saved"] = _save_mapping(project, cm["named"])
    return res
