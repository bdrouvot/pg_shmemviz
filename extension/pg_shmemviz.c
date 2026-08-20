/*
 * pg_shmemviz.c
 *
 * Capture PostgreSQL shared memory for pg_shmemviz.
 */
#include "postgres.h"

#include <fcntl.h>
#include <unistd.h>

#include "executor/spi.h"
#include "fmgr.h"
#include "lib/dshash.h"
#include "miscadmin.h"
#include "port/pg_numa.h"
#include "storage/dsm.h"
#include "storage/dsm_impl.h"
#include "storage/fd.h"
#include "storage/lwlock.h"
#include "storage/pg_shmem.h"
#include "storage/proc.h"
#include "storage/shmem.h"
#include "utils/acl.h"
#include "utils/builtins.h"
#include "utils/json.h"
#include "utils/pgstat_internal.h"

PG_MODULE_MAGIC;

PG_FUNCTION_INFO_V1(pg_shmemviz_snapshot);

#define SNAPSHOT_CHUNK_SIZE (1024 * 1024)
#define PG_DYNSHMEM_CONTROL_MAGIC 0x9a503d32
#define NUMA_QUERY_BATCH_PAGES 65536

typedef enum ShmemvizNumaScope
{
	SHMEMVIZ_NUMA_NONE,
	SHMEMVIZ_NUMA_PGPROC,
	SHMEMVIZ_NUMA_BUFFERS,
	SHMEMVIZ_NUMA_ALL,
} ShmemvizNumaScope;

typedef struct ShmemvizNumaError
{
	const char *message;
	int			error_number;
} ShmemvizNumaError;

/*
 * There is no public API for enumerating DSM segments.  Keep these definitions
 * synchronized with backend/storage/ipc/dsm.c.  They are used read-only.
 */
typedef struct ShmemvizDsmControlItem
{
	dsm_handle	handle;
	uint32		refcnt;
	size_t		first_page;
	size_t		npages;
	void	   *impl_private_pm_handle;
	bool		pinned;
} ShmemvizDsmControlItem;

typedef struct ShmemvizDsmControlHeader
{
	uint32		magic;
	uint32		nitems;
	uint32		maxitems;
	ShmemvizDsmControlItem item[FLEXIBLE_ARRAY_MEMBER];
} ShmemvizDsmControlHeader;

/* Read-only equivalent of the private dshash_table_item header. */
typedef struct ShmemvizDshashItem
{
	dsa_pointer next;
	dshash_hash hash;
} ShmemvizDshashItem;

/*
 * Read-only equivalents of private types in storage/ipc/dsm_registry.c.
 * pg_shmemviz targets the exact PostgreSQL development build it is compiled
 * against, so keep these definitions synchronized with that source file.
 */
typedef struct ShmemvizDSMRegistryCtx
{
	dsa_handle	dsah;
	dshash_table_handle dshh;
} ShmemvizDSMRegistryCtx;

typedef struct ShmemvizNamedDSMState
{
	dsm_handle	handle;
	size_t		size;
} ShmemvizNamedDSMState;

typedef struct ShmemvizNamedDSAState
{
	dsa_handle	handle;
	int			tranche;
} ShmemvizNamedDSAState;

typedef struct ShmemvizNamedDSHState
{
	dsa_handle dsa_handle;
	dshash_table_handle dsh_handle;
	int			tranche;
} ShmemvizNamedDSHState;

typedef enum ShmemvizDSMREntryType
{
	SHMEMVIZ_DSMR_ENTRY_TYPE_DSM,
	SHMEMVIZ_DSMR_ENTRY_TYPE_DSA,
	SHMEMVIZ_DSMR_ENTRY_TYPE_DSH,
} ShmemvizDSMREntryType;

typedef struct ShmemvizDSMRegistryEntry
{
	char		name[NAMEDATALEN];
	ShmemvizDSMREntryType type;
	union
	{
		ShmemvizNamedDSMState dsm;
		ShmemvizNamedDSAState dsa;
		ShmemvizNamedDSHState dsh;
	};
} ShmemvizDSMRegistryEntry;

static const dshash_parameters dsm_registry_dsh_params = {
	offsetof(ShmemvizDSMRegistryEntry, type),
	sizeof(ShmemvizDSMRegistryEntry),
	dshash_strcmp,
	dshash_strhash,
	dshash_strcpy,
	LWTRANCHE_DSM_REGISTRY_HASH
};

