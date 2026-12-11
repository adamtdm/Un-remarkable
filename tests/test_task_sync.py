"""Tests for two-way external task synchronization (Google Tasks, Todoist, Notion)."""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi.testclient import TestClient

from rmcompanion.config import Settings
from rmcompanion.editor.notebook_editor import (
    NotebookEditor,
    build_rm_text_blocks,
    has_handwriting_strokes,
)
from rmcompanion.intelligence.task_extractor import (
    TaskExtractor,
    set_tasks_notebook_sync,
)
from rmcompanion.mcp.server import create_mcp_server
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.tasks.models import ExternalTask, ExternalTaskList, ProviderKind
from rmcompanion.tasks.providers import (
    ExternalTaskProvider,
    GoogleTasksProvider,
    NotionProvider,
    TodoistProvider,
    build_google_auth_url,
    detect_notion_schema,
    exchange_google_code,
)
from rmcompanion.tasks.sync_service import TaskSyncService
from rmcompanion.web.app import create_app


class FakeSyncEngine:
    """Minimal SyncEngine stand-in recording pushed notebooks and created folders."""

    def __init__(self) -> None:
        self.pushed_notebooks: list[str] = []
        self.created_folders: list[tuple[str, str]] = []

    def spawn(self, coro: Any) -> None:
        # Close coroutine cleanly in sync/async tests after inspecting call
        coro.close()

    async def push_local_notebook(self, doc_id: str) -> bool:
        self.pushed_notebooks.append(doc_id)
        return True

    async def create_remote_folder(self, folder_id: str, name: str, parent_id: str = "") -> bool:
        self.created_folders.append((folder_id, name))
        return True


class InMemoryProvider(ExternalTaskProvider):
    """Stateful fake external task manager for end-to-end two-way sync tests."""

    def __init__(self, kind: ProviderKind, lists: list[ExternalTaskList], tasks: list[ExternalTask] | None = None) -> None:
        super().__init__()
        self.kind = kind
        self._lists = lists
        self._tasks: dict[str, ExternalTask] = {t.external_id: t.model_copy() for t in (tasks or [])}
        self.created_calls: list[dict[str, Any]] = []
        self.status_calls: list[tuple[str, str, bool]] = []
        self.update_calls: list[tuple[str, str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.fail_writes: bool = False
        self._counter = 100

    async def test_connection(self) -> dict[str, Any]:
        return {"ok": True, "provider": self.kind, "list_count": len(self._lists)}

    async def list_lists(self) -> list[ExternalTaskList]:
        return list(self._lists)

    async def list_tasks(self, list_id: str, options: dict[str, Any] | None = None) -> list[ExternalTask]:
        res = [t.model_copy() for t in self._tasks.values() if t.list_id == list_id]
        # Mirror Todoist behavior where GET /tasks returns only active (open) tasks
        if self.kind == "todoist":
            return [t for t in res if not t.completed]
        return res

    async def missing_task_status(self, external_id: str) -> str:
        return "completed" if external_id in self._tasks else "deleted"

    async def create_task(
        self,
        list_id: str,
        title: str,
        notes: str = "",
        options: dict[str, Any] | None = None,
    ) -> ExternalTask:
        self._counter += 1
        ext_id = f"{self.kind}_{self._counter}"
        t = ExternalTask(
            provider=self.kind,
            list_id=list_id,
            external_id=ext_id,
            title=title,
            completed=False,
            notes=notes,
        )
        self._tasks[ext_id] = t
        self.created_calls.append({"list_id": list_id, "title": title, "notes": notes})
        return t

    async def set_task_completed(
        self,
        list_id: str,
        external_id: str,
        completed: bool,
        options: dict[str, Any] | None = None,
    ) -> None:
        if self.fail_writes:
            raise RuntimeError("Simulated offline failure")
        self.status_calls.append((list_id, external_id, completed))
        if external_id in self._tasks:
            self._tasks[external_id].completed = completed

    async def update_task(
        self,
        list_id: str,
        external_id: str,
        title: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        if self.fail_writes:
            raise RuntimeError("Simulated offline failure")
        self.update_calls.append((list_id, external_id, title))
        if external_id in self._tasks:
            self._tasks[external_id].title = title

    async def delete_task(
        self,
        list_id: str,
        external_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        if self.fail_writes:
            raise RuntimeError("Simulated offline failure")
        self.delete_calls.append((list_id, external_id))
        self._tasks.pop(external_id, None)


# ---------------------------------------------------------------------------
# Provider HTTP Client Unit Tests
# ---------------------------------------------------------------------------


async def test_todoist_provider_v1_endpoints():
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, str(request.url), body))
        assert request.headers["Authorization"] == "Bearer td_secret"

        if request.method == "GET" and request.url.path == "/api/v1/projects":
            if request.url.params.get("cursor") == "c2":
                return httpx.Response(200, json={"results": [{"id": "p2", "name": "Personal"}], "next_cursor": None})
            return httpx.Response(200, json={"results": [{"id": "p1", "name": "Work", "is_inbox_project": True}], "next_cursor": "c2"})
        if request.method == "GET" and request.url.path == "/api/v1/tasks":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": "t1", "project_id": "p1", "content": "Ship v2", "checked": False, "description": "desc"},
                    ],
                    "next_cursor": None,
                },
            )
        if request.method == "POST" and request.url.path == "/api/v1/tasks":
            return httpx.Response(200, json={"id": "t99", "project_id": body["project_id"], "content": body["content"], "checked": False})
        if request.method == "POST" and request.url.path in ("/api/v1/tasks/t1/close", "/api/v1/tasks/t1/reopen"):
            return httpx.Response(204)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TodoistProvider(api_token="td_secret", http_client=client)
        lists = await provider.list_lists()
        assert [(x.id, x.name) for x in lists] == [("p1", "Work"), ("p2", "Personal")]

        tasks = await provider.list_tasks("p1")
        assert len(tasks) == 1 and tasks[0].title == "Ship v2" and not tasks[0].completed

        created = await provider.create_task("p1", "Draft RFC", notes="From reMarkable")
        assert created.external_id == "t99"

        await provider.set_task_completed("p1", "t1", True)
        await provider.set_task_completed("p1", "t1", False)

    paths = [c[1] for c in calls]
    assert any(p.endswith("/api/v1/tasks/t1/close") for p in paths)
    assert any(p.endswith("/api/v1/tasks/t1/reopen") for p in paths)


