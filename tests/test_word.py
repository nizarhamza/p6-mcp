"""Word exports (4.2.0, F8): p6_export_dashboard with a .docx path and p6_export_report (Markdown to .docx), on the
synthetic database. The documents are read back with python-docx; each native chart is a chart part whose XML parses,
whose data sheet (an embedded workbook) holds the values it draws, and whose number formats survive in attributes.
Word itself (the release check) opens what these tests build."""

import io
import os
import zipfile

import pytest

from test_dashboard import enrich

docx = pytest.importorskip("docx")
openpyxl = pytest.importorskip("openpyxl")
etree = pytest.importorskip("lxml.etree")

NS = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
      "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
CHART_RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart"


def texts(doc) -> str:
    out = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        for row in t.rows:
            out += [c.text for c in row.cells]
    return "\n".join(out)


def charts(path: str) -> list[tuple]:
    """(chart XML root, embedded workbook) of every chart of the document, in document order."""
    d = docx.Document(path)
    rels = {r.rId: r.target_part for r in d.part.rels.values() if r.reltype == CHART_RT}
    out = []
    for el in d.element.body.iter("{%s}chart" % NS["c"]):
        part = rels[el.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")]
        root = etree.fromstring(part.blob)
        ext = root.find("c:externalData", NS)
        book = part.rels[ext.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")].target_part
        out.append((root, openpyxl.load_workbook(io.BytesIO(book.blob))))
    return out


def test_word_dashboard_has_the_cards_charts_and_tables_of_the_workbook(p6, tmp_path):
    enrich(p6)
    xl = p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.xlsx"), company="Acme Builders")
    path = str(tmp_path / "d.docx")
    res = p6.call("p6_export_dashboard", project="DEMO-A", path=path, company="Acme Builders",
                  prepared_by="Planner", revision="B")
    assert res["format"] == "docx" and xl["format"] == "xlsx"
    assert res["cards"] == xl["cards"] and res["dcma_failed"] == xl["dcma_failed"]  # one model, two layouts
    assert set(res["sections"]) >= {"Milestones", "Critical and delayed activities", "Critical path",
                                    "Schedule quality (DCMA 14)"}
    doc = docx.Document(path)
    sec = doc.sections[0]
    assert (round(sec.page_width.cm, 1), round(sec.page_height.cm, 1)) == (21.0, 29.7)  # A4 portrait
    body = texts(doc)
    for want in ("Project Controls Dashboard", "Acme Builders", "Prepared by Planner", "Revision B",
                 "Overall Progress", "Forecast Completion", "Milestones", "Schedule quality (DCMA 14)"):
        assert want in body, want
    assert "Schedule Overview" not in body  # the Excel sheet of every activity is not in the Word document
    for card in res["cards"]:
        assert card["card"] in body
    got = charts(path)
    assert len(got) >= 3  # S-curve, finish variance, WBS progress (level 2 when the project has one)
    for root, book in got:
        ser = root.findall(".//c:ser", NS)
        assert ser
        ws = book["Sheet1"]
        for k, s in enumerate(ser):
            assert ws.cell(1, 2 + k).value == s.find("c:tx//c:v", NS).text  # the data sheet names each series
            cached = {int(p.get("idx")): float(p.find("c:v", NS).text) for p in s.findall("c:val//c:pt", NS)}
            for i, v in cached.items():
                assert abs(ws.cell(2 + i, 2 + k).value - v) < 1e-9
    fmts = [n.get("formatCode") for root, _ in got for n in root.iter("{%s}numFmt" % NS["c"])]
    assert '0"%"' in fmts  # a format with quotes survives in its attribute


def test_word_dashboard_refusals(p6, tmp_path):
    with pytest.raises(ValueError, match=r"must end with \.xlsx \(Excel\) or \.docx \(Word\)"):
        p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.pdf"))
    with pytest.raises(ValueError, match="template= is for a Word dashboard"):
        p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.xlsx"), template="x.dotx")
    with pytest.raises(ValueError, match="template must be a Word document or template"):
        p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.docx"), template="x.txt")
    with pytest.raises(ValueError, match="does not exist"):
        p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.docx"),
                template=str(tmp_path / "none.docx"))
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="is not a Word file"):
        p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.docx"), template=str(bad))
    assert not os.path.exists(tmp_path / "d.docx")


def make_template(path: str, header: str, dotx: bool) -> None:
    """A Word template with a header, a font and a body text that the export replaces."""
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = header
    d.styles["Normal"].font.name = "Georgia"
    d.add_paragraph("Template body text")
    buf = io.BytesIO()
    d.save(buf)
    if not dotx:
        open(path, "wb").write(buf.getvalue())
        return
    zin, out = zipfile.ZipFile(io.BytesIO(buf.getvalue())), io.BytesIO()
    with zipfile.ZipFile(out, "w") as zout:
        for n in zin.namelist():
            data = zin.read(n)
            if n == "[Content_Types].xml":
                data = data.replace(b"wordprocessingml.document.main+xml", b"wordprocessingml.template.main+xml")
            zout.writestr(n, data)
    open(path, "wb").write(out.getvalue())