static PGShmemHeader *get_main_shmem_header(void);
static ShmemvizDSMRegistryCtx *get_dsm_registry_context(PGShmemHeader *header);
static void write_snapshot_file(const char *path, const void *address,
								Size size);
static char *snapshot_sibling_path(const char *main_path,
								   const char *filename);
static void append_dsm_registry_metadata(StringInfo result,
										 PGShmemHeader *header,
										 dsa_area **area_out,
										 dshash_table **table_out);
static void append_pgstats_metadata(StringInfo result);
static const char *pgstats_layout_name(PgStat_Kind kind);

/*
 * ProcGlobal has a catalogued offset from the main segment base.  Use that
 * relation to recover and validate the segment header.
 */
static PGShmemHeader *
get_main_shmem_header(void)
{
	PGShmemHeader *header;
	int64		offset;
	bool		isnull;
	Datum		value;
	int			status;

	status = SPI_connect();

	if (status != SPI_OK_CONNECT)
		elog(ERROR, "SPI_connect failed: %d", status);

	status = SPI_execute("SELECT off FROM pg_catalog.pg_shmem_allocations "
						 "WHERE name = 'Proc Header'", true, 1);
	if (status != SPI_OK_SELECT || SPI_processed != 1)
		elog(ERROR, "could not locate Proc Header shared-memory allocation");

	value = SPI_getbinval(SPI_tuptable->vals[0],
						  SPI_tuptable->tupdesc, 1, &isnull);
	if (isnull)
		elog(ERROR, "Proc Header shared-memory offset is null");

	offset = DatumGetInt64(value);
	header = (PGShmemHeader *) ((char *) ProcGlobal - offset);

	SPI_finish();

	if (header->magic != PGShmemMagic ||
		header->totalsize < sizeof(PGShmemHeader) ||
		(char *) ProcGlobal != (char *) header + offset)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg("derived main shared-memory header is not valid")));
	return header;
}

static ShmemvizDSMRegistryCtx *
get_dsm_registry_context(PGShmemHeader *header)
{
	ShmemvizDSMRegistryCtx *context;
	int64		offset;
	bool		isnull;
	Datum		value;
	int			status;

	status = SPI_connect();

	if (status != SPI_OK_CONNECT)
		elog(ERROR, "SPI_connect failed: %d", status);

	status = SPI_execute("SELECT off FROM pg_catalog.pg_shmem_allocations "
						 "WHERE name = 'DSM Registry Data'", true, 1);
	if (status != SPI_OK_SELECT)
		elog(ERROR, "could not inspect DSM registry shared-memory allocation");

	if (SPI_processed == 0)
	{
		SPI_finish();
		return NULL;
	}

	value = SPI_getbinval(SPI_tuptable->vals[0],
						  SPI_tuptable->tupdesc, 1, &isnull);
	if (isnull)
		elog(ERROR, "DSM registry shared-memory offset is null");

	offset = DatumGetInt64(value);
	context = (ShmemvizDSMRegistryCtx *) ((char *) header + offset);

	SPI_finish();

	if ((char *) context < (char *) header ||
		(char *) context + sizeof(*context) >
		(char *) header + header->totalsize)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg("DSM registry shared-memory allocation is not valid")));
	return context;
}

/*
 * Copy in bounded chunks so large segments do not depend on one large write.
 * The copy remains lock free and can observe concurrent changes.
 */
static void
write_snapshot_file(const char *path, const void *address, Size size)
{
	const char *cursor = (const char *) address;
	Size		remaining = size;
	int			fd;

	fd = OpenTransientFile(path, O_CREAT | O_EXCL | O_WRONLY | PG_BINARY);

	if (fd < 0)
		ereport(ERROR,
				(errcode_for_file_access(),
				 errmsg("could not create shared-memory snapshot file \"%s\": %m",
						path)));

	while (remaining > 0)
	{
		Size		request = Min(remaining, (Size) SNAPSHOT_CHUNK_SIZE);
		ssize_t		written;

		errno = 0;
		written = write(fd, cursor, request);

		if (written < 0 && errno == EINTR)
			continue;

		if (written <= 0)
		{
			int			save_errno = errno;

			CloseTransientFile(fd);
			unlink(path);
			errno = save_errno;
			ereport(ERROR,
					(errcode_for_file_access(),
					 errmsg("could not write shared-memory snapshot file \"%s\": %m",
							path)));
		}
		cursor += written;
		remaining -= written;
	}

	if (CloseTransientFile(fd) != 0)
	{
		int			save_errno = errno;

		unlink(path);
		errno = save_errno;
		ereport(ERROR,
				(errcode_for_file_access(),
				 errmsg("could not close shared-memory snapshot file \"%s\": %m",
						path)));
	}
}

