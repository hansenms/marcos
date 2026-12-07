"""Replay a large precompiled reference through the native TXS2 test server.

The reference is a local little-endian Marga program ending in one FINISH.
The JSON manifest records the compiler digest, bound, and ADC window plan.
See docs/tx_streaming.md for the manifest fields. The fixture binds loopback.
"""

import argparse
from array import array
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from time import monotonic

import check_tx_stream as fixture
from marcos_client.tx_stream import query_tx_stream, run_tx_stream


def program_identity(path):
    digest = sha256()
    fingerprint = 14695981039346656037
    count = ticks = 0
    with path.open('rb') as program:
        for chunk in iter(lambda: program.read(1024**2), b''):
            digest.update(chunk)
            words = array('I', chunk)
            if sys.byteorder != 'little':
                words.byteswap()
            for word in words:
                fingerprint = ((fingerprint ^ word) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
                ticks += (word & 0xFFFFFF) + 3 if word >> 24 == 2 else 1
            count += len(words)
    return count, digest.hexdigest(), f'{fingerprint:016x}', ticks


def program_tail(path, start, ends):
    with path.open('rb') as program:
        program.seek(start * 4)
        for end in ends:
            expected = (end - start) * 4
            chunk = program.read(expected)
            if len(chunk) != expected:
                raise ValueError(f'The reference ended before program word {end}.')
            yield chunk
            start = end


def replay(port, log_path, program, manifest, *, compile_pieces, use_rx):
    startup_words = manifest['modeled_startup_words_actual']
    expected_rx = manifest['window_count'] * manifest['raw_samples_per_window'] if use_rx else 0
    expected_words = manifest['words']
    with socket.create_connection((fixture.LOOPBACK, port), timeout=10) as status:
        caps = query_tx_stream(status, prefer_ring=True)
    if not 2 <= startup_words <= caps.buffer_words < expected_words <= manifest['program_bound_words'] <= caps.max_words:
        raise ValueError('The reference must exercise multiple ARM laps with an admissible prefix and total bound.')
    with program.open('rb') as source:
        startup = source.read(startup_words * 4)
    if compile_pieces:
        offsets = manifest['piece_word_ends']
        if (not offsets or offsets[-1] != expected_words or startup_words not in offsets
                or any(first >= second for first, second in zip(offsets, offsets[1:]))):
            raise ValueError('The recorded piece offsets must be contiguous, ascending, and include the startup boundary.')
        ends = [offset for offset in offsets if offset > startup_words]
    else:
        ends = [*range(startup_words + caps.max_frame_words, expected_words, caps.max_frame_words), expected_words]

    sample = 0
    first_rx = None
    tail_done = False
    started_at = monotonic()

    def tail():
        nonlocal tail_done
        for data in program_tail(program, startup_words, ends):
            yield data
        tail_done = True

    def on_rx(_, samples):
        nonlocal sample, first_rx
        if first_rx is None:
            first_rx = not tail_done
        for i, q in zip(samples.get('rx0_i', ()), samples.get('rx0_q', ()), strict=True):
            sample += 1
            if i != sample or (i + q) & 0xFFFFFFFF:
                raise ValueError(f'The model returned unexpected I/Q at sample {sample}.')

    with socket.create_connection((fixture.LOOPBACK, port), timeout=10) as sock:
        result = run_tx_stream(
            sock, startup, tail=tail(), capacity_words=manifest['program_bound_words'],
            capabilities=caps, expected_pairs=(expected_rx, 0), on_rx=on_rx,
            receive_timeout=120,
        )
    if not result.completed:
        raise RuntimeError(f'TX ring replay did not complete: {result.status}, {result.client_errors}')
    metrics = [
        match.groups()
        for value in result.status.get('infos', ())
        if (match := re.fullmatch(r'TXS2 ARM peak buffered words: (\d+), credit updates sent: (\d+)', value))
    ]
    if len(metrics) != 1:
        raise AssertionError('The TXS2 terminal must report buffer occupancy and credit updates.')
    peak_buffered, credit_updates = map(int, metrics[0])
    if not startup_words <= peak_buffered <= caps.buffer_words or credit_updates == 0:
        raise AssertionError(f'Unexpected circular buffer occupancy or credit count: {metrics}.')
    fixture.check_idle(port)
    trace = log_path.read_text(encoding='utf-8')
    match = re.findall(r'SIM_RUN (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)', trace)
    digests = re.findall(r'SIM_WORD_DIGEST ([0-9a-f]{16})', trace)
    if len(match) != 1 or len(digests) != 1:
        raise AssertionError('The MMIO fixture must report one run and one decoded digest.')
    streamed, decoded, committed, windows, emitted, ticks, stopped = map(int, match[0])
    expected = (1, expected_words, expected_words, manifest['window_count'], expected_rx, 0)
    if (streamed, decoded, committed, windows, emitted, stopped) != expected or sample != expected_rx:
        raise AssertionError(f'Unexpected model run or Rx total: {match[0]}, received {sample}; expected {expected}.')
    return {
        'case': 'compiler_piece_boundaries' if compile_pieces else 'fixed_frame_reference',
        'decoded_words': decoded, 'committed_words': committed, 'modeled_ticks': ticks,
        'word_digest': digests[0], 'rx_windows': windows, 'synthetic_rx_pairs': sample,
        'first_rx_before_tail_produced': first_rx, 'startup_words': startup_words,
        'arm_buffer_words': caps.buffer_words, 'arm_buffer_laps': decoded // caps.buffer_words,
        'peak_arm_words': peak_buffered, 'credit_updates': credit_updates,
        'fpga_prefill_ticks': result.ready.fpga_prefill_ticks,
        'elapsed_seconds': round(monotonic() - started_at, 3),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('program', type=Path)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--zig', default='zig')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--program-only', action='store_true', help='check the model without generating synthetic I/Q')
    args = parser.parse_args()
    zig = shutil.which(args.zig)
    if not zig:
        parser.error('Zig was not found.')
    manifest = json.loads(args.manifest.read_text(encoding='utf-8'))
    word_count, digest, fingerprint, ticks = program_identity(args.program)
    if (word_count, digest) != (manifest['words'], manifest['instruction_sha256']):
        parser.error('Compiled reference word count or SHA-256 does not match the manifest.')
    checkout = Path(__file__).resolve().parents[2]
    version = tuple(map(int, (checkout / 'server/VERSION').read_text().strip().split('.')))
    fixture.VERSION = (version[0] << 16) | (version[1] << 8) | version[2]
    sys.addaudithook(fixture.deny_remote)
    cases = []
    mode = '--fixture-fast-program-only' if args.program_only else '--fixture-fast'
    with TemporaryDirectory(prefix='marcos-txs2-reference-') as scratch:
        build = Path(scratch)
        fixture.build_fixture(checkout, build, zig)
        for compile_pieces in (False, True):
            with fixture.native_server(build, mode, '--experimental-tx-streaming-gpa-fhdo') as (port, log_path):
                run = replay(port, log_path, args.program, manifest, compile_pieces=compile_pieces,
                             use_rx=not args.program_only)
            if run['word_digest'] != fingerprint:
                raise AssertionError(f'FPGA model decoded a different word sequence: {run}.')
            if run['modeled_ticks'] != ticks + 1:
                raise AssertionError(f'The modeled elapsed ticks differ from the instruction reference: {run}.')
            print(json.dumps(run), flush=True)
            cases.append(run)
    if len({case['modeled_ticks'] for case in cases}) != 1:
        raise AssertionError(f'Program timing varied with TX frame partition: {cases}.')
    report = {
        'scope': 'native loopback and synthetic MMIO',
        'reference_instruction_sha256': digest,
        'decoded_word_fingerprint': fingerprint,
        'reference_instruction_ticks': ticks,
        'cases': cases,
    }
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
