#!/usr/bin/env python3
#
# Base definitions and functions used for marga testing/simulation

import dataclasses
import sys, os, subprocess, warnings, socket, unittest, time
import numpy as np
import matplotlib.pyplot as plt

import marcos_client.server_comms as sc

import marcos_client.marcompile as mc
import marcos_client.experiment as exp
import marcos_client.grad_board as gb
from marcos_client.marcos_config import MarcosConfig, GradBoard

import pdb
st = pdb.set_trace

# Shared MarcosConfig for the marcos_client test scripts (test_marga.py,
# test_server.py, test_long_sequence.py, test_noise.py, and this file's
# simulator suite consumed by test_marga_model.py).
#
# The default targets the localhost marga simulator with an OCRA1 gradient
# board. To run the tests against real hardware, edit these values (e.g.
# ip_address="192.168.1.189", grad_board=GradBoard.GPA_FHDO).
TEST_CONFIG = MarcosConfig(
    ip_address="localhost",
    grad_board=GradBoard.OCRA1,
)

ip_address = TEST_CONFIG.ip_address
port = TEST_CONFIG.port

# Anchor path lookups (csvs, marga source tree) to this file's directory so
# tests work regardless of CWD (e.g. ``python -m unittest`` from client/,
# pytest from the repo root, or IDE runners).
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
CSVS_DIR = os.path.join(TESTS_DIR, "csvs")

# simulation configuration
marga_sim_path = os.path.normpath(os.path.join(TESTS_DIR, "..", "..", "marga"))
marga_sim_csv = os.path.join("/tmp", "marga_sim.csv")

# Set to True to debug with GTKWave -- just do one test at a time!
marga_sim_fst_dump = False
marga_sim_fst = os.path.join("/tmp", "marga_sim.fst")

# Arguments for compare_csv when running gradient tests
fhd_config = {
    'initial_bufs': np.array([
        # see marga.sv, gradient control lines (lines 186-190, 05.02.2021)
        # strobe for both LSB and LSB, reset_n = 1, spi div = 10, grad board select (1 = ocra1, 2 = gpa-fhdo)
        (1 << 9) | (1 << 8) | (10 << 2) | 2,
        0, 0,
        0, 0,
        0, 0, 0, 0,
        0, 0, 0, 0, 0, 0,
        0, 0], dtype=np.uint16),
    'latencies': np.array([
        0, 276, 276, # grad latencies match SPI div
        0, 0, # rx
        0, 0, 0, 0, # tx
        0, 0, 0, 0, 0, 0, # lo phase
        0, 0 # gates and LEDs, RX config
    ], dtype=np.uint16)}

oc1_config = {
    'initial_bufs': np.array([
        # see marga.sv, gradient control lines (lines 186-190, 05.02.2021)
        # strobe for both LSB and LSB, reset_n = 1, spi div = 10, grad board select (1 = ocra1, 2 = gpa-fhdo)
        (1 << 9) | (1 << 8) | (10 << 2) | 1,
        0, 0,
        0, 0,
        0, 0, 0, 0,
        0, 0, 0, 0, 0, 0,
        0, 0], dtype=np.uint16),
    'latencies': np.array([
        0, 268, 268, # grad latencies match SPI div
        0, 0, # rx
        0, 0, 0, 0, # tx
        0, 0, 0, 0, 0, 0, # lo phase
        0, 0 # gates and LEDs, RX config
    ], dtype=np.uint16)}

# Default gradient board for simulator tests. Mirrors ``TEST_CONFIG.grad_board``
# so that ``default_config()`` and the compare_* helpers agree with the shared
# ``TEST_CONFIG`` unless a test explicitly overrides via ``set_grad_board`` or
# the ``grad_board`` kwarg on the helpers below.
current_grad_board = TEST_CONFIG.grad_board

_gb_orig = None
_gb_changed = False


def set_grad_board(gb):
    """Temporarily set the default grad_board used by compare_* helpers.

    Preserves the previous value so restore_grad_board() can undo the change.
    """
    global _gb_orig, _gb_changed, current_grad_board
    if not _gb_changed:
        _gb_orig = current_grad_board
    current_grad_board = gb
    _gb_changed = True


def restore_grad_board():
    """Restore the default grad_board saved by the last set_grad_board call."""
    global _gb_changed, current_grad_board
    if _gb_changed:
        current_grad_board = _gb_orig
        _gb_changed = False


# Default MarcosConfig for simulator tests. Derived from ``TEST_CONFIG``
# but with the grad_board swapped for the currently-selected one (via
# ``set_grad_board``). Individual tests can override via the ``grad_board``
# argument on compare_* helpers.
def default_config(grad_board=None):
    return dataclasses.replace(
        TEST_CONFIG,
        grad_board=grad_board or current_grad_board,
    )

