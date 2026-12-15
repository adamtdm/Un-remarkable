"""Tests for safe EPUB manifest/item API, sanitisation, and zip-bomb / traversal protection."""

from __future__ import annotations

import hashlib
import io
import zipfile

import pymupdf
import pytest
from fastapi.testclient import TestClient

from rmcompanion.config import Settings
from rmcompanion.render import epub as epub_mod
from rmcompanion.web.app import create_app


def _make_png() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
    pix.set_rect(pix.irect, (40, 120, 200))
    return pix.tobytes("png")


def _build_test_epub(extra_files: dict[str, bytes] | None = None, *, use_ncx: bool = False) -> bytes:
    """Build a valid multi-chapter EPUB archive in memory."""
    buf = io.BytesIO()
    ch1 = b"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
  <title>Chapter One</title>
  <meta http-equiv="refresh" content="0;url=https://evil.example/phish" />
  <base href="https://evil.example/" />
  <link rel="stylesheet" href="../styles/book.css" />
  <link rel="stylesheet" href="https://evil.example/tracker.css" />
  <style>
    @import url("https://evil.example/leak.css");
    @import url("../styles/extra.css");
    body { background-image: url("https://evil.example/bg.png"); }
    .ok { background: url("../images/cover.png"); }
  </style>
  <script>alert("xss-head")</script>
</head>
<body onload="evilInit()">
  <h1 onclick="steal()">Chapter One</h1>
  <p>Hello reflowable world.</p>
  <img src="../images/cover.png" onerror="alert(2)" alt="Cover" />
  <img src="https://evil.example/pixel.png" alt="Tracker" />
  <img src="//evil.example/proto.png" alt="Proto" />
  <img src="../../etc/passwd" alt="Traversal" />
  <a href="ch2.xhtml#sec2">Next chapter</a>
  <a href="javascript:alert(3)">Bad JS</a>
  <a href="JaVaScRiPt:alert(4)">Mixed JS</a>
  <a href="&#106;avascript:alert(5)">Entity JS</a>
  <a href="java&#x09;script:alert(6)">Tab JS</a>
  <a href="data:text/html,&lt;script&gt;alert(7)&lt;/script&gt;">Data HTML</a>
  <a href="https://example.org/docs">External link</a>
  <iframe src="https://evil.example/frame">frame</iframe>
  <object data="https://evil.example/obj">obj</object>
  <embed src="https://evil.example/emb" />
  <script>window.pwned = true;</script>
</body>
</html>
"""
    ch2 = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        b'<h2 id="sec2">Chapter Two</h2>'
        + (b"<p>Longer chapter text for weight testing.</p>" * 40)
        + b"</body></html>"
    )
    book_css = (
        b"@import url('https://evil.example/remote.css');\n"
        b"body { font-family: serif; background: url('../images/cover.png'); }\n"
        b".bad { background: url('https://evil.example/track.gif'); width: expression(alert(1)); }\n"
    )
    svg_art = (
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(9)">'
        b"<script>alert(10)</script>"
        b'<image href="https://evil.example/x.png" />'
        b'<circle cx="10" cy="10" r="8" fill="blue" />'
        b"</svg>"
    )

    container_xml = b"""<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    nav_item = (
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        if use_ncx
        else '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
    )
    spine_attr = ' toc="ncx"' if use_ncx else ""
    opf_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Reflowable Test Book</dc:title>
  </metadata>
  <manifest>
    {nav_item}
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
    <item id="css1" href="styles/book.css" media-type="text/css"/>
    <item id="img1" href="images/cover.png" media-type="image/png"/>
    <item id="svg1" href="images/art.svg" media-type="image/svg+xml"/>
  </manifest>
  <spine{spine_attr}>
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>
""".encode()

    nav_xhtml = b"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body>
  <nav epub:type="toc">
    <ol>
      <li><a href="text/ch1.xhtml">Opening Chapter</a></li>
      <li><a href="text/ch2.xhtml#sec2">Second Chapter</a></li>
    </ol>
  </nav>
</body>
</html>
"""
    toc_ncx = b"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>
    <navPoint id="p1" playOrder="1">
      <navLabel><text>NCX First</text></navLabel>
      <content src="text/ch1.xhtml"/>
    </navPoint>
    <navPoint id="p2" playOrder="2">
      <navLabel><text>NCX Second</text></navLabel>
      <content src="text/ch2.xhtml#sec2"/>
    </navPoint>
  </navMap>
