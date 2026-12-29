# Metro Price Index

Experimental tools for building **city-level (metro-area) price indexes for the United States**. There are two
working pieces and one aspiration:

| Piece | Folder | Status |
|---|---|---|
| Shelter-adjusted metro inflation: national PCE inflation, adjusted for how each metro's rents and home values are moving relative to the nation | [`city_index/`](city_index/) | Working. Run end to end for 8 large metros; sanity-checked against FRED. Not validated against any official local price data |
| A framework for collecting retailer menu prices that depend on the customer's address (first target: the Big Mac at the nearest McDonald's) | [`menu_scraper/`](menu_scraper/) | Framework built; 176 offline tests pass. **Never run against a live site**, and it cannot fetch a per-store price on its own (see below) |
| Extending the index beyond shelter, using scraped prices for a basket of goods and services | not started | Wish list in [`thoughts.txt`](thoughts.txt) |

*Last updated 2026-12-29. Data run through November 2026 (PCE: BEA release of 2026-12-23).*

---

## 1. The big picture

**The problem.** Policy-relevant inflation measures are national. BEA publishes the PCE price index only for the whole
country, and BLS publishes CPI for only a limited set of metro areas. Yet the cost of living plainly differs across
cities, and does not move in lockstep over time.

**The approach.** Build a metro inflation measure in two stages:

1. **Shelter (done, as a first pass).** Housing is the one large PCE category with timely, consistent, metro-level data
   (Zillow rents and home values), and it is about 15% of the PCE basket. Start from national PCE inflation and add, for
   each metro, the PCE-weighted *difference* between local and national shelter inflation. A metro whose rents are
   rising faster than the nation's gets an inflation reading above the national one, and vice versa.
2. **Everything else (the aspiration).** The remaining ~85% of the basket is assumed to inflate at the national rate in
   every city. To relax that, collect posted prices for a basket of specific goods and services directly from retailers
   that show different prices by address, and eventually feed local price relatives for those items into the same
   framework. `menu_scraper/` is the first building block of that.

```
 data/pce.xlsx ──────────────┐   weights (shares of PCE) + national PCE inflation
 data/Metro_zori_*.csv ──────┤   local rent inflation vs. national rent inflation
 data/Metro_zhvi_*.csv ──────┤   (optional) local home-value inflation
                             ▼
                      city_index/   ──►  metro inflation = national PCE inflation + Σ weight × (local − national shelter inflation)
                                                  ▲
 menu_scraper/ ──► price panel for non-shelter items (Big Mac first) ──► future: local price relatives for more of the basket
```

---

## 2. Repository layout

```
metro-price-index/
├── README.md                this file
├── thoughts.txt             wish list of items/sources to scrape (the roadmap for menu_scraper)
├── data/                    all input data (Section 5) plus shelter_vs_pce.R
├── city_index/              R code: shelter-adjusted metro inflation (Section 3)
│   ├── README.md            detailed methodology note for the city index
│   └── output/              demo results: CSVs, sanity-check log, PNG charts
├── menu_scraper/            Python package: polite, auditable menu-price collection (Section 4)
│   ├── README.md            architecture, conduct rules, how to add a retailer
│   └── docs/                mcdonalds.md (what is/is not verified), RUN_IT_YOURSELF.md (human step-by-step)
└── plots/                   national-level charts and statistics: PCE vs. shelter measures (Section 6)
```

### Requirements

* **R** with `readxl`, `readr`, `dplyr`, `tidyr`, `lubridate`, `ggplot2`, and `sandwich` (Newey-West standard errors in Method B).
* **Python 3.9+** for `menu_scraper` (standard library only; `pytest` for the tests; Playwright is optional and unused).

---

## 3. `city_index/`: shelter-adjusted metro inflation

### 3.1 Methodology

All calculations are in **monthly percent changes**, then chained into an index. For metro *c* in month *t*:

**Method A (default): PCE-weight method**

```
π(c,t) = π_PCE(t) + w_rent(t) · [ m_rent(c,t) − m_rent(US,t) ]  +  w_owner(t) · [ m_owner(c,t) − m_owner(US,t) ]
```

