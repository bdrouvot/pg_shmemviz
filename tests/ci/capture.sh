#!/usr/bin/env bash

set -euo pipefail

project_root=$(cd "$(dirname "$0")/../.." && pwd)
pg_source_dir=${PG_SOURCE_DIR:?PG_SOURCE_DIR is required}
pg_prefix=${PG_PREFIX:?PG_PREFIX is required}
postgres_log=${RUNNER_TEMP:-/tmp}/pg_shmemviz-postgresql.log
debugger_kind=${DEBUGGER_KIND:?DEBUGGER_KIND is required}
build_jobs=2
debugger_path=
pg_port=${PGPORT:-55432}
pg_data=

cleanup()
{
	status=$?
	trap - EXIT
	if [[ -n "$pg_data" && -x "$pg_prefix/bin/pg_ctl" ]] &&
	   "$pg_prefix/bin/pg_ctl" -D "$pg_data" status >/dev/null 2>&1
	then
		"$pg_prefix/bin/pg_ctl" -D "$pg_data" -m immediate -w stop
	fi
	if [[ $status -ne 0 && -f "$postgres_log" ]]
	then
		cat "$postgres_log"
	fi
	exit "$status"
}
trap cleanup EXIT

case "$debugger_kind" in
	gdb|lldb)
		;;
	*)
		echo "unsupported debugger: $debugger_kind" >&2
		exit 1
		;;
esac

if ! debugger_path=$(command -v "$debugger_kind")
then
	echo "$debugger_kind is required" >&2
	exit 1
fi

for program in bison flex make python3
do
	if ! command -v "$program" >/dev/null
	then
		echo "$program is required" >&2
		exit 1
	fi
done

echo "Platform: $(uname -s) $(uname -m)"
"$debugger_path" --version
if [[ "$debugger_kind" == "gdb" ]]
then
	"$debugger_path" --batch --nx \
		-ex 'python import sys; print("GDB Python %d.%d" % sys.version_info[:2])' \
		-ex quit
else
	"$debugger_path" --batch --no-lldbinit \
		-o 'script import lldb; print("LLDB Python API available")' \
		-o quit
fi

if command -v nproc >/dev/null
then
	build_jobs=$(nproc)
elif command -v sysctl >/dev/null
then
	build_jobs=$(sysctl -n hw.ncpu)
fi

cd "$pg_source_dir"
./configure \
	--prefix="$pg_prefix" \
	--enable-debug \
	--enable-cassert \
	--without-icu \
	--without-readline \
	--without-zlib \
	CFLAGS="-O0 -g"
make -s -j"$build_jobs"
make -s install

make -s -C contrib/pg_buffercache -j"$build_jobs"
make -s -C contrib/pg_buffercache install
cd "$project_root"
make PG_CONFIG="$pg_prefix/bin/pg_config"
make PG_CONFIG="$pg_prefix/bin/pg_config" install

pg_data=$(mktemp -d "${RUNNER_TEMP:-/tmp}/pg_shmemviz-data.XXXXXX")
snapshot_dir=$(mktemp -d "${RUNNER_TEMP:-/tmp}/pg_shmemviz-snapshot.XXXXXX")

"$pg_prefix/bin/initdb" \
	-D "$pg_data" \
	--encoding=UTF8 \
	--locale=C \
	--no-sync

"$pg_prefix/bin/pg_ctl" \
	-D "$pg_data" \
	-l "$postgres_log" \
	-o "-F -p $pg_port -c listen_addresses=127.0.0.1 \
	    -c shared_buffers=16MB -c max_connections=20 \
	    -c dynamic_shared_memory_type=posix" \
	-w start

export PGHOST=127.0.0.1
export PGPORT=$pg_port
export PGDATABASE=postgres
PGUSER=$(id -un)
export PGUSER

"$pg_prefix/bin/psql" \
	-X \
	-v ON_ERROR_STOP=1 \
	-c "CREATE EXTENSION pg_buffercache" \
	-c "CREATE EXTENSION pg_shmemviz"

"$project_root/bin/pg_shmemviz" capture \
	--pg-config "$pg_prefix/bin/pg_config" \
	"--$debugger_kind" "$debugger_path" \
	--numa-scope none \
	--buffercache-details \
	"$snapshot_dir"

