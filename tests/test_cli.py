import unittest

from pg_shmemviz.cli import build_argument_parser


class CliTest(unittest.TestCase):
    def test_serve_accepts_before_and_after_snapshots(self):
        arguments = build_argument_parser().parse_args(
            ["serve", "before-snapshot", "after-snapshot", "--no-open"]
        )

        self.assertEqual(arguments.snapshot, "before-snapshot")
        self.assertEqual(arguments.compare_snapshot, "after-snapshot")
        self.assertTrue(arguments.no_open)

    def test_capture_accepts_numa_scope(self):
        parser = build_argument_parser()

        default = parser.parse_args(["capture", "snapshot"])
        selected = parser.parse_args(
            ["capture", "snapshot", "--numa-scope", "buffers"]
        )

        self.assertEqual(default.numa_scope, "pgproc")
        self.assertEqual(selected.numa_scope, "buffers")

    def test_capture_accepts_buffercache_details(self):
        parser = build_argument_parser()

        default = parser.parse_args(["capture", "snapshot"])
        selected = parser.parse_args(
            ["capture", "snapshot", "--buffercache-details"]
        )

        self.assertFalse(default.buffercache_details)
        self.assertTrue(selected.buffercache_details)

    def test_capture_accepts_explicit_debugger(self):
        parser = build_argument_parser()

        gdb = parser.parse_args(["capture", "snapshot", "--gdb", "/bin/gdb"])
        lldb = parser.parse_args(
            ["capture", "snapshot", "--lldb", "/usr/bin/lldb"]
        )

        self.assertEqual(gdb.gdb, "/bin/gdb")
        self.assertIsNone(gdb.lldb)
        self.assertEqual(lldb.lldb, "/usr/bin/lldb")
        self.assertIsNone(lldb.gdb)

    def test_capture_rejects_two_debuggers(self):
        parser = build_argument_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(
                ["capture", "snapshot", "--gdb", "gdb", "--lldb", "lldb"]
            )


if __name__ == "__main__":
    unittest.main()
