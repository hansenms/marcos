"""Exercise the options of the marga_sim executable: endpoint, TX streaming switch, simulated time.

Needs the simulator built at marga/build/marga_sim (``just build-marga-sim``). Every test
starts its own simulator. All but one run it as a private instance: loopback address, a port
chosen by the system, its own memory file and its own output log.
"""

from contextlib import contextmanager
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest

import marcos_client.server_comms as sc
from marcos_client.tx_stream import TxStreamError, query_tx_stream, run_tx_stream


MARGA_SIM = Path(__file__).resolve().parents[2] / 'marga' / 'build' / 'marga_sim'
TX_STREAMING = '--experimental-tx-streaming-gpa-fhdo'
FINISH = 0x01000000
# Every streamed run on the simulator ends with this error from the gradient park step.
# It is a defect of the park routine, not of what is tested here.
PARK_ERROR = 'gpa-fhdo gradient error; possibly missing samples'


def output(buffer, value):
    return 0x80000000 | (buffer << 24) | value


def leds(value):
    return output(15, value << 8)


def wait(ticks):
    return 0x02000000 | ticks


def pack(words):
    return struct.pack(f'<{len(words)}I', *words)


def ticks_of(words):
    return sum((word & 0xFFFFFF) + 3 if word >> 24 == 2 else 1 for word in words)


class Simulator:
    def __init__(self, directory, process, address, port):
        self.directory, self.process, self.address, self.port = directory, process, address, port

    @property
    def stderr(self):
        return (self.directory / 'stderr').read_text()

    @property
    def stdout(self):
        return (self.directory / 'stdout').read_text()

    def connect(self, address=None):
        return socket.create_connection((address or self.address, self.port), timeout=10)

    def request(self, commands):
        """One legacy request on a fresh connection; returns (replies, status)."""
        with self.connect() as sock:
            reply = sc.send_packet(sc.construct_packet(commands), sock)
        return reply.data, reply.status

    def close(self):
        """Shut the simulator down with a close packet; returns its exit status."""
        with self.connect() as sock:
            sc.send_packet(sc.construct_packet({}, command=sc.close_server_pkt), sock)
        return self.process.wait(timeout=10)

    def led_changes(self):
        """(clock cycle, LED value) for every LED change in the output log, after shutdown."""
        changes, last = [], 0
        for line in (self.directory / 'sim.csv').read_text().splitlines():
            if line.startswith('#') or not line.strip():
                continue
            fields = line.split(',')
            if int(fields[-1]) != last:
                last = int(fields[-1])
                changes.append((int(fields[0]), last))
        return changes


@contextmanager
def simulator(*options, private=True):
    with TemporaryDirectory(prefix='marga-sim-test-') as scratch:
        directory = Path(scratch)
        arguments = [str(MARGA_SIM), *options]
        if private:
            (directory / 'mem').write_bytes(bytes(129 * 4096))
            arguments += ['--port', '0', '--mem-file', str(directory / 'mem')]
        arguments += ['csv', str(directory / 'sim.csv')]
        log = directory / 'stderr'
        with (directory / 'stdout').open('w') as out, log.open('w') as err:
            process = subprocess.Popen(arguments, stdout=out, stderr=err)
        try:
            limit = monotonic() + 10
            while not (found := re.search(r'Listening on ([0-9.]+):(\d+)', log.read_text())):
                if process.poll() is not None or monotonic() > limit:
                    raise RuntimeError(f'marga_sim did not start listening: {log.read_text()}')
                sleep(0.01)
            yield Simulator(directory, process, found[1], int(found[2]))
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def run_outside_server(*options):
    """Run marga_sim with options that make it exit before it serves anything."""
    return subprocess.run([str(MARGA_SIM), *options], capture_output=True, text=True, timeout=10)


