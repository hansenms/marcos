"""Compare portable incremental encoding with the original whole-program compiler."""

from hashlib import sha256
import unittest
from unittest.mock import patch
import warnings

import numpy as np

from marcos_client import marcompile
from marcos_client.incremental import FINISH, IncrementalUnavailable, plan_incremental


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


if __name__ == '__main__':
    unittest.main()
