import json
import os
import tempfile
import unittest

from pg_shmemviz.references import discover_referenced_regions
from pg_shmemviz.snapshot import Snapshot


def write_snapshot(directory):
    base = 0x100000
    memory = bytearray(128)
    memory[16:20] = (42).to_bytes(4, "little")
    memory[24:32] = (base + 72).to_bytes(8, "little")
    memory[80:84] = (7).to_bytes(4, "little")
    memory[88:92] = (10).to_bytes(4, "little")
    memory[96:100] = (11).to_bytes(4, "little")
    manifest = {
        "schema_version": 1,
        "created_at": "2026-08-14T00:00:00Z",
        "snapshot": {
            "base_address": hex(base),
            "size": len(memory),
            "byte_order": "little",
            "pointer_size": 8,
        },
        "server": {},
        "summary": {},
        "allocations": [
            {
                "id": 0,
                "name": "Example array",
                "off": 16,
                "size": 48,
                "allocated_size": 48,
                "allocator_padding": 0,
                "category": "core",
                "synthetic": False,
                "overlay": {"type": "Example", "stride": 24, "count": 2},
            },
            {
                "id": 1,
                "name": "Pointer target",
                "off": 72,
                "size": 8,
                "allocated_size": 8,
                "allocator_padding": 0,
                "category": "core",
                "synthetic": False,
            },
            {
                "id": 2,
                "name": "Recursive value",
                "off": 80,
                "size": 48,
                "allocated_size": 48,
                "allocator_padding": 0,
                "category": "core",
                "synthetic": False,
                "overlay": {"type": "Recursive", "stride": 48, "count": 1},
            },
        ],
    }
    layouts = {
        "schema_version": 1,
        "layouts": {
            "Example": {
                "name": "Example",
                "kind": "struct",
                "size": 16,
                "root": True,
                "fields": [
                    {
                        "name": "number",
                        "offset": 0,
                        "size": 4,
                        "type": {
                            "kind": "integer",
                            "name": "uint32",
                            "size": 4,
                            "signed": False,
                        },
                    },
                    {
                        "name": "target",
                        "offset": 8,
                        "size": 8,
                        "type": {
                            "kind": "pointer",
                            "name": "Inner *",
                            "size": 8,
                            "target": "Inner",
                            "target_kind": "struct",
                            "target_size": 8,
                        },
                    },
                ],
            },
            "Inner": {
                "name": "Inner",
                "kind": "struct",
                "size": 8,
                "root": False,
                "fields": [
                    {
                        "name": "value",
                        "offset": 0,
                        "size": 4,
                        "type": {
                            "kind": "integer",
                            "name": "uint32",
                            "size": 4,
                            "signed": False,
                        },
                    }
                ],
            },
            "Recursive": {
                "name": "Recursive",
                "kind": "struct",
                "size": 48,
                "root": True,
                "fields": [
                    {
                        "name": "inner",
                        "offset": 0,
                        "size": 8,
                        "type": {
                            "kind": "struct",
                            "name": "Inner",
                            "layout": "Inner",
                            "size": 8,
                        },
                    },
                    {
                        "name": "items",
                        "offset": 8,
                        "size": 40,
                        "type": {
                            "kind": "array",
                            "name": "Inner[5]",
                            "size": 40,
                            "count": 5,
                            "element": {
                                "kind": "struct",
                                "name": "Inner",
                                "layout": "Inner",
                                "size": 8,
                            },
                        },
                    },
                ],
            },
        },
        "warnings": [],
    }
    with open(os.path.join(directory, "memory.bin"), "wb") as stream:
        stream.write(memory)
    with open(os.path.join(directory, "manifest.json"), "w") as stream:
        json.dump(manifest, stream)
    with open(os.path.join(directory, "layouts.json"), "w") as stream:
        json.dump(layouts, stream)


