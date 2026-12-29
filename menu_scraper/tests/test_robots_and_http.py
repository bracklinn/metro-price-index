"""robots.txt semantics and the polite HTTP layer (offline, fake transport)."""

from __future__ import annotations

import pytest

from menu_scraper.config import PRODUCT_TOKEN, build_user_agent, PLACEHOLDER_CONTACT
from menu_scraper.polite import (OfflineCacheMiss, PoliteClient, RobotsDisallowed, FetchError, detect_block)
from menu_scraper.robots import RobotsRules
from menu_scraper.transport import ProxyRefused, TransportError

from .conftest import WEB, allow_all_robots

ORIGIN = "https://shop.example"


# --------------------------------------------------------------------------- robots parsing
@pytest.fixture
def robots_text() -> str:
    return (WEB / "robots_synthetic.txt").read_text()


def test_wildcard_group_rules(robots_text):
    r = RobotsRules.parse(robots_text, "OtherBot")
    assert not r.decide("/private/data").allowed
    assert r.decide("/private/public-report.html").allowed  # longer Allow beats shorter Disallow
    assert not r.decide("/page?session=abc").allowed  # '*' wildcard in pattern
    assert not r.decide("/api/").allowed  # '$' anchored
    assert r.decide("/api/v1").allowed
    assert r.decide("/menu-internal/x").allowed  # only our own group restricts this
    assert r.crawl_delay == 10


def test_specific_group_replaces_star_group(robots_text):
    r = RobotsRules.parse(robots_text, PRODUCT_TOKEN)
    assert not r.decide("/menu-internal/x").allowed
    assert r.decide("/private/data").allowed  # the '*' group does not apply to us
    assert r.crawl_delay is None


def test_group_match_is_exact_not_substring():
    txt = "User-agent: bot\nAllow: /\n\nUser-agent: *\nDisallow: /\n"
    r = RobotsRules.parse(txt, "MenuPriceResearchBot")  # contains 'bot' but is not 'bot'
    assert not r.decide("/anything").allowed  # must NOT fail open via the substring match


def test_empty_disallow_allows_all_and_tie_prefers_allow():
    r = RobotsRules.parse("User-agent: *\nDisallow:\n", "X")
    assert r.decide("/x").allowed
    r2 = RobotsRules.parse("User-agent: *\nDisallow: /p\nAllow: /p\n", "X")
    assert r2.decide("/p/q").allowed


def test_disallow_root_and_query_string_and_percent_encoding():
    r = RobotsRules.parse("User-agent: *\nDisallow: /\n", "X")
    assert not r.decide("https://a.example/x?y=1").allowed
    r = RobotsRules.parse("User-agent: *\nDisallow: /%7Euser/\n", "X")
    assert not r.decide("/~user/page").allowed


def test_comments_bom_and_unknown_lines_are_ignored():
    r = RobotsRules.parse("﻿# hi\nUser-agent: *  # all\nDisallow: /a # no\nFoo: bar\n", "X")
    assert not r.decide("/a/b").allowed and r.decide("/b").allowed


# --------------------------------------------------------------------------- user agent
def test_user_agent_honest_and_sanitised(monkeypatch):
    monkeypatch.delenv("MENU_SCRAPER_CONTACT", raising=False)
    ua = build_user_agent()
    assert PRODUCT_TOKEN in ua and PLACEHOLDER_CONTACT in ua
    monkeypatch.setenv("MENU_SCRAPER_CONTACT", "lab@example.org\r\nX-Evil: 1")
    ua = build_user_agent()
    assert "lab@example.org" in ua and "\r" not in ua and "\n" not in ua


def test_request_sends_our_ua_and_cannot_be_overridden(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 200, "hi")
    c = make_client()
    c.fetch(f"{ORIGIN}/p", headers={"User-Agent": "Mozilla/5.0 (spoof)", "X-Test": "1"})
    hdrs = dict(transport.calls[-1][1])
    assert hdrs["User-Agent"].startswith("TestBot/1.0") and hdrs["X-Test"] == "1"
    assert all("Mozilla" not in v for v in hdrs.values())


# --------------------------------------------------------------------------- robots enforcement
def test_disallowed_path_is_refused_and_never_requested(make_client, transport):
    transport.add(f"{ORIGIN}/robots.txt", 200, "User-agent: *\nDisallow: /secret/\n", {"content-type": "text/plain"})
    transport.add(f"{ORIGIN}/secret/x", 200, "should never be fetched")
    c = make_client()
    with pytest.raises(RobotsDisallowed) as ei:
        c.fetch(f"{ORIGIN}/secret/x")
    assert "Disallow: /secret/" in str(ei.value)
    assert transport.urls() == [f"{ORIGIN}/robots.txt"]


