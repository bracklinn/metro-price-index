# sanity_checks.R -- numerical checks run by run_demo.R ---------------------------------------------
# Each function returns a tibble (and run_sanity_checks() prints them with a one-line verdict).

fmt <- function(x, d = 3) formatC(x, format = "f", digits = d)

# (1) Shelter weights -------------------------------------------------------------------------------
sanity_weights <- function(pce, dates = c("2000-01", "2010-01", "2015-01", "2019-12", "2023-12", "2026-11")) {
  s <- pce |> select(key, date, share, nominal) |> pivot_wider(names_from = key, values_from = c(share, nominal))
  tab <- s |> filter(date %in% as_month(dates)) |>
    transmute(date, tenant_rent = 100 * share_tenant_rent, owner_occ = 100 * share_owner_occ,
              core_shelter_used = 100 * (share_tenant_rent + share_owner_occ),
              housing_line153 = 100 * share_housing,
              housing_plus_accommodations = 100 * (share_housing + share_accomm))
  id <- s |> filter(!is.na(nominal_housing)) |>
    summarise(max_abs_gap_housing_vs_parts = max(abs(nominal_housing - (nominal_tenant_rent + nominal_owner_occ + nominal_farm_dwell + nominal_group_hsg))),
              max_abs_gap_total_vs_goods_services = max(abs(nominal_total - (nominal_goods + nominal_services))))
  rng <- s |> filter(date >= as_month("2015-01")) |> summarise(core_min = 100 * min(share_tenant_rent + share_owner_occ), core_max = 100 * max(share_tenant_rent + share_owner_occ))
  list(by_date = tab, identities = id, range_2015on = rng)
}

# Which weight timing best reproduces national PCE inflation from a partition of PCE (goods + services)?
sanity_weight_timing <- function(pce, from = "2000-01") {
  bind_rows(lapply(c("lagged", "average", "current"), function(wt) {
    ww <- pce_weights(pce, wt)
    d <- pce |> select(key, date, infl) |> left_join(ww, by = c("key", "date")) |>
      filter(key %in% c("goods", "services", "total")) |> pivot_wider(names_from = key, values_from = c(infl, w)) |>
      mutate(err = w_goods * infl_goods + w_services * infl_services - infl_total) |>
      filter(date >= as_month(from), !is.na(err))
    tibble(weight_type = wt, mean_abs_error_pp = mean(abs(d$err)), max_abs_error_pp = max(abs(d$err)), n = nrow(d))
  }))
}

# (2) National row must give a zero adjustment ---------------------------------------------------------------
sanity_national_zero <- function(us_out) {
  us_out |> filter(city == "United States") |> group_by(method) |>
    summarise(max_abs_adj_m = max(abs(adj_m), na.rm = TRUE),
              max_abs_city_minus_pce_12m = max(abs(city_infl_12m - pce_infl_12m), na.rm = TRUE),
              max_abs_index_gap = max(abs(city_index - pce_index), na.rm = TRUE), .groups = "drop")
}

# (3) PCE 12-month inflation vs FRED PCEPI_PC1 --------------------------------------------------------------
sanity_fred <- function(pce, fred_path, recent_months = 6) {
  f <- readr::read_csv(fred_path, show_col_types = FALSE, progress = FALSE) |>
    transmute(date = as.Date(observation_date), fred = PCEPI_PC1) |> filter(!is.na(fred))
  b <- pce |> filter(key == "total") |> arrange(date) |> transmute(date, bea = pct_change(price, 12)) |> filter(!is.na(bea))
  j <- inner_join(f, b, by = "date") |> mutate(diff = bea - fred)
  cut <- sort(j$date, decreasing = TRUE)[recent_months]
  old <- j |> filter(date < cut); rec <- j |> filter(date >= cut)
  tibble(n_overlap = nrow(j), first = min(j$date), last = max(j$date), fred_last_obs = max(f$date), bea_last_obs = max(b$date),
         max_abs_diff_before_recent = max(abs(old$diff)), max_abs_diff_last6m = max(abs(rec$diff)),
         mean_abs_diff_all = mean(abs(j$diff)), corr = cor(j$bea, j$fred),
         last_overlap_bea = j$bea[nrow(j)], last_overlap_fred = j$fred[nrow(j)])
}

