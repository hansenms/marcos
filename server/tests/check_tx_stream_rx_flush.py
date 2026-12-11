"""Check --tx-stream-rx-flush-ms of marcos_server on the offline loopback fixture.

From the MaRCoS checkout, with Zig and Python 3.10+ and msgpack installed:

    python3 -B server/tests/check_tx_stream_rx_flush.py

This builds the fixture of check_tx_stream.py: the command line of marcos_server and the
run loop of the server on a synthetic MMIO model, bound to a port of the loopback
interface that the system chooses. The flush interval is model time there, as the refill
deadline is. It checks:

1. the option as marcos_server itself reads it: usage, range, and that it needs the TX
   streaming switch;
2. the capability reply with and without the option, and with both ends of the range;
3. a TX streaming run of two receive windows of 64 pairs, 200 ms of model time apart. With
   an interval of 2 ms the first window arrives while the program is incomplete, the rest
   of the program is sent only then, and the run completes with one Rx packet per window.
   Without the option the same program, sent at once, returns both windows in one packet
   when it has ended;
4. a flush that finds no free Rx buffer. A second build of the fixture, with a sender
   thread that sleeps before every Rx packet, runs twelve windows with an interval of
   1 ms. The server has four buffers: three windows leave by time, the flush of the
   fourth has to wait, and the pairs of the others stay in the buffer that is being
   filled until the run ends. Every pair arrives, in order;
5. TCP_NODELAY on the connection of a streamed run. The second build also prints the
   socket option, as the system reports it, when the run begins.

The simulator tests (client/tests/test_marga_sim_streaming.py) check the flush itself more
closely, on the RTL; they do not run marcos_server's own main().
The test uses synthetic instructions and samples. It does not open hardware.
"""

import argparse
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

import msgpack

import check_tx_stream as fixture

TX_STREAMING = '--experimental-tx-streaming-gpa-fhdo'
RX_FLUSH = '--tx-stream-rx-flush-ms'


def check_option(binary, scratch):
    def run(*options):
        return subprocess.run([str(binary), *options], cwd=scratch, capture_output=True, text=True, timeout=10)

    usage = run('--help')
    assert usage.returncode == 0 and RX_FLUSH + ' 0..1000' in usage.stdout, usage
    refused = [[TX_STREAMING, RX_FLUSH, *value] for value in ([], ['1001'], ['-1'], ['x'], ['2.5'], [''], ['5ms'])]
    # The interval is a property of TX streaming runs; without them it is refused.
    refused += [[RX_FLUSH], [RX_FLUSH, '5']]
    for options in refused:
        result = run(*options)
        assert result.returncode == 2 and RX_FLUSH in result.stderr, (options, result)
        assert 'OFFLINE_PORT' not in result.stderr and 'MaRCoS server' not in result.stdout, (options, result)
    return len(refused)


def two_windows():
    """A start-up prefix with the first window, and a second part with the other one. The two
    long WAITs of the prefix are the execution time that the server wants before Start."""
    prefix = [0] * 128
    prefix[:5] = [fixture.output(3, 512), fixture.output(15, 7), *fixture.rx_gate(64)]
    prefix[32] = prefix[112] = fixture.wait(12_288_000)
    rest = [fixture.output(15, 3), *fixture.rx_gate(64), fixture.wait(1_000_000), fixture.output(15, 0),
            fixture.FINISH]
    return fixture.Program(tuple(prefix + rest), len(prefix), 2, 128)


def run(port, program, *, rest_after_first_rx):
    """Returns the pairs of every Rx packet, the packets that had arrived when the rest of the
    program was sent, and the status of the terminal reply."""
    with socket.create_connection((fixture.LOOPBACK, port), timeout=12) as sock:
        session = fixture.Session(sock, program)
        session.preload()
        assert session.ready() >= 6_250_000
        session.start()
        packets, pairs, sent_after = [], 0, None

        def send_rest():
            nonlocal sent_after
            sent_after = len(packets)
            session.data_through(len(program.words) - 1)
            session.finish()

        if program.admission == len(program.words):
            sent_after = 0  # complete before Start
        elif not rest_after_first_rx:
            send_rest()
        for reply in session.replies():
            if reply[0] != 3:
                assert reply[:4] == [128, 1, 0, fixture.VERSION] and reply[4].get('run_seq') == 0, reply
                status = reply[5]
                break
            index, samples = reply[1:]
            assert index == len(packets) and set(samples) == {'rx0_i', 'rx0_q'}, reply[:2]
            for i, q in zip(samples['rx0_i'], samples['rx0_q'], strict=True):
                pairs += 1  # the model numbers its pairs
                assert i == pairs and (i + q) & 0xFFFFFFFF == 0, (index, pairs, i, q)
            packets.append(len(samples['rx0_i']))
            if sent_after is None:
                send_rest()
    fixture.check_idle(port)
    return packets, sent_after, status


