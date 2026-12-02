"""Word documents (.docx): the project dashboard (p6_export_dashboard with a .docx path) and Markdown reports
(p6_export_report, the reports the skills write). python-docx is imported on use. Charts are native Word charts:
a DrawingML chart part per chart with its data as an embedded workbook (openpyxl), editable in Word (Edit Data).
A4 portrait with a built-in style, or the user's own .docx / .dotx as the base (its styles, headers, footers and
page setup kept, its body replaced). Property elements are inserted in the schema order (ECMA-376): Word refuses a
file whose elements are out of order."""

from __future__ import annotations

import io
import os
import re
import sys
import zipfile
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence
from xml.sax.saxutils import escape

from p6mcp.core.constants import STATUS_NAMES
from p6mcp.core.dashboard import (DASH_FLOAT, DASH_INK, DASH_MUTED, DASH_PILL, DASH_RULE, DASH_STATUS, DASH_TINT,
                                  _act_label, _dash_model, _ink_on, _openpyxl, _wbs_label)
from p6mcp.core.db import _db_dt
from p6mcp.messages import _t
from p6mcp.registry import SERVER_VERSION

WORD_TABLE_ROWS = 40  # critical and delayed activities in the Word dashboard
WORD_PATH_ROWS = 300  # float path rows in the Word dashboard (the .xlsx lists them all)
REPORT_MAX_CHARS = 2_000_000  # Markdown of one report
TEMPLATE_MAX_BYTES = 30 * 1024 * 1024
WORD_FONT = "Calibri"
CT_CHART = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
CT_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
RT_CHART = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart"
RT_PACKAGE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package"
RT_LINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")  # characters XML 1.0 cannot hold

# Elements that follow w:shd / w:pBdr / w:tblBorders in their parent (ECMA-376 order): a new one goes before the
# first of these.
_AFTER_SHD_TC = ("w:noWrap", "w:tcMar", "w:textDirection", "w:tcFitText", "w:vAlign", "w:hideMark", "w:headers",
                 "w:cellIns", "w:cellDel", "w:cellMerge", "w:tcPrChange")
_AFTER_SHD_P = ("w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct", "w:topLinePunct",
                "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind",
                "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc", "w:textDirection",
                "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr",
                "w:pPrChange")
_AFTER_SHD_R = ("w:fitText", "w:vertAlign", "w:rtl", "w:cs", "w:em", "w:lang", "w:eastAsianLayout", "w:specVanish",
                "w:oMath")
_AFTER_BORDERS_TBL = ("w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook", "w:tblCaption", "w:tblDescription",
                      "w:tblPrChange")


def _docx():
    """The python-docx module (a dependency, imported on use), or a ValueError saying how to get it back."""
    try:
        import docx
    except ImportError:
        if getattr(sys, "frozen", False):
            raise ValueError(_t("Word export needs the python-docx package, missing from this MCP for Primavera P6 "
                                "build: reinstall MCP for Primavera P6")) from None
        raise ValueError(_t("Word export needs the python-docx package: run '\"{python}\" -m pip install "
                            "python-docx', then restart the server", python=sys.executable)) from None
    return docx


def _docx_version() -> Optional[str]:
    try:
        _docx()
        from importlib.metadata import version
        return version("python-docx")
    except Exception:  # noqa: BLE001 - not installed, or no metadata in a frozen build
        return None


def _clean(v: Any) -> str:
    return _XML_BAD.sub("", "" if v is None else str(v))


def _attr(v: str) -> str:
    """A value inside a double-quoted XML attribute (number formats hold quotes: 0"%")."""
    return escape(_clean(v), {'"': "&quot;"})


# ----------------------------------------------------------------- the document

def _template_bytes(template: str) -> io.BytesIO:
    """A .docx or .dotx file as a stream python-docx opens (a .dotx gets the document content type)."""
    path = os.path.abspath(os.path.expanduser(str(template)))
    if os.path.splitext(path)[1].lower() not in (".docx", ".dotx"):
        raise ValueError(_t("template must be a Word document or template (.docx or .dotx): {path}", path=path))
    if not os.path.isfile(path):
        raise ValueError(_t("template {path} does not exist", path=path))
    if os.path.getsize(path) > TEMPLATE_MAX_BYTES:
        raise ValueError(_t("template {path} is larger than 30 MB", path=path))
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        zin = zipfile.ZipFile(io.BytesIO(raw))
        names = zin.namelist()
    except zipfile.BadZipFile:
        raise ValueError(_t("template {path} is not a Word file", path=path)) from None
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        raise ValueError(_t("template {path} is not a Word file", path=path))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for n in names:
            data = zin.read(n)
            if n == "[Content_Types].xml":  # a template opens as a document
                data = data.replace(b"wordprocessingml.template.main+xml", b"wordprocessingml.document.main+xml")
            zout.writestr(n, data)
    out.seek(0)
    return out


def _word_doc(template: Optional[str], brand: Mapping, title: str) -> Any:
    """A new document: the template's styles, page setup, headers and footers with an empty body, else A4 portrait
    with the built-in style (Calibri, headings in the brand's primary color, page numbers in the footer)."""
    docx = _docx()
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm, Pt, RGBColor
    if template:
        try:
            doc = docx.Document(_template_bytes(template))
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 - python-docx refuses the package
            raise ValueError(_t("template {path} cannot be opened as a Word document: {error}", path=template,
                                error=e)) from None
        body = doc.element.body
        for child in list(body):
            if not child.tag.endswith("}sectPr"):
                body.remove(child)
    else:
        doc = docx.Document()
        sec = doc.sections[0]
        sec.orientation = WD_ORIENT.PORTRAIT
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        sec.left_margin = sec.right_margin = Cm(2.0)
        sec.top_margin, sec.bottom_margin = Cm(1.8), Cm(1.8)
        st = doc.styles
        normal = st["Normal"]
        normal.font.name, normal.font.size = WORD_FONT, Pt(10)
        normal.font.color.rgb = RGBColor.from_string(DASH_INK)
        normal.paragraph_format.space_after = Pt(4)
        for name, size in (("Title", 22), ("Heading 1", 15), ("Heading 2", 12.5), ("Heading 3", 11), ("Heading 4", 10)):
            try:
                s = st[name]
            except KeyError:
                continue
            s.font.name, s.font.size = WORD_FONT, Pt(size)
            s.font.color.rgb = RGBColor.from_string(brand["primary"] if name != "Title" else DASH_INK)
        _footer(doc, title)
    doc.core_properties.title = _clean(title)[:255]
    doc.core_properties.author = "MCP for Primavera P6"
    doc.core_properties.comments = f"MCP for Primavera P6 server {SERVER_VERSION}"
    return doc


