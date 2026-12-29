# build_city_index.R -- main entry point -------------------------------------------------------
#   source("city_index/build_city_index.R")
#   out <- build_city_index(c("New York", "Houston"), method = "both")
# See README.md for the methodology and run_city_index.R for the command-line driver.

.ci_dir0 <- (function() {
  o <- getOption("city_index.dir"); if (!is.null(o)) return(o)
  of <- tryCatch(sys.frame(1)$ofile, error = function(e) NULL)
  if (!is.null(of) && file.exists(of)) return(dirname(normalizePath(of)))
  fa <- grep("^--file=", commandArgs(FALSE), value = TRUE)
  if (length(fa)) return(dirname(normalizePath(sub("^--file=", "", fa[1]))))
  if (file.exists("city_index/utils.R")) return("city_index")
  if (file.exists("utils.R")) return(".")
  stop("Cannot locate the city_index directory; set options(city_index.dir = '/path/to/city_index').")
})()
options(city_index.dir = normalizePath(.ci_dir0))
for (f in c("utils.R", "load_data.R", "method_a.R", "method_b.R")) source(file.path(.ci_dir0, f))

resolve_methods <- function(method) {
  m <- tolower(method)
  m[m %in% c("a", "pce_weights", "pce", "method_a")]            <- "pce_weights"
  m[m %in% c("b", "regression", "reg", "method_b")]              <- "regression"
  if (any(m == "both")) m <- c("pce_weights", "regression")
  bad <- setdiff(m, c("pce_weights", "regression"))
  if (length(bad)) stop("Unknown method: ", paste(bad, collapse = ", "), ". Use 'pce_weights', 'regression' or 'both'.")
  unique(m)
}

# Chain one city's monthly inflation into an index; see header of utils.R::chain_index.
# Returns the city_index vector and the base month actually used.
index_for_city <- function(dates, pi_m, base_date, label) {
  ok <- !is.na(pi_m)
  if (!any(ok)) return(list(index = rep(NA_real_, length(pi_m)), base = as.Date(NA)))
  s <- which(ok)[1]
  e <- s + (which(!ok[s:length(ok)])[1] - 2)                         # last month of the first contiguous valid run
  if (is.na(e)) e <- length(ok)
  lo <- max(s - 1, 1)
  base_idx <- match(as_month(base_date), dates)
  if (is.na(base_idx) || base_idx < lo || base_idx > e) {
    warning(sprintf("%s: base_date %s is outside the months where the city index can be built (%s to %s); rebased to %s.",
                    label, format(as_month(base_date), "%Y-%m"), format(dates[lo], "%Y-%m"), format(dates[e], "%Y-%m"),
                    format(dates[lo], "%Y-%m")), call. = FALSE)
    base_idx <- lo
  }
  if (e < length(ok) && any(!is.na(pi_m[(e + 1):length(ok)])))
    warning(sprintf("%s: unfilled gap in the Zillow data after %s; the chained index stops there.", label, format(dates[e], "%Y-%m")), call. = FALSE)
  list(index = chain_index(pi_m, base_idx), base = dates[base_idx])
}

