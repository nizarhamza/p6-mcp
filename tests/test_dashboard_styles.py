"""The fast style path of the Excel writers (_xl_style: openpyxl's index of a style object looked up once per
workbook) against the public openpyxl assignment it falls back to when openpyxl's internals are not those it was
tested on: the demo dashboard (DEMO-SS225) is the same workbook either way, every cell value and style and the
style table, and the probe decides once per workbook."""

import shutil
import zipfile
from copy import copy
from datetime import datetime

import pytest

from conftest import fingerprint
import make_demo  # noqa: E402  (tests/fixtures is on sys.path, see conftest)

openpyxl = pytest.importorskip("openpyxl")
STYLE_ATTRS = ("font", "fill", "border", "alignment", "protection", "number_format")


@pytest.fixture(scope="module")
def demo_db(server, tmp_path_factory):
    work = tmp_path_factory.mktemp("demo_styles")
    db = str(work / "demo.db")
    make_demo.build_db(db, str(work))
    return db


@pytest.fixture
def demo(p6, demo_db):
    shutil.copyfile(demo_db, p6.db)
    p6.s._cols_cache.clear()
    p6.s._schema_cache.clear()
    p6.set(trusted_schemas=[fingerprint(p6.db)])
    return p6


def cells(path: str) -> dict:
    """{(sheet, coordinate): (value, styles)}; the export time (Generated stamp, its date cell) left out."""
    out = {}
    for ws in openpyxl.load_workbook(path).worksheets:
        for row in ws.iter_rows():
            for c in row:
                v = c.value
                now = isinstance(v, datetime) and abs((datetime.now() - v).total_seconds()) < 3600
                if now or isinstance(v, str) and "Generated" in v:
                    v = "<export time>"
                out[(ws.title, c.coordinate)] = (str(v), tuple(repr(copy(getattr(c, a))) if a != "number_format"
                                                                else getattr(c, a) for a in STYLE_ATTRS))
    return out


def test_fallback_gives_the_same_workbook(demo, tmp_path, monkeypatch):
    from p6mcp.core import dashboard
    probes = []
    real = dashboard._xl_fast_probe

    def spy(cell):
        probes.append(real(cell))
        return probes[-1]
    monkeypatch.setattr(dashboard, "_xl_fast_probe", spy)
    fast = str(tmp_path / "fast.xlsx")
    demo.call("p6_export_dashboard", project=make_demo.PROJ, path=fast)
    assert len(probes) == 1 and probes[0] is not False  # once per workbook, the fast path on this openpyxl
    monkeypatch.setattr(dashboard, "_xl_fast_probe", lambda cell: probes.append(False) or False)
    slow = str(tmp_path / "slow.xlsx")
    demo.call("p6_export_dashboard", project=make_demo.PROJ, path=slow)
    assert probes[1:] == [False]
    a, b = cells(fast), cells(slow)
    assert len(a) > 5000 and a == b
    with zipfile.ZipFile(fast) as za, zipfile.ZipFile(slow) as zb:
        assert za.read("xl/styles.xml") == zb.read("xl/styles.xml")


def test_probe_refuses_missing_internals(monkeypatch):
    from openpyxl import Workbook
    from openpyxl.styles import cell_style
    from p6mcp.core import dashboard
    cell = Workbook().active.cell(1, 1)
    assert dashboard._xl_fast_probe(cell) is cell_style.StyleArray
    monkeypatch.setattr(dashboard, "_XL_STYLE_KEYS", {**dashboard._XL_STYLE_KEYS, "font": "noSuchId"})
    assert dashboard._xl_fast_probe(cell) is False
    monkeypatch.undo()
    monkeypatch.delattr(cell_style, "StyleArray")
    assert dashboard._xl_fast_probe(cell) is False
