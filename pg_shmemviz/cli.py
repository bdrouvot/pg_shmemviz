"""Command line interface for pg_shmemviz."""

from __future__ import print_function

import argparse
import os
import sys

from . import __version__
from .capture import NUMA_SCOPES, CaptureError, capture_snapshot
from .server import run_server
from .snapshot import SnapshotError


DEFAULT_PORT = 8765


def build_argument_parser():
    parser = argparse.ArgumentParser(
        description="Capture and inspect PostgreSQL shared memory"
    )
    parser.add_argument(
        "--version", action="version", version="%(prog)s " + __version__
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture = subparsers.add_parser(
        "capture", help="capture a server into an offline snapshot directory"
    )
    capture.add_argument("output", help="new or empty snapshot directory")
    capture.add_argument(
        "--dbname",
        default=os.environ.get("PGDATABASE", "postgres"),
        help="psql connection string or database name",
    )
    capture.add_argument("--pg-config", help="pg_config for the exact server build")
    capture.add_argument("--psql", help="psql executable")
    capture.add_argument("--postgres", help="unstripped postgres executable")
    debugger = capture.add_mutually_exclusive_group()
    debugger.add_argument("--gdb", help="use this gdb executable")
    debugger.add_argument("--lldb", help="use this lldb executable")
    capture.add_argument(
        "--numa-scope",
        choices=NUMA_SCOPES,
        default="pgproc",
        help="NUMA page-map scope (default: %(default)s)",
    )
    capture.add_argument(
        "--buffercache-details",
        action="store_true",
        help="capture one pg_buffercache record per valid shared buffer",
    )
    capture.add_argument(
        "--serve", action="store_true", help="start the viewer after capture"
    )
    capture.add_argument("--host", default="127.0.0.1")
    capture.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help="viewer port (default: %(default)s)",
    )
    capture.add_argument("--no-open", action="store_true")

    serve = subparsers.add_parser(
        "serve", help="serve one snapshot or compare two snapshots"
    )
    serve.add_argument("snapshot", help="snapshot directory, or before snapshot")
    serve.add_argument(
        "compare_snapshot",
        nargs="?",
        help="optional after snapshot to compare",
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help="viewer port (default: %(default)s)",
    )
    serve.add_argument("--no-open", action="store_true")
    return parser


def main(argv=None):
    arguments = build_argument_parser().parse_args(argv)
    try:
        if arguments.command == "capture":
            manifest = capture_snapshot(
                arguments.output,
                arguments.dbname,
                pg_config=arguments.pg_config,
                psql=arguments.psql,
                postgres=arguments.postgres,
                gdb=arguments.gdb,
                lldb=arguments.lldb,
                numa_scope=arguments.numa_scope,
                buffercache_details=arguments.buffercache_details,
            )
            summary = manifest["summary"]
            print(
                "Captured %d bytes and %d named allocations in %s"
                % (
                    manifest["snapshot"]["size"],
                    summary["allocation_count"],
                    os.path.abspath(arguments.output),
                )
            )
            if arguments.serve:
                run_server(
                    arguments.output,
                    arguments.host,
                    arguments.port,
                    not arguments.no_open,
                )
        else:
            run_server(
                arguments.snapshot,
                arguments.host,
                arguments.port,
                not arguments.no_open,
                arguments.compare_snapshot,
            )
    except (CaptureError, SnapshotError, OSError, ValueError) as error:
        print("pg_shmemviz: %s" % error, file=sys.stderr)
        raise SystemExit(2)
