# City-level PCE inflation indexes (shelter-adjusted)

Builds a metro-area inflation index for each Zillow metro as

> **city inflation = national PCE inflation + (how much faster/slower local shelter costs are moving than the nation's, weighted by shelter's importance in PCE)**

Everything is read-only with respect to the input files in the repository's `data/` folder (`pce.xlsx`, the Zillow csv files, `fredgraph.csv`, `NewTenantRentIndex2025q1.xlsx`; override the location with `data_dir`, `--data-dir` or `options(city_index.data_dir = ...)`). All new files live in `city_index/`.

## Quick start

```r
source("city_index/build_city_index.R")          # from the repository root (the folder containing city_index/ and data/)
out <- build_city_index(c("New York", "Houston", "San Francisco, CA"), method = "both")
out |> dplyr::filter(date == max(date)) |> dplyr::select(method, city, pce_infl_12m, city_infl_12m, adj_12m)
attr(out, "regression")$coefs        # Method B regression table
attr(out, "coverage")                 # first / last month of each series, per-city coverage
```

```bash
Rscript city_index/run_city_index.R --cities "New York; Chicago; Houston" --method both --out city_index/output/mine.csv
Rscript city_index/run_city_index.R --help
Rscript city_index/run_demo.R         # full demo: 8 metros, both methods, sanity checks, charts (about 15 s)
```

City names are matched flexibly against Zillow `RegionName` ("New York", "new york ny", "San Fran"). Ambiguous names resolve to the largest metro with a message (`Washington` -> `Washington, DC`; `Miami` -> `Miami, FL`, not `Miami, OK`). Unmatched names produce a warning and are dropped (error if none match, or with `strict = TRUE`). `"United States"` is accepted as a zero-adjustment control.

## Files

| File | Purpose |
|---|---|
| `build_city_index.R` | Main entry point `build_city_index()`; sources the others |
| `utils.R` | Percent change, month parsing, flexible city matching, gap interpolation, index chaining |
| `load_data.R` | Reads the BEA monthly sheets (prices U20404-M, nominal U20405-M) and the Zillow files; weights; coverage table |
| `method_a.R` | Method A (PCE weights) |
| `method_b.R` | Method B (regression weights): national regression + city adjustment |
| `sanity_checks.R`, `plots.R` | Checks and ggplot charts used by the demo |
| `run_city_index.R` | CLI driver for arbitrary cities |
| `run_demo.R` | Produces everything in `output/` |
| `output/` | CSVs, charts, `sanity_checks.txt` (full log of the checks below) |

## Data used

**BEA (pce.xlsx), monthly sheets, seasonally adjusted.** Layout verified: title rows 1-7, header row 8 (`Line`, description, code, `1959M01`...), data below; values `.....` = not available. Line numbers are identical in the price and expenditure sheets (the codes differ), so lines are matched by number and the description is asserted against a pattern (the code stops if the layout changes). Hierarchy, verified against the data (sum of parts equals the parent within $2m of rounding over the whole history):

```
1   Personal consumption expenditures
153   Housing  = 154 + 160 + 163 + 164
154     Rental of tenant-occupied nonfarm housing          <- used (local data: ZORI)
160     Imputed rental of owner-occupied nonfarm housing   <- used (local data: ZORI or ZHVI)
163     Rental value of farm dwellings                     } no local data: implicitly move like the nation
164     Group housing                                      }
249   Accommodations (Hotels and motels 250, Housing at schools 251) -- not part of line 153; also no local data
```

Only 154 and 160 get a local adjustment, so there is no double counting of parents and children (the sub-lines 155-159, 161-162 are never used). The "shelter share" in the weight check below is reported three ways.

**Zillow metro files.** Default rent series `Metro_zori_uc_sfrcondomfr_sm_sa_month.csv` (all homes plus multifamily, smoothed, SA); `sfr`/`mfr`/NSA variants selectable. Home values `Metro_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv`. The "United States" row is the national comparator. Dates are end-of-month and are mapped to the first of the month (as in `shelter_vs_pce.R`).

## Method A: PCE-weight method (default)

For each month *t* and city *c*, with all inflation rates monthly percent changes (so monthly weights and monthly changes are in matching units):

```
pi_c,t = pi_PCE,t + sum_{j in {rent, owner}}  w_j,t * ( m_j,c,t - m_j,US,t )
```

