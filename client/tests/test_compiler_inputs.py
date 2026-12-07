from hashlib import sha256
import unittest
from unittest.mock import patch
import numpy as np
from marcos_client import marcompile
from marcos_client.experiment import Experiment
from marcos_client.incremental import plan_incremental
from marcos_client.marcos_config import GradBoard, MarcosConfig

class OfflineSocket:
    def sendall(self, *args):
        raise AssertionError("Unexpected network write")

def sample_experiment(board=GradBoard.GPA_FHDO, *, waveform=True, user_init=False, fix_cic_scale=True):
    experiment = Experiment(
        config=MarcosConfig(ip_address="localhost", grad_board=board),
        prev_socket=OfflineSocket(),
        lo_freq=(1.123456, 2.234567, 3.345678),
        rx_t=(3.101, 2.543),
        rx_lo=(1, 2),
        gpa_fhdo_offset_time=0.25,
        auto_leds=waveform,
        allow_user_init_cfg=user_init,
        fix_cic_scale=fix_cic_scale,
    )
    sequence = {
        "rx0_en": (np.array([120., 160., 310., 345.]), np.array([1, 0, 1, 0])),
    }
    if waveform:
        sequence.update({
            "tx0": (np.array([20., 35., 200., 230.]), np.array([0.3-0.1j, 0j, 0.1+0.2j, 0j])),
            "grad_vy": (np.array([80., 180., 275., 370.]), np.array([0.07, 0., -0.07, 0.])),
            "tx_gate": (np.array([19., 37., 199., 231.]), np.array([1, 0, 1, 0])),
        })
    experiment.add_flodict(sequence)
    if user_init:
        experiment.add_intdict({"rx0_lo": (np.array([2000]), np.array([0], dtype=np.uint32))})
    return experiment

class CompilerInputsTest(unittest.TestCase):
    def test_prepare_is_offline_and_returns_independent_inputs(self):
        experiment = sample_experiment(user_init=True)
        with patch.object(marcompile, "dict2bin", side_effect=AssertionError("Unexpected compile")):
            first = experiment.prepare_compiler_inputs()
            second = experiment.prepare_compiler_inputs()
        self.assertEqual(first.channels["rx0_lo"][0].tolist(), [2000, 50])
        self.assertEqual(second.channels["rx0_lo"][0].tolist(), [2000, 50])
        self.assertFalse(experiment._seq_compiled)

        first.channels["rx0_lo"][0][:] = 0
        first.initial_bufs[:] = 0
        first.latencies[:] = 123
        third = experiment.prepare_compiler_inputs()
        np.testing.assert_array_equal(third.channels["rx0_lo"][0], second.channels["rx0_lo"][0])
        np.testing.assert_array_equal(third.initial_bufs, second.initial_bufs)
        np.testing.assert_array_equal(third.latencies, second.latencies)

    def test_whole_compilation_keeps_baseline_bytes_and_prepared_metadata(self):
        # Recorded before extracting preparation from Experiment.compile().
        programs = [
            (GradBoard.GPA_FHDO, False, False,
             "fef946f2f8217b2dcbe5568a30e91b094417155d2402a33895d458fe452c3621"),
            (GradBoard.GPA_FHDO, True, True,
             "94dcd960543320cb9ba32aaf7b933229aebfdc8286b8c73525880d6b855d600d"),
            (GradBoard.OCRA1, True, False,
             "8734115d738ef290e35b3e5fc471b7827d185c33f2daef9650fd3d3bd0613795"),
        ]
        for board, waveform, user_init, digest in programs:
            with self.subTest(board=board, waveform=waveform, user_init=user_init):
                experiment = sample_experiment(board, waveform=waveform, user_init=user_init)
                prepared = experiment.prepare_compiler_inputs()
                self.assertIs(prepared.grad_board, board)
                self.assertEqual(prepared.rx_sample_times_us, tuple(experiment.get_rx_ts()))
                self.assertEqual(prepared.lo_frequencies_mhz, tuple(experiment._lo_freqs))
                for _ in range(2):
                    self.assertIsNone(experiment.compile())
                    code = experiment._machine_code.astype("<u4").tobytes()
                    self.assertEqual(sha256(code).hexdigest(), digest)
                    self.assertEqual(prepared.rx_cic_factors,
                                     (experiment._rx0_cic_factor, experiment._rx1_cic_factor))
                if waveform:
                    self.assertEqual(len(experiment.get_flodict()["leds"][0]), 257)

    def test_prepared_inputs_match_incremental_compilation(self):
        experiment = sample_experiment()
        prepared = experiment.prepare_compiler_inputs()
        plan = plan_incremental(
            prepared.channels, prepared.grad_board, prepared.initial_bufs, prepared.latencies,
            target_piece_updates=40,
        )
        self.assertGreater(plan.piece_count, 1)
        experiment.compile()
        self.assertEqual(b"".join(plan.iter_bytes()), experiment._machine_code.astype("<u4").tobytes())

    def test_prepare_respects_unscaled_receive_configuration(self):
        experiment = sample_experiment(waveform=False, fix_cic_scale=False)
        self.assertEqual(experiment.prepare_compiler_inputs().rx_cic_factors, (1.0, 1.0))

    def test_update_integer_channels_refreshes_compiled_waveforms(self):
        experiment = sample_experiment(waveform=False)
        experiment.compile()
        experiment.add_intdict({"rx0_en": (np.array([1000]), np.array([1]))}, append=False)
        self.assertEqual(len(experiment.get_flodict()["rx0_en"][0]), 2)


if __name__ == "__main__":
    unittest.main()