async def test_google_tasks_provider_oauth_and_refresh():
    url = build_google_auth_url("cid123", "http://localhost:8099/api/task-sync/google/callback", "state_xyz")
    assert "accounts.google.com/o/oauth2/v2/auth" in url
    assert "https%3A%2F%2Fwww.googleapis.com%2Fauth%2Ftasks" in url
    assert "access_type=offline" in url

    refreshed_tokens: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            form = request.content.decode()
            if "grant_type=authorization_code" in form:
                return httpx.Response(200, json={"access_token": "acc_1", "refresh_token": "ref_1", "expires_in": 3600})
            if "grant_type=refresh_token" in form:
                return httpx.Response(200, json={"access_token": "acc_fresh", "expires_in": 3600})
        if request.url.path == "/tasks/v1/users/@me/lists":
            assert request.headers["Authorization"] == "Bearer acc_fresh"
            return httpx.Response(200, json={"items": [{"id": "gl1", "title": "My Tasks"}]})
        if request.url.path == "/tasks/v1/lists/gl1/tasks" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "gt1", "title": "Pay rent", "status": "needsAction"},
                        {"id": "gt2", "title": "Old done", "status": "completed"},
                        {"id": "gt3", "title": "Deleted", "status": "needsAction", "deleted": True},
                    ]
                },
            )
        if request.url.path == "/tasks/v1/lists/gl1/tasks" and request.method == "POST":
            body = json.loads(request.content.decode())
            return httpx.Response(200, json={"id": "gt99", "title": body["title"], "status": "needsAction"})
        if request.url.path == "/tasks/v1/lists/gl1/tasks/gt1" and request.method == "PATCH":
            return httpx.Response(200, json={"id": "gt1", "status": "completed"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        exchanged = await exchange_google_code("cid", "csec", "code1", "http://localhost/cb", http_client=client)
        assert exchanged["refresh_token"] == "ref_1"

        provider = GoogleTasksProvider(
            client_id="cid",
            client_secret="csec",
            access_token="expired_tok",
            refresh_token="ref_1",
            token_expires_at=1.0,  # already expired
            on_token_refreshed=lambda tok, exp: refreshed_tokens.append((tok, exp)),
            http_client=client,
        )
        lists = await provider.list_lists()
        assert len(lists) == 1 and lists[0].name == "My Tasks"
        assert refreshed_tokens and refreshed_tokens[0][0] == "acc_fresh"

        tasks = await provider.list_tasks("gl1")
        assert [(t.external_id, t.completed) for t in tasks] == [("gt1", False), ("gt2", True)]

        created = await provider.create_task("gl1", "Book dentist")
        assert created.external_id == "gt99"
        await provider.set_task_completed("gl1", "gt1", True)


async def test_notion_provider_data_sources_and_schema_detection():
    # Status-based schema detection
    schema = detect_notion_schema({
        "Task": {"type": "title"},
        "Status": {
            "type": "status",
            "status": {
                "options": [
                    {"id": "o1", "name": "Not started"},
                    {"id": "o2", "name": "In progress"},
                    {"id": "o3", "name": "Done"},
                ],
                "groups": [
                    {"name": "To-do", "option_ids": ["o1"]},
                    {"name": "Complete", "option_ids": ["o3"]},
                ],
            },
        },
    })
    assert schema["title_property"] == "Task"
    assert schema["status_property"] == "Status"
    assert schema["status_type"] == "status"
    assert schema["done_value"] == "Done"
    assert schema["open_value"] == "Not started"

    patch_payloads: list[dict[str, Any]] = []
    create_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Notion-Version"] == "2025-09-03"
        body = json.loads(request.content.decode()) if request.content else None

        if request.url.path == "/v1/search":
            assert body["filter"]["value"] == "data_source"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "ds_1",
                            "title": [{"plain_text": "Sprint Board"}],
                            "properties": {
                                "Name": {"type": "title"},
                                "Done": {"type": "checkbox"},
                            },
                        }
                    ],
                    "has_more": False,
                },
            )
        if request.url.path == "/v1/data_sources/ds_1" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "ds_1",
                    "properties": {"Name": {"type": "title"}, "Done": {"type": "checkbox"}},
                },
            )
        if request.url.path == "/v1/data_sources/ds_1/query" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "pg_1",
                            "in_trash": False,
                            "properties": {
                                "Name": {"title": [{"plain_text": "Write docs"}]},
                                "Done": {"type": "checkbox", "checkbox": False},
                            },
                        },
                        {
                            "id": "pg_trash",
                            "in_trash": True,
                            "properties": {
                                "Name": {"title": [{"plain_text": "Trashed"}]},
                                "Done": {"type": "checkbox", "checkbox": False},
                            },
                        },
                    ],
                    "has_more": False,
                },
            )
        if request.url.path == "/v1/pages" and request.method == "POST":
            create_payloads.append(body)
            return httpx.Response(200, json={"id": "pg_new"})
        if request.url.path == "/v1/pages/pg_1" and request.method == "PATCH":
            patch_payloads.append(body)
            return httpx.Response(200, json={"id": "pg_1"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = NotionProvider(api_token="ntn_test", http_client=client)
        lists = await provider.list_lists()
        assert len(lists) == 1 and lists[0].id == "ds_1" and lists[0].metadata["status_type"] == "checkbox"

        tasks = await provider.list_tasks("ds_1")
        assert len(tasks) == 1 and tasks[0].title == "Write docs" and not tasks[0].completed

        created = await provider.create_task("ds_1", "Design review", notes="From meeting")
        assert created.external_id == "pg_new"
        assert create_payloads[0]["parent"] == {"data_source_id": "ds_1"}

        await provider.set_task_completed("ds_1", "pg_1", True)
        assert patch_payloads[0]["properties"]["Done"] == {"checkbox": True}


# ---------------------------------------------------------------------------
# Routing & End-to-End Two-Way Sync Service Tests
# ---------------------------------------------------------------------------


def _build_env(tmp_path):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    exporter = Exporter(db=db, blob_store=blob_store, settings=settings)
    extractor = TaskExtractor(db=db, blob_store=blob_store, exporter=exporter)
    editor = NotebookEditor(db=db, blob_store=blob_store, task_extractor=extractor)
    fake_sync = FakeSyncEngine()
    return settings, db, blob_store, exporter, extractor, editor, fake_sync


def test_routing_resolution_doc_folder_default_priority(tmp_path):
    settings, db, _, _, extractor, editor, fake_sync = _build_env(tmp_path)

    # Create folder hierarchy: Work -> Q4 -> Standup notebook, plus Personal notebook
    db.upsert_document({"id": "folder_work", "visible_name": "Work", "type": "CollectionType", "parent_id": ""})
    db.upsert_document({"id": "folder_q4", "visible_name": "Q4", "type": "CollectionType", "parent_id": "folder_work"})
    db.upsert_document({"id": "doc_standup", "visible_name": "Standup", "type": "DocumentType", "parent_id": "folder_q4"})
    db.upsert_document({"id": "doc_special", "visible_name": "Special", "type": "DocumentType", "parent_id": "folder_q4"})
    db.upsert_document({"id": "doc_personal", "visible_name": "Journal", "type": "DocumentType", "parent_id": ""})

    svc = TaskSyncService(db=db, editor=editor, sync_engine=fake_sync, task_extractor=extractor, settings=settings)
    svc.update_sync_settings(
        handwritten_routing={
            "enabled": True,
            "default_target": {"provider": "google_tasks", "external_list_id": "gt_default", "external_list_name": "My Tasks"},
            "overrides": [
                {
                    "target_type": "folder",
                    "doc_id": "folder_work",
                    "doc_name": "Work",
                    "provider": "todoist",
                    "external_list_id": "td_work",
                    "external_list_name": "Work",
                },
                {
                    "target_type": "document",
                    "doc_id": "doc_special",
                    "doc_name": "Special",
                    "provider": "notion",
                    "external_list_id": "nt_special",
                    "external_list_name": "Sprint",
                },
            ],
        }
    )

    # Exact doc override wins over ancestor folder
    t_special = svc.resolve_routing_target("doc_special")
    assert t_special and t_special.provider == "notion" and t_special.external_list_id == "nt_special"

    # Inherited folder override wins over default
    t_standup = svc.resolve_routing_target("doc_standup")
    assert t_standup and t_standup.provider == "todoist" and t_standup.external_list_id == "td_work"

    # Unmatched doc falls back to default
    t_personal = svc.resolve_routing_target("doc_personal")
    assert t_personal and t_personal.provider == "google_tasks" and t_personal.external_list_id == "gt_default"


async def test_R7_B1_B8_B9_two_way_sync_dedicated_and_consolidated_notebooks(tmp_path):
    settings, db, _, _, extractor, editor, fake_sync = _build_env(tmp_path)

    todoist = InMemoryProvider(
        "todoist",
        lists=[ExternalTaskList(provider="todoist", id="proj_work", name="Work")],
        tasks=[
            ExternalTask(provider="todoist", list_id="proj_work", external_id="td_1", title="Prepare quarterly slides"),
        ],
    )
    notion = InMemoryProvider(
        "notion",
        lists=[ExternalTaskList(provider="notion", id="ds_home", name="Home")],
        tasks=[
            ExternalTask(provider="notion", list_id="ds_home", external_id="nt_1", title="Water the plants"),
        ],
    )
    providers = {"todoist": todoist, "notion": notion}

    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: providers.get(kind),
    )

    # Configure one dedicated list (Todoist Work -> "Work Tasks" in folder "Synced Tasks")
    # and one consolidated list (Notion Home -> merged into consolidated "Tasks")
    # plus handwritten routing default -> Todoist Work
    svc.update_sync_settings(
        enabled=True,
        synced_lists=[
            {
                "id": "sl_work",
                "provider": "todoist",
                "external_list_id": "proj_work",
                "external_list_name": "Work",
                "enabled": True,
                "target_mode": "dedicated",
                "notebook_title": "Work Tasks",
                "folder_name": "Synced Tasks",
            },
            {
                "id": "sl_home",
                "provider": "notion",
                "external_list_id": "ds_home",
                "external_list_name": "Home",
                "enabled": True,
                "target_mode": "consolidated",
            },
        ],
        handwritten_routing={
            "enabled": True,
            "default_target": {
                "provider": "todoist",
                "external_list_id": "proj_work",
                "external_list_name": "Work",
            },
        },
    )

    # Simulate a handwritten * task extracted from a notebook
    db.upsert_document({"id": "nb_meet", "visible_name": "Client Meeting", "type": "DocumentType", "file_type": "notebook"})
    db.upsert_task({
        "id": "local_t1",
        "doc_id": "nb_meet",
        "page_idx": 0,
        "raw_text": "* Email proposal to Alex",
        "clean_text": "Email proposal to Alex",
        "status": "open",
        "marker_type": "star",
        "fingerprint": "fp_alex",
    })

    # 1. Run full sync
    res = await svc.sync_all()
    assert res["status"] == "ok"
    assert res["pushed"] == 1
    assert len(todoist.created_calls) == 1
    assert todoist.created_calls[0]["title"] == "Email proposal to Alex"
    assert "Client Meeting" in todoist.created_calls[0]["notes"]

    # Local handwritten task is now linked to Todoist external ID
    linked = db.get_task("local_t1")
    assert linked and linked["external_provider"] == "todoist" and linked["external_id"]

    # Dedicated notebook "Work Tasks" created inside "Synced Tasks" folder with both tasks
    work_doc = next(d for d in db.list_documents() if d["visible_name"] == "Work Tasks")
    work_text = editor.get_page_typed_text(work_doc["id"], 0)
    assert "Prepare quarterly slides" in work_text
    assert "Email proposal to Alex" in work_text
    assert "Water the plants" not in work_text

    # Dedicated notebook is recognized by TaskExtractor so it will never be self-mined
    assert extractor.is_tasks_notebook(work_doc["id"]) is True
    assert extractor.extract_from_typed_page(work_doc["id"], 0, work_text) == []

    # Every open task counts in the consolidated notebook, including optional project mirrors.
    tasks_doc = next(d for d in db.list_documents() if d["visible_name"] == "Tasks")
    tasks_text = editor.get_page_typed_text(tasks_doc["id"], 0)
    assert "Water the plants" in tasks_text
    assert "Notion · Home" in tasks_text
    assert "Prepare quarterly slides" in tasks_text
    assert tasks_text.startswith(f"Tasks - {db.count_open_tasks()} open")

    # 2. Re-running sync immediately does NOT duplicate tasks or rebuild unchanged notebooks
    res2 = await svc.sync_all()
    assert res2["pushed"] == 0
    assert res2["notebooks"]["updated_notebooks"] == []
    assert len(db.list_tasks(status="open")) == 3

    # 3. Complete a task remotely in Todoist -> reflected locally & shown as [x] on tablet (Option B)
    todoist._tasks["td_1"].completed = True
    await svc.sync_all()
    td_local = db.find_task_by_external("todoist", "proj_work", "td_1")
    assert td_local and td_local["status"] == "completed"
    work_after = editor.get_page_typed_text(work_doc["id"], 0)
    assert "[x] Prepare quarterly slides" in work_after
    assert "[ ] Prepare quarterly slides" not in work_after

    # 4. Complete a Notion task locally -> propagated immediately to Notion
    nt_local = db.find_task_by_external("notion", "ds_home", "nt_1")
    assert nt_local
    db.set_task_status(nt_local["id"], "completed")
    ok = await svc.propagate_task_status(nt_local["id"], "completed")
    assert ok is True
    assert notion.status_calls == [("ds_home", "nt_1", True)]


async def test_generated_notebook_stroke_detection_and_crossout_sync(tmp_path):
    """Typed-only pages never trigger Vision OCR; pages with real ink strokes detect cross-outs and sync remotely."""
    settings, db, blob_store, exporter, extractor, editor, fake_sync = _build_env(tmp_path)

    # Verify has_handwriting_strokes on typed-only vs fixture with real strokes
    typed_only_rm = build_rm_text_blocks("Tasks - 1 open - page 1/1\n\n[ ] Buy milk")
    assert has_handwriting_strokes(typed_only_rm) is False

    from pathlib import Path

    stroke_fixture = Path("tests/fixtures/rm/Lines_v2.rm").read_bytes()
    assert has_handwriting_strokes(stroke_fixture) is True

    # Setup fake vision provider and Todoist provider
    vision_calls: list[str] = []

    class FakeVision:
        async def analyze_image(self, image_bytes: bytes, prompt: str, system_prompt: str = "") -> str:
            vision_calls.append(prompt)
            return json.dumps(["Buy milk"])

    extractor.vision_provider = FakeVision()  # type: ignore[assignment]
    exporter.render_page_png = lambda *a, **kw: b"\x89PNG\r\n\x1a\n"  # type: ignore[method-assign]

    todoist = InMemoryProvider(
        "todoist",
        lists=[ExternalTaskList(provider="todoist", id="p1", name="Errands")],
        tasks=[ExternalTask(provider="todoist", list_id="p1", external_id="td_milk", title="Buy milk")],
    )
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: todoist if kind == "todoist" else None,
    )
    svc.update_sync_settings(
        synced_lists=[{
            "id": "sl_errands",
            "provider": "todoist",
            "external_list_id": "p1",
            "external_list_name": "Errands",
            "enabled": True,
            "target_mode": "dedicated",
            "notebook_title": "Errands",
        }]
    )
    await svc.sync_all()

    errands_doc = next(d for d in db.list_documents() if d["visible_name"] == "Errands")

    # 1. Typed-only page: handle_generated_notebook_strokes MUST skip Vision OCR
    completed = await svc.handle_generated_notebook_strokes(errands_doc["id"], [0])
    assert completed == []
    assert len(vision_calls) == 0

    # 2. Simulate user crossing out on the tablet by storing a stroked .rm blob on page 0
    import hashlib

    stroke_hash = hashlib.sha256(stroke_fixture).hexdigest()
    blob_store.put(stroke_hash, stroke_fixture)
    doc = db.get_document(errands_doc["id"])
    assert doc
    page_id = doc["pages"][0]["page_id"]
    updated_files = [
        {**f, "blob_hash": stroke_hash, "size": len(stroke_fixture)}
        if f["file_id"] == f"{errands_doc['id']}/{page_id}.rm"
        else f
        for f in doc["files"]
    ]
    db.set_document_files(doc["doc_hash"], updated_files)

    completed2 = await svc.handle_generated_notebook_strokes(errands_doc["id"], [0])
    assert len(completed2) == 1
    assert len(vision_calls) == 1
    assert todoist.status_calls == [("p1", "td_milk", True)]
    assert db.find_task_by_external("todoist", "p1", "td_milk")["status"] == "completed"


