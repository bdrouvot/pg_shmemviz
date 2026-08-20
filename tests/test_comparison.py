import json
import os
import tempfile
import unittest

from pg_shmemviz.comparison import SnapshotComparison
from pg_shmemviz.snapshot import Snapshot, SnapshotError


def write_snapshot(
    directory,
    alpha_offset=8,
    alpha_size=8,
    value=7,
    padding=0,
    include_gone=True,
    include_added=False,
    pointer_size=8,
    dsm_handle=None,
    pgstats_offset=8,
):
    memory = bytearray(64)
    memory[alpha_offset:alpha_offset + 4] = value.to_bytes(4, "little")
    memory[alpha_offset + 4] = padding
    allocations = [
        {
            "id": 0,
            "name": "Alpha",
            "segment": "main",
            "off": alpha_offset,
            "size": alpha_size,
            "allocated_size": alpha_size,
            "allocator_padding": 0,
            "category": "core",
            "synthetic": False,
            "overlay": {"type": "Demo", "stride": 8, "count": 1},
        },
        {
            "id": 1,
            "name": "Duplicate",
            "segment": "main",
            "off": 24,
            "size": 4,
            "allocated_size": 4,
            "allocator_padding": 0,
            "category": "core",
            "synthetic": False,
        },
        {
            "id": 2,
            "name": "Duplicate",
            "segment": "main",
            "off": 28,
            "size": 4,
            "allocated_size": 4,
            "allocator_padding": 0,
            "category": "core",
            "synthetic": False,
        },
    ]
    if include_gone:
        allocations.append(
            {
                "id": 3,
                "name": "Gone",
                "segment": "main",
                "off": 32,
                "size": 4,
                "allocated_size": 4,
                "allocator_padding": 0,
                "category": "core",
                "synthetic": False,
            }
        )
    if include_added:
        allocations.append(
            {
                "id": 4,
                "name": "Added",
                "segment": "main",
                "off": 36,
                "size": 4,
                "allocated_size": 4,
                "allocator_padding": 0,
                "category": "core",
                "synthetic": False,
            }
        )

    segments = [
        {
            "id": "main",
            "kind": "main",
            "file": "memory.bin",
            "base_address": "0x100000",
            "size": len(memory),
        }
    ]
    if dsm_handle is not None:
        segment_id = "dsm-%d" % dsm_handle
        dsm = bytearray(64)
        dsm[pgstats_offset:pgstats_offset + 4] = (99).to_bytes(4, "little")
        with open(os.path.join(directory, "%s.bin" % segment_id), "wb") as stream:
            stream.write(dsm)
        segments.append(
            {
                "id": segment_id,
                "kind": "dsm",
                "file": "%s.bin" % segment_id,
                "base_address": hex(0x200000 + dsm_handle * 0x1000),
                "size": len(dsm),
                "handle": dsm_handle,
            }
        )
        allocations.extend(
            [
                {
                    "id": 10,
                    "name": "DSA segment %d" % dsm_handle,
                    "segment": segment_id,
                    "off": 0,
                    "size": len(dsm),
                    "allocated_size": len(dsm),
                    "allocator_padding": 0,
                    "category": "dynamic-memory",
                    "synthetic": True,
                    "segment_extent": True,
                    "overlay": {
                        "type": "dsa_area_control",
                        "stride": len(dsm),
                        "count": 1,
                    },
                },
                {
                    "id": 11,
                    "name": "pgstats relation 1/42 body",
                    "segment": segment_id,
                    "off": pgstats_offset,
                    "size": 4,
                    "allocated_size": 4,
                    "allocator_padding": 0,
                    "category": "activity",
                    "synthetic": True,
                    "pgstats_role": "body",
                    "pgstats_kind": 2,
                    "pgstats_dboid": 1,
                    "pgstats_objid": "42",
                },
            ]
        )

    manifest = {
        "schema_version": 2,
        "created_at": "2026-08-15T00:00:00Z",
        "snapshot": {
            "base_address": "0x100000",
            "size": len(memory),
            "byte_order": "little",
            "pointer_size": pointer_size,
            "wal_block_size": 8192,
            "server_version": "20devel",
            "server_version_num": 200000,
        },
        "segments": segments,
        "server": {},
        "summary": {},
        "allocations": allocations,
    }
    layouts = {
        "schema_version": 1,
        "layouts": {
            "Demo": {
                "name": "Demo",
                "kind": "struct",
                "size": 8,
                "root": True,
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
            "dsa_area_control": {
                "name": "dsa_area_control",
                "kind": "struct",
                "size": 4,
                "root": True,
                "fields": [],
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


class SnapshotComparisonTest(unittest.TestCase):
    def test_matches_occurrences_and_reports_lifecycle_changes(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory)
                write_snapshot(
                    after_directory,
                    alpha_offset=12,
                    alpha_size=12,
                    value=9,
                    include_gone=False,
                    include_added=True,
                )
                comparison = SnapshotComparison(
                    Snapshot(before_directory), Snapshot(after_directory)
                )

        by_name = {}
        for pair in comparison.allocation_pairs:
            by_name.setdefault(pair["name"], []).append(pair)
        self.assertEqual(len(by_name["Duplicate"]), 2)
        self.assertTrue(
            all(pair["status"] == "unchanged" for pair in by_name["Duplicate"])
        )
        self.assertEqual(by_name["Gone"][0]["status"], "removed")
        self.assertEqual(by_name["Added"][0]["status"], "added")
        self.assertEqual(
            set(by_name["Alpha"][0]["changes"]),
            {"moved", "resized", "bytes"},
        )

    def test_matches_pgstats_by_semantic_identity_across_dsm_handles(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory, dsm_handle=10, pgstats_offset=8)
                write_snapshot(after_directory, dsm_handle=20, pgstats_offset=16)
                comparison = SnapshotComparison(
                    Snapshot(before_directory), Snapshot(after_directory)
                )

        pair = next(
            item
            for item in comparison.allocation_pairs
            if item["name"] == "pgstats relation 1/42 body"
        )
        self.assertIsNotNone(pair["before"])
        self.assertIsNotNone(pair["after"])
        self.assertEqual(pair["changes"], ["moved"])
        extents = [
            item
            for item in comparison.allocation_pairs
            if item["name"].startswith("DSA segment")
        ]
        self.assertEqual(len(extents), 1)
        self.assertEqual(extents[0]["status"], "changed")

    def test_unknown_dsm_with_new_handle_is_added_and_removed(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory, dsm_handle=10)
                write_snapshot(after_directory, dsm_handle=20)
                for directory in (before_directory, after_directory):
                    path = os.path.join(directory, "manifest.json")
                    with open(path) as stream:
                        manifest = json.load(stream)
                    manifest["allocations"] = [
                        allocation
                        for allocation in manifest["allocations"]
                        if not allocation.get("pgstats_role")
                    ]
                    with open(path, "w") as stream:
                        json.dump(manifest, stream)
                comparison = SnapshotComparison(
                    Snapshot(before_directory), Snapshot(after_directory)
                )

        extents = [
            pair
            for pair in comparison.allocation_pairs
            if pair["name"].startswith("DSA segment")
        ]
        self.assertEqual(
            {pair["status"] for pair in extents},
            {"added", "removed"},
        )

    def test_field_and_padding_diffs_use_allocation_relative_offsets(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory, value=7, padding=0)
                write_snapshot(
                    after_directory,
                    alpha_offset=12,
                    value=9,
                    padding=0xAB,
                )
                comparison = SnapshotComparison(
                    Snapshot(before_directory), Snapshot(after_directory)
                )
                pair = next(
                    item
                    for item in comparison.allocation_pairs
                    if item["name"] == "Alpha"
                )
                fields = comparison.layout_diff(pair["id"], "Demo", 0)
                byte_diff = comparison.byte_diff(pair["id"], 0, 8)

        self.assertEqual(fields["rows"]["value"]["status"], "changed")
        self.assertEqual(
            fields["rows"][".<padding-4>"]["status"], "changed"
        )
        self.assertIn(0, byte_diff["changed"])
        self.assertIn(4, byte_diff["changed"])
        self.assertEqual(byte_diff["before"][0], 7)
        self.assertEqual(byte_diff["after"][0], 9)

    def test_rejects_incompatible_pointer_size(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory, pointer_size=8)
                write_snapshot(after_directory, pointer_size=4)
                with self.assertRaisesRegex(
                    SnapshotError, "incompatible pointer size"
                ):
                    SnapshotComparison(
                        Snapshot(before_directory), Snapshot(after_directory)
                    )


if __name__ == "__main__":
    unittest.main()
