"""Reusable building blocks adapters compose: store finders and price sources.

Store finders (``StoreFinder``)
    * :class:`StoreListFinder` -- a CSV of known stores (e.g. the fixed panel); no network.
    * :class:`OverpassStoreFinder` -- OpenStreetMap (ODbL) via the public Overpass API;
      a permitted, retailer-independent way to locate a chain's stores.
    * :class:`CsvFeed` -- also a finder (its rows carry store coordinates).

Price sources (``PriceSource``)
    * :class:`NoPriceSource` -- says plainly that no permitted price source is configured.
    * :class:`MenuFileSource` -- one saved menu file (JSON / HTML) a human captured
      through a normal browser session ("manual-assist").
    * :class:`CsvFeed` -- hand-entered or licensed price rows (the plug-in point for a
      licensed data feed: implement :class:`PriceSource` the same way).
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from ..geo import haversine_km, valid_latlon
from ..models import Channel, MenuItem, Status, Store, iso_utc, parse_iso_utc, utcnow
from ..polite import FetchResult, Fetcher
from .base import MenuFetch, PlannedRequest, StoreSearch
from .parsers import PARSER_VERSION, MenuParseError, parse_menu_document, parse_price, _opt_bool

log = logging.getLogger("menu_scraper.sources")


class StoreFinder(ABC):
    name = "abstract"

    @abstractmethod
    def find(self, lat: float, lon: float, radius_km: float, max_results: int) -> StoreSearch: ...

    def plan(self, lat: float, lon: float, radius_km: float, max_results: int) -> List[PlannedRequest]:
        return []


class PriceSource(ABC):
    name = "abstract"
    parser_version = PARSER_VERSION

    @abstractmethod
    def get_menu(self, store: Store, channel: Channel) -> MenuFetch: ...

    def plan(self, store_hint: str = "") -> List[PlannedRequest]:
        return []


# ---------------------------------------------------------------------------
# store finders
# ---------------------------------------------------------------------------
def _store_from_row(retailer: str, r: Dict[str, str]) -> Optional[Store]:
    if not valid_latlon(r.get("lat") or r.get("store_lat"), r.get("lon") or r.get("store_lon")):
        return None
    lat = float(r.get("lat") or r["store_lat"])
    lon = float(r.get("lon") or r["store_lon"])
    return Store(
        retailer=retailer,
        store_id=(r.get("store_id") or "").strip(),
        name=(r.get("name") or r.get("store_name") or "").strip(),
        address=(r.get("address") or r.get("store_address") or "").strip(),
        lat=lat, lon=lon,
        city=(r.get("city") or "").strip(), state=(r.get("state") or "").strip(),
        postal_code=(r.get("postal_code") or "").strip(),
    )


class StoreListFinder(StoreFinder):
    """CSV columns: store_id, lat, lon (required); name, address, city, state, postal_code."""

    name = "store_list_csv"

    def __init__(self, path: Path, retailer: str) -> None:
        self.path = Path(path)
        self.retailer = retailer

    def _load(self) -> Tuple[List[Store], bytes]:
        data = self.path.read_bytes()
        stores: List[Store] = []
        rd = csv.DictReader(data.decode("utf-8-sig").splitlines())
        for i, row in enumerate(rd, start=2):
            row = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
            s = _store_from_row(self.retailer, row)
            if s is None or not s.store_id:
                log.warning("%s line %d: skipped (missing store_id or invalid coordinates)", self.path, i)
                continue
            stores.append(s)
        return stores, data

    def find(self, lat: float, lon: float, radius_km: float, max_results: int) -> StoreSearch:
        stores, data = self._load()
        near = [s for s in stores if haversine_km(lat, lon, s.lat, s.lon) <= radius_km]
        near.sort(key=lambda s: haversine_km(lat, lon, s.lat, s.lon))
        mtime = datetime.fromtimestamp(self.path.stat().st_mtime, tz=timezone.utc)
        fetch = FetchResult.synthetic(self.path.resolve().as_uri(), data, mtime, "text/csv")
        status = Status.OK if near else Status.NO_STORE
        return StoreSearch(status, near[:max_results], [fetch],
                           "" if near else f"no store in {self.path.name} within {radius_km} km", self.name)


OVERPASS_URL = "https://overpass-api.de/api/interpreter"


class OverpassStoreFinder(StoreFinder):
    """Find a chain's restaurants in OpenStreetMap (data (c) OpenStreetMap contributors, ODbL).

    Select by Wikidata brand id (``brand:wikidata``; McDonald's is Q38076) or by
    a name regex.  Store ids look like ``osm:node/123``; OSM does not carry the
    retailer's own store number, so prices from another source must be joined on
    address/coordinates.
    """

    name = "osm_overpass"

    def __init__(self, fetcher: Fetcher, retailer: str, *, brand_wikidata: Optional[str] = None,
                 name_regex: Optional[str] = None, url: str = OVERPASS_URL) -> None:
        if not (brand_wikidata or name_regex):
            raise ValueError("need brand_wikidata or name_regex")
        if brand_wikidata and not re.fullmatch(r"Q\d+", brand_wikidata):
            raise ValueError(f"bad wikidata id {brand_wikidata!r}")
        if name_regex and re.search(r'["\\\n]', name_regex):
            raise ValueError("name_regex must not contain quotes, backslashes or newlines")
        self.fetcher, self.retailer, self.url = fetcher, retailer, url
        self.brand_wikidata, self.name_regex = brand_wikidata, name_regex

    def query(self, lat: float, lon: float, radius_km: float) -> str:
        sel = f'["brand:wikidata"="{self.brand_wikidata}"]' if self.brand_wikidata else f'["name"~"{self.name_regex}",i]'
        return (f'[out:json][timeout:25];nwr{sel}["amenity"~"^(fast_food|restaurant|cafe)$"]'
                f"(around:{int(radius_km * 1000)},{lat:.6f},{lon:.6f});out center tags;")

    def plan(self, lat, lon, radius_km, max_results):
        return [PlannedRequest(self.url, "store search (OpenStreetMap Overpass)", {"data": self.query(lat, lon, radius_km)})]

    def find(self, lat: float, lon: float, radius_km: float, max_results: int) -> StoreSearch:
        res = self.fetcher.fetch(self.url, params={"data": self.query(lat, lon, radius_km)}, purpose="store search")
        if res.blocked:
            return StoreSearch(Status.BLOCKED, [], [res], res.block_reason, self.name)
        if not res.ok:
            return StoreSearch(Status.FETCH_ERROR, [], [res], f"HTTP {res.status}", self.name)
        try:
            stores = parse_overpass(res.json(), self.retailer, res.final_url)
        except (ValueError, KeyError, TypeError) as e:
            return StoreSearch(Status.PARSE_ERROR, [], [res], f"overpass parse error: {e}", self.name)
        stores.sort(key=lambda s: haversine_km(lat, lon, s.lat, s.lon))
        if not stores:
            return StoreSearch(Status.NO_STORE, [], [res], "no matching OSM features in radius", self.name)
        return StoreSearch(Status.OK, stores[:max_results], [res], "", self.name)


def parse_overpass(data: dict, retailer: str, source_url: str = "") -> List[Store]:
    out: List[Store] = []
    for el in data["elements"]:
        tags = el.get("tags") or {}
        pt = el if "lat" in el else (el.get("center") or {})
        if not valid_latlon(pt.get("lat"), pt.get("lon")):
            continue
        street = " ".join(x for x in (tags.get("addr:housenumber"), tags.get("addr:street")) if x)
        addr = ", ".join(x for x in (street, tags.get("addr:city"), tags.get("addr:state"), tags.get("addr:postcode")) if x)
        out.append(Store(
            retailer=retailer, store_id=f"osm:{el['type']}/{el['id']}",
            name=tags.get("name") or tags.get("brand") or "", address=addr,
            lat=float(pt["lat"]), lon=float(pt["lon"]),
            city=tags.get("addr:city", ""), state=tags.get("addr:state", ""), postal_code=tags.get("addr:postcode", ""),
            services=["drive_through"] if tags.get("drive_through") == "yes" else [],
            source_url=source_url, extra={"osm_tags": tags},
        ))
    return out


# ---------------------------------------------------------------------------
# price sources
# ---------------------------------------------------------------------------
class NoPriceSource(PriceSource):
    """Honest default: nothing permitted is configured, so say so (and why)."""

    name = "none"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def get_menu(self, store: Store, channel: Channel) -> MenuFetch:
        return MenuFetch(status=Status.NO_PRICE_SOURCE, channel=channel, detail=self.reason, price_source=self.name)


class MenuFileSource(PriceSource):
    """A saved menu document for ONE store, captured by a human in a normal browser
    session (Save Page As / copy of what the page displayed), or exported by a licensed feed."""

    def __init__(self, path: Path, *, label: str = "manual_capture", captured_at: Optional[datetime] = None,
                 channel: Optional[Channel] = None, tax_inclusive: Optional[bool] = None,
                 delivery_markup: Optional[bool] = None) -> None:
        self.path = Path(path)
        self.name = label
        self.captured_at = captured_at
        self.channel = channel
        self.tax_inclusive = tax_inclusive
        self.delivery_markup = delivery_markup

    def get_menu(self, store: Store, channel: Channel) -> MenuFetch:
        data = self.path.read_bytes()
        url = self.path.resolve().as_uri()
        text = data.decode("utf-8", errors="replace")
        try:
            pm = parse_menu_document(text, content_type_hint="json" if self.path.suffix == ".json" else "")
        except MenuParseError as e:
            fetch = FetchResult.synthetic(url, data, utcnow(), "")
            return MenuFetch(Status.PARSE_ERROR, fetches=[fetch], source_url=url, price_source=self.name,
                             detail=f"{self.path.name}: {e}", parser_version=PARSER_VERSION)
        notes = list(pm.notes)
        cap = pm.captured_at or self.captured_at
        if cap is None:
            cap = datetime.fromtimestamp(self.path.stat().st_mtime, tz=timezone.utc)
            notes.append("captured_at taken from file modification time (give --captured-at for accuracy)")
        ctype = "application/json" if text.lstrip().startswith(("{", "[")) else "text/html"
        fetch = FetchResult.synthetic(url, data, cap, ctype)
        out = MenuFetch(
            status=Status.OK, items=pm.items, channel=pm.channel or self.channel or channel,
            tax_inclusive=pm.tax_inclusive if pm.tax_inclusive is not None else self.tax_inclusive,
            delivery_markup=pm.delivery_markup if pm.delivery_markup is not None else self.delivery_markup,
            fetches=[fetch], source_url=url, captured_at=cap, price_source=self.name,
            parser_version=PARSER_VERSION + ("-heuristic" if pm.heuristic else ""), notes=notes,
        )
        if pm.store_id and pm.store_id != store.store_id:
            out.status = Status.PARSE_ERROR
            out.detail = f"menu file is for store {pm.store_id!r} but the selected store is {store.store_id!r}"
        elif not any(i.price is not None for i in pm.items):
            out.status = Status.PARSE_ERROR
            out.detail = f"no priced items found in {self.path.name}"
        out.notes.append("heuristic_parse" if pm.heuristic else "")
        out.notes = [n for n in out.notes if n]
        return out


# ---------------------------------------------------------------------------
# CSV feed: hand-entered or licensed data (store finder + price source)
# ---------------------------------------------------------------------------
FEED_REQUIRED = ("store_id", "item_name", "price", "captured_at_utc")
FEED_COLUMNS = (
    "store_id", "store_name", "store_address", "store_lat", "store_lon", "item_name", "price", "currency",
    "channel", "tax_inclusive", "includes_delivery_markup", "captured_at_utc", "source_url", "evidence_file",
    "notes", "query_id", "query_city", "query_lat", "query_lon",
)


@dataclass
class FeedRecord:
    store_id: str
    item_name: str
    price: Optional[Decimal]
    captured_at: datetime
    store_name: str = ""
    store_address: str = ""
    store_lat: Optional[float] = None
    store_lon: Optional[float] = None
    currency: str = "USD"
    channel: Channel = Channel.UNSPECIFIED
    tax_inclusive: Optional[bool] = None
    delivery_markup: Optional[bool] = None
    source_url: str = ""
    evidence_file: str = ""
    notes: str = ""
    query_id: str = ""
    query_city: str = ""
    query_lat: Optional[float] = None
    query_lon: Optional[float] = None
    line: int = 0

    def canonical(self) -> dict:
        return {
            "store_id": self.store_id, "item_name": self.item_name,
            "price": None if self.price is None else str(self.price), "currency": self.currency,
            "channel": self.channel.value, "tax_inclusive": self.tax_inclusive,
            "delivery_markup": self.delivery_markup, "captured_at": iso_utc(self.captured_at),
            "source_url": self.source_url, "notes": self.notes,
        }


class FeedError(ValueError):
    pass


def read_feed(path: Path) -> Tuple[List[FeedRecord], bytes]:
    data = Path(path).read_bytes()
    rd = csv.DictReader(data.decode("utf-8-sig").splitlines())
    cols = {(c or "").strip().lower() for c in (rd.fieldnames or [])}
    missing = [c for c in FEED_REQUIRED if c not in cols]
    if missing:
        raise FeedError(f"{path}: missing required column(s) {missing}; expected columns: {', '.join(FEED_COLUMNS)}")
    recs: List[FeedRecord] = []
    for i, raw in enumerate(rd, start=2):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not any(r.values()):
            continue
        try:
            cap = parse_iso_utc(r["captured_at_utc"])
            ch = Channel(r["channel"].lower()) if r.get("channel") else Channel.UNSPECIFIED
        except ValueError as e:
            raise FeedError(f"{path} line {i}: {e}") from e
        price = parse_price(r["price"]) if r["price"] else None
        if r["price"] and price is None:
            raise FeedError(f"{path} line {i}: cannot parse price {r['price']!r}")

        def fl(k: str) -> Optional[float]:
            return float(r[k]) if r.get(k) else None

        try:
            rec = FeedRecord(
                store_id=r["store_id"], item_name=r["item_name"], price=price, captured_at=cap,
                store_name=r.get("store_name", ""), store_address=r.get("store_address", ""),
                store_lat=fl("store_lat"), store_lon=fl("store_lon"), currency=r.get("currency") or "USD",
                channel=ch, tax_inclusive=_opt_bool(r.get("tax_inclusive")),
                delivery_markup=_opt_bool(r.get("includes_delivery_markup")),
                source_url=r.get("source_url", ""), evidence_file=r.get("evidence_file", ""), notes=r.get("notes", ""),
                query_id=r.get("query_id", ""), query_city=r.get("query_city", ""),
                query_lat=fl("query_lat"), query_lon=fl("query_lon"), line=i,
            )
        except ValueError as e:
            raise FeedError(f"{path} line {i}: {e}") from e
        if not rec.store_id or not rec.item_name:
            raise FeedError(f"{path} line {i}: store_id and item_name are required")
        recs.append(rec)
    return recs, data


class CsvFeed(StoreFinder, PriceSource):
    """Prices a human entered (from a normal browser/app session) or a licensed vendor delivered.

    One row per (store, item, capture time).  ``get_menu`` returns, per item, the
    latest row at or before ``as_of`` (default: latest overall) so re-running is idempotent.
    """

    def __init__(self, path: Path, retailer: str, *, label: str = "manual_capture", as_of: Optional[datetime] = None) -> None:
        self.path = Path(path)
        self.retailer = retailer
        self.name = label
        self.as_of = as_of
        self._records, self._file_bytes = read_feed(self.path)

    @property
    def records(self) -> List[FeedRecord]:
        return self._records

    def stores(self) -> Dict[str, Store]:
        out: Dict[str, Store] = {}
        for r in sorted(self._records, key=lambda r: r.captured_at):
            if r.store_lat is None or r.store_lon is None or not valid_latlon(r.store_lat, r.store_lon):
                continue
            out[r.store_id] = Store(
                retailer=self.retailer, store_id=r.store_id, name=r.store_name or out.get(r.store_id, Store("", "", "", "", 0, 0)).name,
                address=r.store_address, lat=r.store_lat, lon=r.store_lon,
            )
        return out

    # StoreFinder
    def find(self, lat: float, lon: float, radius_km: float, max_results: int) -> StoreSearch:
        stores = list(self.stores().values())
        near = sorted((s for s in stores if haversine_km(lat, lon, s.lat, s.lon) <= radius_km),
                      key=lambda s: haversine_km(lat, lon, s.lat, s.lon))
        mtime = datetime.fromtimestamp(self.path.stat().st_mtime, tz=timezone.utc)
        fetch = FetchResult.synthetic(self.path.resolve().as_uri(), self._file_bytes, mtime, "text/csv")
        if not near:
            return StoreSearch(Status.NO_STORE, [], [fetch], f"no store in feed within {radius_km} km", self.name)
        return StoreSearch(Status.OK, near[:max_results], [fetch], "", self.name)

    def _evidence_for(self, rows: Sequence[FeedRecord]) -> Optional[FetchResult]:
        """Archive-ready evidence file named in the CSV (path relative to the CSV), if any."""
        for r in sorted(rows, key=lambda r: r.captured_at, reverse=True):
            if r.evidence_file:
                p = (self.path.parent / r.evidence_file).resolve()
                try:
                    data = p.read_bytes()
                except OSError as e:
                    raise FeedError(f"{self.path} line {r.line}: evidence_file {r.evidence_file!r} unreadable: {e}") from e
                ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".pdf": "application/pdf",
                         ".html": "text/html", ".htm": "text/html", ".json": "application/json"}.get(p.suffix.lower(), "")
                return FetchResult.synthetic(p.as_uri(), data, r.captured_at, ctype)
        return None

    def _menu_from_rows(self, rows: Sequence[FeedRecord], label: str, store_id: str, source_url: str, file_sha: str) -> MenuFetch:
        cap = max(r.captured_at for r in rows)
        # The extract must depend only on the rows used (not on unrelated rows elsewhere in the
        # file), otherwise appending new rows would change old observations' raw hash and
        # break idempotent re-imports.  The whole file is archived separately by `import-csv`.
        body = json.dumps({"store_id": store_id, "rows": [r.canonical() for r in rows]},
                          sort_keys=True).encode("utf-8")
        fetch = FetchResult.synthetic(source_url, body, cap, "application/json")
        chans = {r.channel for r in rows}
        taxes = {r.tax_inclusive for r in rows}
        marks = {r.delivery_markup for r in rows}
        return MenuFetch(
            status=Status.OK,
            items=[MenuItem(name=r.item_name, price=r.price, currency=r.currency) for r in rows],
            channel=next(iter(chans)) if len(chans) == 1 else Channel.UNSPECIFIED,
            tax_inclusive=next(iter(taxes)) if len(taxes) == 1 else None,
            delivery_markup=next(iter(marks)) if len(marks) == 1 else None,
            fetches=[fetch], source_url=source_url, captured_at=cap, price_source=label,
            parser_version=PARSER_VERSION + "-csvfeed", evidence=self._evidence_for(rows),
        )

    # PriceSource
    def get_menu(self, store: Store, channel: Channel) -> MenuFetch:
        rows = [r for r in self._records if r.store_id == store.store_id]
        if self.as_of is not None:
            rows = [r for r in rows if r.captured_at <= self.as_of]
        if channel is not Channel.UNSPECIFIED:
            rows = [r for r in rows if r.channel in (channel, Channel.UNSPECIFIED)]
        if not rows:
            return MenuFetch(Status.NO_PRICE_SOURCE, channel=channel, price_source=self.name,
                             detail=f"no rows for store {store.store_id!r} in {self.path.name}")
        latest: Dict[Tuple[str, str], FeedRecord] = {}
        for r in sorted(rows, key=lambda r: r.captured_at):
            latest[(r.item_name, r.channel.value)] = r
        sha = hashlib.sha256(self._file_bytes).hexdigest()
        return self._menu_from_rows(list(latest.values()), self.name, store.store_id, self.path.resolve().as_uri(), sha)

    def menus(self) -> Iterator[Tuple[Store, MenuFetch, FeedRecord]]:
        """One (store, menu) per distinct (store, capture time, channel) -- for bulk import."""
        groups: Dict[Tuple[str, str, str], List[FeedRecord]] = {}
        for r in self._records:
            groups.setdefault((r.store_id, iso_utc(r.captured_at), r.channel.value), []).append(r)
        sha = hashlib.sha256(self._file_bytes).hexdigest()
        known = self.stores()
        for (sid, _, _), rows in sorted(groups.items()):
            first = rows[0]
            store = known.get(sid) or Store(
                retailer=self.retailer, store_id=sid, name=first.store_name, address=first.store_address,
                lat=first.store_lat if first.store_lat is not None else float("nan"),
                lon=first.store_lon if first.store_lon is not None else float("nan"),
            )
            yield store, self._menu_from_rows(rows, self.name, sid, self.path.resolve().as_uri(), sha), first
