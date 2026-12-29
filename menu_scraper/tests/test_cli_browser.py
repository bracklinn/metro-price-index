"""CLI behaviour (offline) and the optional browser fetcher's guard rails."""

from __future__ import annotations

import csv
import sqlite3
import sys

import pytest

from menu_scraper.browser import BrowserFetcher, BrowserUnavailable, subrequest_allowed
from menu_scraper.cli import (EXIT_NOT_ACKNOWLEDGED, EXIT_OK, EXIT_REFUSED, EXIT_USAGE, main)
from menu_scraper.polite import RobotsDisallowed
from menu_scraper.robots import RobotsDecision
from menu_scraper.transport import RawResponse

from .conftest import MCD, WEB, FakeTransport

LOC, MENU = str(MCD / "locator_synthetic.json"), str(MCD / "menu_synthetic.json")


def base(tmp_path, *extra):
    return ["--data-dir", str(tmp_path / "d"), *extra]


def run_cmd(tmp_path, mode, *extra):
    return main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--lat", "41.88",
                 "--lon", "-87.63", "--mode", mode, *extra])


def test_dry_run_default_is_safe(tmp_path, capsys):
    rc = main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--lat", "41.88", "--lon", "-87.63"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK and "DRY RUN" in out and "NO PRICE REQUEST WILL BE MADE" in out
    assert "MenuPriceResearchBot" in out  # shows the honest UA that would be used
    assert not (tmp_path / "d").exists()  # nothing written, not even a log file


def test_live_requires_explicit_acknowledgement(tmp_path, capsys):
    rc = run_cmd(tmp_path, "live")
    err = capsys.readouterr().err
    assert rc == EXIT_NOT_ACKNOWLEDGED and "--acknowledge-terms" in err and "terms verified=False" in err
    assert not (tmp_path / "d" / "observations.sqlite").exists()


def test_offline_run_writes_and_rerun_dedupes(tmp_path, capsys):
    args = ("--locator-file", LOC, "--menu-file", MENU)
    assert run_cmd(tmp_path, "offline", *args) == EXIT_OK
    out = capsys.readouterr().out
    assert "5.99 USD" in out and "1 new" in out and "SYN-1001" in out
    assert run_cmd(tmp_path, "offline", *args) == EXIT_OK
    assert "0 new, 1 duplicate" in capsys.readouterr().out
    n = sqlite3.connect(tmp_path / "d" / "observations.sqlite").execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert n == 1


def test_offline_mode_never_networks_even_for_live_locator(tmp_path, capsys):
    rc = run_cmd(tmp_path, "offline")  # no saved files: the live locator would be needed
    out = capsys.readouterr().out
    assert "fetch_error" in out and "offline mode" in out and rc != EXIT_OK  # no usable data, no network


def test_export_verify_and_panel_commands(tmp_path, capsys):
    run_cmd(tmp_path, "offline", "--locator-file", LOC, "--menu-file", MENU)
    out_csv = tmp_path / "o.csv"
    assert main(["export", *base(tmp_path), "--out", str(out_csv), "--usable-only"]) == EXIT_OK
    rows = list(csv.DictReader(open(out_csv)))
    assert len(rows) == 1 and rows[0]["price"] == "5.99" and rows[0]["usable"] == "1"
    capsys.readouterr()
    assert main(["verify", *base(tmp_path)]) == EXIT_OK
    assert "problems: 0" in capsys.readouterr().out
    assert main(["panel", *base(tmp_path), "--item", "big_mac"]) == EXIT_OK


def test_import_csv_command(tmp_path, capsys):
    f = str(MCD / "feed_synthetic.csv")
    assert main(["import-csv", *base(tmp_path), "--retailer", "mcdonalds", "--file", f, "--item", "big_mac"]) == EXIT_OK
    assert "4 new" in capsys.readouterr().out
    assert main(["import-csv", *base(tmp_path), "--retailer", "mcdonalds", "--file", f, "--item", "big_mac"]) == EXIT_OK
    assert "0 new" in capsys.readouterr().out


def test_robots_check_offline_file(tmp_path, capsys):
    rf = str(WEB / "robots_synthetic.txt")
    rc = main(["robots-check", "--url", "https://x.example/menu-internal/a", "--robots-file", rf])
    assert rc == EXIT_REFUSED and "DISALLOWED" in capsys.readouterr().out
    assert main(["robots-check", "--url", "https://x.example/ok", "--robots-file", rf]) == EXIT_OK
    assert main(["robots-check", "--url", "https://x.example/ok"]) == EXIT_USAGE  # needs --live or a file


