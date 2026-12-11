"""Tests for Phase 3 task extraction, consolidation, and vision settings."""

from fastapi.testclient import TestClient

from rmcompanion.config import Settings
from rmcompanion.intelligence.task_extractor import (
    TaskExtractor,
    extract_tasks_from_text,
)
from rmcompanion.mcp.server import create_mcp_server
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.web.app import create_app


def test_rule_based_task_parsing():
    sample = """
    Project kickoff meeting.
    * Review system architecture diagram with lead engineer. Next sentence.
    * Buy new stylus tips for Paper Pro.
    - [ ] Set up Docker volumes and cron jobs
    - [x] Pair reMarkable account via one-time code
    TODO: finalize contract review by Friday
    Regular body text explaining project milestones.
    """

    tasks = extract_tasks_from_text(sample)
    assert len(tasks) == 5

    # 1. Asterisk with sentence stop
    assert tasks[0]["text"] == "Review system architecture diagram with lead engineer."
    assert tasks[0]["marker"] == "star"
    assert tasks[0]["status"] == "open"

    # 2. Asterisk 2
    assert tasks[1]["text"] == "Buy new stylus tips for Paper Pro."
    assert tasks[1]["marker"] == "star"

    # 3. Open Checkbox
    assert tasks[2]["text"] == "Set up Docker volumes and cron jobs"
    assert tasks[2]["marker"] == "checkbox"
    assert tasks[2]["status"] == "open"

    # 4. Completed Checkbox
    assert tasks[3]["text"] == "Pair reMarkable account via one-time code"
    assert tasks[3]["marker"] == "checkbox"
    assert tasks[3]["status"] == "completed"

    # 5. TODO marker
    assert tasks[4]["text"] == "finalize contract review by Friday"
    assert tasks[4]["marker"] == "todo"
    assert tasks[4]["status"] == "open"


