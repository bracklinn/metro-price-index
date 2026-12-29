"""Command line interface: ``python -m menu_scraper <command>``."""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence

from . import __version__
from .adapters import available, get_adapter_class, load_plugin
from .adapters.sources import FeedError
from .catalog import CATALOG
from .config import Settings
from .geo import QueryPoint, read_points_csv, require_latlon, sample_city_points, write_points_csv
from .models import Channel, parse_iso_utc
from .polite import FetchError, PoliteClient, RobotsDisallowed
from .robots import RobotsRules
from .runner import RunOptions, Runner, RunReport, import_feed
from .storage import Storage

log = logging.getLogger("menu_scraper.cli")

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED, EXIT_NOT_ACKNOWLEDGED, EXIT_NO_DATA = 0, 1, 2, 3, 4, 5


# ---------------------------------------------------------------------------
def _setup_logging(data_dir: Path, verbose: bool, to_file: bool = True) -> None:
    root = logging.getLogger("menu_scraper")
    root.handlers.clear()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(console)
    if not to_file:
        return
    try:
        (data_dir / "logs").mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(data_dir / "logs" / "menu_scraper.log", encoding="utf-8")
        fh.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s: %(message)s")
        fmt.converter = time.gmtime  # log timestamps in UTC
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass


def _tri(v: Optional[str]) -> Optional[bool]:
    return None if v in (None, "unknown") else (v == "yes")


def _items(values: Sequence[str]) -> List[str]:
    out: List[str] = []
    for v in values:
        out += [x.strip() for x in v.split(",") if x.strip()]
    return out


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data-dir", type=Path, help="where the DB, raw archive, cache and logs live "
                   "(default: $MENU_SCRAPER_DATA_DIR or <package>/data)")
    p.add_argument("--min-delay", type=float, default=None, help="seconds between requests to one host (default 5)")
    p.add_argument("-v", "--verbose", action="store_true", help="log at INFO on the console")
    p.add_argument("--adapter-module", action="append", default=[], help="import a module that registers adapters")
    p.add_argument("--catalog-file", type=Path, action="append", default=[], help="JSON file with extra item specs")


def _settings(args: argparse.Namespace, *, offline: bool = False) -> Settings:
    s = Settings()
    if args.data_dir:
        s.data_dir = args.data_dir
    if args.min_delay is not None:
        if args.min_delay < 1.0:
            raise SystemExit("refusing --min-delay below 1 second (be polite)")
        s.min_delay_s = args.min_delay
    s.offline = offline
    return s


def _bootstrap(args: argparse.Namespace) -> None:
    for m in args.adapter_module:
        load_plugin(m)
    for f in args.catalog_file:
        CATALOG.load_json(f)


def _add_run_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--retailer", required=True, help=f"one of {available()}")
    p.add_argument("--item", action="append", required=True, help="canonical item id(s), repeat or comma separate")
    p.add_argument("--mode", choices=["dry-run", "offline", "live"], default="dry-run",
                   help="dry-run (default): print the plan, no network, no writes. offline: no network; use saved "
                        "files and the HTTP cache; write results. live: real requests (robots.txt enforced).")
    p.add_argument("--acknowledge-terms", action="store_true",
                   help="required for --mode live: confirms you read the retailer's terms and accept the risk")
    p.add_argument("--channel", choices=[c.value for c in Channel], help="channel to request / label captures with")
    p.add_argument("--radius-km", type=float, default=16.0)
    p.add_argument("--max-store-km", type=float, default=25.0)
    p.add_argument("--locator-file", type=Path, help="saved store-locator JSON (offline)")
    p.add_argument("--stores-file", type=Path, help="CSV of known stores: store_id,lat,lon[,name,address,...]")
    p.add_argument("--feed", type=Path, help="CSV of hand-entered or licensed prices (see README)")
    p.add_argument("--menu-file", type=Path, help="one saved menu document (JSON or HTML) for the nearest store")
    p.add_argument("--osm", action="store_true", help="find stores via OpenStreetMap Overpass (live)")
    p.add_argument("--captured-at", help="ISO UTC time the saved prices were captured")
    p.add_argument("--price-label", default="manual_capture", help="price_source label for file/feed prices")
    p.add_argument("--tax-inclusive", choices=["yes", "no", "unknown"], default="unknown")
    p.add_argument("--delivery-markup", choices=["yes", "no", "unknown"], default="unknown")


