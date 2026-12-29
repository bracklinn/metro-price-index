"""Core records: Store, MenuItem, PriceObservation and their enums."""

from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    """ISO-8601 in UTC with a trailing Z and second precision."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(s: str) -> datetime:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Channel(str, enum.Enum):
    """How the customer would buy; prices differ by channel."""

    IN_STORE = "in_store"  # in-restaurant / drive-thru menu board prices
    PICKUP = "pickup"  # first-party online/app order for pickup
    DELIVERY_FIRST_PARTY = "delivery_first_party"  # retailer's own delivery
    DELIVERY_THIRD_PARTY = "delivery_third_party"  # DoorDash/Uber Eats/...
    UNSPECIFIED = "unspecified"

    @property
    def is_delivery(self) -> bool:
        return self in (Channel.DELIVERY_FIRST_PARTY, Channel.DELIVERY_THIRD_PARTY)


class Status(str, enum.Enum):
    OK = "ok"
    ITEM_UNAVAILABLE = "item_unavailable"  # store reachable, item not on menu / only near-misses
    STORE_CLOSED = "store_closed"
    BLOCKED = "blocked"  # 401/403/CAPTCHA/bot challenge; we do NOT work around it
    PARSE_ERROR = "parse_error"
    AMBIGUOUS = "ambiguous"  # several different prices matched the item
    NO_STORE = "no_store"  # no store within range / locator returned nothing
    NO_PRICE_SOURCE = "no_price_source"  # store known, but no permitted source of prices
    ROBOTS_DISALLOWED = "robots_disallowed"
    FETCH_ERROR = "fetch_error"  # network / HTTP error after retries


class Flag:
    """Data-quality flags stored (comma separated) with each observation."""

    PRICE_OUT_OF_BOUNDS = "price_out_of_bounds"  # outside hard sanity bounds
    PRICE_UNUSUAL = "price_unusual"  # outside soft bounds
    BIG_CHANGE = "big_change_vs_prior"
    STALE_CACHE = "stale_cache"
    DELIVERY_MARKUP = "delivery_markup"
    THIRD_PARTY_CHANNEL = "third_party_channel"
    TAX_UNKNOWN = "tax_basis_unknown"
    STORE_FAR = "store_far"
    NEAR_TIE = "nearest_store_near_tie"
    RETAILER_ORDER_DISAGREES = "retailer_order_disagrees"
    DISTANCE_MISMATCH = "distance_mismatch"
    HEURISTIC_PARSE = "heuristic_parse"
    MANUAL_SOURCE = "manual_source"
    MULTIPLE_MATCHES = "multiple_matches_same_price"
    REJECTED_NEAR_MATCH = "rejected_near_match"

    #: flags that make an observation unusable for index construction by default
    EXCLUDING = frozenset(
        {PRICE_OUT_OF_BOUNDS, THIRD_PARTY_CHANNEL, DELIVERY_MARKUP, STALE_CACHE, STORE_FAR}
    )


@dataclass
class Store:
    retailer: str
    store_id: str
    name: str
    address: str
    lat: float
    lon: float
    city: str = ""
    state: str = ""
    postal_code: str = ""
    #: straight-line distance from the query point, computed by the framework
    distance_km: Optional[float] = None
    #: distance as reported by the retailer's locator (if any); used to cross-check
    reported_distance_km: Optional[float] = None
    is_open: Optional[bool] = None
    services: List[str] = field(default_factory=list)
    source_url: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MenuItem:
    """One priced entry as listed on a menu (before canonical matching)."""

    name: str
    price: Optional[Decimal]
    currency: str = "USD"
    category: str = ""
    available: bool = True
    description: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PriceObservation:
    retailer: str
    store_id: str
    query_lat: float
    query_lon: float
    item_id: str  # canonical id, e.g. "big_mac"
    item_name_listed: str  # as listed on the source ("" if never found)
    price: Optional[Decimal]
    currency: str
    channel: Channel
    tax_inclusive: Optional[bool]  # None = unknown
    includes_delivery_markup: Optional[bool]  # None = unknown
    observed_at: datetime  # UTC time the source response was actually obtained
    source_url: str
    raw_ref: str  # sha256 of the archived raw response ("" if none)
    adapter: str
    adapter_version: str
    parser_version: str
    status: Status
    status_detail: str = ""
    price_scope: str = "sandwich"  # what the price refers to: sandwich | meal | ...
    price_source: str = ""  # e.g. "live_public_page", "manual_capture", "licensed_feed"
    store_name: str = ""
    store_address: str = ""
    store_lat: Optional[float] = None
    store_lon: Optional[float] = None
    distance_km: Optional[float] = None
    query_id: str = ""
    query_city: str = ""
    run_id: str = ""
    from_cache: bool = False
    cache_age_s: Optional[float] = None
    flags: List[str] = field(default_factory=list)
    #: sha256 of a human-supplied evidence file (screenshot / saved page) archived with the data
    evidence_ref: str = ""

    def obs_key(self) -> str:
        """Idempotency key.

        Re-parsing the same underlying response (same raw bytes, same fetch time)
        for the same query yields the same key; a genuinely new fetch (new
        ``observed_at``) is a new observation even if the price is unchanged.
        """
        parts = [
            self.retailer,
            self.store_id,
            self.item_id,
            self.price_scope,
            self.channel.value,
            self.status.value,
            f"{self.query_lat:.6f}",
            f"{self.query_lon:.6f}",
            self.query_id,
            iso_utc(self.observed_at),
            self.raw_ref,
            "" if self.price is None else str(self.price),
        ]
        return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()

    @property
    def usable(self) -> bool:
        return self.is_usable()

    def is_usable(self, include_delivery: bool = False) -> bool:
        if self.status is not Status.OK or self.price is None:
            return False
        bad = set(Flag.EXCLUDING)
        if include_delivery:
            bad -= {Flag.THIRD_PARTY_CHANNEL, Flag.DELIVERY_MARKUP}
        return not (set(self.flags) & bad)

    def to_row(self) -> Dict[str, Any]:
        return {
            "obs_key": self.obs_key(),
            "run_id": self.run_id,
            "retailer": self.retailer,
            "store_id": self.store_id,
            "store_name": self.store_name,
            "store_address": self.store_address,
            "store_lat": self.store_lat,
            "store_lon": self.store_lon,
            "distance_km": self.distance_km,
            "query_id": self.query_id,
            "query_city": self.query_city,
            "query_lat": self.query_lat,
            "query_lon": self.query_lon,
            "item_id": self.item_id,
            "item_name_listed": self.item_name_listed,
            "price_scope": self.price_scope,
            "price": None if self.price is None else float(self.price),
            "currency": self.currency,
            "channel": self.channel.value,
            "tax_inclusive": _bool_to_int(self.tax_inclusive),
            "includes_delivery_markup": _bool_to_int(self.includes_delivery_markup),
            "observed_at_utc": iso_utc(self.observed_at),
            "source_url": self.source_url,
            "raw_sha256": self.raw_ref,
            "evidence_sha256": self.evidence_ref,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "parser_version": self.parser_version,
            "price_source": self.price_source,
            "status": self.status.value,
            "status_detail": self.status_detail,
            "from_cache": int(self.from_cache),
            "cache_age_s": self.cache_age_s,
            "flags": ",".join(self.flags),
        }


def _bool_to_int(v: Optional[bool]) -> Optional[int]:
    return None if v is None else int(bool(v))


def dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False)
