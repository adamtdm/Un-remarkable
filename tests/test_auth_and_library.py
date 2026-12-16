"""Tests for Companion API v1 auth, status capabilities, and library rename/pin/trash/restore."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import rmcompanion
from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.cloud.auth import AuthManager, AuthTokens
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.config import Settings
from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.web.app import create_app

# ---------------------------------------------------------------------------
# Status contract & capabilities
# ---------------------------------------------------------------------------


def test_status_contract_and_capabilities(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        res = client.get("/api/status")
        assert res.status_code == 200
        data = res.json()
        assert data["contract"] == 1
        assert data["app"] == "container"
        assert data["version"] == rmcompanion.__version__
        assert data["auth_required"] is False
        assert data["engine"] is True
        assert data["capabilities"] == CAPABILITIES
        assert set(data["capabilities"]) >= {"search", "tasks", "highlights", "converter"}
        assert "sync" in data
        assert "demo_mode" in data


# ---------------------------------------------------------------------------
# Optional API token authentication (env, DB settings, cookie, MCP)
# ---------------------------------------------------------------------------


def test_auth_open_when_no_token_configured(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/documents").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/manifest.json").status_code == 200
        assert client.get("/sw.js").status_code == 200


def test_auth_enforced_with_env_token_header_cookie_and_mcp(tmp_path, monkeypatch):
    token = "super-secret-env-token-123"
    monkeypatch.setenv("RMC_API_TOKEN", token)
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)

    with TestClient(app) as client:
        # /api/status and static assets remain open
        status_res = client.get("/api/status")
        assert status_res.status_code == 200
        assert status_res.json()["auth_required"] is True

        for static_path in ("/", "/manifest.json", "/sw.js", "/icon.svg"):
            assert client.get(static_path).status_code == 200

        # Missing or wrong token on /api/* -> 401 {"detail": "token required"}
        missing = client.get("/api/documents")
        assert missing.status_code == 401
        assert missing.json() == {"detail": "token required"}

        wrong = client.get("/api/documents", headers={"Authorization": "Bearer wrong-token"})
        assert wrong.status_code == 401
        assert wrong.json() == {"detail": "token required"}

        # Valid Bearer header -> 200
        ok_header = client.get("/api/documents", headers={"Authorization": f"Bearer {token}"})
        assert ok_header.status_code == 200

        # /mcp over HTTP requires the same auth
        mcp_no_auth = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert mcp_no_auth.status_code == 401
        assert mcp_no_auth.json() == {"detail": "token required"}

        mcp_wrong = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer nope"},
        )
        assert mcp_wrong.status_code == 401

        mcp_with_header = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert mcp_with_header.status_code != 401

        # POST /api/auth/session rejects wrong token
        bad_login = client.post("/api/auth/session", json={"token": "bad"})
        assert bad_login.status_code == 401
        assert bad_login.json() == {"detail": "token required"}

        # POST /api/auth/session sets HttpOnly SameSite=Strict cookie (no Secure on HTTP)
        login = client.post("/api/auth/session", json={"token": token})
        assert login.status_code == 200
        set_cookie = login.headers.get("set-cookie", "")
        assert "rmc_session=" in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()
        assert "secure" not in set_cookie.lower()

        # Cookie authenticates /api/* and /mcp
        assert client.get("/api/documents").status_code == 200
        mcp_with_cookie = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert mcp_with_cookie.status_code != 401

        # Env-managed token cannot be overwritten or cleared via Settings
        sec = client.get("/api/settings/security").json()
        assert sec == {"auth_required": True, "source": "environment"}
        assert client.post("/api/settings/security/token").status_code == 409
        assert client.delete("/api/settings/security/token").status_code == 409

        # DELETE /api/auth/session clears cookie
        logout = client.delete("/api/auth/session")
        assert logout.status_code == 200
        assert client.get("/api/documents").status_code == 401

        assert client.delete("/api/auth/session").status_code == 401
        assert client.post("/mcp").status_code == 401
        assert client.post("/api/status").status_code == 401

    # Direct https:// scheme also sets Secure flag on session cookie
    https_app = create_app(settings=settings)
    with TestClient(https_app, base_url="https://testserver") as https_client:
        direct_https = https_client.post("/api/auth/session", json={"token": token})
        assert direct_https.status_code == 200
        assert "secure" in direct_https.headers.get("set-cookie", "").lower()


def test_auth_token_generated_and_cleared_in_settings_db(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)

    with TestClient(app) as browser_client:
        assert browser_client.get("/api/settings/security").json() == {
            "auth_required": False,
            "source": "none",
        }

        gen = browser_client.post("/api/settings/security/token")
        assert gen.status_code == 200
        body = gen.json()
        token = body["token"]
        # 32 random bytes, URL-safe base64
        padded = token + "=" * (-len(token) % 4)
        assert len(base64.urlsafe_b64decode(padded)) == 32
        assert body["auth_required"] is True
        assert body["source"] == "database"

        # Current browser stays authenticated via session cookie set on generation
        assert browser_client.get("/api/documents").status_code == 200
        assert browser_client.get("/api/status").json()["auth_required"] is True

        # A fresh client (no cookie) against the same app gets 401, and 200 with Bearer token
        other_client = TestClient(app)
        assert other_client.get("/api/documents").status_code == 401
        assert other_client.get(
            "/api/documents", headers={"Authorization": f"Bearer {token}"}
        ).status_code == 200

        # Switching to the sample library must never drop the installation's access control.
        assert browser_client.post("/api/demo", json={"enabled": True}).status_code == 200
        assert other_client.get("/api/status").json()["auth_required"] is True
        assert other_client.post("/api/demo", json={"enabled": False}).status_code == 401
        assert browser_client.post("/api/demo", json={"enabled": False}).status_code == 200

        old_session = browser_client.cookies["rmc_session"]
        assert token != old_session
        assert browser_client.post("/api/settings/security/token").status_code == 200
        assert other_client.get("/api/documents", headers={"Cookie": f"rmc_session={old_session}"}).status_code == 401
        assert other_client.get("/api/documents", headers={"Authorization": f"Bearer {token}"}).status_code == 401

        # Clearing token re-opens access
        cleared = browser_client.delete("/api/settings/security/token")
        assert cleared.status_code == 200
        assert cleared.json() == {"ok": True, "auth_required": False, "source": "none"}
        assert browser_client.get("/api/status").json()["auth_required"] is False

        assert other_client.get("/api/documents").status_code == 200


def test_auth_token_is_cached_and_invalidated_immediately_on_change(tmp_path):
    from unittest.mock import patch

    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)

    orig_get_state = Database.get_state
    api_token_reads = 0

    def counting_get_state(self, key: str, default: str = "") -> str:
        nonlocal api_token_reads
        if key == "api_token":
            api_token_reads += 1
        return orig_get_state(self, key, default)

    with patch.object(Database, "get_state", autospec=True, side_effect=counting_get_state), TestClient(app) as browser_client:
        # First request warms the cache (1 SQLite read); repeated requests reuse the in-memory cache.
        assert browser_client.get("/api/documents").status_code == 200
        assert browser_client.get("/api/documents").status_code == 200
        assert browser_client.get("/api/status").status_code == 200
        assert api_token_reads == 1

        # Generating a token updates the cache immediately without re-querying SQLite
        first_token = browser_client.post("/api/settings/security/token").json()["token"]
        assert api_token_reads == 1

        api_client = TestClient(app)
        assert api_client.get("/api/documents", headers={"Authorization": f"Bearer {first_token}"}).status_code == 200
        assert api_token_reads == 1

        # Rotating the token invalidates the old token immediately
        second_token = browser_client.post("/api/settings/security/token").json()["token"]
        assert second_token != first_token
        assert api_client.get("/api/documents", headers={"Authorization": f"Bearer {first_token}"}).status_code == 401
        assert api_client.get("/api/documents", headers={"Authorization": f"Bearer {second_token}"}).status_code == 200
        assert api_token_reads == 1

        # Env-var override takes effect immediately without SQLite reads
        settings.api_token = "env-override-secret"
        assert api_client.get("/api/documents", headers={"Authorization": f"Bearer {second_token}"}).status_code == 401
        assert api_client.get("/api/documents", headers={"Authorization": "Bearer env-override-secret"}).status_code == 200
        assert api_token_reads == 1


# ---------------------------------------------------------------------------
# Library routes: PATCH (rename / pin) and Trash + Restore
# ---------------------------------------------------------------------------


def test_patch_document_rename_and_pin_spawns_cloud_push(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)

    engine = app.state.sync_engine
    engine.update_remote_metadata = AsyncMock()
    engine.spawn = lambda coro: coro.close()

    with TestClient(app) as client:
        created = client.post("/api/documents/new", json={"title": "Draft", "initial_text": "Hello"}).json()
        doc_id = created["id"]

        # Validation errors
        assert client.patch(f"/api/documents/{doc_id}", json={}).status_code == 400
        assert client.patch(f"/api/documents/{doc_id}", json={"name": "   "}).status_code == 400
        assert client.patch("/api/documents/does-not-exist", json={"name": "X"}).status_code == 404

        invalid = client.patch(f"/api/documents/{doc_id}", json={"pinned": "yes"})
        assert invalid.status_code == 422
        assert isinstance(invalid.json()["detail"], str)

        # Rename
        r1 = client.patch(f"/api/documents/{doc_id}", json={"name": "Final Spec"})
        assert r1.status_code == 200
        assert r1.json()["visible_name"] == "Final Spec"
        assert client.get(f"/api/documents/{doc_id}").json()["visible_name"] == "Final Spec"
        engine.update_remote_metadata.assert_called_with(doc_id, {"visibleName": "Final Spec"})

        # Title search index updated
        assert any(hit["doc_id"] == doc_id for hit in client.get("/api/search?q=Final").json())

        # Pin / Favourite
        r2 = client.patch(f"/api/documents/{doc_id}", json={"pinned": True})
        assert r2.status_code == 200
        assert r2.json()["pinned"] is True
        engine.update_remote_metadata.assert_called_with(doc_id, {"pinned": True})

        favs = client.get("/api/documents?pinned=true&all=true").json()
        assert [d["id"] for d in favs] == [doc_id]

        # Local .metadata blob matches both updates
        doc = app.state.db.get_document(doc_id)
        meta_file = next(f for f in doc["files"] if f["file_id"].endswith(".metadata"))
        meta = json.loads(app.state.blob_store.get(meta_file["blob_hash"]).decode("utf-8"))
        assert meta["visibleName"] == "Final Spec"
        assert meta["pinned"] is True

        # Unpin + rename together
        r3 = client.patch(f"/api/documents/{doc_id}", json={"name": "Archived Spec", "pinned": False})
        assert r3.status_code == 200
        assert r3.json()["visible_name"] == "Archived Spec"
        assert r3.json()["pinned"] is False
        engine.update_remote_metadata.assert_called_with(doc_id, {"visibleName": "Archived Spec", "pinned": False})
        assert client.get("/api/documents?pinned=true&all=true").json() == []


def test_delete_to_trash_and_restore_previous_parent_or_root(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)

    engine = app.state.sync_engine
    engine.move_remote_document = AsyncMock()
    engine.spawn = lambda coro: coro.close()

    with TestClient(app) as client:
        folder = client.post("/api/folders", json={"name": "Projects", "parent_id": ""}).json()["folder"]
        doc = client.post(
            "/api/documents/new",
            json={"title": "Roadmap", "initial_text": "Q1 goals", "parent_id": folder["id"]},
        ).json()
        doc_id = doc["id"]

        # Restoring a non-trashed doc -> 409; missing doc -> 404
        assert client.post(f"/api/documents/{doc_id}/restore").status_code == 409
        assert client.post("/api/documents/missing-id/restore").status_code == 404

        # Delete moves doc to Trash and pushes parent="trash" to cloud
        del_res = client.delete(f"/api/documents/{doc_id}")
        assert del_res.status_code == 200
        engine.move_remote_document.assert_called_with(doc_id, "trash")

        # Doc disappears from folder and appears in Trash listing
        assert all(d["id"] != doc_id for d in client.get(f"/api/documents?parent_id={folder['id']}").json())
        trash_docs = client.get("/api/documents?parent_id=trash").json()
        assert [d["id"] for d in trash_docs] == [doc_id]

        # Restore returns doc to its previous parent folder
        res_restore = client.post(f"/api/documents/{doc_id}/restore")
        assert res_restore.status_code == 200
        assert res_restore.json()["parent_id"] == folder["id"]
        engine.move_remote_document.assert_called_with(doc_id, folder["id"])
        assert any(d["id"] == doc_id for d in client.get(f"/api/documents?parent_id={folder['id']}").json())
        assert client.get("/api/documents?parent_id=trash").json() == []

        # If previous parent folder is deleted before restore, fallback to root ""
        assert client.delete(f"/api/documents/{doc_id}").status_code == 200
        assert client.delete(f"/api/documents/{folder['id']}").status_code == 200
        res_fallback = client.post(f"/api/documents/{doc_id}/restore")
        assert res_fallback.status_code == 200
        assert res_fallback.json()["parent_id"] == ""
        engine.move_remote_document.assert_called_with(doc_id, "")
        assert any(d["id"] == doc_id for d in client.get("/api/documents?parent_id=").json())

        # Tablet-trashed doc (parent_id="trash", deleted=False, unknown previous parent) restores to root
        app.state.db.upsert_document({
            "id": "tablet-trashed-doc",
            "visible_name": "From Tablet Trash",
            "type": "DocumentType",
            "parent_id": "trash",
            "deleted": False,
            "file_type": "notebook",
            "page_count": 1,
            "doc_hash": "hash-tt",
        })
        assert any(d["id"] == "tablet-trashed-doc" for d in client.get("/api/documents?parent_id=trash").json())
        res_tt = client.post("/api/documents/tablet-trashed-doc/restore")
        assert res_tt.status_code == 200
        assert res_tt.json()["parent_id"] == ""
        engine.move_remote_document.assert_called_with("tablet-trashed-doc", "")


@pytest.mark.asyncio
async def test_update_remote_metadata_pushes_name_and_pinned_to_mock_cloud(tmp_path):
    from test_sync import MockCloudTransport

    from rmcompanion.cloud.index import compute_root_hash, format_index

    mock_cloud = MockCloudTransport()
    empty_root = format_index([], schema="4").encode("utf-8")
    mock_cloud.root_hash = compute_root_hash(empty_root)
    mock_cloud.blobs[mock_cloud.root_hash] = empty_root

    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")

    http_client = httpx.AsyncClient(transport=mock_cloud)
    client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    engine = SyncEngine(client=client, db=db, blob_store=blob_store, auth=auth, settings=settings)

    editor = NotebookEditor(db=db, blob_store=blob_store)
    nb = editor.create_notebook(title="Original Name", initial_text="Body")
    assert await engine.push_local_notebook(nb["id"])

    gen_before = mock_cloud.generation
    assert await engine.update_remote_metadata(nb["id"], {"visibleName": "Renamed Cloud", "pinned": True})
    assert mock_cloud.generation == gen_before + 1
    assert db.get_state("last_root_hash", "") != mock_cloud.root_hash

    entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    entry = next(e for e in entries if e.doc_id == nb["id"])
    files, _, _ = await client.get_doc_index(entry.hash, nb["id"])
    meta_entry = next(f for f in files if f.doc_id.endswith(".metadata"))
    meta = json.loads(mock_cloud.blobs[meta_entry.hash].decode("utf-8"))
    assert meta["visibleName"] == "Renamed Cloud"
    assert meta["pinned"] is True

    # A delete keeps the cloud entry. Pulling Trash back must not lose the previous parent.
    folder = editor.create_folder("Projects")
    assert await engine.create_remote_folder(folder["id"], "Projects")
    assert await engine.move_remote_document(nb["id"], folder["id"])
    await engine.sync_once()
    assert await engine.delete_remote_document(nb["id"])
    await engine.sync_once()
    assert db.get_document(nb["id"])["parent_id"] == "trash"
    assert db.list_documents(pinned=True) == []
    restored = editor.restore_document(nb["id"])
    assert restored["parent_id"] == folder["id"]
    assert await engine.move_remote_document(nb["id"], restored["parent_id"])
    await engine.sync_once()
    assert db.get_document(nb["id"])["parent_id"] == folder["id"]
    assert db.get_document(nb["id"])["pinned"]
    await http_client.aclose()



def test_trash_and_restore_nested_folder_keeps_contents_and_search(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    editor = app.state.notebook_editor
    folder = editor.create_folder("Archive")
    subfolder = editor.create_folder("Projects", parent_id=folder["id"])
    note = editor.create_notebook(title="Roadmap", parent_id=subfolder["id"])
    with TestClient(app) as client:
        assert client.delete(f"/api/documents/{folder['id']}").status_code == 200
        assert client.get("/api/documents?all=true").json() == []
        assert client.get("/api/folders").json() == []
        assert client.get("/api/search?q=Roadmap").json() == []
        assert [d["id"] for d in client.get("/api/documents?parent=trash").json()] == [folder["id"]]
        assert client.post(f"/api/documents/{folder['id']}/restore").status_code == 200
        assert client.get("/api/search?q=Roadmap").json()[0]["doc_id"] == note["id"]
        assert client.get(f"/api/documents?parent={subfolder['id']}").json()[0]["id"] == note["id"]
