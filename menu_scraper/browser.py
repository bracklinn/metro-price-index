"""Optional JavaScript-rendering fetcher (Playwright) behind the same interface.

It is subject to exactly the same rules as :class:`PoliteClient` -- it inherits
:class:`BaseFetcher`, so robots.txt, per-host rate limiting, retries and the
cache all apply to every navigation -- plus browser-specific restrictions:

* every sub-request the page makes (scripts, XHR, redirects) is checked against
  robots.txt and aborted if disallowed (fail closed);
* images, media and fonts are never loaded; requests to other registrable
  domains are aborted (no third-party trackers or ad calls);
* the browser identifies itself honestly (our User-Agent) -- no stealth plugins,
  no fingerprint spoofing, no proxy rotation, no CAPTCHA handling.  If the site
  serves a challenge, the result is flagged ``blocked`` and we stop.

Install (optional): ``pip install playwright && playwright install chromium``.
This module imports Playwright lazily, so the rest of the framework never needs it.
NOTE: written to the Playwright sync API but not exercised live in the
development sandbox (Playwright was not installed there).
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urlsplit

from .config import Settings
from .polite import BaseFetcher, FetchError
from .robots import RobotsDecision
from .transport import RawResponse

log = logging.getLogger("menu_scraper.browser")

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})


class BrowserUnavailable(FetchError):
    pass


def _registrable(host: str) -> str:
    parts = (host or "").lower().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def subrequest_allowed(
    url: str, resource_type: str, page_host: str, robots_check: Callable[[str], RobotsDecision]
) -> Tuple[bool, str]:
    """Decide whether the browser may issue one sub-request (pure; unit-tested)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        # data:/blob:/about: never touch the network
        return (True, "non-network scheme") if parts.scheme in ("data", "blob", "about") else (False, "unsupported scheme")
    if resource_type in BLOCKED_RESOURCE_TYPES:
        return False, f"{resource_type} not needed"
    if _registrable(parts.hostname or "") != _registrable(page_host):
        return False, "third-party host"
    d = robots_check(url)
    return (d.allowed, d.reason)


class BrowserFetcher(BaseFetcher):
    def __init__(self, settings: Optional[Settings] = None, *, settle_ms: int = 1500,
                 wait_selector: Optional[str] = None, **kw) -> None:
        super().__init__(settings, **kw)
        self.settle_ms = settle_ms
        self.wait_selector = wait_selector
        self._pw = None
        self._browser = None
        self._context = None

    # -- lifecycle ---------------------------------------------------------
    def _ensure(self):
        if self._context is not None:
            return
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError as e:
            raise BrowserUnavailable(
                "Playwright is not installed. Optional install: pip install playwright && playwright install chromium"
            ) from e
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        # Honest identification: our own User-Agent, nothing spoofed.
        self._context = self._browser.new_context(user_agent=self.settings.user_agent, locale="en-US")

    def close(self) -> None:
        for obj in (self._context, self._browser):
            try:
                if obj is not None:
                    obj.close()
            except Exception:  # pragma: no cover
                pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # pragma: no cover
                pass
        self._pw = self._browser = self._context = None

    def _do_robots_request(self, url: str, headers: Dict[str, str]) -> RawResponse:
        from .transport import UrllibTransport

        return UrllibTransport().request("GET", url, headers, self.settings.timeout_s, self.settings.max_body_bytes)

    # -- the one primitive the policy engine needs --------------------------
    def _do_request(self, url: str, headers: Dict[str, str]) -> RawResponse:
        self._ensure()
        page_host = urlsplit(url).hostname or ""
        page = self._context.new_page()

        def handler(route):
            req = route.request
            ok, why = subrequest_allowed(req.url, req.resource_type, page_host, self.robots.check)
            if ok:
                route.continue_()
            else:
                log.info("browser: abort %s (%s)", req.url, why)
                route.abort()

        page.route("**/*", handler)
        try:
            resp = page.goto(url, timeout=int(self.settings.timeout_s * 1000), wait_until="domcontentloaded")
            if self.wait_selector:
                page.wait_for_selector(self.wait_selector, timeout=int(self.settings.timeout_s * 1000))
            else:
                page.wait_for_timeout(self.settle_ms)
            body = page.content().encode("utf-8")
            status = resp.status if resp is not None else 0
            hdrs = {k.lower(): v for k, v in (resp.headers.items() if resp is not None else [])}
            hdrs["content-type"] = "text/html; charset=utf-8"
            return RawResponse(status=status, headers=hdrs, body=body, url=page.url)
        except Exception as e:  # playwright errors are not a stable public type
            from .transport import TransportError

            raise TransportError(f"browser navigation failed: {type(e).__name__}: {e}") from e
        finally:
            page.close()
