# TX streaming protocol (TXS1)

TX streaming overlaps production and upload of a fixed Marga instruction sequence with its execution. A run uses one TCP connection for both instruction upload and received samples. Whole upload is still available through the existing `run_seq` request. Applications choose the path before starting an acquisition. Adaptive feedback during a sequence is outside this protocol.

## Server and Python client

The server advertises the `TXS1` protocol when started with `--experimental-tx-streaming-gpa-fhdo`. The separate `--max-request-mib` option accepts an integer from 32 to 160 and changes the limit for complete legacy requests. The default is 160 MiB, including MessagePack framing. Use `--max-request-mib 32` to apply the former limit.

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

The server sends ordered MessagePack Rx responses `[3, chunk_index, samples]` after Start and ends with the regular MaRCoS terminal response carrying the `run_seq` result and status. Samples are raw I/Q from enabled receiver lanes. The Python client can verify expected sample counts. Applications assemble their own ADC windows.

The current maximum is 16,777,216 words per run and 16,384 words per DATA frame. The FPGA initial fill is at most 65,531 words. An incomplete startup prefix must meet the server's 6,250,000-tick minimum on that initial fill. Its runtime refill guard checks the committed instruction frontier. A complete program exceeding that initial fill is subject to the same reserve check. Keep supplying complete frames or heartbeats during execution. The current server activity lease is three seconds. The client must read and drain Rx even if the acquisition has a quiet interval later on.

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
