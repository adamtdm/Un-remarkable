"""REST API endpoints for reMarkable Companion."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from rmcompanion import __version__
from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.cloud.auth import AuthManager
from rmcompanion.config import Settings
from rmcompanion.converter.engine import (
    DEVICE_SPECS,
    IMAGE_TYPES,
    QUALITY_PROFILES,
    ConverterEngine,
)
from rmcompanion.converter.office import OFFICE_TYPES, office_to_pdf
from rmcompanion.delivery.manager import DeliveryManager
from rmcompanion.delivery.models import DeliverySettings
from rmcompanion.delivery.rss_directory import (
    CATEGORIES,
    POPULAR_FEEDS,
    PRESETS,
    discover_feed_url,
    search_popular_feeds,
    validate_feed,
)
from rmcompanion.demo import DemoManager
from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.index.text_indexer import TextIndexer
from rmcompanion.intelligence.task_extractor import TaskExtractor
from rmcompanion.reading import (
    document_highlights,
    highlights_markdown,
    table_of_contents,
)
from rmcompanion.render.epub import (
    EPUB_ITEM_CSP,
    EpubLimitError,
    EpubPathError,
    read_epub_item,
    read_epub_manifest,
)
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.task_role import task_role_lock
from rmcompanion.tasks.handover import TaskStore
from rmcompanion.tasks.models import ProviderKind, RoutingTarget
from rmcompanion.tasks.sync_service import TaskSyncService
from rmcompanion.web.intelligence import intelligence_router

logger = logging.getLogger(__name__)

_LIVE_MODELS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class RegisterCodeRequest(BaseModel):
    code: str


class ExcludeSearchRequest(BaseModel):
    exclude: bool


class ConvertDocRequest(BaseModel):
    quality_stop: int = 3
    split_spreads: bool = False
    manga_mode: bool = False
    device: str = "paper_pro"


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


class VisionSettingsRequest(BaseModel):
    provider: str = "gemini"
    api_key: str = ""
    model: str = "gemini-flash-lite-latest"
    base_url: str = ""
    force_refresh: bool = False
    handwriting_engine: str | None = None
    handwriting_language: str | None = None


class CreateNotebookRequest(BaseModel):
    title: str
    initial_text: str = ""
    parent_id: str = ""


class FeedValidateRequest(BaseModel):
    url: str


class UpdatePageTextRequest(BaseModel):
    text: str


class ImportMarkdownRequest(BaseModel):
    title: str
    markdown: str
    parent_id: str = ""


class ExportTasksNotebookRequest(BaseModel):
    notebook_title: str = "Tasks"


class CreateTaskItemRequest(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=256)
    text: str
    notebook_title: str = "Tasks"
    provider: ProviderKind | None = None
    external_list_id: str = ""
    external_list_name: str = ""


class CreateFolderRequest(BaseModel):
    name: str
    parent_id: str = ""


class QuickCaptureRequest(BaseModel):
    text: str
    is_task: bool = True
    notebook_title: str = ""
    provider: ProviderKind | None = None
    external_list_id: str = ""
    external_list_name: str = ""


class MoveDocumentRequest(BaseModel):
    parent_id: str = ""


class BulkMoveItem(BaseModel):
    doc_id: str
    parent_id: str = ""


class BulkMoveDocumentsRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    parent_id: str = ""
    moves: list[BulkMoveItem] = Field(default_factory=list)


class DocumentViewRequest(BaseModel):
    page_turn_mode: Literal["swipe", "tap", "both", "scroll"] | None = None
    fit_mode: Literal["fit-page", "fit-width"] | None = None
    page_dark_mode: bool | None = None
    two_page: bool | None = None
    rtl: bool | None = None
    cover_alone: bool | None = None
    bookmarks: list[int] | None = None


class UpdatePositionRequest(BaseModel):
    page_idx: int


class DemoModeRequest(BaseModel):
    enabled: bool
    reset: bool = False


def _safe_name(name: str, fallback: str) -> str:
    """Strip a document title down to characters safe for file names and headers."""
    return "".join(c for c in name if c.isalnum() or c in " ._-").strip() or fallback


def _validated_base_url(raw: str) -> str:
    """Normalise a caller-supplied vision base_url; empty means "use the saved one"."""
    url = (raw or "").strip().rstrip("/")
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=400, detail="base_url must be a valid http(s) URL")
    return url


def _same_vision_target(effective: dict[str, Any], provider: str, base_url: str) -> bool:
    """True when provider/base_url match the saved config, i.e. the saved API key may be reused."""
    saved_provider = (effective.get("provider") or "gemini").lower().strip()
    saved_base_url = (effective.get("base_url") or "").strip().rstrip("/")
    return provider == saved_provider and (not base_url or base_url == saved_base_url)


def get_router(
    db: Database,
    blob_store: BlobStore,
    auth: AuthManager,
    sync_engine: SyncEngine,
    exporter: Exporter,
    converter_engine: ConverterEngine | None = None,
    text_indexer: TextIndexer | None = None,
    task_extractor: TaskExtractor | None = None,
    notebook_editor: NotebookEditor | None = None,
    settings: Settings | None = None,
    delivery_manager: DeliveryManager | None = None,
    task_sync_service: TaskSyncService | None = None,
    demo_manager: DemoManager | None = None,
) -> APIRouter:
    r = APIRouter(prefix="/api")
    editor = notebook_editor or NotebookEditor(db=db, blob_store=blob_store, task_extractor=task_extractor)
    dm = delivery_manager or DeliveryManager(
        db=db,
        client=sync_engine.client,
        sync_engine=sync_engine,
        notebook_editor=editor,
    )
    tss = task_sync_service or TaskSyncService(
        db=db,
        editor=editor,
        sync_engine=sync_engine,
        task_extractor=task_extractor,
        settings=settings,
    )
    r.include_router(intelligence_router(tss))
    demo = demo_manager or DemoManager(
        db=db,
        blob_store=blob_store,
        exporter=exporter,
        sync_engine=sync_engine,
        settings=settings or db.settings,
    )

    def _markdown_download(md: str, name: str) -> Response:
        return Response(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{_safe_name(name, "highlights")}.md"'},
        )

    @r.get("/status")
    async def get_status(request: Request) -> dict[str, Any]:
        """System status, sync state, and auth status. Polled by the Docker healthcheck, so keep it cheap."""
        sync = sync_engine.status
        if request.state.auth_required and not request.state.authenticated:
            # Discovery must not reveal document names, file paths or upstream errors.
            sync.update(progress={}, last_error="", last_root_hash="")
        return {
            "contract": 1,
            "app": "container",
            "version": __version__,
            "auth_required": request.state.auth_required,
            "engine": db.task_engine_enabled,
            "capabilities": list(CAPABILITIES),
            "sync": sync,
            "demo_mode": sync_engine.demo_mode,
        }

    @r.get("/demo")
    def get_demo_status() -> dict[str, Any]:
        """Return Demo Mode state and summary counts."""
        return demo.status()

    @r.post("/demo")
    async def set_demo_mode(payload: DemoModeRequest) -> dict[str, Any]:
        """Enable, reset, or disable isolated Demo Mode (100% reversible)."""
        if payload.enabled:
            return await demo.enable(reset=payload.reset)
        return await demo.disable()

    @r.post("/auth/register")
    async def register_device(payload: RegisterCodeRequest) -> dict[str, Any]:
        """Register device with an 8-character one-time code."""
        if sync_engine.demo_mode:
            raise HTTPException(status_code=400, detail="Exit Demo Mode before pairing a reMarkable account")
        code = payload.code.strip()
        try:
            await auth.register_device(code)
            # Trigger immediate sync in background
            sync_engine.spawn(sync_engine.sync_once())
            return {"status": "ok", "message": "Device authenticated successfully"}
        except Exception as e:
            logger.error("Authentication failed: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/auth/logout")
    async def logout_device() -> dict[str, Any]:
        """Unlink tablet and clear auth tokens."""
        if sync_engine.demo_mode:
            raise HTTPException(status_code=400, detail="Exit Demo Mode before unlinking your reMarkable account")
        auth.clear_tokens()
        return {"status": "ok", "message": "Successfully unlinked device from reMarkable Cloud"}

    @r.post("/sync/trigger")
    async def trigger_sync() -> dict[str, Any]:
        """Manually trigger a sync cycle."""
        result = await sync_engine.sync_once()
        return result

    @r.get("/documents")
    def list_documents(
        parent_id: str = "",
        parent: str | None = None,
        include_deleted: bool = False,
        file_type: str | None = None,
        type: str | None = None,
        pinned: bool | None = None,
        all: bool = False,
    ) -> list[dict[str, Any]]:
        """List documents in a given folder, or across all folders when all=true."""
        effective_parent = parent if parent is not None else parent_id
        pid: str | None = None if all else (effective_parent if effective_parent else "")
        effective_file_type = file_type or type
        return db.list_documents(
            parent_id=pid,
            include_deleted=include_deleted,
            file_type=effective_file_type,
            pinned=pinned,
        )

    @r.get("/documents/continue-reading")
    def continue_reading(limit: int = 10) -> dict[str, Any]:
        """Books and comics most recently opened (on the tablet or here), for the Continue Reading shelf."""
        books = [
            d for d in db.list_documents(include_deleted=False)
            if d.get("type") == "DocumentType" and d.get("file_type") in ("pdf", "epub")
            and d.get("parent_id") != "trash" and str(d.get("last_opened") or "0").isdigit()
            and int(d.get("last_opened") or 0) > 0
            # Unfinished, and long enough to be "reading" (not a one-page crossword).
            and (d.get("page_count") or 0) > 2 and (d.get("last_opened_page") or 0) < d["page_count"] - 1
        ]
        books.sort(key=lambda d: int(d["last_opened"]), reverse=True)
        return {"documents": books[: max(1, min(limit, 50))]}

    @r.get("/folders")
    def list_folders() -> list[dict[str, Any]]:
        """Get all folders in the library with hierarchical path and depth."""
        folders = db.get_folder_tree()
        for f in folders:
            f["name"] = f.get("visible_name", "")
        return folders

    @r.post("/folders")
    async def create_folder(payload: CreateFolderRequest) -> dict[str, Any]:
        """Create a new folder in the library and push to reMarkable Cloud."""
        if not notebook_editor:
            raise HTTPException(status_code=503, detail="Notebook editor not available")
        try:
            folder = notebook_editor.create_folder(payload.name, payload.parent_id)
            sync_engine.spawn(sync_engine.create_remote_folder(folder["id"], payload.name, payload.parent_id))
            return {"status": "ok", "folder": folder}
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/documents/bulk-move")
    async def bulk_move_documents(payload: BulkMoveDocumentsRequest) -> dict[str, Any]:
        """Move multiple documents or folders in one local batch and one atomic cloud commit."""
        if not notebook_editor:
            raise HTTPException(status_code=503, detail="Notebook editor not available")
        if not payload.moves and not payload.doc_ids:
            raise HTTPException(status_code=400, detail="Provide at least one document ID to move")

        try:
            if payload.moves:
                move_pairs = [(m.doc_id, m.parent_id) for m in payload.moves]
                res = notebook_editor.move_documents_batch(move_pairs)
            else:
                res = notebook_editor.move_documents(payload.doc_ids, payload.parent_id)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        moved_pairs = [(m["id"], m["parent_id"]) for m in res.get("moved", [])]
        if moved_pairs:
            sync_engine.spawn(sync_engine.move_remote_documents(moved_pairs))

        return {"status": "ok", "result": res}

    @r.post("/documents/{doc_id}/move")
    async def move_document(doc_id: str, payload: MoveDocumentRequest) -> dict[str, Any]:
        """Move a document or folder to a target parent folder (or root "")."""
        if not notebook_editor:
            raise HTTPException(status_code=503, detail="Notebook editor not available")
        try:
            res = notebook_editor.move_document(doc_id, payload.parent_id)
            sync_engine.spawn(sync_engine.move_remote_document(doc_id, payload.parent_id))
            return {"status": "ok", "result": res}
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.delete("/documents/{doc_id}")
    async def delete_document(doc_id: str) -> dict[str, Any]:
        """Move a document or folder to Trash and push to reMarkable Cloud."""
        if not editor:
            raise HTTPException(status_code=503, detail="Notebook editor not available")
        try:
            res = editor.delete_document(doc_id)
            sync_engine.spawn(sync_engine.move_remote_document(doc_id, "trash"))
            return {"status": "ok", "result": res}
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))

    @r.post("/documents/{doc_id}/position")
    async def update_document_position(doc_id: str, payload: UpdatePositionRequest) -> dict[str, Any]:
        """Update last read page position for a document and push to reMarkable Cloud."""
        try:
            res = editor.update_document_position(doc_id, payload.page_idx)
            sync_engine.spawn(sync_engine.update_remote_position(doc_id, payload.page_idx))
            return {"status": "ok", "result": res}
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error("Failed to update position for %s: %s", doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/documents/{doc_id}")
    def get_document(doc_id: str) -> dict[str, Any]:
        """Get document metadata, pages, and version history."""
        doc = db.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        # Older clients use deleted to identify items moved to Trash.
        doc["deleted"] = doc["deleted"] or doc["parent_id"] == "trash"
        versions = db.list_versions(doc_id)
        doc["versions"] = versions
        doc.update(db.get_view_prefs(doc_id))
        return doc

    @r.post("/documents/{doc_id}/view")
    def set_document_view(doc_id: str, payload: DocumentViewRequest) -> dict[str, Any]:
        """Remember the web reader's choices for this document: spreads, reading direction, bookmarks."""
        if not db.get_document(doc_id):
            raise HTTPException(status_code=404, detail="Document not found")
        return {"ok": True, **db.set_view_prefs(doc_id, **payload.model_dump(exclude_none=True))}

    def _toc(doc: dict[str, Any]) -> list[dict[str, Any]]:
        source = next((f["blob_hash"] for f in doc.get("files", []) if f["file_id"].endswith((".pdf", ".epub"))), "")
        if not source:
            return []
        # Page mapping depends on the page list too, so key on the document hash as well.
        return db.cached(f"toc:{source}:{doc.get('doc_hash', '')}", lambda: table_of_contents(doc, blob_store))

    def _highlights(doc: dict[str, Any]) -> list[dict[str, Any]]:
        return db.cached(f"highlights:{doc.get('doc_hash', '')}", lambda: document_highlights(doc, blob_store))

    def _doc_or_404(doc_id: str) -> dict[str, Any]:
        doc = db.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        return doc

    def _epub_blob_path(doc: dict[str, Any]) -> Path:
        files = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        epub_key = next((k for k in files if k.endswith(".epub")), None)
        if not epub_key or not blob_store.has(files[epub_key]):
            raise HTTPException(status_code=404, detail="EPUB file not found for this document")
        path = blob_store.get_path(files[epub_key])
        if not path or not path.is_file():
            raise HTTPException(status_code=404, detail="EPUB file missing from blob store")
        return path

    @r.get("/documents/{doc_id}/epub/manifest")
    async def get_epub_manifest(doc_id: str) -> dict[str, Any]:
        """Return spine chapters, table of contents, and proportional chapter weights for an EPUB."""
        doc = _doc_or_404(doc_id)
        epub_path = _epub_blob_path(doc)
        has_pdf = any(f["file_id"].endswith(".pdf") and blob_store.has(f["blob_hash"]) for f in doc.get("files", []))
        try:
            manifest = await asyncio.to_thread(read_epub_manifest, epub_path)
        except EpubLimitError as e:
            raise HTTPException(status_code=413, detail=str(e))
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(status_code=422, detail=str(e))
        return {**manifest, "has_pdf": has_pdf}

    @r.get("/documents/{doc_id}/epub/item")
    async def get_epub_item(doc_id: str, path: str = Query(..., min_length=1)) -> Response:
        """Serve a single sanitised EPUB resource (XHTML, CSS, image, font) with restrictive CSP."""
        doc = _doc_or_404(doc_id)
        epub_path = _epub_blob_path(doc)
        try:
            content, media_type = await asyncio.to_thread(read_epub_item, epub_path, doc_id, path)
        except EpubPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except EpubLimitError as e:
            raise HTTPException(status_code=413, detail=str(e))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="EPUB item not found")
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Security-Policy": EPUB_ITEM_CSP,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "private, max-age=300",
            },
        )

    @r.get("/documents/{doc_id}/toc")
    async def get_toc(doc_id: str) -> dict[str, Any]:
        """The book's table of contents, with reader page numbers."""
        doc = _doc_or_404(doc_id)
        return {"toc": await asyncio.to_thread(_toc, doc)}

    @r.get("/documents/{doc_id}/highlights")
    async def get_document_highlights(doc_id: str, format: str = "json") -> Any:
        """Text highlighted on the tablet in this book. `format=md` downloads it as Markdown."""
        doc = _doc_or_404(doc_id)
        highlights = await asyncio.to_thread(_highlights, doc)
        if format == "md":
            md = highlights_markdown([(doc.get("visible_name", "Untitled"), highlights)])
            return _markdown_download(md, doc.get("visible_name", "highlights"))
        return {"highlights": highlights}

    @r.get("/highlights")
    async def get_all_highlights(format: str = "json") -> Any:
        """Highlights from every book, newest-read book first. `format=md` downloads Markdown."""

        def collect() -> list[dict[str, Any]]:
            books = []
            for d in db.list_documents(include_deleted=False):
                if d.get("type") != "DocumentType" or d.get("file_type") not in ("pdf", "epub"):
                    continue
                doc = db.get_document(d["id"])
                found = _highlights(doc) if doc else []
                if found:
                    books.append({"doc_id": d["id"], "title": d.get("visible_name", ""),
                                  "last_opened": d.get("last_opened", ""), "highlights": found})
            def _opened_sort_key(book: dict[str, Any]) -> int:
                raw_ts = str(book.get("last_opened") or "0").strip()
                return int(raw_ts) if raw_ts.isdigit() else 0

            books.sort(key=_opened_sort_key, reverse=True)
            return books

        books = await asyncio.to_thread(collect)
        if format == "md":
            return _markdown_download(highlights_markdown([(b["title"], b["highlights"]) for b in books]), "Highlights")
        return {"books": books}

    @r.post("/documents/{doc_id}/exclude-search")
    def set_exclude_search(doc_id: str, payload: ExcludeSearchRequest) -> dict[str, Any]:
        """Set search/OCR exclusion for a document or folder."""
        doc = db.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        affected = db.set_exclude_from_search(doc_id, payload.exclude)
        # If un-excluding, trigger re-indexing for all affected non-collection documents
        if not payload.exclude and text_indexer:
            for aff_id in affected:
                target_doc = db.get_document(aff_id)
                if (
                    target_doc
                    and not target_doc.get("deleted")
                    and target_doc.get("type") != "CollectionType"
                ):
                    try:
                        text_indexer.index_document(aff_id, target_doc.get("doc_hash", ""))
                    except Exception as e:
                        logger.warning("Failed to re-index %s: %s", aff_id, e)
        return {
            "ok": True,
            "doc_id": doc_id,
            "exclude_from_search": payload.exclude,
            "affected_count": len(affected),
        }

    @r.post("/documents/{doc_id}/indexing-toggle")
    def toggle_exclude_search(doc_id: str) -> dict[str, Any]:
        """Toggle current exclusion state for a document or folder."""
        doc = db.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        new_state = not doc.get("exclude_from_search", False)
        return set_exclude_search(doc_id, ExcludeSearchRequest(exclude=new_state))

    @r.api_route("/documents/{doc_id}/thumbnail", methods=["GET", "HEAD"])
    def get_document_thumbnail(
        doc_id: str,
        dark: bool = False,
        request: Request = None,
    ) -> Response:
        """Fast, lightweight thumbnail for document cards with ETag caching."""
        doc = db.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")

        doc_hash = doc.get("doc_hash", "")
        mode_tag = "dark" if dark else "light"
        etag = f'"{doc_hash}_{mode_tag}_v5"'

        if request:
            if_none_match = request.headers.get("if-none-match")
            if if_none_match and if_none_match == etag:
                return Response(
                    status_code=304,
                    headers={
                        "ETag": etag,
                        "Cache-Control": "public, max-age=604800, immutable",
                    },
                )

        try:
            png_bytes = exporter.render_thumbnail(doc_id, dark_mode=dark)
            content = b"" if (request and request.method == "HEAD") else png_bytes
            return Response(
                content=content,
                media_type="image/png",
                headers={
                    "ETag": etag,
                    "Cache-Control": "public, max-age=604800, immutable",
                    "Content-Length": str(len(png_bytes)),
                },
            )
        except Exception as e:
            logger.warning("Failed to render thumbnail for %s: %s", doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/thumbnails/clear-cache")
    def clear_thumbnails() -> dict[str, Any]:
        """Purge disk thumbnail cache to regenerate covers cleanly."""
        deleted = exporter.clear_thumbnail_cache()
        return {"ok": True, "deleted_count": deleted}

    @r.api_route("/documents/{doc_id}/pages/{page_idx}/svg", methods=["GET", "HEAD"])
    def get_page_svg(doc_id: str, page_idx: int = 0, dark: bool = False, request: Request = None) -> Response:
        """Render a single page to SVG."""
        try:
            svg = exporter.render_page_svg(doc_id, page_idx=page_idx, dark_mode=dark).encode("utf-8")
            # Pages change when the tablet syncs new ink, so revalidate every time (a 304 is cheap).
            headers = {"Cache-Control": "no-cache", "ETag": f'"{hashlib.sha1(svg).hexdigest()}"'}
            if request and request.headers.get("if-none-match") == headers["ETag"]:
                return Response(status_code=304, headers=headers)
            content = b"" if (request and request.method == "HEAD") else svg
            return Response(
                content=content,
                media_type="image/svg+xml",
                headers={**headers, "Content-Length": str(len(svg))},
            )
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Document not found")
        except Exception as e:
            logger.exception("Error rendering page %d for %s: %s", page_idx, doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.api_route("/documents/{doc_id}/pages/{page_idx}/png", methods=["GET", "HEAD"])
    def get_page_png(doc_id: str, page_idx: int = 0, dark: bool = False, request: Request = None) -> Response:
        """Render a single page to PNG."""
        try:
            png = exporter.render_page_png(doc_id, page_idx=page_idx, dark_mode=dark)
            content = b"" if (request and request.method == "HEAD") else png
            return Response(
                content=content,
                media_type="image/png",
                headers={
                    "Cache-Control": "no-cache",
                    "Content-Length": str(len(png)),
                },
            )
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Document not found")
        except Exception as e:
            logger.exception("Error rendering PNG for %s: %s", doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/documents/{doc_id}/export/pdf")
    def export_pdf(doc_id: str, dark: bool = False) -> Response:
        """Download document as annotated PDF."""
        try:
            pdf_bytes = exporter.export_annotated_pdf(doc_id, dark_mode=dark)
            doc = db.get_document(doc_id)
            clean_title = _safe_name(doc["visible_name"] if doc else "", "document")
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="{clean_title}.pdf"'},
            )
        except Exception as e:
            logger.exception("Error exporting PDF for %s: %s", doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/documents/{doc_id}/export/zip")
    def export_folder_zip(doc_id: str) -> FileResponse:
        """Download a folder or notebook hierarchy as a ZIP archive."""
        root_doc = db.get_document(doc_id)
        if not root_doc:
            raise HTTPException(status_code=404, detail="Document or folder not found")

        # Build on disk, not in RAM: a folder of comics can be several GB.
        fd, tmp_name = tempfile.mkstemp(suffix=".zip", dir=blob_store.settings.cache_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                visited_ids: set[str] = set()
                used_arcnames: set[str] = set()

                def _unique_arcname(base: str, ext: str = "") -> str:
                    candidate = f"{base}{ext}"
                    idx = 2
                    while candidate in used_arcnames:
                        candidate = f"{base} ({idx}){ext}"
                        idx += 1
                    used_arcnames.add(candidate)
                    return candidate

                def _add_to_zip(d: dict[str, Any], prefix: str) -> None:
                    did = d.get("id", "")
                    if not did or did in visited_ids:
                        return
                    visited_ids.add(did)
                    clean_name = _safe_name(d.get("visible_name", ""), "item")
                    if d.get("type") == "CollectionType":
                        folder_prefix = _unique_arcname(f"{prefix}{clean_name}", "/")
                        children = db.list_documents(parent_id=did)
                        if not children:
                            zf.writestr(folder_prefix, "")
                        for child in children:
                            _add_to_zip(child, folder_prefix)
                    else:
                        # Check for direct PDF or EPUB blob first for instant archival export
                        doc_files = db.get_document_files(did)
                        pdf_file = next((df for df in doc_files if df.get("file_id", "").endswith(".pdf")), None)
                        epub_file = next((df for df in doc_files if df.get("file_id", "").endswith(".epub")), None)

                        if pdf_file and blob_store.has(pdf_file["blob_hash"]):
                            p = blob_store.get_path(pdf_file["blob_hash"])
                            if p and p.is_file():
                                zf.write(p, arcname=_unique_arcname(f"{prefix}{clean_name}", ".pdf"), compress_type=zipfile.ZIP_STORED)
                                return
                        elif epub_file and blob_store.has(epub_file["blob_hash"]):
                            p = blob_store.get_path(epub_file["blob_hash"])
                            if p and p.is_file():
                                zf.write(p, arcname=_unique_arcname(f"{prefix}{clean_name}", ".epub"), compress_type=zipfile.ZIP_STORED)
                                return

                        # Handwritten notebook or document needing vector stroke rendering
                        try:
                            pdf_bytes = exporter.export_annotated_pdf(did)
                            zf.writestr(_unique_arcname(f"{prefix}{clean_name}", ".pdf"), pdf_bytes)
                        except Exception as err:
                            logger.warning("Could not render PDF for %s: %s", did, err)
                            for df in doc_files:
                                p = blob_store.get_path(df["blob_hash"])
                                if p and p.is_file():
                                    zf.write(p, arcname=_unique_arcname(f"{prefix}{clean_name}_{df['file_id']}"))

                if root_doc.get("type") == "CollectionType":
                    visited_ids.add(root_doc["id"])
                    children = db.list_documents(parent_id=root_doc["id"])
                    for child in children:
                        _add_to_zip(child, "")
                else:
                    _add_to_zip(root_doc, "")
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return FileResponse(
            tmp_path,
            media_type="application/zip",
            filename=f"{_safe_name(root_doc.get('visible_name', ''), 'archive')}.zip",
            background=BackgroundTask(tmp_path.unlink, missing_ok=True),
        )

    # --- Converter Endpoints ---

    @r.get("/converter/profiles")
    def get_converter_profiles() -> list[dict[str, Any]]:
        """List available quality slider profiles."""
        return [
            {
                "stop": p.stop,
                "name": p.name,
                "max_width": p.max_width,
                "max_height": p.max_height,
                "jpeg_quality": p.jpeg_quality,
                "description": p.description,
            }
            for p in QUALITY_PROFILES.values()
        ]

    @r.post("/documents/{doc_id}/convert")
    async def convert_library_doc(doc_id: str, payload: ConvertDocRequest) -> dict[str, Any]:
        """Start optimization job for an existing document in the library."""
        if not converter_engine:
            raise HTTPException(status_code=503, detail="Converter engine not initialized")
        try:
            job_id = await converter_engine.start_job_from_doc(
                doc_id=doc_id,
                quality_stop=payload.quality_stop,
                split_spreads=payload.split_spreads,
                manga_mode=payload.manga_mode,
                device=payload.device,
            )
            return {"ok": True, "job_id": job_id}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.exception("Failed to start convert job for %s: %s", doc_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/converter/upload")
    async def convert_upload(
        file: UploadFile = File(...),
        quality_stop: int = Form(3),
        split_spreads: bool = Form(False),
        manga_mode: bool = Form(False),
        device: str = Form("paper_pro"),
        parent_id: str = Form(""),
        profile: str | None = Form(None),
        push: bool = Form(True),
    ) -> dict[str, Any]:
        """Upload and convert an external document or image. push=false skips sending the result to the tablet."""
        if not converter_engine:
            raise HTTPException(status_code=503, detail="Converter engine not initialized")
        try:
            file_bytes = await file.read()
            job_id = await converter_engine.start_job_from_upload(
                filename=file.filename or "upload.pdf",
                input_bytes=file_bytes,
                quality_stop=quality_stop,
                split_spreads=split_spreads,
                manga_mode=manga_mode,
                device=profile or device,
                parent_id=parent_id,
                push_to_cloud=push,
            )
            return {"ok": True, "job_id": job_id}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.exception("Failed to convert uploaded file: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/converter/jobs")
    def list_converter_jobs() -> list[dict[str, Any]]:
        """List active and recent conversion jobs."""
        if not converter_engine:
            return []
        return converter_engine.list_jobs()

    @r.get("/converter/jobs/{job_id}")
    def get_converter_job(job_id: str) -> dict[str, Any]:
        """Get status and progress of a conversion job."""
        if not converter_engine:
            raise HTTPException(status_code=503, detail="Converter engine not initialized")
        job = converter_engine.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @r.get("/converter/jobs/{job_id}/download")
    def download_converted_file(job_id: str) -> Response:
        """Download the resulting optimized PDF."""
        if not converter_engine:
            raise HTTPException(status_code=503, detail="Converter engine not initialized")
        job = converter_engine.get_job(job_id)
        if not job or job.get("status") != "done":
            raise HTTPException(status_code=404, detail="Converted file not ready or not found")
        path = Path(job["output_path"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Output file missing from disk")

        raw_name = Path(job.get("output_filename", "optimized.pdf")).stem
        safe_filename = f"{_safe_name(raw_name, 'optimized')}.pdf"
        return FileResponse(
            path,
            media_type="application/pdf",
            filename=safe_filename,
        )

    # --- Search & History ---

    @r.get("/search")
    def search(
        q: str = Query(..., min_length=1),
        limit: int = 25,
        only_notes: bool = False,
        include_excluded: bool = False,
    ) -> list[dict[str, Any]]:
        """Full-text search across documents and notes."""
        return db.search(
            query=q,
            limit=limit,
            only_notes=only_notes,
            include_excluded=include_excluded,
        )

    @r.get("/snapshots")
    def list_snapshots(limit: int = 30) -> list[dict[str, Any]]:
        """List historical sync snapshots."""
        return db.list_snapshots(limit=limit)

    # --- Tasks & Vision OCR ---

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
        from rmcompanion.intelligence.task_extractor import tasks_notebook_sync_enabled

        return {"enabled": tasks_notebook_sync_enabled(db)}

    @r.put("/tasks/notebook-sync")
    async def put_tasks_notebook_sync(payload: TasksNotebookSyncRequest) -> dict[str, Any]:
        """Switch Tasks notebook maintenance on or off (off when another app maintains it)."""
        from rmcompanion.intelligence.task_extractor import set_tasks_notebook_sync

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
        from urllib.parse import quote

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
        from urllib.parse import parse_qs, urlparse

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

    @r.get("/settings/vision")
    def get_vision_settings() -> dict[str, Any]:
        """Get vision provider and handwriting OCR settings with container environment fallback (API key masked)."""
        from rmcompanion.intelligence.handwriting import HANDWRITING_LANGUAGES
        from rmcompanion.intelligence.provider import get_effective_vision_config

        conf = get_effective_vision_config(db, settings=settings)
        key = conf.get("api_key", "")
        masked = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else ("****" if key else "")
        return {
            "provider": conf.get("provider", "gemini"),
            "model": conf.get("model", "gemini-flash-lite-latest"),
            "api_key_set": bool(key),
            "api_key_masked": masked,
            "api_key_source": conf.get("api_key_source", "none"),
            "base_url": conf.get("base_url", ""),
            "handwriting_engine": conf.get("handwriting_engine", "remarkable"),
            "handwriting_language": conf.get("handwriting_language", "en_US"),
            "handwriting_languages": [{"code": code, "name": name} for code, name in HANDWRITING_LANGUAGES],
        }

    @r.post("/settings/vision")
    def save_vision_settings(payload: VisionSettingsRequest) -> dict[str, Any]:
        """Save vision provider and handwriting OCR settings."""
        from rmcompanion.intelligence.handwriting import HANDWRITING_LANGUAGES
        from rmcompanion.intelligence.provider import (
            get_effective_vision_config,
            get_vision_provider,
        )
        effective = get_effective_vision_config(db, settings=settings)
        provider_name = payload.provider.lower().strip() or "gemini"
        base_url = _validated_base_url(payload.base_url)

        hw_engine = (payload.handwriting_engine or effective["handwriting_engine"]).strip().lower()
        hw_lang = (payload.handwriting_language or effective["handwriting_language"]).strip()
        if hw_engine not in ("remarkable", "vision"):
            raise HTTPException(status_code=400, detail="Choose remarkable or vision for the handwriting engine.")
        if hw_lang not in dict(HANDWRITING_LANGUAGES):
            raise HTTPException(status_code=400, detail="Unsupported handwriting language.")

        curr_raw = db.get_state("vision_settings", "")
        existing_key = ""
        if curr_raw:
            with contextlib.suppress(ValueError, AttributeError):  # corrupt saved settings: no saved key
                existing_key = json.loads(curr_raw).get("api_key", "")

        # Keep a previously saved DB key only for the same provider + endpoint, so pointing base_url
        # at a new host can't carry the old secret along. Env keys are never copied into SQLite:
        # get_effective_vision_config resolves them at read time, so .env rotation keeps working.
        if payload.api_key.strip():
            final_key = payload.api_key.strip()
        elif _same_vision_target(effective, provider_name, base_url):
            final_key = existing_key
        else:
            final_key = ""
        conf = {
            "provider": provider_name,
            "api_key": final_key,
            "model": payload.model.strip() or "gemini-flash-lite-latest",
            "base_url": base_url,
            "handwriting_engine": hw_engine,
            "handwriting_language": hw_lang,
        }
        db.set_state("vision_settings", json.dumps(conf))

        if task_extractor:
            task_extractor.vision_provider = get_vision_provider(db, settings=settings)

        return {
            "ok": True,
            "provider": conf["provider"],
            "model": conf["model"],
            "handwriting_engine": conf["handwriting_engine"],
            "handwriting_language": conf["handwriting_language"],
        }

    @r.post("/settings/vision/test")
    async def test_vision_settings(payload: VisionSettingsRequest) -> dict[str, Any]:
        """Test API key and latency for vision provider with automatic environment key fallback."""
        from rmcompanion.intelligence.provider import (
            VisionProvider,
            get_effective_vision_config,
        )
        effective = get_effective_vision_config(db, settings=settings)

        saved_provider = (effective.get("provider") or "gemini").lower().strip()
        provider_name = (payload.provider or saved_provider).lower().strip()
        supplied_base_url = _validated_base_url(payload.base_url)
        base_url = supplied_base_url or (effective.get("base_url") or "").strip().rstrip("/")
        same_target = _same_vision_target(effective, provider_name, supplied_base_url)
        api_key = payload.api_key.strip() or (effective.get("api_key", "").strip() if same_target else "")
        model = payload.model.strip() or effective.get("model", "gemini-flash-lite-latest").strip()

        provider = VisionProvider(
            provider=provider_name,
            api_key=api_key,
            model=model,
            base_url=base_url,
        )
        try:
            return await provider.test_connection()
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @r.post("/settings/vision/models")
    async def list_vision_models(
        payload: VisionSettingsRequest | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Query available vision models dynamically from provider APIs, supporting live discovery."""
        from rmcompanion.intelligence.provider import get_effective_vision_config

        effective = get_effective_vision_config(db, settings=settings)
        saved_provider = (effective.get("provider") or "gemini").lower().strip()

        req_provider = ((payload.provider if payload else "") or saved_provider).lower().strip()
        req_force_refresh = bool(force_refresh or (payload.force_refresh if payload else False))

        supplied_base_url = _validated_base_url(payload.base_url if payload else "")
        req_base_url = supplied_base_url or (effective.get("base_url") or "").strip().rstrip("/")
        if not req_base_url and req_provider == "ollama":
            req_base_url = "http://localhost:11434"

        req_key = (payload.api_key if payload and payload.api_key.strip() else "").strip()
        # Only fall back to the saved secret when the request targets the same provider and base URL
        # so an arbitrary caller-supplied base_url can never exfiltrate a stored API key.
        if not req_key and _same_vision_target(effective, req_provider, supplied_base_url):
            req_key = effective.get("api_key", "").strip()

        models: list[dict[str, Any]] = []
        is_live = False
        default_model = "gemini-flash-lite-latest" if req_provider == "gemini" else "gpt-4o-mini"

        cache_key = f"{req_provider}:{req_key[-8:] if req_key else ''}:{req_base_url}"
        now = time.time()
        if not req_force_refresh and cache_key in _LIVE_MODELS_CACHE:
            ts, cached_models = _LIVE_MODELS_CACHE[cache_key]
            if now - ts < 300:
                return {
                    "ok": True,
                    "provider": req_provider,
                    "models": cached_models,
                    "default_model": default_model,
                    "live": True,
                    "cached": True,
                }

        if req_provider == "gemini":
            if req_key:
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={req_key}"
                    headers = {"x-goog-api-key": req_key}
                    async with httpx.AsyncClient(timeout=6.0) as client:
                        resp = await client.get(url, headers=headers)
                        if resp.status_code == 200:
                            data = resp.json()
                            raw_models = data.get("models", [])
                            seen: set[str] = set()
                            for m in raw_models:
                                mid = m.get("name", "").replace("models/", "").strip()
                                if not mid or "gemini" not in mid.lower():
                                    continue
                                # Strictly filter out legacy deprecated models (2.5, 2.0, 1.5, 3.0) per gemini-api-dev skill
                                if any(dep in mid.lower() for dep in ("gemini-2.5", "gemini-2.0", "gemini-1.5", "gemini-3.0")):
                                    continue
                                methods = m.get("supportedGenerationMethods", [])
                                if methods and "generateContent" not in methods:
                                    continue
                                if any(x in mid.lower() for x in ("embedding", "aqa", "imagen", "tts", "transcribe")):
                                    continue

                                display = m.get("displayName") or mid
                                desc = ""
                                if "flash-lite-latest" in mid:
                                    desc = "Recommended — Fast & Economical"
                                elif "3.5-flash-lite" in mid:
                                    desc = "Fastest & Lowest Cost Execution"
                                elif "3.1-flash-lite" in mid:
                                    desc = "High Frequency & Lightweight"
                                elif "3.8-flash" in mid:
                                    desc = "Balanced Multimodal & Accurate"
                                elif "4-argon" in mid or "argon" in mid:
                                    desc = "High Capability & Reasoning"
                                elif "flash-lite" in mid:
                                    desc = "Fast & Lightweight"
                                elif "flash" in mid:
                                    desc = "Multimodal Flash"

                                label = f"{mid} ({desc})" if desc else f"{mid} ({display})"
                                models.append({
                                    "id": mid,
                                    "name": label,
                                    "is_recommended": (mid == "gemini-flash-lite-latest"),
                                })
                                seen.add(mid)

                            # Guarantee current active models are present
                            active_current_defaults = [
                                ("gemini-flash-lite-latest", "gemini-flash-lite-latest (Recommended — Fast & Economical)", True),
                                ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite (Fastest & Lowest Cost Execution)", False),
                                ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite (Cost-Efficient & Lightweight)", False),
                                ("gemini-3.8-flash", "gemini-3.8-flash (Balanced Multimodal & Accurate)", False),
                                ("gemini-4-argon", "gemini-4-argon (Most Powerful Reasoning & Analysis)", False),
                            ]
                            for def_id, def_name, is_rec in active_current_defaults:
                                if def_id not in seen:
                                    models.append({
                                        "id": def_id,
                                        "name": def_name,
                                        "is_recommended": is_rec,
                                    })
                                    seen.add(def_id)

                            # Sort models: current models prioritized
                            def _gemini_sort(x: dict[str, Any]) -> tuple[int, str]:
                                i = x["id"]
                                if i == "gemini-flash-lite-latest":
                                    return (0, i)
                                if i == "gemini-3.5-flash-lite":
                                    return (1, i)
                                if i == "gemini-3.1-flash-lite":
                                    return (2, i)
                                if i == "gemini-3.8-flash":
                                    return (3, i)
                                if "4-argon" in i or "argon" in i:
                                    return (4, i)
                                if "3.5" in i:
                                    return (5, i)
                                if "3.8" in i:
                                    return (6, i)
                                return (10, i)

                            models.sort(key=_gemini_sort)
                            is_live = True
                except Exception as e:
                    logger.debug("Failed to query Gemini API for live models: %s", e)

            if not models:
                models = [
                    {"id": "gemini-flash-lite-latest", "name": "gemini-flash-lite-latest (Recommended — Fast & Economical)", "is_recommended": True},
                    {"id": "gemini-3.5-flash-lite", "name": "gemini-3.5-flash-lite (Fastest & Lowest Cost Execution)", "is_recommended": False},
                    {"id": "gemini-3.1-flash-lite", "name": "gemini-3.1-flash-lite (Cost-Efficient & Lightweight)", "is_recommended": False},
                    {"id": "gemini-3.8-flash", "name": "gemini-3.8-flash (Balanced Multimodal & Accurate)", "is_recommended": False},
                    {"id": "gemini-4-argon", "name": "gemini-4-argon (Most Powerful Reasoning & Analysis)", "is_recommended": False},
                ]
            default_model = "gemini-flash-lite-latest"

        elif req_provider in ("openai", "ollama"):
            base = req_base_url or ("http://localhost:11434" if req_provider == "ollama" else "https://api.openai.com")
            headers = {"Authorization": f"Bearer {req_key}"} if req_key else {}

            # Try /v1/models endpoint
            try:
                url = f"{base.rstrip('/')}/v1/models"
                async with httpx.AsyncClient(timeout=4.0) as client:
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        for m in data.get("data", []):
                            mid = m.get("id", "").strip()
                            if not mid:
                                continue
                            low = mid.lower()
                            if any(x in low for x in ("embedding", "whisper", "tts", "dall-e", "davinci", "babbage", "moderation")):
                                continue
                            desc = ""
                            if mid == "gpt-4o-mini":
                                desc = "Recommended — Fast Vision"
                            elif mid == "gpt-4o":
                                desc = "Omni Multimodal"
                            elif "vision" in low or "vl" in low:
                                desc = "Vision Capable"
                            label = f"{mid} ({desc})" if desc else mid
                            models.append({
                                "id": mid,
                                "name": label,
                                "is_recommended": (mid == "gpt-4o-mini"),
                            })
                        if models:
                            is_live = True
            except Exception as e:
                logger.debug("Failed /v1/models query: %s", e)

            # If Ollama and no models found via /v1/models, try Ollama /api/tags
            if not models and (req_provider == "ollama" or "11434" in base):
                try:
                    url = f"{base.rstrip('/')}/api/tags"
                    async with httpx.AsyncClient(timeout=4.0) as client:
                        resp = await client.get(url)
                        if resp.status_code == 200:
                            data = resp.json()
                            for m in data.get("models", []):
                                mname = m.get("name", "").strip()
                                if mname:
                                    is_vis = any(x in mname.lower() for x in ("vision", "vl", "llava"))
                                    desc = "Vision Capable" if is_vis else "Local Model"
                                    models.append({
                                        "id": mname,
                                        "name": f"{mname} ({desc})",
                                        "is_recommended": is_vis,
                                    })
                            if models:
                                is_live = True
                except Exception as e:
                    logger.debug("Failed /api/tags query: %s", e)

            if not models:
                if req_provider == "ollama":
                    models = [
                        {"id": "llama3.2-vision", "name": "llama3.2-vision (Local Vision)", "is_recommended": True},
                        {"id": "llava", "name": "llava (Local Vision)", "is_recommended": False},
                        {"id": "qwen2.5-vl", "name": "qwen2.5-vl (Local Vision)", "is_recommended": False},
                    ]
                    default_model = "llama3.2-vision"
                else:
                    models = [
                        {"id": "gpt-4o-mini", "name": "gpt-4o-mini (Recommended — Fast Vision)", "is_recommended": True},
                        {"id": "gpt-4o", "name": "gpt-4o (Omni Multimodal)", "is_recommended": False},
                        {"id": "chatgpt-4o-latest", "name": "chatgpt-4o-latest (Latest Omni)", "is_recommended": False},
                        {"id": "llama3.2-vision", "name": "llama3.2-vision (Local Ollama Vision)", "is_recommended": False},
                        {"id": "llava", "name": "llava (Local Ollama Vision)", "is_recommended": False},
                        {"id": "qwen2.5-vl", "name": "qwen2.5-vl (Local Ollama Vision)", "is_recommended": False},
                    ]
                    default_model = "gpt-4o-mini"

        if is_live and models:
            _LIVE_MODELS_CACHE[cache_key] = (now, models)

        return {
            "ok": True,
            "provider": req_provider,
            "models": models,
            "default_model": default_model,
            "live": is_live,
        }

    @r.post("/settings/rescan")
    async def rescan_library() -> dict[str, Any]:
        """Rescan and re-index all documents in the library, strictly respecting excluded folders and documents."""
        docs = db.list_documents(include_deleted=False)
        excluded_ids = db.get_all_excluded_ids()

        rescanned_count = 0
        excluded_count = 0
        tasks_count = 0

        # Purge search index and tasks for any documents that are in excluded_ids
        if excluded_ids:
            placeholders = ",".join("?" for _ in excluded_ids)
            with db.connect() as conn:
                conn.execute(
                    f"DELETE FROM search_index WHERE doc_id IN ({placeholders}) AND source NOT IN ('title')",
                    list(excluded_ids),
                )

        for d in docs:
            doc_id = d["id"]
            if d.get("type") == "CollectionType":
                continue

            if doc_id in excluded_ids or d.get("exclude_from_search"):
                excluded_count += 1
                continue

            doc_hash = d.get("doc_hash", "")
            # Re-index text and handwriting OCR
            if text_indexer:
                try:
                    await asyncio.to_thread(text_indexer.index_document, doc_id, doc_hash)
                except Exception as e:
                    logger.warning("Error re-indexing %s during rescan: %s", doc_id, e)
                try:
                    await text_indexer.index_handwriting(doc_id)
                except Exception as e:
                    logger.warning("Error indexing handwriting for %s during rescan: %s", doc_id, e)

            # Warm thumbnail in authentic colors
            if exporter:
                try:
                    await asyncio.to_thread(exporter.warm_thumbnail, doc_id, doc_hash)
                except Exception as e:
                    logger.debug("Failed warming thumbnail for %s: %s", doc_id, e)

            # Re-extract tasks
            if task_extractor:
                try:
                    found = await task_extractor.scan_document_for_tasks(doc_id)
                    tasks_count += len(found)
                except Exception as e:
                    logger.warning("Error scanning tasks for %s: %s", doc_id, e)

            rescanned_count += 1
            await asyncio.sleep(0)

        return {
            "ok": True,
            "total_documents": len([d for d in docs if d.get("type") != "CollectionType"]),
            "rescanned_count": rescanned_count,
            "excluded_count": excluded_count,
            "tasks_found": tasks_count,
            "message": f"Rescan complete: {rescanned_count} documents indexed, {excluded_count} excluded documents skipped, {tasks_count} tasks found.",
        }

    # Phase 4: Typed notebook editor and markdown import endpoints
    @r.post("/documents/new")
    async def create_notebook_endpoint(payload: CreateNotebookRequest) -> dict[str, Any]:
        """Create a new native reMarkable notebook."""
        title = payload.title.strip() or "Untitled Notebook"
        try:
            res = editor.create_notebook(
                title=title,
                initial_text=payload.initial_text,
                parent_id=payload.parent_id,
            )
            sync_engine.spawn(sync_engine.push_local_notebook(res["id"]))
            return res
        except Exception as e:
            logger.error("Failed to create notebook: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/documents/{doc_id}/pages/{page_idx}/text")
    def get_page_text_endpoint(doc_id: str, page_idx: int) -> dict[str, Any]:
        """Get typed text of a notebook page."""
        try:
            text = editor.get_page_typed_text(doc_id, page_idx)
            return {"doc_id": doc_id, "page_idx": page_idx, "text": text}
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Document not found")
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @r.put("/documents/{doc_id}/pages/{page_idx}/text")
    async def update_page_text_endpoint(
        doc_id: str,
        page_idx: int,
        payload: UpdatePageTextRequest,
    ) -> dict[str, Any]:
        """Update typed text of a notebook page and push to cloud."""
        try:
            res = editor.update_page_typed_text(doc_id, page_idx, payload.text)
            target_doc = db.get_document(doc_id)
            if target_doc:
                sync_engine.spawn(sync_engine.push_local_notebook(doc_id))
            return {"ok": True, "result": res}
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Document not found")
        except IndexError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error("Failed to update page text: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/documents/import-markdown")
    async def import_markdown_endpoint(payload: ImportMarkdownRequest) -> dict[str, Any]:
        """Import markdown content to a new notebook."""
        title = payload.title.strip() or "Imported Note"
        try:
            res = editor.import_markdown(
                title=title,
                markdown_content=payload.markdown,
                parent_id=payload.parent_id,
            )
            sync_engine.spawn(sync_engine.push_local_notebook(res["id"]))
            return res
        except Exception as e:
            logger.error("Failed to import markdown: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/tasks/export-to-notebook", dependencies=[Depends(require_engine)])
    async def export_tasks_to_notebook_endpoint(payload: ExportTasksNotebookRequest) -> dict[str, Any]:
        """Consolidate open tasks into synced tablet notebook(s) and push to cloud."""
        try:
            from rmcompanion.intelligence.task_extractor import (
                TASKS_NOTEBOOK_STATE_KEY,
                tasks_notebook_sync_enabled,
            )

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
                target = RoutingTarget(provider=payload.provider, external_list_id=payload.external_list_id,
                                       external_list_name=payload.external_list_name)
            res = await tss.capture_task(payload.text, payload.notebook_title, payload.id, target)
            return {"ok": True, "result": res}
        except Exception as e:
            logger.error("Failed to append task item: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/notes/quick-capture")
    async def quick_capture_endpoint(payload: QuickCaptureRequest) -> dict[str, Any]:
        """Instantly capture a task or quick note entry into a synchronized notebook and push to cloud."""
        text = payload.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Capture text cannot be empty")
        if payload.is_task:
            with task_role_lock(db):
                if not db.task_engine_enabled:
                    raise HTTPException(409, "This container's task engine is disabled")
                return await create_task_item_endpoint(CreateTaskItemRequest(
                    text=text, notebook_title=payload.notebook_title or "Tasks", provider=payload.provider,
                    external_list_id=payload.external_list_id, external_list_name=payload.external_list_name,
                ))
        try:
            res = editor.append_note_to_notebook(text, payload.notebook_title or "Quick Notes")
            sync_engine.spawn(sync_engine.push_local_notebook(res["id"]))
            return {"ok": True, "result": res}
        except Exception as e:
            logger.error("Failed to process quick capture: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/documents/bulk-import")
    async def bulk_import_documents(
        files: list[UploadFile] = File(...),
        device: str = Form("none"),
        parent_id: str = Form(""),
        quality_stop: int = Form(3),
    ) -> dict[str, Any]:
        """Bulk import documents (PDF, EPUB, Office, Markdown, Text) with optional device optimization and cloud sync."""
        imported: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []

        for upload in files:
            orig_name = upload.filename or "uploaded_file"
            stem = Path(orig_name).stem
            ext = Path(orig_name).suffix.lstrip(".").lower()
            try:
                content = await upload.read()
                if not content:
                    errors.append({"file": orig_name, "error": "File is empty"})
                    continue

                cloud_upload = (not sync_engine.demo_mode) and sync_engine.auth.tokens.is_authenticated

                if ext in OFFICE_TYPES:
                    content, ext = await asyncio.to_thread(office_to_pdf, content, ext), "pdf"

                # Images always need a PDF wrapper, including drag-and-drop ("none").
                optimize = ext in IMAGE_TYPES or (device in DEVICE_SPECS and ext in {"pdf", "epub", "cbz"})
                if optimize or ext in {"pdf", "epub"}:
                    data, ftype = content, ext
                    if optimize:
                        if not converter_engine:
                            raise ValueError("Converter engine not initialized")
                        data = await asyncio.to_thread(
                            converter_engine.convert_sync,
                            input_source=content,
                            input_type=ext,
                            quality_stop=quality_stop,
                            device=device if device in DEVICE_SPECS else "paper_pro",
                        )
                        ftype = "pdf"
                    entry = {"file": orig_name, "type": ftype, "optimized": bool(optimize)}
                    if cloud_upload:
                        # push_document returns {"status": ..., "result": {"docID": ...}}; never a bare id.
                        pushed = await sync_engine.push_document(data, filename=stem, parent_id=parent_id, file_type=ftype)
                        if pushed.get("status") == "ok":
                            imported.append({**entry, "id": (pushed.get("result") or {}).get("docID", ""), "synced": True})
                        else:
                            detail = pushed.get("error") or pushed.get("status") or "unknown error"
                            errors.append({"file": orig_name, "error": f"Failed to upload to reMarkable Cloud: {detail}"})
                    else:
                        if ftype == "epub":
                            res = await asyncio.to_thread(editor.import_epub_file, title=stem, epub_bytes=data, parent_id=parent_id)
                        else:
                            res = await asyncio.to_thread(editor.import_pdf_file, title=stem, pdf_bytes=data, parent_id=parent_id)
                        imported.append({**entry, "id": res["id"]})
                elif ext in {"md", "markdown", "txt"}:
                    text_str = content.decode("utf-8", errors="replace")
                    res = await asyncio.to_thread(editor.import_markdown, title=stem, markdown_content=text_str, parent_id=parent_id)
                    imported.append({"file": orig_name, "id": res["id"], "type": "notebook", "optimized": False})
                    sync_engine.spawn(sync_engine.push_local_notebook(res["id"]))
                else:
                    errors.append({"file": orig_name, "error": f"Unsupported file type .{ext}"})
            except Exception as e:
                logger.exception("Failed to import file %s: %s", orig_name, e)
                errors.append({"file": orig_name, "error": str(e)})

        return {
            "ok": len(imported) > 0,
            "imported_count": len(imported),
            "imported": imported,
            "errors": errors,
        }

    # --- Daily News & Puzzles Delivery ---

    @r.get("/delivery/settings")
    def get_delivery_settings() -> dict[str, Any]:
        """Get automated delivery preferences for news and puzzles."""
        return dm.get_settings().model_dump()

    @r.post("/delivery/settings")
    def update_delivery_settings(payload: DeliverySettings) -> dict[str, Any]:
        """Update automated delivery preferences for news and puzzles."""
        dm.update_settings(payload)
        return {"status": "ok", "settings": payload.model_dump()}

    @r.post("/delivery/newspaper/trigger")
    async def trigger_newspaper_delivery(force: bool = True) -> dict[str, Any]:
        """Trigger on-demand generation and delivery of today's morning newspaper."""
        try:
            res = await dm.deliver_newspaper(force=force)
            return res
        except Exception as e:
            logger.error("Failed delivering newspaper: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/delivery/puzzles/trigger")
    async def trigger_puzzles_delivery(force: bool = True) -> dict[str, Any]:
        """Trigger on-demand fetch and delivery of today's crosswords and sudoku."""
        try:
            res = await dm.deliver_puzzles(force=force)
            return res
        except Exception as e:
            logger.error("Failed delivering puzzles: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/delivery/rss/catalog")
    def get_rss_catalog(
        query: str = Query("", description="Keyword search query"),
        category: str = Query("All", description="Category filter"),
    ) -> dict[str, Any]:
        """Get curated list of popular RSS feeds and preset packages."""
        feeds = search_popular_feeds(query=query, category=category)
        return {
            "ok": True,
            "categories": CATEGORIES,
            "presets": PRESETS,
            "feeds": feeds,
            "total_curated": len(POPULAR_FEEDS),
        }

    @r.post("/delivery/rss/discover")
    async def discover_rss_feeds(payload: FeedValidateRequest) -> dict[str, Any]:
        """Auto-discover RSS/Atom feeds from a given website URL or domain."""
        from rmcompanion.delivery.rss_directory import validate_public_http_url

        try:
            await validate_public_http_url(payload.url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        discovered = await discover_feed_url(payload.url)
        return {
            "ok": True,
            "query": payload.url,
            "count": len(discovered),
            "discovered": discovered,
        }

    @r.post("/delivery/rss/validate")
    async def validate_rss_feed(payload: FeedValidateRequest) -> dict[str, Any]:
        """Validate an RSS feed URL and preview its recent articles."""
        result = await validate_feed(payload.url)
        return {"ok": True, "result": result}

    return r
