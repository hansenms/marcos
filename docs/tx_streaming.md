# TX streaming protocol

TX streaming overlaps production and upload of a fixed Marga instruction sequence with its execution. A run uses one TCP connection for both instruction upload and received samples. Whole upload is still available through the existing `run_seq` request. Applications choose the path before starting an acquisition. Adaptive feedback during a sequence is outside this protocol.

## Server and Python client

The server advertises the `TXS1` protocol when started with `--experimental-tx-streaming-gpa-fhdo`. With `--tx-stream-rx-flush-ms N` it also sends received samples by time during a streamed run; see [Rx time flush](#rx-time-flush). The separate `--max-request-mib` option accepts an integer from 32 to 160 and changes the limit for complete legacy requests. The default is 160 MiB, including MessagePack framing. Use `--max-request-mib 32` to apply the former limit.

The Python package exposes `marcos_client.tx_stream.query_tx_stream` and `run_tx_stream`. Query capabilities on a fresh status connection, close it, then use a dedicated run socket. Pass one complete program with its FINISH word, or an exact startup prefix with no FINISH and a lazy `tail` iterable. For a lazy run, pass an upper bound on the total instruction count including FINISH. Provide the expected I/Q pair counts and an `on_rx` callback to consume raw Rx. An optional `threading.Event` requests Cancel. `on_ready` runs before the client sends Start.

`marcos_client.incremental.plan_incremental` accepts the same normalized waveform inputs as `marcompile.dict2bin`. Its `iter_bytes()` produces one initialization and one FINISH for the entire program. The plan reports a maximum instruction count, per-piece word limits, and conservative prefix timing. A frontend chooses the startup reserve from those bounds and its producer and transport budget. If a valid split cannot be proved, the existing whole-program compiler remains available. A producer failure after Start is a failed run and requires reconciliation before any new acquisition.

## Session

1. Use a separate MaRCoS status connection to request `resident_tx_modes`. Look for a `general` entry with `protocol` set to `TXS1`. Use its limits and park words for the acquisition connection.
2. Open a dedicated TCP connection and send a `TXS1` run header followed by the exact startup prefix. The server validates the contiguous prefix, bounded capacity, supported instruction words, and verified execution reserve. It verifies FPGA idle before replying `RDYG`.
3. Check that `RDYG` confirms the run ID and prefix. Send `STRT` with that ID when the application is ready. A rejected or dropped session before `STRT` leaves the acquisition unstarted.
4. Read Rx while sending later pieces. Send `FINL` to append the single terminal FINISH instruction. Keep the connection active during execution. Treat a missing terminal reply after an attempted Start as an unknown outcome and confirm the server and FPGA state before another acquisition. A known terminal failure can still have a valid ordered Rx prefix.

## Wire format

Integer fields outside instruction payloads use network byte order. Each Marga instruction is an unsigned little-endian 32-bit word. Offsets and counts are in words, and start at zero where applicable.

| Message | Fields after four-byte tag |
| --- | --- |
| `TXS1` | 16-byte run ID, `u32` maximum total words, `u32` exact startup words, four `u32` gradient park words |
| `DATA` | `u32` next word offset, `u32` payload word count, followed by that many instruction words |
| `FINL` | `u32` next word offset, `u32` zero. Ends the input program and accounts for one FINISH word. May be sent before Ready if the exact startup prefix is the complete program. |
| `PING` or `CANC` | Two `u32` zeros. `PING` renews the host activity lease. `CANC` requests cancellation. |
| `RDYG` | 16-byte run ID, `u32` accepted startup words, `u64` ticks accumulated through the admitted prefix |
| `ERRG` | `u32` reason length in bytes, then UTF-8 reason |
| `STRT` | 16-byte run ID from Ready |

The server sends ordered MessagePack Rx responses `[3, chunk_index, samples]` after Start and ends with the regular MaRCoS terminal response carrying the `run_seq` result and status. Samples are raw I/Q from enabled receiver lanes. The Python client can verify expected sample counts. Applications assemble their own ADC windows. An Rx response has no fixed size: the server sends one when it has collected 4096 pairs on a lane (a response then holds that many or a little more), and one with what is left when the run has ended. With the Rx time flush it also sends smaller ones during the run.

The current maximum is 16,777,216 words per run and 16,384 words per DATA frame. The FPGA initial fill is at most 65,531 words. An incomplete startup prefix must meet the server's 6,250,000-tick minimum on that initial fill. Its runtime refill guard checks the committed instruction frontier. A complete program exceeding that initial fill is subject to the same reserve check. Keep supplying complete frames or heartbeats during execution. The current server activity lease is three seconds. The client must read and drain Rx even if the acquisition has a quiet interval later on.

## Rx time flush

Without further options a streamed run returns its samples in responses of 4096 pairs. A sequence that acquires 136 pairs every 30 ms fills one in 0.9 s, and a run of fewer than 4096 pairs returns nothing before it ends. The server option

```
--tx-stream-rx-flush-ms N
```

sets a flush interval of N milliseconds, an integer from 0 to 1000. The default, 0, is no flush. A value above 0 needs `--experimental-tx-streaming-gpa-fhdo`; without it the server prints a message and exits with status 2, as for a value outside the range. `marga_sim` takes the same option with the same checks.

The rule: in a TX streaming run, when a pair is read from the receive FIFOs into an empty response, the server notes the time. Once that pair has waited N ms, the server sends what it has collected, however little. A response that reaches 4096 pairs first is sent then, as before. So during a run a pair is handed to the sending thread at most N ms after the server read it, plus one pass of the server loop, as long as the client keeps reading. Pairs that are still waiting when the run ends leave with the last response, as before.

What changes for a client:

- More and smaller Rx responses: any number of pairs from one upward, on either lane. The wire format, the order of the samples, the `chunk_index` sequence and the totals are the same. `marcos_client.tx_stream` needs no change to receive them.
- `on_rx` runs once per response, so more often. It must return quickly, as before: on TXS2 the client keeps at most eight batches of responses for a callback that falls behind.
- The capability reply has one more key next to `general` and `general_ring`: `resident_tx_modes.rx_flush_ms`, the interval in milliseconds, 0 when the flush is off. A server without the option does not send the key. `query_tx_stream` reports it as `TxStreamCapabilities.rx_flush_ms`, `None` when the key is absent.
- With the flush on, the terminal reply carries one more info line, `rx time flush: interval=N ms, partial chunks sent=K`, where K counts the responses that were sent by time.
- If N is longer than a receive window and shorter than the gap behind it, every window arrives as one response of its own. A shorter N splits a window; a longer one can put several windows into one response.

What does not change:

- A response still carries no time stamp, tick or window mark. Windows are cut by counting pairs, and a receive FIFO overflow is still reported only in the terminal reply.
- Whole-upload runs (`run_seq`, with or without a streamed reply) are not flushed.
- The refill rule, the lease and every other time rule of the run.
- Nothing is dropped. The server keeps four response buffers. When all of them are waiting for the client, a flush waits too and the pairs stay in the response that is being filled; the info line `rx chunk pool` counts the passes in which that happened.

The interval is measured on the time base of the refill guard: the monotonic clock on the board, simulated FPGA time in `marga_sim` (see [RTL simulator](#rtl-simulator)). The server sets `TCP_NODELAY` on the connection of every streamed run, so that a small response is not held back for the acknowledgement of the one before it. If the socket option cannot be set, the run goes on and the terminal reply carries a warning.

## Scope

TX streaming uses the existing Marga image with the tested deterministic instruction subset and GPA-FHDO configuration. Gradient park words and register timing are tied to the supported hardware configuration. Trigger-dependent sequences, other gradient boards, and other hardware timing require independent validation. Hardware owners establish waveform, shim, amplifier, and operating limits. The software activity lease and refill-fault paths depend on the ARM server continuing to run. The independent FPGA gradient watchdog is separate work.

## Offline checks

With Zig and the installed Python client dependencies available, run the native
loopback fixture from the MaRCoS checkout. It exercises both modes against
synthetic MMIO, including ordered Rx during upload, instruction-memory wrap,
late refill, Cancel, disconnect, and recovery. It also checks that TX streaming leaves
legacy gradient calibration intact.

```sh
python3 -B server/tests/check_tx_stream.py --client-smoke
PYTHONPATH=client/src python3 -B client/tests/test_incremental.py
```

`server/tests/check_tx_stream_clock.py` builds and runs a unit test of the two
time bases described below, on a local socket pair.

`server/tests/check_tx_stream_rx_flush.py` builds the same loopback fixture and
checks `--tx-stream-rx-flush-ms` as `marcos_server` reads it, the capability
reply, one run with the flush on and one without, and, with a sender thread
slowed down for the purpose, a flush that finds no free Rx buffer. In that
second build the server also prints what the system reports for `TCP_NODELAY`
on the connection of a streamed run; the check requires that it is set.

## RTL simulator

`marga_sim` links the server sources to the Verilated Marga core. It accepts
the server's `--experimental-tx-streaming-gpa-fhdo`, `--tx-stream-rx-flush-ms`
and `--max-request-mib` options, so both TX streaming protocols can run against
the RTL. TX streaming
is off unless the flag is given, as on the server. `just test-marga-sim` runs
`client/tests/test_marga_sim.py` after the whole-upload tests.
`just test-marga-sim-streaming` runs the TX streaming suite,
`client/tests/test_marga_sim_streaming.py`: both protocols through the Python
client, checked in the simulator's output log on the clock cycle. For the one
test that takes TXS2 beyond its ARM staging ring, the recipe also builds a
second simulator with a ring of 131,072 words in `marga/build-small-ring`
(`just build-marga-sim-small-ring`).

The server measures its TX streaming time rules on two time bases
(`server/src/tx_stream_clock.hpp`). On the board both are the monotonic
clock. A simulated FPGA advances only inside bus accesses and far slower than
real time, so `marga_sim` supplies simulated time for one of them:

| Rule | Time base in `marga_sim` |
| --- | --- |
| Refill guard on the committed instruction frontier | Simulated FPGA time: model clock cycles at 122.88 MHz. A refill is late when the simulated FPGA is about to run out of committed instructions, however long that takes on the wall clock. |
| Rx flush interval (`--tx-stream-rx-flush-ms`) | Simulated FPGA time, read once per pass of the server loop together with the refill guard. An interval of 1 ms is 122,880 model clock cycles. |
| Time the server gives the sequencer to stop (2 ms to leave a program without a `WAIT`, 250 ms in all) | Simulated FPGA time. This rule applies to every halt, not only to TX streaming. |
| Host activity lease | Wall clock. Host silence is a property of the client, not of the model. |
| Handshake, reply and drain time-outs | Wall clock. They are waits on the socket. |

Further `marga_sim` options, for running a private instance next to others:

| Option | Meaning |
| --- | --- |
| `--listen ADDRESS` | IPv4 address to listen on. Default `127.0.0.1`. |
| `--port PORT` | TCP port. Default 11111. With 0 the system chooses a free port; the `Listening on` line on stderr reports it. |
| `--mem-file PATH` | Existing 516 KiB file that stands in for the device memory. Default `/tmp/marcos_server_mem`. |
| `--max-sim-cycles N` | Simulated-time limit in clock cycles. Default 100,000,000 (0.81 s of FPGA time); 0 removes it. |
| `--stall-cycles N` | Hold one bus access of the server up for N clock cycles while the FPGA model runs on. Default 0: never. |
| `--stall-at CYCLE` | The access held up is the first one at or after this clock cycle. Default 0. |

When the simulated-time limit is reached the model stops. `marga_sim` reports
it once on stderr, registers read as zero from then on, every reply carries
an error that names the limit, and the exit status is 3.

A server that stalls costs no simulated time, because the model advances only
inside bus accesses. `--stall-cycles` makes one access take that long instead:
to the FPGA, a server that is off the bus. `marga_sim` reports the clock
cycles of the stall on stderr. With a refill withheld and a stall across the
end of the committed instructions, the FPGA runs into the FINISH sentinel by
itself; without a stall the server always stops it first.

## Circular ARM ingress (TXS2)

TXS2 is explicitly selected independently of the original TXS1 session. Look
for `resident_tx_modes.general_ring.protocol == "TXS2"` on the status socket.
Python callers select it with `query_tx_stream(status_socket, prefer_ring=True)`.
An unsupported server rejects that capability query. The original `general`
advertisement and TXS1 default still use the original session.

The TXS2 capability includes the total program limit `max_words`, the maximum
ARM staging capacity `buffer_words`, and the FPGA initial fill limit
`max_prefill_words`. All three are measured in instruction words. The total
program can exceed the ARM staging capacity. Choose a startup prefix within
the staging capacity and verify the time in the actual FPGA initial fill.
The server retains the current deterministic instruction, park, readiness,
and committed-time checks. The protocol supports up to 67,108,864 program
words, with an ARM staging capacity of up to 1,048,576 words in a production
build. Both the total bound and the startup count include FINISH when present.

TXS2 uses the TXS1 wire fields with these changes:

| Message | TXS2 fields |
| --- | --- |
| `TXS2` | Same fields as `TXS1`. The total word bound is independent of the ARM staging capacity. |
| `RDYG` | 16-byte run ID, `u32` accepted startup words, `u64` admitted prefix ticks, `u64` actual FPGA prefill ticks, `u32` initial exclusive word credit |
| Credit | MessagePack `["tx_credit", run_id_bytes, exclusive_word_limit]` after Start |

DATA and FINL carry absolute word offsets for the entire program. DATA can
send through an exclusive credit limit, and FINL consumes one word of credit.
The initial credit is the smaller of the run bound and ARM staging capacity.
Later credits increase cumulatively as slots are reclaimed. The server
preserves the protected timing range used by the refill guard. Frame data
becomes available to the FPGA only after the complete frame has passed
validation. One session has one Ready, one Start, and one FINISH across all
ARM and FPGA wraps.

A stalled producer can still send PING and Cancel while waiting for credit.
Read and drain the connection during upload, including while waiting for
credit. Rx packets and the terminal reply keep their TXS1 meanings. Plan
startup and transport headroom for the actual producer and link. A late
refill is a failed acquisition.

### Large offline reference

Use the localhost fixture to exercise a privately stored binary reference
larger than the ARM staging ring. The JSON manifest supplies the word count
`words`, `instruction_sha256`, `program_bound_words`,
`modeled_startup_words_actual`, cumulative `piece_word_ends`, `window_count`,
and `raw_samples_per_window`. The runner checks the stream using uniform
frames and then the original compiler piece boundaries. It checks every
decoded word against a reference fingerprint, simulated ticks, and ordered
synthetic I/Q. The reference stays outside the repository.

```sh
PYTHONPATH=client/src python3 -B server/tests/check_tx_ring_program.py /path/to/program.bin /path/to/manifest.json --output /path/to/tx-ring-result.json
```