# (4) Size of the 12-month city adjustments --------------------------------------------------------------------
sanity_adjustment_size <- function(out) {
  out |> filter(!is.na(adj_12m), city != "United States") |> group_by(method, owner_source, city) |>
    summarise(n = n(), min = min(adj_12m), p5 = quantile(adj_12m, .05), mean = mean(adj_12m), p95 = quantile(adj_12m, .95),
              max = max(adj_12m), latest = adj_12m[which.max(date)], share_abs_gt_2pp = mean(abs(adj_12m) > 2), .groups = "drop")
}

# (5) Method B regressions: all variants, flags, window sensitivity ----------------------------------------------
sanity_regression <- function(pce, weight_type = "lagged", start = "2000-01", end = NULL, hac_lag = 3) {
  variants <- expand.grid(spec = c("level", "diff"), pool = c(TRUE, FALSE), stringsAsFactors = FALSE)
  fits <- lapply(seq_len(nrow(variants)), function(i)
    estimate_regression_weights(pce, weight_type, start, end, variants$spec[i], variants$pool[i], hac_lag))
  coefs <- bind_rows(lapply(fits, function(r) bind_cols(r$fit |> select(spec, pooled, n, start, end, r2, adj_r2, sigma), r$coefs)))
  shelter_terms <- c("c_shelter", "c_rent", "c_owner", "dc_shelter", "dc_rent", "dc_owner")
  coefs <- coefs |> mutate(t_hac_vs_1 = ifelse(term %in% shelter_terms, (estimate - 1) / se_hac, NA_real_), flag = case_when(
    term %in% shelter_terms & estimate < 0 ~ "WRONG SIGN (negative)",
    term %in% shelter_terms & abs(t_hac) < 2 ~ "not significant (|t_HAC|<2)",
    TRUE ~ ""))
  wins <- tibble(start = c("1990-01", "2000-01", "2010-01", "2015-01"))
  sens <- bind_rows(lapply(wins$start, function(s) {
    r <- estimate_regression_weights(pce, weight_type, s, end, "level", TRUE, hac_lag)
    tibble(window_start = s, n = r$fit$n, rho = r$rho, beta_shelter = r$beta_rent,
           se_hac = r$coefs$se_hac[r$coefs$term == "c_shelter"], r2 = r$fit$r2)
  }))
  list(coefs = coefs, window_sensitivity = sens)
}

# (6) Optional national rent cross-check against the BLS New Tenant Rent Index --------------------------------------
sanity_ntri <- function(path, inputs, from = "2016Q1") {
  d <- suppressMessages(readxl::read_excel(path, sheet = "Data", skip = 1, col_types = "text"))
  d <- d |> transmute(q = toupper(date), ntr = suppressWarnings(as.numeric(NTR_4qtr_Change)), atrr = suppressWarnings(as.numeric(ATRR_4qtr_Change)))
  qtr <- function(x) paste0(format(x, "%Y"), "Q", ceiling(as.integer(format(x, "%m")) / 3))
  zus <- inputs$zori |> filter(RegionName == "United States") |> mutate(q = qtr(date)) |> group_by(q) |> filter(n() == 3) |>
    summarise(zori_level = mean(value), .groups = "drop")
  bea <- inputs$pce |> filter(key == "tenant_rent") |> mutate(q = qtr(date)) |> group_by(q) |> summarise(bea_level = mean(price), .groups = "drop")
  j <- d |> left_join(zus, by = "q") |> left_join(bea, by = "q") |> arrange(q) |>
    mutate(zori_4q = 100 * (log(zori_level) - log(lag(zori_level, 4))), bea_rent_4q = 100 * (log(bea_level) - log(lag(bea_level, 4)))) |>
    filter(q >= from, !is.na(ntr), !is.na(zori_4q), !is.na(bea_rent_4q))
  list(sample = c(first = min(j$q), last = max(j$q), n = nrow(j)),
       means = j |> summarise(across(c(ntr, atrr, zori_4q, bea_rent_4q), mean)),
       corr = round(cor(j[, c("ntr", "atrr", "zori_4q", "bea_rent_4q")]), 2))
}


