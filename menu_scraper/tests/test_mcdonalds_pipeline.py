"""McDonald's adapter + shared runner, end to end, entirely offline.

All fixtures are SYNTHETIC (see fixtures/README.md): these tests prove the plumbing and
the parsers' behaviour on invented, documented shapes, NOT that the real site looks like this.
"""

from __future__ import annotations

import json
from decimal import Decimal
import pytest

from menu_scraper import panel
from menu_scraper.adapters import available, get_adapter_class
from menu_scraper.adapters.mcdonalds import LOCATOR_API, McDonaldsAdapter, parse_locator_json
from menu_scraper.adapters.sources import CsvFeed, FeedError, OverpassStoreFinder, StoreListFinder, parse_overpass, read_feed
from menu_scraper.geo import QueryPoint
from menu_scraper.models import Channel, Flag, Status
from menu_scraper.runner import RunOptions, Runner, import_feed
from menu_scraper.storage import Storage

from .conftest import MCD, WEB, add_prefix_route, allow_all_robots

POINT = QueryPoint("p1", 41.8800, -87.6300, "Exampleville")
LOCATOR = MCD / "locator_synthetic.json"
MENU = MCD / "menu_synthetic.json"
ITEMS = ["big_mac", "big_mac_meal", "quarter_pounder_cheese", "mcchicken"]


@pytest.fixture
def db(tmp_path):
    s = Storage(tmp_path / "db")
    yield s
    s.close()


def adapter(settings, **kw):
    return McDonaldsAdapter(None, settings, **kw)


def run(settings, db, points=(POINT,), items=ITEMS, **kw):
    a = adapter(settings, **kw)
    r = Runner(a, db, RunOptions(items=list(items)))
    return r, r.run_points(list(points), mode="test")


# --------------------------------------------------------------------------- locator parser
def test_registered():
    assert "mcdonalds" in available() and get_adapter_class("mcdonalds") is McDonaldsAdapter
    assert McDonaldsAdapter.conduct.terms_verified is False and McDonaldsAdapter.conduct.live_default_enabled is False


def test_parse_locator_fixture():
    stores = parse_locator_json(json.loads(LOCATOR.read_text()))
    assert [s.store_id for s in stores] == ["SYN-1001", "SYN-1002", "SYN-1003", "SYN-9999"]
    s1 = stores[0]
    assert (s1.lat, s1.lon) == (41.8810, -87.6310)  # GeoJSON order is [lon, lat]
    assert s1.reported_distance_km == pytest.approx(0.09 * 1.609344)
    assert s1.is_open is True and stores[1].is_open is False and "DRIVETHRU" in s1.services
    assert s1.address.startswith("100 Example St") and s1.state == "IL" and s1.postal_code == "60601"


def test_parse_locator_edge_cases():
    feat = {"geometry": {"coordinates": [-87.6, 41.8]}, "properties": {}}
    s = parse_locator_json({"features": [feat]})[0]
    assert s.store_id == "geo:41.80000,-87.60000" and s.extra["synthetic_id"]
    bad = {"geometry": {"coordinates": [0, 0]}, "properties": {}}
    assert parse_locator_json({"features": [bad]}) == []
    hand = {"stores": [{"store_id": "H1", "lat": 41.0, "lon": -87.0, "name": "X"}, {"store_id": "", "lat": 1, "lon": 1}]}
    assert [s.store_id for s in parse_locator_json(hand)] == ["H1"]
    for junk in ([], {"nothing": 1}):
        with pytest.raises(ValueError):
            parse_locator_json(junk)


