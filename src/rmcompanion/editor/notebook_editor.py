"""Notebook editor for creating and modifying reMarkable notebooks and typed text."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import time
import uuid
from typing import Any

import rmscene
from rmscene import CrdtId, CrdtSequence, CrdtSequenceItem, LwwValue, RootTextBlock
from rmscene import scene_items as si
from rmscene.text import TextDocument

from rmcompanion.cloud.index import Entry, compute_doc_index_hash
from rmcompanion.intelligence.task_extractor import (
    TASKS_NOTEBOOK_STATE_KEY,
    TaskExtractor,
    tasks_notebook_sync_enabled,
)
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.task_rules import GENERATED_TASK_TAG

logger = logging.getLogger(__name__)

def page_order_key(idx: int) -> str:
    """Page position string for .content cPages. The tablet orders pages by sorting these as
    text, so they must have a fixed width: "ba10" would sort before "ba2"."""
    letters = ""
    for _ in range(3):
        letters = chr(ord("a") + idx % 26) + letters
        idx //= 26
    return "b" + letters


# Typed lines that fit on one tablet page with room for long tasks to wrap.
TASK_PAGE_LINES = 18

_PROVIDER_GROUP_NAMES = {
    "google_tasks": "Google Tasks",
    "todoist": "Todoist",
    "notion": "Notion",
}


def _task_source_group(t: dict[str, Any], default_group: str | None = None) -> str:
    if default_group is not None:
        return t.get("doc_name") or default_group
    ext_provider = t.get("external_provider") or ""
    ext_list = t.get("external_list_name") or ""
    if ext_provider and ext_list:
        return f"{_PROVIDER_GROUP_NAMES.get(ext_provider, ext_provider)} · {ext_list}"
    if ext_list:
        return str(ext_list)
    return t.get("doc_name") or "Captured"


# Recently completed tasks stay visible as [x] on the tablet for this window (capped)
# so checking a task off visibly stays checked off without bloating old pages.
RECENT_COMPLETED_DAYS = 7
MAX_COMPLETED_PER_NOTEBOOK = 25


def select_tasks_for_notebook(
    tasks: list[dict[str, Any]],
    *,
    recent_completed_days: int = RECENT_COMPLETED_DAYS,
    max_completed: int = MAX_COMPLETED_PER_NOTEBOOK,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Keep all open tasks plus recently completed tasks (newest first, capped) for tablet rendering."""
    ts_now = time.time() if now is None else now
    cutoff = ts_now - (recent_completed_days * 86400)
    open_items = [t for t in tasks if t.get("status") == "open"]
    done_items = [
        t
        for t in tasks
        if t.get("status") == "completed"
        and (t.get("completed_at") or t.get("updated_at") or 0.0) >= cutoff
    ]
    done_items.sort(key=lambda t: float(t.get("completed_at") or t.get("updated_at") or 0.0), reverse=True)
    return open_items + done_items[:max_completed]


def layout_task_pages(
    title: str,
    tasks: list[dict[str, Any]],
    max_lines: int = TASK_PAGE_LINES,
    default_group: str | None = None,
    printed_ids: list[list[str]] | None = None,
) -> list[str]:
    """Lay out open ([ ]) and completed ([x]) tasks as typed-text pages, grouped by source/list.

    A group that runs past the end of a page continues on the next page under a repeated heading.
    When default_group is provided (dedicated list notebook), flat items without a source notebook
    are rendered directly without repeating the notebook title as a heading.
    """
    visible_tasks = [t for t in tasks if t.get("status", "open") != "deleted"]

    def _key(t: dict[str, Any]) -> tuple[int, str, int, float]:
        group = _task_source_group(t, default_group=default_group)
        if default_group is not None:
            priority = 0 if group == default_group else 1
        else:
            priority = 0 if group == "Captured" else (2 if t.get("sync_source") == "external" else 1)
        status_rank = 1 if t.get("status") == "completed" else 0
        return (priority, group.lower(), status_rank, float(t.get("created_at") or 0.0))

    pages: list[list[str]] = [[]]
    if printed_ids is not None:
        printed_ids.append([])
    last_source: str | None = None
    for t in sorted(visible_tasks, key=_key):
        source = _task_source_group(t, default_group=default_group)
        omit_heading = default_group is not None and source == default_group
        page = pages[-1]
        new_group = not omit_heading and (source != last_source or not page)
        needed = 1 + (1 if new_group else 0) + (1 if new_group and page else 0)
        if page and len(page) + needed > max_lines:
            pages.append([])
            if printed_ids is not None:
                printed_ids.append([])
            page = pages[-1]
            new_group = not omit_heading
        if new_group:
            if page:
                page.append("")
            page.append(source)
        box = "[x]" if t.get("status") == "completed" else "[ ]"
        page.append(f"{box} {t.get('clean_text', '')}")
        if printed_ids is not None:
            printed_ids[-1].append(t["id"])
        last_source = source

    open_count = sum(1 for t in visible_tasks if t.get("status", "open") == "open")
    done_count = sum(1 for t in visible_tasks if t.get("status") == "completed")
    if not visible_tasks:
        pages[0].append("No open tasks.")
    count_summary = f"{open_count} open · {done_count} done" if done_count else f"{open_count} open"
    return [
        f"{title} - {count_summary} - page {i}/{len(pages)}\n\n" + "\n".join(lines)
        for i, lines in enumerate(pages, 1)
    ]


def has_handwriting_strokes(rm_bytes: bytes) -> bool:
    """Return True if a .rm v6 binary file contains at least one pen stroke (not just typed text)."""
    if not rm_bytes or not rm_bytes.startswith(b"reMarkable .lines file, version=6"):
        return False
    try:
        tree = rmscene.read_tree(io.BytesIO(rm_bytes))
    except Exception:
        return False

    def _walk(group: si.Group) -> bool:
        for child_id in group.children:
            child = group.children[child_id]
            if isinstance(child, si.Line) and child.points:
                return True
            if isinstance(child, si.Group) and _walk(child):
                return True
        return False

    return _walk(tree.root)


