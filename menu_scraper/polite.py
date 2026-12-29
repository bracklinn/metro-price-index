"""The polite HTTP layer shared by every adapter.

Policy enforced here (and *only* here, so adapters cannot forget it):

1. robots.txt is fetched and obeyed for every request and every redirect hop.
   Fail closed: unreachable/5xx/401/403/non-robots content => treat as disallow-all.
2. Per-host rate limit (default 5 s), raised automatically by ``Crawl-delay`` and
   after 429/503 responses.
3. Retries with exponential backoff on 429/5xx/network errors, honouring
   ``Retry-After`` -- but never retrying a 401/403 or a bot-protection challenge.
4. On-disk cache (so nothing is fetched twice unnecessarily), including a short
   negative cache so we do not keep knocking on a door that is closed.
5. Honest User-Agent, explicit timeouts, response-size cap.

The same interface (:class:`Fetcher`) is implemented by the optional browser
fetcher in :mod:`menu_scraper.browser`.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Protocol, Tuple
from urllib.parse import urlencode, urljoin, urlsplit

from .config import PRODUCT_TOKEN, Settings
from .diskcache import DiskCache, cache_key
from .models import iso_utc, parse_iso_utc, utcnow
from .ratelimit import HostRateLimiter
from .robots import RobotsDecision, RobotsRules, looks_like_robots
from .transport import ProxyRefused, RawResponse, Transport, TransportError, UrllibTransport

log = logging.getLogger("menu_scraper.http")

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
#: statuses cached with the (short) negative TTL
NEGATIVE_CACHE_STATUSES = frozenset({400, 401, 403, 404, 405, 410, 451})


# --------------------------------------------------------------------------
# errors and results
# --------------------------------------------------------------------------
class FetchError(Exception):
    """Base class for fetch failures."""


class RobotsDisallowed(FetchError):
    def __init__(self, url: str, decision: RobotsDecision) -> None:
        super().__init__(f"REFUSED by robots.txt: {url} ({decision.reason})")
        self.url = url
        self.decision = decision


class OfflineCacheMiss(FetchError):
    def __init__(self, url: str) -> None:
        super().__init__(f"offline mode: {url} is not in the cache")
        self.url = url


class BlockedError(FetchError):
    """Access control / bot protection said no.  We never work around this."""

    def __init__(self, url: str, reason: str, result: "Optional[FetchResult]" = None) -> None:
        super().__init__(f"blocked at {url}: {reason}")
        self.url = url
        self.reason = reason
        self.result = result


class HttpStatusError(FetchError):
    def __init__(self, url: str, status: int, result: "Optional[FetchResult]" = None) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.url = url
        self.status = status
        self.result = result


@dataclass
class FetchResult:
    url: str  # as requested
    final_url: str
    status: int
    headers: Dict[str, str]
    body: bytes
    fetched_at: datetime  # when the origin actually served this body (UTC)
    from_cache: bool = False
    blocked: bool = False
    block_reason: str = ""
    redirects: List[str] = field(default_factory=list)
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.blocked

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    def text(self, errors: str = "replace") -> str:
        charset = "utf-8"
        ct = self.content_type.lower()
        if "charset=" in ct:
            charset = ct.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.body.decode(charset, errors=errors)
        except LookupError:
            return self.body.decode("utf-8", errors=errors)

    def json(self):
        return json.loads(self.text())

    @classmethod
    def synthetic(
        cls, url: str, body: bytes, fetched_at: datetime, content_type: str = "", status: int = 200
    ) -> "FetchResult":
        """Wrap bytes that did not come from the network (a saved file, a feed
        extract) so they travel through the same archive / traceability path."""
        headers = {"content-type": content_type} if content_type else {}
        return cls(url=url, final_url=url, status=status, headers=headers, body=body,
                   fetched_at=fetched_at, from_cache=False)

    def age_s(self, now: Optional[datetime] = None) -> float:
        return ((now or utcnow()) - self.fetched_at).total_seconds()

    def require_ok(self) -> "FetchResult":
        """Raise typed errors instead of letting adapters parse error pages."""
        if self.blocked:
            raise BlockedError(self.final_url, self.block_reason or f"HTTP {self.status}", self)
        if not self.ok:
            raise HttpStatusError(self.final_url, self.status, self)
        return self


class Fetcher(Protocol):
    """What adapters depend on.  Implemented by PoliteClient and BrowserFetcher."""

    settings: Settings

    def fetch(
        self,
        url: str,
        *,
        params: Optional[Dict[str, object]] = None,
        headers: Optional[Dict[str, str]] = None,
        use_cache: bool = True,
        max_age_s: Optional[float] = None,
        purpose: str = "",
    ) -> FetchResult: ...

    def robots_decision(self, url: str, *, network: bool = True) -> Optional[RobotsDecision]: ...


# --------------------------------------------------------------------------
# bot-protection detection (detect and stop; never evade)
# --------------------------------------------------------------------------
_STRONG_MARKERS = (
    "px-captcha",
    "geo.captcha-delivery.com",
    "pardon our interruption",
    "_incapsula_resource",
    "/cdn-cgi/challenge-platform",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    "press & hold to confirm you are a human",
    "please verify you are a human",
    "unusual traffic from your computer network",
)
_WEAK_MARKERS = ("captcha", "access denied", "request blocked", "are you a robot", "bot detection")


def detect_block(status: int, headers: Dict[str, str], body: bytes) -> str:
    """Return a human-readable reason if the response is an access-control wall."""
    note = headers.get("x-menu-scraper-note", "")
    if note.startswith("proxy-refused"):
        return f"egress proxy refused the connection ({note}); network policy, not retried or bypassed"
    head = body[:30000].decode("utf-8", errors="replace").lower()
    for m in _STRONG_MARKERS:
        if m in head:
            return f"bot-protection challenge page ({m!r})"
    if status in (401, 403, 407, 451):
        for m in _WEAK_MARKERS:
            if m in head:
                return f"HTTP {status} with access-denied/challenge content ({m!r})"
        server = headers.get("server", "")
        return f"HTTP {status} (access denied){' via ' + server if server else ''}"
    return ""


# --------------------------------------------------------------------------
# robots policy
# --------------------------------------------------------------------------
class RobotsPolicy:
    def __init__(
        self,
        settings: Settings,
        fetch_robots: Callable[[str], Optional[RawResponse]],
        limiter: HostRateLimiter,
    ) -> None:
        self.settings = settings
        self._fetch_robots = fetch_robots
        self._limiter = limiter
        self._mem: Dict[str, Tuple[RobotsRules, float]] = {}
        self._dir = Path(settings.cache_dir) / "robots"

    @staticmethod
    def origin_of(url: str) -> str:
        p = urlsplit(url)
        return f"{p.scheme}://{p.netloc}".lower()

    def _disk_path(self, origin: str) -> Path:
        return self._dir / (hashlib.sha256(origin.encode()).hexdigest() + ".json")

    def _load_disk(self, origin: str) -> Optional[Tuple[RobotsRules, datetime]]:
        try:
            data = json.loads(self._disk_path(origin).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        kind = data.get("kind")
        if kind == "parsed":
            rules = RobotsRules.parse(data.get("text", ""), PRODUCT_TOKEN)
        elif kind == "allow_all":
            rules = RobotsRules.allow_everything(data.get("note", "cached"))
        else:
            rules = RobotsRules.disallow_everything(data.get("note", "cached"))
        return rules, parse_iso_utc(data["fetched_at"])

    def _save_disk(self, origin: str, kind: str, text: str, note: str, status: int) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        rec = {
            "origin": origin,
            "kind": kind,
            "text": text,
            "note": note,
            "status": status,
            "fetched_at": iso_utc(utcnow()),
        }
        self._disk_path(origin).write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")

    def cached_rules(self, url: str) -> Optional[RobotsRules]:
        """Rules from memory/disk without any network access (dry-run)."""
        origin = self.origin_of(url)
        if origin in self._mem:
            return self._mem[origin][0]
        loaded = self._load_disk(origin)
        return loaded[0] if loaded else None

    def rules_for(self, url: str) -> RobotsRules:
        origin = self.origin_of(url)
        now = time.monotonic()
        hit = self._mem.get(origin)
        if hit and now < hit[1]:
            return hit[0]
        disk = self._load_disk(origin)
        if disk is not None:
            rules, fetched_at = disk
            if self.settings.offline or (utcnow() - fetched_at).total_seconds() < self.settings.robots_ttl_s:
                self._remember(origin, rules, 300.0)
                return rules
        if self.settings.offline:
            return RobotsRules.disallow_everything("offline mode and robots.txt not cached")
        return self._download(origin)

    def _remember(self, origin: str, rules: RobotsRules, ttl: float) -> None:
        self._mem[origin] = (rules, time.monotonic() + ttl)
        host = urlsplit(origin).hostname or ""
        if rules.crawl_delay:
            floor = min(rules.crawl_delay, self.settings.max_crawl_delay_s)
            self._limiter.raise_floor(host, floor)
            log.info("robots.txt Crawl-delay %.1fs applied to %s", floor, host)

    def _download(self, origin: str) -> RobotsRules:
        robots_url = origin + "/robots.txt"
        log.info("fetching %s", robots_url)
        try:
            raw = self._fetch_robots(robots_url)
        except FetchError as e:
            raw = None
            log.warning("robots.txt fetch failed for %s: %s", origin, e)
        if raw is None:
            rules = RobotsRules.disallow_everything("robots.txt unreachable (fail closed)")
            self._remember(origin, rules, 300.0)  # short, memory only
            return rules
        st = raw.status
        wall = detect_block(st, raw.headers, raw.body)
        text = raw.body[:600000].decode("utf-8", errors="replace")
        ctype = raw.headers.get("content-type", "")
        if 200 <= st < 300:
            if looks_like_robots(text, ctype) and not wall:
                rules = RobotsRules.parse(text, PRODUCT_TOKEN)
                self._save_disk(origin, "parsed", text, "parsed", st)
                self._remember(origin, rules, 3600.0)
                return rules
            note = "robots.txt URL returned HTML/challenge content, not a robots file (fail closed)"
            rules = RobotsRules.disallow_everything(note)
            self._remember(origin, rules, 300.0)
            return rules
        if st in (401, 403):
            note = f"robots.txt returned HTTP {st}: {wall or 'access denied'} (fail closed)"
            rules = RobotsRules.disallow_everything(note)
            self._save_disk(origin, "disallow_all", "", note, st)
            self._remember(origin, rules, 3600.0)
            return rules
        if 400 <= st < 500 and st != 429:
            note = f"robots.txt returned HTTP {st} (no robots file => no restrictions, per RFC 9309)"
            rules = RobotsRules.allow_everything(note)
            self._save_disk(origin, "allow_all", "", note, st)
            self._remember(origin, rules, 3600.0)
            return rules
        note = f"robots.txt returned HTTP {st} (server error / throttled; fail closed)"
        rules = RobotsRules.disallow_everything(note)
        self._remember(origin, rules, 300.0)
        return rules

    def check(self, url: str) -> RobotsDecision:
        return self.rules_for(url).decide(url)


# --------------------------------------------------------------------------
# base fetcher with all the policy
# --------------------------------------------------------------------------
def with_params(url: str, params: Optional[Dict[str, object]]) -> str:
    if not params:
        return url
    q = urlencode([(k, "" if v is None else str(v)) for k, v in sorted(params.items())])
    return url + ("&" if "?" in url else "?") + q


def _parse_retry_after(value: str) -> Optional[float]:
    value = (value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - utcnow()).total_seconds())
    except (TypeError, ValueError):
        return None


class BaseFetcher:
    """Policy engine; subclasses supply ``_do_request`` (and optionally more)."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.settings = settings or Settings()
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.limiter = HostRateLimiter(
            self.settings.delay_for,
            clock=clock,
            sleep=sleep,
            max_delay_s=max(self.settings.backoff_max_s, self.settings.max_crawl_delay_s),
        )
        self.cache = DiskCache(self.settings.cache_dir)
        self.robots = RobotsPolicy(self.settings, self._fetch_robots_raw, self.limiter)
        self.network_requests = 0  # for accounting in logs and in the report
        self.request_log: List[Tuple[str, int]] = []

    # -- to be provided by subclasses ---------------------------------------
    def _do_request(self, url: str, headers: Dict[str, str]) -> RawResponse:
        raise NotImplementedError

    def _do_robots_request(self, url: str, headers: Dict[str, str]) -> RawResponse:
        """robots.txt is always fetched as plain text over plain HTTP (a browser
        would wrap it in HTML).  Subclasses with a different page transport override."""
        return self._do_request(url, headers)

    # -- public API ---------------------------------------------------------
    def robots_decision(self, url: str, *, network: bool = True) -> Optional[RobotsDecision]:
        if network:
            return self.robots.check(url)
        rules = self.robots.cached_rules(url)
        return rules.decide(url) if rules else None

    def fetch(
        self,
        url: str,
        *,
        params: Optional[Dict[str, object]] = None,
        headers: Optional[Dict[str, str]] = None,
        use_cache: bool = True,
        max_age_s: Optional[float] = None,
        purpose: str = "",
    ) -> FetchResult:
        full = with_params(url, params)
        parts = urlsplit(full)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchError(f"unsupported URL: {full!r}")
        user_headers = dict(headers or {})
        key = cache_key("GET", full, user_headers)

        if use_cache:
            entry = self.cache.get(key)
            if entry is not None:
                negative = entry.meta.get("blocked") or int(entry.meta.get("status", 200)) >= 400
                ttl = max_age_s if max_age_s is not None else (
                    self.settings.negative_ttl_s if negative else self.settings.cache_ttl_s
                )
                age = (utcnow() - entry.fetched_at).total_seconds()
                if self.settings.offline or age <= ttl:
                    log.info("CACHE %s (%s, age %.0fs)%s", full, entry.meta.get("status"), age,
                             f" [{purpose}]" if purpose else "")
                    return FetchResult(
                        url=full,
                        final_url=entry.meta.get("final_url", full),
                        status=int(entry.meta["status"]),
                        headers=dict(entry.meta.get("headers", {})),
                        body=entry.body,
                        fetched_at=entry.fetched_at,
                        from_cache=True,
                        blocked=bool(entry.meta.get("blocked")),
                        block_reason=entry.meta.get("block_reason", ""),
                        redirects=list(entry.meta.get("redirects", [])),
                        truncated=bool(entry.meta.get("truncated")),
                    )
        if self.settings.offline:
            raise OfflineCacheMiss(full)

        req_headers = self._request_headers(user_headers)
        result = self._network_fetch(full, req_headers, purpose)
        if result.status not in RETRY_STATUSES and (
            result.ok or result.blocked or result.status in NEGATIVE_CACHE_STATUSES
        ):
            meta = {
                "url": full,
                "final_url": result.final_url,
                "status": result.status,
                "headers": {
                    k: v
                    for k, v in result.headers.items()
                    if k in ("content-type", "date", "etag", "last-modified", "server", "retry-after")
                },
                "blocked": result.blocked,
                "block_reason": result.block_reason,
                "redirects": result.redirects,
                "truncated": result.truncated,
            }
            self.cache.put(key, meta, result.body, result.fetched_at)
        return result

    # -- internals ----------------------------------------------------------
    def _request_headers(self, extra: Dict[str, str]) -> Dict[str, str]:
        h = {
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
            "Accept-Language": "en-US,en;q=0.8",
            "Accept-Encoding": "gzip",
        }
        for k, v in extra.items():
            if k.lower() == "user-agent":
                continue  # the honest UA is not overridable per request
            h[k] = v
        return h

    def _fetch_robots_raw(self, robots_url: str) -> Optional[RawResponse]:
        """robots.txt itself: rate-limited + retried, never robots-checked."""
        headers = self._request_headers({})
        raw, _ = self._follow(robots_url, headers, check_robots=False, purpose="robots.txt", robots=True)
        return raw

    def _network_fetch(self, url: str, headers: Dict[str, str], purpose: str) -> FetchResult:
        t0 = time.monotonic()
        raw, hops = self._follow(url, headers, check_robots=True, purpose=purpose)
        fetched_at = utcnow().replace(microsecond=0)  # same precision the cache stores
        reason = detect_block(raw.status, raw.headers, raw.body)
        if reason:
            log.warning("BLOCKED %s -> %s (we do not retry or work around this)", url, reason)
        log.info(
            "GET %s -> %s (%d bytes, %.1fs)%s",
            url, raw.status, len(raw.body), time.monotonic() - t0, f" [{purpose}]" if purpose else "",
        )
        return FetchResult(
            url=url,
            final_url=raw.url,
            status=raw.status,
            headers=raw.headers,
            body=raw.body,
            fetched_at=fetched_at,
            from_cache=False,
            blocked=bool(reason),
            block_reason=reason,
            redirects=hops,
            truncated=raw.truncated,
        )

    def _follow(
        self, url: str, headers: Dict[str, str], *, check_robots: bool, purpose: str, robots: bool = False
    ) -> Tuple[RawResponse, List[str]]:
        current = url
        hops: List[str] = []
        for _ in range(self.settings.max_redirects + 1):
            if check_robots:
                decision = self.robots.check(current)
                if not decision.allowed:
                    log.error("REFUSED %s: %s", current, decision.reason)
                    raise RobotsDisallowed(current, decision)
            raw = self._request_with_retry(current, headers, robots=robots)
            loc = raw.headers.get("location")
            if raw.status in REDIRECT_STATUSES and loc:
                nxt = urljoin(current, loc)
                if urlsplit(nxt).scheme not in ("http", "https"):
                    raise FetchError(f"redirect to unsupported scheme: {nxt!r}")
                hops.append(nxt)
                current = nxt
                continue
            raw.url = raw.url or current
            return raw, hops
        raise FetchError(f"too many redirects starting at {url}")

    def _request_with_retry(self, url: str, headers: Dict[str, str], robots: bool = False) -> RawResponse:
        host = urlsplit(url).hostname or ""
        attempt = 0
        while True:
            self.limiter.wait(host)
            err: Optional[Exception] = None
            raw: Optional[RawResponse] = None
            try:
                raw = (self._do_robots_request if robots else self._do_request)(url, headers)
                self.network_requests += 1
                self.request_log.append((url, raw.status))
            except ProxyRefused as e:
                # Network policy said no.  Do not retry, do not bypass.
                self.network_requests += 1
                self.request_log.append((url, e.status))
                log.error("egress proxy refused %s (HTTP %s); not retrying", url, e.status)
                return RawResponse(
                    status=e.status, headers={"x-menu-scraper-note": f"proxy-refused-{e.status}"},
                    body=b"", url=url,
                )
            except TransportError as e:
                err = e
                self.network_requests += 1
                self.request_log.append((url, 0))
            if raw is not None and raw.status not in RETRY_STATUSES:
                return raw
            # -- retryable -------------------------------------------------
            if raw is not None:
                retry_after = _parse_retry_after(raw.headers.get("retry-after", ""))
                if raw.status in (429, 503):
                    new = self.limiter.penalize(host)
                    log.warning("HTTP %s from %s: slowing to >=%.0fs between requests", raw.status, host, new)
            else:
                retry_after = None
            if attempt >= self.settings.max_retries:
                if raw is not None:
                    return raw
                raise FetchError(f"network error for {url} after {attempt + 1} attempts: {err}")
            backoff = self.settings.backoff_base_s * (2 ** attempt) + self._rng.uniform(0, 1.0)
            delay = max(backoff, retry_after or 0.0)
            if delay > self.settings.backoff_max_s:
                log.warning("server asked us to wait %.0fs (> limit %.0fs); giving up on %s",
                            delay, self.settings.backoff_max_s, url)
                if raw is not None:
                    return raw
                raise FetchError(f"network error for {url}: {err}")
            what = f"HTTP {raw.status}" if raw is not None else f"error {err}"
            log.warning("retry %d/%d for %s after %s; sleeping %.1fs",
                        attempt + 1, self.settings.max_retries, url, what, delay)
            self._sleep(delay)
            attempt += 1


class PoliteClient(BaseFetcher):
    """Plain-HTTP fetcher (stdlib).  The default for adapters."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        transport: Optional[Transport] = None,
        **kw,
    ) -> None:
        super().__init__(settings, **kw)
        self.transport: Transport = transport or UrllibTransport()

    def _do_request(self, url: str, headers: Dict[str, str]) -> RawResponse:
        return self.transport.request(
            "GET", url, headers, self.settings.timeout_s, self.settings.max_body_bytes
        )
