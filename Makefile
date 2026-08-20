PYTHON ?= python3
PG_CONFIG ?= pg_config

.PHONY: all extension install clean test check

all: extension

extension:
	$(MAKE) -C extension PG_CONFIG="$(PG_CONFIG)"

install:
	$(MAKE) -C extension PG_CONFIG="$(PG_CONFIG)" install

clean:
	$(MAKE) -C extension PG_CONFIG="$(PG_CONFIG)" clean

test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m py_compile pg_shmemviz/*.py