def extract_page_typed_text(rm_bytes: bytes, *, include_markers: bool = False) -> str:
    """Extract plain typed text from a .rm v6 binary file."""
    if not rm_bytes or not rm_bytes.startswith(b"reMarkable .lines file, version=6"):
        return ""
    try:
        tree = rmscene.read_tree(io.BytesIO(rm_bytes))
        if tree.root_text is not None:
            doc = TextDocument.from_scene_item(tree.root_text)
            markers = {si.ParagraphStyle.BULLET: "- ", si.ParagraphStyle.BULLET2: "- ",
                       si.ParagraphStyle.CHECKBOX: "[ ] ", si.ParagraphStyle.CHECKBOX_CHECKED: "[x] "}
            return "\n".join(
                (markers.get(p.style.value, "") if include_markers else "") + "".join(s.s for s in p.contents)
                for p in doc.contents
            )
    except Exception as exc:
        logger.debug("Failed to extract typed text from rm bytes: %s", exc)
    return ""


def build_rm_text_blocks(text: str) -> bytes:
    """Generate a clean reMarkable v6 binary file with typed text."""
    buf = io.BytesIO()
    rmscene.write_blocks(buf, rmscene.simple_text_document(text))
    return buf.getvalue()


def update_rm_text_in_bytes(existing_bytes: bytes, new_text: str) -> bytes:
    """Update or insert typed text in an existing .rm binary file, preserving strokes."""
    if not existing_bytes or not existing_bytes.startswith(b"reMarkable .lines file, version=6"):
        return build_rm_text_blocks(new_text)

    try:
        blocks = list(rmscene.read_blocks(io.BytesIO(existing_bytes)))
    except Exception as exc:
        logger.warning("Corrupted .rm file, recreating simple text document: %s", exc)
        return build_rm_text_blocks(new_text)

    new_blocks = []
    found_root_text = False

    new_text_item = si.Text(
        items=CrdtSequence([
            CrdtSequenceItem(
                item_id=CrdtId(1, 16),
                left_id=CrdtId(0, 0),
                right_id=CrdtId(0, 0),
                deleted_length=0,
                value=new_text,
            )
        ]),
        styles={
            CrdtId(0, 0): LwwValue(timestamp=CrdtId(1, 15), value=si.ParagraphStyle.PLAIN),
        },
        pos_x=-468.0,
        pos_y=234.0,
        width=936.0,
    )

    for b in blocks:
        if isinstance(b, RootTextBlock):
            found_root_text = True
            new_blocks.append(RootTextBlock(block_id=b.block_id, value=new_text_item))
        elif isinstance(b, rmscene.PageInfoBlock):
            new_blocks.append(rmscene.PageInfoBlock(
                loads_count=b.loads_count + 1,
                merges_count=b.merges_count,
                text_chars_count=len(new_text) + 1,
                text_lines_count=new_text.count("\n") + 1,
                type_folio_use_count=b.type_folio_use_count,
            ))
        else:
            new_blocks.append(b)

    if not found_root_text:
        # Document had strokes but no RootTextBlock, append one
        new_blocks.append(RootTextBlock(block_id=CrdtId(0, 0), value=new_text_item))

    out_buf = io.BytesIO()
    rmscene.write_blocks(out_buf, new_blocks)
    return out_buf.getvalue()


