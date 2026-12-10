#!/usr/bin/env python3
#
# Unit tests for the output range checks of the float-to-DAC
# conversions: Experiment.flo2int() for the TX channels, and
# OCRA1.float2bin() and GPAFHDO.float2bin() for the gradients.
#
# No server, simulator or hardware is needed. To run them, use e.g.:
# python -m unittest test_range_checks
#
# The limits tested here follow from the encodings:
#
#   TX        round(32767 * x), 16-bit 2's complement;      -1, +1 -> codes -32767, 32767
#   OCRA1     round(131071.49 * x), 18-bit 2's complement;  -1, +1 -> codes -131071, 131071
#   GPA-FHDO  round(32767.51 * (x + 1)), 16-bit unsigned;   -1, +1 -> codes 0, 65535
#
# A value is refused when its rounded code lies outside the codes of
# -1 and +1. A value beyond full scale by less than half a DAC step
# still rounds to the full-scale code and is accepted.

import hashlib
import unittest
import warnings

import numpy as np
from numpy.polynomial import Polynomial

import marcos_client.experiment as exp
import marcos_client.grad_board as gb
from marcos_client.marcos_config import MarcosConfig, GradBoard

TX_REAL_KEYS = ['tx0_i', 'tx0_q', 'tx1_i', 'tx1_q']
TX_COMPLEX_KEYS = ['tx0', 'tx1']
GRAD_SUFFIXES = ['vx', 'vy', 'vz', 'vz2'] # channels 0 to 3

# scale, offset, lowest and highest valid code of each kind of output: code = round(scale * (x + offset))
TX_ENC = (32767, 0, -32767, 32767)
OCRA1_ENC = (131071.49, 0, -131071, 131071)
FHDO_ENC = (32767.51, 1, 0, 65535)


def offline_experiment(grad_board, **kwargs):
    """An Experiment that never talks to a server: the socket is only
    used by run(), init_gpa and halt_and_reset."""
    config = MarcosConfig(ip_address="localhost", grad_board=grad_board)
    return exp.Experiment(config=config, prev_socket=object(), **kwargs)


def code_of(enc, x):
    scale, offset, _, _ = enc
    return np.round(scale * (x + offset))


def largest_accepted(enc):
    """The largest float that still rounds to the highest valid code."""
    scale, offset, _, code_max = enc
    x = np.float64((code_max + 0.5) / scale - offset)
    while code_of(enc, x) > code_max:
        x = np.nextafter(x, -np.inf)
    while code_of(enc, np.nextafter(x, np.inf)) <= code_max:
        x = np.nextafter(x, np.inf)
    return x


def smallest_accepted(enc):
    """The smallest float that still rounds to the lowest valid code."""
    scale, offset, code_min, _ = enc
    x = np.float64((code_min - 0.5) / scale - offset)
    while code_of(enc, x) < code_min:
        x = np.nextafter(x, np.inf)
    while code_of(enc, np.nextafter(x, -np.inf)) >= code_min:
        x = np.nextafter(x, -np.inf)
    return x


## The conversions as they were before the range checks were added
## (marcos commit dd26327), kept here as the reference for valid values

def legacy_tx(farr):
    return np.round(32767 * farr).astype(np.int16).view(np.uint16)


def legacy_ocra1(grad_data, cv=(1, 0)):
    gd_cal = grad_data * cv[0] + cv[1]
    return np.round(131071.49 * gd_cal).astype(np.int32).astype(np.uint32) & 0x3ffff


def legacy_fhdo(grad_vals, channel):
    gr_dacbits = np.round(32767.51 * (grad_vals + 1)).astype(np.uint32)
    return gr_dacbits | 0x80000 | (channel << 16) | (channel << 25)


def exact_values(n, seed=0):
    """n reproducible values that cover [-1, 1] and include both ends.
    Integer arithmetic and one exact division, so that they are
    identical on every platform and with every numpy version."""
    k = (np.arange(n, dtype=np.int64) * 40503 + seed) % 65537 # 0 to 65536
    return k / 32768 - 1


class RangeCheckCase(unittest.TestCase):

    def setUp(self):
        # no conversion of a valid value may warn, and no refusal may be a mere warning
        self._warnings = warnings.catch_warnings()
        self._warnings.__enter__()
        warnings.simplefilter("error")

    def tearDown(self):
        self._warnings.__exit__(None, None, None)

    def assert_refused(self, fn, *fragments):
        """fn must raise ValueError; returns the message after checking that it contains every fragment"""
        with self.assertRaises(ValueError) as cm:
            fn()
        msg = str(cm.exception)
        for f in fragments:
            self.assertIn(f, msg)
        return msg


