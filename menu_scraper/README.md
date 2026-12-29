# menu_scraper

A small, conservative framework for collecting **online menu prices that depend on location** (restaurant chains,
later grocers), for **economic research**: building local price indexes across American cities from observed prices.
Each retailer is a small *adapter*; everything else (polite HTTP, nearest-store logic, item matching, quality checks,
traceable append-only storage, CLI) is shared.

First target: the price of a **Big Mac** at the McDonald's nearest a latitude/longitude.

> **Read this first about McDonald's.** The sandbox this was built in could not reach mcdonalds.com (its egress proxy
> refused the connection), so **robots.txt, the Terms of Use, the store locator and the public pages were never
> inspected**, and every McDonald's-shaped test fixture is **synthetic**. As built, the adapter **cannot fetch a
> per-store price on its own**; it can find stores and ingest prices a human captured or a licensed feed supplies.
> Details and a verification checklist: [`docs/mcdonalds.md`](docs/mcdonalds.md).

## Architecture

```
 CLI (cli.py)  run | batch | import-csv | export | verify | panel | robots-check | probe | sample-points | geocode
      |
      v
 Runner (runner.py)  -- same code for every retailer ------------------------------------------------------------+
      |  for each QueryPoint (lat, lon, city)                                                                     |
      |                                                                                                           |
      |  1 adapter.find_stores()  ---> StoreFinder  (adapters/sources.py)                                        |
      |                                 - public locator: saved JSON file, or live (robots-checked, opt-in)       |
      |                                 - OpenStreetMap Overpass  - CSV store list (fixed panel)  - CSV feed      |
      |  2 geo.pick_nearest()    haversine, ranked; verify vs retailer order / reported distance / ties / max km  |
      |  3 adapter.fetch_menu()  ---> PriceSource   (adapters/sources.py)                                         |
      |                                 - saved menu file (human "manual-assist")  - CSV feed (manual or licensed)|
      |                                 - NoPriceSource -> status no_price_source (explains why)                  |
      |  4 catalog.select_item() canonical ids (big_mac vs big_mac_meal vs Double...), near-miss rejection        |
      |  5 quality.*             sanity bounds, delivery/3rd-party, tax basis, stale cache, big change vs prior   |
      |  6 PriceObservation  ---> Storage (storage.py)                                                            |
      |                            SQLite (append-only triggers, UNIQUE obs_key => idempotent)                    |
      |                            raw/<sha256>.json|html archive + raw_fetches log  => every price traceable    |
      v                                                                                                           |
 export CSV (tidy, one row per observation) --> R / pandas ;  panel.py (fixed-store set, matched-store index)    |
                                                                                                                  |
 Live sources only talk to the network through a Fetcher (polite.py) -------------------------------------------+
      PoliteClient (stdlib urllib)  |  BrowserFetcher (optional Playwright, browser.py) -- same rules:
      robots.txt every request & redirect hop (own RFC 9309 parser, FAIL CLOSED) | per-host rate limit (default 5 s,
      + Crawl-delay) | retries with back-off (429/5xx, Retry-After) | on-disk cache incl. negative cache |
      honest User-Agent with contact from $MENU_SCRAPER_CONTACT | block detection: STOP, never evade
```

| File | Role |
|---|---|
| `models.py` | `Store`, `MenuItem`, `PriceObservation`, `Channel`, `Status`, `Flag` |
| `adapters/base.py` | `RetailerAdapter` interface (`find_stores`, `fetch_menu`), `ConductInfo`, `StoreSearch`, `MenuFetch` |
| `adapters/sources.py` | reusable `StoreFinder`s and `PriceSource`s (Overpass, CSV store list, CSV feed, menu file) |
| `adapters/parsers.py` | generic parsers: normalised JSON menu, schema.org JSON-LD, flagged text heuristic |
| `adapters/mcdonalds.py` | the McDonald's adapter (see `docs/mcdonalds.md`) |
| `polite.py`, `robots.py`, `ratelimit.py`, `diskcache.py`, `transport.py` | the polite HTTP layer |
| `browser.py` | optional JS-rendering fetcher, same rules |
| `geo.py`, `geocode.py` | haversine, nearest + verification, point sampling; pluggable geocoders (Nominatim polite, static) |
| `catalog.py` | canonical items, synonyms/regexes, near-miss rejection, sanity bounds |
| `quality.py`, `panel.py` | quality flags; fixed-store panel helpers |
| `storage.py` | SQLite + raw archive + tidy export |
| `runner.py`, `cli.py` | orchestration and command line |