# (7) Lead/lag of national Zillow series vs the BEA components they stand in for (informs the owner-proxy default)
# corr( BEA 12-month change at t , Zillow 12-month change at t-k ), common sample from 2016 (first ZORI 12-month change).
sanity_leadlag <- function(inputs, max_lag = 24, from = "2016-01") {
  z12 <- function(tab, nm) tab |> filter(RegionName == "United States") |> arrange(date) |> transmute(date, !!nm := pct_change(value, 12))
  b12 <- function(k, nm) inputs$pce |> filter(key == k) |> arrange(date) |> transmute(date, !!nm := pct_change(price, 12))
  d <- z12(inputs$zori, "zori") |> full_join(z12(inputs$zhvi, "zhvi"), by = "date") |>
    left_join(b12("tenant_rent", "bea_rent"), by = "date") |> left_join(b12("owner_occ", "bea_owner"), by = "date") |>
    arrange(date) |> filter(date >= as_month(from))
  pairs <- list(c("zori", "bea_rent"), c("zori", "bea_owner"), c("zhvi", "bea_owner"), c("zhvi", "bea_rent"))
  bind_rows(lapply(pairs, function(p) {
    r <- sapply(0:max_lag, function(k) { x <- dplyr::lag(d[[p[1]]], k); ok <- !is.na(x) & !is.na(d[[p[2]]]); cor(x[ok], d[[p[2]]][ok]) })
    tibble(zillow = p[1], bea = p[2], corr_lag0 = r[1], best_lag_months = which.max(r) - 1, corr_at_best_lag = max(r))
  }))
}

