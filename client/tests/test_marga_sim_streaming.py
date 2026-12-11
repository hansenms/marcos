"""TX streaming (TXS1 and TXS2) against the RTL simulator, checked in the simulator's output log.

Needs the simulator built at marga/build/marga_sim and, for one test, a second one with a
small TX streaming staging ring at marga/build-small-ring/marga_sim;
``just test-marga-sim-streaming`` builds both and runs this file. Every test starts its own
private simulator with the TX streaming switch (see test_marga_sim.py) and drives it as an
application would: ``query_tx_stream`` on one connection, ``run_tx_stream`` on the next,
``Experiment`` and ``plan_incremental`` for a compiled sequence.

The reply of the server is half of each check. The other half is the output log of the
simulator, one row for every clock cycle in which an output of the FPGA model changed: it
is compared row by row, on the clock cycle, with what the instruction words say
(``programmed_rows``) or with a whole-upload ``run_seq`` of the same sequence. The log is
complete once the simulator has shut down, so each test reads it last.

Simulated time passes about 26 times slower than real time, and only while the server
accesses the bus. Three consequences for what these tests can show:

- Programs are short: ten million clock cycles or so at most.
- A moment inside a run is found through the receiver, not through the wall clock: the
  server sends a chunk for every 4096 pairs, which the model produces at a programmed rate.
  (With --tx-stream-rx-flush-ms it also sends what has waited that long: ReceiveFlushTests.)
- A server that stalls costs no simulated time: the FPGA model stands still with it. The
  FINISH sentinel behind the committed instructions therefore never acts by itself, the
  server always stops the FPGA first. The simulator's ``--stall-at`` and ``--stall-cycles``
  hold one bus access up while the model runs on; that is how a stalled server is made here.
"""

import re
from threading import Event
from time import monotonic
import unittest
import warnings

import numpy as np

import marcos_client.server_comms as sc
from marcos_client.experiment import Experiment
from marcos_client.incremental import plan_incremental
from marcos_client.marcos_config import GradBoard, MarcosConfig
from marcos_client.tx_stream import (
    TxStreamCancelled, TxStreamError, TxStreamIncomplete, TxStreamRejected, query_tx_stream, run_tx_stream,
)

from test_marga_sim import (
    FINISH, GRADIENTS, GRADIENT_ZERO, MARGA_SIM, TX_STREAMING, leds, output, pack, run_outside_server, set_gradients,
    simulator, ticks_of, wait,
)


# Columns of the output log (marga/src/marga_model.cpp, struct marga_csv). Column 0 is the clock
# cycle, 1 to 4 are tx0_i, tx0_q, tx1_i, tx1_q, 5 to 8 the GPA-FHDO DAC outputs x, y, z, z2, 9 to
# 12 those of the OCRA1, 13 and 14 the receiver rates, 15 to 20 the receiver controls (rate
# strobe, reset released, enabled; receiver 0 then 1 of each), 21 to 23 TX gate, RX gate and
# trigger output, 24 the LEDs.
FHDO = slice(5, 9)
RX0_ENABLED = 19
LEDS = 24

# What the server leaves behind when it stops a streamed run: TX, gates, LEDs and receiver
# controls at zero, the gradient DACs at their zero code. It does not touch the other columns.
PARKED = {**dict.fromkeys(range(1, 5), 0), **dict.fromkeys(range(5, 9), GRADIENT_ZERO),
          **dict.fromkeys(range(15, 25), 0)}

# Clock cycles from the write that strobes the GPA-FHDO serialiser to the new output of the DAC
# model, at the SPI clock divider of set_gradients(): 25 SPI clock periods of 11 cycles, and 2.
GRADIENT_LATENCY = 277

REFILL_ERROR = 'TX streaming missed the committed FPGA refill deadline'
SENTINEL_ERROR = 'TX streaming FPGA reached the pending-instruction FINISH sentinel'
CANCEL_ERROR = 'TX streaming Cancel received'
LEASE_ERROR = 'TX streaming host activity timed out'
WORD_ERROR = 'TX streaming program contains an unsupported instruction or output'
# The stock line of the server for a run that stops with part of its declared capacity not
# written to the FPGA: after a refusal, the words that never came.
NOT_COPIED = "didn't copy {} bytes before FSM halted"

# Receiver control (output buffer 16): rate strobe in bits 4 and 5, reset released in 6 and 7,
# enable in 8 and 9; receiver 0 in the lower bit of each pair.
RX_RELEASED, RX_STROBE, RX_ON = 0x0C0, 0x0F0, 0x3C0
RX_RATES_SET = (100, 200)  # clock cycles per I/Q pair, receiver 0 and 1


def gates(led=0, tx_gate=0, rx_gate=0, trigger=0):
    return output(15, led << 8 | trigger << 2 | rx_gate << 1 | tx_gate)


def receivers(rates=RX_RATES_SET):
    """Words that release both receivers from reset and strobe in their rates. The model
    takes a rate only after 20 cycles out of reset; without the strobe it stays at 600."""
    return [output(16, RX_RELEASED), wait(40), output(3, rates[0]), output(4, rates[1]),
            output(16, RX_STROBE), output(16, RX_RELEASED)]


def programmed_rows(words, before):
    """The rows that a program should add to the output log, from its instruction words alone.

    ``before`` is the row in force when the program starts. The clock cycle of the returned
    rows counts from the execution of the first word. The timing is that of marga.sv for a
    program that never queues two values in one output buffer: an instruction takes one
    clock cycle and a WAIT its count plus three; an output word shows ``delay`` cycles after
    its instruction; the TX outputs are registered once more; a GPA-FHDO frame reaches the
    DAC model GRADIENT_LATENCY cycles after the write that strobes the serialiser, which is
    the LSB write, or the MSB write too if bit 9 of the gradient control word is set.
    """
    changes = {}  # clock cycle: {column: value}
    gradient = {}  # clock cycle: {gradient buffer 0, 1 or 2: value}
    tick = 0
    for word in words:
        if word >> 31:
            buffer, delay, value = word >> 24 & 0x7F, word >> 16 & 0x7F, word & 0xFFFF
            cycle = tick + delay
            if buffer <= 2:
                gradient.setdefault(cycle, {})[buffer] = value
            elif buffer <= 4:
                changes.setdefault(cycle, {})[10 + buffer] = value
            elif buffer <= 8:
                changes.setdefault(cycle + 1, {})[buffer - 4] = value
            elif buffer == 15:
                changes.setdefault(cycle, {}).update({21: value & 1, 22: value >> 1 & 1, 23: value >> 2 & 1,
                                                      24: value >> 8})
            elif buffer == 16:
                changes.setdefault(cycle, {}).update({11 + bit: value >> bit & 1 for bit in range(4, 10)})
            elif buffer > 16:
                raise ValueError(f'No output buffer {buffer} in the log.')
            tick += 1
        elif word >> 24 == 2:
            tick += (word & 0xFFFFFF) + 3
        elif word == FINISH:
            break
        elif word:
            raise ValueError(f'Instruction {word:#010x} is outside this model.')
        else:
            tick += 1
    control = lsb = msb = 0
    idle_from = 0
    for cycle in sorted(gradient):
        written = gradient[cycle]
        control, lsb, msb = written.get(0, control), written.get(1, lsb), written.get(2, msb)
        if control & 2 and (1 in written or 2 in written and control >> 9 & 1):
            register = msb & 0xF  # DAC80504 registers 8 to 11 are the DACs of x, y, z, z2
            if cycle < idle_from or not 8 <= register <= 11:
                raise ValueError(f'Gradient word at tick {cycle} is outside this model.')
            idle_from = cycle + GRADIENT_LATENCY
            changes.setdefault(idle_from, {})[register - 3] = lsb
    rows, state = [], list(before)
    for cycle in sorted(changes):
        row = list(state)
        row[0] = cycle
        for column, value in changes[cycle].items():
            row[column] = value
        if row[1:] != state[1:]:
            rows.append(row)
            state = row
    return rows


def two_lap_program():
    """140,002 words for an instruction memory of 65,536: 2.14 laps, one LED change in every
    block of two words. The first lap holds the execution time that the server wants in the
    FPGA before it starts (194 clock cycles per block); the rest runs three times as dense
    (64 cycles per block). Returns the words, the length of the start-up prefix, which is
    larger than the memory, and the rest in pieces of a size unrelated to anything in the
    server."""
    slow, fast = [190] * 32_766, [60] * 37_234
    program = [word for block, ticks in enumerate(slow + fast) for word in (leds(block % 255 + 1), wait(ticks))]
    program += [leds(0), FINISH]
    startup, piece = 66_000, 5_000
    return program, startup, [pack(program[at:at + piece]) for at in range(startup, len(program), piece)]


