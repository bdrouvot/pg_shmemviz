"""Capture PostgreSQL shared memory and exact build layouts."""

from __future__ import division

import csv
import datetime
import io
import json
import os
import shutil
import subprocess
import sys

from .numa import distribution as numa_distribution


NUMA_SCOPES = ("pgproc", "buffers", "all", "none")

# These roots seed recursive type discovery. Referenced nested layouts are
# added while the exporter walks each field.
ROOT_TYPES = (
    "PGShmemHeader",
    "ShmemAllocatorData",
    "HASHHDR",
    "BufferTag",
    "BufferDesc",
    "BufferDescPadded",
    "ConditionVariable",
    "ConditionVariableMinimallyPadded",
    "CkptSortItem",
    "BufferStrategyControl",
    "PGPROC",
    "PROC_HDR",
    "ProcArrayStruct",
    "ControlFileData",
    "XLogCtlData",
    "PMSignalData",
    "ProcSignalSlot",
    "ProcSignalHeader",
    "PgBackendStatus",
    "LWLock",
    "LWLockPadded",
    "CheckpointerShmemStruct",
    "WalSndCtlData",
    "WalRcvData",
    "ReplicationSlotCtlData",
    "AsyncQueueControl",
    "AutoVacuumShmemStruct",
    "BackgroundWorkerArray",
    "PgArchData",
    "SlruSharedData",
    "PgStat_ShmemControl",
    "PgStatShared_HashEntry",
    "PgStatShared_Archiver",
    "PgStatShared_BgWriter",
    "PgStatShared_Checkpointer",
    "PgStatShared_IO",
    "PgStatShared_Lock",
    "PgStatShared_SLRU",
    "PgStatShared_Wal",
    "PgStatShared_Database",
    "PgStatShared_Relation",
    "PgStatShared_Index",
    "PgStatShared_Function",
    "PgStatShared_Subscription",
    "PgStatShared_ReplSlot",
    "PgStatShared_Backend",
    "dsa_segment_header",
    "dsa_area_control",
    "dsm_control_header",
    "dsm_control_item",
    "dshash_table_control",
    "dshash_table_item",
    "DSMRegistryCtxStruct",
    "DSMRegistryEntry",
)


# Allocation names connect byte ranges reported by SQL to matching C types.
OVERLAY_RULES = {
    "ShmemIndex": {"type": "HASHHDR"},
    "Buffer Descriptors": {
        "type": "BufferDesc",
        "stride_type": "BufferDescPadded",
        "mode": "array",
    },
    "Buffer IO Condition Variables": {
        "type": "ConditionVariable",
        "stride_type": "ConditionVariableMinimallyPadded",
        "mode": "array",
    },
    "Checkpoint BufferIds": {"type": "CkptSortItem", "mode": "array"},
    "Buffer Strategy Status": {"type": "BufferStrategyControl"},
    "PGPROC structures": {
        "type": "PGPROC",
        "mode": "array",
        "count_from": ("Proc Header", "PROC_HDR", "allProcCount"),
    },
    "Proc Header": {"type": "PROC_HDR"},
    "Proc Array": {"type": "ProcArrayStruct"},
    "Control File": {"type": "ControlFileData"},
    "XLOG Ctl": {"type": "XLogCtlData"},
    "PMSignalState": {"type": "PMSignalData"},
    "ProcSignal": {"type": "ProcSignalHeader"},
    "Backend Status Array": {"type": "PgBackendStatus", "mode": "array"},
    "Main LWLock array": {"type": "LWLockPadded", "mode": "array"},
    "Checkpointer Data": {"type": "CheckpointerShmemStruct"},
    "Wal Sender Ctl": {"type": "WalSndCtlData"},
    "Wal Receiver Ctl": {"type": "WalRcvData"},
    "ReplicationSlot Ctl": {"type": "ReplicationSlotCtlData"},
    "Async Queue Control": {"type": "AsyncQueueControl"},
    "AutoVacuum Data": {"type": "AutoVacuumShmemStruct"},
    "Background Worker Data": {"type": "BackgroundWorkerArray"},
    "Archiver Data": {"type": "PgArchData"},
    "Shared Memory Stats": {"type": "PgStat_ShmemControl"},
    "DSM Registry Data": {"type": "DSMRegistryCtxStruct"},
    "transaction": {"type": "SlruSharedData"},
    "subtransaction": {"type": "SlruSharedData"},
    "multixact_offset": {"type": "SlruSharedData"},
    "multixact_member": {"type": "SlruSharedData"},
    "commit_timestamp": {"type": "SlruSharedData"},
    "serializable": {"type": "SlruSharedData"},
}


