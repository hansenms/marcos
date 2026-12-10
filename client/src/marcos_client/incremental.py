"""Incremental MaRCoS encoding of normalized, fixed GPA-FHDO waveforms."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass

import numpy as np

from marcos_client import marcompile


FINISH = 0x01000000


class IncrementalUnavailable(ValueError):
    """The waveform cannot be encoded with the incremental planner."""


@dataclass(frozen=True)
class IncrementalPlan:
    """A fixed waveform plan with a private copy of its input arrays."""

    piece_updates: tuple[int, ...]
    piece_end_ticks: tuple[int, ...]
    piece_word_limits: tuple[int, ...]
    maximum_words: int
    min_cut_gap_ticks: int
    _grade: marcompile.GradBoard
    _initial: np.ndarray
    _latencies: np.ndarray
    _channels: dict

    @property
    def piece_count(self) -> int:
        return len(self.piece_updates)

    def iter_bytes(self) -> Iterator[bytes]:
        """Encode each piece once in order, preserving one initialization and FINISH."""
        state = marcompile._CompilerState(self._initial)
        for index in range(self.piece_count):
            channels = {}
            for name, (ticks, values, stops) in self._channels.items():
                start, end = stops[index:index + 2]
                if start < end:
                    channels[name] = (ticks[start:end], values[start:end])
            final = index == self.piece_count - 1
            encoded = marcompile._dict2bin(channels, self._grade, self._initial, self._latencies,
                                           state=state, final=final)
            payload = np.asarray(encoded, dtype='<u4')
            finish = payload.size > 0 and payload[-1] == FINISH
            if (not payload.size or payload.size > self.piece_word_limits[index]
                    or finish != final or np.any(payload[:-1] == FINISH)):
                raise IncrementalUnavailable('Incremental output violated its planned size or terminal instruction.')
            yield payload.tobytes()


def _cut_positions(ticks, target, maximum_width):
    # Work backward. The next piece can shift its first group earlier by
    # at most its raw write count. An earlier cut stays independent if its
    # gap exceeds that bound, even if all those writes are effective.
    end = len(ticks)
    target = min(target, end // 2)
    chosen = []
    smallest_slack = None
    while end > target:
        desired = end - target
        right = end
        while right > 1:
            left = max(1, right - 2 * target)
            candidates = np.arange(left, right)
            gaps = ticks[candidates] - ticks[candidates - 1]
            slack = gaps - maximum_width * (end - candidates)
            eligible = np.flatnonzero((slack > 0) & (gaps <= np.iinfo(np.int32).max))
            if eligible.size:
                break
            right = left
        else:
            break
        best = eligible[np.argmin(np.abs(candidates[eligible] - desired))]
        end = int(candidates[best])
        chosen.append(end)
        smallest_slack = int(slack[best]) if smallest_slack is None else min(smallest_slack, int(slack[best]))
    if not chosen:
        raise IncrementalUnavailable('The waveform has no provably independent cut.')
    return np.array([0, *reversed(chosen), len(ticks)]), smallest_slack


def _timing_bounds(packed, ticks, stops):
    group_starts = np.r_[0, np.flatnonzero(ticks[1:] != ticks[:-1]) + 1]
    time = ticks[group_starts]
    writes = np.diff(np.r_[group_starts, len(ticks)]) + np.add.reduceat(packed & 1, group_starts)
    # The latest nominal time is T. The earliest adjusted time is bounded
    # by min(T[j] - sum(writes[k+1:j+1]), j >= k) from the backward pass.
    cumulative = np.cumsum(writes)
    earliest = cumulative + np.minimum.accumulate((time - cumulative)[::-1])[::-1]
    minimum_padding = np.maximum(0, earliest - np.r_[0, time[:-1]] - writes)
    maximum_padding = time - np.r_[0, earliest[:-1]]
    if np.any(maximum_padding > np.iinfo(np.int32).max):
        raise IncrementalUnavailable("The waveform exceeds the encoder's signed timing range.")

    # A guaranteed WAIT ends at most two padding ticks before this group's
    # output writes begin. Omit initialization ticks for a lower bound.
    wait_ends = np.where(minimum_padding >= 3, np.maximum(0, earliest - writes - 2), 0)
    wait_ends = np.maximum.accumulate(wait_ends)
    end_groups = np.searchsorted(group_starts, stops[1:]) - 1

    # The existing encoder emits one WAIT per counter period. If a long
    # delay leaves a one- or two-tick remainder, it additionally emits the
    # original padding count as NOPs. Include that path in the upper bound.
    period = int(marcompile.COUNTER_MAX) + 3
    long_padding = ((maximum_padding - 1) // period) * period
    large_nop_case = np.minimum(maximum_padding, long_padding + 2)
    words = (maximum_padding + period - 1) // period
    words = np.where(minimum_padding <= 2, np.maximum(words, np.minimum(2, maximum_padding)), words)
    words = np.where((long_padding >= period) & (large_nop_case >= minimum_padding),
                     np.maximum(words, large_nop_case + long_padding // period), words)
    limits = np.add.reduceat(writes + words, np.r_[0, end_groups[:-1] + 1])
    limits[0] += marcompile.MARGA_BUFS + 1
    limits[-1] += 1
    return tuple(map(int, wait_ends[end_groups])), tuple(map(int, limits))


def plan_incremental(
    channels: Mapping[str, tuple[np.ndarray, np.ndarray]],
    grad_board: marcompile.GradBoard,
    initial: np.ndarray,
    latencies: np.ndarray,
    *,
    target_piece_updates: int = 4096,
) -> IncrementalPlan:
    """Plan incremental output from the inputs to ``marcompile.dict2bin``.

    ``piece_updates`` is the number of input channel updates in each piece.
    ``piece_end_ticks`` is a lower bound on the cumulative programmed time
    through the last complete WAIT in each prefix. Ticks use the compiler's
    input clock. ``piece_word_limits`` bounds each encoded length, including
    initialization and FINISH where applicable. ``maximum_words`` is the sum.

    This API accepts normalized NumPy waveform channels for GPA-FHDO. Plan
    creation copies those channels. Each call to ``iter_bytes`` starts a new
    encoder and emits consecutive chunks of little-endian 32-bit words. If a
    safe cut cannot be established, use the whole-program compiler. Gradient
    timing and excessive redundant writes raise the corresponding compiler
    warning as an exception during iteration.

    A TX or gradient value that is not a DAC code of its channel raises a
    plain ``ValueError`` here, before any piece exists (see
    ``marcompile.check_dict_codes``). That is not ``IncrementalUnavailable``:
    the whole-program compiler would encode such a value as a different
    output, so do not fall back to it.
    """
    if grad_board != marcompile.GradBoard.GPA_FHDO:
        raise IncrementalUnavailable('This incremental compiler supports GPA-FHDO timing.')
    if type(target_piece_updates) is not int or target_piece_updates < 1:
        raise ValueError('The target number of updates per piece must be a positive integer.')
    columns = marcompile._DICT_COLUMNS
    if (not isinstance(initial, np.ndarray) or not isinstance(latencies, np.ndarray)
            or initial.shape != (marcompile.MARGA_BUFS,) or latencies.shape != initial.shape
            or initial.dtype != np.uint16 or latencies.dtype.kind not in 'iu'
            or np.any(latencies > np.iinfo(np.int32).max) or np.any(latencies < np.iinfo(np.int32).min)):
        raise IncrementalUnavailable('The initial buffers or latencies are outside the verified compiler format.')

    corrected = {}
    widths = {}
    for name, (ticks, values) in channels.items():
        if (name not in columns[1:] or not isinstance(ticks, np.ndarray) or not isinstance(values, np.ndarray)
                or ticks.ndim != 1 or ticks.shape != values.shape
                or ticks.dtype.kind not in 'iu' or values.dtype.kind not in 'iu'):
            raise IncrementalUnavailable(f'Unsupported normalized channel {name!r}.')
        marcompile.check_dict_codes(name, values, grad_board)
        if ticks.size:
            try:
                buffers, _, _ = marcompile.col2buf(columns.index(name), values[:1], grad_board)
            except RuntimeError as error:
                raise IncrementalUnavailable(str(error)) from error
            raw_ticks = ticks.astype(np.int64, copy=False)
            if np.any(raw_ticks < 0) or np.any(raw_ticks > np.iinfo(np.int64).max // 2):
                raise IncrementalUnavailable(f'Channel {name!r} has unsupported raw timestamps.')
            latency = latencies[buffers[0]]
            times = raw_ticks - int(latency)
            legacy_times = ticks - latency
            if (legacy_times.dtype.kind not in 'iu' or np.any(legacy_times != times)
                    or np.any(times < 0) or np.any(times > np.iinfo(np.int64).max // 2)
                    or np.any(times[1:] < times[:-1])):
                raise IncrementalUnavailable(f'Channel {name!r} has unsupported corrected timestamps.')
            corrected[name] = times
            widths[name] = len(buffers)
    if sum(times.size for times in corrected.values()) < 2:
        raise IncrementalUnavailable('The waveform needs more than one update to compile in pieces.')
    # Store a width bit with each time to group simultaneous updates in one
    # sort. The installed encoder maps every input onto one or two buffers.
    packed = np.concatenate([2 * times + widths[name] - 1 for name, times in corrected.items()])
    packed.sort()
    ticks = packed >> 1
    stops, slack = _cut_positions(ticks, target_piece_updates, max(widths.values()))
    end_ticks, limits = _timing_bounds(packed, ticks, stops)
    parts = {}
    for name, times in corrected.items():
        channel_ticks, values = channels[name]
        boundaries = np.r_[0, np.searchsorted(times, ticks[stops[1:-1]]), times.size]
        parts[name] = (channel_ticks.copy(), values.copy(), boundaries)
    return IncrementalPlan(tuple(map(int, np.diff(stops))), end_ticks, limits, sum(limits), slack,
                           grad_board, initial.copy(), latencies.copy(), parts)
