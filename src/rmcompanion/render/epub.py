"""Safe EPUB reader backend: manifest/TOC extraction and strict XHTML/CSS/SVG sanitisation."""

from __future__ import annotations

import html
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

MAX_ENTRIES = 5_000
MAX_ITEM_BYTES = 15 * 1024 * 1024  # 15 MiB per archive member
MAX_XML_BYTES = 5 * 1024 * 1024  # 5 MiB for OPF/NCX/nav XML
MAX_COMPRESSION_RATIO = 100

EPUB_ITEM_CSP = (
    "default-src 'none'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "media-src 'self'; "
    "script-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'self'"
)

_MIME_BY_EXT: dict[str, str] = {
    ".xhtml": "text/html; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
}

_BLOCKED_EXTS = {".js", ".mjs", ".cjs", ".vbs", ".swf", ".exe"}

_HTML_EXTS = {".xhtml", ".html", ".htm"}

# Tags whose entire subtree (including inner text) is removed.
_DROP_CONTENT_TAGS = {
    "script",
    "noscript",
    "iframe",
    "frame",
    "frameset",
    "object",
    "embed",
    "applet",
    "foreignobject",
    "xmp",
    "template",
}

# Tags stripped without dropping inner text (e.g. form wrappers, meta/base).
_STRIP_ONLY_TAGS = {
    "base",
    "meta",
    "form",
    "input",
    "button",
    "select",
    "option",
    "textarea",
    "isindex",
}

_VOID_TAGS = {
    "area",
    "br",
    "col",
    "hr",
    "img",
    "link",
    "source",
    "track",
    "wbr",
}

# Attributes that load subresources and must only reference internal EPUB items.
_RESOURCE_ATTRS = {"src", "poster", "data", "xlink:href", "background"}

_SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_ENTITY_RE = re.compile(rb"<!\s*ENTITY\b", re.IGNORECASE)
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^?]*\?>\s*", re.IGNORECASE)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_URL_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s"']+))\s*\)""",
    re.IGNORECASE,
)
_CSS_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\(\s*)?(?:"([^"]*)"|'([^']*)'|([^\s;)]+))(?:\s*\))?[^;]*;?""",
    re.IGNORECASE,
)
_CSS_ESCAPED_AT_RE = re.compile(r"@\\[^;{}]*;?", re.IGNORECASE)
_CSS_DANGEROUS_RE = re.compile(
    r"(?:expression\s*\(|-moz-binding\s*:|behavior\s*:|javascript\s*:|vbscript\s*:)",
    re.IGNORECASE,
)
_END_STYLE_RE = re.compile(r"</\s*style", re.IGNORECASE)


class EpubPathError(ValueError):
    """Raised when an EPUB item path is malformed or attempts traversal."""


class EpubLimitError(ValueError):
    """Raised when an EPUB archive or member exceeds safety limits."""


def validate_item_path(raw_path: str) -> str:
    """Strictly validate a requested archive member path (no traversal, no absolute paths)."""
    if not raw_path:
        raise EpubPathError("Invalid EPUB item path")
    for candidate in (raw_path, unquote(raw_path)):
        if "\x00" in candidate or "\\" in candidate:
            raise EpubPathError("Invalid EPUB item path")
        if candidate.startswith(("/", "~")):
            raise EpubPathError("Absolute paths are not allowed")
        for part in candidate.split("/"):
            if part in ("", ".", "..") or ":" in part:
                raise EpubPathError("Invalid path segment in EPUB item path")
    return "/".join(raw_path.split("/"))


def resolve_epub_path(base_dir: str, href: str) -> str | None:
    """Resolve a relative href inside the EPUB against base_dir.

    Returns None for external URLs, absolute paths, dangerous schemes, or paths
    that traverse above the archive root.
    """
    raw = (href or "").strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return None
    # Strip fragment and query before checking path
    path_only = raw.split("#", 1)[0].split("?", 1)[0].strip()
    if not path_only:
        return None
    compact = re.sub(r"[\x00-\x20]+", "", path_only)
    if compact.startswith(("/", "//")) or _SCHEME_RE.match(compact):
        return None
    decoded = unquote(path_only)
    if "\x00" in decoded or "\\" in decoded or decoded.startswith("/"):
        return None

    segments: list[str] = [p for p in base_dir.split("/") if p] if base_dir else []
    for part in decoded.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not segments:
                return None  # Escapes archive root
            segments.pop()
        elif ":" in part:
            return None
        else:
            segments.append(part)
    if not segments:
        return None
    return "/".join(segments)


