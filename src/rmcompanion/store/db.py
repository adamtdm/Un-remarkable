"""SQLite database for reMarkable documents, snapshots, versions, and full-text search."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from rmcompanion.config import Settings, get_settings
from rmcompanion.task_rules import GENERATED_TASK_TAG, source_fingerprint

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    root_hash TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    schema_version TEXT NOT NULL,
    doc_count INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshot_docs (
    root_hash TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    doc_hash TEXT NOT NULL,
    PRIMARY KEY (root_hash, doc_id)
);

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    visible_name TEXT NOT NULL,
    type TEXT NOT NULL,             -- DocumentType or CollectionType
    parent_id TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    last_opened TEXT NOT NULL DEFAULT '',
    last_opened_page INTEGER NOT NULL DEFAULT 0,
    pinned BOOLEAN NOT NULL DEFAULT 0,
    deleted BOOLEAN NOT NULL DEFAULT 0,
    exclude_from_search BOOLEAN NOT NULL DEFAULT 0,
    file_type TEXT NOT NULL DEFAULT 'notebook', -- notebook, pdf, epub
    page_count INTEGER NOT NULL DEFAULT 0,
    doc_hash TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- A tablet trashes a folder by changing only its own parent. UNION also
-- terminates if a corrupt library contains a cycle.
CREATE VIEW IF NOT EXISTS trashed_documents AS
WITH RECURSIVE trash(id) AS (
    SELECT id FROM documents WHERE parent_id = 'trash'
    UNION
    SELECT d.id FROM documents d JOIN trash t ON d.parent_id = t.id
)
SELECT id FROM trash;

CREATE TABLE IF NOT EXISTS document_versions (
    doc_id TEXT NOT NULL,
    doc_hash TEXT NOT NULL,
    visible_name TEXT NOT NULL,
    last_modified TEXT NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (doc_id, doc_hash)
);

CREATE TABLE IF NOT EXISTS document_files (
    doc_hash TEXT NOT NULL,
    file_id TEXT NOT NULL,
    blob_hash TEXT NOT NULL,
    file_type TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (doc_hash, file_id)
);

CREATE TABLE IF NOT EXISTS document_pages (
    doc_hash TEXT NOT NULL,
    page_idx INTEGER NOT NULL,
    page_id TEXT NOT NULL,
    deleted BOOLEAN NOT NULL DEFAULT 0,
    redir INTEGER NOT NULL DEFAULT -1,
    PRIMARY KEY (doc_hash, page_idx)
);

CREATE TABLE IF NOT EXISTS document_tags (
    doc_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    page_id TEXT NOT NULL DEFAULT '',
    timestamp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (doc_id, tag, page_id)
);

-- Full-text search virtual table
CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    doc_id,
    page_idx,
    source,      -- 'title', 'tag', 'typed_text', 'highlight', 'pdf_text'
    content,
    tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'processing',
    summary TEXT,
    markdown TEXT,
    doc_id TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    page_idx INTEGER NOT NULL DEFAULT 0,
    raw_text TEXT NOT NULL,
    clean_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',         -- 'open', 'completed'
    marker_type TEXT NOT NULL DEFAULT 'star',     -- 'star', 'checkbox', 'todo', 'external'
    fingerprint TEXT UNIQUE,
    created_at REAL NOT NULL,
    completed_at REAL,
    external_provider TEXT NOT NULL DEFAULT '',
    external_list_id TEXT NOT NULL DEFAULT '',
    external_list_name TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    external_synced_at REAL,
    sync_source TEXT NOT NULL DEFAULT 'remarkable',
    updated_at REAL,
    pending_external_action TEXT NOT NULL DEFAULT '',
    deleted_at REAL
);

-- Web-reader-only view settings. Kept out of `documents` so cloud syncs never overwrite them.
CREATE TABLE IF NOT EXISTS doc_view_prefs (
    doc_id TEXT PRIMARY KEY,
    two_page BOOLEAN NOT NULL DEFAULT 0,
    rtl BOOLEAN NOT NULL DEFAULT 0,
    cover_alone BOOLEAN NOT NULL DEFAULT 1,
    bookmarks TEXT NOT NULL DEFAULT '[]'
);

-- Derived data (tables of contents, highlights) keyed by the content hash it came from.
CREATE TABLE IF NOT EXISTS derived_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_docs_parent ON documents(parent_id, deleted);
CREATE INDEX IF NOT EXISTS idx_docs_type ON documents(type, deleted);
CREATE INDEX IF NOT EXISTS idx_doc_files ON document_files(doc_hash);
CREATE INDEX IF NOT EXISTS idx_doc_pages ON document_pages(doc_hash, page_idx);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_doc ON tasks(doc_id, page_idx);
"""