static char *
snapshot_sibling_path(const char *main_path, const char *filename)
{
	const char *separator = last_dir_separator(main_path);
	char	   *directory;

	if (separator == NULL)
		elog(ERROR, "snapshot path has no parent directory");

	if (separator == main_path)
		directory = pstrdup("/");
	else
		directory = pnstrdup(main_path, separator - main_path);

	return psprintf("%s%s%s", directory,
					IS_DIR_SEP(directory[strlen(directory) - 1]) ? "" : "/",
					filename);
}

static const char *
numa_scope_name(ShmemvizNumaScope scope)
{
	switch (scope)
	{
		case SHMEMVIZ_NUMA_NONE:
			return "none";
		case SHMEMVIZ_NUMA_PGPROC:
			return "pgproc";
		case SHMEMVIZ_NUMA_BUFFERS:
			return "buffers";
		case SHMEMVIZ_NUMA_ALL:
			return "all";
	}
	pg_unreachable();
}

static ShmemvizNumaScope
parse_numa_scope(const char *value)
{
	if (pg_strcasecmp(value, "none") == 0)
		return SHMEMVIZ_NUMA_NONE;
	if (pg_strcasecmp(value, "pgproc") == 0)
		return SHMEMVIZ_NUMA_PGPROC;
	if (pg_strcasecmp(value, "buffers") == 0)
		return SHMEMVIZ_NUMA_BUFFERS;
	if (pg_strcasecmp(value, "all") == 0)
		return SHMEMVIZ_NUMA_ALL;
	ereport(ERROR,
			(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
			 errmsg("invalid NUMA capture scope \"%s\"", value),
			 errhint("Valid scopes are none, pgproc, buffers, and all.")));
	pg_unreachable();
}

static void
append_numa_failure(StringInfo result, ShmemvizNumaScope scope,
					bool available, const ShmemvizNumaError *error)
{
	resetStringInfo(result);
	appendStringInfo(result,
					 "{\"scope\":\"%s\",\"available\":%s,"
					 "\"captured\":false,\"error\":",
					 numa_scope_name(scope), available ? "true" : "false");

	escape_json(result, error->message);

	if (error->error_number != 0)
		appendStringInfo(result, ",\"errno\":%d", error->error_number);

	appendStringInfoString(result, ",\"ranges\":[]}");
}

static bool
append_numa_range(StringInfo result, PGShmemHeader *header,
				  const char *name, char *range_start, Size range_size,
				  Size page_size, int max_node, bool *observed_nodes,
				  bool *first_range, ShmemvizNumaError *error)
{
	char	   *shmem_start;
	char	   *shmem_end;
	char	   *page_start;
	char	   *page_end;
	Size		page_count;
	Size		batch_capacity;
	void	  **page_ptrs;
	int		   *page_nodes;

	shmem_start = (char *) header;
	shmem_end = shmem_start + header->totalsize;

	if (range_size == 0 ||
		range_start < shmem_start ||
		range_start > shmem_end ||
		range_size > (Size) (shmem_end - range_start))
	{
		error->message = "invalid shared-memory NUMA range";
		error->error_number = 0;
		return false;
	}

	page_start = (char *) TYPEALIGN_DOWN(page_size, range_start);
	page_end = (char *) TYPEALIGN(page_size, range_start + range_size);

	if (page_start < shmem_start || page_end > shmem_end)
	{
		error->message = "invalid aligned shared-memory NUMA range";
		error->error_number = 0;
		return false;
	}

	page_count = (page_end - page_start) / page_size;
	batch_capacity = Min(page_count, (Size) NUMA_QUERY_BATCH_PAGES);
	page_ptrs = palloc_array(void *, batch_capacity);
	page_nodes = palloc_array(int, batch_capacity);

	if (!*first_range)
		appendStringInfoChar(result, ',');

	*first_range = false;
	appendStringInfoString(result, "{\"name\":");
	escape_json(result, name);
	appendStringInfo(result,
					 ",\"segment\":\"main\",\"offset\":%zu,"
					 "\"size\":%zu,\"page_offset\":%zu,\"nodes\":[",
					 (Size) (range_start - shmem_start), range_size,
					 (Size) (page_start - shmem_start));

	/*
	 * Query bounded batches to cap temporary memory while retaining one result
	 * per operating system page.
	 */
	for (Size batch_start = 0; batch_start < page_count;)
	{
		unsigned long batch_pages = (unsigned long)
			Min(page_count - batch_start, batch_capacity);

		for (unsigned long i = 0; i < batch_pages; i++)
		{
			page_ptrs[i] = page_start +
				(batch_start + (Size) i) * page_size;
			pg_numa_touch_mem_if_required(page_ptrs[i]);
			CHECK_FOR_INTERRUPTS();
		}

		if (pg_numa_query_pages(0, batch_pages,
								page_ptrs, page_nodes) == -1)
		{
			error->message = "NUMA page query failed";
			error->error_number = errno;
			pfree(page_nodes);
			pfree(page_ptrs);
			return false;
		}

		for (unsigned long i = 0; i < batch_pages; i++)
		{
			if (batch_start > 0 || i > 0)
				appendStringInfoChar(result, ',');

			if (page_nodes[i] >= 0 && page_nodes[i] <= max_node)
			{
				appendStringInfo(result, "%d", page_nodes[i]);
				observed_nodes[page_nodes[i]] = true;
			}
			else
				appendStringInfoString(result, "null");
		}

		batch_start += batch_pages;
	}

	appendStringInfoString(result, "]}");
	pfree(page_nodes);
	pfree(page_ptrs);
	return true;
}

