// Unit test of the time bases behind the TX streaming time rules
// (server/src/tx_stream_clock.hpp). Built and run by check_tx_stream_clock.py.
//
// The session runs over a local socket pair. No network, no hardware.

#include "tx_stream_ingress.hpp"

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <sys/socket.h>
#include <unistd.h>

// A time source that only moves when the test moves it.
struct manual_clock final: tx_stream_clock {
	std::uint64_t fpga = 0, host = 0;
	std::uint64_t fpga_ns() override { return fpga; }
	std::uint64_t host_ns() override { return host; }
};

static void check(bool passed, const char *what) {
	if (!passed) {
		fprintf(stderr, "FAIL %s\n", what);
		exit(1);
	}
	printf("ok   %s\n", what);
}

static void put_be32(std::string &out, std::uint32_t value) {
	for (int shift = 24; shift >= 0; shift -= 8) out.push_back(char(value >> shift));
}

static void put_le32(std::string &out, std::uint32_t value) {
	for (int shift = 0; shift <= 24; shift += 8) out.push_back(char(value >> shift));
}

static void write_all(int fd, const std::string &bytes) {
	check(write(fd, bytes.data(), bytes.size()) == ssize_t(bytes.size()), "host side wrote its frames");
}

static std::string frame(const char *kind, std::uint32_t offset = 0, std::uint32_t count = 0) {
	std::string out(kind, 4);
	put_be32(out, offset);
	put_be32(out, count);
	return out;
}

int main() {
	constexpr std::uint64_t second = 1000000000;

	// The real server's time source: both time bases are the monotonic clock.
	tx_stream_wall_clock wall;
	const auto since_epoch = std::chrono::steady_clock::now().time_since_epoch();
	const auto before = std::uint64_t(std::chrono::duration_cast<std::chrono::nanoseconds>(since_epoch).count());
	const auto fpga = wall.fpga_ns(), host = wall.host_ns();
	const auto after = tx_stream_wall_clock::now_ns();
	check(before <= fpga && fpga <= host && host <= after && after - before < second,
	      "wall clock: FPGA and host time are both the monotonic clock");

	// One admitted and started session: a 64-word startup prefix whose first
	// word is the longest WAIT (16,777,218 ticks), out of a capacity of 128.
	int ends[2];
	check(socketpair(AF_UNIX, SOCK_STREAM, 0, ends) == 0, "socket pair");
	const int server = ends[0], client = ends[1];
	const std::string run_id = "0123456789abcdef";
	constexpr std::uint32_t words = 64;
	std::string begin = "TXS1" + run_id;
	put_be32(begin, 128);
	put_be32(begin, words);
	for (const auto word: tx_stream_ingress::park_words) put_be32(begin, word);
	std::string data = frame("DATA", 0, words);
	put_le32(data, 0x02ffffff);
	for (std::uint32_t k = 1; k < words; ++k) put_le32(data, 0);
	write_all(client, begin + data + "STRT" + run_id);

	manual_clock time;
	time.fpga = 5 * second;
	time.host = 7 * second;
	tx_stream_ingress input(server, time);
	input.admit();
	input.ready();
	check(!input.error() && input.prefill_words() == words, "session admitted and started");

	// Host-activity lease: three seconds of host time without a complete frame.
	input.poll_frame();
	check(!input.error(), "lease: holds right after Start");
	time.fpga += 3600 * second;
	input.poll_frame();
	check(!input.error(), "lease: an hour of FPGA time does not count as host silence");
	time.host += 3 * second - 1;
	input.poll_frame();
	check(!input.error(), "lease: holds just short of three seconds of host time");
	write_all(client, frame("PING"));
	input.poll_frame();
	check(!input.error(), "lease: heartbeat accepted");
	time.host += 3 * second - 1;
	input.poll_frame();
	check(!input.error(), "lease: the heartbeat renewed it, on host time");
	time.host += 1;
	input.poll_frame();
	check(input.error() && std::string(input.error()) == "TX streaming host activity timed out",
	      "lease: expires after three seconds of host silence");

	// Refill deadline: decided by the time handed to it and the committed
	// instruction time alone. hardware.cpp hands it fpga_ns().
	tx_stream_refill_deadline deadline(&input);
	const std::uint64_t start = 11 * second;
	deadline.arm(start);
	bool expired = false;
	for (int poll = 0; poll < 1000; ++poll) {
		expired = expired || deadline.expired(start, words);
		deadline.observe(start, 0);
	}
	check(!expired, "deadline: polling does not expire it while FPGA time stands still");
	const std::uint64_t committed_ns = input.timeline(words) * 3125 / 384;
	check(deadline.expired(start + committed_ns, words),
	      "deadline: expired once FPGA time has passed the committed instructions");

	close(client);
	close(server);
	printf("PASS TX streaming time bases\n");
	return 0;
}
