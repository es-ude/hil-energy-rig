"""Map host monotonic times (UART receive stamps, t_on) to PPK2 sample indices
(spec §6).

The PPK2 has no per-sample timestamp. For every raw read k the host knows its
monotonic stamp t_k (taken right after the read) and the cumulative sample
count N_k after it. Every sample was acquired before it was read, so
o_k = t_k - N_k * dt is an upper bound of the stream's start offset (the
monotonic time of sample 0). The lower envelope min(o_k) over a window around
an event is the estimate; its error is the smallest read latency in the window
(one-sided, early) plus read granularity.
"""
from __future__ import annotations

from collections import deque

# Reads older than this many windows behind the newest read are dropped. An
# event is mapped within a few seconds of its arrival (its own ±window plus the
# CUT_WAIT_S = 1 s bound), so 4 windows (8 s at the default) keep every read a
# pending cut can still ask for, while the deque stays bounded on a 4 h span.
_RETAIN_WINDOWS = 4

UART_FRAME_BITS = 10              # 8N1: start + 8 data + stop


class OffsetEstimator:
    def __init__(self, dt_s: float = 1e-5, window_s: float = 2.0):      # 1e-5 = signals.DT_S
        if dt_s <= 0 or window_s <= 0:
            raise ValueError("dt_s and window_s must be > 0")
        self.dt_s = dt_s
        self.window_s = window_s
        self._reads: deque[tuple[float, float]] = deque()    # (t_k, o_k)
        self._last_n = 0

    def add(self, t_read: float, n_total: int) -> None:
        """One raw meter read: its monotonic stamp and the cumulative sample
        count after it. Stamps and counts never go backwards."""
        if self._reads and t_read < self._reads[-1][0]:
            raise ValueError(f"meter read stamp went backwards: {t_read} < {self._reads[-1][0]}")
        if n_total < self._last_n:
            raise ValueError(f"meter sample count went backwards: {n_total} < {self._last_n}")
        self._last_n = n_total
        self._reads.append((t_read, t_read - n_total * self.dt_s))
        horizon = t_read - _RETAIN_WINDOWS * self.window_s
        while self._reads[0][0] < horizon:
            self._reads.popleft()

    def ready(self, t_event: float) -> bool:
        """A read stamped at or after the event exists, so samples acquired
        after the event constrain the estimate."""
        return bool(self._reads) and self._reads[-1][0] >= t_event

    def _window(self, t_event: float) -> list[float]:
        lo, hi = t_event - self.window_s, t_event + self.window_s
        offs = [o for t, o in self._reads if lo <= t <= hi]
        if not offs:
            raise ValueError(f"no meter read within ±{self.window_s} s of t={t_event:.3f} "
                             f"(meter stalled, or the event is older than the retained reads)")
        return offs

    def offset(self, t_event: float) -> float:
        """Monotonic time of sample 0, estimated from the reads around t_event."""
        return min(self._window(t_event))

    def spread(self, t_event: float) -> float:
        """max - min of o_k in the window: read latency jitter plus any lost
        samples. Diagnostic only."""
        offs = self._window(t_event)
        return max(offs) - min(offs)

    def sample_at(self, t_event: float, tx_s: float = 0.0) -> int:
        """Stream index of the sample taken when the event happened on the
        DUT: the receive stamp minus the line's transmission time tx_s. May be
        negative or beyond the samples received so far; the caller clamps."""
        return round((t_event - tx_s - self.offset(t_event)) / self.dt_s)


def tx_time_s(line: str, baud: int = 115200) -> float:
    """Time on the wire of a control record: the line plus its leading and
    trailing CRLF, 10 bit times per byte. The reader stamps the line when its
    last byte arrived, the DUT called the API before the first."""
    return (len(line.encode("utf-8", "replace")) + 4) * UART_FRAME_BITS / baud
