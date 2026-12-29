"""robots.txt parsing (RFC 9309 semantics) and decisions.

Why not ``urllib.robotparser``?  It does not implement ``*`` / ``$`` wildcards in
paths, so a rule such as ``Disallow: /*?store=`` would be silently ignored,
i.e. it fails *open*.  We want to fail closed, so we parse it ourselves:

* group selection by (case-insensitive, exact) product token, falling back to ``*``
* longest matching pattern wins; on a tie ``Allow`` wins
* ``*`` matches any run of characters, trailing ``$`` anchors the end
* an empty ``Disallow:`` allows everything
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

MAX_ROBOTS_BYTES = 512 * 1024  # RFC 9309: parse at least 500 KiB


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    reason: str  # human readable explanation, used verbatim in refusals
    matched_rule: Optional[str] = None


@dataclass
class _Group:
    agents: List[str] = field(default_factory=list)
    rules: List[Tuple[bool, str]] = field(default_factory=list)  # (allow?, pattern)
    crawl_delay: Optional[float] = None


def _norm(s: str) -> str:
    """Normalise percent-encoding so '%7Efoo' and '~foo' compare equal."""
    return quote(unquote(s), safe="/*$?&=:@!+,;~-._")


def _compile(pattern: str) -> "re.Pattern[str]":
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    body = ".*".join(re.escape(p) for p in pattern.split("*"))
    return re.compile("^" + body + ("$" if anchored else ""))


class RobotsRules:
    def __init__(
        self,
        groups: Optional[List[_Group]] = None,
        sitemaps: Optional[List[str]] = None,
        *,
        allow_all: bool = False,
        disallow_all: bool = False,
        note: str = "",
        product_token: str = "*",
    ) -> None:
        self.groups = groups or []
        self.sitemaps = sitemaps or []
        self.allow_all = allow_all
        self.disallow_all = disallow_all
        self.note = note
        self.product_token = product_token.lower()
        self._selected = self._select_group()

    # -- construction ------------------------------------------------------
    @classmethod
    def parse(cls, text: str, product_token: str) -> "RobotsRules":
        text = text[:MAX_ROBOTS_BYTES].lstrip("﻿")
        groups: List[_Group] = []
        sitemaps: List[str] = []
        current: Optional[_Group] = None
        in_rules = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                if current is None or in_rules:
                    current = _Group()
                    groups.append(current)
                    in_rules = False
                current.agents.append(value.lower())
            elif key in ("allow", "disallow"):
                if current is None:
                    continue
                in_rules = True
                if value:  # empty Disallow == allow all; empty Allow == no-op
                    current.rules.append((key == "allow", _norm(value)))
            elif key == "crawl-delay":
                if current is None:
                    continue
                in_rules = True
                try:
                    current.crawl_delay = max(0.0, float(value))
                except ValueError:
                    pass
            elif key == "sitemap":
                sitemaps.append(value)
        return cls(groups, sitemaps, product_token=product_token)

    @classmethod
    def allow_everything(cls, note: str) -> "RobotsRules":
        return cls(allow_all=True, note=note)

    @classmethod
    def disallow_everything(cls, note: str) -> "RobotsRules":
        return cls(disallow_all=True, note=note)

    # -- queries -----------------------------------------------------------
    def _select_group(self) -> List[_Group]:
        specific = [g for g in self.groups if self.product_token in g.agents]
        if specific:
            return specific
        return [g for g in self.groups if "*" in g.agents]

    @property
    def crawl_delay(self) -> Optional[float]:
        delays = [g.crawl_delay for g in self._selected if g.crawl_delay is not None]
        return max(delays) if delays else None

    def decide(self, url_or_path: str) -> RobotsDecision:
        if self.disallow_all:
            return RobotsDecision(False, f"robots.txt treated as disallow-all ({self.note})")
        if self.allow_all:
            return RobotsDecision(True, f"robots.txt treated as allow-all ({self.note})")
        if "://" in url_or_path:
            parts = urlsplit(url_or_path)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
        else:
            path = url_or_path or "/"
        path = _norm(path)
        best_len = -1
        best: Optional[Tuple[bool, str]] = None
        for group in self._selected:
            for allow, pattern in group.rules:
                if _compile(pattern).match(path):
                    plen = len(pattern)
                    if plen > best_len or (plen == best_len and allow and not (best and best[0])):
                        best_len, best = plen, (allow, pattern)
        if best is None:
            return RobotsDecision(True, "no matching robots.txt rule (allowed by default)")
        verdict = "Allow" if best[0] else "Disallow"
        return RobotsDecision(best[0], f"robots.txt rule '{verdict}: {best[1]}' matches {path}", f"{verdict}: {best[1]}")


def looks_like_robots(text: str, content_type: str = "") -> bool:
    """Guard against bot-challenge / SPA HTML served in place of robots.txt."""
    head = text.lstrip()[:2000].lower()
    if "html" in content_type.lower() or head.startswith("<"):
        return False
    return True
