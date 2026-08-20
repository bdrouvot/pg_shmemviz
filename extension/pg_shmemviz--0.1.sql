\echo Use "CREATE EXTENSION pg_shmemviz" to load this file. \quit

CREATE FUNCTION pg_shmemviz_snapshot(path text)
RETURNS text
AS 'MODULE_PATHNAME', 'pg_shmemviz_snapshot'
LANGUAGE C STRICT PARALLEL UNSAFE;

CREATE FUNCTION pg_shmemviz_snapshot(path text, numa_scope text)
RETURNS text
AS 'MODULE_PATHNAME', 'pg_shmemviz_snapshot'
LANGUAGE C STRICT PARALLEL UNSAFE;

REVOKE ALL ON FUNCTION pg_shmemviz_snapshot(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION pg_shmemviz_snapshot(text, text) FROM PUBLIC;

COMMENT ON FUNCTION pg_shmemviz_snapshot(text) IS
'write a best-effort snapshot using PGPROC NUMA scope';
COMMENT ON FUNCTION pg_shmemviz_snapshot(text, text) IS
'write a best-effort snapshot using the requested NUMA scope';
