"""reMarkable cloud handwriting conversion (MyScript JIIX) or Vision AI."""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from rmscene import SceneTree, read_tree
from rmscene import scene_items as si

from rmcompanion.cloud.client import RMCloudClient, RMCloudError
from rmcompanion.config import Settings
from rmcompanion.intelligence.provider import (
    get_effective_vision_config,
    get_vision_provider,
)
from rmcompanion.render.exporter import Exporter
from rmcompanion.render.notebook import (
    RM2_HEIGHT,
    RM2_WIDTH,
    RM_PRO_HEIGHT,
    RM_PRO_WIDTH,
    build_anchor_map,
    get_group_anchor,
)
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database

# Tablet resolution; v6 page coordinates are tablet pixels.
HANDWRITING_DPI = 226

DEFAULT_HANDWRITING_LANGUAGE = "en_US"

# Tablet language codes accepted by reMarkable's MyScript endpoint.
HANDWRITING_LANGUAGES: list[tuple[str, str]] = [
    ("en_US", "English (US)"),
    ("en_GB", "English (UK)"),
    ("de_DE", "German"),
    ("fr_FR", "French"),
    ("es_ES", "Spanish"),
    ("it_IT", "Italian"),
    ("nl_NL", "Dutch"),
    ("sv_SE", "Swedish"),
    ("nb_NO", "Norwegian"),
    ("da_DK", "Danish"),
    ("fi_FI", "Finnish"),
    ("pt_PT", "Portuguese"),
    ("pl_PL", "Polish"),
    ("ja_JP", "Japanese"),
    ("zh_CN", "Chinese (Simplified)"),
]

_EXCLUDED_TOOLS: frozenset[int] = frozenset({
    si.Pen.ERASER.value,
    si.Pen.ERASER_AREA.value,
    si.Pen.HIGHLIGHTER_1.value,
    si.Pen.HIGHLIGHTER_2.value,
    si.Pen.SHADER.value if hasattr(si.Pen, "SHADER") else 23,
})

VISION_OCR_PROMPT = (
    "Transcribe all handwritten text on this reMarkable notebook page exactly as written, in reading order. "
    "Keep line breaks between lines and paragraphs. Ignore typed text, page templates, ruled lines and drawings. "
    "Output only the plain text, with no commentary or Markdown. If there is no handwriting, output nothing."
)

_NO_HANDWRITING_RE = re.compile(r"^\(?(?:no|there is no)\s+handwrit", re.IGNORECASE)


class HandwritingError(Exception):
    """Base exception for handwriting conversion failures."""


class EmptyHandwritingPage(HandwritingError):
    """The page contains no writing strokes."""


class HandwritingAuthError(HandwritingError):
    """Raised when reMarkable cloud authentication is missing or rejected."""


class HandwritingNetworkError(HandwritingError):
    """Raised when the handwriting conversion endpoint cannot be reached."""


class HandwritingServiceError(HandwritingError):
    """Raised when the remote handwriting service returns a 4xx or 5xx error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class HandwritingUnavailableError(HandwritingError):
    """Raised when the configured handwriting engine is unavailable (e.g. unconfigured AI provider or Demo Mode)."""


@dataclass
class ParsedHandwritingPage:
    """Writing strokes extracted from a `.rm` page in page coordinates."""

    width: int = RM2_WIDTH
    height: int = RM2_HEIGHT
    strokes: list[list[tuple[float, float]]] = field(default_factory=list)
    center_origin_x: bool = True

    @property
    def has_handwriting(self) -> bool:
        return bool(self.strokes)


def _tool_value(tool: Any) -> int:
    return int(getattr(tool, "value", tool))


def _extended_height(frame_height: int, max_y: float) -> int:
    """Match the tablet's vertical scroll extension in third-of-frame increments."""
    margin = 120.0
    if max_y + margin <= float(frame_height):
        return frame_height
    step = float(frame_height) / 3.0
    return frame_height + round(math.ceil((max_y + margin - float(frame_height)) / step) * step)


