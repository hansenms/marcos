set shell := ['bash', '-ceuo', 'pipefail']

marga_build_dir := "marga/build"

# A second marga_sim, built with a TX streaming staging ring of 131,072
# words instead of 1,048,576 (the size the native fixture also tests with),
# so that a test can take TXS2 beyond one ring with a short program.
marga_small_ring_build_dir := "marga/build-small-ring"

# Cross-compiled marcos_server build tree. Sits directly under
# `server/src/` (next to CMakeLists.txt)
marcos_server_build_dir := "server/src/build"

# Where release-style staged artifacts land: the renamed marcos_server
# binary, the FPGA .bit/.dtbo copied from extras/, and a SHA256SUMS
# manifest. CI uploads the contents of this directory as GitHub Release
# assets; locally it's useful for inspecting what a release would ship.
marcos_release_dir := "server/dist"

rp_hostname := env_var_or_default('MARCOS_RP_HOST', '')

# Version string embedded in release artifact filenames.
# On CI this is derived from server/VERSION (e.g. v1.0.7); locally it defaults
# to `dev-<short-sha>` so the same recipe works without a tag.
marcos_server_version := env_var_or_default('MARCOS_SERVER_VERSION', '')

# Shell snippet shared by the marga_sim configure/build recipes below.
# Sets zig as a hermetic C/C++ toolchain (see the recipe headers for
# rationale) and prepends the pixi env's include and lib dirs to the
# usual flag env vars so Verilator's FST tracer can find lz4.h / -llz4
# / zlib.h / -lz on Verilator 5.050+.
marga_build_env := '''
    export CC="zig cc"
    export CXX="zig c++"
    export CFLAGS="-I${CONDA_PREFIX}/include${CFLAGS:+ ${CFLAGS}}"
    export CXXFLAGS="-I${CONDA_PREFIX}/include${CXXFLAGS:+ ${CXXFLAGS}}"
    export LDFLAGS="-L${CONDA_PREFIX}/lib${LDFLAGS:+ ${LDFLAGS}}"
'''

@default: build-marga-sim test


########################################
# Marga Sim section
########################################

# Configure the marga Verilator simulator build directory.
#
# generates Ninja, builds in Release, uses zig as a hermetic C/C++ toolchain, and pins
# VERILATOR_THREADS=1 because single-threaded Verilator is much faster
# for the tests here (synchronization overhead dominates for a model
# this small, and a mismatch between build-time thread count and the
# runtime VerilatedContext default can crash the sim).
#
# Why zig cc / zig c++: Verilator 5.050+ pulls `lz4.h` and `-llz4` into
# its FST tracer, which we satisfy from the pixi env's $CONDA_PREFIX.
# zig's hermetic sysroot means the linker never mixes conda's ld with
# system glibc (which produces `_dl_sym@GLIBC_PRIVATE` unresolved
# references when the two disagree).
[group('Marga Sim')]
configure-marga-sim:
    #! /usr/bin/env bash
    set -euo pipefail

    mkdir -p {{marga_build_dir}}
    cd {{marga_build_dir}}

    {{ marga_build_env }}

    cmake \
        -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DVERILATOR_THREADS=1 \
        ../src

[group('Marga Sim')]
@clean-marga-sim:
    rm -rf {{marga_build_dir}} {{marga_small_ring_build_dir}}

[group('Marga Sim')]
build-marga-sim:
    #! /usr/bin/env bash
    set -euo pipefail

    if [ ! -f "{{marga_build_dir}}/build.ninja" ]; then
        just configure-marga-sim
    fi

    {{ marga_build_env }}

    cmake --build {{marga_build_dir}}

# Build marga_sim with the small TX streaming staging ring (see above).
[group('Marga Sim')]
build-marga-sim-small-ring:
    #! /usr/bin/env bash
    set -euo pipefail

    {{ marga_build_env }}
    export CXXFLAGS="-DMARCOS_TX_STREAM_RING_WORDS=131072 ${CXXFLAGS}"

    if [ ! -f "{{marga_small_ring_build_dir}}/build.ninja" ]; then
        mkdir -p {{marga_small_ring_build_dir}}
        (cd {{marga_small_ring_build_dir}} && cmake -G Ninja -DCMAKE_BUILD_TYPE=Release -DVERILATOR_THREADS=1 ../src)
    fi

    cmake --build {{marga_small_ring_build_dir}}