* `pi_PCE,t`: monthly % change of the BEA PCE price index (line 1).
* `w_j,t`: nominal expenditure of line *j* divided by total nominal PCE (U20405-M). **Default timing `weight_type = "lagged"`: the share in month t-1** (the Laspeyres-type weight for the change t-1 -> t). Alternatives: `"average"` (mean of t-1 and t) and `"current"`. Chosen empirically: I checked which timing best reproduces national PCE inflation from the goods + services partition, 2000-2026 (mean absolute error in percentage points per month: lagged 0.0008, average 0.0009, current 0.0012). All are tiny; the choice is immaterial for results.
* `m_j,c,t`, `m_j,US,t`: monthly % change of the Zillow series for the city and for the "United States" row. **The national shelter inflation is the Zillow national row, not BEA's rent inflation**, so a city moving exactly like the nation gets a zero adjustment (verified, check 2). Using local ZORI minus BEA rent would bake the level difference between Zillow and BEA into every city (national ZORI averages 0.38%/month with a standard deviation of 0.31, versus 0.34 and 0.15 for BEA tenant rent over 2015-02 to 2026-11).
* National weights are used for every city (city expenditure shares are not available).

The **chained index** is `I_t = I_{t-1} * (1 + pi_c,t / 100)`, equal to 100 at `base_date` (default 2015-01 = first ZORI month; if a city has no data there the base moves to its first available month and `base_month` says so). The national PCE price index is rebased to the same month (`pce_index`), so `city_index / pce_index` shows the cumulative shelter adjustment. **12-month changes are computed from the chained index** (`city_infl_12m`), `adj_12m = city_infl_12m - pce_infl_12m`.

### Owner-occupied housing: ZORI (default) vs ZHVI (configurable)

`owner_source = "zori"` (default) or `"zhvi"` (`--owner-source`).

* **Why ZORI is the default.** BEA (and BLS) price owner-occupied housing as *rental equivalence*: the imputed rent of owner-occupied homes is driven by rents of comparable rental units, not by house prices. Using ZORI therefore matches the concept in the PCE line being adjusted. ZHVI is an asset price (it includes expected appreciation, interest rate and sentiment effects) and is not what enters PCE. Empirically, national ZORI 12-month changes correlate slightly better with BEA owner-occupied inflation than ZHVI does at their respective best lags (0.83 at 13 months vs 0.80 at 18 months; check 7), and ZORI is in rent units.
* **Caveat.** With ZORI for both components the rent gap and owner gap are the *same number* in each city, so the adjustment is simply (w_rent + w_owner) x ZORI gap. ZHVI is the only way to give owner-occupied housing information different from rents, and it is what the user supplied and is available as an option. Thirteen of the 718 ZORI metros are not in the ZHVI file (Dayton OH, Poughkeepsie NY, Prescott Valley AZ, ...; the largest is ranked 74); they are dropped with a warning if `owner_source = "zhvi"`. With ZHVI the owner adjustment partly reflects the housing-investment cycle rather than the service flow. Empirically ZHVI adjustments for the 25 largest metros are about as large as ZORI ones (largest absolute 12-month adjustment 1.8 vs 2.0 pp), so the choice matters for individual cities (San Francisco, latest month: +1.43 with ZORI vs +0.68 with ZHVI) but not for the order of magnitude.

## Method B: regression-weight method (alternate)

**Step 1, national regression (BEA data only), monthly OLS** (`reg_spec = "level"`, `reg_pool = TRUE`, defaults):

```
pi_t = a + rho * pi_{t-1} + beta * c_shelter,t + e_t
c_shelter,t = c_rent,t + c_owner,t,     c_j,t = w_j,t * pi_j,t     (contribution of component j in pp of PCE inflation)
```

`pi_t` is monthly PCE inflation, `pi_j,t` the BEA monthly change of component *j*'s price index, `w_j,t` the same lagged weight as Method A. Default window `reg_start = "2000-01"` to the last common month (`reg_end`), n = 323. Standard errors: OLS and Newey-West (3 lags, no prewhitening); judgments use the Newey-West ones.

**Step 2, city adjustment.** The estimated coefficient replaces the implicit "1" of Method A on the contribution gaps `G_j,c,t = w_j,t * (m_j,c,t - m_j,US,t)`:

```
adj_c,t = sum_j beta_j * G_j,c,t        pi_c,t = pi_PCE,t + adj_c,t
```

so `beta = 1` reproduces Method A exactly. Output columns `coef_rent`, `coef_owner` hold the multipliers.

### How the user's wording was interpreted (ambiguity note)

"Regress national PCE inflation on its own lagged value and on the national-level shelter contribution changes."

* *Frequency:* monthly (matches the monthly chain of the city index; PCE shelter data are monthly).
* *"Inflation":* monthly % change of the PCE price index. *"Contribution":* weight x monthly % change of the component, as defined in the brief.
* *"Contribution changes":* I read this as the **contributions of shelter price changes** (levels of w x pi_j), not first differences of those contributions. Reason: the city quantity we need is a *level* of local inflation relative to the nation, so the regressor and the gap we multiply must be the same kind of object (`G` above). The literal first-difference reading is implemented as `reg_spec = "diff"` and reported, but is not the default (below).
* *Components:* tenant rent and owner-occupied rent, **pooled into one shelter contribution by default** (one beta, applied to both gaps). Separate betas are available (`reg_pool = FALSE`).

**Alternatives implemented and rejected as defaults**

1. **First-difference spec** (`pi_t = a + rho pi_{t-1} + beta * (c_t - c_{t-1})`): pooled beta 1.16 (HAC SE 0.84, t = 1.4), i.e. not significant, R-squared 0.249. More importantly it has no sensible city mapping without a recursion `adj_t = rho * adj_{t-1} + beta * (G_t - G_{t-1})`, under which a permanent local rent gap has zero long-run effect. The resulting adjustments collapse to between -0.07 and +0.15 pp in the latest month for all 8 demo metros (Houston -0.02 vs -0.44 for Method A).
2. **Separate betas for rent and owner-occupied**: the two contributions have a 0.89 correlation (inflation rates 0.88), so the split is not identified: beta_rent = -7.73 (HAC SE 4.26, **wrong sign**), beta_owner = +3.70 (SE 1.30). With ZORI feeding both components the city adjustment only depends on the weighted-average coefficient, (beta_rent*w_rent + beta_owner*w_owner)/(w_rent + w_owner) = about 1.04, close to the pooled 1.16.
3. **Twelve-month changes** (12-month PCE inflation on its 12-month lag and 12-month contributions): not implemented. Overlapping observations create strong serial correlation (lag coefficient near 1) that the monthly city chain does not need.

**Lagged-dependent-variable term in the city adjustment: left out by default** (`include_lag = FALSE`). The city is "national PCE + local shelter gap", so `rho * pi_{t-1}` is the same for the city and the nation and cancels in the city-minus-national difference: it carries the *persistence of the national series*, the betas carry the *shelter pass-through*. Including it (`include_lag = TRUE`, recursion `adj_t = rho * adj_{t-1} + sum beta_j G_j,t`) makes the local gap itself persistent with long-run multiplier beta/(1 - rho) = 2.2, which the regression does not identify (the persistence in national inflation is mostly non-shelter). In the demo the latest San Francisco adjustment becomes +3.04 instead of +1.66.

### Results of the default regression (n = 323, 2000-01 to 2026-11)

| term | estimate | SE (OLS) | SE (Newey-West) | t (NW) |
|---|---|---|---|---|
| intercept | 0.051 | 0.024 | 0.024 | 2.18 |
| `pi_{t-1}` (rho) | 0.475 | 0.049 | 0.076 | 6.28 |
| `c_shelter` (beta) | **1.160** | 0.530 | 0.429 | 2.71 |

R-squared 0.257 (adj. 0.252), residual SD 0.188 pp per month. Beta is significantly positive and not distinguishable from 1 (t vs 1 = 0.37), i.e. the data say shelter enters national PCE inflation with roughly the weight BEA gives it, which is reassuring and also means **Method B with a pooled beta is just Method A scaled by 1.16** (correlation of the two adjustments is 1.00 for every city). Window sensitivity of the pooled beta: 1990+ 1.36 (SE 0.39), 2000+ 1.16 (0.43), 2010+ 1.39 (0.52), 2015+ 1.37 (0.69); always positive, always within about one SE of 1 but with wide intervals. Full tables: `output/method_b_regression_variants.csv`, `output/method_b_window_sensitivity.csv`. Different shapes for Method B would require ZHVI (different owner gap) *and* separate betas, which the data do not support (point 2 above).

