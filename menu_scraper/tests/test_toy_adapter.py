"""Proves the 'add a retailer in a few steps' recipe from the README: a complete second adapter
(different retailer, different item) in ~30 lines, using the shared finder/price-source blocks."""

from __future__ import annotations

from decimal import Decimal

from menu_scraper.adapters import available, register
from menu_scraper.adapters.base import ConductInfo, MenuFetch, RetailerAdapter, StoreSearch
from menu_scraper.adapters.sources import StoreListFinder
from menu_scraper.catalog import CATALOG, ItemSpec
from menu_scraper.geo import QueryPoint
from menu_scraper.models import Channel, MenuItem, Status, Store
from menu_scraper.polite import FetchResult
from menu_scraper.runner import RunOptions, Runner
from menu_scraper.storage import Storage

from .conftest import MCD

if "toy_pizza" not in CATALOG.ids():
    CATALOG.register(ItemSpec(item_id="toy_pizza", display_name="Cheese pizza, large", scope="pie",
                              include=(r"\bcheese pizza\b",), exclude=((r"\bpepperoni\b", "topping variant"),),
                              hard_bounds=(5, 40), soft_bounds=(8, 25)))


@register
class ToyPizzaAdapter(RetailerAdapter):
    name = "toy_pizza_co"
    version = "0.0.1"
    parser_version = "toy-1"
    channels = (Channel.PICKUP,)
    default_channel = Channel.PICKUP
    conduct = ConductInfo(robots_url="https://toy.invalid/robots.txt", terms_url="https://toy.invalid/terms",
                          terms_summary="toy", terms_verified=True, live_default_enabled=False)

    def find_stores(self, lat, lon, *, radius_km=16.0, max_results=10) -> StoreSearch:
        return StoreListFinder(MCD / "stores_synthetic.csv", self.name).find(lat, lon, radius_km, max_results)

    def fetch_menu(self, store: Store, channel=None) -> MenuFetch:
        body = b'{"menu": "toy"}'
        items = [MenuItem("Pepperoni Pizza", Decimal("14.00")), MenuItem("Cheese Pizza", Decimal("12.50"))]
        return MenuFetch(Status.OK, items, Channel.PICKUP, tax_inclusive=False, delivery_markup=False,
                         fetches=[FetchResult.synthetic("https://toy.invalid/menu", body, __import__("datetime").datetime(
                             2025, 5, 5, 12, tzinfo=__import__("datetime").timezone.utc))],
                         price_source="licensed_feed", parser_version=self.parser_version)


def test_second_retailer_runs_through_the_same_pipeline(tmp_path, settings):
    assert "toy_pizza_co" in available()
    with Storage(tmp_path / "db") as db:
        rep = Runner(ToyPizzaAdapter(None, settings), db, RunOptions(items=["toy_pizza"])).run_points(
            [QueryPoint("t1", 41.88, -87.63)])
        o = rep.observations[0]
        assert o.status is Status.OK and o.price == Decimal("12.50") and o.retailer == "toy_pizza_co"
        assert o.price_scope == "pie" and o.is_usable() and "pepperoni" not in o.item_name_listed.lower()
