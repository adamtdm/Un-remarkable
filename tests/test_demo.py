"""Tests for reversible, isolated Demo Mode."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from rmcompanion.config import Settings
from rmcompanion.web.app import create_app


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        sync_interval_seconds=3600,
    )


def _seed_real_item(app) -> tuple[str, str]:
    """Insert a real document, blob, and task into the real workspace."""
    db = app.state.db
    blobs = app.state.blob_store

    payload = b"real user secret blob bytes"
    blob_hash = hashlib.sha256(payload).hexdigest()
    blobs.put(blob_hash, payload)

    doc_id = "real-user-doc-1"
    db.upsert_document(
        {
            "id": doc_id,
            "visible_name": "My Private Real Notebook",
            "type": "DocumentType",
            "parent_id": "",
            "file_type": "notebook",
            "page_count": 1,
            "doc_hash": "real-doc-hash-1",
        }
    )
    db.upsert_task(
        {
            "id": "real-task-1",
            "doc_id": doc_id,
            "page_idx": 0,
            "raw_text": "* Real private task",
            "clean_text": "Real private task",
            "status": "open",
            "fingerprint": "real-fp-1",
        }
    )
    return doc_id, blob_hash


def test_demo_mode_populates_app_and_is_fully_reversible(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    real_doc_id, real_blob_hash = _seed_real_item(app)

    client = TestClient(app)

    # 1. Initially off; real library visible
    st = client.get("/api/demo").json()
    assert st["enabled"] is False
    docs_before = client.get("/api/documents").json()
    assert [d["id"] for d in docs_before] == [real_doc_id]

    # 2. Enable Demo Mode
    res = client.post("/api/demo", json={"enabled": True})
    assert res.status_code == 200
    body = res.json()
    assert body["enabled"] is True
    assert body["stats"]["folders"] >= 6
    assert body["stats"]["documents"] >= 10
    assert body["stats"]["notebooks"] >= 6
    assert body["stats"]["pdfs"] >= 2
    assert body["stats"]["epubs"] >= 3
    assert body["stats"]["tasks"] >= 10

    # Status reports demo_mode=True and authenticated=True (no auth wall)
    status_data = client.get("/api/status").json()
    assert status_data["demo_mode"] is True
    assert status_data["sync"]["demo_mode"] is True
    assert status_data["sync"]["is_authenticated"] is True

    # Real doc is completely hidden while in Demo Mode
    demo_docs = client.get("/api/documents").json()
    demo_ids = {d["id"] for d in demo_docs}
    assert real_doc_id not in demo_ids
    assert "demo-nb-tasks" in demo_ids

    # Folders tree includes nested folder
    folders = client.get("/api/folders").json()
    folder_paths = {f["path"] for f in folders}
    assert "Books" in folder_paths
    assert "Work / Architecture" in folder_paths

    # Continue Reading shelf is populated
    cr = client.get("/api/documents/continue-reading").json()
    assert len(cr["documents"]) >= 3

    # Tasks (open & completed) are populated and exclude real task
    demo_tasks = client.get("/api/tasks").json()
    task_ids = {t["id"] for t in demo_tasks}
    assert "real-task-1" not in task_ids
    assert any(t["status"] == "open" for t in demo_tasks)
    assert any(t["status"] == "completed" for t in demo_tasks)
    assert any(t["external_provider"] == "todoist" for t in demo_tasks)

    # Highlights across books are populated
    hl = client.get("/api/highlights").json()
    assert len(hl["books"]) >= 4
    total_hl = sum(len(b["highlights"]) for b in hl["books"])
    assert total_hl >= 7

    # TOC works for demo EPUB
    toc = client.get("/api/documents/demo-epub-paper-ink/toc").json()
    assert len(toc["toc"]) >= 3

    # Thumbnail renders valid PNG bytes
    thumb = client.get("/api/documents/demo-epub-paper-ink/thumbnail")
    assert thumb.status_code == 200
    assert thumb.content.startswith(b"\x89PNG")

    # Tall scrolled notebook page renders expanded SVG height > 2160
    tall_svg = client.get("/api/documents/demo-nb-quick-sheets/pages/1/svg")
    assert tall_svg.status_code == 200
    assert 'height="' in tall_svg.text
    height_str = tall_svg.text.split('height="', 1)[1].split('"', 1)[0]
    assert int(float(height_str)) > 2600

    # FTS5 search finds demo content
    search = client.get("/api/search", params={"q": "typography"}).json()
    assert len(search) >= 1

    # Sync and auth changes are safely guarded in Demo Mode
    assert client.post("/api/sync/trigger").json()["status"] == "demo"
    assert client.post("/api/auth/logout").status_code == 400
    assert client.post("/api/auth/register", json={"code": "abcd1234"}).status_code == 400

    # Mutate demo workspace (delete a demo doc & create a new demo folder)
    assert client.delete("/api/documents/demo-nb-weekly-plan").status_code == 200
    assert client.post("/api/folders", json={"name": "Temporary Demo Folder"}).status_code == 200

    # 3. Reset Demo Mode brings back fresh sample data
    reset_res = client.post("/api/demo", json={"enabled": True, "reset": True})
    assert reset_res.status_code == 200
    reset_ids = {d["id"] for d in client.get("/api/documents").json()}
    assert "demo-nb-weekly-plan" in reset_ids

    # 4. Restarting app preserves Demo Mode while marker is active
    app2 = create_app(settings)
    assert app2.state.demo_manager.is_active() is True
    client2 = TestClient(app2)
    assert client2.get("/api/demo").json()["enabled"] is True
    assert real_doc_id not in {d["id"] for d in client2.get("/api/documents").json()}

    # 5. Disable Demo Mode: cleans up data/demo/ and restores exact real library
    off_res = client2.post("/api/demo", json={"enabled": False})
    assert off_res.status_code == 200
    assert off_res.json()["enabled"] is False
    assert not (settings.data_dir / "demo").exists()

    restored_docs = client2.get("/api/documents").json()
    assert [d["id"] for d in restored_docs] == [real_doc_id]
    assert restored_docs[0]["visible_name"] == "My Private Real Notebook"

    restored_tasks = client2.get("/api/tasks").json()
    assert [t["id"] for t in restored_tasks] == ["real-task-1"]

    assert app2.state.blob_store.has(real_blob_hash)
    assert app2.state.blob_store.get(real_blob_hash) == b"real user secret blob bytes"