@unittest.skipUnless(MARGA_SIM.exists(), f'{MARGA_SIM} is not built')
class EndpointTests(unittest.TestCase):
    def test_default_endpoint_is_loopback_port_11111(self):
        subprocess.call(['fallocate', '-l', '516KiB', '/tmp/marcos_server_mem'])
        with simulator(private=False) as sim:
            self.assertEqual((sim.address, sim.port), ('127.0.0.1', 11111))
            self.assertEqual(sim.request({'are_you_real': 0})[0], {'are_you_real': 'simulation'})
            self.assertEqual(sim.close(), 0)

    def test_private_instance(self):
        with simulator() as sim:
            self.assertEqual(sim.address, '127.0.0.1')
            self.assertNotIn(sim.port, (0, 11111))
            replies, status = sim.request({'run_seq': pack([leds(5), wait(100), leds(0), FINISH])})
            self.assertEqual(replies, {'run_seq': 0})
            self.assertNotIn('errors', status)
            self.assertEqual(sim.close(), 0)
            self.assertEqual([led for _, led in sim.led_changes()], [5, 0])

    @unittest.skipUnless(sys.platform == 'linux', 'needs all of 127.0.0.0/8 on the loopback')
    def test_listen_address(self):
        with simulator('--listen', '127.0.0.2') as sim:
            self.assertEqual(sim.address, '127.0.0.2')
            self.assertEqual(sim.request({'are_you_real': 0})[0], {'are_you_real': 'simulation'})
            with self.assertRaises(ConnectionRefusedError):
                sim.connect('127.0.0.1')
            self.assertEqual(sim.close(), 0)

    def test_missing_memory_file_is_named(self):
        with TemporaryDirectory(prefix='marga-sim-test-') as scratch:
            missing = str(Path(scratch) / 'no-such-file')
            result = run_outside_server('--port', '0', '--mem-file', missing)
        self.assertEqual(result.returncode, 1)
        self.assertIn(missing, result.stderr)

    def test_usage(self):
        result = run_outside_server('--help')
        self.assertEqual(result.returncode, 0)
        for option in (TX_STREAMING, '--max-request-mib', '--listen', '--port', '--mem-file',
                       '--max-sim-cycles'):
            self.assertIn(option, result.stdout)
        for options in (['--no-such-option'], ['--port'], ['--port', '65536'], ['--port', 'x'],
                        ['--max-request-mib', '31'], ['--max-request-mib', '161'],
                        ['--max-sim-cycles', '-1']):
            result = run_outside_server(*options)
            self.assertEqual(result.returncode, 2, options)
            self.assertNotRegex(result.stderr, r'Listening on [0-9.]+:\d+', options)


