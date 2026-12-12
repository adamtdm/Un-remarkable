"""Renders reMarkable .rm v3/v5 lines and v6 scene files to SVG vector graphics."""

from __future__ import annotations

import base64
import io
import logging
import math
import re
import struct
from typing import BinaryIO
from xml.sax.saxutils import escape

from rmscene import CrdtId, SceneTree, read_tree
from rmscene import scene_items as si
from rmscene.scene_stream import UnreadableBlock, read_blocks
from rmscene.text import TextDocument

from rmcompanion.render.legacy import V3, V5, legacy_lines
from rmcompanion.render.writing_tools import create_pen

logger = logging.getLogger(__name__)

# Standard reMarkable dimensions
RM2_WIDTH = 1404
RM2_HEIGHT = 1872
RM_PRO_WIDTH = 1620
RM_PRO_HEIGHT = 2160

TEXT_TOP_Y = -88
LINE_HEIGHTS = {
    si.ParagraphStyle.PLAIN: 70,
    si.ParagraphStyle.BULLET: 45,
    si.ParagraphStyle.BULLET2: 45,
    si.ParagraphStyle.BOLD: 70,
    si.ParagraphStyle.HEADING: 140,
    si.ParagraphStyle.CHECKBOX: 45,
    si.ParagraphStyle.CHECKBOX_CHECKED: 45,
}


def build_anchor_map(text_item: si.Text | None, default_height: int) -> dict[CrdtId, float]:
    """Map text anchor CRDT IDs to vertical y coordinates."""
    anchor_map: dict[CrdtId, float] = {}

    if text_item is not None:
        try:
            doc = TextDocument.from_scene_item(text_item)
            ypos = float(text_item.pos_y + TEXT_TOP_Y)
            top_y = ypos
            for p in doc.contents:
                anchor_map[p.start_id] = ypos
                for sub in p.contents:
                    for k in sub.i:
                        anchor_map[k] = ypos
                lh = LINE_HEIGHTS.get(p.style.value, 70)
                ypos += lh
            bottom_y = ypos

            anchor_map[CrdtId(0, 281474976710654)] = top_y
            anchor_map[CrdtId(0, 281474976710655)] = bottom_y
            return anchor_map
        except Exception as e:
            logger.warning("Failed to build text anchors: %s", e)

    anchor_map[CrdtId(0, 281474976710654)] = 0.0
    anchor_map[CrdtId(0, 281474976710655)] = float(default_height)
    return anchor_map


def get_group_anchor(group: si.Group, anchor_map: dict[CrdtId, float]) -> tuple[float, float]:
    ax = 0.0
    ay = 0.0
    if group.anchor_id is not None:
        if group.anchor_origin_x is not None:
            ax = float(group.anchor_origin_x.value)
        if group.anchor_id.value in anchor_map:
            ay = anchor_map[group.anchor_id.value]
    return ax, ay


class _Tags:
    """Minimal reader for the tagged values inside an rmscene block body."""

    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def varuint(self) -> int:
        result = shift = 0
        while True:
            b = self.data[self.pos]
            self.pos += 1
            result |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return result

    def tag(self, index: int, kind: int) -> bool:
        """Consume the tag if the next value is (index, kind)."""
        if self.pos >= len(self.data):
            return False
        start = self.pos
        if self.varuint() == (index << 4) | kind:
            return True
        self.pos = start
        return False

    def crdt_id(self, index: int) -> CrdtId:
        assert self.tag(index, 0xF)
        part1 = self.data[self.pos]
        self.pos += 1
        return CrdtId(part1, self.varuint())

    def u32(self) -> int:
        (v,) = struct.unpack_from("<I", self.data, self.pos)
        self.pos += 4
        return v

    def subblock(self, index: int) -> int:
        """Enter a subblock and return its end offset."""
        assert self.tag(index, 0xC)
        length = self.u32()
        return self.pos + length


# Image file names referenced by the image definition block (type 14), keyed by its 16-byte ID.
_IMAGE_DEF = re.compile(rb"(.{16})\x1c.{4}\x1f.{2,10}?\x2c.{4}.{1,2}\x01([0-9A-Za-z_.-]+\.(?:png|jpe?g))", re.DOTALL)


