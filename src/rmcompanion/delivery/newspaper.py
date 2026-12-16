"""Curated daily newspaper and RSS digest generator with Miranda-inspired broadsheet typography."""

from __future__ import annotations

import asyncio
import datetime
import html
import io
import logging
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
import pymupdf

from rmcompanion.delivery.article_extractor import extract_article_content
from rmcompanion.delivery.rss_directory import (
    POPULAR_FEEDS,
    safe_get,
    validate_public_http_url,
)

logger = logging.getLogger(__name__)

FONTS_DIR = Path(__file__).resolve().parent / "fonts"

FONT_FILES: dict[str, str] = {
    "fraktur": "UnifrakturMaguntia-Regular.ttf",
    "display": "Gloock-Regular.ttf",
    "editorial": "InstrumentSerif-Regular.ttf",
    "serif": "Newsreader-Regular.ttf",
    "serif-bold": "Newsreader-Bold.ttf",
    "serif-italic": "Newsreader-Italic.ttf",
    "condensed": "Oswald-Bold.ttf",
}

FONT_FALLBACKS: dict[str, str] = {
    "fraktur": "times-bold",
    "display": "times-bold",
    "editorial": "times-roman",
    "serif": "times-roman",
    "serif-bold": "times-bold",
    "serif-italic": "times-italic",
    "condensed": "helv",
}

# Palette tokens — pure white canvas for crispest e-ink; Ember Orange spot accent on Paper Pro
COLOR_WHITE = (1.0, 1.0, 1.0)
COLOR_INK = (29 / 255, 29 / 255, 27 / 255)  # #1d1d1b
COLOR_BLACK = (0.0, 0.0, 0.0)
COLOR_CHARCOAL = (105 / 255, 100 / 255, 95 / 255)  # #69645f
COLOR_HAIRLINE = (182 / 255, 177 / 255, 171 / 255)
COLOR_PANEL_TINT = (244 / 255, 242 / 255, 239 / 255)  # Subtle inset tint only
COLOR_ACCENT_PRO = (192 / 255, 63 / 255, 19 / 255)  # #c03f13 Ember Orange

CATEGORY_MAP = {
    "News": "World & National News",
    "Tech": "Technology & Computing",
    "Science": "Science & Space Exploration",
    "Business": "Business & Finance",
    "Culture": "Culture & Longform Essays",
    "Sports": "Sports & Competition",
}

SECTION_SHORT_TAGS = {
    "World & National News": "WORLD",
    "Technology & Computing": "TECH",
    "Science & Space Exploration": "SCIENCE",
    "Business & Finance": "FINANCE",
    "Culture & Longform Essays": "CULTURE",
    "Sports & Competition": "SPORTS",
    "General Dispatches": "DISPATCH",
}

SECTIONS_ORDER = [
    "World & National News",
    "Technology & Computing",
    "Science & Space Exploration",
    "Business & Finance",
    "Culture & Longform Essays",
    "Sports & Competition",
    "General Dispatches",
]

_FONT_OBJ_CACHE: dict[str, pymupdf.Font] = {}


def _font_path(alias: str) -> Path | None:
    filename = FONT_FILES.get(alias)
    if not filename:
        return None
    p = FONTS_DIR / filename
    return p if p.is_file() else None


def _get_font_obj(alias: str) -> pymupdf.Font:
    if alias not in _FONT_OBJ_CACHE:
        p = _font_path(alias)
        if p is not None:
            _FONT_OBJ_CACHE[alias] = pymupdf.Font(fontfile=str(p))
        else:
            _FONT_OBJ_CACHE[alias] = pymupdf.Font(FONT_FALLBACKS.get(alias, "helv"))
    return _FONT_OBJ_CACHE[alias]


def _page_fontname(alias: str) -> str:
    return f"mc_{alias}" if _font_path(alias) is not None else FONT_FALLBACKS.get(alias, "helv")


def _register_page_fonts(page: pymupdf.Page, aliases: tuple[str, ...] | None = None) -> None:
    """Embed only the requested bundled editorial fonts on a page."""
    targets = aliases if aliases is not None else tuple(FONT_FILES.keys())
    for alias in targets:
        p = _font_path(alias)
        if p is not None:
            page.insert_font(fontname=f"mc_{alias}", fontfile=str(p))


def _draw_left_arrow(
    page: pymupdf.Page,
    x: float,
    cy: float,
    size: float,
    color: tuple[float, float, float] = COLOR_INK,
    stroke: float = 1.6,
) -> None:
    """Draw a crisp vector left arrow so UI chrome never depends on font arrow glyphs."""
    page.draw_line((x, cy), (x + size, cy), width=stroke, color=color)
    head = size * 0.42
    page.draw_line((x, cy), (x + head, cy - head), width=stroke, color=color)
    page.draw_line((x, cy), (x + head, cy + head), width=stroke, color=color)


def _text_width(text: str, alias: str, fontsize: float, tracking: float = 0.0) -> float:
    font = _get_font_obj(alias)
    if not text:
        return 0.0
    if tracking == 0.0:
        return float(font.text_length(text, fontsize=fontsize))
    return sum(float(font.text_length(ch, fontsize=fontsize)) for ch in text) + tracking * max(0, len(text) - 1)


def _truncate_line(text: str, alias: str, fontsize: float, max_width: float) -> str:
    if _text_width(text, alias, fontsize) <= max_width:
        return text
    ell = "…"
    words = text.split()
    if len(words) > 1:
        while len(words) > 1 and _text_width(" ".join(words) + ell, alias, fontsize) > max_width:
            words.pop()
        candidate = " ".join(words) + ell
        if _text_width(candidate, alias, fontsize) <= max_width:
            return candidate
    s = text
    while len(s) > 1 and _text_width(s + ell, alias, fontsize) > max_width:
        s = s[:-1]
    return s.rstrip() + ell


