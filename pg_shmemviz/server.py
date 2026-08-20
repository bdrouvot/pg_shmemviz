"""Dependency-free local HTTP server for pg_shmemviz snapshots."""

from __future__ import print_function

import json
import mimetypes
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .comparison import SnapshotComparison
from .snapshot import Snapshot, SnapshotError


RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
MAX_MEMORY_WINDOW = 1024 * 1024


def parse_range(value, size):
    if not value:
        return None
    match = RANGE_RE.match(value.strip())
    if not match or "," in value:
        raise ValueError("unsupported Range header")
    first, last = match.groups()
    if not first and not last:
        raise ValueError("empty Range header")
    if not first:
        length = int(last)
        if length <= 0:
            raise ValueError("invalid suffix range")
        start = max(0, size - length)
        end = size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
    if start >= size or start > end:
        raise IndexError("range is outside the snapshot")
    return start, min(end, size - 1)


def viewer_directory():
    return os.path.join(os.path.dirname(__file__), "viewer")


class ShmemvizServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, snapshot, compare_snapshot=None):
        self.comparison = None
        if compare_snapshot is None:
            self.snapshots = {"after": snapshot}
        else:
            self.comparison = SnapshotComparison(snapshot, compare_snapshot)
            self.snapshots = {
                "before": snapshot,
                "after": compare_snapshot,
            }
        self.snapshot = self.snapshots["after"]
        self.metadata_bytes = {
            side: json.dumps(
                item.public_metadata(), separators=(",", ":")
            ).encode("utf-8")
            for side, item in self.snapshots.items()
        }
        self.comparison_bytes = (
            json.dumps(
                self.comparison.public_metadata(), separators=(",", ":")
            ).encode("utf-8")
            if self.comparison is not None
            else None
        )
        super(ShmemvizServer, self).__init__(address, ShmemvizHandler)