def test_probe_and_geocode_refuse_without_ack(tmp_path):
    assert main(["probe", *base(tmp_path), "--url", "https://x.example/"]) == EXIT_NOT_ACKNOWLEDGED
    assert main(["geocode", *base(tmp_path), "--address", "1 Main St"]) == EXIT_NOT_ACKNOWLEDGED


def test_sample_points_command(tmp_path, capsys):
    out = tmp_path / "pts.csv"
    assert main(["sample-points", "--city", "Metropolis", "--lat", "40", "--lon", "-90", "--n", "7", "--out", str(out)]) == EXIT_OK
    assert len(list(csv.DictReader(open(out)))) == 7
    rc = main(["batch", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--points", str(out)])
    text = capsys.readouterr().out
    assert rc == EXIT_OK and text.count("point metropolis-") == 7


def test_usage_errors(tmp_path):
    assert main(["run", *base(tmp_path), "--retailer", "nope", "--item", "big_mac", "--lat", "1", "--lon", "1"]) == EXIT_USAGE
    assert main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "nope", "--lat", "41", "--lon", "-87"]) == EXIT_USAGE
    assert main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--lat", "95", "--lon", "1"]) == EXIT_USAGE
    assert main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--lat", "41", "--lon", "-87",
                 "--min-delay", "0.2"]) == EXIT_USAGE


def test_min_delay_floor_message_is_shown(tmp_path, capsys):
    rc = main(["run", *base(tmp_path), "--retailer", "mcdonalds", "--item", "big_mac", "--lat", "41", "--lon", "-87",
               "--min-delay", "0.2"])
    assert rc == EXIT_USAGE and "refusing --min-delay below 1 second" in capsys.readouterr().err


def test_adapters_command_states_unverified(capsys):
    assert main(["adapters"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "mcdonalds" in out and "UNVERIFIED" in out and "big_mac" in out


# --------------------------------------------------------------------------- browser fetcher
def test_subrequest_policy():
    allow = lambda u: RobotsDecision(True, "ok")
    deny = lambda u: RobotsDecision(False, "robots says no")
    assert subrequest_allowed("https://www.shop.example/app.js", "script", "www.shop.example", allow) == (True, "ok")
    assert not subrequest_allowed("https://www.shop.example/app.js", "script", "www.shop.example", deny)[0]
    assert not subrequest_allowed("https://www.shop.example/x.png", "image", "www.shop.example", allow)[0]
    assert not subrequest_allowed("https://tracker.ads.example/t.js", "script", "www.shop.example", allow)[0]
    assert subrequest_allowed("https://cdn.shop.example/a.js", "script", "www.shop.example", allow)[0]  # same registrable domain
    assert not subrequest_allowed("ftp://x/y", "other", "x", allow)[0]
    assert subrequest_allowed("data:text/plain,hi", "other", "x", deny)[0]


def test_browser_unavailable_gives_install_hint(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    f = BrowserFetcher(settings)
    with pytest.raises(BrowserUnavailable, match="pip install playwright"):
        f._do_request("https://x.example/", {})


def test_browser_fetcher_obeys_same_policy_engine(settings):
    """Robots goes through plain HTTP, pages through the 'browser'; robots disallow stops it before the browser."""
    ft = FakeTransport()
    ft.add("https://js.example/robots.txt", 200, "User-agent: *\nDisallow: /blocked\n", {"content-type": "text/plain"})
    visited = []

    class Stub(BrowserFetcher):
        def _do_robots_request(self, url, headers):
            return ft.request("GET", url, headers, 1, 1)

        def _do_request(self, url, headers):
            visited.append(url)
            return RawResponse(200, {"content-type": "text/html"}, b"<html>rendered</html>", url)

    s = Stub(settings, sleep=lambda x: None)
    assert s.fetch("https://js.example/ok").text() == "<html>rendered</html>"
    with pytest.raises(RobotsDisallowed):
        s.fetch("https://js.example/blocked")
    assert visited == ["https://js.example/ok"]
    s.fetch("https://js.example/ok")  # cached: the same cache and rules as the plain client
    assert visited == ["https://js.example/ok"]
