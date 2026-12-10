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


class InitialWaitTest(unittest.TestCase):
    """ The pause, in microseconds, that the Experiment adds before the user's time 0 """

    events = {'tx0_i': (np.array([0.0, 2.5]), np.array([0.5, 0]))}

    def ticks(self, e):
        return e.flo2int(self.events)['tx0_i'][0].tolist()

    def test_default_follows_the_gradient_update_rate(self):
        # 1 us plus one gradient update period; 122.88 ticks per microsecond
        self.assertEqual(self.ticks(offline_experiment()), [737, 1044]) # 6 us, 8.5 us
        self.assertEqual(self.ticks(offline_experiment(grad_max_update_rate=0.1)), [1352, 1659]) # 11 us, 13.5 us

    def test_argument_is_used(self):
        self.assertEqual(self.ticks(offline_experiment(initial_wait=10)), [1229, 1536]) # 10 us, 12.5 us
        self.assertEqual(self.ticks(offline_experiment(initial_wait=10, grad_max_update_rate=0.1)), [1229, 1536])
        self.assertEqual(self.ticks(offline_experiment(initial_wait=2.5)), [307, 614])

    def test_argument_with_a_sequence_in_the_constructor(self):
        e = offline_experiment(initial_wait=10, seq_dict=self.events)
        self.assertEqual(e._seq['tx0_i'][0].tolist(), [1229, 1536])

    def test_get_flodict_returns_to_the_user_time_frame(self):
        e = offline_experiment(initial_wait=10, seq_dict=self.events, auto_leds=False)
        t, v = e.get_flodict()['tx0_i']
        # get_flodict() puts a zero event first; the times are back within half a clock tick of 0 and 2.5 us
        np.testing.assert_allclose(t[1:], [0.0, 2.5], atol=0.5 / 122.88)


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
