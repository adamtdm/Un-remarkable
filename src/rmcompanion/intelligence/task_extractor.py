"""Task extractor parsing to-dos from typed text, notebooks, and vision OCR."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from difflib import SequenceMatcher
from typing import Any

from rmcompanion.intelligence.provider import VisionProvider
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.task_role import task_role_lock
from rmcompanion.task_rules import (
    GENERATED_TASK_TAG,
    MEETING_NOTES_TAG,
    MEETING_PENDING_TAG,
    clean_task_text,
    extract_tasks_from_text,
    normalize_task_text,
    source_fingerprint,
)

logger = logging.getLogger(__name__)


TASKS_NOTEBOOK_STATE_KEY = "tasks_notebook_id"
TASKS_NOTEBOOK_SYNC_STATE_KEY = "tasks_notebook_sync"


def tasks_notebook_sync_enabled(db: Database) -> bool:
    """Whether this server maintains the Tasks notebook on the tablet.

    A runtime choice saved in the database wins; otherwise the RMC_TASKS_NOTEBOOK_SYNC setting applies.
    """
    from rmcompanion.config import get_settings

    saved = db.get_state(TASKS_NOTEBOOK_SYNC_STATE_KEY, "")
    if saved in ("on", "off"):
        return saved == "on"
    return (getattr(db, "settings", None) or get_settings()).tasks_notebook_sync


def set_tasks_notebook_sync(db: Database, enabled: bool) -> None:
    db.set_state(TASKS_NOTEBOOK_SYNC_STATE_KEY, "on" if enabled else "off")


class TaskExtractor:
    """Orchestrates task discovery across typed notebooks and vision OCR."""

    def __init__(
        self,
        db: Database,
        blob_store: BlobStore,
        exporter: Exporter,
        vision_provider: VisionProvider | None = None,
        handwriting_converter: Any = None,
    ) -> None:
        self.db = db
        self.blob_store = blob_store
        self.exporter = exporter
        self.vision_provider = vision_provider
        self.handwriting_converter = handwriting_converter
        self._scan_lock = asyncio.Lock()

    def is_tasks_notebook(self, doc_id: str) -> bool:
        """Skip generated task lists and meetings. Meeting actions have their own ownership rules."""
        if not doc_id:
            return False
        if doc_id == self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, ""):
            return True
        with self.db.connect() as conn:
            if conn.execute("SELECT 1 FROM document_tags WHERE doc_id=? AND tag IN (?,?,?) AND page_id=''",
                            (doc_id, GENERATED_TASK_TAG, MEETING_PENDING_TAG, MEETING_NOTES_TAG)).fetchone():
                return True
        raw_cfg = self.db.get_state("task_sync_config", "")
        if raw_cfg:
            try:
                cfg = json.loads(raw_cfg)
                for sl in cfg.get("synced_lists", []):
                    if sl.get("notebook_doc_id") == doc_id:
                        return True
            except Exception as exc:
                logger.debug("Ignoring unreadable task_sync_config: %s", exc)
        return False

    async def analyze_generated_notebook_page(
        self,
        doc_id: str,
        page_idx: int,
        open_tasks: list[dict[str, Any]],
    ) -> dict[str, list[str]]:
        """Inspect an inked generated task notebook page for crossed-out tasks AND newly handwritten tasks.

        Returns `{"completed": [task_id, ...], "added": [new_task_text, ...]}`.
        """
        if not self.vision_provider:
            return {"completed": [], "added": []}

        png_bytes = self.exporter.render_page_png(doc_id, page_idx=page_idx, dark_mode=False)
        task_lines = "\n".join(f"- {t['clean_text']}" for t in open_tasks if t.get("clean_text")) or "(none)"
        prompt = (
            "This is a reMarkable checklist page. The user may have:\n"
            "1. Crossed out, struck through, or drawn a checkmark inside the [ ] box of existing printed tasks.\n"
            "2. Handwritten brand-new tasks onto the page (with or without a * or [ ] prefix).\n\n"
            f"Candidate open printed tasks:\n{task_lines}\n\n"
            "Return strictly a JSON object with two keys:\n"
            '{"completed": ["EXACT task string from the candidate list that is crossed out or checked off"], '
            '"added": ["clean text of any brand-new handwritten task added to the page"]}\n'
            "Ignore tasks that have no completion mark. Do NOT include already-printed tasks in \"added\". "
            "If nothing changed, return {\"completed\": [], \"added\": []}."
        )
        try:
            resp_text = await self.vision_provider.analyze_image(
                png_bytes,
                prompt=prompt,
                system_prompt="You are an expert handwriting reader. Return strictly raw JSON.",
            )
            clean_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp_text.strip(), flags=re.DOTALL)
            parsed = json.loads(clean_json)

            if isinstance(parsed, list):
                completed_raw = parsed
                added_raw: list[Any] = []
            elif isinstance(parsed, dict):
                completed_raw = parsed.get("completed") or []
                added_raw = parsed.get("added") or []
            else:
                return {"completed": [], "added": []}

            _norm = normalize_task_text

            by_norm = {_norm(t["clean_text"]): t["id"] for t in open_tasks if t.get("clean_text")}
            matched_ids: list[str] = []
            for item in completed_raw:
                text = _norm(str(item))
                if not text:
                    continue
                if text in by_norm and by_norm[text] not in matched_ids:
                    matched_ids.append(by_norm[text])
                else:
                    stripped = re.sub(r"^(?:\[\s*[xX]?\s*\]|-|\*)\s*", "", text)
                    if stripped in by_norm and by_norm[stripped] not in matched_ids:
                        matched_ids.append(by_norm[stripped])

            existing_norms = set(by_norm.keys())
            added_texts: list[str] = []
            seen_added: set[str] = set()
            for item in added_raw:
                raw = re.sub(r"^(?:-\s*)?(?:\[\s*[xX]?\s*\]|\*)\s*", "", str(item).strip()).strip().rstrip(".")
                norm = _norm(raw)
                if raw and norm not in existing_norms and norm not in seen_added:
                    seen_added.add(norm)
                    added_texts.append(raw)

            return {"completed": matched_ids, "added": added_texts}
        except Exception as e:
            logger.warning("Vision generated-notebook analysis failed for %s p%d: %s", doc_id, page_idx, e)
            raise

    def extract_from_typed_page(self, doc_id: str, page_idx: int, typed_text: str) -> list[dict[str, Any]]:
        """Extract tasks from typed text and save into database."""
        with task_role_lock(self.db):
            if not self.db.task_engine_enabled or self.is_tasks_notebook(doc_id) or self.db.is_excluded_from_search(doc_id):
                return []
            return self._reconcile_pages(doc_id, {page_idx: extract_tasks_from_text(typed_text, bullet_aware=True)}, "typed")

    def _reconcile_pages(
        self, doc_id: str, observations: dict[int, list[dict[str, str]]], source: str
    ) -> list[dict[str, Any]]:
        key = f"task_lines:{source}:{doc_id}"
        incoming = {
            str(idx): {source_fingerprint(doc_id, item["text"]): item for item in items if clean_task_text(item["text"])}
            for idx, items in observations.items()
        }
        saved = []
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous_row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
            previous = json.loads(previous_row[0]) if previous_row else {}
            current = {**previous, **{page: list(items) for page, items in incoming.items()}}
            present = {fp for keys in current.values() for fp in keys}
            other = "typed" if source == "ink" else "ink"
            other_row = conn.execute("SELECT value FROM sync_state WHERE key=?", (f"task_lines:{other}:{doc_id}",)).fetchone()
            if other_row:
                present.update(fp for keys in json.loads(other_row[0]).values() for fp in keys)
            old = {fp for keys in previous.values() for fp in keys}
            # Match moves before edits. A one-for-one replacement between unchanged
            # neighbours represents an edit. A provider-linked task keeps its provider title.
            for page, items in incoming.items():
                before, after = previous.get(page, []), current[page]
                for op, a, b, c, d in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
                    if op != "replace" or b - a != d - c:
                        continue
                    for prior, new in zip(before[a:b], after[c:d]):
                        if prior in present or new in old:
                            continue
                        text = items[new]["text"]
                        conn.execute("""
                            UPDATE OR IGNORE tasks SET fingerprint=?,
                                clean_text=CASE WHEN external_id='' THEN ? ELSE clean_text END,
                                raw_text=CASE WHEN external_id='' THEN ? ELSE raw_text END
                            WHERE fingerprint=? AND status!='deleted'
                        """, (new, clean_task_text(text), text, prior))
            for fp in old - present:
                conn.execute("""
                    UPDATE tasks SET status='removed' WHERE fingerprint=? AND external_id=''
                        AND status IN ('open','completed')
                """, (fp,))
            for page, items in incoming.items():
                for fp, item in items.items():
                    conn.execute("UPDATE tasks SET status=CASE WHEN completed_at IS NULL THEN 'open' ELSE 'completed' END "
                                 "WHERE fingerprint=? AND status='removed'", (fp,))
                    tid = self.db.write_task(conn, {
                        "id": f"task_{uuid.uuid4().hex[:12]}", "doc_id": doc_id, "page_idx": int(page),
                        "raw_text": item["text"], "clean_text": clean_task_text(item["text"]), "status": item["status"],
                        "marker_type": item["marker"], "fingerprint": fp,
                        "completed_at": time.time() if item["status"] == "completed" else None,
                    })
                    row = conn.execute("SELECT * FROM tasks WHERE id=? AND status!='deleted'", (tid,)).fetchone()
                    if row:
                        saved.append(dict(row))
            conn.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?)", (key, json.dumps(current), time.time()))
        return saved

    async def _read_handwriting_page(
        self,
        doc_id: str,
        page_idx: int,
    ) -> list[dict[str, Any]]:
        """Render page to PNG and query Vision Provider for handwritten tasks."""
        if not self.db.task_engine_enabled or self.is_tasks_notebook(doc_id) or not self.vision_provider:
            return []

        # Check if excluded
        if self.db.is_excluded_from_search(doc_id):
            logger.debug("Skipping vision task extraction for excluded doc %s", doc_id)
            return []

        # Render page PNG
        png_bytes = self.exporter.render_page_png(doc_id, page_idx=page_idx, dark_mode=False)

        prompt = (
            "Analyze this handwritten notebook page and extract every task marked with an asterisk (*) "
            "written before it. Ignore everything else, including plain bullet points and checkboxes.\n\n"
            "Rules:\n"
            "- A task starting with * runs until the next *, a sentence-ending period, or a line/paragraph break.\n"
            "- Status is \"completed\" only if the task is crossed out or struck through, otherwise \"open\".\n"
            "- Return strictly valid JSON array without Markdown code blocks:\n"
            '[{"text": "task text", "marker": "star", "status": "open"|"completed"}]\n'
            "If no tasks are present on this page, return []"
        )

        try:
            resp_text = await self.vision_provider.analyze_image(
                png_bytes,
                prompt=prompt,
                system_prompt="You are an expert handwriting OCR reader. Always output raw JSON only.",
            )

            # Strip markdown code fences if model returned them
            clean_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp_text.strip(), flags=re.DOTALL)
            parsed = json.loads(clean_json)
            if not isinstance(parsed, list):
                raise TypeError("Expected a list of handwritten tasks")

            items = [{"text": item["text"], "marker": "star",
                      "status": "completed" if item.get("status") == "completed" else "open"}
                     for item in parsed if isinstance(item, dict) and isinstance(item.get("text"), str)]
            return items

        except Exception as e:
            logger.warning("Vision OCR task extraction failed for %s p%d: %s", doc_id, page_idx, e)
            raise

    async def scan_document_for_tasks(self, doc_id: str, page_idxs: list[int] | None = None) -> list[dict[str, Any]]:
        """Scan a document for tasks (typed text + vision if available).

        page_idxs limits the scan to those pages, so a sync only pays for vision OCR on pages that changed.
        """
        async with self._scan_lock:
            with task_role_lock(self.db):
                return await self._scan_pages(doc_id, page_idxs)

    def _effective_ocr_mode(self) -> tuple[str, str]:
        """Return `(ocr_mode, language)` for handwritten `*` task scanning."""
        if self.handwriting_converter is not None:
            engine, language = self.handwriting_converter.options()
            if engine == "vision":
                return ("vision", "") if self.vision_provider else ("", "")
            return ("remarkable", language) if self.handwriting_converter.available("remarkable") else ("", language)

        from rmcompanion.intelligence.provider import get_effective_vision_config

        conf = get_effective_vision_config(self.db, getattr(self.db, "settings", None))
        engine = conf.get("handwriting_engine", "remarkable")
        if engine == "vision" or self.vision_provider:
            return ("vision", "") if self.vision_provider else ("", "")
        return ("", "")

    async def _scan_pages(self, doc_id: str, page_idxs: list[int] | None) -> list[dict[str, Any]]:
        from rmcompanion.editor.notebook_editor import extract_page_typed_text
        from rmcompanion.intelligence.handwriting import has_writing_strokes

        if not self.db.task_engine_enabled or self.is_tasks_notebook(doc_id) or self.db.is_excluded_from_search(doc_id):
            return []
        doc = self.db.get_document(doc_id)
        if not doc or doc.get("deleted") or doc.get("parent_id") == "trash":
            return []
        files = {f["file_id"]: f["blob_hash"] for f in doc["files"]}
        typed = {}
        ink = {}
        saved = []
        key = f"task_page_versions:{doc_id}"
        versions = json.loads(self.db.get_state(key, "{}"))
        ocr_mode, language = self._effective_ocr_mode()
        active = set()
        for page in doc["pages"]:
            idx, pid = page["page_idx"], page["page_id"]
            if page.get("deleted"):
                continue
            active.add(str(idx))
            digest = files.get(f"{doc_id}/{pid}.rm", "")
            version = [pid, digest, ocr_mode, language if ocr_mode == "remarkable" else ""]
            if versions.get(str(idx)) == version or (page_idxs is not None and idx not in page_idxs):
                continue
            if digest and not self.blob_store.has(digest):
                # A partial download can be retried on the next scan.
                continue
            data = self.blob_store.get(digest) if digest else b""
            typed[idx] = extract_tasks_from_text(extract_page_typed_text(data, include_markers=True), bullet_aware=True)
            if not has_writing_strokes(data):
                ink[idx] = []
            elif ocr_mode == "remarkable" and self.handwriting_converter is not None:
                cache_key = f"task_ocr:remarkable:{language}:{doc_id}:{digest}"
                cached = self.db.get_state(cache_key, "")
                try:
                    if cached:
                        ink[idx] = json.loads(cached)
                    else:
                        converted_text = await self.handwriting_converter.read_page(
                            doc_id, idx, digest, "remarkable", language
                        )
                        self.handwriting_converter.index_text(doc_id, idx, digest, converted_text)
                        ink[idx] = extract_tasks_from_text(converted_text, bullet_aware=False)
                        self.db.set_state(cache_key, json.dumps(ink[idx]))
                except Exception as exc:
                    logger.warning("Handwriting conversion task scan failed for %s p%d: %s", doc_id, idx, exc)
                    continue
            elif ocr_mode == "vision" and self.vision_provider:
                cache_key = f"task_ocr:{doc_id}:{digest}"
                cached = self.db.get_state(cache_key, "")
                try:
                    if cached:
                        ink[idx] = json.loads(cached)
                    else:
                        ink[idx] = await self._read_handwriting_page(doc_id, idx)
                        self.db.set_state(cache_key, json.dumps(ink[idx]))
                except Exception:
                    logger.debug("Leaving page %s unscanned for OCR retry", pid)
                    continue
            versions[str(idx)] = version
        for idx in versions.keys() - active:
            typed[int(idx)] = []
            ink[int(idx)] = []
            del versions[idx]
        if typed:
            saved.extend(self._reconcile_pages(doc_id, typed, "typed"))
        if ink:
            saved.extend(self._reconcile_pages(doc_id, ink, "ink"))
        self.db.set_state(key, json.dumps(versions))
        return saved