class TxRealTest(RangeCheckCase):
    """ tx0_i, tx0_q, tx1_i, tx1_q: 16-bit 2's complement, codes -32767 to 32767 """

    def setUp(self):
        super().setUp()
        self.e = offline_experiment(GradBoard.OCRA1)

    def convert(self, key, vals, times=None):
        vals = np.atleast_1d(np.array(vals))
        if times is None:
            times = 10.0 * np.arange(vals.size)
        return self.e.flo2int({key: (times, vals)})[key][1]

    def test_exactly_full_scale(self):
        for key in TX_REAL_KEYS:
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, [1.0, -1.0, 0.0, 0.5]).tolist(), [0x7fff, 0x8001, 0x0000, 0x4000])

    def test_just_inside(self):
        v = np.array([np.nextafter(1.0, 0), np.nextafter(-1.0, 0), 32766 / 32767, -32766 / 32767])
        for key in TX_REAL_KEYS:
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, v).tolist(), [0x7fff, 0x8001, 0x7ffe, 0x8002])

    def test_rounds_to_full_scale_within_half_a_step(self):
        hi, lo = largest_accepted(TX_ENC), smallest_accepted(TX_ENC)
        self.assertTrue(1 < hi < 1 + 0.5 / 32767 + 1e-12)
        self.assertTrue(-1 - 0.5 / 32767 - 1e-12 < lo < -1)
        for key in TX_REAL_KEYS:
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, [hi, lo]).tolist(), [0x7fff, 0x8001])

    def test_just_outside(self):
        hi, lo = np.nextafter(largest_accepted(TX_ENC), np.inf), np.nextafter(smallest_accepted(TX_ENC), -np.inf)
        for key in TX_REAL_KEYS:
            for bad in (hi, lo, 1 + 1 / 32767, -1 - 1 / 32767):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0.0, bad]), key, repr(float(bad)), "at index 1")

    def test_most_negative_code_is_not_produced(self):
        # -32768 is a valid int16, but it is one step beyond the code of -1.0
        self.assert_refused(lambda: self.convert('tx0_i', [-32768 / 32767]), "DAC code -32768")

    def test_values_that_used_to_wrap(self):
        # 1.2 came out as -0.8, 3.0 as +1.0, 1e10 as 0
        for key in TX_REAL_KEYS:
            for bad in (1.2, -1.2, 2.0, 3.0, -3.0, 1e10, -1e10, 1e300):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [bad]), key, "outside the allowed range of -1 to 1")

    def test_not_finite(self):
        for key in TX_REAL_KEYS:
            for bad in (np.nan, np.inf, -np.inf):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0.5, bad, 0.5]), key, "at index 1", "not a finite number")

    def test_long_vector_with_one_bad_element(self):
        n, k = 1000000, 765432
        times = 2.5 * np.arange(n)
        for bad in (1.0001, np.nan):
            vals = exact_values(n)
            vals[k] = bad
            with self.subTest(bad=bad):
                self.assert_refused(lambda: self.convert('tx1_q', vals, times), "tx1_q", repr(float(bad)), "at index 765432",
                                    "t = 1913580.0 us", "1 of 1000000 values")

    def test_message(self):
        msg = self.assert_refused(lambda: self.convert('tx0_i', [0.1, 1.0, -1.0, 1.2, -3], np.array([10.0, 20, 30, 40, 50])))
        self.assertEqual(msg, "tx0_i: value 1.2 at index 3 (t = 40.0 us) is outside the allowed range of -1 to 1 (full scale): "
                         "it would need DAC code 39320, valid codes are -32767 to 32767; 2 of 5 values in this array are not allowed")

    def test_integer_valued_arrays(self):
        self.assertEqual(self.convert('tx0_i', np.array([1, 0, -1])).tolist(), [0x7fff, 0x0000, 0x8001])
        self.assert_refused(lambda: self.convert('tx0_i', np.array([1, 2])), "value 2.0 at index 1")

    def test_float32_arrays(self):
        v = exact_values(70000).astype(np.float32)
        self.assertTrue(np.array_equal(self.convert('tx0_i', v), legacy_tx(v)))
        one_ulp_above = np.float32(1) + np.finfo(np.float32).eps
        self.assertEqual(self.convert('tx0_i', np.array([1, one_ulp_above, -one_ulp_above], dtype=np.float32)).tolist(), [0x7fff, 0x7fff, 0x8001])

    def test_same_codes_as_before(self):
        every_code = np.arange(-32767, 32768) / 32767
        dense = np.linspace(-1, 1, 200001)
        for key in TX_REAL_KEYS:
            for v in (every_code, dense, exact_values(70000)):
                got = self.convert(key, v)
                self.assertEqual(got.dtype, np.uint16)
                self.assertTrue(np.array_equal(got, legacy_tx(v)))
        self.assertTrue(np.array_equal(self.convert('tx0_i', every_code).view(np.int16), np.arange(-32767, 32768)))


