#pragma once

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <poll.h>
#include <stdexcept>
#include <sys/socket.h>

#include "iface.hpp"
#include "tx_stream_clock.hpp"

#ifndef MARCOS_TX_STREAM_RING_WORDS
#define MARCOS_TX_STREAM_RING_WORDS (1024 * 1024)
#endif

// TXS1 and TXS2 use network-order frame headers and little-endian Marga words.
// The experimental digital transport does not qualify gradient, RF, or
// coil-current limits for a scanner.
class tx_stream_ingress {
public:
    static constexpr std::size_t max_words = 16 * 1024 * 1024;
    static constexpr std::size_t max_ring_program_words = 64 * 1024 * 1024;
    static constexpr std::size_t ring_buffer_words = MARCOS_TX_STREAM_RING_WORDS;
    static_assert(ring_buffer_words >= 2 && ring_buffer_words <= max_ring_program_words);
    static constexpr std::size_t max_frame_words = 16384;
    static constexpr std::size_t max_prefill_words = 65531;
    static constexpr std::uint64_t min_start_ticks = 6250000;
    static constexpr std::uint32_t finish = 0x01000000;
    static constexpr std::array<std::uint32_t, 4> park_words{
        0x00088000, 0x00098000, 0x000a8000, 0x000b8000
    };

    // The host-activity lease is measured on stream_clock.host_ns(). The handshake
    // and drain time-outs are waits on the socket and stay on the monotonic clock.
    tx_stream_ingress(int socket, tx_stream_clock &stream_clock) : fd(socket), stream_clock(stream_clock) {}

    void admit() {
        std::array<char, 44> begin{};
        read_exact(begin.data(), begin.size());
        ring = !std::memcmp(begin.data(), "TXS2", 4);
        if (!ring && std::memcmp(begin.data(), "TXS1", 4))
            throw std::runtime_error("Invalid TX streaming run header");
        std::memcpy(run_id.data(), begin.data() + 4, run_id.size());
        capacity = decode(begin.data() + 20);
        admission = decode(begin.data() + 24);
        const auto program_limit = ring ? max_ring_program_words : max_words;
        const auto startup_limit = ring ? std::min(capacity, ring_buffer_words) : capacity;
        if (capacity < 2 || capacity > program_limit || admission < 2 || admission > startup_limit)
            throw std::runtime_error("Invalid TX streaming capacity or startup word count");
        for (std::size_t axis = 0; axis < park_words.size(); ++axis)
            if (decode(begin.data() + 28 + 4 * axis) != park_words[axis])
                throw std::runtime_error("TX streaming park words do not match the GPA-FHDO configuration");
        const auto storage_words = ring ? ring_buffer_words : capacity;
        words.reset(new char[storage_words * 4]);
        // Both boundary ticks stay accessible even when every instruction slot is occupied.
        ticks.reset(new std::uint64_t[storage_words + 1]);
        ticks[0] = 0;
        if (ring) advertise_credit(initial_credit());
        const auto began = clock::now();
        last_frame = stream_clock.host_ns();
        while (staged < admission && !failure) {
            wait_input(began);
            poll_frame();
        }
        if (failure) throw std::runtime_error(failure);
        if ((!is_final || staged > max_prefill_words) && timeline(prefill_words()) < min_start_ticks)
            throw std::runtime_error("TX streaming startup prefix has insufficient verified execution time");
    }