#' Build city-level inflation indexes
#'
#' @param cities character vector of metro names, matched flexibly against Zillow RegionName
#'   ("New York, NY", "new york", "San Fran"). "United States" returns the national control (adjustment = 0).
#' @param method "pce_weights" (Method A), "regression" (Method B), or "both" / a vector of the two.
#' @param owner_source "zori" (default) or "zhvi": local price series for owner-occupied housing (see README).
#' @param zori_type,zori_sa which ZORI file to use ("sfrcondomfr", "sfr" or "mfr"; seasonally adjusted TRUE/FALSE).
#' @param weight_type "lagged" (default: nominal share in t-1), "average" of t-1 and t, or "current".
#' @param base_date month where the city index equals 100 (default 2015-01, the first ZORI month).
#' @param start,end optional first/last month of the returned rows. `end` is capped at the common last month of all inputs.
#' @param max_gap interior gaps in a Zillow series up to this many months are interpolated (log-linear); longer gaps stay NA.
#' @param local_lag months by which the Zillow city and U.S. monthly changes are lagged before forming the gaps (default 0 =
#'   contemporaneous). BEA shelter prices trail Zillow by roughly a year (see sanity check 7), so 12 is a sensible alternative;
#'   the first `local_lag` months of the index are then lost.
#' @param reg_start,reg_end,reg_spec,reg_pool,include_lag,hac_lag Method B settings (see method_b.R).
#' @param data_dir folder with pce.xlsx and the Zillow files (default: the repository's data/ folder, i.e. `../data` relative
#'   to city_index/; or set options(city_index.data_dir = ...)).
#' @param inputs optional pre-loaded result of load_inputs() (skips file reading).
#' @param strict if TRUE any unmatched city is an error (default: warn and drop; error only if none match).
#' @return a tidy tibble, one row per method x city x month. Attributes: "matches", "coverage", "regression", "settings".
build_city_index <- function(cities,
                             method = "pce_weights",
                             owner_source = c("zori", "zhvi"),
                             zori_type = "sfrcondomfr", zori_sa = TRUE,
                             weight_type = c("lagged", "average", "current"),
                             base_date = "2015-01", start = NULL, end = NULL, max_gap = 3, local_lag = 0,
                             reg_start = "2000-01", reg_end = NULL, reg_spec = c("level", "diff"), reg_pool = TRUE,
                             include_lag = FALSE, hac_lag = 3,
                             data_dir = default_data_dir(),
                             inputs = NULL, strict = FALSE, verbose = TRUE) {
  methods <- resolve_methods(method)
  if (length(local_lag) != 1 || is.na(local_lag) || local_lag < 0 || local_lag != round(local_lag)) stop("`local_lag` must be a non-negative integer.")
  owner_source <- match.arg(owner_source); weight_type <- match.arg(weight_type); reg_spec <- match.arg(reg_spec)
  if (missing(cities) || !length(cities)) stop("`cities` must name at least one metro area.")
  say <- function(...) if (verbose) message(...)

  if (is.null(inputs)) inputs <- load_inputs(data_dir, zori_type, zori_sa)
  pce <- inputs$pce

  # ---- 1. match city names (against the ZORI file, which is needed for every city) -------------
  regions <- inputs$zori |> distinct(RegionID, RegionName, SizeRank)
  mt <- match_cities(cities, regions)
  if (any(!mt$matched)) {
    msg <- sprintf("No Zillow metro matches: %s. (Names look like 'New York, NY'; run unique(inputs$zori$RegionName) to list them.)",
                   paste(mt$input[!mt$matched], collapse = ", "))
    if (strict || !any(mt$matched)) stop(msg, call. = FALSE) else warning(msg, call. = FALSE)
  }
  mt <- mt |> filter(matched) |> distinct(RegionID, .keep_all = TRUE)
  for (i in which(nzchar(mt$note))) say(sprintf("Note: '%s' -> %s (%s)", mt$input[i], mt$RegionName[i], mt$note[i]))
  if (owner_source == "zhvi") {
    nozhvi <- !(mt$RegionID %in% inputs$zhvi$RegionID)
    if (any(nozhvi)) {
      msg <- sprintf("Not in the ZHVI file, dropped (owner_source = 'zhvi'): %s", paste(mt$RegionName[nozhvi], collapse = ", "))
      if (strict) stop(msg, call. = FALSE) else warning(msg, call. = FALSE)
      mt <- mt[!nozhvi, ]
    }
    if (!nrow(mt)) stop("No city left after requiring ZHVI coverage.", call. = FALSE)
  }
  ids <- mt$RegionID

  # ---- 2. Zillow monthly % changes (city and national row) --------------------------------------
  us_zori <- inputs$zori$RegionID[inputs$zori$RegionName == "United States"][1]
  us_zhvi <- inputs$zhvi$RegionID[inputs$zhvi$RegionName == "United States"][1]
  zr <- zillow_monthly_changes(inputs$zori, unique(c(us_zori, ids)), max_gap)
  zh <- if (owner_source == "zhvi") zillow_monthly_changes(inputs$zhvi, unique(c(us_zhvi, ids)), max_gap) else NULL
  own_tab <- if (owner_source == "zhvi") zh else zr
  own_us_id <- if (owner_source == "zhvi") us_zhvi else us_zori

  # ---- 3. sample window: common end across PCE (prices and expenditures) and the national Zillow rows ----
  last_ok <- function(d, col) max(d$date[!is.na(d[[col]])])
  pce_tot <- pce |> filter(key == "total")
  ends <- c(pce_price = last_ok(pce_tot, "price"), pce_nominal = last_ok(pce_tot, "nominal"),
            zori_us = last_ok(zr |> filter(RegionID == us_zori), "level"))
  if (owner_source == "zhvi") ends <- c(ends, zhvi_us = last_ok(zh |> filter(RegionID == us_zhvi), "level"))
  common_end <- min(ends)
  end_use <- if (is.null(end)) common_end else min(as_month(end), common_end)
  if (!is.null(end) && as_month(end) > common_end)
    warning(sprintf("`end` (%s) is after the last month common to all inputs (%s); using %s.",
                    format(as_month(end), "%Y-%m"), format(common_end, "%Y-%m"), format(common_end, "%Y-%m")), call. = FALSE)
  grid_start <- min(zr$date[zr$RegionID == us_zori & !is.na(zr$level)])
  dates <- seq(grid_start, end_use, by = "month")
  say(sprintf("Common sample end: %s (last obs: %s)", format(common_end, "%Y-%m"),
              paste(sprintf("%s %s", names(ends), format(ends, "%Y-%m")), collapse = "; ")))

  # ---- 4. assemble panel: national PCE + weights + local Zillow changes -----------------------------
  nat <- pce_tot |> select(date, pce_price = price, pce_infl_m = infl)
  w <- pce_weights(pce, weight_type) |> filter(key %in% c("tenant_rent", "owner_occ")) |>
    pivot_wider(names_from = key, values_from = w) |> rename(w_rent = tenant_rent, w_owner = owner_occ)
  rent_us   <- zr |> filter(RegionID == us_zori) |> select(date, m_rent_us = m)
  own_us    <- own_tab |> filter(RegionID == own_us_id) |> select(date, m_owner_us = m)
  rent_city <- zr |> filter(RegionID %in% ids) |> select(RegionID, date, m_rent_city = m, interp_rent = interpolated)
  own_city  <- own_tab |> filter(RegionID %in% ids) |> select(RegionID, date, m_owner_city = m, interp_owner = interpolated)
  panel <- tidyr::expand_grid(RegionID = ids, date = dates) |>
    left_join(mt |> select(RegionID, city = RegionName), by = "RegionID") |>
    left_join(nat, by = "date") |> left_join(w, by = "date") |>
    left_join(rent_us, by = "date") |> left_join(own_us, by = "date") |>
    left_join(rent_city, by = c("RegionID", "date")) |> left_join(own_city, by = c("RegionID", "date")) |>
    mutate(across(c(interp_rent, interp_owner), ~ tidyr::replace_na(.x, FALSE))) |>
    rename(region_id = RegionID)
  if (local_lag > 0)   # shift the Zillow side only: weights and national PCE stay at month t
    panel <- panel |> group_by(region_id) |> arrange(date, .by_group = TRUE) |>
      mutate(across(c(m_rent_city, m_rent_us, m_owner_city, m_owner_us, interp_rent, interp_owner), ~ dplyr::lag(.x, local_lag))) |>
      ungroup() |> mutate(across(c(interp_rent, interp_owner), ~ tidyr::replace_na(.x, FALSE)))

  # ---- 5. adjustments by method -----------------------------------------------------------------
  results <- list(); reg <- NULL
  if ("pce_weights" %in% methods) results$pce_weights <- adjust_method_a(panel) |> mutate(method = "pce_weights")
  if ("regression" %in% methods) {
    reg <- estimate_regression_weights(pce, weight_type, reg_start, reg_end, reg_spec, reg_pool, hac_lag)
    say(sprintf("Method B (%s spec, %s): n=%d %s..%s, rho=%.3f, beta_rent=%.3f, beta_owner=%.3f",
                reg$spec, if (reg_pool) "pooled shelter" else "separate components", reg$fit$n,
                format(reg$fit$start, "%Y-%m"), format(reg$fit$end, "%Y-%m"), reg$rho, reg$beta_rent, reg$beta_owner))
    results$regression <- adjust_method_b(panel, reg, include_lag) |> mutate(method = "regression")
  }

  # ---- 6. chain into indexes, 12-month changes ----------------------------------------------------
  finish <- function(d) {
    d <- d |> arrange(date) |> mutate(city_infl_m = pce_infl_m + adj_m)
    ix <- index_for_city(d$date, d$city_infl_m, base_date, sprintf("%s [%s]", d$city[1], d$method[1]))
    d$city_index <- ix$index; d$base_month <- ix$base
    b <- match(ix$base, d$date)
    d$pce_index <- if (is.na(b)) NA_real_ else 100 * d$pce_price / d$pce_price[b]
    d$city_infl_12m <- pct_change(d$city_index, 12)
    d$pce_infl_12m  <- pct_change(d$pce_price, 12)
    d$adj_12m <- d$city_infl_12m - d$pce_infl_12m
    d
  }
  allres <- bind_rows(results)
  out <- bind_rows(lapply(split(allres, interaction(allres$method, allres$region_id, drop = TRUE)), finish))
  out <- out |> mutate(owner_source = owner_source) |>
    select(method, city, region_id, owner_source, date,
           pce_infl_m, adj_rent_m, adj_owner_m, adj_m, city_infl_m,
           pce_infl_12m, city_infl_12m, adj_12m, city_index, pce_index, base_month,
           w_rent, w_owner, coef_rent, coef_owner, gap_rent_m, gap_owner_m, interp_rent, interp_owner) |>
    arrange(method, city, date)
  if (!is.null(start)) out <- out |> filter(date >= as_month(start))

  # ---- 7. coverage report -------------------------------------------------------------------------------
  cov_city <- out |> group_by(method, city) |> summarise(
    first_adjustment = suppressWarnings(min(date[!is.na(adj_m)])), last_adjustment = suppressWarnings(max(date[!is.na(adj_m)])),
    first_12m_change = suppressWarnings(min(date[!is.na(city_infl_12m)])), last_12m_change = suppressWarnings(max(date[!is.na(city_infl_12m)])),
    n_interpolated = sum(interp_rent | interp_owner), .groups = "drop")
  if (verbose && any(cov_city$last_adjustment < end_use, na.rm = TRUE))
    say("Some cities end before the common sample end; see attr(, 'coverage')$by_city.")

  attr(out, "matches")    <- mt
  attr(out, "coverage")   <- list(series = coverage_table(inputs), common_end = common_end, by_city = cov_city)
  attr(out, "regression") <- reg
  attr(out, "settings")   <- list(methods = methods, owner_source = owner_source, zori_type = zori_type, zori_sa = zori_sa,
                                  weight_type = weight_type, base_date = base_date, max_gap = max_gap, local_lag = local_lag, reg_start = reg_start,
                                  reg_end = reg_end, reg_spec = reg_spec, reg_pool = reg_pool, include_lag = include_lag)
  out
}
