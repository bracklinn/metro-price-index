"""Pluggable address -> coordinate geocoding (optional).

Nominatim usage policy (https://operations.osmfoundation.org/policies/nominatim/)
as we implement it: identifying User-Agent (the shared polite client), at most
one request per second (we use >= 2 s via ``Settings.host_delays``), results are
cached on disk by the polite client, and no bulk geocoding -- for large address
lists use a local geocoder or a licensed one via the :class:`Geocoder` interface.
"""

from __future__ import annotations

import csv
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from .geo import valid_latlon
from .polite import Fetcher

log = logging.getLogger("menu_scraper.geocode")


@dataclass
class GeocodeResult:
    query: str
    lat: float
    lon: float
    display_name: str = ""
    source: str = ""
    confidence: Optional[float] = None


class GeocodeError(Exception):
    pass


class Geocoder(ABC):
    name = "abstract"

    @abstractmethod
    def geocode(self, address: str) -> Optional[GeocodeResult]:
        """Return the best match or None if the address is not found."""


class NominatimGeocoder(Geocoder):
    name = "nominatim"
    BASE = "https://nominatim.openstreetmap.org/search"

    def __init__(self, fetcher: Fetcher, *, country_codes: str = "us", base_url: Optional[str] = None) -> None:
        self.fetcher = fetcher
        self.country_codes = country_codes
        self.base_url = base_url or self.BASE
        # Defensive: never let a misconfigured Settings go faster than the policy.
        host = "nominatim.openstreetmap.org"
        hd = fetcher.settings.host_delays
        if hd.get(host, fetcher.settings.min_delay_s) < 1.0:
            hd[host] = 1.0

    def geocode(self, address: str) -> Optional[GeocodeResult]:
        res = self.fetcher.fetch(
            self.base_url,
            params={"q": address, "format": "jsonv2", "limit": 1, "countrycodes": self.country_codes},
            purpose="geocode",
        ).require_ok()
        data = res.json()
        if not data:
            return None
        top = data[0]
        lat, lon = float(top["lat"]), float(top["lon"])
        if not valid_latlon(lat, lon):
            raise GeocodeError(f"geocoder returned invalid coordinates for {address!r}")
        return GeocodeResult(
            query=address, lat=lat, lon=lon, display_name=top.get("display_name", ""),
            source=self.name, confidence=top.get("importance"),
        )


class StaticGeocoder(Geocoder):
    """Lookup from a dict or a CSV (columns: address,lat,lon).  Used in tests and
    for panels whose addresses were geocoded elsewhere."""

    name = "static"

    def __init__(self, table: Dict[str, "tuple[float, float]"]) -> None:
        self.table = {k.strip().lower(): v for k, v in table.items()}

    @classmethod
    def from_csv(cls, path: Path) -> "StaticGeocoder":
        table: Dict[str, "tuple[float, float]"] = {}
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                table[row["address"]] = (float(row["lat"]), float(row["lon"]))
        return cls(table)

    def geocode(self, address: str) -> Optional[GeocodeResult]:
        hit = self.table.get(address.strip().lower())
        if hit is None:
            return None
        return GeocodeResult(query=address, lat=hit[0], lon=hit[1], source=self.name)