    void ready() {
        std::array<char, 44> reply{};
        std::memcpy(reply.data(), "RDYG", 4);
        std::memcpy(reply.data() + 4, run_id.data(), run_id.size());
        encode(reply.data() + 20, static_cast<std::uint32_t>(staged));
        encode_ticks(reply.data() + 24, timeline(staged));
        if (ring) {
            encode_ticks(reply.data() + 32, timeline(prefill_words()));
            encode(reply.data() + 40, initial_credit());
        }
        send_exact(fd, reply.data(), ring ? reply.size() : 32);
        std::array<char, 20> start{};
        read_exact(start.data(), 4);
        if (!std::memcmp(start.data(), "CANC", 4)) {
            read_exact(start.data() + 4, 8);
            if (!decode(start.data() + 4) && !decode(start.data() + 8))
                throw std::runtime_error("TX streaming Cancel received while Ready");
        }
        if (std::memcmp(start.data(), "STRT", 4))
            throw std::runtime_error("TX streaming requires a matching explicit Start");
        read_exact(start.data() + 4, run_id.size());
        if (std::memcmp(start.data() + 4, run_id.data(), run_id.size()))
            throw std::runtime_error("TX streaming Start token did not match Ready");
        starting = false;
        last_frame = stream_clock.host_ns();
    }

    const char *data() const { return words.get(); }
    std::size_t total() const { return (is_final ? staged : capacity) * 4; }
    std::size_t available() const { return staged * 4; }
    std::size_t prefill_words() const { return std::min(staged, max_prefill_words); }
    bool finalized() const { return is_final; }
    const char *error() const { return failure; }
    bool uses_ring() const { return ring; }
    const auto &token() const { return run_id; }
    std::size_t peak_buffered_words() const { return peak_buffered; }
    std::size_t sent_credit_updates() const { return credit_updates; }
    void record_credit_update() { ++credit_updates; }

    std::uint32_t initial_credit() const {
        return static_cast<std::uint32_t>(std::min(capacity, ring_buffer_words));
    }

    std::uint32_t reclaim(std::size_t first_needed) {
        reclaimed = std::max(reclaimed, first_needed);
        return static_cast<std::uint32_t>(std::min(capacity, reclaimed + ring_buffer_words));
    }

    // Publish before sending so a frame arriving immediately on receipt can use the grant.
    void advertise_credit(std::uint32_t limit) { advertised_credit.store(limit); }
    std::uint32_t word(std::size_t ordinal) const {
        const auto *p = reinterpret_cast<const unsigned char *>(words.get()) + word_slot(ordinal) * 4;
        return std::uint32_t(p[0]) | std::uint32_t(p[1]) << 8 |
               std::uint32_t(p[2]) << 16 | std::uint32_t(p[3]) << 24;
    }
    std::uint64_t timeline(std::size_t ordinal) const { return ticks[tick_slot(ordinal)]; }

    // At most one bounded recv plus validation per parsed payload. A partial
    // frame advances neither the staged frontier nor the liveness lease.
    void poll_frame() {
        if (failure) return;
        if (stream_clock.host_ns() - last_frame >= std::uint64_t(std::chrono::nanoseconds(lease).count())) {
            failure = "TX streaming host activity timed out";
            return;
        }
        if (header_used != header.size()) {
            read_some(header.data(), header.size(), header_used);
            if (header_used != header.size() || failure) return;
            const auto next = decode(header.data() + 4);
            const auto count = decode(header.data() + 8);
            const auto limit = starting ? admission : capacity;
            const auto ring_limit = ring ? std::min(static_cast<std::size_t>(advertised_credit.load()),
                                                    reclaimed + ring_buffer_words) : 0;
            if (!std::memcmp(header.data(), "PING", 4) && !next && !count) {
                complete_frame();
                return;
            }
            if (!std::memcmp(header.data(), "CANC", 4) && !next && !count) {
                failure = "TX streaming Cancel received";
                return;
            }
            if (!std::memcmp(header.data(), "FINL", 4) && !count && !is_final &&
                next == staged && staged != 0 && staged < limit &&
                (!starting || staged + 1 == admission)) {
                if (ring && staged >= ring_limit) {
                    failure = "TX streaming FINISH exceeds advertised credit";
                    return;
                }
                char *const p = words.get() + word_slot(staged) * 4;
                std::memcpy(p, "\0\0\0\1", 4);
                ticks[tick_slot(staged + 1)] = timeline(staged) + 1;
                ++staged;
                record_occupancy();
                is_final = true;
                complete_frame();
                return;
            }
            if (std::memcmp(header.data(), "DATA", 4) || is_final || next != staged ||
                !count || count > max_frame_words || count > limit - staged ||
                count >= capacity - staged) {
                failure = "TX streaming frame is invalid or outside the contiguous run capacity";
                return;
            }
            if (ring && (staged >= ring_limit || count > ring_limit - staged)) {
                failure = "TX streaming DATA exceeds advertised credit";
                return;
            }
            frame_words = count;
        }
        if (ring) {
            const auto ring_bytes = ring_buffer_words * 4;
            const auto offset = (word_slot(staged) * 4 + payload_used) % ring_bytes;
            std::size_t received = 0;
            read_some(words.get() + offset, std::min(ring_bytes - offset, frame_words * 4 - payload_used), received);
            payload_used += received;
        } else {
            read_some(words.get() + staged * 4, frame_words * 4, payload_used);
        }
        if (payload_used != frame_words * 4 || failure) return;
        for (std::size_t index = staged; index < staged + frame_words; ++index) {
            const auto instruction = word(index);
            if (!valid(instruction)) {
                failure = "TX streaming program contains an unsupported instruction or output";
                return;
            }
            const auto elapsed = instruction >> 24 == 2 ? (instruction & 0xFFFFFF) + 3 : 1;
            ticks[tick_slot(index + 1)] = timeline(index) + elapsed;
        }
        staged += frame_words;
        record_occupancy();
        complete_frame();
    }