# --------------------------------------------------------------------------- the happy path
def test_end_to_end_big_mac_from_saved_files(settings, db):
    r, rep = run(settings, db, locator_file=LOCATOR, menu_file=MENU)
    by = {o.item_id: o for o in rep.observations}
    bm = by["big_mac"]
    assert bm.status is Status.OK and bm.price == Decimal("5.99") and bm.item_name_listed == "Big Mac®"
    assert bm.store_id == "SYN-1001" and bm.price_scope == "sandwich" and bm.channel is Channel.PICKUP
    assert bm.tax_inclusive is False and bm.includes_delivery_markup is False
    assert bm.observed_at.isoformat() == "2025-03-01T15:00:00+00:00"
    assert bm.price_source == "manual_capture" and Flag.MANUAL_SOURCE in bm.flags
    assert bm.distance_km == pytest.approx(0.14, abs=0.02) and bm.is_usable()
    meal = by["big_mac_meal"]
    assert meal.price == Decimal("9.99") and meal.price_scope == "meal" and meal.item_name_listed == "Big Mac® Meal"
    assert by["quarter_pounder_cheese"].price == Decimal("6.49") and by["mcchicken"].price == Decimal("2.79")
    assert rep.usable == 4 and rep.inserted == 4 and not rep.aborted
    # near misses were noted on the sandwich observation
    assert "Double Big Mac" in bm.status_detail and Flag.REJECTED_NEAR_MATCH in bm.flags


def test_traceability_raw_response_matches_stored_row(settings, db):
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=MENU)
    o = rep.observations[0]
    raw = db.raw_path(o.raw_ref)
    assert raw.read_bytes() == MENU.read_bytes()
    row = db.rows()[0]
    assert row["raw_sha256"] == o.raw_ref and row["source_url"].startswith("file://")
    assert db.verify() == (2, [])  # menu file + locator response


def test_rerun_is_idempotent(settings, db):
    run(settings, db, locator_file=LOCATOR, menu_file=MENU)
    n = db.count()
    _, rep2 = run(settings, db, locator_file=LOCATOR, menu_file=MENU)
    assert rep2.inserted == 0 and rep2.duplicates == len(ITEMS) and db.count() == n


def test_new_capture_time_is_a_new_observation_and_change_is_flagged(settings, db, tmp_path):
    run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=MENU)
    later = json.loads(MENU.read_text())
    later["captured_at"] = "2025-06-01T15:00:00Z"
    for it in later["items"]:
        if it["name"] == "Big Mac®":
            it["price"] = 10.49  # +75%: suspicious jump at a fixed store
    f = tmp_path / "later.json"
    f.write_text(json.dumps(later))
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=f)
    o = rep.observations[0]
    assert rep.inserted == 1 and db.count() == 2
    assert Flag.BIG_CHANGE in o.flags and Flag.PRICE_UNUSUAL in o.flags  # flagged, not dropped


# --------------------------------------------------------------------------- near misses, conflicts, errors
def test_only_lookalikes_is_item_unavailable_with_reason(settings, db):
    _, rep = run(settings, db, items=["big_mac", "big_mac_meal"], locator_file=LOCATOR,
                 menu_file=MCD / "menu_double_only_synthetic.json")
    bm, meal = rep.observations
    assert bm.status is Status.ITEM_UNAVAILABLE and bm.price is None
    assert "Double Big Mac" in bm.status_detail and "Bacon Big Mac" in bm.status_detail
    assert Flag.REJECTED_NEAR_MATCH in bm.flags
    assert meal.status is Status.OK and meal.price == Decimal("9.99")  # the meal is its own item


def test_conflicting_prices_are_ambiguous_not_guessed(settings, db):
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=MCD / "menu_conflict_synthetic.json")
    o = rep.observations[0]
    assert o.status is Status.AMBIGUOUS and o.price is None and "5.99" in o.status_detail and "4.99" in o.status_detail


def test_menu_for_a_different_store_is_rejected(settings, db):
    near_1003 = QueryPoint("p2", 41.8695, -87.6495)
    _, rep = run(settings, db, points=[near_1003], items=["big_mac"], locator_file=LOCATOR, menu_file=MENU)
    o = rep.observations[0]
    assert o.store_id == "SYN-1003" and o.status is Status.PARSE_ERROR and "SYN-1001" in o.status_detail


