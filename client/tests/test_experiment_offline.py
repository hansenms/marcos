#!/usr/bin/env python3
#
# Unit tests of the Experiment class that need no server, simulator or
# hardware: the Experiment is given a dummy socket, and only its
# conversion, compilation and scaling code is run.
#
# To run them, use e.g.:
# python -m unittest test_experiment_offline

import unittest

import numpy as np

import marcos_client.experiment as exp
import marcos_client.marcompile as mc
from marcos_client.marcos_config import MarcosConfig, GradBoard


def offline_experiment(grad_board=GradBoard.OCRA1, **kwargs):
    """An Experiment that never talks to a server: the socket is only
    used by run(), init_gpa and halt_and_reset."""
    config = MarcosConfig(ip_address="localhost", grad_board=grad_board)
    return exp.Experiment(config=config, prev_socket=object(), **kwargs)


class ScaleRxTest(unittest.TestCase):
    """ Conversion of the raw RX integers to scaled complex samples """

    raw = {'rx0_i': [1 << 24, 0], 'rx0_q': [0, -(1 << 24)],
           'rx1_i': [1 << 24, 0], 'rx1_q': [0, -(1 << 24)]}

    def test_each_channel_uses_its_own_cic_factor(self):
        # 3.125 us and 5 us are decimations of 384 and 614, whose CIC scale corrections differ
        e = offline_experiment(rx_t=(3.125, 5.0), seq_dict={})
        e.compile()
        f0, f1 = mc.cic_words(384)[1], mc.cic_words(614)[1]
        self.assertGreater(abs(f0 - f1), 0.05)
        iq = e._scale_rx(self.raw)
        np.testing.assert_allclose(iq['rx0'], f0 * np.array([1, -1j]), rtol=1e-12)
        np.testing.assert_allclose(iq['rx1'], f1 * np.array([1, -1j]), rtol=1e-12)

    def test_equal_rates_scale_equally(self):
        e = offline_experiment(rx_t=3.125, seq_dict={})
        e.compile()
        iq = e._scale_rx(self.raw)
        np.testing.assert_allclose(iq['rx0'], mc.cic_words(384)[1] * np.array([1, -1j]), rtol=1e-12)
        np.testing.assert_array_equal(iq['rx1'], iq['rx0'])

    def test_no_correction_without_fix_cic_scale(self):
        e = offline_experiment(rx_t=(3.125, 5.0), seq_dict={}, fix_cic_scale=False)
        e.compile()
        iq = e._scale_rx(self.raw)
        np.testing.assert_array_equal(iq['rx0'], np.array([1, -1j]))
        np.testing.assert_array_equal(iq['rx1'], np.array([1, -1j]))


if __name__ == "__main__":
    unittest.main()
