"""Companion API v1 tasks and external task-sync routes."""

from __future__ import annotations

import hashlib
import logging
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from rmcompanion.intelligence.task_extractor import (
    TASKS_NOTEBOOK_STATE_KEY,
    TaskExtractor,
    set_tasks_notebook_sync,
    tasks_notebook_sync_enabled,
)
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.task_role import task_role_lock
from rmcompanion.tasks.handover import TaskStore
from rmcompanion.tasks.models import ProviderKind, RoutingTarget
from rmcompanion.tasks.sync_service import TaskSyncService

logger = logging.getLogger(__name__)


class TaskStatusRequest(BaseModel):
    status: str


class UpdateTaskRequest(BaseModel):
    text: str


class TasksNotebookSyncRequest(BaseModel):
    enabled: bool


class TaskSyncProviderUpdateRequest(BaseModel):
    enabled: bool | None = None
    api_token: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    use_folder: bool | None = None
    folder_name: str | None = None
    clear_credentials: bool = False


class TaskSyncConfigUpdateRequest(BaseModel):
    enabled: bool | None = None
    sync_interval_minutes: int | None = None
    synced_lists: list[dict[str, Any]] | None = None
    handwritten_routing: dict[str, Any] | None = None
    provider_folders: dict[str, dict[str, Any]] | None = None


class GoogleOAuthStartRequest(BaseModel):
    redirect_uri: str = ""


class GoogleOAuthExchangeRequest(BaseModel):
    code: str
    redirect_uri: str = ""


class TaskSyncTriggerRequest(BaseModel):
    force_notebooks: bool = False


class PushSingleTaskRequest(BaseModel):
    provider: ProviderKind | None = None
    external_list_id: str = ""
    external_list_name: str = ""


class ExportTasksNotebookRequest(BaseModel):
    notebook_title: str = "Tasks"


class CreateTaskItemRequest(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=256)
    text: str
    notebook_title: str = "Tasks"
    provider: ProviderKind | None = None
    external_list_id: str = ""
    external_list_name: str = ""


