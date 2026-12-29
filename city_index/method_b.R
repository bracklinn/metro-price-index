# method_b.R -- Method B: regression-weight method -------------------------------------------------
#
# Step 1 (national, BEA data only). Monthly OLS on the national series
#
#   level spec (default):  pi_t = a + rho * pi_{t-1} + sum_j beta_j * c_j,t + e_t
#   diff  spec            :  pi_t = a + rho * pi_{t-1} + sum_j beta_j * (c_j,t - c_j,t-1) + e_t
#
#   pi_t     national PCE inflation, monthly % change
#   c_j,t    contribution of shelter component j = w_j,t * pi_j,t   (pp of PCE inflation; w = Method A weight, pi_j = BEA
#            monthly % change of the component price index). Components: tenant rent (154), owner-occupied (160).
#   `pool = TRUE` (default) uses a single shelter contribution c_t = c_rent,t + c_owner,t and one beta; `pool = FALSE`
#            estimates beta_rent and beta_owner separately (rent and owner-occupied contributions are ~0.9 correlated,
#            so the separate coefficients are unstable -- see README / sanity checks).
#
# Step 2 (city). The estimated betas replace the implicit "1" of Method A on the contribution gaps
#
#   G_j,c,t = w_j,t * ( m_j,c,t - m_j,US,t )                       (same objects as in Method A)
#   level spec, include_lag = FALSE (default):  adj_c,t = sum_j beta_j * G_j,c,t
#   level spec, include_lag = TRUE            :  adj_c,t = rho * adj_c,t-1 + sum_j beta_j * G_j,c,t
#   diff  spec (lag necessarily included)     :  adj_c,t = rho * adj_c,t-1 + sum_j beta_j * (G_j,c,t - G_j,c,t-1)
#   city inflation = national PCE inflation + adj_c,t
#
# Why the lag term is left out of the default adjustment: rho * pi_{t-1} is the same for the city and the nation (the
# city is "national PCE + local shelter gap"), so it cancels out of city-minus-national. It carries the persistence of the
# national series; the betas carry the shelter pass-through. With include_lag = TRUE the *local gap* itself is made
# persistent (long-run multiplier beta/(1-rho)), which is a stronger assumption than the regression supports.
# The diff spec needs the recursion because otherwise a permanent local rent gap (constant G) would have zero effect.

# National regression data -----------------------------------------------------------------------
national_regression_data <- function(pce, weight_type = "lagged") {
  w <- pce_weights(pce, weight_type)
  pce |> filter(key %in% c("total", "tenant_rent", "owner_occ")) |>
    left_join(w, by = c("key", "date")) |>
    select(key, date, infl, w) |>
    mutate(c = w * infl) |>
    pivot_wider(names_from = key, values_from = c(infl, c), id_cols = date) |>
    arrange(date) |>
    transmute(date, pi = infl_total, pi_lag = lag(infl_total),
              c_rent = c_tenant_rent, c_owner = c_owner_occ, c_shelter = c_tenant_rent + c_owner_occ,
              dc_rent = c_rent - lag(c_rent), dc_owner = c_owner - lag(c_owner), dc_shelter = c_shelter - lag(c_shelter))
}

# Estimate the national regression. Returns a list with tidy coefficients, fit statistics and the betas.
estimate_regression_weights <- function(pce, weight_type = "lagged", start = "2000-01", end = NULL,
                                        spec = c("level", "diff"), pool = TRUE, hac_lag = 3) {
  spec <- match.arg(spec)
  d <- national_regression_data(pce, weight_type)
  start <- as_month(start); end <- if (is.null(end)) max(d$date[!is.na(d$pi)]) else as_month(end)
  rhs <- if (spec == "level") (if (pool) "c_shelter" else c("c_rent", "c_owner")) else (if (pool) "dc_shelter" else c("dc_rent", "dc_owner"))
  d <- d |> filter(date >= start, date <= end) |> filter(if_all(all_of(c("pi", "pi_lag", rhs)), ~ !is.na(.x)))
  if (nrow(d) < 30) stop("Regression sample too short (", nrow(d), " months).")
  f <- stats::reformulate(c("pi_lag", rhs), response = "pi")
  m <- stats::lm(f, data = d)
  sm <- summary(m)
  se_ols <- sm$coefficients[, "Std. Error"]
  hac <- if (requireNamespace("sandwich", quietly = TRUE) && hac_lag >= 0)
    sqrt(diag(sandwich::NeweyWest(m, lag = hac_lag, prewhite = FALSE))) else rep(NA_real_, length(se_ols))
  est <- unname(coef(m)); tt <- est / hac
  coefs <- tibble(term = names(coef(m)), estimate = est, se_ols = unname(se_ols), se_hac = unname(hac),
                  t_ols = est / unname(se_ols), t_hac = tt,
                  p_hac = 2 * stats::pt(-abs(tt), df = m$df.residual))
  fit <- tibble(spec = spec, pooled = pool, n = nrow(d), start = min(d$date), end = max(d$date),
                r2 = sm$r.squared, adj_r2 = sm$adj.r.squared, sigma = sm$sigma, hac_lag = hac_lag,
                weight_type = weight_type)
  b <- function(term) if (term %in% coefs$term) coefs$estimate[coefs$term == term] else NA_real_
  list(coefs = coefs, fit = fit, spec = spec, pool = pool, rho = b("pi_lag"),
       beta_rent  = if (pool) b(rhs) else b(rhs[1]),
       beta_owner = if (pool) b(rhs) else b(rhs[2]),
       formula = deparse(f), model = m, data = d)
}

# Linear AR(1) recursion y_t = rho * y_{t-1} + x_t, y_0 = 0; NA input gives NA output and restarts the recursion.
ar_recursion <- function(x, rho) {
  y <- rep(NA_real_, length(x)); prev <- 0
  for (t in seq_along(x)) {
    if (is.na(x[t])) { prev <- 0; next }
    y[t] <- rho * prev + x[t]; prev <- y[t]
  }
  y
}

# Method B city adjustment (see header). `panel` has w_*, m_*_city, m_*_us columns, one block per city.
adjust_method_b <- function(panel, reg, include_lag = FALSE) {
  use_lag <- include_lag || reg$spec == "diff"
  rho <- reg$rho
  one <- function(G, beta) {
    x <- if (reg$spec == "diff") { prev <- dplyr::lag(G); if (any(!is.na(G))) prev[which(!is.na(G))[1]] <- 0; G - prev } else G
    if (use_lag) ar_recursion(beta * x, rho) else beta * x
  }
  panel |> add_contribution_gaps() |>
    group_by(city) |> arrange(date, .by_group = TRUE) |>
    mutate(coef_rent = reg$beta_rent, coef_owner = reg$beta_owner,
           adj_rent_m  = one(contrib_gap_rent,  reg$beta_rent),
           adj_owner_m = one(contrib_gap_owner, reg$beta_owner),
           adj_m = adj_rent_m + adj_owner_m) |>
    ungroup()
}
