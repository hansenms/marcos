/** @file hardware.hpp
    @brief Hardware management and interface/data transfer to the Zynq PL.
*/

#ifndef _HARDWARE_HPP_
#define _HARDWARE_HPP_

#include <inttypes.h> // TODO is this the right include?
#include <unistd.h>
#include <vector>
#include <algorithm>
#include <thread>
#include <mutex>
#include <condition_variable>
#include <queue>
#include <atomic>
#include "mpack/mpack.h"
#include "tx_stream_clock.hpp"

// Memory-mapped device sizes
static const unsigned PAGESIZE = sysconf(_SC_PAGESIZE); // should be 4096 (4KiB) on both x86_64 and ARM
static const unsigned SLCR_SIZE = PAGESIZE,
                      MARGA_SIZE = 128 * PAGESIZE,
                      MARGA_MEM_SIZE = 64 * PAGESIZE;
static const unsigned MARGA_MEM_MASK = 0x3ffff;
static const unsigned MARGA_RX_FIFO_SPACE = 16384;

// marga internal states
static const unsigned MAR_STATE_IDLE = 0, MAR_STATE_PREPARE = 1, MAR_STATE_RUN = 2,
                      MAR_STATE_COUNTDOWN = 3, MAR_STATE_TRIG = 4, MAR_STATE_TRIG_FOREVER = 5,
                      MAR_STATE_HALT = 8;

static const unsigned MAR_BUFS = 24;
static const unsigned MAR_BUF_ALL_EMPTY = (1 << MAR_BUFS) - 1;

static const unsigned MAR_STATUS_GPA_MASK = 0x00030000;

class server_action;
class tx_stream_ingress;
struct stream_t;

/// @brief Pre-allocated RX data buffer for streaming
struct rx_chunk {
	std::vector<uint32_t> rx0_i, rx0_q, rx1_i, rx1_q;
	void clear() {
		rx0_i.clear();
		rx0_q.clear();
		rx1_i.clear();
		rx1_q.clear();
	}

	size_t largest_vector_size() const {
		return std::max({rx0_i.size(), rx0_q.size(), rx1_i.size(), rx1_q.size()});
	}

	void reserve(size_t n) {
		rx0_i.reserve(n);
		rx0_q.reserve(n);
		rx1_i.reserve(n);
		rx1_q.reserve(n);
	}
};

class hardware {
public:
	/// Largest value of --tx-stream-rx-flush-ms.
	static constexpr unsigned max_tx_stream_rx_flush_ms = 1000;

	/// @param stream_clock time source for the TX streaming time
	/// rules and for the time halt() gives the FPGA to stop; null
	/// selects the monotonic clock (see tx_stream_clock.hpp). Not
	/// owned.
	/// @param emulated_mem_file file that stands in for the
	/// memory-mapped devices when not compiled for the ARM; null
	/// selects the default path. Ignored on the ARM.
	/// @param tx_stream_rx_flush_ms flush interval of a TX streaming
	/// run, 0 to max_tx_stream_rx_flush_ms milliseconds: received
	/// pairs leave as a partial RX chunk once the first of them has
	/// waited this long on stream_clock.fpga_ns(). 0 sends a chunk
	/// only when it is full or the run has ended.
	explicit hardware(bool enable_tx_stream = false, tx_stream_clock *stream_clock = nullptr,
	                  const char *emulated_mem_file = nullptr, unsigned tx_stream_rx_flush_ms = 0);
	~hardware();

	int run_request(server_action &sa, tx_stream_ingress *tx_stream = nullptr);
	bool tx_stream_enabled() const { return _tx_stream_enabled; }
	tx_stream_clock &tx_stream_time() { return *_tx_stream_clock; }
	bool fpga_idle();

	/// @brief Set up shared memory, control registers etc; these
	/// aspects are not client-configurable. If compiled on x86,
	/// just mimics the shared memory.
	void init_mem(const char *emulated_mem_file = nullptr);