@pytest.mark.parametrize("status,body,ctype", [
    (500, "oops", "text/plain"),
    (503, "busy", "text/plain"),
    (403, "forbidden", "text/html"),
    (401, "auth", "text/html"),
    (200, "<html>challenge</html>", "text/html"),
])
def test_robots_unavailable_or_wrong_fails_closed(make_client, transport, status, body, ctype):
    transport.add(f"{ORIGIN}/robots.txt", status, body, {"content-type": ctype})
    transport.add(f"{ORIGIN}/p", 200, "page")
    c = make_client(max_retries=1)
    with pytest.raises(RobotsDisallowed):
        c.fetch(f"{ORIGIN}/p")
    assert f"{ORIGIN}/p" not in transport.urls()


def test_robots_404_means_no_restrictions(make_client, transport):
    transport.add(f"{ORIGIN}/robots.txt", 404, "nope")
    transport.add(f"{ORIGIN}/p", 200, "page")
    assert make_client().fetch(f"{ORIGIN}/p").ok


def test_robots_network_error_fails_closed(make_client, transport):
    transport.add_error(f"{ORIGIN}/robots.txt", TransportError("dns"))
    c = make_client(max_retries=0)
    with pytest.raises(RobotsDisallowed):
        c.fetch(f"{ORIGIN}/p")


def test_proxy_refusal_is_not_retried_not_bypassed(make_client, transport, clock):
    transport.add_error(f"{ORIGIN}/robots.txt", ProxyRefused(403, "egress proxy refused CONNECT: HTTP 403"))
    c = make_client()
    with pytest.raises(RobotsDisallowed) as ei:
        c.fetch(f"{ORIGIN}/p")
    assert "proxy" in str(ei.value).lower()
    assert transport.count(f"{ORIGIN}/robots.txt") == 1  # exactly one attempt, no back-off loop
    assert clock.sleeps == []


def test_crawl_delay_raises_the_per_host_delay(make_client, transport):
    transport.add(f"{ORIGIN}/robots.txt", 200, "User-agent: *\nCrawl-delay: 20\n", {"content-type": "text/plain"})
    transport.add(f"{ORIGIN}/p", 200, "x")
    c = make_client()
    c.fetch(f"{ORIGIN}/p")
    assert c.limiter.delay("shop.example") == 20


def test_redirect_hops_are_robots_checked(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add("https://other.example/robots.txt", 200, "User-agent: *\nDisallow: /b\n", {"content-type": "text/plain"})
    transport.add(f"{ORIGIN}/a", 302, "", {"location": "https://other.example/b"})
    transport.add("https://other.example/b", 200, "must not be fetched")
    c = make_client()
    with pytest.raises(RobotsDisallowed):
        c.fetch(f"{ORIGIN}/a")
    assert "https://other.example/b" not in transport.urls()


def test_redirect_followed_when_allowed_and_recorded(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/a", 301, "", {"location": "/b"})
    transport.add(f"{ORIGIN}/b", 200, "final")
    res = make_client().fetch(f"{ORIGIN}/a")
    assert res.text() == "final" and res.redirects == [f"{ORIGIN}/b"]


def test_redirect_to_non_http_scheme_rejected(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/a", 302, "", {"location": "file:///etc/passwd"})
    with pytest.raises(FetchError):
        make_client().fetch(f"{ORIGIN}/a")


# --------------------------------------------------------------------------- rate limiting
def test_per_host_rate_limit_spaces_requests(make_client, transport, clock):
    allow_all_robots(transport, ORIGIN)
    for p in ("/1", "/2", "/3"):
        transport.add(f"{ORIGIN}{p}", 200, p)
    c = make_client()
    start = clock.t
    for p in ("/1", "/2", "/3"):
        c.fetch(f"{ORIGIN}{p}")
    # robots + 3 pages = 4 requests, each >= 5s apart -> at least 15s of waiting
    assert clock.t - start >= 15.0
    assert c.network_requests == 4


def test_different_hosts_do_not_wait_for_each_other(make_client, transport, clock):
    allow_all_robots(transport, ORIGIN)
    allow_all_robots(transport, "https://b.example")
    transport.add(f"{ORIGIN}/1", 200, "a")
    transport.add("https://b.example/1", 200, "b")
    c = make_client()
    c.fetch(f"{ORIGIN}/1")
    t_after_a = clock.t
    c.fetch("https://b.example/1")
    # b.example's robots + page are subject to b's own limiter: only one 5s gap (robots -> page)
    assert clock.t - t_after_a <= 5.0 + 1e-9


# --------------------------------------------------------------------------- retries / back-off
def test_retries_5xx_with_backoff_then_succeeds(make_client, transport, clock):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 503, "busy")
    transport.add(f"{ORIGIN}/p", 503, "busy")
    transport.add(f"{ORIGIN}/p", 200, "ok")
    c = make_client()
    res = c.fetch(f"{ORIGIN}/p")
    assert res.ok and transport.count(f"{ORIGIN}/p") == 3
    assert sum(s for s in clock.sleeps if s >= 2.0) >= 2.0 + 4.0  # exponential back-off happened
    assert c.limiter.delay("shop.example") > 5.0  # and the host is now treated more gently


def test_429_retry_after_is_honoured(make_client, transport, clock):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 429, "slow down", {"retry-after": "30"})
    transport.add(f"{ORIGIN}/p", 200, "ok")
    res = make_client().fetch(f"{ORIGIN}/p")
    assert res.ok and any(s >= 30 for s in clock.sleeps)


def test_unreasonable_retry_after_gives_up_instead_of_waiting(make_client, transport, clock):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 429, "slow down", {"retry-after": "86400"})
    res = make_client().fetch(f"{ORIGIN}/p")
    assert res.status == 429 and transport.count(f"{ORIGIN}/p") == 1
    assert max(clock.sleeps, default=0) < 60
    # and a 429 is never cached as if it were a real answer
    assert make_client().cache.get(__import__("menu_scraper.diskcache", fromlist=["x"]).cache_key("GET", f"{ORIGIN}/p")) is None