static bool
append_named_numa_ranges(StringInfo result, PGShmemHeader *header,
						 ShmemvizNumaScope scope, Size page_size,
						 int max_node, bool *observed_nodes,
						 bool *first_range, ShmemvizNumaError *error)
{
	const char *query;
	int			status;
	bool		success = true;

	Assert(scope == SHMEMVIZ_NUMA_BUFFERS || scope == SHMEMVIZ_NUMA_ALL);
	query = scope == SHMEMVIZ_NUMA_BUFFERS
		? "SELECT name, off, allocated_size FROM pg_catalog.pg_shmem_allocations "
		  "WHERE name = 'Buffer Blocks'"
		: "SELECT name, off, allocated_size FROM pg_catalog.pg_shmem_allocations "
		  "WHERE name IS NOT NULL AND off IS NOT NULL ORDER BY off";

	status = SPI_connect();

	if (status != SPI_OK_CONNECT)
		elog(ERROR, "SPI_connect failed: %d", status);

	status = SPI_execute(query, true, 0);

	if (status != SPI_OK_SELECT)
		elog(ERROR, "could not enumerate shared-memory NUMA ranges");

	if (scope == SHMEMVIZ_NUMA_BUFFERS && SPI_processed != 1)
	{
		error->message = "Buffer Blocks shared-memory allocation not found";
		error->error_number = 0;
		success = false;
	}

	for (uint64 i = 0; success && i < SPI_processed; i++)
	{
		HeapTuple	tuple = SPI_tuptable->vals[i];
		TupleDesc	tuple_desc = SPI_tuptable->tupdesc;
		bool		isnull;
		Datum		value;
		char	   *name;
		int64		offset;
		int64		size;

		value = SPI_getbinval(tuple, tuple_desc, 1, &isnull);

		if (isnull)
			elog(ERROR, "NUMA range name is null");

		name = TextDatumGetCString(value);
		value = SPI_getbinval(tuple, tuple_desc, 2, &isnull);

		if (isnull)
			elog(ERROR, "NUMA range offset is null");

		offset = DatumGetInt64(value);
		value = SPI_getbinval(tuple, tuple_desc, 3, &isnull);

		if (isnull)
			elog(ERROR, "NUMA range size is null");

		size = DatumGetInt64(value);

		if (size == 0)
			continue;

		if (offset < 0 || size < 0 ||
			(uint64) offset > (uint64) header->totalsize ||
			(uint64) size > (uint64) header->totalsize - (uint64) offset)
		{
			error->message = "invalid named shared-memory NUMA range";
			error->error_number = 0;
			success = false;
			break;
		}
		success = append_numa_range(result, header, name,
								(char *) header + (Size) offset, (Size) size,
								page_size, max_node, observed_nodes,
								first_range, error);
	}
	SPI_finish();
	return success;
}