class CaptureError(Exception):
    pass


def _run(command, env=None):
    process = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        env=env,
        check=False,
    )
    if process.returncode:
        detail = (process.stderr or process.stdout).strip()
        raise CaptureError("%s failed: %s" % (command[0], detail))
    return process.stdout


def _psql_command(psql, dbname, sql, tuples_only=True):
    command = [
        psql,
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "--dbname",
        dbname,
    ]
    if tuples_only:
        command.extend(("-A", "-t", "-q"))
    command.extend(("-c", sql))
    return command


def _quote_literal(value):
    return "'" + value.replace("'", "''") + "'"


def _quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def _resolve_debugger(gdb=None, lldb=None):
    if gdb and lldb:
        raise CaptureError("--gdb and --lldb cannot be used together")
    if gdb:
        return "gdb", gdb
    if lldb:
        return "lldb", lldb

    # LLDB is the native reader for Mach O and DWARF. Use GDB elsewhere.
    kind = "lldb" if sys.platform == "darwin" else "gdb"
    path = shutil.which(kind)
    if not path:
        raise CaptureError("%s was not found" % kind)
    return kind, path


def resolve_programs(
    pg_config=None, psql=None, postgres=None, gdb=None, lldb=None
):
    if pg_config:
        pg_config = os.path.abspath(os.path.expanduser(pg_config))
        bindir = _run([pg_config, "--bindir"]).strip()
    else:
        candidate = shutil.which("pg_config")
        if not candidate:
            raise CaptureError("pg_config was not found")
        pg_config = candidate
        bindir = _run([pg_config, "--bindir"]).strip()
    debugger_kind, debugger = _resolve_debugger(gdb, lldb)
    result = {
        "pg_config": pg_config,
        "psql": psql or os.path.join(bindir, "psql"),
        "postgres": postgres or os.path.join(bindir, "postgres"),
        "debugger_kind": debugger_kind,
        "debugger": debugger,
    }
    for name, path in result.items():
        if name == "debugger_kind":
            continue
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise CaptureError("%s is not executable: %s" % (name, path))
    return result


def export_layouts(
    debugger_kind, debugger, postgres, output_path, script_path
):
    # Both debugger scripts consume these values and emit the same JSON schema.
    environment = os.environ.copy()
    environment["PG_SHMEMVIZ_LAYOUT_OUTPUT"] = output_path
    environment["PG_SHMEMVIZ_LAYOUT_TYPES"] = json.dumps(ROOT_TYPES)
    if debugger_kind == "gdb":
        command = [
            debugger,
            "--batch",
            "--nx",
            "-ex",
            "set complaints 0",
            "-ex",
            "source %s" % script_path,
            postgres,
        ]
    elif debugger_kind == "lldb":
        quoted_script = script_path.replace("\\", "\\\\").replace('"', '\\"')
        command = [
            debugger,
            "--batch",
            "--no-lldbinit",
            "-o",
            'command script import "%s"' % quoted_script,
            postgres,
        ]
    else:
        raise CaptureError("unsupported debugger: %s" % debugger_kind)
    _run(command, env=environment)
    try:
        with open(output_path, "r", encoding="utf-8") as stream:
            document = json.load(stream)
    except (OSError, ValueError) as error:
        raise CaptureError("could not read generated layouts: %s" % error)
    if not document.get("layouts"):
        raise CaptureError(
            "no structure layouts were found; build PostgreSQL with --enable-debug"
        )
    return document


def _parse_allocations(csv_text):
    result = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        name = row["name"] or None
        off = int(row["off"]) if row["off"] else None
        size = int(row["size"])
        allocated_size = int(row["allocated_size"])
        item = {
            "name": name or "<unused>",
            "segment": "main",
            "off": off,
            "size": size,
            "allocated_size": allocated_size,
            "allocator_padding": max(0, allocated_size - size),
            "category": allocation_category(name),
            "synthetic": False,
        }
        if name == "<anonymous>":
            item["category"] = "anonymous"
        elif name is None:
            item["category"] = "unused"
        if off is not None:
            item["extent_off"] = max(
                0, off - item["allocator_padding"]
            )
        result.append(item)
    return result


