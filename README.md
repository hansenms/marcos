# MaRCoS

MaRCoS runs MRI pulse sequences on a Red Pitaya and delivers raw receive data
back to the host.

## TX streaming

This branch adds experimental TX streaming using the `TXS1` wire protocol.
The Red Pitaya can start a fixed
sequence while the host is still compiling and sending later instructions.
The same connection carries Rx back to the host during the scan. The server
also supports whole upload through the established MaRCoS interface.

## Where streaming lives

| Directory | Role in TX streaming |
| --- | --- |
| [`client/`](client/README.md#experimental-tx-streaming) | Python session API, incremental compiler, and client tests |
| [`server/`](server/readme.org) | TX streaming request handling, instruction refill, Rx delivery, and offline conformance tests |
| [`docs/`](docs/tx_streaming.md) | Protocol guide, server options, public client API, and offline checks |
| [`marga/`](marga/readme.org) | Existing FPGA firmware used by this branch |
| [`extras/`](extras/readme.org) | Existing FPGA images and supporting assets |

## Start here

- [Build the server and find the TX streaming options](server/readme.org)
- [Install the Python client from source](client/README.md#experimental-tx-streaming)
- [Read the protocol and run the offline checks](docs/tx_streaming.md#offline-checks)

TX streaming is opt-in for the supported GPA-FHDO configuration and deterministic
programs. The portable branch has been verified offline. Hardware qualification
of this build is pending.
