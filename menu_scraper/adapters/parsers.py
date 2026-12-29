"""Generic parsers for menu data a human (or a licensed feed) provides.

None of these knows any retailer's private API.  They read:

* the framework's normalised JSON menu format (``menu_scraper.menu/1``),
* schema.org JSON-LD (``MenuItem`` / ``Product`` with ``offers``) embedded in
  saved HTML pages,
* a conservative "name line followed by price line" text heuristic for saved
  HTML (flagged ``heuristic_parse`` -- always verify against a screenshot).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional

from ..models import Channel, MenuItem, parse_iso_utc

PARSER_VERSION = "generic-1"
MENU_SCHEMA = "menu_scraper.menu/1"

_PRICE_RE = re.compile(r"^\s*(?:USD|US\$)?\s*\$?\s*(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?\s*$")


def parse_price(value: Any) -> Optional[Decimal]:
    """'$5.99' / 5.99 / '5.9' / '1,234.50' -> Decimal; ranges and junk -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            return None
        return d if d >= 0 else None
    text = str(value).strip()
    if not text or re.search(r"\d\s*(?:-|–|—|to)\s*\$?\d", text) or text.lower().startswith("from"):
        return None  # ranges / "from $x" are not a price for one item
    m = _PRICE_RE.match(text)
    if not m:
        return None
    whole = m.group(1).replace(",", "")
    frac = (m.group(2) or "0").ljust(2, "0")
    return Decimal(f"{whole}.{frac}")


@dataclass
class ParsedMenu:
    items: List[MenuItem] = field(default_factory=list)
    store_id: str = ""
    captured_at: Optional[datetime] = None
    channel: Optional[Channel] = None
    tax_inclusive: Optional[bool] = None
    delivery_markup: Optional[bool] = None
    currency: str = "USD"
    heuristic: bool = False
    notes: List[str] = field(default_factory=list)


class MenuParseError(ValueError):
    pass


def _opt_bool(v: Any) -> Optional[bool]:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y", "t"):
        return True
    if s in ("0", "false", "no", "n", "f"):
        return False
    return None


def _channel(v: Any) -> Optional[Channel]:
    if not v:
        return None
    try:
        return Channel(str(v).strip().lower())
    except ValueError:
        raise MenuParseError(f"unknown channel {v!r}; expected one of {[c.value for c in Channel]}")


# -- normalised JSON ----------------------------------------------------------
def parse_menu_json(text: str) -> ParsedMenu:
    """Framework format::

        {"schema": "menu_scraper.menu/1", "store_id": "...", "captured_at": "2025-01-01T12:00:00Z",
         "channel": "pickup", "tax_inclusive": false, "delivery_markup": false, "currency": "USD",
         "items": [{"name": "Big Mac", "price": 5.99, "category": "Burgers", "available": true}]}

    A bare list of {"name","price"} objects is also accepted.
    """
    try:
        data = json.loads(text)
    except ValueError as e:
        raise MenuParseError(f"not valid JSON: {e}") from e
    meta: Dict[str, Any] = {}
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        if data.get("schema") not in (None, MENU_SCHEMA):
            raise MenuParseError(f"unsupported schema {data.get('schema')!r}")
        meta = data
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise MenuParseError("JSON menu has no 'items' list")
    else:
        raise MenuParseError("JSON menu must be an object or a list")
    items: List[MenuItem] = []
    for i, r in enumerate(raw_items):
        if not isinstance(r, dict) or "name" not in r:
            raise MenuParseError(f"item {i} is not an object with a 'name'")
        items.append(
            MenuItem(
                name=str(r["name"]),
                price=parse_price(r.get("price")),
                currency=str(r.get("currency") or meta.get("currency") or "USD"),
                category=str(r.get("category") or ""),
                available=_opt_bool(r.get("available")) is not False,
                description=str(r.get("description") or ""),
            )
        )
    cap = meta.get("captured_at")
    try:
        captured = parse_iso_utc(str(cap)) if cap else None
    except ValueError as e:
        raise MenuParseError(f"bad captured_at {cap!r}: {e}") from e
    return ParsedMenu(
        items=items,
        store_id=str(meta.get("store_id") or ""),
        captured_at=captured,
        channel=_channel(meta.get("channel")),
        tax_inclusive=_opt_bool(meta.get("tax_inclusive")),
        delivery_markup=_opt_bool(meta.get("delivery_markup")),
        currency=str(meta.get("currency") or "USD"),
    )