def _build(args: argparse.Namespace):
    _bootstrap(args)
    offline = args.mode in ("dry-run", "offline")
    settings = _settings(args, offline=offline)
    _setup_logging(settings.data_dir, args.verbose, to_file=args.mode != "dry-run")
    cls = get_adapter_class(args.retailer)
    if args.mode == "live":
        c = cls.conduct
        print(f"[conduct] {cls.display_name or cls.name}: terms verified={c.terms_verified}. {c.terms_summary}", file=sys.stderr)
        if not args.acknowledge_terms:
            print("REFUSED: --mode live needs --acknowledge-terms (read the retailer's terms of use first; see "
                  "README 'Conduct' and docs/).", file=sys.stderr)
            raise SystemExit(EXIT_NOT_ACKNOWLEDGED)
        if settings.contact_is_placeholder():
            print("WARNING: MENU_SCRAPER_CONTACT is not set; the User-Agent carries a placeholder contact. "
                  "Set it to a monitored address so site operators can reach you.", file=sys.stderr)
    fetcher = PoliteClient(settings)
    adapter = cls(
        fetcher, settings, locator_file=args.locator_file, stores_file=args.stores_file, feed=args.feed,
        menu_file=args.menu_file, osm=args.osm,
        captured_at=parse_iso_utc(args.captured_at) if args.captured_at else None,
        price_label=args.price_label, channel=Channel(args.channel) if args.channel else None,
        tax_inclusive=_tri(args.tax_inclusive), delivery_markup=_tri(args.delivery_markup),
    )
    options = RunOptions(items=_items(args.item), channel=Channel(args.channel) if args.channel else None,
                         radius_km=args.radius_km, max_store_km=args.max_store_km)
    return settings, fetcher, adapter, options


def _print_report(report: RunReport) -> None:
    print(f"run {report.run_id}: {report.points} point(s), {len(report.observations)} observation(s), "
          f"{report.inserted} new, {report.duplicates} duplicate(s) skipped, {report.usable} usable")
    print("status counts:", report.by_status())
    for o in report.observations:
        price = "-" if o.price is None else f"{o.price:.2f} {o.currency}"
        print(f"  {o.query_id:<14} {o.store_id or '-':<14} {o.item_id:<14} {o.status.value:<17} {price:>10}  "
              f"ch={o.channel.value} flags={','.join(o.flags) or '-'}" + (f"  [{o.status_detail}]" if o.status_detail and o.status.value != 'ok' else ""))
    if report.refused:
        for r in report.refused:
            print(r, file=sys.stderr)
    if report.aborted:
        print(f"ABORTED: {report.abort_reason}", file=sys.stderr)


def _execute(args: argparse.Namespace, points: List[QueryPoint]) -> int:
    settings, fetcher, adapter, options = _build(args)
    runner = Runner(adapter, None, options)
    if args.mode == "dry-run":
        print(f"DRY RUN (no network, nothing written). adapter={adapter.name} items={options.items}")
        for line in runner.dry_run(points, fetcher):
            print(line)
        print("User-Agent that would be sent:", settings.user_agent)
        print(f"per-host delay: {settings.min_delay_s}s; data dir: {settings.data_dir}")
        return EXIT_OK
    with Storage(settings.data_dir) as storage:
        runner = Runner(adapter, storage, options)
        report = runner.run_points(points, mode=args.mode, params={
            "retailer": args.retailer, "items": options.items, "channel": args.channel,
            "points": [(p.point_id, p.lat, p.lon) for p in points][:200]})
        _print_report(report)
    if args.mode == "live":
        print(f"network requests made: {fetcher.network_requests} {fetcher.request_log[:20]}")
    if report.refused:
        return EXIT_REFUSED
    return EXIT_OK if report.usable else EXIT_NO_DATA