class TxComplexTest(RangeCheckCase):
    """tx0, tx1: the real part goes to the I DAC word and the imaginary
    part to the Q word, so each part is limited to [-1, 1] on its own"""

    def setUp(self):
        super().setUp()
        self.e = offline_experiment(GradBoard.OCRA1)

    def convert(self, key, vals, times=None):
        vals = np.atleast_1d(np.array(vals))
        if times is None:
            times = 10.0 * np.arange(vals.size)
        d = self.e.flo2int({key: (times, vals)})
        return d[key + '_i'][1], d[key + '_q'][1]

    def test_exactly_full_scale(self):
        # magnitude sqrt(2), but both parts are at full scale and encodable; test_marga_model.test_tx_complex_expt relies on this
        for key in TX_COMPLEX_KEYS:
            with self.subTest(key=key):
                i, q = self.convert(key, [1 + 1j, -1 - 1j, 1 - 1j, 0, -1 + 0.5j])
                self.assertEqual(i.tolist(), [0x7fff, 0x8001, 0x7fff, 0x0000, 0x8001])
                self.assertEqual(q.tolist(), [0x7fff, 0x8001, 0x0000, 0x4000])

    def test_just_inside_and_just_outside(self):
        hi, lo = largest_accepted(TX_ENC), smallest_accepted(TX_ENC)
        for key in TX_COMPLEX_KEYS:
            with self.subTest(key=key):
                i, q = self.convert(key, [hi + 1j * lo, np.nextafter(1.0, 0) + 1j * np.nextafter(-1.0, 0), 0])
                self.assertEqual(i.tolist(), [0x7fff, 0x7fff, 0x0000])
                self.assertEqual(q.tolist(), [0x8001, 0x8001, 0x0000])
                self.assert_refused(lambda: self.convert(key, [0, np.nextafter(hi, np.inf) + 0.5j]), key + " real part (I)", "at index 1")
                self.assert_refused(lambda: self.convert(key, [0, np.nextafter(lo, -np.inf) + 0.5j]), key + " real part (I)", "at index 1")
                self.assert_refused(lambda: self.convert(key, [0, 0.5 + 1j * np.nextafter(hi, np.inf)]), key + " imaginary part (Q)", "at index 1")
                self.assert_refused(lambda: self.convert(key, [0, 0.5 + 1j * np.nextafter(lo, -np.inf)]), key + " imaginary part (Q)", "at index 1")

    def test_values_that_used_to_wrap(self):
        for key in TX_COMPLEX_KEYS:
            for bad in (1.2, -1.2, 1.2j, -1.2j, 0.9 + 3j, 1e10):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0, bad]), key, "at index 1", "outside the allowed range of -1 to 1")

    def test_not_finite(self):
        for key in TX_COMPLEX_KEYS:
            for bad in (complex(np.nan, 0), complex(0, np.nan), complex(np.inf, 0), complex(0, -np.inf)):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0.5, bad, 0.5]), key, "at index 1", "not a finite number")

    def test_bad_value_hidden_by_the_repeat_stripping(self):
        # NaN never differs from its neighbour by more than the tolerance, so the stripping of
        # repeated values would drop it; an out-of-range value that repeats the one before it likewise
        self.assert_refused(lambda: self.convert('tx0', np.array([0.5, np.nan, 0.5])), "tx0 real part (I)", "at index 1")
        self.assert_refused(lambda: self.convert('tx0', np.array([1.5, 1.5, 0])), "tx0 real part (I)", "at index 0", "2 of 3 values")

    def test_real_array_under_a_complex_key(self):
        i, q = self.convert('tx0', np.array([0.5, 0, 1]))
        self.assertEqual(i.tolist(), [0x4000, 0x0000, 0x7fff])
        self.assertEqual(q.tolist(), [0x0000])
        self.assert_refused(lambda: self.convert('tx0', np.array([0.5, 0, 1.01])), "tx0 real part (I)", "value 1.01 at index 2")

    def test_long_vector_with_one_bad_element(self):
        n, k = 1000000, 123456
        times = 2.5 * np.arange(n)
        vals = exact_values(n) + 1j * exact_values(n, seed=17)
        vals[k] = 0.25 - 1.5j
        self.assert_refused(lambda: self.convert('tx0', vals, times), "tx0 imaginary part (Q)", "value -1.5 at index 123456",
                            "t = 308640.0 us", "1 of 1000000 values")

    def test_same_codes_as_before(self):
        v = exact_values(70000) + 1j * exact_values(70000, seed=17)
        times = 10.0 * np.arange(v.size)
        for key in TX_COMPLEX_KEYS:
            d = self.e.flo2int({key: (times, v)})
            # the legacy conversion ran after the repeated values had been stripped; no value repeats here
            self.assertTrue(np.array_equal(d[key + '_i'][1], legacy_tx(v.real)))
            self.assertTrue(np.array_equal(d[key + '_q'][1], legacy_tx(v.imag)))


