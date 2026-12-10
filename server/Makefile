H2O_SRC   := third_party/h2o
H2O_BUILD := third_party/h2o-build
H2O_LIB   := $(H2O_BUILD)/libh2o-evloop.a
H2O_REPO  := https://github.com/h2o/h2o.git
H2O_COMMIT := d3e43fcf00c3e6b17826b95d2d362d646185918a
H2O_PATCHES := $(sort $(wildcard patches/h2o-*.patch))

BUILD := build
CC    ?= cc

CFLAGS  ?= -O2 -g
CFLAGS  += -std=gnu11 -Wall -Wno-unused-function -pthread -DH2O_USE_LIBUV=0 \
           -I$(H2O_SRC)/include -I$(H2O_SRC)/deps/picotls/include -I$(H2O_SRC)/deps/quicly/include
LDLIBS  := $(H2O_LIB) -lssl -lcrypto -lz -lzstd -lpthread -ldl -lm

FUSION_CFLAGS := -O2 -g -mavx2 -maes -mpclmul -mvaes -mvpclmulqdq -I$(H2O_SRC)/deps/picotls/include

PROGRAMS := $(BUILD)/speedtest-server $(BUILD)/connect-proxy
COMMON_OBJS := $(BUILD)/common.o $(BUILD)/fusion.o

.PHONY: all h2o certs www clean distclean clean-checkout

all: $(PROGRAMS) certs www

# --- h2o (library only; the standalone server binary is not needed) -------------------------------------------------------------

$(H2O_SRC)/CMakeLists.txt:
	mkdir -p third_party
	git clone $(H2O_REPO) $(H2O_SRC)
	git -C $(H2O_SRC) checkout -q $(H2O_COMMIT)
	git -C $(H2O_SRC) submodule update --init --recursive

# local fixes to h2o (see patches/); applied once, tracked by a stamp file
$(H2O_SRC)/.patched: $(H2O_SRC)/CMakeLists.txt $(H2O_PATCHES)
	git -C $(H2O_SRC) checkout -q -- .
	git -C $(H2O_SRC) clean -q -fd -e /.patched
	for p in $(H2O_PATCHES); do git -C $(H2O_SRC) apply $(CURDIR)/$$p || exit 1; done
	touch $@

# Resets the h2o checkout to the pinned commit plus patches/ and rebuilds. Whatever differs from the pinned commit (the patches
# included, as well as untracked files) is saved to third_party/h2o-discarded-<time>.diff first. It is relative to the pinned
# commit, so to bring it back: `git -C third_party/h2o checkout -- . && git -C third_party/h2o apply <file>`.
clean-checkout:
	@test -d $(H2O_SRC)/.git || { echo "no h2o checkout yet; run make" >&2; exit 1; }
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	cp "$$(git -C $(H2O_SRC) rev-parse --path-format=absolute --git-path index)" "$$tmp/index"; \
	GIT_INDEX_FILE="$$tmp/index" git -C $(H2O_SRC) add -A -- . ':(exclude).patched'; \
	tree=$$(GIT_INDEX_FILE="$$tmp/index" git -C $(H2O_SRC) write-tree); \
	if ! git -C $(H2O_SRC) diff --quiet HEAD "$$tree"; then \
		out=third_party/h2o-discarded-$$(date +%Y%m%d-%H%M%S).diff; \
		git -C $(H2O_SRC) diff --binary HEAD "$$tree" > "$$out"; \
		echo "saved the checkout's changes to $$out"; \
	fi
	rm -f $(H2O_SRC)/.patched
	$(MAKE) all
	scripts/check-h2o-checkout.sh

$(H2O_LIB): $(H2O_SRC)/.patched
	cmake -S $(H2O_SRC) -B $(H2O_BUILD) -DCMAKE_BUILD_TYPE=Release -DWITH_MRUBY=OFF -DWITH_DTRACE=OFF
	cmake --build $(H2O_BUILD) --target libh2o-evloop -j$$(nproc)

h2o: $(H2O_LIB)

# --- our programs ---------------------------------------------------------------------------------------------------------------

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/%.o: src/%.c src/common.h $(H2O_LIB) | $(BUILD)
	$(CC) $(CFLAGS) -c -o $@ $<

# picotls' AES-GCM engine for x86-64 (AVX2/AES-NI/VAES); libh2o-evloop does not include it, only h2o's standalone server does
$(BUILD)/fusion.o: $(H2O_SRC)/deps/picotls/lib/fusion.c $(H2O_LIB) | $(BUILD)
	$(CC) $(FUSION_CFLAGS) -c -o $@ $<

$(BUILD)/speedtest-server: $(BUILD)/speedtest_server.o $(COMMON_OBJS)
	$(CC) $(CFLAGS) -o $@ $^ $(LDLIBS)

$(BUILD)/connect-proxy: $(BUILD)/connect_proxy.o $(COMMON_OBJS)
	$(CC) $(CFLAGS) -o $@ $^ $(LDLIBS)

# --- self-signed certificates, one per program -----------------------------------------------------------------------------------

certs: certs/speedtest-server.crt certs/connect-proxy.crt

certs/%.crt:
	scripts/gen-cert.sh $*

# --- static files: a page running the @cloudflare/speedtest client against this server ---------------------------------------------

www: www/speedtest.js

www/speedtest.js:
	scripts/fetch-speedtest-client.sh

clean:
	rm -rf $(BUILD)

distclean: clean
	rm -rf $(H2O_BUILD)
