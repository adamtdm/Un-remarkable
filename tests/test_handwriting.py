"""Tests for reMarkable cloud handwriting conversion, engine selection, indexing, tasks, API, and MCP."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.cloud.auth import AuthManager
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.config import Settings
from rmcompanion.index.text_indexer import TextIndexer
from rmcompanion.intelligence.handwriting import (
    HANDWRITING_DPI,
    HANDWRITING_LANGUAGES,
    EmptyHandwritingPage,
    HandwritingAuthError,
    HandwritingConverter,
    HandwritingError,
    HandwritingNetworkError,
    HandwritingServiceError,
    HandwritingUnavailableError,
    ParsedHandwritingPage,
    build_request_body,
    clean_vision_ocr_reply,
    has_writing_strokes,
    parse_jiix_text,
    parse_rm_strokes,
)
from rmcompanion.intelligence.task_extractor import TaskExtractor
from rmcompanion.mcp.server import create_mcp_server
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.web.app import create_app

FIXTURES = Path(__file__).parent / "fixtures" / "rm"


def _setup_notebook(
    db: Database,
    blobs: BlobStore,
    doc_id: str,
    page_bytes: list[bytes],
    *,
    name: str = "Field Notes",
    doc_hash: str = "h1",
    parent_id: str = "",
) -> list[str]:
    """Insert a notebook document with one or more `.rm` pages and return their blob hashes."""
    db.upsert_document({
        "id": doc_id,
        "visible_name": name,
        "type": "DocumentType",
        "parent_id": parent_id,
        "file_type": "notebook",
        "page_count": len(page_bytes),
        "doc_hash": doc_hash,
    })
    pages = []
    files = []
    digests = []
    for idx, data in enumerate(page_bytes):
        pid = f"p{idx}"
        pages.append({"page_idx": idx, "page_id": pid, "deleted": False, "redir": -1})
        if data:
            digest = hashlib.sha256(data).hexdigest()
            blobs.put(digest, data)
            files.append({"file_id": f"{doc_id}/{pid}.rm", "blob_hash": digest, "file_type": "rm", "size": len(data)})
            digests.append(digest)
        else:
            digests.append("")
    db.set_document_pages(doc_hash, pages)
    db.set_document_files(doc_hash, files)
    return digests


def _authenticate(auth: AuthManager) -> None:
    auth.tokens.device_token = "fake-device-token"
    auth.tokens.user_token = "fake-user-token"


# --- Stroke parsing & MyScript request/response format ---


def test_parse_fixture_and_build_request_body():
    rm_bytes = (FIXTURES / "Normal_A_stroke_2_layers.rm").read_bytes()
    assert has_writing_strokes(rm_bytes)

    page = parse_rm_strokes(rm_bytes)
    assert page.has_handwriting
    assert len(page.strokes) >= 1

    body = build_request_body(page, language="en_GB")
    assert body["xDPI"] == HANDWRITING_DPI == 226
    assert body["yDPI"] == 226
    assert body["contentType"] == "Text"
    assert body["width"] == page.width
    assert body["height"] == page.height
    assert body["configuration"]["lang"] == "en_GB"
    assert body["configuration"]["export"]["jiix"] == {
        "strokes": False,
        "text": {"chars": False, "words": True},
    }

    strokes = body["strokeGroups"][0]["strokes"]
    assert len(strokes) == len(page.strokes)
    assert all(len(s["x"]) == len(s["y"]) and len(s["x"]) > 1 for s in strokes)
    # v6 x coordinates are centred on 0; request body shifts them from the left edge (>= 0).
    assert all(x >= 0 for s in strokes for x in s["x"])


def test_highlighter_and_shader_excluded_from_writing_strokes():
    rm_bytes = (FIXTURES / "More_color_highlight_shader_v3.15.4.2.rm").read_bytes()
    page = parse_rm_strokes(rm_bytes)
    import io

    from rmscene import read_tree
    from rmscene import scene_items as si

    tree = read_tree(io.BytesIO(rm_bytes))
    all_lines = [item for item in tree.walk() if isinstance(item, si.Line) and len(item.points) > 1]
    assert len(all_lines) > len(page.strokes) > 0
    assert page.width == 1620
    assert page.height >= 2160


def test_empty_and_typed_only_pages_have_no_handwriting():
    typed_only = (FIXTURES / "Normal_AB.rm").read_bytes()
    assert not has_writing_strokes(typed_only)
    assert not parse_rm_strokes(typed_only).has_handwriting
    assert not parse_rm_strokes(b"").has_handwriting

    with pytest.raises(HandwritingError):
        parse_rm_strokes(b"not a remarkable file")


def test_parse_jiix_and_clean_vision_reply():
    assert parse_jiix_text(b'{"type":"Text","label":"Buy milk\\nCall Sam ","words":[]}') == "Buy milk\nCall Sam"
    assert (
        parse_jiix_text(
            b'{"type":"Raw Content","elements":[{"type":"Text","label":"One"},{"type":"Shape"},{"type":"Text","label":"Two"}]}'
        )
        == "One\nTwo"
    )
    assert parse_jiix_text(b"  Plain fallback text  ") == "Plain fallback text"
    assert clean_vision_ocr_reply("```\nBuy milk\nCall Sam\n```") == "Buy milk\nCall Sam"
    assert clean_vision_ocr_reply("No handwriting on this page.") == ""
    assert any(code == "en_GB" for code, _ in HANDWRITING_LANGUAGES)


# --- HTTP mocking & error handling ---


async def test_cloud_conversion_http_request_and_response(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"type": "Text", "label": "Hello world\n* Buy milk", "words": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        converter = HandwritingConverter(db=db, blob_store=blobs, client=client, settings=settings)

        rm_bytes = (FIXTURES / "Lines_v2.rm").read_bytes()
        text = await converter.convert_rm_bytes(rm_bytes, language="en_GB")

    assert text == "Hello world\n* Buy milk"
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == f"{settings.rm_sync_host}/convert/v1/handwriting"
    assert req.headers["authorization"] == "Bearer fake-user-token"
    assert req.headers["accept"] == "application/vnd.myscript.jiix"
    assert req.headers["content-type"] == "application/json"
    body = json.loads(req.content)
    assert body["configuration"]["lang"] == "en_GB"
    assert len(body["strokeGroups"][0]["strokes"]) == 10


async def test_empty_page_raises_clear_exception_and_document_conversion_makes_zero_http_calls(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _setup_notebook(db, blobs, "typed-doc", [(FIXTURES / "Normal_AB.rm").read_bytes(), b""])

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"label": "unexpected"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        converter = HandwritingConverter(db=db, blob_store=blobs, client=client, settings=settings)
        with pytest.raises(EmptyHandwritingPage):
            await converter.convert_parsed_page(ParsedHandwritingPage())
        with pytest.raises(EmptyHandwritingPage):
            await converter.convert_rm_bytes((FIXTURES / "Normal_AB.rm").read_bytes())

        pages, engine = await converter.convert_document("typed-doc")
        assert engine == "remarkable"
        assert pages == [{"page_idx": 0, "text": ""}, {"page_idx": 1, "text": ""}]

    assert not called


async def test_error_handling_network_auth_and_http_errors(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    rm_bytes = (FIXTURES / "Lines_v2.rm").read_bytes()

    # 1. Unauthenticated -> HandwritingAuthError
    unauth = AuthManager(settings=settings)
    client_unauth = RMCloudClient(auth=unauth, settings=settings)
    conv_unauth = HandwritingConverter(db=db, blob_store=blobs, client=client_unauth, settings=settings)
    with pytest.raises(HandwritingAuthError):
        await conv_unauth.convert_rm_bytes(rm_bytes)

    # 2. Network error -> HandwritingNetworkError
    auth = AuthManager(settings=settings)
    _authenticate(auth)

    def fail_network(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_network)) as http_client:
        conv_net = HandwritingConverter(
            db=db, blob_store=blobs, client=RMCloudClient(auth=auth, settings=settings, http_client=http_client), settings=settings
        )
        with pytest.raises(HandwritingNetworkError):
            await conv_net.convert_rm_bytes(rm_bytes)

    # 3. 5xx -> HandwritingServiceError
    def fail_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_500)) as http_client:
        cloud_500 = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        conv_500 = HandwritingConverter(db=db, blob_store=blobs, client=cloud_500, settings=settings)
        with (
            patch("rmcompanion.cloud.client.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(HandwritingServiceError) as exc_info,
        ):
            await conv_500.convert_rm_bytes(rm_bytes)
        assert exc_info.value.status_code == 502

    # 4. 400 -> HandwritingServiceError with 400
    def fail_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="unsupported language")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_400)) as http_client:
        cloud_400 = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        conv_400 = HandwritingConverter(db=db, blob_store=blobs, client=cloud_400, settings=settings)
        with pytest.raises(HandwritingServiceError) as exc_info:
            await conv_400.convert_rm_bytes(rm_bytes, language="xx_XX")
        assert exc_info.value.status_code == 400

    # 5. Demo mode -> HandwritingUnavailableError
    conv_demo = HandwritingConverter(
        db=db, blob_store=blobs, client=client_unauth, settings=settings, demo_mode_fn=lambda: True
    )
    with pytest.raises(HandwritingUnavailableError):
        await conv_demo.convert_rm_bytes(rm_bytes)


# --- Engine selection, search indexing, task extraction & only-changed-pages ---


async def test_default_remarkable_engine_indexes_search_and_extracts_tasks_only_on_changed_pages(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)
    exporter = Exporter(db=db, blob_store=blobs, settings=settings)

    ink_v1 = (FIXTURES / "Lines_v2.rm").read_bytes()
    ink_v2 = (FIXTURES / "Lines_v2_updated.rm").read_bytes()
    typed_only = (FIXTURES / "Normal_AB.rm").read_bytes()
    _setup_notebook(db, blobs, "nb1", [ink_v1, typed_only, ink_v1], name="Sprint Notes", doc_hash="h1")

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"type": "Text", "label": "Quarterly roadmap\n* Ship handwriting sync"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        converter = HandwritingConverter(db=db, blob_store=blobs, client=client, exporter=exporter, settings=settings)
        indexer = TextIndexer(db=db, blob_store=blobs, handwriting_converter=converter)
        extractor = TaskExtractor(
            db=db, blob_store=blobs, exporter=exporter, vision_provider=None, handwriting_converter=converter
        )

        # Only page 0 changed -> page 2 must NOT be OCR'd
        await indexer.index_handwriting("nb1", page_idxs=[0])
        assert calls == 1

        # Search finds the converted handwriting
        hits = db.search("roadmap")
        assert any(h["doc_id"] == "nb1" and h["page_idx"] == 0 and h["source"] == "handwriting_ocr" for h in hits)

        # Task extractor scans page 0 -> reuses the cached conversion (zero extra HTTP calls!)
        tasks = await extractor.scan_document_for_tasks("nb1", page_idxs=[0])
        assert calls == 1
        assert [t["clean_text"] for t in tasks] == ["Ship handwriting sync"]

        # Running again on unchanged page 0 costs zero calls
        await indexer.index_handwriting("nb1", page_idxs=[0])
        await extractor.scan_document_for_tasks("nb1", page_idxs=[0])
        assert calls == 1

        # Now page 0 changes (.rm hash changes to ink_v2); only page 0 is re-converted
        _setup_notebook(db, blobs, "nb1", [ink_v2, typed_only, ink_v1], name="Sprint Notes", doc_hash="h2")
        await indexer.index_handwriting("nb1", page_idxs=[0])
        assert calls == 2

        # Erasing all ink on page 0 and re-indexing purges stale handwriting from search_index
        _setup_notebook(db, blobs, "nb1", [typed_only, typed_only, typed_only], name="Sprint Notes", doc_hash="h3")
        indexer.index_document("nb1", "h3")
        assert not db.search("roadmap")


async def test_index_text_ignores_stale_digest_when_page_changed_mid_conversion(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)
    client = RMCloudClient(auth=auth, settings=settings)
    converter = HandwritingConverter(db=db, blob_store=blobs, client=client, settings=settings)

    _setup_notebook(db, blobs, "nb-race", [(FIXTURES / "Lines_v2.rm").read_bytes()], doc_hash="h1")
    converter.index_text("nb-race", 0, "stale-hash", "Stale ghost phrase")
    assert not db.search("ghost")


async def test_engine_selection_switches_between_remarkable_and_vision(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)
    exporter = Exporter(db=db, blob_store=blobs, settings=settings)
    _setup_notebook(db, blobs, "nb-switch", [(FIXTURES / "Lines_v2.rm").read_bytes()])

    cloud_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cloud_calls
        cloud_calls += 1
        return httpx.Response(200, json={"type": "Text", "label": "* Cloud task"})

    class FakeVision:
        def __init__(self) -> None:
            self.calls = 0

        async def analyze_image(self, image_bytes, prompt, system_prompt="", timeout=45.0) -> str:
            self.calls += 1
            if "JSON" in prompt:
                return '[{"text": "Vision task", "marker": "star", "status": "open"}]'
            return "Vision transcribed text"

    fake_vision = FakeVision()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        converter = HandwritingConverter(db=db, blob_store=blobs, client=client, exporter=exporter, settings=settings)
        extractor = TaskExtractor(
            db=db, blob_store=blobs, exporter=exporter, vision_provider=fake_vision, handwriting_converter=converter
        )

        # Default engine is remarkable (even when a VisionProvider is configured)
        pages, engine = await converter.convert_document("nb-switch", 0)
        assert engine == "remarkable"
        assert pages == [{"page_idx": 0, "text": "* Cloud task"}]
        assert cloud_calls == 1
        assert fake_vision.calls == 0

        # Switch setting to Vision AI
        db.set_state("vision_settings", json.dumps({
            "provider": "gemini",
            "api_key": "fake-key",
            "model": "gemini-flash-lite-latest",
            "handwriting_engine": "vision",
        }))
        with patch("rmcompanion.intelligence.handwriting.get_vision_provider", return_value=fake_vision):
            v_pages, v_engine = await converter.convert_document("nb-switch", 0)
            assert v_engine == "vision"
            assert v_pages == [{"page_idx": 0, "text": "Vision transcribed text"}]
            assert fake_vision.calls == 1
            assert cloud_calls == 1

        # TaskExtractor also switches to Vision AI
        tasks = await extractor.scan_document_for_tasks("nb-switch")
        assert any(t["clean_text"] == "Vision task" for t in tasks)
        assert fake_vision.calls == 2
        assert cloud_calls == 1


async def test_sync_indexer_and_task_extractor_never_crash_on_network_failure(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)
    exporter = Exporter(db=db, blob_store=blobs, settings=settings)
    _setup_notebook(db, blobs, "nb-err", [(FIXTURES / "Lines_v2.rm").read_bytes()])

    def fail_net(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no internet", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_net)) as http_client:
        client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
        converter = HandwritingConverter(db=db, blob_store=blobs, client=client, exporter=exporter, settings=settings)
        indexer = TextIndexer(db=db, blob_store=blobs, handwriting_converter=converter)
        extractor = TaskExtractor(db=db, blob_store=blobs, exporter=exporter, handwriting_converter=converter)

        # Neither call raises
        await indexer.index_changed_pages({"nb-err": [0]})
        assert await extractor.scan_document_for_tasks("nb-err", page_idxs=[0]) == []


# --- REST API & capabilities ---


def test_capabilities_includes_handwriting_and_routes_work(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    assert "handwriting" in CAPABILITIES

    _authenticate(app.state.auth)
    _setup_notebook(
        app.state.db,
        app.state.blob_store,
        "doc-hw",
        [(FIXTURES / "Lines_v2.rm").read_bytes(), (FIXTURES / "Normal_AB.rm").read_bytes()],
        name="Daily Scratchpad",
    )
    _setup_notebook(
        app.state.db,
        app.state.blob_store,
        "doc-trash",
        [(FIXTURES / "Lines_v2.rm").read_bytes()],
        name="Trashed Pad",
        doc_hash="h-trash",
        parent_id="trash",
    )

    with TestClient(app) as client:
        # Settings default to remarkable engine
        s = client.get("/api/settings/vision").json()
        assert s["handwriting_engine"] == "remarkable"
        assert s["handwriting_language"] == "en_US"
        assert any(lang["code"] == "en_GB" for lang in s["handwriting_languages"])

        # Saving vision settings updates handwriting_engine & handwriting_language
        upd = client.post("/api/settings/vision", json={
            "provider": "gemini",
            "model": "gemini-flash-lite-latest",
            "handwriting_engine": "remarkable",
            "handwriting_language": "en_GB",
        })
        assert upd.status_code == 200
        assert upd.json()["handwriting_engine"] == "remarkable"
        assert upd.json()["handwriting_language"] == "en_GB"

        # Invalid engine or unsupported language returns 400
        assert client.post("/api/settings/vision", json={"handwriting_engine": "bogus"}).status_code == 400
        assert client.post("/api/settings/vision", json={"handwriting_language": "xx_XX"}).status_code == 400
        assert client.post("/api/documents/doc-hw/pages/0/handwriting", json={"language": "xx_XX"}).status_code == 400

        # Single page conversion
        with patch.object(
            app.state.client,
            "convert_handwriting",
            new=AsyncMock(return_value=b'{"type":"Text","label":"Converted page 1"}'),
        ) as mock_conv:
            res = client.post("/api/documents/doc-hw/pages/0/handwriting", json={"language": "en_GB"})
            assert res.status_code == 200
            assert res.json() == {"text": "Converted page 1", "engine": "remarkable"}
            assert mock_conv.await_count == 1
            sent_payload = mock_conv.await_args.args[0]
            assert sent_payload["configuration"]["lang"] == "en_GB"

            # Whole notebook (?all=1): page 0 hits cache, page 1 has no ink -> 0 extra calls!
            res_all = client.post("/api/documents/doc-hw/pages/0/handwriting?all=1", json={"language": "en_GB"})
            assert res_all.status_code == 200
            assert res_all.json() == {
                "pages": [
                    {"page_idx": 0, "text": "Converted page 1"},
                    {"page_idx": 1, "text": ""},
                ]
            }
            assert mock_conv.await_count == 1

        # 404 on unknown doc, trashed doc, & out-of-range page
        assert client.post("/api/documents/no-such-doc/pages/0/handwriting").status_code == 404
        assert client.post("/api/documents/doc-trash/pages/0/handwriting").status_code == 404
        assert client.post("/api/documents/doc-hw/pages/99/handwriting").status_code == 404

        # 503 when network fails
        with patch.object(
            app.state.client,
            "convert_handwriting",
            new=AsyncMock(side_effect=httpx.ConnectError("offline")),
        ):
            res_err = client.post("/api/documents/doc-hw/pages/0/handwriting", json={"language": "de_DE"})
            assert res_err.status_code == 503
            assert "detail" in res_err.json()

        # 403 when document is excluded from search and OCR
        app.state.db.set_exclude_from_search("doc-hw", True)
        assert client.post("/api/documents/doc-hw/pages/0/handwriting").status_code == 403


# --- MCP convert_handwriting tool ---


async def test_mcp_convert_handwriting_tool(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    _authenticate(auth)
    client = RMCloudClient(auth=auth, settings=settings)
    exporter = Exporter(db=db, blob_store=blobs, settings=settings)
    converter = HandwritingConverter(db=db, blob_store=blobs, client=client, exporter=exporter, settings=settings)

    _setup_notebook(
        db,
        blobs,
        "mcp-nb",
        [(FIXTURES / "Lines_v2.rm").read_bytes(), (FIXTURES / "Normal_A_stroke_2_layers.rm").read_bytes()],
        name="Meeting Pad",
    )

    server = create_mcp_server(
        db=db, blob_store=blobs, exporter=exporter, handwriting_converter=converter, settings=settings
    )
    tool_fn = server._tool_manager._tools["convert_handwriting"].fn

    with patch.object(
        client,
        "convert_handwriting",
        new=AsyncMock(side_effect=[
            b'{"type":"Text","label":"Page one notes"}',
            b'{"type":"Text","label":"Page two notes"}',
        ]),
    ):
        single = await tool_fn(doc_id="mcp-nb", page_idx=0)
        assert single == {
            "doc_id": "mcp-nb",
            "name": "Meeting Pad",
            "page_idx": 0,
            "text": "Page one notes",
            "engine": "remarkable",
        }

        whole = await tool_fn(doc_id="mcp-nb", all_pages=True)
        assert whole["doc_id"] == "mcp-nb"
        assert whole["engine"] == "remarkable"
        assert whole["pages"] == [
            {"page_idx": 0, "text": "Page one notes"},
            {"page_idx": 1, "text": "Page two notes"},
        ]
        assert "## Page 1\nPage one notes" in whole["text"]
        assert "## Page 2\nPage two notes" in whole["text"]

    # Excluded doc raises ValueError
    db.set_exclude_from_search("mcp-nb", True)
    with pytest.raises(ValueError, match="excluded from AI access"):
        await tool_fn(doc_id="mcp-nb", page_idx=0)
