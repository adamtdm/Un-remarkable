"""Companion API v1 library routes: rename, favourite (pin), and restore from Trash."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool

from rmcompanion.editor.notebook_editor import NotebookEditor
from rmcompanion.sync.engine import SyncEngine


class PatchDocumentRequest(BaseModel):
    name: str | None = None
    pinned: StrictBool | None = None


def get_library_router(sync_engine: SyncEngine, notebook_editor: NotebookEditor) -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.patch("/documents/{doc_id}")
    async def patch_document(doc_id: str, payload: PatchDocumentRequest) -> dict[str, Any]:
        """Rename a document/folder and/or toggle favourite (pinned), pushing .metadata to the cloud."""
        updates: dict[str, Any] = {}
        if payload.name is not None:
            if not payload.name.strip():
                raise HTTPException(status_code=400, detail="Document name cannot be empty")
            updates["visibleName"] = payload.name.strip()
        if payload.pinned is not None:
            updates["pinned"] = payload.pinned
        if not updates:
            raise HTTPException(status_code=400, detail="Provide name and/or pinned to update")

        try:
            updated = notebook_editor.update_document_metadata(doc_id, updates)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        sync_engine.spawn(sync_engine.update_remote_metadata(doc_id, updates))
        return updated

    @r.post("/documents/{doc_id}/restore")
    async def restore_document(doc_id: str) -> dict[str, Any]:
        """Restore a trashed document or folder to its previous parent if known, else root."""
        try:
            res = notebook_editor.restore_document(doc_id)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e

        sync_engine.spawn(sync_engine.move_remote_document(doc_id, res["parent_id"]))
        return {"status": "ok", **res}

    return r