	/// @brief Halt the FSM, interrupting any ongoing sequence and/or readout in progress.
	///
	/// The FSM looks at the stop request only when a WAIT or a
	/// trigger wait ends, so this can take as long as the longest
	/// WAIT (2^24 clock cycles, 137 ms at 122.88 MHz). The request
	/// stays asserted until the FSM has stopped. A program with no
	/// WAIT, TRIG or FINISH anywhere in the instruction memory never
	/// looks at the request; it is ended by overwriting the
	/// instruction memory with FINISH (reported as a warning).
	///
	/// If the FSM still does not stop, or the control register does
	/// not read back the request, the stop request is left asserted,
	/// so that the program cannot get past its next WAIT, and
	/// nothing else is touched: the FPGA accepts direct output
	/// writes only when the FSM is idle, so the outputs stay as the
	/// program left them. A later halt() tries again.
	///
	/// If @p sa is non-null, a failed halt is reported to the client
	/// as an error and a forced one as a warning.
	///
	/// @return true if the FSM is idle; false if it could not be stopped.
	bool halt(bool discard_pending_rx = true, server_action *sa = nullptr);

	/// @brief Halt and reset all outputs to default values, even
	/// if the cores are currently running. Activated when an
	/// emergency stop command arrives. Zeroes the TX outputs, clears
	/// the gates, trigger output and LEDs, and parks the gradient
	/// DACs. If the FSM cannot be halted, none of this is possible
	/// (see halt()). If @p sa is non-null, a failed halt and any
	/// diagnostics raised while zeroing the gradient DACs (e.g. a
	/// GPA serialiser that fails to go idle within
	/// ``_gpa_idle_tries_limit`` polls) are surfaced to the client
	/// via ``server_action::add_error`` and
	/// ``server_action::add_warning`` in addition to being logged
	/// on stderr.
	///
	/// @return what halt() returned: true if the FSM is idle.
	bool halt_and_reset(server_action *sa = nullptr);
private:
	const bool _tx_stream_enabled;
	tx_stream_wall_clock _wall_clock;
	tx_stream_clock *const _tx_stream_clock;
	const unsigned _tx_stream_rx_flush_ms;
	void park_tx_stream(server_action &sa);

	enum class fsm_stop {
		stopped,
		running,
		timed_out
	};

	/// @brief Poll the FSM state after a stop request.
	///
	/// @return ``stopped`` once the FSM is in HALT or IDLE;
	/// ``running`` if it is still executing instructions after the
	/// time it takes to execute the whole instruction memory, which
	/// means that the memory holds nothing to stop at; ``timed_out``
	/// if it is still not stopped after the longest WAIT.
	fsm_stop wait_fsm_stop();

	/// @brief Wait for a gradient serialiser transfer that a
	/// preceding bus write may have started, and for it to finish.
	///
	/// @return true once both serialisers are idle, false if one
	/// stayed busy for ``_gpa_idle_tries_limit`` polls.
	bool wait_gpa_idle();

	/// @brief Park the gradient DACs with direct writes; the FSM
	/// must be idle. Waits for the serialiser to finish what it is
	/// sending, writes @p grad_ctrl to the gradient control buffer
	/// unless it is ``gpa_ctrl_keep``, sends the @p count @p words
	/// in order with write_gpa_word_direct(), and then clears the
	/// gradient control buffer if it wrote it.
	///
	/// @return the number of serialiser waits that timed out.
	unsigned park_gradients(const uint32_t *words, size_t count, uint32_t grad_ctrl);

	/// @brief Pre-computed 32-bit direct-write words that drive
	/// every gradient DAC channel to its zero-current code. The
	/// client must register these via the set_gpa_zero_words RPC
	/// after configuring the gradient board, because the encoding
	/// (DAC midpoint, channel/broadcast bits, board-specific
	/// framing) is only known to the client-side grad_board
	/// implementation. Empty until the client populates it; in
	/// that case halt_and_reset() cannot safely zero the DACs and
	/// will log a warning.
	///
	/// Lifetime is **process-lifetime, not per-connection**: the
	/// vector lives on the singleton ``hardware`` instance and
	/// persists across client disconnects/reconnects for as long
	/// as the marcos_server process is alive. This is why most
	/// Monarch ``Experiment`` invocations can rely on an earlier
	/// ``InitGpas`` (or any prior ``Experiment(init_gpa=True)``)
	/// having registered the words; subsequent experiments that
	/// pass ``init_gpa=False`` inherit the same vector. The words
	/// are only lost when the server process exits, the FPGA is
	/// re-flashed, or a new ``set_gpa_zero_words`` RPC clears and
	/// rewrites the vector (e.g. when switching gradient boards).
	std::vector<uint32_t> _gpa_zero_words;

