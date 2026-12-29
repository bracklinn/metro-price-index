"""Geography utilities: distance, nearest-store selection and verification,
and deterministic sampling of query points inside a city."""

from __future__ import annotations

import csv
import math
import random
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from .models import Flag, Store

EARTH_RADIUS_KM = 6371.0088  # IUGG mean radius
KM_PER_MILE = 1.609344


def valid_latlon(lat: object, lon: object) -> bool:
    try:
        lat_f, lon_f = float(lat), float(lon)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return False
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return False
    return not (lat_f == 0.0 and lon_f == 0.0)  # "null island" = missing data


def require_latlon(lat: float, lon: float) -> Tuple[float, float]:
    if not valid_latlon(lat, lon):
        raise ValueError(f"invalid coordinates: lat={lat!r} lon={lon!r}")
    return float(lat), float(lon)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def destination_point(lat: float, lon: float, bearing_deg: float, dist_km: float) -> Tuple[float, float]:
    """Point reached from (lat, lon) travelling ``dist_km`` on ``bearing_deg``."""
    d = dist_km / EARTH_RADIUS_KM
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), ((math.degrees(l2) + 540.0) % 360.0) - 180.0


# --------------------------------------------------------------------------
# nearest-store selection and verification
# --------------------------------------------------------------------------
@dataclass
class NearestVerdict:
    store: Optional[Store]
    ranked: List[Store] = field(default_factory=list)  # all valid stores, nearest first
    flags: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    ok: bool = False
    margin_km: Optional[float] = None  # gap to the runner-up


def rank_by_distance(stores: Iterable[Store], lat: float, lon: float) -> Tuple[List[Store], List[str]]:
    """Return copies of ``stores`` with ``distance_km`` recomputed (haversine),
    sorted nearest first; stores with unusable coordinates are dropped and
    reported in the second return value.  Duplicate store ids are collapsed."""
    ranked: List[Store] = []
    dropped: List[str] = []
    seen = set()
    for s in stores:
        if s.store_id in seen:
            continue
        seen.add(s.store_id)
        if not valid_latlon(s.lat, s.lon):
            dropped.append(s.store_id)
            continue
        d = haversine_km(lat, lon, s.lat, s.lon)
        ranked.append(replace(s, distance_km=d))
    ranked.sort(key=lambda s: (s.distance_km, s.store_id))
    return ranked, dropped


def pick_nearest(
    stores: Sequence[Store],
    lat: float,
    lon: float,
    *,
    max_km: Optional[float] = 25.0,
    tie_km: float = 0.10,
    distance_tolerance_km: float = 0.75,
    only_open: bool = False,
) -> NearestVerdict:
    """Choose the nearest store *by our own haversine*, then cross-check it.

    Verification (each failure becomes a flag stored with the observation):

    * ``retailer_order_disagrees``: the retailer's own first result is not the
      store we computed as nearest (possible if it ranks by drive time, or sorts
      differently);
    * ``distance_mismatch``: retailer-reported distance differs from ours by more
      than the tolerance (suggests the wrong unit or bad coordinates);
    * ``nearest_store_near_tie``: the runner-up is within ``tie_km`` so the choice
      is arbitrary and the pair should be treated as one location;
    * ``store_far``: nearest store is beyond ``max_km`` (``ok`` is then False).

    Straight-line distance is not drive time; this is documented in the README.
    """
    verdict = NearestVerdict(store=None)
    retailer_first = stores[0] if stores else None
    candidates = [s for s in stores if (s.is_open is not False)] if only_open else list(stores)
    ranked, dropped = rank_by_distance(candidates, lat, lon)
    verdict.ranked = ranked
    if dropped:
        verdict.notes.append(f"dropped stores with unusable coordinates: {dropped}")
    if not ranked:
        verdict.notes.append("no candidate stores")
        return verdict
    best = ranked[0]
    verdict.store = best
    if len(ranked) > 1:
        verdict.margin_km = ranked[1].distance_km - best.distance_km  # type: ignore[operator]
        if verdict.margin_km < tie_km:
            verdict.flags.append(Flag.NEAR_TIE)
    if retailer_first is not None and retailer_first.store_id != best.store_id:
        verdict.flags.append(Flag.RETAILER_ORDER_DISAGREES)
        verdict.notes.append(
            f"retailer listed {retailer_first.store_id} first but {best.store_id} is nearer by haversine"
        )
    if best.reported_distance_km is not None and best.distance_km is not None:
        if abs(best.reported_distance_km - best.distance_km) > max(distance_tolerance_km, 0.15 * best.distance_km):
            verdict.flags.append(Flag.DISTANCE_MISMATCH)
            verdict.notes.append(
                f"reported {best.reported_distance_km:.2f} km vs computed {best.distance_km:.2f} km"
            )
    if max_km is not None and best.distance_km is not None and best.distance_km > max_km:
        verdict.flags.append(Flag.STORE_FAR)
        verdict.ok = False
        verdict.notes.append(f"nearest store is {best.distance_km:.1f} km away (> {max_km} km)")
        return verdict
    verdict.ok = True
    return verdict