def compare_csv(fname, sock, proc,
                 initial_bufs=np.zeros(mc.MARGA_BUFS, dtype=np.uint16),
                 latencies=np.zeros(mc.MARGA_BUFS, dtype=np.uint32),
                 self_ref=True, # use the CSV source file as the reference file to compare the output with
                 grad_board=None,
                 ):

    board = grad_board or current_grad_board
    source_csv = os.path.join(CSVS_DIR, fname + ".csv")
    lc = mc.csv2bin(source_csv, board,
                    quick_start=False, initial_bufs=initial_bufs, latencies=latencies)
    data = np.array(lc, dtype=np.uint32)

    # run simulation
    rx_data, msgs = sc.command({'run_seq': data.tobytes()} , sock)

    # halt simulation
    sc.send_packet(sc.construct_packet({}, 0, command=sc.close_server_pkt), sock)
    sock.close()
    proc.wait(1) # wait a short time for simulator to close

    # compare resultant CSV with the reference
    if self_ref:
        rdata = np.loadtxt(source_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)
        sdata = np.loadtxt(marga_sim_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)

        rdata[1:,0] -= rdata[1,0] # subtract off initial offset time
        sdata[1:,0] -= sdata[1,0] # subtract off initial offset time

        return rdata.tolist(), sdata.tolist()
    else:
        ref_csv = os.path.join(CSVS_DIR, "ref_" + fname + ".csv")
        with open(ref_csv, "r") as ref:
            refl = ref.read().splitlines()
        with open(marga_sim_csv, "r") as sim:
            siml = sim.read().splitlines()
        return refl, siml

def compare_dict(source_dict, ref_fname, sock, proc,
                 initial_bufs=np.zeros(mc.MARGA_BUFS, dtype=np.uint16),
                 latencies=np.zeros(mc.MARGA_BUFS, dtype=np.uint32),
                 ignore_start_delay=True,
                 grad_board=None,
                 ):

    board = grad_board or current_grad_board
    lc = mc.dict2bin(source_dict, board, initial_bufs=initial_bufs, latencies=latencies)
    data = np.array(lc, dtype=np.uint32)

    # run simulation
    rx_data, msgs = sc.command({'run_seq': data.tobytes()} , sock)

    # halt simulation
    sc.send_packet(sc.construct_packet({}, 0, command=sc.close_server_pkt), sock)
    sock.close()
    proc.wait(1) # wait a short time for simulator to close

    ref_csv = os.path.join(CSVS_DIR, ref_fname + ".csv")
    with open(ref_csv, "r") as ref:
        refl = ref.read().splitlines()
    with open(marga_sim_csv, "r") as sim:
        siml = sim.read().splitlines()
    # return refl, siml

    ref_csv = os.path.join(CSVS_DIR, ref_fname + ".csv")
    if ignore_start_delay:
        rdata = np.loadtxt(ref_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)
        sdata = np.loadtxt(marga_sim_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)

        rdata[1:,0] -= rdata[1,0] # subtract off initial offset time
        sdata[1:,0] -= sdata[1,0] # subtract off initial offset time

        return rdata.tolist(), sdata.tolist()
    else:
        with open(ref_csv, "r") as ref:
            refl = ref.read().splitlines()
        with open(marga_sim_csv, "r") as sim:
            siml = sim.read().splitlines()
        return refl, siml

def expt_run(e):
    """ Function for customising how compare_expt_dict() runs Experiments; e.g. for testing different Experiment methods etc
    (see test_lo_change_expt in test_marga_model.py for an example)"""
    rx_data, msgs = e.run()
    return rx_data, msgs

def compare_expt_dict(source_dict, ref_fname, sock, proc,
                      # initial_bufs=np.zeros(mc.MARGA_BUFS, dtype=np.uint16),
                      # latencies=np.zeros(mc.MARGA_BUFS, dtype=np.uint32),
                      ignore_start_delay=True,
                      run_fn=expt_run,
                      grad_board=None,
                      **kwargs):
    """Arguments the same as for compare_dict(), except that the source
    dictionary is in floating-point units, and the kwargs are passed
    to the Experiment class constructor. Note that the initial_bufs
    and latencies are supplied to the Experiment class from the
    classes in grad_board.py.

    grad_board: overrides the module-level ``current_grad_board`` when
    building the localhost MarcosConfig for the Experiment.
    """

    config = default_config(grad_board)
    e = exp.Experiment(config=config, prev_socket=sock, seq_dict=source_dict, **kwargs)

    # run simulation
    rx_data, msgs = run_fn(e)

    # halt simulation
    sc.send_packet(sc.construct_packet({}, 0, command=sc.close_server_pkt), sock)
    sock.close()
    proc.wait(1) # wait a short time for simulator to close

    ref_csv = os.path.join(CSVS_DIR, ref_fname + ".csv")
    with open(ref_csv, "r") as ref:
        refl = ref.read().splitlines()
    with open(marga_sim_csv, "r") as sim:
        siml = sim.read().splitlines()
    # return refl, siml

    ref_csv = os.path.join(CSVS_DIR, ref_fname + ".csv")
    if ignore_start_delay:
        rdata = np.loadtxt(ref_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)
        sdata = np.loadtxt(marga_sim_csv, skiprows=1, delimiter=',', comments='#').astype(np.uint32)

        rdata[1:,0] -= rdata[1,0] # subtract off initial offset time
        sdata[1:,0] -= sdata[1,0] # subtract off initial offset time

        return rdata.tolist(), sdata.tolist()
    else:
        with open(ref_csv, "r") as ref:
            refl = ref.read().splitlines()
        with open(marga_sim_csv, "r") as sim:
            siml = sim.read().splitlines()
        return refl, siml

