"""Tests for the Paper Pro comic and document converter."""

import pymupdf

from rmcompanion.converter.engine import QUALITY_PROFILES, ConverterEngine


def create_dummy_pdf(num_pages: int = 3, has_spread: bool = False) -> bytes:
    doc = pymupdf.open()
    for i in range(num_pages):
        width, height = (800, 1200) if not (has_spread and i == 1) else (1600, 1000)
        page = doc.new_page(width=width, height=height)
        # Draw some content
        page.draw_rect([50, 50, width - 50, height - 50], color=(0, 0, 1), fill=(0.9, 0.9, 0.9))
        page.insert_text((100, 100), f"Page {i + 1} dummy text", fontsize=24)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_converter_profiles():
    assert len(QUALITY_PROFILES) == 5
    assert QUALITY_PROFILES[3].name == "Balanced"
    assert QUALITY_PROFILES[3].max_height == 2160
    assert QUALITY_PROFILES[3].max_width == 1620


def test_converter_sync_execution(tmp_path):
    converter = ConverterEngine()
    pdf_in = create_dummy_pdf(num_pages=3, has_spread=True)

    # Convert at stop 1 (Smallest)
    out_bytes_1 = converter.convert_sync(
        input_bytes=pdf_in,
        input_type="pdf",
        quality_stop=1,
        split_spreads=False,
    )
    assert len(out_bytes_1) > 0

    # Verify output is a valid PDF
    doc_out = pymupdf.open(stream=out_bytes_1, filetype="pdf")
    assert len(doc_out) == 3
    # Check that image was inserted into the page
    assert len(doc_out[0].get_images()) >= 1
    doc_out.close()

    # Convert with split_spreads enabled: the spread page should become 2 pages
    out_bytes_split = converter.convert_sync(
        input_bytes=pdf_in,
        input_type="pdf",
        quality_stop=3,
        split_spreads=True,
    )
    doc_split = pymupdf.open(stream=out_bytes_split, filetype="pdf")
    # 1 normal + 2 split from spread + 1 normal = 4 pages
    assert len(doc_split) == 4
    doc_split.close()

    # Convert from Path directly (mmap testing)
    input_file = tmp_path / "input.pdf"
    input_file.write_bytes(pdf_in)
    out_file = tmp_path / "out_mmap.pdf"
    converter.convert_sync(
        input_source=input_file,
        input_type="pdf",
        quality_stop=2,
        out_path=out_file,
    )
    assert out_file.is_file()
    assert out_file.stat().st_size > 0


def test_converter_job_eviction(tmp_path):
    converter = ConverterEngine()
    pdf_in = create_dummy_pdf(num_pages=1)
    file_path = tmp_path / "test_sample.pdf"
    file_path.write_bytes(pdf_in)

    # Launch jobs exceeding MAX_CONVERSION_JOBS
    for i in range(converter.MAX_CONVERSION_JOBS + 5):
        converter._launch_job(
            source_name=f"test_{i}.pdf",
            input_source=file_path,
            input_type="pdf",
            original_size=len(pdf_in),
            quality_stop=1,
            split_spreads=False,
            manga_mode=False,
        )

    # Length of jobs should never exceed MAX_CONVERSION_JOBS
    assert len(converter._jobs) == converter.MAX_CONVERSION_JOBS


def test_shared_converter_profiles():
    import json
    from dataclasses import asdict
    from pathlib import Path

    from rmcompanion.converter.engine import DEVICE_SPECS

    shared = json.loads((Path(__file__).parents[1] / "docs/converter-profiles.json").read_text())
    assert DEVICE_SPECS == shared["devices"]
    assert list(QUALITY_PROFILES) == [p["stop"] for p in shared["stops"]]
    for stop in shared["stops"]:
        profile = asdict(QUALITY_PROFILES[stop["stop"]])
        profile.pop("description")
        assert profile == stop


def sample_images():
    import base64

    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 24), False)
    pix.set_rect(pix.irect, (120, 200, 10))
    return {
        "jpg": pix.tobytes("jpeg"),
        "png": pix.tobytes("png"),
        "webp": base64.b64decode("UklGRjIAAABXRUJQVlA4ICYAAADwAgCdASogABgAPpFEnUqlo6KhqAgAsBIJaQAASybQAAD+8SAAAA=="),
    }