def parse_scene_tree(tree: SceneTree) -> ParsedHandwritingPage:
    """Extract writing strokes and page dimensions from an already-parsed rmscene SceneTree."""
    scene_info = getattr(tree, "scene_info", None) or getattr(tree, "info", None)
    paper_size = getattr(scene_info, "paper_size", None) if scene_info else None
    base_height = (
        int(paper_size[1])
        if isinstance(paper_size, (tuple, list)) and len(paper_size) >= 2 and paper_size[1] > 0
        else RM2_HEIGHT
    )
    anchor_map = build_anchor_map(tree.root_text, base_height)

    strokes: list[list[tuple[float, float]]] = []
    exceeds_rm2 = False
    max_y = 0.0

    def _walk(group: si.Group, cur_ax: float, cur_ay: float) -> None:
        nonlocal exceeds_rm2, max_y
        vis = getattr(group, "visible", None)
        if vis is not None and hasattr(vis, "value") and not vis.value:
            return
        gx, gy = get_group_anchor(group, anchor_map)
        total_ax = cur_ax + gx
        total_ay = cur_ay + gy

        for child_id in group.children:
            child = group.children[child_id]
            if isinstance(child, si.Group):
                _walk(child, total_ax, total_ay)
            elif isinstance(child, si.Line):
                if len(child.points) <= 1 or _tool_value(child.tool) in _EXCLUDED_TOOLS:
                    continue
                pts: list[tuple[float, float]] = []
                for p in child.points:
                    px = float(p.x) + total_ax
                    py = float(p.y) + total_ay
                    if abs(px) > 706.0:
                        exceeds_rm2 = True
                    max_y = max(max_y, py)
                    pts.append((px, py))
                strokes.append(pts)

    _walk(tree.root, 0.0, 0.0)

    if (
        isinstance(paper_size, (tuple, list))
        and len(paper_size) >= 2
        and paper_size[0] > 0
        and paper_size[1] > 0
        and not (exceeds_rm2 and paper_size[0] <= RM2_WIDTH)
    ):
        width, height = int(paper_size[0]), int(paper_size[1])
    elif exceeds_rm2:
        width, height = RM_PRO_WIDTH, RM_PRO_HEIGHT
    else:
        width, height = RM2_WIDTH, RM2_HEIGHT

    height = _extended_height(height, max_y)
    return ParsedHandwritingPage(width=width, height=height, strokes=strokes, center_origin_x=True)


def parse_rm_strokes(rm_bytes: bytes) -> ParsedHandwritingPage:
    """Parse `.rm` v6 binary bytes into writing strokes ready for handwriting conversion."""
    if not rm_bytes:
        return ParsedHandwritingPage()
    if not rm_bytes.startswith(b"reMarkable .lines file, version=6"):
        raise HandwritingError("Unsupported .rm file format (expected version=6)")
    try:
        return parse_scene_tree(read_tree(io.BytesIO(rm_bytes)))
    except Exception as exc:
        raise HandwritingError("Could not read the .rm page.") from exc


def has_writing_strokes(rm_bytes: bytes) -> bool:
    """Return True if `.rm` v6 bytes contain at least one writing stroke (excluding eraser/highlighter/shader)."""
    if not rm_bytes or not rm_bytes.startswith(b"reMarkable .lines file, version=6"):
        return False
    try:
        return parse_rm_strokes(rm_bytes).has_handwriting
    except HandwritingError:
        return False


def build_request_body(
    page: ParsedHandwritingPage | SceneTree | bytes,
    language: str = DEFAULT_HANDWRITING_LANGUAGE,
) -> dict[str, Any]:
    """Build the MyScript batch JSON payload accepted by `/convert/v1/handwriting`."""
    if isinstance(page, (bytes, bytearray)):
        parsed = parse_rm_strokes(bytes(page))
    elif isinstance(page, SceneTree):
        parsed = parse_scene_tree(page)
    else:
        parsed = page

    lang = (language or DEFAULT_HANDWRITING_LANGUAGE).strip() or DEFAULT_HANDWRITING_LANGUAGE
    dx = (parsed.width / 2.0) if parsed.center_origin_x else 0.0
    strokes_json = [
        {
            "x": [round(px + dx, 1) for px, _ in stroke],
            "y": [round(py, 1) for _, py in stroke],
        }
        for stroke in parsed.strokes
    ]
    return {
        "xDPI": HANDWRITING_DPI,
        "yDPI": HANDWRITING_DPI,
        "contentType": "Text",
        "width": int(parsed.width),
        "height": int(parsed.height),
        "configuration": {
            "lang": lang,
            "export": {
                "jiix": {
                    "strokes": False,
                    "text": {"chars": False, "words": True},
                }
            },
        },
        "strokeGroups": [{"strokes": strokes_json}],
    }