class ShmemvizHandler(BaseHTTPRequestHandler):
    server_version = "pg_shmemviz/%s" % __version__

    def do_HEAD(self):
        self._dispatch(True)

    def do_GET(self):
        self._dispatch(False)

    def _dispatch(self, head_only):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/snapshot":
            try:
                side = self._snapshot_side(query)
            except ValueError as error:
                return self.send_error(400, str(error))
            return self._send_bytes(
                self.server.metadata_bytes[side],
                "application/json",
                head_only,
            )
        if path == "/api/comparison":
            if self.server.comparison_bytes is None:
                return self.send_error(404, "Snapshot comparison is not active")
            return self._send_bytes(
                self.server.comparison_bytes, "application/json", head_only
            )
        if path == "/api/layout":
            try:
                side = self._snapshot_side(query)
                allocation_id = self._query_int(query, "allocation")
                index = self._query_int(query, "index", 0)
                type_name = self._query_text(query, "type") or None
                if allocation_id is None:
                    raise ValueError("missing allocation")
                detail = self.server.snapshots[side].layout_detail(
                    allocation_id, type_name, index
                )
            except (ValueError, IndexError) as error:
                return self.send_error(400, str(error))
            except KeyError as error:
                return self.send_error(404, str(error))
            data = json.dumps(detail, separators=(",", ":")).encode("utf-8")
            return self._send_bytes(data, "application/json", head_only)
        if path == "/api/layout-diff":
            if self.server.comparison is None:
                return self.send_error(404, "Snapshot comparison is not active")
            try:
                comparison_id = self._query_int(query, "comparison")
                index = self._query_int(query, "index", 0)
                type_name = self._query_text(query, "type") or None
                if comparison_id is None or not type_name:
                    raise ValueError("missing comparison allocation or type")
                detail = self.server.comparison.layout_diff(
                    comparison_id, type_name, index
                )
            except (ValueError, IndexError) as error:
                return self.send_error(400, str(error))
            except KeyError as error:
                return self.send_error(404, str(error))
            data = json.dumps(detail, separators=(",", ":")).encode("utf-8")
            return self._send_bytes(data, "application/json", head_only)
        if path == "/api/locate":
            try:
                side = self._snapshot_side(query)
                snapshot = self.server.snapshots[side]
                segment_id = self._query_text(query, "segment") or "main"
                segment = snapshot.segment(segment_id)
                offset = self._query_int(query, "offset")
                if offset is None or offset < 0 or offset >= segment["size"]:
                    raise ValueError("offset is outside the snapshot")
                allocation = snapshot.allocation_at(offset, segment_id)
            except ValueError as error:
                return self.send_error(400, str(error))
            except KeyError as error:
                return self.send_error(404, str(error))
            data = json.dumps(
                allocation, separators=(",", ":")
            ).encode("utf-8")
            return self._send_bytes(data, "application/json", head_only)
        if path == "/api/buffercache":
            try:
                side = self._snapshot_side(query)
                allocation_id = self._query_int(query, "allocation")
                offset = self._query_int(query, "offset")
                if allocation_id is None or offset is None:
                    raise ValueError("missing allocation or offset")
                detail = self.server.snapshots[side].buffercache_entry(
                    allocation_id, offset
                )
                if detail is None:
                    return self.send_error(
                        404, "No buffer cache slot at this location"
                    )
            except (ValueError, IndexError) as error:
                return self.send_error(400, str(error))
            except KeyError as error:
                return self.send_error(404, str(error))
            except SnapshotError as error:
                return self.send_error(500, str(error))
            data = json.dumps(detail, separators=(",", ":")).encode("utf-8")
            return self._send_bytes(data, "application/json", head_only)
        if path == "/api/memory":
            return self._send_memory(query, head_only)
        if path == "/api/diff":
            return self._send_diff(query, head_only)

        if path == "/":
            path = "/index.html"
        name = os.path.basename(path)
        if name not in (
            "index.html", "app.js", "style.css", "comparison.css"
        ):
            return self.send_error(404, "Not found")
        source = os.path.join(viewer_directory(), name)
        content_type = mimetypes.guess_type(source)[0] or "application/octet-stream"
        return self._send_file(source, content_type, head_only)

    def _send_memory(self, query, head_only):
        try:
            side = self._snapshot_side(query)
        except ValueError as error:
            return self.send_error(400, str(error))
        snapshot = self.server.snapshots[side]
        segment_id = self._query_text(query, "segment") or "main"
        try:
            segment = snapshot.segment(segment_id)
        except KeyError as error:
            return self.send_error(404, str(error))
        segment_size = segment["size"]
        selected = None
        if self.headers.get("Range"):
            try:
                selected = parse_range(
                    self.headers.get("Range"), segment_size
                )
            except ValueError:
                return self.send_error(400, "Invalid Range header")
            except IndexError:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % segment_size)
                self.end_headers()
                return
        else:
            try:
                offset = self._query_int(query, "offset", 0)
                length = self._query_int(query, "length", 256)
                if offset < 0 or offset >= segment_size:
                    raise ValueError("offset is outside the snapshot")
                if length < 1 or length > MAX_MEMORY_WINDOW:
                    raise ValueError("invalid memory window length")
                selected = (
                    offset,
                    min(segment_size - 1, offset + length - 1),
                )
            except ValueError as error:
                return self.send_error(400, str(error))
        start, end = selected
        data = snapshot.read(start, end - start + 1, segment_id)
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Range", "bytes %d-%d/%d" % (start, end, segment_size)
        )
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _send_diff(self, query, head_only):
        if self.server.comparison is None:
            return self.send_error(404, "Snapshot comparison is not active")
        try:
            comparison_id = self._query_int(query, "comparison")
            offset = self._query_int(query, "offset", 0)
            length = self._query_int(query, "length", 256)
            if comparison_id is None:
                raise ValueError("missing comparison allocation")
            if length < 1 or length > MAX_MEMORY_WINDOW:
                raise ValueError("invalid diff window length")
            detail = self.server.comparison.byte_diff(
                comparison_id, offset, length
            )
        except (ValueError, IndexError) as error:
            return self.send_error(400, str(error))
        except KeyError as error:
            return self.send_error(404, str(error))
        data = json.dumps(detail, separators=(",", ":")).encode("utf-8")
        return self._send_bytes(data, "application/json", head_only)

    def _snapshot_side(self, query):
        side = self._query_text(query, "snapshot") or "after"
        if side not in self.server.snapshots:
            raise ValueError("unknown snapshot side")
        return side

    @staticmethod
    def _query_text(query, name):
        values = query.get(name)
        return values[0] if values else ""

    @classmethod
    def _query_int(cls, query, name, default=None):
        value = cls._query_text(query, name)
        return int(value) if value else default

    def _send_file(self, path, content_type, head_only):
        try:
            with open(path, "rb") as stream:
                data = stream.read()
        except OSError as error:
            return self.send_error(500, str(error))
        return self._send_bytes(data, content_type, head_only)

    def _send_bytes(self, data, content_type, head_only):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def log_message(self, message, *args):
        sys.stderr.write(
            "%s - %s\n" % (self.log_date_time_string(), message % args)
        )


def run_server(
    snapshot_directory,
    host,
    port,
    open_browser,
    compare_directory=None,
):
    snapshot = Snapshot(snapshot_directory)
    compare_snapshot = (
        Snapshot(compare_directory) if compare_directory is not None else None
    )
    server = ShmemvizServer((host, port), snapshot, compare_snapshot)
    actual_port = server.server_address[1]
    url = "http://%s:%d/" % (host, actual_port)
    if compare_directory is None:
        print("pg_shmemviz viewer: %s" % url)
    else:
        print(
            "pg_shmemviz comparison: %s\n  before: %s\n  after:  %s"
            % (
                url,
                os.path.abspath(snapshot_directory),
                os.path.abspath(compare_directory),
            )
        )
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping pg_shmemviz")
    finally:
        server.server_close()
