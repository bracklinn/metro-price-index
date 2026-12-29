"""Data-quality checks applied to every observation before it is stored.

These only *flag*; nothing is silently dropped.  What counts as usable for an
index is decided at export time (``PriceObservation.is_usable``).

Why each check exists (see README "Data quality"):

* sanity bounds           -- a $0.59 "Big Mac" is a coupon or a parse error
* big change vs prior     -- one store jumping >25% between visits is suspect
* stale cache             -- an offline/cached response is not today's price
* delivery / third party  -- app prices carry markups and fees; not comparable
* tax basis unknown       -- sales tax differs by city; index needs a pre-tax basis
"""

from __future__ import annotations

from decimal import Decimal
from typing import List, Optional

from .catalog import ItemSpec
from .models import Channel, Flag

DEFAULT_STALE_AFTER_S = 12 * 3600.0
DEFAULT_BIG_CHANGE = 0.25


def price_flags(spec: ItemSpec, price: Optional[Decimal]) -> List[str]:
    if price is None:
        return []
    p = float(price)
    lo, hi = spec.hard_bounds
    if not (lo <= p <= hi):
        return [Flag.PRICE_OUT_OF_BOUNDS]
    slo, shi = spec.soft_bounds
    if not (slo <= p <= shi):
        return [Flag.PRICE_UNUSUAL]
    return []


def channel_flags(channel: Channel, tax_inclusive: Optional[bool], delivery_markup: Optional[bool]) -> List[str]:
    flags: List[str] = []
    if channel is Channel.DELIVERY_THIRD_PARTY:
        flags.append(Flag.THIRD_PARTY_CHANNEL)
    if channel.is_delivery and delivery_markup is not False:
        # first-party delivery menus are also frequently marked up unless shown otherwise
        flags.append(Flag.DELIVERY_MARKUP)
    if tax_inclusive is None:
        flags.append(Flag.TAX_UNKNOWN)
    return flags


def stale_flag(from_cache: bool, age_s: Optional[float], stale_after_s: float = DEFAULT_STALE_AFTER_S) -> List[str]:
    if from_cache and age_s is not None and age_s > stale_after_s:
        return [Flag.STALE_CACHE]
    return []


def change_flag(price: Optional[Decimal], prior: Optional[Decimal], threshold: float = DEFAULT_BIG_CHANGE) -> List[str]:
    if price is None or prior is None or prior <= 0:
        return []
    if abs(float(price) / float(prior) - 1.0) > threshold:
        return [Flag.BIG_CHANGE]
    return []


def dedupe(flags: List[str]) -> List[str]:
    seen = set()
    out = []
    for f in flags:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out
