"""Pace scheduled work at job boundaries, outside transactions and browser slots."""
from __future__ import annotations

import logging
from pathlib import Path
import threading
import time

logger = logging.getLogger(__name__)
_admission = threading.Lock()
_recovery_until = 0.0
_next_start = 0.0


def _stalls(path: str) -> dict[str, float]:
    """Linux PSI percentages over the last ten seconds. Optional on older hosts."""
    try:
        lines = Path(path).read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return {}
    samples = {}
    for line in lines:
        fields = line.split()
        for field in fields[1:]:
            if field.startswith("avg10="):
                try:
                    samples[fields[0]] = float(field[6:])
                except ValueError:
                    pass
    return samples


def _overloaded() -> bool:
    # Host "some" includes unrelated processes. Use it only for our own
    # cgroup, where prolonged partial stalls precede a complete lockup.
    io = _stalls("/sys/fs/cgroup/io.pressure")
    return (
        io.get("some", 0) >= 25
        or io.get("full", 0) >= 10
        or _stalls("/proc/pressure/io").get("full", 0) >= 10
        or _stalls("/sys/fs/cgroup/memory.pressure").get("full", 0) >= 5
        or _stalls("/proc/pressure/memory").get("full", 0) >= 5
    )


def wait_for_capacity() -> None:
    """Resume the same job when pressure clears. Never mark pending work done."""
    # Only scheduler threads enter here. A single poller avoids a burst of
    # simultaneous retries. Never hold the gate for the job itself.
    global _recovery_until, _next_start
    with _admission:
        now = time.monotonic()
        if now < _recovery_until:
            if now < _next_start:
                time.sleep(_next_start - now)
            _next_start = time.monotonic() + 2
        if not _overloaded():
            return
        started = time.monotonic()
        logger.warning("Pausing scheduled work under I/O or memory pressure")
        while True:
            time.sleep(10)
            if not _overloaded():
                break
        # Let new pressure become observable before admitting the entire queue.
        _recovery_until = time.monotonic() + 30
        _next_start = time.monotonic() + 2
        logger.warning("Resuming scheduled work after %.1fs", time.monotonic() - started)
