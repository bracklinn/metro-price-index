"""Append-only storage, raw archive integrity, quality flags, panel helpers."""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from menu_scraper import panel
from menu_scraper.catalog import CATALOG
from menu_scraper.models import Channel, Flag, PriceObservation, Status, iso_utc, parse_iso_utc
from menu_scraper.quality import change_flag, channel_flags, price_flags, stale_flag
from menu_scraper.storage import EXPORT_COLUMNS, Storage

T0 = datetime(2025, 3, 1, 15, 0, tzinfo=timezone.utc)


def obs(price="5.99", *, store="S1", when=T0, status=Status.OK, channel=Channel.PICKUP, flags=(), raw="", item="big_mac",
        city="Metropolis", **kw) -> PriceObservation:
    return PriceObservation(
        retailer="mcdonalds", store_id=store, query_lat=41.88, query_lon=-87.63, item_id=item, item_name_listed="Big Mac",
        price=None if price is None else Decimal(price), currency="USD", channel=channel, tax_inclusive=False,
        includes_delivery_markup=False, observed_at=when, source_url="file:///x", raw_ref=raw, adapter="mcdonalds",
        adapter_version="t", parser_version="t", status=status, query_id="q1", query_city=city, flags=list(flags), **kw)


@pytest.fixture
def st(tmp_path):
    s = Storage(tmp_path / "d")
    yield s
    s.close()


def test_insert_is_idempotent_but_new_observation_time_is_new_row(st):
    assert st.add(obs()) is True
    assert st.add(obs()) is False  # identical re-run
    assert st.add(obs(when=T0 + timedelta(days=1))) is True  # same price, new visit: informative
    assert st.add(obs("6.19")) is True
    assert st.count() == 3


def test_observations_are_append_only(st):
    st.add(obs())
    st.archive_raw(b"x", url="https://x/", status=200, fetched_at=T0)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("UPDATE observations SET price = 1.0")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("DELETE FROM observations")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("UPDATE raw_responses SET size = 0")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("DELETE FROM raw_fetches")
    assert st.count() == 1


def test_raw_archive_is_content_addressed_and_verifiable(st):
    sha = st.archive_raw(b'{"a": 1}', url="https://x/y", status=200, content_type="application/json", fetched_at=T0)
    sha2 = st.archive_raw(b'{"a": 1}', url="https://x/y", status=200, content_type="application/json",
                          fetched_at=T0 + timedelta(hours=1), from_cache=True)
    assert sha == sha2 and st.count("raw_responses") == 1 and st.count("raw_fetches") == 2
    p = st.raw_path(sha)
    assert p.suffix == ".json" and p.read_bytes() == b'{"a": 1}'
    st.add(obs(raw=sha))
    n, problems = st.verify()
    assert n == 1 and problems == []
    p.write_bytes(b"tampered")
    _, problems = st.verify()
    assert any("hash mismatch" in x for x in problems)


def test_verify_reports_dangling_reference(st):
    st.add(obs(raw="f" * 64))
    _, problems = st.verify()
    assert any("missing raw" in x for x in problems)


def test_latest_price(st):
    st.add(obs("5.00", when=T0))
    st.add(obs("5.50", when=T0 + timedelta(days=30)))
    st.add(obs("9.99", when=T0 + timedelta(days=60), status=Status.PARSE_ERROR))  # ignored: not ok
    price, when = st.latest_price("mcdonalds", "S1", "big_mac", "pickup", "sandwich")
    assert (price, when) == (5.5, iso_utc(T0 + timedelta(days=30)))
    assert st.latest_price("mcdonalds", "S1", "big_mac", "pickup", "sandwich", before=T0 + timedelta(days=1))[0] == 5.0
    assert st.latest_price("mcdonalds", "NOPE", "big_mac", "pickup", "sandwich") is None


def test_export_csv_is_tidy_and_marks_usable(st, tmp_path):
    st.add(obs("5.99", store="A"))
    st.add(obs("6.10", store="B", channel=Channel.DELIVERY_THIRD_PARTY, flags=[Flag.THIRD_PARTY_CHANNEL, Flag.DELIVERY_MARKUP]))
    st.add(obs("0.59", store="C", flags=[Flag.PRICE_OUT_OF_BOUNDS]))
    st.add(obs(None, store="D", status=Status.NO_PRICE_SOURCE))
    out = tmp_path / "o.csv"
    assert st.export_csv(out) == 4
    rows = list(csv.DictReader(open(out)))
    assert list(rows[0].keys()) == EXPORT_COLUMNS
    by = {r["store_id"]: r for r in rows}
    assert by["A"]["usable"] == "1" and by["A"]["price"] == "5.99" and by["A"]["observed_at_utc"] == "2025-03-01T15:00:00Z"
    assert by["B"]["usable"] == "0" and by["C"]["usable"] == "0" and by["D"]["usable"] == "0"
    assert st.export_csv(out, usable_only=True) == 1
    assert st.export_csv(out, usable_only=True, include_delivery=True) == 2
    n = st.conn.execute("SELECT COUNT(*) FROM v_usable_prices").fetchone()[0]
    assert n == 1  # the SQL view applies the same default exclusion rules