def read_page_images(rm_bytes: bytes) -> list[dict]:
    """Find pasted images (the Capture tool, Meeting Notes icons) on a page.

    rmscene 0.8 skips these blocks, so they are decoded here: block 14 maps an image ID to
    its file name, and block 15 places that image as a scene item (a textured quad in its
    parent group's coordinates). Returns [{"parent", "file", "x", "y", "w", "h"}].
    """
    names: dict[bytes, str] = {}
    items: dict[CrdtId, dict | None] = {}
    for block in read_blocks(io.BytesIO(rm_bytes)):
        if not isinstance(block, UnreadableBlock):
            continue
        kind = block.info.block_type
        if kind == 14:
            for m in _IMAGE_DEF.finditer(block.data):
                names[m.group(1)] = m.group(2).decode("ascii")
        elif kind == 15:
            try:
                r = _Tags(block.data)
                parent = r.crdt_id(1)
                item_id = r.crdt_id(2)
                r.crdt_id(3)
                r.crdt_id(4)
                assert r.tag(5, 0x4)
                deleted = r.u32()
                if deleted or not r.tag(6, 0xC):
                    items[item_id] = None
                    continue
                r.u32()
                r.pos += 1  # item type
                end = r.subblock(1)
                r.crdt_id(1)
                ref_end = r.subblock(2)
                image_ref = r.data[r.pos : ref_end]
                r.pos = end
                r.crdt_id(2)
                r.subblock(3)
                count = r.varuint()
                floats = struct.unpack_from(f"<{count}f", r.data, r.pos)
                xs, ys = floats[0::4], floats[1::4]
                items[item_id] = {
                    "parent": parent,
                    "ref": image_ref,
                    "x": min(xs),
                    "y": min(ys),
                    "w": max(xs) - min(xs),
                    "h": max(ys) - min(ys),
                }
            except (AssertionError, IndexError, struct.error) as e:
                logger.debug("Skipping unreadable image block: %s", e)
    out = []
    for item in items.values():
        if item and item["ref"] in names and item["w"] > 0 and item["h"] > 0:
            item["file"] = names[item.pop("ref")]
            out.append(item)
    return out