# --------------------------------------------------------------------------
# sampling query points per city (for later panels)
# --------------------------------------------------------------------------
@dataclass
class QueryPoint:
    point_id: str
    lat: float
    lon: float
    city: str = ""
    weight: Optional[float] = None


def sample_city_points(
    city: str,
    center_lat: float,
    center_lon: float,
    radius_km: float,
    n: int,
    *,
    method: str = "sunflower",
    seed: int = 0,
) -> List[QueryPoint]:
    """Area-uniform points in a disk around a city centre.

    ``sunflower`` (default): deterministic Vogel spiral -- evenly spread, no
    seed needed.  ``random``: uniform random with ``seed`` (reproducible).
    ``grid``: square lattice with spacing chosen to give about ``n`` points.
    A disk around the centre is a crude stand-in for a city; for a real panel
    sample from census tracts / population weights (see README roadmap).
    """
    require_latlon(center_lat, center_lon)
    if n <= 0 or radius_km <= 0:
        raise ValueError("n and radius_km must be positive")
    slug = re.sub(r"[^a-z0-9]+", "-", city.lower()).strip("-") or "city"
    pts: List[Tuple[float, float]] = []
    if method == "sunflower":
        golden = math.pi * (3 - math.sqrt(5))
        for i in range(n):
            r = radius_km * math.sqrt((i + 0.5) / n)
            bearing = math.degrees(i * golden) % 360.0
            pts.append(destination_point(center_lat, center_lon, bearing, r))
    elif method == "random":
        rng = random.Random(seed)
        for _ in range(n):
            r = radius_km * math.sqrt(rng.random())
            pts.append(destination_point(center_lat, center_lon, rng.uniform(0, 360), r))
    elif method == "grid":
        spacing = radius_km * math.sqrt(math.pi / n)
        k = int(radius_km // spacing)
        for iy in range(-k, k + 1):
            for ix in range(-k, k + 1):
                dx, dy = ix * spacing, iy * spacing
                if math.hypot(dx, dy) <= radius_km:
                    dist = math.hypot(dx, dy)
                    bearing = (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0
                    pts.append(destination_point(center_lat, center_lon, bearing, dist) if dist else (center_lat, center_lon))
    else:
        raise ValueError(f"unknown sampling method {method!r}")
    return [
        QueryPoint(point_id=f"{slug}-{i + 1:03d}", lat=round(la, 6), lon=round(lo, 6), city=city)
        for i, (la, lo) in enumerate(pts)
    ]


def write_points_csv(path: Path, points: Iterable[QueryPoint]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["point_id", "city", "lat", "lon", "weight"])
        for p in points:
            w.writerow([p.point_id, p.city, p.lat, p.lon, "" if p.weight is None else p.weight])


def read_points_csv(path: Path) -> List[QueryPoint]:
    """CSV with columns lat,lon and optional point_id,city,weight."""
    out: List[QueryPoint] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rd = csv.DictReader(fh)
        cols = {c.strip().lower(): c for c in (rd.fieldnames or [])}
        if "lat" not in cols or "lon" not in cols:
            raise ValueError(f"{path}: need 'lat' and 'lon' columns, found {list(cols)}")
        for i, row in enumerate(rd, start=1):
            lat, lon = row[cols["lat"]], row[cols["lon"]]
            if not valid_latlon(lat, lon):
                raise ValueError(f"{path} row {i}: invalid coordinates {lat!r},{lon!r}")
            pid = (row.get(cols.get("point_id", ""), "") or "").strip() or f"pt-{i:04d}"
            w = (row.get(cols.get("weight", ""), "") or "").strip()
            out.append(
                QueryPoint(
                    point_id=pid,
                    lat=float(lat),
                    lon=float(lon),
                    city=(row.get(cols.get("city", ""), "") or "").strip(),
                    weight=float(w) if w else None,
                )
            )
    return out