def test_image_conversion(tmp_path):
    from rmcompanion.config import Settings

    converter = ConverterEngine(settings=Settings(data_dir=tmp_path))
    for ext, data in sample_images().items():
        pdf = converter.convert_sync(data, ext, quality_stop=1, device="rm2", split_spreads=True)
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            assert len(doc) == 1
            xref, _, w, h, bpc = doc[0].get_images()[0][:5]
            assert (w, h, bpc) == (1600, 1200, 8)
            assert pymupdf.Pixmap(doc, xref).n == 1

    # Color device preserves RGB output.
    pdf_color = converter.convert_sync(sample_images()["png"], "png", quality_stop=3, device="paper_pro")
    with pymupdf.open(stream=pdf_color, filetype="pdf") as doc:
        assert len(doc) == 1
        xref = doc[0].get_images()[0][0]
        assert pymupdf.Pixmap(doc, xref).n == 3


def test_image_import(tmp_path):
    from fastapi.testclient import TestClient

    from rmcompanion.config import Settings
    from rmcompanion.web.app import create_app

    app = create_app(settings=Settings(data_dir=tmp_path))
    images = sample_images()
    with TestClient(app) as client:
        files = [("files", (f"sample.{ext}", data)) for ext, data in images.items()]
        result = client.post("/api/documents/bulk-import", files=files).json()
        assert result["errors"] == []
        assert len(result["imported"]) == 3
        for entry in result["imported"]:
            assert entry["type"] == "pdf" and entry["optimized"]
            assert app.state.db.get_document(entry["id"])["page_count"] == 1

        res = client.post("/api/converter/upload", files={"file": ("pic.JPEG", images["jpg"])},
                          data={"profile": "rm1", "quality_stop": "2"})
        assert res.status_code == 200
        job = app.state.converter_engine.get_job(res.json()["job_id"])
        assert job["device"] == "rm1" and job["quality_stop"] == 2


def _epub(chapter_bodies: list[str], images: dict[str, bytes] | None = None) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )
        items = "".join(
            f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(chapter_bodies))
        )
        items += "".join(f'<item id="i{n}" href="{n}" media-type="image/png"/>' for n in (images or {}))
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapter_bodies)))
        z.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>T</dc:title>'
            '<dc:identifier id="id">x</dc:identifier><dc:language>en</dc:language></metadata>'
            f"<manifest>{items}</manifest><spine>{refs}</spine></package>",
        )
        for i, body in enumerate(chapter_bodies):
            z.writestr(
                f"OEBPS/c{i}.xhtml",
                f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>c</title></head>'
                f"<body>{body}</body></html>",
            )
        for name, data in (images or {}).items():
            z.writestr(f"OEBPS/{name}", data)
    return buf.getvalue()


def test_text_epub_stays_text():
    # A novel must keep every chapter as real text, not a few huge page images.
    prose = "".join(f"<p>Paragraph {j}: the quick brown fox jumps over the lazy dog.</p>" for j in range(40))
    epub = _epub([f"<h1>Chapter {i + 1}</h1>{prose}" for i in range(6)])
    pdf = ConverterEngine().convert_sync(epub, "epub", quality_stop=3, device="rm2")
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        text = "".join(p.get_text() for p in doc)
        assert all(f"Chapter {i + 1}" in text for i in range(6))
        assert not any(p.get_images() for p in doc)
        assert abs(doc[0].rect.height / doc[0].rect.width - 1872 / 1404) < 0.01
    assert len(pdf) < len(epub) * 20


def test_image_epub_is_rasterised():
    # Fixed-layout comics/scans are still converted page by page into images.
    page = pymupdf.open()
    page.new_page(width=600, height=800).draw_rect([50, 50, 550, 750], fill=(0.2, 0.2, 0.2))
    png = page[0].get_pixmap().tobytes("png")
    epub = _epub([f'<img src="p{i}.png"/>' for i in range(3)], {f"p{i}.png": png for i in range(3)})
    pdf = ConverterEngine().convert_sync(epub, "epub", quality_stop=1, device="rm2")
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        assert len(doc) >= 3
        assert all(p.get_images() for p in doc)
