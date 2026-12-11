"""Portable task records for moving the engine between installations."""

import json
import sqlite3
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from rmcompanion.store.db import Database


class TaskRecord(BaseModel):
    id: str = Field(min_length=1)
    doc_id: str = ""
    page_idx: int = 0
    raw_text: str
    clean_text: str
    status: Literal["open", "completed", "deleted", "removed"]
    marker_type: str = "star"
    fingerprint: str | None = None
    created_at: float
    completed_at: float | None = None
    external_provider: str = ""
    external_list_id: str = ""
    external_list_name: str = ""
    external_id: str = ""
    external_synced_at: float | None = None
    sync_source: str = "remarkable"
    updated_at: float | None = None
    pending_external_action: Literal["", "status", "update", "delete"] = ""
    deleted_at: float | None = None
    legacy_fingerprint: str | None = None
    create_target: str = ""
    create_attempt_at: float | None = None

    @model_validator(mode="after")
    def validate_provider_link(self):
        if any((self.external_id, self.external_provider, self.external_list_id)) and not all(
            (self.external_id, self.external_provider, self.external_list_id)
        ):
            raise ValueError("A provider link needs its provider, list and external ID")
        return self


class SourcePages(BaseModel):
    source: Literal["ink", "typed"]
    document: str
    pages: dict[int, list[str]]


class PrintedPage(BaseModel):
    document: str
    page: str
    lines: list[str]
    ids: list[str]


class TaskStore(BaseModel):
    version: Literal[1]
    tasks: list[TaskRecord]
    tasks_notebook_id: str = ""
    source_pages: list[SourcePages] = Field(default_factory=list)
    printed_pages: list[PrintedPage] = Field(default_factory=list)

    @classmethod
    def read(cls, db: Database):
        with db.connect() as conn:
            conn.execute("BEGIN")
            tasks = [TaskRecord(**dict(row)) for row in conn.execute("SELECT * FROM tasks ORDER BY id")]
            notebook = conn.execute("SELECT value FROM sync_state WHERE key='tasks_notebook_id'").fetchone()
            sources = []
            for row in conn.execute("SELECT key,value FROM sync_state WHERE key GLOB 'task_lines:*'"):
                _, source, doc_id = row["key"].split(":", 2)
                sources.append(SourcePages(source=source, document=doc_id, pages=json.loads(row["value"])))
            prints = []
            for row in conn.execute("SELECT key,value FROM sync_state WHERE key GLOB 'task_print:*:*'"):
                _, doc_id, page = row["key"].split(":", 2)
                prints.append(PrintedPage(document=doc_id, page=page, **json.loads(row["value"])))
        return cls(version=1, tasks=tasks, tasks_notebook_id=notebook[0] if notebook else "",
                   source_pages=sources, printed_pages=prints)

    def restore(self, db: Database) -> int:
        inserted = 0
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = ", ".join(TaskRecord.model_fields)
            placeholders = ", ".join("?" for _ in TaskRecord.model_fields)
            for record in self.tasks:
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (record.id,)).fetchone()
                if row and TaskRecord(**dict(row)) == record:
                    continue
                if row:
                    raise ValueError(f"Conflicting task ID {record.id}")
                if record.external_id and conn.execute(
                    "SELECT 1 FROM tasks WHERE external_provider=? AND external_list_id=? AND external_id=?",
                    (record.external_provider, record.external_list_id, record.external_id),
                ).fetchone():
                    raise ValueError(f"Conflicting provider link for {record.id}")
                try:
                    conn.execute(f"INSERT INTO tasks ({columns}) VALUES ({placeholders})",
                                 tuple(record.model_dump().values()))
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"Conflicting task identity for {record.id}") from exc
                inserted += 1
            snapshots = {f"task_lines:{p.source}:{p.document}": json.dumps(p.pages) for p in self.source_pages}
            snapshots.update({f"task_print:{p.document}:{p.page}": json.dumps({"lines": p.lines, "ids": p.ids})
                              for p in self.printed_pages})
            for key, value in snapshots.items():
                prior = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
                if prior and json.loads(prior[0]) != json.loads(value):
                    raise ValueError(f"Conflicting notebook history for {key}")
                conn.execute("INSERT OR IGNORE INTO sync_state VALUES (?, ?, unixepoch())", (key, value))
            if self.tasks_notebook_id:
                existing = conn.execute("SELECT value FROM sync_state WHERE key='tasks_notebook_id'").fetchone()
                if existing and existing[0] and existing[0] != self.tasks_notebook_id:
                    raise ValueError("Conflicting Tasks notebook ID")
                conn.execute("INSERT OR REPLACE INTO sync_state VALUES ('tasks_notebook_id', ?, unixepoch())",
                             (self.tasks_notebook_id,))
        return inserted
