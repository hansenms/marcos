"""Build and exercise an offline TX streaming loopback conformance fixture.

From the MaRCoS checkout, with Zig and Python 3.10+ and msgpack installed:

    python3 server/tests/check_tx_stream.py --output tx-stream-check.json

The test uses synthetic instructions and samples. It does not open hardware.
"""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import msgpack


LOOPBACK = '127.0.0.1'
VERSION = 0
ARM_TEST_RING_WORDS = 2 * 65536


def receive(sock: socket.socket, decoder: msgpack.Unpacker) -> list:
    while True:
        try:
            return next(decoder)
        except StopIteration:
            data = sock.recv(65536)
            if not data:
                raise ConnectionError("MaRCoS closed before sending its reply")
            decoder.feed(data)


def exact(sock, count):
    buffer = bytearray()
    while len(buffer) < count:
        part = sock.recv(count - len(buffer))
        if not part:
            raise EOFError('Loopback peer closed early')
        buffer.extend(part)
    return bytes(buffer)


def request(sock, index, commands, *, packet=0, streaming=False):
    sock.sendall(msgpack.packb([packet, index, {'stream_response': True} if streaming else 0,
                               VERSION, commands], use_bin_type=True))


def control(port, commands, packet=0):
    with socket.create_connection((LOOPBACK, port), timeout=15) as sock:
        request(sock, 0, commands, packet=packet)
        reply = receive(sock, msgpack.Unpacker(raw=False))
        assert reply[:4] == [128, 1, 0, VERSION] and not reply[5].get('errors')
        return reply[4]


def sized_legacy_request(port, size, *, accepted):
    # Use a status command with a synthetic binary argument. This exercises the
    # complete MessagePack request without running an instruction program.
    prefix = msgpack.packb([0, 0, 0, VERSION, {'are_you_real': None}], use_bin_type=True)[:-1]
    payload_size = size - len(prefix) - 5  # BIN32 type byte and length
    block = bytes(1024**2)
    with socket.create_connection((LOOPBACK, port), timeout=15) as sock:
        try:
            sock.sendall(prefix + struct.pack('>BI', 0xC6, payload_size) + block)
            remaining = payload_size - len(block)
            while remaining:
                count = min(remaining, len(block))
                sock.sendall(block[:count])
                remaining -= count
            if accepted:
                reply = receive(sock, msgpack.Unpacker(raw=False))
                assert reply[:4] == [128, 1, 0, VERSION] and not reply[5].get('errors'), reply
                assert reply[4]['are_you_real'] == 'simulation', reply
            else:
                assert not sock.recv(1), f'{size}-byte request received a reply'
        except (BrokenPipeError, ConnectionResetError):
            if accepted:
                raise


def check_request_limit(port, log_path, limit_mib):
    limit = limit_mib * 1024**2
    marker = 'Parsing the MPack tree failed: mpack_error_too_big'
    rejected_before = log_path.read_text().count(marker)
    sized_legacy_request(port, limit, accepted=True)
    sized_legacy_request(port, limit + 1, accepted=False)
    assert log_path.read_text().count(marker) == rejected_before + 1
    assert control(port, {'are_you_real': 0})['are_you_real'] == 'simulation'
    return {'accepted_request_bytes': limit, 'rejected_request_bytes': limit + 1}


def deny_remote(event, data):
    if event == 'socket.connect' and data[1][0] != LOOPBACK:
        raise RuntimeError('The TX streaming regression permits only localhost connections')


def legacy(port, program, expected):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        decoder = msgpack.Unpacker(raw=False, max_buffer_size=8 * 1024**2)
        request(sock, 0, {'run_seq': program}, streaming=True)
        replies = iter(lambda: receive(sock, decoder), None)
        result = read_rx(replies)
        assert not result['status'].get('errors'), result
        assert result['raw_pairs'] == expected, result
        request(sock, 1, {'are_you_real': 0, 'regstatus': 0})
        reply = receive(sock, decoder)
        assert reply[:4] == [128, 2, 0, VERSION]
        assert reply[4]['are_you_real'] == 'simulation' and reply[4]['regstatus'][0] >> 24 == 0
    return result


FINISH = 0x01000000
RING_WORDS = 65_536
FRAME_WORDS = 1024
PARK_WORDS = (0x00088000, 0x00098000, 0x000A8000, 0x000B8000)
BEGIN = struct.Struct('>4s16sII4I')
READY = struct.Struct('>4s16sIQ')
RING_READY = struct.Struct('>4s16sIQQI')
FRAME = struct.Struct('>4sII')


def wait(ticks):
    assert 0 < ticks <= 0xFFFFFF
    return 0x02000000 | ticks


def output(buffer, value):
    return 0x80000000 | (buffer << 24) | value


def rx_gate(pairs):
    # Put the gate's falling edge between the last desired sample and the
    # next one. This leaves slack for the decoder's output pipeline.
    return [output(16, 0x140), wait((pairs - 1) * 512 + 256), output(16, 0)]


