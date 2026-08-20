import json
import tempfile
import threading
import unittest
from urllib.request import urlopen

from pg_shmemviz.server import ShmemvizServer
from pg_shmemviz.snapshot import Snapshot
from test_snapshot import add_buffercache, write_snapshot


class BufferCacheApiTest(unittest.TestCase):
    def test_serves_selected_buffer_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            write_snapshot(directory)
            add_buffercache(directory)
            server = ShmemvizServer(
                ("127.0.0.1", 0),
                Snapshot(directory),
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base = "http://127.0.0.1:%d" % server.server_address[1]
                with urlopen(base + "/api/snapshot") as response:
                    metadata = json.load(response)
                with urlopen(
                    base + "/api/buffercache?allocation=4&offset=33"
                ) as response:
                    detail = json.load(response)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

        self.assertTrue(metadata["buffercache"]["installed"])
        self.assertNotIn("details_file", metadata["buffercache"])
        self.assertEqual(detail["bufferid"], 1)
        self.assertEqual(detail["relfilenode"], 16384)
        self.assertEqual(detail["descriptor_offset"], 0)
        self.assertEqual(detail["block_offset"], 32)
        self.assertEqual(detail["database_name"], "postgres")
        self.assertEqual(detail["tablespace_name"], "pg_default")
        self.assertEqual(detail["relation_name"], "public.demo")


if __name__ == "__main__":
    unittest.main()
