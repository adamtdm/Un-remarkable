"""Reader for the little-endian, top-left-origin .lines v3 and v5 formats."""

import io
import math
import struct
from collections.abc import Iterator

from rmscene import scene_items as si

V3 = b"reMarkable .lines file, version=3"
V5 = b"reMarkable .lines file, version=5"


def legacy_lines(data: bytes) -> Iterator[si.Line]:
    """Yield strokes in layer order, using the same pen model as v6."""
    source = io.BytesIO(data)
    source.seek(43)

    def read(fmt: str) -> tuple:
        record = struct.Struct("<" + fmt)
        raw = source.read(record.size)
        if len(raw) != record.size:
            raise ValueError("Truncated legacy notebook page")
        return record.unpack(raw)

    def count(limit: int) -> int:
        (n,) = read("I")
        if n > limit:
            raise ValueError("Invalid legacy notebook count")
        return n

    header = "II4xf4x" if data.startswith(V5) else "II4xf"
    for _ in range(count(64)):
        for _ in range(count(100_000)):
            tool, color, thickness = read(header)
            if not math.isfinite(thickness):
                raise ValueError("Invalid legacy stroke width")
            points = []
            for _ in range(count(200_000)):
                values = read("6f")
                if not all(map(math.isfinite, values)):
                    raise ValueError("Invalid legacy stroke point")
                x, y, speed, direction, width, pressure = values
                points.append(si.Point(x, y, speed, direction, width, min(1, max(0, pressure))))
            if points:
                yield si.Line(
                    si.PenColor._value2member_map_.get(color, si.PenColor.BLACK),
                    si.Pen._value2member_map_.get(tool, si.Pen.BALLPOINT_1),
                    points, thickness, 0,
                )