def _open_zip(source: Path | bytes) -> zipfile.ZipFile:
    target: Path | io.BytesIO = source if isinstance(source, Path) else io.BytesIO(source)
    try:
        zf = zipfile.ZipFile(target, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid EPUB archive") from exc
    if len(zf.infolist()) > MAX_ENTRIES:
        zf.close()
        raise EpubLimitError("EPUB archive has too many entries")
    return zf


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def _read_member_bounded(zf: zipfile.ZipFile, path: str, max_bytes: int = MAX_ITEM_BYTES) -> bytes:
    try:
        info = zf.getinfo(path)
    except KeyError as exc:
        raise FileNotFoundError(f"EPUB item not found: {path}") from exc
    if info.is_dir() or _is_symlink(info):
        raise FileNotFoundError(f"EPUB item is not a regular file: {path}")
    if info.file_size > max_bytes:
        raise EpubLimitError("EPUB item exceeds size limit")
    if (
        info.file_size > 1_048_576
        and info.compress_size > 0
        and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO
    ):
        raise EpubLimitError("EPUB item exceeds compression ratio limit")
    with zf.open(info, "r") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise EpubLimitError("EPUB item exceeds size limit")
    return data


def _parse_xml(raw: bytes) -> ET.Element:
    if len(raw) > MAX_XML_BYTES:
        raise EpubLimitError("EPUB XML metadata exceeds size limit")
    if _ENTITY_RE.search(raw):
        raise ValueError("XML entity declarations are not permitted")
    return ET.fromstring(raw)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _item_url(doc_id: str, path: str, fragment: str = "") -> str:
    url = f"/api/documents/{quote(doc_id, safe='')}/epub/item?path={quote(path, safe='/')}"
    if fragment:
        url += f"#{quote(fragment, safe='')}"
    return url


def _is_dangerous_scheme(value: str) -> bool:
    compact = re.sub(r"[\x00-\x20]+", "", value or "").lower()
    return compact.startswith(("javascript:", "vbscript:", "data:"))


def _is_external_url(value: str) -> bool:
    compact = re.sub(r"[\x00-\x20]+", "", value or "").lower()
    return compact.startswith("//") or bool(_SCHEME_RE.match(compact))


def sanitize_epub_css(css_text: str, doc_id: str, item_path: str) -> str:
    """Strip external loads and dangerous constructs from CSS, rewriting relative url()s."""
    base_dir = posixpath.dirname(item_path)
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    cleaned = _END_STYLE_RE.sub("", cleaned)
    cleaned = _CSS_ESCAPED_AT_RE.sub("", cleaned)

    safe_imports: list[str] = []

    def _rewrite_import(match: re.Match[str]) -> str:
        href = match.group(1) or match.group(2) or match.group(3) or ""
        resolved = resolve_epub_path(base_dir, href)
        if not resolved:
            return ""
        idx = len(safe_imports)
        safe_imports.append(f'@import url("{_item_url(doc_id, resolved)}");')
        return f"__EPUB_SAFE_IMPORT_{idx}__"

    cleaned = _CSS_IMPORT_RE.sub(_rewrite_import, cleaned)

    def _rewrite_url(match: re.Match[str]) -> str:
        raw_url = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not raw_url:
            return 'url("")'
        if _SAFE_DATA_IMAGE_RE.match(raw_url):
            return f'url("{raw_url}")'
        resolved = resolve_epub_path(base_dir, raw_url)
        if not resolved:
            return 'url("")'
        return f'url("{_item_url(doc_id, resolved)}")'

    cleaned = _CSS_URL_RE.sub(_rewrite_url, cleaned)
    cleaned = _CSS_DANGEROUS_RE.sub("invalid(", cleaned)
    for idx, stmt in enumerate(safe_imports):
        cleaned = cleaned.replace(f"__EPUB_SAFE_IMPORT_{idx}__", stmt)
    return cleaned


class _EpubHtmlSanitizer(HTMLParser):
    """Streaming HTML/XHTML sanitiser that strips active content and external resource loads."""

    def __init__(self, doc_id: str, item_path: str, is_svg: bool = False) -> None:
        super().__init__(convert_charrefs=False)
        self.doc_id = doc_id
        self.item_path = item_path
        self.base_dir = posixpath.dirname(item_path)
        self.is_svg = is_svg
        self._out: list[str] = []
        self._drop_depth = 0
        self._in_style = False
        self._style_buf: list[str] = []
        self._has_head = False

    def result(self) -> str:
        body = "".join(self._out)
        if self.is_svg:
            return body
        if not re.match(r"^\s*<!doctype\s", body, re.IGNORECASE):
            body = "<!DOCTYPE html>\n" + body
        return body

    def _sanitize_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> list[tuple[str, str]] | None:
        clean: list[tuple[str, str]] = []
        is_anchor = tag in ("a", "area")
        is_link = tag == "link"
        is_svg_href_tag = tag in ("image", "use", "feimage", "a") if self.is_svg else tag in ("image", "use")

        attr_map = {k.lower().strip(): (v or "") for k, v in attrs if k}

        # Only allow internal stylesheet <link> elements
        if is_link:
            rel = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "")
            if "stylesheet" not in rel:
                return None
            resolved = resolve_epub_path(self.base_dir, href)
            if not resolved:
                return None
            return [("rel", "stylesheet"), ("href", _item_url(self.doc_id, resolved))]

        external_anchor = False
        extra_attrs: list[tuple[str, str]] = []

        for raw_key, raw_val in attrs:
            if not raw_key:
                continue
            key = raw_key.lower().strip()
            val = raw_val or ""

            # Drop all event handlers and dangerous attributes
            if key.startswith("on") or key in ("srcdoc", "formaction", "dynsrc", "lowsrc", "ping", "action"):
                continue

            if key == "style":
                sanitized_css = sanitize_epub_css(val, self.doc_id, self.item_path)
                if sanitized_css.strip():
                    clean.append(("style", sanitized_css))
                continue

            if key == "srcset":
                rewritten_parts: list[str] = []
                for entry in val.split(","):
                    pieces = entry.strip().split()
                    if not pieces:
                        continue
                    resolved = resolve_epub_path(self.base_dir, pieces[0])
                    if resolved:
                        desc = " ".join(pieces[1:])
                        rewritten_parts.append(
                            f"{_item_url(self.doc_id, resolved)} {desc}".strip()
                        )
                if rewritten_parts:
                    clean.append(("srcset", ", ".join(rewritten_parts)))
                continue

            if key in _RESOURCE_ATTRS or (key == "href" and is_svg_href_tag and not is_anchor):
                if _SAFE_DATA_IMAGE_RE.match(val.strip()):
                    clean.append(("href" if key == "xlink:href" else key, val.strip()))
                    continue
                if key in ("href", "xlink:href") and val.strip().startswith("#"):
                    clean.append((key, val.strip()))
                    continue
                resolved = resolve_epub_path(self.base_dir, val)
                if resolved:
                    clean.append((key, _item_url(self.doc_id, resolved)))
                continue

            if key == "href" and is_anchor:
                trimmed = val.strip()
                if not trimmed or _is_dangerous_scheme(trimmed):
                    continue
                if trimmed.startswith("#"):
                    clean.append(("href", trimmed))
                    continue
                if _is_external_url(trimmed):
                    compact = re.sub(r"[\x00-\x20]+", "", trimmed).lower()
                    if compact.startswith(("http://", "https://", "mailto:")):
                        clean.append(("href", trimmed))
                        external_anchor = True
                    continue
                path_part, _, frag = trimmed.partition("#")
                resolved = resolve_epub_path(self.base_dir, path_part)
                if resolved:
                    clean.append(("href", _item_url(self.doc_id, resolved, frag)))
                    extra_attrs.append(("data-epub-path", resolved))
                    if frag:
                        extra_attrs.append(("data-epub-fragment", frag))
                continue

            clean.append((key, val))

        if external_anchor:
            clean = [(k, v) for k, v in clean if k not in ("target", "rel")]
            clean.append(("target", "_blank"))
            clean.append(("rel", "noopener noreferrer"))
        clean.extend(extra_attrs)
        return clean

    def _emit_start(self, tag: str, attrs: list[tuple[str, str | None]], self_closing: bool) -> None:
        tag_l = tag.lower().strip()
        if self._drop_depth > 0:
            if not self_closing and tag_l not in _VOID_TAGS:
                self._drop_depth += 1
            return
        if tag_l in _DROP_CONTENT_TAGS:
            if not self_closing:
                self._drop_depth = 1
            return
        if tag_l in _STRIP_ONLY_TAGS:
            return
        if tag_l == "style":
            self._in_style = True
            self._style_buf = []
            return

        sanitized = self._sanitize_attrs(tag_l, attrs)
        if sanitized is None:
            return

        attr_str = "".join(
            f' {html.escape(k, quote=True)}="{html.escape(v, quote=True)}"' for k, v in sanitized
        )
        if self_closing and (self.is_svg or tag_l in _VOID_TAGS):
            self._out.append(f"<{tag_l}{attr_str} />")
        elif self_closing and tag_l not in _VOID_TAGS:
            # In HTML5 mode, non-void self-closing tags like <div/> must emit an explicit end tag.
            self._out.append(f"<{tag_l}{attr_str}></{tag_l}>")
        else:
            self._out.append(f"<{tag_l}{attr_str}>")
            if tag_l == "head" and not self._has_head:
                self._has_head = True
                self._out.append('<meta charset="utf-8">')

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower().strip()
        if self._drop_depth > 0:
            if tag_l not in _VOID_TAGS:
                self._drop_depth = max(0, self._drop_depth - 1)
            return
        if tag_l in _STRIP_ONLY_TAGS or tag_l in _VOID_TAGS:
            return
        if tag_l == "style" and self._in_style:
            css_raw = "".join(self._style_buf)
            self._in_style = False
            self._style_buf = []
            safe_css = sanitize_epub_css(css_raw, self.doc_id, self.item_path)
            if safe_css.strip():
                self._out.append(f"<style>{safe_css}</style>")
            return
        self._out.append(f"</{tag_l}>")

    def handle_data(self, data: str) -> None:
        if self._drop_depth > 0:
            return
        if self._in_style:
            self._style_buf.append(data)
        else:
            self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        ref = f"&{name};"
        if self._in_style:
            self._style_buf.append(html.unescape(ref))
        else:
            self._out.append(ref)

    def handle_charref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        ref = f"&#{name};"
        if self._in_style:
            self._style_buf.append(html.unescape(ref))
        else:
            self._out.append(ref)

    def handle_comment(self, data: str) -> None:
        # Strip comments to avoid conditional-comment / parser-differential bypasses.
        return

    def handle_pi(self, data: str) -> None:
        return


