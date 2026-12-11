/* Top-level marga simulation MaRCoS server file.
 *
 * When compiling standalone server, replace this with
 * marcos_server.cpp in the marcos_server library.
 *
 * Overall operation should remain compatible between both, apart from
 * the extra Verilator-related objects in marga_sim_main which are
 * made use of in hardware.cpp for emulating PS<->PL communication.
 *
 */

extern "C" {
// Linux-related
#include <unistd.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
}

#include "version.hpp"
#include "hardware.hpp"
#include "iface.hpp"

// Verilator model
#include "marga_model.hpp"

#include <cerrno>
#include <cstdlib>
#include <iostream>
#include <string_view>
#include <sstream>
#include <stdexcept>
#include <vector>

unsigned SERVER_VERSION_UINT;
std::string SERVER_VERSION_STR;

marga_model *mm;
hardware *hw;
iface *ifa;

// Time source of the simulator for the TX streaming time rules.
//
// The refill deadline asks whether the FPGA has used up the instructions
// committed to it, so here it follows simulated FPGA time: the model only
// advances inside bus accesses, and far slower than real time. The
// host-activity lease asks whether the client has gone silent, which stays
// a wall-clock question, so host_ns() is inherited unchanged.
class sim_stream_clock: public tx_stream_wall_clock {
public:
	// One model cycle is one period of the 122.88 MHz FPGA clock, 3125/384 ns.
	std::uint64_t fpga_ns() override { return mm->cycles() * 3125 / 384; }
};

// A whole decimal number within [low, high], as marcos_server reads --max-request-mib.
static bool parse_number(const char *text, unsigned long long low, unsigned long long high,
                         unsigned long long &value) {
	char *end = nullptr;
	errno = 0;
	value = std::strtoull(text, &end, 10);
	return !errno && end != text && !*end && value >= low && value <= high;
}

static void usage(std::ostream &out) {
	out << "Usage: marga_sim [OPTIONS] [DUMPTYPE [DUMPPATH(S)]]\n"
	    << "  DUMPTYPE is csv, fst or both; run without arguments for examples.\n"
	    << "Options:\n"
	    << "  --experimental-tx-streaming-gpa-fhdo  accept TX streaming runs, as marcos_server does with this flag\n"
	    << "  --tx-stream-rx-flush-ms 0.." << hardware::max_tx_stream_rx_flush_ms
	    << "  in a TX streaming run, send the received pairs that are waiting as a partial Rx chunk\n"
	    << "                             once the first of them has waited this long in simulated FPGA time, as"
	    << " marcos_server\n"
	    << "                             does on its clock (default 0: a chunk is sent when it holds 4096 pairs or"
	    << " the run has ended)\n"
	    << "  --max-request-mib 32..160  complete legacy request limit in MiB, including MessagePack framing"
	    << " (default " << iface::default_max_request_mib << ")\n"
	    << "  --listen ADDRESS           IPv4 address to listen on (default 127.0.0.1)\n"
	    << "  --port PORT                TCP port; 0 lets the system choose one (default 11111)\n"
	    << "  --mem-file PATH            existing file that stands in for the device memory"
	    << " (default /tmp/marcos_server_mem)\n"
	    << "  --max-sim-cycles N         simulated-time limit in clock cycles; 0 removes it"
	    << " (default " << marga_model::DEFAULT_MAX_CYCLES << ")\n"
	    << "  --stall-at CYCLE           clock cycle from which the next bus access of the server is held up (default 0)\n"
	    << "  --stall-cycles N           clock cycles that this one access is held up while the FPGA model runs on:"
	    << " a server that is off the bus for that long (default 0: never)\n"
	    << "The \"Listening on\" line on stderr reports the address and port in use.\n"
	    << "Exit status 3: the simulated-time limit was reached.\n";
}