def upgrade_to_schema2(directory):
    dsm_base = 0x200000
    dsm = bytes(range(32))
    with open(os.path.join(directory, "dsm-42.bin"), "wb") as stream:
        stream.write(dsm)
    with open(os.path.join(directory, "manifest.json")) as stream:
        manifest = json.load(stream)
    manifest["schema_version"] = 2
    manifest["segments"] = [
        {
            "id": "main",
            "kind": "main",
            "file": "memory.bin",
            "base_address": manifest["snapshot"]["base_address"],
            "size": manifest["snapshot"]["size"],
        },
        {
            "id": "dsm-42",
            "kind": "dsm",
            "file": "dsm-42.bin",
            "base_address": hex(dsm_base),
            "size": len(dsm),
            "handle": 42,
        },
    ]
    manifest["allocations"].append(
        {
            "id": 3,
            "name": "DSM pointer target",
            "segment": "dsm-42",
            "off": 8,
            "size": 8,
            "allocated_size": 8,
            "allocator_padding": 0,
            "category": "dynamic-memory",
            "synthetic": True,
        }
    )
    with open(os.path.join(directory, "manifest.json"), "w") as stream:
        json.dump(manifest, stream)
    with open(os.path.join(directory, "memory.bin"), "r+b") as stream:
        stream.seek(24)
        stream.write((dsm_base + 8).to_bytes(8, "little"))


def add_buffercache(directory):
    with open(os.path.join(directory, "manifest.json")) as stream:
        manifest = json.load(stream)
    manifest["allocations"].extend(
        [
            {
                "id": 3,
                "name": "Buffer Descriptors",
                "off": 0,
                "size": 32,
                "allocated_size": 32,
                "allocator_padding": 0,
                "category": "buffers",
                "synthetic": False,
                "overlay": {"type": "BufferDesc", "stride": 16, "count": 2},
            },
            {
                "id": 4,
                "name": "Buffer Blocks",
                "off": 32,
                "size": 16,
                "allocated_size": 16,
                "allocator_padding": 0,
                "category": "buffers",
                "synthetic": False,
            },
        ]
    )
    manifest["buffercache"] = {
        "installed": True,
        "version": "1.7",
        "summary": {
            "buffers_used": 1,
            "buffers_unused": 1,
            "buffers_dirty": 1,
            "buffers_pinned": 0,
            "usagecount_avg": 3.0,
        },
        "usage_counts": [],
        "details_captured": True,
        "details_file": "buffercache.json",
        "detail_count": 1,
        "resolution_count": 1,
        "relation_resolution": "shared_and_capture_database",
    }
    with open(os.path.join(directory, "manifest.json"), "w") as stream:
        json.dump(manifest, stream)
    with open(os.path.join(directory, "buffercache.json"), "w") as stream:
        json.dump(
            {
                "schema_version": 1,
                "entries": {
                    "1": {
                        "bufferid": 1,
                        "reldatabase": 5,
                        "reltablespace": 1663,
                        "relfilenode": 16384,
                        "relforknumber": 0,
                        "relblocknumber": 7,
                        "isdirty": True,
                        "usagecount": 3,
                        "pinning_backends": 0,
                    }
                },
                "resolutions": {
                    "5:1663:16384": {
                        "database_name": "postgres",
                        "tablespace_name": "pg_default",
                        "relation_name": "public.demo",
                    }
                },
            },
            stream,
        )