static void
append_numa_metadata(StringInfo result, PGShmemHeader *header,
					 ShmemvizNumaScope scope)
{
	Size		page_size;
	int			max_node;
	bool	   *observed_nodes;
	bool		first_range = true;
	bool		success;
	ShmemvizNumaError error = {0};

	if (scope == SHMEMVIZ_NUMA_NONE)
	{
		appendStringInfoString(result,
							   "{\"scope\":\"none\",\"available\":null,"
							   "\"captured\":false,\"ranges\":[]}");
		return;
	}

	if (pg_numa_init() == -1)
	{
		error.message = "libnuma is unavailable";
		append_numa_failure(result, scope, false, &error);
		return;
	}

	page_size = pg_get_shmem_pagesize();
	max_node = pg_numa_get_max_node();
	observed_nodes = palloc0_array(bool, max_node + 1);
	appendStringInfo(result,
					 "{\"scope\":\"%s\",\"available\":true,"
					 "\"captured\":true,\"page_size\":%zu,"
					 "\"max_node\":%d,\"ranges\":[",
					 numa_scope_name(scope), page_size, max_node);

	if (scope == SHMEMVIZ_NUMA_PGPROC)
	{
		Size		range_size = mul_size(ProcGlobal->allProcCount,
									   sizeof(PGPROC));

		success = append_numa_range(result, header, "PGPROC structures",
								(char *) ProcGlobal->allProcs, range_size,
								page_size, max_node, observed_nodes,
								&first_range, &error);
	}
	else
		success = append_named_numa_ranges(result, header, scope, page_size,
										   max_node, observed_nodes,
										   &first_range, &error);

	if (!success)
	{
		append_numa_failure(result, scope, true, &error);
		pfree(observed_nodes);
		return;
	}

	appendStringInfoString(result, "],\"observed_nodes\":[");
	{
		bool		first_node = true;

		for (int node = 0; node <= max_node; node++)
		{
			if (!observed_nodes[node])
				continue;
			if (!first_node)
				appendStringInfoChar(result, ',');
			appendStringInfo(result, "%d", node);
			first_node = false;
		}
	}
	appendStringInfoString(result, "]}");
	pfree(observed_nodes);
}

static void
append_dsm_registry_metadata(StringInfo result, PGShmemHeader *header,
							 dsa_area **area_out,
							 dshash_table **table_out)
{
	ShmemvizDSMRegistryCtx *context;
	dsa_area   *area;
	dshash_table *table;
	dsm_segment *control_segment;
	dshash_seq_status status;
	ShmemvizDSMRegistryEntry *entry;
	dsa_handle	registry_dsa_handle;
	dshash_table_handle dshash_handle;
	void	   *hash_control;
	bool		first = true;

	*area_out = NULL;
	*table_out = NULL;
	context = get_dsm_registry_context(header);

	if (context == NULL)
	{
		appendStringInfoString(result, "null");
		return;
	}

	/*
	 * Copy the registry handles under its lock.  Attaching them afterwards
	 * protects the area and hash while their entries are traversed.
	 */
	LWLockAcquire(DSMRegistryLock, LW_SHARED);
	registry_dsa_handle = context->dsah;
	dshash_handle = context->dshh;
	LWLockRelease(DSMRegistryLock);

	if (registry_dsa_handle == DSA_HANDLE_INVALID ||
		dshash_handle == DSHASH_HANDLE_INVALID ||
		dsa_is_attached(registry_dsa_handle))
	{
		appendStringInfoString(result, "null");
		return;
	}

	area = dsa_attach(registry_dsa_handle);
	table = dshash_attach(area, &dsm_registry_dsh_params,
						  dshash_handle, NULL);
	control_segment = dsm_find_mapping(registry_dsa_handle);

	if (control_segment == NULL)
		elog(ERROR, "could not locate attached DSM registry DSA segment");
	hash_control = dsa_get_address(area, dshash_handle);

	appendStringInfo(result,
					 "{\"context_address\":\"%p\","
					 "\"dsa_handle\":%u,"
					 "\"dsa_control_address\":\"%p\","
					 "\"dshash_control_address\":\"%p\","
					 "\"dshash_control_pointer\":\"0x" DSA_POINTER_FORMAT "\","
					 "\"entries\":[",
					 context,
					 registry_dsa_handle,
					 dsm_segment_address(control_segment),
					 hash_control,
					 dshash_handle);

	dshash_seq_init(&status, table, false);

	while ((entry = dshash_seq_next(&status)) != NULL)
	{
		void	   *item;
		const char *type_name;

		if (entry->type < SHMEMVIZ_DSMR_ENTRY_TYPE_DSM ||
			entry->type > SHMEMVIZ_DSMR_ENTRY_TYPE_DSH)
			continue;

		type_name =
			entry->type == SHMEMVIZ_DSMR_ENTRY_TYPE_DSM ? "segment" :
			entry->type == SHMEMVIZ_DSMR_ENTRY_TYPE_DSA ? "area" : "hash";

		item = (char *) entry - MAXALIGN(sizeof(ShmemvizDshashItem));

		if (!first)
			appendStringInfoChar(result, ',');

		first = false;
		appendStringInfoString(result, "{\"name\":");
		escape_json(result, entry->name);
		appendStringInfo(result,
						 ",\"type\":%d,\"type_name\":\"%s\","
						 "\"item_address\":\"%p\",\"item_size\":%zu,"
						 "\"entry_address\":\"%p\",\"entry_size\":%zu",
						 (int) entry->type,
						 type_name,
						 item,
						 MAXALIGN(sizeof(ShmemvizDshashItem)),
						 entry,
						 sizeof(ShmemvizDSMRegistryEntry));

		switch (entry->type)
		{
			case SHMEMVIZ_DSMR_ENTRY_TYPE_DSM:
				appendStringInfo(result,
								 ",\"handle\":%u,\"size\":%zu",
								 entry->dsm.handle,
								 entry->dsm.size);
				break;
			case SHMEMVIZ_DSMR_ENTRY_TYPE_DSA:
				appendStringInfo(result, ",\"handle\":%u",
								 entry->dsa.handle);
				if (entry->dsa.handle != DSA_HANDLE_INVALID)
					appendStringInfo(result, ",\"size\":%zu",
									 dsa_get_total_size_from_handle(entry->dsa.handle));
				appendStringInfo(result, ",\"tranche\":%d",
								 entry->dsa.tranche);
				break;
			case SHMEMVIZ_DSMR_ENTRY_TYPE_DSH:
				appendStringInfo(result, ",\"handle\":%u",
								 entry->dsh.dsa_handle);
				if (entry->dsh.dsa_handle != DSA_HANDLE_INVALID)
					appendStringInfo(result, ",\"size\":%zu",
									 dsa_get_total_size_from_handle(entry->dsh.dsa_handle));
				appendStringInfo(result,
								 ",\"dshash_pointer\":\"0x" DSA_POINTER_FORMAT "\","
								 "\"tranche\":%d",
								 entry->dsh.dsh_handle,
								 entry->dsh.tranche);
				break;
		}
		appendStringInfoChar(result, '}');
	}
	dshash_seq_term(&status);
	appendStringInfoString(result, "]}");

	*area_out = area;
	*table_out = table;
}

