# Test clients for the speed test server and the proxy. The tests run against already running programs
# (server/scripts/run-all.sh), so build those first (`make -C server`, or `make` at the top level).

BUILD := build

.PHONY: all test test-full clean

all: $(BUILD)/h3client node-speedtest/node_modules/undici/package.json

$(BUILD):
	mkdir -p $(BUILD)

# HTTP/3 client (quic-go), optionally through a CONNECT-UDP proxy (masque-go for HTTP Datagrams, built-in for capsules)
$(BUILD)/h3client: h3client/main.go h3client/go.mod | $(BUILD)
	cd h3client && go build -o $(CURDIR)/$@ .

# undici, for running the @cloudflare/speedtest client under Node through the proxy
node-speedtest/node_modules/undici/package.json: node-speedtest/package.json
	cd node-speedtest && npm install --silent

test: all
	./run-tests.sh

test-full: all
	./run-tests.sh --full

clean:
	rm -rf $(BUILD)