def sanitize_epub_html(raw: bytes, doc_id: str, item_path: str, is_svg: bool = False) -> bytes:
    """Sanitise untrusted EPUB XHTML/HTML/SVG into safe markup."""
    text = raw.decode("utf-8", errors="replace")
    text = _XML_DECL_RE.sub("", text)
    parser = _EpubHtmlSanitizer(doc_id=doc_id, item_path=item_path, is_svg=is_svg)
    parser.feed(text)
    parser.close()
    return parser.result().encode("utf-8")


def _extract_toc_from_nav(zf: zipfile.ZipFile, nav_path: str) -> list[dict[str, Any]]:
    try:
        raw = _read_member_bounded(zf, nav_path, max_bytes=MAX_XML_BYTES)
    except (FileNotFoundError, EpubLimitError):
        return []
    nav_dir = posixpath.dirname(nav_path)
    entries: list[dict[str, Any]] = []

    try:
        root = _parse_xml(raw)
    except ET.ParseError:
        # Fallback for HTML5 nav documents that aren't strict XML
        text = raw.decode("utf-8", errors="replace")
        for match in re.finditer(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', text, re.IGNORECASE | re.DOTALL):
            href = html.unescape(match.group(1)).strip()
            label = re.sub(r"<[^>]+>", "", match.group(2))
            label = " ".join(html.unescape(label).split())
            if not label:
                continue
            path_part, _, frag = href.partition("#")
            resolved = resolve_epub_path(nav_dir, path_part)
            if resolved:
                entries.append({"title": label, "path": resolved, "fragment": frag, "level": 1})
        return entries

    # Prefer <nav epub:type="toc"> if present
    toc_nav: ET.Element | None = None
    for el in root.iter():
        if _local(el.tag).lower() == "nav":
            types = " ".join(v for k, v in el.attrib.items() if _local(k).lower() in ("type", "role")).lower()
            if "toc" in types.split():
                toc_nav = el
                break
    container = toc_nav if toc_nav is not None else root

    def walk(node: ET.Element, depth: int) -> None:
        tag = _local(node.tag).lower()
        if tag == "a":
            href = (node.attrib.get("href") or "").strip()
            label = " ".join("".join(node.itertext()).split())
            if href and label:
                path_part, _, frag = href.partition("#")
                resolved = resolve_epub_path(nav_dir, path_part)
                if resolved:
                    entries.append({"title": label, "path": resolved, "fragment": frag, "level": max(1, depth)})
            return
        next_depth = depth + 1 if tag in ("ol", "ul") else depth
        for child in node:
            walk(child, next_depth)

    walk(container, 0)
    return entries


def _extract_toc_from_ncx(zf: zipfile.ZipFile, ncx_path: str) -> list[dict[str, Any]]:
    try:
        raw = _read_member_bounded(zf, ncx_path, max_bytes=MAX_XML_BYTES)
        root = _parse_xml(raw)
    except (FileNotFoundError, EpubLimitError, ValueError, ET.ParseError):
        return []
    ncx_dir = posixpath.dirname(ncx_path)
    entries: list[dict[str, Any]] = []

    def walk(node: ET.Element, depth: int) -> None:
        for child in node:
            if _local(child.tag) == "navPoint":
                label = ""
                src = ""
                for sub in child:
                    sname = _local(sub.tag)
                    if sname == "navLabel":
                        for t in sub:
                            if _local(t.tag) == "text" and t.text:
                                label = " ".join(t.text.split())
                                break
                    elif sname == "content":
                        src = (sub.attrib.get("src") or "").strip()
                if label and src:
                    path_part, _, frag = src.partition("#")
                    resolved = resolve_epub_path(ncx_dir, path_part)
                    if resolved:
                        entries.append({"title": label, "path": resolved, "fragment": frag, "level": depth})
                walk(child, depth + 1)
            elif _local(child.tag) == "navMap":
                walk(child, 1)

    walk(root, 1)
    return entries


def read_epub_manifest(epub_source: Path | bytes) -> dict[str, Any]:
    """Parse an EPUB archive and return its spine chapters, TOC, and proportional weights."""
    with _open_zip(epub_source) as zf:
        container_raw = _read_member_bounded(zf, "META-INF/container.xml", max_bytes=MAX_XML_BYTES)
        container_xml = _parse_xml(container_raw)

        opf_path: str | None = None
        for el in container_xml.iter():
            if _local(el.tag) == "rootfile":
                fp = (el.attrib.get("full-path") or "").strip()
                if fp:
                    opf_path = resolve_epub_path("", fp)
                    break
        if not opf_path:
            raise ValueError("EPUB has no package rootfile")

        opf_raw = _read_member_bounded(zf, opf_path, max_bytes=MAX_XML_BYTES)
        opf_xml = _parse_xml(opf_raw)
        opf_dir = posixpath.dirname(opf_path)

        book_title = ""
        manifest: dict[str, dict[str, str]] = {}
        nav_path: str | None = None
        ncx_path: str | None = None
        spine_refs: list[str] = []
        spine_toc_id = ""

        for el in opf_xml.iter():
            tag = _local(el.tag)
            if tag == "title" and not book_title and el.text and el.text.strip():
                book_title = " ".join(el.text.split())
            elif tag == "manifest":
                for item in el:
                    if _local(item.tag) != "item":
                        continue
                    item_id = (item.attrib.get("id") or "").strip()
                    href = (item.attrib.get("href") or "").strip()
                    media_type = (item.attrib.get("media-type") or "").strip()
                    props = (item.attrib.get("properties") or "").strip().split()
                    if not item_id or not href:
                        continue
                    resolved = resolve_epub_path(opf_dir, href)
                    if not resolved:
                        continue
                    manifest[item_id] = {"path": resolved, "media_type": media_type}
                    if "nav" in props and not nav_path:
                        nav_path = resolved
                    if media_type == "application/x-dtbncx+xml" and not ncx_path:
                        ncx_path = resolved
            elif tag == "spine":
                spine_toc_id = (el.attrib.get("toc") or "").strip()
                for ref in el:
                    if _local(ref.tag) == "itemref":
                        idref = (ref.attrib.get("idref") or "").strip()
                        if idref:
                            spine_refs.append(idref)

        if not ncx_path and spine_toc_id and spine_toc_id in manifest:
            ncx_path = manifest[spine_toc_id]["path"]

        # Extract TOC (EPUB 2 NCX or EPUB 3 nav, preferring whichever has entries)
        raw_toc: list[dict[str, Any]] = []
        if nav_path:
            raw_toc = _extract_toc_from_nav(zf, nav_path)
        if not raw_toc and ncx_path:
            raw_toc = _extract_toc_from_ncx(zf, ncx_path)

        title_by_path: dict[str, str] = {}
        title_by_basename: dict[str, str] = {}
        for entry in raw_toc:
            title_by_path.setdefault(entry["path"], entry["title"])
            title_by_basename.setdefault(posixpath.basename(entry["path"]), entry["title"])

        zip_sizes: dict[str, int] = {
            info.filename: max(info.file_size, 1)
            for info in zf.infolist()
            if not info.is_dir() and not _is_symlink(info)
        }

        chapters: list[dict[str, Any]] = []
        chapter_by_path: dict[str, int] = {}
        for idref in spine_refs:
            item = manifest.get(idref)
            if not item:
                continue
            path = item["path"]
            if path not in zip_sizes:
                continue
            idx = len(chapters)
            ch_title = (
                title_by_path.get(path)
                or title_by_basename.get(posixpath.basename(path))
                or f"Section {idx + 1}"
            )
            chapters.append({
                "index": idx,
                "path": path,
                "title": ch_title,
                "size": zip_sizes[path],
                "fraction": 0.0,
            })
            chapter_by_path.setdefault(path, idx)

        if not chapters:
            raise ValueError("EPUB has no readable chapters")

        total_size = sum(c["size"] for c in chapters)
        cumulative = 0
        for ch in chapters:
            ch["fraction"] = cumulative / total_size if total_size > 0 else 0.0
            cumulative += ch["size"]

        toc: list[dict[str, Any]] = []
        for entry in raw_toc:
            ch_idx = chapter_by_path.get(entry["path"])
            if ch_idx is None:
                continue
            toc.append({
                "title": entry["title"],
                "chapter": ch_idx,
                "path": entry["path"],
                "fragment": entry["fragment"],
                "level": entry["level"],
            })

        return {
            "title": book_title,
            "chapters": chapters,
            "toc": toc,
            "total_size": total_size,
        }


def read_epub_item(epub_source: Path | bytes, doc_id: str, raw_path: str) -> tuple[bytes, str]:
    """Read and sanitise a single EPUB archive member. Returns (content_bytes, media_type)."""
    path = validate_item_path(raw_path)
    ext = posixpath.splitext(path)[1].lower()
    if ext in _BLOCKED_EXTS:
        raise EpubPathError("Script files cannot be served from EPUB archives")

    with _open_zip(epub_source) as zf:
        raw = _read_member_bounded(zf, path, max_bytes=MAX_ITEM_BYTES)

    media_type = _MIME_BY_EXT.get(ext, "application/octet-stream")
    if ext in _HTML_EXTS:
        return sanitize_epub_html(raw, doc_id=doc_id, item_path=path, is_svg=False), media_type
    if ext == ".svg":
        return sanitize_epub_html(raw, doc_id=doc_id, item_path=path, is_svg=True), media_type
    if ext == ".css":
        css = sanitize_epub_css(raw.decode("utf-8", errors="replace"), doc_id=doc_id, item_path=path)
        return css.encode("utf-8"), media_type
    return raw, media_type