@pytest.mark.parametrize("dotx", [False, True])
def test_template_keeps_its_header_and_styles_and_loses_its_body(p6, tmp_path, dotx):
    tpl = str(tmp_path / ("t.dotx" if dotx else "t.docx"))
    make_template(tpl, "ACME - CONTROLLED COPY", dotx)
    path = str(tmp_path / "r.docx")
    p6.call("p6_export_report", markdown="# Minutes\n\nDecided.", path=path, template=tpl)
    d = docx.Document(path)
    assert d.sections[0].header.paragraphs[0].text == "ACME - CONTROLLED COPY"
    assert d.styles["Normal"].font.name == "Georgia"
    assert "Template body text" not in texts(d) and "Decided." in texts(d)
    p6.call("p6_export_dashboard", project="DEMO-A", path=str(tmp_path / "d.docx"), template=tpl)
    assert docx.Document(str(tmp_path / "d.docx")).sections[0].header.paragraphs[0].text == "ACME - CONTROLLED COPY"


REPORT = """# Weekly update review

Data date **10 Oct 2026**; the finish moved *5 days* (`+5.0` wd), see [the guide](https://example.com/guide).
p6_lookahead and A1000_x keep their underscores.

## Key figures

| Measure | Value |
|---|---:|
| SPI | 0.86 |
| Critical | **614** |

1. First action
   - A1010 - Detail
2. Second action
- [x] Done
- [ ] Open

> Values of the last F9.

```
code line
```

---

Mail: [planning](mailto:planning@example.com), local [file](C:/secret.txt).
"""


def test_report_converts_markdown(p6, tmp_path):
    path = str(tmp_path / "r.docx")
    res = p6.call("p6_export_report", markdown=REPORT, path=path, project="DEMO-A", prepared_by="Planner",
                  company="Acme", colors="123456")
    assert res["title"] == "Weekly update review" and res["project"] == "DEMO-A"
    assert res["counts"] == {"headings": 1, "paragraphs": 3, "list_items": 5, "tables": 1, "code_blocks": 1}
    d = docx.Document(path)
    paras = [p for p in d.paragraphs if p.text]
    assert paras[0].style.name == "Title" and paras[0].text == "Weekly update review"
    assert "DEMO-A" in paras[1].text and "Prepared by Planner" in paras[1].text and "Acme" in paras[1].text
    assert [p.text for p in d.paragraphs].count("Weekly update review") == 1  # the '# ' heading is the title
    assert any(p.style.name == "Heading 2" and p.text == "Key figures" for p in d.paragraphs)
    body = texts(d)
    assert "p6_lookahead and A1000_x keep their underscores." in body
    assert "☑ Done" in body and "☐ Open" in body
    bold = [r.text for p in d.paragraphs for r in p.runs if r.bold]
    assert "10 Oct 2026" in bold
    italic = [r.text for p in d.paragraphs for r in p.runs if r.italic]
    assert "5 days" in italic
    t = d.tables[0]
    assert [c.text for c in t.rows[0].cells] == ["Measure", "Value"] and t.rows[2].cells[1].text == "614"
    shd = t.rows[0].cells[0]._tc.tcPr.find("{%s}shd" % NS["w"])
    assert shd.get("{%s}fill" % NS["w"]) == "123456"  # the header row in the brand's primary color
    links = sorted(r.target_ref for r in d.part.rels.values() if r.is_external)
    assert links == ["https://example.com/guide", "mailto:planning@example.com"]  # never a local file link
    assert "file" in body and "C:/secret.txt" not in body


def test_report_refusals_and_overwrite(p6, tmp_path):
    path = str(tmp_path / "r.docx")
    with pytest.raises(ValueError, match="markdown is empty"):
        p6.call("p6_export_report", markdown="  ", path=path)
    with pytest.raises(ValueError, match="must end with .docx"):
        p6.call("p6_export_report", markdown="x", path=str(tmp_path / "r.pdf"))
    with pytest.raises(ValueError, match="title: at most 200 characters"):
        p6.call("p6_export_report", markdown="x", path=path, title="t" * 201)
    with pytest.raises(ValueError, match="Project not found"):
        p6.call("p6_export_report", markdown="x", path=path, project="NOPE")
    assert not os.path.exists(path)
    assert p6.call("p6_export_report", markdown="Plain text only.", path=path)["title"] == "Report"
    with pytest.raises(ValueError, match="already exists"):
        p6.call("p6_export_report", markdown="x", path=path)
    assert p6.call("p6_export_report", markdown="x", path=path, overwrite=True, title="Again")["title"] == "Again"


def test_report_needs_no_database(p6, tmp_path):
    from p6mcp import policy
    assert "p6_export_report" in policy.NO_DB_TOOLS and policy.TOOL_KIND["p6_export_report"] == policy.FILE
    assert "p6_export_report" in policy.REVIEW_TOOLS


def test_text_that_xml_cannot_hold_is_dropped(p6, tmp_path):
    path = str(tmp_path / "r.docx")
    p6.call("p6_export_report", markdown="# T\x01itle\n\nBad \x0b char \ufffe here.", path=path)
    assert "Bad  char  here." in texts(docx.Document(path))


def test_inline_runs(server):
    from p6mcp.core.word import _runs
    got = _runs("a **b *c* e** `d_e` ~~f~~ [g](https://x.y) [h](javascript:alert) i_j_k <br> \\*l\\*")
    flat = [(t, tuple(sorted(k for k, v in f.items() if v and k != "link")), f.get("link")) for t, f in got]
    assert ("b ", ("bold",), None) in flat and ("c", ("bold", "italic"), None) in flat
    assert ("d_e", ("code",), None) in flat and ("f", ("strike",), None) in flat
    assert ("g", (), "https://x.y") in flat and ("h", (), None) in flat  # only http, https and mailto links
    assert "".join(t for t, _ in got).endswith(" i_j_k \n *l*")
