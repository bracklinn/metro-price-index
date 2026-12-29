"""Per-host rate limiter with adaptive back-off."""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict


class HostRateLimiter:
    """Guarantees a minimum gap between the *starts* of requests to one host.

    ``clock``/``sleep`` are injectable so tests run instantly and deterministically.
    """

    def __init__(
        self,
        delay_for: Callable[[str], float],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        max_delay_s: float = 120.0,
    ) -> None:
        self._delay_for = delay_for
        self._clock = clock
        self._sleep = sleep
        self._max_delay_s = max_delay_s
        self._next_allowed: Dict[str, float] = {}
        self._floor: Dict[str, float] = {}  # delay raised by Crawl-delay / penalties
        self._lock = threading.Lock()
        self.waited_total_s = 0.0

    def delay(self, host: str) -> float:
        return max(self._delay_for(host), self._floor.get(host, 0.0))

    def raise_floor(self, host: str, seconds: float) -> None:
        """Never go faster than ``seconds`` between requests to ``host``."""
        seconds = min(seconds, self._max_delay_s)
        with self._lock:
            self._floor[host] = max(self._floor.get(host, 0.0), seconds)

    def penalize(self, host: str, factor: float = 2.0) -> float:
        """Slow down after 429/503: double the effective delay (bounded)."""
        with self._lock:
            new = min(max(self.delay(host), 1.0) * factor, self._max_delay_s)
            self._floor[host] = new
            return new

    def wait(self, host: str) -> float:
        """Block until a request to ``host`` is allowed; returns seconds slept."""
        with self._lock:
            now = self._clock()
            ready = self._next_allowed.get(host, 0.0)
            sleep_for = max(0.0, ready - now)
            # reserve the slot before sleeping so concurrent callers queue up
            self._next_allowed[host] = max(now, ready) + self.delay(host)
        if sleep_for > 0:
            self._sleep(sleep_for)
            self.waited_total_s += sleep_for
        return sleep_for
