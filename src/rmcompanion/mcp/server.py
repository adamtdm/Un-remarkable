"""Model Context Protocol (MCP) server exposing reMarkable library tools to AI clients."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image

from rmcompanion import __version__
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.config import Settings, get_settings
from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.intelligence.handwriting import HandwritingConverter
from rmcompanion.intelligence.ask import ask_notes as run_ask_notes
from rmcompanion.intelligence.meetings import Segment, format_transcript_segments
from rmcompanion.intelligence.provider import NoAIProviderError
from rmcompanion.intelligence.task_extractor import TaskExtractor
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.task_role import task_role_lock

logger = logging.getLogger(__name__)


def create_mcp_server(
    db: Database | None = None,
    blob_store: BlobStore | None = None,
    exporter: Exporter | None = None,
    sync_engine: SyncEngine | None = None,
    task_extractor: TaskExtractor | None = None,
    notebook_editor: NotebookEditor | None = None,
    task_sync_service: Any = None,
    handwriting_converter: HandwritingConverter | None = None,
    settings: Settings | None = None,
) -> MCPServer:
    """Create and configure MCPServer instance with all reMarkable tools."""
    app_settings = settings or get_settings()
    app_db = db or Database(settings=app_settings)
    app_blobs = blob_store or BlobStore(settings=app_settings)
    app_exporter = exporter or Exporter(db=app_db, blob_store=app_blobs, settings=app_settings)
    app_editor = notebook_editor or NotebookEditor(
        db=app_db,
        blob_store=app_blobs,
        task_extractor=task_extractor,
    )
    app_handwriting = handwriting_converter or HandwritingConverter(
        app_db, app_blobs, getattr(sync_engine, "client", None) or RMCloudClient(settings=app_settings),
        app_exporter, app_settings, demo_mode_fn=lambda: bool(getattr(sync_engine, "demo_mode", False)),
    )

    # Write tools are async so cloud pushes can be scheduled on the running event loop.
    def _push(res: dict[str, Any]) -> None:
        if sync_engine:
            sync_engine.spawn(sync_engine.push_local_notebook(res["id"]))

    server = MCPServer(
        name="remarkable-companion",
        title="reMarkable Companion",
        description="Search, read, and inspect handwritten notebooks, PDFs, and notes mirrored from your reMarkable tablet.",
        version=__version__,
    )

    @server.tool(
        name="list_documents",
        description="List documents and folders in your reMarkable library. Optionally filter by parent folder. Respects excluded folders and files by default.",
    )
    def list_documents(
        parent_id: str = "",
        include_deleted: bool = False,
        file_type: str = "",
        include_excluded: bool = False,
    ) -> list[dict[str, Any]]:
        """List documents and folders.

        Args:
            parent_id: Folder UUID, or empty string "" for the root library.
            include_deleted: Whether to include documents currently in the trash.
            file_type: Optional filter: 'folder', 'notebook', 'pdf', or 'epub'.
            include_excluded: Whether to include documents and folders excluded from search and AI access (default False).
        """
        pid = parent_id if parent_id else ""
        ft = file_type if file_type else None
        docs = app_db.list_documents(parent_id=pid, include_deleted=include_deleted, file_type=ft)
        excluded_ids = app_db.get_all_excluded_ids()
        return [
            {
                "id": d["id"],
                "visible_name": d["visible_name"],
                "type": d["type"],
                "file_type": d["file_type"],
                "page_count": d["page_count"],
                "last_modified": d["last_modified"],
                "pinned": bool(d["pinned"]),
                "parent_id": d["parent_id"],
            }
            for d in docs
            if include_excluded or (d["id"] not in excluded_ids and not d.get("effective_exclude"))
        ]

    @server.tool(
        name="search",
        description="Search across all notebooks, typed text, tags, and PDF text in your reMarkable library. Excluded folders and files are strictly omitted.",
    )
    def search(query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Search your library.

        Args:
            query: Keywords or phrases to search for.
            limit: Maximum number of search results to return (default 20).
        """
        results = app_db.search(query=query, limit=limit, include_excluded=False)
        excluded_ids = app_db.get_all_excluded_ids()
        return [r for r in results if r.get("doc_id") not in excluded_ids]

    @server.tool(
        name="get_document",
        description="Get detailed metadata, page index list, and tags for a specific document.",
    )
    def get_document(doc_id: str) -> dict[str, Any]:
        """Get document details.

        Args:
            doc_id: UUID of the document.
        """
        if app_db.is_excluded_from_search(doc_id):
            raise ValueError(f"Document with ID {doc_id} is excluded from AI access")

        doc = app_db.get_document(doc_id)
        if not doc:
            raise ValueError(f"Document with ID {doc_id} was not found")

        # Exclude large internal file blobs list from general MCP payload
        return {
            "id": doc["id"],
            "visible_name": doc["visible_name"],
            "type": doc["type"],
            "file_type": doc["file_type"],
            "parent_id": doc["parent_id"],
            "last_modified": doc["last_modified"],
            "last_opened_page": doc["last_opened_page"],
            "pinned": bool(doc["pinned"]),
            "page_count": doc["page_count"],
            "tags": doc.get("tags", []),
            "pages": [
                {"page_idx": p["page_idx"], "page_id": p["page_id"], "redir": p.get("redir", -1)}
                for p in doc.get("pages", [])
                if not p.get("deleted")
            ],
        }

    @server.tool(
        name="get_page_text",
        description="Extract typed notes or PDF body text for a specific page of a document.",
    )
    def get_page_text(doc_id: str, page_idx: int = 0) -> dict[str, Any]:
        """Get text extracted from a page.

        Args:
            doc_id: UUID of the document.
            page_idx: 0-based page index.
        """
        if app_db.is_excluded_from_search(doc_id):
            raise ValueError(f"Document with ID {doc_id} is excluded from AI access")

        with app_db.connect() as conn:
            rows = conn.execute(
                "SELECT source, content FROM search_index WHERE doc_id = ? AND page_idx = ? AND source != 'title'",
                (doc_id, page_idx),
            ).fetchall()

        text_sections = [dict(r) for r in rows]
        combined = "\n\n".join(r["content"] for r in text_sections)
        return {
            "doc_id": doc_id,
            "page_idx": page_idx,
            "has_text": bool(combined),
            "text": combined,
            "sections": text_sections,
        }

    @server.tool(
        name="convert_handwriting",
        description="Convert handwriting on a notebook page or an entire notebook to text.",
    )
    async def convert_handwriting(
        doc_id: str,
        page_idx: int = 0,
        all_pages: bool = False,
        language: str = "",
    ) -> dict[str, Any]:
        """Convert handwritten strokes on a notebook page or entire notebook to text.

        Args:
            doc_id: UUID of the document.
            page_idx: 0-based page index (ignored when all_pages is True).
            all_pages: When True, convert every non-deleted page in the notebook.
            language: Optional language code such as en_US, en_GB, de_DE (default: the app's setting).
        """
        if app_db.is_excluded_from_search(doc_id):
            raise ValueError(f"Document with ID {doc_id} is excluded from AI access")

        doc = app_db.get_document(doc_id)
        if not doc or doc.get("deleted"):
            raise ValueError(f"Document with ID {doc_id} was not found")

        pages, engine = await app_handwriting.convert_document(
            doc_id, None if all_pages else page_idx, language=language,
        )
        result = {"doc_id": doc_id, "name": doc["visible_name"], "engine": engine}
        if all_pages:
            parts = [f"## Page {p['page_idx'] + 1}\n{p['text']}" for p in pages if p["text"]]
            return {**result, "pages": pages, "text": "\n\n".join(parts)}
        return {**result, **pages[0]}

    @server.tool(
        name="get_page_image",
        description="Render a page as a high-resolution PNG image for visual inspection and handwriting OCR.",
    )
    def get_page_image(doc_id: str, page_idx: int = 0, dark_mode: bool = False) -> Image:
        """Render a page as a PNG image.

        Args:
            doc_id: UUID of the document.
            page_idx: 0-based page index.
            dark_mode: Whether to render with dark mode colors (default False).
        """
        if app_db.is_excluded_from_search(doc_id):
            raise ValueError(f"Document with ID {doc_id} is excluded from AI access")

        png_bytes = app_exporter.render_page_png(doc_id, page_idx=page_idx, dark_mode=dark_mode)
        return Image(data=png_bytes, format="png")

    @server.tool(
        name="recent_changes",
        description="Get a list of documents that were modified or synced recently. Excluded documents and folders are omitted.",
    )
    def recent_changes(limit: int = 15) -> list[dict[str, Any]]:
        """List recently modified documents."""
        excluded_ids = app_db.get_all_excluded_ids()
        with app_db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, visible_name, type, file_type, last_modified, updated_at
                FROM documents
                WHERE deleted = 0 AND id NOT IN trashed_documents
                ORDER BY updated_at DESC, last_modified DESC
                LIMIT ?
                """,
                (limit * 2,),
            ).fetchall()
            results = [dict(r) for r in rows if r["id"] not in excluded_ids]
            return results[:limit]

    @server.tool(
        name="sync_status",
        description="Check current cloud sync status, generation number, and last sync timestamp.",
    )
    def sync_status() -> dict[str, Any]:
        """Get current synchronization status."""
        blob_count, blob_bytes = app_blobs.stats()
        return {
            "status": app_db.get_state("sync_status", "idle"),
            "last_sync_time": float(app_db.get_state("last_sync_time", "0")),
            "last_generation": int(app_db.get_state("last_generation", "0")),
            "last_root_hash": app_db.get_state("last_root_hash", ""),
            "last_error": app_db.get_state("sync_error", ""),
            "total_blobs": blob_count,
            "total_blob_bytes": blob_bytes,
        }

    @server.tool(
        name="list_tasks",
        description="List consolidated tasks extracted from notebooks and notes.",
    )
    def list_tasks(status: str = "open", doc_id: str = "") -> list[dict[str, Any]]:
        """List tasks.

        Args:
            status: Optional filter: 'open' or 'completed' (default 'open').
            doc_id: Optional document ID to filter tasks by source.
        """
        st = status if status in {"open", "completed"} else None
        did = doc_id if doc_id else None
        return app_db.list_tasks(status=st, doc_id=did)

    @server.tool(
        name="complete_task",
        description="Mark an action item or task as completed (also propagates to Google Tasks / Todoist / Notion when linked).",
    )
    async def complete_task(task_id: str) -> dict[str, Any]:
        """Mark task completed.

        Args:
            task_id: The ID of the task to complete.
        """
        with task_role_lock(app_db):
            if not app_db.task_engine_enabled:
                return {"ok": False, "error": "Task engine is disabled"}
            ok = app_db.set_task_status(task_id, "completed")
            propagated = False
            if ok:
                if task_sync_service:
                    propagated = await task_sync_service.propagate_task_status(task_id, "completed")
                    await task_sync_service.rebuild_task_notebooks(force=False)
                elif sync_engine:
                    sync_engine.refresh_tasks_notebook(app_editor)
            return {"ok": ok, "task_id": task_id, "status": "completed", "external_synced": propagated}

    @server.tool(
        name="sync_external_tasks",
        description="Run two-way synchronization between reMarkable tasks and connected external task apps (Google Tasks, Todoist, Notion).",
    )
    async def sync_external_tasks(force_notebooks: bool = False) -> dict[str, Any]:
        """Trigger a full two-way external task sync cycle.

        Args:
            force_notebooks: If True, force rebuild of synced tablet task notebooks even if unchanged.
        """
        if not task_sync_service:
            return {"ok": False, "error": "External task sync service is not initialized"}
        with task_role_lock(app_db):
            return await task_sync_service.sync_all(force_notebooks=force_notebooks)

    @server.tool(
        name="create_notebook",
        description="Create a new native reMarkable notebook with initial typed text.",
    )
    async def create_notebook(title: str, text: str = "", parent_id: str = "") -> dict[str, Any]:
        """Create a new notebook.

        Args:
            title: The visible title of the notebook.
            text: Initial typed content for the first page.
            parent_id: Optional parent folder UUID.
        """
        res = app_editor.create_notebook(title=title, initial_text=text, parent_id=parent_id)
        _push(res)
        return res

    @server.tool(
        name="append_task",
        description="Append an action item or task checkbox to the synced reMarkable Tasks notebook.",
    )
    async def append_task(text: str, notebook_title: str = "Tasks") -> dict[str, Any]:
        """Append a task to the Tasks notebook.

        Args:
            text: The task description to add (e.g. 'Order stylus replacement tips').
            notebook_title: Target notebook title (defaults to 'Tasks').
        """
        with task_role_lock(app_db):
            if task_sync_service:
                return await task_sync_service.capture_task(text, notebook_title)
            res = app_editor.append_task_to_tasks_notebook(task_text=text, notebook_title=notebook_title)
            if res.get("id"):
                _push(res)
            return res

    @server.tool(
        name="quick_capture",
        description="Quickly capture a note entry or action item to your reMarkable tablet.",
    )
    async def quick_capture(
        text: str,
        is_task: bool = True,
        notebook_title: str = "",
    ) -> dict[str, Any]:
        """Instantly capture a thought or task to the tablet.

        Args:
            text: The content to capture.
            is_task: Whether to format and append as an action item task checkbox (default True).
            notebook_title: Target notebook title (defaults to 'Tasks' for tasks, 'Quick Notes' for notes).
        """
        if is_task:
            return await append_task(text, notebook_title or "Tasks")
        else:
            title = notebook_title or "Quick Notes"
            res = app_editor.append_note_to_notebook(text=text, notebook_title=title)
            _push(res)
        return res

    @server.tool(
        name="update_page_text",
        description="Update or replace typed text on a specific page of a reMarkable notebook.",
    )
    async def update_page_text(doc_id: str, page_idx: int, text: str) -> dict[str, Any]:
        """Update typed text of a page.

        Args:
            doc_id: UUID of the notebook document.
            page_idx: Zero-based page index.
            text: The full new typed text for the page.
        """
        res = app_editor.update_page_typed_text(doc_id=doc_id, page_idx=page_idx, text=text)
        doc = app_db.get_document(doc_id)
        if sync_engine and doc:
            sync_engine.spawn(sync_engine.push_local_notebook(doc_id))
        return res

    @server.tool(
        name="list_folders",
        description="List all folders in the reMarkable library including full nesting paths and hierarchy. Excluded folders and their children are omitted.",
    )
    def list_folders() -> list[dict[str, Any]]:
        """List folders with hierarchical path, depth, and IDs."""
        folders = app_db.get_folder_tree()
        excluded_ids = app_db.get_all_excluded_ids()
        return [f for f in folders if f.get("id") not in excluded_ids]

    @server.tool(
        name="create_folder",
        description="Create a new folder or nested subfolder in the reMarkable library.",
    )
    async def create_folder(name: str, parent_id: str = "") -> dict[str, Any]:
        """Create a folder.

        Args:
            name: Folder visible name.
            parent_id: Optional parent folder UUID for nested folders, or empty string for root.
        """
        folder = app_editor.create_folder(name=name, parent_id=parent_id)
        if sync_engine:
            sync_engine.spawn(sync_engine.create_remote_folder(folder["id"], name, parent_id))
        return folder

    @server.tool(
        name="move_document",
        description="Move a document or folder to another folder or back to root in the reMarkable library.",
    )
    async def move_document(doc_id: str, parent_id: str = "") -> dict[str, Any]:
        """Move document or folder.

        Args:
            doc_id: UUID of document or folder to move.
            parent_id: Target folder UUID, or empty string "" for root library.
        """
        res = app_editor.move_document(doc_id=doc_id, new_parent_id=parent_id)
        if sync_engine:
            sync_engine.spawn(sync_engine.move_remote_document(doc_id, parent_id))
        return res

    @server.tool(
        name="move_documents",
        description="Bulk-move multiple documents or folders to a destination folder (or root '') in a single batched cloud update.",
    )
    async def move_documents(doc_ids: list[str], parent_id: str = "") -> dict[str, Any]:
        """Move multiple documents or folders to one destination folder.

        Args:
            doc_ids: List of document or folder UUIDs to move.
            parent_id: Target folder UUID, or empty string "" for root library.
        """
        res = app_editor.move_documents(doc_ids=doc_ids, new_parent_id=parent_id)
        moved_pairs = [(m["id"], m["parent_id"]) for m in res.get("moved", [])]
        if sync_engine and moved_pairs:
            sync_engine.spawn(sync_engine.move_remote_documents(moved_pairs))
        return res

    @server.tool(
        name="delete_document",
        description="Delete a document or folder (and all nested contents) from the reMarkable library.",
    )
    async def delete_document(doc_id: str) -> dict[str, Any]:
        """Delete document or folder.

        Args:
            doc_id: UUID of document or folder to delete.
        """
        res = app_editor.delete_document(doc_id=doc_id)
        if sync_engine:
            sync_engine.spawn(sync_engine.delete_remote_document(doc_id))
        return res

    @server.tool(
        name="ask_notes",
        description="Answer a question from the user's notes and PDFs, citing documents and pages (runs Ask).",
    )
    async def ask_notes(question: str) -> dict[str, Any]:
        """Answer a question using indexed notes and PDFs.

        Args:
            question: The question to answer.
        """
        if not question or not question.strip():
            raise ValueError("Question must not be empty")
        try:
            res = await run_ask_notes(app_db, question)
        except NoAIProviderError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "answer": res["answer"],
            "sources": [
                {
                    "doc_id": s["doc_id"],
                    "name": s["title"],
                    "page_idx": s["page_idx"],
                    "excerpt": s["snippet"],
                }
                for s in res["sources"]
            ],
        }

    @server.tool(
        name="list_meetings",
        description="Meetings processed by the companion, newest first.",
    )
    def list_meetings(limit: int = 20) -> list[dict[str, Any]]:
        """List meetings, newest first.

        Args:
            limit: How many meetings to return (default 20).
        """
        out: list[dict[str, Any]] = []
        for row in app_db.list_meetings(limit=max(1, limit)):
            duration = 0
            try:
                started = datetime.fromisoformat(row["started_at"])
                ended = datetime.fromisoformat(row["ended_at"])
                duration = max(0, int((ended - started).total_seconds()))
            except (TypeError, ValueError):
                pass
            item: dict[str, Any] = {
                "meeting_id": row["id"],
                "title": row["title"],
                "started": row["started_at"],
                "duration_seconds": duration,
                "status": row["status"],
                "has_ai_notes": row["status"] == "done",
            }
            if row.get("doc_id"):
                item["doc_id"] = row["doc_id"]
            out.append(item)
        return out

    @server.tool(
        name="get_meeting",
        description="A recorded meeting's AI notes, typed notes and transcript.",
    )
    def get_meeting(meeting_id: str) -> dict[str, Any]:
        """Get full details for a meeting.

        Args:
            meeting_id: Meeting ID.
        """
        meeting = app_db.get_meeting(meeting_id)
        if not meeting:
            raise ValueError("No such meeting")
        segments = [
            Segment(speaker=s["speaker"], start=float(s["start"]), text=s["text"])
            for s in (meeting.get("transcript") or [])
            if isinstance(s, dict) and s.get("speaker") and s.get("text")
        ]
        result: dict[str, Any] = {
            "meeting_id": meeting["id"],
            "title": meeting["title"],
            "started": meeting["started_at"],
            "status": meeting["status"],
            "ai_notes": meeting.get("markdown") or "",
            "my_notes": meeting.get("notes") or "",
            "transcript": format_transcript_segments(segments),
        }
        if meeting.get("summary") is not None:
            result["summary"] = meeting["summary"]
        if meeting.get("doc_id"):
            result["doc_id"] = meeting["doc_id"]
        if meeting.get("error"):
            result["error"] = meeting["error"]
        return result

    return server