@dataclass(frozen=True)
class Program:
    words: tuple[int, ...]
    admission: int
    windows: int
    pairs: int

    @property
    def machine_code(self):
        return struct.pack(f'<{len(self.words)}I', *self.words)


def programs():
    prefix = [0] * 128
    prefix[:5] = [output(3, 512), output(15, 7), *rx_gate(6144)]
    # Leave the guard room after the first WAIT. The server conservatively
    # drops timing before PC + 9, so the later WAIT still gives it headroom.
    prefix[32] = prefix[112] = wait(12_288_000)
    tail = [0] * (RING_WORDS - len(prefix) + 32)
    tail.extend([output(15, 3), *rx_gate(2048), output(15, 0), FINISH])
    wrapped = Program(tuple(prefix + tail), len(prefix), 2, 8192)

    short_words = (output(3, 512), wait(217), output(15, 9), *rx_gate(64),
                   output(15, 0), FINISH)
    short = Program(short_words, len(short_words), 1, 64)
    return short, wrapped


def arm_ring_program(buffer_words, *, initial_rx):
    # Three complete trips across the smaller fixture ring. Timed control
    # updates differ by position so wrapped/reused data cannot hide corruption.
    words = [0] * (3 * buffer_words + 373)
    words[:2] = [output(3, 512), output(15, 7)]
    if initial_rx:
        words[2:5] = rx_gate(6144)
    for position in range(32, len(words) - 7, 8192):
        section = position // 8192
        words[position:position + 2] = [wait(3_000_000 + 1000 * section), output(15, 23 + section)]
    words[-6:] = [output(15, 3), *rx_gate(2048), output(15, 0), FINISH]
    # The silent case begins just shy of a boundary, and waits for the
    # first credit before even attempting to cross it.
    admission = buffer_words if initial_rx else buffer_words - 17
    return Program(tuple(words), admission, 2 if initial_rx else 1, 8192 if initial_rx else 2048)


class Session:
    """Minimal independent writer for sending both valid and intentionally invalid frames."""

    def __init__(self, sock, program, *, park_words=PARK_WORDS, max_words=None, ring_words=None):
        self.sock, self.program = sock, program
        self.token = uuid4().bytes
        self.cursor = 0
        self.decoder = msgpack.Unpacker(raw=False, max_buffer_size=8 * 1024**2)
        self.capacity = len(program.words) if max_words is None else max_words
        self.ring_words = ring_words
        self.limit = self.capacity if ring_words is None else min(self.capacity, ring_words)
        self.credits = []
        self.credit_stalls = 0
        self.frame_wraps = 0
        self.final_sent = False
        magic = b'TXS1' if ring_words is None else b'TXS2'
        sock.sendall(BEGIN.pack(magic, self.token, self.capacity, program.admission, *park_words))

    def frame(self, kind, offset=0, count=0, data=b''):
        self.sock.sendall(FRAME.pack(kind, offset, count) + data)

    def data_through(self, end):
        assert self.cursor <= end < len(self.program.words) and end <= self.limit
        while self.cursor < end:
            words = self.program.words[self.cursor:min(self.cursor + FRAME_WORDS, end)]
            self.frame(b'DATA', self.cursor, len(words), struct.pack(f'<{len(words)}I', *words))
            cursor = self.cursor + len(words)
            if self.ring_words is not None and (cursor - 1) // self.ring_words > self.cursor // self.ring_words:
                self.frame_wraps += 1
            self.cursor = cursor

    def finish(self):
        assert not self.final_sent and self.cursor == len(self.program.words) - 1 < self.limit
        self.frame(b'FINL', self.cursor)
        self.final_sent = True

    def preload(self):
        self.data_through(min(self.program.admission, len(self.program.words) - 1))
        if self.program.admission == len(self.program.words):
            self.finish()

    def ready(self):
        magic = exact(self.sock, 4)
        if magic == b'ERRG':
            raise AssertionError(f'Admission rejected unexpectedly: {admission_error(self.sock)}')
        layout = READY if self.ring_words is None else RING_READY
        reply = layout.unpack(magic + exact(self.sock, layout.size - len(magic)))
        assert reply[:3] == (b'RDYG', self.token, self.program.admission), reply
        if self.ring_words is not None:
            prefix_ticks, fpga_ticks, limit = reply[3:]
            assert 0 < fpga_ticks <= prefix_ticks, reply
            assert limit == self.limit and limit >= self.cursor, reply
            if self.program.admission < len(self.program.words) or self.program.admission > 65_531:
                assert fpga_ticks >= 6_250_000, reply
        return reply[3]

    def start(self, token=None):
        self.sock.sendall(b'STRT' + (self.token if token is None else token))

    def replies(self, *, on_credit=None):
        while True:
            reply = receive(self.sock, self.decoder)
            if reply[0] == 'tx_credit':
                assert self.ring_words is not None
                assert len(reply) == 3 and reply[1] == self.token and type(reply[2]) is int, reply
                limit = reply[2]
                # Grant only reclaimed ARM space and monotonic progress to the
                # same acquisition. The writer may already have more in flight.
                assert self.limit < limit <= min(self.capacity, self.cursor + self.ring_words), reply
                self.limit = limit
                self.credits.append(limit)
                if on_credit is not None:
                    on_credit()
                continue
            yield reply
            if reply[0] != 3:
                return


