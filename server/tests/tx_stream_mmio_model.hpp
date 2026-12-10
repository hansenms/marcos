#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <limits>
#include <stdexcept>

// Event-level Marga MMIO model for the TX streaming wire regression. The model
// checks BRAM word order and synthesizes I/Q data. It does not model hardware
// safety, amplifier response, or real-time scheduling.
class marga_model {
public:
    static constexpr std::size_t ring = 65536;
    static constexpr std::uint64_t never = std::numeric_limits<std::uint64_t>::max();
    std::uint64_t ticks = 0;

    void accelerate(bool omit_samples) {
        fast_clock = true;
        skip_samples = omit_samples;
    }

    void begin(const void *program, std::size_t count, bool streamed) {
        require(idle() && samples.empty(), "New program armed with the previous run active");
        arrived_final = true;
        legacy_program = static_cast<const char *>(program);
        expected.clear();
        expected_first = 0;
        expected_end = count;
        digest = 14695981039346656037ull;
        streaming = streamed;
        initial_fill = streamed ? ring : 0;
        for (auto &cell : memory) cell = {};
        decoded = committed = windows = emitted = 0;
        stop = false;
        rx_events.clear();
        rx_value = 0;
        issue = next_sample = never;
        sample_ticks = 512;
    }

    void begin_general() {
        begin(nullptr, 0, true);
        arrived_final = false;
    }

    template <class ReadWord>
    void append_general(ReadWord read_word, std::size_t count, bool final) {
        require(count >= expected_end, "General simulated instructions regressed");
        // Snapshot new ingress words before the production refill may reclaim
        // their ARM slots. Keep only the unconsumed portion in this test oracle.
        for (; expected_end < count; ++expected_end) {
            expected.push_back(read_word(expected_end));
        }
        arrived_final = final;
    }

    bool idle() const { return state == 0 && control == 0; }

    // This model has no simulated-time limit (see marga_model::failure in marga/src).
    const char *failure() const { return nullptr; }

    void step() {
        // The accelerated fixture can skip a WAIT when
        // BRAM has ample data to execute the next instruction. Near an input
        // frontier retain the normal paced loop to let the sender progress.
        const auto stop_at = fast_clock && committed >= decoded + 128 ? issue : ticks + 8192;
        if (state) advance(std::min({stop_at, issue, next_sample, next_rx_effect()}));
    }

    std::uint32_t rd32(std::uint32_t address) {
        // Polling for a requested Stop can jump to the end of the current
        // WAIT in virtual time while retaining the same halt tick.
        advance(address == 0x10 && stop && issue != never ? std::max(ticks + 4, issue) : ticks + 4);
        switch (address) {
        case 0x00: return control;
        case 0x10: return (state << 24) | (state ? decoded % ring : 0);
        case 0x24: return (1u << 24) - 1;
        case 0x28: return samples.size();
        case 0x2c: {
            const auto value = samples.front();
            samples.pop_front();
            return value;
        }
        case 0x34: return 0u - samples.front();
        default: return 0;
        }
    }

    void wr32(std::uint32_t address, std::uint32_t data) {
        advance(ticks + 4);
        if (address >= 0x40000 && address < 0x80000) {
            write_word((address - 0x40000) / 4, data);
        } else if (address == 0x00) {
            control = data;
            if (state == 0 && data == 1) {
                start = ticks;
                state = 1;
                issue = ticks + 2;
            } else if (state && data & 2) {
                stop = true;
            } else if (state == 8 && data == 0) {
                state = 0;
            }
        } else if (address == 0x08 && state == 0) {
            const auto buffer = (data >> 24) & 31;
            if (buffer == 16) apply_rx(data & 0xFFFF);
            if (buffer == 2) gradient_msb = data & 0xFFFF;
            if (buffer == 1) std::fprintf(stderr, "SIM_GPA_ZERO %08x\n", (gradient_msb << 16) | (data & 0xFFFF));
        }
    }

private:
    struct slot { std::size_t ordinal = never; std::uint32_t word = 0; };
    struct rx_effect { std::uint64_t tick; std::uint32_t value; };
    static constexpr std::uint32_t finish = 0x01000000;
    std::array<slot, ring> memory{};
    const char *legacy_program = nullptr;
    std::deque<std::uint32_t> expected;
    std::size_t expected_first = 0, expected_end = 0;
    std::uint64_t digest = 0;
    std::deque<rx_effect> rx_events;
    std::deque<std::uint32_t> samples;
    std::size_t initial_fill = 0, committed = 0, decoded = 0, windows = 0, emitted = 0;
    unsigned control = 0, state = 0, rx_value = 0, sample_ticks = 512;
    std::uint32_t gradient_msb = 0;
    std::uint64_t start = 0, issue = never, next_sample = never;
    bool streaming = false, stop = false, arrived_final = true, fast_clock = false, skip_samples = false;