def _parse_buffercache_details(csv_text):
    entries = {}
    integer_fields = (
        "relfilenode",
        "reltablespace",
        "reldatabase",
        "relforknumber",
        "relblocknumber",
        "usagecount",
        "pinning_backends",
    )
    for row in csv.DictReader(io.StringIO(csv_text)):
        if row.get("record_type") not in (None, "buffer"):
            continue
        buffer_id = int(row["bufferid"])
        entry = {"bufferid": buffer_id}
        for field in integer_fields:
            if row[field]:
                entry[field] = int(row[field])
        if row["isdirty"]:
            entry["isdirty"] = row["isdirty"] == "t"
        entries[str(buffer_id)] = entry
    return entries


def _parse_buffercache_resolutions(csv_text):
    resolutions = {}
    for row in csv.DictReader(io.StringIO(csv_text)):
        if row.get("record_type") not in (None, "resolution"):
            continue
        identity = "%d:%d:%d" % (
            int(row["reldatabase"]),
            int(row["reltablespace"]),
            int(row["relfilenode"]),
        )
        resolution = {}
        for field in (
            "database_name",
            "tablespace_name",
            "relation_name",
        ):
            if row[field]:
                resolution[field] = row[field]
        if resolution:
            resolutions[identity] = resolution
    return resolutions


def _discover_buffercache(psql, dbname):
    output = _run(
        _psql_command(
            psql,
            dbname,
            "SELECT COALESCE(("
            "SELECT json_build_object("
            "'schema', n.nspname, 'version', e.extversion)::text "
            "FROM pg_catalog.pg_extension e "
            "JOIN pg_catalog.pg_namespace n "
            "ON n.oid = e.extnamespace "
            "WHERE e.extname = 'pg_buffercache'"
            "), 'null')",
        )
    ).strip()
    try:
        return json.loads(output)
    except ValueError as error:
        raise CaptureError(
            "pg_buffercache discovery returned invalid metadata: %s" % error
        )


