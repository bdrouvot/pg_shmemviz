"""Helpers for captured OS-page NUMA placement."""

from __future__ import division


def distribution(metadata, segment_id, offset, size):
    """Return NUMA byte totals for the covered part of a segment range."""
    if not metadata or not metadata.get("captured") or size <= 0:
        return None

    page_size = int(metadata.get("page_size") or 0)
    if page_size <= 0:
        return None

    requested_start = int(offset)
    requested_end = requested_start + int(size)
    totals = {}
    covered = 0
    unknown = 0

    for item in metadata.get("ranges", []):
        if item.get("segment", "main") != segment_id:
            continue
        range_start = int(item.get("offset") or 0)
        range_end = range_start + int(item.get("size") or 0)
        start = max(requested_start, range_start)
        end = min(requested_end, range_end)
        if end <= start:
            continue

        page_offset = int(item.get("page_offset") or 0)
        nodes = item.get("nodes") or []
        first_page = max(0, (start - page_offset) // page_size)
        last_page = (end - 1 - page_offset) // page_size
        for index in range(first_page, last_page + 1):
            page_start = page_offset + index * page_size
            overlap_start = max(start, page_start)
            overlap_end = min(end, page_start + page_size)
            length = max(0, overlap_end - overlap_start)
            if not length:
                continue
            covered += length
            node = nodes[index] if index < len(nodes) else None
            if node is None:
                unknown += length
            else:
                node = int(node)
                totals[node] = totals.get(node, 0) + length

    if not covered:
        return None
    return {
        "covered_bytes": covered,
        "unknown_bytes": unknown,
        "nodes": [
            {"node": node, "bytes": totals[node]}
            for node in sorted(totals)
        ],
    }


def node_at(metadata, segment_id, offset):
    result = distribution(metadata, segment_id, offset, 1)
    if not result or result["unknown_bytes"]:
        return None
    nodes = result["nodes"]
    return nodes[0]["node"] if len(nodes) == 1 else None
