# MaRCoS

MaRCoS runs MRI pulse sequences on a Red Pitaya and delivers raw receive data
back to the host.

## Tx streaming (TXG1)

This branch adds experimental Tx streaming. The Red Pitaya can start a fixed
sequence while the host is still compiling and sending later instructions.
The same connection carries Rx back to the host during the scan. The server
also supports whole upload through the established MaRCoS interface.

## Where streaming lives

| Directory | Role in TXG1 |
| --- | --- |
| [`client/`](client/README.md#experimental-tx-streaming-txg1) | Python session API, incremental compiler, and client tests |
| [`server/`](server/readme.org) | TXG1 request handling, instruction refill, Rx delivery, and offline conformance tests |
| [`docs/`](docs/txg1.md) | Protocol guide, server options, public client API, and offline checks |
| [`marga/`](marga/readme.org) | Existing FPGA firmware used by this branch |
| [`extras/`](extras/readme.org) | Existing FPGA images and supporting assets |

## Start here

- [Build the server and find the TXG1 options](server/readme.org)
- [Install the Python client from source](client/README.md#experimental-tx-streaming-txg1)
- [Read the protocol and run the offline checks](docs/txg1.md#offline-checks)

TXG1 is opt-in for the supported GPA-FHDO configuration and deterministic
programs. The portable branch has been verified offline. Hardware qualification
of this build is pending.
