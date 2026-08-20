"""Offline pg_shmemviz snapshot model."""

from __future__ import division

import json
import os
import threading

from .layouts import decode_value, enrich_layouts
from .numa import distribution as numa_distribution
from .references import discover_referenced_regions


MAX_LAYOUT_DEPTH = 4
# WalRcvData.sender_host is the largest fixed array in the supported layouts.
MAX_ARRAY_CHILDREN = 1025


class SnapshotError(Exception):
    pass


class Snapshot(object):
    def __init__(self, directory):
        self.directory = os.path.abspath(os.path.expanduser(directory))
        self.manifest_path = os.path.join(self.directory, "manifest.json")
        self.layouts_path = os.path.join(self.directory, "layouts.json")
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as stream:
                self.manifest = json.load(stream)
            with open(self.layouts_path, "r", encoding="utf-8") as stream:
                self.layout_document = enrich_layouts(json.load(stream))
        except (OSError, ValueError) as error:
            raise SnapshotError("could not load snapshot metadata: %s" % error)

        if self.manifest.get("schema_version") not in (1, 2):
            raise SnapshotError("unsupported snapshot schema")

        if self.manifest["schema_version"] == 1:
            self.segments = [
                {
                    "id": "main",
                    "kind": "main",
                    "file": "memory.bin",
                    "base_address": self.manifest["snapshot"]["base_address"],
                    "size": self.manifest["snapshot"]["size"],
                }
            ]
        else:
            self.segments = self.manifest.get("segments", [])
        if not self.segments:
            raise SnapshotError("snapshot contains no shared-memory segments")
        self.segments_by_id = {}
        for segment in self.segments:
            identifier = segment.get("id")
            filename = segment.get("file")
            if (
                not identifier
                or identifier in self.segments_by_id
                or not filename
                or os.path.basename(filename) != filename
            ):
                raise SnapshotError("snapshot has invalid segment metadata")
            segment["size"] = int(segment["size"])
            segment["base_address_int"] = int(segment["base_address"], 0)
            path = os.path.join(self.directory, filename)
            segment["path"] = path
            try:
                memory_size = os.path.getsize(path)
            except OSError as error:
                raise SnapshotError(
                    "could not inspect segment %s: %s" % (identifier, error)
                )
            if memory_size != segment["size"]:
                raise SnapshotError(
                    "%s has %d bytes, expected %d"
                    % (filename, memory_size, segment["size"])
                )
            self.segments_by_id[identifier] = segment
        if "main" not in self.segments_by_id:
            raise SnapshotError("snapshot has no main shared-memory segment")

        self.layouts = self.layout_document.get("layouts", {})
        self.size = self.segments_by_id["main"]["size"]
        self.base_address = self.segments_by_id["main"]["base_address_int"]
        self.byte_order = self.manifest["snapshot"].get("byte_order", "little")
        self.numa = self.manifest.get("numa")
        self.buffercache = self.manifest.get("buffercache")
        self._buffercache_entries = None
        self._buffercache_resolutions = None
        self._buffercache_lock = threading.Lock()
        self._buffercache_path = None
        if self.buffercache and self.buffercache.get("details_captured"):
            filename = self.buffercache.get("details_file")
            if not filename or os.path.basename(filename) != filename:
                raise SnapshotError("snapshot has invalid buffer cache metadata")
            self._buffercache_path = os.path.join(self.directory, filename)
            if not os.path.isfile(self._buffercache_path):
                raise SnapshotError(
                    "snapshot buffer cache detail file is missing"
                )
        for allocation in self.manifest.get("allocations", []):
            allocation.setdefault("segment", "main")
            if allocation["segment"] not in self.segments_by_id:
                raise SnapshotError(
                    "allocation references unknown segment %s"
                    % allocation["segment"]
                )
        self.allocations = sorted(
            self.manifest.get("allocations", []),
            key=lambda item: (
                item.get("segment", "main"),
                item.get("off") is None,
                item.get("off") if item.get("off") is not None else 0,
                item.get("name") or "",
            ),
        )
        self.allocations_by_id = {
            allocation["id"]: allocation for allocation in self.allocations
        }

    def public_metadata(self):
        types = [
            {
                "name": name,
                "size": layout.get("size", 0),
                "kind": layout.get("kind"),
            }
            for name, layout in self.layouts.items()
            if layout.get("root")
        ]
        types.sort(key=lambda item: item["name"].lower())
        buffercache = (
            {
                key: value
                for key, value in self.buffercache.items()
                if key != "details_file"
            }
            if self.buffercache else None
        )
        return {
            "schema_version": self.manifest["schema_version"],
            "created_at": self.manifest.get("created_at"),
            "snapshot": self.manifest["snapshot"],
            "segments": [
                {
                    key: value
                    for key, value in segment.items()
                    if key not in ("path", "base_address_int")
                }
                for segment in self.segments
            ],
            "pgstats": self.manifest.get("pgstats"),
            "dsm_registry": self.manifest.get("dsm_registry"),
            "numa": self.numa,
            "buffercache": buffercache,
            "server": self.manifest.get("server", {}),
            "summary": self.manifest.get("summary", {}),
            "allocations": self.allocations,
            "types": types,
            "layout_warnings": self.layout_document.get("warnings", []),
        }

    def _load_buffercache_entries(self):
        if self._buffercache_path is None:
            return {}
        if self._buffercache_entries is not None:
            return self._buffercache_entries
        with self._buffercache_lock:
            if self._buffercache_entries is not None:
                return self._buffercache_entries
            try:
                with open(
                    self._buffercache_path, "r", encoding="utf-8"
                ) as stream:
                    document = json.load(stream)
            except (OSError, ValueError) as error:
                raise SnapshotError(
                    "could not load buffer cache details: %s" % error
                )
            resolutions = document.get("resolutions", {})
            if (
                document.get("schema_version") != 1
                or not isinstance(document.get("entries"), dict)
                or not isinstance(resolutions, dict)
            ):
                raise SnapshotError("unsupported buffer cache detail schema")
            self._buffercache_entries = document["entries"]
            self._buffercache_resolutions = resolutions
            return self._buffercache_entries

    def _named_main_allocation(self, name):
        return next(
            (
                allocation
                for allocation in self.allocations
                if allocation.get("segment", "main") == "main"
                and allocation.get("name") == name
            ),
            None,
        )

    def buffercache_entry(self, allocation_id, offset):
        if not self.buffercache or not self.buffercache.get("installed"):
            return None
        allocation = self.allocations_by_id.get(allocation_id)
        if allocation is None:
            raise KeyError("unknown allocation")
        if allocation.get("segment", "main") != "main":
            return None
        start = allocation.get("off")
        if (
            start is None
            or offset < start
            or offset >= start + int(allocation.get("size") or 0)
        ):
            raise ValueError("offset is outside the selected allocation")

        descriptors = self._named_main_allocation("Buffer Descriptors")
        blocks = self._named_main_allocation("Buffer Blocks")
        descriptor_overlay = (
            descriptors.get("overlay", {}) if descriptors else {}
        )
        descriptor_count = int(descriptor_overlay.get("count") or 0)
        summary = self.buffercache.get("summary") or {}
        summary_count = (
            int(summary.get("buffers_used") or 0)
            + int(summary.get("buffers_unused") or 0)
        )
        slot_count = summary_count or descriptor_count
        if slot_count <= 0:
            return None

        # Buffer IDs are one based while both shared memory arrays use
        # zero based slots in the same order.
        if allocation.get("name") == "Buffer Descriptors":
            stride = int(allocation.get("overlay", {}).get("stride") or 0)
            if stride <= 0:
                return None
            slot_index = (offset - start) // stride
        elif allocation.get("name") == "Buffer Blocks":
            if int(allocation["size"]) % slot_count:
                return None
            block_size = int(allocation["size"]) // slot_count
            slot_index = (offset - start) // block_size
        else:
            return None
        if slot_index < 0 or slot_index >= slot_count:
            return None

        buffer_id = slot_index + 1
        result = {
            "bufferid": buffer_id,
            "slot_count": slot_count,
            "details_captured": bool(
                self.buffercache.get("details_captured")
            ),
        }
        if descriptors:
            stride = int(descriptor_overlay.get("stride") or 0)
            if stride > 0 and slot_index < descriptor_count:
                result["descriptor_offset"] = (
                    int(descriptors["off"]) + slot_index * stride
                )
        if blocks and int(blocks["size"]) % slot_count == 0:
            block_size = int(blocks["size"]) // slot_count
            result["block_offset"] = int(blocks["off"]) + slot_index * block_size
            result["block_size"] = block_size
            placement = self.numa_distribution(
                result["block_offset"], block_size, "main"
            )
            if placement:
                result["numa"] = placement

        if result["details_captured"]:
            entry = self._load_buffercache_entries().get(str(buffer_id))
            result["unused"] = entry is None
            if entry is not None:
                result.update(entry)
                identity = "%d:%d:%d" % (
                    entry["reldatabase"],
                    entry["reltablespace"],
                    entry["relfilenode"],
                )
                resolution = self._buffercache_resolutions.get(identity)
                if resolution:
                    result.update(resolution)
        return result

    def segment(self, segment_id="main"):
        try:
            return self.segments_by_id[segment_id]
        except KeyError:
            raise KeyError("unknown shared-memory segment")

    def numa_distribution(self, offset, size, segment_id="main"):
        return numa_distribution(self.numa, segment_id, offset, size)

    def _add_numa(self, item, segment_id):
        placement = self.numa_distribution(
            item["absolute_offset"], item["size"], segment_id
        )
        if placement:
            item["numa"] = placement
        return item

    def read(self, offset, size, segment_id="main"):
        segment = self.segment(segment_id)
        if offset < 0 or size < 0 or offset > segment["size"]:
            raise IndexError("memory range is outside the snapshot")
        size = min(size, segment["size"] - offset)
        with open(segment["path"], "rb") as stream:
            stream.seek(offset)
            data = stream.read(size)
        if len(data) != size:
            raise OSError("short read from memory.bin")
        return data

    def allocation_at(self, offset, segment_id="main"):
        candidates = []
        for allocation in self.allocations:
            if allocation.get("segment", "main") != segment_id:
                continue
            start = allocation.get("off")
            if start is None:
                continue
            end = start + allocation.get("size", 0)
            if start <= offset < end:
                candidates.append(allocation)
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (
                item.get("synthetic", False),
                item.get("size", 0),
            )
        )
        return candidates[0]

    def segment_at_address(self, address, size=1):
        candidates = []
        for segment in self.segments:
            base = segment["base_address_int"]
            if base <= address and address + size <= base + segment["size"]:
                candidates.append(segment)
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (item["size"], item.get("kind") == "main")
        )
        return candidates[0]

    def _decode_descriptor(self, data, descriptor, segment_id):
        segment = self.segment(segment_id)
        value = decode_value(
            data,
            descriptor,
            self.byte_order,
            segment["base_address_int"],
            segment["size"],
        )
        numeric = value.get("numeric")
        target_segment = (
            self.segment_at_address(numeric)
            if descriptor.get("kind") == "pointer" and numeric
            else None
        )
        if target_segment is not None:
            target = numeric - target_segment["base_address_int"]
            value["target_offset"] = target
            value["target_segment"] = target_segment["id"]
            allocation = self.allocation_at(target, target_segment["id"])
            if allocation:
                value["target_allocation_id"] = allocation["id"]
                value["target_allocation_name"] = allocation.get("name")
        return value

    def _descriptor_children(
        self,
        descriptor,
        start,
        size,
        depth,
        path,
        root_offset,
        segment_id,
    ):
        if depth > MAX_LAYOUT_DEPTH:
            return [], 0

        kind = descriptor.get("kind")
        if kind in ("struct", "union"):
            nested = self.layouts.get(descriptor.get("layout"))
            if not nested:
                return [], 0
            nested_size = min(size, int(nested.get("size") or size))
            return (
                self._field_rows(
                    nested,
                    start,
                    nested_size,
                    depth=depth,
                    path_prefix=path,
                    root_offset=root_offset,
                    segment_id=segment_id,
                ),
                0,
            )

        if kind != "array":
            return [], 0
        element = descriptor.get("element", {})
        element_size = int(element.get("size") or 0)
        if element_size <= 0:
            return [], 0
        count = descriptor.get("count")
        if count is None:
            count = size // element_size
        count = max(0, min(int(count), size // element_size))
        visible_count = min(count, MAX_ARRAY_CHILDREN)
        rows = []
        for index in range(visible_count):
            element_start = start + index * element_size
            element_path = "%s[%d]" % (path, index)
            read_size = element_size
            if element.get("kind") == "array":
                read_size = min(read_size, 64)
            data = (
                self.read(element_start, read_size, segment_id)
                if read_size
                else b""
            )
            value = self._decode_descriptor(data, element, segment_id)
            row = {
                "kind": "array-element",
                "name": "[%d]" % index,
                "path": element_path,
                "depth": depth,
                "offset": element_start - root_offset,
                "absolute_offset": element_start,
                "size": element_size,
                "type": element,
                "value": value,
            }
            self._add_numa(row, segment_id)
            children, truncated = self._descriptor_children(
                element,
                element_start,
                element_size,
                depth + 1,
                element_path,
                root_offset,
                segment_id,
            )
            if children:
                row["children"] = children
            if truncated:
                row["children_truncated"] = truncated
            rows.append(row)
        return rows, count - visible_count

    def _field_rows(
        self,
        layout,
        instance_offset,
        available_size,
        depth=0,
        path_prefix="",
        root_offset=None,
        segment_id="main",
    ):
        if root_offset is None:
            root_offset = instance_offset
        rows = []
        for field in layout.get("fields", []):
            start = instance_offset + field["offset"]
            size = field.get("size", 0)
            descriptor = dict(field.get("type", {}))
            if (
                descriptor.get("kind") == "array"
                and not size
                and field["offset"] < available_size
            ):
                element_size = int(
                    descriptor.get("element", {}).get("size") or 0
                )
                if element_size:
                    size = available_size - field["offset"]
                    descriptor["count"] = size // element_size
            read_size = size
            if descriptor.get("kind") == "array":
                read_size = min(size, 64)
            data = (
                self.read(start, read_size, segment_id)
                if read_size
                else b""
            )
            value = self._decode_descriptor(data, descriptor, segment_id)
            name = field.get("name") or "<anonymous>"
            path = "%s.%s" % (path_prefix, name) if path_prefix else name
            row = {
                "kind": "field",
                "name": name,
                "path": path,
                "depth": depth,
                "offset": start - root_offset,
                "absolute_offset": start,
                "size": size,
                "bit_offset": field.get("bit_offset"),
                "bitsize": field.get("bitsize"),
                "type": descriptor,
                "value": value,
            }
            self._add_numa(row, segment_id)
            children, truncated = self._descriptor_children(
                descriptor,
                start,
                size,
                depth + 1,
                path,
                root_offset,
                segment_id,
            )
            if children:
                row["children"] = children
            if truncated:
                row["children_truncated"] = truncated
            rows.append(row)
        for padding in layout.get("padding", []):
            start = instance_offset + padding["offset"]
            row = {
                "kind": "padding",
                "name": "compiler padding",
                "path": "%s.<padding-%d>" % (
                    path_prefix,
                    padding["offset"],
                ),
                "depth": depth,
                "offset": start - root_offset,
                "absolute_offset": start,
                "size": padding["size"],
            }
            self._add_numa(row, segment_id)
            rows.append(row)
        rows.sort(key=lambda item: (item["offset"], item["kind"] != "field"))
        return rows

    def layout_detail(self, allocation_id, type_name=None, index=0):
        allocation = self.allocations_by_id.get(allocation_id)
        if allocation is None:
            raise KeyError("unknown allocation")
        if allocation.get("off") is None:
            raise ValueError("allocation has no physical offset")

        overlay = allocation.get("overlay") or {}
        type_name = type_name or overlay.get("type")
        layout = self.layouts.get(type_name)
        if layout is None:
            raise KeyError("unknown structure type")
        type_size = int(layout.get("size") or 0)
        if type_size <= 0:
            raise ValueError("structure has no storage size")

        default_type = overlay.get("type") == type_name
        stride = int(overlay.get("stride") or type_size) if default_type else type_size
        count = int(overlay.get("count") or 0) if default_type else 0
        maximum_count = allocation["size"] // stride if stride else 0
        if count <= 0 or count > maximum_count:
            count = maximum_count
        if count < 1:
            raise ValueError("structure does not fit in allocation")
        if index < 0 or index >= count:
            raise IndexError("structure instance is outside allocation")

        instance_offset = allocation["off"] + index * stride
        segment_id = allocation.get("segment", "main")
        available_size = (
            allocation["size"]
            if default_type and count == 1 and index == 0
            else stride
        )
        rows = self._field_rows(
            layout,
            instance_offset,
            available_size,
            segment_id=segment_id,
        )
        if stride > type_size:
            row = {
                "kind": "element-padding",
                "name": "element stride padding",
                "path": "<stride-padding>",
                "depth": 0,
                "offset": type_size,
                "absolute_offset": instance_offset + type_size,
                "size": stride - type_size,
            }
            self._add_numa(row, segment_id)
            rows.append(row)

        references = discover_referenced_regions(
            self,
            allocation,
            type_name,
            rows,
            instance_offset,
            stride,
            index,
            count,
        )

        return {
            "allocation": allocation,
            "type": type_name,
            "layout_kind": layout.get("kind"),
            "type_size": type_size,
            "stride": stride,
            "index": index,
            "count": count,
            "allocation_size": allocation["size"],
            "instance_offset": instance_offset,
            "segment": segment_id,
            "numa": self.numa_distribution(instance_offset, stride, segment_id),
            "rows": rows,
            "references": references,
        }
