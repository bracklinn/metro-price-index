"""Fixed-store panel helpers (stdlib only).

Menu prices differ by store (franchisee pricing), so the cleanest price
*changes* come from re-observing the *same* stores.  These helpers work on the
dict rows returned by ``Storage.rows()`` (or a pandas/CSV export read back in).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

Period = Tuple[str, str]  # [start, end) as ISO date/datetime strings, compared lexically


def _in(period: Period, ts: str) -> bool:
    return period[0] <= ts < period[1]


def _select(rows: Iterable[dict], item_id: str, channel: Optional[str], scope: Optional[str]) -> List[dict]:
    out = []
    for r in rows:
        if r.get("item_id") != item_id or not r.get("usable") or r.get("price") is None:
            continue
        if channel and r.get("channel") != channel:
            continue
        if scope and r.get("price_scope") != scope:
            continue
        out.append(r)
    return out


def fixed_store_set(
    rows: Iterable[dict], item_id: str, *, min_observations: int = 2,
    channel: Optional[str] = None, scope: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """(retailer, store_id) pairs with at least ``min_observations`` usable
    observations on distinct dates -- the stores a panel can be built on."""
    dates: Dict[Tuple[str, str], set] = defaultdict(set)
    for r in _select(rows, item_id, channel, scope):
        dates[(r["retailer"], r["store_id"])].add(r["observed_date"] if "observed_date" in r else r["observed_at_utc"][:10])
    return sorted(k for k, v in dates.items() if len(v) >= min_observations)


def matched_store_relatives(
    rows: Iterable[dict], item_id: str, base: Period, current: Period, *,
    channel: Optional[str] = None, scope: Optional[str] = None,
) -> Dict[Tuple[str, str], Tuple[float, float, float]]:
    """For each store observed (usable) in *both* periods return
    (base_price, current_price, relative); a store's period price is the median
    of its usable observations inside the period."""
    by: Dict[Tuple[str, str], Dict[str, List[float]]] = defaultdict(lambda: {"b": [], "c": []})
    for r in _select(rows, item_id, channel, scope):
        key = (r["retailer"], r["store_id"])
        ts = r["observed_at_utc"]
        if _in(base, ts):
            by[key]["b"].append(float(r["price"]))
        elif _in(current, ts):
            by[key]["c"].append(float(r["price"]))
    out = {}
    for key, d in by.items():
        if d["b"] and d["c"]:
            b, c = statistics.median(d["b"]), statistics.median(d["c"])
            out[key] = (b, c, c / b)
    return out


def jevons(relatives: Sequence[float]) -> Optional[float]:
    """Geometric mean of price relatives (unweighted matched-model index)."""
    rel = [r for r in relatives if r and r > 0]
    if not rel:
        return None
    return math.exp(sum(math.log(r) for r in rel) / len(rel))


def city_summary(rows: Iterable[dict], item_id: str, *, channel: Optional[str] = None, scope: Optional[str] = None) -> Dict[str, dict]:
    """Per-city count / median / min / max of usable prices (one value per store: latest)."""
    latest: Dict[Tuple[str, str, str], dict] = {}
    for r in _select(rows, item_id, channel, scope):
        key = (r.get("query_city") or "", r["retailer"], r["store_id"])
        if key not in latest or r["observed_at_utc"] >= latest[key]["observed_at_utc"]:
            latest[key] = r
    by_city: Dict[str, List[float]] = defaultdict(list)
    for (city, _, _), r in latest.items():
        by_city[city].append(float(r["price"]))
    return {
        c: {"n_stores": len(v), "median": statistics.median(v), "min": min(v), "max": max(v)}
        for c, v in sorted(by_city.items())
    }
