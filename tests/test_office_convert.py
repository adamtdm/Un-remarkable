"""Office (Word/PowerPoint/Excel/OpenDocument) to PDF conversion via LibreOffice."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pymupdf
import pytest
from fastapi.testclient import TestClient

from rmcompanion.cloud.auth import AuthTokens
from rmcompanion.config import Settings
from rmcompanion.converter import office
from rmcompanion.converter.engine import ConverterEngine
from rmcompanion.web.app import create_app

needs_soffice = pytest.mark.skipif(not office.office_available(), reason="LibreOffice not installed")


def make_docx(text: str) -> bytes:
    """Smallest valid .docx: one paragraph of text."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="word/document.xml"/></Relationships>',
        )
        z.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def pdf_text(pdf: bytes) -> str:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


@needs_soffice
def test_docx_converts_to_searchable_text_pdf(tmp_path):
    engine = ConverterEngine(settings=Settings(data_dir=tmp_path))
    pdf = engine.convert_sync(input_bytes=make_docx("Quarterly planning notes"), input_type="docx")
    assert pdf.startswith(b"%PDF")
    # Kept as real text, not rasterised into images.
    assert "Quarterly planning notes" in pdf_text(pdf)


def test_office_errors_are_clear(monkeypatch):
    with pytest.raises(ValueError, match="Unsupported"):
        office.office_to_pdf(b"x", "exe")
    monkeypatch.setattr(office, "_soffice", lambda: None)
    assert not office.office_available()
    with pytest.raises(RuntimeError, match="LibreOffice is not installed"):
        office.office_to_pdf(b"x", "docx")


@needs_soffice
async def test_upload_job_accepts_docx_and_names_output_plainly(tmp_path):
    sync = AsyncMock()
    engine = ConverterEngine(settings=Settings(data_dir=tmp_path), sync_engine=sync)
    job_id = await engine.start_job_from_upload("Plan.docx", make_docx("hello"), push_to_cloud=False)
    job = engine.get_job(job_id)
    assert job["output_filename"] == "Plan.pdf"
    await next(iter(engine._tasks))
    assert job["status"] == "done", job["error"]
    assert "hello" in pdf_text(Path(job["output_path"]).read_bytes())
    sync.push_document.assert_not_awaited()


@needs_soffice
def test_bulk_import_docx_pushes_pdf_and_status_reports_office(tmp_path):
    app = create_app(settings=Settings(data_dir=tmp_path))
    app.state.auth.tokens = AuthTokens(device_token="dev", user_token="user")
    push = AsyncMock(return_value={"status": "ok", "result": {"docID": "doc-1"}})
    app.state.sync_engine.push_document = push
    client = TestClient(app)

    assert "office" in client.get("/api/status").json()["capabilities"]

    body = client.post(
        "/api/documents/bulk-import",
        files=[("files", ("Minutes.docx", make_docx("Action items"), "application/octet-stream"))],
        data={"device": "none"},
    ).json()
    assert body["imported_count"] == 1, body
    assert body["imported"][0]["type"] == "pdf"
    pdf, = push.await_args.args
    assert push.await_args.kwargs["filename"] == "Minutes" and push.await_args.kwargs["file_type"] == "pdf"
    assert "Action items" in pdf_text(pdf)