async def test_notebook_sync_off_leaves_consolidated_alone_but_builds_dedicated(tmp_path):
    """When Keep Tasks notebook on tablet is off (Mac app mode), consolidated Tasks is left alone
    while explicitly enabled dedicated project notebooks (e.g. Todoist checklists) are still created."""
    settings, db, _, _, extractor, editor, fake_sync = _build_env(tmp_path)
    set_tasks_notebook_sync(db, False)

    todoist = InMemoryProvider(
        "todoist",
        lists=[ExternalTaskList(provider="todoist", id="p1", name="Travel Checklist")],
        tasks=[ExternalTask(provider="todoist", list_id="p1", external_id="td_1", title="Pack passport")],
    )
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: todoist if kind == "todoist" else None,
    )
    svc.update_sync_settings(
        synced_lists=[{
            "id": "sl1",
            "provider": "todoist",
            "external_list_id": "p1",
            "external_list_name": "Travel Checklist",
            "enabled": True,
            "target_mode": "dedicated",
            "notebook_title": "Travel Checklist",
        }]
    )
    res = await svc.sync_all()
    assert res["notebooks"]["consolidated_skipped"] is True
    assert db.find_task_by_external("todoist", "p1", "td_1") is not None
    # Dedicated Todoist project notebook IS created, while consolidated "Tasks" is NOT touched
    assert any(d["visible_name"] == "Travel Checklist" for d in db.list_documents())
    assert not any(d["visible_name"] == "Tasks" for d in db.list_documents())


