set shell := ['bash', '-ceuo', 'pipefail']

marga_build_dir := "marga/build"

rp_hostname := env_var_or_default('MARCOS_RP_HOST', '')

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
# Mirrors monarch's `configure-marga-sim` recipe: generates Ninja, builds
# in Release, uses zig as a hermetic C/C++ toolchain, and pins
# VERILATOR_THREADS=1 because single-threaded Verilator is much faster
# for the tests here (synchronization overhead dominates for a model
# this small, and a mismatch between build-time thread count and the
# runtime VerilatedContext default can crash the sim).
#
# Why zig cc / zig c++: Verilator 5.050+ pulls `lz4.h` and `-llz4` into
# its FST tracer, which we satisfy from the pixi env's $CONDA_PREFIX.
# zig's hermetic sysroot means the linker never mixes conda's ld with
# system glibc (which produces `_dl_sym@GLIBC_PRIVATE` unresolved
# references when the two disagree). It also matches how monarch drives
# the same build via `just build-marga-sim`.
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
    rm -rf {{marga_build_dir}}

[group('Marga Sim')]
build-marga-sim:
    #! /usr/bin/env bash
    set -euo pipefail

    if [ ! -f "{{marga_build_dir}}/build.ninja" ]; then
        just configure-marga-sim
    fi

    {{ marga_build_env }}

    cmake --build {{marga_build_dir}}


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

    cd client
    PYTHONPATH="src:tests${PYTHONPATH:+:${PYTHONPATH}}" \
        python -m unittest test_marga_model {{args}}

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

    cd client
    PYTHONPATH="src:tests${PYTHONPATH:+:${PYTHONPATH}}" \
        python -m unittest test_server {{args}}

[group('Tests')]
test *args: test-marga-sim test-marcos-server