def admission_error(sock):
    length = struct.unpack('>I', exact(sock, 4))[0]
    assert 0 < length <= 4096
    return exact(sock, length).decode('utf-8')


def check_idle(port):
    assert control(port, {'regstatus': 0})['regstatus'][0] >> 24 == 0


def read_rx(replies, *, after_first_rx=None):
    packets = pairs = 0
    for reply in replies:
        if reply[0] != 3:
            assert reply[:4] == [128, 1, 0, VERSION] and reply[4].get('run_seq') == 0, reply
            return {'rx_packets': packets, 'raw_pairs': pairs, 'status': reply[5]}
        index, samples = reply[1:]
        assert index == packets and set(samples) == {'rx0_i', 'rx0_q'}, reply[:2]
        assert len(samples['rx0_i']) > 0
        for i, q in zip(samples['rx0_i'], samples['rx0_q'], strict=True):
            pairs += 1
            assert i == pairs and (i + q) & 0xFFFFFFFF == 0, (index, pairs, i, q)
        packets += 1
        if packets == 1 and after_first_rx is not None:
            after_first_rx()
    raise AssertionError('The acquisition ended without a terminal reply')


def general(port, program, action='complete', *, max_words=None):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, max_words=max_words)
        session.preload()
        ticks = session.ready()
        if program.admission < len(program.words):
            assert ticks >= 6_250_000, ticks
        session.start()
        first_rx_before_tail = False

        def while_receiving():
            nonlocal first_rx_before_tail
            assert session.cursor == program.admission
            first_rx_before_tail = True
            if action == 'complete':
                session.data_through(len(program.words) - 1)
                session.finish()
            elif action == 'cancel':
                session.frame(b'CANC')
            elif action == 'bad_offset':
                session.frame(b'DATA', session.cursor - 1, 1, struct.pack('<I', 0))
            else:
                # Withhold the next piece until the server stops this run.
                assert action == 'late'

        hook = while_receiving if program.admission < len(program.words) else None
        done = Event()

        def ping_during_late_refill():
            while not done.is_set():
                try:
                    session.frame(b'PING')
                except OSError:
                    return
                done.wait(0.25)

        # A late refill should trip the instruction reserve while the host
        # remains responsive. Only this worker writes during the late case.
        heartbeats = Thread(target=ping_during_late_refill, daemon=True) if action == 'late' else None
        if heartbeats is not None:
            heartbeats.start()
        try:
            result = read_rx(session.replies(), after_first_rx=hook)
        finally:
            done.set()
            if heartbeats is not None:
                heartbeats.join(timeout=1)
    if hook is not None:
        assert first_rx_before_tail, 'No Rx arrived while the tail was withheld'
    errors = result['status'].get('errors', [])
    if action == 'complete':
        assert not errors and result['raw_pairs'] == program.pairs, result
    else:
        expected = {'cancel': 'cancel', 'late': 'deadline', 'bad_offset': 'frame'}[action]
        assert any(expected in message.lower() for message in errors), result
        assert 0 < result['raw_pairs'] < program.pairs, result
    return result | {'admitted_words': program.admission, 'admitted_ticks': ticks,
                     'rx_before_final_tx': first_rx_before_tail and action == 'complete'}


def cyclic(port, program, buffer_words, *, initial_rx):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, ring_words=buffer_words)
        session.preload()
        ticks = session.ready()
        session.start()
        first_rx_before_tail = False

        def send_granted():
            if session.final_sent:
                return
            if initial_rx and not first_rx_before_tail:
                return
            session.data_through(min(session.limit, len(program.words) - 1))
            if session.limit == len(program.words):
                session.finish()
            else:
                assert session.cursor == session.limit
                session.credit_stalls += 1

        def first_rx():
            nonlocal first_rx_before_tail
            if initial_rx:
                assert session.cursor == program.admission == buffer_words
                assert not session.final_sent
                first_rx_before_tail = True
                send_granted()
            else:
                # The only programmed acquisition comes after all ARM wraps.
                assert session.cursor >= 3 * buffer_words

        result = read_rx(session.replies(on_credit=send_granted), after_first_rx=first_rx)
    assert not result['status'].get('errors'), result
    assert result['raw_pairs'] == program.pairs
    assert session.final_sent
    assert session.credits[-1] == len(program.words) and session.credit_stalls >= 2
    (statistics,) = [match for info in result['status']['infos'] if (match := re.fullmatch(
        r'TXS2 ARM peak buffered words: ([0-9]+), credit updates sent: ([0-9]+)', info,
    ))]
    peak_buffered, credit_updates = map(int, statistics.groups())
    assert program.admission <= peak_buffered <= buffer_words
    assert credit_updates == len(session.credits)
    if initial_rx:
        assert first_rx_before_tail
    else:
        assert session.frame_wraps > 0
    return result | {'admitted_words': program.admission, 'admitted_ticks': ticks,
                     'rx_before_final_tx': first_rx_before_tail,
                     'credit_updates': credit_updates, 'credit_stalls': session.credit_stalls,
                     'arm_peak_buffered_words': peak_buffered,
                     'frames_crossing_arm_boundary': session.frame_wraps}