## Install and run

Core framework: **Python standard library only** (>= 3.9; tested on 3.13). Tests need `pytest`. See `requirements.txt`.
Optional: `playwright` for the browser fetcher (not installed in the dev sandbox; that path is stub-tested only).

```bash
export MENU_SCRAPER_CONTACT="you@institution.example"   # goes in the User-Agent so site operators can reach you
cd <dir containing menu_scraper/>

# 1. Dry run (the DEFAULT): prints the planned requests and robots.txt status from cache; no network, nothing written
python -m menu_scraper run --retailer mcdonalds --item big_mac --lat 41.88 --lon -87.63

# 2. Offline run from files a human saved (store locator JSON + a menu captured at that store):
python -m menu_scraper run --retailer mcdonalds --item big_mac --item big_mac_meal --lat 41.88 --lon -87.63 \
    --mode offline --locator-file loc.json --menu-file menu.json --captured-at 2025-03-01T15:00:00Z \
    --channel pickup --tax-inclusive no --delivery-markup no

# 3. Live (real requests; robots.txt enforced; needs an explicit acknowledgement you read the retailer's terms)
python -m menu_scraper run --retailer mcdonalds --item big_mac --lat 41.88 --lon -87.63 --mode live --acknowledge-terms

# 4. Batch: CSV with columns point_id,city,lat,lon  (make one with `sample-points`)
python -m menu_scraper sample-points --city "St. Louis" --lat 38.627 --lon -90.199 --radius-km 12 --n 30 --out stl.csv
python -m menu_scraper batch --retailer mcdonalds --item big_mac --points stl.csv --mode offline --stores-file stores.csv --feed prices.csv

# 5. Hand-entered or licensed prices (one row per store/item/capture; see "Feed CSV" below)
python -m menu_scraper import-csv --retailer mcdonalds --file prices.csv --item big_mac --price-label manual_capture

# 6. Analysis
python -m menu_scraper export --out obs.csv --usable-only      # tidy CSV
python -m menu_scraper verify                                     # re-hash raw archive, check references
python -m menu_scraper panel --item big_mac --base 2025-01-01 2025-02-01 --current 2025-04-01 2025-05-01
python -m menu_scraper robots-check --live --url https://example.com/some/path   # 1 request: /robots.txt
python -m menu_scraper robots-check --robots-file saved_robots.txt --url https://example.com/some/path   # offline
```

Modes: `dry-run` (default) never touches the network or disk; `offline` never touches the network, uses saved files and
the HTTP cache, and writes results; `live` makes real requests. A robots.txt refusal prints
`REFUSED by robots.txt: <url> (<rule>)`, stops the batch, records `robots_disallowed` rows, and exits with code 3.
Exit codes: 0 ok, 1 error, 2 usage, 3 refused by robots.txt, 4 `--acknowledge-terms` missing, 5 ran but no usable price.
Logs: console warnings (`-v` for INFO) and `data/logs/menu_scraper.log` (UTC timestamps, every request/retry/refusal).

Data lives in `$MENU_SCRAPER_DATA_DIR` or `menu_scraper/data/` (git-ignored): `observations.sqlite`, `raw/`,
`http_cache/`, `logs/`. **Untrusted downloaded pages:** the framework only parses them (json / `html.parser`), never
executes them. If you run anything against downloaded material, keep the data in its own directory, run from a different
directory, and use isolated mode: `cd /elsewhere && python3 -I /path/to/menu_scraper/run_isolated.py run ...`
(`-I` stops imports from the current directory/`PYTHONPATH`, so `-m menu_scraper` is replaced by the launcher).