PYTHONPATH="$project_root" python3 - "$snapshot_dir" <<'PY'
import sys

from pg_shmemviz.snapshot import Snapshot


snapshot = Snapshot(sys.argv[1])
metadata = snapshot.public_metadata()
assert metadata["snapshot"]["wal_block_size"] > 0
assert metadata["summary"]["typed_allocations"] > 0
assert snapshot.layouts["PGPROC"]["size"] > 0

buffercache = metadata["buffercache"]
assert buffercache["installed"]
assert buffercache["summary"]
assert buffercache["details_captured"]
assert buffercache["detail_count"] > 0
assert "details_file" not in buffercache
slot_count = (
    buffercache["summary"]["buffers_used"]
    + buffercache["summary"]["buffers_unused"]
)
assert sum(
    item["buffers"] for item in buffercache["usage_counts"]
) == slot_count

entries = snapshot._load_buffercache_entries()
assert len(entries) == buffercache["detail_count"]
assert (
    len(snapshot._buffercache_resolutions) == buffercache["resolution_count"]
)
shared_database = next(
    identity for identity, resolution
    in snapshot._buffercache_resolutions.items()
    if resolution.get("relation_name") == "pg_catalog.pg_database"
)
buffer_id = next(
    int(entry["bufferid"]) for entry in entries.values()
    if "%d:%d:%d" % (
        entry["reldatabase"],
        entry["reltablespace"],
        entry["relfilenode"],
    ) == shared_database
)
descriptors = next(
    item for item in snapshot.allocations
    if item["name"] == "Buffer Descriptors"
)
blocks = next(
    item for item in snapshot.allocations
    if item["name"] == "Buffer Blocks"
)
descriptor_offset = (
    descriptors["off"] + (buffer_id - 1) * descriptors["overlay"]["stride"]
)
detail = snapshot.buffercache_entry(descriptors["id"], descriptor_offset)
assert detail["bufferid"] == buffer_id
expected_block_offset = (
    blocks["off"] + (buffer_id - 1) * detail["block_size"]
)
assert detail["block_offset"] == expected_block_offset
assert detail["relblocknumber"] == entries[str(buffer_id)]["relblocknumber"]
assert detail["database_name"] == "shared"
assert detail["tablespace_name"] == "pg_global"
assert detail["relation_name"] == "pg_catalog.pg_database"

pointer_descriptors = []
for layout in snapshot.layouts.values():
    for field in layout.get("fields", []):
        descriptor = field.get("type") or {}
        if descriptor.get("kind") == "pointer":
            pointer_descriptors.append(descriptor)
assert pointer_descriptors
assert any(
    descriptor.get("target_kind") and descriptor.get("target_size")
    for descriptor in pointer_descriptors
)

for segment in snapshot.segments:
    assert segment["size"] > 0
    snapshot.read(0, min(16, segment["size"]), segment["id"])

expected = {
    "ShmemIndex": {"Hash directory"},
    "XLOG Ctl": {
        "WAL block metadata",
        "WAL insertion locks and alignment",
        "WAL page buffers",
    },
    "Proc Header": {
        "PGPROC array",
        "Transaction IDs",
        "Subtransaction cache states",
        "Process status flags",
    },
    "transaction": {
        "Page-buffer pointers",
        "SLRU page buffers",
    },
}

for allocation_name, expected_regions in expected.items():
    allocation = next(
        item for item in snapshot.allocations
        if item["name"] == allocation_name
    )
    detail = snapshot.layout_detail(allocation["id"])
    regions = {item["name"] for item in detail["references"]}
    missing = expected_regions - regions
    assert not missing, (allocation_name, missing, regions)
    for reference in detail["references"]:
        segment = snapshot.segment(reference["segment"])
        assert reference["size"] > 0
        assert 0 <= reference["offset"] < segment["size"]
        assert reference["offset"] + reference["size"] <= segment["size"]

print(
    "Validated %d allocations, %d layouts, and %d segments"
    % (
        len(snapshot.allocations),
        len(snapshot.layouts),
        len(snapshot.segments),
    )
)
PY
