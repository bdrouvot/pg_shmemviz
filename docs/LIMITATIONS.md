# Compatibility and limitations

`pg_shmemviz` is a diagnostic visualizer, not a transactionally coherent
shared memory dump. See the [README](../README.md) for installation and use.

## PostgreSQL build and layout metadata

- The implementation has been validated against PostgreSQL 20devel. Internal
  type names, allocation names, and memory organization can change between
  versions.
- Capture requires the exact `postgres` executable used by the server. DWARF
  from another build can report incorrect field offsets, sizes, and pointer
  types even when the version string matches.
- DWARF describes the executable ABI exactly, but automatic overlays depend
  on PostgreSQL allocation and type names.
- GDB and LLDB have separate exporters with the same snapshot schema. Linux
  GDB and macOS LLDB captures are exercised independently in continuous
  integration.
- Flexible arrays are sized from their enclosing allocation when possible,
  but subsystem specific trailing regions are not decoded generically.
- Pointers outside captured segments are displayed but cannot be followed.

## Capture consistency

- A snapshot is not transactionally or physically coherent.
- PostgreSQL processes continue to update memory while each segment is
  copied. Related fields can represent different instants and a multi byte
  non atomic field can be torn.
- The collector does not stop PostgreSQL or acquire every subsystem lock. It
  briefly takes DSM registry, DSM control, and dshash shared locks while
  enumerating entries and segments.
- `pg_buffercache` locks one buffer header at a time, but its scan and the
  shared memory copy occur at different instants. A buffer record can differ
  from the bytes or descriptor state in the same snapshot.
- Buffer cache name resolution is best effort. Concurrent relation DDL can
  make a captured storage identity unavailable to the resolution query.
- NUMA capture reads one value from every page in the selected ranges before
  querying its node. On Linux this can fault an untouched page and establish
  its first touch placement.
- These consistency limitations apply independently to each snapshot in a
  comparison.

## Shared memory discovery

- DSM enumeration depends on PostgreSQL internal DSM control layouts and is
  version sensitive.
- The pgstats and DSM registry dshash tables are traversed semantically.
  Arbitrary PostgreSQL and extension dshash tables are not discovered.
- A registered dshash exposes handles but not its entry size or C type.
- Automatic overlays depend on allocation and type names. Unrecognized
  allocations remain available as physical bytes and can be overlaid
  manually when a suitable root type is known.

## Snapshot comparison

- Comparison requires matching snapshot schemas, server ABI, byte order,
  pointer size, layout schema, and exact DWARF layouts.
- Main memory allocations are matched by name and occurrence. Synthetic
  statistics objects use semantic identities rather than addresses.
- DSM segments use kind and semantic role, preferring unchanged handles.
  Moved and resized allocations are reported separately from byte changes.

## Resource usage

- A snapshot stores the complete main shared memory segment, including shared
  buffers and unused reserved space.
- NUMA page maps are stored per page. The `buffers` and `all` scopes can make
  `manifest.json` large and take substantial time on large servers.
- `pg_buffercache` summaries scan every buffer. The
  `--buffercache-details` option also stores every valid row.
- Physical bytes are requested in bounded ranges, but allocation, structure,
  segment, and comparison metadata must still be loaded by the viewer.
- The tool is intended for focused inspection of offline captures rather
  than continuous monitoring.

## HTTP and data exposure

- The HTTP server has no authentication, authorization, or TLS. Keep the
  default loopback binding and use an SSH tunnel for remote access.
- Snapshots can contain query text, identifiers, relation data from shared
  buffers, credentials, extension state, and other sensitive information.
- Anyone able to reach the viewer can request captured metadata and raw
  memory. Protect snapshot directories as database data.
