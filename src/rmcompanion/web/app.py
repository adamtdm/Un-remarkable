"""FastAPI application factory mounting REST APIs, MCP endpoint, and web UI."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from copy import copy
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from rmcompanion import __version__
from rmcompanion.cloud.auth import AuthManager
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.config import Settings, get_settings
from rmcompanion.converter.engine import ConverterEngine
from rmcompanion.delivery.manager import DeliveryManager
from rmcompanion.demo import DemoManager
from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.index.text_indexer import TextIndexer
from rmcompanion.intelligence.handwriting import HandwritingConverter
from rmcompanion.intelligence.provider import get_vision_provider
from rmcompanion.intelligence.task_extractor import TaskExtractor
from rmcompanion.mcp.server import create_mcp_server
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine
from rmcompanion.task_role import task_role_lock
from rmcompanion.tasks.sync_service import TaskSyncService
from rmcompanion.web.api import get_router
from rmcompanion.web.auth import ApiTokenAuthMiddleware, get_auth_router
from rmcompanion.web.delivery_routes import get_delivery_router
from rmcompanion.web.handwriting_routes import get_handwriting_router
from rmcompanion.web.library_routes import get_library_router
from rmcompanion.web.task_routes import get_task_router

logger = logging.getLogger(__name__)


class CrossSiteWriteGuard:
    """Reject state-changing requests that a browser marks as coming from another site.

    Browsers send `Sec-Fetch-Site` on every request, so a page on another site can't
    delete or upload through a plain form post. curl, scripts and MCP clients don't send
    the header and are let through, so local use needs no password.
    """

    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in self.SAFE_METHODS:
            site = dict(scope["headers"]).get(b"sec-fetch-site", b"none")
            if site not in (b"same-origin", b"none"):
                await JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the primary FastAPI application."""
    app_settings = settings or get_settings()

    db = Database(settings=app_settings)
    # Demo Mode switches db.db_path. Access control always belongs to the real installation.
    security_db = copy(db)
    blob_store = BlobStore(settings=app_settings)
    auth = AuthManager(settings=app_settings)
    client = RMCloudClient(auth=auth, settings=app_settings)
    exporter = Exporter(db=db, blob_store=blob_store, settings=app_settings)

    sync_engine = SyncEngine(
        client=client,
        db=db,
        blob_store=blob_store,
        auth=auth,
        settings=app_settings,
        exporter=exporter,
    )

    handwriting_converter = HandwritingConverter(
        db=db,
        blob_store=blob_store,
        client=client,
        exporter=exporter,
        settings=app_settings,
        demo_mode_fn=lambda: sync_engine.demo_mode,
    )
    text_indexer = TextIndexer(db, blob_store, handwriting_converter)
    sync_engine.on_doc_indexed = text_indexer.index_document
    converter_engine = ConverterEngine(
        db=db, blob_store=blob_store, settings=app_settings, sync_engine=sync_engine
    )

    vision_provider = get_vision_provider(db, settings=app_settings)
    task_extractor = TaskExtractor(
        db=db,
        blob_store=blob_store,
        exporter=exporter,
        vision_provider=vision_provider,
        handwriting_converter=handwriting_converter,
    )

    notebook_editor = NotebookEditor(
        db=db,
        blob_store=blob_store,
        task_extractor=task_extractor,
    )

    delivery_manager = DeliveryManager(
        db=db,
        client=client,
        sync_engine=sync_engine,
        notebook_editor=notebook_editor,
    )
    sync_engine.delivery_manager = delivery_manager

    task_sync_service = TaskSyncService(
        db=db,
        editor=notebook_editor,
        sync_engine=sync_engine,
        task_extractor=task_extractor,
        settings=app_settings,
    )
    sync_engine.task_sync_service = task_sync_service

    async def handle_changed_pages(changed_pages: dict[str, list[int]]) -> None:
        """After a sync, index handwriting on changed pages and run task consolidation."""
        await text_indexer.index_changed_pages(changed_pages)

        with task_role_lock(db):
            if not db.task_engine_enabled:
                return
            generated_ids = task_sync_service.get_generated_notebook_ids()
            for doc_id, page_idxs in changed_pages.items():
                if doc_id in generated_ids:
                    await task_sync_service.handle_generated_notebook_strokes(doc_id, page_idxs)
                else:
                    await task_extractor.scan_document_for_tasks(doc_id, page_idxs)
            await task_sync_service.flush_pending_external_actions()
            await task_sync_service.push_pending_handwritten_tasks()
            await task_sync_service.rebuild_task_notebooks()

    sync_engine.on_pages_changed = handle_changed_pages

    demo_manager = DemoManager(
        db=db,
        blob_store=blob_store,
        exporter=exporter,
        sync_engine=sync_engine,
        settings=app_settings,
    )
    # If Demo Mode was left active before restart, enter isolated Demo Mode before background sync starts
    demo_manager.restore_if_active()

    # Initialize MCP Server
    mcp_server = create_mcp_server(
        db=db,
        blob_store=blob_store,
        exporter=exporter,
        sync_engine=sync_engine,
        task_extractor=task_extractor,
        notebook_editor=notebook_editor,
        task_sync_service=task_sync_service,
        handwriting_converter=handwriting_converter,
        settings=app_settings,
    )

    # Create streamable HTTP app for MCP
    mcp_asgi = mcp_server.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("Initializing reMarkable Companion on port %d...", app_settings.port)
        sync_engine.start_background_loop()
        async with mcp_server.session_manager.run():
            yield
        sync_engine.stop()
        await client.close()
        logger.info("reMarkable Companion stopped")

    app = FastAPI(
        title="reMarkable Companion",
        description="Local cloud mirror, dark mode web reader, and MCP server for reMarkable devices (Paper Pro, RM2, RM1)",
        version=__version__,
        lifespan=lifespan,
    )

    app.state.db = db
    app.state.blob_store = blob_store
    app.state.auth = auth
    app.state.client = client
    app.state.sync_engine = sync_engine
    app.state.exporter = exporter
    app.state.converter_engine = converter_engine
    app.state.text_indexer = text_indexer
    app.state.handwriting_converter = handwriting_converter
    app.state.task_extractor = task_extractor
    app.state.notebook_editor = notebook_editor
    app.state.delivery_manager = delivery_manager
    app.state.task_sync_service = task_sync_service
    app.state.demo_manager = demo_manager

    # No CORS middleware on purpose: the UI is same-origin, and allowing other origins
    # would let any website you visit read and delete your library.
    app.add_middleware(CrossSiteWriteGuard)
    app.add_middleware(ApiTokenAuthMiddleware, db=security_db)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Clients display detail directly. Never echo submitted data (especially tokens).
        error = exc.errors()[0]
        field = ".".join(str(part) for part in error["loc"][1:])
        detail = f"{field}: {error['msg']}" if field else error["msg"]
        return JSONResponse({"detail": detail}, status_code=422)

    # Mount REST API
    api_router = get_router(
        db=db,
        blob_store=blob_store,
        auth=auth,
        sync_engine=sync_engine,
        exporter=exporter,
        converter_engine=converter_engine,
        text_indexer=text_indexer,
        task_extractor=task_extractor,
        notebook_editor=notebook_editor,
        settings=app_settings,
        delivery_manager=delivery_manager,
        task_sync_service=task_sync_service,
        demo_manager=demo_manager,
    )
    app.include_router(api_router)
    app.include_router(get_auth_router(security_db))
    app.include_router(get_library_router(sync_engine, notebook_editor))
    app.include_router(get_handwriting_router(handwriting_converter))
    app.include_router(
        get_task_router(
            db=db,
            sync_engine=sync_engine,
            task_sync_service=task_sync_service,
            task_extractor=task_extractor,
        )
    )
    app.include_router(get_delivery_router(delivery_manager))

    # Mount MCP endpoint
    app.mount("/mcp", mcp_asgi)

    # Mount Static Web Assets with Cache-Control headers
    static_dir = Path(__file__).parent / "static"
    if not static_dir.is_dir():
        for candidate in [
            Path("/app/src/rmcompanion/web/static"),
            Path("./src/rmcompanion/web/static"),
        ]:
            if candidate.is_dir():
                static_dir = candidate
                break

    class CacheBustingStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Response:
            if path.rstrip("/") == "tasks":
                path = "index.html"
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            return response

    if static_dir.is_dir():
        app.mount("/", CacheBustingStaticFiles(directory=str(static_dir), html=True), name="static")

    return app
