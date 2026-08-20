MODULES = pg_shmemviz
EXTENSION = pg_shmemviz
DATA = pg_shmemviz--0.1.sql
PGFILEDESC = "pg_shmemviz - capture PostgreSQL shared memory"

PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
