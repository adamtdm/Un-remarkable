"""Tests for AI text completion, Meetings API, cloud-bus pending pickup, Ask, and MCP tools."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.config import Settings
from rmcompanion.editor.notebook_editor import NotebookEditor, extract_page_typed_text
from rmcompanion.intelligence.meetings import (
    MeetingService,
    parse_pending_meeting,
)
from rmcompanion.intelligence.provider import VisionProvider, parse_json_object
from rmcompanion.intelligence.task_extractor import TaskExtractor
from rmcompanion.mcp.server import create_mcp_server
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.task_rules import MEETING_NOTES_TAG, MEETING_PENDING_TAG
from rmcompanion.tasks.sync_service import TaskSyncService
from rmcompanion.web.app import create_app


def _configure_gemini(db: Database, key: str = "AIzaTestKey123") -> None:
    db.set_state(
        "vision_settings",
        json.dumps({"provider": "gemini", "api_key": key, "model": "gemini-flash-lite-latest", "base_url": ""}),
    )


def _sample_meeting_payload(meeting_id: str = "mtg-1", **overrides):
    data = {
        "id": meeting_id,
        "title": "Roadmap Sync",
        "started_at": "2026-12-12T10:00:00+00:00",
        "ended_at": "2026-12-12T10:30:00+00:00",
        "attendees": ["Alice", "Bob"],
        "notes": "Q1 priorities\n- mobile app",
        "transcript": [
            {"speaker": "Me", "start": 0, "text": "Let's review the mobile launch."},
            {"speaker": "Them", "start": 12.5, "text": "Android ships in April; we should hire two contractors."},
            {"speaker": "Me", "start": 25, "text": "I'll send the budget to Finance by Friday."},
        ],
    }
    data.update(overrides)
    return data


def _sample_ai_notes_json() -> str:
    return json.dumps({
        "overview": "The team aligned on the Q1 mobile roadmap and contractor budget.",
        "notes": "### Q1 priorities\n- Mobile app launches in Q1, Android in April.",
        "decisions": ["Hire two contractors for Android"],
        "actions": [
            {"owner": "Me", "text": "Send the updated budget to Finance by Friday"},
            {"owner": "Them", "text": "Share the contractor shortlist"},
            {"owner": "Me", "text": "Book the April design review"},
        ],
        "questions": ["Does Q2 budget cover a third contractor?"],
    })


# ---------------------------------------------------------------------------
# 1. Text / JSON completion provider tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_complete_text_gemini_uses_header_and_falls_back_on_400():
    vp = VisionProvider(provider="gemini", api_key="secret-key", model="gemini-flash-lite-latest")
    calls = []

    async def fake_post(self, url, headers=None, json=None, **kwargs):
        calls.append((url, headers, json, kwargs))
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {"message": "JSON mode unsupported"}}, request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]},
            request=httpx.Request("POST", url),
        )

    with patch.object(httpx.AsyncClient, "post", fake_post):
        out = await vp.complete_text("hello", "system", json_mode=True)

    assert parse_json_object(out) == {"ok": True}
    assert len(calls) == 2
    assert calls[0][1]["x-goog-api-key"] == "secret-key"
    assert "params" not in calls[0][3]
    assert calls[0][2]["generationConfig"] == {"responseMimeType": "application/json"}
    assert "generationConfig" not in calls[1][2]


@pytest.mark.asyncio
async def test_provider_complete_text_openai_and_ollama_fallback():
    ollama = VisionProvider(provider="ollama", api_key="", model="llama3.2", base_url="")
    calls = []

    async def fake_post(self, url, headers=None, json=None, **kwargs):
        calls.append((url, headers, json))
        if len(calls) == 1:
            return httpx.Response(422, text="unsupported response_format", request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "```json\n{\"answer\": \"yes\"}\n```"}}]},
            request=httpx.Request("POST", url),
        )

    with patch.object(httpx.AsyncClient, "post", fake_post):
        out = await ollama.complete_text("ping", "sys", json_mode=True)

    assert parse_json_object(out) == {"answer": "yes"}
    assert calls[0][0] == "http://localhost:11434/v1/chat/completions"
    assert "Authorization" not in calls[0][1]
    assert calls[0][2]["response_format"] == {"type": "json_object"}
    assert "response_format" not in calls[1][2]
    assert calls[0][2]["messages"][1]["content"] == "ping"


# ---------------------------------------------------------------------------
# 2. Pending meeting v1 contract parser tests (good, multi-page, malformed)
# ---------------------------------------------------------------------------


def test_parse_pending_meeting_good_single_and_multipage():
    page0 = (
        "UNREMARKABLE-MEETING v1\n"
        "id: android-mtg-42\n"
        "title: Weekly Sync\n"
        "started_at: 2026-12-12T09:00:00+00:00\n"
        "ended_at: 2026-12-12T09:45:00+00:00\n"
        "attendees: Alice, Bob\n"
        "--- notes ---\n"
        "Agenda:\n"
        "- release checklist\n"
        "--- transcript ---\n"
        "[0] Me: Morning everyone.\n"
        "[14.5] Them: Release is green.\n"
    )
    page1 = "[75] Me: I'll tag v1.2 today.\n[120.25] Alice: Sounds good.\n"

    m = parse_pending_meeting([page0, page1])
    assert m.id == "android-mtg-42"
    assert m.title == "Weekly Sync"
    assert m.attendees == ["Alice", "Bob"]
    assert m.notes == "Agenda:\n- release checklist"
    assert len(m.transcript) == 4
    assert m.transcript[1].start == 14.5
    assert m.transcript[1].speaker == "Them"
    assert m.transcript[3].speaker == "Alice"
    assert m.transcript[3].text == "Sounds good."


def test_parse_pending_meeting_empty_attendees_and_notes():
    page0 = (
        "UNREMARKABLE-MEETING v1\n"
        "id: quick-1\n"
        "title: \n"
        "started_at: 2026-12-12T10:00:00Z\n"
        "ended_at: 2026-12-12T10:15:00Z\n"
        "attendees:\n"
        "--- notes ---\n"
        "--- transcript ---\n"
        "[5] Me: Solo memo.\n"
    )
    m = parse_pending_meeting([page0])
    assert m.id == "quick-1"
    assert m.title.startswith("Meeting 2026-12-12")
    assert m.attendees == []
    assert m.notes == ""
    assert len(m.transcript) == 1


@pytest.mark.parametrize(
    "pages",
    [
        [],
        ["UNREMARKABLE-MEETING v2\nid: x\ntitle: t\nstarted_at: 2026-12-12T10:00:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n"],
        ["UNREMARKABLE-MEETING v1\nid: \ntitle: t\nstarted_at: 2026-12-12T10:00:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n"],
        ["UNREMARKABLE-MEETING v1\nid: x\ntitle: t\nstarted_at: not-a-date\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n"],
        ["UNREMARKABLE-MEETING v1\nid: x\ntitle: t\nstarted_at: 2026-12-12T10:20:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n"],
        ["UNREMARKABLE-MEETING v1\nid: x\ntitle: t\nstarted_at: 2026-12-12T10:00:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\nno transcript marker\n"],
        [
            "UNREMARKABLE-MEETING v1\nid: x\ntitle: t\nstarted_at: 2026-12-12T10:00:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n[0] Me: ok\n",
            "garbage line without timestamp",
        ],
        [
            "UNREMARKABLE-MEETING v1\nid: x\ntitle: t\nstarted_at: 2026-12-12T10:00:00Z\nended_at: 2026-12-12T10:10:00Z\nattendees:\n--- notes ---\n--- transcript ---\n[abc] Me: bad timestamp\n",
        ],
    ],
)
def test_parse_pending_meeting_malformed_rejected(pages):
    with pytest.raises(ValueError):
        parse_pending_meeting(pages)


# ---------------------------------------------------------------------------
# 3. Meetings API: end-to-end, idempotency, Me-actions, engine-disabled, failure
# ---------------------------------------------------------------------------


def test_meetings_post_idempotency_me_actions_linked_doc_and_notebook(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db: Database = app.state.db
    editor: NotebookEditor = app.state.notebook_editor

    # Create a linked notebook with indexed text
    linked = editor.create_notebook("Linked Scratchpad", initial_text="Contractor rate is 900/day")

    with TestClient(app) as client:
        # Without AI provider -> 503
        res_503 = client.post("/api/meetings", json=_sample_meeting_payload("mtg-noprovider"))
        assert res_503.status_code == 503
        assert "detail" in res_503.json()

        # Configure provider and mock complete_text
        _configure_gemini(db)
        captured_prompts: list[str] = []

        async def fake_complete(self, prompt, system_prompt="", *, json_mode=False, timeout=120.0):
            captured_prompts.append(prompt)
            return _sample_ai_notes_json()

        with patch.object(VisionProvider, "complete_text", fake_complete):
            res = client.post(
                "/api/meetings",
                json=_sample_meeting_payload("mtg-1", linked_doc_id=linked["id"]),
            )
            assert res.status_code == 202
            assert res.json() == {"id": "mtg-1", "status": "processing"}

            # Re-sending the same id returns existing meeting and does NOT invoke AI again
            res_dup = client.post(
                "/api/meetings",
                json=_sample_meeting_payload("mtg-1", linked_doc_id=linked["id"]),
            )
            assert res_dup.status_code == 200
            dup_body = res_dup.json()
            assert dup_body["id"] == "mtg-1"
            assert dup_body["status"] == "done"

        assert len(captured_prompts) == 1
        assert "Contractor rate is 900/day" in captured_prompts[0]
        assert "Q1 priorities" in captured_prompts[0]

        # GET /api/meetings/{id}
        detail = client.get("/api/meetings/mtg-1")
        assert detail.status_code == 200
        m = detail.json()
        assert m["status"] == "done"
        assert m["summary"]["overview"].startswith("The team aligned")
        assert m["summary"]["decisions"] == ["Hire two contractors for Android"]
        assert len(m["summary"]["actions"]) == 3
        assert m["summary"]["questions"] == ["Does Q2 budget cover a third contractor?"]
        assert "## Summary" in m["markdown"]
        assert "## Action items" in m["markdown"]
        assert m["doc_id"]

        # Typed notebook written into "Meeting Notes" folder with un-remarkable:meeting-notes tag
        note_doc = db.get_document(m["doc_id"])
        assert note_doc is not None
        assert note_doc["visible_name"] == "Roadmap Sync"
        folder = db.get_document(note_doc["parent_id"])
        assert folder is not None and folder["visible_name"] == "Meeting Notes"
        assert any(t["tag"] == MEETING_NOTES_TAG for t in note_doc["tags"])

        # Only "Me" actions become tasks with stable IDs meeting-<id>-action-<n>
        tasks = db.list_tasks(status="open")
        task_ids = {t["id"] for t in tasks}
        assert "meeting-mtg-1-action-0" in task_ids
        assert "meeting-mtg-1-action-2" in task_ids
        assert "meeting-mtg-1-action-1" not in task_ids
        assert not any("contractor shortlist" in t["clean_text"].lower() for t in tasks)

        # GET /api/meetings returns list newest first
        res_list = client.get("/api/meetings")
        assert res_list.status_code == 200
        assert len(res_list.json()) == 1
        assert res_list.json()[0]["id"] == "mtg-1"
        assert res_list.json()[0]["doc_id"] == m["doc_id"]

        # Unknown meeting -> 404
        assert client.get("/api/meetings/does-not-exist").status_code == 404


def test_meetings_engine_disabled_writes_notes_without_creating_tasks(tmp_path):
    settings = Settings(data_dir=tmp_path, task_engine=False)
    app = create_app(settings=settings)
    db: Database = app.state.db
    _configure_gemini(db)

    with TestClient(app) as client:
        with patch.object(VisionProvider, "complete_text", new=AsyncMock(return_value=_sample_ai_notes_json())):
            res = client.post("/api/meetings", json=_sample_meeting_payload("mtg-no-engine"))
            assert res.status_code == 202

        detail = client.get("/api/meetings/mtg-no-engine").json()
        assert detail["status"] == "done"
        assert detail["doc_id"]
        assert db.list_tasks() == []


def test_meetings_failure_records_failed_status_and_error(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db: Database = app.state.db
    _configure_gemini(db)

    with TestClient(app) as client:
        with patch.object(VisionProvider, "complete_text", new=AsyncMock(side_effect=RuntimeError("boom"))):
            res = client.post("/api/meetings", json=_sample_meeting_payload("mtg-fail"))
            assert res.status_code == 202

        detail = client.get("/api/meetings/mtg-fail").json()
        assert detail["status"] == "failed"
        assert detail.get("error")
        assert not detail.get("doc_id")


def test_meetings_markdown_fallback_when_provider_ignores_json(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db: Database = app.state.db
    _configure_gemini(db)

    md_reply = (
        "## Summary\nWe agreed to ship in May.\n\n"
        "## Decisions\n- Ship in May\n\n"
        "## Action items\n- [ ] Me: Update the roadmap\n- [ ] Them: QA pass\n"
    )
    with TestClient(app) as client:
        with patch.object(VisionProvider, "complete_text", new=AsyncMock(return_value=md_reply)):
            res = client.post("/api/meetings", json=_sample_meeting_payload("mtg-md"))
            assert res.status_code == 202

        detail = client.get("/api/meetings/mtg-md").json()
        assert detail["status"] == "done"
        assert detail["summary"]["overview"] == "We agreed to ship in May."
        assert detail["summary"]["decisions"] == ["Ship in May"]
        assert [t["id"] for t in db.list_tasks()] == ["meeting-mtg-md-action-0"]


# ---------------------------------------------------------------------------
# 4. Pending-meeting cloud bus pickup (skip w/o provider, retry, same doc ID)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_meeting_pickup_skips_without_provider_then_rewrites_same_doc(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    exporter = Exporter(db=db, blob_store=blobs, settings=settings)
    extractor = TaskExtractor(db=db, blob_store=blobs, exporter=exporter)
    editor = NotebookEditor(db=db, blob_store=blobs, task_extractor=extractor)
    engine = SyncEngine(db=db, blob_store=blobs, settings=settings)
    tss = TaskSyncService(db=db, editor=editor, sync_engine=engine, task_extractor=extractor, settings=settings)
    service = MeetingService(tss)

    folder = editor.create_folder("Meeting Notes", "")
    page0 = (
        "UNREMARKABLE-MEETING v1\n"
        "id: bus-mtg-9\n"
        "title: Design Review\n"
        "started_at: 2026-12-12T11:00:00+00:00\n"
        "ended_at: 2026-12-12T11:30:00+00:00\n"
        "attendees: Sam\n"
        "--- notes ---\n"
        "Header polish\n"
        "--- transcript ---\n"
        "[0] Me: Let's review the new header.\n"
    )
    page1 = "[30] Sam: Looks great.\n[45] Me: I'll send the updated budget to Finance by Friday.\n"

    pending = editor.create_notebook(
        title="Design Review",
        parent_id=folder["id"],
        pages_content=[page0, page1],
        generated_tag=MEETING_PENDING_TAG,
    )
    pending_id = pending["id"]

    # Sync 1: no AI provider configured -> skip cleanly without failing or mutating the notebook
    await service.pick_up_pending()
    assert db.get_meeting("bus-mtg-9") is None
    doc_before = db.get_document(pending_id)
    assert any(t["tag"] == MEETING_PENDING_TAG for t in doc_before["tags"])

    # Configure AI provider and run sync 2
    _configure_gemini(db)
    call_count = 0

    async def fake_complete(self, prompt, system_prompt="", *, json_mode=False, timeout=120.0):
        nonlocal call_count
        call_count += 1
        return _sample_ai_notes_json()

    with patch.object(VisionProvider, "complete_text", fake_complete):
        await service.pick_up_pending()
        # Running again must NOT re-process
        await service.pick_up_pending()

    assert call_count == 1
    meeting = db.get_meeting("bus-mtg-9")
    assert meeting is not None
    assert meeting["status"] == "done"
    assert meeting["doc_id"] == pending_id

    # Same document ID rewritten with finished notes & swapped tag
    doc_after = db.get_document(pending_id)
    tags = {t["tag"] for t in doc_after["tags"]}
    assert MEETING_NOTES_TAG in tags
    assert MEETING_PENDING_TAG not in tags
    page0_text = extract_page_typed_text(blobs.get(next(f["blob_hash"] for f in doc_after["files"] if f["file_id"].endswith(".rm"))))
    assert "## Summary" in page0_text or "Design Review" in page0_text


# ---------------------------------------------------------------------------
# 5. Ask endpoint: 503 without provider, sources, exclusions, doc_ids
# ---------------------------------------------------------------------------


def test_ask_endpoint_503_sources_and_exclusions(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db: Database = app.state.db
    editor: NotebookEditor = app.state.notebook_editor

    pub = editor.create_notebook(
        "Architecture Notes",
        pages_content=["Intro page", "The billing service runs on port 8443 using PostgreSQL."],
    )
    secret_folder = editor.create_folder("Private", "")
    secret = editor.create_notebook(
        "Secret Billing",
        parent_id=secret_folder["id"],
        initial_text="The secret billing root password is hunter2.",
    )
    db.set_exclude_from_search(secret_folder["id"], True)

    with TestClient(app) as client:
        # 503 when no provider configured
        r503 = client.post("/api/ask", json={"question": "What port does billing use?"})
        assert r503.status_code == 503
        assert "detail" in r503.json()

        _configure_gemini(db)
        seen_prompts: list[str] = []

        async def fake_complete(self, prompt, system_prompt="", *, json_mode=False, timeout=120.0):
            seen_prompts.append(prompt)
            return json.dumps({"answer": "Billing runs on port 8443 using PostgreSQL.", "sources": [1]})

        with patch.object(VisionProvider, "complete_text", fake_complete):
            res = client.post("/api/ask", json={"question": "What port does the billing service use?"})
            assert res.status_code == 200
            body = res.json()
            assert "8443" in body["answer"]
            assert len(body["sources"]) == 1
            src = body["sources"][0]
            assert src["doc_id"] == pub["id"]
            assert src["title"] == "Architecture Notes"
            assert src["page_idx"] == 1
            assert "8443" in src["snippet"]

            # Excluded folder & doc must NEVER appear in prompts or sources, even if requested via doc_ids
            assert "hunter2" not in seen_prompts[0]
            res_excl = client.post(
                "/api/ask",
                json={"question": "What is the billing password?", "doc_ids": [secret["id"]]},
            )
            assert res_excl.status_code == 200
            assert res_excl.json()["sources"] == []
            assert len(seen_prompts) == 1  # provider not even called when nothing searchable matches


# ---------------------------------------------------------------------------
# 6. Capabilities registry, MCP tools, and Web UI wiring
# ---------------------------------------------------------------------------


def test_capabilities_status_and_ui_elements(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        status = client.get("/api/status").json()
        assert "meetings" in status["capabilities"]
        assert "ask" in status["capabilities"]
        assert "meetings" in CAPABILITIES and "ask" in CAPABILITIES

        html = client.get("/").text
        for dom_id in ("btn-ask-toggle", "ask-modal", "ask-form", "ask-input", "ask-sources", "btn-meetings-toggle", "meetings-modal"):
            assert f'id="{dom_id}"' in html


@pytest.mark.asyncio
async def test_mcp_ask_and_meeting_tools(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    editor = NotebookEditor(db=db, blob_store=blobs)
    editor.create_notebook("Project Atlas", initial_text="Project Atlas launches on 15 January.")

    db.claim_meeting(_sample_meeting_payload("mcp-m1"))
    db.finish_meeting(
        "mcp-m1",
        summary={"overview": "Aligned on launch.", "decisions": [], "actions": [], "questions": []},
        markdown="## Summary\nAligned on launch.",
        doc_id="doc-123",
    )

    server = create_mcp_server(db=db, blob_store=blobs, notebook_editor=editor, settings=settings)
    tools = server._tool_manager._tools
    assert {"ask_notes", "list_meetings", "get_meeting"} <= set(tools.keys())

    # ask_notes without provider raises ValueError
    with pytest.raises(ValueError, match="No AI provider"):
        await tools["ask_notes"].fn(question="When does Project Atlas launch?")

    # ask_notes with provider
    _configure_gemini(db)
    with patch.object(
        VisionProvider,
        "complete_text",
        new=AsyncMock(return_value=json.dumps({"answer": "15 January.", "sources": [1]})),
    ):
        qa = await tools["ask_notes"].fn(question="When does Project Atlas launch?")
    assert qa["answer"] == "15 January."
    assert len(qa["sources"]) == 1
    assert qa["sources"][0]["name"] == "Project Atlas"

    # list_meetings & get_meeting
    listed = tools["list_meetings"].fn(limit=10)
    assert len(listed) == 1
    assert listed[0]["meeting_id"] == "mcp-m1"
    assert listed[0]["has_ai_notes"] is True
    assert listed[0]["duration_seconds"] == 1800

    got = tools["get_meeting"].fn(meeting_id="mcp-m1")
    assert got["title"] == "Roadmap Sync"
    assert "Aligned on launch." in got["ai_notes"]
    assert "[00:00] Me:" in got["transcript"]

    with pytest.raises(ValueError, match="No such meeting"):
        tools["get_meeting"].fn(meeting_id="missing")


@pytest.mark.asyncio
async def test_sync_once_runs_pending_pickup_even_on_unchanged_root(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blobs = BlobStore(settings=settings)
    engine = SyncEngine(db=db, blob_store=blobs, settings=settings)
    engine.auth.tokens.device_token = "dev"
    engine.auth.tokens.user_token = "usr"
    db.set_state("last_root_hash", "same-root")

    ran = 0

    async def on_complete() -> None:
        nonlocal ran
        ran += 1

    engine.on_sync_complete = on_complete
    engine.client.get_root = AsyncMock(return_value=("same-root", 5, "4"))

    res = await engine.sync_once()
    assert res["changed"] is False
    assert ran == 1


def test_meetings_list_ordered_newest_first(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db: Database = app.state.db
    db.claim_meeting(_sample_meeting_payload("old-m", started_at="2026-12-10T09:00:00+00:00", ended_at="2026-12-10T09:30:00+00:00"))
    db.claim_meeting(_sample_meeting_payload("new-m", started_at="2026-12-12T15:00:00+00:00", ended_at="2026-12-12T15:30:00+00:00"))
    with TestClient(app) as client:
        rows = client.get("/api/meetings").json()
        assert [r["id"] for r in rows] == ["new-m", "old-m"]