def _wrap_lines(
    text: str,
    alias: str,
    fontsize: float,
    max_width: float,
    max_lines: int | None = None,
) -> list[str]:
    """Word-wrap text using exact glyph metrics, ellipsizing cleanly on the last allowed line."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return []
    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""
    idx = 0
    while idx < len(words):
        word = words[idx]
        candidate = word if not current else f"{current} {word}"
        if _text_width(candidate, alias, fontsize) <= max_width:
            current = candidate
            idx += 1
        elif not current:
            # Single overly long word: hard-trim to fit
            lines.append(_truncate_line(word, alias, fontsize, max_width))
            idx += 1
            if max_lines and len(lines) >= max_lines:
                return lines
        else:
            if max_lines and len(lines) + 1 >= max_lines:
                remaining = current + " " + " ".join(words[idx:])
                lines.append(_truncate_line(remaining, alias, fontsize, max_width))
                return lines
            lines.append(current)
            current = ""
    if current:
        if max_lines and len(lines) >= max_lines:
            lines[-1] = _truncate_line(lines[-1] + " " + current, alias, fontsize, max_width)
        else:
            lines.append(current)
    return lines


def _draw_lines(
    page: pymupdf.Page,
    lines: list[str],
    x: float,
    y_top: float,
    alias: str,
    fontsize: float,
    line_height: float,
    color: tuple[float, float, float] = COLOR_INK,
    align: str = "left",
    box_width: float = 0.0,
) -> float:
    """Draw pre-wrapped lines and return the y coordinate after the final line."""
    fname = _page_fontname(alias)
    step = fontsize * line_height
    ascender = fontsize * 0.82
    y = y_top
    for line in lines:
        lx = x
        if align == "center" and box_width > 0:
            lw = _text_width(line, alias, fontsize)
            lx = x + max(0.0, (box_width - lw) / 2.0)
        elif align == "right" and box_width > 0:
            lw = _text_width(line, alias, fontsize)
            lx = x + max(0.0, box_width - lw)
        page.insert_text((lx, y + ascender), line, fontsize=fontsize, fontname=fname, color=color)
        y += step
    return y


def _draw_tracked_centered(
    page: pymupdf.Page,
    text: str,
    rect: pymupdf.Rect,
    alias: str,
    max_fontsize: float,
    tracking_em: float = -0.045,
    color: tuple[float, float, float] = COLOR_WHITE,
    pad_x: float = 24.0,
) -> None:
    """Draw oversized tightly-tracked display text centered inside a banner rect."""
    fname = _page_fontname(alias)
    font = _get_font_obj(alias)
    avail_w = max(20.0, rect.width - 2.0 * pad_x)
    fs = max_fontsize
    track = fs * tracking_em
    raw_w = _text_width(text, alias, fs, tracking=track)
    if raw_w > avail_w and raw_w > 0:
        fs = fs * (avail_w / raw_w)
        track = fs * tracking_em
        raw_w = _text_width(text, alias, fs, tracking=track)

    cx = rect.x0 + (rect.width - raw_w) / 2.0
    # Optical vertical centering for uppercase serif capitals (cap height ~0.71em)
    baseline_y = rect.y0 + (rect.height + fs * 0.68) / 2.0
    for ch in text:
        page.insert_text((cx, baseline_y), ch, fontsize=fs, fontname=fname, color=color)
        cx += float(font.text_length(ch, fontsize=fs)) + track


def _draw_badge(
    page: pymupdf.Page,
    label: str,
    x: float,
    y_top: float,
    fontsize: float,
    bg_color: tuple[float, float, float],
    text_color: tuple[float, float, float] = COLOR_WHITE,
    pad_x: float = 9.0,
    pad_y: float = 4.5,
) -> float:
    """Draw a compact Miranda-style 2.8pt-radius square tag badge. Returns right x."""
    tag = label.strip().upper()
    tw = _text_width(tag, "condensed", fontsize)
    bw = tw + 2.0 * pad_x
    bh = fontsize + 2.0 * pad_y
    rect = pymupdf.Rect(x, y_top, x + bw, y_top + bh)
    page.draw_rect(rect, color=None, fill=bg_color, radius=min(0.18, 2.8 / max(1.0, min(bw, bh))))
    page.insert_text(
        (x + pad_x, y_top + pad_y + fontsize * 0.84),
        tag,
        fontsize=fontsize,
        fontname=_page_fontname("condensed"),
        color=text_color,
    )
    return x + bw


def _draw_stamp_seal(
    page: pymupdf.Page,
    x: float,
    y: float,
    s: float,
    date: datetime.date,
    accent: tuple[float, float, float],
) -> None:
    """Draw a compact Miranda-inspired postage-stamp edition seal with vector sunburst."""
    w = 212 * s
    h = 74 * s
    outer = pymupdf.Rect(x, y, x + w, y + h)
    page.draw_rect(outer, color=COLOR_INK, fill=COLOR_PANEL_TINT, width=1.1 * s, radius=0.08)
    inner = pymupdf.Rect(x + 4 * s, y + 4 * s, x + w - 4 * s, y + h - 4 * s)
    page.draw_rect(inner, color=COLOR_CHARCOAL, fill=None, width=0.6 * s, dashes=f"[{3 * s:.1f} {2.5 * s:.1f}] 0")

    # 12-ray sunburst star on the left side of the stamp
    cx = x + 36 * s
    cy = y + h / 2.0
    r_outer = 21 * s
    r_inner = 7.5 * s
    pts: list[tuple[float, float]] = []
    for i in range(24):
        ang = (math.pi * 2.0 * i) / 24.0 - math.pi / 2.0
        rad = r_outer if i % 2 == 0 else r_inner
        pts.append((cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))
    shape = page.new_shape()
    shape.draw_polyline(pts)
    shape.finish(color=accent, fill=accent, closePath=True, width=0.5 * s)
    shape.commit()
    page.draw_circle((cx, cy), 4.2 * s, color=COLOR_PANEL_TINT, fill=COLOR_PANEL_TINT)

    # Tiny metadata rows on the right
    tx = x + 68 * s
    page.insert_text(
        (tx, y + 25 * s),
        f"EDITION  {date.year}",
        fontsize=13 * s,
        fontname=_page_fontname("condensed"),
        color=COLOR_INK,
    )
    page.draw_line((tx, y + 32 * s), (x + w - 12 * s, y + 32 * s), width=0.6 * s, color=COLOR_CHARCOAL)
    page.insert_text(
        (tx, y + 48 * s),
        f"NO. {date.timetuple().tm_yday:03d}  ·  E-INK",
        fontsize=12.5 * s,
        fontname=_page_fontname("serif"),
        color=COLOR_CHARCOAL,
    )
    page.insert_text(
        (tx, y + 63 * s),
        date.strftime("%d / %m / %Y"),
        fontsize=12 * s,
        fontname=_page_fontname("serif-italic"),
        color=COLOR_CHARCOAL,
    )


def _prepare_cropped_image(image_bytes: bytes, target_ratio: float, max_dim: int = 1200) -> bytes | None:
    """Center-crop and normalize an image to target aspect ratio (w/h) for distortion-free framing."""
    try:
        pix = pymupdf.Pixmap(image_bytes)
        if pix.width < 120 or pix.height < 80:
            return None
        # Convert CMYK / alpha / indexed to crisp RGB for reliable PDF embedding
        if pix.alpha or (pix.colorspace is not None and pix.colorspace.n != 3):
            rgb = pymupdf.Pixmap(pymupdf.csRGB, pix)
            pix = rgb

        src_ratio = pix.width / max(1, pix.height)
        if src_ratio > target_ratio * 1.03:
            new_w = max(1, round(pix.height * target_ratio))
            x0 = (pix.width - new_w) // 2
            crop = pymupdf.IRect(x0, 0, x0 + new_w, pix.height)
        elif src_ratio < target_ratio * 0.97:
            new_h = max(1, round(pix.width / target_ratio))
            # Slightly upper-weighted crop (35% top) to preserve faces/subjects
            y0 = max(0, int((pix.height - new_h) * 0.35))
            crop = pymupdf.IRect(0, y0, pix.width, min(pix.height, y0 + new_h))
        else:
            crop = pix.irect

        if crop != pix.irect:
            cropped = pymupdf.Pixmap(pix.colorspace, crop, False)
            cropped.copy(pix, crop)
            pix = cropped

        # Downscale oversized photos so PDF stays fast and lightweight on reMarkable
        if max(pix.width, pix.height) > max_dim:
            scale = max_dim / max(pix.width, pix.height)
            tmp_doc = pymupdf.open()
            nw = max(1, round(pix.width * scale))
            nh = max(1, round(pix.height * scale))
            tmp_page = tmp_doc.new_page(width=nw, height=nh)
            tmp_page.insert_image(pymupdf.Rect(0, 0, nw, nh), pixmap=pix)
            pix = tmp_page.get_pixmap(dpi=72, alpha=False)
            tmp_doc.close()

        return pix.tobytes("jpeg", jpg_quality=84)
    except Exception as e:
        logger.debug("Image crop normalization failed: %s", e)
        return None


def _draw_framed_image(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    image_bytes: bytes,
    border_width: float = 1.4,
) -> bool:
    """Insert a center-cropped sharp-cornered image inside a crisp ink frame."""
    target_ratio = rect.width / max(1.0, rect.height)
    prepared = _prepare_cropped_image(image_bytes, target_ratio)
    if not prepared:
        return False
    try:
        page.insert_image(rect, stream=prepared, keep_proportion=False)
        page.draw_rect(rect, color=COLOR_BLACK, fill=None, width=border_width)
        return True
    except Exception as e:
        logger.debug("Failed inserting framed image: %s", e)
        return False


def clean_html(raw_html: str) -> str:
    """Strip HTML tags and unescape entities for clean plain text."""
    if not raw_html:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html.unescape(text)
    return " ".join(text.split())


def resolve_feed_category(feed_url: str, channel_title: str) -> str:
    """Match a feed URL or channel title to a clean editorial section."""
    url_lower = feed_url.lower()
    title_lower = channel_title.lower()

    # 1. Match against curated POPULAR_FEEDS
    for f in POPULAR_FEEDS:
        if f["url"].lower() == url_lower or f.get("site_url", "").lower() in url_lower:
            return CATEGORY_MAP.get(f.get("category", ""), "World & National News")

    # 2. Keyword heuristics
    combined = url_lower + " " + title_lower
    if any(k in combined for k in ("tech", "verge", "ars", "wired", "hacker", "lobste", "code", "cyber", "software")):
        return "Technology & Computing"
    if any(k in combined for k in ("science", "nature", "nasa", "space", "quantum", "phys", "astronomy")):
        return "Science & Space Exploration"
    if any(k in combined for k in ("economist", "market", "finance", "wsj", "cnbc", "money", "invest")):
        return "Business & Finance"
    if any(k in combined for k in ("sport", "athletic", "espn", "football", "soccer", "nba", "cricket")):
        return "Sports & Competition"
    if any(k in combined for k in ("culture", "essay", "atlantic", "book", "art", "aeon", "philosophy")):
        return "Culture & Longform Essays"

    return "World & National News"


def _extract_rss_item_images(item: ET.Element) -> list[str]:
    """Pull media:content, media:thumbnail, and image enclosures from an RSS/Atom item."""
    urls: list[str] = []
    media_ns = "{http://search.yahoo.com/mrss/}"
    for tag in (f"{media_ns}content", f"{media_ns}thumbnail", "enclosure"):
        for el in item.findall(tag):
            url = (el.attrib.get("url") or "").strip()
            mtype = (el.attrib.get("type") or "").lower()
            medium = (el.attrib.get("medium") or "").lower()
            if not url or not url.startswith(("http://", "https://")):
                continue
            if tag == "enclosure" and mtype and not mtype.startswith("image/"):
                continue
            if tag == f"{media_ns}content" and medium and medium != "image" and not mtype.startswith("image/"):
                continue
            if url not in urls:
                urls.append(url)
    return urls


def _article_excerpt(article: dict[str, Any], max_chars: int = 165) -> str:
    """Return a clean short excerpt from an article's opening body paragraph."""
    for p in article.get("paragraphs", []):
        if p.get("type") == "p" and p.get("text"):
            txt = " ".join(p["text"].split())
            if len(txt) <= max_chars:
                return txt
            cut = txt[:max_chars].rsplit(" ", 1)[0]
            return cut.rstrip(",.;:") + "…"
    return ""