def write_xlog_snapshot(directory):
    base = 0x300000
    memory = bytearray(32768)
    memory[0:4] = (1).to_bytes(4, "little")
    memory[8:16] = (base + 256).to_bytes(8, "little")
    memory[16:24] = (base + 8192).to_bytes(8, "little")
    manifest = {
        "schema_version": 1,
        "created_at": "2026-08-16T00:00:00Z",
        "snapshot": {
            "base_address": hex(base),
            "size": len(memory),
            "byte_order": "little",
            "pointer_size": 8,
            "wal_block_size": 8192,
        },
        "server": {},
        "summary": {},
        "allocations": [
            {
                "id": 0,
                "name": "XLOG Ctl",
                "off": 0,
                "size": len(memory),
                "allocated_size": len(memory),
                "allocator_padding": 0,
                "category": "wal",
                "synthetic": False,
                "overlay": {
                    "type": "XLogCtlData",
                    "stride": 24,
                    "count": 1,
                },
            }
        ],
    }
    uint32 = {
        "kind": "integer",
        "name": "uint32",
        "size": 4,
        "signed": False,
    }

    def pointer(target, target_size):
        return {
            "kind": "pointer",
            "name": "%s *" % target,
            "size": 8,
            "target": target,
            "target_kind": "integer",
            "target_size": target_size,
        }

    layouts = {
        "schema_version": 1,
        "layouts": {
            "XLogCtlData": {
                "name": "XLogCtlData",
                "kind": "struct",
                "size": 24,
                "root": True,
                "fields": [
                    {
                        "name": "XLogCacheBlck",
                        "offset": 0,
                        "size": 4,
                        "type": uint32,
                    },
                    {
                        "name": "xlblocks",
                        "offset": 8,
                        "size": 8,
                        "type": pointer("XLogRecPtr", 8),
                    },
                    {
                        "name": "pages",
                        "offset": 16,
                        "size": 8,
                        "type": pointer("char", 1),
                    },
                ],
            }
        },
        "warnings": [],
    }
    with open(os.path.join(directory, "memory.bin"), "wb") as stream:
        stream.write(memory)
    with open(os.path.join(directory, "manifest.json"), "w") as stream:
        json.dump(manifest, stream)
    with open(os.path.join(directory, "layouts.json"), "w") as stream:
        json.dump(layouts, stream)