########################################
# Tests section
########################################

# Client-side unittest suite against the marga Verilator simulator.
#
# `args` are forwarded to `python -m unittest` (e.g.
# `just test-marga-sim -k test_single_quick` to run one test).
[group('Tests')]
test-marga-sim *args: build-marga-sim
    #! /usr/bin/env bash
    set -euo pipefail

    cd client/tests
    python -m unittest test_marga_model test_marga_sim {{args}}

# TX streaming (TXS1 and TXS2) against the marga Verilator simulator. Every
# test starts its own marga_sim with --experimental-tx-streaming-gpa-fhdo on
# a port chosen by the system, and checks the simulator's output log. One
# test uses the simulator with the small staging ring.
#
# `args` are forwarded to `python -m unittest`.
[group('Tests')]
test-marga-sim-streaming *args: build-marga-sim build-marga-sim-small-ring
    #! /usr/bin/env bash
    set -euo pipefail

    cd client/tests
    python -m unittest test_marga_sim_streaming {{args}}

# Client-side unit tests that need neither the simulator nor a Red Pitaya.
# test_tx_stream uses socket pairs and skips its one test of the native
# fixture (server/tests/check_tx_stream.py --client-smoke runs that one).
#
# `args` are forwarded to `python -m unittest`.
[group('Tests')]
test-client-offline *args:
    #! /usr/bin/env bash
    set -euo pipefail

    cd client/tests
    python -m unittest test_range_checks test_experiment_offline \
        test_incremental test_compiler_inputs test_tx_stream {{args}}

# Client-side unittest suite against a real marcos_server on a Red Pitaya.
#
# Skipped when MARCOS_RP_HOST is unset. `args` are forwarded to
# `python -m unittest`.
[group('Tests')]
test-marcos-server *args:
    #! /usr/bin/env bash
    set -euo pipefail

    if [ -z "{{rp_hostname}}" ]; then
        printf '\033[1;33mMARCOS_RP_HOST is not set, skipping marcos_server tests.\033[0m\n' >&2
        exit
    fi

    cd client/tests
    python -m unittest test_server {{args}}

[group('Tests')]
test *args: test-marga-sim test-marcos-server


########################################
# Client PyPI packaging
########################################

# Build sdist and wheel for the marcos-client Python package.
# Artefacts land in client/dist/.
[group('Package')]
build-client:
    #! /usr/bin/env bash
    set -euo pipefail
    rm -rf client/dist
    cd client && python -m build

