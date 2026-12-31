"""CPU cost of the synchronous command redactor (148)."""
from __future__ import annotations

import time

from coordinare.lib.redaction import redact_command_text

SMALL_CHARS = 100_000
LARGE_CHARS = 1_000_000
MAX_GROWTH = 30


def best_redaction_cpu_seconds(text: str) -> float:
    # Only count work on this thread. Other CI jobs can deschedule a long scan
    # for much of its elapsed time while a short scan runs uninterrupted.
    best = float("inf")
    for _ in range(3):
        start = time.thread_time()
        redact_command_text(text)
        best = min(best, time.thread_time() - start)
    return best


def assert_redaction_scales_linearly(unit: str) -> None:
    """Ten times the input should cost about 10x the CPU time. Quadratic work costs 100x."""
    small = unit * (SMALL_CHARS // len(unit))
    large = unit * (LARGE_CHARS // len(unit))
    large_time = best_redaction_cpu_seconds(large)
    small_time = best_redaction_cpu_seconds(small)
    growth = large_time / small_time
    assert growth < MAX_GROWTH, (
        f"1 MB took {growth:.1f}x the 100 KB CPU time for {unit!r} "
        f"({large_time:.4f}s vs {small_time:.4f}s)"
    )