class GradTestMixin:
    """Tests common to both gradient boards; subclasses set board, cls,
    label, enc and the expected words"""

    def setUp(self):
        super().setUp()
        self.e = offline_experiment(self.board)
        self.g = self.cls(lambda d: None)

    def keys(self):
        prefix = 'ocra1_' if self.board == GradBoard.OCRA1 else 'fhdo_'
        return [(pre + s, ch) for pre in ('grad_', prefix) for ch, s in enumerate(GRAD_SUFFIXES)]

    def convert(self, key, vals, times=None):
        vals = np.atleast_1d(np.array(vals))
        if times is None:
            times = 10.0 * np.arange(vals.size)
        (_, valbin), = self.e.flo2int({key: (times, vals)}).values()
        return valbin

    def test_exactly_full_scale(self):
        for key, ch in self.keys():
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, [1.0, -1.0, 0.0]).tolist(), self.words(ch, [self.code_plus, self.code_minus, self.code_zero]))

    def test_just_inside(self):
        v = [np.nextafter(1.0, 0), np.nextafter(-1.0, 0)]
        for key, ch in self.keys():
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, v).tolist(), self.words(ch, [self.code_plus, self.code_minus]))

    def test_rounds_to_full_scale_within_half_a_step(self):
        hi, lo = largest_accepted(self.enc), smallest_accepted(self.enc)
        step = 1 / self.enc[0]
        self.assertTrue(1 < hi < 1 + 0.5 * step + 1e-12)
        self.assertTrue(-1 - 0.5 * step - 1e-12 < lo < -1)
        for key, ch in self.keys():
            with self.subTest(key=key):
                self.assertEqual(self.convert(key, [hi, lo]).tolist(), self.words(ch, [self.code_plus, self.code_minus]))

    def test_just_outside(self):
        hi, lo = np.nextafter(largest_accepted(self.enc), np.inf), np.nextafter(smallest_accepted(self.enc), -np.inf)
        step = 1 / self.enc[0]
        for key, ch in self.keys():
            for bad in (hi, lo, 1 + step, -1 - step):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0.0, bad]),
                                        "{:s} ({:s} channel {:d})".format(key, self.label, ch), repr(float(bad)), "at index 1")

    def test_values_that_used_to_wrap(self):
        for key, ch in self.keys():
            for bad in (1.2, -1.2, 1.000016, -1.000016, 3.0, 1e10, -1e10, 1e300):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [bad]), key, "outside the allowed range of -1 to 1",
                                        "valid codes are {:d} to {:d}".format(self.enc[2], self.enc[3]))

    def test_not_finite(self):
        for key, ch in self.keys():
            for bad in (np.nan, np.inf, -np.inf):
                with self.subTest(key=key, bad=bad):
                    self.assert_refused(lambda: self.convert(key, [0.5, bad, 0.5]), key, "at index 1", "not a finite number")

    def test_long_vector_with_one_bad_element(self):
        n, k = 1000000, 765432
        times = 2.5 * np.arange(n)
        for bad in (-1.0001, np.nan):
            vals = exact_values(n)
            vals[k] = bad
            with self.subTest(bad=bad):
                self.assert_refused(lambda: self.convert('grad_vz', vals, times), "grad_vz ({:s} channel 2)".format(self.label),
                                    repr(float(bad)), "at index 765432", "t = 1913580.0 us", "1 of 1000000 values")

    def test_float2bin_directly(self):
        # scalars and arrays, without an Experiment: the path that calibrate() and user code take
        for ch in range(4):
            with self.subTest(channel=ch):
                self.assertEqual(int(self.g.float2bin(0, ch)), self.words(ch, [self.code_zero])[0])
                self.assertEqual(int(self.g.float2bin(1.0, ch)), self.words(ch, [self.code_plus])[0])
                self.assertEqual(self.g.float2bin(np.array([-1.0, 1.0]), ch).tolist(), self.words(ch, [self.code_minus, self.code_plus]))
                msg = self.assert_refused(lambda: self.g.float2bin(1.5, ch), "{:s} channel {:d}: value 1.5 is outside".format(self.label, ch))
                self.assertNotIn("index", msg)
                self.assert_refused(lambda: self.g.float2bin(float("nan"), ch), "not a finite number")
                self.assert_refused(lambda: self.g.float2bin(np.array([0.0, -1.5, 2.0]), ch), "value -1.5 at index 1", "2 of 3 values")

    def test_integer_valued_and_float32_arrays(self):
        self.assertEqual(self.convert('grad_vx', np.array([1, -1, 0])).tolist(), self.words(0, [self.code_plus, self.code_minus, self.code_zero]))
        self.assert_refused(lambda: self.convert('grad_vx', np.array([1, 2])), "value 2.0 at index 1")
        v = exact_values(70000).astype(np.float32)
        self.assertTrue(np.array_equal(self.convert('grad_vx', v), self.legacy(v, 0)))

    def test_refusal_leaves_the_sequence_unchanged(self):
        ok = {'tx0': (np.array([10.0, 20]), np.array([0.5, 0])), 'grad_vx': (np.array([10.0, 500]), np.array([0.5, 0]))}
        self.e.add_flodict(ok)
        before = {k: (t.copy(), v.copy()) for k, (t, v) in self.e._seq.items()}
        bad = {'tx1_i': (np.array([30.0]), np.array([0.25])), 'grad_vy': (np.array([1000.0, 1500]), np.array([0.5, 1.5]))}
        self.assert_refused(lambda: self.e.add_flodict(bad), "grad_vy")
        self.assertEqual(sorted(self.e._seq), sorted(before))
        for k, (t, v) in before.items():
            self.assertTrue(np.array_equal(self.e._seq[k][0], t) and np.array_equal(self.e._seq[k][1], v))

    def test_refused_in_the_constructor(self):
        with self.assertRaises(ValueError):
            offline_experiment(self.board, seq_dict={'grad_vx': (np.array([10.0]), np.array([1.2]))})

    def test_same_codes_as_before(self):
        scale, offset, code_min, code_max = self.enc
        every_code = np.arange(code_min, code_max + 1) / scale - offset
        dense = np.linspace(-1, 1, 200001)
        for key, ch in self.keys()[:4]:
            for v in (every_code, dense, exact_values(70000)):
                got = self.convert(key, v)
                self.assertEqual(got.dtype, np.uint32)
                self.assertTrue(np.array_equal(got, self.legacy(v, ch)))


