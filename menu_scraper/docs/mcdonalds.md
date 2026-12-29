# McDonald's: what was found, what was not, and what the adapter can do

Status as of the first build of this framework (2026-12-28).

## 1. What was actually verified: nothing about McDonald's' own site

| Question | Result |
|---|---|
| What does `www.mcdonalds.com/robots.txt` say? | **NOT READ.** The request never reached McDonald's. |
| What do the Terms of Use say about automated access? | **NOT READ.** Never requested. |
| How does the public store locator work, and is its endpoint allowed by robots.txt? | **NOT INSPECTED.** |
| Do public menu/product pages show per-store prices? | **NOT INSPECTED.** |

**Live requests made during development: 1 logical request (GET `https://www.mcdonalds.com/robots.txt`)
through the framework's own polite client, which made 4 attempts (the first plus 3 back-off retries).
All 4 failed identically before any McDonald's server was contacted:** the sandbox's egress proxy refused to
open the tunnel (`Tunnel connection failed: 403 Forbidden` on the CONNECT). No terms page, locator endpoint or menu
page was requested. A follow-up diagnostic (`curl -v` to see the proxy's response headers) was refused by the
permission system and was not run.

That 403 comes from the network policy in front of the sandbox, not from McDonald's. It was **not worked around**: no
direct connection, no unsetting the proxy, no alternative hostnames, no other fetching tool pointed at the same site.

A real bug was found by this episode and fixed: the client originally retried the proxy's 403 three times. It now
treats a refused tunnel (and any 401/403 or bot challenge) as final: one attempt, recorded as `blocked`, never retried
(`tests/test_transport_loopback.py::test_proxy_that_refuses_connect...` reproduces it against a loopback fake proxy).

### Everything else in this repo about McDonald's' site is recollection or assumption

* The locator endpoint in `adapters/mcdonalds.py` (`https://www.mcdonalds.com/googleappsv2/geolocation`, its query
  parameters and units, and the GeoJSON-like response with `features[].properties.identifiers.storeIdentifier[]`) is
  recalled from how the public locator page behaves. **It is UNVERIFIED, may have changed, and may be disallowed by
  robots.txt or the terms.** The parser has only ever seen the hand-written fixture
  `tests/fixtures/mcdonalds/locator_synthetic.json`.
* The expectation that **per-store prices are not on the public pages** (they appear in the location-bound
  ordering web/app flow, which talks to a private, token-authenticated API) is also unverified. If it is wrong, the
  right place to add a price source is a new `PriceSource` (see README) after reading robots.txt and the terms.
* The expectation that **the terms forbid automated access without written permission** is typical of large consumer
  brands but is **not a finding**. The adapter's `conduct.terms_summary` says "UNVERIFIED" for this reason, and a live
  run needs `--mode live --acknowledge-terms`.

## 2. How to verify (someone with an unrestricted network, a few requests in total)

**Step-by-step human guide, with copy-paste commands: [`RUN_IT_YOURSELF.md`](RUN_IT_YOURSELF.md).** The short version follows.

Set a monitored contact first so the User-Agent is honest: `export MENU_SCRAPER_CONTACT=you@institution.example`.

```bash
# 1 request: fetch robots.txt and test the paths the adapter would use (fail closed on any doubt)
python -m menu_scraper robots-check --live --url https://www.mcdonalds.com/googleappsv2/geolocation
python -m menu_scraper robots-check --live --url https://www.mcdonalds.com/us/en-us/restaurant-locator.html
# or evaluate a robots.txt you saved from a normal browser (no network):
python -m menu_scraper robots-check --robots-file robots_saved.txt --url https://www.mcdonalds.com/googleappsv2/geolocation

# only if robots.txt allows it AND the terms are acceptable: one page, report whether it shows prices
python -m menu_scraper probe --live --acknowledge-terms --url https://www.mcdonalds.com/us/en-us/product/big-mac.html
```

Then **read the Terms of Use page in a browser** and fill in section 3 below. Do not rely on a summary.

## 3. Record of findings (fill in; keep dates)

| Item | Finding | Date | By |
|---|---|---|---|
| robots.txt: sections that apply to `*` / our token | _to be filled in_ | | |
| robots.txt: is the locator endpoint path allowed? | _to be filled in_ | | |
| robots.txt: any `Crawl-delay`? | _to be filled in_ | | |
| Terms of Use URL and exact wording on automated access (quote it) | _to be filled in_ | | |
| Is written permission available / needed? From whom? | _to be filled in_ | | |
| Does the public locator return JSON without login/challenge? Fields? | _to be filled in_ | | |
| Do public product/menu pages show a price? Per store? | _to be filled in_ | | |
| Is there a bot-protection challenge on any of these? | _to be filled in_ | | |

After filling this in, update `McDonaldsAdapter.conduct` (`terms_summary`, `terms_verified=True`) and, if the real
locator JSON differs from the fixture, replace the synthetic fixture with a real capture (put it under
`tests/fixtures/real/` with who/when/how) and adjust `parse_locator_json`.

## 4. What the adapter can and cannot do

| Capability | Status |
|---|---|
| Find stores near a lat/lon from a **saved locator JSON** (`--locator-file`) | Implemented; tested on synthetic fixture only |
| Find stores from a **CSV of known stores** (`--stores-file`), e.g. a fixed panel | Implemented, tested |
| Find stores from **OpenStreetMap/Overpass** (`--osm`, McDonald's brand Wikidata Q38076) | Implemented, tested on synthetic Overpass-shaped JSON; never run live |
| Find stores from the **public locator endpoint live** | Implemented, **UNVERIFIED and never run**; gated by `--mode live --acknowledge-terms` and robots.txt (fail closed) |
| Get a **per-store price automatically** | **No.** There is deliberately no scraper for the ordering flow; no permitted automated price source is known. The adapter records `no_price_source` and still identifies the store |
| Take prices a **human captured** in a normal browser/app session: saved menu JSON/HTML (`--menu-file`) or CSV rows (`--feed`, `import-csv`) | Implemented, tested (synthetic); HTML parsing is generic (schema.org JSON-LD, plus a flagged text heuristic), not McDonald's-specific |
| Plug in a **licensed feed** | Interface ready (`PriceSource`); reference implementation is `CsvFeed` |
| Distinguish Big Mac from Double Big Mac / meals / sauce / Bacon Big Mac | Implemented, tested (`catalog.py`) |
| Distinguish in-store, pickup and delivery prices | Records the channel; third-party delivery is flagged and excluded from "usable" by default; **the source must say which channel it is** |

## 5. Why a per-store Big Mac price is hard (expected obstacles, to be confirmed)

1. **Location-bound ordering flow.** Prices seem to be shown only after choosing a restaurant in the ordering
   experience, backed by an authenticated private API. Using it would mean reverse-engineering a private API and/or
   using credentials, both ruled out.
2. **Terms of use** likely restrict automated access (unverified).
3. **Bot protection** is common on large retail sites; if met, we stop (`blocked`) rather than evade.
4. **Franchisee pricing.** Most restaurants are franchised and set their own prices, so price varies store to store
   and by channel (in-store vs app vs delivery) and sometimes by daypart: record store id, channel and time.
5. **Delivery apps** (DoorDash, Uber Eats, ...) mark prices up and have their own terms: excluded by default.

## 6. Recommended fallback ranking

1. A **licensed/partnered data source** (price-panel vendor, scanner/receipt panel, or written permission from the
   brand) through `PriceSource`: robust, legal, scalable.
2. **Human-captured** prices for a modest fixed panel of stores (a few dozen per city, a monthly pass): feasible with
   `import-csv`, with screenshots archived as evidence files.
3. Public **OpenStreetMap store list** to build the sampling frame of stores (free, permitted) and join prices by address.
4. A permitted automated public-page price source, **only if** section 3 shows one exists.