def _field(run, code: str) -> None:
    """A Word field (PAGE, NUMPAGES) in a run."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    for kind, text in (("begin", None), (None, code), ("separate", None), (None, "1"), ("end", None)):
        if kind:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), kind)
        elif text == code:
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = f" {code} "
        else:
            el = OxmlElement("w:t")
            el.text = text
        run._r.append(el)


def _footer(doc, title: str) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, RGBColor
    p = doc.sections[0].footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    for text, code in ((f"{_clean(title)}  |  Page ", None), (None, "PAGE"), (" of ", None), (None, "NUMPAGES")):
        r = p.add_run(text or "")
        r.font.size, r.font.color.rgb = Pt(8), RGBColor.from_string(DASH_MUTED)
        if code:
            _field(r, code)


def _style(doc, name: str) -> Optional[str]:
    try:
        doc.styles[name]
        return name
    except KeyError:
        return None


def _para(doc, text: str = "", style: Optional[str] = None, size: Optional[float] = None, bold: bool = False,
          color: Optional[str] = None, italic: bool = False, align: Optional[str] = None, after: Optional[float] = None):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, RGBColor
    p = doc.add_paragraph(style=_style(doc, style) if style else None)
    if text:
        r = p.add_run(_clean(text))
        if size:
            r.font.size = Pt(size)
        r.bold, r.italic = bold or None, italic or None
        if color:
            r.font.color.rgb = RGBColor.from_string(color)
    if align:
        p.alignment = {"center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT}[align]
    if after is not None:
        p.paragraph_format.space_after = Pt(after)
    return p


def _put(parent, el, after: Sequence[str]) -> None:
    """el into parent before its first element named in after (schema order), else at the end."""
    parent.insert_element_before(el, *after)


def _shd(color: str):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    shd = OxmlElement("w:shd")
    for k, v in (("w:val", "clear"), ("w:color", "auto"), ("w:fill", color)):
        shd.set(qn(k), v)
    return shd


def _heading(doc, text: str, level: int):
    level = max(1, min(level, 9))
    if _style(doc, f"Heading {level}"):
        return doc.add_heading(_clean(text), level=level)
    return _para(doc, text, bold=True, size=max(10, 16 - 1.5 * level))


def _shade(cell, color: str) -> None:
    from docx.oxml.ns import qn
    tcpr = cell._tc.get_or_add_tcPr()
    for old in tcpr.findall(qn("w:shd")):
        tcpr.remove(old)
    _put(tcpr, _shd(color), _AFTER_SHD_TC)


def _borders(table, color: str = DASH_RULE) -> None:
    """Thin rules around and between the cells (a template need not have a 'Table Grid' style)."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tblpr = table._tbl.tblPr
    for old in tblpr.findall(qn("w:tblBorders")):
        tblpr.remove(old)
    b = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        e = OxmlElement(f"w:{edge}")
        e.set(qn("w:val"), "single")
        e.set(qn("w:sz"), "4")
        e.set(qn("w:space"), "0")
        e.set(qn("w:color"), color)
        b.append(e)
    _put(tblpr, b, _AFTER_BORDERS_TBL)


def _repeat_header(row) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    trpr = row._tr.get_or_add_trPr()
    h = OxmlElement("w:tblHeader")
    h.set(qn("w:val"), "true")
    trpr.append(h)


def _cell(cell, value: Any, size: float = 8.5, bold: bool = False, color: Optional[str] = None,
          align: Optional[str] = None) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, RGBColor
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(0)
    r = p.add_run(_shown(value))
    r.font.size = Pt(size)
    r.bold = bold or None
    if color:
        r.font.color.rgb = RGBColor.from_string(color)
    if align:
        p.alignment = {"center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT,
                       "left": WD_ALIGN_PARAGRAPH.LEFT}[align]


def _shown(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):  # dates only, as the Excel dashboard shows them (dd-mmm-yy)
        return f"{v:%d-%b-%y}"
    if isinstance(v, float):
        return f"{v:,.1f}" if abs(v) >= 1000 else f"{v:g}" if v == int(v) else f"{v:.1f}"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return _clean(v)


def _table(doc, labels: Sequence[str], rows: Sequence[Sequence[Any]], brand: Mapping,
           widths: Optional[Sequence[float]] = None, aligns: Optional[Sequence[Optional[str]]] = None,
           size: float = 8.5, tint: Optional[Sequence[Optional[dict]]] = None):
    """A table with a header row in the brand's primary color (repeated on each page) and thin rules. tint: per row,
    {column index: (fill, text color)}."""
    from docx.shared import Cm
    head = brand["primary"]
    ink = _ink_on(head)
    t = doc.add_table(rows=1 + len(rows), cols=len(labels))
    _borders(t)
    for j, lab in enumerate(labels):
        c = t.rows[0].cells[j]
        _shade(c, head)
        _cell(c, lab, size=size, bold=True, color=ink, align=(aligns[j] if aligns else None))
    _repeat_header(t.rows[0])
    for i, row in enumerate(rows):
        cells = t.rows[1 + i].cells
        marks = (tint[i] if tint else None) or {}
        for j, v in enumerate(row):
            fg = None
            if j in marks:
                bg, fg = marks[j]
                if bg:
                    _shade(cells[j], bg)
            _cell(cells[j], v, size=size, color=fg, align=(aligns[j] if aligns else None))
    if widths:
        t.autofit = False
        for j, w in enumerate(widths):
            for r in t.rows:
                r.cells[j].width = Cm(w)
    doc.add_paragraph().paragraph_format.space_after = 0
    return t


# ----------------------------------------------------------------- native charts

def _rich(text: str, size: int, bold: bool = False) -> str:
    return (f'<c:tx><c:rich><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr sz="{size}" b="{int(bold)}"/></a:pPr>'
            f'<a:r><a:rPr lang="en-US" sz="{size}" b="{int(bold)}"/><a:t>{escape(_clean(text))}</a:t></a:r></a:p>'
            '</c:rich></c:tx>')


def _txpr(size: int, color: str = DASH_INK) -> str:
    return (f'<c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr sz="{size}"><a:solidFill><a:srgbClr val="{color}"/>'
            '</a:solidFill></a:defRPr></a:pPr><a:endParaRPr lang="en-US"/></a:p></c:txPr>')