	/// @brief Issue a single 32-bit gradient-serialiser word as a
	/// direct write, bypassing marga timing. Writes the MSB half
	/// to buffer 2 (GRAD_MSB) first, then the LSB half to buffer
	/// 1 (GRAD_LSB); the LSB write always strobes the SPI
	/// serialiser (see marcos_client/grad_board.py OCRA1.init_hw)
	/// so the ordering is load-bearing. The MSB write strobes it
	/// too while bit 9 of the gradient control buffer is set, as
	/// every compiled sequence leaves it. After each of the two
	/// writes, waits with wait_gpa_idle() for the serialiser to
	/// finish, so that no write reaches a busy serialiser.
	///
	/// @return true if the serialiser went idle within the poll
	/// limit both times, false on timeout (the caller is
	/// responsible for reporting the failure). After a timeout on
	/// the MSB write the LSB is not written.
	bool write_gpa_word_direct(uint32_t word);

	// Config variables
	unsigned _read_tries_limit = 1000; // retry attempts for each data sample
	// Status reads to wait for a gradient serialiser to show busy after a
	// bus write that may strobe it. The strobe takes 7 clock cycles from
	// the write to raise the GPA-FHDO busy flag (9 for the OCRA1) and the
	// flag 2 more to reach the status register, while one read can take
	// as little as 2 (4 in the simulator): 6 reads would do.
	unsigned _gpa_busy_tries_limit = 12;
	// Status reads to wait for the gradient serialisers to become idle.
	// The longest transfer, a 32-bit GPA-FHDO ADC word at the slowest SPI
	// clock, keeps busy up for 34 * 64 + 2 = 2178 clock cycles; 2048 reads
	// take at least 4096 cycles on any bus (268 us at the 131 ns per read
	// of the board).
	unsigned _gpa_idle_tries_limit = 2048;
	// Reads of the buffer-empty register to wait for the output buffers to
	// drain after a halt: 4 entries of at most 127 cycles' delay each.
	unsigned _buf_empty_tries_limit = 1000;
	// Further reads to let the last entry of each buffer reach its output:
	// at most 127 cycles, and a read takes 2 or more.
	unsigned _buf_settle_reads = 80;
	unsigned _min_rx_reads_per_loop = 16;
	unsigned _max_rx_reads_per_loop = 1024;

	// Peripheral register addresses in PL
	volatile uint32_t *_slcr, *_mar_base, *_ctrl, *_direct, *_exec, *_status,
	        *_status_latch, *_buf_err, *_buf_full, *_buf_empty, *_rx_locs,
	        *_rx0_i_data, *_rx1_i_data, *_rx0_q_data, *_rx1_q_data;

	volatile char *_mar_mem;

	/// @brief Write

	/// @brief Read out RX FIFOs into vectors. Reads out either
	/// all the data available (default), or just the number of
	/// reads specified by max_reads. Doesn't strictly respect
	/// max_reads, only within ~4 reads. Returns the amount of 32b
	/// data in the most-filled FIFO, *before* reading began.
	unsigned read_rx(std::vector<uint32_t> &rx0_i, std::vector<uint32_t> &rx0_q,
	                 std::vector<uint32_t> &rx1_i, std::vector<uint32_t> &rx1_q,
	                 const unsigned max_reads = 100000);

	/// @brief Discard all samples currently in the RX FIFOs.
	/// The RX chain must already be stopped (e.g. via halt()).
	void discard_rx();

	/// @brief Writes ordered RX chunks and TXS2 credit updates to the client socket.
	static void rx_stream_thread(int fd,
	                             std::queue<rx_chunk *> &send_queue,
	                             std::queue<rx_chunk *> &free_pool,
	                             std::mutex &mtx,
	                             std::condition_variable &cv,
	                             std::atomic<bool> &done,
	                             std::atomic<mpack_error_t> &error,
	                             tx_stream_ingress *ring,
	                             std::uint32_t &pending_credit);

	// methods to support simulation; most efficient to inline them
	inline void wr32(volatile uint32_t *addr, uint32_t data);
	inline uint32_t rd32(volatile uint32_t *addr);
	volatile void *hw_memcpy(volatile void *s1, const void *s2, size_t n);
	size_t hw_mpack_node_copy_data(mpack_node_t node, volatile char *buffer, size_t bufsize);
};

#endif