static const char *
pgstats_layout_name(PgStat_Kind kind)
{
	switch (kind)
	{
		case PGSTAT_KIND_DATABASE:
			return "PgStatShared_Database";
		case PGSTAT_KIND_RELATION:
			return "PgStatShared_Relation";
		case PGSTAT_KIND_INDEX:
			return "PgStatShared_Index";
		case PGSTAT_KIND_FUNCTION:
			return "PgStatShared_Function";
		case PGSTAT_KIND_REPLSLOT:
			return "PgStatShared_ReplSlot";
		case PGSTAT_KIND_SUBSCRIPTION:
			return "PgStatShared_Subscription";
		case PGSTAT_KIND_BACKEND:
			return "PgStatShared_Backend";
		default:
			return NULL;
	}
}

static void
append_pgstats_metadata(StringInfo result)
{
	dshash_seq_status status;
	PgStatShared_HashEntry *entry;
	dshash_table_handle hash_handle;
	void	   *hash_control;
	bool		first = true;

	if (pgStatLocal.dsa == NULL || pgStatLocal.shared_hash == NULL)
	{
		appendStringInfoString(result, "null");
		return;
	}

	hash_handle = dshash_get_hash_table_handle(pgStatLocal.shared_hash);
	hash_control = dsa_get_address(pgStatLocal.dsa, hash_handle);

	appendStringInfo(result,
					 "{\"dsa_control_address\":\"%p\","
					 "\"dshash_control_address\":\"%p\","
					 "\"dshash_control_pointer\":\"0x" DSA_POINTER_FORMAT "\","
					 "\"entries\":[",
					 pgStatLocal.shmem->raw_dsa_area,
					 hash_control,
					 hash_handle);

	dshash_seq_init(&status, pgStatLocal.shared_hash, false);

	while ((entry = dshash_seq_next(&status)) != NULL)
	{
		const PgStat_KindInfo *kind_info;
		const char *layout_name;
		void	   *body;
		void	   *item;

		kind_info = pgstat_get_kind_info(entry->key.kind);

		if (kind_info == NULL || kind_info->fixed_amount)
			continue;

		body = dsa_get_address(pgStatLocal.dsa, entry->body);
		item = (char *) entry - MAXALIGN(sizeof(ShmemvizDshashItem));

		if (!first)
			appendStringInfoChar(result, ',');

		first = false;

		appendStringInfo(result,
						 "{\"kind\":%d,\"kind_name\":",
						 (int) entry->key.kind);
		escape_json(result, kind_info->name);
		appendStringInfo(result,
						 ",\"dboid\":%u,\"objid\":\"" UINT64_FORMAT "\","
						 "\"item_address\":\"%p\",\"item_size\":%zu,"
						 "\"entry_address\":\"%p\",\"entry_size\":%zu,"
						 "\"body_pointer\":\"0x" DSA_POINTER_FORMAT "\","
						 "\"body_address\":\"%p\",\"body_size\":%u",
						 entry->key.dboid,
						 entry->key.objid,
						 item,
						 MAXALIGN(sizeof(ShmemvizDshashItem)),
						 entry,
						 sizeof(PgStatShared_HashEntry),
						 entry->body,
						 body,
						 kind_info->shared_size);

		layout_name = pgstats_layout_name(entry->key.kind);

		if (layout_name != NULL)
		{
			appendStringInfoString(result, ",\"body_type\":");
			escape_json(result, layout_name);
		}
		appendStringInfoChar(result, '}');
	}
	dshash_seq_term(&status);
	appendStringInfoString(result, "]}");
}