async def test_provider_folder_toggle_groups_all_todoist_notebooks(tmp_path):
    """Toggling Todoist's single folder switch places all Todoist project notebooks in the Todoist folder,
    and turning it off moves them back to the library root."""
    settings, db, _, _, extractor, editor, fake_sync = _build_env(tmp_path)
    todoist = InMemoryProvider(
        "todoist",
        lists=[
            ExternalTaskList(provider="todoist", id="p1", name="Travel"),
            ExternalTaskList(provider="todoist", id="p2", name="Shopping"),
        ],
        tasks=[
            ExternalTask(provider="todoist", list_id="p1", external_id="t1", title="Passport"),
            ExternalTask(provider="todoist", list_id="p2", external_id="t2", title="Milk"),
        ],
    )
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: todoist if kind == "todoist" else None,
    )
    svc.update_sync_settings(
        provider_folders={"todoist": {"use_folder": True, "folder_name": "Todoist"}},
        synced_lists=[
            {"provider": "todoist", "external_list_id": "p1", "external_list_name": "Travel", "enabled": True, "target_mode": "dedicated"},
            {"provider": "todoist", "external_list_id": "p2", "external_list_name": "Shopping", "enabled": True, "target_mode": "dedicated"},
        ],
    )
    await svc.sync_all()

    todoist_folder = next(d for d in db.list_documents(file_type="collection") if d["visible_name"] == "Todoist")
    travel = next(d for d in db.list_documents() if d["visible_name"] == "Travel")
    shopping = next(d for d in db.list_documents() if d["visible_name"] == "Shopping")
    assert travel["parent_id"] == todoist_folder["id"]
    assert shopping["parent_id"] == todoist_folder["id"]

    # Turn off folder toggle -> both notebooks move back to root in place (same doc IDs!)
    svc.update_sync_settings(provider_folders={"todoist": {"use_folder": False, "folder_name": "Todoist"}})
    await svc.sync_all()
    assert db.get_document(travel["id"])["parent_id"] == ""
    assert db.get_document(shopping["id"])["parent_id"] == ""