def _dark_image(data: bytes) -> bytes:
    """Invert an image's lightness but keep its hues (HSL L -> 1-L), into the reader's dark range."""
    import numpy as np
    import pymupdf

    pix = pymupdf.Pixmap(data)
    if pix.colorspace and pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    n = pix.n
    px = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, n).astype(np.int32)
    rgb = px[..., :3]
    shift = 255 - rgb.max(axis=2, keepdims=True) - rgb.min(axis=2, keepdims=True)
    px[..., :3] = ((rgb + shift) * 220 // 255 + 24).clip(0, 255)
    out = pymupdf.Pixmap(pymupdf.csRGB, pix.width, pix.height, px.astype(np.uint8).tobytes(), bool(pix.alpha))
    return out.tobytes("png")


def extended_height(frame: int, bottom: float) -> int:
    """Leave 120 units below content, extending by thirds of a tablet frame."""
    steps = max(0, math.ceil((bottom + 120 - frame) * 3 / frame))
    return frame + round(steps * frame / 3)


def render_rm_to_svg(
    rm_data: bytes | BinaryIO,
    dark_mode: bool = False,
    include_background: bool = True,
    target_width: int | None = None,
    target_height: int | None = None,
    images: dict[str, bytes] | None = None,
    clip_to_page: bool = False,
) -> str:
    """Parse .rm binary data and render complete SVG string.

    `images` maps pasted image file names (from the document's page folder) to their bytes.
    When `clip_to_page` is False and `target_height` is not fixed (native notebooks), the SVG
    height expands automatically to fit vertically scrolled infinite-canvas content.
    """
    if not isinstance(rm_data, bytes):
        rm_data = rm_data.read()

    legacy = rm_data.startswith((V3, V5))
    tree = SceneTree() if legacy else read_tree(io.BytesIO(rm_data))
    page_images = read_page_images(rm_data) if images and not legacy else []

    # Only horizontal ink outside the RM2 frame indicates a wider tablet.
    paper = getattr(tree.scene_info, "paper_size", None)
    if not paper or min(paper) <= 0:
        paper = (RM_PRO_WIDTH, RM_PRO_HEIGHT) if clip_to_page and not legacy else (RM2_WIDTH, RM2_HEIGHT)
    if not target_width and paper[0] <= RM2_WIDTH and any(
        abs(p.x) > 706 for line in tree.walk() if isinstance(line, si.Line) for p in line.points
    ):
        paper = (RM_PRO_WIDTH, RM_PRO_HEIGHT)
    width = target_width or paper[0]
    base_height = target_height or paper[1]

    half_w = width // 2
    bg_color = "#18181b" if dark_mode else "#ffffff"
    text_color = "#f4f4f5" if dark_mode else "#18181b"

    anchor_map = build_anchor_map(tree.root_text, base_height)
    max_y = 0.0

    # 1. Render typed text into buffer first so we can measure vertical extent
    typed_buf = io.StringIO()
    if tree.root_text is not None:
        try:
            doc = TextDocument.from_scene_item(tree.root_text)
            y_offset = float(tree.root_text.pos_y + TEXT_TOP_Y)
            text_x = float(tree.root_text.pos_x)

            typed_buf.write('  <g class="rm-typed-text">\n')
            for p in doc.contents:
                y_offset += LINE_HEIGHTS.get(p.style.value, 70)
                raw_str = str(p).strip()
                if not raw_str:
                    continue
                max_y = max(max_y, y_offset)

                escaped = escape(raw_str)

                if p.style.value == si.ParagraphStyle.HEADING:
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-heading">{escaped}</text>\n')
                elif p.style.value == si.ParagraphStyle.BOLD:
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-bold">{escaped}</text>\n')
                elif p.style.value in (si.ParagraphStyle.BULLET, si.ParagraphStyle.BULLET2):
                    typed_buf.write(f'    <circle cx="{text_x - 20:.1f}" cy="{y_offset - 8:.1f}" r="4" fill="{text_color}"/>\n')
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-bullet">{escaped}</text>\n')
                elif p.style.value == si.ParagraphStyle.CHECKBOX:
                    # Unchecked box
                    typed_buf.write(f'    <rect x="{text_x - 30:.1f}" y="{y_offset - 20:.1f}" width="18" height="18" rx="3" fill="none" stroke="{text_color}" stroke-width="2"/>\n')
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-checkbox">{escaped}</text>\n')
                elif p.style.value == si.ParagraphStyle.CHECKBOX_CHECKED:
                    # Checked box
                    typed_buf.write(f'    <rect x="{text_x - 30:.1f}" y="{y_offset - 20:.1f}" width="18" height="18" rx="3" fill="none" stroke="{text_color}" stroke-width="2"/>\n')
                    typed_buf.write(f'    <path d="M {text_x - 27:.1f} {y_offset - 11:.1f} L {text_x - 22:.1f} {y_offset - 6:.1f} L {text_x - 15:.1f} {y_offset - 16:.1f}" fill="none" stroke="{text_color}" stroke-width="2.5" stroke-linecap="round"/>\n')
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-checkbox" text-decoration="line-through">{escaped}</text>\n')
                else:
                    typed_buf.write(f'    <text x="{text_x:.1f}" y="{y_offset:.1f}" class="rm-plain">{escaped}</text>\n')
            typed_buf.write('  </g>\n')
        except Exception as e:
            logger.warning("Error rendering typed text: %s", e)

    # 2. Render stroke ink (into a buffer, so pasted images can go underneath it and max_y is measured)
    ink = io.StringIO()
    group_offsets: dict[CrdtId, tuple[float, float]] = {}

    def draw_group(group: si.Group, cur_ax: float, cur_ay: float) -> None:
        nonlocal max_y
        gx, gy = get_group_anchor(group, anchor_map)
        total_ax = cur_ax + gx
        total_ay = cur_ay + gy
        group_offsets[group.node_id] = (total_ax, total_ay)

        for child_id in group.children:
            child = group.children[child_id]
            if isinstance(child, si.Group):
                draw_group(child, total_ax, total_ay)
            elif isinstance(child, si.Line):
                draw_line(child, total_ax, total_ay)
            elif isinstance(child, si.GlyphRange):
                for rect in child.rectangles:
                    max_y = max(max_y, total_ay + rect.y + rect.h)

    def draw_line(line: si.Line, ax: float, ay: float) -> None:
        nonlocal max_y
        if not line.points:
            return

        pen = create_pen(
            line.tool.value,
            line.color.value,
            line.thickness_scale,
            explicit_rgba=line.color_rgba,
            dark_mode=dark_mode,
        )

        if pen.base_opacity <= 0.001:
            return

        blend_style = f"mix-blend-mode:{pen.mix_blend_mode};" if pen.mix_blend_mode != "normal" else ""
        points = line.points
        for p in points:
            max_y = max(max_y, p.y + ay)

        seg_len = pen.segment_length

        # Split into segments according to pen sensitivity
        for i in range(0, len(points), seg_len):
            chunk = points[i : i + seg_len + 1]
            if not chunk:
                continue

            pt = chunk[0]
            w = pen.get_segment_width(pt.speed, pt.direction, pt.width, pt.pressure, pen.base_width)
            col = pen.get_segment_color(pt.speed, pt.direction, pt.width, pt.pressure, pen.base_width)
            op = pen.get_segment_opacity(pt.speed, pt.direction, pt.width, pt.pressure, pen.base_width)

            pts_str = " ".join(f"{(p.x + ax):.1f},{(p.y + ay):.1f}" for p in chunk)
            ink.write(
                f'    <polyline fill="none" stroke="{col}" stroke-width="{w:.2f}" opacity="{op:.2f}" '
                f'stroke-linecap="{pen.stroke_linecap}" stroke-linejoin="round" '
                f'style="{blend_style}" points="{pts_str}" />\n'
            )

    if legacy:
        # Legacy coordinates start at the left edge, including on PDF overlays.
        ink.write(f'    <g transform="translate({-half_w} 0) scale({width / RM2_WIDTH} {base_height / RM2_HEIGHT})">\n')
        for line in legacy_lines(rm_data):
            draw_line(line, 0, 0)
        ink.write('    </g>\n')
    else:
        draw_group(tree.root, 0.0, 0.0)

    # 3. Pasted images, then the ink drawn over them
    images_buf = io.StringIO()
    for img in page_images:
        data = images.get(img["file"]) if images else None
        if not data:
            continue
        ax, ay = group_offsets.get(img["parent"], (0.0, 0.0))
        img_bottom = img["y"] + ay + img["h"]
        max_y = max(max_y, img_bottom)
        if dark_mode:
            try:
                data = _dark_image(data)
            except Exception as e:
                logger.warning("Could not darken pasted image %s: %s", img["file"], e)
        mime = "image/jpeg" if data.startswith(b"\xff\xd8") else "image/png"
        images_buf.write(
            f'  <image href="data:{mime};base64,{base64.b64encode(data).decode("ascii")}" '
            f'x="{img["x"] + ax:.1f}" y="{img["y"] + ay:.1f}" width="{img["w"]:.1f}" height="{img["h"]:.1f}" '
            f'preserveAspectRatio="none"/>\n'
        )

    height = base_height
    if not clip_to_page and target_height is None:
        height = extended_height(base_height, max_y)

    viewbox = f"{-half_w} 0 {width} {height}"
    out = io.StringIO()
    out.write(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewbox}" width="{width}" height="{height}">\n')

    # SVG styling
    out.write(f"""  <style>
    text {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }}
    .rm-plain {{ font-size: 26px; fill: {text_color}; }}
    .rm-bold {{ font-size: 28px; font-weight: bold; fill: {text_color}; }}
    .rm-heading {{ font-size: 42px; font-weight: bold; fill: {text_color}; }}
    .rm-bullet {{ font-size: 26px; fill: {text_color}; }}
    .rm-checkbox {{ font-size: 26px; fill: {text_color}; }}
  </style>\n""")

    if include_background:
        out.write(f'  <rect x="{-half_w}" y="0" width="{width}" height="{height}" fill="{bg_color}"/>\n')

    out.write(typed_buf.getvalue())
    out.write(images_buf.getvalue())
    out.write('  <g class="rm-drawing">\n')
    out.write(ink.getvalue())
    out.write('  </g>\n')
    out.write('</svg>\n')
    return out.getvalue()