def cyclic_refill_stall(port, program, buffer_words, *, partial_frame):
    # The first full lap must already have been reclaimed before a frame
    # reaching the next physical boundary can fit under an advertised credit.
    cutoff = 2 * buffer_words - 17
    frame_words = 34
    partial_bytes = 20 * 4 + 2
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, ring_words=buffer_words)
        session.preload()
        session.ready()
        session.start()
        waiting_for_tail = False
        sending_heartbeats = None
        heartbeat_count = 0
        done = Event()

        def ping():
            nonlocal heartbeat_count
            session.frame(b'PING')
            heartbeat_count += 1

        def heartbeat():
            while not done.wait(0.01):
                try:
                    ping()
                except OSError:
                    return

        def feed_until_stall():
            nonlocal waiting_for_tail, sending_heartbeats
            if waiting_for_tail:
                return
            session.data_through(min(session.limit, cutoff))
            if session.cursor != cutoff or session.limit < cutoff + frame_words:
                return
            waiting_for_tail = True
            ping()
            if partial_frame:
                words = program.words[cutoff:cutoff + frame_words]
                payload = struct.pack(f'<{frame_words}I', *words)
                assert (cutoff + partial_bytes // 4) // buffer_words > cutoff // buffer_words
                # PING would be parsed as DATA inside an unfinished payload.
                # Leave the socket open and deliberately send no other bytes.
                session.frame(b'DATA', cutoff, frame_words, payload[:partial_bytes])
            else:
                sending_heartbeats = Thread(target=heartbeat, daemon=True)
                sending_heartbeats.start()

        try:
            result = read_rx(session.replies(on_credit=feed_until_stall))
        finally:
            done.set()
            if sending_heartbeats is not None:
                sending_heartbeats.join(timeout=1)
    assert waiting_for_tail and session.cursor == cutoff and heartbeat_count > 0
    assert session.limit >= cutoff + frame_words
    assert result['raw_pairs'] == 6144, result
    assert any('refill deadline' in message or 'FINISH sentinel' in message
               for message in result['status']['errors']), result
    return result | {'last_complete_word': cutoff, 'heartbeat_frames_sent': heartbeat_count,
                     'partial_data_bytes_sent': partial_bytes if partial_frame else 0}


def reject_ring_admission(port, program, buffer_words):
    too_many = Program(program.words, buffer_words + 1, program.windows, program.pairs)
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        Session(sock, too_many, ring_words=buffer_words)
        assert exact(sock, 4) == b'ERRG'
        return {'rejected': admission_error(sock)}


def cyclic_over_credit(port, program, buffer_words):
    # The long initial WAIT keeps the FPGA from consuming across the whole
    # ring while the nonconforming sender puts an unchecked burst on the wire.
    words = program.words
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, ring_words=buffer_words)
        session.preload()
        session.ready()
        assert session.cursor == session.limit == buffer_words
        burst = bytearray(b'STRT' + session.token)
        for offset in range(session.cursor, len(words) - 1, FRAME_WORDS):
            payload = words[offset:min(offset + FRAME_WORDS, len(words) - 1)]
            burst.extend(FRAME.pack(b'DATA', offset, len(payload)))
            burst.extend(struct.pack(f'<{len(payload)}I', *payload))
        try:
            sock.sendall(burst)
        except (BrokenPipeError, ConnectionResetError):
            # A server rejecting the already delivered prefix may close its
            # input before the intentionally excess tail is fully sent.
            pass
        result = read_rx(session.replies())
    assert result['raw_pairs'] == 0
    assert any('DATA exceeds advertised credit' in message for message in result['status']['errors']), result
    return result