    static void send_error(int fd, const char *message) {
        std::array<char, 8> header{'E', 'R', 'R', 'G'};
        auto size = std::strlen(message);
        encode(header.data() + 4, static_cast<std::uint32_t>(size));
        send_exact(fd, header.data(), header.size());
        send_exact(fd, message, size);
    }

    static void finish_exchange(int fd) noexcept {
        // Closing with pending input can replace a sent terminal result with
        // a TCP reset. End the response first, then drain a bounded amount
        // of remaining input without handing it to the acquisition.
        if (shutdown(fd, SHUT_WR) != 0) return;
        const auto end = clock::now() + std::chrono::milliseconds(100);
        auto remaining = std::size_t(1024 * 1024);
        std::array<char, 16384> discarded{};
        while (remaining && clock::now() < end) {
            const auto n = recv(fd, discarded.data(), std::min(discarded.size(), remaining), MSG_DONTWAIT);
            if (n > 0) remaining -= std::size_t(n);
            else if (!n) return;
            else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                pollfd input{fd, POLLIN, 0};
                (void)poll(&input, 1, 5);
            } else if (errno != EINTR) return;
        }
    }

private:
    using clock = std::chrono::steady_clock;
    static constexpr auto lease = std::chrono::seconds(3);
    static constexpr auto handshake_time = std::chrono::seconds(10);
    int fd;
    tx_stream_clock &stream_clock;
    std::array<char, 16> run_id{};
    std::array<char, 12> header{};
    std::unique_ptr<char[]> words;
    std::unique_ptr<std::uint64_t[]> ticks;
    std::atomic<std::uint32_t> advertised_credit{0};
    std::size_t reclaimed = 0, peak_buffered = 0, credit_updates = 0;
    std::size_t capacity = 0, admission = 0, staged = 0, frame_words = 0;
    std::size_t header_used = 0, payload_used = 0;
    const char *failure = nullptr;
    bool is_final = false, starting = true, ring = false;
    std::uint64_t last_frame = 0; // stream_clock.host_ns() at the last complete frame

    void record_occupancy() {
        if (ring) peak_buffered = std::max(peak_buffered, staged - reclaimed);
    }

    std::size_t word_slot(std::size_t ordinal) const {
        return ring ? ordinal % ring_buffer_words : ordinal;
    }

    std::size_t tick_slot(std::size_t ordinal) const {
        return ring ? ordinal % (ring_buffer_words + 1) : ordinal;
    }

    static bool valid(std::uint32_t word) {
        if (!(word >> 31)) return !word || word >> 24 == 2;
        const auto buffer = (word >> 24) & 0x7F;
        if (buffer > 16) return false;
        if (buffer) return true;
        const auto control = word & 0xFFFF;
        // Disable is permitted. OCRA1 and invalid GPA-FHDO dividers are not.
        return !(control & ~0x03FEu) &&
               (!(control & 2) || ((control >> 2) & 0x3F) >= 2);
    }

    static std::uint32_t decode(const char *p) {
        std::uint32_t value;
        std::memcpy(&value, p, sizeof value);
        return ntohl(value);
    }

    static void encode(char *p, std::uint32_t value) {
        value = htonl(value);
        std::memcpy(p, &value, sizeof value);
    }

    static void encode_ticks(char *p, std::uint64_t value) {
        encode(p, static_cast<std::uint32_t>(value >> 32));
        encode(p + 4, static_cast<std::uint32_t>(value));
    }

    void complete_frame() {
        header_used = payload_used = 0;
        last_frame = stream_clock.host_ns();
    }

    void wait_input(clock::time_point begin) const {
        auto time_left = std::chrono::duration_cast<std::chrono::milliseconds>(
            begin + handshake_time - clock::now()).count();
        while (time_left > 0) {
            pollfd input{fd, POLLIN, 0};
            const auto n = poll(&input, 1, static_cast<int>(time_left));
            if (n > 0) return;
            if (n >= 0 || errno != EINTR) break;
            time_left = std::chrono::duration_cast<std::chrono::milliseconds>(
                begin + handshake_time - clock::now()).count();
        }
        throw std::runtime_error("TX streaming setup did not receive data before its timeout");
    }

    void read_exact(char *buffer, std::size_t count) {
        std::size_t used = 0;
        const auto begin = clock::now();
        while (used < count && !failure) {
            wait_input(begin);
            read_some(buffer, count, used);
        }
        if (failure) throw std::runtime_error(failure);
    }

    void read_some(char *buffer, std::size_t count, std::size_t &used) {
        const auto n = recv(fd, buffer + used, std::min<std::size_t>(count - used, 16384), MSG_DONTWAIT);
        if (n > 0) used += std::size_t(n);
        else if (!n) failure = "TX streaming connection closed";
        else if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) failure = "TX streaming input failed";
    }

    static void send_exact(int fd, const char *buffer, std::size_t count) {
        std::size_t sent = 0;
        while (sent < count) {
            const auto n = send(fd, buffer + sent, count - sent, MSG_NOSIGNAL);
            if (n > 0) sent += std::size_t(n);
            else if (n >= 0 || errno != EINTR)
                throw std::runtime_error("TX streaming output failed");
        }
    }
};