def test_gives_up_after_max_retries(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 500, "boom")
    res = make_client(max_retries=2).fetch(f"{ORIGIN}/p")
    assert res.status == 500 and transport.count(f"{ORIGIN}/p") == 3


def test_network_errors_retry_then_raise(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add_error(f"{ORIGIN}/p", TransportError("reset"))
    with pytest.raises(FetchError):
        make_client(max_retries=2).fetch(f"{ORIGIN}/p")
    assert transport.count(f"{ORIGIN}/p") == 3


# --------------------------------------------------------------------------- blocks are not retried
def test_403_is_blocked_not_retried_and_negatively_cached(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 403, (WEB / "access_denied_synthetic.html").read_text(), {"content-type": "text/html"})
    c = make_client()
    r1 = c.fetch(f"{ORIGIN}/p")
    r2 = c.fetch(f"{ORIGIN}/p")
    assert r1.blocked and "403" in r1.block_reason
    assert r2.from_cache and r2.blocked
    assert transport.count(f"{ORIGIN}/p") == 1
    with pytest.raises(Exception) as ei:
        r1.require_ok()
    assert type(ei.value).__name__ == "BlockedError"


def test_challenge_page_with_200_is_detected_as_blocked():
    body = (WEB / "challenge_synthetic.html").read_bytes()
    assert detect_block(200, {}, body)
    assert not detect_block(200, {}, b"<html><body>Big Mac $5.99</body></html>")


# --------------------------------------------------------------------------- cache
def test_cache_prevents_refetch_and_keeps_original_timestamp(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 200, "v1")
    c = make_client()
    a = c.fetch(f"{ORIGIN}/p")
    b = c.fetch(f"{ORIGIN}/p")
    assert not a.from_cache and b.from_cache and a.fetched_at == b.fetched_at
    assert a.sha256 == b.sha256 and transport.count(f"{ORIGIN}/p") == 1
    assert a.fetched_at.tzinfo is not None and a.fetched_at.utcoffset().total_seconds() == 0


def test_use_cache_false_and_params_in_key(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p?a=1", 200, "one")
    transport.add(f"{ORIGIN}/p?a=2", 200, "two")
    c = make_client()
    assert c.fetch(f"{ORIGIN}/p", params={"a": 1}).text() == "one"
    assert c.fetch(f"{ORIGIN}/p", params={"a": 2}).text() == "two"
    c.fetch(f"{ORIGIN}/p", params={"a": 1}, use_cache=False)
    assert transport.count(f"{ORIGIN}/p?a=1") == 2


def test_offline_mode_serves_cache_only_and_never_touches_network(make_client, transport, settings, clock):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 200, "cached")
    make_client().fetch(f"{ORIGIN}/p")
    n = len(transport.calls)
    off = PoliteClient(settings.__class__(**{**settings.__dict__, "offline": True}), transport=transport,
                       clock=clock.now, sleep=clock.sleep)
    assert off.fetch(f"{ORIGIN}/p").text() == "cached"
    with pytest.raises(OfflineCacheMiss):
        off.fetch(f"{ORIGIN}/other")
    assert len(transport.calls) == n


def test_max_age_forces_refresh(make_client, transport):
    allow_all_robots(transport, ORIGIN)
    transport.add(f"{ORIGIN}/p", 200, "v1")
    transport.add(f"{ORIGIN}/p", 200, "v2")
    c = make_client()
    c.fetch(f"{ORIGIN}/p")
    assert c.fetch(f"{ORIGIN}/p", max_age_s=-1).text() == "v2"


def test_unsupported_url_scheme_rejected(make_client):
    with pytest.raises(FetchError):
        make_client().fetch("ftp://x.example/a")
    with pytest.raises(FetchError):
        make_client().fetch("file:///etc/passwd")


def test_dry_run_robots_lookup_uses_cache_only(make_client, transport):
    c = make_client()
    assert c.robots_decision(f"{ORIGIN}/p", network=False) is None
    assert transport.calls == []