class DailyNewspaperGenerator:
    """Assembles an e-ink broadsheet daily newspaper with interactive Table of Contents and full articles."""

    @classmethod
    async def generate_digest(
        cls,
        rss_feeds: list[str],
        include_wikipedia: bool = True,
        include_weather: bool = True,
        weather_location: str = "London",
        device: str = "paper_pro",  # 'paper_pro' (1620x2160) or 'rm2' (1404x1872)
        target_date: datetime.date | None = None,
        articles_per_feed: int = 2,
        full_body: bool = True,
        include_images: bool = True,
    ) -> tuple[bytes, str]:
        """Fetch news feeds, Wikipedia, and weather to build the daily broadsheet PDF."""
        date = target_date or datetime.date.today()
        is_color = device == "paper_pro"
        width = 1620 if is_color else 1404
        height = 2160 if is_color else 1872
        accent = COLOR_ACCENT_PRO if is_color else COLOR_INK
        accent_hex = "#c03f13" if is_color else "#1d1d1b"

        # 1. Fetch weather & Wikipedia
        weather_str = ""
        if include_weather:
            weather_str = await cls._fetch_weather(weather_location)

        wiki_article: dict[str, Any] | None = None
        on_this_day: list[str] = []
        if include_wikipedia:
            wiki_article, on_this_day = await cls._fetch_wikipedia(date)

        # 2. Fetch RSS items and full article text concurrently
        raw_items = await cls._fetch_all_feeds(rss_feeds, articles_per_feed=articles_per_feed)

        articles: list[dict[str, Any]] = []
        if raw_items:
            if full_body:
                articles = await cls._fetch_full_articles(raw_items)
            else:
                for it in raw_items:
                    words = len((it.get("summary") or "").split())
                    articles.append({
                        "title": it["title"],
                        "source": it["source"],
                        "category": it["category"],
                        "url": it["link"],
                        "reading_time_min": max(1, round(words / 200)),
                        "word_count": words,
                        "paragraphs": [{"type": "p", "text": it.get("summary") or it["title"]}],
                        "is_full_text": False,
                        "images": list(it.get("rss_images") or []),
                    })

        if include_images and articles:
            await cls._fetch_images(articles)

        # 3. Group articles by editorial section
        sections: dict[str, list[dict[str, Any]]] = {}
        for sec in SECTIONS_ORDER:
            sec_arts = [a for a in articles if a.get("category") == sec]
            if sec_arts:
                sections[sec] = sec_arts

        categorized_urls = {a["url"] for sec_arts in sections.values() for a in sec_arts}
        other_arts = [a for a in articles if a["url"] not in categorized_urls]
        if other_arts:
            sections["General Dispatches"] = other_arts

        # 4. Render Article Pages first into article_doc to know exact page numbers
        article_doc = pymupdf.open()
        back_link_rects: list[tuple[int, pymupdf.Rect]] = []
        toc_entries: list[dict[str, Any]] = []

        if sections:
            cls._render_article_pages(
                article_doc=article_doc,
                sections=sections,
                back_link_rects=back_link_rects,
                toc_entries=toc_entries,
                width=width,
                height=height,
                accent=accent,
                accent_hex=accent_hex,
            )

        # 5. Select up to 2 above-the-fold featured stories; remaining stories flow into the index
        featured_entries = cls._select_featured_entries(toc_entries, max_count=2)
        featured_ids = {id(e) for e in featured_entries}
        index_entries = [e for e in toc_entries if id(e) not in featured_ids]

        # 6. Pre-plan index pagination so printed page numbers match final_doc indices exactly
        s = width / 1620.0
        index_pages_chunks = cls._paginate_index_entries(index_entries, width, height, s)
        index_page_count = max(1, len(index_pages_chunks))

        for entry in toc_entries:
            entry["target_page_idx"] = entry["article_doc_idx"] + index_page_count
            entry["target_page_num"] = entry["target_page_idx"] + 1

        # 7. Render Front Page (Page 0) and any continuation index pages
        front_doc = pymupdf.open()
        toc_links: list[tuple[int, pymupdf.Rect, int]] = []

        p0 = front_doc.new_page(width=width, height=height)
        _register_page_fonts(p0)
        cls._render_front_page(
            page=p0,
            date=date,
            weather=weather_str,
            wiki_article=wiki_article,
            on_this_day=on_this_day,
            featured_entries=featured_entries,
            first_page_index=index_pages_chunks[0] if index_pages_chunks else [],
            total_articles=len(toc_entries),
            toc_links=toc_links,
            width=width,
            height=height,
            accent=accent,
        )

        for cont_idx, chunk in enumerate(index_pages_chunks[1:], start=1):
            p_cont = front_doc.new_page(width=width, height=height)
            _register_page_fonts(p_cont)
            cls._render_continuation_index_page(
                page=p_cont,
                page_idx=cont_idx,
                date=date,
                entries=chunk,
                toc_links=toc_links,
                width=width,
                height=height,
                accent=accent,
            )

        # 8. Combine front_doc + article_doc
        if len(article_doc) > 0:
            front_doc.insert_pdf(article_doc)
        article_doc.close()

        total_pages = len(front_doc)

        # 9. Reopen from bytes to attach active PDF internal jump links and running footers
        final_doc = pymupdf.open("pdf", front_doc.tobytes())
        front_doc.close()

        for page_idx, rect, target_page_idx in toc_links:
            try:
                final_doc[page_idx].insert_link({"kind": pymupdf.LINK_GOTO, "page": target_page_idx, "from": rect})
            except Exception as e:
                logger.debug("Failed adding TOC link: %s", e)

        for art_page_idx, rect in back_link_rects:
            try:
                final_doc[art_page_idx + index_page_count].insert_link(
                    {"kind": pymupdf.LINK_GOTO, "page": 0, "from": rect}
                )
            except Exception as e:
                logger.debug("Failed adding back link: %s", e)

        for idx, page in enumerate(final_doc):
            _register_page_fonts(page, ("serif", "serif-italic"))
            cls._render_footer(page, idx + 1, width, height, total_pages=total_pages)

        try:
            final_doc.subset_fonts()
        except Exception as e:
            logger.debug("Font subsetting skipped: %s", e)

        filename = f"Morning_Chronicle_{date.strftime('%Y-%m-%d')}.pdf"
        pdf_bytes = final_doc.tobytes(garbage=4, deflate=True)
        final_doc.close()
        return pdf_bytes, filename

    @classmethod
    def _select_featured_entries(cls, toc_entries: list[dict[str, Any]], max_count: int = 2) -> list[dict[str, Any]]:
        """Pick up to 2 front-page featured stories, preferring ones with hero images and varied sections."""
        if len(toc_entries) <= max_count:
            return list(toc_entries)

        chosen: list[dict[str, Any]] = []
        used_sections: set[str] = set()

        # Pass 1: articles with images from distinct sections
        for e in toc_entries:
            if len(chosen) >= max_count:
                break
            if e.get("image_data") and e["section"] not in used_sections:
                chosen.append(e)
                used_sections.add(e["section"])

        # Pass 2: any remaining articles with images
        for e in toc_entries:
            if len(chosen) >= max_count:
                break
            if e not in chosen and e.get("image_data"):
                chosen.append(e)
                used_sections.add(e["section"])

        # Pass 3: distinct sections without images
        for e in toc_entries:
            if len(chosen) >= max_count:
                break
            if e not in chosen and e["section"] not in used_sections:
                chosen.append(e)
                used_sections.add(e["section"])

        # Pass 4: fill remaining slots in order
        for e in toc_entries:
            if len(chosen) >= max_count:
                break
            if e not in chosen:
                chosen.append(e)

        return chosen

    @classmethod
    def _paginate_index_entries(
        cls,
        index_entries: list[dict[str, Any]],
        width: int,
        height: int,
        s: float,
    ) -> list[list[dict[str, Any]]]:
        """Split index entries into balanced broadsheet pages (up to 6 on Page 1, 8 on continuation pages)."""
        if not index_entries:
            return [[]]

        margin_x = 76 * s
        col_gap = 56 * s
        col_w = (width - 2 * margin_x - col_gap) / 2.0
        bottom_y = height - 96 * s

        p1_top = 955 * s
        cont_top = 245 * s
        sec_header_h = 46 * s

        def _entry_height(entry: dict[str, Any]) -> float:
            hl_lines = _wrap_lines(entry["title"], "serif-bold", 24 * s, col_w - 6 * s, max_lines=2)
            ex_lines = _wrap_lines(entry.get("excerpt", ""), "serif", 17.5 * s, col_w - 6 * s, max_lines=2)
            title_h = max(1, len(hl_lines)) * (24 * s * 1.18)
            ex_h = (len(ex_lines) * (17.5 * s * 1.24) + 6 * s) if ex_lines else 0.0
            return title_h + ex_h + 44 * s

        pages: list[list[dict[str, Any]]] = []
        remaining = list(index_entries)
        page_num = 0

        while remaining:
            top_y = p1_top if page_num == 0 else cont_top
            max_items = 6 if page_num == 0 else 8
            col = 0
            cur_y = top_y
            last_sec: str | None = None
            page_chunk: list[dict[str, Any]] = []

            idx = 0
            while idx < len(remaining) and len(page_chunk) < max_items:
                entry = remaining[idx]
                sec = entry["section"]
                need_sec = sec != last_sec
                eh = _entry_height(entry)
                needed = (sec_header_h if need_sec else 0.0) + eh

                if cur_y + needed > bottom_y:
                    if col == 0:
                        col = 1
                        cur_y = top_y
                        need_sec = True
                        needed = sec_header_h + eh
                        if cur_y + needed > bottom_y:
                            if not page_chunk:
                                page_chunk.append(entry)
                                idx += 1
                            break
                    else:
                        if not page_chunk:
                            page_chunk.append(entry)
                            idx += 1
                        break

                cur_y += needed
                last_sec = sec
                page_chunk.append(entry)
                idx += 1

            pages.append(page_chunk)
            remaining = remaining[idx:]
            page_num += 1

        return pages

    @classmethod
    async def _fetch_weather(cls, location: str = "") -> str:
        """Fetch current weather string from wttr.in (auto-detects by IP if blank)."""
        try:
            loc = location.strip().replace(" ", "+") if location else ""
            url = f"https://wttr.in/{loc}?format=j1" if loc else "https://wttr.in/?format=j1"
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    curr = data["current_condition"][0]
                    temp = curr.get("temp_C", "")
                    desc = curr["weatherDesc"][0].get("value", "")
                    nearest = data.get("nearest_area", [{}])[0].get("areaName", [{}])[0].get("value", "")
                    label = location.strip() if location.strip() else nearest
                    return f"{label}: {temp}°C, {desc}" if label else f"{temp}°C, {desc}"
        except Exception as e:
            logger.debug("Weather fetch skipped: %s", e)
        return ""

    @classmethod
    async def _fetch_wikipedia(cls, date: datetime.date) -> tuple[dict[str, Any] | None, list[str]]:
        """Fetch Wikipedia's Today's Featured Article and On This Day events."""
        wiki_article: dict[str, Any] | None = None
        on_this_day: list[str] = []
        try:
            url = f"https://en.wikipedia.org/api/rest_v1/feed/featured/{date.year}/{date.month:02d}/{date.day:02d}"
            headers = {"User-Agent": "Un-remarkable/0.1.0 (reMarkable Cloud Companion; mailto:admin@example.com)"}
            async with httpx.AsyncClient(timeout=6.0, headers=headers) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    tfa = data.get("tfa")
                    if tfa:
                        wiki_article = {
                            "title": tfa.get("title", ""),
                            "description": tfa.get("description", ""),
                            "extract": tfa.get("extract", ""),
                        }
                    otd = data.get("onthisday", [])
                    for item in otd[:4]:
                        year = item.get("year", "")
                        text = item.get("text", "")
                        if year and text:
                            on_this_day.append(f"{year}: {text}")
        except Exception as e:
            logger.debug("Wikipedia fetch skipped: %s", e)
        return wiki_article, on_this_day

    @classmethod
    async def _fetch_single_feed(
        cls, client: httpx.AsyncClient, feed_url: str, limit: int = 2
    ) -> list[dict[str, Any]]:
        """Fetch and parse top article items from a single RSS/Atom feed."""
        url = feed_url.strip()
        if not url:
            return []
        items_out: list[dict[str, Any]] = []
        try:
            resp, _ = await safe_get(client, url, follow_redirects=False)
            if resp.status_code == 200:
                root = ET.fromstring(resp.content)
                source_name = "News Dispatch"
                channel = root.find("channel")
                if channel is not None and channel.find("title") is not None and channel.find("title").text:
                    source_name = clean_html(channel.find("title").text)
                elif root.find("{http://www.w3.org/2005/Atom}title") is not None:
                    t_el = root.find("{http://www.w3.org/2005/Atom}title")
                    if t_el.text:
                        source_name = clean_html(t_el.text)

                category = resolve_feed_category(feed_url, source_name)

                items = root.findall(".//item")
                if not items:
                    items = root.findall(".//{http://www.w3.org/2005/Atom}entry")

                for item in items[:limit]:
                    title_el = (
                        item.find("title")
                        if item.find("title") is not None
                        else item.find("{http://www.w3.org/2005/Atom}title")
                    )
                    desc_el = (
                        item.find("description")
                        if item.find("description") is not None
                        else item.find("{http://www.w3.org/2005/Atom}summary")
                    )
                    link_el = (
                        item.find("link")
                        if item.find("link") is not None
                        else item.find("{http://www.w3.org/2005/Atom}link")
                    )
                    encoded_el = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")

                    title = clean_html(title_el.text if title_el is not None and title_el.text else "")
                    desc = clean_html(desc_el.text if desc_el is not None and desc_el.text else "")
                    link = ""
                    if link_el is not None:
                        link = link_el.text or link_el.attrib.get("href", "")
                    content_encoded = encoded_el.text if encoded_el is not None and encoded_el.text else ""
                    rss_images = _extract_rss_item_images(item)

                    if title:
                        items_out.append({
                            "source": source_name,
                            "category": category,
                            "title": title,
                            "summary": desc,
                            "link": link.strip(),
                            "content_encoded": content_encoded,
                            "rss_images": rss_images,
                        })
        except Exception as e:
            logger.warning("Error fetching RSS feed %s: %s", url, e)
        return items_out

    @classmethod
    async def _fetch_all_feeds(cls, feeds: list[str], articles_per_feed: int = 2) -> list[dict[str, Any]]:
        """Fetch items from multiple RSS/Atom feeds concurrently."""
        headers = {"User-Agent": "Un-remarkable/0.1.0 (reMarkable Companion RSS Reader)"}
        async with httpx.AsyncClient(timeout=8.0, headers=headers, follow_redirects=False) as client:
            tasks = [cls._fetch_single_feed(client, f, limit=articles_per_feed) for f in feeds if f.strip()]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        items: list[dict[str, Any]] = []
        for r in results:
            if isinstance(r, list):
                items.extend(r)
        return items

    @classmethod
    async def _fetch_full_articles(cls, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fetch full article content for all feed items in parallel."""
        async with httpx.AsyncClient(timeout=7.0, follow_redirects=False) as client:
            tasks = [
                extract_article_content(
                    client=client,
                    url=it.get("link", ""),
                    rss_title=it.get("title", ""),
                    rss_summary=it.get("summary", ""),
                    content_encoded=it.get("content_encoded", ""),
                    source=it.get("source", ""),
                    category=it.get("category", "General"),
                    rss_images=it.get("rss_images"),
                )
                for it in items
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        articles: list[dict[str, Any]] = []
        for result in results:
            if isinstance(result, dict) and result.get("is_full_text"):
                articles.append(result)
        return articles

    @classmethod
    async def _fetch_images(cls, articles: list[dict[str, Any]]) -> None:
        """Fetch bounded lead images concurrently; unavailable images never block delivery."""
        candidates = [a for a in articles if not a.get("image_data") and a.get("images")]
        if not candidates:
            return

        sem = asyncio.Semaphore(6)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 (Un-remarkable E-Ink Reader)"
            )
        }

        async def _load_one(client: httpx.AsyncClient, article: dict[str, Any]) -> None:
            async with sem:
                for url in article.get("images", [])[:4]:
                    try:
                        current = await validate_public_http_url(url)
                        data = bytearray()
                        for _ in range(6):
                            async with client.stream("GET", current, follow_redirects=False) as response:
                                if response.status_code in (301, 302, 303, 307, 308):
                                    location = response.headers.get("location")
                                    if not location:
                                        data.clear()
                                        break
                                    current = await validate_public_http_url(urllib.parse.urljoin(current, location))
                                    continue
                                response.raise_for_status()
                                ctype = (response.headers.get("content-type") or "").lower()
                                if ctype and "image/" not in ctype and "octet-stream" not in ctype:
                                    data.clear()
                                    break
                                async for chunk in response.aiter_bytes():
                                    data.extend(chunk)
                                    if len(data) > 5_000_000:
                                        raise ValueError("Image too large")
                                break
                        else:
                            raise ValueError("Too many redirects")
                        if not data:
                            continue
                        pix = pymupdf.Pixmap(bytes(data))
                        if pix.width < 220 or pix.height < 120:
                            continue
                        article["image_data"] = bytes(data)
                        break
                    except Exception:
                        logger.debug("Skipping unavailable article image %s", url)

        async with httpx.AsyncClient(timeout=6.0, headers=headers, follow_redirects=False) as client:
            await asyncio.gather(*(_load_one(client, a) for a in candidates), return_exceptions=True)

    @classmethod
    def _render_top_bar(
        cls,
        page: pymupdf.Page,
        date: datetime.date,
        weather: str,
        width: int,
        s: float,
    ) -> float:
        """Draw the thin 3-part Miranda editorial header bar with blackletter nameplate."""
        margin_x = 76 * s
        bar_bottom = 104 * s

        # Left: weather or weekday
        left_text = weather if weather else date.strftime("%A, %B %d")
        left_text = _truncate_line(left_text, "serif", 19 * s, 430 * s)
        page.insert_text(
            (margin_x, 68 * s),
            left_text,
            fontsize=19 * s,
            fontname=_page_fontname("serif"),
            color=COLOR_INK,
        )

        # Center: Fraktur / Blackletter nameplate ("The Morning Chronicle")
        nameplate = "The Morning Chronicle"
        np_fs = 38 * s
        np_w = _text_width(nameplate, "fraktur", np_fs)
        page.insert_text(
            ((width - np_w) / 2.0, 72 * s),
            nameplate,
            fontsize=np_fs,
            fontname=_page_fontname("fraktur"),
            color=COLOR_INK,
        )

        # Right: compact date + Miranda two-line editorial bar mark
        right_str = date.strftime("%b %d, %Y")
        r_fs = 19 * s
        rw = _text_width(right_str, "serif", r_fs)
        mark_w = 28 * s
        mark_x0 = width - margin_x - mark_w
        page.insert_text(
            (mark_x0 - 20 * s - rw, 68 * s),
            right_str,
            fontsize=r_fs,
            fontname=_page_fontname("serif"),
            color=COLOR_INK,
        )
        # Signature minimal two-line editorial mark
        page.draw_line((mark_x0, 56 * s), (width - margin_x, 56 * s), width=2.0 * s, color=COLOR_INK)
        page.draw_line((mark_x0, 65 * s), (width - margin_x, 65 * s), width=2.0 * s, color=COLOR_INK)

        # Crisp bottom hairline across the full page
        page.draw_line((margin_x, bar_bottom), (width - margin_x, bar_bottom), width=1.2 * s, color=COLOR_INK)
        return bar_bottom

    @classmethod
    def _render_featured_card(
        cls,
        page: pymupdf.Page,
        entry: dict[str, Any],
        x0: float,
        y0: float,
        col_w: float,
        col_h: float,
        s: float,
        accent: tuple[float, float, float],
        toc_links: list[tuple[int, pymupdf.Rect, int]],
    ) -> None:
        """Render a Miranda-style featured story column card (image or typographic fallback + badge + deck)."""
        card_rect = pymupdf.Rect(x0, y0, x0 + col_w, y0 + col_h)
        toc_links.append((0, card_rect, entry["target_page_idx"]))

        img_h = 205 * s
        img_rect = pymupdf.Rect(x0, y0, x0 + col_w, y0 + img_h)
        has_img = False
        if entry.get("image_data"):
            has_img = _draw_framed_image(page, img_rect, entry["image_data"], border_width=1.4 * s)

        if not has_img:
            # Intentional typographic broadsheet card panel when an RSS item has no hero image
            page.draw_rect(img_rect, color=COLOR_INK, fill=COLOR_PANEL_TINT, width=1.2 * s)
            page.draw_line((x0 + 18 * s, y0 + 26 * s), (x0 + col_w - 18 * s, y0 + 26 * s), width=2.0 * s, color=COLOR_INK)
            page.insert_text(
                (x0 + 18 * s, y0 + 48 * s),
                entry["short_tag"] + " DISPATCH",
                fontsize=13.5 * s,
                fontname=_page_fontname("condensed"),
                color=accent,
            )
            quote_lines = _wrap_lines(entry["title"], "editorial", 32 * s, col_w - 36 * s, max_lines=3)
            _draw_lines(
                page,
                quote_lines,
                x0 + 18 * s,
                y0 + 62 * s,
                "editorial",
                32 * s,
                1.08,
                color=COLOR_INK,
            )

        # Source kicker + Ember Orange compact badge on one line
        meta_y = y0 + img_h + 18 * s
        source_label = _truncate_line(entry["source"].upper(), "display", 20 * s, col_w - 105 * s)
        page.insert_text(
            (x0, meta_y + 20 * s),
            source_label,
            fontsize=20 * s,
            fontname=_page_fontname("display"),
            color=COLOR_INK,
        )
        src_w = _text_width(source_label, "display", 20 * s)
        _draw_badge(
            page,
            entry["short_tag"],
            x=x0 + src_w + 10 * s,
            y_top=meta_y + 2 * s,
            fontsize=12.5 * s,
            bg_color=accent,
            pad_x=7.5 * s,
            pad_y=3.5 * s,
        )

        # Headline & short excerpt
        cur_y = meta_y + 34 * s
        hl_lines = _wrap_lines(entry["title"], "serif-bold", 22 * s, col_w, max_lines=2)
        cur_y = _draw_lines(page, hl_lines, x0, cur_y, "serif-bold", 22 * s, 1.18, color=COLOR_INK) + 6 * s

        excerpt = entry.get("excerpt", "")
        if excerpt and cur_y + 40 * s < y0 + col_h - 24 * s:
            ex_lines = _wrap_lines(excerpt, "serif", 17.5 * s, col_w, max_lines=2)
            _draw_lines(page, ex_lines, x0, cur_y, "serif", 17.5 * s, 1.25, color=COLOR_CHARCOAL)

        # Bottom folio line
        folio_y = y0 + col_h - 4 * s
        folio = f"{entry['reading_time_min']} min read  ·  Page {entry['target_page_num']}"
        page.insert_text(
            (x0, folio_y),
            folio,
            fontsize=15.5 * s,
            fontname=_page_fontname("serif-italic"),
            color=COLOR_CHARCOAL,
        )

    @classmethod
    def _render_centerpiece_column(
        cls,
        page: pymupdf.Page,
        wiki_article: dict[str, Any] | None,
        total_articles: int,
        x0: float,
        y0: float,
        col_w: float,
        col_h: float,
        s: float,
    ) -> None:
        """Render Miranda's iconic centered 'ALL WORK!' typographic centerpiece column."""
        # Top condensed serif headline ("TODAY'S EDITION!" or "DAILY INSIGHT!")
        headline_top = "DAILY INSIGHT!" if wiki_article else "TODAY'S EDITION!"
        hl_fs = 50 * s
        hl_lines = _wrap_lines(headline_top, "display", hl_fs, col_w - 8 * s, max_lines=2)
        cur_y = _draw_lines(
            page,
            hl_lines,
            x0,
            y0 + 28 * s,
            "display",
            hl_fs,
            0.96,
            color=COLOR_INK,
            align="center",
            box_width=col_w,
        )
        cur_y += 18 * s

        # Editorial serif deck
        if wiki_article and wiki_article.get("title"):
            deck_title = wiki_article["title"]
            deck_lines = _wrap_lines(deck_title, "editorial", 40 * s, col_w - 16 * s, max_lines=2)
            cur_y = _draw_lines(
                page,
                deck_lines,
                x0,
                cur_y,
                "editorial",
                40 * s,
                1.04,
                color=COLOR_INK,
                align="center",
                box_width=col_w,
            )
            cur_y += 14 * s
            extract = wiki_article.get("extract") or wiki_article.get("description") or ""
            if extract:
                ex_lines = _wrap_lines(extract, "serif", 18.5 * s, col_w - 16 * s, max_lines=5)
                _draw_lines(
                    page,
                    ex_lines,
                    x0,
                    cur_y,
                    "serif",
                    18.5 * s,
                    1.32,
                    color=COLOR_CHARCOAL,
                    align="center",
                    box_width=col_w,
                )
        else:
            blurb = (
                "A curated selection of today's dispatches — typeset for quiet morning reading."
                if total_articles > 0
                else "No complete dispatches arrived from your feeds today."
            )
            blurb_lines = _wrap_lines(blurb, "editorial", 37 * s, col_w - 18 * s, max_lines=4)
            _draw_lines(
                page,
                blurb_lines,
                x0,
                cur_y + 12 * s,
                "editorial",
                37 * s,
                1.10,
                color=COLOR_INK,
                align="center",
                box_width=col_w,
            )

        # Bottom Miranda-style tip line ("TIP! Tap any story to jump directly")
        tip_y = y0 + col_h - 6 * s
        tip_prefix = "TIP! "
        tip_body = "Tap any headline to read in full"
        pw = _text_width(tip_prefix, "condensed", 16.5 * s)
        bw = _text_width(tip_body, "serif", 16.5 * s)
        tx = x0 + max(0.0, (col_w - pw - bw) / 2.0)
        page.insert_text((tx, tip_y), tip_prefix, fontsize=16.5 * s, fontname=_page_fontname("condensed"), color=COLOR_INK)
        page.insert_text((tx + pw, tip_y), tip_body, fontsize=16.5 * s, fontname=_page_fontname("serif"), color=COLOR_CHARCOAL)

    @classmethod
    def _render_front_page(
        cls,
        page: pymupdf.Page,
        date: datetime.date,
        weather: str,
        wiki_article: dict[str, Any] | None,
        on_this_day: list[str],
        featured_entries: list[dict[str, Any]],
        first_page_index: list[dict[str, Any]],
        total_articles: int,
        toc_links: list[tuple[int, pymupdf.Rect, int]],
        width: int,
        height: int,
        accent: tuple[float, float, float],
    ) -> None:
        """Render Page 1 in the Miranda broadsheet aesthetic."""
        s = width / 1620.0
        margin_x = 76 * s
        content_w = width - 2 * margin_x

        # 1. Editorial top bar
        top_bar_y = cls._render_top_bar(page, date, weather, width, s)

        # 2. Three-column above-the-fold featured strip (Image | Centerpiece | Image)
        strip_y = top_bar_y + 26 * s
        strip_h = 415 * s
        col_gap = 44 * s
        col_w = (content_w - 2 * col_gap) / 3.0
        col_xs = [margin_x, margin_x + col_w + col_gap, margin_x + 2 * (col_w + col_gap)]

        # Crisp vertical column dividers between the 3 columns
        div1_x = margin_x + col_w + col_gap / 2.0
        div2_x = margin_x + 2 * col_w + 1.5 * col_gap
        page.draw_line((div1_x, strip_y + 6 * s), (div1_x, strip_y + strip_h - 6 * s), width=0.9 * s, color=COLOR_HAIRLINE)
        page.draw_line((div2_x, strip_y + 6 * s), (div2_x, strip_y + strip_h - 6 * s), width=0.9 * s, color=COLOR_HAIRLINE)

        # Left column: Featured Story #1 (if present)
        if len(featured_entries) >= 1:
            cls._render_featured_card(
                page, featured_entries[0], col_xs[0], strip_y, col_w, strip_h, s, accent, toc_links
            )
        else:
            cls._render_empty_side_column(page, date, on_this_day[:2], col_xs[0], strip_y, col_w, strip_h, s, accent, left=True)

        # Center column: Miranda "TODAY'S EDITION!" / Wikipedia centerpiece
        cls._render_centerpiece_column(page, wiki_article, total_articles, col_xs[1], strip_y, col_w, strip_h, s)

        # Right column: Featured Story #2 (if present)
        if len(featured_entries) >= 2:
            cls._render_featured_card(
                page, featured_entries[1], col_xs[2], strip_y, col_w, strip_h, s, accent, toc_links
            )
        else:
            cls._render_empty_side_column(page, date, on_this_day[:3], col_xs[2], strip_y, col_w, strip_h, s, accent, left=False)

        # 3. Full-width inverted Ink Black display banner ("CHRONICLE")
        banner_y = strip_y + strip_h + 30 * s
        banner_h = 264 * s
        banner_rect = pymupdf.Rect(margin_x, banner_y, width - margin_x, banner_y + banner_h)
        page.draw_rect(banner_rect, color=None, fill=COLOR_INK)
        _draw_tracked_centered(
            page,
            "CHRONICLE",
            banner_rect,
            alias="display",
            max_fontsize=255 * s,
            tracking_em=-0.045,
            color=COLOR_WHITE,
            pad_x=22 * s,
        )

        # 4. Edition strip + Miranda Postage-Stamp Seal directly under the banner
        sub_y = banner_y + banner_h + 18 * s
        edition_label = (
            f"TODAY'S DISPATCHES  ·  {total_articles} FULL {'ARTICLE' if total_articles == 1 else 'ARTICLES'}"
            if total_articles > 0
            else f"MORNING EDITION  ·  {date.strftime('%A, %B %d, %Y').upper()}"
        )
        page.insert_text(
            (margin_x, sub_y + 30 * s),
            edition_label,
            fontsize=17 * s,
            fontname=_page_fontname("condensed"),
            color=COLOR_INK,
        )
        page.insert_text(
            (margin_x, sub_y + 56 * s),
            "Selected RSS journalism & curated reading, formatted for distraction-free e-ink.",
            fontsize=18 * s,
            fontname=_page_fontname("serif-italic"),
            color=COLOR_CHARCOAL,
        )

        # Vector postage-stamp seal on the right
        _draw_stamp_seal(page, width - margin_x - 212 * s, sub_y - 2 * s, s, date, accent)

        rule_y = sub_y + 84 * s
        page.draw_line((margin_x, rule_y), (width - margin_x, rule_y), width=2.0 * s, color=COLOR_INK)
        page.draw_line((margin_x, rule_y + 4.5 * s), (width - margin_x, rule_y + 4.5 * s), width=0.7 * s, color=COLOR_INK)

        # 5. Lower front page: 2-column Broadsheet Index OR Wikipedia / On This Day spread
        lower_y = rule_y + 24 * s
        if first_page_index:
            cls._render_index_columns(
                page=page,
                page_idx=0,
                entries=first_page_index,
                toc_links=toc_links,
                y_top=lower_y,
                width=width,
                height=height,
                s=s,
                accent=accent,
            )
        elif wiki_article or on_this_day:
            cls._render_front_wiki_spread(
                page=page,
                wiki_article=wiki_article,
                on_this_day=on_this_day,
                y_top=lower_y,
                width=width,
                height=height,
                s=s,
                accent=accent,
            )
        else:
            page.insert_text(
                (margin_x, lower_y + 52 * s),
                "No complete articles available from your selected feeds today.",
                fontsize=24 * s,
                fontname=_page_fontname("serif-italic"),
                color=COLOR_CHARCOAL,
            )

    @classmethod
    def _render_empty_side_column(
        cls,
        page: pymupdf.Page,
        date: datetime.date,
        on_this_day: list[str],
        x0: float,
        y0: float,
        col_w: float,
        col_h: float,
        s: float,
        accent: tuple[float, float, float],
        left: bool,
    ) -> None:
        """Clean editorial filler when fewer than 2 RSS stories are available."""
        box = pymupdf.Rect(x0, y0, x0 + col_w, y0 + col_h)
        page.draw_rect(box, color=COLOR_INK, fill=COLOR_PANEL_TINT, width=1.1 * s)
        pad = 22 * s
        if on_this_day and not left:
            _draw_badge(page, "ON THIS DAY", x0 + pad, y0 + pad, 13 * s, accent)
            cy = y0 + pad + 42 * s
            for item in on_this_day[:3]:
                lines = _wrap_lines(item, "serif", 17.5 * s, col_w - 2 * pad, max_lines=3)
                cy = _draw_lines(page, lines, x0 + pad, cy, "serif", 17.5 * s, 1.24, color=COLOR_INK) + 14 * s
                if cy > y0 + col_h - 40 * s:
                    break
        else:
            _draw_badge(page, "EDITION", x0 + pad, y0 + pad, 13 * s, accent)
            day_str = date.strftime("%A").upper()
            page.insert_text((x0 + pad, y0 + 120 * s), day_str, fontsize=38 * s, fontname=_page_fontname("display"), color=COLOR_INK)
            sub = date.strftime("%B %d, %Y")
            page.insert_text((x0 + pad, y0 + 160 * s), sub, fontsize=24 * s, fontname=_page_fontname("editorial"), color=COLOR_CHARCOAL)
            page.draw_line((x0 + pad, y0 + 185 * s), (x0 + col_w - pad, y0 + 185 * s), width=0.8 * s, color=COLOR_INK)
            note = "Curated daily dispatches delivered automatically to your reMarkable tablet."
            lines = _wrap_lines(note, "serif-italic", 19 * s, col_w - 2 * pad, max_lines=4)
            _draw_lines(page, lines, x0 + pad, y0 + 205 * s, "serif-italic", 19 * s, 1.32, color=COLOR_CHARCOAL)

    @classmethod
    def _render_front_wiki_spread(
        cls,
        page: pymupdf.Page,
        wiki_article: dict[str, Any] | None,
        on_this_day: list[str],
        y_top: float,
        width: int,
        height: int,
        s: float,
        accent: tuple[float, float, float],
    ) -> None:
        """Fill lower Page 1 gracefully with Wikipedia's Featured Insight & On This Day when <= 2 RSS stories."""
        margin_x = 76 * s
        col_gap = 56 * s
        col_w = (width - 2 * margin_x - col_gap) / 2.0
        bottom_y = height - 105 * s
        mid_x = margin_x + col_w + col_gap / 2.0

        page.draw_line((mid_x, y_top + 4 * s), (mid_x, bottom_y - 10 * s), width=0.9 * s, color=COLOR_HAIRLINE)

        # Left column: Wikipedia Featured Essay
        if wiki_article:
            _draw_badge(page, "FEATURED INSIGHT", margin_x, y_top, 13.5 * s, accent)
            cy = y_top + 38 * s
            hl_lines = _wrap_lines(wiki_article.get("title", "Featured Article"), "display", 42 * s, col_w, max_lines=2)
            cy = _draw_lines(page, hl_lines, margin_x, cy, "display", 42 * s, 1.06, color=COLOR_INK) + 10 * s
            if wiki_article.get("description"):
                desc_lines = _wrap_lines(wiki_article["description"], "serif-italic", 20 * s, col_w, max_lines=2)
                cy = _draw_lines(page, desc_lines, margin_x, cy, "serif-italic", 20 * s, 1.25, color=COLOR_CHARCOAL) + 12 * s
            page.draw_line((margin_x, cy), (margin_x + col_w, cy), width=0.8 * s, color=COLOR_INK)
            cy += 18 * s
            extract = wiki_article.get("extract", "")
            max_body_lines = max(3, int((bottom_y - cy) / (23 * s * 1.42)))
            body_lines = _wrap_lines(extract, "serif", 23 * s, col_w, max_lines=max_body_lines)
            _draw_lines(page, body_lines, margin_x, cy, "serif", 23 * s, 1.42, color=COLOR_INK)

        # Right column: On This Day in History
        rx = margin_x + col_w + col_gap
        _draw_badge(page, "ON THIS DAY", rx, y_top, 13.5 * s, COLOR_INK)
        cy = y_top + 42 * s
        if on_this_day:
            for item in on_this_day[:4]:
                parts = item.split(":", 1)
                if len(parts) == 2:
                    year_str, rest = parts[0].strip(), parts[1].strip()
                    page.insert_text((rx, cy + 24 * s), year_str, fontsize=28 * s, fontname=_page_fontname("display"), color=accent)
                    cy += 34 * s
                    ev_lines = _wrap_lines(rest, "serif", 20 * s, col_w, max_lines=3)
                    cy = _draw_lines(page, ev_lines, rx, cy, "serif", 20 * s, 1.30, color=COLOR_INK) + 14 * s
                else:
                    ev_lines = _wrap_lines(item, "serif", 20 * s, col_w, max_lines=3)
                    cy = _draw_lines(page, ev_lines, rx, cy, "serif", 20 * s, 1.30, color=COLOR_INK) + 14 * s
                page.draw_line((rx, cy - 6 * s), (rx + col_w, cy - 6 * s), width=0.5 * s, color=COLOR_HAIRLINE)
                if cy > bottom_y - 60 * s:
                    break
        else:
            note_lines = _wrap_lines(
                "Add additional RSS feeds in Un-remarkable Settings to expand your daily morning broadsheet.",
                "serif-italic",
                21 * s,
                col_w,
                max_lines=4,
            )
            _draw_lines(page, note_lines, rx, cy + 12 * s, "serif-italic", 21 * s, 1.35, color=COLOR_CHARCOAL)

    @classmethod
    def _render_continuation_index_page(
        cls,
        page: pymupdf.Page,
        page_idx: int,
        date: datetime.date,
        entries: list[dict[str, Any]],
        toc_links: list[tuple[int, pymupdf.Rect, int]],
        width: int,
        height: int,
        accent: tuple[float, float, float],
    ) -> None:
        """Render continuation index pages for large digests."""
        s = width / 1620.0
        margin_x = 76 * s

        # Compact top bar
        page.insert_text(
            (margin_x, 66 * s),
            "The Morning Chronicle",
            fontsize=28 * s,
            fontname=_page_fontname("fraktur"),
            color=COLOR_INK,
        )
        date_str = date.strftime("%A, %B %d, %Y")
        dw = _text_width(date_str, "serif", 18 * s)
        page.insert_text(
            (width - margin_x - dw, 66 * s),
            date_str,
            fontsize=18 * s,
            fontname=_page_fontname("serif"),
            color=COLOR_CHARCOAL,
        )
        page.draw_line((margin_x, 84 * s), (width - margin_x, 84 * s), width=1.0 * s, color=COLOR_INK)

        # Compact inverted continuation banner
        banner_rect = pymupdf.Rect(margin_x, 104 * s, width - margin_x, 198 * s)
        page.draw_rect(banner_rect, color=None, fill=COLOR_INK)
        _draw_tracked_centered(
            page,
            "INDEX · CONTINUED",
            banner_rect,
            alias="display",
            max_fontsize=72 * s,
            tracking_em=-0.03,
            color=COLOR_WHITE,
            pad_x=24 * s,
        )

        cls._render_index_columns(
            page=page,
            page_idx=page_idx,
            entries=entries,
            toc_links=toc_links,
            y_top=245 * s,
            width=width,
            height=height,
            s=s,
            accent=accent,
        )

    @classmethod
    def _render_index_columns(
        cls,
        page: pymupdf.Page,
        page_idx: int,
        entries: list[dict[str, Any]],
        toc_links: list[tuple[int, pymupdf.Rect, int]],
        y_top: float,
        width: int,
        height: int,
        s: float,
        accent: tuple[float, float, float],
    ) -> None:
        """Render a balanced 2-column broadsheet index with excerpts, vertical hairline, and generous tap targets."""
        margin_x = 76 * s
        col_gap = 56 * s
        col_w = (width - 2 * margin_x - col_gap) / 2.0
        bottom_y = height - 96 * s
        cols_x = [margin_x, margin_x + col_w + col_gap]

        # Vertical hairline separating left and right columns
        mid_x = margin_x + col_w + col_gap / 2.0
        page.draw_line((mid_x, y_top + 4 * s), (mid_x, bottom_y - 6 * s), width=0.9 * s, color=COLOR_HAIRLINE)

        sec_header_h = 46 * s
        split_at = (len(entries) + 1) // 2 if len(entries) > 1 else len(entries)

        def _render_column(col_entries: list[dict[str, Any]], x0: float) -> None:
            x1 = x0 + col_w
            cur_y = y_top
            last_sec: str | None = None

            for entry in col_entries:
                sec = entry["section"]
                hl_lines = _wrap_lines(entry["title"], "serif-bold", 24 * s, col_w - 6 * s, max_lines=2)
                ex_lines = _wrap_lines(entry.get("excerpt", ""), "serif", 17.5 * s, col_w - 6 * s, max_lines=2)
                title_h = max(1, len(hl_lines)) * (24 * s * 1.18)
                ex_h = (len(ex_lines) * (17.5 * s * 1.24) + 6 * s) if ex_lines else 0.0
                entry_h = title_h + ex_h + 44 * s

                need_sec = sec != last_sec
                if need_sec:
                    page.draw_line((x0, cur_y + 2 * s), (x1, cur_y + 2 * s), width=1.6 * s, color=COLOR_INK)
                    short_tag = SECTION_SHORT_TAGS.get(sec, "DISPATCH")
                    bx_end = _draw_badge(page, short_tag, x0, cur_y + 10 * s, 12 * s, accent, pad_x=7 * s, pad_y=3 * s)
                    sec_title = _truncate_line(sec.upper(), "condensed", 14.5 * s, x1 - bx_end - 12 * s)
                    page.insert_text(
                        (bx_end + 10 * s, cur_y + 27 * s),
                        sec_title,
                        fontsize=14.5 * s,
                        fontname=_page_fontname("condensed"),
                        color=COLOR_INK,
                    )
                    cur_y += sec_header_h
                    last_sec = sec

                r_entry = pymupdf.Rect(x0 - 4 * s, cur_y - 2 * s, x1 + 4 * s, cur_y + entry_h - 4 * s)
                toc_links.append((page_idx, r_entry, entry["target_page_idx"]))

                after_hl = _draw_lines(page, hl_lines, x0, cur_y, "serif-bold", 24 * s, 1.18, color=COLOR_INK)
                if ex_lines:
                    after_ex = _draw_lines(
                        page, ex_lines, x0, after_hl + 5 * s, "serif", 17.5 * s, 1.24, color=COLOR_CHARCOAL
                    )
                else:
                    after_ex = after_hl

                meta_y = after_ex + 22 * s
                folio = f"p. {entry['target_page_num']}"
                fw = _text_width(folio, "condensed", 17 * s)
                meta_left = _truncate_line(
                    f"{entry['source']}  ·  {entry['reading_time_min']} min read",
                    "serif-italic",
                    17 * s,
                    col_w - fw - 16 * s,
                )
                page.insert_text(
                    (x0, meta_y),
                    meta_left,
                    fontsize=17 * s,
                    fontname=_page_fontname("serif-italic"),
                    color=COLOR_CHARCOAL,
                )
                page.insert_text(
                    (x1 - fw, meta_y),
                    folio,
                    fontsize=17 * s,
                    fontname=_page_fontname("condensed"),
                    color=COLOR_INK,
                )

                cur_y += entry_h
                page.draw_line((x0, cur_y - 8 * s), (x1, cur_y - 8 * s), width=0.5 * s, color=COLOR_HAIRLINE)

        _render_column(entries[:split_at], cols_x[0])
        if split_at < len(entries):
            _render_column(entries[split_at:], cols_x[1])

    @classmethod
    def _build_article_html(cls, paragraphs: list[dict[str, Any]]) -> str:
        """Build clean semantic HTML for single-column editorial flow with drop-cap initial & pull quotes."""
        parts: list[str] = []
        used_dropcap = False

        for p in paragraphs:
            ptype = p.get("type", "p")
            raw_text = (p.get("text") or "").strip()
            if not raw_text:
                continue

            if ptype in ("h2", "h3"):
                parts.append(f"<h2>{html.escape(raw_text)}</h2>")
            elif ptype == "quote":
                parts.append(f"<blockquote>{html.escape(raw_text)}</blockquote>")
            elif ptype == "note":
                parts.append(f'<p class="note">{html.escape(raw_text)}</p>')
            else:
                if not used_dropcap and len(raw_text) >= 40 and raw_text[0].isalpha():
                    first_ch = html.escape(raw_text[0])
                    rest = html.escape(raw_text[1:])
                    parts.append(f'<p class="lead"><span class="dropcap">{first_ch}</span>{rest}</p>')
                    used_dropcap = True
                else:
                    parts.append(f"<p>{html.escape(raw_text)}</p>")

        parts.append('<div class="endmark">&#9670;</div>')
        return "".join(parts)

    @classmethod
    def _article_css(cls, s: float, accent_hex: str) -> str:
        """Editorial CSS for pymupdf.Story with bundled Newsreader + Gloock fonts."""
        body_fs = round(28 * s, 1)
        h2_fs = round(35 * s, 1)
        drop_fs = round(70 * s, 1)
        quote_fs = round(26.5 * s, 1)
        note_fs = round(22 * s, 1)
        p_gap = round(22 * s, 1)

        font_rules = ""
        if FONTS_DIR.is_dir():
            font_rules = """
            @font-face { font-family: "Newsreader"; src: url("Newsreader-Regular.ttf"); font-weight: normal; font-style: normal; }
            @font-face { font-family: "Newsreader"; src: url("Newsreader-Bold.ttf"); font-weight: bold; font-style: normal; }
            @font-face { font-family: "Newsreader"; src: url("Newsreader-Italic.ttf"); font-weight: normal; font-style: italic; }
            @font-face { font-family: "Gloock"; src: url("Gloock-Regular.ttf"); font-weight: normal; font-style: normal; }
            """

        return f"""
        {font_rules}
        body {{
            font-family: "Newsreader", serif;
            font-size: {body_fs}px;
            line-height: 1.50;
            color: #1d1d1b;
            margin: 0;
            padding: 0;
        }}
        p {{
            margin-top: 0;
            margin-bottom: {p_gap}px;
        }}
        .dropcap {{
            font-family: "Gloock", serif;
            font-size: {drop_fs}px;
            line-height: 0.9;
            padding-right: 2px;
            color: {accent_hex};
        }}
        h2 {{
            font-family: "Gloock", serif;
            font-size: {h2_fs}px;
            line-height: 1.15;
            margin-top: {round(32 * s, 1)}px;
            margin-bottom: {round(14 * s, 1)}px;
            padding-top: {round(14 * s, 1)}px;
            border-top: 1px solid #1d1d1b;
            color: #1d1d1b;
        }}
        blockquote {{
            margin: {round(22 * s, 1)}px 0 {round(24 * s, 1)}px 0;
            padding: {round(4 * s, 1)}px 0 {round(4 * s, 1)}px {round(22 * s, 1)}px;
            border-left: {round(4 * s, 1)}px solid {accent_hex};
            font-family: "Newsreader", serif;
            font-style: italic;
            font-size: {quote_fs}px;
            line-height: 1.44;
            color: #3b3835;
        }}
        p.note {{
            font-style: italic;
            font-size: {note_fs}px;
            color: #69645f;
        }}
        .endmark {{
            text-align: center;
            font-size: {round(22 * s, 1)}px;
            color: {accent_hex};
            margin-top: {round(18 * s, 1)}px;
        }}
        """

    @classmethod
    def _render_article_pages(
        cls,
        article_doc: pymupdf.Document,
        sections: dict[str, list[dict[str, Any]]],
        back_link_rects: list[tuple[int, pymupdf.Rect]],
        toc_entries: list[dict[str, Any]],
        width: int,
        height: int,
        accent: tuple[float, float, float],
        accent_hex: str,
    ) -> None:
        """Flow single-column editorial articles across pages without dropping paragraphs."""
        s = width / 1620.0
        header_margin = 76 * s
        body_margin = 128 * s  # Comfortable ~72-char single-column reading measure
        bottom_margin = 112 * s
        archive = pymupdf.Archive(str(FONTS_DIR)) if FONTS_DIR.is_dir() else None
        css = cls._article_css(s, accent_hex)

        for section, articles in sections.items():
            short_tag = SECTION_SHORT_TAGS.get(section, "DISPATCH")
            for art in articles:
                start = len(article_doc)
                toc_entries.append({
                    "section": section,
                    "short_tag": short_tag,
                    "title": art["title"],
                    "source": art["source"],
                    "reading_time_min": art.get("reading_time_min", 1),
                    "word_count": art.get("word_count", 0),
                    "excerpt": _article_excerpt(art),
                    "image_data": art.get("image_data"),
                    "article_doc_idx": start,
                    "target_page_idx": start + 1,
                    "target_page_num": start + 2,
                })

                # Measure dynamic first-page header height so title + image never collide with body
                hl_fs = 50 * s
                hl_lines = _wrap_lines(art["title"], "display", hl_fs, width - 2 * body_margin, max_lines=3)
                if len(hl_lines) >= 3:
                    hl_fs = 44 * s
                    hl_lines = _wrap_lines(art["title"], "display", hl_fs, width - 2 * body_margin, max_lines=4)
                hl_h = max(1, len(hl_lines)) * (hl_fs * 1.12)

                header_top = 132 * s
                # badge (32s) + gap (18s) + headline + gap (14s) + byline (34s) + double rule (26s)
                first_body_top = header_top + 50 * s + hl_h + 76 * s

                image_data = art.get("image_data")
                img_rect: pymupdf.Rect | None = None
                if image_data:
                    img_h = 430 * s
                    img_rect = pymupdf.Rect(body_margin, first_body_top, width - body_margin, first_body_top + img_h)
                    first_body_top += img_h + 36 * s

                body_html = cls._build_article_html(art.get("paragraphs", []))
                story = pymupdf.Story(html=body_html, user_css=css, archive=archive)

                more = True
                first = True
                while more:
                    stream = io.BytesIO()
                    writer = pymupdf.DocumentWriter(stream)
                    device = writer.begin_page(pymupdf.Rect(0, 0, width, height))
                    top = first_body_top if first else 142 * s
                    more, _ = story.place(pymupdf.Rect(body_margin, top, width - body_margin, height - bottom_margin))
                    story.draw(device)
                    writer.end_page()
                    writer.close()

                    with pymupdf.open(stream=stream.getvalue(), filetype="pdf") as part:
                        article_doc.insert_pdf(part)

                    page = article_doc[-1]
                    _register_page_fonts(page, ("display", "condensed", "serif-italic") if first else ("condensed", "serif-italic"))

                    # Editorial running header with crisp vector left arrow
                    back_rect = pymupdf.Rect(header_margin - 6 * s, 44 * s, header_margin + 235 * s, 96 * s)
                    back_link_rects.append((page.number, back_rect))
                    _draw_left_arrow(page, header_margin, 69 * s, 16 * s, color=COLOR_INK, stroke=1.8 * s)
                    page.insert_text(
                        (header_margin + 24 * s, 76 * s),
                        "BACK TO INDEX",
                        fontsize=17 * s,
                        fontname=_page_fontname("condensed"),
                        color=COLOR_INK,
                    )

                    sec_hdr = section.upper()
                    shw = _text_width(sec_hdr, "condensed", 15 * s)
                    page.insert_text(
                        ((width - shw) / 2.0, 75 * s),
                        sec_hdr,
                        fontsize=15 * s,
                        fontname=_page_fontname("condensed"),
                        color=COLOR_CHARCOAL,
                    )

                    src_hdr = _truncate_line(art["source"], "serif-italic", 18 * s, 320 * s)
                    srw = _text_width(src_hdr, "serif-italic", 18 * s)
                    page.insert_text(
                        (width - header_margin - srw, 76 * s),
                        src_hdr,
                        fontsize=18 * s,
                        fontname=_page_fontname("serif-italic"),
                        color=COLOR_CHARCOAL,
                    )
                    page.draw_line((header_margin, 96 * s), (width - header_margin, 96 * s), width=1.1 * s, color=COLOR_INK)

                    if first:
                        # Category badge + extending hairline
                        bx_end = _draw_badge(page, short_tag, body_margin, header_top, 14 * s, accent, pad_x=10 * s, pad_y=4 * s)
                        page.draw_line(
                            (bx_end + 14 * s, header_top + 11 * s),
                            (width - body_margin, header_top + 11 * s),
                            width=0.7 * s,
                            color=COLOR_HAIRLINE,
                        )

                        # Oversized condensed broadsheet headline
                        cy = _draw_lines(page, hl_lines, body_margin, header_top + 46 * s, "display", hl_fs, 1.12, color=COLOR_INK)
                        cy += 14 * s

                        # Byline
                        wc = art.get("word_count", 0)
                        byline_parts = [art["source"], f"{art.get('reading_time_min', 1)} min read"]
                        if wc:
                            byline_parts.append(f"{wc:,} words")
                        page.insert_text(
                            (body_margin, cy + 20 * s),
                            "  ·  ".join(byline_parts),
                            fontsize=20.5 * s,
                            fontname=_page_fontname("serif-italic"),
                            color=COLOR_CHARCOAL,
                        )
                        cy += 34 * s

                        # Broadsheet double rule
                        page.draw_line((body_margin, cy), (width - body_margin, cy), width=2.0 * s, color=COLOR_INK)
                        page.draw_line((body_margin, cy + 4.5 * s), (width - body_margin, cy + 4.5 * s), width=0.6 * s, color=COLOR_INK)

                        # Sharp-framed hero image if present
                        if image_data and img_rect is not None:
                            _draw_framed_image(page, img_rect, image_data, border_width=1.4 * s)

                    first = False

    @classmethod
    def _render_footer(
        cls,
        page: pymupdf.Page,
        page_num: int,
        width: int,
        height: int,
        total_pages: int = 1,
    ) -> None:
        """Bottom editorial running footer."""
        s = width / 1620.0
        margin_x = 76 * s
        footer_y = height - 46 * s
        page.draw_line((margin_x, footer_y - 22 * s), (width - margin_x, footer_y - 22 * s), width=0.8 * s, color=COLOR_HAIRLINE)

        left_a = "The Morning Chronicle"
        left_b = "  ·  Delivered by Un-remarkable"
        page.insert_text((margin_x, footer_y), left_a, fontsize=15 * s, fontname=_page_fontname("serif-italic"), color=COLOR_INK)
        aw = _text_width(left_a, "serif-italic", 15 * s)
        page.insert_text((margin_x + aw, footer_y), left_b, fontsize=15 * s, fontname=_page_fontname("serif"), color=COLOR_CHARCOAL)

        total_str = f" of {total_pages}" if total_pages > 1 else ""
        folio = f"Page {page_num}{total_str}"
        fw = _text_width(folio, "serif", 15 * s)
        page.insert_text(
            (width - margin_x - fw, footer_y),
            folio,
            fontsize=15 * s,
            fontname=_page_fontname("serif"),
            color=COLOR_CHARCOAL,
        )