async def create_task_item(
    db: Database,
    tss: TaskSyncService,
    payload: CreateTaskItemRequest,
) -> dict[str, Any]:
    """Append a single task checkbox to the Tasks notebook, deliver externally if routed, and push to cloud."""
    if not payload.text.strip():
        raise HTTPException(status_code=400, detail="Task text cannot be empty")
    if payload.id:
        existing = db.get_task(payload.id)
        if existing:
            if existing["fingerprint"] != hashlib.sha256(f"capture-id:{payload.id}".encode()).hexdigest():
                raise HTTPException(409, "Task ID already belongs to another task")
            return {"ok": True, "result": {"task_id": payload.id, "external_pushed": 0}}
    try:
        target = None
        if payload.provider and payload.external_list_id:
            target = RoutingTarget(
                provider=payload.provider,
                external_list_id=payload.external_list_id,
                external_list_name=payload.external_list_name,
            )
        res = await tss.capture_task(payload.text, payload.notebook_title, payload.id, target)
        return {"ok": True, "result": res}
    except Exception as e:
        logger.error("Failed to append task item: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


def get_task_router(
    db: Database,
    sync_engine: SyncEngine,
    task_sync_service: TaskSyncService,
    task_extractor: TaskExtractor | None = None,
) -> APIRouter:
    """Create the FastAPI router for tasks and external task-sync endpoints."""
    r = APIRouter(prefix="/api")
    tss = task_sync_service

    async def require_engine():
        with task_role_lock(db):
            if not db.task_engine_enabled:
                raise HTTPException(409, "This container's task engine is disabled")
            yield

    @r.get("/tasks/engine")
    def get_task_engine() -> dict[str, bool]:
        return {"engine": db.task_engine_enabled}

    @r.put("/tasks/engine")
    async def put_task_engine(payload: TasksNotebookSyncRequest) -> dict[str, bool]:
        try:
            with task_role_lock(db, exclusive=True):
                if payload.enabled and not db.task_engine_enabled:
                    db.set_state("task_last_library_scan", "0")
                db.set_state("task_engine", "on" if payload.enabled else "off")
        except BlockingIOError:
            raise HTTPException(409, "Task work is in progress. Retry after it finishes.")
        return {"engine": db.task_engine_enabled}

    @r.get("/tasks/export")
    def export_task_store() -> TaskStore:
        return TaskStore.read(db)

    @r.post("/tasks/import")
    def import_task_store(payload: TaskStore) -> dict[str, int]:
        try:
            with task_role_lock(db, exclusive=True):
                if db.task_engine_enabled:
                    raise HTTPException(409, "Turn off the task engine before importing its store")
                return {"imported": payload.restore(db)}
        except (ValueError, BlockingIOError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @r.get("/tasks")
    def list_tasks(
        status: str | None = None,
        doc_id: str | None = None,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """List tasks extracted from notebooks, handwritten notes, and synced external lists."""
        return db.list_tasks(status=status, doc_id=doc_id, external_provider=provider)

    @r.get("/tasks/notebook-sync")
    def get_tasks_notebook_sync() -> dict[str, Any]:
        """Whether this server maintains the Tasks notebook on the tablet."""
        return {"enabled": tasks_notebook_sync_enabled(db)}

    @r.put("/tasks/notebook-sync")
    async def put_tasks_notebook_sync(payload: TasksNotebookSyncRequest) -> dict[str, Any]:
        """Switch Tasks notebook maintenance on or off (off when another app maintains it)."""
        set_tasks_notebook_sync(db, payload.enabled)
        with task_role_lock(db):
            if payload.enabled and db.task_engine_enabled:
                await tss.rebuild_task_notebooks(force=True)
        return {"enabled": payload.enabled}

    @r.post("/tasks/complete-all", dependencies=[Depends(require_engine)])
    async def complete_all_tasks() -> dict[str, Any]:
        """Mark every open task completed, propagate to external apps, and refresh tablet notebooks."""
        open_tasks = db.list_tasks(status="open")
        count = db.complete_open_tasks()
        # Print the saved state before potentially hundreds of sequential provider calls.
        # Running this even on a retry gives a previously failed upload another chance.
        await tss.rebuild_task_notebooks()
        for t in open_tasks:
            if t.get("external_id"):
                await tss.propagate_task_status(t["id"], "completed")
        return {"ok": True, "completed": count}

    @r.post("/tasks/{task_id}/status", dependencies=[Depends(require_engine)])
    async def update_task_status(task_id: str, payload: TaskStatusRequest) -> dict[str, Any]:
        """Update task completion status, propagate to external provider, and refresh tablet notebooks."""
        if payload.status not in ("open", "completed"):
            raise HTTPException(422, "Status must be open or completed")
        ok = db.set_task_status(task_id, payload.status)
        if not ok:
            raise HTTPException(status_code=404, detail="Task not found")
        propagated = await tss.propagate_task_status(task_id, payload.status)
        await tss.rebuild_task_notebooks(force=False)
        return {"ok": True, "task_id": task_id, "status": payload.status, "external_synced": propagated}

    @r.patch("/tasks/{task_id}", dependencies=[Depends(require_engine)])
    async def update_task_text(task_id: str, payload: UpdateTaskRequest) -> dict[str, Any]:
        """Rename a task, propagate the edit to any linked external app, and refresh tablet notebooks."""
        clean = payload.text.strip()
        if not clean:
            raise HTTPException(status_code=400, detail="Task text cannot be empty")
        ok = db.update_task_text(task_id, clean)
        if not ok:
            raise HTTPException(status_code=404, detail="Task not found")
        propagated = await tss.propagate_task_update(task_id)
        await tss.rebuild_task_notebooks(force=False)
        return {"ok": True, "task_id": task_id, "text": clean, "external_synced": propagated}

    @r.delete("/tasks/{task_id}", dependencies=[Depends(require_engine)])
    async def delete_task(task_id: str) -> dict[str, Any]:
        """Soft-delete a task (tombstone), delete from any linked external app, and refresh tablet notebooks."""
        ok = db.delete_task(task_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Task not found")
        propagated = await tss.propagate_task_delete(task_id)
        await tss.rebuild_task_notebooks(force=False)
        return {"ok": True, "task_id": task_id, "external_deleted": propagated}

    @r.post("/tasks/scan/{doc_id}", dependencies=[Depends(require_engine)])
    async def scan_doc_tasks(doc_id: str) -> dict[str, Any]:
        """Trigger task extraction for a single document and deliver new tasks externally if configured."""
        if not task_extractor:
            raise HTTPException(status_code=503, detail="Task extractor not initialized")
        tasks = await task_extractor.scan_document_for_tasks(doc_id)
        push_res = await tss.push_pending_handwritten_tasks()
        await tss.flush_pending_external_actions()
        await tss.rebuild_task_notebooks(force=False)
        return {
            "ok": True,
            "doc_id": doc_id,
            "tasks_found": len(tasks),
            "tasks_pushed": push_res.get("pushed", 0),
            "tasks": tasks,
        }

    @r.post("/tasks/scan-all", dependencies=[Depends(require_engine)])
    async def scan_all_tasks() -> dict[str, Any]:
        """Scan all non-excluded documents for to-do items and deliver new tasks externally."""
        if not task_extractor:
            raise HTTPException(status_code=503, detail="Task extractor not initialized")
        docs = db.list_documents()
        total_found = 0
        for doc in docs:
            if doc.get("type") != "CollectionType" and not doc.get("deleted") and not doc.get("exclude_from_search"):
                tasks = await task_extractor.scan_document_for_tasks(doc["id"])
                total_found += len(tasks)
        push_res = await tss.push_pending_handwritten_tasks()
        await tss.flush_pending_external_actions()
        await tss.rebuild_task_notebooks(force=False)
        return {"ok": True, "tasks_found": total_found, "tasks_pushed": push_res.get("pushed", 0)}

    # --- External Task Sync (Google Tasks, Todoist, Notion) ---

    @r.get("/task-sync/config")
    def get_task_sync_config() -> dict[str, Any]:
        """Return external task sync configuration (secrets masked)."""
        return tss.get_public_config()

    @r.put("/task-sync/config")
    async def update_task_sync_config(payload: TaskSyncConfigUpdateRequest) -> dict[str, Any]:
        """Update synced lists, provider folder settings, handwritten routing rules, and sync interval."""
        try:
            return tss.update_sync_settings(
                enabled=payload.enabled,
                sync_interval_minutes=payload.sync_interval_minutes,
                synced_lists=payload.synced_lists,
                handwritten_routing=payload.handwritten_routing,
                provider_folders=payload.provider_folders,
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.put("/task-sync/providers/{provider}")
    def update_task_sync_provider(provider: ProviderKind, payload: TaskSyncProviderUpdateRequest) -> dict[str, Any]:
        """Configure credentials, folder toggle, or enable/disable Google Tasks, Todoist, or Notion."""
        return tss.update_provider_credentials(
            provider,
            enabled=payload.enabled,
            api_token=payload.api_token,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
            redirect_uri=payload.redirect_uri,
            use_folder=payload.use_folder,
            folder_name=payload.folder_name,
            clear_credentials=payload.clear_credentials,
        )

    @r.post("/task-sync/providers/{provider}/test", dependencies=[Depends(require_engine)])
    async def test_task_sync_provider(provider: ProviderKind) -> dict[str, Any]:
        """Test connectivity and credentials for an external task provider."""
        try:
            return await tss.test_provider(provider)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.get("/task-sync/providers/{provider}/lists", dependencies=[Depends(require_engine)])
    async def list_task_sync_provider_lists(provider: ProviderKind) -> list[dict[str, Any]]:
        """Fetch available lists, Todoist projects, or Notion databases from a connected provider."""
        try:
            lists = await tss.fetch_provider_lists(provider)
            return [item.model_dump() for item in lists]
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/task-sync/google/auth-url", dependencies=[Depends(require_engine)])
    def start_google_tasks_oauth(request: Request, payload: GoogleOAuthStartRequest | None = None) -> dict[str, str]:
        """Generate a Google Tasks OAuth2 consent URL."""
        base = str(request.base_url).rstrip("/")
        default_redirect = (payload.redirect_uri.strip() if payload else "") or f"{base}/api/task-sync/google/callback"
        try:
            return tss.start_google_oauth(default_redirect_uri=default_redirect)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.get("/task-sync/google/callback", dependencies=[Depends(require_engine)])
    async def google_tasks_oauth_callback(
        code: str = "",
        state: str = "",
        error: str = "",
    ) -> RedirectResponse:
        """Handle Google OAuth2 redirect, store refresh token, and return to Settings."""
        if error:
            return RedirectResponse(url=f"/?view=settings&google_tasks_error={quote(error)}#settings-task-sync")
        if not code:
            return RedirectResponse(url="/?view=settings&google_tasks_error=missing_code#settings-task-sync")
        try:
            await tss.complete_google_oauth(code=code, state=state, verify_state=True)
            return RedirectResponse(url="/?view=settings&google_tasks=connected#settings-task-sync")
        except Exception as e:
            logger.warning("Google Tasks OAuth callback failed: %s", e)
            return RedirectResponse(url=f"/?view=settings&google_tasks_error={quote(str(e)[:200])}#settings-task-sync")

    @r.post("/task-sync/google/exchange-code", dependencies=[Depends(require_engine)])
    async def google_tasks_manual_exchange(payload: GoogleOAuthExchangeRequest) -> dict[str, Any]:
        """Manual fallback: exchange a pasted authorization code or full callback URL for Google Tasks tokens."""
        raw = payload.code.strip()
        code = raw
        if raw.startswith(("http://", "https://")):
            qs = parse_qs(urlparse(raw).query)
            code = (qs.get("code") or [""])[0]
        if not code:
            raise HTTPException(status_code=400, detail="Authorization code is required")
        try:
            return await tss.complete_google_oauth(
                code=code,
                redirect_uri_override=payload.redirect_uri,
                verify_state=False,
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/task-sync/sync", dependencies=[Depends(require_engine)])
    async def trigger_external_task_sync(payload: TaskSyncTriggerRequest | None = None) -> dict[str, Any]:
        """Run a full two-way sync between Google Tasks / Todoist / Notion and reMarkable."""
        try:
            force_nb = bool(payload.force_notebooks) if payload else False
            return await tss.sync_all(force_notebooks=force_nb)
        except Exception as e:
            logger.error("External task sync failed: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/task-sync/push/{task_id}", dependencies=[Depends(require_engine)])
    async def push_single_task_external(task_id: str, payload: PushSingleTaskRequest | None = None) -> dict[str, Any]:
        """Manually deliver a single local task to its routed (or specified) external list."""
        task = db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        target = None
        if payload and payload.provider and payload.external_list_id:
            target = RoutingTarget(
                provider=payload.provider,
                external_list_id=payload.external_list_id,
                external_list_name=payload.external_list_name,
            )
        try:
            pushed = await tss.push_task_to_external(task, target_override=target)
            if pushed:
                await tss.rebuild_task_notebooks(force=False)
            return {"ok": True, "pushed": pushed, "task": db.get_task(task_id)}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/tasks/export-to-notebook", dependencies=[Depends(require_engine)])
    async def export_tasks_to_notebook_endpoint(payload: ExportTasksNotebookRequest) -> dict[str, Any]:
        """Consolidate open tasks into synced tablet notebook(s) and push to cloud."""
        try:
            if not tasks_notebook_sync_enabled(db):
                return {"ok": True, "result": {"id": "", "skipped": True, "notebook_sync": False}}
            notebooks = await tss.rebuild_task_notebooks(force=True, title=payload.notebook_title)
            doc_id = db.get_state(TASKS_NOTEBOOK_STATE_KEY)
            updated = notebooks["updated_notebooks"]
            result = next(n for n in updated if n["id"] == doc_id)
            if (not sync_engine.demo_mode and db.get_state(f"task_published_sig:{doc_id}") !=
                    db.get_state(f"task_notebook_sig:{doc_id}")):
                raise HTTPException(503, "Tasks notebook saved locally. Cloud upload is pending and will retry.")
            return {"ok": True, "result": {**result, "visible_name": result["title"], "updated_notebooks": updated}}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to export tasks to notebook: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/tasks", dependencies=[Depends(require_engine)])
    @r.post("/tasks/create-item", dependencies=[Depends(require_engine)])
    async def create_task_item_endpoint(payload: CreateTaskItemRequest) -> dict[str, Any]:
        """Append a single task checkbox to the Tasks notebook, deliver externally if routed, and push to cloud."""
        return await create_task_item(db, tss, payload)

    return r