# Driver that prints everything with verdicts ---------------------------------------------------------------------
run_sanity_checks <- function(inputs, out_main, out_us, out_zhvi, out_universe, fred_path, ntri_path, outdir,
                              weight_type = "lagged", reg_start = "2000-01", reg_end = NULL, hac_lag = 3) {
  pr <- function(x, ...) print(as.data.frame(x), digits = 3, row.names = FALSE, ...)
  hdr <- function(s) cat("\n", strrep("=", 100), "\n", s, "\n", strrep("=", 100), "\n", sep = "")
  pce <- inputs$pce
  res <- list()

  hdr("(1) Shelter weights (nominal expenditure share of total PCE, percent)")
  w <- sanity_weights(pce); res$weights <- w
  pr(w$by_date); cat("\nIdentity checks (max abs gap, $ millions annual rate; BEA rounding):\n"); pr(w$identities)
  cat(sprintf("\nCore shelter used (tenant rent + owner-occupied) ranged %.1f%% to %.1f%% of PCE over 2015-2026; one-seventh = 14.3%%, one-sixth = 16.7%%.\n",
              w$range_2015on$core_min, w$range_2015on$core_max))
  cat("Weight-timing test (goods + services partition reproducing PCE inflation, 2000+):\n"); pr(sanity_weight_timing(pce))

  hdr("(2) National control: city = 'United States' must get a zero adjustment")
  z <- sanity_national_zero(out_us); res$national_zero <- z; pr(z)
  cat(if (all(z$max_abs_adj_m < 1e-10)) "PASS: adjustment is zero to machine precision.\n" else "FAIL: nonzero national adjustment.\n")

  hdr("(3) PCE 12-month inflation vs FRED PCEPI_PC1 (fredgraph.csv)")
  f <- sanity_fred(pce, fred_path); res$fred <- f; pr(f)
  cat(if (f$max_abs_diff_before_recent < 0.001)
        sprintf("PASS: identical to FRED PCEPI_PC1 (max abs diff %.5f pp) for all months except the last 6, where the BEA file (newer vintage) differs by up to %.3f pp.\n",
                f$max_abs_diff_before_recent, f$max_abs_diff_last6m) else
        "CHECK: differences above 0.001 pp before the most recent months.\n")

  hdr("(4) Size of 12-month city adjustments (pp of 12-month inflation; city minus national PCE)")
  a <- sanity_adjustment_size(bind_rows(out_main, out_zhvi)); res$adjustment_size <- a
  pr(a |> mutate(across(c(min, p5, mean, p95, max, latest), ~ round(.x, 2)), share_abs_gt_2pp = round(share_abs_gt_2pp, 2)))
  u <- out_universe |> filter(!is.na(adj_12m), city != "United States") |> group_by(method, owner_source) |>
    summarise(n_cities = n_distinct(city), p01 = quantile(adj_12m, .01), p05 = quantile(adj_12m, .05), median = median(adj_12m),
              p95 = quantile(adj_12m, .95), p99 = quantile(adj_12m, .99), max_abs = max(abs(adj_12m)), .groups = "drop")
  cat("\nWider universe (the", n_distinct(out_universe$city[out_universe$city != "United States"]), "largest metros, all months):\n"); pr(u |> mutate(across(where(is.numeric), ~ round(.x, 2))))
  res$universe <- u
  cat(if (max(a$max[a$owner_source == "zori"], -a$min[a$owner_source == "zori"]) < 5) "PASS (ZORI owner proxy): adjustments are within a few points everywhere.\n" else
        "CHECK: some adjustments exceed 5 pp.\n")

  hdr("(5) Method B national regression")
  r <- sanity_regression(pce, weight_type, reg_start, reg_end, hac_lag); res$regression <- r
  rr <- r$coefs |> mutate(across(c(estimate, se_ols, se_hac, t_hac, t_hac_vs_1, r2, adj_r2), ~ round(.x, 3)), p_hac = signif(p_hac, 2)) |>
    select(spec, pooled, n, term, estimate, se_ols, se_hac, t_hac, t_hac_vs_1, p_hac, r2, flag)
  pr(rr)
  cat("\nWindow sensitivity of the pooled level-spec shelter coefficient:\n"); pr(r$window_sensitivity |> mutate(across(where(is.numeric), ~ round(.x, 3))))
  cat("\nCorrelation of national monthly rent and owner-occupied contributions (reg window):\n")
  nd <- national_regression_data(pce, weight_type) |> filter(date >= as_month(reg_start))
  cat(sprintf("  corr(c_rent, c_owner) = %.2f ; corr(infl_rent, infl_owner) = %.2f\n", cor(nd$c_rent, nd$c_owner, use = "complete"),
              cor(pce$infl[pce$key == "tenant_rent" & pce$date >= as_month(reg_start)], pce$infl[pce$key == "owner_occ" & pce$date >= as_month(reg_start)], use = "complete")))

  hdr("(6) Extra: national rent cross-check vs BLS New Tenant Rent Index (4-quarter log changes, %)")
  if (file.exists(ntri_path)) {
    n <- sanity_ntri(ntri_path, inputs); res$ntri <- n
    cat("Sample:", paste(names(n$sample), n$sample, collapse = "; "), "\nMeans (%):\n"); pr(n$means |> mutate(across(everything(), ~ round(.x, 2))))
    cat("Correlations:\n"); print(n$corr)
  } else cat("NewTenantRentIndex file not found; skipped.\n")

  hdr("(7) Timing: do Zillow 12-month changes lead the BEA shelter components? (national, 2016+)")
  ll <- sanity_leadlag(inputs); res$leadlag <- ll; pr(ll |> mutate(across(where(is.numeric), ~ round(.x, 2))))
  cat("best_lag_months = k maximising corr(BEA change at t, Zillow change at t-k). Method A/B use k = 0 (no lag).\n")

  invisible(res)
}
