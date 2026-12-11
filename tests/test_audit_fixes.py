"""Regression tests covering all security, sync, storage, and API audit fixes."""

from __future__ import annotations

import io
import json
import time
import zipfile
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from rmcompanion.cloud.auth import AuthManager, AuthTokens
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.cloud.index import compute_root_hash, format_index
from rmcompanion.config import Settings
from rmcompanion.delivery.rss_directory import validate_feed, validate_public_http_url
from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.tasks.sync_service import (
    GOOGLE_OAUTH_STATE_KEY,
    TASK_SYNC_CONFIG_KEY,
    TaskSyncService,
)
from rmcompanion.web.app import create_app


def test_vision_models_and_test_do_not_leak_saved_api_key(monkeypatch, tmp_path):
    """Saved API keys must never be sent to an arbitrary caller-supplied base_url or other provider."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-do-not-leak")
    monkeypatch.setenv("VISION_PROVIDER", "openai")
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    client = TestClient(app)

    # 1. GET must be rejected
    assert client.get("/api/settings/vision/models?provider=openai&base_url=https://evil.example").status_code in (404, 405)

    # 2. Invalid base_url scheme rejected
    bad_scheme = client.post(
        "/api/settings/vision/models",
        json={"provider": "openai", "base_url": "file:///etc/passwd"},
    )
    assert bad_scheme.status_code == 400

    # 3. POST with attacker base_url must NOT forward saved OpenAI key in Authorization header
    seen_headers: list[dict[str, str]] = []

    async def fake_get(self, url, headers=None, **kwargs):
        seen_headers.append(dict(headers or {}))
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))

    with patch.object(httpx.AsyncClient, "get", new=fake_get):
        res = client.post(
            "/api/settings/vision/models",
            json={"provider": "openai", "base_url": "https://evil.example", "force_refresh": True},
        )
        assert res.status_code == 200
    assert seen_headers, "Expected outbound request to be intercepted"
    assert all("sk-secret-do-not-leak" not in str(h) for h in seen_headers)
    assert all("Authorization" not in h for h in seen_headers)

    # 4. /settings/vision/test must likewise refuse to forward saved key to a different base_url
    seen_post_headers: list[dict[str, str]] = []

    async def fake_post(self, url, headers=None, **kwargs):
        seen_post_headers.append(dict(headers or {}))
        return httpx.Response(401, json={"error": "unauthorized"}, request=httpx.Request("POST", url))

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        client.post(
            "/api/settings/vision/test",
            json={"provider": "openai", "api_key": "", "base_url": "https://evil.example"},
        )
    assert all("sk-secret-do-not-leak" not in str(h) for h in seen_post_headers)


@pytest.mark.asyncio
async def test_google_oauth_state_rejects_missing_wrong_and_expired_without_token_exchange(tmp_path):
    """CSRF protection must fail before exchange_google_code is ever invoked."""
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    editor = NotebookEditor(db=db, blob_store=blob_store)
    sync_engine = SyncEngine(db=db, blob_store=blob_store, settings=settings)
    svc = TaskSyncService(db=db, editor=editor, sync_engine=sync_engine, settings=settings)

    svc.update_provider_credentials("google_tasks", client_id="cid", client_secret="csecret")
    started = svc.start_google_oauth("http://localhost:8099/api/task-sync/google/callback")
    valid_state = started["state"]

    exchange_mock = AsyncMock(
        return_value={"access_token": "tok", "refresh_token": "ref", "token_expires_at": time.time() + 3600}
    )

    with patch("rmcompanion.tasks.sync_service.exchange_google_code", exchange_mock):
        # Missing state
        with pytest.raises(ValueError, match="expired or missing"):
            await svc.complete_google_oauth(code="evil_code", state="", verify_state=True)
        # Wrong state
        with pytest.raises(ValueError, match="Invalid OAuth state"):
            await svc.complete_google_oauth(code="evil_code", state="wrong_state", verify_state=True)
        assert exchange_mock.await_count == 0

        # Expired state (>15 min old)
        db.set_state(
            GOOGLE_OAUTH_STATE_KEY,
            json.dumps({
                "state": valid_state,
                "redirect_uri": "http://localhost:8099/api/task-sync/google/callback",
                "created_at": time.time() - 1000,
            }),
        )
        with pytest.raises(ValueError, match="expired"):
            await svc.complete_google_oauth(code="evil_code", state=valid_state, verify_state=True)
        assert exchange_mock.await_count == 0

        # Fresh valid state succeeds once and cannot be replayed
        fresh = svc.start_google_oauth("http://localhost:8099/api/task-sync/google/callback")
        await svc.complete_google_oauth(code="good_code", state=fresh["state"], verify_state=True)
        assert exchange_mock.await_count == 1
        with pytest.raises(ValueError, match="expired or missing"):
            await svc.complete_google_oauth(code="good_code", state=fresh["state"], verify_state=True)


@pytest.mark.asyncio
async def test_rss_ssrf_blocks_private_hosts_and_redirects(tmp_path):
    """RSS discovery and validation must reject localhost/private IPs and unsafe redirects."""
    for unsafe in (
        "http://127.0.0.1:8099/api/status",
        "http://localhost:8099/",
        "http://192.168.1.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            await validate_public_http_url(unsafe)

    # Redirect from a public URL to loopback must be blocked before fetching loopback
    called_urls: list[str] = []

    async def fake_get(self, url, **kwargs):
        called_urls.append(str(url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8099/api/status"})

    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
        patch.object(httpx.AsyncClient, "get", new=fake_get),
    ):
        res = await validate_feed("https://example.com/feed.xml")
        assert res["valid"] is False
        assert "not allowed" in res["error"].lower()
    assert called_urls == ["https://example.com/feed.xml"]

    # API route is POST-only and rejects private URLs with 400
    app = create_app(Settings(data_dir=tmp_path))
    client = TestClient(app)
    assert client.get("/api/delivery/rss/discover?url=https://example.com").status_code in (404, 405)
    assert client.post("/api/delivery/rss/discover", json={"url": "http://127.0.0.1:8099"}).status_code == 400


@pytest.mark.asyncio
async def test_sync_mirrors_remote_deletions_and_recursive_cloud_delete(tmp_path):
    """Remote deletes remove previously synced docs locally; unpushed local docs survive."""
    from test_sync import MockCloudTransport

    cloud = MockCloudTransport()
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")
    http_client = httpx.AsyncClient(transport=cloud)
    rm_client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    engine = SyncEngine(client=rm_client, db=db, blob_store=blob_store, auth=auth, settings=settings)
    editor = NotebookEditor(db=db, blob_store=blob_store)

    # Seed empty cloud root
    empty_root = format_index([], schema="4").encode("utf-8")
    cloud.root_hash = compute_root_hash(empty_root)
    cloud.blobs[cloud.root_hash] = empty_root

    # Create folder + child notebook and push both to cloud
    folder = editor.create_folder("TempFolder")
    child = editor.create_notebook("Child Note", initial_text="SearchableSecretWord", parent_id=folder["id"])
    assert await engine.create_remote_folder(folder["id"], folder["visible_name"])
    assert await engine.push_local_notebook(child["id"])
    await engine.sync_once()

    # Also create a brand-new local-only notebook not yet pushed to cloud
    unpushed = editor.create_notebook("Local Draft", initial_text="Unpushed")

    # Delete folder + child from cloud in one call
    assert await engine.delete_remote_documents([folder["id"], child["id"]])
    # Must NOT have stamped last_root_hash so next sync pulls the deletion
    assert db.get_state("last_root_hash", "") != cloud.root_hash

    res = await engine.sync_once()
    assert res["removed_docs"] == 2
    assert db.get_document(folder["id"])["deleted"] is True
    assert db.get_document(child["id"])["deleted"] is True
    assert db.search("SearchableSecretWord") == []
    # Brand-new unpushed local doc must remain intact
    assert db.get_document(unpushed["id"])["deleted"] is False

    await http_client.aclose()


@pytest.mark.asyncio
async def test_first_boot_scheduled_sync_does_not_ocr_all_and_env_tokens_stay_rotatable(tmp_path):
    """Fresh install must not OCR every document on boot, and .env tokens must not freeze into SQLite."""
    settings = Settings(data_dir=tmp_path, todoist_api_token="env-token-v1")
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    editor = NotebookEditor(db=db, blob_store=blob_store)
    sync_engine = SyncEngine(db=db, blob_store=blob_store, settings=settings)

    fake_extractor = AsyncMock()
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=sync_engine,
        task_extractor=fake_extractor,
        settings=settings,
    )
    editor.create_notebook("Old Notes", initial_text="Old")

    # 1. Fresh boot (task_last_library_scan unset): initializes timestamp without scanning
    await svc.check_scheduled_sync()
    assert fake_extractor.scan_document_for_tasks.await_count == 0
    assert float(db.get_state("task_last_library_scan", "0")) > 0

    # 2. Explicit "0" (e.g. engine re-enabled handover) DOES scan
    db.set_state("task_last_library_scan", "0")
    await svc.check_scheduled_sync()
    assert fake_extractor.scan_document_for_tasks.await_count == 1

    # 3. Saving config never freezes env-only todoist_api_token into SQLite
    cfg = svc.get_config()
    assert cfg.providers.todoist.api_token == "env-token-v1"
    cfg.last_sync_at = time.time()
    svc.save_config(cfg)

    persisted = json.loads(db.get_state(TASK_SYNC_CONFIG_KEY, "{}"))
    assert persisted["providers"]["todoist"]["api_token"] == ""

    # Rotating env token takes effect immediately
    settings.todoist_api_token = "env-token-v2"
    assert svc.get_config().providers.todoist.api_token == "env-token-v2"


def test_search_index_clears_on_empty_and_uses_typed_text_source(tmp_path):
    """Clearing page text removes stale FTS hits, and editor updates replace TextIndexer rows."""
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    editor = NotebookEditor(db=db, blob_store=blob_store)

    nb = editor.create_notebook("Journal", initial_text="UniqueAlphaWord")
    assert len(db.search("UniqueAlphaWord")) == 1

    # Simulate TextIndexer also having indexed page 0 under "typed_text"
    db.index_content(nb["id"], 0, "typed_text", "UniqueAlphaWord")
    assert len(db.search("UniqueAlphaWord")) == 1

    # Editing page replaces old text without leaving duplicates
    editor.update_page_typed_text(nb["id"], 0, "UniqueBetaWord")
    assert db.search("UniqueAlphaWord") == []
    assert len(db.search("UniqueBetaWord")) == 1

    # Clearing page removes all hits
    editor.update_page_typed_text(nb["id"], 0, "   ")
    assert db.search("UniqueBetaWord") == []


def test_bulk_import_authenticated_avoids_local_duplicate_and_all_docs_query(tmp_path):
    """Authenticated PDF bulk import pushes once to cloud without creating a duplicate local UUID."""
    import pymupdf

    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    app.state.auth.tokens = AuthTokens(device_token="dev", user_token="user")

    # Real SyncEngine.push_document shape: a status dict, never a bare id.
    push_mock = AsyncMock(return_value={"status": "ok", "result": {"docID": "cloud-doc-uuid-123", "hash": "h"}})
    app.state.sync_engine.push_document = push_mock

    # Build a minimal valid 1-page PDF in memory
    doc = pymupdf.open()
    doc.new_page()
    pdf_bytes = doc.tobytes()
    doc.close()

    client = TestClient(app)
    resp = client.post(
        "/api/documents/bulk-import",
        files=[("files", ("sample.pdf", pdf_bytes, "application/pdf"))],
        data={"device": "none", "parent_id": "", "quality_stop": "3"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["imported_count"] == 1
    assert body["imported"][0]["id"] == "cloud-doc-uuid-123"
    assert push_mock.await_count == 1
    # No duplicate local UUID created in SQLite before cloud sync pulls the real doc
    assert app.state.db.list_documents() == []

    # Failed cloud uploads must surface as errors, not as "imported" with a dict for an id
    for failure in ({"status": "error", "error": "HTTP 500"}, {"status": "unauthenticated"}):
        app.state.sync_engine.push_document = AsyncMock(return_value=failure)
        failed = client.post(
            "/api/documents/bulk-import",
            files=[("files", ("book.epub", b"PK-not-really-an-epub", "application/epub+zip"))],
            data={"device": "none"},
        ).json()
        assert failed["imported_count"] == 0 and failed["ok"] is False
        assert failure.get("error", failure["status"]) in failed["errors"][0]["error"]
        assert app.state.db.list_documents() == []

    # Verify GET /api/documents?file_type=notebook&all=true includes nested notebooks
    f = app.state.notebook_editor.create_folder("Work")
    nested = app.state.notebook_editor.create_notebook("Nested Note", parent_id=f["id"])
    root_only = client.get("/api/documents?file_type=notebook").json()
    all_notes = client.get("/api/documents?file_type=notebook&all=true").json()
    assert all(d["id"] != nested["id"] for d in root_only)
    assert any(d["id"] == nested["id"] for d in all_notes)


def test_descendant_cycle_guard_zip_dedup_and_highlights_bad_timestamp(tmp_path):
    """Cyclic parent pointers must not infinite-loop, duplicate ZIP names must dedup, and bad last_opened must not crash."""
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db = app.state.db
    editor = app.state.notebook_editor

    # 1. Cycle guard in get_descendant_ids
    f1 = editor.create_folder("A")
    f2 = editor.create_folder("B", parent_id=f1["id"])
    db.update_document_parent(f1["id"], f2["id"])  # artificial cycle
    descendants = db.get_descendant_ids(f1["id"])
    assert f2["id"] in descendants

    # 2. ZIP export deduplicates same-title documents cleanly
    parent = editor.create_folder("ExportFolder")
    editor.create_notebook("SameName", initial_text="First", parent_id=parent["id"])
    editor.create_notebook("SameName", initial_text="Second", parent_id=parent["id"])
    client = TestClient(app)
    zresp = client.get(f"/api/documents/{parent['id']}/export/zip")
    assert zresp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
        names = zf.namelist()
        assert len(names) == len(set(names)) == 2

    # 3. /api/highlights tolerates non-numeric last_opened (needs real highlights to reach the sort)
    db.upsert_document({
        "id": "good-ts",
        "visible_name": "Newer Book",
        "type": "DocumentType",
        "parent_id": "",
        "last_modified": "0",
        "last_opened": "1730000000000",
        "last_opened_page": 0,
        "pinned": False,
        "deleted": False,
        "file_type": "pdf",
        "page_count": 1,
        "doc_hash": "good-hash",
    })
    db.upsert_document({
        "id": "bad-ts",
        "visible_name": "Book",
        "type": "DocumentType",
        "parent_id": "",
        "last_modified": "0",
        "last_opened": "not-a-number",
        "last_opened_page": 0,
        "pinned": False,
        "deleted": False,
        "file_type": "pdf",
        "page_count": 1,
        "doc_hash": "bad-hash",
    })
    with patch("rmcompanion.web.api.document_highlights", return_value=[{"page_idx": 0, "text": "hi"}]):
        hresp = client.get("/api/highlights")
    assert hresp.status_code == 200
    assert [b["doc_id"] for b in hresp.json()["books"]] == ["good-ts", "bad-ts"]


@pytest.mark.asyncio
async def test_rm_cloud_client_reuses_http_pool_and_closes(tmp_path):
    """RMCloudClient should reuse one AsyncClient across calls and close it on close()."""
    settings = Settings(data_dir=tmp_path)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")
    rm_client = RMCloudClient(auth=auth, settings=settings)

    c1 = await rm_client._get_client()
    c2 = await rm_client._get_client()
    assert c1 is c2
    assert not c1.is_closed

    await rm_client.close()
    assert c1.is_closed
    assert rm_client._owned_client is None


# ---------------------------------------------------------------------------
# Vision settings: save must not freeze env keys or carry a key to a new target
# ---------------------------------------------------------------------------


def test_vision_save_never_freezes_env_key_or_moves_key_to_new_target(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-key-v1")
    monkeypatch.setenv("VISION_PROVIDER", "openai")
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    db = app.state.db
    client = TestClient(app)

    def saved() -> dict:
        return json.loads(db.get_state("vision_settings", "{}"))

    # 1. Saving with a blank key keeps the env key as the live source, not a frozen SQLite copy
    assert client.post("/api/settings/vision", json={"provider": "openai", "model": "gpt-4o-mini"}).status_code == 200
    assert saved()["api_key"] == ""
    monkeypatch.setattr(settings, "openai_api_key", "sk-env-key-v2")
    assert client.get("/api/settings/vision").json()["api_key_source"] == "environment"
    assert client.get("/api/settings/vision").json()["api_key_masked"].endswith("y-v2")

    # 2. A DB key is kept when only the model changes (same provider + base_url)
    client.post("/api/settings/vision", json={
        "provider": "openai", "api_key": "sk-db-secret", "model": "m1", "base_url": "https://api.good.example/v1",
    })
    client.post("/api/settings/vision", json={
        "provider": "openai", "model": "m2", "base_url": "https://api.good.example/v1/",
    })
    assert saved()["api_key"] == "sk-db-secret" and saved()["model"] == "m2"

    # 3. Re-pointing base_url (or provider) without a new key drops the saved key...
    client.post("/api/settings/vision", json={"provider": "openai", "model": "m2", "base_url": "https://evil.example"})
    assert saved()["api_key"] == "" and saved()["base_url"] == "https://evil.example"

    # ...so a follow-up /test using the saved (attacker) target can't send the old DB secret.
    sent: list[str] = []

    async def fake_post(self, url, headers=None, **kwargs):
        sent.append(str(headers))
        return httpx.Response(401, json={}, request=httpx.Request("POST", url))

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        client.post("/api/settings/vision/test", json={"provider": "openai"})
    assert all("sk-db-secret" not in h for h in sent)

    # 4. Invalid base_url is rejected on save as well
    bad = client.post("/api/settings/vision", json={"provider": "openai", "base_url": "javascript:alert(1)"})
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# Cloud write paths: serialize on _sync_lock, never stamp last_root_hash, trigger()
# ---------------------------------------------------------------------------


def _mock_engine(tmp_path, content: dict | None = None):
    from unittest.mock import MagicMock

    from rmcompanion.cloud.index import Entry

    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")
    blobs = {
        "d1.metadata": json.dumps({"visibleName": "Doc", "parent": "old-parent", "type": "DocumentType"}).encode(),
        "d1.content": json.dumps(content or {"fileType": "notebook"}).encode(),
    }
    client = MagicMock()
    client.get_root = AsyncMock(return_value=("remote-root", 7, "4"))
    client.get_root_index = AsyncMock(return_value=([Entry("dochash", "0", "d1", 2, 10)], "4", b""))
    client.get_doc_index = AsyncMock(return_value=(
        [Entry("mh", "0", "d1.metadata", 0, 5), Entry("ch", "0", "d1.content", 0, 5)], "4", b"",
    ))
    client.get_blob = AsyncMock(side_effect=lambda h, filename="": blobs[filename])
    puts: dict[str, bytes] = {}

    async def put_blob(h, data, filename, content_type=None):
        assert engine._sync_lock.locked(), f"{filename} written without holding _sync_lock"
        puts[filename] = data

    client.put_blob = AsyncMock(side_effect=put_blob)
    client.update_root = AsyncMock()
    engine = SyncEngine(client=client, db=db, blob_store=BlobStore(settings=settings), auth=auth, settings=settings)
    engine.trigger = MagicMock()
    return engine, client, db, puts


_WRITE_PATHS = {
    "create_remote_folder": lambda e: e.create_remote_folder("f1", "Folder"),
    "move_remote_documents": lambda e: e.move_remote_documents([("d1", "new-parent")]),
    "delete_remote_documents": lambda e: e.delete_remote_documents(["d1"]),
    "_push_notebook": lambda e: e._push_notebook({"id": "d1", "files": []}),
    "update_remote_position": lambda e: e.update_remote_position("d1", 0),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_WRITE_PATHS))
async def test_cloud_write_paths_wait_for_sync_lock_and_never_stamp_root(tmp_path, name):
    import asyncio

    engine, client, db, _ = _mock_engine(tmp_path)
    db.set_state("last_root_hash", "previously-synced-root")

    await engine._sync_lock.acquire()
    task = asyncio.create_task(_WRITE_PATHS[name](engine))
    await asyncio.sleep(0.05)
    assert client.get_root.await_count == 0 and client.put_blob.await_count == 0, f"{name} ignored _sync_lock"
    engine._sync_lock.release()
    result = await task

    assert result if not isinstance(result, dict) else result["moved"] == ["d1"]
    client.update_root.assert_awaited_once()
    engine.trigger.assert_called_once()
    # The pushed root must be pulled by the next sync, so concurrent tablet edits are never skipped.
    assert db.get_state("last_root_hash", "") == "previously-synced-root"


@pytest.mark.asyncio
async def test_update_remote_position_maps_sorted_visible_cpages(tmp_path):
    """page_idx indexes visible cPages in idx order, regardless of JSON order or tombstones."""
    content = {
        "fileType": "notebook",
        "cPages": {"pages": [
            {"id": "p-c", "idx": {"value": "bc"}},
            {"id": "p-a", "idx": {"value": "ba"}},
            {"id": "p-del", "idx": {"value": "bb"}, "deleted": {"value": 1}},
            {"id": "p-del-int", "idx": {"value": "bb1"}, "deleted": 1},
            {"id": "p-b", "idx": {"value": "bb2"}},
        ]},
    }
    engine, _, db, puts = _mock_engine(tmp_path, content)

    assert await engine.update_remote_position("d1", 1)
    meta = json.loads(puts["d1.metadata"])
    assert meta["lastOpenedPage"] == 1
    new_content = json.loads(puts["d1.content"])
    assert new_content["cPages"]["lastOpened"]["value"] == "p-b"
    assert db.get_state("last_root_hash", "") == ""
    engine.trigger.assert_called_once()


# ---------------------------------------------------------------------------
# sync_once: callbacks outside the lock, reappearing docs come back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_pages_changed_runs_outside_sync_lock_and_reappearing_doc_is_restored(tmp_path):
    from test_sync import MockCloudTransport

    from rmcompanion.cloud.index import Entry

    cloud = MockCloudTransport()
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")
    http_client = httpx.AsyncClient(transport=cloud)
    rm_client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    lock_states: list[bool] = []

    async def on_pages_changed(changes):
        lock_states.append(engine._sync_lock.locked())
        # Pushing from the callback must not deadlock (it would if still under _sync_lock).
        assert await asyncio.wait_for(engine.delete_remote_documents(["nothing-here"]), 2)

    import asyncio

    engine = SyncEngine(client=rm_client, db=db, blob_store=blob_store, auth=auth, settings=settings,
                        on_pages_changed=on_pages_changed)

    def publish(entries: list[Entry]) -> None:
        root = format_index(entries, schema="4").encode()
        cloud.root_hash = compute_root_hash(root)
        cloud.blobs[cloud.root_hash] = root

    def make_doc(doc_id: str, page_ids: list[str]) -> Entry:
        meta = cloud.put_blob(json.dumps({"visibleName": doc_id, "type": "DocumentType", "parent": ""}).encode())
        content = json.dumps({"fileType": "notebook", "cPages": {"pages": [
            {"id": p, "idx": {"value": f"a{i}"}} for i, p in enumerate(page_ids)]}}).encode()
        files = [Entry(meta, "0", f"{doc_id}.metadata", 0, 10), Entry(cloud.put_blob(content), "0", f"{doc_id}.content", 0, 10)]
        files += [Entry(cloud.put_blob(p.encode()), "0", f"{doc_id}/{p}.rm", 0, 1) for p in page_ids]
        index = format_index(files, schema="4", doc_id=doc_id).encode()
        return Entry(cloud.put_blob(index), "0", doc_id, len(files), 10)

    keep = make_doc("keep", ["k1"])
    gone = make_doc("gone", ["g1"])
    publish([keep, gone])
    await engine.sync_once()  # first sync: no OCR callback
    assert lock_states == []

    publish([make_doc("keep", ["k1", "k2"]), gone])
    await engine.sync_once()
    assert lock_states == [False]

    # Removed remotely -> soft-deleted; restored unchanged (same docSchema hash) -> undeleted.
    publish([keep])
    assert (await engine.sync_once())["removed_docs"] == 1
    assert db.get_document("gone")["deleted"] is True
    publish([keep, gone])
    await engine.sync_once()
    assert db.get_document("gone")["deleted"] is False

    await http_client.aclose()


# ---------------------------------------------------------------------------
# Stdio MCP wiring
# ---------------------------------------------------------------------------


def test_cmd_mcp_wires_task_sync_drains_chained_bg_tasks_and_closes_client(monkeypatch, tmp_path):
    import argparse
    import asyncio

    from rmcompanion import cli

    settings = Settings(data_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    captured: dict = {}
    done: list[str] = []
    closed: list[bool] = []

    class FakeServer:
        async def run_stdio_async(self):
            engine = captured["sync_engine"]
            engine.auth.tokens = AuthTokens(device_token="dev", user_token="user")

            async def follow_up():
                await asyncio.sleep(0.01)
                done.append("sync")

            async def push():
                await asyncio.sleep(0.01)
                engine.spawn(follow_up())  # what trigger() does after a push
                done.append("push")

            engine.spawn(push())

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeServer()

    async def fake_close(self):
        closed.append(True)

    monkeypatch.setattr(cli, "create_mcp_server", fake_create)
    monkeypatch.setattr(cli.RMCloudClient, "close", fake_close)

    cli.cmd_mcp(argparse.Namespace())

    tss = captured["task_sync_service"]
    assert isinstance(tss, TaskSyncService)
    assert captured["sync_engine"].task_sync_service is tss
    assert done == ["push", "sync"], "pending cloud pushes (and the syncs they trigger) must finish before exit"
    assert closed == [True]


# ---------------------------------------------------------------------------
# Misc: converter download, OAuth state, SSRF IPv6 forms, removed settings
# ---------------------------------------------------------------------------


def test_converter_download_streams_file_with_sanitized_filename(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    out = tmp_path / "out.pdf"
    out.write_bytes(b"%PDF-1.4 fake")
    jobs = app.state.converter_engine._jobs
    jobs["j1"] = {"status": "done", "output_path": str(out), "output_filename": 'ev"il\r\nX-Injected: 1.pdf'}
    jobs["j2"] = {"status": "done", "output_path": str(out), "output_filename": "../../etc/passwd.pdf"}
    jobs["j3"] = {"status": "running", "output_path": str(out), "output_filename": "x.pdf"}
    client = TestClient(app)

    r1 = client.get("/api/converter/jobs/j1/download")
    assert r1.status_code == 200 and r1.content == b"%PDF-1.4 fake"
    assert r1.headers["content-type"] == "application/pdf"
    assert r1.headers["content-disposition"] == "attachment; filename*=utf-8''evilX-Injected%201.pdf"
    assert "x-injected" not in {k.lower() for k in r1.headers}
    assert client.get("/api/converter/jobs/j2/download").headers["content-disposition"] == 'attachment; filename="passwd.pdf"'
    assert client.get("/api/converter/jobs/j3/download").status_code == 404


@pytest.mark.asyncio
async def test_google_oauth_state_without_timestamp_is_rejected(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    svc = TaskSyncService(db=db, editor=NotebookEditor(db=db, blob_store=blob_store),
                          sync_engine=SyncEngine(db=db, blob_store=blob_store, settings=settings), settings=settings)
    svc.update_provider_credentials("google_tasks", client_id="cid", client_secret="csecret")
    exchange = AsyncMock()
    with patch("rmcompanion.tasks.sync_service.exchange_google_code", exchange):
        for created_at in (None, time.time() + 3600):  # legacy row, or a timestamp from the future
            db.set_state(GOOGLE_OAUTH_STATE_KEY, json.dumps({
                "state": "s3cret", "redirect_uri": "http://localhost/cb", "created_at": created_at,
            }))
            with pytest.raises(ValueError, match="expired"):
                await svc.complete_google_oauth(code="c", state="s3cret", verify_state=True)
    exchange.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("addr", [
    "::ffff:127.0.0.1",  # IPv4-mapped loopback
    "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254 metadata
    "::7f00:1",  # IPv4-compatible loopback
    "2002:c0a8:101::1",  # 6to4 -> 192.168.1.1
    "::1",
    "fd7a:115c:a1e0::1",  # Tailscale ULA
    "100.100.100.100",  # CGNAT / Tailscale
    "0.0.0.0",
])
async def test_rss_ssrf_blocks_ipv6_embedded_and_resolved_private_addresses(addr):
    literal = f"http://[{addr}]/feed" if ":" in addr else f"http://{addr}/feed"
    with pytest.raises(ValueError):
        await validate_public_http_url(literal)
    # Same address returned by DNS for an innocent-looking hostname (rebinding-style answer)
    family = 10 if ":" in addr else 2
    with patch("socket.getaddrinfo", return_value=[(family, 1, 6, "", (addr, 80))]), pytest.raises(ValueError):
        await validate_public_http_url("http://feeds.example.com/rss")


@pytest.mark.asyncio
async def test_rss_ssrf_rejects_host_with_any_private_answer_and_allows_public():
    mixed = [(2, 1, 6, "", ("93.184.216.34", 80)), (2, 1, 6, "", ("10.0.0.5", 80))]
    with patch("socket.getaddrinfo", return_value=mixed), pytest.raises(ValueError):
        await validate_public_http_url("http://mixed.example.com/")
    public = [(2, 1, 6, "", ("93.184.216.34", 443)), (10, 1, 6, "", ("2606:2800:220:1::1", 443, 0, 0))]
    with patch("socket.getaddrinfo", return_value=public):
        assert await validate_public_http_url("example.com/feed") == "https://example.com/feed"


def test_removed_dead_settings_stay_removed():
    for name in ("app_password", "mcp_bearer_token", "rm_connect_host"):
        assert name not in Settings.model_fields