class Ocra1Test(GradTestMixin, RangeCheckCase):
    """ OCRA1: 18-bit 2's complement, codes -131071 to 131071 """
    board, cls, label, enc = GradBoard.OCRA1, gb.OCRA1, "OCRA1", OCRA1_ENC
    code_plus, code_minus, code_zero = 0x1ffff, 0x20001, 0x00000

    def words(self, channel, codes):
        return codes # the channel is added later, by marcompile.col2buf

    def legacy(self, v, channel):
        return legacy_ocra1(v)

    def test_one_part_per_million_above_full_scale(self):
        # used to come out as 0x20000: negative full scale
        msg = self.assert_refused(lambda: self.convert('grad_vx', [1.000001]))
        self.assertEqual(msg, "grad_vx (OCRA1 channel 0): value 1.000001 at index 0 (t = 0.0 us) is outside the allowed range "
                         "of -1 to 1 (full scale): it would need DAC code 131072, valid codes are -131071 to 131071")

    def test_one_float32_step_above_full_scale(self):
        # +1.0 sits 0.01 DAC steps below the rounding boundary, which is less than the spacing of
        # float32 numbers there; this used to come out as 0x20000, negative full scale
        v = np.array([1, np.float32(1) + np.finfo(np.float32).eps], dtype=np.float32)
        self.assert_refused(lambda: self.convert('grad_vx', v), "value 1.0000001192092896 at index 1", "DAC code 131072")
        self.assert_refused(lambda: self.convert('grad_vx', v.astype(np.float64)), "value 1.0000001192092896 at index 1")

    def test_most_negative_code_is_not_produced(self):
        # -131072 fits in 18 bits, but it is one step beyond the code of -1.0
        self.assert_refused(lambda: self.convert('grad_vx', [-131072 / 131071.49]), "DAC code -131072")

    def test_calibration_is_applied_before_the_check(self):
        self.g.cal_values[2] = (1.25, -0.25) # slope, offset
        self.assertEqual(self.g.float2bin(np.array([1.0, -0.6]), 2).tolist(), [0x1ffff, 0x20001])
        self.assertTrue(np.array_equal(self.g.float2bin(exact_values(70000) * 0.5, 2), legacy_ocra1(exact_values(70000) * 0.5, (1.25, -0.25))))
        msg = self.assert_refused(lambda: self.g.float2bin(np.array([0.0, 1.5, -0.8]), 2), "OCRA1 channel 2", "2 of 3 values")
        self.assertIn("value 1.625 (1.5 before calibration) at index 1", msg)
        # the other channels are not affected
        self.assertEqual(self.g.float2bin(np.array([1.0]), 1).tolist(), [0x1ffff])

    def test_calibration_through_the_experiment(self):
        self.e.gradb.cal_values[1] = (1, 0.1)
        self.assertEqual(self.convert('grad_vy', [0.9, -1.0]).tolist(), [0x1ffff, 0x20000 + 13108])
        self.assert_refused(lambda: self.convert('grad_vy', [0.0, 0.95]), "grad_vy (OCRA1 channel 1)", "(0.95 before calibration) at index 1 (t = 10.0 us)")


class GpaFhdoTest(GradTestMixin, RangeCheckCase):
    """ GPA-FHDO: 16-bit offset binary, codes 0 to 65535 """
    board, cls, label, enc = GradBoard.GPA_FHDO, gb.GPAFHDO, "GPA-FHDO", FHDO_ENC
    code_plus, code_minus, code_zero = 0xffff, 0x0000, 0x8000

    def words(self, channel, codes):
        return [c | 0x80000 | (channel << 16) | (channel << 25) for c in codes]

    def legacy(self, v, channel):
        return legacy_fhdo(v, channel)

    def test_overflow_into_the_channel_bits(self):
        # used to come out as 0x00091999: channel 1 instead of channel 0
        msg = self.assert_refused(lambda: self.convert('grad_vx', [1.2]))
        self.assertEqual(msg, "grad_vx (GPA-FHDO channel 0): value 1.2 at index 0 (t = 0.0 us) is outside the allowed range "
                         "of -1 to 1 (full scale): it would need DAC code 72089, valid codes are 0 to 65535")

    def test_channel_bits_never_change(self):
        v = np.concatenate([exact_values(70000), [largest_accepted(FHDO_ENC), smallest_accepted(FHDO_ENC)]])
        for ch in range(4):
            words = self.g.float2bin(v, ch)
            self.assertTrue(np.all(words >> 16 == (0x8 | ch | (ch << 9))))

    def test_offset_time_does_not_change_the_reported_time(self):
        e = offline_experiment(self.board, gpa_fhdo_offset_time=1.5)
        self.assert_refused(lambda: e.add_flodict({'grad_vz': (np.array([100.0, 200]), np.array([0, -1.5]))}),
                            "grad_vz (GPA-FHDO channel 2): value -1.5 at index 1 (t = 200.0 us)")

    def test_calibrated_path(self):
        self.g.gpaCal[1] = Polynomial([0.01, 1.1])
        v = exact_values(70000) * 0.9
        self.assertTrue(np.array_equal(self.g.float2bin(v, 1, cal=True), legacy_fhdo(self.g.apply_cal(v, 1), 1)))
        self.assertEqual(int(self.g.float2bin(0.9, 1, cal=True)), 0x2090000 | 0xffff)
        self.assertEqual(int(self.g.float2bin(0.9, 1, cal=False)), 0x2090000 | 62258)
        msg = self.assert_refused(lambda: self.g.float2bin(np.array([0.0, 0.95, -0.95]), 1, cal=True), "GPA-FHDO channel 1", "2 of 3 values")
        self.assertIn("(0.95 before calibration) at index 1", msg)
        self.assert_refused(lambda: self.g.float2bin(np.array([0.0, np.nan]), 1, cal=True), "not a finite number")
        # without the calibration the same values are fine
        self.g.float2bin(np.array([0.0, 0.95, -0.95]), 1, cal=False)

    def test_calibrate_refuses_before_writing_to_the_dac(self):
        sent = []

        def server_command(d):
            sent.append(d)
            return [0, 0, 0, 0, {'regrd': 0x8000}], {}

        g = gb.GPAFHDO(server_command, gpa_current_per_volt=2.5)
        # 10 A at 2.5 A/V needs 4 V either side of the 2.5 V midpoint: 1.6 times full scale
        self.assert_refused(lambda: g.calibrate(channels=[0], max_current=10, num_calibration_points=5, averages=1),
                            "GPA-FHDO channel 0", "value -1.6 at index 0")
        self.assertEqual(sent, [])