class NotebookEditor:
    """Manages creation, text editing, and markdown importing of reMarkable notebooks."""

    def __init__(
        self,
        db: Database,
        blob_store: BlobStore,
        task_extractor: TaskExtractor | None = None,
    ) -> None:
        self.db = db
        self.blob_store = blob_store
        self.task_extractor = task_extractor

    def task_page_layout_current(self, doc: dict[str, Any] | None) -> bool:
        if not doc:
            return False
        manifest = json.loads(self.db.get_state(f"task_page_manifest:{doc['id']}", "{}"))
        pages = [p["page_id"] for p in doc["pages"] if not p["deleted"]]
        files = {f["file_id"] for f in doc["files"]}
        return pages == manifest.get("active") and all(f"{doc['id']}/{p}.rm" in files for p in pages)

    def _legacy_task_page_ids(self, doc_id: str, active: set[str]) -> set[str]:
        """Recover explicit deletions and old server prints once, including pre-tag notebooks."""
        with self.db.connect() as conn:
            removed = {r[0] for r in conn.execute("""
                SELECT DISTINCT p.page_id FROM document_versions v JOIN document_pages p USING (doc_hash)
                WHERE v.doc_id = ? AND p.deleted = 1
            """, (doc_id,))}
            versions = conn.execute("""
                SELECT DISTINCT f.blob_hash, v.doc_hash FROM document_versions v
                JOIN document_files f USING (doc_hash) WHERE v.doc_id = ? AND f.file_id = ?
            """, (doc_id, f"{doc_id}.content"))
            for content_hash, doc_hash in versions:
                if not self.blob_store.has(content_hash):
                    continue
                content = json.loads(self.blob_store.get(content_hash))
                ids = content.get("pages") or []
                if not ids or ids != [p.get("id") for p in content.get("cPages", {}).get("pages", [])]:
                    continue
                # The legacy writer listed pages in both formats. Confirm its printed
                # heading before treating a historical notebook as generated output.
                first = conn.execute("SELECT blob_hash FROM document_files WHERE doc_hash=? AND file_id=?",
                                     (doc_hash, f"{doc_id}/{ids[0]}.rm")).fetchone()
                if first and self.blob_store.has(first[0]):
                    text = extract_page_typed_text(self.blob_store.get(first[0]))
                    if re.match(r"^.+ (?:·|-) \d+ open(?: · \d+ done)? (?:·|-) page \d+/\d+(?:\n|$)", text):
                        removed.update(set(ids) - active)
        return removed

    def _plan_task_pages(
        self, doc_id: str, contents: list[str], printed_ids: list[list[str]]
    ) -> tuple[list[str], list[bytes], dict[str, Any], dict[str, Any]]:
        """Keep identical page blobs. A changed print gets a fresh .rm identity, and
        replaced pages get explicit cPages deletions that survive a tablet merge."""
        doc = self.db.get_document(doc_id) or {}
        files = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        content_hash = files.get(f"{doc_id}.content")
        old = json.loads(self.blob_store.get(content_hash)).get("cPages", {}) if content_hash else {}
        previous = {p["id"]: p for p in old.get("pages", [])}
        manifest = json.loads(self.db.get_state(f"task_page_manifest:{doc_id}", "{}"))
        prior_active = [p["page_id"] for p in doc.get("pages", []) if not p["deleted"]]
        retired = set(manifest["retired"]) if manifest else self._legacy_task_page_ids(doc_id, set(prior_active))
        for pid, record in previous.items():
            deleted = record.get("deleted", 0)
            if isinstance(deleted, dict):
                deleted = deleted.get("value")
            if deleted:
                retired.add(pid)

        authors = list(old.get("uuids", []))
        writer = str(uuid.uuid5(uuid.NAMESPACE_URL, f"urn:rmcompanion:tasks:{doc_id}"))
        author = next((a["second"] for a in authors if a["first"] == writer), None)
        if author is None:
            author = max((a["second"] for a in authors), default=0) + 1
            authors.append({"first": writer, "second": author})
        clocks = [manifest.get("clock", 0)]
        for record in [old, *previous.values()]:
            for attr in record.values():
                if isinstance(attr, dict) and "timestamp" in attr:
                    clocks.append(int(attr["timestamp"].split(":")[-1]))
        clock = max(clocks) + 1
        stamp = f"{author}:{clock}"
        active = []
        blobs = []
        records = []
        for idx, (text, ids) in enumerate(zip(contents, printed_ids, strict=True)):
            pid = prior_active[idx] if idx < len(prior_active) else ""
            digest = files.get(f"{doc_id}/{pid}.rm")
            data = self.blob_store.get(digest) if digest and self.blob_store.has(digest) else None
            baseline = self.db.get_state(f"task_print:{doc_id}:{pid}", "") if pid else ""
            if (pid in retired or data is None or extract_page_typed_text(data) != text
                    or (baseline and json.loads(baseline)["ids"] != ids)):
                pid = str(uuid.uuid4())
                data = build_rm_text_blocks(text)
            active.append(pid)
            blobs.append(data)
            record = dict(previous.get(pid, {}))
            key = page_order_key(idx)
            if record.get("idx", {}).get("value") != key:
                record["idx"] = {"timestamp": stamp, "value": key}
            record.setdefault("template", {"timestamp": stamp, "value": "P Blank"})
            records.append({**record, "id": pid})

        retired.update(previous.keys() | set(manifest.get("active", [])) | set(prior_active))
        retired.difference_update(active)
        for pid in sorted(retired):
            record = dict(previous.get(pid, {}))
            record.setdefault("idx", {"timestamp": stamp, "value": "zzzz"})
            deletion = record.get("deleted")
            if not isinstance(deletion, dict) or not deletion.get("value"):
                record["deleted"] = {"timestamp": stamp, "value": 1}
            records.append({**record, "id": pid})
        last_opened = old.get("lastOpened", {})
        if last_opened.get("value") not in active:
            last_opened = {"timestamp": stamp, "value": active[0]}
        c_pages = {**old, "pages": records, "uuids": authors, "lastOpened": last_opened,
                   "original": old.get("original", {"timestamp": "0:0", "value": -1})}
        return active, blobs, c_pages, {"active": active, "retired": sorted(retired), "clock": clock}

    def create_notebook(
        self,
        title: str,
        initial_text: str = "",
        parent_id: str = "",
        pages_content: list[str] | None = None,
        doc_id: str = "",
        printed_ids: list[list[str]] | None = None,
        generated_tag: str = "",
        replace_tag: str = "",
    ) -> dict[str, Any]:
        """Create a native reMarkable notebook with one or more pages.

        Pass an existing doc_id to rebuild that notebook in place (same ID locally and in the cloud).
        """
        now_ms = str(int(time.time() * 1000))
        doc_id = doc_id or str(uuid.uuid4())

        # Determine page contents
        if pages_content is not None and len(pages_content) > 0:
            contents = pages_content
        else:
            contents = [initial_text]

        task_pages = None
        if printed_ids is not None:
            page_ids, page_blobs, task_pages, manifest = self._plan_task_pages(doc_id, contents, printed_ids)
        else:
            page_ids = [str(uuid.uuid4()) for _ in contents]
            page_blobs = [build_rm_text_blocks(text) for text in contents]
        files_meta: list[dict[str, Any]] = []
        doc_pages_meta: list[dict[str, Any]] = []
        c_pages_list: list[dict[str, Any]] = []

        total_bytes = 0

        # Create .rm files for each page
        for idx, (p_id, rm_bytes) in enumerate(zip(page_ids, page_blobs, strict=True)):
            rm_hash = hashlib.sha256(rm_bytes).hexdigest()
            self.blob_store.put(rm_hash, rm_bytes)
            total_bytes += len(rm_bytes)

            file_key = f"{doc_id}/{p_id}.rm"
            files_meta.append({
                "file_id": file_key,
                "blob_hash": rm_hash,
                "file_type": "rm",
                "size": len(rm_bytes),
            })
            doc_pages_meta.append({
                "page_idx": idx,
                "page_id": p_id,
                "deleted": False,
                "redir": -1,
            })
            c_pages_list.append({
                "id": p_id,
                "idx": {"timestamp": f"1:{idx + 1}", "value": page_order_key(idx)},
                "template": {"timestamp": "1:1", "value": "P Blank"},
            })

        # Create .pagedata file
        pagedata_content = "\n".join(["P Blank"] * len(page_ids)) + "\n"
        pagedata_bytes = pagedata_content.encode("utf-8")
        pagedata_hash = hashlib.sha256(pagedata_bytes).hexdigest()
        self.blob_store.put(pagedata_hash, pagedata_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.pagedata",
            "blob_hash": pagedata_hash,
            "file_type": "pagedata",
            "size": len(pagedata_bytes),
        })

        # Create .content file
        content_dict = {
            "cPages": task_pages or {
                "lastOpened": {"timestamp": "1:1", "value": page_ids[0]},
                "original": {"timestamp": "0:0", "value": -1},
                "pages": c_pages_list,
            },
            "crdt": True,
            "dummyDocument": False,
            "extraMetadata": {},
            "fileType": "notebook",
            "fontName": "",
            "formatVersion": 2,
            "lineHeight": -1,
            "margins": 125,
            "orientation": "portrait",
            "originalPageCount": -1,
            "pageCount": len(page_ids),
            "pages": page_ids,
            "pageTags": [],
            "sizeInBytes": str(total_bytes),
            "textAlignment": "left",
            "textScale": 1,
        }
        if printed_ids is not None:
            generated_tag = GENERATED_TASK_TAG
        if generated_tag:
            old_tags = (self.db.get_document(doc_id) or {}).get("tags", [])
            tags = [t for t in old_tags if not t.get("page_id") and t["tag"] not in (generated_tag, replace_tag)]
            tags.append({"tag": generated_tag, "timestamp": int(now_ms)})
            content_dict["tags"] = [{"name": t["tag"], "timestamp": t["timestamp"]} for t in tags]
        if printed_ids is not None:
            # Record which task each checkbox represented in this edition.
            for pid, text, ids in zip(page_ids, contents, printed_ids, strict=True):
                self.db.set_state(f"task_print:{doc_id}:{pid}", json.dumps({"lines": text.splitlines(), "ids": ids}))

        content_bytes = json.dumps(content_dict, indent=2).encode("utf-8")
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        self.blob_store.put(content_hash, content_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.content",
            "blob_hash": content_hash,
            "file_type": "content",
            "size": len(content_bytes),
        })

        # Create .metadata file
        meta_dict = {
            "createdTime": now_ms,
            "lastModified": now_ms,
            "lastOpened": now_ms,
            "lastOpenedPage": 0,
            "new": False,
            "parent": parent_id or "",
            "pinned": False,
            "source": "",
            "type": "DocumentType",
            "visibleName": title,
        }
        meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
        meta_hash = hashlib.sha256(meta_bytes).hexdigest()
        self.blob_store.put(meta_hash, meta_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.metadata",
            "blob_hash": meta_hash,
            "file_type": "metadata",
            "size": len(meta_bytes),
        })

        # Compute document index hash
        entries = [
            Entry(
                hash=f["blob_hash"],
                type="0",
                doc_id=f["file_id"],
                subfiles=0,
                size=f["size"],
            )
            for f in files_meta
        ]
        doc_hash = compute_doc_index_hash(entries)

        # Record in database
        doc_record = {
            "id": doc_id,
            "visible_name": title,
            "type": "DocumentType",
            "parent_id": parent_id or "",
            "last_modified": now_ms,
            "last_opened": now_ms,
            "last_opened_page": 0,
            "pinned": False,
            "deleted": False,
            "file_type": "notebook",
            "page_count": len(page_ids),
            "doc_hash": doc_hash,
        }
        self.db.upsert_document(doc_record)
        self.db.set_document_files(doc_hash, files_meta)
        self.db.set_document_pages(doc_hash, doc_pages_meta)
        if generated_tag:
            if replace_tag:
                # A rewrite can have fewer pages than the original transcript.
                with self.db.connect() as conn:
                    conn.execute("DELETE FROM search_index WHERE doc_id=? AND source!='title'", (doc_id,))
            self.db.set_document_tags(doc_id, tags)
        if task_pages is not None:
            self.db.set_state(f"task_page_manifest:{doc_id}", json.dumps(manifest))

        # Index typed content for full-text search and extract tasks
        for idx, text in enumerate(contents):
            if text.strip():
                self.db.index_content(doc_id, idx, "typed_text", text)
                if self.task_extractor:
                    self.task_extractor.extract_from_typed_page(doc_id, idx, text)

        logger.info("Created new notebook %s (%s) with %d pages", title, doc_id, len(page_ids))
        return {
            "id": doc_id,
            "visible_name": title,
            "page_count": len(page_ids),
            "doc_hash": doc_hash,
            "parent_id": parent_id or "",
        }

    def get_page_typed_text(self, doc_id: str, page_idx: int = 0) -> str:
        """Fetch existing typed text for a page in a notebook."""
        doc = self.db.get_document(doc_id)
        if not doc:
            raise FileNotFoundError(f"Document {doc_id} not found")

        pages = doc.get("pages", [])
        if not pages or page_idx < 0 or page_idx >= len(pages):
            return ""

        page_id = pages[page_idx].get("page_id", "")
        file_map = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        rm_key = f"{doc_id}/{page_id}.rm"
        blob_hash = file_map.get(rm_key)

        if not blob_hash or not self.blob_store.has(blob_hash):
            return ""

        raw_rm = self.blob_store.get(blob_hash)
        return extract_page_typed_text(raw_rm)

    def update_page_typed_text(
        self,
        doc_id: str,
        page_idx: int,
        text: str,
    ) -> dict[str, Any]:
        """Update typed text of a notebook page, merging with strokes."""
        doc = self.db.get_document(doc_id)
        if not doc:
            raise FileNotFoundError(f"Document {doc_id} not found")

        pages = doc.get("pages", [])
        if not pages or page_idx < 0 or page_idx >= len(pages):
            raise IndexError(f"Page index {page_idx} out of range for doc {doc_id}")

        page_id = pages[page_idx].get("page_id", "")
        file_map = {f["file_id"]: f for f in doc.get("files", [])}
        rm_key = f"{doc_id}/{page_id}.rm"

        existing_bytes = b""
        if rm_key in file_map and self.blob_store.has(file_map[rm_key]["blob_hash"]):
            existing_bytes = self.blob_store.get(file_map[rm_key]["blob_hash"])

        new_rm_bytes = update_rm_text_in_bytes(existing_bytes, text)
        new_rm_hash = hashlib.sha256(new_rm_bytes).hexdigest()
        self.blob_store.put(new_rm_hash, new_rm_bytes)

        now_ms = str(int(time.time() * 1000))

        # Update metadata file
        meta_key = f"{doc_id}.metadata"
        meta_dict = {
            "createdTime": doc.get("last_modified", now_ms),
            "lastModified": now_ms,
            "lastOpened": now_ms,
            "lastOpenedPage": page_idx,
            "new": False,
            "parent": doc.get("parent_id", ""),
            "pinned": doc.get("pinned", False),
            "source": "",
            "type": "DocumentType",
            "visibleName": doc.get("visible_name", "Notebook"),
        }
        if meta_key in file_map and self.blob_store.has(file_map[meta_key]["blob_hash"]):
            try:
                meta_dict.update(json.loads(self.blob_store.get(file_map[meta_key]["blob_hash"]).decode("utf-8")))
            except Exception as e:
                logger.warning("Unreadable metadata for %s, rewriting it: %s", doc_id, e)
        meta_dict["lastModified"] = now_ms
        meta_dict["lastOpened"] = now_ms
        meta_dict["lastOpenedPage"] = page_idx
        new_meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
        new_meta_hash = hashlib.sha256(new_meta_bytes).hexdigest()
        self.blob_store.put(new_meta_hash, new_meta_bytes)

        # Build updated files list
        updated_files: list[dict[str, Any]] = []
        for f_id, f_data in file_map.items():
            if f_id == rm_key:
                updated_files.append({
                    "file_id": rm_key,
                    "blob_hash": new_rm_hash,
                    "file_type": "rm",
                    "size": len(new_rm_bytes),
                })
            elif f_id == meta_key:
                updated_files.append({
                    "file_id": meta_key,
                    "blob_hash": new_meta_hash,
                    "file_type": "metadata",
                    "size": len(new_meta_bytes),
                })
            else:
                updated_files.append(f_data)

        # If rm_key was somehow not in file_map, add it
        if not any(f["file_id"] == rm_key for f in updated_files):
            updated_files.append({
                "file_id": rm_key,
                "blob_hash": new_rm_hash,
                "file_type": "rm",
                "size": len(new_rm_bytes),
            })

        # Compute new doc_hash
        entries = [
            Entry(
                hash=f["blob_hash"],
                type="0",
                doc_id=f["file_id"],
                subfiles=0,
                size=f["size"],
            )
            for f in updated_files
        ]
        new_doc_hash = compute_doc_index_hash(entries)

        # Update DB records
        doc["last_modified"] = now_ms
        doc["last_opened"] = now_ms
        doc["last_opened_page"] = page_idx
        doc["doc_hash"] = new_doc_hash
        self.db.upsert_document(doc)
        self.db.set_document_files(new_doc_hash, updated_files)
        self.db.set_document_pages(new_doc_hash, pages)

        # Re-index full-text search and extract tasks
        self.db.index_content(doc_id, page_idx, "typed_text", text)
        if self.task_extractor:
            self.task_extractor.extract_from_typed_page(doc_id, page_idx, text)

        logger.info("Updated typed text for doc %s page %d", doc_id, page_idx)
        return {
            "id": doc_id,
            "page_idx": page_idx,
            "doc_hash": new_doc_hash,
            "last_modified": now_ms,
        }

    def update_document_position(
        self,
        doc_id: str,
        page_idx: int,
    ) -> dict[str, Any]:
        """Update last opened page and timestamp for a document in SQLite and local metadata/content blobs."""
        doc = self.db.get_document(doc_id)
        if not doc:
            raise FileNotFoundError(f"Document {doc_id} not found")

        pages = doc.get("pages", [])
        total_pages = doc.get("page_count", len(pages)) or 1
        page_idx = max(0, min(page_idx, total_pages - 1)) if total_pages > 0 else 0

        now_ms = str(int(time.time() * 1000))
        file_map = {f["file_id"]: f for f in doc.get("files", [])}

        meta_key = f"{doc_id}.metadata"
        content_key = f"{doc_id}.content"

        updated_files: list[dict[str, Any]] = []
        new_meta_hash = None
        new_meta_bytes = None
        new_content_hash = None
        new_content_bytes = None

        # 1. Update .metadata
        if meta_key in file_map and self.blob_store.has(file_map[meta_key]["blob_hash"]):
            try:
                meta_dict = json.loads(self.blob_store.get(file_map[meta_key]["blob_hash"]).decode("utf-8"))
            except Exception:
                meta_dict = {}
            meta_dict["lastOpenedPage"] = page_idx
            meta_dict["lastOpened"] = now_ms
            new_meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
            new_meta_hash = hashlib.sha256(new_meta_bytes).hexdigest()
            self.blob_store.put(new_meta_hash, new_meta_bytes)

        # 2. Update .content if present
        if content_key in file_map and self.blob_store.has(file_map[content_key]["blob_hash"]):
            try:
                content_dict = json.loads(self.blob_store.get(file_map[content_key]["blob_hash"]).decode("utf-8"))
                page_id = ""
                if 0 <= page_idx < len(pages):
                    page_id = pages[page_idx].get("page_id", "")
                elif "cPages" in content_dict and isinstance(content_dict["cPages"], dict):
                    c_pages = content_dict["cPages"].get("pages", [])
                    if 0 <= page_idx < len(c_pages):
                        cp = c_pages[page_idx]
                        page_id = cp.get("id", "") if isinstance(cp, dict) else str(cp)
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
                self.blob_store.put(new_content_hash, new_content_bytes)
            except Exception as e:
                logger.warning("Could not update .content for position on doc %s: %s", doc_id, e)

        # Rebuild files list
        for f_id, f_data in file_map.items():
            if f_id == meta_key and new_meta_hash and new_meta_bytes:
                updated_files.append({
                    "file_id": meta_key,
                    "blob_hash": new_meta_hash,
                    "file_type": "metadata",
                    "size": len(new_meta_bytes),
                })
            elif f_id == content_key and new_content_hash and new_content_bytes:
                updated_files.append({
                    "file_id": content_key,
                    "blob_hash": new_content_hash,
                    "file_type": "content",
                    "size": len(new_content_bytes),
                })
            else:
                updated_files.append(f_data)

        # Compute new doc_hash if files exist
        if updated_files:
            entries = [
                Entry(
                    hash=f["blob_hash"],
                    type="0",
                    doc_id=f["file_id"],
                    subfiles=0,
                    size=f["size"],
                )
                for f in updated_files
            ]
            new_doc_hash = compute_doc_index_hash(entries)
        else:
            new_doc_hash = doc.get("doc_hash", "")

        # Update doc record in database
        doc["last_opened_page"] = page_idx
        doc["last_opened"] = now_ms
        if new_doc_hash:
            doc["doc_hash"] = new_doc_hash
        self.db.upsert_document(doc)
        if new_doc_hash and updated_files:
            self.db.set_document_files(new_doc_hash, updated_files)
            self.db.set_document_pages(new_doc_hash, pages)

        logger.info("Updated position for doc %s to page %d", doc_id, page_idx)
        return {
            "id": doc_id,
            "last_opened_page": page_idx,
            "last_opened": now_ms,
            "doc_hash": new_doc_hash,
        }

    def append_task_to_tasks_notebook(
        self,
        task_text: str,
        notebook_title: str = "Tasks",
        stable_id: str | None = None,
        *,
        print_notebook: bool = True,
    ) -> dict[str, Any]:
        """Record a captured task and rebuild the consolidated Tasks notebook."""
        if not self.db.task_engine_enabled:
            raise ValueError("Task engine is disabled")
        clean = task_text.strip()
        now = time.time()
        fp = hashlib.sha256(f"captured:{clean.lower()}".encode()).hexdigest()
        if stable_id:
            fp = hashlib.sha256(f"capture-id:{stable_id}".encode()).hexdigest()
        task_id = stable_id or f"task_{uuid.uuid4().hex[:12]}"
        existing = self.db.get_task(task_id) if stable_id else None
        if existing and existing["fingerprint"] != fp:
            raise ValueError("Task ID already belongs to another task")
        resolved_task_id = self.db.upsert_task({
            "id": task_id,
            "doc_id": "",
            "page_idx": 0,
            "raw_text": clean,
            "clean_text": clean,
            "status": "open",
            "marker_type": "star",
            "fingerprint": fp,
            "created_at": now,
        })
        if not print_notebook or not tasks_notebook_sync_enabled(self.db):
            # Another app maintains the Tasks notebook: keep the task here, leave the tablet alone.
            # An empty id makes the callers' push_local_notebook a no-op.
            return {
                "id": "",
                "task_id": resolved_task_id,
                "visible_name": notebook_title,
                "task_line": f"[ ] {clean}",
                "notebook_sync": False,
            }
        res = self.sync_tasks_to_notebook(notebook_title)
        res["task_line"] = f"[ ] {clean}"
        res["task_id"] = resolved_task_id
        return res

    def append_note_to_notebook(
        self,
        text: str,
        notebook_title: str = "Quick Notes",
        parent_id: str = "",
    ) -> dict[str, Any]:
        """Append a dated note entry to a notebook (creating it if not present)."""
        import datetime
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"\n\n---\n**{now_str}**\n{text.strip()}\n"

        docs = self.db.list_documents(include_deleted=False)
        target_doc = next(
            (d for d in docs if d.get("visible_name") == notebook_title and d.get("file_type") == "notebook"),
            None,
        )

        if not target_doc:
            initial = f"# {notebook_title}\n{entry}"
            return self.create_notebook(title=notebook_title, initial_text=initial, parent_id=parent_id)

        doc_id = target_doc["id"]
        current_text = self.get_page_typed_text(doc_id, 0)
        updated_text = (current_text or f"# {notebook_title}").rstrip() + entry
        self.update_page_typed_text(doc_id, 0, updated_text)
        return {
            "id": doc_id,
            "visible_name": notebook_title,
            "entry": entry,
        }

    def sync_tasks_to_notebook(
        self,
        notebook_title: str = "Tasks",
        exclude_external_lists: set[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Rebuild the single consolidated Tasks notebook from all open tasks.

        The notebook keeps one stable ID, so the cloud copy is updated in place rather than
        duplicated. It is a generated view: handwriting added to it on the tablet is replaced
        on the next rebuild (after checking for crossed-out tasks when Vision OCR is enabled).
        """
        if not self.db.task_engine_enabled:
            return {"id": "", "skipped": True}
        doc_id = self._tasks_notebook_id(notebook_title)
        # Set before writing so the task extractor skips our own generated lines.
        self.db.set_state(TASKS_NOTEBOOK_STATE_KEY, doc_id)

        excluded = exclude_external_lists or set()
        candidates = [
            t
            for t in self.db.list_tasks()
            if t.get("doc_id") != doc_id
            and (t.get("external_provider") or "", t.get("external_list_id") or "") not in excluded
        ]
        selected_tasks = select_tasks_for_notebook([t for t in candidates if t["status"] == "open" or not t.get("external_id")])
        printed_ids: list[list[str]] = []
        pages = layout_task_pages(notebook_title, selected_tasks, printed_ids=printed_ids)
        with self.db.connect() as conn:  # drop index rows for pages that no longer exist
            conn.execute("DELETE FROM search_index WHERE doc_id = ? AND source != 'title'", (doc_id,))
        res = self.create_notebook(title=notebook_title, parent_id="", pages_content=pages, doc_id=doc_id, printed_ids=printed_ids)
        return {
            "id": doc_id,
            "visible_name": notebook_title,
            "task_count": sum(1 for t in selected_tasks if t.get("status") == "open"),
            "completed_count": sum(1 for t in selected_tasks if t.get("status") == "completed"),
            "page_count": res["page_count"],
        }

    def _tasks_notebook_id(self, notebook_title: str) -> str:
        """Reuse the known Tasks notebook, else adopt a local one with that title, else a new ID."""
        known = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "")
        known_doc = self.db.get_document(known) if known else None
        if known and (not known_doc or not known_doc.get("deleted")):
            return known
        existing = next(
            (
                d for d in self.db.list_documents(include_deleted=False)
                if d.get("visible_name") == notebook_title and d.get("file_type") == "notebook"
            ),
            None,
        )
        return existing["id"] if existing else str(uuid.uuid4())

    def import_markdown(
        self,
        title: str,
        markdown_content: str,
        parent_id: str = "",
    ) -> dict[str, Any]:
        """Import markdown content, splitting by page breaks ('---') if present."""
        # Check for explicit page separators
        parts = [p.strip() for p in markdown_content.split("\n---\n") if p.strip()]
        if not parts:
            parts = [markdown_content.strip() or title]

        return self.create_notebook(
            title=title,
            parent_id=parent_id,
            pages_content=parts,
        )

    def _import_binary_file(
        self,
        *,
        title: str,
        file_bytes: bytes,
        file_type: str,
        parent_id: str = "",
    ) -> dict[str, Any]:
        """Import a PDF or EPUB binary document into the local reMarkable library."""
        import pymupdf

        if file_type == "pdf":
            with pymupdf.open(stream=file_bytes, filetype="pdf") as doc_handle:
                page_count = len(doc_handle)
            effective_page_count = page_count
        else:
            try:
                with pymupdf.open(stream=file_bytes, filetype=file_type) as doc_handle:
                    page_count = len(doc_handle)
            except Exception:
                page_count = 1
            effective_page_count = max(1, page_count)

        now_ms = str(int(time.time() * 1000))
        doc_id = str(uuid.uuid4())
        page_ids = [str(uuid.uuid4()) for _ in range(effective_page_count)]

        files_meta: list[dict[str, Any]] = []
        doc_pages_meta: list[dict[str, Any]] = []
        c_pages_list: list[dict[str, Any]] = []

        # 1. Store primary binary blob (.pdf or .epub)
        blob_hash = hashlib.sha256(file_bytes).hexdigest()
        self.blob_store.put(blob_hash, file_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.{file_type}",
            "blob_hash": blob_hash,
            "file_type": file_type,
            "size": len(file_bytes),
        })

        for idx, p_id in enumerate(page_ids):
            redir = idx if file_type == "pdf" else -1
            doc_pages_meta.append({
                "page_idx": idx,
                "page_id": p_id,
                "deleted": False,
                "redir": redir,
            })
            c_page: dict[str, Any] = {
                "id": p_id,
                "idx": {"timestamp": f"1:{idx + 1}", "value": page_order_key(idx)},
                "template": {"timestamp": "1:1", "value": "P Blank"},
            }
            if file_type == "pdf":
                c_page["redir"] = {"timestamp": "1:1", "value": idx}
            c_pages_list.append(c_page)

        # 2. Store .pagedata
        pagedata_bytes = ("\n".join(["P Blank"] * len(page_ids)) + "\n").encode("utf-8")
        pagedata_hash = hashlib.sha256(pagedata_bytes).hexdigest()
        self.blob_store.put(pagedata_hash, pagedata_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.pagedata",
            "blob_hash": pagedata_hash,
            "file_type": "pagedata",
            "size": len(pagedata_bytes),
        })

        # 3. Store .content
        content_dict = {
            "cPages": {
                "lastOpened": {"timestamp": "1:1", "value": page_ids[0] if page_ids else ""},
                "original": {"timestamp": "0:0", "value": -1},
                "pages": c_pages_list,
            },
            "crdt": True,
            "dummyDocument": False,
            "extraMetadata": {},
            "fileType": file_type,
            "formatVersion": 2,
            "lineHeight": -1,
            "margins": 125,
            "orientation": "portrait",
            "originalPageCount": page_count,
            "pageCount": page_count,
            "pages": page_ids,
            "pageTags": [],
            "sizeInBytes": str(len(file_bytes)),
            "textAlignment": "left",
            "textScale": 1,
        }
        content_bytes = json.dumps(content_dict, indent=2).encode("utf-8")
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        self.blob_store.put(content_hash, content_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.content",
            "blob_hash": content_hash,
            "file_type": "content",
            "size": len(content_bytes),
        })

        # 4. Store .metadata
        meta_dict = {
            "createdTime": now_ms,
            "lastModified": now_ms,
            "lastOpened": now_ms,
            "lastOpenedPage": 0,
            "new": True,
            "parent": parent_id or "",
            "pinned": False,
            "source": "",
            "type": "DocumentType",
            "visibleName": title,
        }
        meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
        meta_hash = hashlib.sha256(meta_bytes).hexdigest()
        self.blob_store.put(meta_hash, meta_bytes)
        files_meta.append({
            "file_id": f"{doc_id}.metadata",
            "blob_hash": meta_hash,
            "file_type": "metadata",
            "size": len(meta_bytes),
        })

        entries = [
            Entry(hash=f["blob_hash"], type="0", doc_id=f["file_id"], subfiles=0, size=f["size"])
            for f in files_meta
        ]
        doc_hash = compute_doc_index_hash(entries)

        doc_record = {
            "id": doc_id,
            "visible_name": title,
            "type": "DocumentType",
            "parent_id": parent_id or "",
            "last_modified": now_ms,
            "last_opened": now_ms,
            "last_opened_page": 0,
            "pinned": False,
            "deleted": False,
            "file_type": file_type,
            "page_count": page_count,
            "doc_hash": doc_hash,
        }
        self.db.upsert_document(doc_record)
        self.db.set_document_files(doc_hash, files_meta)
        self.db.set_document_pages(doc_hash, doc_pages_meta)

        logger.info("Imported %s document %s (%s) with %d pages", file_type.upper(), title, doc_id, page_count)
        return {
            "id": doc_id,
            "visible_name": title,
            "page_count": page_count,
            "doc_hash": doc_hash,
            "parent_id": parent_id or "",
            "file_type": file_type,
        }

    def import_pdf_file(
        self,
        title: str,
        pdf_bytes: bytes,
        parent_id: str = "",
    ) -> dict[str, Any]:
        """Import a PDF document into the reMarkable library."""
        return self._import_binary_file(title=title, file_bytes=pdf_bytes, file_type="pdf", parent_id=parent_id)

    def import_epub_file(
        self,
        title: str,
        epub_bytes: bytes,
        parent_id: str = "",
    ) -> dict[str, Any]:
        """Import an EPUB document into the reMarkable library."""
        return self._import_binary_file(title=title, file_bytes=epub_bytes, file_type="epub", parent_id=parent_id)

    def create_folder(self, name: str, parent_id: str = "") -> dict[str, Any]:
        """Create a new folder (CollectionType) in the library or nested inside a parent folder."""
        folder_name = name.strip()
        if not folder_name:
            raise ValueError("Folder name cannot be empty")

        if parent_id:
            parent = self.db.get_document(parent_id)
            if not parent:
                raise FileNotFoundError(f"Parent folder {parent_id} not found")
            if parent.get("type") != "CollectionType":
                raise ValueError(f"Parent {parent_id} is not a folder")

        folder_id = str(uuid.uuid4())
        now_ms = str(int(time.time() * 1000))

        meta_dict = {
            "createdTime": now_ms,
            "lastModified": now_ms,
            "new": True,
            "parent": parent_id or "",
            "pinned": False,
            "source": "",
            "type": "CollectionType",
            "visibleName": folder_name,
        }
        meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
        meta_hash = hashlib.sha256(meta_bytes).hexdigest()
        self.blob_store.put(meta_hash, meta_bytes)

        entries = [
            Entry(
                hash=meta_hash,
                type="0",
                doc_id=f"{folder_id}.metadata",
                subfiles=0,
                size=len(meta_bytes),
            )
        ]
        doc_hash = compute_doc_index_hash(entries)

        doc_record = {
            "id": folder_id,
            "visible_name": folder_name,
            "type": "CollectionType",
            "parent_id": parent_id or "",
            "last_modified": now_ms,
            "last_opened": "",
            "last_opened_page": 0,
            "pinned": False,
            "deleted": False,
            "file_type": "",
            "page_count": 0,
            "doc_hash": doc_hash,
        }
        self.db.upsert_document(doc_record)
        self.db.set_document_files(doc_hash, [{
            "file_id": f"{folder_id}.metadata",
            "blob_hash": meta_hash,
            "file_type": "metadata",
            "size": len(meta_bytes),
        }])

        return doc_record

    def move_document(self, doc_id: str, new_parent_id: str = "") -> dict[str, Any]:
        """Move a document or folder to a new parent folder (or root "")."""
        doc = self.db.get_document(doc_id)
        if not doc:
            raise FileNotFoundError(f"Document {doc_id} not found")

        if doc["deleted"] or doc["parent_id"] == "trash":
            raise ValueError("Restore the item from Trash before moving it")

        # The Tasks notebook must always stay on the main page (root)
        if (
            doc.get("type") != "CollectionType"
            and doc.get("visible_name", "").strip().lower() == "tasks"
            and new_parent_id != ""
        ):
            raise ValueError("The Tasks notebook must remain on the main page.")

        is_collection = doc.get("type") == "CollectionType"
        if is_collection:
            if new_parent_id == doc_id:
                raise ValueError("Cannot move a folder into itself")
            descendants = self.db.get_descendant_ids(doc_id)
            if new_parent_id in descendants:
                raise ValueError("Cannot move a folder into its own subfolder")

        if new_parent_id:
            parent = self.db.get_document(new_parent_id)
            if not parent:
                raise FileNotFoundError(f"Target folder {new_parent_id} not found")
            if parent.get("type") != "CollectionType":
                raise ValueError(f"Target {new_parent_id} is not a folder")

        previous_parent_id = doc.get("parent_id") or ""

        self._patch_local_metadata(doc, {"parent": new_parent_id})

        return {
            "id": doc_id,
            "visible_name": doc["visible_name"],
            "parent_id": new_parent_id,
            "previous_parent_id": previous_parent_id,
            "type": doc["type"],
        }

    def move_documents(self, doc_ids: list[str], new_parent_id: str = "") -> dict[str, Any]:
        """Move multiple documents or folders into a single destination folder (or root "")."""
        if new_parent_id:
            parent = self.db.get_document(new_parent_id)
            if not parent:
                raise FileNotFoundError(f"Target folder {new_parent_id} not found")
            if parent.get("type") != "CollectionType":
                raise ValueError(f"Target {new_parent_id} is not a folder")
        return self.move_documents_batch([(doc_id, new_parent_id) for doc_id in doc_ids], target_parent_id=new_parent_id)

    def move_documents_batch(
        self,
        moves: list[tuple[str, str]],
        *,
        target_parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Move a batch of (doc_id, new_parent_id) pairs, recording previous parents for undo.

        Per-item validation failures (missing item, moving a folder into itself/descendant,
        moving the root Tasks notebook) are collected in `errors` without aborting valid moves.
        """
        moved: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        seen: set[str] = set()

        for raw_id, raw_parent in moves:
            doc_id = (raw_id or "").strip()
            dest_parent = raw_parent or ""
            if not doc_id or doc_id in seen:
                continue
            seen.add(doc_id)

            doc = self.db.get_document(doc_id)
            if not doc:
                errors.append({"id": doc_id, "visible_name": "", "error": f"Document {doc_id} not found"})
                continue

            prev_parent = doc.get("parent_id") or ""
            if prev_parent == dest_parent:
                skipped.append({
                    "id": doc_id,
                    "visible_name": doc["visible_name"],
                    "parent_id": dest_parent,
                    "previous_parent_id": prev_parent,
                    "type": doc["type"],
                    "reason": "Already in target folder",
                })
                continue

            try:
                res = self.move_document(doc_id, dest_parent)
                moved.append(res)
            except (FileNotFoundError, ValueError) as exc:
                errors.append({
                    "id": doc_id,
                    "visible_name": doc.get("visible_name", ""),
                    "error": str(exc),
                })

        result: dict[str, Any] = {
            "moved": moved,
            "skipped": skipped,
            "errors": errors,
            "moved_count": len(moved),
            "skipped_count": len(skipped),
            "error_count": len(errors),
        }
        if target_parent_id is not None:
            result["target_parent_id"] = target_parent_id
        return result

    def _patch_local_metadata(self, doc: dict[str, Any], updates: dict[str, Any]) -> None:
        """Keep the library row and the versioned .metadata blob in step."""
        now_ms = str(int(time.time() * 1000))
        meta_key = f"{doc['id']}.metadata"
        files = doc.get("files", [])
        meta_file = next((f for f in files if f["file_id"] == meta_key), None)
        if meta_file and self.blob_store.has(meta_file["blob_hash"]):
            meta_dict = json.loads(self.blob_store.get(meta_file["blob_hash"]))
            meta_dict.update(updates)
            meta_dict["lastModified"] = now_ms
            new_meta_bytes = json.dumps(meta_dict, indent=2).encode("utf-8")
            new_meta_hash = hashlib.sha256(new_meta_bytes).hexdigest()
            self.blob_store.put(new_meta_hash, new_meta_bytes)

            updated_files = [
                {**f, "blob_hash": new_meta_hash, "size": len(new_meta_bytes)}
                if f["file_id"] == meta_key else f
                for f in files
            ]
            entries = [
                Entry(hash=f["blob_hash"], type="0", doc_id=f["file_id"], subfiles=0, size=f["size"])
                for f in updated_files
            ]
            new_doc_hash = compute_doc_index_hash(entries)
            self.db.set_document_files(new_doc_hash, updated_files)
            if doc.get("pages"):
                self.db.set_document_pages(new_doc_hash, doc["pages"])
            doc["doc_hash"] = new_doc_hash

        for key, field in (("parent", "parent_id"), ("visibleName", "visible_name"), ("pinned", "pinned")):
            if key in updates:
                doc[field] = updates[key]
        doc["last_modified"] = now_ms
        self.db.upsert_document(doc)

    def update_document_metadata(self, doc_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        doc = self.db.get_document(doc_id)
        if not doc or doc["deleted"]:
            raise FileNotFoundError(f"Document {doc_id} not found")
        self._patch_local_metadata(doc, updates)
        return self.db.get_document(doc_id) or doc

    def delete_document(self, doc_id: str) -> dict[str, Any]:
        """Move only the top item to Trash, preserving its entire subtree."""
        doc = self.db.get_document(doc_id)
        if not doc or doc["deleted"]:
            raise FileNotFoundError(f"Document {doc_id} not found")
        affected = [doc_id]
        if doc["type"] == "CollectionType":
            affected.extend(self.db.get_descendant_ids(doc_id))
        self._patch_local_metadata(doc, {"parent": "trash"})
        return {"id": doc_id, "visible_name": doc["visible_name"], "deleted_ids": affected}

    def restore_document(self, doc_id: str) -> dict[str, Any]:
        doc = self.db.get_document(doc_id)
        if not doc or doc["deleted"]:
            raise FileNotFoundError(f"Document {doc_id} not found")
        if doc["parent_id"] != "trash":
            raise ValueError("Document is not in Trash")

        parent = self.db.get_state(f"trash_prev_parent:{doc_id}")
        if parent and not any(folder["id"] == parent for folder in self.db.get_folder_tree()):
            parent = ""
        self._patch_local_metadata(doc, {"parent": parent})
        return {"id": doc_id, "visible_name": doc["visible_name"], "parent_id": parent}
