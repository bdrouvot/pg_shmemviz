# pg_shmemviz

`pg_shmemviz` captures PostgreSQL's main and dynamic shared memory segments
and presents named allocations, exact structure layouts, padding, pointer
targets, and raw bytes in a local browser.

The capture uses an extension. Structure metadata comes from DWARF in the
exact `postgres` executable used for the capture.

> [!CAUTION]
> **Do not run `pg_shmemviz` on a production PostgreSQL instance.**
> It is intended only for development and debugging on a disposable or
> otherwise isolated instance.

Current release: **v0.1.0-beta.1**. This is an initial diagnostic
implementation for **focused development use**, validated against PostgreSQL
20devel.

## Capabilities

- Maps named allocations, allocator padding, and unused space in main shared
  memory, DSM control, DSM, and DSA segments.
- Decodes nested DWARF structures, compiler padding, and array stride padding.
- Synchronizes structure fields, pointer targets, and physical bytes.
- Discovers PostgreSQL statistics objects and DSM registry entries.
- Adds optional `pg_buffercache` summaries, buffer details, and object names.
- Displays optional NUMA placement by allocation, structure, field, and byte.
- Compares compatible snapshots at allocation, field, and byte levels.

## Overview

The allocation map, structure inspector, and Physical Bytes view stay
synchronized. Selecting an allocation, field, or byte updates the other views,
while pointer and history navigation can cross captured segments.

![pg_shmemviz main shared memory overview](docs/pg_shmemviz-overview.png)

Snapshots remain local and the viewer **does not modify** PostgreSQL shared
memory.

## Requirements

- Python 3.7 or newer
- PostgreSQL server development files for the exact server build
- an unstripped `postgres` executable built with debug information
- LLDB with its Python API on macOS, or GDB with Python support elsewhere
- local `psql` access as a PostgreSQL superuser
- a PostgreSQL build with `--with-libnuma` if you want NUMA placement

For a source build, use `--enable-debug` or compile with `-g`.

## Build and install

Build and install the extension with the matching `pg_config`:

```sh
cd ~/pg_shmemviz
make PG_CONFIG=/path/to/postgres-install/bin/pg_config
make PG_CONFIG=/path/to/postgres-install/bin/pg_config install
```

Create it in the database used for capture:

```sh
/path/to/postgres-install/bin/psql -d postgres \
  -c 'CREATE EXTENSION pg_shmemviz'
```

## Capture and run

> [!WARNING]
> Do not capture a production instance.
> A snapshot is a sequential, lock free copy of live shared memory.
> PostgreSQL continues to modify it, so related fields can represent
> different instants and a multi byte non atomic field can be torn. Capture
> copies potentially sensitive memory, and NUMA inspection can fault pages
> and change their first touch placement.

Create an offline snapshot:

```sh
~/pg_shmemviz/bin/pg_shmemviz capture \
  --pg-config /path/to/postgres-install/bin/pg_config \
  --dbname postgres \
  /path/to/new-snapshot
```

Normal libpq environment variables such as `PGHOST`, `PGPORT`, and `PGUSER`
are honored. `--dbname` can also be a connection string.

Capture selects LLDB on macOS and GDB elsewhere. Use `--lldb` or `--gdb` to
select an explicit debugger. The debugger reads DWARF from the executable and
does not attach to the server.

### Capture options

NUMA mapping uses `pgproc` by default. Set `--numa-scope` to:

- `pgproc` captures `ProcGlobal->allProcs`
- `buffers` captures the `Buffer Blocks` allocation
- `all` captures every named main shared memory allocation
- `none` disables NUMA initialization and page queries

The `buffers` and `all` scopes can query many pages and enlarge
`manifest.json`.

If `pg_buffercache` is installed, its summary is recorded automatically. Add
`--buffercache-details` to record valid per buffer rows and resolved database,
tablespace, and relation names. This can produce a large `buffercache.json`.

Add `--serve` to the capture command to open the viewer immediately.

### View a snapshot

```sh
~/pg_shmemviz/bin/pg_shmemviz serve /path/to/snapshot
```

The viewer binds to `127.0.0.1:8765` by default. For a remote or headless
host:

```sh
~/pg_shmemviz/bin/pg_shmemviz serve \
  --no-open --port 8765 /path/to/snapshot
```

Forward that loopback port from a workstation:

```sh
ssh -N -L 8765:127.0.0.1:8765 user@server
```