* `π_PCE` is monthly national PCE inflation from the BEA price-index table (U20404-M).
* `w_rent` and `w_owner` are the shares of total nominal PCE spent on tenant-occupied rent (PCE line 154) and
  owner-occupied imputed rent (line 160), from the expenditure table (U20405-M), lagged one month by default
  (`average` and `current` timing are options). In November 2026: tenant rent 3.6%, owner-occupied 11.9%, together about
  15.4% of PCE.
* `m_rent` is the monthly % change in Zillow's rent index (ZORI) for the metro, and `m_rent(US)` the same for Zillow's
  "United States" row. Using Zillow's own national row as the benchmark guarantees that a metro that moves exactly
  like the nation gets zero adjustment.
* `m_owner` is, **by default, also ZORI**, because BEA imputes owners' rent from market rents. Zillow's home-value index
  (ZHVI) is available with `--owner-source zhvi`, but home prices are conceptually not what PCE measures for owners'
  housing costs. For San Francisco in November 2026, the adjustment is +1.43 pp with ZORI and +0.68 pp with ZHVI.
* Farm dwellings, group housing and hotels/accommodations get no local adjustment.
* The result is chained into a level index (`I(t) = I(t−1)·(1+π/100)`, 100 in January 2015 by default), and 12-month
  changes are computed from that index.

**Method B (alternate): regression-weight method.** Instead of PCE shares, the weights come from a regression of
national inflation on its own lag and on the national shelter contribution:

```
π_t = a + ρ·π_{t−1} + β · c_shelter,t + ε_t        c_j,t = w_j,t · π_j,t       (c_shelter = rent + owner contributions)

π(c,t) = π_PCE(t) + Σ_j β_j · w_j(t) · [ m_j(c,t) − m_j(US,t) ]
```

* The lagged-inflation term is left out of the city adjustment by default: it cancels in a city-minus-national gap
  and carries national persistence. `--include-lag` puts it back (this roughly doubles the adjustments).
* Default estimate (monthly, 2000-01 to 2026-11, n = 323, Newey-West standard errors, 3 lags):

  | term | estimate | NW s.e. |
  |---|---|---|
  | intercept | 0.051 | 0.024 |
  | lagged PCE inflation (ρ) | 0.475 | 0.076 |
  | shelter contribution (β) | 1.160 | 0.429 |

  With β = 1 Method B would equal Method A. Here β is not statistically different from 1, so **Method B comes out
  about 1.16 × Method A for every metro** (the two series have correlation 1.00).
* **How "contribution changes" was interpreted.** The brief for this method was compact. The code reads it as the
  *level* of the monthly contribution `w·π_j`, not its first difference. The literal first-difference reading is
  available (`--reg-spec diff`), but its coefficient is insignificant and city adjustments collapse to about
  ±0.1 pp. Separate coefficients for rent and owner housing (`--separate`) are available but unstable: the two
  contributions correlate 0.89 and the rent coefficient comes out wrong-signed, so one pooled β is the default.

**Sanity checks** (run by `run_demo.R`, logged to `city_index/output/sanity_checks.txt`): weights are in a plausible range;
the national Zillow row yields exactly zero adjustment; PCE inflation rebuilt from BEA matches FRED's `PCEPI_PC1` to
within 5e-6 pp through April 2026 (the last four months differ by 0.005–0.055 pp, probably a newer BEA vintage, not
verified); adjustments stay within about ±2 pp over the whole sample; and the national ZORI correlates 0.95 with the BLS
New Tenant Rent Index.

### 3.2 What to run

The scripts find their own location, so they can be run from any directory; the examples assume the repository root.
Input files are read from `data/` by default (override with `--data-dir`, the `data_dir` argument, or
`options(city_index.data_dir = ...)`).