def cyclic_control_at_limit(port, program, buffer_words, *, invalid_finish=False):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, ring_words=buffer_words)
        session.preload()
        session.ready()
        assert session.cursor == session.limit == buffer_words
        if invalid_finish:
            # FINL consumes one instruction slot and cannot use the rounded
            # capacity before a grant, even when it is the only word missing.
            command = FRAME.pack(b'FINL', session.cursor, 0)
            expected_error = 'FINISH exceeds advertised credit'
        else:
            # Heartbeats and Cancel need no instruction slots.
            command = FRAME.pack(b'PING', 0, 0) + FRAME.pack(b'CANC', 0, 0)
            expected_error = 'Cancel received'
        sock.sendall(b'STRT' + session.token + command)
        result = read_rx(session.replies())
    assert result['raw_pairs'] == 0
    assert any(expected_error in message for message in result['status']['errors']), result
    return result


def cyclic_recovery(port, program, buffer_words):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program, ring_words=buffer_words)
        session.preload()
        session.ready()
        session.start()
        result = read_rx(session.replies())
    assert not result['status'].get('errors'), result
    assert result['raw_pairs'] == program.pairs and not session.credits
    return result


def reject_before_start(port, program, action):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        park = (0, *PARK_WORDS[1:]) if action == 'invalid_park' else PARK_WORDS
        session = Session(sock, program, park_words=park)
        if action == 'out_of_order':
            session.frame(b'DATA', 1, 1, struct.pack('<I', 0))
        elif action == 'invalid_final_offset':
            session.frame(b'FINL', 1)
        elif action == 'wrong_start_token':
            session.preload()
            session.ready()
            session.start(uuid4().bytes)
        elif action == 'ready_cancel':
            session.preload()
            session.ready()
            session.frame(b'CANC')
        else:
            assert action == 'invalid_park'
        assert exact(sock, 4) == b'ERRG', action
        message = admission_error(sock)
        if action == 'ready_cancel':
            assert 'cancel' in message.lower(), message
    return {'rejected': message}


def disconnect_before_start(port, program):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program)
        session.preload()
        session.ready()
    return {'disconnected_while_ready': True}


def disconnect_while_running(port, program):
    with socket.create_connection((LOOPBACK, port), timeout=12) as sock:
        session = Session(sock, program)
        session.preload()
        session.ready()
        session.start()
        first = receive(sock, session.decoder)
        assert first[:2] == [3, 0] and first[2]['rx0_i']
        assert session.cursor == program.admission
    return {'disconnected_after_first_rx': True}


def traces(log_path):
    trace = log_path.read_text()
    runs = [list(map(int, row.split())) for row in re.findall(r'^SIM_RUN (.+)$', trace, re.M)]
    parks = [int(word, 16) for word in re.findall(r'^SIM_GPA_ZERO (.+)$', trace, re.M)]
    return runs, parks


def word_digests(log_path):
    return re.findall(r'^SIM_WORD_DIGEST ([0-9a-f]{16})$', log_path.read_text(), re.M)


def program_digest(words):
    digest = 14695981039346656037
    for word in words:
        digest = ((digest ^ word) * 1099511628211) & ((1 << 64) - 1)
    return f'{digest:016x}'


