"""Background text indexing for typed notes, highlights, handwriting OCR, and PDF text."""

from __future__ import annotations

import io
import json
import logging

import pymupdf
from rmscene import read_tree
from rmscene import scene_items as si
from rmscene.text import TextDocument

from rmcompanion.intelligence.handwriting import HandwritingConverter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database

logger = logging.getLogger(__name__)


class TextIndexer:
    """Extracts searchable text from reMarkable files into SQLite FTS5."""

    def __init__(
        self,
        db: Database,
        blob_store: BlobStore,
        handwriting_converter: HandwritingConverter | None = None,
    ) -> None:
        self.db = db
        self.blob_store = blob_store
        self.handwriting_converter = handwriting_converter

    def index_document(self, doc_id: str, doc_hash: str) -> None:
        """Extract and index all available text for a document."""
        doc = self.db.get_document(doc_id)
        if not doc or doc.get("deleted"):
            return

        # Skip indexing body text if the document or any parent folder is excluded
        if self.db.is_excluded_from_search(doc_id):
            logger.debug("Skipping text indexing for excluded document %s", doc_id)
            return

        files = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        pages = doc.get("pages", [])

        # 1. Index PDF body text
        pdf_file = next((k for k in files if k.endswith(".pdf")), None)
        if pdf_file and self.blob_store.has(files[pdf_file]):
            try:
                pdf_bytes = self.blob_store.get(files[pdf_file])
                with pymupdf.open(stream=pdf_bytes, filetype="pdf") as pdf_doc:
                    for idx, page in enumerate(pdf_doc):
                        page_text = page.get_text()
                        if page_text.strip():
                            self.db.index_content(doc_id, idx, "pdf_text", page_text.strip())
            except Exception as e:
                logger.warning("Failed to extract PDF text for %s: %s", doc_id, e)

        # 2. Index EPUB body text (if present and not covered by PDF)
        epub_file = next((k for k in files if k.endswith(".epub")), None)
        if epub_file and not pdf_file and self.blob_store.has(files[epub_file]):
            try:
                epub_bytes = self.blob_store.get(files[epub_file])
                with pymupdf.open(stream=epub_bytes, filetype="epub") as epub_doc:
                    for idx, page in enumerate(epub_doc):
                        page_text = page.get_text()
                        if page_text.strip():
                            self.db.index_content(doc_id, idx, "pdf_text", page_text.strip())
            except Exception as e:
                logger.warning("Failed to extract EPUB text for %s: %s", doc_id, e)

        # Rebuild from the current page hashes, including moves and erasures.
        # This synchronous path never initiates OCR, even during a first sync.
        if self.handwriting_converter:
            engine, language = self.handwriting_converter.options()
            with self.db.connect() as conn:
                conn.execute("DELETE FROM search_index WHERE doc_id = ? AND source = 'handwriting_ocr'", (doc_id,))
                for page in pages:
                    digest = files.get(f"{doc_id}/{page['page_id']}.rm")
                    if not digest or page["deleted"]:
                        continue
                    key = self.handwriting_converter.cache_key(digest, engine, language)
                    row = conn.execute("SELECT value FROM derived_cache WHERE key = ?", (key,)).fetchone()
                    if row and (text := json.loads(row["value"])):
                        conn.execute(
                            "INSERT INTO search_index VALUES (?, ?, 'handwriting_ocr', ?)",
                            (doc_id, page["page_idx"], text),
                        )

        # 3. Index typed text and highlights from .rm files
        for page_entry in pages:
            page_idx = page_entry.get("page_idx", 0)
            page_id = page_entry.get("page_id", "")
            rm_key = f"{doc_id}/{page_id}.rm"
            rm_blob_hash = files.get(rm_key)

            if not rm_blob_hash or not self.blob_store.has(rm_blob_hash):
                continue

            try:
                rm_bytes = self.blob_store.get(rm_blob_hash)
                tree = read_tree(io.BytesIO(rm_bytes))

                if tree.root_text is not None:
                    doc_text = TextDocument.from_scene_item(tree.root_text)
                    lines = [str(p).strip() for p in doc_text.contents if str(p).strip()]
                    full_text = "\n".join(lines)
                    if full_text:
                        self.db.index_content(doc_id, page_idx, "typed_text", full_text)

                # Text highlighted on the tablet, so it can be found in search
                highlighted = [g.text.strip() for g in tree.walk() if isinstance(g, si.GlyphRange) and g.text]
                if highlighted:
                    self.db.index_content(doc_id, page_idx, "highlight", "\n".join(highlighted))
            except Exception as e:
                logger.debug("Failed to index .rm text for %s page %d: %s", doc_id, page_idx, e)

    async def index_changed_pages(self, changed_pages: dict[str, list[int]]) -> None:
        """Sync callback, also used by the one-off CLI sync."""
        for doc_id, page_idxs in changed_pages.items():
            try:
                await self.index_handwriting(doc_id, page_idxs)
            except Exception as exc:
                logger.warning("Handwriting search indexing failed for %s: %s", doc_id, exc)

    async def index_handwriting(self, doc_id: str, page_idxs: list[int] | None = None) -> None:
        """Read changed page versions, or all uncached pages on an explicit rescan."""
        converter = self.handwriting_converter
        if not converter:
            return
        doc = self.db.get_document(doc_id)
        if not doc or doc["deleted"] or doc["type"] == "CollectionType" or doc["parent_id"] == "trash":
            return
        if self.db.is_excluded_from_search(doc_id):
            return

        engine, language = converter.options()
        if not converter.available(engine):
            return
        files = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        selected = set(page_idxs) if page_idxs is not None else None
        for page in doc.get("pages", []):
            idx = page["page_idx"]
            if page["deleted"] or (selected is not None and idx not in selected):
                continue
            digest = files.get(f"{doc_id}/{page['page_id']}.rm", "")
            if not digest:
                continue
            try:
                text = await converter.read_page(doc_id, idx, digest, engine, language)
                converter.index_text(doc_id, idx, digest, text)
            except Exception as exc:
                logger.warning("Handwriting OCR indexing failed for %s p%d: %s", doc_id, idx, exc)