// Conservative bound from the committed prefix, independent of how much
// validated input is waiting in ARM RAM. Once armed, the sentinel remains
// the hardware fallback if the server misses its polling budget.
// All times are tx_stream_clock::fpga_ns() values.
class tx_stream_refill_deadline {
public:
    explicit tx_stream_refill_deadline(const tx_stream_ingress *input) : input(input) {}

    void arm(std::uint64_t now) { anchor_ns = now; }

    void observe(std::uint64_t sample, std::size_t pc) {
        const auto upper_pc = pc + 9; // Maximum pipeline/WAIT backtrack guard.
        if (upper_pc >= anchor_word) {
            anchor_ns = sample;
            anchor_word = upper_pc;
        }
    }

    std::size_t first_needed(std::size_t committed) const {
        return std::min(anchor_word, committed);
    }

    bool expired(std::uint64_t now, std::size_t committed) {
        if (input->finalized() && committed == input->available() / 4) return false;
        constexpr std::uint64_t reserve = 1600008; // Existing refill bench budget in ns.
        if (anchor_word < committed) {
            const auto ticks = input->timeline(committed) - input->timeline(anchor_word);
            deadline_ns = std::max(deadline_ns, anchor_ns + 8 * ticks);
        }
        return deadline_ns <= now + reserve;
    }

private:
    const tx_stream_ingress *input;
    std::size_t anchor_word = 0;
    std::uint64_t anchor_ns = 0, deadline_ns = 0;
};
