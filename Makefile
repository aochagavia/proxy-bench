# Builds the server and the proxy. See README.md for what each component is.

.PHONY: all server clean distclean

all: server

server:
	$(MAKE) -C server

clean:
	$(MAKE) -C server clean

distclean: clean
	$(MAKE) -C server distclean