def test_task_sync_rest_api_and_secret_masking(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        # Save Todoist token
        res = client.put(
            "/api/task-sync/providers/todoist",
            json={"api_token": "td_super_secret_token_9999", "enabled": True},
        )
        assert res.status_code == 200
        cfg = res.json()
        assert cfg["providers"]["todoist"]["connected"] is True
        assert cfg["providers"]["todoist"]["api_token_masked"] == "td_s...9999"
        assert "td_super_secret_token_9999" not in json.dumps(cfg)

        # Updating enabled flag with empty token preserves existing secret
        res2 = client.put("/api/task-sync/providers/todoist", json={"enabled": False, "api_token": ""})
        assert res2.status_code == 200
        assert res2.json()["providers"]["todoist"]["api_token_set"] is True
        assert res2.json()["providers"]["todoist"]["enabled"] is False

        # Google OAuth start requires client_id & secret
        bad = client.post("/api/task-sync/google/auth-url", json={})
        assert bad.status_code == 400

        client.put(
            "/api/task-sync/providers/google_tasks",
            json={"client_id": "g_cid", "client_secret": "g_csecret_123456"},
        )
        ok_oauth = client.post("/api/task-sync/google/auth-url", json={})
        assert ok_oauth.status_code == 200
        assert "accounts.google.com" in ok_oauth.json()["auth_url"]

        # Reject invalid OAuth state on callback
        cb = client.get("/api/task-sync/google/callback?code=abc&state=wrong", follow_redirects=False)
        assert cb.status_code in (302, 307)
        assert "google_tasks_error=" in cb.headers["location"]

        # Save synced lists & handwritten routing config
        up = client.put(
            "/api/task-sync/config",
            json={
                "enabled": True,
                "sync_interval_minutes": 10,
                "synced_lists": [
                    {
                        "provider": "todoist",
                        "external_list_id": "p1",
                        "external_list_name": "Work",
                        "target_mode": "dedicated",
                        "notebook_title": "Work",
                        "folder_name": "Tasks",
                    }
                ],
                "handwritten_routing": {
                    "enabled": True,
                    "default_target": {
                        "provider": "todoist",
                        "external_list_id": "p1",
                        "external_list_name": "Work",
                    },
                    "overrides": [],
                },
            },
        )
        assert up.status_code == 200
        assert up.json()["sync_interval_minutes"] == 10
        assert len(up.json()["synced_lists"]) == 1

        # Disconnect clears credentials
        cleared = client.put("/api/task-sync/providers/todoist", json={"clear_credentials": True})
        assert cleared.status_code == 200
        assert cleared.json()["providers"]["todoist"]["connected"] is False


def test_mcp_includes_sync_external_tasks_tool(tmp_path):
    settings = Settings(data_dir=tmp_path)
    server = create_mcp_server(settings=settings)
    tools = {t.name for t in server._tool_manager.list_tools()}
    assert "sync_external_tasks" in tools
    assert "complete_task" in tools
    assert "list_tasks" in tools


async def test_full_crud_update_delete_tombstones_and_offline_retry(tmp_path):
    """Covers Rename, Delete -> external + tombstone (no resurrection), and offline pending-action retry."""
    settings, db, _, _, extractor, editor, fake_sync = _build_env(tmp_path)
    todoist = InMemoryProvider(
        "todoist",
        lists=[ExternalTaskList(provider="todoist", id="p1", name="Work")],
        tasks=[
            ExternalTask(provider="todoist", list_id="p1", external_id="td_1", title="Draft spec"),
            ExternalTask(provider="todoist", list_id="p1", external_id="td_2", title="Book flights"),
        ],
    )
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: todoist if kind == "todoist" else None,
    )
    svc.update_sync_settings(
        synced_lists=[{
            "provider": "todoist",
            "external_list_id": "p1",
            "external_list_name": "Work",
            "enabled": True,
            "target_mode": "dedicated",
            "notebook_title": "Work",
        }]
    )
    await svc.sync_all()
    work_doc = next(d for d in db.list_documents() if d["visible_name"] == "Work")

    # 1. Rename locally -> propagates to Todoist & tablet notebook
    t1 = db.find_task_by_external("todoist", "p1", "td_1")
    assert t1
    db.update_task_text(t1["id"], "Draft v2 spec")
    assert await svc.propagate_task_update(t1["id"]) is True
    assert todoist.update_calls == [("p1", "td_1", "Draft v2 spec")]
    await svc.rebuild_task_notebooks(force=False)
    assert "[ ] Draft v2 spec" in editor.get_page_typed_text(work_doc["id"], 0)

    # 2. Offline check-off: propagation fails transiently -> next pull MUST NOT reopen it,
    #    and when online again sync_all() flushes the pending completion!
    todoist.fail_writes = True
    db.set_task_status(t1["id"], "completed")
    assert await svc.propagate_task_status(t1["id"], "completed") is False
    assert db.get_task(t1["id"])["pending_external_action"] == "status"

    # Pull while still offline -> local completed status is protected from stale remote 'open'
    await svc.pull_list(svc.get_config().synced_lists[0])
    assert db.get_task(t1["id"])["status"] == "completed"

    # Back online -> sync_all() flushes pending completion to Todoist!
    todoist.fail_writes = False
    res = await svc.sync_all()
    assert res["flushed"] == 1
    assert todoist._tasks["td_1"].completed is True
    assert db.get_task(t1["id"])["pending_external_action"] == ""
    assert "[x] Draft v2 spec" in editor.get_page_typed_text(work_doc["id"], 0)

    # 3. Delete externally-linked task -> deleted in Todoist, removed from tablet, never re-imported!
    t2 = db.find_task_by_external("todoist", "p1", "td_2")
    assert t2
    assert db.delete_task(t2["id"]) is True
    assert await svc.propagate_task_delete(t2["id"]) is True
    assert todoist.delete_calls == [("p1", "td_2")]
    assert "td_2" not in todoist._tasks
    await svc.rebuild_task_notebooks(force=False)
    assert "Book flights" not in editor.get_page_typed_text(work_doc["id"], 0)
    assert all(t["id"] != t2["id"] for t in db.list_tasks())

    # 4. Source-notebook * task deleted -> tombstone prevents resurrection on re-scan!
    db.upsert_document({"id": "nb_notes", "visible_name": "Notes", "type": "DocumentType", "file_type": "notebook"})
    extractor.extract_from_typed_page("nb_notes", 0, "* Call dentist")
    local_task = next(t for t in db.list_tasks() if t["clean_text"] == "Call dentist")
    assert db.delete_task(local_task["id"]) is True
    assert not any(t["clean_text"] == "Call dentist" for t in db.list_tasks())
    # Re-scanning the same source page must NOT resurrect it
    extractor.extract_from_typed_page("nb_notes", 0, "* Call dentist")
    assert not any(t["clean_text"] == "Call dentist" for t in db.list_tasks())