def parse_jiix_text(data: bytes | str) -> str:
    """Extract recognized text from a MyScript JIIX JSON response (or plain text fallback)."""
    raw = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return raw.strip()
    if not isinstance(obj, dict):
        return raw.strip()
    label = obj.get("label")
    if isinstance(label, str):
        return label.strip()
    elements = obj.get("elements")
    if isinstance(elements, list):
        labels = [el["label"] for el in elements if isinstance(el, dict) and isinstance(el.get("label"), str)]
        return "\n".join(labels).strip()
    return ""


def clean_vision_ocr_reply(reply: str) -> str:
    """Strip Markdown code fences and 'no handwriting' chatter returned by vision models."""
    text = (reply or "").strip()
    if text.startswith("```"):
        lines = text.split("\n")[1:]
        text = "\n".join(lines)
        text = text.removesuffix("```")
    text = text.strip()
    if len(text) < 80 and _NO_HANDWRITING_RE.search(text):
        return ""
    return text


class HandwritingConverter:
    """Share conversions between the reader, search, and task scans."""

    def __init__(
        self,
        db: Database,
        blob_store: BlobStore,
        client: RMCloudClient,
        exporter: Exporter | None = None,
        settings: Settings | None = None,
        demo_mode_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.db = db
        self.blob_store = blob_store
        self.client = client
        self.exporter = exporter
        self.settings = settings or db.settings
        self.demo_mode_fn = demo_mode_fn
        # Serialize cache misses across concurrent sync, reader and MCP requests.
        self._lock = asyncio.Lock()

    def options(self) -> tuple[str, str]:
        config = get_effective_vision_config(self.db, self.settings)
        engine = config["handwriting_engine"]
        return engine, config["handwriting_language"] if engine == "remarkable" else ""

    def available(self, engine: str) -> bool:
        if self.demo_mode_fn and self.demo_mode_fn():
            return False
        if engine == "vision":
            return get_vision_provider(self.db, self.settings) is not None
        return self.client.auth.tokens.is_authenticated

    @staticmethod
    def cache_key(digest: str, engine: str, language: str) -> str:
        return f"ocr:{engine}:{language}:{digest}"

    async def convert_parsed_page(
        self,
        page: ParsedHandwritingPage,
        *,
        language: str = DEFAULT_HANDWRITING_LANGUAGE,
    ) -> str:
        """Convert parsed strokes via reMarkable's cloud service."""
        if not page.has_handwriting:
            raise EmptyHandwritingPage("No handwriting found on this page.")
        if self.demo_mode_fn and self.demo_mode_fn():
            raise HandwritingUnavailableError(
                "reMarkable handwriting conversion is unavailable in Demo Mode."
            )
        if not self.client.auth.tokens.is_authenticated:
            raise HandwritingAuthError(
                "Not connected to reMarkable Cloud. Pair your reMarkable account to convert handwriting."
            )

        payload = build_request_body(page, language=language)
        try:
            raw = await self.client.convert_handwriting(payload)
        except httpx.RequestError as exc:
            raise HandwritingNetworkError(
                "Could not reach the reMarkable handwriting service."
            ) from exc
        except RMCloudError as exc:
            if exc.status_code in (401, 403):
                raise HandwritingAuthError(
                    f"reMarkable cloud authentication failed ({exc.status_code}). Re-link your account."
                ) from exc
            raise HandwritingServiceError(str(exc), status_code=exc.status_code) from exc
        except RuntimeError as exc:
            raise HandwritingAuthError("Could not refresh reMarkable cloud authentication.") from exc

        return parse_jiix_text(raw)

    async def convert_rm_bytes(
        self,
        rm_bytes: bytes,
        *,
        language: str = DEFAULT_HANDWRITING_LANGUAGE,
    ) -> str:
        """Parse `.rm` bytes and convert handwriting via reMarkable's cloud service."""
        parsed = parse_rm_strokes(rm_bytes)
        return await self.convert_parsed_page(parsed, language=language)

    async def _convert_with_vision(self, doc_id: str, page_idx: int) -> str:
        vision = get_vision_provider(self.db, settings=self.settings)
        if not vision:
            raise HandwritingUnavailableError(
                "Vision AI provider is not configured. Add an API key in Settings or switch to the reMarkable engine."
            )
        if not self.exporter:
            raise HandwritingUnavailableError("Page renderer is not available for Vision AI OCR.")
        try:
            png_bytes = await asyncio.to_thread(
                self.exporter.render_page_png, doc_id, page_idx=page_idx, dark_mode=False
            )
            reply = await vision.analyze_image(
                png_bytes,
                prompt=VISION_OCR_PROMPT,
                system_prompt="You are an expert handwriting OCR reader.",
                timeout=90.0,
            )
        except httpx.RequestError as exc:
            raise HandwritingNetworkError("Could not reach the Vision AI provider.") from exc
        except Exception as exc:
            raise HandwritingServiceError("Vision AI handwriting conversion failed. Check your provider settings.") from exc
        return clean_vision_ocr_reply(reply)

    async def read_page(
        self, doc_id: str, page_idx: int, digest: str, engine: str, language: str,
    ) -> str:
        """Read a specific page version. A failed conversion must remain retryable."""
        if not digest:
            return ""
        key = self.cache_key(digest, engine, language)
        async with self._lock:
            if self.db.is_excluded_from_search(doc_id):
                raise PermissionError("This document is excluded from search and OCR.")
            with self.db.connect() as conn:
                row = conn.execute("SELECT value FROM derived_cache WHERE key = ?", (key,)).fetchone()
            if row:
                return json.loads(row["value"])
            if not self.blob_store.has(digest):
                raise HandwritingUnavailableError("Page data is missing. Sync the notebook and try again.")
            parsed = await asyncio.to_thread(parse_rm_strokes, self.blob_store.get(digest))
            if not parsed.has_handwriting:
                text = ""
            elif self.demo_mode_fn and self.demo_mode_fn():
                raise HandwritingUnavailableError("Handwriting conversion is unavailable in Demo Mode.")
            elif engine == "vision":
                text = await self._convert_with_vision(doc_id, page_idx)
            else:
                text = await self.convert_parsed_page(parsed, language=language)

            # Store by content hash even if another sync has moved the page in the meantime.
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO derived_cache (key, value) VALUES (?, ?)",
                    (key, json.dumps(text)),
                )
            return text

    async def convert_document(
        self, doc_id: str, page_idx: int | None = None, *, language: str | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Convert one page or, if no index is supplied, all active pages in order."""
        doc = self.db.get_document(doc_id)
        if not doc or doc.get("deleted") or doc.get("parent_id") == "trash":
            raise FileNotFoundError("Document not found")
        if doc["type"] == "CollectionType":
            raise ValueError("Cannot convert handwriting on a folder")
        if self.db.is_excluded_from_search(doc_id):
            raise PermissionError("This document is excluded from search and OCR.")

        pages = [p for p in doc.get("pages", []) if not p["deleted"]]
        if page_idx is not None:
            pages = [p for p in pages if p["page_idx"] == page_idx]
            if not pages:
                raise IndexError(f"Page {page_idx} not found")

        engine, default_language = self.options()
        lang = (language or "").strip() or default_language if engine == "remarkable" else ""
        if lang and lang not in dict(HANDWRITING_LANGUAGES):
            raise ValueError("Unsupported handwriting language.")
        files = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        results = []
        for page in pages:
            idx = page["page_idx"]
            digest = files.get(f"{doc_id}/{page['page_id']}.rm", "")
            text = await self.read_page(doc_id, idx, digest, engine, lang)
            if lang == default_language:
                self.index_text(doc_id, idx, digest, text)
            results.append({"page_idx": idx, "text": text})
        return results, engine

    def index_text(self, doc_id: str, page_idx: int, digest: str, text: str) -> None:
        """Don't attach a slow OCR response to a different or deleted page."""
        if self.db.is_excluded_from_search(doc_id):
            return
        with self.db.connect() as conn:
            current = conn.execute(
                """
                SELECT f.blob_hash FROM documents d
                JOIN document_pages p ON p.doc_hash = d.doc_hash
                LEFT JOIN document_files f ON f.doc_hash = d.doc_hash AND f.file_id = d.id || '/' || p.page_id || '.rm'
                WHERE d.id = ? AND p.page_idx = ? AND NOT p.deleted AND NOT d.deleted
                """, (doc_id, page_idx),
            ).fetchone()
        if current and (current["blob_hash"] or "") == digest:
            self.db.index_content(doc_id, page_idx, "handwriting_ocr", text)