def _capture_buffercache(
    psql,
    dbname,
    output_directory,
    capture_details=False,
):
    extension = _discover_buffercache(psql, dbname)
    if extension is None:
        if capture_details:
            raise CaptureError(
                "--buffercache-details requires pg_buffercache"
            )
        return {
            "installed": False,
            "details_captured": False,
        }

    schema = extension["schema"]
    quoted_schema = _quote_identifier(schema)
    function_count = int(
        _run(
            _psql_command(
                psql,
                dbname,
                "SELECT count(*) "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n "
                "ON n.oid = p.pronamespace "
                "WHERE n.nspname = %s "
                "AND p.proname IN ("
                "'pg_buffercache_summary', "
                "'pg_buffercache_usage_counts'"
                ") AND p.pronargs = 0"
                % _quote_literal(schema),
            )
        ).strip()
    )
    metadata = {
        "installed": True,
        "schema": schema,
        "version": extension["version"],
        "summary": None,
        "usage_counts": [],
        "details_captured": False,
    }
    if function_count == 2:
        summary_output = _run(
            _psql_command(
                psql,
                dbname,
                "SELECT row_to_json(value)::text "
                "FROM %s.pg_buffercache_summary() AS value"
                % quoted_schema,
            )
        ).strip()
        usage_output = _run(
            _psql_command(
                psql,
                dbname,
                "SELECT COALESCE("
                "json_agg(value ORDER BY usage_count), '[]'::json)::text "
                "FROM %s.pg_buffercache_usage_counts() AS value"
                % quoted_schema,
            )
        ).strip()
        try:
            metadata["summary"] = json.loads(summary_output)
            metadata["usage_counts"] = json.loads(usage_output)
        except ValueError as error:
            raise CaptureError(
                "pg_buffercache summary returned invalid metadata: %s" % error
            )

    if not capture_details:
        return metadata

    detail_output = _run(
        _psql_command(
            psql,
            dbname,
            "COPY ("
            "WITH buffer_cache AS MATERIALIZED ("
            "SELECT bufferid, relfilenode, reltablespace, "
            "reldatabase, relforknumber, relblocknumber, isdirty, "
            "usagecount, pinning_backends "
            "FROM %s.pg_buffercache "
            "WHERE relblocknumber IS NOT NULL"
            "), identities AS ("
            "SELECT DISTINCT reldatabase, reltablespace, relfilenode "
            "FROM buffer_cache"
            "), current_db AS ("
            "SELECT oid FROM pg_catalog.pg_database "
            "WHERE datname = pg_catalog.current_database()"
            "), resolved AS ("
            "SELECT identities.*, "
            "CASE WHEN identities.reldatabase = 0 THEN 'shared' "
            "ELSE database_catalog.datname END AS database_name, "
            "tablespace_catalog.spcname AS tablespace_name, "
            "CASE WHEN identities.reldatabase IN (0, current_db.oid) "
            "THEN pg_catalog.pg_filenode_relation("
            "identities.reltablespace, identities.relfilenode"
            ") END AS relation_oid "
            "FROM identities "
            "CROSS JOIN current_db "
            "LEFT JOIN pg_catalog.pg_database AS database_catalog "
            "ON database_catalog.oid = identities.reldatabase "
            "LEFT JOIN pg_catalog.pg_tablespace AS tablespace_catalog "
            "ON tablespace_catalog.oid = identities.reltablespace"
            ") "
            "SELECT 'buffer'::text AS record_type, "
            "buffer_cache.bufferid, buffer_cache.relfilenode, "
            "buffer_cache.reltablespace, buffer_cache.reldatabase, "
            "buffer_cache.relforknumber, buffer_cache.relblocknumber, "
            "buffer_cache.isdirty, buffer_cache.usagecount, "
            "buffer_cache.pinning_backends, "
            "NULL::text AS database_name, "
            "NULL::text AS tablespace_name, "
            "NULL::text AS relation_name "
            "FROM buffer_cache "
            "UNION ALL "
            "SELECT 'resolution'::text, NULL::integer, "
            "resolved.relfilenode, resolved.reltablespace, "
            "resolved.reldatabase, NULL::smallint, NULL::bigint, "
            "NULL::boolean, NULL::smallint, NULL::integer, "
            "resolved.database_name, "
            "resolved.tablespace_name, "
            "CASE WHEN relation_catalog.oid IS NOT NULL "
            "THEN pg_catalog.format("
            "'%%I.%%I', namespace_catalog.nspname, relation_catalog.relname"
            ") END "
            "FROM resolved "
            "LEFT JOIN pg_catalog.pg_class AS relation_catalog "
            "ON relation_catalog.oid = resolved.relation_oid "
            "LEFT JOIN pg_catalog.pg_namespace AS namespace_catalog "
            "ON namespace_catalog.oid = relation_catalog.relnamespace "
            "ORDER BY 1, 2 NULLS LAST"
            ") TO STDOUT WITH (FORMAT CSV, HEADER TRUE)"
            % quoted_schema,
            tuples_only=False,
        )
    )
    entries = _parse_buffercache_details(detail_output)
    resolutions = _parse_buffercache_resolutions(detail_output)
    filename = "buffercache.json"
    # Keep full rows outside the manifest so viewer metadata stays bounded.
    with open(
        os.path.join(output_directory, filename), "w", encoding="utf-8"
    ) as stream:
        json.dump(
            {
                "schema_version": 1,
                "entries": entries,
                "resolutions": resolutions,
            },
            stream,
            separators=(",", ":"),
            sort_keys=True,
        )
        stream.write("\n")
    metadata.update(
        {
            "details_captured": True,
            "details_file": filename,
            "detail_count": len(entries),
            "resolution_count": len(resolutions),
            "relation_resolution": "shared_and_capture_database",
        }
    )
    return metadata


def allocation_category(name):
    if not name:
        return "unused"
    lowered = name.lower()
    groups = (
        ("buffer", "buffers"),
        ("xlog", "wal"),
        ("wal ", "wal"),
        ("proc", "processes"),
        ("lock", "locking"),
        ("predicate", "locking"),
        ("backend", "activity"),
        ("stats", "activity"),
        ("replication", "replication"),
        ("logical", "replication"),
        ("dsm", "dynamic-memory"),
        ("aio", "io"),
        ("slru", "transactions"),
        ("transaction", "transactions"),
        ("multixact", "transactions"),
        ("subtransaction", "transactions"),
    )
    for token, category in groups:
        if token in lowered:
            return category
    if lowered.endswith(" hash") or "hash" in lowered:
        return "hash"
    return "core"