## Sanity checks (all run by `run_demo.R`; log in `output/sanity_checks.txt`)

1. **Weights.** Over 2015-2026 tenant rent is 3.5-4.4% of PCE (3.59% in 2026-11) and owner-occupied 11.3-14.3% (11.9%). Core shelter used (154 + 160): 15.4% in 2026-11, 14.8% (2000-01) to 16.0% (2010-01) at the dates checked, peaking at 18.6% in the spring-2020 collapse of other spending; line 153 Housing 15.6%; Housing + Accommodations 16.6% -- squarely in the one-seventh (14.3%) to one-sixth (16.7%) range.
2. **National row gives zero adjustment.** `build_city_index("United States")`: max absolute monthly adjustment 0, max difference between city and PCE 12-month change 9e-14 pp (both methods). This is true by construction (city = national Zillow row) and tests the plumbing and the index chaining.
3. **PCE inflation vs FRED PCEPI_PC1.** The BEA-derived 12-month change reproduces `fredgraph.csv` to within 5e-6 pp for 1960-01 through 2026-04 (802 overlapping months). The last months differ: 2026-07 0.005, 2026-08 0.008, 2026-09 0.035, 2026-10 0.055 pp (BEA 3.90 vs FRED 3.84 in 2026-10), consistent with a newer BEA vintage in `pce.xlsx` (published 2026-12-23) than the FRED download; I did not verify the vintage directly. FRED has no 2026-11 value; the BEA file gives 3.75%.
4. **Size of adjustments.** 12-month city-minus-national adjustments for the 8 demo metros range from -1.95 (New York, 2021-02) to +1.91 (Miami, 2022-03) pp with ZORI (Method A); the 5th-95th percentile range for individual cities is within about -1.6 to +1.7. For the 25 largest metros, Method A (ZORI): 1st-99th percentile -1.26 to +1.35, largest absolute 1.95; with ZHVI owner proxy 1.78; Method B 2.26. No adjustment reaches 2.3 pp. Latest month (2026-11, national PCE 3.75%): Method A adjustment, Chicago +0.26, Dallas -0.29, Houston -0.44, Los Angeles -0.12, Miami -0.15, New York +0.21, Phoenix -0.23, San Francisco +1.43.
5. **Method B regression.** See above; separate-component and first-difference variants are flagged in the log as wrong-signed / not significant rather than hidden.
6. **National rent cross-check vs BLS New Tenant Rent Index** (4-quarter log changes, 2016Q1-2025Q1, 37 quarters): means NTR 3.74%, ATRR 3.69%, ZORI 4.95%, BEA tenant rent 4.26%. Correlations: ZORI with NTR 0.95, BEA rent with ATRR 0.92. ZORI tracks new-tenant rents closely but runs faster in level terms (irrelevant for city-minus-US gaps, relevant for amplitude).
7. **Timing.** Correlation of BEA 12-month changes with national Zillow 12-month changes lagged *k* months, 2016+: ZORI -> BEA rent 0.15 at k = 0 and 0.90 at k = 13; ZORI -> BEA owner-occupied 0.15 at k = 0 and 0.83 at k = 13; ZHVI -> owner-occupied -0.14 at k = 0, 0.80 at k = 18. **Zillow leads BEA shelter by roughly a year**; the default (k = 0) says "what local shelter markets are doing now" rather than "what BEA will record". `local_lag = 12` (`--local-lag 12`) lags the Zillow gaps by 12 months to mimic BEA's pass-through; the index then starts 12 months later.

## Output files (`output/`)

| File | Content |
|---|---|
| `city_index_results.csv` | Tidy results, both methods, 8 metros (columns below) |
| `city_infl_12m_wide.csv` | 12-month inflation by city (A and B) and national PCE, one column each |
| `city_index_methodA_owner_zhvi.csv` | Method A with `owner_source = "zhvi"` |
| `sensitivity_variants.csv` | Latest / mean / min / max 12-month adjustment by variant (A default, A ZHVI, A average weights, A Zillow lag 12m, B default, B separate betas, B with lag term, B diff spec) |
| `method_b_regression_default.csv`, `method_b_regression_variants.csv`, `method_b_window_sensitivity.csv` | Regression coefficients, SEs, fit, sample |
| `coverage_by_city.csv`, `shelter_shares_of_pce.csv` | Coverage and the shelter expenditure shares |
| `sanity_checks.txt` | Full log of the checks |
| `01`-`05_*.png` | Charts: cities vs national PCE (Method A, two sets of four), Method A vs B (Phoenix, San Francisco), decomposition by component (San Francisco), ZORI vs ZHVI owner proxy |