| Script | Purpose | Run it |
|---|---|---|
| `city_index/run_city_index.R` | **Command-line entry point.** Build the index for any metros you name and write a CSV | `Rscript city_index/run_city_index.R --cities "New York; Chicago" --method both --out results.csv` |
| `city_index/build_city_index.R` | **R entry point**, `build_city_index(cities, method, owner_source, ...)`, returns a tidy data frame | `source("city_index/build_city_index.R"); build_city_index(c("New York","Chicago"), method = "both")` |
| `city_index/run_demo.R` | Regenerates every file in `city_index/output/` (8 metros, both methods, sensitivity variants, sanity checks, 5 charts) | `Rscript city_index/run_demo.R` (overwrites `output/`; the CSVs regenerate identically) |
| `utils.R`, `load_data.R`, `method_a.R`, `method_b.R`, `sanity_checks.R`, `plots.R` | Modules sourced by the scripts above (loading the BEA and Zillow files, the two methods, the checks, the charts) | not run directly |

Useful CLI options (full list: `Rscript city_index/run_city_index.R --help`):

| Option | Meaning |
|---|---|
| `--cities "A; B"` | Metros, separated by `;`, matched flexibly against Zillow's `RegionName` ("New York" finds "New York, NY"). `"United States"` is a zero-adjustment control |
| `--method pce_weights \| regression \| both` | Method A (default), Method B, or both |
| `--owner-source zori \| zhvi` | Local series for owner-occupied housing |
| `--zori-type sfrcondomfr \| sfr \| mfr`, `--nsa` | Which Zillow rent file (default: all homes + multifamily, seasonally adjusted) |
| `--weight-type lagged \| average \| current` | Timing of the PCE-share weights |
| `--local-lag N` | Lag Zillow changes N months before forming gaps. Off by default; see the timing caveat below |
| `--base-date`, `--start`, `--end` | Index base month and output window |
| `--reg-start`, `--reg-end`, `--reg-spec`, `--separate`, `--include-lag` | Method B estimation choices |
| `--max-gap N` | Interpolate interior Zillow gaps up to N months (default 3); a longer gap stops that metro's index with a warning |
| `--data-dir PATH`, `--out PATH` | Where to read the inputs (default `data/`) and where to write the CSV (default `city_index/output/city_index_cli.csv`) |

### 3.3 Inputs

From `data/` (Section 5): `pce.xlsx` (weights and national inflation), one of the six `Metro_zori_*` files (default:
`Metro_zori_uc_sfrcondomfr_sm_sa_month.csv`), and `Metro_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv`. `fredgraph.csv`
and `NewTenantRentIndex2025q1.xlsx` are used only for the sanity checks. Metros must appear in the Zillow files (13 small
ZORI metros are missing from the ZHVI file and are dropped, with a warning, when `--owner-source zhvi`).

### 3.4 Outputs

`run_city_index.R` writes one tidy CSV (default `city_index/output/city_index_cli.csv`), one row per method × metro × month:

| Column(s) | Meaning |
|---|---|
| `method`, `city`, `region_id`, `owner_source`, `date` | identifiers (`pce_weights` or `regression`) |
| `pce_infl_m`, `city_infl_m` | national and metro monthly inflation (%) |
| `adj_m`, `adj_rent_m`, `adj_owner_m` | the metro adjustment and its tenant-rent and owner-occupied parts (pp) |
| `pce_infl_12m`, `city_infl_12m`, `adj_12m` | 12-month versions, from the chained indexes |
| `city_index`, `pce_index`, `base_month` | chained levels (100 at the base month) |
| `w_rent`, `w_owner`, `coef_rent`, `coef_owner` | the weights and coefficients applied |
| `gap_rent_m`, `gap_owner_m`, `interp_rent`, `interp_owner` | local-minus-national gaps and flags for interpolated months |

`run_demo.R` produces, in `city_index/output/`:

| File | Contents |
|---|---|
| `city_index_results.csv`, `city_index_methodA_owner_zhvi.csv` | demo metros under both methods (ZORI owner proxy), and Method A with the ZHVI owner proxy |
| `city_infl_12m_wide.csv` | 12-month metro inflation, one column per metro, for quick plotting |
| `method_b_regression_default.csv`, `method_b_regression_variants.csv`, `method_b_window_sensitivity.csv` | the Method B regression, its specification variants, and sensitivity to the estimation window |
| `sensitivity_variants.csv`, `coverage_by_city.csv`, `shelter_shares_of_pce.csv` | how results move with the options, data coverage per metro, and the PCE shelter weights over time |
| `sanity_checks.txt` | full log of the checks above |
| `01_...`–`05_...png` | metros vs. national PCE (two sets), Method A vs. B, a component decomposition for San Francisco, ZORI vs. ZHVI owner proxy |

### 3.5 A snapshot (November 2026; national PCE 12-month inflation 3.75%)

| Metro | Method A adjustment (pp) | Method A 12-mo % | Method B 12-mo % |
|---|---|---|---|
| San Francisco | +1.43 | 5.18 | 5.41 |
| Chicago | +0.26 | 4.01 | 4.06 |
| New York | +0.21 | 3.96 | 3.99 |
| Los Angeles | −0.12 | 3.63 | 3.61 |
| Miami | −0.15 | 3.60 | 3.58 |
| Phoenix | −0.23 | 3.52 | 3.49 |
| Dallas | −0.29 | 3.46 | 3.42 |
| Houston | −0.44 | 3.31 | 3.24 |

### 3.6 Limitations

* **These are Zillow-based estimates, not measurements.** Nothing here has been validated against official local CPI or PCE data.
* **Only shelter varies by city.** The other ~85% of the basket is assumed to inflate at the national rate everywhere, and
  national weights are used for every metro.
* **Timing.** Zillow's market rents lead BEA's measured shelter inflation by roughly a year (correlation with BEA rent
  is 0.15 at lag 0 and 0.90 at lag 13 months). The default is contemporaneous, as specified; `--local-lag 12` shifts
  Zillow back, at the cost of starting the index 12 months later. National ZORI also runs about 1.2 pp a year faster
  than the BLS New Tenant Rent Index in level.
* **Asking rents on new leases, not all tenants.** Zillow's index tracks listings, while BEA/CPI rent covers the stock of
  tenants, which adjusts slowly.

---

## 4. `menu_scraper/`: collecting address-dependent menu prices

### 4.1 What it is, and what it is not (yet)

A small, conservative Python framework for recording **prices that depend on location** from retailer websites, for
economic research. Each retailer is a small adapter; everything else is shared: a polite HTTP layer, nearest-store
logic, item matching, quality checks, audit-ready storage, and a CLI. The first target is the **Big Mac at the
McDonald's nearest a given latitude/longitude**.

**Be clear-eyed about its current state:**

* The development environment had no internet access, so **robots.txt, McDonald's Terms of Use, the store locator and
  the menu pages were never read**, and every McDonald's test fixture is synthetic. Nothing has run against a live site.
* As built, the McDonald's adapter **cannot fetch a per-store price automatically.** Per-store prices appear to sit
  behind a private, authenticated ordering API, and the framework deliberately does not reverse-engineer it. Its live
  run can (at best) identify nearby restaurants and record `no_price_source`.
* What *does* work: ingesting prices a **person captured** in a normal browser or app session (CSV or saved menu file) or
  that a **licensed feed** supplied, then handling them with full traceability. Realistic ways to source real data are
  written permission, a licensed vendor, or a hand-collected fixed panel of stores.
* The terms and robots.txt must be read and recorded by a person before any live run. Start with
  [`menu_scraper/docs/RUN_IT_YOURSELF.md`](menu_scraper/docs/RUN_IT_YOURSELF.md).

### 4.2 Methodology

For each query point (lat/lon, city) the runner does the same thing for every retailer:

1. **Find stores** near the point: saved locator JSON, a CSV of known stores (a fixed panel), OpenStreetMap/Overpass,
   or (only if permitted) the public locator.
2. **Pick the nearest** by haversine distance, recomputed independently and cross-checked against the retailer's own
   ordering and reported distances (flags near-ties, mismatches, and stores more than 25 km away).