@unittest.skipUnless(MARGA_SIM.exists(), f'{MARGA_SIM} is not built')
class SimulatedTimeLimitTests(unittest.TestCase):
    PROGRAM = pack([leds(5), wait(1_000_000), leds(0), FINISH])

    def test_default_limit_is_not_reached(self):
        with simulator() as sim:
            replies, status = sim.request({'run_seq': self.PROGRAM})
            self.assertEqual(replies, {'run_seq': 0})
            self.assertNotIn('errors', status)
            self.assertEqual(sim.close(), 0)
            self.assertEqual([led for _, led in sim.led_changes()], [5, 0])

    def test_default_limit_leaves_room_for_the_native_smoke_program(self):
        # NativeFixtureSmoke in test_tx_stream.py programs 28,835,374 ticks. The fixed limit
        # that marga_sim used to have, 20 million cycles, cut that run short.
        usage = run_outside_server('--help').stdout
        default = int(re.search(r'--max-sim-cycles .*\(default (\d+)\)', usage)[1])
        self.assertGreaterEqual(default, 2 * 28_835_374)

    def test_reaching_the_limit_is_an_error_in_every_reply(self):
        with simulator('--max-sim-cycles', '400000') as sim:
            for commands in ({'run_seq': self.PROGRAM}, {'regstatus': 0}):
                _, status = sim.request(commands)
                (error,) = [message for message in status.get('errors', [])
                            if 'simulated-time limit' in message]
                self.assertIn('400000 clock cycles', error)
            self.assertEqual(sim.close(), 3)
            self.assertIn('simulated-time limit of 400000 clock cycles reached', sim.stderr)
            # One report, not one complaint per bus access.
            self.assertEqual(sim.stderr.count('simulated-time limit'), 1)
            self.assertLess(len(sim.stdout), 4096)
            # The LED went on; the WAIT that follows could not complete.
            self.assertEqual([led for _, led in sim.led_changes()], [5])

    def test_no_sample_is_read_from_a_stopped_model(self):
        # The receiver model copies the TX0 outputs into its samples, so every pair it
        # produces here is the same non-zero pair, one every 20 cycles. A stopped model
        # reads as zero: a pair read across the limit would differ. Whether the limit
        # falls inside the read of a pair depends on the cycle, hence several limits.
        program = pack([output(5, 0x1234), output(6, 0x2345), output(3, 20),
                        output(16, 0x040), wait(40), output(16, 0x050), output(16, 0x040),
                        output(16, 0x140), wait(1_000_000), output(16, 0), FINISH])
        for limit in range(300_000, 300_200, 37):
            with self.subTest(limit=limit), simulator('--max-sim-cycles', str(limit)) as sim:
                replies, status = sim.request({'run_seq': program})
                self.assertIn('simulated-time limit', ' '.join(status['errors']))
                samples = replies['run_seq']
                self.assertGreater(len(samples['rx0_i']), 14_000)
                self.assertEqual(set(zip(samples['rx0_i'], samples['rx0_q'])),
                                 {(0x12340000, 0x23450000)})
                self.assertEqual(sim.close(), 3)

    def test_halt_fails_when_the_model_stops_while_it_waits(self):
        # The FSM is in a WAIT that outlasts the limit. halt_and_reset keeps its stop request
        # up and polls the state, which runs the model into its limit. A stopped model reads
        # as zero, and state zero is IDLE: that must not pass for an FSM that has halted.
        with simulator('--max-sim-cycles', '400000') as sim:
            sim.request({'mar_mem': pack([wait(1_000_000), leds(5), FINISH])})
            sim.request({'ctrl': 1})
            sim.request({'regstatus': 0})  # a few bus accesses, for the FSM to get going
            replies, status = sim.request({'regstatus': 0})
            self.assertEqual(replies['regstatus'][0] >> 24, 3)  # COUNTDOWN: inside the WAIT
            self.assertNotIn('errors', status)
            replies, status = sim.request({'halt_and_reset': 0})
            self.assertIs(replies['halt_and_reset'], False)
            self.assertEqual(len([message for message in status['errors'] if 'halt: FSM did not stop' in message]), 1)
            self.assertEqual(len([message for message in status['errors'] if 'simulated-time limit' in message]), 1)
            self.assertEqual(sim.close(), 3)
            self.assertEqual(sim.led_changes(), [])


