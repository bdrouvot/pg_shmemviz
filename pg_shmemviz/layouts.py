"""Structure-layout and scalar decoding helpers."""

from __future__ import division

import math
import struct


def covered_ranges(layout):
    """Return merged byte ranges covered by fields in a struct or union."""
    size = int(layout.get("size") or 0)
    ranges = []
    for field in layout.get("fields", []):
        start = max(0, int(field.get("offset") or 0))
        field_size = int(field.get("size") or 0)
        end = min(size, start + field_size)
        if end > start:
            ranges.append((start, end))
    ranges.sort()
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def padding_ranges(layout):
    """Infer compiler padding from exact DWARF field offsets."""
    size = int(layout.get("size") or 0)
    cursor = 0
    result = []
    for start, end in covered_ranges(layout) + [(size, size)]:
        if cursor < start:
            result.append({"offset": cursor, "size": start - cursor})
        cursor = max(cursor, end)
    return result


def enrich_layouts(document):
    for layout in document.get("layouts", {}).values():
        layout["padding"] = padding_ranges(layout)
    return document


def _integer_value(data, byte_order, signed):
    return int.from_bytes(data, byteorder=byte_order, signed=signed)


def _ascii_preview(data, maximum=64):
    clipped = data[:maximum]
    text = "".join(chr(value) if 32 <= value <= 126 else "." for value in clipped)
    if len(data) > maximum:
        text += "..."
    return text


def decode_value(data, descriptor, byte_order, base_address=0, segment_size=0):
    """Format a field value without claiming semantic consistency."""
    kind = descriptor.get("kind", "other")
    size = len(data)

    if kind == "array":
        element = descriptor.get("element", {})
        if element.get("name") in ("char", "signed char", "unsigned char"):
            return {
                "display": '"%s"' % _ascii_preview(data),
                "ascii": _ascii_preview(data),
            }
        count = descriptor.get("count")
        return {
            "display": "%s elements" % count if count is not None else "array"
        }

    if not size:
        return {"display": "0 bytes"}

    if kind in ("integer", "boolean", "enum") and size <= 8:
        value = _integer_value(data, byte_order, descriptor.get("signed", False))
        if kind == "boolean":
            display = "true" if value else "false"
        elif kind == "enum":
            display = descriptor.get("values", {}).get(str(value), str(value))
        else:
            display = str(value)
        return {"display": display, "numeric": value}

    if kind == "pointer" and size <= 8:
        value = _integer_value(data, byte_order, False)
        result = {"display": "0x%0*X" % (size * 2, value), "numeric": value}
        if base_address <= value < base_address + segment_size:
            result["target_offset"] = value - base_address
        return result

    if kind == "float" and size in (4, 8):
        code = "f" if size == 4 else "d"
        prefix = "<" if byte_order == "little" else ">"
        value = struct.unpack(prefix + code, data)[0]
        display = repr(value) if math.isfinite(value) else str(value)
        return {"display": display, "numeric": value}

    if kind in ("struct", "union"):
        return {"display": descriptor.get("layout") or descriptor.get("name", kind)}

    return {"display": "%d bytes" % size}