3. **Get the menu/price** from a permitted source: a menu file or CSV rows captured by a human, or a licensed feed.
4. **Match the item** against a canonical catalog (`big_mac` vs. `big_mac_meal`, Double Big Mac, Bacon Big Mac, sauce),
   rejecting look-alikes rather than guessing.
5. **Quality-check:** price bounds, delivery-app markups, tax basis, stale cache, large jumps at the same store.
6. **Store** an append-only observation (SQLite) with the raw response archived by hash, so every number is traceable.

Conduct is built in, not optional: robots.txt is obeyed on every request (fail closed), at least 5 s between requests
to a host, honest User-Agent with a contact from `MENU_SCRAPER_CONTACT`, back-off on 429/5xx, and **no evasion** of any
block, CAPTCHA, login or private API. Live runs also require `--acknowledge-terms`.

Prices differ by franchisee, channel (in-store, pickup, delivery) and daypart, so the design is a **fixed panel of
stores observed repeatedly**, with changes computed on matched stores (a Jevons-style relative in `panel.py`).

### 4.3 What to run

From the repository root (the folder that contains `menu_scraper/`). Set a monitored contact first:
`export MENU_SCRAPER_CONTACT="you@institution.example"`.

| Command | Purpose | Network? |
|---|---|---|
| `python3 -m menu_scraper run --retailer mcdonalds --item big_mac --lat 41.88 --lon -87.63` | **Dry run (the default):** prints what a live run would request | no |
| `... run ... --mode offline --locator-file L.json --menu-file M.json --captured-at 2025-03-01T15:00:00Z --channel pickup --tax-inclusive no --delivery-markup no` | Run on files a human saved | no |
| `... run ... --mode live --acknowledge-terms` | Real requests, robots.txt enforced. **Read [RUN_IT_YOURSELF.md](menu_scraper/docs/RUN_IT_YOURSELF.md) first** | yes |
| `... robots-check --robots-file saved_robots.txt --url URL` / `... robots-check --live --url URL` | Would robots.txt allow this URL for our User-Agent? (exit 3 = disallowed) | file: no / `--live`: 1 request |
| `... probe --live --acknowledge-terms --url URL` | Fetch one page and report whether it shows prices | 1 request |
| `... sample-points --city "St. Louis" --lat 38.627 --lon -90.199 --radius-km 12 --n 30 --out stl.csv` | Write sample points around a city centre | no |
| `... batch --retailer mcdonalds --item big_mac --points stl.csv --mode offline --stores-file stores.csv --feed prices.csv` | Run over every point in a CSV | no (offline) |
| `... import-csv --retailer mcdonalds --file prices.csv --item big_mac` | **Record hand-collected or licensed prices** (the route that works today) | no |
| `... export --out obs.csv --usable-only` | Tidy CSV of observations for R/pandas | no |
| `... panel --item big_mac --base D1 D2 --current D3 D4` | Fixed-store matched price relative between two windows | no |
| `... verify` | Re-hash the raw archive and check every reference | no |
| `... geocode --address "..." --live --acknowledge-terms` | Address to lat/lon via Nominatim (max 1 request/s) | 1 request |
| `... adapters` | List adapters, conduct info and canonical items | no |

Tests (offline): `python3 -I -m pytest menu_scraper/tests -q -p no:cacheprovider` (176 tests).
Data lives in `$MENU_SCRAPER_DATA_DIR` (default `menu_scraper/data/`, git-ignored).
Exit codes: 0 ok, 1 error, 2 usage, 3 refused by robots.txt, 4 `--acknowledge-terms` missing, 5 ran but no usable price.

### 4.4 Inputs

