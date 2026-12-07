"""Exercise the MaRCoS TX streaming transport on local sockets only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import socket
import struct
import sys
from threading import Event
import unittest

import msgpack

from marcos_client.tx_stream import TxStreamCancelled, TxStreamIncomplete, TxStreamRejected, query_tx_stream, run_tx_stream


VERSION = 65543
PARK = [0x00088000, 0x00098000, 0x000A8000, 0x000B8000]
BEGIN = struct.Struct('>4s16sII4I')
FRAME = struct.Struct('>4sII')
READY = struct.Struct('>4s16sIQ')
FINISH = struct.pack('<I', 0x01000000)
PREFIX = struct.pack('<2I', 0x02000001, 0)
R0 = {'rx0_i': [1, 2], 'rx0_q': [-1, -2]}


def exact(sock, size):
    result = bytearray()
    while len(result) < size:
        part = sock.recv(size - len(result))
        if not part:
            raise AssertionError('The client closed before the expected frame.')
        result.extend(part)
    return result


def frame(sock, *, skip_ping=False):
    kind, offset, count = FRAME.unpack(exact(sock, FRAME.size))
    while skip_ping and kind == b'PING':
        kind, offset, count = FRAME.unpack(exact(sock, FRAME.size))
    payload = exact(sock, count * 4) if kind == b'DATA' else b''
    return kind, offset, count, payload


def emit(sock, *packets):
    sock.sendall(b''.join(msgpack.packb(packet, use_bin_type=True) for packet in packets))


def terminal(*errors):
    return [128, 1, 0, VERSION, {'run_seq': 0, 'set_gpa_zero_words': 0}, {'errors': list(errors)}]


@contextmanager
def local_peer(behavior):
    client, server = socket.socketpair()
    with client, server, ThreadPoolExecutor(max_workers=1) as pool:
        server.settimeout(3)
        task = pool.submit(behavior, server)
        try:
            yield client
        finally:
            client.close()
            task.result(timeout=4)


class TransportTests(unittest.TestCase):
    def handshake(self, sock, *, complete, start=True):
        magic, token, capacity, admitted, *park = BEGIN.unpack(exact(sock, BEGIN.size))
        self.assertEqual((magic, park), (b'TXS1', PARK))
        self.assertEqual(admitted, 3 if complete else 2)
        self.assertGreaterEqual(capacity, admitted)
        self.assertEqual(frame(sock), (b'DATA', 0, 2, PREFIX))
        if complete:
            self.assertEqual(frame(sock), (b'FINL', 2, 0, b''))
        sock.sendall(READY.pack(b'RDYG', token, admitted, 6_250_000))
        if start:
            self.assertEqual(exact(sock, 20), b'STRT' + token)
        return token

    def test_capability_probe(self):
        def server(sock):
            decoder = msgpack.Unpacker(raw=False)
            while True:
                decoder.feed(sock.recv(4096))
                request = next(decoder, None)
                if request is not None:
                    break
            self.assertEqual(request[:4], [0, 0, 0, VERSION])
            self.assertEqual(set(request[4]), {'resident_tx_modes', 'regstatus', 'regrd'})
            general = {'protocol': 'TXS1', 'max_words': 16_777_216, 'max_frame_words': 16384,
                       'min_start_ticks': 6_250_000, 'park_words': PARK}
            emit(sock, [128, 1, 0, VERSION, {'resident_tx_modes': {'version': 1, 'general': general},
                                           'regstatus': [0], 'regrd': 0}, {}])

        with local_peer(server) as sock:
            caps = query_tx_stream(sock)
        self.assertTrue(caps.idle)
        self.assertEqual(caps.park_words, tuple(PARK))
        self.assertEqual(caps.max_frame_words, 16384)

    def test_complete_preload_validates_both_rx_lanes(self):
        def server(sock):
            self.handshake(sock, complete=True)
            packet = msgpack.packb([3, 0, R0 | {'rx1_i': [3], 'rx1_q': [-3]}])
            sock.sendall(packet[:5])
            sock.sendall(packet[5:])
            emit(sock, [3, 1, {'rx1_i': [4], 'rx1_q': [-4]}], terminal())
            self.assertEqual(sock.recv(1), b'')

        received = []
        with local_peer(server) as sock:
            result = run_tx_stream(sock, PREFIX + FINISH, expected_pairs=(2, 2),
                              on_rx=lambda index, data: received.append((index, data)))
        self.assertTrue(result.completed)
        self.assertEqual(result.verified_pairs, (2, 2))
        self.assertEqual([index for index, _ in received], [0, 1])

    def test_incremental_producer_can_wait_for_first_rx(self):
        first = Event()

        def tail():
            if not first.wait(2):
                raise AssertionError('No Rx reached the callback during instruction production.')
            yield struct.pack('<I', 0)
            yield FINISH

        def server(sock):
            self.handshake(sock, complete=False)
            emit(sock, [3, 0, R0])
            self.assertEqual(frame(sock, skip_ping=True), (b'DATA', 2, 1, bytes(4)))
            self.assertEqual(frame(sock, skip_ping=True), (b'FINL', 3, 0, b''))
            emit(sock, terminal())

        with local_peer(server) as sock:
            result = run_tx_stream(sock, PREFIX, tail=tail(), capacity_words=4, expected_pairs=(2, 0),
                              on_rx=lambda *_: first.set())
        self.assertTrue(result.completed)
        self.assertEqual(result.ready.admitted_words, 2)

    def test_ready_with_wrong_token_never_starts(self):
        def server(sock):
            _, token, _, admitted, *_ = BEGIN.unpack(exact(sock, BEGIN.size))
            self.assertEqual(frame(sock)[0], b'DATA')
            self.assertEqual(frame(sock)[0], b'FINL')
            bad = bytes([token[0] ^ 1]) + token[1:]
            sock.sendall(READY.pack(b'RDYG', bad, admitted, 0))
            self.assertEqual(sock.recv(1), b'')

        with local_peer(server) as sock, self.assertRaisesRegex(TxStreamRejected, 'Ready did not confirm'):
            run_tx_stream(sock, PREFIX + FINISH)

    def test_device_refusal_is_a_pre_start_error(self):
        def server(sock):
            exact(sock, BEGIN.size)
            self.assertEqual(frame(sock)[0], b'DATA')
            self.assertEqual(frame(sock)[0], b'FINL')
            reason = b'TX streaming requires an idle FPGA before Ready'
            sock.sendall(b'ERRG' + struct.pack('>I', len(reason)) + reason)
            self.assertEqual(sock.recv(1), b'')

        with local_peer(server) as sock, self.assertRaisesRegex(TxStreamRejected, 'idle FPGA'):
            run_tx_stream(sock, PREFIX + FINISH)

    def test_cancel_after_ready_never_starts(self):
        canceled = Event()

        def server(sock):
            self.handshake(sock, complete=True, start=False)
            self.assertEqual(frame(sock), (b'CANC', 0, 0, b''))
            self.assertEqual(sock.recv(1), b'')

        with local_peer(server) as sock, self.assertRaisesRegex(TxStreamCancelled, 'before Start'):
            run_tx_stream(sock, PREFIX + FINISH, cancel=canceled, on_ready=lambda _: canceled.set())

    def test_cancel_during_stream_has_a_terminal_and_verified_prefix(self):
        canceled = Event()

        def tail():
            if not canceled.wait(2):
                yield FINISH

        def server(sock):
            self.handshake(sock, complete=False)
            emit(sock, [3, 0, R0])
            self.assertEqual(frame(sock, skip_ping=True), (b'CANC', 0, 0, b''))
            emit(sock, terminal('TX streaming Cancel received'))

        with local_peer(server) as sock:
            result = run_tx_stream(sock, PREFIX, tail=tail(), capacity_words=4, expected_pairs=(100, 0),
                              cancel=canceled, on_rx=lambda *_: canceled.set())
        self.assertFalse(result.completed)
        self.assertEqual(result.verified_pairs, (2, 0))
        self.assertEqual(result.status['errors'], ['TX streaming Cancel received'])
        self.assertFalse(result.client_errors)

    def test_rx_errors_leave_a_verified_prefix_and_do_not_retry_start(self):
        for invalid in ([3, 0, R0], [3, 1, {'rx0_i': [3], 'rx0_q': []}], [3, 1, R0], None):
            with self.subTest(invalid=invalid):
                def server(sock):
                    self.handshake(sock, complete=True)
                    emit(sock, [3, 0, R0])
                    if invalid is not None:
                        emit(sock, invalid)
                    sock.shutdown(socket.SHUT_WR)
                    self.assertEqual(sock.recv(1), b'')

                with local_peer(server) as sock, self.assertRaises(TxStreamIncomplete) as raised:
                    run_tx_stream(sock, PREFIX + FINISH, expected_pairs=(2, 0))
                self.assertEqual(raised.exception.verified_pairs, (2, 0))

    def test_success_terminal_with_missing_expected_samples_is_incomplete(self):
        def server(sock):
            self.handshake(sock, complete=True)
            emit(sock, [3, 0, R0], terminal())

        with local_peer(server) as sock:
            result = run_tx_stream(sock, PREFIX + FINISH, expected_pairs=(3, 0))
        self.assertFalse(result.completed)
        self.assertIn('incomplete receive count', result.client_errors[0])

    def test_faulty_tail_closes_its_write_side_and_keeps_server_terminal(self):
        def server(sock):
            self.handshake(sock, complete=False)
            emit(sock, [3, 0, R0])
            self.assertEqual(frame(sock, skip_ping=True), (b'DATA', 2, 1, bytes(4)))
            self.assertEqual(sock.recv(1), b'')
            emit(sock, terminal('TX streaming host connection closed'))

        with local_peer(server) as sock:
            result = run_tx_stream(sock, PREFIX, tail=[bytes(4)], capacity_words=4)
        self.assertFalse(result.completed)
        self.assertEqual(result.verified_pairs, (2, 0))
        self.assertIn('without FINISH', result.client_errors[0])

    def test_park_mismatch_is_rejected_without_writing(self):
        def server(sock):
            self.assertEqual(sock.recv(1), b'')

        with local_peer(server) as sock, self.assertRaisesRegex(TxStreamRejected, 'park words differ'):
            run_tx_stream(sock, PREFIX + FINISH, park_words=(0, 0, 0, 0))


@unittest.skipUnless(os.environ.get('MARCOS_TX_STREAM_NATIVE_PORT'), 'Requires a running native localhost fixture.')
class NativeFixtureSmoke(unittest.TestCase):
    def test_native_precompiled_and_incremental_program(self):
        address = ('127.0.0.1', int(os.environ['MARCOS_TX_STREAM_NATIVE_PORT']))
        with socket.create_connection(address, timeout=3) as sock:
            capabilities = query_tx_stream(sock)
        self.assertTrue(capabilities.idle)

        short = (0x83000200, 0x020000d9, 0x8f000009, 0x90000140,
                 0x02000000 | (63 * 512 + 256), 0x90000000, 0x8f000000, 0x01000000)
        with socket.create_connection(address, timeout=3) as sock:
            result = run_tx_stream(sock, struct.pack('<8I', *short), capabilities=capabilities, expected_pairs=(64, 0))
        self.assertTrue(result.completed, result)

        prefix = [0] * 128
        prefix[:5] = [0x83000200, 0x8f000007, 0x90000140, 0x02000000 | (6143 * 512 + 256), 0x90000000]
        prefix[32] = prefix[112] = 0x02000000 | 12_288_000
        later = [0] * (65_536 - len(prefix) + 32)
        later.extend([0x8f000003, 0x90000140, 0x02000000 | (2047 * 512 + 256), 0x90000000,
                      0x8f000000, 0x01000000])
        first = Event()
        samples = []

        def tail():
            if not first.wait(3):
                raise RuntimeError('No Rx arrived while the native tail was withheld.')
            yield struct.pack(f'<{len(later)}I', *later)

        def receive(index, raw):
            samples.extend(raw['rx0_i'])
            self.assertEqual([value & 0xFFFFFFFF for value in raw['rx0_q']],
                             [(-value) & 0xFFFFFFFF for value in raw['rx0_i']])
            first.set()

        with socket.create_connection(address, timeout=3) as sock:
            result = run_tx_stream(sock, struct.pack('<128I', *prefix), tail=tail(), capabilities=capabilities,
                              capacity_words=len(prefix) + len(later), expected_pairs=(8192, 0), on_rx=receive)
        self.assertTrue(result.completed, result)
        self.assertEqual(samples, list(range(1, 8193)))


if __name__ == '__main__':
    def loopback_only(event, details):
        if event == 'socket.connect' and details[1][0] not in ('127.0.0.1', '::1'):
            raise RuntimeError('TX streaming tests allow only local sockets.')

    sys.addaudithook(loopback_only)
    unittest.main()
