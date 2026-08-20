import os
import tempfile
import unittest
from unittest import mock

from pg_shmemviz.capture import (
    CaptureError,
    _add_segment_allocations,
    _parse_buffercache_details,
    _parse_buffercache_resolutions,
    _resolve_debugger,
)


class DebuggerSelectionTest(unittest.TestCase):
    @mock.patch("pg_shmemviz.capture.shutil.which", return_value="/usr/bin/lldb")
    @mock.patch("pg_shmemviz.capture.sys.platform", "darwin")
    def test_macos_defaults_to_lldb(self, which):
        self.assertEqual(_resolve_debugger(), ("lldb", "/usr/bin/lldb"))
        which.assert_called_once_with("lldb")

    @mock.patch("pg_shmemviz.capture.shutil.which", return_value="/usr/bin/gdb")
    @mock.patch("pg_shmemviz.capture.sys.platform", "linux")
    def test_other_platforms_default_to_gdb(self, which):
        self.assertEqual(_resolve_debugger(), ("gdb", "/usr/bin/gdb"))
        which.assert_called_once_with("gdb")

    def test_explicit_debuggers_are_exclusive(self):
        with self.assertRaises(CaptureError):
            _resolve_debugger("/usr/bin/gdb", "/usr/bin/lldb")


class BufferCacheCaptureTest(unittest.TestCase):
    def test_parses_valid_buffer_rows(self):
        entries = _parse_buffercache_details(
            "bufferid,relfilenode,reltablespace,reldatabase,"
            "relforknumber,relblocknumber,isdirty,usagecount,"
            "pinning_backends\n"
            "1,16384,1663,5,0,7,t,3,1\n"
            "9,24576,1663,5,2,11,f,1,0\n"
        )

        self.assertEqual(
            entries["1"],
            {
                "bufferid": 1,
                "relfilenode": 16384,
                "reltablespace": 1663,
                "reldatabase": 5,
                "relforknumber": 0,
                "relblocknumber": 7,
                "isdirty": True,
                "usagecount": 3,
                "pinning_backends": 1,
            },
        )
        self.assertFalse(entries["9"]["isdirty"])
        self.assertEqual(entries["9"]["relforknumber"], 2)

    def test_parses_name_resolutions_by_storage_identity(self):
        resolutions = _parse_buffercache_resolutions(
            "reldatabase,reltablespace,relfilenode,database_name,"
            "tablespace_name,relation_name\n"
            "0,1664,1262,shared,pg_global,pg_catalog.pg_database\n"
            "5,1663,16384,postgres,pg_default,public.demo\n"
            "6,1663,24576,other,pg_default,\n"
        )

        self.assertEqual(
            resolutions["0:1664:1262"],
            {
                "database_name": "shared",
                "tablespace_name": "pg_global",
                "relation_name": "pg_catalog.pg_database",
            },
        )
        self.assertEqual(
            resolutions["6:1663:24576"],
            {
                "database_name": "other",
                "tablespace_name": "pg_default",
            },
        )

    def test_quotes_extension_schema_identifier(self):
        from pg_shmemviz.capture import _quote_identifier

        self.assertEqual(_quote_identifier('odd"schema'), '"odd""schema"')


class SegmentAllocationTest(unittest.TestCase):
    def test_adds_control_dsa_and_generic_segment_extents(self):
        layouts = {
            "dsm_control_header": {
                "size": 8,
                "fields": [],
            },
            "dsa_area_control": {
                "size": 64,
                "fields": [
                    {
                        "name": "handle",
                        "offset": 56,
                        "size": 4,
                    }
                ],
            },
        }
        segments = [
            {
                "id": "main",
                "kind": "main",
                "file": "memory.bin",
                "size": 128,
            },
            {
                "id": "dsm-control",
                "kind": "dsm-control",
                "file": "dsm-control.bin",
                "size": 64,
                "handle": 11,
            },
            {
                "id": "dsm-42",
                "kind": "dsm",
                "file": "dsm-42.bin",
                "size": 128,
                "handle": 42,
            },
            {
                "id": "dsm-43",
                "kind": "dsm",
                "file": "dsm-43.bin",
                "size": 128,
                "handle": 43,
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "dsm-42.bin"), "wb") as stream:
                data = bytearray(128)
                data[56:60] = (42).to_bytes(4, "little")
                stream.write(data)
            with open(os.path.join(directory, "dsm-43.bin"), "wb") as stream:
                stream.write(bytes(128))

            allocations = []
            _add_segment_allocations(
                allocations,
                layouts,
                segments,
                directory,
                "little",
            )

        self.assertEqual(len(allocations), 3)
        by_segment = {item["segment"]: item for item in allocations}
        self.assertEqual(
            by_segment["dsm-control"]["overlay"]["type"],
            "dsm_control_header",
        )
        self.assertEqual(by_segment["dsm-42"]["name"], "DSA segment 42")
        self.assertEqual(
            by_segment["dsm-42"]["overlay"]["type"],
            "dsa_area_control",
        )
        self.assertEqual(by_segment["dsm-43"]["name"], "DSM segment 43")
        self.assertNotIn("overlay", by_segment["dsm-43"])
        self.assertTrue(all(item["segment_extent"] for item in allocations))


if __name__ == "__main__":
    unittest.main()