def check(port, log_path):
    short, wrapped = programs()
    capabilities = control(port, {'resident_tx_modes': 0})['resident_tx_modes']
    assert capabilities['general'] == {
        'protocol': 'TXS1', 'max_words': 16_777_216, 'max_frame_words': 16_384,
        'min_start_ticks': 6_250_000, 'park_words': list(PARK_WORDS),
    }
    assert capabilities['general_ring'] == {
        **capabilities['general'], 'protocol': 'TXS2', 'max_words': 64 * 1024 * 1024,
        'buffer_words': ARM_TEST_RING_WORDS, 'max_prefill_words': 65_531,
    }
    legacy_park = [0x00100000, 0x02100000, 0x04100000, 0x07100000]
    assert control(port, {'set_gpa_zero_words': legacy_park})['set_gpa_zero_words'] == 0
    results = {}

    def run(label, action, *, program=None, streamed=False, stopped=False, active_ring_fault=False):
        prior_runs, prior_parks = traces(log_path)
        prior_digests = word_digests(log_path)
        result = action()
        check_idle(port)
        runs, parks = traces(log_path)
        actual = runs[len(prior_runs):]
        digests = word_digests(log_path)[len(prior_digests):]
        park_writes = parks[len(prior_parks):]
        assert park_writes == (list(PARK_WORDS) if streamed else []), (label, park_writes)
        if program is None:
            assert not actual and not digests, f'{label} unexpectedly started the FPGA model: {actual}'
        else:
            (trace,) = actual
            mode, decoded, committed, windows, pairs, halt_ticks, stop = trace
            assert mode == streamed and stop == stopped and halt_ticks > 0, (label, trace)
            if not stopped:
                assert (decoded, committed, windows, pairs) == (len(program.words), len(program.words),
                                                                  program.windows, program.pairs), (label, trace)
            elif active_ring_fault:
                frontier = result.get('last_complete_word', program.admission)
                assert 0 <= decoded <= committed <= frontier < len(program.words), (label, trace)
            else:
                assert 0 < decoded <= committed <= program.admission < len(program.words), (label, trace)
            (digest,) = digests
            assert digest == program_digest(program.words[:decoded]), (label, digest)
            result['model'] = trace
            result['decoder_word_digest'] = digest
            if streamed:
                result['modeled_park_writes'] = [f'{word:08x}' for word in park_writes]
        results[label] = result
        print(label, json.dumps(result), flush=True)
        return result

    def compare(label, program):
        whole = run(f'{label}_whole', lambda: legacy(port, program.machine_code, program.pairs), program=program)
        streamed = run(f'{label}_streamed', lambda: general(port, program), program=program, streamed=True)
        assert streamed['model'][1:] == whole['model'][1:], (whole, streamed)

    compare('short', short)
    compare('wrap', wrapped)
    assert results['wrap_streamed']['rx_before_final_tx']
    early_finish = run('final_below_advertised_limit', lambda: general(port, short, max_words=96),
                       program=short, streamed=True)
    assert early_finish['model'][1:] == results['short_whole']['model'][1:]
    for action in ('invalid_park', 'out_of_order', 'invalid_final_offset', 'wrong_start_token', 'ready_cancel'):
        run(action, lambda: reject_before_start(port, wrapped, action))
    run('disconnect_before_start', lambda: disconnect_before_start(port, wrapped))
    for action in ('cancel', 'late', 'bad_offset'):
        run(action, lambda: general(port, wrapped, action), program=wrapped, streamed=True, stopped=True)
    run('disconnect_while_running', lambda: disconnect_while_running(port, wrapped),
        program=wrapped, streamed=True, stopped=True)
    compare('recovery', short)
    for initial_rx in (True, False):
        program = arm_ring_program(ARM_TEST_RING_WORDS, initial_rx=initial_rx)
        label = 'arm_ring_overlap' if initial_rx else 'arm_ring_silent'
        whole = run(f'{label}_whole', lambda: legacy(port, program.machine_code, program.pairs), program=program)
        streamed = run(f'{label}_streamed', lambda: cyclic(port, program, ARM_TEST_RING_WORDS, initial_rx=initial_rx),
                       program=program, streamed=True)
        assert streamed['model'][1:] == whole['model'][1:], (whole, streamed)
    run('arm_ring_admission_overflow', lambda: reject_ring_admission(port, program, ARM_TEST_RING_WORDS))
    fault_program = Program((wait(0xFFFFFF),) + program.words[1:], ARM_TEST_RING_WORDS,
                            program.windows, program.pairs)
    run('arm_ring_credit_overflow', lambda: cyclic_over_credit(port, fault_program, ARM_TEST_RING_WORDS),
        program=fault_program, streamed=True, stopped=True, active_ring_fault=True)
    run('arm_ring_cancel_while_at_limit', lambda: cyclic_control_at_limit(port, fault_program, ARM_TEST_RING_WORDS),
        program=fault_program, streamed=True, stopped=True, active_ring_fault=True)
    finish_at_limit = Program(fault_program.words[:ARM_TEST_RING_WORDS] + (FINISH,), ARM_TEST_RING_WORDS, 0, 0)
    run('arm_ring_finish_without_credit',
        lambda: cyclic_control_at_limit(port, finish_at_limit, ARM_TEST_RING_WORDS, invalid_finish=True),
        program=finish_at_limit, streamed=True, stopped=True, active_ring_fault=True)
    stall_program = arm_ring_program(ARM_TEST_RING_WORDS, initial_rx=True)
    for partial_frame in (False, True):
        label = 'arm_ring_partial_frame_after_wrap' if partial_frame else 'arm_ring_late_after_wrap'
        stalled = run(label, lambda: cyclic_refill_stall(port, stall_program, ARM_TEST_RING_WORDS,
                                                       partial_frame=partial_frame),
                      program=stall_program, streamed=True, stopped=True, active_ring_fault=True)
        _, decoded, committed, *_ = stalled['model']
        assert ARM_TEST_RING_WORDS < decoded <= committed == stalled['last_complete_word'], (label, stalled)
    recovered = run('arm_ring_recovery', lambda: cyclic_recovery(port, short, ARM_TEST_RING_WORDS),
                    program=short, streamed=True)
    assert recovered['model'][1:] == results['short_whole']['model'][1:]
    _, before = traces(log_path)
    assert control(port, {'halt_and_reset': 0})['halt_and_reset'] is True
    _, after = traces(log_path)
    assert after[len(before):] == legacy_park
    return {
        'runs': results, 'capabilities': capabilities, 'legacy_park_calibration_preserved': True,
        'program_sha256': {'short': sha256(short.machine_code).hexdigest(),
                           'wrapping': sha256(wrapped.machine_code).hexdigest()},
    }