def _col(k: int) -> str:
    s = ""
    k += 1
    while k:
        k, r = divmod(k - 1, 26)
        s = chr(65 + r) + s
    return s


def _str_cache(values: Sequence[str]) -> str:
    pts = "".join(f'<c:pt idx="{i}"><c:v>{escape(_clean(v))}</c:v></c:pt>' for i, v in enumerate(values))
    return f'<c:strCache><c:ptCount val="{len(values)}"/>{pts}</c:strCache>'


def _num_cache(values: Sequence[Optional[float]], fmt: str) -> str:
    pts = "".join(f'<c:pt idx="{i}"><c:v>{float(v)!r}</c:v></c:pt>' for i, v in enumerate(values) if v is not None)
    return f'<c:numCache><c:formatCode>{escape(fmt)}</c:formatCode><c:ptCount val="{len(values)}"/>{pts}</c:numCache>'


def _chart_xml(kind: str, title: Optional[str], cats: Sequence[str], series: Sequence[dict], fmt: str,
               y_min: Optional[float], y_max: Optional[float], legend: Optional[str], labels: bool,
               second: Optional[dict], x_low: bool) -> str:
    """A c:chartSpace of a line chart or a horizontal bar chart. series: {name, values, color, dash, width,
    marker, points (per category colors), labels, fmt}; second: one line series on a right axis."""
    n = len(cats)

    def ser(i: int, s: dict, line: bool) -> str:
        c = _col(1 + i)
        sfmt = s.get("fmt", fmt)
        tx = f'<c:tx><c:strRef><c:f>Sheet1!${c}$1</c:f>{_str_cache([s["name"]])}</c:strRef></c:tx>'
        if line:
            dash = f'<a:prstDash val="{s["dash"]}"/>' if s.get("dash") else ""
            sp = (f'<c:spPr><a:ln w="{int(s.get("width", 2.0) * 12700)}" cap="rnd"><a:solidFill><a:srgbClr '
                  f'val="{s["color"]}"/></a:solidFill>{dash}<a:round/></a:ln></c:spPr>')
            mk = (f'<c:marker><c:symbol val="{s["marker"]}"/><c:size val="6"/><c:spPr><a:solidFill><a:srgbClr '
                  f'val="{s["color"]}"/></a:solidFill></c:spPr></c:marker>' if s.get("marker")
                  else '<c:marker><c:symbol val="none"/></c:marker>')
        else:  # bars: spPr, invertIfNegative, then a dPt per category color
            sp = (f'<c:spPr><a:solidFill><a:srgbClr val="{s["color"]}"/></a:solidFill><a:ln><a:solidFill><a:srgbClr '
                  f'val="{s["color"]}"/></a:solidFill></a:ln></c:spPr><c:invertIfNegative val="0"/>')
            mk = "".join(f'<c:dPt><c:idx val="{k}"/><c:invertIfNegative val="0"/><c:bubble3D val="0"/><c:spPr>'
                         f'<a:solidFill><a:srgbClr val="{col}"/></a:solidFill><a:ln><a:solidFill><a:srgbClr val="{col}"/>'
                         '</a:solidFill></a:ln></c:spPr></c:dPt>' for k, col in enumerate(s.get("points") or []))
        dl = ""
        if s.get("labels", labels):
            dl = (f'<c:dLbls><c:numFmt formatCode="{_attr(sfmt)}" sourceLinked="0"/>{_txpr(800)}'
                  + ("" if line else '<c:dLblPos val="outEnd"/>')
                  + '<c:showLegendKey val="0"/><c:showVal val="1"/><c:showCatName val="0"/><c:showSerName val="0"/>'
                  '<c:showPercent val="0"/><c:showBubbleSize val="0"/></c:dLbls>')
        cat = f'<c:cat><c:strRef><c:f>Sheet1!$A$2:$A${n + 1}</c:f>{_str_cache(cats)}</c:strRef></c:cat>'
        val = (f'<c:val><c:numRef><c:f>Sheet1!${c}$2:${c}${n + 1}</c:f>{_num_cache(s["values"], sfmt)}'
               '</c:numRef></c:val>')
        return (f'<c:ser><c:idx val="{i}"/><c:order val="{i}"/>{tx}{sp}{mk}{dl}{cat}{val}'
                + ('<c:smooth val="0"/>' if line else "") + "</c:ser>")

    line = kind == "line"
    body = "".join(ser(i, s, line) for i, s in enumerate(series))
    if line:
        plot = (f'<c:lineChart><c:grouping val="standard"/><c:varyColors val="0"/>{body}<c:marker val="1"/>'
                '<c:axId val="1001"/><c:axId val="1002"/></c:lineChart>')
    else:
        plot = (f'<c:barChart><c:barDir val="bar"/><c:grouping val="clustered"/><c:varyColors val="0"/>{body}'
                '<c:gapWidth val="60"/><c:axId val="1001"/><c:axId val="1002"/></c:barChart>')
    if second:
        plot += (f'<c:lineChart><c:grouping val="standard"/><c:varyColors val="0"/>{ser(len(series), second, True)}'
                 '<c:marker val="1"/><c:axId val="1003"/><c:axId val="1004"/></c:lineChart>')
    scal = ('<c:scaling><c:orientation val="minMax"/>' + (f'<c:max val="{y_max!r}"/>' if y_max is not None else "")
            + (f'<c:min val="{y_min!r}"/>' if y_min is not None else "") + "</c:scaling>")
    grid = ('<c:majorGridlines><c:spPr><a:ln><a:solidFill><a:srgbClr val="E5E7EB"/></a:solidFill></a:ln></c:spPr>'
            '</c:majorGridlines>')
    rule = f'<c:spPr><a:ln><a:solidFill><a:srgbClr val="{DASH_RULE}"/></a:solidFill></a:ln></c:spPr>'
    cat_ax = (f'<c:catAx><c:axId val="1001"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:delete val="0"/>'
              f'<c:axPos val="{"b" if line else "l"}"/><c:numFmt formatCode="General" sourceLinked="0"/>'
              '<c:majorTickMark val="none"/><c:minorTickMark val="none"/>'
              f'<c:tickLblPos val="{"low" if x_low else "nextTo"}"/>{rule}{_txpr(800)}<c:crossAx val="1002"/>'
              '<c:crosses val="autoZero"/><c:auto val="1"/><c:lblAlgn val="ctr"/><c:lblOffset val="100"/>'
              '<c:noMultiLvlLbl val="0"/></c:catAx>')
    val_ax = (f'<c:valAx><c:axId val="1002"/>{scal}<c:delete val="0"/><c:axPos val="{"l" if line else "b"}"/>{grid}'
              f'<c:numFmt formatCode="{_attr(fmt)}" sourceLinked="0"/><c:majorTickMark val="none"/>'
              f'<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>{rule}{_txpr(800)}<c:crossAx val="1001"/>'
              '<c:crosses val="autoZero"/><c:crossBetween val="between"/></c:valAx>')
    axes = cat_ax + val_ax
    if second:
        axes += ('<c:catAx><c:axId val="1003"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:delete val="1"/>'
                 '<c:axPos val="b"/><c:majorTickMark val="none"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>'
                 '<c:crossAx val="1004"/><c:crosses val="autoZero"/><c:auto val="1"/><c:lblAlgn val="ctr"/>'
                 '<c:lblOffset val="100"/><c:noMultiLvlLbl val="0"/></c:catAx>'
                 '<c:valAx><c:axId val="1004"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:delete val="0"/>'
                 f'<c:axPos val="r"/><c:numFmt formatCode="{_attr(second.get("fmt", "General"))}" sourceLinked="0"/>'
                 f'<c:majorTickMark val="none"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>{rule}'
                 f'{_txpr(800)}<c:crossAx val="1003"/><c:crosses val="max"/><c:crossBetween val="between"/></c:valAx>')
    head = (f'<c:title>{_rich(title, 1000, True)}<c:overlay val="0"/></c:title><c:autoTitleDeleted val="0"/>'
            if title else '<c:autoTitleDeleted val="1"/>')
    leg = f'<c:legend><c:legendPos val="{legend}"/><c:overlay val="0"/>{_txpr(800)}</c:legend>' if legend else ""
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<c:chartSpace xmlns:c="{NS_C}" xmlns:a="{NS_A}" xmlns:r="{NS_R}"><c:date1904 val="0"/>'
            '<c:roundedCorners val="0"/>'
            f'<c:chart>{head}<c:plotArea><c:layout/>{plot}{axes}</c:plotArea>{leg}<c:plotVisOnly val="1"/>'
            '<c:dispBlanksAs val="gap"/></c:chart><c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>'
            f'{_txpr(900)}<c:externalData r:id="{{rid}}"><c:autoUpdate val="0"/></c:externalData></c:chartSpace>')