@unittest.skipUnless(MARGA_SIM.exists(), f'{MARGA_SIM} is not built')
class StreamingTestCase(unittest.TestCase):
    """What the tests of this file share: one streamed run, and the checks of its outcome."""

    # A run that sets nothing but the LEDs: two rows in the log and nothing left to park.
    RECOVERY = [leds(0x5A), wait(1000), leds(0), FINISH]

    def stream(self, sim, startup, *, ring, connection=lambda sock: sock, **options):
        """One run as an application makes it: capabilities on a status connection, then the
        run on a connection of its own. ``connection`` may wrap that one to disturb it."""
        with sim.connect() as sock:
            capabilities = query_tx_stream(sock, prefer_ring=ring)
        self.assertEqual(capabilities.protocol, 'TXS2' if ring else 'TXS1')
        self.assertTrue(capabilities.idle)
        with sim.connect() as sock:
            return run_tx_stream(connection(sock), pack(startup), capabilities=capabilities, **options)

    def assert_completed(self, result):
        self.assertEqual(result.status.get('errors', []), [])
        self.assertEqual(result.client_errors, ())
        self.assertTrue(result.completed)

    def assert_failed(self, result, *errors):
        """The server ended the run with exactly these errors, and the client says so."""
        self.assertEqual(result.status.get('errors', []), list(errors))
        self.assertFalse(result.completed)

    def assert_idle(self, sim):
        """On a fresh connection: the FSM is idle, and nothing has set the latched gradient
        and output buffer errors since the server last read them, at the end of the run."""
        registers = sim.request({'regstatus': 0})[0]['regstatus']
        self.assertEqual(registers[0] >> 24, 0)
        self.assertEqual(registers[2:4], [0, 0])

    def assert_recovers(self, sim, *, ring):
        """The server is usable after a failed run: the status query says idle (stream()
        checks it), and the next run completes."""
        self.assert_completed(self.stream(sim, self.RECOVERY, ring=ring))

    def without_recovery(self, rows):
        """The output log without the two rows of the RECOVERY run at its end.

        Every row before them was written before the RECOVERY run began. A streamed run
        clears the outputs itself when it starts, after it has filled the instruction memory
        with FINISH (three clock cycles per word): an output that the stop of the run before
        had left on would change only then, right before the first row of RECOVERY."""
        (on, led_on), (off, led_off) = [(row[0], row[LEDS]) for row in rows[-2:]]
        self.assertEqual((led_on, led_off, off - on), (0x5A, 0, ticks_of(self.RECOVERY[:2])))
        self.assertEqual({column: rows[-1][column] for column in PARKED}, PARKED)
        self.assertLess(rows[-3][0], on - 3 * 65_536, 'an output was left for the next run to clear,'
                        ' or that run did not fill the instruction memory before it started')
        return rows[:-2]

    def assert_program_rows(self, rows, words, *, complete=True):
        """The log shows the program from its first output change on, row for row and on the
        programmed clock cycle; all of it, or with ``complete`` false as far as it got.

        Returns the index of the first row behind those of the program, the clock cycle in
        which its first instruction ran, and the rows the whole program would write."""
        programmed = programmed_rows(words, rows[0])
        self.assertGreater(len(rows), 1, 'no output changed')
        start = rows[1][0] - programmed[0][0]
        found = 0
        for row, (tick, *outputs) in zip(rows[1:], programmed):
            if row != [start + tick, *outputs]:
                break
            found += 1
        if complete and found < len(programmed):
            tick, *outputs = programmed[found]
            self.fail(f'row {found + 1} of the output log is {rows[found + 1:found + 2]},'
                      f' the program says {[start + tick, *outputs]}')
        return found + 1, start, programmed

    def assert_parked(self, rows, first, *, channels=(0, 1, 2, 3), after=None):
        """From row ``first`` on the log is the stop of the server and nothing else: every
        change takes an output to its parked value, the gradient channels in ``channels``
        (those that were away from the zero code) one complete frame each and in this
        order, and everything the server parks ends parked."""
        gradient_frames = []
        for before, row in zip(rows[first - 1:], rows[first:]):
            for column in range(1, len(row)):
                if row[column] != before[column]:
                    self.assertEqual(row[column], PARKED.get(column), f'column {column} of {row}')
                    if column in range(5, 9):
                        gradient_frames.append(column - 5)
        self.assertEqual(gradient_frames, list(channels))
        self.assertEqual({column: rows[-1][column] for column in PARKED}, PARKED)
        if after is not None:
            self.assertGreater(rows[first][0], after)


class CapabilityTests(StreamingTestCase):
    def test_advertised_with_the_switch(self):
        with simulator(TX_STREAMING) as sim:
            modes = sim.request({'resident_tx_modes': 0})[0]['resident_tx_modes']
            self.assertEqual((modes['version'], modes['general']['protocol'], modes['general_ring']['protocol']),
                             (1, 'TXS1', 'TXS2'))
            with sim.connect() as sock:
                txs1 = query_tx_stream(sock)
            with sim.connect() as sock:
                txs2 = query_tx_stream(sock, prefer_ring=True)
            self.assertEqual(sim.close(), 0)
        park_words = (0x00088000, 0x00098000, 0x000A8000, 0x000B8000)
        # The limits of docs/tx_streaming.md.
        self.assertEqual((txs1.protocol, txs1.max_words, txs1.max_frame_words, txs1.min_start_ticks, txs1.park_words,
                          txs1.idle, txs1.buffer_words, txs1.max_prefill_words),
                         ('TXS1', 16_777_216, 16_384, 6_250_000, park_words, True, None, None))
        self.assertEqual((txs2.protocol, txs2.max_words, txs2.max_frame_words, txs2.min_start_ticks, txs2.park_words,
                          txs2.idle, txs2.buffer_words, txs2.max_prefill_words),
                         ('TXS2', 67_108_864, 16_384, 6_250_000, park_words, True, 1_048_576, 65_531))

    def test_absent_without_the_switch(self):
        program = [leds(1), wait(100), leds(0), FINISH]
        with simulator() as sim:
            replies, status = sim.request({'resident_tx_modes': 0})
            self.assertNotIn('resident_tx_modes', replies)
            self.assertIn('not all client commands were understood', status['errors'])
            for ring in (False, True):
                with sim.connect() as sock, self.assertRaises(TxStreamError):
                    query_tx_stream(sock, prefer_ring=ring)
            # A client that does not ask first is not served either, and nothing runs.
            with sim.connect() as sock, self.assertRaises(TxStreamRejected):
                run_tx_stream(sock, pack(program), ready_timeout=2.0)
            self.assert_idle(sim)
            # Whole upload is what this server offers.
            replies, status = sim.request({'run_seq': pack(program)})
            self.assertNotIn('errors', status)
            self.assertEqual(sim.close(), 0)
            self.assertEqual([row[LEDS] for row in sim.output_rows()], [0, 1, 0])

    def test_busy_fpga_is_reported_and_refused(self):
        # A program started with the register commands sits in its WAIT: the model advances
        # only while the server accesses the bus.
        program = [leds(1), wait(300_000), leds(2), FINISH]
        with simulator(TX_STREAMING) as sim:
            sim.request({'mar_mem': pack(program)})
            sim.request({'ctrl': 1})
            for ring in (False, True):
                with sim.connect() as sock:
                    capabilities = query_tx_stream(sock, prefer_ring=ring)
                self.assertFalse(capabilities.idle)
                with sim.connect() as sock, self.assertRaisesRegex(TxStreamRejected, 'FPGA was busy'):
                    run_tx_stream(sock, pack(self.RECOVERY), capabilities=capabilities)
            # A client that does not ask first is refused by the server, before Ready.
            with sim.connect() as sock, self.assertRaisesRegex(TxStreamRejected, 'requires an idle FPGA'):
                run_tx_stream(sock, pack(self.RECOVERY))
            # None of this touched the program that was running.
            self.assertEqual(sim.request({'regstatus': 0})[0]['regstatus'][0] >> 24, 3)  # COUNTDOWN
            self.assertIs(sim.request({'halt_and_reset': 0})[0]['halt_and_reset'], True)
            self.assert_recovers(sim, ring=False)
            self.assertEqual(sim.close(), 0)
            self.assertEqual([row[LEDS] for row in sim.output_rows()], [0, 1, 0, 0x5A, 0])


