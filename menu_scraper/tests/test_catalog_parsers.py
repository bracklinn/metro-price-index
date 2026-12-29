"""Item matching (incl. near-miss rejection) and the generic menu parsers."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from menu_scraper.adapters.parsers import (MenuParseError, parse_html_text_pairs, parse_jsonld_menu,
                                           parse_menu_document, parse_menu_json, parse_price)
from menu_scraper.catalog import CATALOG, ItemRegistry, ItemSpec, match_listing, normalize_name, select_item
from menu_scraper.models import Channel, MenuItem

from .conftest import MCD

BIG_MAC = CATALOG.get("big_mac")
MEAL = CATALOG.get("big_mac_meal")


def test_normalize_name():
    assert normalize_name("Big Mac®") == "big mac"
    assert normalize_name("  BIG MAC™  ") == "big mac"
    assert normalize_name("Big Mac - Medium Meal") == "big mac medium meal"
    assert normalize_name("McDonald's") == "mcdonalds"


@pytest.mark.parametrize("name", ["Big Mac", "Big Mac®", "BIG MAC", "big mac sandwich", "The Big Mac"])
def test_sandwich_accepts(name):
    assert match_listing(name, BIG_MAC).matched, name


@pytest.mark.parametrize("name,why", [
    ("Double Big Mac", "variant"),
    ("Triple Big Mac", "variant"),
    ("Mini Big Mac", "variant"),
    ("Bacon Big Mac", "variant"),
    ("Big Mac Meal", "meal"),
    ("Big Mac Combo", "meal"),
    ("Big Mac Extra Value Meal", "meal"),
    ("Big Mac + Fries", "bundle"),
    ("Big Mac with Fries and Drink", "bundle"),
    ("Big Mac Sauce", "different product"),
    ("Big Mac Bites", "different product"),
    ("Quarter Pounder with Cheese", ""),
])
def test_sandwich_rejects_near_misses(name, why):
    m = match_listing(name, BIG_MAC)
    assert not m.matched
    if why:
        assert why in m.reason


@pytest.mark.parametrize("name", ["Big Mac Meal", "Medium Big Mac Meal", "Big Mac Extra Value Meal", "Big Mac Combo"])
def test_meal_accepts(name):
    assert match_listing(name, MEAL).matched, name


@pytest.mark.parametrize("name", ["Big Mac", "Large Big Mac Meal", "Double Big Mac Meal", "Big Mac Sauce"])
def test_meal_rejects(name):
    assert not match_listing(name, MEAL).matched, name


def test_select_item_picks_sandwich_and_records_rejections():
    menu = parse_menu_json((MCD / "menu_synthetic.json").read_text()).items
    sel = select_item(menu, BIG_MAC)
    assert [c.price for c in sel.candidates] == [Decimal("5.99")] and sel.candidates[0].name == "Big Mac®"
    rejected = dict(sel.rejected)
    assert "Double Big Mac®" in rejected and "Big Mac® Meal" in rejected and "Big Mac Sauce" in rejected
    assert not sel.conflict
    meal = select_item(menu, MEAL)
    assert meal.item.price == Decimal("9.99") and meal.item.name == "Big Mac® Meal"


def test_select_item_only_lookalikes_gives_no_candidate():
    menu = parse_menu_json((MCD / "menu_double_only_synthetic.json").read_text()).items
    sel = select_item(menu, BIG_MAC)
    assert sel.item is None and len(sel.rejected) == 3


def test_select_item_conflict_and_unavailable_and_unpriced():
    menu = parse_menu_json((MCD / "menu_conflict_synthetic.json").read_text()).items
    sel = select_item(menu, BIG_MAC)
    assert sel.conflict and len(sel.candidates) == 2
    items = [MenuItem("Big Mac", None), MenuItem("Big Mac", Decimal("5"), available=False)]
    sel = select_item(items, BIG_MAC)
    assert sel.item is None and {r for _, r in sel.rejected} == {"listed without a price", "listed but unavailable"}


def test_registry_extension_and_validation(tmp_path):
    reg = ItemRegistry()
    spec = ItemSpec(item_id="mcrib", display_name="McRib", include=(r"\bmcrib\b",), hard_bounds=(1, 15))
    reg.register(spec)
    with pytest.raises(KeyError):
        reg.register(spec)
    with pytest.raises(KeyError):
        reg.get("nope")
    with pytest.raises(Exception):
        reg.register(ItemSpec(item_id="bad", display_name="bad", include=("(unclosed",)))
    f = tmp_path / "items.json"
    f.write_text(json.dumps({"items": [{"item_id": "latte", "display_name": "Latte", "scope": "drink",
                                        "include": ["\\blatte\\b"], "exclude": [["iced", "iced latte differs"]]}]}))
    reg.load_json(f)
    assert match_listing("Latte", reg.get("latte")).matched
    assert not match_listing("Iced Latte", reg.get("latte")).matched


# --------------------------------------------------------------------------- price parsing
@pytest.mark.parametrize("raw,expected", [
    ("$5.99", "5.99"), ("5.99", "5.99"), (5.99, "5.99"), ("5.9", "5.90"), ("$ 6", "6.00"), ("1,234.50", "1234.50"),
    ("USD 5.99", "5.99"), (Decimal("3.5"), "3.5"), (6, "6"),
])
def test_parse_price_ok(raw, expected):
    assert parse_price(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["from $5.99", "$5.99 - $6.99", "5.99 to 6.99", "free", "", None, True, "abc", -1])
def test_parse_price_rejects(raw):
    assert parse_price(raw) is None


# --------------------------------------------------------------------------- documents
def test_menu_json_fixture():
    pm = parse_menu_json((MCD / "menu_synthetic.json").read_text())
    assert pm.store_id == "SYN-1001" and pm.channel is Channel.PICKUP and pm.tax_inclusive is False
    assert pm.captured_at.isoformat() == "2025-03-01T15:00:00+00:00"
    assert len(pm.items) == 7


@pytest.mark.parametrize("text", ["not json", "42", '{"items": 5}', '{"items": [{"price": 1}]}',
                                  '{"schema": "other/9", "items": []}', '{"items": [], "channel": "teleport"}',
                                  '{"items": [], "captured_at": "yesterday"}'])
def test_menu_json_errors(text):
    with pytest.raises(MenuParseError):
        parse_menu_json(text)


def test_bare_list_menu():
    pm = parse_menu_json('[{"name": "Big Mac", "price": "$5.00"}]')
    assert pm.items[0].price == Decimal("5.00")


def test_jsonld_fixture():
    pm = parse_jsonld_menu((MCD / "menu_jsonld_synthetic.html").read_text())
    assert {(i.name, i.price) for i in pm.items} == {("Big Mac", Decimal("6.19")), ("Double Big Mac", Decimal("8.09"))}


def test_text_pairs_fixture_is_heuristic_and_ignores_scripts():
    pm = parse_html_text_pairs((MCD / "menu_textpairs_synthetic.html").read_text())
    got = {i.name: i.price for i in pm.items}
    assert got["Big Mac"] == Decimal("6.29") and got["Double Big Mac"] == Decimal("8.19")
    assert got["Big Mac Meal"] == Decimal("10.49")
    assert Decimal("99.99") not in got.values()
    assert pm.heuristic


def test_auto_detect():
    assert not parse_menu_document((MCD / "menu_synthetic.json").read_text()).heuristic
    assert "JSON-LD" in parse_menu_document((MCD / "menu_jsonld_synthetic.html").read_text()).notes[0]
    assert parse_menu_document((MCD / "menu_textpairs_synthetic.html").read_text()).heuristic