def _chart_book(cats: Sequence[str], series: Sequence[dict]) -> bytes:
    """The chart's data as a workbook (Word's Edit Data opens it)."""
    wb = _openpyxl().Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for j, s in enumerate(series):
        ws.cell(1, 2 + j, _clean(s["name"]))
    for i, c in enumerate(cats):
        ws.cell(2 + i, 1, _clean(c))
        for j, s in enumerate(series):
            ws.cell(2 + i, 2 + j, s["values"][i])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _word_chart(doc, kind: str, cats: Sequence[str], series: Sequence[dict], *, title: Optional[str] = None,
                fmt: str = "General", y_min: Optional[float] = None, y_max: Optional[float] = None,
                legend: Optional[str] = "t", labels: bool = False, second: Optional[dict] = None,
                width_cm: float = 17.0, height_cm: float = 8.0, x_low: bool = False) -> None:
    """A native Word chart in its own paragraph."""
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from docx.oxml import OxmlElement, parse_xml
    pkg = doc.part.package
    every = list(series) + ([second] if second else [])
    book = Part(PackURI(pkg.next_partname("/word/embeddings/Microsoft_Excel_Worksheet%d.xlsx")), CT_XLSX,
                _chart_book(cats, every), pkg)
    chart = Part(PackURI(pkg.next_partname("/word/charts/chart%d.xml")), CT_CHART, b"", pkg)
    rid_book = chart.relate_to(book, RT_PACKAGE)
    chart._blob = _chart_xml(kind, title, cats, series, fmt, y_min, y_max, legend, labels, second,
                             x_low).replace("{rid}", rid_book).encode("utf-8")
    rid = doc.part.relate_to(chart, RT_CHART)
    ids = [int(x) for x in doc.element.body.xpath("//wp:docPr/@id")]
    n = max(ids, default=0) + 1
    cx, cy = int(width_cm * 360000), int(height_cm * 360000)
    inline = parse_xml(
        '<wp:inline distT="0" distB="0" distL="0" distR="0" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        f'xmlns:a="{NS_A}" xmlns:c="{NS_C}" xmlns:r="{NS_R}">'
        f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:docPr id="{n}" name="Chart {n}"/><wp:cNvGraphicFramePr/>'
        f'<a:graphic><a:graphicData uri="{NS_C}"><c:chart r:id="{rid}"/></a:graphicData></a:graphic></wp:inline>')
    p = doc.add_paragraph()
    drawing = OxmlElement("w:drawing")
    drawing.append(inline)
    p.add_run()._r.append(drawing)


# ----------------------------------------------------------------- Markdown reports

_INLINE = re.compile(
    r"(?P<code>`+)(?P<code_t>.+?)(?P=code)"
    r"|\*\*(?P<b1>.+?)\*\*|(?<![\w_])__(?P<b2>.+?)__(?![\w_])"
    r"|~~(?P<s>.+?)~~"
    r"|\[(?P<lt>[^\]]+)\]\((?P<lu>[^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|(?<![\w*])\*(?![\s*])(?P<i1>.+?)(?<![\s*])\*(?![\w*])"
    r"|(?<![\w_])_(?![\s_])(?P<i2>.+?)(?<![\s_])_(?![\w_])"
    r"|<(?P<au>https?://[^>\s]+)>"
    r"|<br\s*/?>(?P<br>)"
    r"|\\(?P<esc>[\\`*_{}\[\]()#+\-.!|>~])")
_TAG = re.compile(r"</?[A-Za-z][^>]*>")


