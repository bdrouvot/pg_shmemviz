# TODO

`pg_shmemviz` is a development tool for current PostgreSQL builds. Compatibility
with PostgreSQL 14 and generic decoding of extension-owned shared memory are
not current goals.

## P1: Decode more PostgreSQL core memory

- Inventory named main-shared-memory allocations that still lack automatic
  overlays.
- Add subsystem-aware views for shared buffers, WAL state, process arrays,
  lock state, and transaction state where a raw structure overlay is
  insufficient.
- Decode subsystem-specific flexible arrays and trailing regions.
- Show symbolic meanings for important flags and state fields.

## P1: Improve DSA visibility

- Decode DSA allocator state, including spans, size classes, used space, and
  free space.
- Identify allocations that cross DSM segments belonging to one DSA area.
- Add targeted decoders for more PostgreSQL core dshash users:
  - global `LISTEN`/`NOTIFY` channels
  - logical-replication launcher start times
  - per-session record and typmod tables
- Keep arbitrary extension dshash discovery out of scope. Shared dshash
  control data does not contain entry sizes or C type information.

## P1: Improve capture diagnostics

- Record capture duration and per-segment copy times.
- Record warnings when DSM objects disappear or change while being copied.
- Mark fields that are atomic, lock-protected, or inherently volatile when
  that information is known.
- Investigate an explicit paused-capture mode for development clusters,
  including reliable cleanup if capture fails. Keep normal capture lock-free.

## P2: Navigation and presentation

- Add cross-references showing which decoded pointers target an allocation.
- Add bookmarks and shareable links for segment, allocation, type, index, and
  byte offset.
- Export selected structures and snapshot differences as JSON.

## P2: Testing and hardening

- Add an integration test that starts a temporary PostgreSQL cluster, installs
  the extension, captures a snapshot, and validates every captured segment.
- Test captures with active pgstats, DSM, DSA, logical replication, and
  `LISTEN`/`NOTIFY` objects.
- Test malformed, incomplete, and concurrently changing snapshots.
- Add browser tests for resizing, segment switching, recursive expansion,
  pointer navigation, and snapshot comparison.
- Test against PostgreSQL HEAD and selected currently relevant development
  builds; do not promise historical-version compatibility without dedicated
  profiles and CI.