def _field_value(memory_path, allocation, layout, field, byte_order):
    field_info = next(
        (
            item
            for item in layout.get("fields", [])
            if item.get("name") == field
        ),
        None,
    )
    if not field_info or field_info.get("size", 0) > 8:
        return None
    with open(memory_path, "rb") as stream:
        stream.seek(allocation["off"] + field_info["offset"])
        data = stream.read(field_info["size"])
    if len(data) != field_info["size"]:
        return None
    return int.from_bytes(data, byteorder=byte_order, signed=False)


def _assign_overlays(allocations, layouts, memory_path, snapshot_metadata):
    by_name = {item["name"]: item for item in allocations}
    for allocation in allocations:
        rule = OVERLAY_RULES.get(allocation["name"])
        if rule is None and allocation["name"].lower().endswith(" hash"):
            rule = {"type": "HASHHDR"}
        if not rule or rule["type"] not in layouts:
            continue
        type_size = int(layouts[rule["type"]].get("size") or 0)
        if type_size <= 0:
            continue
        # A padded wrapper can set array stride without changing field layout.
        stride = type_size
        stride_type = rule.get("stride_type")
        if stride_type in layouts:
            stride = int(layouts[stride_type].get("size") or type_size)
        count = 1
        if rule.get("mode") == "array":
            count = allocation["size"] // stride
        # Some arrays reserve more slots than the active count stored elsewhere.
        count_from = rule.get("count_from")
        if count_from:
            source_name, source_type, field_name = count_from
            source = by_name.get(source_name)
            source_layout = layouts.get(source_type)
            if source and source_layout:
                dynamic_count = _field_value(
                    memory_path,
                    source,
                    source_layout,
                    field_name,
                    snapshot_metadata["byte_order"],
                )
                if dynamic_count is not None:
                    count = min(count, dynamic_count)
        if count < 1:
            continue
        allocation["overlay"] = {
            "type": rule["type"],
            "stride": stride,
            "count": count,
        }


def _add_synthetic_allocations(allocations, layouts, metadata):
    # The header and allocator are not listed by pg_shmem_allocations.
    candidates = (
        ("Shared memory header", 0, "PGShmemHeader"),
        (
            "Shared memory allocator",
            int(metadata["content_offset"]),
            "ShmemAllocatorData",
        ),
    )
    for name, offset, type_name in candidates:
        layout = layouts.get(type_name)
        if not layout or not layout.get("size"):
            continue
        size = int(layout["size"])
        allocations.append(
            {
                "name": name,
                "segment": "main",
                "off": offset,
                "size": size,
                "allocated_size": size,
                "allocator_padding": 0,
                "extent_off": offset,
                "category": "internal",
                "synthetic": True,
                "overlay": {"type": type_name, "stride": size, "count": 1},
            }
        )


def _annotate_dsm_registry_segments(segments, dsm_registry):
    if not dsm_registry:
        return

    by_handle = {}
    registry_handle = dsm_registry.get("dsa_handle")
    if registry_handle is not None:
        by_handle[int(registry_handle)] = {
            "registry_name": "DSM registry",
            "registry_type": "registry",
        }
    for entry in dsm_registry.get("entries", []):
        handle = entry.get("handle")
        if handle is None:
            continue
        by_handle[int(handle)] = {
            "registry_name": entry.get("name"),
            "registry_type": entry.get("type_name"),
        }

    for segment in segments:
        handle = segment.get("handle")
        annotation = by_handle.get(int(handle)) if handle is not None else None
        if annotation:
            segment.update(annotation)


