# Command-line clients for checking the server's and the proxy's throughput outside Firefox. They run against already running
# programs (server/scripts/run-all.sh).

BUILD := build

.PHONY: all clean

all: $(BUILD)/h3client

$(BUILD):
	mkdir -p $(BUILD)

# HTTP/3 client (quic-go), optionally through a CONNECT-UDP proxy (masque-go)
$(BUILD)/h3client: h3client/main.go h3client/go.mod h3client/go.sum | $(BUILD)
	cd h3client && go build -o $(CURDIR)/$@ .

clean:
	rm -rf $(BUILD)
