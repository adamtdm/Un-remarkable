"""Sync engine orchestrating background synchronization with reMarkable cloud."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from rmcompanion.cloud.auth import AuthManager
from rmcompanion.cloud.client import RMCloudClient, RMCloudError
from rmcompanion.cloud.index import (
    Entry,
    compute_doc_index_hash,
    compute_root_hash,
    format_index,
)
from rmcompanion.config import Settings, get_settings
from rmcompanion.intelligence.task_extractor import TASKS_NOTEBOOK_STATE_KEY
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.task_rules import GENERATED_TASK_TAG

logger = logging.getLogger(__name__)


def _cpage_sort_key(p: dict[str, Any]) -> str:
    """cPages order by their fractional idx string (idx.value, or a bare value)."""
    idx_val = p.get("idx", {})
    return str(idx_val.get("value", "")) if isinstance(idx_val, dict) else str(idx_val)


def _cpage_deleted(p: dict[str, Any]) -> bool:
    deleted_val = p.get("deleted", {})
    if isinstance(deleted_val, dict):
        return bool(deleted_val.get("value", 0))
    return bool(deleted_val) if isinstance(deleted_val, (int, bool)) else False


class SyncEngine:
    """Synchronizes the local blob store and SQLite database with reMarkable cloud."""

    def __init__(
        self,
        client: RMCloudClient | None = None,
        db: Database | None = None,
        blob_store: BlobStore | None = None,
        auth: AuthManager | None = None,
        settings: Settings | None = None,
        on_doc_indexed: Callable[[str, str], None] | None = None,
        exporter: Exporter | None = None,
        delivery_manager: Any = None,
        on_pages_changed: Callable[[dict[str, list[int]]], Awaitable[None]] | None = None,
        task_sync_service: Any = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.auth = auth or AuthManager(self.settings)
        self.client = client or RMCloudClient(auth=self.auth, settings=self.settings)
        self.db = db or Database(settings=self.settings)
        self.blob_store = blob_store or BlobStore(settings=self.settings)
        self.on_doc_indexed = on_doc_indexed
        self.exporter = exporter or Exporter(db=self.db, blob_store=self.blob_store, settings=self.settings)
        self.delivery_manager = delivery_manager
        self.on_pages_changed = on_pages_changed
        self.on_sync_complete: Callable[[], Awaitable[None]] | None = None
        self.task_sync_service = task_sync_service

        self._task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._running = False
        self._sync_lock = asyncio.Lock()
        self.demo_mode: bool = False
        self._progress: dict[str, Any] = {
            "is_syncing": False,
            "stage": "idle",
            "total_docs": 0,
            "current_doc_idx": 0,
            "current_doc_name": "",
            "current_doc_id": "",
            "current_file": "",
            "docs_updated": 0,
            "bytes_downloaded": 0,
            "started_at": 0.0,
            "recent_activity": [],
        }

    def _add_recent_activity(self, item: dict[str, Any]) -> None:
        activity = self._progress["recent_activity"]
        activity.insert(0, item)
        if len(activity) > 30:
            activity.pop()

    @property
    def status(self) -> dict[str, Any]:
        return {
            "status": "idle" if self.demo_mode else self.db.get_state("sync_status", "idle"),
            "last_sync_time": float(self.db.get_state("last_sync_time", "0")),
            "last_generation": int(self.db.get_state("last_generation", "0")),
            "last_root_hash": self.db.get_state("last_root_hash", ""),
            "last_error": "" if self.demo_mode else self.db.get_state("sync_error", ""),
            "is_authenticated": True if self.demo_mode else self.auth.tokens.is_authenticated,
            "demo_mode": self.demo_mode,
            "progress": dict(self._progress),
        }

    async def sync_once(self) -> dict[str, Any]:
        """Process pending notebooks outside the sync lock, including on unchanged roots."""
        result = await self._pull()
        if result.get("status") == "idle" and self.on_sync_complete:
            try:
                await self.on_sync_complete()
            except Exception as exc:
                logger.warning("Post-sync processing failed (%s)", type(exc).__name__)
        return result

    async def _pull(self) -> dict[str, Any]:
        if self.demo_mode:
            return {"status": "demo", "demo_mode": True}

        if not self.auth.tokens.is_authenticated:
            self.db.set_state("sync_status", "unauthenticated")
            return {"status": "unauthenticated"}

        if self._sync_lock.locked():
            logger.debug("Sync already in progress; skipping trigger")
            return {"status": "in_progress"}

        changed_pages: dict[str, list[int]] = {}
        first_sync = False
        sync_result: dict[str, Any] | None = None

        async with self._sync_lock:
            self.db.set_state("sync_status", "syncing")
            self.db.set_state("sync_error", "")
            self._progress["is_syncing"] = True
            self._progress["stage"] = "checking_cloud"
            self._progress["started_at"] = time.time()
            self._progress["current_doc_idx"] = 0
            self._progress["docs_updated"] = 0
            start_time = time.time()
            try:
                root_hash, generation, schema_version = await self.client.get_root()
                last_root = self.db.get_state("last_root_hash", "")
                first_sync = not bool(last_root)

                if root_hash == last_root:
                    logger.debug("Remote root hash unchanged (%s, gen %d)", root_hash, generation)
                    self.db.set_state("sync_status", "idle")
                    self.db.set_state("last_sync_time", str(time.time()))
                    self._progress["is_syncing"] = False
                    self._progress["stage"] = "idle"
                    return {
                        "status": "idle",
                        "changed": False,
                        "generation": generation,
                        "root_hash": root_hash,
                        "duration_s": time.time() - start_time,
                    }

                logger.info(
                    "Remote root changed: %s -> %s (generation %d)",
                    last_root[:12] if last_root else "empty",
                    root_hash[:12],
                    generation,
                )

                # Download and save root index
                self._progress["stage"] = "fetching_root"
                root_entries, _, root_raw = await self.client.get_root_index(root_hash)
                self.blob_store.put(root_hash, root_raw, verify=True)

                doc_tuples: list[tuple[str, str]] = []
                changed_pages: dict[str, list[int]] = {}
                updated_count = 0
                self._progress["stage"] = "syncing_documents"
                self._progress["total_docs"] = len(root_entries)

                for idx, entry in enumerate(root_entries):
                    doc_id = entry.doc_id
                    doc_hash = entry.hash
                    doc_tuples.append((doc_id, doc_hash))

                    self._progress["current_doc_idx"] = idx + 1
                    self._progress["current_doc_id"] = doc_id
                    existing_doc = self.db.get_document(doc_id)
                    doc_name = existing_doc.get("visible_name", doc_id) if existing_doc else doc_id
                    self._progress["current_doc_name"] = doc_name

                    # Check if document has been modified
                    if existing_doc and existing_doc.get("doc_hash") == doc_hash:
                        continue

                    page_idxs = await self._sync_document(doc_id, doc_hash, name_hint=doc_name)
                    if page_idxs:
                        changed_pages[doc_id] = page_idxs
                    updated_count += 1
                    self._progress["docs_updated"] = updated_count

                # Mirror remote deletions: any previously cloud-synced doc absent from cloud root
                # was emptied from tablet trash or removed remotely.
                remote_ids = {doc_id for doc_id, _ in doc_tuples}
                removed_ids = self.db.soft_delete_missing_cloud_docs(remote_ids)
                if removed_ids:
                    logger.info("Marked %d remotely deleted document(s) as deleted locally", len(removed_ids))

                # Record overall snapshot
                self.db.record_snapshot(root_hash, generation, schema_version, doc_tuples)
                self.db.set_state("last_root_hash", root_hash)
                self.db.set_state("last_generation", str(generation))
                self.db.set_state("last_sync_time", str(time.time()))
                if first_sync and not self.db.get_state("task_last_library_scan", ""):
                    # Honor "no first-sync OCR" so scheduled task sync doesn't scan old history on boot.
                    self.db.set_state("task_last_library_scan", str(time.time()))
                self.db.set_state("sync_status", "idle")
                self._progress["is_syncing"] = False
                self._progress["stage"] = "idle"
                self._progress["current_file"] = ""
                self._progress["current_doc_name"] = ""

                logger.info(
                    "Sync complete in %.2fs: %d documents in cloud, %d updated",
                    time.time() - start_time,
                    len(doc_tuples),
                    updated_count,
                )

                sync_result = {
                    "status": "idle",
                    "changed": True,
                    "generation": generation,
                    "root_hash": root_hash,
                    "total_docs": len(doc_tuples),
                    "updated_docs": updated_count,
                    "removed_docs": len(removed_ids),
                    "duration_s": time.time() - start_time,
                }

            except Exception as e:
                err_msg = f"Sync failed: {e}"
                logger.exception(err_msg)
                self.db.set_state("sync_status", "error")
                self.db.set_state("sync_error", str(e))
                self._progress["is_syncing"] = False
                self._progress["stage"] = "error"
                return {"status": "error", "error": str(e)}

        # Run outside _sync_lock so task notebook pushes don't deadlock on _sync_lock.
        # Skipped on the first sync of a library: that would OCR every page ever written.
        if changed_pages and not first_sync and self.on_pages_changed:
            await self.on_pages_changed(changed_pages)

        return sync_result or {"status": "idle", "changed": False}

    async def _sync_document(self, doc_id: str, doc_hash: str, name_hint: str = "") -> list[int]:
        """Fetch index and all subfiles for a single document.

        Returns the indexes of pages whose handwriting (.rm file) is new or changed.
        """
        logger.debug("Syncing document %s (hash %s)", doc_id, doc_hash[:12])
        old_doc = self.db.get_document(doc_id)
        old_files = {f["file_id"]: f["blob_hash"] for f in (old_doc or {}).get("files", [])}
        file_entries, _, doc_index_raw = await self.client.get_doc_index(doc_hash, doc_id)
        # Note: Document schema indexes are addressed by HashEntries (Merkle hash of children)
        self.blob_store.put(doc_hash, doc_index_raw, verify=False)

        files_meta: list[dict[str, Any]] = []
        metadata_content: dict[str, Any] = {}
        content_data: dict[str, Any] = {}

        for f_entry in file_entries:
            file_id = f_entry.doc_id
            blob_hash = f_entry.hash
            blob_size = f_entry.size
            self._progress["current_file"] = f"{name_hint or doc_id} / {file_id}"

            # Download blob if not present locally
            if not self.blob_store.has(blob_hash):
                raw_blob = await self.client.get_blob(blob_hash, filename=file_id)
                self.blob_store.put(blob_hash, raw_blob, verify=True)
                self._progress["bytes_downloaded"] += len(raw_blob)
            else:
                raw_blob = self.blob_store.get(blob_hash)

            files_meta.append({
                "file_id": file_id,
                "blob_hash": blob_hash,
                "file_type": file_id.split(".")[-1] if "." in file_id else "",
                "size": blob_size,
            })

            # Parse metadata
            if file_id.endswith(".metadata"):
                try:
                    metadata_content = json.loads(raw_blob.decode("utf-8"))
                except Exception as e:
                    logger.warning("Failed to parse metadata for %s: %s", doc_id, e)

            # Parse content
            elif file_id.endswith(".content"):
                try:
                    content_data = json.loads(raw_blob.decode("utf-8"))
                except Exception as e:
                    logger.warning("Failed to parse content for %s: %s", doc_id, e)

        # Build document record
        is_collection = metadata_content.get("type") == "CollectionType"
        doc_type = "CollectionType" if is_collection else "DocumentType"
        file_type = content_data.get("fileType", "notebook") if not is_collection else ""
        if not file_type:
            file_type = "notebook" if not is_collection else ""

        # Parse pages
        pages: list[dict[str, Any]] = []
        c_pages_raw = content_data.get("cPages")
        if isinstance(c_pages_raw, dict) and "pages" in c_pages_raw:
            # Modern firmware 3.0+ cPages format
            c_pages = c_pages_raw["pages"]
            generated = any(t.get("name") == GENERATED_TASK_TAG for t in content_data.get("tags", []) if isinstance(t, dict))
            sorted_c_pages = sorted(c_pages, key=_cpage_sort_key)
            for p in sorted_c_pages:
                is_deleted = _cpage_deleted(p)

                # Tombstones remain in the immutable .content blob for device merges.
                # Only visible generated pages have a reader index or task checkboxes.
                if generated and is_deleted:
                    continue
                redir_val = p.get("redir", {})
                redir_idx = -1
                if isinstance(redir_val, dict):
                    redir_idx = int(redir_val.get("value", -1))
                elif isinstance(redir_val, int):
                    redir_idx = redir_val

                pages.append({
                    "page_idx": len(pages),
                    "page_id": p.get("id", ""),
                    "deleted": is_deleted,
                    "redir": redir_idx,
                })
        else:
            # Legacy pages array
            legacy_pages = content_data.get("pages", [])
            for idx, page_id in enumerate(legacy_pages):
                pages.append({
                    "page_idx": idx,
                    "page_id": page_id,
                    "deleted": False,
                    "redir": -1,
                })

        # Tags
        tags: list[dict[str, Any]] = []
        for t in content_data.get("tags", []):
            if isinstance(t, dict):
                tags.append({
                    "tag": t.get("name", ""),
                    "page_id": "",
                    "timestamp": t.get("timestamp", 0),
                })
        for pt in content_data.get("pageTags", []):
            if isinstance(pt, dict):
                tags.append({
                    "tag": pt.get("name", ""),
                    "page_id": pt.get("pageId", ""),
                    "timestamp": pt.get("timestamp", 0),
                })

        doc_record = {
            "id": doc_id,
            "visible_name": metadata_content.get("visibleName", doc_id),
            "type": doc_type,
            "parent_id": metadata_content.get("parent", ""),
            "last_modified": str(metadata_content.get("lastModified", "")),
            "last_opened": str(metadata_content.get("lastOpened", "")),
            "last_opened_page": int(metadata_content.get("lastOpenedPage", 0)),
            "pinned": bool(metadata_content.get("pinned", False)),
            "deleted": bool(metadata_content.get("deleted", False)),
            "file_type": file_type,
            "page_count": len([p for p in pages if not p["deleted"]]),
            "doc_hash": doc_hash,
        }

        self.db.upsert_document(doc_record)
        self.db.set_document_files(doc_hash, files_meta)
        self.db.set_document_pages(doc_hash, pages)
        self.db.set_document_tags(doc_id, tags)

        new_files = {f["file_id"]: f["blob_hash"] for f in files_meta}
        old_page_ids = {p["page_idx"]: p["page_id"] for p in (old_doc or {}).get("pages", []) if not p["deleted"]}
        new_page_ids = {p["page_idx"]: p["page_id"] for p in pages if not p["deleted"]}
        changed_page_idxs = sorted(
            idx for idx in old_page_ids.keys() | new_page_ids.keys()
            if old_page_ids.get(idx) != new_page_ids.get(idx)
            or new_files.get(f"{doc_id}/{new_page_ids.get(idx)}.rm") != old_files.get(f"{doc_id}/{old_page_ids.get(idx)}.rm")
        )

        self._add_recent_activity({
            "timestamp": time.time(),
            "doc_id": doc_id,
            "name": doc_record["visible_name"],
            "type": doc_record["file_type"] or doc_record["type"],
            "pages": doc_record["page_count"],
            "status": "synced",
        })

        if doc_record["type"] != "CollectionType" and not doc_record["deleted"]:
            try:
                self.exporter.warm_thumbnail(doc_id, doc_hash)
            except Exception as e:
                logger.debug("Failed to warm thumbnail for %s: %s", doc_id, e)

        if self.on_doc_indexed and not doc_record["deleted"]:
            try:
                self.on_doc_indexed(doc_id, doc_hash)
            except Exception as e:
                logger.warning("Error running on_doc_indexed callback for %s: %s", doc_id, e)

        return [] if doc_record["deleted"] else changed_page_idxs

    async def push_document(
        self,
        file_bytes: bytes,
        filename: str,
        parent_id: str = "",
        file_type: str = "pdf",
    ) -> dict[str, Any]:
        """Upload a PDF or EPUB document to reMarkable Cloud and trigger sync."""
        if self.demo_mode:
            return {"status": "demo", "demo_mode": True}
        if not self.auth.tokens.is_authenticated:
            return {"status": "unauthenticated"}

        try:
            res = await self.client.upload_document(
                file_bytes=file_bytes,
                filename=filename,
                parent_id=parent_id or "",
                file_type=file_type,
            )
            # Schedule immediate sync cycle to ingest the new cloud document
            self.spawn(self.sync_once())
            return {"status": "ok", "result": res}
        except Exception as e:
            logger.error("Failed to push document %s to reMarkable Cloud: %s", filename, e)
            return {"status": "error", "error": str(e)}

    async def _commit_root(
        self,
        mutate: Callable[[list[Entry]], list[Entry] | None],
        *,
        initial: tuple[list[Entry], int, str] | None = None,
    ) -> bool:
        """Read root index, apply ``mutate(entries)``, upload, and commit; retry once on 412 conflict."""
        current = initial
        for attempt in range(2):
            if current is None:
                root_hash, gen, schema = await self.client.get_root()
                entries, _, _ = await self.client.get_root_index(root_hash)
            else:
                entries, gen, schema = current
                current = None

            new_entries = mutate(entries)
            if new_entries is None:
                return False

            new_root_bytes = format_index(new_entries, schema=schema, doc_id=".").encode("utf-8")
            new_root_hash = compute_root_hash(new_root_bytes)
            await self.client.put_blob(
                new_root_hash,
                new_root_bytes,
                "root.docSchema",
                content_type="text/plain; charset=UTF-8",
            )
            try:
                await self.client.update_root(new_root_hash, gen, broadcast=True)
                return True
            except RMCloudError as exc:
                if exc.status_code == 412 and attempt == 0:
                    logger.info("Root generation %d conflicted (412); re-reading root and retrying once", gen)
                    continue
                raise
        return False

    async def create_remote_folder(self, folder_id: str, name: str, parent_id: str = "") -> bool:
        """Create a collection folder on reMarkable Cloud and broadcast update."""
        if self.demo_mode or not self.auth.tokens.is_authenticated:
            return False

        async with self._sync_lock:
            try:
                now_ms = str(int(time.time() * 1000))
                meta_dict = {
                    "createdTime": now_ms,
                    "lastModified": now_ms,
                    "new": True,
                    "parent": parent_id or "",
                    "pinned": False,
                    "source": "",
                    "type": "CollectionType",
                    "visibleName": name,
                }
                meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
                meta_hash = hashlib.sha256(meta_bytes).hexdigest()

                meta_entry = Entry(
                    hash=meta_hash,
                    type="0",
                    doc_id=f"{folder_id}.metadata",
                    subfiles=0,
                    size=len(meta_bytes),
                )
                # Same v4 index format the cloud and tablet write, as in push_local_notebook.
                doc_schema_bytes = format_index([meta_entry], schema="4", doc_id=folder_id).encode("utf-8")
                folder_doc_hash = hashlib.sha256(doc_schema_bytes).hexdigest()

                # 1. Upload metadata blob
                await self.client.put_blob(meta_hash, meta_bytes, f"{folder_id}.metadata")

                # 2. Upload docSchema blob
                await self.client.put_blob(
                    folder_doc_hash,
                    doc_schema_bytes,
                    f"{folder_id}.docSchema",
                    content_type="text/plain; charset=UTF-8",
                )

                # 3. Add to cloud root index and broadcast
                folder_entry = Entry(
                    hash=folder_doc_hash,
                    type="0",
                    doc_id=folder_id,
                    subfiles=1,
                    size=len(meta_bytes),
                )
                await self._commit_root(lambda entries: [*entries, folder_entry])
                # Don't record new_root_hash as synced: the next sync pulls it back so any
                # concurrent tablet edits included in that root are never skipped.
                self.trigger()
                logger.info("Created folder %s (%s) on reMarkable Cloud", name, folder_id)
                return True
            except Exception as e:
                logger.warning("Failed to create remote folder %s on cloud: %s", name, e)
                return False

    async def update_remote_metadata(self, doc_id: str, updates: dict[str, Any]) -> bool:
        """Merge fields into the latest cloud metadata, preserving concurrent tablet edits."""
        result = await self._patch_remote_metadata({doc_id: updates})
        return bool(result["moved"] or result["unchanged"])

    async def move_remote_document(self, doc_id: str, new_parent_id: str = "") -> bool:
        """Update parent ID for a document or folder on reMarkable Cloud and broadcast."""
        result = await self.move_remote_documents([(doc_id, new_parent_id)])
        return bool(result.get("moved") or result.get("unchanged"))

    async def move_remote_documents(self, moves: list[tuple[str, str]]) -> dict[str, Any]:
        """Batch-update parent IDs on reMarkable Cloud in a single atomic root commit.

        Accepts a list of ``(doc_id, new_parent_id)`` pairs, updates each document's
        ``.metadata`` and ``.docSchema`` blobs with bounded concurrency, then commits
        a single updated root index so bulk moves never collide on root generation.
        """
        return await self._patch_remote_metadata({doc_id: {"parent": parent or ""} for doc_id, parent in moves if doc_id})

    async def _patch_remote_metadata(self, changes: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Commit metadata changes together, retaining the batch move result format."""
        if self.demo_mode or not self.auth.tokens.is_authenticated or not changes:
            return {"moved": [], "unchanged": [], "skipped": [], "failed": []}

        moved_ids: list[str] = []
        unchanged_ids: list[str] = []
        skipped_ids: list[str] = []
        failed_ids: list[str] = []

        async with self._sync_lock:
            try:
                root_hash, gen, schema = await self.client.get_root()
                entries, _, _ = await self.client.get_root_index(root_hash)
                entries_by_id = {e.doc_id: e for e in entries}

                semaphore = asyncio.Semaphore(max(1, self.settings.max_concurrent_downloads))
                updated_entries_by_id: dict[str, Entry] = {}

                async def _update_one(doc_id: str, updates: dict[str, Any]) -> None:
                    doc_entry = entries_by_id.get(doc_id)
                    if not doc_entry:
                        logger.debug("Document %s not found in cloud root; skipping metadata update", doc_id)
                        skipped_ids.append(doc_id)
                        return

                    async with semaphore:
                        try:
                            doc_entries, doc_schema_ver, _ = await self.client.get_doc_index(doc_entry.hash, doc_id)
                            meta_entry = next((e for e in doc_entries if e.doc_id.endswith(".metadata")), None)
                            if not meta_entry:
                                skipped_ids.append(doc_id)
                                return

                            raw_meta = await self.client.get_blob(meta_entry.hash, meta_entry.doc_id)
                            meta_dict = json.loads(raw_meta.decode("utf-8"))
                            if all(meta_dict.get(key) == value for key, value in updates.items()):
                                unchanged_ids.append(doc_id)
                                return

                            meta_dict.update(updates)
                            meta_dict["lastModified"] = str(int(time.time() * 1000))
                            new_meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
                            new_meta_hash = hashlib.sha256(new_meta_bytes).hexdigest()

                            await self.client.put_blob(new_meta_hash, new_meta_bytes, meta_entry.doc_id)

                            updated_doc_entries = [
                                Entry(
                                    hash=new_meta_hash,
                                    type=e.type,
                                    doc_id=e.doc_id,
                                    subfiles=e.subfiles,
                                    size=len(new_meta_bytes),
                                )
                                if e.doc_id == meta_entry.doc_id
                                else e
                                for e in doc_entries
                            ]
                            doc_schema_bytes = format_index(
                                updated_doc_entries, schema=doc_schema_ver, doc_id=doc_id
                            ).encode("utf-8")
                            if doc_schema_ver == "4":
                                new_doc_hash = hashlib.sha256(doc_schema_bytes).hexdigest()
                            else:
                                new_doc_hash = compute_doc_index_hash(updated_doc_entries)

                            await self.client.put_blob(
                                new_doc_hash,
                                doc_schema_bytes,
                                f"{doc_id}.docSchema",
                                content_type="text/plain; charset=UTF-8",
                            )

                            total_doc_size = sum(e.size for e in updated_doc_entries)
                            updated_entries_by_id[doc_id] = Entry(
                                hash=new_doc_hash,
                                type=doc_entry.type,
                                doc_id=doc_entry.doc_id,
                                subfiles=len(updated_doc_entries),
                                size=total_doc_size,
                            )
                            moved_ids.append(doc_id)
                        except Exception as item_err:
                            logger.warning("Failed to prepare metadata update for %s: %s", doc_id, item_err)
                            failed_ids.append(doc_id)

                await asyncio.gather(*(_update_one(did, pid) for did, pid in changes.items()))

                if not updated_entries_by_id:
                    return {"moved": moved_ids, "unchanged": unchanged_ids, "skipped": skipped_ids, "failed": failed_ids}

                base = {e.doc_id: e.hash for e in entries}

                def _replace(cur: list[Entry]) -> list[Entry] | None:
                    # A conflict retry must not overwrite a document the tablet changed meanwhile.
                    if any(base.get(e.doc_id) != e.hash for e in cur if e.doc_id in updated_entries_by_id):
                        return None
                    return [updated_entries_by_id.get(e.doc_id, e) for e in cur]

                if not await self._commit_root(_replace, initial=(entries, gen, schema)):
                    raise RMCloudError("Documents changed on the tablet during the update; try again")
                self.trigger()
                logger.info("Updated metadata for %d document(s) on reMarkable Cloud in one root commit", len(moved_ids))
                return {"moved": moved_ids, "unchanged": unchanged_ids, "skipped": skipped_ids, "failed": failed_ids}
            except Exception as e:
                logger.warning("Failed to update metadata for %d remote document(s): %s", len(changes), e)
                return {"moved": [], "unchanged": unchanged_ids, "skipped": skipped_ids, "failed": list(changes)}

    async def delete_remote_document(self, doc_id: str) -> bool:
        """Move the top-level item to tablet Trash, keeping its descendants intact."""
        return await self.move_remote_document(doc_id, "trash")

    async def delete_remote_documents(self, doc_ids: list[str]) -> bool:
        """Remove one or more documents/folders from reMarkable Cloud root index in one commit."""
        if self.demo_mode or not self.auth.tokens.is_authenticated:
            return False
        target_ids = {d for d in doc_ids if d}
        if not target_ids:
            return True

        async with self._sync_lock:
            try:
                deleted_count = 0

                def _mutate(entries: list[Entry]) -> list[Entry] | None:
                    nonlocal deleted_count
                    filtered = [e for e in entries if e.doc_id not in target_ids]
                    deleted_count = len(entries) - len(filtered)
                    return filtered if deleted_count else None

                if not await self._commit_root(_mutate):
                    return True

                self.trigger()
                logger.info("Deleted %d document(s) from reMarkable Cloud", deleted_count)
                return True
            except Exception as e:
                logger.warning("Failed to delete remote document(s) %s on cloud: %s", sorted(target_ids), e)
                return False

    def refresh_tasks_notebook(self, editor: Any, title: str | None = None) -> dict[str, Any]:
        """Rebuild the consolidated Tasks notebook and update it in the cloud. Call on the event loop.

        With no title, keeps the notebook's current name (or "Tasks" the first time).
        Does nothing while Tasks notebook sync is switched off (another app maintains it).
        """
        from rmcompanion.intelligence.task_extractor import tasks_notebook_sync_enabled

        if not self.db.task_engine_enabled or not tasks_notebook_sync_enabled(self.db):
            return {"id": "", "skipped": True, "notebook_sync": False}
        if title is None:
            known = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "")
            title = ((self.db.get_document(known) or {}).get("visible_name") if known else None) or "Tasks"
        res = editor.sync_tasks_to_notebook(title)
        self.spawn(self.push_local_notebook(res["id"]))
        return res

    async def push_local_notebook(self, doc_id: str, *, expected_hash: str = "") -> bool:
        """Upload a locally built notebook to the cloud under its own ID, replacing any older copy.

        Used for every notebook we create or edit (Tasks, Quick Notes, typed pages, Markdown
        imports) so the tablet keeps one document that updates in place.
        """
        if self.demo_mode or not self.auth.tokens.is_authenticated:
            return False
        doc = self.db.get_document(doc_id)
        if not doc:
            return False

        from rmcompanion.task_role import task_role_lock

        if any(t["tag"] == GENERATED_TASK_TAG and not t["page_id"] for t in doc.get("tags", [])):
            with task_role_lock(self.db):
                if not self.db.task_engine_enabled:
                    return False
                # A tablet can edit this notebook between our last pull and this print.
                # Check the observed document version before replacing its root entry.
                with self.db.connect() as conn:
                    row = conn.execute("""
                        SELECT sd.doc_hash FROM snapshot_docs sd JOIN snapshots s USING(root_hash)
                        WHERE sd.doc_id=? ORDER BY s.generation DESC LIMIT 1
                    """, (doc_id,)).fetchone()
                known = {self.db.get_state(f"task_published_hash:{doc_id}")}
                if row:
                    known.add(row[0])
                return await self._push_notebook(doc, known)
        return await self._push_notebook(doc, {expected_hash} if expected_hash else None, require_existing=bool(expected_hash))

    async def _push_notebook(self, doc: dict[str, Any], known: set[str] | None = None, *, require_existing: bool = False) -> bool:
        doc_id = doc["id"]
        async with self._sync_lock:
            try:
                files = doc.get("files", [])
                for f in files:
                    await self.client.put_blob(f["blob_hash"], self.blob_store.get(f["blob_hash"]), f["file_id"])

                file_entries = [
                    Entry(hash=f["blob_hash"], type="0", doc_id=f["file_id"], subfiles=0, size=f["size"]) for f in files
                ]
                doc_schema_bytes = format_index(file_entries, schema="4", doc_id=doc_id).encode("utf-8")
                new_doc_hash = hashlib.sha256(doc_schema_bytes).hexdigest()
                await self.client.put_blob(
                    new_doc_hash, doc_schema_bytes, f"{doc_id}.docSchema", content_type="text/plain; charset=UTF-8"
                )

                doc_entry = Entry(
                    hash=new_doc_hash,
                    type="0",
                    doc_id=doc_id,
                    subfiles=len(file_entries),
                    size=sum(e.size for e in file_entries),
                )

                def _mutate(entries: list[Entry]) -> list[Entry] | None:
                    if known is not None:
                        remote = next((e.hash for e in entries if e.doc_id == doc_id), None)
                        if (remote or require_existing) and remote != new_doc_hash and remote not in known:
                            logger.info("Pulling newer tablet edits before publishing notebook %s", doc_id)
                            self.trigger()
                            return None
                    return [e for e in entries if e.doc_id != doc_id] + [doc_entry]

                if not await self._commit_root(_mutate):
                    return False
                if known is not None and not require_existing:
                    self.db.set_state(f"task_published_hash:{doc_id}", new_doc_hash)
                # Not recording the new root as synced: the next sync pulls it back, so the local
                # record matches exactly what the cloud holds.
                self.trigger()
                logger.info("Pushed notebook %s (%s) to reMarkable Cloud", doc.get("visible_name"), doc_id)
                return True
            except Exception as e:
                logger.warning("Failed to push notebook %s to cloud: %s", doc_id, e)
                return False

    async def update_remote_position(self, doc_id: str, page_idx: int) -> bool:
        """Update lastOpenedPage in cloud metadata and content blobs, then broadcast root update."""
        if self.demo_mode or not self.auth.tokens.is_authenticated:
            return False

        async with self._sync_lock:
            try:
                root_hash, gen, schema = await self.client.get_root()
                entries, _, _ = await self.client.get_root_index(root_hash)

                doc_entry = next((e for e in entries if e.doc_id == doc_id), None)
                if not doc_entry:
                    logger.debug("Document %s not found in cloud root; skipping remote position update", doc_id)
                    return False

                doc_entries, doc_schema_ver, _ = await self.client.get_doc_index(doc_entry.hash, doc_id)
                meta_entry = next((e for e in doc_entries if e.doc_id.endswith(".metadata")), None)
                if not meta_entry:
                    return False

                content_entry = next((e for e in doc_entries if e.doc_id.endswith(".content")), None)

                now_ms = str(int(time.time() * 1000))
                new_meta_hash = None
                new_meta_bytes = None
                new_content_hash = None
                new_content_bytes = None

                # 1. Update metadata
                raw_meta = await self.client.get_blob(meta_entry.hash, meta_entry.doc_id)
                meta_dict = json.loads(raw_meta.decode("utf-8"))
                meta_dict["lastOpenedPage"] = page_idx
                meta_dict["lastOpened"] = now_ms
                new_meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
                new_meta_hash = hashlib.sha256(new_meta_bytes).hexdigest()

                await self.client.put_blob(new_meta_hash, new_meta_bytes, meta_entry.doc_id)

                # 2. Update content if present
                if content_entry:
                    try:
                        raw_content = await self.client.get_blob(content_entry.hash, content_entry.doc_id)
                        content_dict = json.loads(raw_content.decode("utf-8"))
                        page_id = ""
                        if "cPages" in content_dict and isinstance(content_dict["cPages"], dict):
                            raw_c_pages = content_dict["cPages"].get("pages", [])
                            # Same order as _sync_document; lastOpenedPage counts visible pages only.
                            active_c_pages = sorted(
                                (cp for cp in raw_c_pages if isinstance(cp, dict) and not _cpage_deleted(cp)),
                                key=_cpage_sort_key,
                            )
                            if 0 <= page_idx < len(active_c_pages):
                                cp = active_c_pages[page_idx]
                                page_id = cp.get("id", "")
                        elif (
                            "pages" in content_dict
                            and isinstance(content_dict["pages"], list)
                            and 0 <= page_idx < len(content_dict["pages"])
                        ):
                            page_id = str(content_dict["pages"][page_idx])

                        if "cPages" in content_dict and isinstance(content_dict["cPages"], dict) and page_id:
                            if "lastOpened" not in content_dict["cPages"] or not isinstance(content_dict["cPages"]["lastOpened"], dict):
                                content_dict["cPages"]["lastOpened"] = {}
                            content_dict["cPages"]["lastOpened"]["value"] = page_id
                            content_dict["cPages"]["lastOpened"]["timestamp"] = f"1:{page_idx + 1}"

                            new_content_bytes = json.dumps(content_dict, indent=2).encode("utf-8")
                            new_content_hash = hashlib.sha256(new_content_bytes).hexdigest()
                            await self.client.put_blob(new_content_hash, new_content_bytes, content_entry.doc_id)
                    except Exception as ex:
                        logger.debug("Failed updating remote .content blob for %s: %s", doc_id, ex)

                # 3. Update doc index
                updated_doc_entries = []
                for e in doc_entries:
                    if e.doc_id == meta_entry.doc_id and new_meta_hash and new_meta_bytes:
                        updated_doc_entries.append(
                            Entry(hash=new_meta_hash, type=e.type, doc_id=e.doc_id, subfiles=e.subfiles, size=len(new_meta_bytes))
                        )
                    elif content_entry and e.doc_id == content_entry.doc_id and new_content_hash and new_content_bytes:
                        updated_doc_entries.append(
                            Entry(hash=new_content_hash, type=e.type, doc_id=e.doc_id, subfiles=e.subfiles, size=len(new_content_bytes))
                        )
                    else:
                        updated_doc_entries.append(e)

                doc_schema_bytes = format_index(updated_doc_entries, schema=doc_schema_ver, doc_id=doc_id).encode("utf-8")
                if doc_schema_ver == "4":
                    new_doc_hash = hashlib.sha256(doc_schema_bytes).hexdigest()
                else:
                    new_doc_hash = compute_doc_index_hash(updated_doc_entries)

                await self.client.put_blob(
                    new_doc_hash,
                    doc_schema_bytes,
                    f"{doc_id}.docSchema",
                    content_type="text/plain; charset=UTF-8",
                )

                # 4. Update root index
                total_doc_size = sum(e.size for e in updated_doc_entries)
                updated_doc_entry = Entry(
                    hash=new_doc_hash,
                    type=doc_entry.type,
                    doc_id=doc_entry.doc_id,
                    subfiles=len(updated_doc_entries),
                    size=total_doc_size,
                )
                base_hash = doc_entry.hash

                def _replace(cur: list[Entry]) -> list[Entry] | None:
                    # A conflict retry must not overwrite tablet edits to this document.
                    if any(e.doc_id == doc_id and e.hash != base_hash for e in cur):
                        return None
                    return [updated_doc_entry if e.doc_id == doc_id else e for e in cur]

                if not await self._commit_root(_replace, initial=(entries, gen, schema)):
                    logger.info("Skipped position update for %s: the tablet changed it meanwhile", doc_id)
                    return False
                self.trigger()
                logger.info("Updated reading position for doc %s to page %d on reMarkable Cloud", doc_id, page_idx)
                return True
            except Exception as e:
                logger.warning("Failed to update remote position for doc %s on cloud: %s", doc_id, e)
                return False

    def start_background_loop(self) -> None:
        """Start recurring background sync task."""
        if self._running:
            return
        self._running = True

        async def _loop() -> None:
            logger.info(
                "Starting background sync loop (every %ds)",
                self.settings.sync_interval_seconds,
            )
            while self._running:
                try:
                    if not self.demo_mode:
                        await self.sync_once()
                        if self.delivery_manager:
                            try:
                                await self.delivery_manager.check_scheduled_delivery()
                            except Exception as de:
                                logger.error("Error checking scheduled delivery: %s", de)
                        if self.task_sync_service:
                            try:
                                await self.task_sync_service.check_scheduled_sync()
                            except Exception as te:
                                logger.error("Error checking scheduled external task sync: %s", te)
                except Exception as e:
                    logger.error("Unexpected error in background sync loop: %s", e)
                await asyncio.sleep(self.settings.sync_interval_seconds)

        self._task = asyncio.create_task(_loop())

    def trigger(self) -> None:
        """Trigger an immediate background sync pass if not already syncing."""
        if self.demo_mode:
            return
        if not self._progress.get("is_syncing", False):
            self.spawn(self.sync_once())

    def spawn(self, coro: Any) -> None:
        """Run a cloud push in the background. Must be called on the event loop.

        Keeps a reference to the task: asyncio only holds weak ones, so an
        unreferenced task can be garbage collected mid-run and the push lost.
        """
        if self.demo_mode or not self.auth.tokens.is_authenticated:
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def stop(self) -> None:
        """Stop background sync loop."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("Background sync loop stopped")