def test_no_price_source_still_identifies_the_store(settings, db):
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR)
    o = rep.observations[0]
    assert o.status is Status.NO_PRICE_SOURCE and o.price is None and o.store_id == "SYN-1001"
    assert "no permitted automated price source" in o.status_detail
    assert rep.usable == 0
    # idempotent too: timestamp comes from the locator evidence, not the wall clock
    _, rep2 = run(settings, db, items=["big_mac"], locator_file=LOCATOR)
    assert rep2.inserted == 0


def test_far_point_has_no_store(settings, db):
    _, rep = run(settings, db, points=[QueryPoint("far", 40.0, -100.0)], items=["big_mac"], locator_file=LOCATOR, menu_file=MENU)
    o = rep.observations[0]
    assert o.status is Status.NO_STORE and Flag.STORE_FAR in o.flags and o.price is None


def test_retailer_order_disagreement_is_flagged_and_nearest_wins(settings, db, tmp_path):
    data = json.loads(LOCATOR.read_text())
    data["features"] = [data["features"][2], data["features"][0], data["features"][1]]  # retailer lists 1003 first
    f = tmp_path / "unordered.json"
    f.write_text(json.dumps(data))
    _, rep = run(settings, db, items=["big_mac"], locator_file=f, menu_file=MENU)
    o = rep.observations[0]
    assert o.store_id == "SYN-1001" and Flag.RETAILER_ORDER_DISAGREES in o.flags and o.status is Status.OK


def test_corrupt_locator_and_menu_become_parse_errors(settings, db, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("<html>not json</html>")
    _, rep = run(settings, db, items=["big_mac"], locator_file=bad, menu_file=MENU)
    assert rep.observations[0].status is Status.PARSE_ERROR and "not JSON" in rep.observations[0].status_detail
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=bad)
    assert rep.observations[0].status is Status.PARSE_ERROR


def test_html_menu_with_heuristic_parse_is_flagged(settings, db):
    menu = MCD / "menu_textpairs_synthetic.html"
    _, rep = run(settings, db, items=["big_mac"], locator_file=LOCATOR, menu_file=menu)
    o = rep.observations[0]
    assert o.status is Status.OK and o.price == Decimal("6.29") and Flag.HEURISTIC_PARSE in o.flags
    assert Flag.TAX_UNKNOWN in o.flags  # nothing told us the tax basis: flagged, not assumed


# --------------------------------------------------------------------------- live path with a fake network
def live_adapter(make_client, transport):
    allow_all_robots(transport, "https://www.mcdonalds.com")
    return McDonaldsAdapter(make_client())


def test_blocked_locator_is_recorded_and_stops_after_two(make_client, transport, settings, db):
    a = live_adapter(make_client, transport)
    add_prefix_route(transport, LOCATOR_API, 403, (WEB / "access_denied_synthetic.html").read_text(),
                     {"content-type": "text/html"})
    pts = [QueryPoint(f"p{i}", 41.88 + i * 0.01, -87.63) for i in range(5)]
    rep = Runner(a, db, RunOptions(items=["big_mac"])).run_points(pts)
    assert [o.status for o in rep.observations] == [Status.BLOCKED, Status.BLOCKED]
    assert rep.aborted and "consecutive blocked" in rep.abort_reason and rep.points == 2
    assert sum(1 for u in transport.urls() if u.startswith(LOCATOR_API)) == 2  # no hammering
    assert "403" in rep.observations[0].status_detail