`memory.bin` contains the complete main shared memory segment, including
shared buffers and unused reserved space, so snapshots can be large. See
[Capture internals](docs/INTERNALS.md) for the complete snapshot contents.

## Views

Cyan rings identify the elements discussed in each focused screenshot.

### Shared memory overview

![Shared memory overview and allocation table](docs/views/shared-memory-overview.png)

Shows named allocations, allocator padding, and unused ranges in main and
dynamic shared memory. Select a segment, filter allocations, or zoom into a
physical range.

### Structure fields and padding

![Structure fields and compiler padding](docs/views/structure-fields.png)

Uses DWARF to show exact offsets, nested types, compiler padding, array stride
padding, and values. The size badge shows how much of the parent allocation is
covered by the inline structure.

Pointer targets with exact bounds appear separately:

![Referenced regions reached through structure pointers](docs/views/referenced-regions.png)

Selecting a referenced region highlights its source pointer and opens its
bytes. Specialized discovery covers PostgreSQL statistics, WAL, process,
SLRU, dynahash, and DSM registry structures. See
[Capture internals](docs/INTERNALS.md) for the full list.

### Buffer cache

![Buffer cache summary and selected buffer details](docs/views/buffer-cache.png)

With `pg_buffercache`, shows cache usage and optional per buffer details,
including resolved database, tablespace, and relation names. A selected
descriptor links directly to its buffer page.

### Dynamic shared memory and DSA

![Dynamic shared memory DSA segment](docs/views/dynamic-shared-memory.png)

DSM and DSA segments are selectable independently. Registry names identify
plain DSM segments, named DSA areas, and DSA areas backing named dshash
tables.

### Physical Bytes and navigation

![Physical Bytes field mapping](docs/views/physical-bytes.png)

Displays bounded byte windows classified by structure field and padding.
Selecting a byte finds its deepest known field. Selecting a field brackets
its bytes. Hover for addresses, offsets, values, NUMA nodes, and comparison
data.

Back and forward navigation restores the complete inspection state. Dividers
resize both sidebars, the overview, and Physical Bytes.

### NUMA placement

![NUMA placement for shared buffers](docs/views/numa-placement.png)

On a multi node system, the map can display captured page placement for the
selected scope. Structure instances, fields, referenced regions, and bytes
show node badges where placement was captured. A range crossing a page
boundary can span multiple nodes.

![PGPROC structure and field NUMA badges](docs/views/numa-structure-fields.png)

In this capture from a multi node host, the selected `PGPROC` spans nodes 0
and 1. Its `subxids` member and nested `xids` array also cross the page
boundary. Individual array elements show their own placement, so an element
can show N0 while its parent shows N0+N1.

On a single node system, per field and per byte decoration is hidden. Without
libnuma support, NUMA metadata is unavailable and other views are unchanged.

### Snapshot comparison

Compare compatible snapshots by passing both directories:

```sh
~/pg_shmemviz/bin/pg_shmemviz serve \
  /path/to/before-snapshot \
  /path/to/after-snapshot
```

![Snapshot comparison with xact_commit selected](docs/views/snapshot-comparison.png)

The Before and After control preserves matched selections. Purple marks
changed data, green marks additions, red marks removals, and gray marks
unchanged data.

In the example, `xact_commit` changes from `1736` to `1952`. The dark outline
marks all eight selected bytes, while purple marks only bytes whose stored
values changed.

## Important limitations

- A capture is not a transactionally or physically coherent server image.
- Layouts require the exact `postgres` executable used by the server.
- Automatic discovery depends on PostgreSQL internal names and has been
  validated against PostgreSQL 20devel.
- The main segment is copied in full and can include sensitive data.
- NUMA capture can fault untouched pages and establish first touch placement.
- `pg_buffercache` data and copied bytes can represent different instants.
- Comparison requires matching snapshot schemas, server ABI, byte order,
  pointer size, and exact DWARF layouts.
- The viewer has no authentication, authorization, or TLS. Keep it on
  loopback and use an SSH tunnel for remote access.

See [Compatibility and limitations](docs/LIMITATIONS.md) for the complete
details.

## Development

Run the dependency free tests:

```sh
make check
```

## License

Copyright (c) 2026, pg_shmemviz contributors.

`pg_shmemviz` is free software licensed under the
[GNU General Public License version 2 or later](LICENSE).
