"""Compare portable incremental encoding with the original whole-program compiler."""

from hashlib import sha256
import unittest
from unittest.mock import patch
import warnings

import numpy as np

from marcos_client import marcompile
from marcos_client.experiment import Experiment
from marcos_client.incremental import FINISH, IncrementalUnavailable, plan_incremental
from marcos_client.marcos_config import MarcosConfig


GRADE = marcompile.GradBoard.GPA_FHDO


def channel(ticks, values):
    return np.asarray(ticks, dtype=np.int64), np.asarray(values, dtype=np.uint32)


class IncrementalCompileTest(unittest.TestCase):
    def setUp(self):
        self.initial = np.zeros(marcompile.MARGA_BUFS, dtype=np.uint16)
        self.latencies = np.zeros(marcompile.MARGA_BUFS, dtype=np.int32)

    def test_equal_bytes_and_conservative_bounds_with_shared_buffers_and_gradients(self):
        self.initial[0] = 0x312
        self.latencies[5] = 3
        self.latencies[2] = 7
        channels = {
            'tx0_i': channel((103, 207, 1008, 2011), (12, 0, 37, 0)),
            'tx_gate': channel((100, 204, 1005, 2008), (1, 0, 1, 0)),
            'rx_gate': channel((204, 501, 1005, 2008), (1, 0, 1, 0)),
            'fhdo_vx': channel((507, 1012, 2015), (0x8abc, 0x78cd, 0x8000)),
            'fhdo_vy': channel((715, 1510), (0x7243, 0x8000)),
            'lo1_freq': channel((501, 1005), (0x1122334, 0x1aabbcc)),
        }
        expected = np.asarray(marcompile.dict2bin(channels, GRADE, self.initial, self.latencies), dtype='<u4')
        self.assertEqual(sha256(expected.tobytes()).hexdigest(),
                         '3af070be342784ff1580a1979d619196a744c75cbd1a92096f61e6ae2800c323')
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=4)
        pieces = list(plan.iter_bytes())
        self.assertGreater(plan.piece_count, 1)
        self.assertEqual(len(pieces), plan.piece_count)
        self.assertEqual(list(plan.iter_bytes()), pieces)
        self.assertEqual(b''.join(pieces), expected.tobytes())
        self.assertEqual(sum(plan.piece_updates), sum(len(ticks) for ticks, _ in channels.values()))
        self.assertGreaterEqual(plan.maximum_words, expected.size)
        self.assertGreater(plan.min_cut_gap_ticks, 0)
        self.assertEqual(np.count_nonzero(expected == FINISH), 1)
        ticks = last_wait = 0
        for piece, lower_bound, word_limit in zip(pieces, plan.piece_end_ticks, plan.piece_word_limits, strict=True):
            self.assertLessEqual(len(piece) // 4, word_limit)
            for word in np.frombuffer(piece, dtype='<u4'):
                if int(word) >> 24 == marcompile.IWAIT:
                    ticks += (int(word) & marcompile.COUNTER_MAX) + 3
                    last_wait = ticks
                else:
                    ticks += 1
            self.assertLessEqual(lower_bound, last_wait)

    def test_dense_or_simultaneous_updates_require_whole_upload(self):
        for times in (range(10, 20), [100] * 10):
            with self.subTest(times=times):
                channels = {'tx0_i': channel(times, range(1, 11))}
                with self.assertRaisesRegex(IncrementalUnavailable, 'no provably independent cut'):
                    plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=3)

    def test_uncertified_gradient_board_requires_whole_upload(self):
        with self.assertRaisesRegex(IncrementalUnavailable, 'GPA-FHDO'):
            plan_incremental({}, marcompile.GradBoard.OCRA1, self.initial, self.latencies)

    def test_cut_before_a_dense_tail_can_exceed_the_target_piece_size(self):
        channels = {'tx0_i': channel((100, 101, *range(10_000, 10_016)), range(1, 19))}
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=2)
        expected = np.asarray(marcompile.dict2bin(channels, GRADE, self.initial, self.latencies), dtype='<u4')
        self.assertEqual(plan.piece_updates, (2, 16))
        self.assertEqual(b''.join(plan.iter_bytes()), expected.tobytes())

    def test_gradient_timing_warning_survives_a_cut(self):
        self.initial[0] = 0x312
        channels = {'fhdo_vx': channel((1000, 1120), (0x8abc, 0x8000))}
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
        pieces = plan.iter_bytes()
        self.assertTrue(next(pieces))
        with self.assertRaises(marcompile.MarGradWarning):
            next(pieces)

    def test_bound_accounts_for_one_tick_after_a_full_wait(self):
        period = marcompile.COUNTER_MAX + 3
        channels = {'tx0_i': channel((100, 100 + period + 2), (1, 0))}
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
        self.assertGreater(plan.maximum_words, period)

    def test_planned_pieces_are_independent_of_caller_array_mutations(self):
        times, amplitudes = channel((100, 500, 700), (1, 0, 3))
        channels = {'tx0_i': (times, amplitudes)}
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
        expected = np.asarray(marcompile.dict2bin(channels, GRADE, self.initial, self.latencies), dtype='<u4')
        times[:] = 0
        amplitudes[:] = 0
        self.initial[:] = 0x0101
        self.latencies[:] = 5
        self.assertEqual(b''.join(plan.iter_bytes()), expected.tobytes())

    def test_legacy_changelist_retains_pinned_bytes_for_both_boards(self):
        for board in marcompile.GradBoard:
            with self.subTest(board=board):
                changes = [(np.int64(100), 5, np.uint16(13), np.uint16(0xffff)),
                           (np.int64(301), 5, np.uint16(0), np.uint16(0xffff))]
                words = marcompile.cl2bin(changes, [], board, self.initial)
                self.assertIsInstance(words, list)
                digest = sha256(np.asarray(words, dtype='<u4').tobytes()).hexdigest()
                self.assertEqual(digest, '7973e12c85c9dc8ac562e1eabb50c3f3de399bae93c8e29ae516abd1eed7603a')

    def test_legacy_removed_instruction_warnings_are_unchanged(self):
        channels = {'tx0_i': channel((100, 500, 700), (0, 0, 1))}
        with warnings.catch_warnings(record=True) as caught, patch.object(marcompile, 'max_removed_instructions', 1):
            warnings.simplefilter('always')
            marcompile.dict2bin(channels, GRADE, self.initial, self.latencies)
        self.assertEqual([item.category for item in caught],
                         [marcompile.MarRemovedInstructionWarning, marcompile.MarRemovedInstructionWarning, UserWarning])
        self.assertEqual(str(caught[0].message),
                         'Instruction at tick 100, buffer 5, value 0x0000, mask 0xffff will have no effect. Skipping...')
        self.assertIn('at tick 500', str(caught[1].message))
        self.assertIn('Fewer than 1 removed-instruction warnings', str(caught[2].message))

    def test_redundant_write_limit_carries_across_pieces(self):
        channels = {'tx0_i': channel((100, 500, 700), (0, 0, 1))}
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
        self.assertEqual(plan.piece_updates, (1, 1, 1))
        with patch.object(marcompile, 'max_removed_instructions', 1):
            pieces = plan.iter_bytes()
            self.assertTrue(next(pieces))
            with self.assertRaises(marcompile.MarRemovedInstructionWarning):
                next(pieces)