def twelve_windows():
    words = [fixture.output(3, 512), fixture.output(15, 7)]
    for _ in range(12):
        words += [*fixture.rx_gate(64), fixture.wait(500_000)]
    words += [fixture.output(15, 0), fixture.FINISH]
    return fixture.Program(tuple(words), len(words), 12, 12 * 64)


def build_slow_sender(root, zig):
    """The fixture that build_fixture() left in root/src, with a sender thread that takes
    0.3 s for every Rx packet: far longer than the whole run of twelve_windows() takes.
    It also prints, when a streamed run begins, what getsockopt() says about TCP_NODELAY
    on the connection of that run."""
    source, build = root / 'src', root / 'slow-sender'
    fixture.substitute(source / 'hardware.cpp', '\t\tmpack_write_u32(&w, marcos_rx_chunk);',
                       '\t\tstd::this_thread::sleep_for(std::chrono::milliseconds(300));\n'
                       '\t\tmpack_write_u32(&w, marcos_rx_chunk);')
    fixture.substitute(source / 'iface.cpp', '\taction.process_request(&input);',
                       '\t{\n\t\tint no_delay_now = -1;\n\t\tsocklen_t size = sizeof no_delay_now;\n'
                       '\t\tgetsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &no_delay_now, &size);\n'
                       '\t\tfprintf(stderr, "FIXTURE_TCP_NODELAY %d\\n", no_delay_now);\n\t}\n'
                       '\taction.process_request(&input);')
    build.mkdir()
    subprocess.run([zig, 'c++', '-std=c++17', '-O3', '-pthread', '-DVERILATOR_BUILD',
                    f'-DMARCOS_TX_STREAM_RING_WORDS={fixture.ARM_TEST_RING_WORDS}',
                    'hardware.cpp', 'iface.cpp', 'marcos_server.cpp', 'loopback_main.cpp', 'mpack.o',
                    '-o', str(build / 'marcos_general_sim')], cwd=source, check=True, timeout=180)
    return build


def pool_info(status):
    (info,) = [info for info in status['infos'] if info.startswith('rx chunk pool: ')]
    return dict(item.split('=') for item in info.removeprefix('rx chunk pool: ').split(', '))


def check_no_free_buffer(slow):
    # The model runs a complete program far ahead of the wall clock (twelve windows in a few
    # milliseconds), so even the sender thread as it is may fall behind here. The slow one
    # makes it certain: it holds the first packet until long after the run has ended.
    program = twelve_windows()
    with fixture.native_server(slow, TX_STREAMING, RX_FLUSH, '1') as (port, log_path):
        # run() checks every pair against the model's numbering: none missing, none out of order.
        packets, _, status = run(port, program, rest_after_first_rx=False)
        assert not status.get('errors') and sum(packets) == 12 * 64, (packets, status)
        assert packets[:3] == [64] * 3 and len(packets) < 12, packets
        pool = pool_info(status)
        assert pool['size'] == '4' and pool['low watermark'] == '0' and int(pool['empty count']) > 0, status
        # One streamed run so far, and its connection had TCP_NODELAY when the run began. (The
        # status connections of run() are not streamed runs and print nothing.)
        no_delay = [line for line in log_path.read_text().splitlines() if line.startswith('FIXTURE_TCP_NODELAY')]
        assert no_delay == ['FIXTURE_TCP_NODELAY 1'], no_delay
    return {'rx_packets': packets, 'status': status, 'tcp_nodelay': no_delay}