@contextmanager
def native_server(build, *flags):
    binary = build / 'marcos_general_sim'
    with TemporaryDirectory(prefix='general-marcos-') as scratch:
        directory = Path(scratch)
        (directory / 'server_mem').write_bytes(bytes(129 * 4096))
        log_path = directory / 'server.log'
        with log_path.open('w') as log:
            process = subprocess.Popen([str(binary), *flags], cwd=directory, stdout=log, stderr=log)
            try:
                deadline = monotonic() + 10
                while not (binding := re.search(r'OFFLINE_PORT (\d+)', log_path.read_text())):
                    if monotonic() > deadline or process.poll() is not None:
                        raise RuntimeError('Native MaRCoS did not bind localhost')
                    sleep(0.02)
                port = int(binding[1])
                assert control(port, {'are_you_real': 0})['are_you_real'] == 'simulation'
                yield port, log_path
                control(port, {}, packet=2)
                assert process.wait(timeout=10) == 0
            except BaseException:
                print(log_path.read_text(), file=sys.stderr)
                raise
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)



def substitute(path, before, after):
    source = path.read_text()
    if source.count(before) != 1:
        raise ValueError(f'Offline model substitution did not match {path.name}: {before}')
    path.write_text(source.replace(before, after))


def build_fixture(checkout, directory, zig, *, ring_words=None):
    # Compile only a scratch copy and bind its test process to an ephemeral
    # loopback port. The MMIO fixture detects stale words and synthesizes Rx.
    source = directory / 'src'
    shutil.copytree(checkout / 'server/src', source)
    shutil.copyfile(Path(__file__).with_name('tx_stream_mmio_model.hpp'), source / 'marga_model.hpp')
    version = (checkout / 'server/VERSION').read_text().strip().split('.')
    header = (source / 'version.hpp.in').read_text()
    for key, part in zip(('MAJOR', 'MINOR', 'PATCH'), version, strict=True):
        header = header.replace(f'@PROJECT_VERSION_{key}@', part)
    (source / 'version.hpp').write_text(header)
    executable = source / 'marcos_server.cpp'
    # Reuse the production CLI with the fixture model and its ephemeral port.
    substitute(executable, 'int main(', 'int server_main(')
    substitute(executable, '\tdelete ifa;\n}', '\tdelete ifa;\n\treturn 0;\n}')
    substitute(executable, 'new iface(11111,', 'new iface(0,')
    (source / 'loopback_main.cpp').write_text('''
#include "marga_model.hpp"
#include "hardware.hpp"
#include "iface.hpp"
#include "version.hpp"
#include <string_view>

extern hardware *hw;
marga_model *mm;
int server_main(int argc, char *argv[]);

int main(int argc, char *argv[]) {
    marga_model model;
    mm = &model;
    if (argc > 1 && (std::string_view(argv[1]) == "--fixture-fast" ||
                     std::string_view(argv[1]) == "--fixture-fast-program-only")) {
        model.accelerate(std::string_view(argv[1]) == "--fixture-fast-program-only");
        argv[1] = argv[0];
        return server_main(argc - 1, argv + 1);
    }
    if (argc != 2 || std::string_view(argv[1]) != "--fixture-default-iface")
        return server_main(argc, argv);

    SERVER_VERSION_UINT = (VERSION_MAJOR << 16) | (VERSION_MINOR << 8) | VERSION_DEBUG;
    SERVER_VERSION_STR = "loopback fixture";
    hardware board(true);
    hw = &board;
    iface network(0);
    network.run_stream();
}
''')
    network = source / 'iface.cpp'
    substitute(network, '_address.sin_addr.s_addr = INADDR_ANY;',
               '_address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);')
    before = 'fprintf(stderr, "Listening on %s:%u\\n", inet_ntoa(_address.sin_addr), port);'
    substitute(network, before, '''sockaddr_in bound{};
    socklen_t length = sizeof(bound);
    if (getsockname(_server_fd, reinterpret_cast<sockaddr *>(&bound), &length) != 0)
        throw std::runtime_error("Failed to identify the loopback socket");
    fprintf(stderr, "OFFLINE_PORT %u\\n", ntohs(bound.sin_port));''')
    hardware = source / 'hardware.cpp'
    substitute(hardware, '"/tmp/marcos_server_mem"', '"server_mem"')
    substitute(hardware, '\t\t// initially fill the marga memory', '''        if (tx_stream) {
            ::mm->begin_general();
            ::mm->append_general([&](std::size_t ordinal) { return tx_stream->word(ordinal); },
                                 tx_stream->available() / 4, tx_stream->finalized());
        } else {
            ::mm->begin(rundata, total_bytes_to_copy / 4, false);
        }

\t\t// initially fill the marga memory''')
    substitute(hardware, '''return std::uint64_t(std::chrono::duration_cast<std::chrono::nanoseconds>(
\t\t\t\tstd::chrono::steady_clock::now().time_since_epoch()).count());''',
               'return (::mm->ticks * 3125) / 384;')
    substitute(hardware, '\t\t\t\ttx_stream->poll_frame();', '''                if (!tx_stream->finalized() && tx_stream->available() == mem_offset && execution_loops % 16 == 0) {
                    pollfd input{tx_stream->fixture_fd(), POLLIN, 0};
                    (void)poll(&input, 1, 1);
                }
\t\t\t\ttx_stream->poll_frame();''')
    substitute(source / 'tx_stream_ingress.hpp', '    const char *data() const',
               '    int fixture_fd() const { return fd; }\n\n    const char *data() const')
    substitute(hardware, '\t\t\t\ttotal_bytes_to_copy = tx_stream->total();', '''
                ::mm->append_general([&](std::size_t ordinal) { return tx_stream->word(ordinal); },
                                     tx_stream->available() / 4, tx_stream->finalized());
\t\t\t\ttotal_bytes_to_copy = tx_stream->total();''')
    substitute(hardware, '\t\t\told_pc = pc;', '''            if (!finished && bytes_to_copy <= 0) ::mm->step();
\t\t\told_pc = pc;''')
    subprocess.run([zig, 'cc', '-O3', '-c', 'mpack/mpack.c', '-o', 'mpack.o'], cwd=source, check=True, timeout=180)
    defines = [] if ring_words is None else [f'-DMARCOS_TX_STREAM_RING_WORDS={ring_words}']
    subprocess.run([zig, 'c++', '-std=c++17', '-O3', '-pthread', '-DVERILATOR_BUILD', *defines,
                    'hardware.cpp', 'iface.cpp', 'marcos_server.cpp', 'loopback_main.cpp', 'mpack.o',
                    '-o', str(directory / 'marcos_general_sim')], cwd=source, check=True, timeout=180)