### Feed CSV (hand-entered or licensed prices)

Required: `store_id, item_name, price, captured_at_utc`. Optional: `store_name, store_address, store_lat, store_lon,
currency, channel (in_store|pickup|delivery_first_party|delivery_third_party|unspecified), tax_inclusive (yes/no),
includes_delivery_markup, source_url, evidence_file, notes, query_id, query_city, query_lat, query_lon`.
`evidence_file` (a screenshot or saved page, path relative to the CSV) is archived by hash and linked to the observation.
See `tests/fixtures/mcdonalds/feed_synthetic.csv` (synthetic).

## Adding a retailer (five steps)

1. **Create `adapters/<retailer>.py`**; subclass `RetailerAdapter`, set `name`, `version`, `parser_version`, `channels`
   and `conduct` (robots URL, terms URL, what the terms say about automation and whether a human *verified* it).
2. **Implement `find_stores(lat, lon, ...)`**: return a `StoreSearch`. Reuse a finder from `adapters/sources.py`
   (`StoreListFinder`, `OverpassStoreFinder`, `CsvFeed`) or write a parser for the retailer's *public* locator.
3. **Implement `fetch_menu(store, channel)`**: return a `MenuFetch` with `MenuItem`s, the channel, `tax_inclusive`,
   `delivery_markup`, the `FetchResult`s it parsed (so they are archived), and `captured_at`. Return a *status* for expected
   failures (closed, blocked, `no_price_source`), never fake a price. Network access only via `self.require_fetcher()`.
4. **Register** with `@register` (and add new canonical items to `catalog.py` or a JSON file passed as `--catalog-file`).
5. **Test offline**: save fixtures under `tests/fixtures/` (real if legitimately captured, else clearly labelled
   synthetic), and run the adapter through `Runner`. `tests/test_toy_adapter.py` is a complete worked example.

```python
@register
class ToyPizzaAdapter(RetailerAdapter):
    name = "toy_pizza_co"; version = "0.0.1"; parser_version = "toy-1"
    channels = (Channel.PICKUP,); default_channel = Channel.PICKUP
    conduct = ConductInfo(robots_url="https://toy.invalid/robots.txt", terms_url="https://toy.invalid/terms",
                          terms_summary="...", terms_verified=True)

    def find_stores(self, lat, lon, *, radius_km=16.0, max_results=10):
        return StoreListFinder("stores.csv", self.name).find(lat, lon, radius_km, max_results)

    def fetch_menu(self, store, channel=None):
        res = self.require_fetcher().fetch("https://toy.invalid/menu", params={"store": store.store_id})
        res.require_ok()                     # raises BlockedError / HttpStatusError, never parses a wall
        items = parse_my_menu(res.json())    # -> [MenuItem(name, Decimal price)]
        return MenuFetch(Status.OK, items, Channel.PICKUP, tax_inclusive=False, delivery_markup=False,
                         fetches=[res], price_source="live_public_page", parser_version=self.parser_version)
```

A plug-in module outside this repo registers adapters the same way: `--adapter-module my_pkg.my_adapter`.

## Conduct and legal notes (what the framework enforces and what it cannot)