def _runs(text: str, fmt: Optional[dict] = None) -> list[tuple[str, dict]]:
    """Inline Markdown as (text, format) runs: bold, italic, strike, code, link (http, https and mailto only),
    line break; other HTML tags are dropped."""
    fmt = fmt or {}
    out: list[tuple[str, dict]] = []
    pos = 0

    def plain(s: str) -> None:
        s = _TAG.sub("", s)
        if s:
            out.append((s, dict(fmt)))
    for m in _INLINE.finditer(text):
        plain(text[pos:m.start()])
        pos = m.end()
        g = m.groupdict()
        if g["code"]:
            out.append((g["code_t"].strip() or g["code_t"], dict(fmt, code=True)))
        elif g["b1"] is not None or g["b2"] is not None:
            out += _runs(g["b1"] if g["b1"] is not None else g["b2"], dict(fmt, bold=True))
        elif g["s"] is not None:
            out += _runs(g["s"], dict(fmt, strike=True))
        elif g["lt"] is not None:
            url = g["lu"]
            out += _runs(g["lt"], dict(fmt, link=url) if re.match(r"(?i)^(https?://|mailto:)", url) else fmt)
        elif g["i1"] is not None or g["i2"] is not None:
            out += _runs(g["i1"] if g["i1"] is not None else g["i2"], dict(fmt, italic=True))
        elif g["au"] is not None:
            out.append((g["au"], dict(fmt, link=g["au"])))
        elif g["br"] is not None:
            out.append(("\n", dict(fmt)))
        elif g["esc"] is not None:
            out.append((g["esc"], dict(fmt)))
    plain(text[pos:])
    return out


def _add_runs(doc, p, text: str, base: Optional[dict] = None, size: Optional[float] = None,
              color: Optional[str] = None) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
    links: dict[str, str] = {}
    for s, f in _runs(text, base):
        s = _clean(s)
        if not s:
            continue
        for k, piece in enumerate(s.split("\n")):
            if k:
                p.add_run().add_break()
            if not piece:
                continue
            r = p.add_run(piece)
            if size:
                r.font.size = Pt(size)
            r.bold = f.get("bold") or None
            r.italic = f.get("italic") or None
            if color:
                r.font.color.rgb = RGBColor.from_string(color)
            if f.get("strike"):
                r.font.strike = True
            if f.get("code"):
                r.font.name = "Consolas"
                r.font.size = Pt((size or 10) - 0.5)
                _put(r._r.get_or_add_rPr(), _shd("F3F4F6"), _AFTER_SHD_R)
            if f.get("link"):
                url = f["link"]
                if url not in links:
                    links[url] = p.part.relate_to(url, RT_LINK, is_external=True)
                r.font.color.rgb = RGBColor.from_string("0563C1")
                r.font.underline = True
                h = OxmlElement("w:hyperlink")
                h.set(qn("r:id"), links[url])
                r._r.addprevious(h)
                h.append(r._r)


_HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_ITEM = re.compile(r"^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_DELIM = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$")


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    out, cur, i = [], "", 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur += "|"
            i += 2
            continue
        if ch == "|":
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    out.append(cur.strip())
    return out


