#ifndef MARGA_MODEL_HPP
#define MARGA_MODEL_HPP

#include "verilated.h"
#include <string>
class Vmarga_model;
struct marga_csv;
static const unsigned CSV_VERSION_MAJOR = 0, CSV_VERSION_MINOR = 2;

class marga_model {
public:
	/// Default simulated-time limit, in clock cycles (0.81 s at 122.88 MHz).
	static constexpr vluint64_t DEFAULT_MAX_CYCLES = 100000000;

	vluint64_t MAX_SIM_TIME; // in units of main_time: 10 per clock cycle; 0 for no limit
	Vmarga_model *vmm;
	VerilatedFstC *tfp;
	marga_csv *csv;
	bool _fst_output = false, _csv_output = false;

	/// @param max_cycles simulated-time limit in clock cycles; 0 for no limit
	marga_model(int argc, char *argv[], vluint64_t max_cycles = DEFAULT_MAX_CYCLES);
	~marga_model();

	// If system's finished, return -1; otherwise 0
	int tick();

	/// Clock cycles simulated so far
	vluint64_t cycles() const;

	/// Let the model run on by itself, once: inside the first bus
	/// access at or after clock cycle @p at, @p cycles further clock
	/// cycles pass before the access is carried out. To the FPGA this
	/// is a server that stays off the bus for that long. Otherwise the
	/// model advances only inside bus accesses, and a server that
	/// stalls costs no simulated time.
	void stall(vluint64_t at, vluint64_t cycles) {
		_stall_at = at;
		_stall_cycles = cycles;
	}

	/// Null while the model can advance. Once the simulated-time
	/// limit has stopped it: the reason, for the reply to the
	/// client. From then on rd32() returns 0 and wr32() does nothing.
	const char *failure() const { return _failure.empty() ? nullptr : _failure.c_str(); }

	// Reads and writes must be relative to marga's memory space
	// (i.e. slave reg 0 has address 0x0, slave reg 1 has address
	// 0x4, etc
	uint32_t rd32(uint32_t mar_addr);
	void wr32(uint32_t mar_addr, uint32_t data);
private:
	std::string _failure;
	vluint64_t _stall_at = 0, _stall_cycles = 0;
	void run_stall();
};

#endif