def _add_segment_allocations(
    allocations,
    layouts,
    segments,
    output_directory,
    byte_order,
):
    for segment in segments:
        if segment["id"] == "main":
            continue

        type_name = None
        if segment["kind"] == "dsm-control":
            name = "DSM control segment %s" % segment.get("handle", "")
            if "dsm_control_header" in layouts:
                type_name = "dsm_control_header"
        else:
            handle = segment.get("handle")
            name = "DSM segment %s" % handle
            dsa_layout = layouts.get("dsa_area_control")
            if dsa_layout and handle is not None:
                embedded_handle = _field_value(
                    os.path.join(output_directory, segment["file"]),
                    {"off": 0},
                    dsa_layout,
                    "handle",
                    byte_order,
                )
                if embedded_handle == int(handle):
                    name = "DSA segment %s" % handle
                    type_name = "dsa_area_control"
                    segment["is_dsa"] = True

        registry_name = segment.get("registry_name")
        if registry_name:
            name += " (%s)" % registry_name

        size = int(segment["size"])
        allocation = {
            "name": name.rstrip(),
            "segment": segment["id"],
            "off": 0,
            "size": size,
            "allocated_size": size,
            "allocator_padding": 0,
            "extent_off": 0,
            "category": "dynamic-memory",
            "synthetic": True,
            "segment_extent": True,
        }
        if registry_name:
            allocation["dsm_registry_name"] = registry_name
            allocation["dsm_registry_type"] = segment.get("registry_type")
        if type_name:
            allocation["overlay"] = {
                "type": type_name,
                "stride": size,
                "count": 1,
            }
        allocations.append(allocation)


def _parse_address(value):
    if value is None:
        return None
    return int(value, 0) if isinstance(value, str) else int(value)


def _locate_address(segments, address, size=1):
    address = _parse_address(address)
    if address is None:
        return None
    candidates = []
    for segment in segments:
        base = _parse_address(segment["base_address"])
        segment_size = int(segment["size"])
        if base <= address and address + size <= base + segment_size:
            candidates.append((segment_size, segment["kind"] == "main", segment, base))
    if not candidates:
        return None
    _, _, segment, base = min(candidates, key=lambda item: (item[0], item[1]))
    return segment, address - base


def _synthetic_allocation(
    name,
    address,
    size,
    type_name,
    segments,
    layouts,
    **metadata
):
    located = _locate_address(segments, address, size)
    if located is None or size <= 0:
        return None
    segment, offset = located
    allocation = {
        "name": name,
        "segment": segment["id"],
        "off": offset,
        "size": size,
        "allocated_size": size,
        "allocator_padding": 0,
        "extent_off": offset,
        "category": "activity",
        "synthetic": True,
    }
    if type_name in layouts:
        allocation["overlay"] = {
            "type": type_name,
            "stride": size,
            "count": 1,
        }
    allocation.update(metadata)
    return allocation


def _add_pgstats_allocations(allocations, layouts, segments, pgstats):
    if not pgstats:
        return
    controls = (
        (
            "pgstats DSA control",
            pgstats.get("dsa_control_address"),
            "dsa_area_control",
        ),
        (
            "pgstats dshash control",
            pgstats.get("dshash_control_address"),
            "dshash_table_control",
        ),
    )
    for name, address, type_name in controls:
        layout = layouts.get(type_name)
        size = int(layout.get("size") or 0) if layout else 0
        allocation = _synthetic_allocation(
            name, address, size, type_name, segments, layouts,
            pgstats_role="control",
        )
        if allocation:
            allocations.append(allocation)

    for entry in pgstats.get("entries", []):
        identity = "%s %s/%s" % (
            entry.get("kind_name", "unknown"),
            entry.get("dboid", 0),
            entry.get("objid", "0"),
        )
        common = {
            "pgstats_kind": entry.get("kind"),
            "pgstats_kind_name": entry.get("kind_name"),
            "pgstats_dboid": entry.get("dboid"),
            "pgstats_objid": entry.get("objid"),
        }
        objects = (
            (
                "pgstats %s dshash item" % identity,
                entry.get("item_address"),
                int(entry.get("item_size") or 0),
                "dshash_table_item",
                "dshash-item",
            ),
            (
                "pgstats %s hash entry" % identity,
                entry.get("entry_address"),
                int(entry.get("entry_size") or 0),
                "PgStatShared_HashEntry",
                "hash-entry",
            ),
            (
                "pgstats %s body" % identity,
                entry.get("body_address"),
                int(entry.get("body_size") or 0),
                entry.get("body_type"),
                "body",
            ),
        )
        for name, address, size, type_name, role in objects:
            allocation = _synthetic_allocation(
                name,
                address,
                size,
                type_name,
                segments,
                layouts,
                pgstats_role=role,
                **common
            )
            if allocation:
                allocations.append(allocation)