def _md_into(doc, text: str, brand: Mapping, skip_title: Optional[str] = None) -> dict:
    """Markdown (CommonMark subset: ATX headings, paragraphs, bullet and numbered lists with nesting and task boxes,
    pipe tables, block quotes, fenced code, rules, inline formats and links) into doc. Counts of what was written."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    n = {"headings": 0, "paragraphs": 0, "list_items": 0, "tables": 0, "code_blocks": 0}
    para: list[str] = []
    i = 0

    def flush() -> None:
        if not para:
            return
        joined = ""
        for k, ln in enumerate(para):
            hard = ln.endswith("  ") or ln.endswith("\\")
            joined += ln.rstrip(" \\") + ("\n" if hard and k < len(para) - 1 else " ")
        p = doc.add_paragraph()
        _add_runs(doc, p, joined.strip())
        n["paragraphs"] += 1
        para.clear()

    def rule() -> None:
        p = doc.add_paragraph()
        bdr = OxmlElement("w:pBdr")
        b = OxmlElement("w:bottom")
        for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", DASH_RULE)):
            b.set(qn(k), v)
        bdr.append(b)
        _put(p._p.get_or_add_pPr(), bdr, ("w:shd",) + _AFTER_SHD_P)

    first_heading = True
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            flush()
            i += 1
            continue
        fence = _FENCE.match(ln)
        if fence:
            flush()
            mark = fence.group(1)
            body = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(mark[0] * len(mark)):
                body.append(lines[i])
                i += 1
            i += 1
            p = doc.add_paragraph()
            _put(p._p.get_or_add_pPr(), _shd("F3F4F6"), _AFTER_SHD_P)
            p.paragraph_format.left_indent = Cm(0.4)
            for k, b in enumerate(body):
                if k:
                    p.add_run().add_break()
                r = p.add_run(_clean(b))
                r.font.name, r.font.size = "Consolas", Pt(8.5)
            n["code_blocks"] += 1
            continue
        h = _HEAD.match(ln)
        if h:
            flush()
            level, title = len(h.group(1)), h.group(2)
            if first_heading and skip_title and level == 1 and title.strip() == skip_title.strip():
                first_heading = False
                i += 1
                continue  # the report title is already the document title
            first_heading = False
            hp = _heading(doc, "", level)
            _add_runs(doc, hp, title)
            n["headings"] += 1
            i += 1
            continue
        if _RULE.match(ln) and not para:
            rule()
            i += 1
            continue
        if "|" in ln and i + 1 < len(lines) and _DELIM.match(lines[i + 1]) and lines[i + 1].count("-"):
            flush()
            head = _cells(ln)
            spec = _cells(lines[i + 1])
            align = []
            for s in (spec + [""] * len(head))[:len(head)]:
                s = s.strip()
                align.append("center" if s.startswith(":") and s.endswith(":") else "right" if s.endswith(":")
                             else None)
            body = []
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                cells = _cells(lines[i])
                body.append((cells + [""] * len(head))[:len(head)])
                i += 1
            t = doc.add_table(rows=1 + len(body), cols=len(head))
            _borders(t)
            head_c = brand["primary"]
            ink = _ink_on(head_c)
            for j, lab in enumerate(head):
                c = t.rows[0].cells[j]
                _shade(c, head_c)
                p = c.paragraphs[0]
                p.paragraph_format.space_after = Pt(0)
                _add_runs(doc, p, lab, {"bold": True}, size=8.5, color=ink)
            _repeat_header(t.rows[0])
            for k, row in enumerate(body):
                for j, v in enumerate(row):
                    p = t.rows[1 + k].cells[j].paragraphs[0]
                    p.paragraph_format.space_after = Pt(0)
                    _add_runs(doc, p, v, size=8.5)
                    if align[j]:
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER if align[j] == "center" else WD_ALIGN_PARAGRAPH.RIGHT
            doc.add_paragraph().paragraph_format.space_after = Pt(0)
            n["tables"] += 1
            continue
        if ln.lstrip().startswith(">"):
            flush()
            quote = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                quote.append(lines[i].lstrip()[1:].lstrip())
                i += 1
            style = _style(doc, "Quote")
            for chunk in "\n".join(quote).split("\n\n"):
                if not chunk.strip():
                    continue
                p = doc.add_paragraph(style=style)
                if not style:
                    p.paragraph_format.left_indent = Cm(0.8)
                _add_runs(doc, p, " ".join(x.strip() for x in chunk.split("\n")), {"italic": not style})
                n["paragraphs"] += 1
            continue
        item = _ITEM.match(ln)
        if item:
            flush()
            indent, mark, body = item.groups()
            i += 1
            while i < len(lines) and lines[i].strip() and not _ITEM.match(lines[i]) and lines[i].startswith(" ") \
                    and not _FENCE.match(lines[i]):
                body += " " + lines[i].strip()
                i += 1
            level = min(len(indent.replace("\t", "    ")) // 2, 2)
            numbered = mark[0].isdigit()
            box = re.match(r"^\[([ xX])\]\s+(.*)$", body)
            if box:
                body = ("☑ " if box.group(1) in "xX" else "☐ ") + box.group(2)
            name = ("List Number" if numbered else "List Bullet") + (f" {level + 1}" if level else "")
            style = _style(doc, name) or _style(doc, "List Number" if numbered else "List Bullet") \
                or _style(doc, "List Paragraph")
            p = doc.add_paragraph(style=style)
            if not style or style == "List Paragraph":
                p.paragraph_format.left_indent = Cm(0.6 + 0.6 * level)
                body = (f"{mark} " if numbered else "• ") + body
            elif level and style in ("List Number", "List Bullet"):
                p.paragraph_format.left_indent = Cm(0.63 + 0.63 * level)
            _add_runs(doc, p, body)
            n["list_items"] += 1
            continue
        para.append(ln)
        i += 1
    flush()
    return n


def _report_doc(markdown: str, title: Optional[str], meta: Sequence[str], brand: Mapping,
                template: Optional[str]) -> tuple[Any, dict, str]:
    """A report document: its title (title=, else the first '# ' heading, else 'Report'), a line of facts, then
    the Markdown (its first '# ' heading left out when it is the title). (document, counts, title)."""
    md = markdown.lstrip("﻿")
    first = next((m.group(2) for m in map(_HEAD.match, md.split("\n")) if m and len(m.group(1)) == 1), None)
    plain_first = first and re.sub(r"[*_`]", "", first).strip()
    doc_title = (title or "").strip() or plain_first or "Report"
    doc = _word_doc(template, brand, doc_title)
    _para(doc, doc_title, style="Title")
    facts = ([brand["company"]] if brand.get("company") else []) + [x for x in meta if x]
    if facts:
        _para(doc, "  |  ".join(facts), size=9, color=DASH_MUTED, after=10)
    skip = first if first and plain_first == doc_title else None
    counts = _md_into(doc, md, brand, skip_title=skip)
    return doc, counts, doc_title


# ----------------------------------------------------------------- the Word dashboard

def _dash_docx(d: dict, template: Optional[str]) -> tuple[Any, dict, list]:
    """The dashboard as a Word document (A4 portrait): title, the 7 cards, the S-curve, finish variance and WBS
    progress charts, milestones, critical and delayed activities, the float paths (first WORD_PATH_ROWS rows),
    the trend (trend=), DCMA 14, the facts and notes. (document, rows per section, card values)."""
    from docx.shared import Pt, RGBColor
    m = _dash_model(d)
    rd, st, brand = d["rd"], d["state"], d["brand"]
    head, accent = brand["primary"], brand["accent"]
    near, dd, lsd, bname = d["near"], m["dd"], m["lsd"], m["bname"]
    title = f"{d['project']} project controls dashboard"
    doc = _word_doc(template, brand, title)
    counts: dict[str, int] = {}

    def note(text: str, color: str = DASH_MUTED) -> None:
        _para(doc, text, size=8.5, color=color, italic=color == DASH_MUTED)

    def pill(status: str) -> tuple:
        return DASH_PILL.get(status, DASH_PILL["Completed"])

    _para(doc, "Project Controls Dashboard", style="Title")
    _para(doc, f"{d['project']}" + (f" - {d['name']}" if d["name"] else ""), size=12, bold=True, after=2)
    _para(doc, "  |  ".join(x for x in (brand["company"], d["prepared_by"] and f"Prepared by {d['prepared_by']}",
                                        d["revision"] and f"Revision {d['revision']}",
                                        f"Data date {dd:%d %b %Y %H:%M}" if dd else "No data date",
                                        f"Generated {d['now']:%d %b %Y %H:%M}") if x), size=9, color=DASH_MUTED, after=8)
    if st["stale"]:
        _para(doc, "Warning: this server changed the schedule after the last F9. Open P6, press F9, then export again.",
              size=9, bold=True, color=DASH_FLOAT["neg"])

    # cards: 4 + 3 in a two-row table, each value in its card's color; the last cell gives the last F9
    t = doc.add_table(rows=2, cols=4)
    _borders(t)

    def card(c, label: str, value: str, sub: str, color: str) -> None:
        p = c.paragraphs[0]
        p.paragraph_format.space_after = Pt(0)
        r = p.add_run(_clean(label))
        r.bold, r.font.size, r.font.color.rgb = True, Pt(8.5), RGBColor.from_string(DASH_MUTED)
        p2 = c.add_paragraph()
        p2.paragraph_format.space_after = Pt(0)
        r = p2.add_run(_clean(value))
        r.bold, r.font.size, r.font.color.rgb = True, Pt(16), RGBColor.from_string(color)
        r = c.add_paragraph().add_run(_clean(sub))
        r.font.size, r.font.color.rgb = Pt(7.5), RGBColor.from_string(DASH_MUTED)
    for k, (_, ctitle, _value, _fmt, sub, color, _bar) in enumerate(m["cards"]):
        shown = m["card_values"][k]["text"]
        card(t.rows[k // 4].cells[k % 4], ctitle, shown if shown not in (None, "") else "n/a", sub,
             color if color != "FFFFFF" else DASH_INK)
    card(t.rows[1].cells[3], "Last F9", f"{lsd:%d %b %Y}" if lsd else "n/a", "Values of the last schedule run in P6",
         DASH_INK)
    doc.add_paragraph()

    # S-curve
    _heading(doc, "Planned vs actual S-curve", 1)
    cv = d["curve"]
    per = cv["periods"] if cv else []
    if per:
        ref = cv["baseline"] is not None
        cats = [f"{datetime.strptime(p['start'], '%Y-%m-%d'):%b-%y}" if cv["period"] == "month"
                else f"{datetime.strptime(p['start'], '%Y-%m-%d'):%d-%b-%y}" for p in per]
        series = [{"name": "Planned (baseline)" if ref else "Planned (current)",
                   "values": [p.get("baseline_pct" if ref else "planned_pct") for p in per], "color": "7F8A99",
                   "dash": "dash", "width": 2.0},
                  {"name": "Actual", "values": [p.get("actual_pct") for p in per], "color": accent, "width": 2.75},
                  {"name": "Forecast", "values": [p.get("forecast_pct") for p in per], "color": "E69F00",
                   "dash": "sysDash", "width": 2.0}]
        top = max([v for s in series for v in s["values"] if v is not None] or [0])
        _word_chart(doc, "line", cats, series, fmt='0"%"', y_min=0, y_max=100 if top <= 100 else None, height_cm=8.5)
        note(f"{cv['measure']['kind'].capitalize()} per {cv['period']}" + (f", baseline {cv['baseline']['project']}"
             if ref else "") + ". Only the values at the data date are exact (linear spread over calendar time).")
    else:
        note(f"Not drawn: {d['curve_error']}")

    # finish variance by WBS
    _heading(doc, "Finish variance by WBS", 1)
    fv = m["fv"]
    if fv:
        rows_ = list(reversed(fv))  # Word draws the first category at the bottom
        _word_chart(doc, "bar", [_wbs_label(w) for w in rows_],
                    [{"name": "Finish variance (wd)", "values": [w["finish_var_d"] for w in rows_],
                      "color": DASH_STATUS["On track"], "points": list(reversed(m["fv_tone"])), "fmt": "+0.0;-0.0;0.0",
                      "labels": True}], fmt="0", legend=None, x_low=True,
                    height_cm=max(5.0, min(16.0, 1.0 + 0.6 * len(fv))))
        note("Working days from the latest baseline finish to the latest finish of each level 1 WBS. Bars: red delayed "
             f"(over {near:g} wd), amber at risk, green on track, gray completed.")
    else:
        note("Needs a baseline: no level 1 WBS has a baseline finish." if bname
             else "No baseline: the finish variance needs one.")

    def progress(rows_: list, n_all: int, label: str, level: int) -> None:
        _heading(doc, label + (f" ({len(rows_)} of {n_all}, by budget units)" if n_all > len(rows_) else ""), 1)
        if not rows_:
            note(f"No level {level} WBS with resource units.")
            return
        rr = list(reversed(rows_))
        series = ([{"name": "Planned (baseline)", "values": [w["bl_planned_pct"] for w in rr], "color": "A9B8CC",
                    "labels": len(rows_) <= 10}] if bname else []) + \
                 [{"name": "Actual", "values": [w["units_pct"] for w in rr], "color": head, "labels": True}]
        _word_chart(doc, "bar", [_wbs_label(w) for w in rr], series, fmt='0"%"', y_min=0, y_max=110,
                    height_cm=max(5.0, min(18.0, 1.5 + (0.9 if bname else 0.6) * len(rows_))))

    progress(m["l1"], m["n_l1"], "WBS progress", 1)
    progress(m["l2"], m["n_l2"], "Level 2 progress", 2)

    # milestones
    _heading(doc, "Milestones", 1)
    ms = rd["milestones"]
    if ms:
        _table(doc, ["Milestone", "Baseline", "Forecast", "Status"],
               [(_act_label(x["task_code"], x["task_name"]), x["baseline"], x["date"], s)
                for x, s in zip(m["shown_ms"], m["ms_status"], strict=False)], brand,
               widths=[9.5, 2.4, 2.4, 2.7], aligns=[None, "center", "center", "center"],
               tint=[{3: pill(s)} for s in m["ms_status"]])
        if len(ms) > len(m["shown_ms"]):
            note(f"{len(ms) - len(m['shown_ms'])} more milestones not shown.")
    else:
        note("No milestones in this project.")
    counts["Milestones"] = len(m["shown_ms"])

    # critical and delayed activities
    _heading(doc, "Critical and delayed activities", 1)
    flagged = m["flagged"]
    shown = flagged[:WORD_TABLE_ROWS]
    if shown:
        rows_, tint = [], []
        for a in shown:
            s = m["act_status"](a)
            rows_.append((a["task_code"], a["task_name"], a["bl_finish"], a["start"], a["finish"],
                          None if a["tf_d"] is None else round(a["tf_d"], 1),
                          None if a["slip_d"] is None else round(a["slip_d"], 1), s))
            mark = {7: pill(s)}
            if (a["tf_d"] or 0) < 0:
                mark[5] = (None, DASH_FLOAT["neg"])
            tint.append(mark)
        _table(doc, ["Activity ID", "Activity name", "BL finish", "Start", "Finish", "TF (d)", "Slip (wd)", "Status"],
               rows_, brand, widths=[2.4, 5.6, 1.8, 1.8, 1.8, 1.2, 1.3, 1.7],
               aligns=[None, None, "center", "center", "center", "right", "right", "center"], size=7.5, tint=tint)
    note(f"Showing {len(shown)} of {len(flagged):,} critical or delayed activities.")
    counts["Critical and delayed activities"] = len(shown)

    # float paths (or near critical activities)
    _heading(doc, "Critical path", 1)
    note("Float paths of the last F9 in P6 (path 1 = most critical), in P6's order." if m["fp"] else
         f"No float paths are stored (enable multiple float paths in the P6 schedule options): open activities with "
         f"total float up to {near:g} d, grouped by total float.")
    rows_, tint, total = [], [], 0
    for name, grp in m["groups"]:
        for k, a in enumerate(grp):
            total += 1
            if len(rows_) >= WORD_PATH_ROWS:
                continue
            s = m["act_status"](a)
            rows_.append((name if k == 0 else "", a["float_path_order"] if m["fp"] else k + 1, a["task_code"],
                          a["task_name"], STATUS_NAMES.get(a["status_code"], a["status_code"]), a["start"], a["finish"],
                          None if a["tf_d"] is None else round(a["tf_d"], 1), s))
            cls = m["fclass"](a["tf_d"])
            mark = {8: pill(s)}
            if cls:
                mark[7] = (DASH_TINT[cls], None)
            tint.append(mark)
    if rows_:
        _table(doc, ["Path", "Order", "Activity ID", "Activity name", "P6 status", "Start", "Finish", "TF (d)",
                     "Status"], rows_, brand, widths=[1.4, 1.0, 2.3, 5.2, 1.7, 1.7, 1.7, 1.1, 1.7],
               aligns=[None, "center", None, None, None, "center", "center", "right", "center"], size=7.5, tint=tint)
        if total > len(rows_):
            note(f"The first {len(rows_):,} of {total:,} rows: the Excel dashboard (.xlsx) lists them all.")
    else:
        note("No activity.")
    counts["Critical path"] = len(rows_)

    # trend
    trend = d.get("trend")
    if trend:
        tr = trend["rows"]
        _heading(doc, "Trend", 1)
        _table(doc, ["Update", "Project", "Data date", "Finish", "vs previous (wd)", "Units %", "SPI", "Critical",
                     "DCMA"],
               [(u["update"], u["project"], _db_dt(u["data_date"]), _db_dt(u["finish"]),
                 u["finish_variance_previous_wd"], u["units_pct"], u["spi_units"], u["critical"],
                 (u["dcma"] or {}).get("grade") or "") for u in tr], brand,
               aligns=["center", None, "center", "center", "right", "right", "right", "right", "center"], size=7.5)
        cats = [f"{_db_dt(u['data_date']):%d-%b-%y}" if _db_dt(u["data_date"]) else str(u["update"]) for u in tr]

        def serial(v: Optional[datetime]) -> Optional[float]:  # a date as a chart number (Excel serial)
            return None if v is None else (v - datetime(1899, 12, 30)).total_seconds() / 86400
        fin = [{"name": "Finish", "values": [serial(_db_dt(u["finish"])) for u in tr], "color": head, "width": 2.25,
                "marker": "circle"}]
        if any(u["must_finish"] for u in tr):
            fin.append({"name": "Must Finish", "values": [serial(_db_dt(u["must_finish"])) for u in tr],
                        "color": DASH_FLOAT["neg"], "dash": "dash", "width": 2.25, "marker": "circle"})
        ys = [v for s in fin for v in s["values"] if v is not None]
        _word_chart(doc, "line", cats, fin, title="Forecast finish by data date", fmt="dd-mmm-yy",
                    y_min=(int(min(ys)) - 30) if ys else None, y_max=(int(max(ys)) + 31) if ys else None,
                    legend="b", height_cm=7.0)
        _word_chart(doc, "line", cats,
                    [{"name": "Units % Complete", "values": [u["units_pct"] for u in tr], "color": accent,
                      "width": 2.25, "marker": "circle"},
                     {"name": "Baseline Planned %", "values": [u["planned_units_pct"] for u in tr], "color": "7F8A99",
                      "dash": "dash", "width": 2.25, "marker": "circle"}],
                    title="Progress and SPI by data date", fmt='0"%"', y_min=0, y_max=100, legend="b", height_cm=7.0,
                    second={"name": "SPI (units)", "values": [u["spi_units"] for u in tr], "color": "E69F00",
                            "width": 2.25, "marker": "diamond", "fmt": "0.00"})
        if trend["milestones"]:
            _heading(doc, "Milestones in each update", 2)
            _table(doc, ["Milestone"] + [f"Update {u['update']}" for u in tr] + ["vs first (wd)"],
                   [[_act_label(x["task_code"], x["task_name"])]
                    + [(f"{_db_dt(u['milestones'][i]['date']):%d-%b-%y}" if _db_dt(u["milestones"][i]["date"]) else "")
                       + (" A" if u["milestones"][i]["date_kind"] == "actual" else "") for u in tr]
                    + [tr[-1]["milestones"][i]["variance_first_wd"]] for i, x in enumerate(trend["milestones"])],
                   brand, size=7.5)
        counts["Trend"] = len(tr)

    # schedule quality
    _heading(doc, "Schedule quality (DCMA 14)", 1)
    rows_, tint = [], []
    for q in m["dcma"]:
        v = q["value"]
        rows_.append((q["label"], q["result"], q["count"], q["of"],
                      None if v is None else (f"{v:.2f}" if q["ratio"] else f"{v:.2f} %"), q["threshold"]))
        tint.append({1: (DASH_TINT["pass" if q["result"] == "Pass" else "fail" if q["result"] == "Fail" else "na"],
                         None)})
    _table(doc, ["Check", "Result", "Count", "Of", "Value", "Threshold"], rows_, brand,
           widths=[7.0, 2.4, 1.7, 1.7, 2.0, 2.2], aligns=[None, "center", "right", "right", "right", "center"],
           tint=tint)
    counts["Schedule quality (DCMA 14)"] = len(rows_)

    # about
    _heading(doc, "About this dashboard", 1)
    _table(doc, ["Item", "Value"], [(k, v if not isinstance(v, datetime) else f"{v:%d-%b-%Y %H:%M}")
                                    for k, v in m["facts"]], brand, widths=[5.0, 12.0])
    _heading(doc, "Definitions and notes", 2)
    nw = m["n_warnings"]
    for k, text in enumerate(m["notes"]):
        if text.startswith("Schedule Overview"):
            continue  # the Excel dashboard's activity sheet (not in the Word document)
        text = (text.replace("Critical Path sheet:", "Critical path:").replace("Trend sheet:", "Trend:")
                .replace(" (dashboard)", ""))
        warn = k >= len(m["notes"]) - nw
        p = doc.add_paragraph(style=_style(doc, "List Bullet"))
        r = p.add_run(("Warning: " if warn else "") + _clean(text))
        r.font.size = Pt(8.5)
        if warn:
            r.font.color.rgb = RGBColor.from_string(DASH_FLOAT["neg"])
    _para(doc, f"Source: {d['db']}, project {d['project']}. Values of the last F9"
          + (f" ({lsd:%d-%b-%Y %H:%M})" if lsd else "") + f". MCP for Primavera P6 server {SERVER_VERSION}.",
          size=8, color=DASH_MUTED)
    return doc, counts, m["card_values"]


def _save_docx(doc, path: str) -> None:
    """Written beside the target, then swapped in: a failed export leaves the old file intact."""
    tmp = path + ".tmp"
    try:
        doc.save(tmp)
        os.replace(tmp, path)
    except PermissionError as e:
        raise ValueError(_t("Cannot write {path}: close it in Word, then export again ({strerror})",
                            path=path, strerror=e.strerror)) from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
