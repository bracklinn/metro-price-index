"""Canonical item registry and matching of listed menu names.

An :class:`ItemSpec` says what a canonical item *is* (``big_mac`` = the Big Mac
sandwich alone) and what it is *not* (Double Big Mac, a Big Mac meal, Big Mac
sauce ...).  Near misses are rejected explicitly, and the reason is recorded, so
a Double Big Mac price can never silently pass as a Big Mac price.  Meals are a
separate canonical item (``big_mac_meal``) so the observation always says which
one the number refers to (``item_id`` + ``price_scope``).
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .models import MenuItem

_TM = dict.fromkeys(map(ord, "®™℠©"), None)


def normalize_name(name: str) -> str:
    """Casefold, strip trademark marks/punctuation, collapse whitespace.

    'Big Mac®' -> 'big mac';   'Big&nbsp;Mac - Medium Meal' -> 'big mac medium meal'
    """
    # strip trademark marks BEFORE NFKC (which would turn U+2122 into the letters "TM")
    s = unicodedata.normalize("NFKC", (name or "").translate(_TM))
    s = s.replace("&amp;", "&").casefold()
    s = re.sub(r"[^\w\s+&']", " ", s)
    s = s.replace("'", "")
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class ItemSpec:
    item_id: str
    display_name: str
    #: what the price refers to: 'sandwich', 'meal', ...
    scope: str = "sandwich"
    category: str = ""
    #: normalised names accepted verbatim
    synonyms: Tuple[str, ...] = ()
    #: regexes (applied to the normalised name) that accept a listing
    include: Tuple[str, ...] = ()
    #: (regex, reason) pairs that reject a listing even if an include matched
    exclude: Tuple[Tuple[str, str], ...] = ()
    #: sanity bounds in USD: outside hard => price_out_of_bounds, outside soft => price_unusual
    hard_bounds: Tuple[float, float] = (0.50, 100.0)
    soft_bounds: Tuple[float, float] = (1.0, 50.0)
    notes: str = ""

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id, "display_name": self.display_name, "scope": self.scope,
            "category": self.category, "synonyms": list(self.synonyms), "include": list(self.include),
            "exclude": [list(e) for e in self.exclude], "hard_bounds": list(self.hard_bounds),
            "soft_bounds": list(self.soft_bounds), "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ItemSpec":
        return cls(
            item_id=d["item_id"], display_name=d.get("display_name", d["item_id"]),
            scope=d.get("scope", "sandwich"), category=d.get("category", ""),
            synonyms=tuple(normalize_name(s) for s in d.get("synonyms", ())),
            include=tuple(d.get("include", ())),
            exclude=tuple((e[0], e[1]) for e in d.get("exclude", ())),
            hard_bounds=tuple(d.get("hard_bounds", (0.50, 100.0))),  # type: ignore[arg-type]
            soft_bounds=tuple(d.get("soft_bounds", (1.0, 50.0))),  # type: ignore[arg-type]
            notes=d.get("notes", ""),
        )


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    reason: str  # why accepted / rejected


# Words that turn "Big Mac" into a different product.
_BIG_MAC_VARIANT_WORDS = (
    r"double|triple|mini|bacon|mega|grand|giant|jr|junior|chicken|vegan|plant|veggie|"
    r"spicy|deluxe|quad"
)
_MEAL_WORDS = r"meal|combo|value|extra value|bundle|box|deal|party|share|feast"
_NON_SANDWICH_BIG_MAC = r"sauce|bites?|burrito|wrap|salad|bowl|pizza|fries|dressing|seasoning"


def _big_mac_spec() -> ItemSpec:
    return ItemSpec(
        item_id="big_mac",
        display_name="Big Mac (sandwich only)",
        scope="sandwich",
        category="burgers",
        synonyms=("big mac", "big mac sandwich", "big mac burger"),
        include=(r"\bbig mac\b",),
        exclude=(
            (rf"\b(?:{_BIG_MAC_VARIANT_WORDS})\s+big mac\b", "variant (Double/Triple/Mini/Bacon/... Big Mac) is not a Big Mac"),
            (rf"\bbig mac\s+(?:{_BIG_MAC_VARIANT_WORDS})\b", "variant (Big Mac Double/Bacon/...) is not a Big Mac"),
            (rf"\bbig mac\b.*\b(?:{_MEAL_WORDS})\b", "meal/combo (sandwich + sides), not the sandwich alone"),
            (rf"\b(?:{_MEAL_WORDS})\b.*\bbig mac\b", "meal/combo (sandwich + sides), not the sandwich alone"),
            (r"\bbig mac\b.*(?:\band\b|\bwith\b|\+|&).*\b(?:fries|drink|coke|soda|nuggets|mcnuggets)\b", "bundle including sides"),
            (rf"\bbig mac\s+(?:{_NON_SANDWICH_BIG_MAC})\b", "different product (sauce/bites/etc.)"),
            (r"\b(?:\d+\s*(?:pc|piece|count|ct))\b", "multi-piece listing"),
        ),
        hard_bounds=(1.50, 15.00),
        soft_bounds=(3.50, 9.50),
        notes="Single Big Mac sandwich, no sides. Excludes Double/Triple/Mini/Bacon variants and any meal.",
    )


def _big_mac_meal_spec() -> ItemSpec:
    return ItemSpec(
        item_id="big_mac_meal",
        display_name="Big Mac meal/combo (medium)",
        scope="meal",
        category="meals",
        synonyms=("big mac meal", "big mac combo", "big mac extra value meal", "big mac value meal"),
        include=(
            rf"\bbig mac\b.*\b(?:{_MEAL_WORDS})\b",
            rf"\b(?:{_MEAL_WORDS})\b.*\bbig mac\b",
        ),
        exclude=(
            (rf"\b(?:{_BIG_MAC_VARIANT_WORDS})\s+big mac\b", "variant (Double/Triple/Mini/... Big Mac) is not a Big Mac meal"),
            (rf"\bbig mac\s+(?:{_BIG_MAC_VARIANT_WORDS})\b", "variant is not a Big Mac meal"),
            (r"\b(?:large|small|king|10|20)\b", "non-default meal size (only the standard/medium meal is comparable)"),
            (rf"\bbig mac\s+(?:{_NON_SANDWICH_BIG_MAC})\b", "different product"),
        ),
        hard_bounds=(4.00, 25.00),
        soft_bounds=(7.00, 14.00),
        notes="Big Mac sandwich + medium fries + medium drink; priced separately from the sandwich alone.",
    )


def _simple_spec(item_id: str, name: str, include: str, exclude: Sequence[Tuple[str, str]], hard, soft, scope="sandwich") -> ItemSpec:
    return ItemSpec(item_id=item_id, display_name=name, scope=scope, include=(include,),
                    exclude=tuple(exclude), hard_bounds=hard, soft_bounds=soft)


class ItemRegistry:
    def __init__(self) -> None:
        self._items: Dict[str, ItemSpec] = {}

    def register(self, spec: ItemSpec, *, replace: bool = False) -> ItemSpec:
        if spec.item_id in self._items and not replace:
            raise KeyError(f"item {spec.item_id!r} already registered")
        for pat in spec.include + tuple(p for p, _ in spec.exclude):
            re.compile(pat)  # fail early on a bad regex
        self._items[spec.item_id] = spec
        return spec

    def get(self, item_id: str) -> ItemSpec:
        try:
            return self._items[item_id]
        except KeyError:
            raise KeyError(f"unknown item {item_id!r}; known: {sorted(self._items)}") from None

    def ids(self) -> List[str]:
        return sorted(self._items)

    def load_json(self, path: Path, *, replace: bool = False) -> List[ItemSpec]:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        specs = [ItemSpec.from_dict(d) for d in data.get("items", data if isinstance(data, list) else [])]
        for s in specs:
            self.register(s, replace=replace)
        return specs


CATALOG = ItemRegistry()
CATALOG.register(_big_mac_spec())
CATALOG.register(_big_mac_meal_spec())
CATALOG.register(
    _simple_spec(
        "quarter_pounder_cheese", "Quarter Pounder with Cheese (sandwich only)",
        r"\bquarter pounder\b.*\bcheese\b",
        [
            (r"\b(?:double|triple|deluxe|bacon|mini)\b", "variant is not the plain Quarter Pounder with Cheese"),
            (rf"\b(?:{_MEAL_WORDS})\b", "meal/combo, not the sandwich alone"),
        ],
        (2.0, 16.0), (4.0, 10.0),
    )
)
CATALOG.register(
    _simple_spec(
        "mcchicken", "McChicken (sandwich only)", r"\bmcchicken\b",
        [
            (r"\b(?:double|spicy|deluxe|bacon)\b", "variant is not the plain McChicken"),
            (rf"\b(?:{_MEAL_WORDS})\b", "meal/combo, not the sandwich alone"),
        ],
        (0.75, 10.0), (1.5, 6.0),
    )
)
CATALOG.register(
    _simple_spec(
        "medium_fries", "Medium French Fries", r"\b(?:medium\s+french fries|medium\s+fries|french fries medium)\b",
        [(rf"\b(?:{_MEAL_WORDS})\b", "part of a meal")],
        (0.75, 8.0), (1.5, 5.5), scope="side",
    )
)


def match_listing(name: str, spec: ItemSpec) -> MatchResult:
    """Does a listed menu name denote ``spec``?  Returns the reason either way."""
    norm = normalize_name(name)
    if not norm:
        return MatchResult(False, "empty name")
    accepted_by = ""
    if norm in spec.synonyms:
        accepted_by = f"synonym {norm!r}"
    else:
        for pat in spec.include:
            if re.search(pat, norm):
                accepted_by = f"pattern {pat!r}"
                break
    if not accepted_by:
        return MatchResult(False, "no include pattern matched")
    # exact synonyms are trusted over regex excludes ("Big Mac" never contains a variant word)
    if not norm in spec.synonyms:
        for pat, why in spec.exclude:
            if re.search(pat, norm):
                return MatchResult(False, f"rejected: {why}")
    return MatchResult(True, f"accepted by {accepted_by}")


@dataclass
class Selection:
    spec: ItemSpec
    #: matching menu entries (with a price), best first
    candidates: List[MenuItem] = field(default_factory=list)
    #: (listed name, reason) for near misses that were rejected
    rejected: List[Tuple[str, str]] = field(default_factory=list)
    #: True if candidates disagree on price
    conflict: bool = False

    @property
    def item(self) -> Optional[MenuItem]:
        return self.candidates[0] if self.candidates else None


def select_item(items: Iterable[MenuItem], spec: ItemSpec) -> Selection:
    """Pick the entry for ``spec`` from a menu; record every near miss we rejected."""
    sel = Selection(spec=spec)
    for it in items:
        m = match_listing(it.name, spec)
        if m.matched:
            if it.available and it.price is not None:
                sel.candidates.append(it)
            elif not it.available:
                sel.rejected.append((it.name, "listed but unavailable"))
            else:
                sel.rejected.append((it.name, "listed without a price"))
        elif m.reason.startswith("rejected"):
            sel.rejected.append((it.name, m.reason))
    prices = {c.price for c in sel.candidates}
    sel.conflict = len(prices) > 1
    # deterministic order: lowest price first when there is a conflict (caller decides what to do)
    sel.candidates.sort(key=lambda c: (c.price if c.price is not None else Decimal("Infinity"), c.name))
    return sel
