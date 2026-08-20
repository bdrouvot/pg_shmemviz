"""Matching and byte-level comparison for two pg_shmemviz snapshots."""

from __future__ import division

from collections import defaultdict
import os
import re

from .snapshot import SnapshotError


COMPARE_CHUNK_SIZE = 1024 * 1024


class SnapshotComparison(object):
    def __init__(self, before, after):
        self.before = before
        self.after = after
        self._validate_compatibility()
        self.segment_pairs = []
        self.segment_pair_by_source = {"before": {}, "after": {}}
        self._match_segments()
        self.allocation_pairs = []
        self.allocation_pairs_by_id = {}
        self.allocation_pair_by_source = {"before": {}, "after": {}}
        self._match_allocations()

    def _validate_compatibility(self):
        before_manifest = self.before.manifest
        after_manifest = self.after.manifest
        if before_manifest["schema_version"] != after_manifest["schema_version"]:
            raise SnapshotError(
                "snapshots use different snapshot schema versions"
            )

        before_snapshot = before_manifest.get("snapshot", {})
        after_snapshot = after_manifest.get("snapshot", {})
        checks = (
            ("byte order", before_snapshot.get("byte_order", "little"),
             after_snapshot.get("byte_order", "little")),
            ("pointer size", before_snapshot.get("pointer_size"),
             after_snapshot.get("pointer_size")),
            ("WAL block size", before_snapshot.get("wal_block_size"),
             after_snapshot.get("wal_block_size")),
            ("server ABI", before_snapshot.get("server_version_num"),
             after_snapshot.get("server_version_num")),
            ("server version", before_snapshot.get("server_version"),
             after_snapshot.get("server_version")),
            (
                "layout schema",
                self.before.layout_document.get("schema_version"),
                self.after.layout_document.get("schema_version"),
            ),
        )
        for label, before_value, after_value in checks:
            if before_value != after_value:
                raise SnapshotError(
                    "snapshots have incompatible %s (%r versus %r)"
                    % (label, before_value, after_value)
                )
        if self.before.layouts != self.after.layouts:
            raise SnapshotError(
                "snapshots have incompatible structure layouts"
            )

    @staticmethod
    def _source_segment(segment):
        return {
            key: value
            for key, value in segment.items()
            if key not in ("path", "base_address_int")
        }

    @staticmethod
    def _segment_sort_key(segment):
        return (
            int(segment.get("size") or 0),
            int(segment.get("handle") or 0),
            segment.get("id") or "",
        )

    @staticmethod
    def _segment_role(snapshot, segment):
        segment_id = segment["id"]
        allocations = [
            allocation
            for allocation in snapshot.allocations
            if allocation.get("segment", "main") == segment_id
        ]
        if any(
            allocation.get("pgstats_role")
            for allocation in allocations
        ):
            return "pgstats"
        if segment.get("registry_name"):
            return "dsm-registry:%s:%s" % (
                segment.get("registry_type"),
                segment.get("registry_name"),
            )
        extent = next(
            (
                allocation
                for allocation in allocations
                if allocation.get("segment_extent")
            ),
            None,
        )
        overlay_type = (extent or {}).get("overlay", {}).get("type")
        return overlay_type or segment.get("kind") or "dsm"

    def _add_segment_pair(self, before_segment, after_segment):
        changes = []
        if before_segment is None:
            status = "added"
        elif after_segment is None:
            status = "removed"
        else:
            if int(before_segment["size"]) != int(after_segment["size"]):
                changes.append("resized")
            if (
                before_segment.get("base_address")
                != after_segment.get("base_address")
            ):
                changes.append("moved")
            status = "changed" if changes else "unchanged"
        identifier = len(self.segment_pairs)
        pair = {
            "id": identifier,
            "status": status,
            "changes": changes,
            "kind": (
                (after_segment or before_segment).get("kind") or "dsm"
            ),
            "before": (
                self._source_segment(before_segment)
                if before_segment is not None
                else None
            ),
            "after": (
                self._source_segment(after_segment)
                if after_segment is not None
                else None
            ),
        }
        self.segment_pairs.append(pair)
        if before_segment is not None:
            self.segment_pair_by_source["before"][before_segment["id"]] = pair
        if after_segment is not None:
            self.segment_pair_by_source["after"][after_segment["id"]] = pair

    def _match_segments(self):
        unmatched_before = {
            segment["id"]: segment for segment in self.before.segments
        }
        unmatched_after = {
            segment["id"]: segment for segment in self.after.segments
        }

        for kind in ("main", "dsm-control"):
            before_segment = next(
                (
                    segment
                    for segment in unmatched_before.values()
                    if segment.get("kind") == kind
                ),
                None,
            )
            after_segment = next(
                (
                    segment
                    for segment in unmatched_after.values()
                    if segment.get("kind") == kind
                ),
                None,
            )
            if before_segment is not None or after_segment is not None:
                self._add_segment_pair(before_segment, after_segment)
                if before_segment is not None:
                    unmatched_before.pop(before_segment["id"])
                if after_segment is not None:
                    unmatched_after.pop(after_segment["id"])

        after_by_handle = {
            (segment.get("kind"), segment.get("handle")): segment
            for segment in unmatched_after.values()
            if segment.get("handle") is not None
        }
        for before_segment in list(unmatched_before.values()):
            key = (
                before_segment.get("kind"),
                before_segment.get("handle"),
            )
            after_segment = after_by_handle.get(key)
            if after_segment is None:
                continue
            self._add_segment_pair(before_segment, after_segment)
            unmatched_before.pop(before_segment["id"])
            unmatched_after.pop(after_segment["id"])

        before_groups = defaultdict(list)
        after_groups = defaultdict(list)
        for segment in unmatched_before.values():
            before_groups[
                (segment.get("kind"), self._segment_role(self.before, segment))
            ].append(segment)
        for segment in unmatched_after.values():
            after_groups[
                (segment.get("kind"), self._segment_role(self.after, segment))
            ].append(segment)
        for key in sorted(set(before_groups) | set(after_groups)):
            before_items = sorted(
                before_groups.get(key, []), key=self._segment_sort_key
            )
            after_items = sorted(
                after_groups.get(key, []), key=self._segment_sort_key
            )
            registry_role = (
                isinstance(key[1], str)
                and key[1].startswith("dsm-registry:")
            )
            if key[1] != "pgstats" and not registry_role:
                for segment in before_items:
                    self._add_segment_pair(segment, None)
                for segment in after_items:
                    self._add_segment_pair(None, segment)
                continue
            count = max(len(before_items), len(after_items))
            for index in range(count):
                self._add_segment_pair(
                    before_items[index] if index < len(before_items) else None,
                    after_items[index] if index < len(after_items) else None,
                )

    @staticmethod
    def _normalized_synthetic_name(name):
        return re.sub(r"\b\d+\b", "<id>", name or "")

    def _allocation_identity(self, side, allocation):
        segment_id = allocation.get("segment", "main")
        segment_pair = self.segment_pair_by_source[side][segment_id]
        if allocation.get("pgstats_role"):
            role = allocation.get("pgstats_role")
            if role == "control":
                return ("pgstats-control", allocation.get("name"))
            return (
                "pgstats",
                role,
                allocation.get("pgstats_kind"),
                str(allocation.get("pgstats_dboid")),
                str(allocation.get("pgstats_objid")),
            )
        if allocation.get("dsm_registry_role"):
            role = allocation.get("dsm_registry_role")
            if role in ("context", "dsa-control", "dshash-control"):
                return ("dsm-registry-control", role)
            return (
                "dsm-registry",
                role,
                allocation.get("dsm_registry_type"),
                allocation.get("dsm_registry_name"),
            )
        if allocation.get("segment_extent"):
            return ("segment", segment_pair["id"])
        if allocation.get("synthetic"):
            return (
                "synthetic",
                segment_pair["id"],
                self._normalized_synthetic_name(allocation.get("name")),
                (allocation.get("overlay") or {}).get("type"),
            )
        return (
            "allocation",
            segment_pair["id"],
            allocation.get("name"),
        )

    @staticmethod
    def _allocation_sort_key(allocation):
        return (
            allocation.get("off") is None,
            allocation.get("off") if allocation.get("off") is not None else 0,
            allocation.get("id"),
        )

    @staticmethod
    def _allocation_public(allocation):
        if allocation is None:
            return None
        return {
            "id": allocation["id"],
            "name": allocation.get("name"),
            "segment": allocation.get("segment", "main"),
            "off": allocation.get("off"),
            "size": allocation.get("size"),
            "allocated_size": allocation.get("allocated_size"),
        }

    def _bytes_differ(self, before_allocation, after_allocation):
        before_offset = before_allocation.get("off")
        after_offset = after_allocation.get("off")
        if before_offset is None or after_offset is None:
            return False
        size = min(
            int(before_allocation.get("size") or 0),
            int(after_allocation.get("size") or 0),
        )
        position = 0
        while position < size:
            length = min(COMPARE_CHUNK_SIZE, size - position)
            before_data = self.before.read(
                before_offset + position,
                length,
                before_allocation.get("segment", "main"),
            )
            after_data = self.after.read(
                after_offset + position,
                length,
                after_allocation.get("segment", "main"),
            )
            if before_data != after_data:
                return True
            position += length
        return False

    def _add_allocation_pair(self, before_allocation, after_allocation):
        changes = []
        if before_allocation is None:
            status = "added"
        elif after_allocation is None:
            status = "removed"
        else:
            before_segment = self.segment_pair_by_source["before"][
                before_allocation.get("segment", "main")
            ]["id"]
            after_segment = self.segment_pair_by_source["after"][
                after_allocation.get("segment", "main")
            ]["id"]
            if (
                before_segment != after_segment
                or before_allocation.get("off") != after_allocation.get("off")
            ):
                changes.append("moved")
            if (
                before_allocation.get("size") != after_allocation.get("size")
                or before_allocation.get("allocated_size")
                != after_allocation.get("allocated_size")
            ):
                changes.append("resized")
            if self._bytes_differ(before_allocation, after_allocation):
                changes.append("bytes")
            if (
                before_allocation.get("category")
                != after_allocation.get("category")
                or before_allocation.get("overlay")
                != after_allocation.get("overlay")
            ):
                changes.append("metadata")
            status = "changed" if changes else "unchanged"

        identifier = len(self.allocation_pairs)
        source = after_allocation or before_allocation
        pair = {
            "id": identifier,
            "name": source.get("name"),
            "status": status,
            "changes": changes,
            "before": self._allocation_public(before_allocation),
            "after": self._allocation_public(after_allocation),
        }
        self.allocation_pairs.append(pair)
        self.allocation_pairs_by_id[identifier] = pair
        if before_allocation is not None:
            self.allocation_pair_by_source["before"][
                before_allocation["id"]
            ] = pair
        if after_allocation is not None:
            self.allocation_pair_by_source["after"][
                after_allocation["id"]
            ] = pair

    def _match_allocations(self):
        before_groups = defaultdict(list)
        after_groups = defaultdict(list)
        for allocation in self.before.allocations:
            before_groups[
                self._allocation_identity("before", allocation)
            ].append(allocation)
        for allocation in self.after.allocations:
            after_groups[
                self._allocation_identity("after", allocation)
            ].append(allocation)

        keys = set(before_groups) | set(after_groups)
        for key in sorted(keys, key=repr):
            before_items = sorted(
                before_groups.get(key, []),
                key=self._allocation_sort_key,
            )
            after_items = sorted(
                after_groups.get(key, []),
                key=self._allocation_sort_key,
            )
            count = max(len(before_items), len(after_items))
            for index in range(count):
                self._add_allocation_pair(
                    before_items[index] if index < len(before_items) else None,
                    after_items[index] if index < len(after_items) else None,
                )

    def public_metadata(self):
        counts = defaultdict(int)
        changes = defaultdict(int)
        for pair in self.allocation_pairs:
            counts[pair["status"]] += 1
            for change in pair["changes"]:
                changes[change] += 1
        return {
            "enabled": True,
            "before": {
                "name": os.path.basename(self.before.directory),
                "created_at": self.before.manifest.get("created_at"),
            },
            "after": {
                "name": os.path.basename(self.after.directory),
                "created_at": self.after.manifest.get("created_at"),
            },
            "summary": {
                "allocations": dict(counts),
                "changes": dict(changes),
            },
            "segments": self.segment_pairs,
            "allocations": self.allocation_pairs,
        }

    def pair_for_source(self, side, allocation_id):
        try:
            return self.allocation_pair_by_source[side][allocation_id]
        except KeyError:
            raise KeyError("unknown comparison allocation")

    def pair(self, pair_id):
        try:
            return self.allocation_pairs_by_id[pair_id]
        except KeyError:
            raise KeyError("unknown comparison allocation")

    def byte_diff(self, pair_id, relative_offset, length):
        pair = self.pair(pair_id)
        if pair["before"] is None or pair["after"] is None:
            return {
                "offset": relative_offset,
                "length": 0,
                "changed": [],
                "before": [],
                "after": [],
            }
        if relative_offset < 0 or length < 1:
            raise ValueError("invalid allocation-relative byte range")
        maximum = min(pair["before"]["size"], pair["after"]["size"])
        if relative_offset >= maximum:
            return {
                "offset": relative_offset,
                "length": 0,
                "changed": [],
                "before": [],
                "after": [],
            }
        length = min(length, maximum - relative_offset)
        before_data = self.before.read(
            pair["before"]["off"] + relative_offset,
            length,
            pair["before"]["segment"],
        )
        after_data = self.after.read(
            pair["after"]["off"] + relative_offset,
            length,
            pair["after"]["segment"],
        )
        return {
            "offset": relative_offset,
            "length": length,
            "changed": [
                index
                for index, values in enumerate(zip(before_data, after_data))
                if values[0] != values[1]
            ],
            "before": list(before_data),
            "after": list(after_data),
        }

    @staticmethod
    def _flatten_rows(rows, result=None):
        if result is None:
            result = []
        for row in rows:
            result.append(row)
            if row.get("children"):
                SnapshotComparison._flatten_rows(row["children"], result)
        return result

    @staticmethod
    def _row_value(row):
        return (row.get("value") or {}).get("display")

    def layout_diff(self, pair_id, type_name, index):
        pair = self.pair(pair_id)
        if pair["before"] is None or pair["after"] is None:
            return {"rows": {}, "status": pair["status"]}
        before_detail = self.before.layout_detail(
            pair["before"]["id"], type_name, index
        )
        after_detail = self.after.layout_detail(
            pair["after"]["id"], type_name, index
        )
        before_rows = {
            (row["path"], row["kind"], row["offset"]): row
            for row in self._flatten_rows(before_detail["rows"])
        }
        after_rows = {
            (row["path"], row["kind"], row["offset"]): row
            for row in self._flatten_rows(after_detail["rows"])
        }
        result = {}
        for key in sorted(set(before_rows) | set(after_rows)):
            before_row = before_rows.get(key)
            after_row = after_rows.get(key)
            if before_row is None:
                status = "added"
            elif after_row is None:
                status = "removed"
            else:
                size = min(before_row["size"], after_row["size"])
                before_data = self.before.read(
                    before_row["absolute_offset"],
                    size,
                    before_detail["segment"],
                )
                after_data = self.after.read(
                    after_row["absolute_offset"],
                    size,
                    after_detail["segment"],
                )
                status = (
                    "changed"
                    if before_data != after_data
                    or before_row["size"] != after_row["size"]
                    else "unchanged"
                )
            row = after_row or before_row
            result[row["path"]] = {
                "status": status,
                "before": self._row_value(before_row or {}),
                "after": self._row_value(after_row or {}),
            }
        return {"rows": result, "status": pair["status"]}
