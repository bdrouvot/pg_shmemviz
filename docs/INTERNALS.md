# Capture internals

This document describes how `pg_shmemviz` builds and interprets a snapshot.
See the [README](../README.md) for installation and normal use.

## Collector

The collector:

- requires PostgreSQL superuser privileges
- creates new output and refuses to overwrite an existing snapshot
- reads shared memory mappings without modifying their contents
- does not stop PostgreSQL processes or lock the complete snapshot
- briefly takes DSM registry, DSM control, and dshash shared locks while
  enumerating entries and segments

The snapshot directory contains:

- `memory.bin`: the complete main shared memory segment
- `dsm-control-*.bin`: the DSM control segment
- `dsm-*.bin`: each active dynamic shared memory segment
- `manifest.json`: server metadata and named allocations
- `layouts.json`: exact DWARF derived layouts
- `buffercache.json`: optional valid per buffer records

## Layout metadata

GDB and LLDB export the same layout schema from DWARF in the exact
`postgres` executable. Layouts contain field offsets, sizes, nested
descriptors, arrays, unions, pointers, and compiler padding.

Known allocation names receive automatic structure overlays. A discovered
root structure can also be applied manually. Flexible arrays are sized from
their allocation when possible.

Array expansion returns up to 1025 children, matching the largest fixed array
in the supported layouts, `WalRcvData.sender_host`. Larger flexible arrays
remain bounded.

## Referenced regions

Referenced Regions contains pointer targets only when their bounds can be
derived exactly. Current discovery covers:

- DWARF sized top level struct and union targets
- validated slots in parallel pointer and target allocations
- WAL block metadata, insertion locks, and WAL page buffers
- `PROC_HDR` process, transaction ID, subtransaction, and status arrays
- SLRU metadata, bank state, group LSNs, and contiguous page buffers
- dynahash directories reached through `HASHHDR`

Pointers with an opaque or unprovable length are omitted. Pointers outside
captured segments are displayed but cannot be followed.

## PostgreSQL statistics

Fixed cumulative statistics are decoded through `PgStat_ShmemControl`.
Variable database, relation, index, function, subscription, replication slot,
and backend statistics are traversed through the pgstats dshash and shown at
their DSA locations.

## DSM registry

When initialized, the DSM registry context, DSA and hash controls, and each
`DSMRegistryEntry` are shown at their physical locations.

Entries include the registered name and object kind together with available
DSM or DSA handles, sizes, dshash pointers, and LWLock tranche information.
For a named DSA, the registry name labels its control segment. Additional
backing segments are not yet grouped with it.

## Buffer cache

When `pg_buffercache` is installed, capture records its summary. The
`--buffercache-details` option stores valid per buffer records and resolves
database and tablespace names.

Relation names are resolved with `pg_filenode_relation()` for shared catalogs
and relations in the capture database. Buffers from other databases retain
their storage identity and available database and tablespace names.

Buffer IDs map `BufferDesc` instances to `Buffer Blocks`, allowing navigation
between a descriptor and its page.

## NUMA metadata

NUMA data is stored per operating system page for the selected capture scope.
The viewer calculates byte weighted node distributions for allocations,
structure instances, fields, referenced regions, and physical bytes.

The `all` scope covers named main memory allocations. Anonymous and unused
main memory and dynamic shared memory are not included.

## Comparison matching

Ordinary main memory allocations are matched by name and occurrence.
Synthetic statistics objects are matched by role, statistics kind, database
OID, and object OID.

DSM registry entries are matched by registry name, object kind, and
structural role. DSM segments are matched by kind and semantic role,
preferring an unchanged handle when available.
