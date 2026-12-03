"""Write a dataset into the single-file HTML dashboard (template, stylesheet and script inlined).

A dataset over COMPRESS_OVER bytes of JSON is embedded gzip-compressed in base64 (about a seventh of its size) and
unpacked by the page with the browser's own DecompressionStream; a smaller one is embedded as plain JSON."""

from __future__ import annotations

import base64
import gzip
import html
import json
from importlib import resources
from typing import Optional

_WEB = resources.files("p6mcp.core.htmldash") / "web"
COMPRESS_OVER = 200_000

# runs the app once window.P6DASH holds the dataset (a string = gzip + base64)
_LOADER = """(async () => {
  'use strict';
  if (typeof window.P6DASH === 'string') {
    if (typeof DecompressionStream !== 'function') {
      throw new Error('this browser cannot unpack the data (no DecompressionStream)');
    }
    const bin = Uint8Array.from(atob(window.P6DASH), c => c.charCodeAt(0));
    const text = await new Response(new Blob([bin]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
    window.P6DASH = JSON.parse(text);
  }
  /*__APP__*/
})().catch(e => {
  const v = document.getElementById('view');
  if (v) v.textContent = 'The dashboard could not start: ' + e.message;
  console.error(e);
});"""


def _asset(name: str) -> str:
    return (_WEB / name).read_text(encoding="utf-8")


# the faces the stylesheet uses (web/fonts/README.txt: sources, versions, licences), Latin subset
FONTS = (("IBM Plex Sans", "ibm-plex-sans", (400, 500, 600)), ("IBM Plex Mono", "ibm-plex-mono", (400, 600)),
         ("Source Serif 4", "source-serif-4", (400, 600, 700)))
LATIN = ("U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,"
         "U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD")


def font_faces() -> str:
    """@font-face rules with the WOFF2 files inlined as data URIs (about 220 kB), so the page needs no network."""
    rules = []
    for family, stem, weights in FONTS:
        for w in weights:
            data = base64.b64encode((_WEB / "fonts" / f"{stem}-latin-{w}.woff2").read_bytes()).decode("ascii")
            rules.append(f"@font-face{{font-family:\"{family}\";font-style:normal;font-weight:{w};font-display:swap;"
                         f"src:url(data:font/woff2;base64,{data}) format(\"woff2\");unicode-range:{LATIN}}}")
    return "\n".join(rules)


def _script_safe(text: str) -> str:
    # inside <script>, "</" could close the element and "<!--" could open a comment: escape both
    return text.replace("</", "<\\/").replace("<!--", "<\\!--")


def render(data: dict, compress: Optional[bool] = None) -> str:
    """The dashboard page for one dataset, as a string. compress: None = when the JSON is over COMPRESS_OVER."""
    page = _asset("index.html")
    title = f"{data['project']['id']} \u00b7 performance dashboard"
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if compress or (compress is None and len(text.encode("utf-8")) > COMPRESS_OVER):
        packed = base64.b64encode(gzip.compress(text.encode("utf-8"), 9, mtime=0)).decode("ascii")
        payload = json.dumps(packed)
    else:
        # JSON is a JavaScript expression; U+2028/2029 are escaped for older parsers
        payload = _script_safe(text).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    app = _script_safe(_LOADER.replace("/*__APP__*/", _asset("app.js")))
    for key, value in (
        ("__TITLE__", html.escape(title)),
        ("/*__CSS__*/", font_faces() + "\n" + _asset("styles.css")),
        ("/*__JS__*/", app),
        ('"__DATA__"', payload),  # last, so no text in the data is taken for a placeholder
    ):
        if key not in page:
            raise RuntimeError(f"template placeholder {key} missing")
        page = page.replace(key, value, 1)
    return page


def write(data: dict, path: str, compress: Optional[bool] = None) -> int:
    """Write the dashboard to path; returns its size in bytes."""
    text = render(data, compress)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return len(text.encode("utf-8"))