def _add_dsm_registry_allocations(
    allocations, layouts, segments, dsm_registry
):
    if not dsm_registry:
        return

    controls = (
        (
            "DSM registry context",
            dsm_registry.get("context_address"),
            "DSMRegistryCtxStruct",
            "context",
        ),
        (
            "DSM registry DSA control",
            dsm_registry.get("dsa_control_address"),
            "dsa_area_control",
            "dsa-control",
        ),
        (
            "DSM registry dshash control",
            dsm_registry.get("dshash_control_address"),
            "dshash_table_control",
            "dshash-control",
        ),
    )
    for name, address, type_name, role in controls:
        layout = layouts.get(type_name)
        size = int(layout.get("size") or 0) if layout else 0
        allocation = _synthetic_allocation(
            name,
            address,
            size,
            type_name,
            segments,
            layouts,
            category="dynamic-memory",
            dsm_registry_role=role,
        )
        if allocation:
            allocations.append(allocation)

    for entry in dsm_registry.get("entries", []):
        registry_name = entry.get("name", "<unnamed>")
        registry_type = entry.get("type_name", "unknown")
        common = {
            "category": "dynamic-memory",
            "dsm_registry_name": registry_name,
            "dsm_registry_type": registry_type,
            "dsm_registry_handle": entry.get("handle"),
            "dsm_registry_dshash_pointer": entry.get("dshash_pointer"),
            "dsm_registry_tranche": entry.get("tranche"),
            "dsm_registry_size": entry.get("size"),
        }
        objects = (
            (
                'DSM registry %s "%s" dshash item'
                % (registry_type, registry_name),
                entry.get("item_address"),
                int(entry.get("item_size") or 0),
                "dshash_table_item",
                "dshash-item",
            ),
            (
                'DSM registry %s "%s" entry'
                % (registry_type, registry_name),
                entry.get("entry_address"),
                int(entry.get("entry_size") or 0),
                "DSMRegistryEntry",
                "entry",
            ),
        )
        for name, address, size, type_name, role in objects:
            allocation = _synthetic_allocation(
                name,
                address,
                size,
                type_name,
                segments,
                layouts,
                dsm_registry_role=role,
                **common
            )
            if allocation:
                allocations.append(allocation)


def _annotate_numa_allocations(allocations, numa):
    for allocation in allocations:
        offset = allocation.get("off")
        if offset is None:
            continue
        placement = numa_distribution(
            numa,
            allocation.get("segment", "main"),
            offset,
            allocation.get("size", 0),
        )
        if placement:
            allocation["numa"] = placement


def _finalize_allocations(allocations):
    allocations.sort(
        key=lambda item: (
            item.get("segment", "main"),
            item["off"] is None,
            item["off"] if item["off"] is not None else 0,
            not item.get("synthetic", False),
            item["name"],
        )
    )
    for identifier, allocation in enumerate(allocations):
        allocation["id"] = identifier
    return allocations