Columns of the tidy data frame: `method` (`pce_weights`/`regression`), `city`, `region_id`, `owner_source`, `date` (first of month), `pce_infl_m` (national, monthly %), `adj_rent_m`, `adj_owner_m`, `adj_m` (pp, monthly), `city_infl_m`, `pce_infl_12m`, `city_infl_12m`, `adj_12m`, `city_index` (100 at `base_month`), `pce_index` (national, same base), `w_rent`, `w_owner` (weights used), `coef_rent`, `coef_owner` (1 for Method A, beta for Method B), `gap_rent_m`, `gap_owner_m` (local minus national Zillow monthly change, pp), `interp_rent`, `interp_owner` (value interpolated).

## Options (all in `build_city_index()`; CLI flags in `--help`)

`method` (`pce_weights`, `regression`, `both`), `owner_source`, `zori_type`/`zori_sa`, `weight_type`, `base_date`, `start`/`end`, `max_gap`, `local_lag`, `reg_start`/`reg_end`, `reg_spec`, `reg_pool`, `include_lag`, `hac_lag`, `data_dir`, `inputs` (preloaded `load_inputs()` result to avoid re-reading the 12 MB workbook), `strict`.

## Handling of data realities

* **Release timing.** All series end 2026-11 in these files, but the code takes the minimum of the last observation of the PCE price index, PCE expenditures, and the national Zillow rows used, and reports each (message at run time, `attr(out, "coverage")`). `end` beyond that is capped with a warning.
* **Start dates.** ZORI starts 2015-01, so the first monthly adjustment is 2015-02, the index starts 2015-01 (=100) and the first 12-month change is 2016-01. Metros that start later get later indexes; if `base_date` precedes a city's data the base moves to the city's first month with a warning.
* **Missing months.** Interior gaps of up to `max_gap` = 3 months are interpolated in logs (flagged); a longer gap leaves the adjustment missing and the chained index stops at the gap with a warning (tested on Bakersfield with `max_gap = 0`; with the default, its single missing month is interpolated). About 500 of the 718 ZORI metros have some missing months in the default file (mostly late starts; 131 have interior gaps); the large metros used in the demo are complete for ZORI.

## Limitations

* **Shelter is only about 15-16% of the basket.** Differences in non-shelter prices across cities (energy, food, services) are not captured; non-shelter components are assumed to inflate like the nation.
* **Zillow vs PCE concepts.** ZORI is a smoothed index of *market (listing/asking) rents*; PCE/CPI rent covers all tenants, including sitting tenants with leases that adjust slowly (see timing, check 7). ZORI is also more volatile than BEA rent (monthly SD 0.31 vs 0.15) and its US row runs about 1.2 pp/year faster than the New Tenant Rent Index (4.95% vs 3.74% mean 4-quarter log change, 2016Q1-2025Q1). Gaps are taken relative to Zillow's own national row, so level drift cancels, but amplitude does not: Method A treats a 1 pp faster local ZORI rise as 1 pp faster local rent inflation. `local_lag` and Method B's beta only partly address this.
* **Owner-occupied housing.** Rental-equivalence concept again; ZHVI is an asset-price proxy. Betas estimated on the national BEA owner-occupied contribution are applied to whichever local series you choose, which is conceptually looser with ZHVI.
* **National weights** are used for all cities; homeownership rates and rent burdens differ by city. Metro definitions (Zillow MSAs) differ from BLS CPI areas.
* **Weights and prices of non-covered shelter** (farm dwellings, group housing, lodging away from home) are treated as national.
* **Method B** is a statistical summary of one national time series with R-squared 0.26 and a wide interval on beta; with a pooled beta it only rescales Method A by about 1.16.
* **Revisions.** BEA, ZORI and ZHVI are revised; recent months are the least reliable. This code does not do any real-time vintage analysis.

## Environment

R 4.5.2 with readxl, dplyr, tidyr, lubridate, readr, ggplot2 (all present); `sandwich` is used for Newey-West standard errors if installed (HAC columns are NA otherwise).