class CompleteProgramTests(StreamingTestCase):
    # Every kind of output the log shows, on TX with a delay field too; the four gradient
    # channels are left away from zero, so that the park at the end shows on each.
    TX_CODES = (0x1234, 0x2345, 0x0042, 0x7FFF)
    WINDOW = 6400  # clock cycles with the receivers on: 64 pairs on receiver 0, 32 on receiver 1
    SHORT = [*receivers(), gates(led=1), gates(led=1, tx_gate=1, rx_gate=1, trigger=1),
             output(5, TX_CODES[0]), output(6, TX_CODES[1]), output(7, TX_CODES[2], delay=3), output(8, TX_CODES[3]),
             *set_gradients(), output(16, RX_ON), wait(WINDOW - 4), output(16, RX_RELEASED), 0, wait(5000),
             output(5, 0), output(6, 0), output(7, 0), output(8, 0), gates(), FINISH]

    def test_short_program(self):
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                chunks = []
                result = self.stream(sim, self.SHORT, ring=ring, expected_pairs=(64, 32),
                                     on_rx=lambda index, samples: chunks.append(samples))
                self.assert_completed(result)
                self.assertEqual(result.verified_pairs, (64, 32))
                self.assertEqual((result.ready.admitted_words, result.ready.programmed_ticks),
                                 (len(self.SHORT), ticks_of(self.SHORT)))
                # The receiver model copies the TX outputs of its channel into every pair.
                samples = {name: [value for chunk in chunks for value in chunk.get(name, [])]
                           for name in ('rx0_i', 'rx0_q', 'rx1_i', 'rx1_q')}
                i0, q0, i1, q1 = (code << 16 for code in self.TX_CODES)
                self.assertEqual(samples,
                                 {'rx0_i': [i0] * 64, 'rx0_q': [q0] * 64, 'rx1_i': [i1] * 32, 'rx1_q': [q1] * 32})
                self.assert_idle(sim)
                self.assertEqual(sim.close(), 0)
                rows = sim.output_rows()
                behind, _, programmed = self.assert_program_rows(rows, self.SHORT)
                self.assertEqual(len(programmed), 21)
                self.assertEqual(tuple(programmed[-1][FHDO]), GRADIENTS)
                self.assert_parked(rows, behind, after=rows[behind - 1][0])

    # marga_sim built with a staging ring of 131,072 words (just build-marga-sim-small-ring).
    SMALL_RING_SIM = MARGA_SIM.parents[1] / 'build-small-ring' / 'marga_sim'

    @unittest.skipUnless(SMALL_RING_SIM.exists(), f'{SMALL_RING_SIM} is not built')
    def test_program_of_more_than_two_staging_rings(self):
        # TXS2 keeps what the host has sent in a ring on the ARM and grants credit as the FPGA
        # frees it. 305,534 words go 2.3 times around a ring of 131,072 and 4.7 times around
        # the instruction memory. After the first lap of the memory the program runs at 8.5
        # clock cycles per word, the two no-operation words of each block included.
        slow, fast = [190] * 32_766, [28] * 60_000
        program = [word for block, ticks in enumerate(slow) for word in (leds(block % 255 + 1), wait(ticks))]
        program += [word for block, ticks in enumerate(fast) for word in (leds(block % 255 + 1), wait(ticks), 0, 0)]
        program += [leds(0), FINISH]
        startup, piece = 66_000, 5_000
        tail = [pack(program[at:at + piece]) for at in range(startup, len(program), piece)]
        with simulator(TX_STREAMING, binary=self.SMALL_RING_SIM) as sim:
            with sim.connect() as sock:
                ring_words = query_tx_stream(sock, prefer_ring=True).buffer_words
            self.assertEqual(ring_words, 131_072)
            self.assertGreater(len(program), 2 * ring_words)
            result = self.stream(sim, program[:startup], ring=True, tail=iter(tail), capacity_words=len(program),
                                 expected_pairs=(0, 0))
            self.assert_completed(result)
            # The ring was full, to within the piece that did not fit, and credit went out as
            # the FPGA emptied it.
            peak, credits = map(int, re.search(r'TXS2 ARM peak buffered words: (\d+), credit updates sent: (\d+)',
                                               ' '.join(result.status['infos'])).groups())
            self.assertGreater(peak, ring_words - piece)
            self.assertLessEqual(peak, ring_words)
            self.assertGreaterEqual(credits, (len(program) - ring_words) // 16_384)
            self.assert_idle(sim)
            self.assertEqual(sim.close(), 0)
            rows = sim.output_rows()
            behind, _, programmed = self.assert_program_rows(rows, program)
            self.assertEqual(len(programmed), 92_767)
            self.assertEqual(len(rows), behind)

    def test_program_of_more_than_two_laps_in_frames(self):
        program, startup, tail = two_lap_program()
        self.assertGreater(len(program), 2 * 65_536)
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                result = self.stream(sim, program[:startup], ring=ring, tail=iter(tail), capacity_words=len(program),
                                     expected_pairs=(0, 0))
                self.assert_completed(result)
                self.assertEqual(result.ready.admitted_words, startup)
                self.assert_idle(sim)
                self.assertEqual(sim.close(), 0)
                rows = sim.output_rows()
                behind, _, programmed = self.assert_program_rows(rows, program)
                self.assertEqual(len(programmed), 70_001)
                self.assertEqual(programmed[-1][0] - programmed[0][0], ticks_of(program[:-2]))
                # Nothing was left to park, and the server changed nothing.
                self.assertEqual(len(rows), behind)


def wait_ends(words):
    """For every WAIT of a program, the tick on which the instruction behind it runs."""
    ends, tick = [], 0
    for word in words:
        tick += (word & 0xFFFFFF) + 3 if word >> 24 == 2 else 1
        if word >> 24 == 2:
            ends.append(tick)
    return ends


class CompiledSequenceTests(StreamingTestCase):
    """A sequence dictionary through Experiment: whole upload against incremental streaming."""

    REPETITIONS, TR = 18, 4000.0  # repetition time in microseconds
    READOUT_PAIRS = 320  # 1000 us at 3.125 us per pair

    @classmethod
    def gradient_echo(cls, phase_encode=0.8):
        """A small spoiled gradient echo for Experiment.add_flodict(): times in microseconds,
        values in units of full scale. RF pulse with a phase that changes from repetition to
        repetition, slice selection and spoiler on z, phase encoding on y, read-out on x, a
        constant shim on z2, one receive window per repetition. A small TX level during the
        window stands in for the echo: the receiver model copies TX0 into its pairs, so each
        repetition returns pairs of its own."""
        count = np.arange(cls.REPETITIONS)
        start = 100 + cls.TR * count

        def at(*offsets):
            return np.sort(np.concatenate([start + offset for offset in offsets]))

        def values(*columns):
            return np.ravel(np.column_stack([np.broadcast_to(column, cls.REPETITIONS) for column in columns]))

        pulse = 0.8 * np.array([0.2, 0.6, 1.0, 0.6, 0.2])
        phase = np.exp(1j * np.deg2rad(117) * count * (count + 1) / 2)
        return {
            'tx_gate': (at(-30, 230), values(1, 0)),
            'tx0': (at(0, 40, 80, 120, 160, 200, 780, 1820),
                    values(*(amplitude * phase for amplitude in pulse), 0, 0.01 * (1 + count), 0)),
            'grad_vz': (at(-60, 260, 460, 1900, 2300), values(0.4, -0.4, 0, 0.7, 0)),
            'grad_vy': (at(300, 600), values(np.linspace(-phase_encode, phase_encode, cls.REPETITIONS), 0)),
            'grad_vx': (at(340, 700, 1860), values(-0.6, 0.6, 0)),
            'grad_vz2': (np.array([20.0]), np.array([0.1])),
            'rx0_en': (at(800, 1800), values(1, 0)),
        }

    def experiment(self, sim, sock, **sequence):
        config = MarcosConfig(ip_address=sim.address, port=sim.port, grad_board=GradBoard.GPA_FHDO)
        experiment = Experiment(config, rx_t=3.125, prev_socket=sock, print_infos=False)
        experiment.add_flodict(self.gradient_echo(**sequence))
        return experiment

    def stream_experiment(self, sim, *, ring, on_rx=None, **sequence):
        """Compile in pieces and stream: the pieces that hold the execution time the server
        wants before Start go up first, the others are encoded while the program runs."""
        with sim.connect() as sock:  # an Experiment wants a connection, though compiling uses none
            prepared = self.experiment(sim, sock, **sequence).prepare_compiler_inputs()
        plan = plan_incremental(prepared.channels, prepared.grad_board, prepared.initial_bufs, prepared.latencies,
                                target_piece_updates=64)
        with sim.connect() as sock:
            capabilities = query_tx_stream(sock, prefer_ring=ring)
        first = next(count for count in range(1, plan.piece_count)
                     if plan.piece_end_ticks[count - 1] >= capabilities.min_start_ticks)
        self.assertGreaterEqual(plan.piece_count - first, 2)
        pieces = plan.iter_bytes()
        startup = b''.join(next(pieces) for _ in range(first))
        with sim.connect() as sock:
            result = run_tx_stream(sock, startup, tail=pieces, capacity_words=plan.maximum_words,
                                   capabilities=capabilities, on_rx=on_rx,
                                   expected_pairs=(self.REPETITIONS * self.READOUT_PAIRS, 0))
        return result, prepared

    def test_gradient_echo_runs_as_through_run_seq(self):
        with warnings.catch_warnings():
            warnings.simplefilter('error')  # a server warning would arrive as a Python warning
            with simulator() as sim:
                with sim.connect() as sock:
                    whole_upload_rx, status = self.experiment(sim, sock).run()
                self.assertEqual(status, {})
                self.assertEqual(sim.close(), 0)
                whole_upload = sim.output_rows()
        # The sequence is what it claims to be: an RF pulse and a phase-encoding step of its own
        # in every repetition, read-out and slice gradients, a shim, one window per repetition.
        self.assertGreater(len(whole_upload), 600)
        for column, values in ((1, self.REPETITIONS), (2, self.REPETITIONS), (6, self.REPETITIONS), (5, 3), (7, 4),
                               (8, 2)):
            self.assertGreaterEqual(len({row[column] for row in whole_upload}), values, column)
        self.assertEqual(sum(row[RX0_ENABLED] > before[RX0_ENABLED]
                             for before, row in zip(whole_upload, whole_upload[1:])), self.REPETITIONS)
        self.assertEqual(len(whole_upload_rx['rx0']), self.REPETITIONS * self.READOUT_PAIRS)
        self.assertEqual(len(set(whole_upload_rx['rx0'])), self.REPETITIONS)

        def from_first_change(rows):
            return [[row[0] - rows[1][0], *row[1:]] for row in rows[1:]]

        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                chunks = []
                result, prepared = self.stream_experiment(sim, ring=ring,
                                                          on_rx=lambda index, samples: chunks.append(samples))
                self.assert_completed(result)
                self.assertEqual(result.verified_pairs, (self.REPETITIONS * self.READOUT_PAIRS, 0))
                self.assertGreater(result.rx_chunks, 1)
                # The same samples, scaled as Experiment.run() scales them.
                i, q = (np.array([value for chunk in chunks for value in chunk[name]]).astype(np.int32)
                        for name in ('rx0_i', 'rx0_q'))
                streamed_rx = prepared.rx_cic_factors[0] / (1 << 24) * (i.astype(float) + 1j * q.astype(float))
                self.assertTrue(np.array_equal(streamed_rx, whole_upload_rx['rx0']))
                self.assert_idle(sim)
                self.assertEqual(sim.close(), 0)
                rows = sim.output_rows()
                # Cycle-identical: every output change of the whole upload, on the same clock
                # cycle counted from the first one. What follows is the park, which run_seq
                # does not do: the receivers back in reset, and the shim channel to zero.
                behind = len(whole_upload)
                self.assertEqual(from_first_change(rows)[:behind - 1], from_first_change(whole_upload))
                self.assertEqual(len(rows), behind + 2)
                self.assert_parked(rows, behind, channels=(3,), after=rows[behind - 1][0])

    def test_value_beyond_full_scale_is_refused_before_anything_is_sent(self):
        with simulator(TX_STREAMING) as sim:
            with self.assertRaisesRegex(ValueError, 'grad_vy'):
                self.stream_experiment(sim, ring=False, phase_encode=1.0001)
            self.assert_idle(sim)
            self.assertEqual(sim.close(), 0)
            self.assertEqual(len(sim.output_rows()), 1)


class StoppedRunTests(StreamingTestCase):
    """Runs that the server ends before their FINISH: late refill, Cancel, silent or lost host,
    refused words. The FSM looks at a stop request only when a WAIT ends, so each of these
    ends behind a WAIT of the program, with the outputs as the program left them; then the
    server clears and parks them."""

    # TX and the four gradient channels away from zero, so that their return shows in the log.
    OUTPUTS = [output(5, 0x1111), output(6, 0x2222), output(7, 0x3333), output(8, 0x4444), *set_gradients()]

    def assert_stopped_behind_a_wait(self, rows, words, *, behind=None):
        """The log shows the program up to the end of one of its WAITs (the word ``behind``,
        if given), on the programmed clock cycles, and nothing of what follows that WAIT;
        then the server stopped it: within 1000 clock cycles it began to clear the outputs,
        and it parked the four gradient channels. Returns the number of WAITs that ran.

        The programs here change no output in the 300 ticks before a WAIT ends, so nothing
        that was under way at the stop shows up behind it."""
        first, start, programmed = self.assert_program_rows(rows, words, complete=False)
        self.assertLess(first, len(rows), 'the server changed no output after the program')
        cleared = rows[first][0] - start
        ends = [tick for tick in wait_ends(words) if tick < cleared]
        self.assertTrue(ends, 'stopped before the first WAIT had ended')
        self.assertEqual(first - 1, sum(row[0] < ends[-1] for row in programmed))
        self.assertLess(cleared - ends[-1], 1000)
        if behind is not None:
            self.assertEqual(ends[-1], ticks_of(words[:words.index(behind) + 1]))
        self.assert_parked(rows, first)
        return len(ends)

    # --- A refill that does not come ---------------------------------------------------

    # The prefix holds 6.3 million ticks, a little more than the server wants before Start.
    # Its last three words are committed too, but sit behind the WAIT in which the server
    # gives up, 1.6 ms before the committed instructions end.
    PREFIX = [gates(led=1, tx_gate=1), *OUTPUTS, wait(3_000_000), gates(led=2, tx_gate=1), wait(3_300_000),
              gates(led=4, tx_gate=1), wait(500), gates(led=8, tx_gate=1)]
    TAIL = [gates(led=16), wait(1000), output(5, 0), gates(), FINISH]

    def test_withheld_refill(self):
        for ring in (False, True):
            released = Event()

            def tail():
                released.wait(60)
                yield from ()

            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                try:
                    result = self.stream(sim, self.PREFIX, ring=ring, tail=tail(),
                                         capacity_words=len(self.PREFIX) + len(self.TAIL))
                finally:
                    released.set()
                # The heartbeats of the client went on, so this is not the lease. The park
                # raised no gradient error.
                self.assert_failed(result, REFILL_ERROR, NOT_COPIED.format(4 * len(self.TAIL)))
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                rows = self.without_recovery(sim.output_rows())
                # The FPGA ran the committed prefix up to the end of its last long WAIT. With
                # a server that is alive the stop request ends the run there, before the
                # FINISH sentinel behind the committed words is reached: LED 4 and 8 are
                # committed and do not show, LED 16 was never sent.
                self.assert_stopped_behind_a_wait(rows, self.PREFIX, behind=wait(3_300_000))
                self.assertEqual({row[LEDS] for row in rows}, {0, 1, 2})

    @staticmethod
    def run_starts(startup_words):
        """About the clock cycle in which the first run of a simulator starts: the server
        first writes the instruction memory, at three clock cycles per word, with FINISH in
        all 65,536 places and then with as much of the start-up prefix as fits."""
        return 3 * (65_536 + min(startup_words, 65_531))

    def test_fpga_halts_at_the_sentinel_when_the_server_stalls(self):
        # The refill is withheld as above, and the server is off the bus for two million
        # clock cycles (16 ms) around the end of the committed instructions: from before the
        # moment at which it would have given up until long after the FPGA has run out.
        committed = self.run_starts(len(self.PREFIX)) + ticks_of(self.PREFIX)
        stall_at, stall_cycles = committed - 1_000_000, 2_000_000
        for ring in (False, True):
            released = Event()

            def tail():
                released.wait(60)
                yield from ()

            with self.subTest(ring=ring), simulator(TX_STREAMING, '--stall-at', str(stall_at),
                                                    '--stall-cycles', str(stall_cycles)) as sim:
                try:
                    result = self.stream(sim, self.PREFIX, ring=ring, tail=tail(),
                                         capacity_words=len(self.PREFIX) + len(self.TAIL))
                finally:
                    released.set()
                # What the server finds when it is back depends on where in its loop it was
                # held up: the FSM halted with words outstanding, or the deadline long past.
                errors = result.status.get('errors', [])
                self.assertIn(errors[:1], ([SENTINEL_ERROR], [REFILL_ERROR]))
                self.assert_failed(result, errors[0], NOT_COPIED.format(4 * len(self.TAIL)))
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                rows = self.without_recovery(sim.output_rows())
                # With nobody to stop it the FPGA ran every committed word, LED 4 and 8
                # included, on the programmed clock cycles, and halted at the sentinel behind
                # them: nothing else shows, and no stale word from the instruction memory.
                first, start, programmed = self.assert_program_rows(rows, self.PREFIX)
                self.assertEqual(rows[first - 1][LEDS], 8)
                self.assertEqual({row[LEDS] for row in rows}, {0, 1, 2, 4, 8})
                # The stall did cover the end of the committed instructions, with room.
                began, over = map(int, re.search(r'held one bus access up from clock cycle (\d+) to (\d+)',
                                                 sim.stderr).groups())
                ended = start + ticks_of(self.PREFIX)
                self.assertGreater(ended - began, 500_000)
                self.assertGreater(over - ended, 500_000)
                # The outputs stood as the program left them until the server was back; then
                # it cleared them and parked the gradients.
                self.assertGreater(rows[first][0], over)
                self.assert_parked(rows, first)

    def test_fpga_halts_at_the_commit_frontier_when_the_server_stalls_in_mid_stream(self):
        # The program of two laps, complete on the ARM, and a server that is off the bus for
        # three million clock cycles early in the second lap. The instructions committed ahead
        # of the FPGA, one lap of the memory, last 2.1 million cycles there. Behind them the
        # memory holds the lap before: words that have run already.
        program, startup, tail = two_lap_program()
        stall_at = self.run_starts(startup) + 32_766 * 194 + 50_000
        with simulator(TX_STREAMING, '--stall-at', str(stall_at), '--stall-cycles', '3000000') as sim:
            result = self.stream(sim, program[:startup], ring=True, tail=iter(tail), capacity_words=len(program))
            errors = result.status.get('errors', [])
            self.assertIn(errors[:1], ([SENTINEL_ERROR], [REFILL_ERROR]))
            self.assertRegex(' '.join(errors[1:]), '^' + NOT_COPIED.format(r'\d+') + '$')
            self.assertFalse(result.completed)
            self.assert_idle(sim)
            self.assert_recovers(sim, ring=True)
            self.assertEqual(sim.close(), 0)
            rows = self.without_recovery(sim.output_rows())
            began, over = map(int, re.search(r'held one bus access up from clock cycle (\d+) to (\d+)',
                                             sim.stderr).groups())
            # Every row up to the stop is the program's, on its clock cycle. While the server
            # was away the FPGA ran the lap that was committed ahead of it, and halted at the
            # sentinel behind it: no word of the lap before shows, nor anything else until the
            # server was back and switched the LEDs off.
            first, start, programmed = self.assert_program_rows(rows, program, complete=False)
            begun = sum(start + row[0] <= began for row in programmed)  # blocks, two words each
            self.assertGreater(begun, 32_766)
            self.assertGreater(2 * (first - 1 - begun), 60_000)
            self.assertLessEqual(2 * (first - 1 - begun), 65_536)
            self.assertLess(first - 1, len(programmed) - 1000)
            self.assertGreater(rows[first][0], over)
            self.assertEqual(len(rows), first + 1)
            self.assert_parked(rows, first, channels=())

    # --- Cancel ------------------------------------------------------------------------

    # The receivers are on from the start of the long WAIT. Receiver 0 has its 4096th pair,
    # the first chunk that the server sends, 409,600 clock cycles into it.
    LONG_WAIT = [*receivers(), gates(led=1, tx_gate=1), *OUTPUTS, output(16, RX_ON), wait(3_000_000),
                 gates(led=2), wait(1000), output(5, 0), gates(), FINISH]
    # The same with a WAIT every 20,000 ticks.
    SHORT_WAITS = [*receivers(), *OUTPUTS, output(16, RX_ON),
                   *(word for block in range(300) for word in (gates(led=block % 255 + 1), wait(20_000))),
                   output(5, 0), gates(), FINISH]

    def cancelled_on_first_chunk(self, sim, program, *, ring):
        """Returns the output log, and the pairs that each receiver produced while it was on:
        one for every full period of its rate, until the server switched it off."""
        cancel = Event()
        result = self.stream(sim, program, ring=ring, cancel=cancel, on_rx=lambda index, samples: cancel.set())
        self.assert_failed(result, CANCEL_ERROR)
        self.assert_idle(sim)
        self.assert_recovers(sim, ring=ring)
        self.assertEqual(sim.close(), 0)
        rows = self.without_recovery(sim.output_rows())
        on = next(row[0] for row in rows if row[RX0_ENABLED])
        off = next(row[0] for before, row in zip(rows, rows[1:]) if before[RX0_ENABLED] and not row[RX0_ENABLED])
        return rows, result.verified_pairs, tuple((off - on) // rate for rate in RX_RATES_SET)

    def test_cancel_inside_a_long_wait(self):
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                rows, received, produced = self.cancelled_on_first_chunk(sim, self.LONG_WAIT, ring=ring)
                # The FPGA stopped when the WAIT was over, not before, and LED 2 behind it
                # does not show.
                self.assert_stopped_behind_a_wait(rows, self.LONG_WAIT, behind=wait(3_000_000))
                self.assertNotIn(2, [row[LEDS] for row in rows])
                # The receivers stayed on to the end of the WAIT. The server reads no pairs
                # while it waits for the FSM to stop, so the client has what was read before
                # and what the receive FIFO of 16,384 pairs could hold: not all of receiver 0.
                self.assertEqual(produced, (30_000, 15_000))
                self.assertGreaterEqual(received[0], 4096)
                self.assertLessEqual(received[0], produced[0])
                self.assertEqual(received[1], produced[1])

    def test_cancel_between_short_waits(self):
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                rows, received, produced = self.cancelled_on_first_chunk(sim, self.SHORT_WAITS, ring=ring)
                waits = self.assert_stopped_behind_a_wait(rows, self.SHORT_WAITS)
                # Not before the chunk that triggered it, and long before the program's end.
                self.assertGreater(waits, 409_600 // 20_004)
                self.assertLess(waits, 300)
                # Every pair up to the stop reached the client.
                self.assertEqual(received, produced)

    def test_cancel_before_start(self):
        for ring in (False, True):
            cancel = Event()
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                with self.assertRaises(TxStreamCancelled):
                    self.stream(sim, self.LONG_WAIT, ring=ring, cancel=cancel, on_ready=lambda ready: cancel.set())
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                self.assertEqual(len(self.without_recovery(sim.output_rows())), 1)

    # --- A host that goes silent, a host that goes away ----------------------------------

    def test_host_silent_beyond_the_lease(self):
        class OneWayConnection:
            """A connection that loses what the host sends from two seconds after Start on:
            what the server sees of a host that hangs, or of a link that fails in one
            direction. Until then the heartbeats of the client get through."""

            def __init__(self, sock):
                self.sock, self.silent_from, self.last_sent, self.heartbeats = sock, None, None, 0

            def sendall(self, data):
                now = monotonic()
                if self.silent_from is None or now < self.silent_from:
                    self.sock.sendall(data)
                    self.last_sent = now
                    if data.startswith(b'STRT'):
                        self.silent_from = now + 2.0
                    elif data.startswith(b'PING'):
                        self.heartbeats += 1

            def __getattr__(self, name):
                return getattr(self.sock, name)

        connections = []

        def one_way(sock):
            connections.append(OneWayConnection(sock))
            return connections[-1]

        # 90 million ticks, complete before Start: no refill is due, only the lease can end it.
        program = [*self.OUTPUTS,
                   *(word for block in range(900) for word in (gates(led=block % 255 + 1), wait(100_000))),
                   output(5, 0), gates(), FINISH]
        with simulator(TX_STREAMING) as sim:
            result = self.stream(sim, program, ring=True, connection=one_way)
            ended = monotonic()
            self.assert_failed(result, LEASE_ERROR)
            # The lease is three seconds on the wall clock, counted from the last frame that
            # reached the server: the heartbeats that got through after Start renewed it.
            self.assertGreaterEqual(connections[0].heartbeats, 1)
            self.assertGreaterEqual(ended - connections[0].last_sent, 3.0)
            self.assert_idle(sim)
            self.assert_recovers(sim, ring=True)
            self.assertEqual(sim.close(), 0)
            rows = self.without_recovery(sim.output_rows())
            self.assertLess(self.assert_stopped_behind_a_wait(rows, program), 900)

    def test_host_disconnects_during_a_run(self):
        def failing_application(index, samples):
            raise RuntimeError('the application failed')

        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                # The client gives up and closes; nobody reads the reply of the server.
                with self.assertRaises(TxStreamIncomplete):
                    self.stream(sim, self.LONG_WAIT, ring=ring, on_rx=failing_application)
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                rows = self.without_recovery(sim.output_rows())
                self.assert_stopped_behind_a_wait(rows, self.LONG_WAIT, behind=wait(3_000_000))

    # --- Words that the server does not accept -------------------------------------------

    REFUSED = {
        'wait for a trigger': 0x03000000 | 1000,
        'wait for a trigger without time-out': 0x04000000,
        'unknown instruction': 0x05000000,
        'FINISH with a count': FINISH | 1,
        'OCRA1 enabled': output(0, 1 << 8 | 10 << 2 | 1),
        'both gradient boards enabled': output(0, 10 << 2 | 3),
        'GPA-FHDO at SPI clock divider 1': output(0, 1 << 2 | 2),
        'gradient control bit 10': output(0, 1 << 10 | 10 << 2 | 2),
        'output buffer 17': output(17, 1),
        'output buffer 127': output(127, 1),
    }

    def test_refused_word_in_a_complete_program(self):
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                for name, word in self.REFUSED.items():
                    # LED 1 would show if anything of a refused program ran.
                    program = [gates(led=1), wait(100), word, gates(), FINISH]
                    with self.subTest(word=name), self.assertRaisesRegex(TxStreamRejected, WORD_ERROR):
                        self.stream(sim, program, ring=ring)
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                self.assertEqual(len(self.without_recovery(sim.output_rows())), 1)

    def test_refused_word_in_a_frame_during_the_run(self):
        prefix = [*receivers(), *self.OUTPUTS, output(16, RX_ON),
                  *(word for block in range(63) for word in (gates(led=block + 1), wait(100_000)))]
        # LED 0xEE stands before the refused word in the same frame: a frame is validated
        # as a whole before any of it becomes visible to the FPGA.
        tail = [gates(led=0xEE), wait(100), self.REFUSED['wait for a trigger'], gates(), FINISH]
        for ring in (False, True):
            first_chunk = Event()

            def late_tail():
                first_chunk.wait(30)  # 409,600 clock cycles into the run
                yield pack(tail)

            with self.subTest(ring=ring), simulator(TX_STREAMING) as sim:
                result = self.stream(sim, prefix, ring=ring, tail=late_tail(),
                                     capacity_words=len(prefix) + len(tail),
                                     on_rx=lambda index, samples: first_chunk.set())
                self.assert_failed(result, WORD_ERROR, NOT_COPIED.format(4 * len(tail)))
                self.assert_idle(sim)
                self.assert_recovers(sim, ring=ring)
                self.assertEqual(sim.close(), 0)
                rows = self.without_recovery(sim.output_rows())
                self.assertLess(self.assert_stopped_behind_a_wait(rows, prefix), 63)
                self.assertNotIn(0xEE, [row[LEDS] for row in rows])


class ReceiveTests(StreamingTestCase):
    # One block: a receive window of 24,000 clock cycles (240 pairs on receiver 0, 120 on
    # receiver 1) in a period of 40,000. TX0 and TX1 carry the number of the block, which the
    # receiver model copies into every pair of the window.
    WINDOW, PERIOD = 24_000, 40_000
    PREFIX_BLOCKS, PIECES, PIECE_BLOCKS = 158, 4, 6

    @classmethod
    def block(cls, number):
        return [output(5, number), output(8, 0x4000 | number), wait(10), output(16, RX_ON), wait(cls.WINDOW - 4),
                output(16, RX_RELEASED), wait(cls.PERIOD - cls.WINDOW - 19)]

    def test_samples_arrive_while_the_program_is_refilled(self):
        blocks = self.PREFIX_BLOCKS + self.PIECES * self.PIECE_BLOCKS
        prefix = [*receivers(), *(word for number in range(1, self.PREFIX_BLOCKS + 1) for word in self.block(number))]
        pieces = [[word for number in range(first, first + self.PIECE_BLOCKS) for word in self.block(number)]
                  for first in range(self.PREFIX_BLOCKS + 1, blocks + 1, self.PIECE_BLOCKS)]
        pieces[-1] += [output(5, 0), output(8, 0), FINISH]
        program = prefix + [word for piece in pieces for word in piece]
        self.assertEqual(ticks_of(self.block(1)), self.PERIOD)
        pairs = (blocks * self.WINDOW // RX_RATES_SET[0], blocks * self.WINDOW // RX_RATES_SET[1])

        # The third run adds a server that is off the bus for 150,000 clock cycles (1.2 ms) in
        # the middle of the prefix, with the receivers on: harmless, and no pair is lost.
        for ring, options in ((False, ()), (True, ()), (True, ('--stall-at', '3000000', '--stall-cycles', '150000'))):
            chunks, arrived, sent_after = [], [Event() for _ in pieces], []

            def on_rx(index, samples):
                chunks.append(samples)
                if index < len(arrived):
                    arrived[index].set()

            def tail():
                # Piece k leaves when chunk k has arrived: receive data flows before the
                # program is complete, and the program is completed while it flows.
                for piece, chunk in zip(pieces, arrived):
                    if not chunk.wait(30):
                        raise RuntimeError('No receive chunk arrived while the program was incomplete.')
                    sent_after.append(len(chunks))
                    yield pack(piece)

            with self.subTest(ring=ring, options=options), simulator(TX_STREAMING, *options) as sim:
                result = self.stream(sim, prefix, ring=ring, tail=tail(), capacity_words=len(program),
                                     expected_pairs=pairs, on_rx=on_rx)
                self.assert_completed(result)
                self.assertEqual(result.verified_pairs, pairs)
                self.assertEqual(sent_after, sorted(sent_after))
                self.assertGreaterEqual(sent_after[0], 1)
                self.assertGreater(result.rx_chunks, sent_after[-1])
                # Every pair, in order, from the window it was programmed in.
                samples = {name: [value >> 16 for chunk in chunks for value in chunk[name]]
                           for name in ('rx0_i', 'rx0_q', 'rx1_i', 'rx1_q')}
                numbers = range(1, blocks + 1)
                per_window = [self.WINDOW // rate for rate in RX_RATES_SET]
                self.assertEqual(samples['rx0_i'], [number for number in numbers for _ in range(per_window[0])])
                self.assertEqual(samples['rx1_q'],
                                 [0x4000 | number for number in numbers for _ in range(per_window[1])])
                self.assertEqual((set(samples['rx0_q']), set(samples['rx1_i'])), ({0}, {0}))
                self.assert_idle(sim)
                self.assertEqual(sim.close(), 0)
                self.assertEqual('held one bus access up' in sim.stderr, bool(options))
                rows = sim.output_rows()
                behind, _, programmed = self.assert_program_rows(rows, program)
                self.assertEqual(sum(row[RX0_ENABLED] > before[RX0_ENABLED]
                                     for before, row in zip(programmed, programmed[1:])), blocks)
                # Left to do for the server: the receivers back in reset.
                self.assertEqual(len(rows), behind + 1)
                self.assert_parked(rows, behind, channels=())

    # hardware::discard_rx() reads the fill register of the receive FIFOs right after it has
    # taken the last pair. In marga_sim the register still counts that pair; without a settle
    # read (VERILATOR_BUILD, as in read_rx()) discard_rx() took one pair more than the FIFO
    # held, the fill count of marfifo.sv wrapped to 16,383, and the next run returned 16,383
    # stale pairs and "RX FIFO/s full during sequence". Upstream main has the same defect in
    # its simulator build. On the board a register read takes about 16 clock cycles and the
    # register lags by about 4, so it is not expected there (not tested).
    def test_run_after_a_halt_that_discarded_pairs(self):
        # A program started with the register commands, with both receivers on in its WAIT.
        # halt_and_reset waits for the WAIT to end and then discards 2000 and 1000 pairs.
        program = [*receivers(), output(16, RX_ON), wait(200_000), FINISH]
        with simulator(TX_STREAMING) as sim:
            sim.request({'mar_mem': pack(program)})
            sim.request({'ctrl': 1})
            for _ in range(30):  # bus accesses, for the FSM to get into the WAIT
                registers = sim.request({'regstatus': 0})[0]['regstatus']
            # Up to here everything holds today: with the fix the whole test passes.
            self.assertEqual(registers[0] >> 24, 3)  # COUNTDOWN
            self.assertGreater(registers[6] & 0xFFFF, 0)  # receiver 0 has pairs in its FIFO
            self.assertIs(sim.request({'halt_and_reset': 0})[0]['halt_and_reset'], True)
            self.assertEqual(sim.request({'regstatus': 0})[0]['regstatus'][6], 0)  # pairs in the FIFOs
            result = self.stream(sim, self.RECOVERY, ring=False)
            self.assert_completed(result)
            self.assertEqual(result.verified_pairs, (0, 0))
            self.assertEqual(sim.close(), 0)


RX_FLUSH = '--tx-stream-rx-flush-ms'
CYCLES_PER_MS = 122_880  # the FPGA clock is 122.88 MHz


def window_block(number, window, period):
    """One block of ``period`` clock cycles that begins with a receive window of ``window``.

    TX0 and TX1 carry the number of the block, which the receiver model copies into every
    pair of the window. The block starts with ten words of one clock cycle each, so that
    the refill guard of the server, which does not count the nine words behind the one the
    FPGA is at, loses nothing of the long WAIT at the end of the block before."""
    return [output(5, number), output(8, 0x4000 | number), *[0] * 8, output(16, RX_ON), wait(window - 4),
            output(16, RX_RELEASED), wait(period - window - 14)]


def pairs_by_chunk(chunks, name='rx0_i'):
    return [len(chunk.get(name, ())) for chunk in chunks]


def all_samples(chunks):
    return {name: [value for chunk in chunks for value in chunk.get(name, ())]
            for name in ('rx0_i', 'rx0_q', 'rx1_i', 'rx1_q')}


class ReceiveFlushOptionTests(StreamingTestCase):
    """The option --tx-stream-rx-flush-ms of marga_sim, and what the server says about it."""

    def test_option_is_checked_as_the_other_options_are(self):
        usage = run_outside_server('--help')
        self.assertEqual(usage.returncode, 0)
        self.assertIn(RX_FLUSH + ' 0..1000', usage.stdout)
        values = ([], ['1001'], ['-1'], ['x'], ['2.5'], [''], ['5ms'])
        refused = [[TX_STREAMING, RX_FLUSH, *value] for value in values]
        # The interval is a property of TX streaming runs; without them it is refused.
        refused += [[RX_FLUSH], [RX_FLUSH, '5']]
        for options in refused:
            result = run_outside_server('--port', '0', *options)
            self.assertEqual(result.returncode, 2, options)
            self.assertIn(RX_FLUSH, result.stderr, options)
            self.assertNotRegex(result.stderr, r'Listening on [0-9.]+:\d+', options)

    def test_capability_reply_says_whether_the_flush_is_on(self):
        park_words = [0x00088000, 0x00098000, 0x000A8000, 0x000B8000]
        general = {'protocol': 'TXS1', 'max_words': 16_777_216, 'max_frame_words': 16_384,
                   'min_start_ticks': 6_250_000, 'park_words': park_words}
        ring = {**general, 'protocol': 'TXS2', 'max_words': 67_108_864, 'buffer_words': 1_048_576,
                'max_prefill_words': 65_531}
        for options, interval in (((), 0), ((RX_FLUSH, '0'), 0), ((RX_FLUSH, '5'), 5), ((RX_FLUSH, '1000'), 1000)):
            with self.subTest(options=options), simulator(TX_STREAMING, *options) as sim:
                modes = sim.request({'resident_tx_modes': 0})[0]['resident_tx_modes']
                # One new key next to the entries that a client reads. Those are as they were,
                # and the client reports the key as capabilities.rx_flush_ms.
                self.assertEqual(modes, {'version': 1, 'general': general, 'general_ring': ring,
                                         'rx_flush_ms': interval})
                for prefer_ring in (False, True):
                    with sim.connect() as sock:
                        capabilities = query_tx_stream(sock, prefer_ring=prefer_ring)
                    self.assertEqual((capabilities.protocol, capabilities.idle, capabilities.rx_flush_ms),
                                     ('TXS2' if prefer_ring else 'TXS1', True, interval))
                self.assertEqual(sim.close(), 0)
                self.assertEqual('TX streaming Rx flush interval' in sim.stdout, interval > 0)
        # An interval of zero is no flush, and is accepted without TX streaming too.
        with simulator(RX_FLUSH, '0') as sim:
            self.assertNotIn('resident_tx_modes', sim.request({'resident_tx_modes': 0})[0])
            self.assertEqual(sim.close(), 0)


class ReceiveFlushTests(StreamingTestCase):
    """Partial Rx chunks by time: a server started with --tx-stream-rx-flush-ms N sends the pairs
    that are waiting once the first of them has waited N ms, instead of only when it has 4096.

    In marga_sim the N ms are simulated FPGA time, which the client cannot read. What these
    tests observe instead:

    - Which pairs share a chunk. The receiver model produces pairs at a programmed rate, on
      the clock cycle, so the pairs of one chunk say how long the server collected them.
    - What had arrived when the client sent a later piece of the program. The server takes a
      piece only while the simulated FPGA still has committed instructions to run, so a
      completed run means that the piece, and what the client waited for, came before that.
    """

    def flush_info(self, result):
        """(interval in ms, partial chunks sent by time) from the status of a run with the flush on."""
        found = re.search(r'rx time flush: interval=(\d+) ms, partial chunks sent=(\d+)',
                          ' '.join(result.status.get('infos', [])))
        self.assertIsNotNone(found, result.status)
        return int(found[1]), int(found[2])

    def assert_no_flush(self, result):
        self.assertNotIn('rx time flush', ' '.join(result.status.get('infos', [])))

    def assert_quiet(self, result):
        """Completed, and no warning: the server says so when it cannot set TCP_NODELAY."""
        self.assert_completed(result)
        self.assertEqual(result.status.get('warnings', []), [])

    # --- Sparse windows ------------------------------------------------------------------

    # A window of 136 pairs on receiver 0 (68 on receiver 1) every 400,000 clock cycles
    # (3.26 ms): the readouts of a slow scan, about nine times closer together than on the
    # board. The 28 windows hold 3808 pairs, fewer than one full chunk.
    WINDOW, PERIOD, INTERVAL_MS = 13_600, 400_000, 3
    PREFIX_BLOCKS, TAIL_BLOCKS = 16, 12
    # The piece with block b leaves the client when all of window b - LEAD has arrived.
    LEAD = 6

    @classmethod
    def block(cls, number):
        return window_block(number, cls.WINDOW, cls.PERIOD)

    def sparse_run(self, sim, *, ring, wait_for_windows):
        blocks = self.PREFIX_BLOCKS + self.TAIL_BLOCKS
        per_window = self.WINDOW // RX_RATES_SET[0], self.WINDOW // RX_RATES_SET[1]
        prefix = [*receivers(), *(word for number in range(1, self.PREFIX_BLOCKS + 1) for word in self.block(number))]
        pieces = [self.block(number) for number in range(self.PREFIX_BLOCKS + 1, blocks + 1)]
        pieces[-1] = pieces[-1] + [output(5, 0), output(8, 0), FINISH]
        program = prefix + [word for piece in pieces for word in piece]
        self.assertEqual(ticks_of(self.block(1)), self.PERIOD)
        self.assertGreaterEqual(ticks_of(prefix), 6_250_000)
        self.assertEqual(per_window, (136, 68))
        self.assertLess(blocks * per_window[0], 4096)

        chunks, sent_after = [], []
        arrived = [Event() for _ in range(blocks)]  # window k + 1 is complete at the client

        def on_rx(index, samples):
            chunks.append(samples)
            complete = sum(pairs_by_chunk(chunks)) // per_window[0]
            for event in arrived[:complete]:
                event.set()

        def tail():
            for block, piece in enumerate(pieces, self.PREFIX_BLOCKS + 1):
                if wait_for_windows and not arrived[block - self.LEAD - 1].wait(30):
                    raise RuntimeError(f'Window {block - self.LEAD} did not arrive while the program was incomplete.')
                sent_after.append(len(chunks))
                yield pack(piece)

        try:
            result = self.stream(sim, prefix, ring=ring, tail=tail(), capacity_words=len(program),
                                 expected_pairs=(blocks * per_window[0], blocks * per_window[1]), on_rx=on_rx)
        finally:
            for event in arrived:  # a run that ended early leaves nothing waiting in tail()
                event.set()
        return result, chunks, sent_after, program

    def test_each_sparse_window_arrives_during_the_run(self):
        blocks = self.PREFIX_BLOCKS + self.TAIL_BLOCKS
        self.assertGreater(self.INTERVAL_MS * CYCLES_PER_MS, self.WINDOW)
        self.assertLess(self.INTERVAL_MS * CYCLES_PER_MS, self.PERIOD - self.WINDOW)

        # Without the option, as today: everything in one chunk when the run has ended.
        # (A client that waited for a window before it sent the next piece would wait in
        # vain, and the run would end on the refill deadline.)
        with simulator(TX_STREAMING) as sim:
            result, chunks, _, _ = self.sparse_run(sim, ring=True, wait_for_windows=False)
            self.assert_quiet(result)
            self.assert_no_flush(result)
            self.assertEqual(pairs_by_chunk(chunks), [blocks * 136])
            self.assertEqual(sim.close(), 0)
        unflushed = all_samples(chunks)

        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING, RX_FLUSH, str(self.INTERVAL_MS)) as sim:
                result, chunks, sent_after, program = self.sparse_run(sim, ring=ring, wait_for_windows=True)
                self.assert_quiet(result)
                # One chunk for every window, and nothing but that window in it. So the server
                # sent each window after its last pair (13,600 clock cycles, 0.11 ms, after
                # its first) and before the first pair of the next one (400,000 clock cycles,
                # 3.26 ms): the interval is 3 ms.
                self.assertEqual(pairs_by_chunk(chunks), [136] * blocks)
                self.assertEqual(pairs_by_chunk(chunks, 'rx1_q'), [68] * blocks)
                for number, chunk in enumerate(chunks, 1):
                    self.assertEqual({name: {value >> 16 for value in values} for name, values in chunk.items()},
                                     {'rx0_i': {number}, 'rx0_q': {0}, 'rx1_i': {0}, 'rx1_q': {0x4000 | number}})
                self.assertEqual(self.flush_info(result), (self.INTERVAL_MS, blocks))
                # During the run, before later pieces of the program: the piece with block b
                # left the client after window b - 6 had arrived, and the server had it in
                # time, so that window arrived before block b began, less than six periods
                # (19.5 ms of FPGA time) after its own beginning. The piece that ends the
                # program left with windows still to come.
                self.assertEqual(len(sent_after), self.TAIL_BLOCKS)
                for block, arrived in enumerate(sent_after, self.PREFIX_BLOCKS + 1):
                    self.assertGreaterEqual(arrived, block - self.LEAD)
                self.assertLess(sent_after[-1], blocks)
                # The same pairs, in the same order, as without the option.
                self.assertEqual(all_samples(chunks), unflushed)
                self.assert_idle(sim)
                self.assertEqual(sim.close(), 0)
                rows = sim.output_rows()
                behind, _, programmed = self.assert_program_rows(rows, program)
                self.assertEqual(sum(row[RX0_ENABLED] > before[RX0_ENABLED]
                                     for before, row in zip(programmed, programmed[1:])), blocks)
                self.assertEqual(len(rows), behind + 1)
                self.assert_parked(rows, behind, channels=())

    # --- The interval, counted in pairs ----------------------------------------------------

    def test_interval_is_simulated_fpga_time(self):
        # Receiver 0 is on for two million clock cycles and produces a pair every 1000. A
        # chunk leaves when its first pair has waited N ms: it holds that pair and those of
        # the N * 122,880 clock cycles behind it, one more than fit into the interval. One
        # pair more than that would be a chunk that left up to 1000 clock cycles (8 us) late.
        rate, on = 1000, 2_000_000
        program = [*receivers((rate, 2 * rate)), output(5, 0x0123), output(16, RX_ON), wait(on - 4),
                   output(16, RX_RELEASED), wait(600_000), output(5, 0), FINISH]
        pairs = on // rate, on // (2 * rate)
        for ring, interval in ((False, 2), (True, 1), (True, 2), (True, 4)):
            with self.subTest(ring=ring, interval=interval), simulator(TX_STREAMING, RX_FLUSH, str(interval)) as sim:
                chunks = []
                result = self.stream(sim, program, ring=ring, expected_pairs=pairs,
                                     on_rx=lambda index, samples: chunks.append(samples))
                self.assert_quiet(result)
                per_chunk = interval * CYCLES_PER_MS // rate + 1
                sizes = pairs_by_chunk(chunks)
                self.assertEqual(len(sizes), pairs[0] // per_chunk + 1, sizes)
                for size in sizes[:-1]:
                    self.assertIn(size, (per_chunk, per_chunk + 1), sizes)
                # What was left when the receiver went off waited its N ms too, and left
                # before the run ended 600,000 clock cycles (4.9 ms) later.
                self.assertEqual(self.flush_info(result), (interval, len(sizes)))
                self.assertEqual(all_samples(chunks)['rx0_i'], [0x0123 << 16] * pairs[0])
                self.assertEqual(sum(pairs_by_chunk(chunks, 'rx1_i')), pairs[1])
                self.assertEqual(sim.close(), 0)

    # --- One receiver ------------------------------------------------------------------------

    def test_pairs_of_receiver_1_alone_are_flushed(self):
        # Pairs are waiting when either receiver has some. Two windows of 68 pairs on
        # receiver 1 with receiver 0 off, 400,000 clock cycles apart: with an interval of
        # 1 ms each window leaves in a chunk of its own, which has no entry for receiver 0.
        # (A server that looked at receiver 0 only would send both when the run has ended.)
        window, gap = 13_600, 400_000
        rx1_on = RX_RELEASED | 0x200
        program = [*receivers(), output(8, 0x4321), output(16, rx1_on), wait(window - 4), output(16, RX_RELEASED),
                   wait(gap), output(16, rx1_on), wait(window - 4), output(16, RX_RELEASED), wait(gap),
                   output(8, 0), FINISH]
        per_window = window // RX_RATES_SET[1]
        for ring in (False, True):
            with self.subTest(ring=ring), simulator(TX_STREAMING, RX_FLUSH, '1') as sim:
                chunks = []
                result = self.stream(sim, program, ring=ring, expected_pairs=(0, 2 * per_window),
                                     on_rx=lambda index, samples: chunks.append(samples))
                self.assert_quiet(result)
                self.assertEqual([sorted(chunk) for chunk in chunks], [['rx1_i', 'rx1_q']] * 2)
                self.assertEqual(pairs_by_chunk(chunks, 'rx1_q'), [per_window] * 2)
                self.assertEqual(self.flush_info(result), (1, 2))
                self.assertEqual({value >> 16 for value in all_samples(chunks)['rx1_q']}, {0x4321})
                self.assertEqual(sim.close(), 0)

    # --- Credit updates ----------------------------------------------------------------------

    SMALL_RING_SIM = CompleteProgramTests.SMALL_RING_SIM

    @unittest.skipUnless(SMALL_RING_SIM.exists(), f'{SMALL_RING_SIM} is not built')
    def test_flushed_chunks_between_credit_updates(self):
        # On TXS2 one thread of the server sends the Rx chunks and the credit updates. The
        # program of CompleteProgramTests.test_program_of_more_than_two_staging_rings, 2.3
        # times around the small staging ring, here with receiver 0 on from its first block
        # to its last at 4000 clock cycles per pair: 2099 pairs, fewer than one full chunk.
        # With an interval of 1 ms they leave by time, 31 or 32 at once, while credit goes
        # out as the FPGA empties the ring, and the run completes with every pair.
        rate, interval = 4000, 1
        slow, fast = [190] * 32_766, [28] * 60_000
        blocks = [word for block, ticks in enumerate(slow) for word in (leds(block % 255 + 1), wait(ticks))]
        blocks += [word for block, ticks in enumerate(fast) for word in (leds(block % 255 + 1), wait(ticks), 0, 0)]
        program = [*receivers((rate, rate)), output(16, RX_RELEASED | 0x100), *blocks, output(16, RX_RELEASED),
                   leds(0), FINISH]
        startup, piece = 66_000, 5_000
        tail = [pack(program[at:at + piece]) for at in range(startup, len(program), piece)]
        pairs = (1 + ticks_of(blocks)) // rate
        per_chunk = interval * CYCLES_PER_MS // rate + 1
        self.assertGreaterEqual(ticks_of(program[:65_531]), 6_250_000)
        self.assertLess(pairs, 4096)
        with simulator(TX_STREAMING, RX_FLUSH, str(interval), binary=self.SMALL_RING_SIM) as sim:
            chunks = []
            result = self.stream(sim, program[:startup], ring=True, tail=iter(tail), capacity_words=len(program),
                                 expected_pairs=(pairs, 0), on_rx=lambda index, samples: chunks.append(samples))
            self.assert_quiet(result)
            credits = int(re.search(r'credit updates sent: (\d+)', ' '.join(result.status['infos']))[1])
            self.assertGreaterEqual(credits, (len(program) - 131_072) // 16_384)
            sizes = pairs_by_chunk(chunks)
            self.assertEqual(sum(sizes), pairs)
            for size in sizes[:-1]:
                self.assertIn(size, (per_chunk, per_chunk + 1), sizes)
            self.assertGreaterEqual(len(sizes), pairs // (per_chunk + 1))
            # All by time, but for what the server found after the FPGA had stopped.
            self.assertIn(self.flush_info(result), ((interval, len(sizes)), (interval, len(sizes) - 1)))
            self.assert_idle(sim)
            self.assertEqual(sim.close(), 0)

    # --- Dense receive data ------------------------------------------------------------------

    def test_dense_receive_data_still_fills_its_chunks(self):
        # Receiver 0 at a pair every 25 clock cycles fills a chunk of 4096 in 0.83 ms, before
        # an interval of 2 ms is over: 14,000 pairs leave as three full chunks, as without
        # the option. The interval is for what is left: the rest of the burst, and a window
        # of 136 pairs 3.3 ms later, each in a chunk of its own instead of both at the end.
        rate, burst, window, gap = 25, 350_000, 3400, 400_000
        program = [*receivers((rate, 8 * rate)), output(5, 0x0111), output(16, RX_ON), wait(burst - 4),
                   output(16, RX_RELEASED), output(5, 0x0222), wait(gap), output(16, RX_ON), wait(window - 4),
                   output(16, RX_RELEASED), wait(gap), output(5, 0), FINISH]
        pairs = (burst + window) // rate, (burst + window) // (8 * rate)
        runs = {}
        for interval in (0, 2):
            options = (RX_FLUSH, str(interval)) if interval else ()
            with simulator(TX_STREAMING, *options) as sim:
                chunks = []
                result = self.stream(sim, program, ring=True, expected_pairs=pairs,
                                     on_rx=lambda index, samples: chunks.append(samples))
                self.assert_quiet(result)
                self.assertEqual(sim.close(), 0)
                runs[interval] = result, chunks
        result, chunks = runs[0]
        self.assert_no_flush(result)
        sizes = pairs_by_chunk(chunks)
        self.assertEqual(len(sizes), 4, sizes)
        result, chunks = runs[2]
        flushed = pairs_by_chunk(chunks)
        self.assertEqual(len(flushed), 5, flushed)
        for size in sizes[:3] + flushed[:3]:
            self.assertGreaterEqual(size, 4096)
            self.assertLess(size, 4096 + 1024)  # the server reads at most 1024 pairs in one pass
        self.assertEqual((sum(flushed[:4]), flushed[4]), (burst // rate, window // rate))
        self.assertEqual(self.flush_info(result), (2, 2))
        samples = all_samples(chunks)
        self.assertEqual(samples['rx0_i'], [0x0111 << 16] * (burst // rate) + [0x0222 << 16] * (window // rate))
        self.assertEqual(samples, all_samples(runs[0][1]))

    # --- Whole-upload runs -------------------------------------------------------------------

    def test_run_seq_is_not_flushed(self):
        # Two windows 400,000 clock cycles apart through run_seq with a streamed reply, on a
        # server with an interval of 1 ms: one chunk at the end, as on a server without it.
        # The interval belongs to TX streaming runs.
        program = [*receivers(), *self.block(1), *self.block(2), output(5, 0), output(8, 0), FINISH]
        with simulator(TX_STREAMING, RX_FLUSH, '1') as sim:
            with sim.connect() as sock:
                *chunks, (reply, status) = sc.streamed_command({'run_seq': pack(program)}, sock, stream_response=True)
            self.assertNotIn('errors', status)
            self.assertNotIn('rx time flush', ' '.join(status.get('infos', [])))
            self.assertEqual([(kind, index, len(samples['rx0_i']), len(samples['rx1_i']))
                              for kind, index, samples in chunks], [(3, 0, 272, 136)])
            # And without a streamed reply: the pairs are in the reply itself.
            replies, status = sim.request({'run_seq': pack(program)})
            self.assertNotIn('errors', status)
            self.assertEqual((len(replies['run_seq']['rx0_i']), len(replies['run_seq']['rx1_i'])), (272, 136))
            self.assertEqual(sim.close(), 0)


if __name__ == '__main__':
    def loopback_only(event, details):
        if event == 'socket.connect' and not str(details[1][0]).startswith('127.'):
            raise RuntimeError('The marga_sim tests allow only local sockets.')

    import sys

    sys.addaudithook(loopback_only)
    unittest.main()