async def test_tablet_type_folio_and_handwritten_additions_in_generated_notebook(tmp_path):
    """Type Folio [x]/[ ] flips + new typed lines work WITHOUT Vision OCR;
    Vision OCR also captures newly handwritten tasks added to a generated notebook."""
    import hashlib
    from pathlib import Path

    settings, db, blob_store, exporter, extractor, editor, fake_sync = _build_env(tmp_path)
    todoist = InMemoryProvider(
        "todoist",
        lists=[ExternalTaskList(provider="todoist", id="p1", name="Errands")],
        tasks=[ExternalTask(provider="todoist", list_id="p1", external_id="td_1", title="Buy milk")],
    )
    svc = TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=fake_sync,
        task_extractor=extractor,
        settings=settings,
        provider_factory=lambda kind, _cfg: todoist if kind == "todoist" else None,
    )
    svc.update_sync_settings(
        synced_lists=[{
            "provider": "todoist",
            "external_list_id": "p1",
            "external_list_name": "Errands",
            "enabled": True,
            "target_mode": "dedicated",
            "notebook_title": "Errands",
        }]
    )
    await svc.sync_all()
    errands_doc = next(d for d in db.list_documents() if d["visible_name"] == "Errands")

    # 1. Type Folio check-off ([x] Buy milk) + new typed task (* Buy bread) with NO Vision OCR configured!
    edited_rm = build_rm_text_blocks(
        "Errands - 1 open - page 1/1\n\n[x] Buy milk\n* Buy bread"
    )
    h = hashlib.sha256(edited_rm).hexdigest()
    blob_store.put(h, edited_rm)
    doc = db.get_document(errands_doc["id"])
    assert doc
    pid = doc["pages"][0]["page_id"]
    db.set_document_files(
        doc["doc_hash"],
        [{**f, "blob_hash": h, "size": len(edited_rm)} if f["file_id"] == f"{errands_doc['id']}/{pid}.rm" else f for f in doc["files"]],
    )

    completed = await svc.handle_generated_notebook_strokes(errands_doc["id"], [0])
    assert len(completed) == 1
    assert todoist._tasks["td_1"].completed is True
    assert any(c["title"] == "Buy bread" for c in todoist.created_calls)
    rebuilt_text = editor.get_page_typed_text(errands_doc["id"], 0)
    assert "[x] Buy milk" in rebuilt_text
    assert "[ ] Buy bread" in rebuilt_text

    # 2. Handwritten addition + cross-out detected together via Vision OCR
    class FakeVisionBoth:
        async def analyze_image(self, image_bytes: bytes, prompt: str, system_prompt: str = "") -> str:
            return json.dumps({"completed": ["Buy bread"], "added": ["Pick up coffee beans"]})

    extractor.vision_provider = FakeVisionBoth()  # type: ignore[assignment]
    exporter.render_page_png = lambda *a, **kw: b"\x89PNG\r\n\x1a\n"  # type: ignore[method-assign]
    stroke_fixture = Path("tests/fixtures/rm/Lines_v2.rm").read_bytes()
    sh = hashlib.sha256(stroke_fixture).hexdigest()
    blob_store.put(sh, stroke_fixture)
    doc2 = db.get_document(errands_doc["id"])
    assert doc2
    pid2 = doc2["pages"][0]["page_id"]
    db.set_document_files(
        doc2["doc_hash"],
        [{**f, "blob_hash": sh, "size": len(stroke_fixture)} if f["file_id"] == f"{errands_doc['id']}/{pid2}.rm" else f for f in doc2["files"]],
    )
    completed2 = await svc.handle_generated_notebook_strokes(errands_doc["id"], [0])
    assert len(completed2) == 1
    assert any(c["title"] == "Pick up coffee beans" for c in todoist.created_calls)
    rebuilt_text2 = editor.get_page_typed_text(errands_doc["id"], 0)
    assert "[x] Buy bread" in rebuilt_text2
    assert "[ ] Pick up coffee beans" in rebuilt_text2


