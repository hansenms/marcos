"""TX streaming transport for a single deterministic MaRCoS instruction stream.

This module handles raw instructions and raw I/Q. The caller configures
the acquisition, chooses a board-appropriate startup reserve and performs
any scaling, window assembly or file writes. The Ready reply confirms
protocol admission, not physical readiness or safe output limits.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from math import isfinite
from queue import Full, Queue
from select import select
import socket
import struct
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

import msgpack


_VERSION = 65543
_FINISH = b'\x00\x00\x00\x01'
_BEGIN = struct.Struct('>4s16sII4I')
_FRAME = struct.Struct('>4sII')
_READY = struct.Struct('>16sIQ')
_RING_READY = struct.Struct('>16sIQQI')
_MAX_WORDS = 16_777_216
_MAX_RING_TOTAL_WORDS = 64 * 1024**2
_MAX_RING_WORDS = 1024**2
_MAX_FRAME_WORDS = 16_384
_MAX_PREFILL_WORDS = 65_531
_MAX_RX_FLUSH_MS = 1000
_MIN_START_TICKS = 6_250_000
_PARK_WORDS = (0x00088000, 0x00098000, 0x000A8000, 0x000B8000)
_READ_SIZE = 64 * 1024
_MAX_RX_BUFFER = 80 * 1024**2
_MAX_RING_RX_BATCHES = 8
_MAX_PACKET_BUFFER = 8 * 1024**2
_END_OF_PRODUCER = object()


class TxStreamError(RuntimeError):
    """The TX streaming exchange could not be completed."""


class TxStreamRejected(TxStreamError):
    """The session was refused before the client sent Start."""


class TxStreamCancelled(TxStreamError):
    """The caller canceled the session before the client sent Start."""


class TxStreamIncomplete(TxStreamError):
    """Start may have reached MaRCoS, but no valid terminal was accepted."""

    def __init__(self, message, run_id, verified_pairs):
        super().__init__(message)
        self.run_id = run_id
        self.verified_pairs = verified_pairs


@dataclass(frozen=True)
class TxStreamCapabilities:
    max_words: int
    max_frame_words: int
    min_start_ticks: int
    park_words: tuple[int, int, int, int]
    idle: bool
    protocol: str = 'TXS1'
    buffer_words: int | None = None
    max_prefill_words: int | None = None
    # Interval of the server's Rx time flush in ms; 0: off. None: a server without the option.
    rx_flush_ms: int | None = None

    def __post_init__(self):
        max_words = _MAX_RING_TOTAL_WORDS if self.protocol == 'TXS2' else _MAX_WORDS
        if (self.protocol not in ('TXS1', 'TXS2')
                or type(self.max_words) is not int or not 2 <= self.max_words <= max_words
                or type(self.max_frame_words) is not int or not 1 <= self.max_frame_words <= _MAX_FRAME_WORDS
                or type(self.min_start_ticks) is not int or not 1 <= self.min_start_ticks < 2**64
                or not isinstance(self.park_words, tuple) or len(self.park_words) != 4
                or any(type(word) is not int or not 0 <= word < 2**32 for word in self.park_words)
                or type(self.idle) is not bool):
            raise ValueError('Invalid TX streaming capabilities.')
        if self.protocol == 'TXS2':
            if (type(self.buffer_words) is not int or not 2 <= self.buffer_words <= _MAX_RING_WORDS
                    or type(self.max_prefill_words) is not int
                    or not 2 <= self.max_prefill_words <= _MAX_PREFILL_WORDS):
                raise ValueError('Invalid circular TX streaming buffer or prefill limits.')
        elif self.buffer_words is not None or self.max_prefill_words is not None:
            raise ValueError('Circular TX streaming limits require TXS2.')
        if self.rx_flush_ms is not None and (type(self.rx_flush_ms) is not int
                                             or not 0 <= self.rx_flush_ms <= _MAX_RX_FLUSH_MS):
            raise ValueError('Invalid TX streaming Rx flush interval.')


@dataclass(frozen=True)
class TxStreamReady:
    run_id: str
    admitted_words: int
    programmed_ticks: int
    fpga_prefill_ticks: int | None = None
    credit_words: int | None = None


@dataclass(frozen=True)
class TxStreamResult:
    ready: TxStreamReady
    rx_chunks: int
    verified_pairs: tuple[int, int]
    replies: dict
    status: dict
    client_errors: tuple[str, ...]

    @property
    def completed(self):
        """Whether MaRCoS reported success and all requested validation passed."""
        return not self.status.get('errors') and not self.client_errors


def _timeout(seconds):
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0:
        raise ValueError('TX streaming timeouts must be positive finite seconds.')
    return seconds


def _decoder(limit):
    return msgpack.Unpacker(raw=False, max_buffer_size=limit)


def _packet_body(packet):
    if (not isinstance(packet, list) or len(packet) != 6 or packet[:4] != [128, 1, 0, _VERSION]
            or any(type(value) is not int for value in packet[:4])
            or not isinstance(packet[4], dict) or not isinstance(packet[5], dict)):
        raise TxStreamError('Invalid MaRCoS reply.')
    replies, status = packet[4:]
    for level in ('errors', 'warnings', 'infos'):
        if level in status and (not isinstance(status[level], list)
                                or not all(isinstance(item, str) for item in status[level])):
            raise TxStreamError('Invalid MaRCoS status messages.')
    return replies, status


def query_tx_stream(sock: socket.socket, *, timeout=2.0, prefer_ring=False) -> TxStreamCapabilities:
    """Read TX streaming limits and FPGA idle on a fresh connected status socket.

    The caller closes this socket and opens a separate run connection. This
    status observation does not reserve the board. Ready checks idle again.
    Request ``prefer_ring=True`` to require the circular TXS2 protocol.
    """
    previous = sock.gettimeout()
    sock.settimeout(_timeout(timeout))
    try:
        request = [0, 0, 0, _VERSION, {'resident_tx_modes': 0, 'regstatus': 0, 'regrd': 0}]
        sock.sendall(msgpack.packb(request, use_bin_type=True))
        decoder = _decoder(_READ_SIZE)
        end = monotonic() + timeout
        while (remaining := end - monotonic()) > 0:
            sock.settimeout(remaining)
            data = sock.recv(4096)
            if not data:
                raise TxStreamRejected('MaRCoS closed before reporting TX streaming capabilities.')
            decoder.feed(data)
            packet = next(decoder, None)
            if packet is not None:
                break
        else:
            raise TimeoutError('Timed out reading MaRCoS TX streaming capabilities.')
        replies, status = _packet_body(packet)
        if status.get('errors'):
            raise TxStreamRejected('MaRCoS did not report TX streaming capabilities.')
        modes = replies.get('resident_tx_modes')
        protocol, mode = ('TXS2', 'general_ring') if prefer_ring else ('TXS1', 'general')
        general = modes.get(mode) if isinstance(modes, dict) and modes.get('version') == 1 else None
        if not isinstance(general, dict) or general.get('protocol') != protocol:
            if prefer_ring:
                raise TxStreamRejected('MaRCoS does not advertise circular TX streaming (TXS2).')
            raise TxStreamRejected('MaRCoS does not advertise TX streaming.')
        registers, rx_state = replies.get('regstatus'), replies.get('regrd')
        if (not isinstance(registers, list) or not registers or type(registers[0]) is not int
                or type(rx_state) is not int or not isinstance(general.get('park_words'), list)):
            raise TxStreamRejected('MaRCoS reported an invalid TX streaming board state.')
        try:
            return TxStreamCapabilities(
                general.get('max_words'), general.get('max_frame_words'), general.get('min_start_ticks'),
                tuple(general['park_words']), registers[0] >> 24 == 0 and rx_state & 3 == 0,
                protocol=protocol, buffer_words=general.get('buffer_words') if prefer_ring else None,
                max_prefill_words=general.get('max_prefill_words') if prefer_ring else None,
                rx_flush_ms=modes.get('rx_flush_ms'),
            )
        except ValueError as error:
            raise TxStreamRejected('MaRCoS reported invalid TX streaming limits.') from error
    finally:
        sock.settimeout(previous)


def _aligned(payload):
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError('TX streaming instruction pieces must be bytes-like.')
    payload = bytes(payload)
    if not payload or len(payload) % 4:
        raise ValueError('TX streaming instruction pieces must contain aligned little-endian words.')
    return payload


def _has_finish(payload, end=None):
    end = len(payload) if end is None else end
    index = payload.find(_FINISH, 0, end)
    while index != -1:
        if index % 4 == 0:
            return True
        index = payload.find(_FINISH, index + 1, end)
    return False


def _rx_packet(packet, index):
    if (type(packet[1]) is not int or packet[1] != index or not isinstance(packet[2], dict)
            or set(packet[2]) - {'rx0_i', 'rx0_q', 'rx1_i', 'rx1_q'}):
        raise TxStreamError('Invalid TX streaming receive chunk index or channel names.')
    samples = packet[2]
    counts = []
    for lane in (0, 1):
        i, q = (samples.get(f'rx{lane}_{part}', []) for part in ('i', 'q'))
        if ((f'rx{lane}_i' in samples) != (f'rx{lane}_q' in samples)
                or not isinstance(i, list) or not isinstance(q, list) or len(i) != len(q)
                or any(type(value) is not int or not -2**31 <= value < 2**32 for data in (i, q) for value in data)):
            raise TxStreamError('Invalid TX streaming receive I/Q samples.')
        counts.append(len(i))
    if not sum(counts):
        raise TxStreamError('MaRCoS sent an empty TX streaming receive chunk.')
    return samples, counts


class _CreditWindow:
    """Track absolute word credit and reserve each outgoing frame before writing it."""

    def __init__(self, total_words, buffer_words, admitted_words, limit):
        self.total_words, self.buffer_words = total_words, buffer_words
        self.reserved, self.limit = admitted_words, limit
        self.changed = Condition()

    def advance(self, packet, token):
        if len(packet) != 3 or type(packet[1]) is not bytes or packet[1] != token:
            raise TxStreamError('TX streaming credit does not match this run.')
        limit = packet[2]
        with self.changed:
            if (type(limit) is not int or not self.limit < limit
                    <= min(self.total_words, self.reserved + self.buffer_words)):
                raise TxStreamError('Invalid TX streaming credit limit.')
            self.limit = limit
            self.changed.notify()

    def reserve(self, count, cancel, done):
        # The producer waits here without owning the write lock. Stop and
        # heartbeats can still write when the device grants no data credit.
        with self.changed:
            while True:
                if cancel.is_set() or done.is_set():
                    raise TxStreamCancelled('TX streaming instruction production canceled.')
                available = self.limit - self.reserved
                if available > 0:
                    count = min(count, available)
                    self.reserved += count
                    return count
                self.changed.wait(.05)


class _Session:
    def __init__(self, sock, caps, capacity, admission, cancel):
        self.sock, self.caps = sock, caps
        self.capacity, self.admission = capacity, admission
        self.cancel = cancel
        self.done = Event()
        self.write_lock = Lock()
        self.run_token = uuid4().bytes
        self.offset = 0
        self.finalized = False
        self.start_attempted = False
        self.producer_error = None
        self.control_error = None
        self.counts = [0, 0]
        self.credit = None

    def _send(self, packet):
        with self.write_lock:
            if self.done.is_set() or self.cancel.is_set():
                raise TxStreamCancelled('TX streaming instruction production canceled.')
            self.sock.sendall(packet)

    def data(self, payload):
        if _has_finish(payload):
            raise ValueError('FINISH must be the last instruction and is sent as FINL.')
        limit = self.capacity - 1 if self.start_attempted else min(self.capacity - 1, self.admission)
        if self.offset + len(payload) // 4 > limit:
            raise ValueError('TX streaming instruction data exceed the word limit.')
        start = 0
        while start < len(payload):
            count = min(self.caps.max_frame_words, (len(payload) - start) // 4)
            if self.credit is not None:
                count = self.credit.reserve(count, self.cancel, self.done)
            end = start + count * 4
            self._send(_FRAME.pack(b'DATA', self.offset, count) + payload[start:end])
            self.offset += count
            start = end

    def finish(self):
        if self.credit is not None:
            self.credit.reserve(1, self.cancel, self.done)
        with self.write_lock:
            if self.done.is_set() or self.cancel.is_set():
                raise TxStreamCancelled('TX streaming instruction production canceled.')
            self.sock.sendall(_FRAME.pack(b'FINL', self.offset, 0))
            self.offset += 1
            self.finalized = True

    def _read_exact(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            if self.cancel.is_set():
                raise TxStreamCancelled('TX streaming canceled while waiting for Ready.')
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TxStreamRejected('MaRCoS did not send Ready before the timeout.')
            if select([self.sock], [], [], min(.05, remaining))[0]:
                block = self.sock.recv(size - len(data))
                if not block:
                    raise TxStreamRejected('MaRCoS closed before completing Ready.')
                data.extend(block)
        return data

    def handshake(self, startup, precompiled, timeout, on_ready):
        self._send(_BEGIN.pack(self.caps.protocol.encode('ascii'), self.run_token, self.capacity,
                               self.admission, *self.caps.park_words))
        self.data(startup[:-4] if precompiled else startup)
        if precompiled:
            self.finish()
        end = monotonic() + timeout
        magic = self._read_exact(4, end)
        if magic == b'ERRG':
            size, = struct.unpack('>I', self._read_exact(4, end))
            if not 1 <= size <= 2048:
                raise TxStreamRejected('MaRCoS sent an invalid TX streaming refusal.')
            raise TxStreamRejected(self._read_exact(size, end).decode('utf-8', errors='replace'))
        if magic != b'RDYG':
            raise TxStreamRejected('MaRCoS did not confirm the requested TX streaming prefix.')
        prefill_ticks = credit_words = None
        max_prefill_words = _MAX_PREFILL_WORDS
        if self.caps.protocol == 'TXS2':
            token, words, ticks, prefill_ticks, credit_words = _RING_READY.unpack(
                self._read_exact(_RING_READY.size, end),
            )
            max_prefill_words = self.caps.max_prefill_words
            if (prefill_ticks > ticks
                    or words <= max_prefill_words and prefill_ticks != ticks
                    or credit_words != min(self.capacity, self.caps.buffer_words)):
                raise TxStreamRejected('MaRCoS Ready did not confirm the circular TX buffer and prefill.')
        else:
            token, words, ticks = _READY.unpack(self._read_exact(_READY.size, end))
        partial_prefill = not precompiled or self.admission > max_prefill_words
        reserve_ticks = ticks if prefill_ticks is None else prefill_ticks
        if (token != self.run_token or words != self.admission
                or (partial_prefill and reserve_ticks < self.caps.min_start_ticks)):
            raise TxStreamRejected('MaRCoS Ready did not confirm this run and its starting reserve.')
        if credit_words is not None:
            self.credit = _CreditWindow(self.capacity, self.caps.buffer_words, words, credit_words)
        ready = TxStreamReady(token.hex(), words, ticks, prefill_ticks, credit_words)
        if on_ready is not None:
            on_ready(ready)
        if self.cancel.is_set():
            try:
                self.sock.sendall(_FRAME.pack(b'CANC', 0, 0))
            except OSError:
                self.close_write()
            raise TxStreamCancelled('TX streaming canceled before Start.')
        # If sendall fails, the server may still have received Start.
        self.start_attempted = True
        self.sock.sendall(b'STRT' + token)
        return ready

    def produce(self, tail):
        try:
            pieces = iter(tail)
            for block in pieces:
                if self.done.is_set() or self.cancel.is_set():
                    return
                payload = _aligned(block)
                if payload.endswith(_FINISH):
                    if next(pieces, _END_OF_PRODUCER) is not _END_OF_PRODUCER:
                        raise ValueError('TX streaming producer emitted more data after FINISH.')
                    if payload[:-4]:
                        self.data(payload[:-4])
                    self.finish()
                    return
                self.data(payload)
            if not self.done.is_set() and not self.cancel.is_set():
                raise ValueError('TX streaming producer ended without FINISH.')
        except TxStreamCancelled:
            return
        except Exception as error:
            self.producer_error = error
            self.close_write()

    def supervise(self):
        next_ping = monotonic() + .5
        while not self.done.wait(.05):
            try:
                with self.write_lock:
                    if self.done.is_set():
                        return
                    if self.cancel.is_set():
                        self.sock.sendall(_FRAME.pack(b'CANC', 0, 0))
                        return
                    if monotonic() >= next_ping:
                        self.sock.sendall(_FRAME.pack(b'PING', 0, 0))
                        next_ping = monotonic() + .5
            except OSError as error:
                self.control_error = error
                self.close_write()
                return

    def close_write(self):
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def read_socket(self, packets, timeout):
        def enqueue(item):
            while not self.done.is_set():
                try:
                    packets.put(item, timeout=.1)
                    return True
                except Full:
                    continue
            return False

        # On TXS2, handle credit on the reader thread even when the caller
        # is processing ADC samples. Queue decoded RX and terminal batches.
        decoder = _decoder(_MAX_PACKET_BUFFER) if self.credit is not None else None
        try:
            deadline = monotonic() + timeout
            while not self.done.is_set():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError('Timed out waiting for TX streaming receive data.')
                if not select([self.sock], [], [], min(.1, remaining))[0]:
                    continue
                data = self.sock.recv(_READ_SIZE)
                if not data:
                    break
                deadline = monotonic() + timeout
                if decoder is None:
                    if not enqueue(data):
                        break
                    continue
                decoder.feed(data)
                responses = []
                terminal = False
                try:
                    for packet in decoder:
                        if isinstance(packet, list) and packet and packet[0] == 'tx_credit':
                            self.credit.advance(packet, self.run_token)
                            continue
                        responses.append(packet)
                        if isinstance(packet, list) and packet and packet[0] == 128:
                            terminal = True
                            break
                finally:
                    queued = not responses or enqueue(responses)
                if terminal or not queued:
                    break
        except (OSError, ValueError, TxStreamError, msgpack.UnpackException) as error:
            if self.credit is not None:
                self.close_write()
            enqueue(error)
        finally:
            enqueue(None)

    def receive(self, ready, packets, on_rx, expected_pairs):
        decoder = _decoder(_MAX_PACKET_BUFFER) if self.credit is None else None
        index = 0
        while (data := packets.get()) is not None:
            if isinstance(data, Exception):
                raise data
            responses = data
            if decoder is not None:
                decoder.feed(data)
                responses = decoder
            for reply in responses:
                if isinstance(reply, list) and len(reply) == 3 and type(reply[0]) is int and reply[0] == 3:
                    samples, counts = _rx_packet(reply, index)
                    total = [old + received for old, received in zip(self.counts, counts, strict=True)]
                    if expected_pairs is not None and any(got > expected for got, expected in
                                                          zip(total, expected_pairs, strict=True)):
                        raise TxStreamError('MaRCoS sent more TX streaming receive pairs than expected.')
                    self.counts = total
                    if on_rx is not None:
                        on_rx(index, samples)
                    index += 1
                    continue
                replies, status = _packet_body(reply)
                if not {'run_seq', 'set_gpa_zero_words'} <= replies.keys():
                    raise TxStreamError('The TX streaming terminal reply omitted a run result.')
                with self.write_lock:
                    self.done.set()
                    local_errors = []
                    if any(type(replies[key]) is not int or replies[key] != 0
                           for key in ('run_seq', 'set_gpa_zero_words')):
                        local_errors.append('MaRCoS rejected the TX streaming run or gradient park settings.')
                    if not status.get('errors'):
                        if not self.finalized:
                            local_errors.append('MaRCoS reported success before the client finished the program.')
                        if expected_pairs is not None and tuple(self.counts) != expected_pairs:
                            local_errors.append('MaRCoS reported success with an incomplete receive count.')
                    if self.producer_error is not None:
                        local_errors.append(f'TX streaming instruction producer failed: {self.producer_error}')
                    return TxStreamResult(ready, index, tuple(self.counts), replies, status, tuple(local_errors))
        detail = self.producer_error or self.control_error
        suffix = f' {detail}' if detail is not None else ''
        raise TxStreamError(f'MaRCoS closed before a TX streaming terminal reply.{suffix}')


def run_tx_stream(sock: socket.socket, startup: bytes, *, tail: Iterable[bytes] | None = None,
                  capacity_words: int | None = None, capabilities: TxStreamCapabilities | None = None,
                  park_words: tuple[int, int, int, int] = _PARK_WORDS,
                  expected_pairs: tuple[int, int] | None = None,
                  on_rx: Callable[[int, dict[str, list[int]]], None] | None = None,
                  cancel: Event | None = None, on_ready: Callable[[TxStreamReady], None] | None = None,
                  send_timeout=2.0, ready_timeout=10.0, receive_timeout=30.0) -> TxStreamResult:
    """Run one TX streaming acquisition on a fresh TCP socket after configuring the board.

    For a complete precompiled program, pass its bytes including the final
    FINISH as ``startup``. To overlap production and execution, pass exactly
    the preloaded words in ``startup`` and an iterable of later pieces in
    ``tail``. Those pieces must end in one FINISH and stop yielding there.
    The latter form also requires ``capacity_words``, an upper bound including
    FINISH. Pass capabilities from a ring query to select TXS2 and keep the
    startup within its advertised buffer. Without capabilities, this
    function uses TXS1. A caller-owned socket is used once and never retried.
    The function releases its write side on return. The caller closes the socket. The
    caller's ``park_words`` must match the negotiated configuration. The
    default values match the original TX streaming GPA-FHDO configuration.

    ``on_ready(ready)`` runs before Start. ``on_rx(index, samples)`` runs on
    the caller's thread and receives contiguous, validated raw I/Q chunks.
    Optional ``expected_pairs`` gives exact expected counts for Rx0 and Rx1.
    A valid terminal with errors, including a confirmed Cancel, returns a
    result with ``completed`` false. ``TxStreamIncomplete`` means Start may have
    reached MaRCoS, with no valid terminal. Reconcile idle before any new run.
    Cancel is also checked while waiting for Ready. A long-running producer
    should check the same event to release its own resources promptly.
    Set ``receive_timeout`` above the longest planned interval without Rx.
    """
    startup = _aligned(startup)
    precompiled = tail is None
    if precompiled:
        if not startup.endswith(_FINISH) or _has_finish(startup, len(startup) - 4):
            raise ValueError('A precompiled TX streaming program needs a single final FINISH.')
    elif _has_finish(startup):
        raise ValueError('A partial TX streaming startup prefix must omit FINISH.')
    admission = len(startup) // 4
    if capacity_words is None and precompiled:
        capacity_words = admission
    caps = capabilities if capabilities is not None else TxStreamCapabilities(
        _MAX_WORDS, _MAX_FRAME_WORDS, _MIN_START_TICKS, _PARK_WORDS, True)
    if not isinstance(caps, TxStreamCapabilities):
        raise TypeError('Expected TX streaming capabilities from query_tx_stream.')
    if park_words != caps.park_words:
        raise TxStreamRejected('The configured gradient park words differ from the TX streaming endpoint.')
    if (type(capacity_words) is not int or not 2 <= admission <= capacity_words <= caps.max_words
            or not precompiled and admission == capacity_words):
        raise ValueError('Invalid TX streaming startup or capacity word count.')
    if caps.buffer_words is not None and admission > caps.buffer_words:
        raise ValueError('TX streaming startup exceeds the advertised circular buffer.')
    if expected_pairs is not None and (not isinstance(expected_pairs, tuple) or len(expected_pairs) != 2
                                       or any(type(n) is not int or n < 0 for n in expected_pairs)):
        raise ValueError('Expected receive counts must be two nonnegative integers.')
    if not caps.idle:
        raise TxStreamRejected('MaRCoS reported that the FPGA was busy.')
    for timeout in (send_timeout, ready_timeout, receive_timeout):
        _timeout(timeout)
    session = _Session(sock, caps, capacity_words, admission, cancel if cancel is not None else Event())
    if session.cancel.is_set():
        raise TxStreamCancelled('TX streaming canceled before beginning the session.')
    previous = sock.gettimeout()
    workers = []
    sock.settimeout(send_timeout)
    try:
        ready = session.handshake(startup, precompiled, ready_timeout, on_ready)
        queue_limit = _MAX_RX_BUFFER // _READ_SIZE if session.credit is None else _MAX_RING_RX_BATCHES
        packets = Queue(maxsize=queue_limit)
        tasks = [(session.read_socket, (packets, receive_timeout)), (session.supervise, ())]
        if not precompiled:
            tasks.append((session.produce, (tail,)))
        for target, args in tasks:
            worker = Thread(target=target, args=args, name=f'TX streaming {target.__name__}', daemon=True)
            worker.start()
            workers.append(worker)
        return session.receive(ready, packets, on_rx, expected_pairs)
    except Exception as error:
        if session.start_attempted:
            raise TxStreamIncomplete(f'TX streaming outcome is unconfirmed after Start. {error}',
                                 session.run_token.hex(), tuple(session.counts)) from error
        if isinstance(error, (TxStreamRejected, TxStreamCancelled)):
            raise
        raise TxStreamRejected(str(error)) from error
    finally:
        session.done.set()
        session.close_write()
        for worker in workers:
            worker.join(timeout=.25)
        if sock.fileno() >= 0:
            sock.settimeout(previous)