# ---------------------------------------------------------------------------
def cmd_run(args: argparse.Namespace) -> int:
    require_latlon(args.lat, args.lon)
    return _execute(args, [QueryPoint(args.point_id or "pt-0001", args.lat, args.lon, args.city or "")])


def cmd_batch(args: argparse.Namespace) -> int:
    return _execute(args, read_points_csv(args.points))


def cmd_adapters(args: argparse.Namespace) -> int:
    _bootstrap(args)
    for name in available():
        d = get_adapter_class(name)(None, Settings()).describe()
        print(f"{d['name']}  v{d['version']}  channels={d['channels']}")
        print(f"   robots: {d['robots_url']}\n   terms:  {d['terms_url']}  (verified={d['terms_verified']})")
        print(f"   terms summary: {d['terms_summary']}")
    print("\nitems:", ", ".join(CATALOG.ids()))
    return EXIT_OK


def cmd_robots_check(args: argparse.Namespace) -> int:
    from .config import PRODUCT_TOKEN
    if args.robots_file:
        rules = RobotsRules.parse(Path(args.robots_file).read_text(encoding="utf-8", errors="replace"), PRODUCT_TOKEN)
        d = rules.decide(args.url)
        print(f"{'ALLOWED' if d.allowed else 'DISALLOWED'}: {args.url}\n  {d.reason}\n  crawl-delay: {rules.crawl_delay}")
        return EXIT_OK if d.allowed else EXIT_REFUSED
    if not args.live:
        print("robots-check needs --robots-file FILE (offline) or --live (fetches /robots.txt once)", file=sys.stderr)
        return EXIT_USAGE
    settings = _settings(args)
    _setup_logging(settings.data_dir, args.verbose)
    client = PoliteClient(settings)
    d = client.robots_decision(args.url)
    print(f"{'ALLOWED' if d.allowed else 'DISALLOWED'}: {args.url}\n  {d.reason}")
    print(f"network requests made: {client.network_requests} {client.request_log}")
    return EXIT_OK if d.allowed else EXIT_REFUSED


def cmd_probe(args: argparse.Namespace) -> int:
    """Fetch ONE page politely and report what is in it (does it show prices?)."""
    from .adapters.parsers import parse_jsonld_menu
    if not (args.live and args.acknowledge_terms):
        print("probe makes a real request: pass --live --acknowledge-terms", file=sys.stderr)
        return EXIT_NOT_ACKNOWLEDGED
    settings = _settings(args)
    _setup_logging(settings.data_dir, args.verbose)
    client = PoliteClient(settings)
    try:
        res = client.fetch(args.url, purpose="probe")
    except RobotsDisallowed as e:
        print(str(e), file=sys.stderr)
        return EXIT_REFUSED
    except FetchError as e:
        print(f"fetch failed: {e}", file=sys.stderr)
        return EXIT_ERROR
    text = res.text()
    prices = re.findall(r"\$\s?\d{1,3}\.\d{2}\b", text)
    print(f"status={res.status} final_url={res.final_url} content-type={res.content_type!r} bytes={len(res.body)} "
          f"from_cache={res.from_cache} blocked={res.blocked} {res.block_reason}")
    print(f"json={'yes' if text.lstrip()[:1] in '{[' else 'no'}  jsonld_priced_items={len(parse_jsonld_menu(text).items)}  "
          f"dollar_amount_strings={len(prices)} sample={prices[:5]}")
    with Storage(settings.data_dir) as st:
        sha = st.archive_raw(res.body, url=res.url, final_url=res.final_url, status=res.status,
                             fetched_at=res.fetched_at, content_type=res.content_type, from_cache=res.from_cache,
                             blocked=res.blocked)
    print(f"archived raw response sha256={sha}")
    print(f"network requests made: {client.network_requests} {client.request_log}")
    return EXIT_OK if res.ok else EXIT_NO_DATA