def test_robots_disallow_refuses_and_aborts_batch(make_client, transport, settings, db):
    transport.add("https://www.mcdonalds.com/robots.txt", 200, "User-agent: *\nDisallow: /googleappsv2/\n",
                  {"content-type": "text/plain"})
    a = McDonaldsAdapter(make_client())
    pts = [QueryPoint(f"p{i}", 41.88 + i * 0.01, -87.63) for i in range(3)]
    rep = Runner(a, db, RunOptions(items=["big_mac"])).run_points(pts)
    assert rep.points == 1 and rep.aborted and rep.refused and "REFUSED by robots.txt" in rep.refused[0]
    assert rep.observations[0].status is Status.ROBOTS_DISALLOWED
    assert transport.urls() == ["https://www.mcdonalds.com/robots.txt"]  # the locator was never requested


def test_live_locator_success_then_cached_rerun_is_idempotent(make_client, transport, settings, db):
    a = live_adapter(make_client, transport)
    add_prefix_route(transport, LOCATOR_API, 200, LOCATOR.read_bytes(), {"content-type": "application/json"})
    r1 = Runner(a, db, RunOptions(items=["big_mac"])).run_points([POINT])
    o = r1.observations[0]
    assert o.status is Status.NO_PRICE_SOURCE and o.store_id == "SYN-1001" and not o.from_cache
    n_calls = len(transport.calls)
    r2 = Runner(a, db, RunOptions(items=["big_mac"])).run_points([POINT])
    assert r2.observations[0].from_cache and r2.inserted == 0 and len(transport.calls) == n_calls


def test_html_instead_of_json_from_locator_is_parse_error(make_client, transport, db):
    a = live_adapter(make_client, transport)
    add_prefix_route(transport, LOCATOR_API, 200, "<html><body>SPA shell</body></html>", {"content-type": "text/html"})
    rep = Runner(a, db, RunOptions(items=["big_mac"])).run_points([POINT])
    assert rep.observations[0].status is Status.PARSE_ERROR and "not JSON" in rep.observations[0].status_detail


def test_dry_run_plans_without_network(make_client, transport, settings, db):
    a = McDonaldsAdapter(make_client())
    lines = Runner(a, None, RunOptions(items=["big_mac"])).dry_run([POINT], a.fetcher)
    text = "\n".join(lines)
    assert LOCATOR_API in text and "NOT CACHED" in text and "NO PRICE REQUEST WILL BE MADE" in text
    assert transport.calls == []


# --------------------------------------------------------------------------- feed (hand-entered / licensed)
def test_feed_validation(tmp_path):
    f = tmp_path / "f.csv"
    f.write_text("store_id,item_name\nX,Big Mac\n")
    with pytest.raises(FeedError, match="missing required"):
        read_feed(f)
    f.write_text("store_id,item_name,price,captured_at_utc\nX,Big Mac,five,2025-01-01T00:00:00Z\n")
    with pytest.raises(FeedError, match="cannot parse price"):
        read_feed(f)
    f.write_text("store_id,item_name,price,captured_at_utc,channel\nX,Big Mac,5,2025-01-01T00:00:00Z,teleport\n")
    with pytest.raises(FeedError):
        read_feed(f)


def test_feed_as_finder_and_price_source_uses_latest_row(settings, db):
    _, rep = run(settings, db, items=["big_mac"], feed=MCD / "feed_synthetic.csv", price_label="manual_capture")
    o = rep.observations[0]
    assert o.store_id == "SYN-1001" and o.price == Decimal("6.29")  # latest capture (April), not January
    assert o.observed_at.isoformat() == "2025-04-10T16:00:00+00:00"


def test_import_csv_records_every_capture_and_supports_a_panel(settings, db):
    feed = CsvFeed(MCD / "feed_synthetic.csv", "mcdonalds")
    runner = Runner(adapter(settings), db, RunOptions(items=["big_mac"]))
    rep = import_feed(runner, feed, db)
    assert rep.inserted == 4 and rep.usable == 4
    assert import_feed(Runner(adapter(settings), db, RunOptions(items=["big_mac"])), feed, db).inserted == 0
    rows = db.rows(item_id="big_mac")
    rel = panel.matched_store_relatives(rows, "big_mac", ("2025-01-01", "2025-02-01"), ("2025-04-01", "2025-05-01"))
    assert rel[("mcdonalds", "SYN-1001")][2] == pytest.approx(6.29 / 5.99)
    assert rel[("mcdonalds", "SYN-1003")][2] == pytest.approx(5.59 / 5.49)
    assert 1.0 < panel.jevons([v[2] for v in rel.values()]) < 1.05
    assert all(r["query_city"] == "Exampleville" for r in rows)
    assert db.verify()[1] == []