class ArrayTypeTest(RangeCheckCase):
    """The checks must hold whatever the data type of the user's array.
    numpy computes in the type of the array, so without care the
    conversion arithmetic itself wraps around or overflows before the
    range check sees the code: as int16, 2 * 32767 is -2; in half
    precision 32767 becomes 32768 and 131071.49 becomes infinity."""

    SIGNED = (np.int8, np.int16, np.int32, np.int64)
    UNSIGNED = (np.uint8, np.uint16, np.uint32, np.uint64, np.bool_)
    # key, experiment attribute, encoding of [+1, 0, -1]
    OUTPUTS = (('tx0_i', 'eo', [0x7fff, 0x0000, 0x8001]),
               ('grad_vx', 'eo', [0x1ffff, 0x00000, 0x20001]),
               ('grad_vx', 'ef', [0x8ffff, 0x88000, 0x80000]))

    def setUp(self):
        super().setUp()
        self.eo = offline_experiment(GradBoard.OCRA1)
        self.ef = offline_experiment(GradBoard.GPA_FHDO)

    def convert(self, e, key, vals):
        vals = np.asarray(vals)
        (_, valbin), = getattr(self, e).flo2int({key: (10.0 * np.arange(vals.size), vals)}).values()
        return valbin

    def test_integer_arrays_at_full_scale(self):
        for key, e, words in self.OUTPUTS:
            for dtype in self.SIGNED:
                with self.subTest(key=key, board=e, dtype=dtype.__name__):
                    self.assertEqual(self.convert(e, key, np.array([1, 0, -1], dtype=dtype)).tolist(), words)
            for dtype in self.UNSIGNED:
                with self.subTest(key=key, board=e, dtype=dtype.__name__):
                    self.assertEqual(self.convert(e, key, np.array([1, 0], dtype=dtype)).tolist(), words[:2])

    def test_integer_arrays_out_of_range(self):
        cases = [(dtype, 2) for dtype in self.SIGNED + self.UNSIGNED[:4]]
        cases += [(dtype, -2) for dtype in self.SIGNED]
        # values whose product with the scale used to wrap around to a valid code in the array's own type:
        # int16 2 and 16384 came out on TX as codes -2 and -16384, int32 131076 as code -4
        cases += [(np.int16, 16384), (np.int16, -32768), (np.int32, 131076), (np.int64, 2**49),
                  # ... and whose sum with the GPA-FHDO offset wrapped to code 0, negative full scale
                  (np.uint8, 255), (np.uint16, 65535), (np.uint32, 2**32 - 1), (np.uint64, 2**64 - 1), (np.int8, 127), (np.int8, -128)]
        for key, e, _ in self.OUTPUTS:
            for dtype, bad in cases:
                with self.subTest(key=key, board=e, dtype=dtype.__name__, bad=bad):
                    self.assert_refused(lambda: self.convert(e, key, np.array([0, bad], dtype=dtype)), key, "at index 1")

    def test_narrow_integers_with_an_integer_calibration(self):
        self.eo.gradb.cal_values[0] = (2, 0) # int8 -128 * 2 used to wrap to 0
        self.assert_refused(lambda: self.convert('eo', 'grad_vx', np.array([0, -128], dtype=np.int8)), "(-128 before calibration) at index 1")
        self.assertEqual(self.convert('eo', 'grad_vx', np.array([0.5, 0, -0.5])).tolist(), [0x1ffff, 0x00000, 0x20001])

    def test_half_precision_encodes_like_double_precision(self):
        every = np.arange(65536, dtype=np.uint16).view(np.float16)
        every = every[np.isfinite(every)]
        every = every[np.abs(every) <= 1] # all 30722 half-precision numbers in [-1, 1]
        v = np.concatenate([np.array([1, -1, 0], dtype=np.float16), every])
        for key, e, words in self.OUTPUTS:
            with self.subTest(key=key, board=e):
                got = self.convert(e, key, v)
                self.assertEqual(got[:3].tolist(), [words[0], words[2], words[1]])
                self.assertTrue(np.array_equal(got, self.convert(e, key, v.astype(np.float64))))
        # the parts of a single-precision complex array, and a half-precision array under a complex key
        t = 10.0 * np.arange(v.size)
        d = self.eo.flo2int({'tx0': (t[:2], np.array([1 - 1j, -1 + 0.5j], dtype=np.complex64)), 'tx1': (t, v)})
        self.assertEqual([d[k][1].tolist() for k in ('tx0_i', 'tx0_q')], [[0x7fff, 0x8001], [0x8001, 0x4000]])
        self.assertEqual(d['tx1_i'][1][:3].tolist(), [0x7fff, 0x8001, 0x0000])
        self.assertTrue(np.array_equal(d['tx1_i'][1], self.eo.flo2int({'tx1': (t, v.astype(np.float64))})['tx1_i'][1]))
        self.assertEqual(d['tx1_q'][1].tolist(), [0])

    def test_half_precision_out_of_range(self):
        for key, e, _ in self.OUTPUTS:
            for bad in (1.5, -1.5, 1.001, -1.001, 60000.0):
                with self.subTest(key=key, board=e, bad=bad):
                    self.assert_refused(lambda: self.convert(e, key, np.array([0.5, bad], dtype=np.float16)), key, "at index 1", "outside the allowed range")
            for bad in (np.nan, np.inf, -np.inf):
                with self.subTest(key=key, board=e, bad=bad):
                    self.assert_refused(lambda: self.convert(e, key, np.array([0.5, bad], dtype=np.float16)), key, "at index 1", "not a finite number")

    def test_scalars_of_any_type(self):
        for g, plus, zero in ((gb.OCRA1(lambda d: None), 0x1ffff, 0), (gb.GPAFHDO(lambda d: None), 0x8ffff, 0x88000)):
            for one in (1, 1.0, True, np.int8(1), np.uint8(1), np.float16(1), np.float32(1), np.float64(1)):
                with self.subTest(board=type(g).__name__, type=type(one).__name__):
                    self.assertEqual(int(g.float2bin(one)), plus)
                    self.assertEqual(int(g.float2bin(one - one)), zero)
            for bad in (2, np.int8(2), np.uint8(255), np.float16(1.5), np.float16(np.inf)):
                with self.subTest(board=type(g).__name__, bad=repr(bad)):
                    self.assert_refused(lambda: g.float2bin(bad))

    def test_limits_are_not_rounded_to_the_type_of_the_codes(self):
        # in half precision the limits 32767, 65535 and 131071 are 32768, infinity and infinity
        def f16(*codes):
            return np.array(codes, dtype=np.float16)

        gb.check_dac_codes(f16(0, 32736, -32736), -32767, 32767, f16(0, 1, -1), "test")
        self.assert_refused(lambda: gb.check_dac_codes(f16(0, 32768), -32767, 32767, f16(0, 1), "test"), "DAC code 32768")
        self.assert_refused(lambda: gb.check_dac_codes(f16(0, -32768), -32767, 32767, f16(0, -1), "test"), "DAC code -32768")
        self.assert_refused(lambda: gb.check_dac_codes(f16(0, np.inf), 0, 0xffff, f16(0, 1), "test"), "not a finite number")
        self.assert_refused(lambda: gb.check_dac_codes(f16(np.inf, np.inf), -131071, 131071, f16(1, 1), "test"), "2 of 2 values")
        self.assert_refused(lambda: gb.check_dac_codes(f16(-np.inf), -131071, 131071, f16(-1), "test"), "not a finite number")
        # integer codes
        gb.check_dac_codes(np.array([0, 65535]), 0, 0xffff, np.array([-1, 1]), "test")
        self.assert_refused(lambda: gb.check_dac_codes(np.array([0, 65536]), 0, 0xffff, np.array([-1, 1]), "test"), "DAC code 65536")