def test_obs_key_depends_on_what_matters():
    a = obs()
    assert a.obs_key() == obs().obs_key()
    assert a.obs_key() != obs(when=T0 + timedelta(seconds=1)).obs_key()
    assert a.obs_key() != obs(store="S2").obs_key()
    assert a.obs_key() != obs(raw="abc").obs_key()
    assert a.obs_key() != obs(channel=Channel.IN_STORE).obs_key()


def test_time_roundtrip_utc():
    assert iso_utc(T0) == "2025-03-01T15:00:00Z"
    assert parse_iso_utc("2025-03-01T15:00:00Z") == T0
    assert parse_iso_utc("2025-03-01T10:00:00-05:00") == T0
    assert parse_iso_utc("2025-03-01T15:00:00") == T0  # naive treated as UTC


# --------------------------------------------------------------------------- quality
def test_price_bounds_flags():
    bm = CATALOG.get("big_mac")
    assert price_flags(bm, Decimal("5.99")) == []
    assert price_flags(bm, Decimal("0.59")) == [Flag.PRICE_OUT_OF_BOUNDS]
    assert price_flags(bm, Decimal("40")) == [Flag.PRICE_OUT_OF_BOUNDS]
    assert price_flags(bm, Decimal("10.50")) == [Flag.PRICE_UNUSUAL]
    assert price_flags(bm, None) == []


def test_channel_and_tax_flags():
    assert channel_flags(Channel.PICKUP, False, False) == []
    assert Flag.TAX_UNKNOWN in channel_flags(Channel.PICKUP, None, False)
    f = channel_flags(Channel.DELIVERY_THIRD_PARTY, False, None)
    assert Flag.THIRD_PARTY_CHANNEL in f and Flag.DELIVERY_MARKUP in f
    assert channel_flags(Channel.DELIVERY_FIRST_PARTY, False, False) == []


def test_stale_and_change_flags():
    assert stale_flag(True, 13 * 3600) == [Flag.STALE_CACHE]
    assert stale_flag(True, 60) == [] and stale_flag(False, 10**6) == []
    assert change_flag(Decimal("8.00"), Decimal("5.99")) == [Flag.BIG_CHANGE]
    assert change_flag(Decimal("6.19"), Decimal("5.99")) == []
    assert change_flag(Decimal("6"), None) == []


def test_usable_semantics():
    assert obs().is_usable()
    assert not obs(flags=[Flag.STALE_CACHE]).is_usable()
    assert not obs(price=None).is_usable()
    d = obs(flags=[Flag.THIRD_PARTY_CHANNEL])
    assert not d.is_usable() and d.is_usable(include_delivery=True)


# --------------------------------------------------------------------------- panel
def _rows(st):
    return st.rows(item_id="big_mac")


def test_matched_store_index_and_fixed_store_set(st):
    jan, apr = T0 - timedelta(days=60), T0 + timedelta(days=40)
    st.add(obs("5.00", store="A", when=jan)); st.add(obs("5.50", store="A", when=apr))
    st.add(obs("6.00", store="B", when=jan)); st.add(obs("6.60", store="B", when=apr))
    st.add(obs("7.00", store="C", when=jan))  # only observed once: not in the matched set
    st.add(obs("9.00", store="D", when=apr))
    rows = _rows(st)
    assert panel.fixed_store_set(rows, "big_mac") == [("mcdonalds", "A"), ("mcdonalds", "B")]
    base = (iso_utc(jan - timedelta(days=1)), iso_utc(jan + timedelta(days=1)))
    cur = (iso_utc(apr - timedelta(days=1)), iso_utc(apr + timedelta(days=1)))
    rel = panel.matched_store_relatives(rows, "big_mac", base, cur)
    assert set(rel) == {("mcdonalds", "A"), ("mcdonalds", "B")}
    assert rel[("mcdonalds", "A")][2] == pytest.approx(1.10)
    assert panel.jevons([v[2] for v in rel.values()]) == pytest.approx(1.10)
    assert panel.jevons([]) is None


def test_panel_ignores_unusable_rows(st):
    st.add(obs("5.00", store="A", when=T0))
    st.add(obs("99", store="A", when=T0 + timedelta(days=1), flags=[Flag.PRICE_OUT_OF_BOUNDS]))
    assert panel.fixed_store_set(_rows(st), "big_mac", min_observations=2) == []


def test_city_summary_uses_latest_per_store(st):
    st.add(obs("5.00", store="A", city="X", when=T0)); st.add(obs("5.50", store="A", city="X", when=T0 + timedelta(days=9)))
    st.add(obs("7.00", store="B", city="X")); st.add(obs("6.00", store="C", city="Y"))
    s = panel.city_summary(_rows(st), "big_mac")
    assert s["X"]["n_stores"] == 2 and s["X"]["median"] == pytest.approx(6.25) and s["Y"]["median"] == 6.0