@unittest.skipUnless(MARGA_SIM.exists(), f'{MARGA_SIM} is not built')
class TxStreamingTests(unittest.TestCase):
    def assert_no_error_but_park(self, status):
        errors = status.get('errors', [])
        self.assertEqual([message for message in errors if message != PARK_ERROR], [])

    def test_off_without_the_flag(self):
        with simulator() as sim:
            replies, status = sim.request({'resident_tx_modes': 0})
            self.assertNotIn('resident_tx_modes', replies)
            self.assertIn('not all client commands were understood', status['errors'])
            with sim.connect() as sock, self.assertRaises(TxStreamError):
                query_tx_stream(sock)
            self.assertEqual(sim.close(), 0)

    def test_flag_advertises_both_protocols_and_runs_a_program(self):
        with simulator(TX_STREAMING) as sim:
            with sim.connect() as sock:
                capabilities = query_tx_stream(sock)
            with sim.connect() as sock:
                ring = query_tx_stream(sock, prefer_ring=True)
            self.assertEqual((capabilities.protocol, ring.protocol), ('TXS1', 'TXS2'))
            self.assertTrue(capabilities.idle)
            program = [leds(1), output(16, 0x140), wait(60_000), output(16, 0), leds(0), FINISH]
            with sim.connect() as sock:
                result = run_tx_stream(sock, pack(program), capabilities=capabilities)
            self.assert_no_error_but_park(result.status)
            self.assertEqual(result.client_errors, ())
            # The receiver model produces one pair every 600 cycles until a rate is strobed in.
            self.assertEqual(result.verified_pairs, (100, 0))
            self.assertEqual(sim.close(), 0)
            (on, _), (off, _) = sim.led_changes()
            self.assertEqual(off - on, ticks_of(program[:4]))

    # Two WAITs before the tail: the refill deadline stops moving when the FPGA enters the
    # last committed one. The receiver is on during that WAIT, so the first Rx chunk (4096
    # pairs, 600 cycles apart) marks a known moment of simulated time, 2.46 M cycles into it.
    PREFIX = [0] * 128
    PREFIX[0] = leds(1)
    PREFIX[32] = wait(3_200_000)
    PREFIX[110] = output(16, 0x140)
    PREFIX[112] = wait(4_000_000)
    TAIL = [leds(3), wait(1000), output(16, 0), leds(0), FINISH]

    def stream_with_tail(self, sim, tail):
        with sim.connect() as sock:
            capabilities = query_tx_stream(sock)
        with sim.connect() as sock:
            return run_tx_stream(sock, pack(self.PREFIX), tail=tail, capabilities=capabilities,
                                 capacity_words=len(self.PREFIX) + len(self.TAIL), on_rx=self.on_rx)

    def setUp(self):
        self.first_rx = Event()
        self.on_rx = lambda index, samples: self.first_rx.set()

    def test_refill_is_on_time_while_simulated_fpga_time_remains(self):
        # The tail leaves when the first Rx chunk arrives: about half a second of wall time
        # after the FPGA entered its last committed WAIT, which lasts 33 ms on the board, but
        # with 1.5 M cycles (12 ms) of simulated FPGA time still committed.
        def tail():
            if not self.first_rx.wait(30):
                raise RuntimeError('No Rx arrived while the tail was withheld.')
            yield pack(self.TAIL)

        with simulator(TX_STREAMING) as sim:
            result = self.stream_with_tail(sim, tail())
            self.assert_no_error_but_park(result.status)
            self.assertEqual(result.client_errors, ())
            self.assertEqual(sim.close(), 0)
            changes = sim.led_changes()
            self.assertEqual([led for _, led in changes], [1, 3, 0])
            # The first tail word executes right after the last prefix word: no gap.
            self.assertEqual(changes[1][0] - changes[0][0], ticks_of(self.PREFIX))

    def test_refill_is_late_when_simulated_fpga_time_runs_out(self):
        released = Event()

        def tail():
            released.wait(30)
            yield from ()

        with simulator(TX_STREAMING) as sim:
            try:
                result = self.stream_with_tail(sim, tail())
            finally:
                released.set()
            errors = result.status['errors']
            (error,) = [message for message in errors if 'refill deadline' in message]
            self.assertIn('missed the committed FPGA refill deadline', error)
            # The receiver ran until the server stopped the FPGA, so the host was not silent:
            # this is the refill rule, not the host-activity lease.
            self.assertTrue(self.first_rx.is_set())
            self.assertNotIn('TX streaming host activity timed out', errors)
            replies, _ = sim.request({'regstatus': 0})
            self.assertEqual(replies['regstatus'][0] >> 24, 0)
            self.assertEqual(sim.close(), 0)
            changes = sim.led_changes()
            # No tail output; the server parked the outputs once the committed WAIT had ended.
            self.assertEqual([led for _, led in changes], [1, 0])
            self.assertGreaterEqual(changes[1][0] - changes[0][0], ticks_of(self.PREFIX))


if __name__ == '__main__':
    def loopback_only(event, details):
        if event == 'socket.connect' and not str(details[1][0]).startswith('127.'):
            raise RuntimeError('The marga_sim tests allow only local sockets.')

    sys.addaudithook(loopback_only)
    unittest.main()