class IncrementalRangeTest(unittest.TestCase):
    """TX and gradient values that the DACs cannot take must not reach the incremental encoder."""

    def setUp(self):
        self.initial = np.zeros(marcompile.MARGA_BUFS, dtype=np.uint16)
        self.initial[0] = 0x312
        self.latencies = np.zeros(marcompile.MARGA_BUFS, dtype=np.int32)

    def test_float_values_are_checked_on_the_way_to_the_planner(self):
        # The only way from full-scale units to the planner's integer channels is
        # Experiment.add_flodict(), which refuses what does not fit.
        experiment = Experiment(config=MarcosConfig(ip_address='localhost', grad_board=GRADE),
                                prev_socket=object(), auto_leds=False)
        times = 1000.0 + 500.0 * np.arange(8)
        for key, bad in (('grad_vx', 1.2), ('grad_vz2', -1.0001), ('tx0', 1.2 + 0j), ('tx0', 1.2j),
                         ('tx1_q', -1.2), ('tx1_i', float('nan'))):
            with self.subTest(key=key, bad=bad):
                values = np.full(8, 0.5 * bad / abs(bad) if bad == bad else 0.5)
                values[5] = bad
                with self.assertRaisesRegex(ValueError, 'at index 5'):
                    experiment.add_flodict({key: (times, values)})
        self.assertEqual(experiment.prepare_compiler_inputs().channels.keys() & {
            'fhdo_vx', 'fhdo_vz2', 'tx0_i', 'tx0_q', 'tx1_i', 'tx1_q'}, set())

        # Full scale itself is encoded, in pieces exactly as by the whole-program compiler.
        experiment.add_flodict({
            'grad_vx': (times, np.array([1, -1, 0.5, -0.5, 1, -1, 1, 0.])),
            'grad_vz2': (times + 250, np.array([-1, 1, -1, 1, -1, 1, -1, 0.])),
            'tx0': (times + 3, np.array([1 + 1j, -1 - 1j, 1 - 1j, -1 + 1j, 1j, -1j, 1, 0])),
        })
        prepared = experiment.prepare_compiler_inputs()
        plan = plan_incremental(prepared.channels, prepared.grad_board, prepared.initial_bufs,
                                prepared.latencies, target_piece_updates=8)
        self.assertGreater(plan.piece_count, 1)
        experiment.compile()
        self.assertEqual(b''.join(plan.iter_bytes()), experiment._machine_code.astype('<u4').tobytes())

    def test_integer_values_that_are_not_dac_codes_are_refused(self):
        cases = (
            ('tx0_i', 0x18000),        # col2buf() would keep 0x8000, negative full scale
            ('tx0_q', 0x10000),        # ... and 0 here
            ('tx1_i', 0x8000),         # -32768: below the code of -1.0
            ('tx1_q', -32768),
            ('fhdo_vx', 0x91999),      # what +1.2 used to encode to: a write of 0x1999 to channel y
            ('fhdo_vx', 0x10000),      # a carry out of the DAC code, into the address of channel y
            ('fhdo_vy', 0xa8000),      # the address of channel z: col2buf() would write to channel z2
            ('fhdo_vz', 0x40008000),   # bit 30 selects the ADC
            ('fhdo_vz', 0x020a8000),   # the upper channel bits of channel y
            ('fhdo_vz2', -1),
        )
        ticks = np.array([1000, 2000, 3000, 4000], dtype=np.int64)
        for name, bad in cases:
            for dtype in (np.int64, np.uint64) if bad >= 0 else (np.int64,):
                with self.subTest(name=name, bad=hex(bad), dtype=dtype.__name__):
                    channels = {name: (ticks, np.array([0x7000, 0x7001, bad, 0x7002], dtype=dtype))}
                    with self.assertRaisesRegex(ValueError, f'^{name}: integer value {bad} .* at index 2 ') as refusal:
                        plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
                    # Not "use the whole-program compiler instead": that one would encode the value.
                    self.assertNotIsInstance(refusal.exception, IncrementalUnavailable)
                    self.assertIn('1 of 4 values', str(refusal.exception))
                    # The encoder with a compiler state, as an online block encoder would call it.
                    state = marcompile._CompilerState(self.initial)
                    with self.assertRaisesRegex(ValueError, f'^{name}: integer value {bad} '):
                        marcompile._dict2bin(channels, GRADE, self.initial, self.latencies, state=state, final=True)

    def test_narrow_and_unsigned_arrays_cannot_hide_a_bad_value(self):
        # The check must not compute in the type of the array, where its own constants would wrap.
        ticks = np.array([1000, 2000], dtype=np.int64)
        for name, dtype, bad in (('tx0_i', np.uint16, 0x8000), ('tx0_i', np.int16, -32768),
                                 ('tx0_i', np.uint64, 2**64 - 5), ('tx0_i', np.int32, -40000),
                                 ('fhdo_vx', np.int8, -1), ('fhdo_vy', np.uint32, 0xffffffff),
                                 ('fhdo_vz', np.uint64, 2**63), ('fhdo_vz2', np.int16, -32768)):
            with self.subTest(name=name, dtype=dtype.__name__):
                channels = {name: (ticks, np.array([1, bad], dtype=dtype))}
                with self.assertRaisesRegex(ValueError, f'^{name}: integer value {bad} .* at index 1 '):
                    plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
        # (col2buf() itself cannot pack a gradient value from an array narrower than 32 bits)
        for name, dtype in (('tx0_i', np.uint8), ('tx0_i', np.int8), ('fhdo_vx', np.uint32), ('fhdo_vx', np.int32)):
            with self.subTest(name=name, dtype=dtype.__name__):
                channels = {name: (ticks, np.array([1, 127], dtype=dtype))}
                expected = np.asarray(marcompile.dict2bin(channels, GRADE, self.initial, self.latencies), dtype='<u4')
                plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=1)
                self.assertEqual(b''.join(plan.iter_bytes()), expected.tobytes())

    def test_every_form_of_a_valid_code_is_encoded_as_before(self):
        channels = {
            # unsigned 16-bit patterns, as Experiment.flo2int() returns them, and signed codes
            'tx0_i': channel((100, 600, 1100, 1600), (0x7fff, 0x8001, 0xffff, 0)),
            'tx0_q': (np.array([110, 610, 1110], dtype=np.int64), np.array([-32767, 32767, -1], dtype=np.int16)),
            # bare DAC codes
            'fhdo_vx': channel((2000, 4000, 6000), (0xffff, 0, 0x8000)),
            # as GPAFHDO.float2bin() returns them for channels 1 and 3
            'fhdo_vy': channel((2500, 4500), (0x0209ffff, 0x02090000)),
            'fhdo_vz2': channel((3000, 5000), (0x060b0000, 0x060bffff)),
            # as the park words: channel address without the upper channel bits
            'fhdo_vz': channel((3500, 5500), (0x000a1234, 0x000a8000)),
            # other channels are not DAC codes and are not checked
            'lo0_freq': channel((7000, 8000), (0x7fffffff, 0x1234567)),
            'rx_gate': channel((7500, 8500), (1, 0)),
        }
        expected = np.asarray(marcompile.dict2bin(channels, GRADE, self.initial, self.latencies), dtype='<u4')
        plan = plan_incremental(channels, GRADE, self.initial, self.latencies, target_piece_updates=3)
        self.assertGreater(plan.piece_count, 1)
        self.assertEqual(b''.join(plan.iter_bytes()), expected.tobytes())

    def test_ocra1_codes_are_checked_by_the_encoder_with_a_compiler_state(self):
        # plan_incremental() takes GPA-FHDO only; the encoder underneath takes both boards.
        board = marcompile.GradBoard.OCRA1
        ticks = np.array([1000, 3000], dtype=np.int64)
        for bad in (0x40000, 0x20000, -1):
            with self.subTest(bad=hex(bad)):
                channels = {'ocra1_vy': (ticks, np.array([5, bad], dtype=np.int64))}
                state = marcompile._CompilerState(self.initial)
                with self.assertRaisesRegex(ValueError, f'^ocra1_vy: integer value {bad} .* at index 1 '):
                    marcompile._dict2bin(channels, board, self.initial, self.latencies, state=state, final=True)
        channels = {'ocra1_vy': (ticks, np.array([0x1ffff, 0x20001], dtype=np.int64))}  # +131071, -131071
        expected = marcompile.dict2bin(channels, board, self.initial, self.latencies)
        state = marcompile._CompilerState(self.initial)
        self.assertEqual(marcompile._dict2bin(channels, board, self.initial, self.latencies, state=state, final=True),
                         expected)

    def test_values_that_are_not_integers_are_refused_by_the_encoder_with_a_compiler_state(self):
        channels = {'tx0_i': (np.array([1000, 3000], dtype=np.int64), np.array([0.5, 0.25]))}
        state = marcompile._CompilerState(self.initial)
        with self.assertRaisesRegex(ValueError, 'tx0_i: values must be integer DAC codes, not float64'):
            marcompile._dict2bin(channels, GRADE, self.initial, self.latencies, state=state, final=True)


if __name__ == '__main__':
    unittest.main()
