"""Discover exactly bounded shared-memory regions reached through pointers."""

from __future__ import division


MAX_REFERENCE_COUNT = 1000000
MAX_REFERENCES = 64
MAX_POINTER_TABLE_BYTES = 1024 * 1024

KNOWN_TARGET_SIZES = {
    "_Bool": 1,
    "bool": 1,
    "char": 1,
    "int8": 1,
    "signed char": 1,
    "uint8": 1,
    "unsigned char": 1,
    "int16": 2,
    "uint16": 2,
    "int": 4,
    "int32": 4,
    "Oid": 4,
    "SlruPageStatus": 4,
    "TransactionId": 4,
    "uint32": 4,
    "unsigned int": 4,
    "int64": 8,
    "pg_atomic_uint64": 8,
    "uint64": 8,
    "XLogRecPtr": 8,
}


def _flatten_rows(rows):
    for row in rows:
        yield row
        for child in _flatten_rows(row.get("children", [])):
            yield child


class ReferencedRegionResolver(object):
    def __init__(
        self,
        snapshot,
        allocation,
        type_name,
        rows,
        instance_offset,
        stride,
        index,
        count,
    ):
        self.snapshot = snapshot
        self.allocation = allocation
        self.type_name = type_name
        self.rows = list(_flatten_rows(rows))
        self.rows_by_path = {row["path"]: row for row in self.rows}
        self.instance_offset = instance_offset
        self.stride = stride
        self.index = index
        self.count = count
        self.references = []
        self.claimed_paths = set()

    def resolve(self):
        recipes = {
            "XLogCtlData": self._xlog_regions,
            "PROC_HDR": self._proc_regions,
            "SlruSharedData": self._slru_regions,
            "HASHHDR": self._hash_regions,
        }
        recipe = recipes.get(self.type_name)
        if recipe is not None:
            recipe()
        self._parallel_slot_regions()
        self._typed_pointee_regions()
        self.references.sort(
            key=lambda item: (
                item["segment"],
                item["offset"],
                item["size"],
                item["name"],
            )
        )
        return self.references

    def _row(self, path):
        return self.rows_by_path.get(path)

    def _numeric(self, path):
        row = self._row(path)
        value = (row or {}).get("value") or {}
        numeric = value.get("numeric")
        return int(numeric) if numeric is not None else None

    def _pointer(self, path):
        row = self._row(path)
        value = (row or {}).get("value") or {}
        if (
            row is None
            or (row.get("type") or {}).get("kind") != "pointer"
            or value.get("target_offset") is None
            or value.get("target_segment") is None
        ):
            return None
        return row

    def _target_size(self, row):
        descriptor = row.get("type") or {}
        size = int(descriptor.get("target_size") or 0)
        if size > 0:
            return size
        target = (descriptor.get("target") or "").strip()
        layout = self.snapshot.layouts.get(target)
        if layout and int(layout.get("size") or 0) > 0:
            return int(layout["size"])
        if target.endswith("*"):
            return int(self.snapshot.manifest["snapshot"].get("pointer_size") or 0)
        return KNOWN_TARGET_SIZES.get(target, 0)

    def _target_kind(self, row):
        descriptor = row.get("type") or {}
        kind = descriptor.get("target_kind")
        if kind:
            return kind
        layout = self.snapshot.layouts.get(descriptor.get("target"))
        return layout.get("kind") if layout else None

    @staticmethod
    def _valid_count(value):
        return value is not None and 0 < value <= MAX_REFERENCE_COUNT

    def _same_source_allocation(self, row, size):
        value = row["value"]
        if value["target_segment"] != self.allocation.get("segment", "main"):
            return False
        start = int(value["target_offset"])
        allocation_start = self.allocation.get("off")
        if allocation_start is None:
            return False
        return (
            allocation_start <= start
            and start + size <= allocation_start + self.allocation["size"]
        )

    def _add_region(
        self,
        source,
        name,
        segment_id,
        offset,
        size,
        type_label,
        basis,
        count=None,
        element_size=None,
    ):
        if len(self.references) >= MAX_REFERENCES or size <= 0:
            return False
        try:
            segment = self.snapshot.segment(segment_id)
        except KeyError:
            return False
        offset = int(offset)
        size = int(size)
        if offset < 0 or offset + size > segment["size"]:
            return False

        target_allocation = self.snapshot.allocation_at(offset, segment_id)
        region = {
            "kind": "reference",
            "path": "<reference:%s:%d:%d>" % (
                source["path"],
                offset,
                size,
            ),
            "name": name,
            "source_path": source["path"],
            "source_absolute_offset": source["absolute_offset"],
            "segment": segment_id,
            "offset": offset,
            "absolute_offset": offset,
            "size": size,
            "type": type_label,
            "basis": basis,
        }
        if count is not None:
            region["count"] = int(count)
        if element_size is not None:
            region["element_size"] = int(element_size)
        if target_allocation:
            region["target_allocation_id"] = target_allocation["id"]
            region["target_allocation_name"] = target_allocation.get("name")
        placement = self.snapshot.numa_distribution(offset, size, segment_id)
        if placement:
            region["numa"] = placement
        self.references.append(region)
        return True

    def _add_pointer_region(
        self,
        path,
        name,
        size,
        type_label,
        basis,
        count=None,
        element_size=None,
    ):
        row = self._pointer(path)
        if row is None:
            return False
        value = row["value"]
        return self._add_region(
            row,
            name,
            value["target_segment"],
            value["target_offset"],
            size,
            type_label,
            basis,
            count,
            element_size,
        )

    def _xlog_regions(self):
        paths = ("Insert.WALInsertLocks", "pages", "xlblocks")
        self.claimed_paths.update(paths)
        count_value = self._numeric("XLogCacheBlck")
        count = count_value + 1 if count_value is not None else None
        if not self._valid_count(count):
            return

        xlblocks = self._pointer("xlblocks")
        xlblock_size = self._target_size(xlblocks) if xlblocks else 0
        xlblocks_size = count * xlblock_size
        if (
            xlblocks
            and xlblock_size > 0
            and self._same_source_allocation(xlblocks, xlblocks_size)
        ):
            self._add_pointer_region(
                "xlblocks",
                "WAL block metadata",
                xlblocks_size,
                (xlblocks["type"].get("target") or "value") + "[]",
                "XLogCacheBlck + 1",
                count,
                xlblock_size,
            )

        pages = self._pointer("pages")
        wal_block_size = int(
            self.snapshot.manifest["snapshot"].get("wal_block_size") or 0
        )
        pages_size = count * wal_block_size
        if pages and self._same_source_allocation(pages, pages_size):
            self._add_pointer_region(
                "pages",
                "WAL page buffers",
                pages_size,
                "WAL pages",
                "XLogCacheBlck + 1; captured wal_block_size",
                count,
                wal_block_size,
            )

        locks = self._pointer("Insert.WALInsertLocks")
        if (
            locks
            and pages
            and locks["value"]["target_segment"]
            == pages["value"]["target_segment"]
        ):
            lock_start = int(locks["value"]["target_offset"])
            page_start = int(pages["value"]["target_offset"])
            lock_size = page_start - lock_start
            if lock_size > 0 and self._same_source_allocation(locks, lock_size):
                self._add_pointer_region(
                    "Insert.WALInsertLocks",
                    "WAL insertion locks and alignment",
                    lock_size,
                    locks["type"].get("target") or "WAL insertion locks",
                    "bounded by WALInsertLocks and pages pointers",
                )

    def _proc_regions(self):
        specs = (
            ("allProcs", "PGPROC array"),
            ("xids", "Transaction IDs"),
            ("subxidStates", "Subtransaction cache states"),
            ("statusFlags", "Process status flags"),
        )
        self.claimed_paths.update(path for path, _ in specs)
        rows = [self._pointer(path) for path, _ in specs]
        if any(row is None for row in rows):
            return
        element_sizes = [self._target_size(row) for row in rows]
        if any(size <= 0 for size in element_sizes):
            return
        segment_ids = {
            row["value"]["target_segment"] for row in rows
        }
        if len(segment_ids) != 1:
            return

        all_procs_start = int(rows[0]["value"]["target_offset"])
        xids_start = int(rows[1]["value"]["target_offset"])
        all_procs_bytes = xids_start - all_procs_start
        if (
            all_procs_bytes <= 0
            or all_procs_bytes % element_sizes[0]
        ):
            return
        count = all_procs_bytes // element_sizes[0]
        declared_count = self._numeric("allProcCount")
        if (
            not self._valid_count(count)
            or declared_count is None
            or declared_count <= 0
            or declared_count > count
        ):
            return

        starts = [
            int(row["value"]["target_offset"]) for row in rows
        ]
        for index in range(1, len(rows)):
            if starts[index] != (
                starts[index - 1] + count * element_sizes[index - 1]
            ):
                return

        for (path, name), row, element_size in zip(
            specs, rows, element_sizes
        ):
            self._add_pointer_region(
                path,
                name,
                count * element_size,
                (row["type"].get("target") or "value") + "[]",
                "adjacent PROC_HDR arrays",
                count,
                element_size,
            )

    def _slru_regions(self):
        specs = (
            ("page_buffer", "Page-buffer pointers", None),
            ("page_status", "Page status array", None),
            ("page_dirty", "Dirty flags", None),
            ("page_number", "Page numbers", None),
            ("page_lru_count", "Page LRU counters", None),
            ("buffer_locks", "Buffer locks", None),
        )
        extra_paths = ("bank_locks", "bank_cur_lru_count", "group_lsn")
        self.claimed_paths.update(
            [path for path, _, _ in specs] + list(extra_paths)
        )
        count = self._numeric("num_slots")
        if not self._valid_count(count):
            return

        for path, name, _ in specs:
            row = self._pointer(path)
            element_size = self._target_size(row) if row else 0
            if element_size <= 0:
                continue
            self._add_pointer_region(
                path,
                name,
                count * element_size,
                (row["type"].get("target") or "value") + "[]",
                "num_slots",
                count,
                element_size,
            )

        bank_locks = self._pointer("bank_locks")
        bank_counters = self._pointer("bank_cur_lru_count")
        bank_size = self._target_size(bank_locks) if bank_locks else 0
        bank_count = 0
        if (
            bank_locks
            and bank_counters
            and bank_size > 0
            and bank_locks["value"]["target_segment"]
            == bank_counters["value"]["target_segment"]
        ):
            physical_size = (
                int(bank_counters["value"]["target_offset"])
                - int(bank_locks["value"]["target_offset"])
            )
            if physical_size > 0 and physical_size % bank_size == 0:
                bank_count = physical_size // bank_size
                self._add_pointer_region(
                    "bank_locks",
                    "Bank locks",
                    physical_size,
                    (bank_locks["type"].get("target") or "value") + "[]",
                    "distance to bank_cur_lru_count",
                    bank_count,
                    bank_size,
                )
        counter_size = self._target_size(bank_counters) if bank_counters else 0
        if bank_count and counter_size:
            self._add_pointer_region(
                "bank_cur_lru_count",
                "Bank LRU counters",
                bank_count * counter_size,
                (bank_counters["type"].get("target") or "value") + "[]",
                "bank count derived from adjacent arrays",
                bank_count,
                counter_size,
            )

        groups = self._numeric("lsn_groups_per_page")
        group_lsn = self._pointer("group_lsn")
        group_size = self._target_size(group_lsn) if group_lsn else 0
        group_count = count * groups if groups and groups > 0 else 0
        if (
            group_lsn
            and group_size > 0
            and self._valid_count(group_count)
        ):
            self._add_pointer_region(
                "group_lsn",
                "Group LSNs",
                group_count * group_size,
                (group_lsn["type"].get("target") or "value") + "[]",
                "num_slots x lsn_groups_per_page",
                group_count,
                group_size,
            )
        self._slru_page_buffers(count)

    def _slru_page_buffers(self, count):
        table = self._pointer("page_buffer")
        pointer_size = int(
            self.snapshot.manifest["snapshot"].get("pointer_size") or 0
        )
        table_size = count * pointer_size
        if (
            table is None
            or pointer_size not in (4, 8)
            or table_size > MAX_POINTER_TABLE_BYTES
        ):
            return
        try:
            data = self.snapshot.read(
                table["value"]["target_offset"],
                table_size,
                table["value"]["target_segment"],
            )
        except (IndexError, OSError, KeyError):
            return
        addresses = [
            int.from_bytes(
                data[index:index + pointer_size],
                byteorder=self.snapshot.byte_order,
                signed=False,
            )
            for index in range(0, table_size, pointer_size)
        ]
        if len(addresses) < 2 or not all(addresses):
            return
        page_size = addresses[1] - addresses[0]
        if (
            page_size <= 0
            or page_size & (page_size - 1)
            or any(
                right - left != page_size
                for left, right in zip(addresses, addresses[1:])
            )
        ):
            return
        segment = self.snapshot.segment_at_address(
            addresses[0], page_size * count
        )
        if segment is None:
            return
        source = dict(table)
        source["path"] = "page_buffer[]"
        self._add_region(
            source,
            "SLRU page buffers",
            segment["id"],
            addresses[0] - segment["base_address_int"],
            page_size * count,
            "SLRU pages",
            "contiguous page_buffer[] targets",
            count,
            page_size,
        )

    def _hash_regions(self):
        self.claimed_paths.add("dir")
        directory = self._pointer("dir")
        count = self._numeric("dsize")
        if directory is None or not self._valid_count(count):
            return
        element_size = self._target_size(directory)
        if element_size <= 0:
            element_size = int(
                self.snapshot.manifest["snapshot"].get("pointer_size") or 0
            )
        if element_size <= 0:
            return
        self._add_pointer_region(
            "dir",
            "Hash directory",
            count * element_size,
            (directory["type"].get("target") or "HASHSEGMENT") + "[]",
            "dsize",
            count,
            element_size,
        )

    def _parallel_slot_regions(self):
        if self.count <= 1 or self.stride <= 0:
            return
        for row in self.rows:
            if (
                row["path"] in self.claimed_paths
                or row.get("depth") != 0
                or (row.get("type") or {}).get("kind") != "pointer"
            ):
                continue
            value = row.get("value") or {}
            allocation_id = value.get("target_allocation_id")
            target = self.snapshot.allocations_by_id.get(allocation_id)
            if (
                target is None
                or target.get("off") is None
                or target.get("segment", "main") != value.get("target_segment")
                or int(target["size"]) % self.count
            ):
                continue
            unit = int(target["size"]) // self.count
            expected = int(target["off"]) + self.index * unit
            if unit <= 0 or value.get("target_offset") != expected:
                continue
            if not self._parallel_neighbor_matches(row, target, unit):
                continue
            target_name = row["type"].get("target") or "bytes"
            if self._add_pointer_region(
                row["path"],
                "%s slot" % row["name"],
                unit,
                target_name,
                "parallel target allocation divided by instance count",
            ):
                self.claimed_paths.add(row["path"])

    def _parallel_neighbor_matches(self, row, target, unit):
        pointer_size = int((row.get("type") or {}).get("size") or 0)
        if pointer_size not in (4, 8):
            return False
        relative = row["absolute_offset"] - self.instance_offset
        neighbors = []
        if self.index + 1 < self.count:
            neighbors.append(self.index + 1)
        if self.index > 0:
            neighbors.append(self.index - 1)
        segment = self.snapshot.segment(target.get("segment", "main"))
        for neighbor in neighbors:
            offset = (
                int(self.allocation["off"])
                + neighbor * self.stride
                + relative
            )
            try:
                data = self.snapshot.read(
                    offset,
                    pointer_size,
                    self.allocation.get("segment", "main"),
                )
            except (IndexError, OSError, KeyError):
                continue
            address = int.from_bytes(
                data, byteorder=self.snapshot.byte_order, signed=False
            )
            expected = (
                segment["base_address_int"]
                + int(target["off"])
                + neighbor * unit
            )
            if address == expected:
                return True
        return False

    def _typed_pointee_regions(self):
        for row in self.rows:
            if (
                row["path"] in self.claimed_paths
                or row.get("depth") != 0
                or (row.get("type") or {}).get("kind") != "pointer"
                or self._target_kind(row) not in ("struct", "union")
            ):
                continue
            target_size = self._target_size(row)
            if target_size <= 0:
                continue
            target_name = row["type"].get("target") or "typed object"
            self._add_pointer_region(
                row["path"],
                "%s pointee" % row["name"],
                target_size,
                target_name,
                "DWARF pointee size",
                1,
                target_size,
            )


def discover_referenced_regions(
    snapshot,
    allocation,
    type_name,
    rows,
    instance_offset,
    stride,
    index,
    count,
):
    return ReferencedRegionResolver(
        snapshot,
        allocation,
        type_name,
        rows,
        instance_offset,
        stride,
        index,
        count,
    ).resolve()