| Input | Used for |
|---|---|
| Query points: `--lat/--lon`, or a CSV `point_id,city,lat,lon` (`sample-points` writes one) | where to look |
| A store source: saved locator JSON (`--locator-file`), a store CSV `store_id,lat,lon[,name,address,...]` (`--stores-file`), or `--osm` | which restaurants exist near each point |
| A price source: a saved menu JSON/HTML (`--menu-file`) or a **feed CSV** (`--feed`, `import-csv`) with required columns `store_id, item_name, price, captured_at_utc` and optional `store_lat/lon, channel, tax_inclusive, evidence_file, notes, ...` | the prices themselves. Template and capture rules are in `RUN_IT_YOURSELF.md`, Part 6 |
| `MENU_SCRAPER_CONTACT`, `MENU_SCRAPER_DATA_DIR` environment variables | User-Agent contact; where results are stored |

### 4.5 Outputs

* `observations.sqlite` (append-only, idempotent re-runs), `raw/<sha256>.*` archive of every response and evidence file,
  `http_cache/`, and `logs/menu_scraper.log`, all under the data directory.
* `export` writes one row per observation: price, item as listed, `price_scope` (sandwich vs. meal), channel,
  tax and delivery-markup flags, store id/name/address/coordinates, distance, query point, `status` (`ok`,
  `no_price_source`, `item_unavailable`, `blocked`, ...), `flags`, a derived `usable` column, source URL and raw hash.
* `panel` prints per-city summaries and matched-store price relatives.

### 4.6 Roadmap

The ideas in [`thoughts.txt`](thoughts.txt), roughly in order of how concrete they are:

* **Concrete:** Big Mac (McDonald's); bread, 1 lb ground beef and a gallon of milk (Walmart; USDA AMS for milk);
  ibuprofen and paper towels (CVS, Walmart); a latte (Starbucks).
* **Worth exploring:** a gallon of gas; lumber; utility rates per kWh and water; home, car and health insurance rates
  (comparison tools, healthcare.gov); a standard pair of shoes; a bedframe or mattress; a medium pizza; in-state vs.
  out-of-state tuition; health procedures and pharmaceuticals (Patient Rights Advocate data needs manual CSV downloads).

Each retailer needs its own review of robots.txt and terms, and some of these (utilities, insurance, tuition,
procedures) are better served by public or licensed data than by scraping. Adding a retailer is five steps (see
[`menu_scraper/README.md`](menu_scraper/README.md)). The longer-term plan is a stratified sample of census tracts per
metro, a frozen store list per city (at least 30 stores for stable medians), price relatives per item, and expenditure
weights (e.g. from CE data) to combine them with the shelter adjustment above.

---

## 5. Data (`data/`)

All inputs are third-party public data, saved as downloaded; refresh them from the original sources.

| File | What it is |
|---|---|
| `pce.xlsx` | BEA NIPA **underlying-detail tables** (22 sheets: a `Contents` sheet plus annual/quarterly/monthly versions of Tables 2.3.4U, 2.3.5U, 2.3.6U, 2.4.3U, 2.4.4U, 2.4.5U and 2.4.6U). Monthly data run through 2026M11 (published 2026-12-23). `city_index` uses `U20405-M` (nominal PCE by type of product, for weights) and `U20404-M` (price indexes, for national inflation) |
| `Metro_zori_uc_sfrcondomfr_sm_sa_month.csv` | Zillow Observed Rent Index (ZORI) for single-family, condo and multifamily rentals together, smoothed, **seasonally adjusted**; the default rent series for `city_index`. One row per metro plus a "United States" row, monthly from 2015-01 to 2026-11 |
| `Metro_zori_uc_sfrcondomfr_sm_month.csv` | The same all-rentals ZORI, smoothed but **not seasonally adjusted** |
| `Metro_zori_uc_sfr_sm_sa_month.csv`, `Metro_zori_uc_sfr_sm_month.csv` | ZORI for **single-family** rentals only, seasonally adjusted and not adjusted (select with `--zori-type sfr`, `--nsa`) |
| `Metro_zori_uc_mfr_sm_sa_month.csv`, `Metro_zori_uc_mfr_sm_month.csv` | ZORI for **multifamily** rentals only, seasonally adjusted and not adjusted (`--zori-type mfr`) |
| `Metro_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv` | Zillow Home Value Index (ZHVI) for single-family homes and condos in the middle price tier (33rd–67th percentile), smoothed and seasonally adjusted, monthly from 2000-03 to 2026-11; the optional owner-occupied proxy (`--owner-source zhvi`) |
| `fredgraph.csv` | FRED download of three 12-month % changes: `PCEPI_PC1` (PCE price index), `CUUR0000SEHA_PC1` (CPI rent of primary residence) and `CSUSHPINSA_PC1` (S&P Case-Shiller U.S. national home price index, not seasonally adjusted). Used by the national analysis in `plots/` and for the FRED cross-check in the sanity checks |
| `hpi_po_monthly_hist.xlsx` | FHFA monthly purchase-only House Price Index by Census division and for the U.S., not seasonally adjusted and seasonally adjusted, January 1991 = 100, through 2026-09. Used only in the national analysis in `plots/` |
| `NewTenantRentIndex2025q1.xlsx` | BLS **New Tenant Rent** and **All Tenant Regressed Rent** indexes, national and quarterly (through 2025q1), with 4-quarter changes and confidence intervals. Used as a cross-check on how fast new-lease rents are rising |
| `shelter_vs_pce.R` | Not data: the R script that produced the national charts and correlation statistics in `plots/`. Run `Rscript data/shelter_vs_pce.R`; it reads the files in this folder (`fredgraph.csv`, the six `Metro_zori_*` files, `hpi_po_monthly_hist.xlsx`) and writes to `plots/` |

Sources: Zillow's [research data page](https://www.zillow.com/research/data/) (ZORI, ZHVI; file names encode the
variant, `sm` = smoothed, `sa` = seasonally adjusted), BEA's NIPA underlying-detail tables, FRED (series IDs above), FHFA's
HPI datasets, and the BLS
[New Tenant Rent page](https://www.bls.gov/pir/new-tenant-rent.htm).

---

## 6. Background: which shelter measure tracks PCE? (`plots/`)

Before building the city index, `data/shelter_vs_pce.R` compared national PCE inflation with the national Zillow, CPI,
Case-Shiller and FHFA measures (12-month changes, common sample January 2016 to September 2026). Correlation with PCE
inflation: Zillow all-homes rent 0.76, Zillow single-family 0.75, multifamily 0.72, Case-Shiller 0.56, FHFA 0.52,
CPI rent 0.43. CPI rent correlates 0.92 once it is shifted about 11 months later, because it lags PCE inflation; Zillow
rents lead PCE by roughly 1–5 months. This is why Zillow rents are the local shelter signal in `city_index`. Regenerate
with `Rscript data/shelter_vs_pce.R` (overwrites the files below; the two CSVs regenerate identically).

| File | Contents |
|---|---|
| `01_pce_vs_zillow_sa.png`, `02_pce_vs_zillow_nsa.png` | PCE vs. the three Zillow rent indexes (seasonally adjusted / not) |
| `03_pce_vs_cpi_rent_and_home_prices.png` | PCE vs. CPI rent, Case-Shiller and FHFA, from 2000 |
| `04_pce_vs_selected_shelter.png` | PCE vs. CPI rent, two Zillow rent indexes (all rentals, multifamily) and FHFA home prices |
| `05_leadlag_correlation.png`, `06_correlation_bars.png` | correlation with PCE at different leads/lags, and a bar chart of the correlations |
| `combined_yoy_series.csv`, `correlation_stats.csv` | the 12-month series behind the charts, and the full correlation table |

---

## 7. Known issues

* **McDonald's access is unverified.** Robots.txt, the Terms of Use and the store locator have not been read by anyone
  yet, and the adapter cannot fetch a per-store price on its own. See Section 4.1 and `menu_scraper/docs/mcdonalds.md`.
* **The city-level numbers are estimates** built from national weights and Zillow rents, and have not been validated
  against official local data (Section 3.6).
* **`data/shelter_vs_pce.R` is a script that lives in the data folder.** It finds the repository from its own location
  (it expects to sit in `data/` or `scripts/`, or in the repository root), so it can be moved to one of those without edits.