int main(int argc, char *argv[]) {
	bool tx_stream = false;
	unsigned long long max_request_mib = iface::default_max_request_mib, port = 11111;
	unsigned long long max_cycles = marga_model::DEFAULT_MAX_CYCLES, stall_at = 0, stall_cycles = 0;
	unsigned long long rx_flush_ms = 0;
	const char *listen_address = "127.0.0.1", *mem_file = nullptr;
	// Everything that is not an option goes to the model (dump type and paths), as before.
	std::vector<char *> model_args{argv[0]};
	for (int i = 1; i < argc; ++i) {
		const std::string_view arg(argv[i]);
		const bool has_value = i + 1 < argc;
		if (arg.substr(0, 2) != "--") {
			model_args.push_back(argv[i]);
		} else if (arg == "--experimental-tx-streaming-gpa-fhdo") {
			tx_stream = true;
		} else if (arg == "--max-request-mib" && has_value) {
			if (!parse_number(argv[++i], 32, 160, max_request_mib)) {
				std::cerr << "Use --max-request-mib with an integer from 32 to 160.\n";
				return 2;
			}
		} else if (arg == "--tx-stream-rx-flush-ms" && has_value) {
			if (!parse_number(argv[++i], 0, hardware::max_tx_stream_rx_flush_ms, rx_flush_ms)) {
				std::cerr << "Use --tx-stream-rx-flush-ms with an integer from 0 to "
				          << hardware::max_tx_stream_rx_flush_ms << ".\n";
				return 2;
			}
		} else if (arg == "--port" && has_value) {
			if (!parse_number(argv[++i], 0, 65535, port)) {
				std::cerr << "Use --port with an integer from 0 to 65535.\n";
				return 2;
			}
		} else if (arg == "--max-sim-cycles" && has_value) {
			if (!parse_number(argv[++i], 0, 1000000000000000ull, max_cycles)) {
				std::cerr << "Use --max-sim-cycles with an integer from 0 (no limit) to 10^15.\n";
				return 2;
			}
		} else if (arg == "--stall-at" && has_value) {
			if (!parse_number(argv[++i], 0, 1000000000000000ull, stall_at)) {
				std::cerr << "Use --stall-at with a clock cycle from 0 to 10^15.\n";
				return 2;
			}
		} else if (arg == "--stall-cycles" && has_value) {
			if (!parse_number(argv[++i], 0, 1000000000000000ull, stall_cycles)) {
				std::cerr << "Use --stall-cycles with an integer from 0 (no stall) to 10^15.\n";
				return 2;
			}
		} else if (arg == "--listen" && has_value) {
			listen_address = argv[++i];
		} else if (arg == "--mem-file" && has_value) {
			mem_file = argv[++i];
		} else {
			usage(arg == "--help" ? std::cout : std::cerr);
			return arg == "--help" ? 0 : 2;
		}
	}
	if (rx_flush_ms && !tx_stream) {
		std::cerr << "--tx-stream-rx-flush-ms applies to TX streaming: give --experimental-tx-streaming-gpa-fhdo too.\n";
		return 2;
	}

	// Global version string creation
	std::stringstream sv;
	sv << VERSION_MAJOR << "." << VERSION_MINOR << "." << VERSION_DEBUG;
	SERVER_VERSION_UINT = ((VERSION_MAJOR << 16) & 0xff0000) | ((VERSION_MINOR << 8) & 0xff00) | (VERSION_DEBUG & 0xff);
	SERVER_VERSION_STR = sv.str();

	std::cout << "MaRCoS server + MARGA sim model, version " << SERVER_VERSION_STR << std::endl;
	if (rx_flush_ms) std::cout << "TX streaming Rx flush interval: " << rx_flush_ms << " ms" << std::endl;

	sim_stream_clock stream_clock;
	try {
		mm = new marga_model(int(model_args.size()), model_args.data(), max_cycles);
		mm->stall(stall_at, stall_cycles);
		hw = new hardware(tx_stream, &stream_clock, mem_file, unsigned(rx_flush_ms));
	} catch (const std::runtime_error &error) {
		// An output or memory file that cannot be opened.
		std::cerr << error.what() << std::endl;
		return 1;
	}
	ifa = new iface(unsigned(port), unsigned(max_request_mib), listen_address);
	ifa->run_stream();
	const bool failed = mm->failure() != nullptr;

	// Cleanup
	delete hw;
	delete ifa;
	delete mm;
	return failed ? 3 : 0;
}
