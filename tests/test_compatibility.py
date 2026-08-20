import json
import os
import tempfile
import unittest

from pg_shmemviz.comparison import SnapshotComparison
from pg_shmemviz.snapshot import Snapshot, SnapshotError
from test_comparison import write_snapshot


def update_json(path, update):
    with open(path, encoding="utf-8") as stream:
        document = json.load(stream)
    update(document)
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(document, stream)


class ComparisonCompatibilityTest(unittest.TestCase):
    def test_rejects_schema_byte_order_server_abi_and_layout_mismatches(self):
        cases = (
            (
                "manifest.json",
                lambda document: document.update(schema_version=1),
                "snapshot schema",
            ),
            (
                "manifest.json",
                lambda document: document["snapshot"].update(byte_order="big"),
                "byte order",
            ),
            (
                "manifest.json",
                lambda document: document["snapshot"].update(
                    server_version_num=210000
                ),
                "server ABI",
            ),
            (
                "manifest.json",
                lambda document: document["snapshot"].update(
                    wal_block_size=16384
                ),
                "WAL block size",
            ),
            (
                "layouts.json",
                lambda document: document["layouts"]["Demo"].update(size=16),
                "structure layouts",
            ),
        )
        for filename, update, message in cases:
            with self.subTest(message=message):
                with tempfile.TemporaryDirectory() as before_directory:
                    with tempfile.TemporaryDirectory() as after_directory:
                        write_snapshot(before_directory)
                        write_snapshot(after_directory)
                        update_json(
                            os.path.join(after_directory, filename), update
                        )
                        with self.assertRaisesRegex(SnapshotError, message):
                            SnapshotComparison(
                                Snapshot(before_directory),
                                Snapshot(after_directory),
                            )


if __name__ == "__main__":
    unittest.main()
