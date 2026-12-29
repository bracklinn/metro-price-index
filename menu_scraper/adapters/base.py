"""The adapter interface every retailer implements.

A retailer adapter answers exactly two questions:

1. ``find_stores``: which stores are near (lat, lon)?
2. ``fetch_menu``: what does that store's menu say, on which channel, with what
   tax / delivery-markup basis?

Everything else (picking the nearest store and verifying it, matching listed
names to canonical items, sanity checks, storage) is shared framework code in
:mod:`menu_scraper.runner`.  Adapters never talk to the network directly; they
use the :class:`~menu_scraper.polite.Fetcher` they are given, which enforces
robots.txt, rate limits, caching and back-off.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, List, Optional, Tuple

from ..config import Settings
from ..models import Channel, MenuItem, Status, Store
from ..polite import FetchResult, Fetcher


@dataclass(frozen=True)
class ConductInfo:
    """What we know (and have verified) about automated access for a retailer."""

    robots_url: str
    terms_url: str
    #: plain-language summary of what the terms say about automated access
    terms_summary: str
    #: True only if a human/agent actually read the terms and checked this summary
    terms_verified: bool = False
    #: Live (network) runs need an explicit opt-in flag when this is False.
    live_default_enabled: bool = False
    notes: str = ""


@dataclass
class PlannedRequest:
    """One request an adapter *would* make; used by dry-run."""

    url: str
    purpose: str
    params: dict = field(default_factory=dict)
    needs_network: bool = True


@dataclass
class StoreSearch:
    status: Status
    stores: List[Store] = field(default_factory=list)
    fetches: List[FetchResult] = field(default_factory=list)
    detail: str = ""
    source: str = ""  # which finder produced this ("mcd_public_locator", "osm_overpass", ...)


@dataclass
class MenuFetch:
    status: Status
    items: List[MenuItem] = field(default_factory=list)
    channel: Channel = Channel.UNSPECIFIED
    #: None = unknown.  Menu prices are normally pre-tax, but say so explicitly.
    tax_inclusive: Optional[bool] = None
    #: None = unknown; True for third-party delivery apps etc.
    delivery_markup: Optional[bool] = None
    fetches: List[FetchResult] = field(default_factory=list)
    source_url: str = ""
    captured_at: Optional[datetime] = None  # when the prices were obtained (UTC)
    price_source: str = ""  # "live_public_page" | "manual_capture" | "licensed_feed" | ...
    parser_version: str = ""
    detail: str = ""
    notes: List[str] = field(default_factory=list)
    #: human-supplied evidence (screenshot, saved page) to archive and link to the observation
    evidence: Optional[FetchResult] = None


class RetailerAdapter(ABC):
    """Base class.  Subclass, set the class attributes, implement two methods."""

    name: ClassVar[str] = ""  # registry key, e.g. "mcdonalds"
    display_name: ClassVar[str] = ""
    version: ClassVar[str] = "0"  # bump when behaviour changes (stored with each observation)
    parser_version: ClassVar[str] = "0"  # bump when any parser changes
    conduct: ClassVar[ConductInfo]
    channels: ClassVar[Tuple[Channel, ...]] = (Channel.UNSPECIFIED,)
    default_channel: ClassVar[Channel] = Channel.UNSPECIFIED
    currency: ClassVar[str] = "USD"

    def __init__(self, fetcher: Optional[Fetcher] = None, settings: Optional[Settings] = None, **options) -> None:
        self.fetcher = fetcher
        self.settings = settings or (fetcher.settings if fetcher is not None else Settings())
        self.options = options

    # -- the two things an adapter must do ----------------------------------
    @abstractmethod
    def find_stores(self, lat: float, lon: float, *, radius_km: float = 16.0, max_results: int = 10) -> StoreSearch:
        """Candidate stores near (lat, lon).  Order as the retailer returns it;
        the framework recomputes distances and verifies the nearest."""

    @abstractmethod
    def fetch_menu(self, store: Store, channel: Optional[Channel] = None) -> MenuFetch:
        """Menu / prices for one store.  Return a MenuFetch with a status instead
        of raising for expected conditions (closed, blocked, no price source)."""

    # -- optional ------------------------------------------------------------
    def plan(self, lat: float, lon: float, *, radius_km: float = 16.0, max_results: int = 10) -> List[PlannedRequest]:
        """Requests this adapter would make for a point (dry-run output)."""
        return []

    def describe(self) -> dict:
        c = self.conduct
        return {
            "name": self.name,
            "display_name": self.display_name or self.name,
            "version": self.version,
            "parser_version": self.parser_version,
            "channels": [ch.value for ch in self.channels],
            "robots_url": c.robots_url,
            "terms_url": c.terms_url,
            "terms_summary": c.terms_summary,
            "terms_verified": c.terms_verified,
            "live_default_enabled": c.live_default_enabled,
            "notes": c.notes,
        }

    def require_fetcher(self) -> Fetcher:
        if self.fetcher is None:
            raise RuntimeError(
                f"adapter {self.name!r} was built without a fetcher; live/cached fetching is unavailable "
                f"(use a saved-file source or pass a PoliteClient)"
            )
        return self.fetcher
