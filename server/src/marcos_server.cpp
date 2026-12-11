/* Top-level MaRCoS server file.
 *
 * When compiling Verilator simulation, replace this with
 * marga_sim_main.cpp in the marga library.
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

#include <cerrno>
#include <cstdlib>
#include <iostream>
#include <string_view>
#include <sstream>

unsigned SERVER_VERSION_UINT;
std::string SERVER_VERSION_STR;

hardware *hw;
iface *ifa;

int main(int argc, char *argv[]) {
	bool tx_stream = false;
	unsigned max_request_mib = iface::default_max_request_mib, rx_flush_ms = 0;
	for (int i = 1; i < argc; ++i) {
		const std::string_view arg(argv[i]);
		if (arg == "--experimental-tx-streaming-gpa-fhdo") {
			tx_stream = true;
		} else if (arg == "--max-request-mib" && i + 1 < argc) {
			const char *value = argv[++i];
			char *end = nullptr;
			errno = 0;
			const auto mib = std::strtoul(value, &end, 10);
			if (errno || end == value || *end || mib < 32 || mib > 160) {
				std::cerr << "Use --max-request-mib with an integer from 32 to 160.\n";
				return 2;
			}
			max_request_mib = static_cast<unsigned>(mib);
		} else if (arg == "--tx-stream-rx-flush-ms" && i + 1 < argc) {
			const char *value = argv[++i];
			char *end = nullptr;
			errno = 0;
			const auto ms = std::strtoul(value, &end, 10);
			if (errno || end == value || *end || ms > hardware::max_tx_stream_rx_flush_ms) {
				std::cerr << "Use --tx-stream-rx-flush-ms with an integer from 0 to "
				          << hardware::max_tx_stream_rx_flush_ms << ".\n";
				return 2;
			}
			rx_flush_ms = static_cast<unsigned>(ms);
		} else {
			std::ostream &out = arg == "--help" ? std::cout : std::cerr;
			out << "Usage: marcos_server [--experimental-tx-streaming-gpa-fhdo [--tx-stream-rx-flush-ms 0.."
			    << hardware::max_tx_stream_rx_flush_ms << "]] [--max-request-mib 32..160]\n"
			    << "  --max-request-mib sets the complete legacy request limit in MiB, including MessagePack framing"
			    << " (default " << iface::default_max_request_mib << " MiB).\n"
			    << "  --tx-stream-rx-flush-ms N sends, in a TX streaming run, the received pairs that are waiting as a"
			    << " partial Rx chunk once the first of them has waited N ms (default 0: a chunk is sent when it"
			    << " holds 4096 pairs or the run has ended). The wire format is the same; run_seq is not affected.\n";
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

	std::cout << "MaRCoS server, version " << SERVER_VERSION_STR << std::endl;
	if (rx_flush_ms) std::cout << "TX streaming Rx flush interval: " << rx_flush_ms << " ms" << std::endl;

	hw = new hardware(tx_stream, nullptr, nullptr, rx_flush_ms);
	ifa = new iface(11111, max_request_mib);
	ifa->run_stream();

	// Cleanup
	delete hw;
	delete ifa;
}