    std::uint32_t expected_word(std::size_t ordinal) const {
        require(ordinal >= expected_first && ordinal < expected_end, "Missing expected instruction");
        if (streaming) return expected[ordinal - expected_first];
        std::uint32_t value = 0;
        std::memcpy(&value, legacy_program + ordinal * sizeof(value), sizeof(value));
        return value;
    }

    static void require(bool good, const char *reason) {
        if (!good) throw std::runtime_error(reason);
    }

    void write_word(std::size_t index, std::uint32_t word) {
        if (initial_fill) {
            require(state == 0 && word == finish, "Incorrect initial stream FINISH fence");
            memory[index] = {never, finish};
            --initial_fill;
            return;
        }
        const auto ordinal = committed + ((index + ring - committed % ring) % ring);
        require(ordinal < ring || decoded >= ordinal - ring + 4, "Overwrite of a live BRAM slot");
        if (streaming && word == finish && (!arrived_final || ordinal + 1 < expected_end)) {
            require(ordinal <= expected_end, "Sentinel beyond the validated input");
            memory[index] = {never, finish};
            return;
        }
        require(ordinal < expected_end, "Write beyond the modeled program");
        require(word == expected_word(ordinal), "Incorrect BRAM write");
        memory[index] = {ordinal, word};
        while (committed < expected_end && memory[committed % ring].ordinal == committed) ++committed;
    }

    std::uint64_t next_rx_effect() const { return rx_events.empty() ? never : rx_events.front().tick; }

    void apply_rx(std::uint32_t value) {
        if ((value & 0x100) && !(rx_value & 0x100)) {
            ++windows;
            if (!skip_samples) next_sample = ticks;
        } else if (!(value & 0x100) && (rx_value & 0x100)) {
            next_sample = never;
        }
        rx_value = value;
    }

    void halt() {
        state = 8;
        issue = never;
        std::fprintf(stderr, "SIM_WORD_DIGEST %016llx\n", static_cast<unsigned long long>(digest));
        std::fprintf(stderr, "SIM_RUN %d %zu %zu %zu %zu %llu %d\n", int(streaming),
                     decoded, committed, windows, emitted,
                     static_cast<unsigned long long>(ticks - start), int(stop));
    }

    void decode() {
        if ((state == 1 || state == 3) && stop) return halt();
        const auto &cell = memory[decoded % ring];
        if (streaming && cell.ordinal == never && cell.word == finish) {
            stop = true;
            return halt();
        }
        require(decoded < expected_end && cell.ordinal == decoded && cell.word == expected_word(decoded),
                "Stale, uncommitted, or different instruction fetched");
        digest = (digest ^ cell.word) * 1099511628211ull;
        ++decoded;
        if (streaming) {
            expected.pop_front();
            ++expected_first;
        }
        if (cell.word >> 31) {
            const auto buffer = (cell.word >> 24) & 31;
            if (buffer == 3 && (cell.word & 0xFFFF))
                sample_ticks = cell.word & 0xFFFF;
            if (buffer == 16) {
                const auto earliest = rx_events.empty() ? ticks + 4 : std::max(ticks + 4, rx_events.back().tick + 1);
                rx_events.push_back({earliest + ((cell.word >> 16) & 127), cell.word & 0xFFFF});
            }
        } else if (cell.word >> 24 == 2) {
            state = 3;
            issue = ticks + (cell.word & 0xFFFFFF) + 3;
            return;
        } else if (cell.word == finish) {
            require(arrived_final && decoded == expected_end, "Early program FINISH");
            return halt();
        } else {
            require(cell.word == 0, "Unsupported modeled control instruction");
        }
        state = 2;
        issue = ticks + 1;
    }

    void advance(std::uint64_t target) {
        while (true) {
            const auto next = std::min({issue, next_sample, next_rx_effect()});
            if (next > target) break;
            ticks = next;
            if (next_rx_effect() == next) {
                apply_rx(rx_events.front().value);
                rx_events.pop_front();
            }
            if (next_sample == next) {
                require(samples.size() < 16384, "Modeled Rx FIFO full");
                samples.push_back(++emitted);
                next_sample = ticks + sample_ticks;
            }
            if (issue == next) decode();
        }
        ticks = target;
    }
};