def main():
    global VERSION
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--zig', default='zig', help='Zig executable (default: zig on PATH)')
    parser.add_argument('--output', type=Path, help='optional JSON report')
    parser.add_argument('--client-smoke', action='store_true', help='also run the Python client suite')
    args = parser.parse_args()
    zig = shutil.which(args.zig)
    if not zig:
        parser.error('Zig was not found.')
    checkout = args.checkout.resolve()
    version = (checkout / 'server/VERSION').read_text().strip()
    parts = tuple(map(int, version.split('.')))
    if len(parts) != 3 or any(not 0 <= part <= 255 for part in parts):
        parser.error('Expected three 8-bit components in server/VERSION.')
    VERSION = (parts[0] << 16) | (parts[1] << 8) | parts[2]
    sys.addaudithook(deny_remote)
    with TemporaryDirectory(prefix='marcos-tx-stream-') as scratch:
        root = Path(scratch)
        build_fixture(checkout, root, zig, ring_words=ARM_TEST_RING_WORDS)
        with native_server(root, '--experimental-tx-streaming-gpa-fhdo') as (port, log_path):
            result = check(port, log_path)
            if args.client_smoke:
                paths = [str(checkout / 'client/src')]
                if 'PYTHONPATH' in os.environ:
                    paths.append(os.environ['PYTHONPATH'])
                env = os.environ | {'MARCOS_TX_STREAM_NATIVE_PORT': str(port),
                                    'PYTHONPATH': os.pathsep.join(paths)}
                client_tests = checkout / 'client/tests/test_tx_stream.py'
                subprocess.run([sys.executable, '-B', str(client_tests), '-v'], env=env, check=True, timeout=60)
        constructor_bytes = 32 * 1024**2 + 1
        with native_server(root, '--fixture-default-iface') as (port, _):
            sized_legacy_request(port, constructor_bytes, accepted=True)
        with native_server(root) as (port, log_path):
            # The legacy reply to an unsupported command may not carry a
            # regular status map. Inspect the results for the opt-in command.
            with socket.create_connection((LOOPBACK, port), timeout=15) as sock:
                request(sock, 0, {'resident_tx_modes': 0})
                reply = receive(sock, msgpack.Unpacker(raw=False))
                assert reply[:4] == [128, 1, 0, VERSION], reply
                assert isinstance(reply[4], dict) and 'resident_tx_modes' not in reply[4], reply
            default_limit = check_request_limit(port, log_path, 160)
        with native_server(root, '--max-request-mib', '32') as (port, log_path):
            explicit_limit = check_request_limit(port, log_path, 32)
    result['legacy_request_limits'] = {'default_constructor_accepted_bytes': constructor_bytes,
                                       'no_flag': default_limit, 'explicit_32_mib': explicit_limit}
    result['server_version'] = version
    result['scope'] = 'localhost protocol and synthetic MMIO'
    assert len(result["runs"]) == 28
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(f"PASS TX streaming conformance and legacy calibration preservation ({len(result['runs'])} cases)")
    print("PASS legacy request limits (160 MiB default, 32 MiB override, including framing)")


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without Python optimization so conformance assertions remain enabled.')
    main()
