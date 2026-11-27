# Builds every component. See README.md for what each one is.

.PHONY: all server tests test test-full clean distclean

all: server tests

server:
	$(MAKE) -C server

tests:
	$(MAKE) -C tests

# run against already running programs (server/scripts/run-all.sh)
test: all
	$(MAKE) -C tests test

test-full: all
	$(MAKE) -C tests test-full

clean:
	$(MAKE) -C server clean
	$(MAKE) -C tests clean

distclean: clean
	$(MAKE) -C server distclean