## Regression: valid sequences must compile to the machine code that
## marcos commit dd26327 (before the range checks) produced for them

def reference_sequences():
    """name -> a function that returns a compiled Experiment"""
    seqs = {}

    tx_t = 20.0 + 15 * np.arange(7)
    tx_real_vals = np.array([1.0, -1.0, 0.5, 0.0, np.nextafter(1.0, 0), -0.25, 0.0])
    tx_complex_vals = np.array([1 - 1j, 1 + 1j, 1j, -1 + 1j, -1, -1 - 1j, 0])
    grad_vals = np.array([-1.0, 1.0, 0.5, -0.5, np.nextafter(-1.0, 0), 0.0])

    def grads(vals, t0, step):
        return {'grad_' + s: (t0 + step * np.arange(vals[ch].size) + 37.0 * ch, vals[ch]) for ch, s in enumerate(GRAD_SUFFIXES)}

    def full_scale(board, **kwargs):
        e = offline_experiment(board, **kwargs)
        e.add_flodict({k: (tx_t + 3 * m, np.roll(tx_real_vals, m)) for m, k in enumerate(TX_REAL_KEYS)})
        e.add_flodict(grads([np.roll(grad_vals, ch) for ch in range(4)], 100.0, 400.0))
        return e

    def tx_complex(board):
        e = offline_experiment(board, auto_leds=False)
        e.add_flodict({'tx0': (tx_t, tx_complex_vals), 'tx1': (tx_t + 4, tx_complex_vals[::-1] * 0.5)})
        return e

    def long_mixed(board, **kwargs):
        e = offline_experiment(board, **kwargs)
        n = 1500
        for tr in range(2): # appended in two parts, as a multi-TR sequence would be
            t0 = tr * 200000.0
            e.add_flodict({
                'tx0': (t0 + 50.0 + 100 * np.arange(n), exact_values(n, 1 + tr) + 1j * exact_values(n, 11 + tr)),
                'tx1_i': (t0 + 55.0 + 100 * np.arange(n), exact_values(n, 21 + tr)),
                'tx1_q': (t0 + 57.0 + 100 * np.arange(n), exact_values(n, 31 + tr)),
                'rx0_en': (t0 + np.array([500.0, 150000]), np.array([1, 0])),
                'tx_gate': (t0 + np.array([40.0, 151000]), np.array([1, 0])),
            })
            e.add_flodict(grads([exact_values(n, 41 + 10 * ch + tr) for ch in range(4)], t0 + 60.0, 120.0))
        return e

    def ocra1_calibrated():
        e = offline_experiment(GradBoard.OCRA1)
        e.gradb.cal_values = [(0.5, 0.25), (1, 0), (-0.75, 0.125), (0.999, -0.001)]
        e.add_flodict(grads([exact_values(500, 7 * ch) for ch in range(4)], 100.0, 150.0))
        return e

    fhdo_offset = 1 / 0.2 / 3.1 # as used by client/examples/examples.py
    seqs['full_scale_ocra1'] = lambda: full_scale(GradBoard.OCRA1)
    seqs['full_scale_fhdo'] = lambda: full_scale(GradBoard.GPA_FHDO)
    seqs['full_scale_fhdo_offset_time'] = lambda: full_scale(GradBoard.GPA_FHDO, gpa_fhdo_offset_time=fhdo_offset)
    seqs['tx_complex_ocra1'] = lambda: tx_complex(GradBoard.OCRA1)
    seqs['tx_complex_fhdo'] = lambda: tx_complex(GradBoard.GPA_FHDO)
    seqs['long_mixed_ocra1'] = lambda: long_mixed(GradBoard.OCRA1)
    seqs['long_mixed_fhdo'] = lambda: long_mixed(GradBoard.GPA_FHDO, gpa_fhdo_offset_time=fhdo_offset, auto_leds=False)
    seqs['ocra1_calibrated'] = ocra1_calibrated
    return seqs