Datum
pg_shmemviz_snapshot(PG_FUNCTION_ARGS)
{
	text	   *path_text = PG_GETARG_TEXT_PP(0);
	char	   *numa_scope_value = PG_NARGS() > 1
		? text_to_cstring(PG_GETARG_TEXT_PP(1)) : "pgproc";
	ShmemvizNumaScope numa_scope = parse_numa_scope(numa_scope_value);
	char	   *path;
	PGShmemHeader *header;
	PGShmemHeader *shim;
	dsm_handle	control_handle;
	void	   *control_private = NULL;
	void	   *control_address = NULL;
	Size		control_size = 0;
	ShmemvizDsmControlHeader *control;
	dsm_handle *handles = NULL;
	uint32		handle_count = 0;
	StringInfoData result;
	StringInfoData numa;
	StringInfoData dsm_registry;
	StringInfoData pgstats;
	dsa_area   *dsm_registry_area;
	dshash_table *dsm_registry_table;

	if (!superuser())
		ereport(ERROR,
				(errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
				 errmsg("must be superuser to capture shared memory")));

	path = text_to_cstring(path_text);

	if (!is_absolute_path(path))
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
				 errmsg("snapshot path must be absolute")));

	header = get_main_shmem_header();

	shim = (PGShmemHeader *) UsedShmemSegAddr;

	if (shim == NULL || shim->magic != PGShmemMagic)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg("dynamic shared-memory shim header is not valid")));

	control_handle = shim->dsm_control;

	if (control_handle == DSM_HANDLE_INVALID)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("dynamic shared-memory control handle is not available")));

	initStringInfo(&numa);
	append_numa_metadata(&numa, header, numa_scope);

	/*
	 * Traverse semantic DSA objects first.  dsa_get_address() maps every DSA
	 * segment that contains a visited object, which lets DSM metadata use the
	 * same backend-local addresses as the semantic metadata.
	 */
	initStringInfo(&dsm_registry);
	append_dsm_registry_metadata(&dsm_registry, header,
								 &dsm_registry_area,
								 &dsm_registry_table);
	initStringInfo(&pgstats);
	append_pgstats_metadata(&pgstats);

	if (!dsm_impl_op(DSM_OP_ATTACH, control_handle, 0,
					 &control_private, &control_address, &control_size, ERROR))
		elog(ERROR, "could not attach dynamic shared-memory control segment");

	control = (ShmemvizDsmControlHeader *) control_address;

	if (control_size < offsetof(ShmemvizDsmControlHeader, item) ||
		control->magic != PG_DYNSHMEM_CONTROL_MAGIC ||
		control->nitems > control->maxitems ||
		control->maxitems >
		(control_size - offsetof(ShmemvizDsmControlHeader, item)) /
		sizeof(ShmemvizDsmControlItem))
	{
		dsm_impl_op(DSM_OP_DETACH, control_handle, 0,
					&control_private, &control_address, &control_size, WARNING);
		ereport(ERROR,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg("dynamic shared-memory control segment is not valid")));
	}

	/*
	 * maxitems is immutable.  Allocate for that upper bound so a segment
	 * created between validation and lock acquisition cannot overrun handles.
	 */
	handles = palloc_array(dsm_handle, control->maxitems);
	LWLockAcquire(DynamicSharedMemoryControlLock, LW_SHARED);
	{
		uint32		nitems = control->nitems;

		for (uint32 i = 0; i < nitems; ++i)
		{
			if (control->item[i].refcnt > 1)
				handles[handle_count++] = control->item[i].handle;
		}
	}
	LWLockRelease(DynamicSharedMemoryControlLock);

	/*
	 * Discovery uses subsystem locks but byte copying happens after release.
	 * This keeps lock holds short and makes the snapshot best effort.
	 */
	write_snapshot_file(path, header, header->totalsize);

	initStringInfo(&result);
	appendStringInfo(&result,
					 "{\"base_address\":\"%p\","
					 "\"size\":%zu,"
					 "\"content_offset\":%zu,"
					 "\"creator_pid\":%d,"
					 "\"capture_pid\":%d,"
					 "\"pointer_size\":%zu,"
					 "\"byte_order\":\"%s\","
					 "\"server_version\":\"%s\","
					 "\"server_version_num\":%d,"
					 "\"segments\":["
					 "{\"id\":\"main\",\"kind\":\"main\","
					 "\"file\":\"memory.bin\",\"base_address\":\"%p\","
					 "\"size\":%zu},",
					 (void *) header,
					 header->totalsize,
					 header->content_offset,
					 (int) header->creatorPID,
					 MyProcPid,
					 sizeof(void *),
#ifdef WORDS_BIGENDIAN
					 "big",
#else
					 "little",
#endif
					 PG_VERSION,
					 PG_VERSION_NUM,
					 (void *) header,
					 header->totalsize);

	{
		char	   *filename = psprintf("dsm-control-%u.bin", control_handle);
		char	   *control_path = snapshot_sibling_path(path, filename);

		write_snapshot_file(control_path, control_address, control_size);
		appendStringInfo(&result,
						 "{\"id\":\"dsm-control\",\"kind\":\"dsm-control\","
						 "\"file\":\"%s\",\"base_address\":\"%p\","
						 "\"size\":%zu,\"handle\":%u}",
						 filename, control_address, control_size,
						 control_handle);
	}

	for (uint32 i = 0; i < handle_count; ++i)
	{
		dsm_segment *segment;
		bool		attached = false;
		void	   *address;
		Size		size;
		char	   *filename;
		char	   *segment_path;
		bool		in_main;

		segment = dsm_find_mapping(handles[i]);

		if (segment == NULL)
		{
			segment = dsm_attach(handles[i]);
			attached = true;
		}

		if (segment == NULL)
			continue;

		address = dsm_segment_address(segment);
		size = dsm_segment_map_length(segment);
		filename = psprintf("dsm-%u.bin", handles[i]);
		segment_path = snapshot_sibling_path(path, filename);
		in_main = (char *) address >= (char *) header &&
			(char *) address + size <= (char *) header + header->totalsize;
		write_snapshot_file(segment_path, address, size);
		appendStringInfo(&result,
						 ",{\"id\":\"dsm-%u\",\"kind\":\"dsm\","
						 "\"file\":\"%s\",\"base_address\":\"%p\","
						 "\"size\":%zu,\"handle\":%u,\"in_main\":%s}",
						 handles[i], filename, address, size, handles[i],
						 in_main ? "true" : "false");
		if (attached)
			dsm_detach(segment);
	}

	appendStringInfoString(&result, "],\"pgstats\":");
	appendStringInfoString(&result, pgstats.data);
	appendStringInfoString(&result, ",\"dsm_registry\":");
	appendStringInfoString(&result, dsm_registry.data);
	appendStringInfoString(&result, ",\"numa\":");
	appendStringInfoString(&result, numa.data);
	appendStringInfoChar(&result, '}');

	dsm_impl_op(DSM_OP_DETACH, control_handle, 0,
				&control_private, &control_address, &control_size, WARNING);
	if (dsm_registry_table != NULL)
		dshash_detach(dsm_registry_table);
	if (dsm_registry_area != NULL)
		dsa_detach(dsm_registry_area);

	PG_RETURN_TEXT_P(cstring_to_text(result.data));
}