class Database:
    """Manages SQLite connection, schema initialization, and transactional queries."""

    def __init__(self, db_path: Path | str | None = None, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.db_path = Path(db_path) if db_path else self.settings.db_path
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Automatic schema migration for existing databases
            try:
                conn.execute("ALTER TABLE documents ADD COLUMN exclude_from_search BOOLEAN NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass  # column already exists
            for col in ("rtl BOOLEAN NOT NULL DEFAULT 0", "cover_alone BOOLEAN NOT NULL DEFAULT 1",
                        "bookmarks TEXT NOT NULL DEFAULT '[]'", "page_turn_mode TEXT",
                        "fit_mode TEXT NOT NULL DEFAULT 'fit-page'", "page_dark_mode BOOLEAN NOT NULL DEFAULT 1"):
                try:
                    conn.execute(f"ALTER TABLE doc_view_prefs ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            # One-time migration: switch previously saved default cover_alone=0 rows to cover_alone=1
            # so two-page spreads show page 1 (cover) alone and pair (2,3), (4,5)... by default.
            if not conn.execute("SELECT 1 FROM sync_state WHERE key = 'migrated_cover_alone_default_v1'").fetchone():
                conn.execute("UPDATE doc_view_prefs SET cover_alone = 1 WHERE cover_alone = 0")
                conn.execute(
                    "INSERT INTO sync_state (key, value, updated_at) VALUES ('migrated_cover_alone_default_v1', '1', ?)",
                    (time.time(),),
                )
            for col in (
                "external_provider TEXT NOT NULL DEFAULT ''",
                "external_list_id TEXT NOT NULL DEFAULT ''",
                "external_list_name TEXT NOT NULL DEFAULT ''",
                "external_id TEXT NOT NULL DEFAULT ''",
                "external_synced_at REAL",
                "sync_source TEXT NOT NULL DEFAULT 'remarkable'",
                "updated_at REAL",
                "pending_external_action TEXT NOT NULL DEFAULT ''",
                "deleted_at REAL",
                "create_target TEXT NOT NULL DEFAULT ''",
                "create_attempt_at REAL",
                "legacy_fingerprint TEXT",
            ):
                try:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_external ON tasks(external_provider, external_list_id, external_id)"
            )

            if not conn.execute("SELECT 1 FROM sync_state WHERE key = 'task_identity_v2'").fetchone():
                # Keep old IDs and provider links. A tombstone or linked row takes precedence
                # if tasks on different pages already share the new key.
                rows = conn.execute("""
                    SELECT * FROM tasks WHERE doc_id != ''
                    ORDER BY (status = 'deleted') DESC, (external_id != '') DESC, created_at, id
                """).fetchall()
                seen = set()
                for row in rows:
                    fp = source_fingerprint(row["doc_id"], row["raw_text"])
                    if fp not in seen:
                        conn.execute("UPDATE OR IGNORE tasks SET legacy_fingerprint=fingerprint, fingerprint=? WHERE id=?",
                                     (fp, row["id"]))
                        seen.add(fp)
                    elif not row["external_id"] and row["status"] != "deleted":
                        conn.execute("UPDATE tasks SET status='removed' WHERE id=?", (row["id"],))
                conn.execute("INSERT INTO sync_state VALUES ('task_identity_v2', '1', ?)", (time.time(),))

    @property
    def task_engine_enabled(self) -> bool:
        return self.get_state("task_engine", "on" if self.settings.task_engine else "off") == "on"

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # --- Sync State ---

    def get_state(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), time.time()),
            )

    # --- Snapshots ---

    def record_snapshot(
        self,
        root_hash: str,
        generation: int,
        schema_version: str,
        doc_entries: list[tuple[str, str]],  # (doc_id, doc_hash)
    ) -> None:
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO snapshots (root_hash, generation, schema_version, doc_count, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (root_hash, generation, schema_version, len(doc_entries), now),
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO snapshot_docs (root_hash, doc_id, doc_hash)
                VALUES (?, ?, ?)
                """,
                [(root_hash, doc_id, doc_hash) for doc_id, doc_hash in doc_entries],
            )

    def list_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute(
                "SELECT root_hash, generation, schema_version, doc_count, created_at FROM snapshots ORDER BY generation DESC LIMIT ?",
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    # --- Documents ---

    def upsert_document(self, doc_data: dict[str, Any]) -> None:
        now = time.time()
        doc_id = doc_data["id"]
        doc_hash = doc_data.get("doc_hash", "")
        with self.connect() as conn:
            if doc_data.get("parent_id") == "trash":
                # Preserve the last live parent on both local deletes and incoming tablet moves.
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sync_state (key, value, updated_at)
                    SELECT ?, parent_id, ? FROM documents WHERE id = ? AND parent_id != 'trash'
                    """,
                    (f"trash_prev_parent:{doc_id}", now, doc_id),
                )
            conn.execute(
                """
                INSERT INTO documents (
                    id, visible_name, type, parent_id, last_modified, last_opened,
                    last_opened_page, pinned, deleted, file_type, page_count, doc_hash,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    visible_name = excluded.visible_name,
                    type = excluded.type,
                    parent_id = excluded.parent_id,
                    last_modified = excluded.last_modified,
                    last_opened = excluded.last_opened,
                    last_opened_page = excluded.last_opened_page,
                    pinned = excluded.pinned,
                    deleted = excluded.deleted,
                    file_type = excluded.file_type,
                    page_count = excluded.page_count,
                    doc_hash = excluded.doc_hash,
                    updated_at = excluded.updated_at
                """,
                (
                    doc_id,
                    doc_data.get("visible_name", ""),
                    doc_data.get("type", "DocumentType"),
                    doc_data.get("parent_id", ""),
                    doc_data.get("last_modified", ""),
                    doc_data.get("last_opened", ""),
                    int(doc_data.get("last_opened_page", 0)),
                    bool(doc_data.get("pinned", False)),
                    bool(doc_data.get("deleted", False)),
                    doc_data.get("file_type", "notebook"),
                    int(doc_data.get("page_count", 0)),
                    doc_hash,
                    now,
                    now,
                ),
            )

            # Record version history
            if doc_hash:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO document_versions (doc_id, doc_hash, visible_name, last_modified, seen_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (doc_id, doc_hash, doc_data.get("visible_name", ""), doc_data.get("last_modified", ""), now),
                )

            # Update title in search index
            conn.execute("DELETE FROM search_index WHERE doc_id = ? AND source = 'title'", (doc_id,))
            if not doc_data.get("deleted", False) and doc_data.get("parent_id") != "trash":
                conn.execute(
                    "INSERT INTO search_index (doc_id, page_idx, source, content) VALUES (?, 0, 'title', ?)",
                    (doc_id, doc_data.get("visible_name", "")),
                )

    def set_document_files(self, doc_hash: str, files: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM document_files WHERE doc_hash = ?", (doc_hash,))
            conn.executemany(
                """
                INSERT INTO document_files (doc_hash, file_id, blob_hash, file_type, size)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (doc_hash, f["file_id"], f["blob_hash"], f.get("file_type", ""), int(f.get("size", 0)))
                    for f in files
                ],
            )

    def get_document_files(self, doc_id_or_hash: str) -> list[dict[str, Any]]:
        """Get document files for a document ID or doc_hash."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                SELECT DISTINCT df.file_id, df.blob_hash, df.file_type, df.size 
                FROM document_files df
                LEFT JOIN documents d ON d.doc_hash = df.doc_hash
                WHERE (d.id = ? AND d.doc_hash != '') OR df.doc_hash = ?
                """,
                (doc_id_or_hash, doc_id_or_hash),
            )
            return [dict(r) for r in cur.fetchall()]

    def set_document_pages(self, doc_hash: str, pages: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM document_pages WHERE doc_hash = ?", (doc_hash,))
            conn.executemany(
                """
                INSERT INTO document_pages (doc_hash, page_idx, page_id, deleted, redir)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (doc_hash, p["page_idx"], p["page_id"], bool(p.get("deleted", False)), int(p.get("redir", -1)))
                    for p in pages
                ],
            )

    def set_document_tags(self, doc_id: str, tags: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM document_tags WHERE doc_id = ?", (doc_id,))
            conn.executemany(
                """
                INSERT OR IGNORE INTO document_tags (doc_id, tag, page_id, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                [(doc_id, t["tag"], t.get("page_id", ""), int(t.get("timestamp", 0))) for t in tags],
            )
            # Update tag search index
            conn.execute("DELETE FROM search_index WHERE doc_id = ? AND source = 'tag'", (doc_id,))
            unique_tags = {t["tag"] for t in tags}
            if unique_tags:
                conn.execute(
                    "INSERT INTO search_index (doc_id, page_idx, source, content) VALUES (?, 0, 'tag', ?)",
                    (doc_id, " ".join(unique_tags)),
                )

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not row:
                return None
            doc = dict(row)
            doc["pinned"] = bool(doc.get("pinned", False))
            doc["deleted"] = bool(doc.get("deleted", False))
            # Fetch tags
            tags_cur = conn.execute(
                "SELECT tag, page_id, timestamp FROM document_tags WHERE doc_id = ?", (doc_id,)
            )
            doc["tags"] = [dict(t) for t in tags_cur.fetchall()]

            # Fetch pages if doc_hash is present
            if doc["doc_hash"]:
                pages_cur = conn.execute(
                    "SELECT page_idx, page_id, deleted, redir FROM document_pages WHERE doc_hash = ? ORDER BY page_idx ASC",
                    (doc["doc_hash"],),
                )
                doc["pages"] = [dict(p) for p in pages_cur.fetchall()]

                files_cur = conn.execute(
                    "SELECT file_id, blob_hash, file_type, size FROM document_files WHERE doc_hash = ?",
                    (doc["doc_hash"],),
                )
                doc["files"] = [dict(f) for f in files_cur.fetchall()]
            else:
                doc["pages"] = []
                doc["files"] = []
            doc["exclude_from_search"] = bool(doc.get("exclude_from_search", False))
            doc["effective_exclude"] = self.is_excluded_from_search(doc_id)
            return doc

    def list_documents(
        self,
        parent_id: str | None = None,
        include_deleted: bool = False,
        file_type: str | None = None,
        pinned: bool | None = None,
    ) -> list[dict[str, Any]]:
        query = """
        SELECT d.*, COALESCE(df.total_size, 0) AS total_size
        FROM documents d
        LEFT JOIN (
            SELECT doc_hash, SUM(size) AS total_size
            FROM document_files
            WHERE doc_hash != ''
            GROUP BY doc_hash
        ) df ON d.doc_hash = df.doc_hash AND d.doc_hash != ''
        WHERE 1=1
        """
        params: list[Any] = []

        if not include_deleted:
            query += " AND d.deleted = 0"
            if parent_id != "trash":
                query += " AND d.id NOT IN trashed_documents"

        if pinned is not None:
            query += " AND d.pinned = ?"
            params.append(pinned)

        if parent_id is not None:
            query += " AND d.parent_id = ?"
            params.append(parent_id)

        if file_type is not None and file_type != "":
            if file_type.lower() in ("folder", "collection", "collectiontype"):
                query += " AND d.type = 'CollectionType'"
            else:
                query += " AND d.file_type = ? AND d.type = 'DocumentType'"
                params.append(file_type)

        query += " ORDER BY d.type DESC, d.visible_name ASC"

        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            excluded_ids = self.get_all_excluded_ids()
            results = []
            for r in rows:
                d = dict(r)
                d["pinned"] = bool(d.get("pinned", False))
                d["deleted"] = bool(d.get("deleted", False))
                d["exclude_from_search"] = bool(d.get("exclude_from_search", False))
                d["effective_exclude"] = bool(d["id"] in excluded_ids or d["exclude_from_search"])
                size = int(d.get("total_size") or 0)
                d["total_size"] = size
                d["needs_optimization"] = (
                    d.get("type") != "CollectionType"
                    and (
                        size > 30 * 1024 * 1024
                        or (d.get("file_type") == "epub" and size > 15 * 1024 * 1024)
                        or (d.get("page_count", 0) > 150)
                    )
                )
                results.append(d)
            return results

    def cached(self, key: str, compute: Any) -> Any:
        """Return the JSON value stored under `key`, computing and storing it on a miss.

        Keys must include a content hash, so a stored value never goes stale.
        """
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM derived_cache WHERE key = ?", (key,)).fetchone()
        if row:
            return json.loads(row["value"])
        value = compute()
        with self.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO derived_cache (key, value) VALUES (?, ?)", (key, json.dumps(value)))
        return value

    def get_view_prefs(self, doc_id: str) -> dict[str, Any]:
        """Web reader choices for one document. Kept apart from synced data, which reMarkable owns."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT two_page, rtl, cover_alone, bookmarks, page_turn_mode, fit_mode, page_dark_mode FROM doc_view_prefs WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        if not row:
            return {"two_page": False, "rtl": False, "cover_alone": True, "bookmarks": [],
                    "page_turn_mode": None, "fit_mode": "fit-page", "page_dark_mode": True}
        return {
            "page_turn_mode": row["page_turn_mode"],
            "fit_mode": row["fit_mode"],
            "page_dark_mode": bool(row["page_dark_mode"]),
            "two_page": bool(row["two_page"]),
            "rtl": bool(row["rtl"]),
            "cover_alone": bool(row["cover_alone"]),
            "bookmarks": json.loads(row["bookmarks"] or "[]"),
        }

    def set_view_prefs(self, doc_id: str, **changes: Any) -> dict[str, Any]:
        """Update some of a document's view prefs (two_page, rtl, cover_alone, bookmarks); return them all."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prefs = {**self.get_view_prefs(doc_id), **changes}
            conn.execute(
                "INSERT OR REPLACE INTO doc_view_prefs (doc_id, two_page, rtl, cover_alone, bookmarks, page_turn_mode, fit_mode, page_dark_mode)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (doc_id, prefs["two_page"], prefs["rtl"], prefs["cover_alone"],
                 json.dumps(sorted(set(prefs["bookmarks"]))), prefs["page_turn_mode"],
                 prefs["fit_mode"], prefs["page_dark_mode"]),
            )
        prefs["bookmarks"] = sorted(set(prefs["bookmarks"]))
        return prefs

    def is_excluded_from_search(self, doc_id: str) -> bool:
        """Check if document or any of its parent folders are marked exclude_from_search."""
        current_id = doc_id
        visited: set[str] = set()
        with self.connect() as conn:
            while current_id and current_id not in visited:
                visited.add(current_id)
                row = conn.execute(
                    "SELECT parent_id, exclude_from_search FROM documents WHERE id = ?",
                    (current_id,),
                ).fetchone()
                if not row:
                    break
                if row["exclude_from_search"]:
                    return True
                current_id = row["parent_id"]
        return False

    def get_all_excluded_ids(self) -> set[str]:
        """Return a set of all document and folder IDs that are excluded (explicitly or via parent)."""
        with self.connect() as conn:
            cur = conn.execute("SELECT id, parent_id, exclude_from_search FROM documents WHERE deleted = 0")
            rows = cur.fetchall()

        parents: dict[str, str] = {}
        explicitly_excluded: set[str] = set()
        for r in rows:
            doc_id = r["id"]
            parents[doc_id] = r["parent_id"] or ""
            if r["exclude_from_search"]:
                explicitly_excluded.add(doc_id)

        if not explicitly_excluded:
            return set()

        all_excluded: set[str] = set(explicitly_excluded)
        for doc_id in parents:
            curr = doc_id
            visited: set[str] = set()
            while curr and curr not in visited:
                visited.add(curr)
                if curr in explicitly_excluded:
                    all_excluded.add(doc_id)
                    break
                curr = parents.get(curr, "")
        return all_excluded

    def get_descendant_ids(self, folder_id: str) -> list[str]:
        """Get all descendant document and collection IDs under folder_id (cycle-safe)."""
        descendants: list[str] = []
        visited: set[str] = {folder_id}
        queue = [folder_id]
        with self.connect() as conn:
            while queue:
                curr = queue.pop(0)
                rows = conn.execute(
                    "SELECT id, type FROM documents WHERE parent_id = ? AND deleted = 0",
                    (curr,),
                ).fetchall()
                for r in rows:
                    rid = r["id"]
                    if rid in visited:
                        continue
                    visited.add(rid)
                    descendants.append(rid)
                    if r["type"] == "CollectionType":
                        queue.append(rid)
        return descendants

    def get_folder_tree(self) -> list[dict[str, Any]]:
        """Get all non-deleted folders with hierarchical path, depth, and child counts."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, visible_name, parent_id, last_modified, exclude_from_search FROM documents WHERE type = 'CollectionType' AND deleted = 0 AND id NOT IN trashed_documents"
            ).fetchall()

        folder_map = {r["id"]: dict(r) for r in rows}
        excluded_ids = self.get_all_excluded_ids()

        def get_path_info(fid: str) -> tuple[str, int]:
            curr = folder_map.get(fid)
            if not curr:
                return ("", 0)
            parts = [curr["visible_name"]]
            depth = 0
            visited = {fid}
            p = curr.get("parent_id", "")
            while p and p in folder_map and p not in visited:
                visited.add(p)
                p_item = folder_map[p]
                parts.insert(0, p_item["visible_name"])
                depth += 1
                p = p_item.get("parent_id", "")
            return (" / ".join(parts), depth)

        result = []
        for fid, f in folder_map.items():
            path_str, depth = get_path_info(fid)
            is_exc = bool(f.get("exclude_from_search", False))
            result.append({
                "id": f["id"],
                "visible_name": f["visible_name"],
                "parent_id": f.get("parent_id", ""),
                "path": path_str,
                "depth": depth,
                "exclude_from_search": is_exc,
                "effective_exclude": bool(fid in excluded_ids or is_exc),
            })

        result.sort(key=lambda x: x["path"].lower())
        return result

    def update_document_parent(self, doc_id: str, new_parent_id: str = "") -> None:
        """Update parent_id of a document or collection."""
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "UPDATE documents SET parent_id = ?, updated_at = ? WHERE id = ?",
                (new_parent_id, now, doc_id),
            )

    def set_exclude_from_search(self, doc_id: str, exclude: bool) -> list[str]:
        """Toggle exclusion for a document or folder. Recursively excludes all descendants. Purges non-title search index entries if excluded."""
        with self.connect() as conn:
            affected_ids = [doc_id]
            row = conn.execute("SELECT type FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if row and row["type"] == "CollectionType":
                descendants = self.get_descendant_ids(doc_id)
                affected_ids.extend(descendants)

            placeholders = ",".join("?" for _ in affected_ids)
            conn.execute(
                f"UPDATE documents SET exclude_from_search = ? WHERE id IN ({placeholders})",
                [1 if exclude else 0, *affected_ids],
            )

            if exclude:
                conn.execute(
                    f"DELETE FROM search_index WHERE doc_id IN ({placeholders}) AND source NOT IN ('title')",
                    affected_ids,
                )
            return affected_ids

    def list_versions(self, doc_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute(
                """
                SELECT doc_id, doc_hash, visible_name, last_modified, seen_at
                FROM document_versions
                WHERE doc_id = ?
                ORDER BY seen_at DESC
                """,
                (doc_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    # --- Search ---

    def soft_delete_missing_cloud_docs(self, active_remote_ids: set[str]) -> list[str]:
        """Mark previously cloud-synced documents absent from the cloud root as deleted."""
        now = time.time()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT d.id FROM documents d
                WHERE d.deleted = 0
                  AND EXISTS (SELECT 1 FROM snapshot_docs sd WHERE sd.doc_id = d.id)
                """
            ).fetchall()
            missing = [r["id"] for r in rows if r["id"] not in active_remote_ids]
            if not missing:
                return []
            placeholders = ",".join(["?"] * len(missing))
            # Clear doc_hash so the doc is re-pulled (and undeleted) if it ever reappears in the
            # cloud root unchanged; otherwise sync_once would skip it as "already up to date".
            conn.execute(
                f"UPDATE documents SET deleted = 1, doc_hash = '', updated_at = ? WHERE id IN ({placeholders})",
                [now, *missing],
            )
            conn.execute(f"DELETE FROM search_index WHERE doc_id IN ({placeholders})", missing)
            # Only remove unlinked local tasks; keep externally-linked rows so Todoist/Notion/Google IDs aren't lost.
            conn.execute(f"DELETE FROM tasks WHERE doc_id IN ({placeholders}) AND external_id = ''", missing)
            return missing

    def index_content(self, doc_id: str, page_idx: int, source: str, content: str) -> None:
        """Add or clear content in the FTS5 search index."""
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM search_index WHERE doc_id = ? AND page_idx = ? AND source = ?",
                (doc_id, page_idx, source),
            )
            if not content.strip():
                return
            conn.execute(
                "INSERT INTO search_index (doc_id, page_idx, source, content) VALUES (?, ?, ?, ?)",
                (doc_id, page_idx, source, content),
            )

    def search(
        self,
        query: str,
        limit: int = 25,
        only_notes: bool = False,
        include_excluded: bool = False,
    ) -> list[dict[str, Any]]:
        clean_query = query.strip()
        if not clean_query:
            return []
        # Support simple token matching in FTS5
        words = [w.replace('"', '""') for w in clean_query.split() if w]
        fts_query = " ".join(f'"{w}"*' for w in words)

        note_filter = "AND d.file_type = 'notebook'" if only_notes else ""
        exclude_filter = "" if include_excluded else "AND d.parent_id != 'trash' AND (d.exclude_from_search = 0 OR s.source = 'title')"

        sql = f"""
        SELECT
            s.doc_id,
            s.page_idx,
            s.source,
            snippet(search_index, 3, '<mark>', '</mark>', '...', 20) AS snippet,
            d.visible_name,
            d.type,
            d.file_type,
            d.parent_id,
            d.exclude_from_search
        FROM search_index s
        JOIN documents d ON s.doc_id = d.id
        WHERE search_index MATCH ? AND d.deleted = 0 AND d.id NOT IN trashed_documents {note_filter} {exclude_filter}
        ORDER BY rank
        LIMIT ?
        """
        fetch_limit = limit * 2 if not include_excluded else limit
        with self.connect() as conn:
            try:
                cur = conn.execute(sql, (fts_query, fetch_limit))
                results = [dict(r) for r in cur.fetchall()]
            except sqlite3.OperationalError:
                # Fallback for complex syntax
                cur = conn.execute(
                    f"""
                    SELECT
                        s.doc_id,
                        s.page_idx,
                        s.source,
                        substr(s.content, 1, 120) AS snippet,
                        d.visible_name,
                        d.type,
                        d.file_type,
                        d.parent_id,
                        d.exclude_from_search
                    FROM search_index s
                    JOIN documents d ON s.doc_id = d.id
                    WHERE s.content LIKE ? AND d.deleted = 0 AND d.id NOT IN trashed_documents {note_filter} {exclude_filter}
                    LIMIT ?
                    """,
                    (f"%{clean_query}%", fetch_limit),
                )
                results = [dict(r) for r in cur.fetchall()]

            if not include_excluded:
                excluded_ids = self.get_all_excluded_ids()
                results = [
                    r for r in results
                    if r.get("parent_id") != "trash"
                    and (r["doc_id"] not in excluded_ids or r.get("source") == "title")
                ]
            return results[:limit]

    def ask_passages(self, words: list[str], doc_ids: list[str] | None) -> list[dict[str, Any]]:
        """Rank matches in page bodies only. Excluded titles must never become AI sources."""
        if not words or doc_ids == []:
            return []
        query = "content : (" + " OR ".join(f'"{word}"*' for word in words) + ")"
        excluded = self.get_all_excluded_ids()
        doc_ids_json = json.dumps(doc_ids or [])
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT s.doc_id, d.visible_name AS title, s.page_idx,
                       snippet(search_index, 3, '', '', '…', 64) AS snippet
                FROM search_index s JOIN documents d ON d.id=s.doc_id
                WHERE search_index MATCH ? AND d.deleted=0 AND d.parent_id!='trash'
                  AND d.type='DocumentType' AND d.exclude_from_search=0
                  AND s.source NOT IN ('title','tag') AND s.page_idx >= 0
                  AND (? IS NULL OR s.doc_id IN (SELECT value FROM json_each(?)))
                ORDER BY rank
            """, (query, None if doc_ids is None else 1, doc_ids_json))
            passages = []
            seen = set()
            for row in rows:
                page = (row["doc_id"], row["page_idx"])
                if row["doc_id"] in excluded or page in seen:
                    continue
                seen.add(page)
                passages.append({**row, "snippet": row["snippet"][:900]})
                if len(passages) == 8:
                    return passages
            # Also include the opening page of non-excluded documents whose title matches the question.
            title_rows = conn.execute("""
                SELECT s.doc_id, d.visible_name AS title
                FROM search_index s JOIN documents d ON d.id=s.doc_id
                WHERE search_index MATCH ? AND d.deleted=0 AND d.parent_id!='trash'
                  AND d.type='DocumentType' AND d.exclude_from_search=0
                  AND s.source = 'title'
                  AND (? IS NULL OR s.doc_id IN (SELECT value FROM json_each(?)))
                ORDER BY rank
                LIMIT 4
            """, (query, None if doc_ids is None else 1, doc_ids_json)).fetchall()
            for trow in title_rows:
                tid = trow["doc_id"]
                if tid in excluded:
                    continue
                body = conn.execute("""
                    SELECT page_idx, substr(content, 1, 900) AS snippet
                    FROM search_index
                    WHERE doc_id=? AND source NOT IN ('title','tag') AND page_idx >= 0
                    ORDER BY page_idx ASC LIMIT 1
                """, (tid,)).fetchone()
                if body and (tid, body["page_idx"]) not in seen:
                    seen.add((tid, body["page_idx"]))
                    passages.append({
                        "doc_id": tid,
                        "title": trow["title"],
                        "page_idx": body["page_idx"],
                        "snippet": body["snippet"],
                    })
                    if len(passages) == 8:
                        break
            return passages

    def linked_text(self, doc_id: str) -> str:
        if self.is_excluded_from_search(doc_id):
            return ""
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT substr(s.content, 1, 6000) FROM search_index s JOIN documents d ON d.id=s.doc_id
                WHERE s.doc_id=? AND s.source NOT IN ('title','tag') AND d.deleted=0
                  AND d.parent_id!='trash' ORDER BY s.page_idx
            """, (doc_id,))
            text = ""
            for row in rows:
                text += row[0] + "\n"
                if len(text) >= 6000:
                    break
            return text[:6000].strip()

    def claim_meeting(self, payload: dict[str, Any]) -> bool:
        """Only the winner of a concurrent POST/sync may generate notes or capture tasks."""
        with self.connect() as conn:
            return conn.execute("""
                INSERT INTO meetings (id, title, started_at, ended_at, payload)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
            """, (payload["id"], payload["title"], payload["started_at"], payload["ended_at"],
                  json.dumps(payload))).rowcount == 1

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
        if not row:
            return None
        meeting = {k: v for k, v in dict(row).items() if v is not None}
        meeting.update(json.loads(meeting.pop("payload")))
        if "summary" in meeting:
            meeting["summary"] = json.loads(meeting["summary"])
        return meeting

    def list_meetings(self, limit: int = -1) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT id, title, started_at, ended_at, status, doc_id FROM meetings
                ORDER BY julianday(started_at) DESC, rowid DESC LIMIT ?
            """, (limit,))
            return [dict(row) for row in rows]

    def finish_meeting(self, meeting_id: str, *, summary: dict[str, Any] | None = None,
                       markdown: str | None = None, doc_id: str | None = None, error: str | None = None) -> None:
        with self.connect() as conn:
            conn.execute("""
                UPDATE meetings SET status=?, summary=?, markdown=?, doc_id=?, error=? WHERE id=?
            """, ("failed" if error else "done", json.dumps(summary) if summary else None,
                  markdown, doc_id, error, meeting_id))

    # --- Task Consolidation ---

    def upsert_task(self, task_data: dict[str, Any]) -> str:
        """Insert or update a task, respecting fingerprint deduplication."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self.write_task(conn, task_data)

    @staticmethod
    def write_task(conn: sqlite3.Connection, task_data: dict[str, Any]) -> str:
        now = time.time()
        fingerprint = task_data.get("fingerprint") or ""
        if fingerprint:
            existing = conn.execute(
                "SELECT id, status, external_id FROM tasks WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if not existing and task_data.get("doc_id"):
                # Older releases also replaced raw_text on provider renames. In that
                # case the original source spelling only survives in the old page hash.
                doc_id = task_data["doc_id"]
                original = task_data["raw_text"].rstrip(".").lower()
                for legacy in conn.execute("SELECT id, page_idx, legacy_fingerprint FROM tasks "
                                           "WHERE doc_id=? AND legacy_fingerprint IS NOT NULL", (doc_id,)):
                    old_key = hashlib.sha256(f"{doc_id}:{legacy['page_idx']}:{original}".encode()).hexdigest()
                    if old_key == legacy["legacy_fingerprint"]:
                        conn.execute("UPDATE tasks SET fingerprint=?, legacy_fingerprint=NULL WHERE id=?",
                                     (fingerprint, legacy["id"]))
                        existing = conn.execute("SELECT id, status, external_id FROM tasks WHERE id=?",
                                                (legacy["id"],)).fetchone()
                        break
            if existing:
                # Deleted tombstones permanently block resurrection from re-scanned source notebooks.
                if existing["status"] == "deleted":
                    return existing["id"]
                if task_data.get("doc_id"):
                    conn.execute("UPDATE tasks SET page_idx = ?, legacy_fingerprint=NULL WHERE id = ?",
                                 (task_data.get("page_idx", 0), existing["id"]))
                # A task crossed out on the tablet is re-read as completed; never reopen one.
                if existing["status"] == "open" and task_data.get("status") == "completed":
                    pending = "status" if (existing["external_id"] or "") else ""
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'completed', completed_at = ?, updated_at = ?, pending_external_action = ?
                        WHERE id = ?
                        """,
                        (task_data.get("completed_at") or now, now, pending, existing["id"]),
                    )
                return existing["id"]

        conn.execute(
            """
            INSERT INTO tasks (
                id, doc_id, page_idx, raw_text, clean_text, status, marker_type, fingerprint,
                created_at, completed_at, external_provider, external_list_id, external_list_name,
                external_id, external_synced_at, sync_source, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fingerprint) DO UPDATE SET
                raw_text = excluded.raw_text,
                clean_text = excluded.clean_text,
                updated_at = excluded.updated_at
            """,
            (
                task_data["id"],
                task_data["doc_id"],
                task_data.get("page_idx", 0),
                task_data["raw_text"],
                task_data["clean_text"],
                task_data.get("status", "open"),
                task_data.get("marker_type", "star"),
                fingerprint,
                task_data.get("created_at", now),
                task_data.get("completed_at"),
                task_data.get("external_provider", ""),
                task_data.get("external_list_id", ""),
                task_data.get("external_list_name", ""),
                task_data.get("external_id", ""),
                task_data.get("external_synced_at"),
                task_data.get("sync_source", "remarkable"),
                now,
            ),
        )

        return task_data["id"]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT t.*, d.visible_name AS doc_name
                FROM tasks t
                LEFT JOIN documents d ON t.doc_id = d.id
                WHERE t.id = ?
                """,
                (task_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_task_by_external(self, provider: str, list_id: str, external_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT t.*, d.visible_name AS doc_name
                FROM tasks t
                LEFT JOIN documents d ON t.doc_id = d.id
                WHERE t.external_provider = ? AND t.external_list_id = ? AND t.external_id = ?
                """,
                (provider, list_id, external_id),
            ).fetchone()
            return dict(row) if row else None

    def list_tasks_for_external_list(
        self,
        provider: str,
        list_id: str,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        query = """
        SELECT t.*, d.visible_name AS doc_name
        FROM tasks t
        LEFT JOIN documents d ON t.doc_id = d.id
        WHERE t.external_provider = ? AND t.external_list_id = ?
          AND (d.deleted IS NULL OR (d.deleted = 0 AND d.id NOT IN trashed_documents))
        """
        params: list[Any] = [provider, list_id]
        if status:
            query += " AND t.status = ?"
            params.append(status)
        else:
            query += " AND t.status IN ('open', 'completed')"
        query += " ORDER BY t.status ASC, t.created_at ASC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def list_tasks_with_pending_actions(self) -> list[dict[str, Any]]:
        """Return tasks (including soft-deleted tombstones) awaiting outbound external sync."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, d.visible_name AS doc_name
                FROM tasks t
                LEFT JOIN documents d ON t.doc_id = d.id
                WHERE COALESCE(t.pending_external_action, '') != ''
                  AND COALESCE(t.external_id, '') != ''
                ORDER BY t.updated_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_task_pending_action(self, task_id: str) -> None:
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET pending_external_action = '', external_synced_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )

    def list_unpushed_local_tasks(self) -> list[dict[str, Any]]:
        """List open reMarkable-originated tasks not yet delivered to an external task manager."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, d.visible_name AS doc_name
                FROM tasks t
                LEFT JOIN documents d ON t.doc_id = d.id
                WHERE (t.status = 'open' OR t.create_attempt_at IS NOT NULL)
                  AND COALESCE(t.sync_source, 'remarkable') = 'remarkable'
                  AND COALESCE(t.external_id, '') = ''
                  AND (d.deleted IS NULL OR (d.deleted = 0 AND d.id NOT IN trashed_documents))
                ORDER BY t.created_at ASC
                """
            ).fetchall()
            excluded_ids = self.get_all_excluded_ids()
            return [dict(r) for r in rows if not (r["doc_id"] and r["doc_id"] in excluded_ids)]

    def set_task_external_link(
        self,
        task_id: str,
        *,
        external_provider: str,
        external_list_id: str,
        external_list_name: str,
        external_id: str,
        created_title: str | None = None,
    ) -> bool:
        now = time.time()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET external_provider = ?, external_list_id = ?, external_list_name = ?,
                    external_id = ?, external_synced_at = ?, updated_at = ?, create_target='', create_attempt_at=NULL,
                    pending_external_action = CASE
                        WHEN ? IS NULL THEN pending_external_action
                        WHEN status='deleted' THEN 'delete'
                        WHEN status='completed' THEN 'status'
                        WHEN clean_text != ? THEN 'update'
                        ELSE pending_external_action END
                WHERE id = ?
                """,
                (external_provider, external_list_id, external_list_name, external_id, now, now, created_title, created_title, task_id),
            )
            return cur.rowcount > 0

    def touch_task_external_synced(self, task_id: str) -> None:
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET external_synced_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )

    def update_task_text(self, task_id: str, clean_text: str, *, mark_pending: bool = True) -> bool:
        now = time.time()
        with self.connect() as conn:
            if mark_pending:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET raw_text = ?, clean_text = ?, updated_at = ?,
                        pending_external_action = CASE
                            WHEN COALESCE(external_id, '') != '' AND pending_external_action != 'delete' THEN 'update'
                            ELSE pending_external_action
                        END
                    WHERE id = ? AND status != 'deleted'
                    """,
                    (clean_text, clean_text, now, task_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET raw_text = ?, clean_text = ?, updated_at = ?, external_synced_at = ?,
                        pending_external_action = ''
                    WHERE id = ? AND status != 'deleted'
                    """,
                    (clean_text, clean_text, now, now, task_id),
                )
            return cur.rowcount > 0

    def list_tasks(
        self,
        status: str | None = None,
        doc_id: str | None = None,
        external_provider: str | None = None,
    ) -> list[dict[str, Any]]:
        query = """
        SELECT t.*, d.visible_name AS doc_name, d.parent_id, d.exclude_from_search AS doc_excluded, d.deleted AS doc_deleted
        FROM tasks t
        LEFT JOIN documents d ON t.doc_id = d.id
        WHERE (t.external_id != '' OR d.deleted IS NULL OR (d.deleted = 0 AND d.id NOT IN trashed_documents))
        """
        params: list[Any] = []
        if status:
            query += " AND t.status = ?"
            params.append(status)
        else:
            query += " AND t.status IN ('open', 'completed')"
        if doc_id:
            query += " AND t.doc_id = ?"
            params.append(doc_id)
        if external_provider:
            if external_provider == "remarkable":
                query += " AND COALESCE(t.external_provider, '') = ''"
            else:
                query += " AND t.external_provider = ?"
                params.append(external_provider)
        config = {}
        with contextlib.suppress(ValueError):
            config = json.loads(self.get_state("task_sync_config", "{}"))
        lists = config.get("synced_lists", [])
        generated = {sl["notebook_doc_id"] for sl in lists if sl.get("notebook_doc_id")}
        generated.add(self.get_state("tasks_notebook_id", ""))
        generated.discard("")
        if generated:
            slots = ",".join("?" for _ in generated)
            query += f" AND t.doc_id NOT IN ({slots})"
            params.extend(generated)
        query += " AND NOT EXISTS (SELECT 1 FROM document_tags dt WHERE dt.doc_id=t.doc_id AND dt.tag=? AND dt.page_id='')"
        params.append(GENERATED_TASK_TAG)
        if config.get("enabled", True) and (lists or config.get("handwritten_routing", {}).get("enabled")):
            followed = {(sl["provider"], sl["external_list_id"]) for sl in lists if sl.get("enabled", True)}
            # A routing-only installation uses its configured destinations as its lists.
            if not lists:
                routing = config["handwritten_routing"]
                destinations = [routing.get("default_target"), *routing.get("overrides", [])]
                followed.update((t["provider"], t["external_list_id"]) for t in destinations if t)
            if followed:
                pairs = ",".join("(?,?)" for _ in followed)
                query += f" AND (t.external_id='' OR (t.external_provider,t.external_list_id) IN ({pairs}))"
                for provider, list_id in followed:
                    params.extend((provider, list_id))
            else:
                query += " AND t.external_id=''"
        query += " ORDER BY t.status ASC, t.created_at DESC"

        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            if not rows:
                return []
            excluded_ids = self.get_all_excluded_ids()
            return [
                dict(r) for r in rows
                if not (r["doc_id"] and r["doc_id"] in excluded_ids)
            ]

    def set_task_status(self, task_id: str, status: str, *, mark_pending: bool = True) -> bool:
        now = time.time()
        completed_at = now if status == "completed" else None
        with self.connect() as conn:
            if mark_pending:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, completed_at = ?, updated_at = ?,
                        pending_external_action = CASE
                            WHEN COALESCE(external_id, '') != '' AND pending_external_action != 'delete' THEN 'status'
                            ELSE pending_external_action
                        END
                    WHERE id = ? AND status != 'deleted'
                    """,
                    (status, completed_at, now, task_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, completed_at = ?, updated_at = ?, external_synced_at = ?,
                        pending_external_action = ''
                    WHERE id = ? AND status != 'deleted'
                    """,
                    (status, completed_at, now, now, task_id),
                )
            return cur.rowcount > 0

    def complete_open_tasks(self) -> int:
        """Mark every visible open task completed; returns how many changed."""
        ids = [t["id"] for t in self.list_tasks(status="open")]
        now = time.time()
        with self.connect() as conn:
            conn.executemany(
                """
                UPDATE tasks
                SET status = 'completed', completed_at = ?, updated_at = ?,
                    pending_external_action = CASE
                        WHEN COALESCE(external_id, '') != '' THEN 'status'
                        ELSE ''
                    END
                WHERE id = ?
                """,
                [(now, now, i) for i in ids],
            )
        return len(ids)

    def delete_task(self, task_id: str, *, mark_pending: bool = True) -> bool:
        """Soft-delete a task as a tombstone so source-notebook rescans and external pulls never resurrect it."""
        now = time.time()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'deleted', deleted_at = ?, updated_at = ?,
                    pending_external_action = CASE
                        WHEN ? AND COALESCE(external_id, '') != '' THEN 'delete'
                        ELSE ''
                    END
                WHERE id = ? AND status != 'deleted'
                """,
                (now, now, 1 if mark_pending else 0, task_id),
            )
            return cur.rowcount > 0

    def count_open_tasks(self) -> int:
        return len(self.list_tasks(status="open"))
