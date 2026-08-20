import json
import tempfile
import threading
import unittest
from urllib.request import urlopen

from pg_shmemviz.server import ShmemvizServer
from pg_shmemviz.snapshot import Snapshot
from test_comparison import write_snapshot


class ComparisonApiTest(unittest.TestCase):
    def test_serves_side_metadata_and_allocation_relative_diffs(self):
        with tempfile.TemporaryDirectory() as before_directory:
            with tempfile.TemporaryDirectory() as after_directory:
                write_snapshot(before_directory, value=7, padding=0)
                write_snapshot(
                    after_directory,
                    alpha_offset=12,
                    value=9,
                    padding=0xAB,
                )
                server = ShmemvizServer(
                    ("127.0.0.1", 0),
                    Snapshot(before_directory),
                    Snapshot(after_directory),
                )
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    base = "http://127.0.0.1:%d" % server.server_address[1]
                    with urlopen(base + "/api/comparison") as response:
                        comparison = json.load(response)
                    alpha = next(
                        pair
                        for pair in comparison["allocations"]
                        if pair["name"] == "Alpha"
                    )
                    with urlopen(
                        base + "/api/snapshot?snapshot=before"
                    ) as response:
                        before = json.load(response)
                    with urlopen(
                        base
                        + "/api/diff?comparison=%d&offset=0&length=8"
                        % alpha["id"]
                    ) as response:
                        byte_diff = json.load(response)
                    with urlopen(
                        base
                        + "/api/layout-diff?comparison=%d&type=Demo&index=0"
                        % alpha["id"]
                    ) as response:
                        layout_diff = json.load(response)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()

        self.assertEqual(before["created_at"], "2026-08-15T00:00:00Z")
        self.assertEqual(byte_diff["changed"], [0, 4])
        self.assertEqual(layout_diff["rows"]["value"]["status"], "changed")
        self.assertEqual(
            layout_diff["rows"][".<padding-4>"]["status"], "changed"
        )


if __name__ == "__main__":
    unittest.main()