def cmd_sample_points(args: argparse.Namespace) -> int:
    pts = sample_city_points(args.city, args.lat, args.lon, args.radius_km, args.n, method=args.method, seed=args.seed)
    write_points_csv(args.out, pts)
    print(f"wrote {len(pts)} points to {args.out}")
    return EXIT_OK


def cmd_geocode(args: argparse.Namespace) -> int:
    from .geocode import NominatimGeocoder
    if not (args.live and args.acknowledge_terms):
        print("geocode makes a real request to nominatim.openstreetmap.org (max 1/s, cached): "
              "pass --live --acknowledge-terms", file=sys.stderr)
        return EXIT_NOT_ACKNOWLEDGED
    settings = _settings(args)
    _setup_logging(settings.data_dir, args.verbose)
    client = PoliteClient(settings)
    try:
        r = NominatimGeocoder(client).geocode(args.address)
    except FetchError as e:
        print(f"geocode failed: {e}", file=sys.stderr)
        return EXIT_ERROR
    if r is None:
        print("no result")
        return EXIT_NO_DATA
    print(f"{r.lat:.6f},{r.lon:.6f}  {r.display_name}")
    return EXIT_OK


def cmd_import_csv(args: argparse.Namespace) -> int:
    _bootstrap(args)
    settings = _settings(args, offline=True)
    _setup_logging(settings.data_dir, args.verbose)
    cls = get_adapter_class(args.retailer)
    from .adapters.sources import CsvFeed
    try:
        feed = CsvFeed(args.file, args.retailer, label=args.price_label)
    except FeedError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_USAGE
    items = _items(args.item) if args.item else None
    if items is None:
        print("--item required (canonical ids to extract from the file)", file=sys.stderr)
        return EXIT_USAGE
    adapter = cls(None, settings)
    with Storage(settings.data_dir) as storage:
        runner = Runner(adapter, storage, RunOptions(items=items))
        try:
            report = import_feed(runner, feed, storage)
        except FeedError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_USAGE
        _print_report(report)
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    settings = _settings(args, offline=True)
    with Storage(settings.data_dir) as st:
        n = st.export_csv(args.out, include_delivery=args.include_delivery, usable_only=args.usable_only,
                          retailer=args.retailer, item_id=args.item)
    print(f"exported {n} observation(s) to {args.out}")
    return EXIT_OK


def cmd_verify(args: argparse.Namespace) -> int:
    settings = _settings(args, offline=True)
    with Storage(settings.data_dir) as st:
        n, problems = st.verify()
        print(f"raw responses checked: {n}; observations: {st.count()}; problems: {len(problems)}")
        for p in problems:
            print("  PROBLEM:", p)
    return EXIT_OK if not problems else EXIT_ERROR