def test_enabling_synced_list_auto_enables_configured_provider(tmp_path):
    """Saving enabled synced lists auto-enables a configured provider so sync never stalls silently."""
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        client.put("/api/task-sync/providers/todoist", json={"api_token": "td_tok_123456", "enabled": False})
        res = client.put(
            "/api/task-sync/config",
            json={
                "enabled": True,
                "synced_lists": [{
                    "provider": "todoist",
                    "external_list_id": "p1",
                    "external_list_name": "Inbox",
                    "enabled": True,
                    "target_mode": "dedicated",
                }],
            },
        )
        assert res.status_code == 200
        assert res.json()["providers"]["todoist"]["enabled"] is True

        # Also test PATCH /api/tasks/{id} endpoint
        db = app.state.db
        db.upsert_task({
            "id": "t_api_1",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Old title",
            "clean_text": "Old title",
            "status": "open",
            "fingerprint": "fp_api_1",
        })
        patch_res = client.patch("/api/tasks/t_api_1", json={"text": "Updated title"})
        assert patch_res.status_code == 200
        assert patch_res.json()["text"] == "Updated title"
        assert db.get_task("t_api_1")["clean_text"] == "Updated title"

        del_res = client.delete("/api/tasks/t_api_1")
        assert del_res.status_code == 200
        assert db.get_task("t_api_1")["status"] == "deleted"
        assert client.get("/api/tasks").json() == []



async def test_I4_E1_E2_E3_E4_B2_B3_B4_provider_owns_linked_task(tmp_path):
    import asyncio

    from rmcompanion.tasks.models import RoutingTarget

    settings, db, _, _, extractor, editor, sync = _build_env(tmp_path)
    provider = InMemoryProvider("todoist", [])
    svc = TaskSyncService(db, editor, sync, extractor, settings, lambda *_: provider)
    target = RoutingTarget(provider="todoist", external_list_id="work")
    task = extractor.extract_from_typed_page("doc", 0, "* Write draft")[0]
    results = await asyncio.gather(*(svc.push_task_to_external(task, target) for _ in range(3)))
    assert results.count(True) == len(provider.created_calls) == 1
    rescanned = extractor.extract_from_typed_page("doc", 0, "[x] Rewrite draft")[0]
    assert rescanned["id"] == task["id"] and rescanned["clean_text"] == "Write draft"
    await svc.flush_pending_external_actions()
    assert provider.status_calls == [("work", rescanned["external_id"], True)]
    extractor.extract_from_typed_page("doc", 0, "")
    assert provider.delete_calls == [] and db.get_task(task["id"])["status"] == "completed"


async def test_N5_N6_N10_B5_B6_B10_stale_print_and_tablet_edits(tmp_path):
    import hashlib

    settings, db, blobs, _, ex, editor, sync = _build_env(tmp_path)
    provider = InMemoryProvider("todoist", [])
    svc = TaskSyncService(db, editor, sync, ex, settings, lambda *_: provider)
    svc.update_sync_settings(handwritten_routing={"enabled": True, "default_target": {
        "provider": "todoist", "external_list_id": "work", "external_list_name": "Work"}})
    result = editor.append_task_to_tasks_notebook("Buy milk")
    tid, doc_id = result["task_id"], result["id"]
    await svc.push_pending_handwritten_tasks()
    # Provider completed this after the engine printed an open box.
    db.set_task_status(tid, "completed", mark_pending=False)
    await svc.handle_generated_notebook_strokes(doc_id, [0])
    assert provider.status_calls == [] and db.get_task(tid)["status"] == "completed"

    def replace_page(text):
        doc = db.get_document(doc_id)
        file_id = f"{doc_id}/{doc['pages'][0]['page_id']}.rm"
        data = build_rm_text_blocks(text)
        digest = hashlib.sha256(data).hexdigest()
        blobs.put(digest, data)
        db.set_document_files(doc["doc_hash"], [{**f, "blob_hash": digest, "size": len(data)}
                                               if f["file_id"] == file_id else f for f in doc["files"]])

    db.set_task_status(tid, "open", mark_pending=False)
    original = editor.get_page_typed_text(doc_id)
    replace_page(original.replace("[ ] Buy milk", "[x] Buy milk\nBuy bread\n**Heading**"))
    await svc.handle_generated_notebook_strokes(doc_id, [0])
    assert len(provider.status_calls) == 1 and provider.status_calls[0][-1] is True
    assert [c["title"] for c in provider.created_calls] == ["Buy milk", "Buy bread"]
    assert "Buy milk" not in editor.get_page_typed_text(doc_id)
    # Notebook-only mode may print a completed box. Unticking that exact print reopens it.
    svc.update_sync_settings(handwritten_routing={"enabled": False})
    local = editor.append_task_to_tasks_notebook("Call Amy")
    db.set_task_status(local["task_id"], "completed")
    await svc.rebuild_task_notebooks()
    checked = editor.get_page_typed_text(doc_id)
    assert "[x] Call Amy" in checked
    replace_page(checked.replace("[x] Call Amy", "[ ] Call Amy"))
    await svc.handle_generated_notebook_strokes(doc_id, [0])
    assert db.get_task(local["task_id"])["status"] == "open"