def check(root):
    results = {}
    program = two_windows()
    with fixture.native_server(root, TX_STREAMING) as (port, log_path):
        modes = fixture.control(port, {'resident_tx_modes': 0})['resident_tx_modes']
        assert modes['rx_flush_ms'] == 0, modes
        packets, sent_after, status = run(port, program, rest_after_first_rx=False)
        assert not status.get('errors') and (packets, sent_after) == ([128], 0), (packets, sent_after, status)
        assert not any('rx time flush' in info for info in status.get('infos', [])), status
        assert 'Rx flush interval' not in log_path.read_text()
        results['without the option'] = {'rx_packets': packets, 'status': status}
    with fixture.native_server(root, TX_STREAMING, RX_FLUSH, '2') as (port, log_path):
        flushed = fixture.control(port, {'resident_tx_modes': 0})['resident_tx_modes']
        # One new key; the protocol entries that clients read are the same.
        assert flushed == modes | {'rx_flush_ms': 2}, flushed
        assert 'TX streaming Rx flush interval: 2 ms' in log_path.read_text()
        packets, sent_after, status = run(port, program, rest_after_first_rx=True)
        assert not status.get('errors') and not status.get('warnings'), status
        assert (packets, sent_after) == ([64, 64], 1), (packets, sent_after, status)
        assert 'rx time flush: interval=2 ms, partial chunks sent=2' in status.get('infos', []), status
        results['interval 2 ms'] = {'rx_packets': packets, 'rx_packets_when_the_rest_was_sent': sent_after,
                                    'status': status}
    # Both ends of the range, as marcos_server reads them. Zero is no flush, and is accepted
    # without TX streaming too; such a server has no capability reply.
    with fixture.native_server(root, TX_STREAMING, RX_FLUSH, '1000') as (port, log_path):
        assert fixture.control(port, {'resident_tx_modes': 0})['resident_tx_modes'] == modes | {'rx_flush_ms': 1000}
        assert 'TX streaming Rx flush interval: 1000 ms' in log_path.read_text()
    with fixture.native_server(root, TX_STREAMING, RX_FLUSH, '0') as (port, log_path):
        assert fixture.control(port, {'resident_tx_modes': 0})['resident_tx_modes'] == modes
        assert 'Rx flush interval' not in log_path.read_text()
    with fixture.native_server(root, RX_FLUSH, '0') as (port, log_path):
        with socket.create_connection((fixture.LOOPBACK, port), timeout=15) as sock:
            fixture.request(sock, 0, {'resident_tx_modes': 0})
            reply = fixture.receive(sock, msgpack.Unpacker(raw=False))
        assert reply[:4] == [128, 1, 0, fixture.VERSION] and 'resident_tx_modes' not in reply[4], reply
        assert 'Rx flush interval' not in log_path.read_text()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--checkout', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--zig', default='zig', help='Zig executable (default: zig on PATH)')
    args = parser.parse_args()
    zig = shutil.which(args.zig)
    if not zig:
        parser.error('Zig was not found.')
    checkout = args.checkout.resolve()
    parts = tuple(map(int, (checkout / 'server/VERSION').read_text().strip().split('.')))
    fixture.VERSION = (parts[0] << 16) | (parts[1] << 8) | parts[2]
    sys.addaudithook(fixture.deny_remote)
    with TemporaryDirectory(prefix='marcos-tx-stream-rx-flush-') as scratch:
        root = Path(scratch)
        fixture.build_fixture(checkout, root, zig, ring_words=fixture.ARM_TEST_RING_WORDS)
        refused = check_option(root / 'marcos_general_sim', root)
        results = check(root)
        results['interval 1 ms, slow sender'] = check_no_free_buffer(build_slow_sender(root, zig))
    print(f'PASS marcos_server checks {RX_FLUSH}: usage, {refused} refused command lines')
    for name, result in results.items():
        print(f"PASS {name}: Rx packets of {result['rx_packets']} pairs; infos {result['status'].get('infos', [])}")
    no_delay = results['interval 1 ms, slow sender']['tcp_nodelay']
    print(f'PASS TCP_NODELAY on the connection of a streamed run: {no_delay}')


if __name__ == '__main__':
    assert __debug__, 'this check relies on assert statements'
    main()
