# marcos_client

Python client for the [MaRCoS](https://github.com/marcos-mri/marcos) MRI control
system. It provides the sequence compiler, server communication primitives,
gradient-board support, and the high-level `Experiment` API used to control a
MaRCoS system.

See the [MaRCoS wiki](https://github.com/vnegnev/marcos_extras/wiki),
specifically the [Using MaRCoS](https://github.com/vnegnev/marcos_extras/wiki/using_marcos)
and [MaRCoS internals](https://github.com/vnegnev/marcos_extras/wiki/marcos_internals)
pages, for background.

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

## Experimental instruction streaming

The [TXG1 guide](../docs/txg1.md) documents the compatible server, the
standalone Python transport, and the incremental compiler.
