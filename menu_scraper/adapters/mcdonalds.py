"""McDonald's (US) adapter.

READ THIS FIRST -- what is and is not verified (see docs/mcdonalds.md):

* The development sandbox could not reach www.mcdonalds.com at all (its egress
  proxy refused the tunnel with HTTP 403 before any McDonald's server was
  contacted).  Therefore robots.txt, the Terms of Use, the store locator and the
  public menu pages were NOT inspected.  Every statement about them below is a
  recollection or an assumption, and is labelled UNVERIFIED.
* The locator response parser was written against a *synthetic* fixture shaped
  like the public locator's JSON as recalled; it has never seen a real response.
* There is deliberately NO scraper for per-store prices from McDonald's ordering
  web/app flow: that flow is location-bound, token-authenticated and served by a
  private API, which this project must not reverse-engineer or work around.

What the adapter can do on its own:
  find stores   -> saved locator JSON (offline) / a CSV of known stores /
                   OpenStreetMap Overpass (public data) / the public locator
                   endpoint (live, UNVERIFIED, only if robots.txt allows it)
  get prices    -> only from a permitted source: a menu file or CSV rows a human
                   captured in a normal browser/app session, or a licensed feed.
  otherwise     -> records status ``no_price_source`` (the store is still
                   identified, so the fixed panel of stores can be built).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from ..geo import valid_latlon
from ..models import Channel, Status, Store
from ..polite import FetchResult, Fetcher
from . import register
from .base import ConductInfo, MenuFetch, PlannedRequest, RetailerAdapter, StoreSearch
from .sources import (CsvFeed, MenuFileSource, NoPriceSource, OverpassStoreFinder, PriceSource, StoreFinder,
                      StoreListFinder)

log = logging.getLogger("menu_scraper.mcdonalds")

RETAILER = "mcdonalds"
ROBOTS_URL = "https://www.mcdonalds.com/robots.txt"
TERMS_URL = "https://www.mcdonalds.com/us/en-us/terms-and-conditions.html"  # UNVERIFIED path
LOCATOR_PAGE = "https://www.mcdonalds.com/us/en-us/restaurant-locator.html"  # UNVERIFIED path
#: UNVERIFIED: endpoint the public locator page is believed to call (JSON, no login).
LOCATOR_API = "https://www.mcdonalds.com/googleappsv2/geolocation"
MCD_WIKIDATA = "Q38076"

PARSER_VERSION = "mcd-locator-0.1-synthetic"

NO_PRICE_REASON = (
    "no permitted automated price source is configured for McDonald's. Per-store prices appear only in the "
    "location-bound ordering flow (private, token-authenticated API) which this framework does not use. "
    "Supply prices a human captured in a normal browser/app session (--menu-file or --feed) or a licensed feed."
)


def _txt(v: Any) -> str:
    return "" if v is None else str(v).strip()


def parse_locator_json(data: Any, source_url: str = "") -> List[Store]:
    """Parse the public locator's JSON (GeoJSON-like ``features``) into Stores.

    Also accepts the framework's own simple shape ``{"stores": [{"store_id", "name",
    "address", "lat", "lon", ...}]}`` so a human can hand-build a store file.
    Unusable entries are skipped (the caller reports parse_error if *all* are).
    """
    out: List[Store] = []
    if not isinstance(data, dict):
        raise ValueError("locator JSON is not an object")
    if isinstance(data.get("stores"), list):
        for r in data["stores"]:
            if valid_latlon(r.get("lat"), r.get("lon")) and r.get("store_id"):
                out.append(Store(
                    retailer=RETAILER, store_id=str(r["store_id"]), name=_txt(r.get("name")) or "McDonald's",
                    address=_txt(r.get("address")), lat=float(r["lat"]), lon=float(r["lon"]),
                    city=_txt(r.get("city")), state=_txt(r.get("state")), postal_code=_txt(r.get("postal_code")),
                    source_url=source_url,
                ))
        return out
    feats = data.get("features")
    if not isinstance(feats, list):
        raise ValueError("locator JSON has neither 'features' nor 'stores'")
    for f in feats:
        props = f.get("properties") or {}
        coords = (f.get("geometry") or {}).get("coordinates") or []
        lon = coords[0] if len(coords) >= 2 else props.get("longitude")
        lat = coords[1] if len(coords) >= 2 else props.get("latitude")
        if not valid_latlon(lat, lon):
            log.warning("locator feature skipped: bad coordinates %r,%r", lat, lon)
            continue
        sid = ""
        idents = ((props.get("identifiers") or {}).get("storeIdentifier")) or []
        for want in ("NatlStrNumber", "SiteIdType"):
            for ident in idents:
                if ident.get("identifierType") == want and ident.get("identifierValue"):
                    sid = _txt(ident["identifierValue"])
                    break
            if sid:
                break
        if not sid:
            sid = _txt(props.get("id") or props.get("storeNumber"))
        extra: dict = {}
        if not sid:
            sid = f"geo:{float(lat):.5f},{float(lon):.5f}"
            extra["synthetic_id"] = True
        status_text = _txt(props.get("openStatusText")).lower()
        is_open = False if "closed" in status_text else (True if status_text.startswith("open") else None)
        addr = ", ".join(x for x in (_txt(props.get("addressLine1")), _txt(props.get("addressLine3")),
                                     _txt(props.get("subDivision")), _txt(props.get("postcode"))) if x)
        rep_km = props.get("distanceKm")
        if rep_km is None and props.get("distanceMiles") is not None:
            try:
                rep_km = float(props["distanceMiles"]) * 1.609344
            except (TypeError, ValueError):
                rep_km = None
        out.append(Store(
            retailer=RETAILER, store_id=sid, name=_txt(props.get("name")) or "McDonald's",
            address=addr or _txt(props.get("customAddress")), lat=float(lat), lon=float(lon),
            city=_txt(props.get("addressLine3")), state=_txt(props.get("subDivision")),
            postal_code=_txt(props.get("postcode")),
            reported_distance_km=float(rep_km) if rep_km is not None else None,
            is_open=is_open, services=[str(x) for x in (props.get("filterType") or [])],
            source_url=source_url, extra=extra,
        ))
    return out


class McDonaldsLocatorFinder(StoreFinder):
    """Public store locator: a saved response file (offline) or the live endpoint."""

    name = "mcd_public_locator"

    def __init__(self, fetcher: Optional[Fetcher] = None, *, file: Optional[Path] = None, api_url: str = LOCATOR_API,
                 captured_at: Optional[datetime] = None) -> None:
        self.fetcher = fetcher
        self.file = Path(file) if file else None
        self.api_url = api_url
        self.captured_at = captured_at  # when a human saved the file (default: file mtime)

    def _params(self, lat: float, lon: float, radius_km: float, max_results: int) -> dict:
        # UNVERIFIED parameter names/units, recalled from the public locator page.
        return {"latitude": f"{lat:.6f}", "longitude": f"{lon:.6f}", "radius": f"{radius_km:g}",
                "maxResults": max_results, "country": "us", "language": "en-us"}

    def plan(self, lat, lon, radius_km, max_results):
        if self.file:
            return [PlannedRequest(self.file.resolve().as_uri(), "read saved locator JSON", needs_network=False)]
        return [PlannedRequest(self.api_url, "store locator (UNVERIFIED endpoint; robots.txt checked first)",
                               self._params(lat, lon, radius_km, max_results))]

    def find(self, lat: float, lon: float, radius_km: float, max_results: int) -> StoreSearch:
        if self.file:
            data = self.file.read_bytes()
            when = self.captured_at or datetime.fromtimestamp(self.file.stat().st_mtime, tz=timezone.utc)
            res = FetchResult.synthetic(self.file.resolve().as_uri(), data, when, "application/json")
        else:
            if self.fetcher is None:
                raise RuntimeError("live locator requested but no fetcher available")
            res = self.fetcher.fetch(self.api_url, params=self._params(lat, lon, radius_km, max_results),
                                     purpose="mcd store locator")
        if res.blocked:
            return StoreSearch(Status.BLOCKED, [], [res], res.block_reason, self.name)
        if not res.ok:
            return StoreSearch(Status.FETCH_ERROR, [], [res], f"HTTP {res.status}", self.name)
        try:
            payload = res.json()
        except ValueError:
            return StoreSearch(Status.PARSE_ERROR, [], [res],
                               "locator response is not JSON (HTML/SPA shell or challenge page?)", self.name)
        try:
            stores = parse_locator_json(payload, res.final_url)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            return StoreSearch(Status.PARSE_ERROR, [], [res], f"locator parse error: {e}", self.name)
        if not stores:
            n = len(payload.get("features", []) or []) if isinstance(payload, dict) else 0
            if n:
                return StoreSearch(Status.PARSE_ERROR, [], [res], f"{n} features but none usable", self.name)
            return StoreSearch(Status.NO_STORE, [], [res], "locator returned no restaurants", self.name)
        return StoreSearch(Status.OK, stores[:max_results], [res], "", self.name)


@register
class McDonaldsAdapter(RetailerAdapter):
    name = "mcdonalds"
    display_name = "McDonald's (US)"
    version = "0.1.0"
    parser_version = PARSER_VERSION
    channels = (Channel.IN_STORE, Channel.PICKUP, Channel.DELIVERY_FIRST_PARTY, Channel.DELIVERY_THIRD_PARTY)
    default_channel = Channel.UNSPECIFIED
    conduct = ConductInfo(
        robots_url=ROBOTS_URL,
        terms_url=TERMS_URL,
        terms_summary=(
            "UNVERIFIED. The sandbox could not reach mcdonalds.com, so the Terms of Use and robots.txt were not "
            "read. Terms of large consumer brands commonly forbid robots/scrapers without written permission; "
            "assume that applies until someone reads the page and records the actual wording in docs/mcdonalds.md."
        ),
        terms_verified=False,
        live_default_enabled=False,
        notes="Live use needs an explicit --mode live; robots.txt is checked on every request (fail closed).",
    )

    def __init__(self, fetcher: Optional[Fetcher] = None, settings=None, *, locator_file: Optional[Path] = None,
                 stores_file: Optional[Path] = None, feed: Optional[Path] = None, menu_file: Optional[Path] = None,
                 osm: bool = False, captured_at: Optional[datetime] = None, price_label: str = "manual_capture",
                 channel: Optional[Channel] = None, tax_inclusive: Optional[bool] = None,
                 delivery_markup: Optional[bool] = None, **options) -> None:
        super().__init__(fetcher, settings, **options)
        self.finder: StoreFinder
        self.price_source: PriceSource
        feed_obj = CsvFeed(Path(feed), RETAILER, label=price_label, as_of=captured_at) if feed else None
        if locator_file:
            self.finder = McDonaldsLocatorFinder(file=locator_file, captured_at=captured_at)
        elif stores_file:
            self.finder = StoreListFinder(Path(stores_file), RETAILER)
        elif feed_obj is not None and not osm:
            self.finder = feed_obj
        elif osm:
            self.finder = OverpassStoreFinder(self.require_fetcher(), RETAILER, brand_wikidata=MCD_WIKIDATA)
        else:
            self.finder = McDonaldsLocatorFinder(fetcher)
        if menu_file:
            self.price_source = MenuFileSource(Path(menu_file), label=price_label, captured_at=captured_at,
                                               channel=channel, tax_inclusive=tax_inclusive,
                                               delivery_markup=delivery_markup)
        elif feed_obj is not None:
            self.price_source = feed_obj
        else:
            self.price_source = NoPriceSource(NO_PRICE_REASON)

    def find_stores(self, lat: float, lon: float, *, radius_km: float = 16.0, max_results: int = 10) -> StoreSearch:
        return self.finder.find(lat, lon, radius_km, max_results)

    def fetch_menu(self, store: Store, channel: Optional[Channel] = None) -> MenuFetch:
        return self.price_source.get_menu(store, channel or self.default_channel)

    def plan(self, lat: float, lon: float, *, radius_km: float = 16.0, max_results: int = 10) -> List[PlannedRequest]:
        plan = list(self.finder.plan(lat, lon, radius_km, max_results))
        plan += self.price_source.plan()
        if isinstance(self.price_source, NoPriceSource):
            plan.append(PlannedRequest("-", f"NO PRICE REQUEST WILL BE MADE: {NO_PRICE_REASON}", needs_network=False))
        return plan
