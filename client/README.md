# marcos_client

Python client for the [MaRCoS](https://github.com/marcos-mri/marcos) MRI control
system. It provides the sequence compiler, server communication primitives,
gradient-board support, and the high-level `Experiment` API used to control a
MaRCoS system.

See the [MaRCoS wiki](https://github.com/vnegnev/marcos_extras/wiki),
specifically the [Using MaRCoS](https://github.com/vnegnev/marcos_extras/wiki/using_marcos)
and [MaRCoS internals](https://github.com/vnegnev/marcos_extras/wiki/marcos_internals)
pages, for background.

## Experimental TX streaming

The TX streaming client uses the `TXS1` protocol and starts execution after the
server verifies a startup prefix.
It can send later instructions while it receives raw I/Q data. From the
repository root, install the client from this branch in your Python environment.

```sh
python -m pip install -e ./client
```

- Use `marcos_client.tx_stream.query_tx_stream()` to check server capability and
  idle state on a status connection.
- Use `marcos_client.tx_stream.run_tx_stream()` on a dedicated run connection.
  Supply the entire program, or supply a startup prefix and an iterable of
  later pieces. Pass the expected I/Q counts so the client can check receive
  completeness. Use `on_rx` to consume raw samples and `cancel` to request Stop.
- Use `Experiment.prepare_compiler_inputs()` after adding the waveform to
  obtain the initialized channels, gradient board, initial buffers and
  latencies. This leaves encoding to the caller and also supplies the CIC
  factors, effective receive sample times and DDS frequencies.
- Pass those inputs to `marcos_client.incremental.plan_incremental()` to
  produce instruction pieces and conservative size and timing bounds. Use
  the existing whole-program compiler when a valid split cannot be proved.

```python
from marcos_client.incremental import plan_incremental

prepared = experiment.prepare_compiler_inputs()
plan = plan_incremental(
    prepared.channels, prepared.grad_board, prepared.initial_bufs, prepared.latencies,
)
```

The `Experiment` example below uses the established whole-upload path. The
[TX streaming guide](../docs/tx_streaming.md) describes the separate streaming API, compatible
server configuration, and offline checks.

## Installation

The package supports Python 3.12 through 3.14. Install it and its runtime
dependencies from PyPI:

```sh
python -m pip install marcos-client
```

## Basic usage

Construct a `MarcosConfig` with the server address and gradient board, then
pass it to `Experiment`:

```python
from marcos_client.experiment import Experiment
from marcos_client.marcos_config import GradBoard, MarcosConfig

config = MarcosConfig(
    ip_address="192.168.1.189",  # Use "localhost" for the simulator.
    grad_board=GradBoard.OCRA1,  # Or GradBoard.GPA_FHDO.
)

experiment = Experiment(config=config, lo_freq=2.0)
```

The configuration dataclass does not read files or environment variables.
Applications can construct it from TOML, command-line arguments, environment
variables, or another configuration source.

Creating an `Experiment` opens a connection to the configured MaRCoS server.
See the [examples](https://github.com/marcos-mri/marcos/tree/main/client/examples)
and the MaRCoS wiki for sequence construction and execution examples.

## Output ranges

TX and gradient amplitudes are in units of full scale, from -1 to 1. For the
complex `tx0` and `tx1` keys the limit applies to the real and the imaginary
part separately. `Experiment.add_flodict()` and the gradient boards'
`float2bin()` raise `ValueError` for a value outside that range, for NaN and
for infinity; the message names the channel, the value, its index and its time.
Values are never clipped, so scale a waveform before adding it. Integer DAC
codes given directly, through `Experiment.add_intdict()` or a CSV file, are not
checked by the whole-program compiler. The incremental compiler checks them:
`plan_incremental()` raises `ValueError` for a TX or gradient value that is not
a DAC code of its channel (`marcompile.check_dict_codes()`).
