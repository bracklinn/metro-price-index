"""Geography utilities and the pluggable geocoder."""

from __future__ import annotations

import json
import math
import pytest

from menu_scraper.geo import (haversine_km, pick_nearest, read_points_csv, sample_city_points,
                              valid_latlon, write_points_csv)
from menu_scraper.geocode import NominatimGeocoder, StaticGeocoder
from menu_scraper.models import Flag, Store

from .conftest import allow_all_robots

P = (41.8800, -87.6300)


def S(sid, lat, lon, **kw):
    return Store(retailer="r", store_id=sid, name=sid, address="", lat=lat, lon=lon, **kw)


def test_haversine_known_values():
    assert haversine_km(0, 0, 0, 0) == 0
    # New York City Hall -> Los Angeles City Hall is about 3,936 km
    d = haversine_km(40.7128, -74.0060, 34.0522, -118.2437)
    assert 3925 < d < 3950
    assert haversine_km(0, 0, 0, 1) == pytest.approx(111.195, abs=0.01)  # 1 degree of longitude at the equator
    assert haversine_km(*P, 41.8810, -87.6310) == haversine_km(41.8810, -87.6310, *P)


def test_valid_latlon():
    assert valid_latlon(41.0, -87.0)
    for bad in [(91, 0), (0, 181), (float("nan"), 1), (None, 1), ("x", 1), (0, 0)]:
        assert not valid_latlon(*bad)


def test_pick_nearest_ignores_retailer_order_and_flags_it():
    far, near = S("far", 41.90, -87.60), S("near", 41.8810, -87.6310)
    v = pick_nearest([far, near], *P)
    assert v.ok and v.store.store_id == "near"
    assert Flag.RETAILER_ORDER_DISAGREES in v.flags
    assert [s.store_id for s in v.ranked] == ["near", "far"]
    assert v.ranked[0].distance_km == pytest.approx(haversine_km(*P, 41.8810, -87.6310))


def test_pick_nearest_clean_when_retailer_order_agrees():
    v = pick_nearest([S("near", 41.8810, -87.6310), S("far", 41.90, -87.60)], *P)
    assert v.ok and v.flags == []


def test_pick_nearest_distance_mismatch_and_tie_and_far():
    s = S("a", 41.8810, -87.6310, reported_distance_km=25.0)
    assert Flag.DISTANCE_MISMATCH in pick_nearest([s], *P).flags
    ok = S("a", 41.8810, -87.6310, reported_distance_km=0.15)
    assert Flag.DISTANCE_MISMATCH not in pick_nearest([ok], *P).flags
    tie = pick_nearest([S("a", 41.8810, -87.6310), S("b", 41.88101, -87.63101)], *P)
    assert Flag.NEAR_TIE in tie.flags and tie.ok
    far = pick_nearest([S("far", 42.3, -87.9)], *P, max_km=25)
    assert not far.ok and Flag.STORE_FAR in far.flags and far.store.store_id == "far"


def test_pick_nearest_drops_bad_coordinates_and_dupes():
    v = pick_nearest([S("bad", 0, 0), S("ok", 41.881, -87.631), S("ok", 41.9, -87.6)], *P)
    assert v.store.store_id == "ok" and len(v.ranked) == 1 and any("bad" in n for n in v.notes)
    assert not pick_nearest([], *P).ok


def test_only_open_option():
    closed_near = S("near", 41.8810, -87.6310, is_open=False)
    open_far = S("far", 41.90, -87.60, is_open=True)
    assert pick_nearest([closed_near, open_far], *P, only_open=True).store.store_id == "far"


@pytest.mark.parametrize("method", ["sunflower", "random", "grid"])
def test_sampled_points_within_radius_and_reproducible(method):
    a = sample_city_points("St. Louis", 38.627, -90.199, 10.0, 25, method=method, seed=7)
    b = sample_city_points("St. Louis", 38.627, -90.199, 10.0, 25, method=method, seed=7)
    assert a == b and len(a) >= 10
    assert all(haversine_km(38.627, -90.199, p.lat, p.lon) <= 10.0 + 1e-6 for p in a)
    assert a[0].point_id.startswith("st-louis-")
    assert len({p.point_id for p in a}) == len(a)


def test_random_sampling_depends_on_seed():
    a = sample_city_points("X", 40, -100, 5, 10, method="random", seed=1)
    b = sample_city_points("X", 40, -100, 5, 10, method="random", seed=2)
    assert a != b


def test_sunflower_is_area_uniform():
    pts = sample_city_points("X", 40, -100, 10, 400, method="sunflower")
    inner = sum(1 for p in pts if haversine_km(40, -100, p.lat, p.lon) <= 5.0)
    assert 90 <= inner <= 110  # half the radius holds a quarter of the area


def test_points_csv_roundtrip(tmp_path):
    pts = sample_city_points("Metropolis", 40, -90, 5, 5)
    f = tmp_path / "p.csv"
    write_points_csv(f, pts)
    back = read_points_csv(f)
    assert [(p.point_id, p.city) for p in back] == [(p.point_id, p.city) for p in pts]
    assert all(math.isclose(a.lat, b.lat) for a, b in zip(pts, back))


def test_read_points_rejects_bad_rows(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("lat,lon\n41.0,-87.0\n95.0,-87.0\n")
    with pytest.raises(ValueError):
        read_points_csv(f)
    g = tmp_path / "q.csv"
    g.write_text("latitude,longitude\n1,2\n")
    with pytest.raises(ValueError):
        read_points_csv(g)


# ----------------------------------------------------------------------------- geocoders
def test_nominatim_polite_and_cached(make_client, transport, clock):
    origin = "https://nominatim.openstreetmap.org"
    allow_all_robots(transport, origin)
    # Build the exact URL the client will request (sorted params, urlencode):
    from menu_scraper.polite import with_params
    exact = with_params(f"{origin}/search", {"q": "1 Main St", "format": "jsonv2", "limit": 1, "countrycodes": "us"})
    transport.add(exact, 200, json.dumps([{"lat": "41.88", "lon": "-87.63", "display_name": "1 Main St", "importance": 0.5}]),
                  {"content-type": "application/json"})
    c = make_client(host_delays={})
    g = NominatimGeocoder(c)
    r = g.geocode("1 Main St")
    assert (r.lat, r.lon) == (41.88, -87.63) and r.source == "nominatim"
    assert g.geocode("1 Main St").lat == 41.88
    assert transport.count(exact) == 1  # second call came from the cache
    assert c.limiter.delay("nominatim.openstreetmap.org") >= 1.0  # policy floor even if misconfigured
    assert "TestBot" in transport.calls[-1][1]["User-Agent"]  # identifying UA


def test_nominatim_no_result_returns_none(make_client, transport):
    origin = "https://nominatim.openstreetmap.org"
    allow_all_robots(transport, origin)
    from menu_scraper.polite import with_params
    exact = with_params(f"{origin}/search", {"q": "nowhere", "format": "jsonv2", "limit": 1, "countrycodes": "us"})
    transport.add(exact, 200, "[]", {"content-type": "application/json"})
    assert NominatimGeocoder(make_client()).geocode("nowhere") is None


def test_static_geocoder_and_csv(tmp_path):
    g = StaticGeocoder({"1 Main St": (41.0, -87.0)})
    assert g.geocode(" 1 MAIN st ").lat == 41.0 and g.geocode("x") is None
    f = tmp_path / "a.csv"
    f.write_text("address,lat,lon\n2 Oak Ave,40.5,-80.5\n")
    assert StaticGeocoder.from_csv(f).geocode("2 oak ave").lon == -80.5