def capture_snapshot(
    output_directory,
    dbname,
    pg_config=None,
    psql=None,
    postgres=None,
    gdb=None,
    numa_scope="pgproc",
    lldb=None,
    buffercache_details=False,
):
    if numa_scope not in NUMA_SCOPES:
        raise CaptureError("invalid NUMA scope: %s" % numa_scope)

    output_directory = os.path.abspath(os.path.expanduser(output_directory))
    if os.path.exists(output_directory):
        if os.listdir(output_directory):
            raise CaptureError("snapshot directory is not empty: %s" % output_directory)
    else:
        os.makedirs(output_directory, mode=0o700)

    programs = resolve_programs(pg_config, psql, postgres, gdb, lldb)
    memory_path = os.path.join(output_directory, "memory.bin")
    layouts_path = os.path.join(output_directory, "layouts.json")
    script_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__), "..", "scripts",
            "%s_layouts.py" % programs["debugger_kind"],
        )
    )

    # The extension writes bytes and returns metadata for the same capture pass.
    snapshot_output = _run(
        _psql_command(
            programs["psql"],
            dbname,
            "SELECT pg_shmemviz_snapshot(%s, %s)"
            % (
                _quote_literal(memory_path),
                _quote_literal(numa_scope),
            ),
        )
    ).strip()
    try:
        snapshot_metadata = json.loads(snapshot_output)
    except ValueError as error:
        raise CaptureError("snapshot function returned invalid metadata: %s" % error)

    wal_block_size_output = _run(
        _psql_command(
            programs["psql"],
            dbname,
            "SELECT current_setting('wal_block_size')::integer",
        )
    ).strip()
    try:
        wal_block_size = int(wal_block_size_output)
    except ValueError as error:
        raise CaptureError("server returned an invalid wal_block_size: %s" % error)
    if wal_block_size <= 0:
        raise CaptureError("server returned an invalid wal_block_size")
    snapshot_metadata["wal_block_size"] = wal_block_size

    buffercache = _capture_buffercache(
        programs["psql"],
        dbname,
        output_directory,
        capture_details=buffercache_details,
    )

    segments = snapshot_metadata.pop(
        "segments",
        [
            {
                "id": "main",
                "kind": "main",
                "file": "memory.bin",
                "base_address": snapshot_metadata["base_address"],
                "size": snapshot_metadata["size"],
            }
        ],
    )
    pgstats = snapshot_metadata.pop("pgstats", None)
    dsm_registry = snapshot_metadata.pop("dsm_registry", None)
    numa = snapshot_metadata.pop("numa", None)
    _annotate_dsm_registry_segments(segments, dsm_registry)

    allocation_output = _run(
        _psql_command(
            programs["psql"],
            dbname,
            "COPY (SELECT name, off, size, allocated_size "
            "FROM pg_shmem_allocations ORDER BY off NULLS LAST) "
            "TO STDOUT WITH (FORMAT CSV, HEADER TRUE)",
            tuples_only=False,
        )
    )
    allocations = _parse_allocations(allocation_output)
    layout_document = export_layouts(
        programs["debugger_kind"], programs["debugger"],
        programs["postgres"], layouts_path, script_path
    )
    layouts = layout_document["layouts"]
    _assign_overlays(
        allocations, layouts, memory_path, snapshot_metadata
    )
    # Add internal headers and objects discovered inside dynamic segments to
    # the same allocation list used by every viewer.
    _add_synthetic_allocations(allocations, layouts, snapshot_metadata)
    _add_segment_allocations(
        allocations,
        layouts,
        segments,
        output_directory,
        snapshot_metadata["byte_order"],
    )
    _add_pgstats_allocations(
        allocations, layouts, segments, pgstats
    )
    _add_dsm_registry_allocations(
        allocations, layouts, segments, dsm_registry
    )
    _annotate_numa_allocations(allocations, numa)
    _finalize_allocations(allocations)

    named = [item for item in allocations if not item.get("synthetic")]
    manifest = {
        "schema_version": 2,
        "created_at": datetime.datetime.utcnow()
        .replace(microsecond=0)
        .isoformat()
        + "Z",
        "snapshot": snapshot_metadata,
        "segments": segments,
        "pgstats": pgstats,
        "dsm_registry": dsm_registry,
        "numa": numa,
        "buffercache": buffercache,
        "server": {
            "postgres": programs["postgres"],
            "pg_config": programs["pg_config"],
            "database": dbname,
        },
        "summary": {
            "allocation_count": sum(
                1
                for item in named
                if item["category"] not in ("anonymous", "unused")
            ),
            "named_bytes": sum(
                item["size"]
                for item in named
                if item["category"] not in ("anonymous", "unused")
            ),
            "allocator_padding_bytes": sum(
                item["allocator_padding"] for item in named
            ),
            "unused_bytes": sum(
                item["size"] for item in named if item["category"] == "unused"
            ),
            "typed_allocations": sum(
                1 for item in named if item.get("overlay")
            ),
            "segment_count": len(segments),
            "dsm_bytes": sum(
                int(segment["size"])
                for segment in segments
                if segment["kind"] != "main"
            ),
            "pgstats_entries": len(pgstats.get("entries", [])) if pgstats else 0,
            "dsm_registry_entries": (
                len(dsm_registry.get("entries", [])) if dsm_registry else 0
            ),
        },
        "allocations": allocations,
    }
    manifest_path = os.path.join(output_directory, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as stream:
        json.dump(manifest, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return manifest