def test_R6_N7_E7_B7_handover_preserves_links_and_tombstones(tmp_path):
    source = create_app(settings=Settings(data_dir=tmp_path / "src"))
    dest = create_app(settings=Settings(data_dir=tmp_path / "dest", task_engine=False))
    provider = InMemoryProvider("todoist", [])
    with TestClient(source) as api, TestClient(dest) as other:
        for app, client in [(source, api), (dest, other)]:
            app.state.task_sync_service._provider_factory = lambda *_: provider
            client.put("/api/task-sync/config", json={"handwritten_routing": {"enabled": True, "default_target": {
                "provider": "todoist", "external_list_id": "work"}}}).raise_for_status()
        for tid in ["meeting-a", "meeting-b"]:
            api.post("/api/tasks", json={"text": tid, "id": tid}).raise_for_status()
        api.patch("/api/tasks/meeting-a", json={"text": "Edited"}).raise_for_status()
        api.delete("/api/tasks/meeting-b").raise_for_status()
        api.put("/api/tasks/engine", json={"enabled": False}).raise_for_status()
        data = api.get("/api/tasks/export").json()
        assert other.post("/api/tasks/import", json=data).json() == {"imported": 2}
        assert other.post("/api/tasks/import", json=data).json() == {"imported": 0}
        other.put("/api/tasks/engine", json={"enabled": True}).raise_for_status()
        assert other.post("/api/task-sync/sync").json()["pushed"] == 0
        assert len(provider.created_calls) == 2
        assert other.get("/api/tasks").json()[0]["clean_text"] == "Edited"
        assert dest.state.db.get_task("meeting-b")["status"] == "deleted"


async def test_E8_E9_remote_deletion_and_unfollowed_projects(tmp_path):
    settings, db, _, _, ex, editor, sync = _build_env(tmp_path)
    set_tasks_notebook_sync(db, False)
    remote = ExternalTask(provider="todoist", list_id="work", external_id="one", title="Write notes")
    provider = InMemoryProvider("todoist", [], [remote])
    svc = TaskSyncService(db, editor, sync, ex, settings, lambda *_: provider)
    lists = [{"provider": "todoist", "external_list_id": "work", "external_list_name": "Work"}]
    svc.update_sync_settings(synced_lists=lists)
    await svc.sync_all()
    task = db.list_tasks()[0]
    assert task["external_id"] == "one" and db.list_documents() == []
    svc.update_sync_settings(synced_lists=[{**lists[0], "enabled": False}])
    assert db.count_open_tasks() == 0 and db.get_task(task["id"])["status"] == "open"
    svc.update_sync_settings(synced_lists=lists)
    del provider._tasks["one"]
    await svc.sync_all()
    assert db.get_task(task["id"])["status"] == "deleted"
    provider._tasks["one"] = remote
    await svc.sync_all()
    assert db.list_tasks() == []


async def test_I4_todoist_retry_reuses_successful_sync_command(tmp_path):
    from urllib.parse import parse_qs

    from rmcompanion.tasks.models import RoutingTarget

    settings, db, _, _, ex, editor, sync = _build_env(tmp_path)
    commands = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [], "next_cursor": None})
        assert request.url.path == "/api/v1/sync"
        [command] = json.loads(parse_qs(request.content.decode())["commands"][0])
        commands.append(command)
        if len(commands) == 1:
            raise httpx.ReadTimeout("lost response", request=request)
        return httpx.Response(200, json={"sync_status": {command["uuid"]: "ok"},
                                         "temp_id_mapping": {command["temp_id"]: "123"}})

    import pytest

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        provider = TodoistProvider("fake", http_client=http)
        svc = TaskSyncService(db, editor, sync, ex, settings, lambda *_: provider)
        task = ex.extract_from_typed_page("doc", 0, "* Send budget")[0]
        with pytest.raises(httpx.ReadTimeout):
            await svc.push_task_to_external(task, RoutingTarget(provider="todoist", external_list_id="work"))
        assert (await svc.push_pending_handwritten_tasks())["pushed"] == 1
        assert commands[0] == commands[1] and db.get_task(task["id"])["external_id"] == "123"


async def test_reprint_retires_old_pages_and_recovers_legacy_deletions(tmp_path):
    settings, db, blobs, _, extractor, editor, sync = _build_env(tmp_path)
    service = TaskSyncService(db, editor, sync, extractor, settings)
    captured = editor.append_task_to_tasks_notebook("Check the train times")
    doc_id = captured["id"]
    await service.rebuild_task_notebooks()

    def content():
        doc = db.get_document(doc_id)
        key = next(f["blob_hash"] for f in doc["files"] if f["file_id"] == f"{doc_id}.content")
        return json.loads(blobs.get(key))

    original = content()
    pid = original["pages"][0]
    rm = next(f for f in db.get_document(doc_id)["files"] if f["file_type"] == "rm")
    await service.rebuild_task_notebooks(force=True)
    assert content()["pages"] == [pid]
    assert rm in db.get_document(doc_id)["files"]

    # A pre-upgrade version the tablet already deleted. A subsequent old-style
    # print forgot the page entirely, but the tablet still knows its identity.
    db.upsert_document({"id": doc_id, "doc_hash": "tablet-version", "visible_name": "Tasks"})
    deleted = [f"old-{i}" for i in range(110)]
    db.set_document_pages("tablet-version", [
        {"page_idx": i, "page_id": old, "deleted": True, "redir": -1} for i, old in enumerate(deleted)
    ])
    with db.connect() as conn:
        conn.execute("DELETE FROM sync_state WHERE key=?", (f"task_page_manifest:{doc_id}",))
    db.complete_open_tasks()
    await service.rebuild_task_notebooks()
    rebuilt = content()
    active = rebuilt["pages"]
    assert len(active) == 1
    by_id = {p["id"]: p for p in rebuilt["cPages"]["pages"]}
    assert all(by_id[old]["deleted"]["value"] for old in [pid, *deleted])
    assert "0 open" in editor.get_page_typed_text(doc_id)
    assert "[x] Check the train times" in editor.get_page_typed_text(doc_id)
    assert "[ ]" not in editor.get_page_typed_text(doc_id)

    # A device merge exposes a ghost page while task text and signature are
    # unchanged. Normal scheduled maintenance must still publish the repair.
    doc = db.get_document(doc_id)
    db.set_document_pages(doc["doc_hash"], [*doc["pages"], {
        "page_idx": 1, "page_id": deleted[0], "deleted": False, "redir": -1,
    }])
    sync.pushed_notebooks.clear()
    await service.rebuild_task_notebooks()
    assert sync.pushed_notebooks == [doc_id]
    assert content()["pages"] == active
    assert all(p.get("deleted", {}).get("value") for p in content()["cPages"]["pages"] if p["id"] not in active)
    await service.rebuild_task_notebooks()
    assert sync.pushed_notebooks == [doc_id]