def cmd_panel(args: argparse.Namespace) -> int:
    from . import panel
    settings = _settings(args, offline=True)
    with Storage(settings.data_dir) as st:
        rows = st.rows(item_id=args.item, include_delivery=False)
    fixed = panel.fixed_store_set(rows, args.item, min_observations=args.min_obs)
    print(f"stores with >= {args.min_obs} usable observation dates: {len(fixed)}")
    if args.base and args.current:
        rel = panel.matched_store_relatives(rows, args.item, tuple(args.base), tuple(args.current))
        idx = panel.jevons([v[2] for v in rel.values()])
        print(f"matched stores: {len(rel)}; Jevons price relative current/base: {idx if idx is None else round(idx, 4)}")
    for city, s in panel.city_summary(rows, args.item).items():
        print(f"  {city or '(no city)':<20} n={s['n_stores']} median={s['median']:.2f} min={s['min']:.2f} max={s['max']:.2f}")
    return EXIT_OK


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m menu_scraper", description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=f"menu_scraper {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="observe prices for one lat/lon")
    _add_common(p); _add_run_options(p)
    p.add_argument("--lat", type=float, required=True); p.add_argument("--lon", type=float, required=True)
    p.add_argument("--point-id"); p.add_argument("--city")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("batch", help="observe prices for every point in a CSV (point_id,city,lat,lon)")
    _add_common(p); _add_run_options(p)
    p.add_argument("--points", type=Path, required=True)
    p.set_defaults(fn=cmd_batch)

    p = sub.add_parser("adapters", help="list adapters, conduct info and canonical items")
    _add_common(p); p.set_defaults(fn=cmd_adapters)

    p = sub.add_parser("robots-check", help="would robots.txt allow this URL for our user-agent?")
    _add_common(p)
    p.add_argument("--url", required=True); p.add_argument("--robots-file", type=Path)
    p.add_argument("--live", action="store_true", help="fetch /robots.txt once (polite client)")
    p.set_defaults(fn=cmd_robots_check)

    p = sub.add_parser("probe", help="fetch ONE page politely and report whether it shows prices")
    _add_common(p)
    p.add_argument("--url", required=True); p.add_argument("--live", action="store_true")
    p.add_argument("--acknowledge-terms", action="store_true")
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("sample-points", help="write sample points around a city centre to CSV")
    _add_common(p)
    p.add_argument("--city", required=True); p.add_argument("--lat", type=float, required=True)
    p.add_argument("--lon", type=float, required=True); p.add_argument("--radius-km", type=float, default=10.0)
    p.add_argument("--n", type=int, default=20); p.add_argument("--method", choices=["sunflower", "random", "grid"], default="sunflower")
    p.add_argument("--seed", type=int, default=0); p.add_argument("--out", type=Path, required=True)
    p.set_defaults(fn=cmd_sample_points)

    p = sub.add_parser("geocode", help="address -> lat/lon via Nominatim (1 request)")
    _add_common(p)
    p.add_argument("--address", required=True); p.add_argument("--live", action="store_true")
    p.add_argument("--acknowledge-terms", action="store_true")
    p.set_defaults(fn=cmd_geocode)

    p = sub.add_parser("import-csv", help="record hand-entered / licensed prices from a CSV feed")
    _add_common(p)
    p.add_argument("--retailer", required=True); p.add_argument("--file", type=Path, required=True)
    p.add_argument("--item", action="append"); p.add_argument("--price-label", default="manual_capture")
    p.set_defaults(fn=cmd_import_csv)

    p = sub.add_parser("export", help="write the tidy observation CSV")
    _add_common(p)
    p.add_argument("--out", type=Path, required=True); p.add_argument("--usable-only", action="store_true")
    p.add_argument("--include-delivery", action="store_true"); p.add_argument("--retailer"); p.add_argument("--item")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("verify", help="re-hash the raw archive and check observation references")
    _add_common(p); p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("panel", help="fixed-store panel summary and matched-store price relative")
    _add_common(p)
    p.add_argument("--item", required=True); p.add_argument("--min-obs", type=int, default=2)
    p.add_argument("--base", nargs=2, metavar=("START", "END")); p.add_argument("--current", nargs=2, metavar=("START", "END"))
    p.set_defaults(fn=cmd_panel)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except SystemExit as e:
        if isinstance(e.code, int):
            return e.code
        if e.code:
            print(f"ERROR: {e.code}", file=sys.stderr)
        return EXIT_USAGE
    except KeyError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_USAGE
    except (ValueError, FeedError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_USAGE
    except RobotsDisallowed as e:
        print(str(e), file=sys.stderr)
        return EXIT_REFUSED
    except FetchError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
