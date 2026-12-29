"""Shared test helpers.  Nothing here touches the network."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

import pytest

from menu_scraper.config import Settings
from menu_scraper.polite import PoliteClient
from menu_scraper.transport import RawResponse

FIX = Path(__file__).parent / "fixtures"
MCD = FIX / "mcdonalds"
WEB = FIX / "web"

Resp = Tuple[int, Dict[str, str], bytes]


class FakeTransport:
    """Scripted transport. ``routes[url]`` is a response, a list of responses
    (consumed in order, the last one repeats) or an exception instance to raise."""

    def __init__(self) -> None:
        self.routes: Dict[str, Union[Resp, List[Resp], Exception]] = {}
        self.calls: List[Tuple[str, Dict[str, str]]] = []

    def add(self, url: str, status: int = 200, body: Union[bytes, str] = b"", headers: Optional[dict] = None) -> None:
        if isinstance(body, str):
            body = body.encode()
        self.routes.setdefault(url, [])
        lst = self.routes[url]
        assert isinstance(lst, list)
        lst.append((status, {k.lower(): v for k, v in (headers or {}).items()}, body))

    def add_error(self, url: str, exc: Exception) -> None:
        self.routes[url] = exc

    def urls(self) -> List[str]:
        return [u for u, _ in self.calls]

    def count(self, url: str) -> int:
        return sum(1 for u, _ in self.calls if u == url)

    def request(self, method: str, url: str, headers: Dict[str, str], timeout: float, max_bytes: int) -> RawResponse:
        self.calls.append((url, dict(headers)))
        r = self.routes.get(url)
        if r is None:
            return RawResponse(404, {}, b"not found", url)
        if isinstance(r, Exception):
            raise r
        n = self.count(url) - 1
        status, hdrs, body = r[min(n, len(r) - 1)]
        return RawResponse(status, dict(hdrs), body, url)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: List[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        user_agent="TestBot/1.0 (test; contact: test@example.invalid)",
        data_dir=tmp_path / "data",
        min_delay_s=5.0,
        max_retries=3,
        backoff_base_s=2.0,
        backoff_max_s=60.0,
        host_delays={},
    )


@pytest.fixture
def make_client(settings: Settings, transport: FakeTransport, clock: FakeClock) -> Callable[..., PoliteClient]:
    def _make(**overrides) -> PoliteClient:
        for k, v in overrides.items():
            setattr(settings, k, v)
        return PoliteClient(settings, transport=transport, clock=clock.now, sleep=clock.sleep, rng=random.Random(0))

    return _make


def allow_all_robots(transport: FakeTransport, origin: str) -> None:
    transport.add(f"{origin}/robots.txt", 200, "User-agent: *\nDisallow:\n", {"content-type": "text/plain"})


def add_prefix_route(transport: FakeTransport, prefix: str, status: int, body: Union[bytes, str] = b"",
                     headers: Optional[dict] = None) -> None:
    """Answer every URL that starts with ``prefix`` (query strings vary per point)."""
    if isinstance(body, str):
        body = body.encode()
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    original = transport.request

    def request(method, url, h, timeout, max_bytes):
        if url.startswith(prefix):
            transport.calls.append((url, dict(h)))
            return RawResponse(status, dict(hdrs), body, url)
        return original(method, url, h, timeout, max_bytes)

    transport.request = request  # type: ignore[method-assign]