# ---------------------------------------------------------------------------
# Helpers for the halt and gradient-park tests in test_marga_model.py

# Columns of the simulator's output trace (marga_model.cpp, struct marga_csv)
CSV_TICKS = 0
CSV_FHD = slice(5, 9) # GPA-FHDO DAC outputs: x, y, z, z2
CSV_OC1 = slice(9, 13) # OCRA1 DAC outputs: x, y, z, z2
CSV_GATES = slice(21, 24) # tx_gate, rx_gate, trig_out
CSV_LEDS = 24

FHD_ZERO = 0x8000 # GPA-FHDO DAC code for zero current
fhd_park_words = list(gb.GPAFHDO._GRAD_ZERO_WORDS)
oc1_park_words = list(gb.OCRA1._GRAD_ZERO_WORDS)

def close_sim(sock, proc):
    """Stop the simulator, so that its output trace is complete on disk."""
    sc.send_packet(sc.construct_packet({}, 0, command=sc.close_server_pkt), sock)
    sock.close()
    proc.wait(5)

def read_sim_trace():
    """The simulator's output trace: one row of integers per output change."""
    return np.loadtxt(marga_sim_csv, skiprows=1, delimiter=',', comments='#', ndmin=2).astype(np.int64)

def output_states(trace, columns):
    """Successive distinct values of some trace columns, as a list of (ticks, values)."""
    states = []
    for row in trace:
        values = tuple(int(v) for v in np.atleast_1d(row[columns]))
        if not states or values != states[-1][1]:
            states.append((int(row[CSV_TICKS]), values))
    return states

def fhd_sequence(spi_div, values=(0x1111, 0x2222, 0x3333, 0x4444)):
    """Machine code of a short GPA-FHDO sequence that sets the four gradient
    channels to the given DAC codes, one after the other, and finishes.

    Like every compiled GPA-FHDO sequence it leaves the gradient control word
    (buffer 0) with the board enabled and with the serialiser strobed by MSB
    as well as LSB writes, and it leaves the last DAC code in the LSB buffer.
    """
    initial_bufs = fhd_config['initial_bufs'].copy()
    initial_bufs[0] = (1 << 9) | (1 << 8) | (spi_div << 2) | 2
    step = 2 * 24 * (spi_div + 1) + 100 # ticks between updates: about two SPI transfers
    keys = ('fhdo_vx', 'fhdo_vy', 'fhdo_vz', 'fhdo_vz2')
    d = {key: (np.array([(k + 1) * step + 1000]), np.array([value])) for k, (key, value) in enumerate(zip(keys, values))}
    return np.array(mc.dict2bin(d, GradBoard.GPA_FHDO, initial_bufs=initial_bufs,
                                latencies=fhd_config['latencies']), dtype=np.uint32)

def oc1_sequence(spi_div, values=(100001, 120002, 130003, 140004)):
    """As fhd_sequence(), for the OCRA1: one simultaneous update of the four channels."""
    initial_bufs = oc1_config['initial_bufs'].copy()
    initial_bufs[0] = (1 << 9) | (1 << 8) | (spi_div << 2) | 1
    keys = ('ocra1_vx', 'ocra1_vy', 'ocra1_vz', 'ocra1_vz2')
    d = {key: (np.array([1000]), np.array([value])) for key, value in zip(keys, values)}
    return np.array(mc.dict2bin(d, GradBoard.OCRA1, initial_bufs=initial_bufs,
                                latencies=oc1_config['latencies']), dtype=np.uint32)

def park_states(before, parked):
    """Output states while four channels go from 'before' to 'parked' one after the other, in channel order."""
    return [tuple(parked[:k]) + tuple(before[k:]) for k in range(len(before) + 1)]

def last_change_ticks(states):
    """For each column of output_states(), the tick of its last change."""
    ticks = [None] * len(states[0][1])
    for (_, old), (tick, new) in zip(states[:-1], states[1:]):
        for k, (a, b) in enumerate(zip(old, new)):
            if a != b:
                ticks[k] = tick
    return ticks