</ncx>
"""

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", opf_xml)
        if use_ncx:
            zf.writestr("OEBPS/toc.ncx", toc_ncx)
        else:
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/text/ch1.xhtml", ch1)
        zf.writestr("OEBPS/text/ch2.xhtml", ch2)
        zf.writestr("OEBPS/styles/book.css", book_css)
        zf.writestr("OEBPS/styles/extra.css", b"p { margin: 0; }")
        zf.writestr("OEBPS/images/cover.png", _make_png())
        zf.writestr("OEBPS/images/art.svg", svg_art)
        zf.writestr("OEBPS/evil.js", b"alert('raw-js');")
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _seed_epub_doc(app, doc_id: str, epub_bytes: bytes, *, with_pdf: bool = True) -> None:
    bs = app.state.blob_store
    db = app.state.db
    epub_hash = hashlib.sha256(epub_bytes).hexdigest()
    bs.put(epub_hash, epub_bytes)
    files = [{"file_id": f"{doc_id}.epub", "blob_hash": epub_hash, "file_type": "epub", "size": len(epub_bytes)}]
    pages = [{"page_idx": i, "page_id": f"p{i}", "deleted": False, "redir": i} for i in range(10)]

    if with_pdf:
        pdf = pymupdf.open()
        for _ in range(10):
            pdf.new_page(width=400, height=600)
        pdf_bytes = pdf.tobytes()
        pdf.close()
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
        bs.put(pdf_hash, pdf_bytes)
        files.append({"file_id": f"{doc_id}.pdf", "blob_hash": pdf_hash, "file_type": "pdf", "size": len(pdf_bytes)})

    doc_hash = f"hash-{doc_id}"
    db.upsert_document({
        "id": doc_id,
        "doc_hash": doc_hash,
        "visible_name": "Reflowable Test Book",
        "file_type": "epub",
        "type": "DocumentType",
        "page_count": len(pages),
    })
    db.set_document_pages(doc_hash, pages)
    db.set_document_files(doc_hash, files)


def test_epub_manifest_and_toc_nav_and_ncx(tmp_path):
    app = create_app(settings=Settings(data_dir=tmp_path))
    _seed_epub_doc(app, "book-nav", _build_test_epub(use_ncx=False), with_pdf=True)
    _seed_epub_doc(app, "book-ncx", _build_test_epub(use_ncx=True), with_pdf=False)

    with TestClient(app) as client:
        res = client.get("/api/documents/book-nav/epub/manifest")
        assert res.status_code == 200
        data = res.json()
        assert data["title"] == "Reflowable Test Book"
        assert data["has_pdf"] is True
        assert [c["title"] for c in data["chapters"]] == ["Opening Chapter", "Second Chapter"]
        assert [c["path"] for c in data["chapters"]] == ["OEBPS/text/ch1.xhtml", "OEBPS/text/ch2.xhtml"]
        assert data["chapters"][0]["fraction"] == 0.0
        assert 0.0 < data["chapters"][1]["fraction"] < 1.0
        assert data["toc"][1]["fragment"] == "sec2"
        assert data["toc"][1]["chapter"] == 1

        res_ncx = client.get("/api/documents/book-ncx/epub/manifest")
        assert res_ncx.status_code == 200
        ncx_data = res_ncx.json()
        assert ncx_data["has_pdf"] is False
        assert [c["title"] for c in ncx_data["chapters"]] == ["NCX First", "NCX Second"]

        assert client.get("/api/documents/missing-doc/epub/manifest").status_code == 404


def test_epub_item_sanitisation_and_csp(tmp_path):
    app = create_app(settings=Settings(data_dir=tmp_path))
    _seed_epub_doc(app, "book-1", _build_test_epub())

    with TestClient(app) as client:
        res = client.get("/api/documents/book-1/epub/item", params={"path": "OEBPS/text/ch1.xhtml"})
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/html")
        csp = res.headers["content-security-policy"]
        assert "script-src 'none'" in csp
        assert "default-src 'none'" in csp
        assert "object-src 'none'" in csp
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["referrer-policy"] == "no-referrer"

        html = res.text
        # Legitimate content and internal rewrites survive
        assert "Hello reflowable world." in html
        assert '/api/documents/book-1/epub/item?path=OEBPS/styles/book.css' in html
        assert '/api/documents/book-1/epub/item?path=OEBPS/styles/extra.css' in html
        assert '/api/documents/book-1/epub/item?path=OEBPS/images/cover.png' in html
        assert 'data-epub-path="OEBPS/text/ch2.xhtml"' in html
        assert 'data-epub-fragment="sec2"' in html
        assert 'href="https://example.org/docs"' in html
        assert 'rel="noopener noreferrer"' in html

        # Active content, event handlers, dangerous URLs, and external resource loads are stripped
        lower = html.lower()
        assert "<script" not in lower
        assert "xss-head" not in lower
        assert "window.pwned" not in lower
        assert "onload=" not in lower
        assert "onclick=" not in lower
        assert "onerror=" not in lower
        assert "javascript:" not in lower
        assert "data:text/html" not in lower
        assert "<iframe" not in lower
        assert "<object" not in lower
        assert "<embed" not in lower
        assert "<base" not in lower
        assert "http-equiv" not in lower
        assert "https://evil.example" not in lower
        assert "//evil.example" not in lower
        assert "/etc/passwd" not in lower

        # Standalone CSS sanitisation
        css_res = client.get("/api/documents/book-1/epub/item", params={"path": "OEBPS/styles/book.css"})
        assert css_res.status_code == 200
        assert css_res.headers["content-type"].startswith("text/css")
        assert "script-src 'none'" in css_res.headers["content-security-policy"]
        assert "https://evil.example" not in css_res.text
        assert "expression(" not in css_res.text.lower()
        assert '/api/documents/book-1/epub/item?path=OEBPS/images/cover.png' in css_res.text

        # Standalone SVG sanitisation
        svg_res = client.get("/api/documents/book-1/epub/item", params={"path": "OEBPS/images/art.svg"})
        assert svg_res.status_code == 200
        assert "<circle" in svg_res.text
        assert "<script" not in svg_res.text.lower()
        assert "onload=" not in svg_res.text.lower()
        assert "https://evil.example" not in svg_res.text

        # Raster images pass through cleanly with CSP
        img_res = client.get("/api/documents/book-1/epub/item", params={"path": "OEBPS/images/cover.png"})
        assert img_res.status_code == 200
        assert img_res.headers["content-type"] == "image/png"
        assert img_res.content.startswith(b"\x89PNG")


@pytest.mark.parametrize(
    "bad_path",
    [
        "../META-INF/container.xml",
        "OEBPS/../../etc/passwd",
        "/etc/passwd",
        "/OEBPS/text/ch1.xhtml",
        "OEBPS\\text\\ch1.xhtml",
        "C:/Windows/win.ini",
        "%2e%2e/META-INF/container.xml",
        "OEBPS/evil.js",
    ],
)
def test_epub_item_blocks_traversal_absolute_and_js(tmp_path, bad_path):
    app = create_app(settings=Settings(data_dir=tmp_path))
    _seed_epub_doc(app, "book-sec", _build_test_epub())

    with TestClient(app) as client:
        res = client.get("/api/documents/book-sec/epub/item", params={"path": bad_path})
        assert res.status_code == 400


def test_epub_zip_bomb_and_xml_entity_rejected(tmp_path, monkeypatch):
    app = create_app(settings=Settings(data_dir=tmp_path))

    # 1. Oversized / high-ratio member rejected with 413
    monkeypatch.setattr(epub_mod, "MAX_ITEM_BYTES", 4096)
    bomb_epub = _build_test_epub(extra_files={"OEBPS/text/big.xhtml": b"A" * 10000})
    _seed_epub_doc(app, "book-bomb", bomb_epub)

    # 2. Billion-laughs entity declaration in container.xml rejected with 422
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            b'<!DOCTYPE foo [<!ENTITY lol "lol">]><container/>',
        )
    _seed_epub_doc(app, "book-xxe", buf.getvalue())

    with TestClient(app) as client:
        res_bomb = client.get("/api/documents/book-bomb/epub/item", params={"path": "OEBPS/text/big.xhtml"})
        assert res_bomb.status_code == 413

        res_xxe = client.get("/api/documents/book-xxe/epub/manifest")
        assert res_xxe.status_code == 422
