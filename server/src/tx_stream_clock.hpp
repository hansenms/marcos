/** @file tx_stream_clock.hpp
    @brief Time sources for the TX streaming time rules.
*/

#ifndef _TX_STREAM_CLOCK_HPP_
#define _TX_STREAM_CLOCK_HPP_

#include <chrono>
#include <cstdint>

/// @brief The two time bases that the TX streaming time rules are
/// measured on.
///
/// On the board both are the same monotonic clock. They are kept
/// apart because they answer different questions, and because a
/// simulated FPGA does not keep wall-clock time:
///
/// - fpga_ns() is the time base on which the FPGA executes its
///   instructions. The refill deadline uses it: has the FPGA used up
///   the execution time of the instructions committed to it? So does
///   hardware::halt(), for the time it gives the FPGA to stop.
/// - host_ns() is the time base of the machine that feeds the run.
///   The host-activity lease uses it: has the host been silent for
///   too long?
///
/// Both count nanoseconds from an arbitrary origin and never go back.
class tx_stream_clock {
public:
	virtual ~tx_stream_clock() = default;
	virtual std::uint64_t fpga_ns() = 0;
	virtual std::uint64_t host_ns() = 0;
};

/// @brief The time source of the real server: the monotonic clock
/// of the operating system, for both time bases.
class tx_stream_wall_clock: public tx_stream_clock {
public:
	static std::uint64_t now_ns() {
		const auto since_epoch = std::chrono::steady_clock::now().time_since_epoch();
		return std::uint64_t(std::chrono::duration_cast<std::chrono::nanoseconds>(since_epoch).count());
	}

	std::uint64_t fpga_ns() override { return now_ns(); }
	std::uint64_t host_ns() override { return now_ns(); }
};

#endif
