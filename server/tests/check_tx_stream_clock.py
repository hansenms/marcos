"""Build and run the unit test of the TX streaming time bases.

From the MaRCoS checkout, with Zig and Python 3.10+ installed:

    python3 server/tests/check_tx_stream_clock.py

The test (tx_stream_clock_test.cpp) drives the server's session code over a
local socket pair with a clock it moves by hand. It checks that the
host-activity lease follows host time only, and that the refill deadline is
decided by the time handed to it. It opens no network socket and no hardware.
"""

import argparse
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--zig', default='zig', help='Zig executable (default: zig on PATH)')
    args = parser.parse_args()
    zig = shutil.which(args.zig)
    if not zig:
        parser.error('Zig was not found.')
    checkout = args.checkout.resolve()
    with TemporaryDirectory(prefix='marcos-tx-stream-clock-') as scratch:
        binary = Path(scratch) / 'tx_stream_clock_test'
        source = checkout / 'server/tests/tx_stream_clock_test.cpp'
        subprocess.run([zig, 'c++', '-std=c++17', '-O1', '-Wall', '-Werror',
                        '-I', str(checkout / 'server/src'), str(source), '-o', str(binary)],
                       check=True, timeout=180)
        subprocess.run([str(binary)], check=True, timeout=60)


if __name__ == '__main__':
    main()