# --------------------------------------------------------------------------- OSM / store list finders
def test_overpass_parse_and_query_validation():
    stores = parse_overpass(json.loads((WEB / "overpass_synthetic.json").read_text()), "mcdonalds")
    assert [s.store_id for s in stores] == ["osm:node/111", "osm:way/222"]  # null-island element dropped
    assert stores[0].services == ["drive_through"] and stores[0].address.startswith("100 Example St")
    assert (stores[1].lat, stores[1].lon) == (41.8705, -87.6498)  # way -> centre point
    with pytest.raises(ValueError):
        OverpassStoreFinder(None, "x", brand_wikidata="Q1; drop")
    with pytest.raises(ValueError):
        OverpassStoreFinder(None, "x", name_regex='a"b')


def test_overpass_finder_via_polite_client(make_client, transport):
    allow_all_robots(transport, "https://overpass-api.de")
    f = OverpassStoreFinder(make_client(), "mcdonalds", brand_wikidata="Q38076")
    q = f.query(41.88, -87.63, 5)
    assert 'brand:wikidata"="Q38076"' in q and "around:5000,41.880000,-87.630000" in q
    add_prefix_route(transport, "https://overpass-api.de/api/interpreter", 200, (WEB / "overpass_synthetic.json").read_bytes(),
                     {"content-type": "application/json"})
    res = f.find(41.88, -87.63, 5, 10)
    assert res.status is Status.OK and res.stores[0].store_id == "osm:node/111"


def test_store_list_finder(tmp_path):
    res = StoreListFinder(MCD / "stores_synthetic.csv", "mcdonalds").find(41.88, -87.63, 25, 10)
    assert [s.store_id for s in res.stores] == ["SYN-1001", "SYN-1003"]  # radius filter drops SYN-9999
    assert StoreListFinder(MCD / "stores_synthetic.csv", "mcdonalds").find(10, 10, 5, 3).status is Status.NO_STORE


def test_adapter_options_unknown_item_fails_early(settings, db):
    with pytest.raises(KeyError):
        Runner(adapter(settings), db, RunOptions(items=["not_an_item"]))


def test_hand_captured_prices_link_to_archived_evidence(settings, db, tmp_path):
    (tmp_path / "shot1.png").write_bytes(b"\x89PNG synthetic screenshot bytes")
    f = tmp_path / "feed.csv"
    f.write_text(
        "store_id,store_lat,store_lon,item_name,price,channel,tax_inclusive,captured_at_utc,evidence_file\n"
        "H1,41.88,-87.63,Big Mac,6.10,pickup,no,2025-05-01T12:00:00Z,shot1.png\n"
    )
    runner = Runner(adapter(settings), db, RunOptions(items=["big_mac"]))
    rep = import_feed(runner, CsvFeed(f, "mcdonalds"), db)
    o = rep.observations[0]
    assert o.status is Status.OK and o.evidence_ref and o.evidence_ref != o.raw_ref
    assert db.raw_path(o.evidence_ref).read_bytes() == b"\x89PNG synthetic screenshot bytes"
    assert db.rows()[0]["evidence_sha256"] == o.evidence_ref and db.verify()[1] == []
    f.write_text(f.read_text().replace("shot1.png", "missing.png"))
    with pytest.raises(FeedError, match="unreadable"):
        import_feed(Runner(adapter(settings), db, RunOptions(items=["big_mac"])), CsvFeed(f, "mcdonalds"), db)