* **Intended use:** academic/economic research, low volume (a handful of requests per store per period), non-commercial.
* **robots.txt** is fetched and obeyed programmatically for every request and every redirect hop, using our own RFC 9309
  parser (Python's `urllib.robotparser` ignores `*`/`$` wildcards and would fail open). It fails **closed**: robots.txt
  unreachable, 5xx, 401/403, HTML/challenge content, or offline-without-cache all mean "disallow". Only a clean 404 means
  "no restrictions". `Crawl-delay` is honoured (capped at 60 s). A group for our token (`MenuPriceResearchBot`) replaces
  the `*` group; matching is exact, never substring.
* **Rate limit:** at least 5 s between requests to a host by default (`--min-delay`; values under 1 s are refused),
  doubled after a 429/503 for the rest of the session, Nominatim fixed at >= 2 s (its policy is <= 1 request/s).
* **Back-off:** 429/5xx and network errors retry with exponential back-off and honour `Retry-After`; if the wait would
  exceed 2 minutes the client gives up instead.
* **Cache:** responses are cached (default 6 h; 1 h for 403/404 so we do not keep knocking on a closed door).
  Cached observations keep their *original* timestamp, are flagged `stale_cache` if old, and re-runs are idempotent.
* **No evasion, by design and by test:** no CAPTCHA solving, no spoofed browser fingerprints or headers (our own UA cannot
  be overridden per request, not even in the browser fetcher), no stealth plugins, no proxy rotation, no credentials, no
  use of private/authenticated app APIs. A 401/403, a bot-challenge page, or an egress-proxy refusal is recorded as
  `blocked`, **never retried**, and a batch stops after 2 consecutive blocks. It does not try another route.
* **Honest identification:** `MenuPriceResearchBot/<ver> (academic price research; non-commercial; low-volume; obeys
  robots.txt; contact: $MENU_SCRAPER_CONTACT)`. The contact is read from the environment; the default is a placeholder.
  No personal details are in code or requests.
* **robots.txt is not the terms of use.** Passing robots.txt does not make scraping permitted: each retailer's terms may
  forbid automated access. Adapters carry a `ConductInfo` with `terms_verified`; a live run needs `--mode live
  --acknowledge-terms`. For McDonald's the terms and robots.txt are **unverified** (see `docs/mcdonalds.md`); the
  expectation is that automated access needs the brand's permission. Prefer written permission or a licensed source.
* **Other services:** Nominatim (max 1 req/s, identifying UA, cached; no bulk geocoding), Overpass (public API, small queries;
  OpenStreetMap data is (c) OpenStreetMap contributors, ODbL: attribute when publishing).
* Third-party delivery apps have their own terms and carry markups: flagged and excluded from "usable" by default.

## Data quality

Nothing is silently dropped; problems become **status** and **flags**, and `usable` (export column) is derived from them.

| Concern | How it is handled |
|---|---|
| Wrong item (Double Big Mac, meal, sauce, Bacon Big Mac) | `catalog.py` rejects look-alikes; the near misses are listed in `status_detail` and flagged `rejected_near_match` (informational). Meal is its own item `big_mac_meal`; `price_scope` says `sandwich`/`meal` |
| Conflicting listings of one item | status `ambiguous`, no price guessed |
| Prices vary by store (franchisees) | store id/name/address/coords stored; use a **fixed store panel** (`panel.py`) for changes |
| Prices vary by channel/time of day | `channel` and `observed_at_utc` stored; compare like with like; record daypart in your sampling design |
| Delivery-app markups | `delivery_markup`/`third_party_channel` flags; excluded from `usable` unless `--include-delivery` |
| Tax | `tax_inclusive` stored; `tax_basis_unknown` flag when the source does not say (menu prices are normally pre-tax) |
| Missing item / closed store / no price source | `item_unavailable` / `store_closed` / `no_price_source` rows, never a made-up number |
| Sanity bounds | per-item hard bounds (`price_out_of_bounds`, excluded) and soft bounds (`price_unusual`, kept but visible) |
| Jumps at a fixed store | `big_change_vs_prior` (> 25 % vs the store's last ok price) |
| Stale cache | `stale_cache` (> 12 h old cached response), excluded from `usable` |
| Wrong "nearest" store | haversine recomputed by us; flags `retailer_order_disagrees`, `distance_mismatch`, `nearest_store_near_tie`, `store_far` (> 25 km => `no_store`). Straight-line distance is not drive time or trade-area membership |
| Traceability | `raw_sha256` -> `raw/` file (verified by `verify`); `raw_fetches` lists URL/time/status; adapter/parser versions stored |
| Re-runs | UNIQUE `obs_key` (store, item, scope, channel, status, query, observed time, raw hash, price); same cached/saved data adds nothing, a new fetch is a new row |

Export columns (`export`): `obs_id, observed_at_utc, observed_date, retailer, item_id, item_name_listed, price_scope, price,
currency, channel, tax_inclusive, includes_delivery_markup, store_id, store_name, store_address, store_lat, store_lon,
distance_km, query_id, query_city, query_lat, query_lon, status, status_detail, flags, usable, price_source, source_url,
raw_sha256, evidence_sha256, from_cache, cache_age_s, adapter, adapter_version, parser_version, run_id, obs_key`.

```python
import pandas as pd
d = pd.read_csv("obs.csv", parse_dates=["observed_at_utc"])
big = d[(d.item_id == "big_mac") & (d.usable == 1)]
big.groupby(["query_city", "observed_date"]).price.median()
```
```r
library(readr); library(dplyr)
obs <- read_csv("obs.csv") |> filter(item_id == "big_mac", usable == 1)
obs |> group_by(query_city, observed_date) |> summarise(median_price = median(price), n = n())
```

## Tests

```bash
python3 -I -m pytest menu_scraper/tests -q -p no:cacheprovider    # offline; no network; 176 tests
```
Covers: robots semantics (wildcards, precedence, exact token match, fail-closed cases), rate limiting and back-off with a
fake clock, retries, blocks not retried, cache/offline, redirect hops, proxy refusal (loopback fake proxy), the real urllib
transport over loopback, geography, geocoder policy, item matching and near-miss rejection, parsers, append-only storage
and archive integrity, quality flags, panel maths, the McDonald's adapter end to end on synthetic fixtures, CLI behaviour,
the browser fetcher's guard rails, and a second toy adapter. **Fixtures are all synthetic** (`tests/fixtures/README.md`).
Not covered: any live site (none was reachable), and Playwright itself (not installed).

## Roadmap

1. **Verify and unblock McDonald's** (`docs/mcdonalds.md` section 2-3): read robots.txt/terms, obtain permission or a
   licensed source, replace synthetic fixtures with real captures.
2. **More retailers:** other limited-service chains (same adapter shape, different franchise exposure), then grocers
   (store-specific shelf prices usually sit behind a store selector and often have official partner/data options) and
   pharmacies/gas stations via licensed panels. Add canonical items with their near-miss rules first.
3. **Scheduling:** run from cron or a batch scheduler; same weekday and time window per month, jittered start times,
   `observed_at_utc` and daypart stored, one polite pass per store per period.
4. **Panel design for city comparisons:** stratified sample of census tracts per metro (population-weighted), query
   points -> nearest store -> **freeze the store list** (refresh quarterly, handle closures/replacements explicitly),
   >= 30 stores per city for stable medians, record store attributes (drive-thru, mall/airport/highway locations, which
   price differently, to be controlled for or excluded).
5. **Feeding a city index:** city price level = geometric mean (or median) of matched-store prices across a basket, on a
   consistent pre-tax basis; city relative to national; time series from matched-store Jevons relatives (`panel.py`);
   benchmark against the published Big Mac index and BLS limited-service-meal CPI; combine items with expenditure weights
   from CE/Census data. Add a sample-balancing step (post-stratify to metro population/income).
6. **Engineering:** HAR/HTML capture helper for manual-assist, per-adapter rate-limit overrides, a persistent job queue
   with resumable batches, SQLite -> Parquet export, geocoder for address lists (Census geocoder), schema migrations.

## Open decisions (for the project owner)

* How should McDonald's data be sourced: written permission, a licensed vendor, or a human-collected fixed panel?
* Which channel defines "the" price (in-store menu, app pickup, first-party delivery)? Delivery apps are excluded now.
* Pre-tax (assumed) vs tax-inclusive basis for the index; whether to record daypart (breakfast/regular/late-night).
* Sampling frame: census tracts vs a fixed list of all stores; minimum stores per city; closure/replacement rules.
* Contact address to put in the User-Agent (`MENU_SCRAPER_CONTACT`), and who monitors it.
* Whether to install Playwright (heavy) at all; nothing in the McDonald's path needs it today.