def test_task_database_and_deduplication(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    exporter = Exporter(db=db, blob_store=blob_store, settings=settings)

    extractor = TaskExtractor(db=db, blob_store=blob_store, exporter=exporter)

    doc_id = "doc-meeting-123"
    text = "* Call client about deliverables. Some extra text."

    # First extraction
    tasks1 = extractor.extract_from_typed_page(doc_id, page_idx=0, typed_text=text)
    assert len(tasks1) == 1
    task_id = tasks1[0]["id"]

    assert db.count_open_tasks() == 1
    all_open = db.list_tasks(status="open")
    assert len(all_open) == 1
    assert all_open[0]["clean_text"] == "Call client about deliverables"

    # Second extraction on the same content should NOT duplicate task
    tasks2 = extractor.extract_from_typed_page(doc_id, page_idx=0, typed_text=text)
    assert len(tasks2) == 1
    assert db.count_open_tasks() == 1

    # Mark completed
    ok = db.set_task_status(task_id, "completed")
    assert ok is True
    assert db.count_open_tasks() == 0

    all_completed = db.list_tasks(status="completed")
    assert len(all_completed) == 1
    assert all_completed[0]["id"] == task_id


def test_tasks_api_endpoints(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    client = TestClient(app)

    db = app.state.db
    # Create task directly
    db.upsert_task({
        "id": "t-1",
        "doc_id": "d-1",
        "page_idx": 0,
        "raw_text": "* Finish Phase 3 plan.",
        "clean_text": "Finish Phase 3 plan",
        "status": "open",
        "marker_type": "star",
        "fingerprint": "fp1",
    })

    # List tasks
    res = client.get("/api/tasks")
    assert res.status_code == 200
    items = res.json()
    assert len(items) == 1
    assert items[0]["clean_text"] == "Finish Phase 3 plan"

    # Update status
    up_res = client.post("/api/tasks/t-1/status", json={"status": "completed"})
    assert up_res.status_code == 200
    assert up_res.json()["status"] == "completed"

    # Check status=open is now 0
    res_open = client.get("/api/tasks?status=open")
    assert len(res_open.json()) == 0

    # Mark all complete
    for n in (2, 3):
        db.upsert_task({
            "id": f"t-{n}", "doc_id": "d-1", "page_idx": 0, "raw_text": f"* Task {n}",
            "clean_text": f"Task {n}", "status": "open", "marker_type": "star", "fingerprint": f"fp{n}",
        })
    done = client.post("/api/tasks/complete-all", headers={"Sec-Fetch-Site": "same-origin"})
    assert done.json() == {"ok": True, "completed": 2}
    assert client.get("/api/tasks?status=open").json() == []
    assert len(client.get("/api/tasks?status=completed").json()) == 3

    # Vision settings
    settings_res = client.get("/api/settings/vision")
    assert settings_res.status_code == 200
    assert settings_res.json()["api_key_set"] is False

    save_res = client.post("/api/settings/vision", json={
        "provider": "gemini",
        "model": "gemini-flash-lite-latest",
        "api_key": "AIzaSyTest1234567890",
    })
    assert save_res.status_code == 200

    settings_after = client.get("/api/settings/vision").json()
    assert settings_after["api_key_set"] is True
    assert "AIza" in settings_after["api_key_masked"]


def test_mcp_task_tools(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    exporter = Exporter(db=db, blob_store=blob_store, settings=settings)

    db.upsert_task({
        "id": "mcp-t1",
        "doc_id": "d-mcp",
        "page_idx": 1,
        "raw_text": "- [ ] Review MCP task tool implementation",
        "clean_text": "Review MCP task tool implementation",
        "status": "open",
        "marker_type": "checkbox",
        "fingerprint": "fpmcp1",
    })

    server = create_mcp_server(db=db, blob_store=blob_store, exporter=exporter, settings=settings)
    tools = {t.name: t for t in server._tool_manager.list_tools()}
    assert "list_tasks" in tools
    assert "complete_task" in tools


def test_layout_task_pages_groups_by_source_and_paginates():
    from rmcompanion.editor.notebook_editor import layout_task_pages

    tasks = [{"clean_text": f"Meeting task {i}", "doc_name": "Weekly sync", "created_at": i} for i in range(20)]
    tasks.append({"clean_text": "Call the bank", "doc_name": None, "created_at": 0})

    pages = layout_task_pages("Tasks", tasks, max_lines=10)

    assert len(pages) == 3
    assert pages[0].startswith("Tasks - 21 open - page 1/3")
    body = [p.split("\n\n", 1)[1].split("\n") for p in pages]
    assert all(len(lines) <= 10 for lines in body)
    assert body[0][:2] == ["Captured", "[ ] Call the bank"]  # captured tasks come first
    assert body[1][0] == "Weekly sync"  # a group continued on a new page gets its heading again
    assert sum(line.startswith("[ ] ") for lines in body for line in lines) == 21


def test_layout_task_pages_empty():
    from rmcompanion.editor.notebook_editor import layout_task_pages

    assert layout_task_pages("Tasks", []) == ["Tasks - 0 open - page 1/1\n\nNo open tasks."]


def test_tasks_notebook_is_one_document_and_never_mines_itself(tmp_path):
    from rmcompanion.config import Settings
    from rmcompanion.editor.notebook_editor import NotebookEditor
    from rmcompanion.intelligence.task_extractor import TaskExtractor
    from rmcompanion.render.exporter import Exporter
    from rmcompanion.store.blob_store import BlobStore
    from rmcompanion.store.db import Database

    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    extractor = TaskExtractor(db=db, blob_store=blob_store, exporter=Exporter(db=db, blob_store=blob_store, settings=settings))
    editor = NotebookEditor(db=db, blob_store=blob_store, task_extractor=extractor)

    ids = {editor.append_task_to_tasks_notebook(f"Task number {i}")["id"] for i in range(40)}
    res = editor.sync_tasks_to_notebook()

    assert ids == {res["id"]}, "every rebuild must reuse the same notebook"
    assert res["task_count"] == 40, "the notebook's own lines must not be re-extracted as new tasks"
    assert res["page_count"] > 1
    assert len([d for d in db.list_documents() if d["visible_name"] == "Tasks"]) == 1


def test_crossed_out_task_is_completed_on_rescan(tmp_path):
    from rmcompanion.config import Settings
    from rmcompanion.store.db import Database

    db = Database(settings=Settings(data_dir=tmp_path))
    base = {"doc_id": "d1", "page_idx": 0, "raw_text": "x", "clean_text": "x", "fingerprint": "fp", "created_at": 1.0}
    db.upsert_task({**base, "id": "t1", "status": "open"})
    db.upsert_task({**base, "id": "t2", "status": "completed"})
    db.upsert_task({**base, "id": "t3", "status": "open"})

    tasks = db.list_tasks()
    assert [(t["id"], t["status"]) for t in tasks] == [("t1", "completed")]


def test_page_order_keys_sort_in_page_order():
    from rmcompanion.editor.notebook_editor import page_order_key

    keys = [page_order_key(i) for i in range(1000)]
    assert keys == sorted(keys)
    assert len(set(keys)) == 1000


async def test_I7_vision_scan_skips_pages_without_handwriting(tmp_path):
    from rmcompanion.config import Settings
    from rmcompanion.intelligence.task_extractor import TaskExtractor
    from rmcompanion.store.blob_store import BlobStore
    from rmcompanion.store.db import Database

    db = Database(settings=Settings(data_dir=tmp_path))
    db.upsert_document({"id": "book", "visible_name": "Book", "type": "DocumentType", "file_type": "pdf", "doc_hash": "h"})
    db.set_document_pages("h", [
        {"page_idx": 0, "page_id": "p0", "deleted": False, "redir": 0},
        {"page_idx": 1, "page_id": "p1", "deleted": False, "redir": 1},
    ])
    import hashlib
    from pathlib import Path

    ink = Path("tests/fixtures/rm/Lines_v2.rm").read_bytes()
    digest = hashlib.sha256(ink).hexdigest()
    blobs = BlobStore(settings=db.settings)
    blobs.put(digest, ink)
    db.set_document_files("h", [{"file_id": "book/p1.rm", "blob_hash": digest, "file_type": "rm", "size": len(ink)}])

    scanned: list[int] = []

    class Extractor(TaskExtractor):
        async def _read_handwriting_page(self, doc_id, page_idx):
            scanned.append(page_idx)
            return []

    ex = Extractor(db=db, blob_store=BlobStore(settings=Settings(data_dir=tmp_path)), exporter=None, vision_provider=object())
    await ex.scan_document_for_tasks("book")
    await ex.scan_document_for_tasks("book")
    assert scanned == [1]


def test_tasks_notebook_sync_can_be_switched_off(tmp_path):
    """With sync off (another app maintains the Tasks notebook), tasks are kept but the notebook isn't touched."""
    from rmcompanion.editor.notebook_editor import NotebookEditor
    from rmcompanion.intelligence.task_extractor import (
        set_tasks_notebook_sync,
        tasks_notebook_sync_enabled,
    )

    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    extractor = TaskExtractor(db=db, blob_store=blob_store, exporter=Exporter(db=db, blob_store=blob_store, settings=settings))
    editor = NotebookEditor(db=db, blob_store=blob_store, task_extractor=extractor)

    assert tasks_notebook_sync_enabled(db)  # default on
    set_tasks_notebook_sync(db, False)
    assert not tasks_notebook_sync_enabled(db)

    res = editor.append_task_to_tasks_notebook("Order pen tips")
    assert res["id"] == "" and res["notebook_sync"] is False
    assert [t["clean_text"] for t in db.list_tasks(status="open")] == ["Order pen tips"]
    assert not any(d.get("visible_name") == "Tasks" for d in db.list_documents(include_deleted=False))

    set_tasks_notebook_sync(db, True)
    res = editor.append_task_to_tasks_notebook("Book the room")
    assert res["id"]
    assert any(d.get("visible_name") == "Tasks" for d in db.list_documents(include_deleted=False))


def test_tasks_notebook_sync_setting_from_env(tmp_path, monkeypatch):
    from rmcompanion.intelligence.task_extractor import (
        set_tasks_notebook_sync,
        tasks_notebook_sync_enabled,
    )

    monkeypatch.setenv("RMC_TASKS_NOTEBOOK_SYNC", "false")
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    assert not tasks_notebook_sync_enabled(db)
    set_tasks_notebook_sync(db, True)  # a choice saved in the database wins
    assert tasks_notebook_sync_enabled(db)


def test_tasks_notebook_sync_api(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        assert client.get("/api/tasks/notebook-sync").json() == {"enabled": True}
        assert client.put("/api/tasks/notebook-sync", json={"enabled": False}).json() == {"enabled": False}
        assert client.get("/api/tasks/notebook-sync").json() == {"enabled": False}
        # Rebuild requests are ignored while off.
        res = client.post("/api/tasks/export-to-notebook", json={"notebook_title": "Tasks"})
        assert res.status_code == 200
        assert res.json()["result"].get("skipped") is True


def test_I3_I8_shared_task_fixtures():
    import json
    from pathlib import Path

    from rmcompanion.task_rules import GENERATED_TASK_TAG, normalize_task_text

    fixtures = json.loads((Path(__file__).parents[1] / "docs/task-fixtures.json").read_text())
    assert fixtures["generated_tag"] == GENERATED_TASK_TAG
    for case in fixtures["normalization"]:
        assert normalize_task_text(case["input"]) == case["key"]
    for case in fixtures["extraction"]:
        found = extract_tasks_from_text(case["input"], bullet_aware=True)
        assert [{"key": normalize_task_text(t["text"]), "status": t["status"]} for t in found] == case["found"]


def test_I1_I2_I5_N1_N2_N3_N4_source_changes(tmp_path):
    app = create_app(settings=Settings(data_dir=tmp_path))
    scan = app.state.task_extractor.extract_from_typed_page
    db = app.state.db
    first = scan("notes", 0, "* Plan lunch")[0]
    scan("notes", 0, "")
    assert db.list_tasks() == []
    moved = scan("notes", 1, "[ ] **PLAN  LUNCH**.")[0]
    assert moved["id"] == first["id"]
    edited = scan("notes", 1, "[x] Plan dinner")[0]
    assert (edited["id"], edited["clean_text"], edited["status"]) == (first["id"], "Plan dinner", "completed")
    db.delete_task(first["id"])
    assert scan("notes", 2, "* __Plan dinner__.") == []


def test_R2_R3_R4_R8_engine_role_and_meeting_capture(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as api:
        assert api.get("/api/tasks/engine").json() == {"engine": True}
        api.put("/api/tasks/notebook-sync", json={"enabled": False}).raise_for_status()
        payload = {"id": "meeting-abc-action-1", "text": "Send minutes"}
        for _ in range(2):
            assert api.post("/api/tasks", json=payload).json()["result"]["task_id"] == payload["id"]
        assert [t["id"] for t in api.get("/api/tasks").json()] == [payload["id"]]
        api.delete("/api/tasks/meeting-abc-action-1").raise_for_status()
        api.post("/api/tasks", json=payload).raise_for_status()
        assert api.get("/api/tasks").json() == []
        assert api.put("/api/tasks/engine", json={"enabled": False}).json() == {"engine": False}
        for path, body in [("tasks", payload), ("tasks/scan-all", {}), ("task-sync/sync", {"force_notebooks": True}),
                           ("notes/quick-capture", {"text": "another task"})]:
            assert api.post("/api/" + path, json=body).status_code == 409
        app.state.notebook_editor.create_notebook("Ordinary notes", "* Ignore while disabled")
        assert api.get("/api/tasks").json() == []
        assert api.get("/api/documents").status_code == 200
    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get("/api/tasks/engine").json() == {"engine": False}


def test_I6_generated_tag_survives_cloud_format_and_skips_foreign_mirror(tmp_path):
    import json

    from rmcompanion.task_rules import GENERATED_TASK_TAG

    app = create_app(settings=Settings(data_dir=tmp_path))
    db = app.state.db
    printed = app.state.notebook_editor.append_task_to_tasks_notebook("Call Sam")
    doc = db.get_document(printed["id"])
    content = next(f for f in doc["files"] if f["file_id"].endswith(".content"))
    assert GENERATED_TASK_TAG in {t["name"] for t in json.loads(app.state.blob_store.get(content["blob_hash"]))["tags"]}
    db.set_document_tags("mac-travel", [{"tag": GENERATED_TASK_TAG}])
    assert app.state.task_extractor.extract_from_typed_page("mac-travel", 0, "**Heading**\n[ ] Pack bags") == []
    assert db.count_open_tasks() == 1