# Run twine's PyPI-compatibility checks against everything in client/dist.
[group('Package')]
check-client: build-client
    #! /usr/bin/env bash
    set -euo pipefail
    python -m twine check client/dist/*

# Upload client/dist/* to TestPyPI. Requires TWINE_USERNAME=__token__ and
# TWINE_PASSWORD set to a TestPyPI API token in the environment.
[group('Package')]
publish-client-test: check-client
    #! /usr/bin/env bash
    set -euo pipefail
    python -m twine upload --repository testpypi client/dist/*

# Upload client/dist/* to real PyPI. Requires TWINE_USERNAME=__token__ and
# TWINE_PASSWORD set to a PyPI API token in the environment.
[group('Package')]
publish-client: check-client
    #! /usr/bin/env bash
    set -euo pipefail
    python -m twine upload client/dist/*

# Build the client wheel, run twine checks, and install it locally into
# the current pixi environment for manual testing before merging.
[group('Package')]
preview-client: check-client
    #! /usr/bin/env bash
    set -euo pipefail
    pip install --force-reinstall --no-deps client/dist/*.whl
    version=$(python -c "from marcos_client import __version__; print(__version__)")
    echo ""
    echo "Preview installed: marcos-client ${version}"
    echo "Wheel: $(ls client/dist/*.whl)"


########################################
# marcos_server cross-compile / release section
########################################

# Configure the marcos_server cross-compile build for the Red Pitaya
# (armv7l, musl libc).
#
# uses zig as a hermetic C/C++ toolchain, with `-target arm-linux-musleabihf` baked
# into CC/CXX so CMake preserves the target on every compiler invocation
# (this survives server/src/CMakeLists.txt overwriting CMAKE_*_FLAGS,
# because CC's fixed args become part of CMAKE_C_COMPILER, not
# CMAKE_C_FLAGS). `-DCMAKE_SYSTEM_NAME=Linux` /
# `-DCMAKE_SYSTEM_PROCESSOR=armv7l` selects the cross-compile branch of
# server/src/CMakeLists.txt. No separate toolchain file is required.
#
# The board can still build the server natively with its own cmake/make
# — see server/readme.org — but that path is for on-device dev work.
# Release artifacts come from this cross-compile so they're reproducible
# on an ordinary hosted CI runner without a Red Pitaya in the loop
[group('marcos_server')]
configure-marcos-server-executable:
    #! /usr/bin/env bash
    set -euo pipefail

    mkdir -p {{marcos_server_build_dir}}
    cd {{marcos_server_build_dir}}

    export CC="zig cc -target arm-linux-musleabihf"
    export CXX="zig c++ -target arm-linux-musleabihf"
    cmake \
        -G Ninja \
        -DCMAKE_SYSTEM_NAME=Linux \
        -DCMAKE_SYSTEM_PROCESSOR=armv7l \
        -DCMAKE_BUILD_TYPE=Release \
        ..

[group('marcos_server')]
@clean-marcos-server:
    rm -rf {{marcos_server_build_dir}}

[group('marcos_server')]
build-marcos-server-executable:
    #! /usr/bin/env bash
    set -euo pipefail

    if [ ! -f "{{marcos_server_build_dir}}/build.ninja" ]; then
        just configure-marcos-server-executable
    fi

    cmake --build {{marcos_server_build_dir}}

# Stage release artifacts under {{marcos_release_dir}}: the versioned
# marcos_server binary, the matching FPGA bitstream / device-tree overlay
# from extras/, and a SHA256SUMS manifest covering all four. The server
# binary and gateware are as tightly coupled as the client and server, so
# they ship in the same release and hash together.
[group('marcos_server')]
package-marcos-server: build-marcos-server-executable
    #! /usr/bin/env bash
    set -euo pipefail

    version="{{marcos_server_version}}"
    if [ -z "$version" ]; then
        # Local dev default: never collides with a real tag.
        version="dev-$(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
    fi

    dist="{{marcos_release_dir}}"
    rm -rf "$dist"
    mkdir -p "$dist"

    server_asset="marcos_server-${version}-armv7l-musl"
    cp "{{marcos_server_build_dir}}/marcos_server" "$dist/$server_asset"
    chmod +x "$dist/$server_asset"

    # FPGA gateware is versioned with the server binary it talks to.
    cp extras/marcos_fpga_rp-122.bit      "$dist/marcos_fpga_rp-122-${version}.bit"
    cp extras/marcos_fpga_rp-122.bit.bin  "$dist/marcos_fpga_rp-122-${version}.bit.bin"
    cp extras/marcos_fpga_rp-122.dtbo     "$dist/marcos_fpga_rp-122-${version}.dtbo"

    # One combined checksum manifest so consumers can verify the whole
    # release set with a single `sha256sum -c SHA256SUMS`.
    (
        cd "$dist"
        sha256sum \
            "$server_asset" \
            "marcos_fpga_rp-122-${version}.bit" \
            "marcos_fpga_rp-122-${version}.bit.bin" \
            "marcos_fpga_rp-122-${version}.dtbo" \
            > SHA256SUMS
    )

    echo "Staged release artifacts in $dist:"
    ls -1 "$dist"

# Build a local preview/test version of marcos_server for manual
# testing before merging to main.  Produces the same artifacts as
# `package-marcos-server` but forces a
# `v<server-version>-preview.<short-sha>` version string and prints
# verification info.
[group('marcos_server')]
preview-marcos-server:
    #! /usr/bin/env bash
    set -euo pipefail
    server_version="$(tr -d '[:space:]' < server/VERSION)"
    export MARCOS_SERVER_VERSION="v${server_version}-preview.$(git rev-parse --short=12 HEAD)"
    just package-marcos-server
    echo ""
    echo "Preview build ready — artifacts in {{marcos_release_dir}}/"
    echo "Version: $MARCOS_SERVER_VERSION"
    if command -v file >/dev/null 2>&1; then
        file "{{marcos_release_dir}}/marcos_server-${MARCOS_SERVER_VERSION}-armv7l-musl"
    fi