# -- HTML: JSON-LD ------------------------------------------------------------
class _ScriptCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ld: List[str] = []
        self._cur: Optional[List[str]] = None
        self.lines: List[str] = []
        self._buf: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
            self._cur = []
        elif tag in ("script", "style", "noscript", "template"):
            self._skip += 1
        elif tag in ("br", "p", "div", "li", "tr", "td", "h1", "h2", "h3", "h4", "span", "section", "article"):
            self._flush()

    def handle_endtag(self, tag):
        if tag == "script" and self._cur is not None:
            self.ld.append("".join(self._cur))
            self._cur = None
        elif tag in ("script", "style", "noscript", "template"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("p", "div", "li", "tr", "td", "h1", "h2", "h3", "h4", "span", "section", "article"):
            self._flush()

    def handle_data(self, data):
        if self._cur is not None:
            self._cur.append(data)
        elif not self._skip:
            self._buf.append(data)

    def _flush(self):
        s = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        if s:
            self.lines.append(s)
        self._buf = []

    def close(self):
        super().close()
        self._flush()


def _walk(obj: Any) -> Iterable[dict]:
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def parse_jsonld_menu(html: str) -> ParsedMenu:
    col = _ScriptCollector()
    col.feed(html)
    col.close()
    items: List[MenuItem] = []
    for blob in col.ld:
        try:
            data = json.loads(blob)
        except ValueError:
            continue
        for node in _walk(data):
            t = node.get("@type")
            types = t if isinstance(t, list) else [t]
            if not {"MenuItem", "Product"} & set(map(str, types)):
                continue
            name = node.get("name")
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
            for off in offer_list:
                price = parse_price(off.get("price") if "price" in off else off.get("lowPrice"))
                if name and price is not None:
                    items.append(MenuItem(name=str(name), price=price, currency=str(off.get("priceCurrency") or "USD"),
                                          description=str(node.get("description") or "")))
    return ParsedMenu(items=items)


# -- HTML: conservative text heuristic -------------------------------------------
_PRICE_LINE = re.compile(r"^\$\s?\d{1,3}(?:,\d{3})*\.\d{2}$")
_INLINE = re.compile(r"^(?P<name>[A-Za-z][^$]{2,60}?)\s+\$\s?(?P<price>\d{1,3}(?:,\d{3})*\.\d{2})$")


def parse_html_text_pairs(html: str) -> ParsedMenu:
    """'Big Mac' then '$5.99' on the next text line (or 'Big Mac $5.99' inline)."""
    col = _ScriptCollector()
    col.feed(html)
    col.close()
    items: List[MenuItem] = []
    lines = col.lines
    for i, line in enumerate(lines):
        m = _INLINE.match(line)
        if m:
            items.append(MenuItem(name=m.group("name").strip(), price=parse_price(m.group("price"))))
        elif _PRICE_LINE.match(line) and i > 0 and not _PRICE_LINE.match(lines[i - 1]):
            items.append(MenuItem(name=lines[i - 1], price=parse_price(line)))
    return ParsedMenu(items=items, heuristic=True,
                      notes=["heuristic text-pair parse of saved HTML; verify against a screenshot"])


def parse_menu_document(text: str, *, content_type_hint: str = "") -> ParsedMenu:
    """Auto-detect: normalised JSON, else JSON-LD in HTML, else the text heuristic."""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")) or "json" in content_type_hint.lower():
        return parse_menu_json(text)
    pm = parse_jsonld_menu(text)
    if pm.items:
        pm.notes.append("parsed from schema.org JSON-LD")
        return pm
    return parse_html_text_pairs(text)