class SnapshotTest(unittest.TestCase):
    def test_layout_detail_decodes_fields_and_both_padding_classes(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            snapshot = Snapshot(directory)
            detail = snapshot.layout_detail(0)

        rows = {(row["kind"], row["offset"]): row for row in detail["rows"]}
        self.assertEqual(rows[("field", 0)]["value"]["numeric"], 42)
        self.assertEqual(rows[("padding", 4)]["size"], 4)
        self.assertEqual(rows[("element-padding", 16)]["size"], 8)
        pointer = rows[("field", 8)]["value"]
        self.assertEqual(pointer["target_offset"], 72)
        self.assertEqual(pointer["target_allocation_name"], "Pointer target")

        self.assertEqual(detail["allocation_size"], 48)
        self.assertEqual(len(detail["references"]), 1)
        reference = detail["references"][0]
        self.assertEqual(reference["name"], "target pointee")
        self.assertEqual(reference["source_path"], "target")
        self.assertEqual(reference["offset"], 72)
        self.assertEqual(reference["size"], 8)
        self.assertEqual(reference["type"], "Inner")
        self.assertEqual(reference["basis"], "DWARF pointee size")
        self.assertEqual(reference["target_allocation_name"], "Pointer target")

    def test_xlog_recipe_bounds_metadata_and_page_buffers(self):
        with tempfile.TemporaryDirectory() as directory:
            write_xlog_snapshot(directory)
            snapshot = Snapshot(directory)
            detail = snapshot.layout_detail(0)

        references = {
            reference["name"]: reference
            for reference in detail["references"]
        }
        self.assertEqual(
            references["WAL block metadata"]["size"],
            2 * 8,
        )
        self.assertEqual(
            references["WAL page buffers"]["size"],
            2 * 8192,
        )
        self.assertEqual(references["WAL page buffers"]["count"], 2)
        self.assertEqual(references["WAL page buffers"]["offset"], 8192)
        self.assertNotIn("pages pointee", references)

    def test_proc_recipe_derives_prepared_transaction_slots_from_adjacency(self):
        class FakeSnapshot(object):
            layouts = {}
            allocations_by_id = {}
            manifest = {"snapshot": {"pointer_size": 8}}
            byte_order = "little"

            @staticmethod
            def segment(segment_id):
                return {"id": segment_id, "size": 512}

            @staticmethod
            def allocation_at(offset, segment_id):
                return None

            @staticmethod
            def numa_distribution(offset, size, segment_id):
                return None

        def pointer_row(path, source_offset, target_offset, target, size):
            return {
                "kind": "field",
                "name": path,
                "path": path,
                "depth": 0,
                "absolute_offset": source_offset,
                "size": 8,
                "type": {
                    "kind": "pointer",
                    "target": target,
                    "target_size": size,
                },
                "value": {
                    "target_segment": "main",
                    "target_offset": target_offset,
                },
            }

        rows = [
            pointer_row("allProcs", 0, 100, "PGPROC", 16),
            pointer_row("xids", 8, 148, "TransactionId", 4),
            pointer_row("subxidStates", 16, 160, "XidCacheStatus", 8),
            pointer_row("statusFlags", 24, 184, "uint8", 1),
            {
                "kind": "field",
                "name": "allProcCount",
                "path": "allProcCount",
                "depth": 0,
                "absolute_offset": 32,
                "size": 4,
                "type": {"kind": "integer"},
                "value": {"numeric": 2},
            },
        ]
        references = discover_referenced_regions(
            FakeSnapshot(),
            {"id": 0, "off": 0, "size": 64, "segment": "main"},
            "PROC_HDR",
            rows,
            0,
            64,
            0,
            1,
        )

        by_name = {reference["name"]: reference for reference in references}
        self.assertEqual(by_name["PGPROC array"]["count"], 3)
        self.assertEqual(by_name["Transaction IDs"]["size"], 12)
        self.assertEqual(by_name["Subtransaction cache states"]["size"], 24)
        self.assertEqual(by_name["Process status flags"]["size"], 3)

    def test_second_array_instance_uses_stride(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            snapshot = Snapshot(directory)
            detail = snapshot.layout_detail(0, index=1)

        self.assertEqual(detail["instance_offset"], 40)
        self.assertEqual(detail["stride"], 24)
        self.assertEqual(detail["count"], 2)

    def test_buffercache_maps_descriptors_and_blocks_to_same_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            add_buffercache(directory)
            snapshot = Snapshot(directory)

            descriptor = snapshot.buffercache_entry(3, 16)
            block = snapshot.buffercache_entry(4, 33)
            unused = snapshot.buffercache_entry(4, 40)
            public = snapshot.public_metadata()["buffercache"]

        self.assertEqual(descriptor["bufferid"], 2)
        self.assertTrue(descriptor["unused"])
        self.assertEqual(descriptor["block_offset"], 40)
        self.assertEqual(block["bufferid"], 1)
        self.assertEqual(block["descriptor_offset"], 0)
        self.assertEqual(block["relblocknumber"], 7)
        self.assertEqual(block["block_size"], 8)
        self.assertEqual(unused["bufferid"], 2)
        self.assertEqual(block["database_name"], "postgres")
        self.assertEqual(block["tablespace_name"], "pg_default")
        self.assertEqual(block["relation_name"], "public.demo")
        self.assertNotIn("details_file", public)

    def test_public_metadata_exposes_only_root_type_summaries(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            snapshot = Snapshot(directory)

        self.assertEqual(
            snapshot.public_metadata()["types"],
            [
                {"name": "Example", "size": 16, "kind": "struct"},
                {"name": "Recursive", "size": 48, "kind": "struct"},
            ],
        )

    def test_nested_structs_and_arrays_expand_recursively(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            snapshot = Snapshot(directory)
            detail = snapshot.layout_detail(2)

        rows = {row["name"]: row for row in detail["rows"]}
        inner = rows["inner"]
        self.assertEqual(inner["children"][0]["path"], "inner.value")
        self.assertEqual(inner["children"][0]["value"]["numeric"], 7)
        self.assertEqual(inner["children"][1]["kind"], "padding")
        items = rows["items"]["children"]
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0]["path"], "items[0]")
        self.assertEqual(items[0]["children"][0]["value"]["numeric"], 10)
        self.assertEqual(items[1]["children"][0]["value"]["numeric"], 11)

    def test_schema2_reads_segments_and_resolves_cross_segment_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            upgrade_to_schema2(directory)
            snapshot = Snapshot(directory)
            detail = snapshot.layout_detail(0)

            self.assertEqual(snapshot.read(8, 4, "dsm-42"), bytes(range(8, 12)))
            self.assertEqual(
                snapshot.allocation_at(9, "dsm-42")["name"],
                "DSM pointer target",
            )

        pointer = next(row for row in detail["rows"] if row["name"] == "target")
        self.assertEqual(pointer["value"]["target_segment"], "dsm-42")
        self.assertEqual(pointer["value"]["target_offset"], 8)
        self.assertEqual(
            pointer["value"]["target_allocation_name"], "DSM pointer target"
        )


if __name__ == "__main__":
    unittest.main()