def machine_code_digest(build):
    """(number of words, SHA-256 of the little-endian machine code) of a sequence from reference_sequences()"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore") # the compiler warns about instructions without effect
        e = build()
        e.compile()
    code = np.asarray(e._machine_code)
    assert code.dtype == np.uint32
    return code.size, hashlib.sha256(code.astype('<u4').tobytes()).hexdigest()


# Produced by running machine_code_digest() on every entry of
# reference_sequences() with marcos_client from commit dd26327:
# (number of words, SHA-256 of the machine code)
REFERENCE_MACHINE_CODE = {
    'full_scale_ocra1': (668, '00e0c95ae3e5b08888377973ffc848f982540902a300460d0ec75caf5e537a9a'),
    'full_scale_fhdo': (671, 'c2ea78c1ffb7711635102501b5408ba6c8e78ad37f22d560b926e5d52acfebb0'),
    'full_scale_fhdo_offset_time': (671, '57c732d806cd66a1b59e30af31b173f59698c1235578ed445a2d369313c76124'),
    'tx_complex_ocra1': (65, '12c6a9d0758631b2fb414083c95bfadd68900aaead1c231d244d3f1090e772b6'),
    'tx_complex_fhdo': (65, '285136e54186677832f4ddbbbf5bbd7aeab0b96dc01fc37fc071fd3060185d98'),
    'long_mixed_ocra1': (57560, '94d459db7cfd432e4e49581d6c02c5beede6edd85050cb6757361b00ed77a6ea'),
    'long_mixed_fhdo': (57551, 'c3e70f6dd0cdaf0049a43461556514232b454c306604fc7cce31b24e50ba12b8'),
    'ocra1_calibrated': (6544, '609306cbac74a5f0602f9186cb561e5f7c68fbf6b1d66ca2437cce73b12e5813'),
}


class MachineCodeRegressionTest(unittest.TestCase):

    def test_reference_is_complete(self):
        self.assertEqual(sorted(REFERENCE_MACHINE_CODE), sorted(reference_sequences()))

    def test_valid_sequences_compile_to_the_same_machine_code(self):
        for name, build in reference_sequences().items():
            with self.subTest(sequence=name):
                self.assertEqual(machine_code_digest(build), REFERENCE_MACHINE_CODE[name])


if __name__ == "__main__":
    unittest.main()
