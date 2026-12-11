"""Reversible, fully isolated Demo Mode with rich synthetic sample data.

All demo state lives strictly under `<data_dir>/demo/` (its own SQLite database,
blob store, and render cache). Real user data, blobs, secrets, cloud sync, and
external task providers are completely paused and untouched while Demo Mode is
active, and turning Demo Mode off deletes `<data_dir>/demo/` and restores the
real library immediately.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import shutil
import time
from pathlib import Path
from typing import Any

import pymupdf
from rmscene import (
    CrdtId,
    CrdtSequenceItem,
    LwwValue,
    simple_text_document,
    write_blocks,
)
from rmscene import scene_items as si
from rmscene import scene_stream as ss

from rmcompanion.config import Settings
from rmcompanion.editor.notebook_editor import page_order_key
from rmcompanion.index.text_indexer import TextIndexer
from rmcompanion.intelligence.task_extractor import TASKS_NOTEBOOK_STATE_KEY
from rmcompanion.render.exporter import Exporter
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine

logger = logging.getLogger(__name__)

DEMO_MARKER_FILENAME = "active.json"


# ---------------------------------------------------------------------------
# Helpers for generating genuine .rm v6 files (typed text, ink, highlights)
# ---------------------------------------------------------------------------


def _build_rm_page(
    text: str = "",
    strokes: list[tuple[si.PenColor, si.Pen, float, list[tuple[float, float]]]] | None = None,
    highlights: list[tuple[str, si.PenColor, list[tuple[float, float, float, float]]]] | None = None,
) -> bytes:
    """Build a valid reMarkable v6 binary `.rm` file containing optional typed text, strokes, and highlights."""
    blocks: list[Any] = list(simple_text_document(text)) if text else [
        ss.AuthorIdsBlock(author_uuids={1: ss.uuid4()}),
        ss.MigrationInfoBlock(migration_id=CrdtId(1, 1), is_device=True),
        ss.PageInfoBlock(loads_count=1, merges_count=0, text_chars_count=0, text_lines_count=0),
        ss.SceneTreeBlock(tree_id=CrdtId(0, 11), node_id=CrdtId(0, 0), is_update=True, parent_id=CrdtId(0, 1)),
        ss.TreeNodeBlock(group=si.Group(node_id=CrdtId(0, 1))),
        ss.TreeNodeBlock(group=si.Group(node_id=CrdtId(0, 11), label=LwwValue(CrdtId(0, 12), "Layer 1"))),
        ss.SceneGroupItemBlock(
            parent_id=CrdtId(0, 1),
            item=CrdtSequenceItem(
                item_id=CrdtId(0, 13),
                left_id=CrdtId(0, 0),
                right_id=CrdtId(0, 0),
                deleted_length=0,
                value=CrdtId(0, 11),
            ),
        ),
    ]

    if strokes or highlights:
        if text:
            layer_id = CrdtId(1, 200)
            blocks.extend([
                ss.SceneTreeBlock(tree_id=layer_id, node_id=CrdtId(0, 0), is_update=True, parent_id=CrdtId(0, 1)),
                ss.TreeNodeBlock(group=si.Group(node_id=layer_id, label=LwwValue(CrdtId(1, 201), "Layer 1"))),
                ss.SceneGroupItemBlock(
                    parent_id=CrdtId(0, 1),
                    item=CrdtSequenceItem(
                        item_id=CrdtId(1, 202),
                        left_id=CrdtId(0, 0),
                        right_id=CrdtId(0, 0),
                        deleted_length=0,
                        value=layer_id,
                    ),
                ),
            ])
        else:
            layer_id = CrdtId(0, 11)

        seq_num = 210
        prev_id = CrdtId(0, 0)

        for color, tool, thickness, pts in strokes or []:
            if len(pts) < 2:
                continue
            item_id = CrdtId(1, seq_num)
            seq_num += 1
            rm_pts = [
                si.Point(x=float(x), y=float(y), speed=12, direction=0, width=22, pressure=140)
                for x, y in pts
            ]
            blocks.append(
                ss.SceneLineItemBlock(
                    parent_id=layer_id,
                    item=CrdtSequenceItem(
                        item_id=item_id,
                        left_id=prev_id,
                        right_id=CrdtId(0, 0),
                        deleted_length=0,
                        value=si.Line(
                            color=color,
                            tool=tool,
                            points=rm_pts,
                            thickness_scale=thickness,
                            starting_length=0.0,
                        ),
                    ),
                )
            )
            prev_id = item_id

        for quote, color, rects in highlights or []:
            item_id = CrdtId(1, seq_num)
            seq_num += 1
            rm_rects = [si.Rectangle(x=float(x), y=float(y), w=float(w), h=float(h)) for x, y, w, h in rects]
            blocks.append(
                ss.SceneGlyphItemBlock(
                    parent_id=layer_id,
                    item=CrdtSequenceItem(
                        item_id=item_id,
                        left_id=prev_id,
                        right_id=CrdtId(0, 0),
                        deleted_length=0,
                        value=si.GlyphRange(
                            start=0,
                            length=len(quote),
                            text=quote,
                            color=color,
                            rectangles=rm_rects,
                        ),
                    ),
                )
            )
            prev_id = item_id

    buf = io.BytesIO()
    write_blocks(buf, blocks)
    return buf.getvalue()


def _rect_stroke(x: float, y: float, w: float, h: float) -> list[tuple[float, float]]:
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]


def _circle_stroke(cx: float, cy: float, r: float, steps: int = 28) -> list[tuple[float, float]]:
    return [
        (cx + r * math.cos(2 * math.pi * i / steps), cy + r * math.sin(2 * math.pi * i / steps))
        for i in range(steps + 1)
    ]


def _arrow_strokes(
    x1: float, y1: float, x2: float, y2: float, color: si.PenColor = si.PenColor.BLUE
) -> list[tuple[si.PenColor, si.Pen, float, list[tuple[float, float]]]]:
    angle = math.atan2(y2 - y1, x2 - x1)
    head = 26.0
    a1 = angle + math.radians(150)
    a2 = angle - math.radians(150)
    return [
        (color, si.Pen.FINELINER_2, 2.2, [(x1, y1), (x2, y2)]),
        (
            color,
            si.Pen.FINELINER_2,
            2.2,
            [
                (x2 + head * math.cos(a1), y2 + head * math.sin(a1)),
                (x2, y2),
                (x2 + head * math.cos(a2), y2 + head * math.sin(a2)),
            ],
        ),
    ]


# ---------------------------------------------------------------------------
# Helpers for generating editorial PDFs & EPUB-backed PDFs with PyMuPDF
# ---------------------------------------------------------------------------


def _build_book_pdf(
    title: str,
    subtitle: str,
    author: str,
    cover_bg: tuple[float, float, float],
    accent: tuple[float, float, float],
    text_color: tuple[float, float, float],
    chapters: list[tuple[str, list[str]]],
    edition_label: str = "DEMO EDITION",
) -> tuple[bytes, int]:
    """Render a clean editorial book PDF with a designed cover, chapters, and TOC outline."""
    w, h = 595.0, 794.0  # 3:4 e-ink ratio
    doc = pymupdf.open()

    # Cover page
    cover = doc.new_page(width=w, height=h)
    cover.draw_rect(pymupdf.Rect(0, 0, w, h), fill=cover_bg, color=cover_bg)
    # Crisp geometric frame & editorial rule
    cover.draw_rect(pymupdf.Rect(38, 38, w - 38, h - 38), color=accent, width=1.6)
    cover.draw_line(pymupdf.Point(72, 118), pymupdf.Point(w - 72, 118), color=accent, width=1.0)
    cover.draw_line(pymupdf.Point(72, h - 132), pymupdf.Point(w - 72, h - 132), color=accent, width=1.0)

    # Geometric motif
    cover.draw_circle(pymupdf.Point(w / 2, 500), 68, color=accent, width=1.6)
    cover.draw_circle(pymupdf.Point(w / 2, 500), 42, color=accent, width=1.0)
    cover.draw_line(pymupdf.Point(w / 2 - 96, 500), pymupdf.Point(w / 2 + 96, 500), color=accent, width=0.9)

    cover.insert_textbox(
        pymupdf.Rect(72, 82, w - 72, 110),
        edition_label.upper(),
        fontsize=10,
        fontname="helv",
        color=accent,
        align=pymupdf.TEXT_ALIGN_CENTER,
    )
    cover.insert_textbox(
        pymupdf.Rect(70, 170, w - 70, 330),
        title,
        fontsize=34,
        fontname="tiro",
        color=text_color,
        align=pymupdf.TEXT_ALIGN_CENTER,
    )
    cover.insert_textbox(
        pymupdf.Rect(85, 330, w - 85, 410),
        subtitle,
        fontsize=14,
        fontname="tibo" if False else "tiit",
        color=text_color,
        align=pymupdf.TEXT_ALIGN_CENTER,
    )
    cover.insert_textbox(
        pymupdf.Rect(72, h - 112, w - 72, h - 68),
        author.upper(),
        fontsize=13,
        fontname="helv",
        color=text_color,
        align=pymupdf.TEXT_ALIGN_CENTER,
    )

    toc: list[list[Any]] = [[1, "Cover", 1]]
    page_num = 1

    # Title / Contents interior page
    contents_page = doc.new_page(width=w, height=h)
    page_num += 1
    contents_page.draw_rect(pymupdf.Rect(0, 0, w, h), fill=(0.985, 0.982, 0.972))
    contents_page.insert_textbox(
        pymupdf.Rect(68, 96, w - 68, 150),
        title,
        fontsize=22,
        fontname="tiro",
        color=(0.12, 0.12, 0.13),
    )
    contents_page.insert_textbox(
        pymupdf.Rect(68, 146, w - 68, 180),
        f"by {author}",
        fontsize=12,
        fontname="tiit",
        color=(0.35, 0.35, 0.38),
    )
    contents_page.draw_line(pymupdf.Point(68, 195), pymupdf.Point(w - 68, 195), color=(0.75, 0.74, 0.72), width=0.8)
    contents_page.insert_text(pymupdf.Point(68, 232), "CONTENTS", fontsize=10, fontname="hebo", color=(0.3, 0.3, 0.32))

    # Pre-calculate chapter starting pages (each chapter has len(pages) pages)
    next_p = page_num + 1
    y_cursor = 266.0
    for idx, (chap_title, chap_pages) in enumerate(chapters, 1):
        contents_page.insert_text(
            pymupdf.Point(68, y_cursor),
            f"{idx:02d}   {chap_title}",
            fontsize=12.5,
            fontname="tiro",
            color=(0.15, 0.15, 0.17),
        )
        contents_page.insert_text(
            pymupdf.Point(w - 92, y_cursor),
            f"p. {next_p}",
            fontsize=11,
            fontname="helv",
            color=(0.45, 0.45, 0.48),
        )
        y_cursor += 32.0
        next_p += len(chap_pages)

    # Render chapter pages
    for idx, (chap_title, chap_pages) in enumerate(chapters, 1):
        toc.append([1, chap_title, page_num + 1])
        for sub_idx, body_text in enumerate(chap_pages):
            p = doc.new_page(width=w, height=h)
            page_num += 1
            p.draw_rect(pymupdf.Rect(0, 0, w, h), fill=(0.988, 0.986, 0.978))

            # Running header
            p.insert_text(
                pymupdf.Point(68, 52),
                title.upper() if sub_idx % 2 == 0 else chap_title.upper(),
                fontsize=8.5,
                fontname="helv",
                color=(0.48, 0.48, 0.50),
            )
            p.draw_line(pymupdf.Point(68, 62), pymupdf.Point(w - 68, 62), color=(0.84, 0.83, 0.81), width=0.5)

            top_y = 92.0
            if sub_idx == 0:
                p.insert_text(
                    pymupdf.Point(68, 108),
                    f"CHAPTER {idx}",
                    fontsize=9.5,
                    fontname="hebo",
                    color=(0.42, 0.42, 0.46),
                )
                p.insert_textbox(
                    pymupdf.Rect(68, 118, w - 68, 174),
                    chap_title,
                    fontsize=22,
                    fontname="tiro",
                    color=(0.10, 0.10, 0.12),
                )
                p.draw_line(pymupdf.Point(68, 176), pymupdf.Point(180, 176), color=(0.25, 0.25, 0.28), width=1.2)
                top_y = 200.0

            p.insert_textbox(
                pymupdf.Rect(68, top_y, w - 68, h - 78),
                body_text,
                fontsize=12.5,
                fontname="tiro",
                color=(0.14, 0.14, 0.16),
                lineheight=1.55,
            )

            # Page number footer
            p.insert_textbox(
                pymupdf.Rect(68, h - 54, w - 68, h - 32),
                str(page_num),
                fontsize=10,
                fontname="helv",
                color=(0.45, 0.45, 0.48),
                align=pymupdf.TEXT_ALIGN_CENTER,
            )

    doc.set_toc(toc)
    pdf_bytes = doc.tobytes(deflate=True)
    count = len(doc)
    doc.close()
    return pdf_bytes, count


def _build_newspaper_pdf() -> tuple[bytes, int]:
    """Render a crisp 6-page two-column e-ink newspaper PDF."""
    w, h = 595.0, 794.0
    doc = pymupdf.open()
    sections = [
        (
            "FRONT PAGE",
            "Slow Media Returns to the Morning Desk",
            "How distraction-free e-ink readers and daily curated editions are replacing infinite scroll.",
            (
                "Across studios, libraries, and home offices, readers are rediscovering the quiet pleasure of a finite "
                "morning edition. Rather than refreshing a stream of alerts, a single printed-style digest arrives at "
                "seven o'clock with four stories, a weather note, and a puzzle.\n\n"
                "Researchers studying reading comprehension note that fixed page geometry helps readers build spatial "
                "memory of an argument. You remember that a key quote sat near the bottom left of page four — a mental "
                "landmark that vanishes in endless vertical feeds.\n\n"
                "When paired with handwritten margin notes, an article becomes an active conversation rather than passive "
                "consumption. Readers highlight two sentences, jot a star next to a follow-up question, and move on."
            ),
            (
                "IN TODAY'S EDITION\n"
                "• p.2  World & Science: High-altitude observatories\n"
                "• p.3  Technology: Local-first sync engines\n"
                "• p.4  Design & Craft: Grid systems in print\n"
                "• p.5  Culture: Independent bookshops thrive\n"
                "• p.6  Daily Briefing & Notes\n\n"
                "WEATHER — LONDON\n"
                "Crisp morning, bright spells\n"
                "High 11°C · Low 5°C · Light westerly breeze\n\n"
                "NOTE OF THE DAY\n"
                "\"A good page invites the eye to rest before it asks the mind to work.\""
            ),
        ),
        (
            "WORLD & SCIENCE",
            "New Mountain Telescopes Map Faint Cosmic Filaments",
            "High-desert dry air allows unprecedented optical clarity across the southern sky.",
            (
                "Engineers in the Atacama highlands completed calibration on a wide-field spectrograph designed to map "
                "the faint hydrogen bridges connecting distant galaxy clusters. The instrument captures four thousand "
                "spectra in a single twenty-minute exposure.\n\n"
                "Unlike space-based mirrors, ground facilities can be upgraded with new fiber optics every few years, "
                "keeping operating costs low while steadily expanding sensitivity."
            ),
            (
                "FIELD NOTES\n\n"
                "Elevation: 5,050 meters\n"
                "Clear nights per year: 315\n"
                "Data captured nightly: 18 TB\n\n"
                "Astronomers rely on open archival formats so observations made this decade remain readable fifty years "
                "from now without proprietary tooling."
            ),
        ),
        (
            "TECHNOLOGY",
            "Why Local-First Sync Engines Favor Content-Addressed Blobs",
            "Immutable SHA-256 storage turns every backup into a verifiable snapshot.",
            (
                "Modern companion tools increasingly store documents as immutable content-addressed blobs indexed by "
                "cryptographic hashes. Because identical files share a single hash, version history costs almost nothing "
                "and corrupt transfers are caught immediately.\n\n"
                "Paired with a lightweight SQLite database and FTS5 full-text search, an entire decade of notes, books, "
                "and annotated PDFs fits comfortably on a modest home server and answers search queries in milliseconds."
            ),
            (
                "ARCHITECTURE HIGHLIGHTS\n\n"
                "1. Deduplicated SHA-256 blobs\n"
                "2. Atomic snapshot generations\n"
                "3. Offline-ready SQLite FTS5 index\n"
                "4. Vector SVG dark mode rendering\n\n"
                "Because the local mirror owns its storage format, you can export clean Markdown highlights or annotated "
                "PDFs whenever you need them."
            ),
        ),
        (
            "DESIGN & CRAFT",
            "The Quiet Discipline of 1px Hairline Column Rules",
            "Editorial typography borrows clarity from twentieth-century Swiss timetables and broadsheets.",
            (
                "Before drop shadows and glass gradients, typographers relied on proportion, negative space, and crisp "
                "one-pixel rules to separate information. A single vertical rule lets two columns breathe side by side "
                "without heavy cards or nested boxes.\n\n"
                "Monospace metadata paired with a geometric display heading creates immediate hierarchy: your eye reads "
                "the title first, the count second, and the timestamp only when you look for it."
            ),
            (
                "TYPOGRAPHIC PRINCIPLES\n\n"
                "• Use colour sparingly as a signal, never wallpaper.\n"
                "• Keep line lengths between 55 and 72 characters.\n"
                "• Align baselines across adjacent columns.\n"
                "• Respect e-ink contrast and dark-mode perceptual lightness."
            ),
        ),
        (
            "CULTURE",
            "Independent Bookshops Report Record Demand for Print Essays",
            "Readers increasingly pair long-form physical books with digital note companions.",
            (
                "Neighborhood bookshops across Europe and North America report strong growth in essay collections, "
                "architecture monographs, and small-press translations. Owners point to reading clubs and quiet Sunday "
                "reading hours as unexpected drivers.\n\n"
                "Many readers keep an e-ink tablet beside physical volumes to collect quotations, sketch diagrams, and "
                "compile end-of-month reading reflections."
            ),
            (
                "RECOMMENDED SHORT READS\n\n"
                "• The Craft of Paper & Ink — E. Vance\n"
                "• Calm Systems — M. Lindqvist\n"
                "• Field Notes on Typography — C. Moreau\n"
                "• The Quiet Workshop — A. Pendelton"
            ),
        ),
        (
            "NOTES & BRIEFING",
            "Reader Margin Notes & Weekly Follow-Ups",
            "Space reserved for handwritten reflections and clipped references.",
            (
                "Use this final page to jot follow-up reading topics, sketches, or action items from today's edition. "
                "Marking a line with a star (*) automatically surfaces it in your Tasks workspace during the next scan.\n\n"
                "Key questions to revisit this week:\n"
                "— Which articles deserve a permanent summary in the Journal folder?\n"
                "— What long-form book should be queued next for weekend reading?"
            ),
            (
                "QUICK INDEX\n\n"
                "Edition: Vol. IV · No. 334\n"
                "Published: Monday, 30 November\n"
                "Format: 2-column e-ink broadsheet\n"
                "Optimized for: Paper Pro & RM2"
            ),
        ),
    ]

    toc: list[list[Any]] = []
    for idx, (kicker, headline, dek, left_col, right_col) in enumerate(sections, 1):
        p = doc.new_page(width=w, height=h)
        p.draw_rect(pymupdf.Rect(0, 0, w, h), fill=(0.985, 0.983, 0.976))
        toc.append([1, f"{kicker.title()}: {headline[:36]}", idx])

        if idx == 1:
            p.draw_line(pymupdf.Point(42, 42), pymupdf.Point(w - 42, 42), color=(0.1, 0.1, 0.1), width=2.2)
            p.insert_textbox(
                pymupdf.Rect(42, 48, w - 42, 96),
                "THE MORNING CHRONICLE",
                fontsize=28,
                fontname="tibo",
                color=(0.08, 0.08, 0.09),
                align=pymupdf.TEXT_ALIGN_CENTER,
            )
            p.insert_textbox(
                pymupdf.Rect(42, 92, w - 42, 112),
                "MONDAY, 30 NOVEMBER  ·  CURATED E-INK EDITION  ·  VOL. IV NO. 334",
                fontsize=8.5,
                fontname="helv",
                color=(0.35, 0.35, 0.37),
                align=pymupdf.TEXT_ALIGN_CENTER,
            )
            p.draw_line(pymupdf.Point(42, 114), pymupdf.Point(w - 42, 114), color=(0.1, 0.1, 0.1), width=1.0)
            p.draw_line(pymupdf.Point(42, 118), pymupdf.Point(w - 42, 118), color=(0.1, 0.1, 0.1), width=0.5)
            y_head = 136.0
        else:
            p.insert_text(pymupdf.Point(42, 52), f"THE MORNING CHRONICLE  ·  {kicker}", fontsize=8.5, fontname="hebo", color=(0.38, 0.38, 0.4))
            p.insert_text(pymupdf.Point(w - 64, 52), f"p. {idx}", fontsize=8.5, fontname="helv", color=(0.38, 0.38, 0.4))
            p.draw_line(pymupdf.Point(42, 62), pymupdf.Point(w - 42, 62), color=(0.15, 0.15, 0.16), width=1.0)
            y_head = 82.0

        p.insert_textbox(pymupdf.Rect(42, y_head, w - 42, y_head + 64), headline, fontsize=21, fontname="tibo", color=(0.1, 0.1, 0.11))
        p.insert_textbox(pymupdf.Rect(42, y_head + 60, w - 42, y_head + 96), dek, fontsize=11.5, fontname="tiit", color=(0.32, 0.32, 0.35))
        body_y = y_head + 106
        p.draw_line(pymupdf.Point(42, body_y - 8), pymupdf.Point(w - 42, body_y - 8), color=(0.75, 0.75, 0.75), width=0.6)
        mid_x = w * 0.57
        p.draw_line(pymupdf.Point(mid_x, body_y), pymupdf.Point(mid_x, h - 56), color=(0.78, 0.78, 0.78), width=0.6)

        p.insert_textbox(
            pymupdf.Rect(42, body_y, mid_x - 14, h - 56),
            left_col,
            fontsize=11.5,
            fontname="tiro",
            color=(0.14, 0.14, 0.16),
            lineheight=1.48,
        )
        p.insert_textbox(
            pymupdf.Rect(mid_x + 14, body_y, w - 42, h - 56),
            right_col,
            fontsize=10.5,
            fontname="helv",
            color=(0.20, 0.20, 0.22),
            lineheight=1.45,
        )

    doc.set_toc(toc)
    pdf_bytes = doc.tobytes(deflate=True)
    count = len(doc)
    doc.close()
    return pdf_bytes, count


def _build_puzzles_pdf() -> tuple[bytes, int]:
    """Render a 2-page Weekend Sudoku & Mini Crossword PDF."""
    w, h = 595.0, 794.0
    doc = pymupdf.open()

    # Page 1: Sudoku
    p1 = doc.new_page(width=w, height=h)
    p1.draw_rect(pymupdf.Rect(0, 0, w, h), fill=(0.99, 0.99, 0.985))
    p1.insert_textbox(pymupdf.Rect(48, 48, w - 48, 88), "WEEKEND SUDOKU", fontsize=24, fontname="hebo", color=(0.1, 0.1, 0.12), align=pymupdf.TEXT_ALIGN_CENTER)
    p1.insert_textbox(pymupdf.Rect(48, 86, w - 48, 108), "Medium Difficulty  ·  Demo Edition", fontsize=11, fontname="helv", color=(0.4, 0.4, 0.44), align=pymupdf.TEXT_ALIGN_CENTER)

    grid_size = 414.0
    cell = grid_size / 9.0
    gx = (w - grid_size) / 2.0
    gy = 148.0
    givens = [
        "530070000",
        "600195000",
        "098000060",
        "800060003",
        "400803001",
        "700020006",
        "060000280",
        "000419005",
        "000080079",
    ]
    for i in range(10):
        lw = 2.2 if i % 3 == 0 else 0.7
        p1.draw_line(pymupdf.Point(gx + i * cell, gy), pymupdf.Point(gx + i * cell, gy + grid_size), color=(0.1, 0.1, 0.12), width=lw)
        p1.draw_line(pymupdf.Point(gx, gy + i * cell), pymupdf.Point(gx + grid_size, gy + i * cell), color=(0.1, 0.1, 0.12), width=lw)

    for r, row in enumerate(givens):
        for c, ch in enumerate(row):
            if ch != "0":
                p1.insert_textbox(
                    pymupdf.Rect(gx + c * cell, gy + r * cell + 9, gx + (c + 1) * cell, gy + (r + 1) * cell),
                    ch,
                    fontsize=20,
                    fontname="hebo",
                    color=(0.1, 0.1, 0.12),
                    align=pymupdf.TEXT_ALIGN_CENTER,
                )

    p1.insert_textbox(
        pymupdf.Rect(48, gy + grid_size + 36, w - 48, h - 48),
        "Fill every row, column, and 3x3 box with digits 1 through 9.",
        fontsize=11,
        fontname="helv",
        color=(0.4, 0.4, 0.45),
        align=pymupdf.TEXT_ALIGN_CENTER,
    )

    # Page 2: Mini Crossword
    p2 = doc.new_page(width=w, height=h)
    p2.draw_rect(pymupdf.Rect(0, 0, w, h), fill=(0.99, 0.99, 0.985))
    p2.insert_textbox(pymupdf.Rect(48, 48, w - 48, 88), "MINI CROSSWORD", fontsize=24, fontname="hebo", color=(0.1, 0.1, 0.12), align=pymupdf.TEXT_ALIGN_CENTER)

    cw_n = 5
    cw_cell = 54.0
    cw_x = (w - cw_n * cw_cell) / 2.0
    cw_y = 128.0
    blocks_set = {(0, 4), (4, 0)}
    nums = {(0, 0): "1", (0, 1): "2", (0, 2): "3", (0, 3): "4", (1, 0): "5", (2, 0): "6", (3, 0): "7", (4, 1): "8"}
    for r in range(cw_n):
        for c in range(cw_n):
            rect = pymupdf.Rect(cw_x + c * cw_cell, cw_y + r * cw_cell, cw_x + (c + 1) * cw_cell, cw_y + (r + 1) * cw_cell)
            if (r, c) in blocks_set:
                p2.draw_rect(rect, fill=(0.12, 0.12, 0.14), color=(0.12, 0.12, 0.14))
            else:
                p2.draw_rect(rect, fill=(1, 1, 1), color=(0.12, 0.12, 0.14), width=1.1)
                if (r, c) in nums:
                    p2.insert_text(pymupdf.Point(rect.x0 + 4, rect.y0 + 13), nums[(r, c)], fontsize=9, fontname="hebo", color=(0.2, 0.2, 0.22))

    clues = (
        "ACROSS\n"
        "1. Sheet made from wood pulp (4)\n"
        "5. Digital ink display surface (5)\n"
        "6. Short handwritten memo (5)\n"
        "7. Clear, sharp font style (5)\n"
        "8. Margin mark on a favorite quote (4)\n\n"
        "DOWN\n"
        "1. Writing instrument for a tablet (3)\n"
        "2. Collection of bound pages (4)\n"
        "3. Quiet reading room (5)\n"
        "4. Synchronize across devices (4)"
    )
    p2.insert_textbox(pymupdf.Rect(78, cw_y + cw_n * cw_cell + 36, w - 78, h - 54), clues, fontsize=11.5, fontname="helv", color=(0.16, 0.16, 0.18), lineheight=1.5)

    doc.set_toc([[1, "Weekend Sudoku", 1], [1, "Mini Crossword", 2]])
    pdf_bytes = doc.tobytes(deflate=True)
    count = len(doc)
    doc.close()
    return pdf_bytes, count


# ---------------------------------------------------------------------------
# Demo Dataset Seeder
# ---------------------------------------------------------------------------


def seed_demo_workspace(demo_db: Database, demo_blobs: BlobStore) -> dict[str, int]:
    """Populate an isolated demo Database + BlobStore with realistic sample content."""
    now = time.time()
    indexer = TextIndexer(db=demo_db, blob_store=demo_blobs)
    snapshot_docs: list[tuple[str, str]] = []

    def _put_blob(raw: bytes) -> tuple[str, int]:
        h = hashlib.sha256(raw).hexdigest()
        demo_blobs.put(h, raw, verify=False)
        return h, len(raw)

    def _ms(offset_seconds: float) -> str:
        return str(int((now - offset_seconds) * 1000))

    def _add_folder(fid: str, name: str, parent_id: str = "", age_s: float = 3600) -> str:
        ts = _ms(age_s)
        meta = json.dumps(
            {
                "createdTime": ts,
                "lastModified": ts,
                "parent": parent_id,
                "pinned": False,
                "type": "CollectionType",
                "visibleName": name,
            }
        ).encode("utf-8")
        mh, msize = _put_blob(meta)
        doc_hash = hashlib.sha256(f"folder:{fid}:{mh}".encode()).hexdigest()
        demo_db.upsert_document(
            {
                "id": fid,
                "visible_name": name,
                "type": "CollectionType",
                "parent_id": parent_id,
                "last_modified": ts,
                "last_opened": "",
                "last_opened_page": 0,
                "pinned": False,
                "deleted": False,
                "file_type": "notebook",
                "page_count": 0,
                "doc_hash": doc_hash,
            }
        )
        demo_db.set_document_files(doc_hash, [{"file_id": f"{fid}.metadata", "blob_hash": mh, "file_type": "metadata", "size": msize}])
        snapshot_docs.append((fid, doc_hash))
        return fid

    def _add_notebook(
        doc_id: str,
        title: str,
        pages_rm: list[bytes],
        parent_id: str = "",
        age_s: float = 1200,
        opened_age_s: float | None = None,
        last_opened_page: int = 0,
        pinned: bool = False,
        tags: list[str] | None = None,
    ) -> str:
        ts = _ms(age_s)
        opened_ts = _ms(opened_age_s) if opened_age_s is not None else ts
        files: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        cpages: list[dict[str, Any]] = []

        for idx, rm_bytes in enumerate(pages_rm):
            pid = f"{doc_id}-p{idx + 1}"
            rm_hash, rm_size = _put_blob(rm_bytes)
            files.append({"file_id": f"{doc_id}/{pid}.rm", "blob_hash": rm_hash, "file_type": "rm", "size": rm_size})
            pages.append({"page_idx": idx, "page_id": pid, "deleted": False, "redir": -1})
            cpages.append({"id": pid, "idx": {"timestamp": "1:1", "value": page_order_key(idx)}})

        content_bytes = json.dumps({"fileType": "notebook", "pageCount": len(pages), "cPages": {"pages": cpages}}).encode("utf-8")
        ch, csize = _put_blob(content_bytes)
        files.append({"file_id": f"{doc_id}.content", "blob_hash": ch, "file_type": "content", "size": csize})

        meta_bytes = json.dumps(
            {
                "createdTime": ts,
                "lastModified": ts,
                "lastOpened": opened_ts,
                "lastOpenedPage": last_opened_page,
                "parent": parent_id,
                "pinned": pinned,
                "type": "DocumentType",
                "visibleName": title,
            }
        ).encode("utf-8")
        mh, msize = _put_blob(meta_bytes)
        files.append({"file_id": f"{doc_id}.metadata", "blob_hash": mh, "file_type": "metadata", "size": msize})

        doc_hash = hashlib.sha256(
            ("|".join(f"{f['file_id']}:{f['blob_hash']}" for f in files)).encode("utf-8")
        ).hexdigest()

        demo_db.upsert_document(
            {
                "id": doc_id,
                "visible_name": title,
                "type": "DocumentType",
                "parent_id": parent_id,
                "last_modified": ts,
                "last_opened": opened_ts,
                "last_opened_page": last_opened_page,
                "pinned": pinned,
                "deleted": False,
                "file_type": "notebook",
                "page_count": len(pages),
                "doc_hash": doc_hash,
            }
        )
        demo_db.set_document_files(doc_hash, files)
        demo_db.set_document_pages(doc_hash, pages)
        if tags:
            demo_db.set_document_tags(doc_id, [{"tag": t, "page_id": "", "timestamp": int(now)} for t in tags])
        indexer.index_document(doc_id, doc_hash)
        snapshot_docs.append((doc_id, doc_hash))
        return doc_id

    def _add_pdf_or_epub(
        doc_id: str,
        title: str,
        pdf_bytes: bytes,
        page_count: int,
        file_type: str = "pdf",
        parent_id: str = "",
        age_s: float = 3600,
        opened_age_s: float | None = None,
        last_opened_page: int = 0,
        pinned: bool = False,
        tags: list[str] | None = None,
        page_overlays: dict[int, bytes] | None = None,
        view_prefs: dict[str, Any] | None = None,
    ) -> str:
        ts = _ms(age_s)
        opened_ts = _ms(opened_age_s) if opened_age_s is not None else ""
        files: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        cpages: list[dict[str, Any]] = []

        pdf_hash, pdf_size = _put_blob(pdf_bytes)
        files.append({"file_id": f"{doc_id}.pdf", "blob_hash": pdf_hash, "file_type": "pdf", "size": pdf_size})

        overlays = page_overlays or {}
        for idx in range(page_count):
            pid = f"{doc_id}-p{idx + 1}"
            pages.append({"page_idx": idx, "page_id": pid, "deleted": False, "redir": idx})
            cpages.append(
                {
                    "id": pid,
                    "idx": {"timestamp": "1:1", "value": page_order_key(idx)},
                    "redir": {"timestamp": "1:1", "value": idx},
                }
            )
            if idx in overlays:
                rm_hash, rm_size = _put_blob(overlays[idx])
                files.append({"file_id": f"{doc_id}/{pid}.rm", "blob_hash": rm_hash, "file_type": "rm", "size": rm_size})

        content_bytes = json.dumps({"fileType": file_type, "pageCount": page_count, "cPages": {"pages": cpages}}).encode("utf-8")
        ch, csize = _put_blob(content_bytes)
        files.append({"file_id": f"{doc_id}.content", "blob_hash": ch, "file_type": "content", "size": csize})

        meta_bytes = json.dumps(
            {
                "createdTime": ts,
                "lastModified": ts,
                "lastOpened": opened_ts,
                "lastOpenedPage": last_opened_page,
                "parent": parent_id,
                "pinned": pinned,
                "type": "DocumentType",
                "visibleName": title,
            }
        ).encode("utf-8")
        mh, msize = _put_blob(meta_bytes)
        files.append({"file_id": f"{doc_id}.metadata", "blob_hash": mh, "file_type": "metadata", "size": msize})

        doc_hash = hashlib.sha256(
            ("|".join(f"{f['file_id']}:{f['blob_hash']}" for f in files)).encode("utf-8")
        ).hexdigest()

        demo_db.upsert_document(
            {
                "id": doc_id,
                "visible_name": title,
                "type": "DocumentType",
                "parent_id": parent_id,
                "last_modified": ts,
                "last_opened": opened_ts,
                "last_opened_page": last_opened_page,
                "pinned": pinned,
                "deleted": False,
                "file_type": file_type,
                "page_count": page_count,
                "doc_hash": doc_hash,
            }
        )
        demo_db.set_document_files(doc_hash, files)
        demo_db.set_document_pages(doc_hash, pages)
        if tags:
            demo_db.set_document_tags(doc_id, [{"tag": t, "page_id": "", "timestamp": int(now)} for t in tags])
        if view_prefs:
            demo_db.set_view_prefs(doc_id, **view_prefs)
        indexer.index_document(doc_id, doc_hash)
        snapshot_docs.append((doc_id, doc_hash))
        return doc_id

    # -----------------------------------------------------------------------
    # 1. Folders
    # -----------------------------------------------------------------------
    f_books = _add_folder("demo-folder-books", "Books", age_s=86400 * 5)
    f_work = _add_folder("demo-folder-work", "Work", age_s=86400 * 4)
    f_arch = _add_folder("demo-folder-arch", "Architecture", parent_id=f_work, age_s=86400 * 3)
    f_journal = _add_folder("demo-folder-journal", "Journal", age_s=86400 * 3)
    f_news = _add_folder("demo-folder-news", "Daily News", age_s=3600 * 4)
    f_sketches = _add_folder("demo-folder-sketches", "Sketches", age_s=86400 * 2)
    f_todoist = _add_folder("demo-folder-todoist", "Todoist", age_s=3600 * 2)

    # -----------------------------------------------------------------------
    # 2. Root Quick-Access Notebooks
    # -----------------------------------------------------------------------
    tasks_nb_page = _build_rm_page(
        text=(
            "Tasks - 10 open - page 1/1\n\n"
            "Q4 Product Roadmap\n"
            "[ ] Finalize dark-mode SVG contrast calibration\n"
            "[ ] Publish API changelog for v1.4 release\n\n"
            "Design Review — Nov 28\n"
            "[ ] Update sidebar spacing on narrow viewports\n"
            "[ ] Test infinite-scroll tall pages on Paper Pro\n\n"
            "Quick sheets\n"
            "[ ] Pick up fine nibs for Marker Plus\n"
            "[ ] Share studio floorplan with Sam\n\n"
            "Todoist · Home Projects\n"
            "[ ] Sand and oil oak desk shelf\n"
            "[ ] Replace kitchen pendant dimmer\n\n"
            "Google Tasks · Work\n"
            "[ ] Prepare Q1 architecture demo deck\n\n"
            "Notion · Sprint Backlog\n"
            "[ ] Benchmark FTS5 query latency on 500 docs"
        )
    )
    tasks_nb_id = _add_notebook(
        "demo-nb-tasks",
        "Tasks",
        [tasks_nb_page],
        parent_id="",
        age_s=180,
        opened_age_s=240,
        pinned=True,
        tags=["tasks", "pinned"],
    )
    demo_db.set_state(TASKS_NOTEBOOK_STATE_KEY, tasks_nb_id)

    quick_p1 = _build_rm_page(
        text=(
            "Quick Notes — Week 48\n\n"
            "Ideas from morning walk:\n"
            "• Keep daily reading finite: one chapter before checking messages.\n"
            "• Try 2-page spread with cover-alone enabled for Morning Chronicle.\n\n"
            "Action items:\n"
            "* Pick up fine nibs for Marker Plus\n"
            "* Share studio floorplan with Sam"
        ),
        strokes=[
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, [(-460, 1180), (460, 1180)]),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.0, _rect_stroke(-420, 1260, 260, 150)),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.0, _rect_stroke(-60, 1260, 260, 150)),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.0, _rect_stroke(290, 1260, 190, 150)),
            *_arrow_strokes(-160, 1335, -60, 1335, si.PenColor.RED),
            *_arrow_strokes(200, 1335, 290, 1335, si.PenColor.RED),
        ],
    )
    # Page 2: Tall infinite-scroll page (extends past y=2160 to showcase tall notebook scrolling!)
    quick_p2 = _build_rm_page(
        text=(
            "Long-Form Brainstorm (Infinite Scroll Page)\n\n"
            "Section 1 — Morning Capture\n"
            "• Keep notes lightweight and searchable via local FTS5.\n"
            "• Export highlights as clean Markdown every Sunday.\n\n"
            "Scroll down to see the continued sketch below the standard page fold."
        ),
        strokes=[
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, [(-480, 960), (480, 960)]),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.2, _rect_stroke(-420, 1080, 840, 280)),
            (si.PenColor.GREEN, si.Pen.HIGHLIGHTER_2, 18.0, [(-360, 1210), (220, 1210)]),
            # Below standard 2160 page fold
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.6, [(-480, 2240), (480, 2240)]),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.4, _circle_stroke(-220, 2560, 140)),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.4, _circle_stroke(220, 2560, 140)),
            *_arrow_strokes(-80, 2560, 80, 2560, si.PenColor.RED),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.2, _rect_stroke(-360, 2840, 720, 240)),
        ],
    )
    nb_quick = _add_notebook(
        "demo-nb-quick-sheets",
        "Quick sheets",
        [quick_p1, quick_p2],
        parent_id="",
        age_s=540,
        opened_age_s=600,
        tags=["notes", "ideas"],
    )

    weekly_p1 = _build_rm_page(
        text=(
            "Weekly Plan — Nov 30 to Dec 6\n\n"
            "Top Priorities\n"
            "1. Ship Demo Mode & review onboarding polish\n"
            "2. Finish reading The Craft of Paper & Ink\n"
            "3. Long trail run on Saturday morning\n\n"
            "Schedule Notes\n"
            "Mon — Design critique + roadmap sync\n"
            "Wed — Architecture deep dive\n"
            "Fri — Weekly review & highlight export"
        ),
        strokes=[
            (si.PenColor.YELLOW, si.Pen.HIGHLIGHTER_2, 18.0, [(-480, 320), (140, 320)]),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.2, [(-480, 1420), (480, 1420)]),
        ],
    )
    _add_notebook(
        "demo-nb-weekly-plan",
        "Weekly Plan",
        [weekly_p1],
        parent_id="",
        age_s=1800,
        opened_age_s=2100,
        pinned=True,
        tags=["planning", "weekly"],
    )

    # -----------------------------------------------------------------------
    # 3. Books (EPUBs in Books/ folder — Continue Reading + TOC + Highlights!)
    # -----------------------------------------------------------------------
    book1_pdf, book1_pages = _build_book_pdf(
        title="The Craft of Paper & Ink",
        subtitle="Notes on tactile surfaces, calm reading, and enduring tools",
        author="Eleanor Vance",
        cover_bg=(0.08, 0.21, 0.19),
        accent=(0.86, 0.74, 0.48),
        text_color=(0.96, 0.94, 0.89),
        chapters=[
            (
                "Why Tactile Pages Matter",
                [
                    (
                        "Every tool shapes the rhythm of thought. When we read on matte paper or an e-ink surface, "
                        "reflected ambient light replaces the glare of backlit glass. Eyes relax, posture settles, "
                        "and the mind shifts from scanning to lingering.\n\n"
                        "Good tools disappear at the moment of focus. A fountain pen that flows without skipping, "
                        "a notebook that opens flat on a wooden table, a page whose margins invite a quiet question "
                        "in pencil — each removes friction between observation and memory."
                    ),
                    (
                        "Consider how often you return to a book you annotated by hand. Those brief lines in the "
                        "margin act as coordinates back to who you were when you first encountered an idea.\n\n"
                        "Spatial memory is deeply physical: we recall not just the sentence, but whether it sat "
                        "high on the right-hand page near the close of a chapter."
                    ),
                ],
            ),
            (
                "The Architecture of Margins",
                [
                    (
                        "Generous margins are not wasted space; they are the breathing room that makes dense prose "
                        "legible and invites dialogue. Renaissance printers left nearly half the leaf blank so "
                        "scholars could write commentary beside the text.\n\n"
                        "In digital reading, restoring thoughtful proportion transforms a cramped screen into a "
                        "calm room for thought."
                    ),
                    (
                        "When choosing a highlight, restraint rewards the future reader. Highlighting a single clear "
                        "sentence preserves its gravity; painting whole paragraphs turns gold back into noise.\n\n"
                        "At the end of a week, exporting ten sharp quotations builds a personal commonplace book "
                        "that compounds in value over years."
                    ),
                ],
            ),
            (
                "Light, Contrast & Quiet Rooms",
                [
                    (
                        "Perceptual contrast is more subtle than raw black on white. Warm off-white paper in daylight "
                        "and soft charcoal surfaces at night protect dark-adapted vision without flattening tonal "
                        "hierarchy.\n\n"
                        "Designers working in OKLCH colour spaces can preserve ink hue and legibility across both "
                        "day and night palettes, keeping blue annotations blue and yellow highlights luminous."
                    ),
                ],
            ),
        ],
        edition_label="ESSAY COLLECTION · EPUB",
    )
    book1_overlays = {
        2: _build_rm_page(
            highlights=[
                (
                    "Good tools disappear at the moment of focus.",
                    si.PenColor.YELLOW,
                    [(-420, 420, 740, 46)],
                ),
            ]
        ),
        4: _build_rm_page(
            highlights=[
                (
                    "Generous margins are not wasted space; they are the breathing room that makes dense prose legible and invites dialogue.",
                    si.PenColor.YELLOW,
                    [(-420, 320, 820, 46), (-420, 372, 640, 46)],
                ),
            ],
            strokes=[
                (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.2, [(440, 310), (440, 420)]),
            ],
        ),
        5: _build_rm_page(
            highlights=[
                (
                    "Highlighting a single clear sentence preserves its gravity; painting whole paragraphs turns gold back into noise.",
                    si.PenColor.BLUE,
                    [(-420, 290, 800, 46)],
                ),
            ]
        ),
    }
    _add_pdf_or_epub(
        "demo-epub-paper-ink",
        "The Craft of Paper & Ink",
        book1_pdf,
        book1_pages,
        file_type="epub",
        parent_id=f_books,
        age_s=3600 * 5,
        opened_age_s=900,
        last_opened_page=4,
        pinned=True,
        tags=["reading", "design", "paper"],
        page_overlays=book1_overlays,
        view_prefs={"bookmarks": [2, 4], "cover_alone": True},
    )

    book2_pdf, book2_pages = _build_book_pdf(
        title="Calm Systems",
        subtitle="Designing software that respects attention and endures",
        author="Marcus Lindqvist",
        cover_bg=(0.56, 0.23, 0.17),
        accent=(0.95, 0.87, 0.74),
        text_color=(0.98, 0.96, 0.92),
        chapters=[
            (
                "Attention as a Finite Resource",
                [
                    (
                        "Software that demands constant attention is rarely the software we trust with our best work. "
                        "Calm systems inform without interrupting, keep state predictable, and stay fast even on "
                        "modest hardware.\n\n"
                        "A quiet interface places the user's own artifacts — their books, sketches, and notes — at "
                        "the center, keeping chrome to a whisper."
                    ),
                ],
            ),
            (
                "Local-First Durability",
                [
                    (
                        "When your notes live in open local formats backed by content-addressed storage, you never "
                        "fear losing a decade of thinking to a service shutdown.\n\n"
                        "Sync becomes a convenience layer rather than a lock-in mechanism: everything stays readable, "
                        "searchable, and exportable offline."
                    ),
                    (
                        "Fast local search changes how you write. Knowing any phrase or tag can be recalled in under "
                        "twenty milliseconds frees you from over-organizing folders before an idea is even finished."
                    ),
                ],
            ),
            (
                "Small Sharp Tools",
                [
                    (
                        "Prefer small, composable primitives over sprawling monoliths. A single clean bridge between "
                        "handwritten notes and your task list eliminates hours of manual retyping every month."
                    ),
                ],
            ),
        ],
        edition_label="MONOGRAPH · EPUB",
    )
    book2_overlays = {
        2: _build_rm_page(
            highlights=[
                (
                    "Calm systems inform without interrupting, keep state predictable, and stay fast even on modest hardware.",
                    si.PenColor.YELLOW,
                    [(-420, 340, 810, 46)],
                ),
            ]
        ),
        3: _build_rm_page(
            highlights=[
                (
                    "Sync becomes a convenience layer rather than a lock-in mechanism: everything stays readable, searchable, and exportable offline.",
                    si.PenColor.GREEN,
                    [(-420, 440, 820, 46)],
                ),
            ]
        ),
    }
    _add_pdf_or_epub(
        "demo-epub-calm-systems",
        "Calm Systems",
        book2_pdf,
        book2_pages,
        file_type="epub",
        parent_id=f_books,
        age_s=3600 * 14,
        opened_age_s=3600 * 2,
        last_opened_page=3,
        tags=["reading", "architecture"],
        page_overlays=book2_overlays,
    )

    book3_pdf, book3_pages = _build_book_pdf(
        title="Field Notes on Typography",
        subtitle="Proportions, grids, and letterforms observed in the wild",
        author="Clara Moreau",
        cover_bg=(0.11, 0.16, 0.28),
        accent=(0.82, 0.86, 0.94),
        text_color=(0.96, 0.97, 0.99),
        chapters=[
            (
                "Proportions of the Printed Page",
                [
                    (
                        "From railway timetables to pocket field guides, great typography solves practical reading "
                        "problems before it calls attention to itself. Hierarchy should feel effortless.\n\n"
                        "Pairing a crisp geometric display face with tabular monospace figures gives lists, counts, "
                        "and timestamps unmistakable rhythm."
                    ),
                ],
            ),
            (
                "Grids & Hairline Rules",
                [
                    (
                        "A one-pixel hairline rule defines space without adding visual weight. When every element "
                        "aligns to a consistent column edge, the eye glides across dense dashboards with calm "
                        "precision."
                    ),
                ],
            ),
            (
                "Optical Balance",
                [
                    (
                        "Mathematical centering often looks slightly low to the human eye. Good craft trusts both "
                        "measurement and direct visual inspection."
                    ),
                ],
            ),
        ],
        edition_label="FIELD GUIDE · EPUB",
    )
    book3_overlays = {
        2: _build_rm_page(
            highlights=[
                (
                    "Great typography solves practical reading problems before it calls attention to itself.",
                    si.PenColor.PINK,
                    [(-420, 300, 760, 46)],
                ),
            ]
        ),
    }
    _add_pdf_or_epub(
        "demo-epub-typography",
        "Field Notes on Typography",
        book3_pdf,
        book3_pages,
        file_type="epub",
        parent_id=f_books,
        age_s=86400 * 2,
        opened_age_s=3600 * 8,
        last_opened_page=2,
        tags=["typography", "design", "reading"],
        page_overlays=book3_overlays,
    )

    book4_pdf, book4_pages = _build_book_pdf(
        title="The Quiet Workshop",
        subtitle="Hand tools, timber joinery, and patient craft",
        author="Arthur Pendelton",
        cover_bg=(0.16, 0.16, 0.17),
        accent=(0.89, 0.65, 0.32),
        text_color=(0.95, 0.93, 0.90),
        chapters=[
            (
                "Sharpening Before Cutting",
                [
                    (
                        "Ten quiet minutes at the sharpening stone saves an hour of fighting dull steel. Every craft "
                        "rewards preparation that looks invisible in the finished piece."
                    ),
                ],
            ),
            (
                "Reading the Grain",
                [
                    (
                        "Timber remembers how the tree grew. Plane with the grain and shavings lift like silk; "
                        "work against it and the surface tears."
                    ),
                ],
            ),
        ],
        edition_label="CRAFT SERIES · EPUB",
    )
    _add_pdf_or_epub(
        "demo-epub-workshop",
        "The Quiet Workshop",
        book4_pdf,
        book4_pages,
        file_type="epub",
        parent_id=f_books,
        age_s=86400 * 4,
        opened_age_s=None,
        last_opened_page=0,
        tags=["craft", "reading"],
    )

    # -----------------------------------------------------------------------
    # 4. Daily News & Puzzles (PDFs in Daily News/ folder)
    # -----------------------------------------------------------------------
    news_pdf, news_pages = _build_newspaper_pdf()
    news_overlays = {
        2: _build_rm_page(
            highlights=[
                (
                    "Because identical files share a single hash, version history costs almost nothing and corrupt transfers are caught immediately.",
                    si.PenColor.YELLOW,
                    [(-420, 360, 780, 44)],
                ),
            ]
        ),
    }
    _add_pdf_or_epub(
        "demo-pdf-morning-chronicle",
        "Morning Chronicle — 30 Nov",
        news_pdf,
        news_pages,
        file_type="pdf",
        parent_id=f_news,
        age_s=3600 * 3,
        opened_age_s=450,
        last_opened_page=2,
        tags=["news", "daily"],
        page_overlays=news_overlays,
        view_prefs={"two_page": True, "cover_alone": True},
    )

    puzzles_pdf, puzzles_pages = _build_puzzles_pdf()
    # Add a couple handwritten blue ink marks on Sudoku page
    puzzles_overlays = {
        0: _build_rm_page(
            strokes=[
                # Handwritten checkmark near top right
                (si.PenColor.BLUE, si.Pen.FINELINER_2, 3.0, [(320, 180), (355, 220), (425, 140)]),
            ]
        )
    }
    _add_pdf_or_epub(
        "demo-pdf-weekend-puzzles",
        "Weekend Sudoku & Crossword",
        puzzles_pdf,
        puzzles_pages,
        file_type="pdf",
        parent_id=f_news,
        age_s=3600 * 6,
        opened_age_s=3600 * 5,
        last_opened_page=0,
        tags=["puzzles", "sudoku"],
        page_overlays=puzzles_overlays,
    )

    # -----------------------------------------------------------------------
    # 5. Work & Architecture (Notebooks + Technical PDF)
    # -----------------------------------------------------------------------
    roadmap_p1 = _build_rm_page(
        text=(
            "Q4 Product Roadmap\n\n"
            "Milestones\n"
            "• Perceptual OKLCH dark mode SVG renderer (shipped)\n"
            "• Two-way External Task Sync: Todoist, Google Tasks, Notion (shipped)\n"
            "• Infinite-scroll tall notebook page rendering (shipped)\n"
            "• Reversible Demo Mode for clean screenshots & walkthroughs\n\n"
            "Open Action Items\n"
            "* Finalize dark-mode SVG contrast calibration\n"
            "* Publish API changelog for v1.4 release"
        ),
        strokes=[
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, [(-480, 1340), (480, 1340)]),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, _circle_stroke(-360, 1340, 20)),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, _circle_stroke(-80, 1340, 20)),
            (si.PenColor.RED, si.Pen.FINELINER_2, 2.8, _circle_stroke(220, 1340, 24)),
        ],
    )
    roadmap_p2 = _build_rm_page(
        text=(
            "Release Checklist — v1.4\n\n"
            "• Verify Docker Compose build on ARM64 & x86_64\n"
            "• Run full pytest suite and frontend smoke checks\n"
            "• Confirm MCP server tools respond under streamable HTTP\n"
            "• Capture updated Light & Dark mode screenshots in Demo Mode"
        ),
    )
    nb_roadmap = _add_notebook(
        "demo-nb-q4-roadmap",
        "Q4 Product Roadmap",
        [roadmap_p1, roadmap_p2],
        parent_id=f_work,
        age_s=3600 * 7,
        opened_age_s=3600 * 3,
        tags=["work", "roadmap"],
    )

    design_p1 = _build_rm_page(
        text=(
            "Design Review — Nov 28\n\n"
            "Attendees: Maya, Sam, Alex\n\n"
            "Key Feedback\n"
            "• Hairline column rules read super cleanly in both Dark and Paper modes.\n"
            "• Cover-alone 2-page spread feels natural for magazines and books.\n"
            "• Make Demo Mode 100% isolated so real data is never touched.\n\n"
            "Follow-ups\n"
            "* Update sidebar spacing on narrow viewports\n"
            "* Test infinite-scroll tall pages on Paper Pro"
        ),
    )
    nb_design = _add_notebook(
        "demo-nb-design-review",
        "Design Review — Nov 28",
        [design_p1],
        parent_id=f_work,
        age_s=3600 * 18,
        opened_age_s=3600 * 12,
        tags=["design", "meeting"],
    )

    spec_pdf, spec_pages = _build_book_pdf(
        title="Sync Protocol Spec v2",
        subtitle="Content-addressed snapshots, delta detection, and local FTS5 indexing",
        author="Engineering Architecture Group",
        cover_bg=(0.12, 0.14, 0.18),
        accent=(0.38, 0.72, 0.94),
        text_color=(0.95, 0.97, 0.99),
        chapters=[
            (
                "Root Hash & Generation Model",
                [
                    (
                        "Each synchronization cycle fetches the current root hash and monotonic generation number. "
                        "When the root hash matches the last stored snapshot, the sync completes in a single lightweight "
                        "round trip with zero blob downloads.\n\n"
                        "When a change occurs, only modified document schemas and unseen SHA-256 blobs are transferred "
                        "concurrently and verified before committing to SQLite."
                    ),
                ],
            ),
            (
                "Vector Rendering Pipeline",
                [
                    (
                        "Native .rm v6 binary files are parsed into scene trees of typed text, strokes, highlights, "
                        "and pasted images. Stroke paths are projected to SVG using calibrated OKLCH dark-mode color "
                        "tables so every pen hue remains distinct on dark backgrounds.\n\n"
                        "Pages extending beyond the standard 2160px height automatically expand their SVG viewBox to "
                        "preserve infinite-scroll notes without clipping."
                    ),
                ],
            ),
        ],
        edition_label="TECHNICAL SPEC · PDF",
    )
    spec_overlays = {
        2: _build_rm_page(
            highlights=[
                (
                    "When the root hash matches the last stored snapshot, the sync completes in a single lightweight round trip with zero blob downloads.",
                    si.PenColor.BLUE,
                    [(-420, 320, 810, 46)],
                ),
            ]
        ),
        3: _build_rm_page(
            highlights=[
                (
                    "Pages extending beyond the standard 2160px height automatically expand their SVG viewBox to preserve infinite-scroll notes without clipping.",
                    si.PenColor.YELLOW,
                    [(-420, 440, 820, 46)],
                ),
            ],
            strokes=[
                (si.PenColor.RED, si.Pen.FINELINER_2, 2.4, [(455, 430), (455, 515)]),
            ],
        ),
    }
    _add_pdf_or_epub(
        "demo-pdf-sync-spec",
        "Sync Protocol Spec v2",
        spec_pdf,
        spec_pages,
        file_type="pdf",
        parent_id=f_arch,
        age_s=86400,
        opened_age_s=3600 * 6,
        last_opened_page=2,
        tags=["architecture", "spec"],
        page_overlays=spec_overlays,
        view_prefs={"bookmarks": [2]},
    )

    # -----------------------------------------------------------------------
    # 6. Journal & Sketches & Todoist Notebooks
    # -----------------------------------------------------------------------
    journal_p1 = _build_rm_page(
        text=(
            "November Reflections\n\n"
            "What worked well this month:\n"
            "• Reading 25 minutes every evening on e-ink instead of scrolling.\n"
            "• Keeping a single consolidated Tasks notebook for morning triage.\n"
            "• Sketching architecture diagrams by hand before opening an editor.\n\n"
            "Small adjustments for December:\n"
            "• Review Highlights every Sunday and archive finished books.\n"
            "• Keep daily notes concise — one page per topic."
        ),
    )
    _add_notebook(
        "demo-nb-nov-reflections",
        "November Reflections",
        [journal_p1],
        parent_id=f_journal,
        age_s=86400 * 2,
        tags=["journal", "monthly"],
    )

    floorplan_page = _build_rm_page(
        text="Studio Floorplan — North Light Layout",
        strokes=[
            # Outer room walls
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 3.6, _rect_stroke(-540, 420, 1080, 960)),
            # Desk along north window
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.2, _rect_stroke(-460, 480, 620, 180)),
            # Bookshelf on east wall
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.2, _rect_stroke(390, 520, 120, 620)),
            # Reading chair & side table
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.4, _circle_stroke(-310, 1120, 115)),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.0, _circle_stroke(-130, 1140, 48)),
            # Rug outline
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.8, _rect_stroke(-450, 920, 640, 380)),
            # Dimension callout
            *_arrow_strokes(-540, 1460, 540, 1460, si.PenColor.RED),
        ],
    )
    _add_notebook(
        "demo-nb-studio-floorplan",
        "Studio Floorplan",
        [floorplan_page],
        parent_id=f_sketches,
        age_s=86400 * 3,
        tags=["sketch", "studio"],
    )

    wireframe_page = _build_rm_page(
        text="Column Rules — Layout Sketch",
        strokes=[
            # Outer browser viewport
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.6, _rect_stroke(-620, 440, 1240, 900)),
            # Top nav bar
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 2.0, [(-620, 540), (620, 540)]),
            # 3 columns
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 1.8, [(120, 540), (120, 1340)]),
            (si.PenColor.BLACK, si.Pen.FINELINER_2, 1.8, [(370, 540), (370, 1340)]),
            # Accent CTA box
            (si.PenColor.RED, si.Pen.FINELINER_2, 2.8, _rect_stroke(470, 466, 126, 48)),
            # Book cover grid squares
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.0, _rect_stroke(-560, 620, 180, 240)),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.0, _rect_stroke(-340, 620, 180, 240)),
            (si.PenColor.BLUE, si.Pen.FINELINER_2, 2.0, _rect_stroke(-120, 620, 180, 240)),
            # Ruled lines in right rails
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.6, [(150, 660), (340, 660)]),
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.6, [(150, 730), (340, 730)]),
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.6, [(150, 800), (340, 800)]),
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.6, [(400, 660), (590, 660)]),
            (si.PenColor.GRAY, si.Pen.FINELINER_2, 1.6, [(400, 730), (590, 730)]),
        ],
    )
    _add_notebook(
        "demo-nb-wireframes",
        "Wireframe Explorations",
        [wireframe_page],
        parent_id=f_sketches,
        age_s=86400 * 2,
        tags=["sketch", "design"],
    )

    todoist_home_page = _build_rm_page(
        text=(
            "Home Projects - 2 open - page 1/1\n\n"
            "[ ] Sand and oil oak desk shelf\n"
            "[ ] Replace kitchen pendant dimmer"
        )
    )
    _add_notebook(
        "demo-nb-todoist-home",
        "Home Projects",
        [todoist_home_page],
        parent_id=f_todoist,
        age_s=3600 * 2,
        tags=["todoist", "tasks"],
    )

    # -----------------------------------------------------------------------
    # 7. Tasks (Open + Completed, across Notebooks, Captured & External Providers)
    # -----------------------------------------------------------------------
    demo_tasks: list[dict[str, Any]] = [
        {
            "id": "demo-task-1",
            "doc_id": nb_roadmap,
            "page_idx": 0,
            "raw_text": "* Finalize dark-mode SVG contrast calibration",
            "clean_text": "Finalize dark-mode SVG contrast calibration",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-1",
            "created_at": now - 3600 * 12,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-2",
            "doc_id": nb_roadmap,
            "page_idx": 0,
            "raw_text": "* Publish API changelog for v1.4 release",
            "clean_text": "Publish API changelog for v1.4 release",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-2",
            "created_at": now - 3600 * 10,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-3",
            "doc_id": nb_design,
            "page_idx": 0,
            "raw_text": "* Update sidebar spacing on narrow viewports",
            "clean_text": "Update sidebar spacing on narrow viewports",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-3",
            "created_at": now - 3600 * 9,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-4",
            "doc_id": nb_design,
            "page_idx": 0,
            "raw_text": "* Test infinite-scroll tall pages on Paper Pro",
            "clean_text": "Test infinite-scroll tall pages on Paper Pro",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-4",
            "created_at": now - 3600 * 8,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-5",
            "doc_id": nb_quick,
            "page_idx": 0,
            "raw_text": "* Pick up fine nibs for Marker Plus",
            "clean_text": "Pick up fine nibs for Marker Plus",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-5",
            "created_at": now - 3600 * 4,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-6",
            "doc_id": nb_quick,
            "page_idx": 0,
            "raw_text": "* Share studio floorplan with Sam",
            "clean_text": "Share studio floorplan with Sam",
            "status": "open",
            "marker_type": "star",
            "fingerprint": "demo-fp-6",
            "created_at": now - 3600 * 3,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-7",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Sand and oil oak desk shelf",
            "clean_text": "Sand and oil oak desk shelf",
            "status": "open",
            "marker_type": "external",
            "fingerprint": "demo-fp-7",
            "created_at": now - 3600 * 6,
            "external_provider": "todoist",
            "external_list_id": "demo-todoist-home",
            "external_list_name": "Home Projects",
            "external_id": "demo-ext-1",
            "external_synced_at": now - 120,
            "sync_source": "external",
        },
        {
            "id": "demo-task-8",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Replace kitchen pendant dimmer",
            "clean_text": "Replace kitchen pendant dimmer",
            "status": "open",
            "marker_type": "external",
            "fingerprint": "demo-fp-8",
            "created_at": now - 3600 * 5,
            "external_provider": "todoist",
            "external_list_id": "demo-todoist-home",
            "external_list_name": "Home Projects",
            "external_id": "demo-ext-2",
            "external_synced_at": now - 120,
            "sync_source": "external",
        },
        {
            "id": "demo-task-9",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Prepare Q1 architecture demo deck",
            "clean_text": "Prepare Q1 architecture demo deck",
            "status": "open",
            "marker_type": "external",
            "fingerprint": "demo-fp-9",
            "created_at": now - 3600 * 2,
            "external_provider": "google_tasks",
            "external_list_id": "demo-gtasks-work",
            "external_list_name": "Work",
            "external_id": "demo-ext-3",
            "external_synced_at": now - 120,
            "sync_source": "external",
        },
        {
            "id": "demo-task-10",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Benchmark FTS5 query latency on 500 docs",
            "clean_text": "Benchmark FTS5 query latency on 500 docs",
            "status": "open",
            "marker_type": "external",
            "fingerprint": "demo-fp-10",
            "created_at": now - 3600,
            "external_provider": "notion",
            "external_list_id": "demo-notion-sprint",
            "external_list_name": "Sprint Backlog",
            "external_id": "demo-ext-4",
            "external_synced_at": now - 120,
            "sync_source": "external",
        },
        # Completed tasks
        {
            "id": "demo-task-11",
            "doc_id": nb_roadmap,
            "page_idx": 0,
            "raw_text": "* Calibrate Paper Pro palette in OKLCH",
            "clean_text": "Calibrate Paper Pro palette in OKLCH",
            "status": "completed",
            "marker_type": "star",
            "fingerprint": "demo-fp-11",
            "created_at": now - 86400 * 2,
            "completed_at": now - 86400,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-12",
            "doc_id": nb_design,
            "page_idx": 0,
            "raw_text": "* Verify cover-alone default on 2-page spread",
            "clean_text": "Verify cover-alone default on 2-page spread",
            "status": "completed",
            "marker_type": "star",
            "fingerprint": "demo-fp-12",
            "created_at": now - 86400,
            "completed_at": now - 3600 * 6,
            "sync_source": "remarkable",
        },
        {
            "id": "demo-task-13",
            "doc_id": "",
            "page_idx": 0,
            "raw_text": "Order archival linen bookmark ribbons",
            "clean_text": "Order archival linen bookmark ribbons",
            "status": "completed",
            "marker_type": "external",
            "fingerprint": "demo-fp-13",
            "created_at": now - 86400 * 3,
            "completed_at": now - 3600 * 20,
            "external_provider": "todoist",
            "external_list_id": "demo-todoist-home",
            "external_list_name": "Home Projects",
            "external_id": "demo-ext-5",
            "external_synced_at": now - 3600 * 20,
            "sync_source": "external",
        },
    ]
    for task in demo_tasks:
        demo_db.upsert_task(task)

    # -----------------------------------------------------------------------
    # 8. Snapshot & Sync State
    # -----------------------------------------------------------------------
    root_hash = hashlib.sha256(
        ("|".join(f"{did}:{dh}" for did, dh in snapshot_docs)).encode("utf-8")
    ).hexdigest()
    demo_db.record_snapshot(root_hash=root_hash, generation=42, schema_version="4", doc_entries=snapshot_docs)
    demo_db.set_state("sync_status", "idle")
    demo_db.set_state("last_sync_time", str(now - 90))
    demo_db.set_state("last_generation", "42")
    demo_db.set_state("last_root_hash", root_hash)
    demo_db.set_state("sync_error", "")

    all_docs = demo_db.list_documents(include_deleted=False)
    folders = sum(1 for d in all_docs if d.get("type") == "CollectionType")
    docs = [d for d in all_docs if d.get("type") != "CollectionType"]
    return {
        "folders": folders,
        "documents": len(docs),
        "notebooks": sum(1 for d in docs if d.get("file_type") == "notebook"),
        "pdfs": sum(1 for d in docs if d.get("file_type") == "pdf"),
        "epubs": sum(1 for d in docs if d.get("file_type") == "epub"),
        "tasks": len(demo_tasks),
        "highlights": 9,
    }


# ---------------------------------------------------------------------------
# DemoManager: Safe, atomic, reversible workspace switcher
# ---------------------------------------------------------------------------


class DemoManager:
    """Manages switching between the real user workspace and an isolated Demo workspace."""

    def __init__(
        self,
        db: Database,
        blob_store: BlobStore,
        exporter: Exporter,
        sync_engine: SyncEngine,
        settings: Settings,
    ) -> None:
        self.db = db
        self.blob_store = blob_store
        self.exporter = exporter
        self.sync_engine = sync_engine
        self.settings = settings

        self._real_db_path: Path = Path(db.db_path)
        self._real_blobs_dir: Path = Path(blob_store.base_dir)
        self._real_cache_dir: Path = Path(exporter.cache_dir)

        self.demo_dir: Path = self.settings.data_dir / "demo"
        self.demo_db_path: Path = self.demo_dir / "library.db"
        self.demo_blobs_dir: Path = self.demo_dir / "blobs"
        self.demo_cache_dir: Path = self.demo_dir / "cache"
        self.marker_file: Path = self.demo_dir / DEMO_MARKER_FILENAME

    def is_active(self) -> bool:
        """Return True if Demo Mode is currently enabled."""
        return bool(self.sync_engine.demo_mode)

    def _marker_exists(self) -> bool:
        return self.marker_file.is_file()

    def _read_marker(self) -> dict[str, Any]:
        if not self.marker_file.is_file():
            return {}
        try:
            return json.loads(self.marker_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_marker(self, stats: dict[str, int]) -> None:
        self.demo_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled": True,
            "enabled_at": time.time(),
            "stats": stats,
        }
        self.marker_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _ensure_seeded(self, force_reset: bool = False) -> dict[str, int]:
        if force_reset and self.demo_dir.exists():
            shutil.rmtree(self.demo_dir, ignore_errors=True)

        self.demo_dir.mkdir(parents=True, exist_ok=True)
        self.demo_blobs_dir.mkdir(parents=True, exist_ok=True)
        self.demo_cache_dir.mkdir(parents=True, exist_ok=True)

        if force_reset or not self.demo_db_path.is_file():
            demo_db = Database(db_path=self.demo_db_path, settings=self.settings)
            demo_blobs = BlobStore(settings=self.settings)
            demo_blobs.base_dir = self.demo_blobs_dir
            stats = seed_demo_workspace(demo_db, demo_blobs)
            self._write_marker(stats)
            return stats

        marker = self._read_marker()
        stats = marker.get("stats") or self._compute_current_stats()
        if not self._marker_exists():
            self._write_marker(stats)
        return stats

    def _compute_current_stats(self) -> dict[str, int]:
        docs = self.db.list_documents(include_deleted=False)
        folders = sum(1 for d in docs if d.get("type") == "CollectionType")
        real_docs = [d for d in docs if d.get("type") != "CollectionType"]
        tasks = self.db.list_tasks()
        return {
            "folders": folders,
            "documents": len(real_docs),
            "notebooks": sum(1 for d in real_docs if d.get("file_type") == "notebook"),
            "pdfs": sum(1 for d in real_docs if d.get("file_type") == "pdf"),
            "epubs": sum(1 for d in real_docs if d.get("file_type") == "epub"),
            "tasks": len(tasks),
        }

    def _activate_paths(self) -> None:
        self.sync_engine.demo_mode = True
        self.db.db_path = self.demo_db_path
        self.blob_store.base_dir = self.demo_blobs_dir
        self.exporter.cache_dir = self.demo_cache_dir
        self.sync_engine._progress["is_syncing"] = False
        self.sync_engine._progress["stage"] = "demo"

    def _restore_real_paths(self) -> None:
        self.db.db_path = self._real_db_path
        self.blob_store.base_dir = self._real_blobs_dir
        self.exporter.cache_dir = self._real_cache_dir
        self.sync_engine.demo_mode = False
        self.sync_engine._progress["is_syncing"] = False
        self.sync_engine._progress["stage"] = "idle"

    def restore_if_active(self) -> bool:
        """Called synchronously during app startup to re-enter Demo Mode if active before restart."""
        if not self._marker_exists():
            return False
        self._ensure_seeded(force_reset=False)
        self._activate_paths()
        logger.info("Restored Demo Mode from %s (real library remains paused and untouched)", self.demo_dir)
        return True

    def status(self) -> dict[str, Any]:
        """Return current Demo Mode state and summary stats."""
        marker = self._read_marker() if self.is_active() else {}
        return {
            "enabled": self.is_active(),
            "enabled_at": marker.get("enabled_at") if self.is_active() else None,
            "stats": self._compute_current_stats(),
        }

    async def enable(self, reset: bool = False) -> dict[str, Any]:
        """Enable Demo Mode (or reset sample data if already enabled)."""
        async with self.sync_engine._sync_lock:
            # Pause cloud sync immediately before seeding/swapping
            self.sync_engine.demo_mode = True
            stats = self._ensure_seeded(force_reset=reset)
            self._activate_paths()
            logger.info(
                "Demo Mode %s (%d documents, %d folders, %d tasks)",
                "reset" if reset else "enabled",
                stats.get("documents", 0),
                stats.get("folders", 0),
                stats.get("tasks", 0),
            )
            return {
                "enabled": True,
                "reset": reset,
                "enabled_at": self._read_marker().get("enabled_at"),
                "stats": stats,
            }

    async def disable(self) -> dict[str, Any]:
        """Disable Demo Mode, wipe isolated demo files, and restore the real library."""
        async with self.sync_engine._sync_lock:
            self._restore_real_paths()
            if self.demo_dir.exists():
                shutil.rmtree(self.demo_dir, ignore_errors=True)
            stats = self._compute_current_stats()
            logger.info("Demo Mode disabled; restored real library (%d documents)", stats.get("documents", 0))
            return {
                "enabled": False,
                "enabled_at": None,
                "stats": stats,
            }
