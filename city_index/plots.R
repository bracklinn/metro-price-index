# plots.R -- ggplot2 charts for the demo (max 5 lines per chart, national PCE line always included) ----------
suppressPackageStartupMessages(library(ggplot2))

ci_pal <- c("#000000", "#0072B2", "#D55E00", "#009E73", "#CC79A7")   # same palette as shelter_vs_pce.R

theme_ci <- function() {
  theme_minimal(base_size = 12) +
    theme(legend.position = "bottom", legend.title = element_blank(), panel.grid.minor = element_blank(),
          plot.title = element_text(face = "bold"), plot.subtitle = element_text(colour = "grey30"),
          plot.caption = element_text(colour = "grey40", size = 8, hjust = 0),
          strip.text = element_text(face = "bold", hjust = 0))
}

roll12_sum <- function(x) {
  n <- length(x); y <- rep(NA_real_, n)
  for (i in seq_len(n)) if (i >= 12 && !anyNA(x[(i - 11):i])) y[i] <- sum(x[(i - 11):i])
  y
}

cap_text <- function(extra = "") paste0("Sources: BEA PCE (SA), Zillow ZORI/ZHVI (SA). City index = national PCE inflation + shelter adjustment (see README).", extra)

save_plot <- function(p, file, w = 10, h = 6.2) ggsave(file, p, width = w, height = h, dpi = 150, bg = "white")

# Up to 4 cities + national PCE, 12-month % change (one method)
plot_cities_vs_pce <- function(out, cities, file, method = "pce_weights", title, subtitle = NULL) {
  stopifnot(length(cities) <= 4)
  d <- out |> filter(method == !!method, city %in% cities, !is.na(city_infl_12m))
  nat <- d |> filter(city == cities[1]) |> transmute(date, Series = "National PCE", v = pce_infl_12m)
  dd <- bind_rows(nat, d |> transmute(date, Series = city, v = city_infl_12m)) |>
    mutate(Series = factor(Series, levels = c("National PCE", cities)))
  cols <- setNames(ci_pal[seq_len(length(cities) + 1)], c("National PCE", cities))
  p <- ggplot(dd, aes(date, v, colour = Series, linewidth = Series)) +
    geom_hline(yintercept = 0, colour = "grey75") + geom_line() +
    scale_colour_manual(values = cols) +
    scale_linewidth_manual(values = setNames(c(1.4, rep(0.9, length(cities))), c("National PCE", cities))) +
    scale_x_date(date_breaks = "1 year", date_labels = "%Y") +
    labs(title = title, subtitle = subtitle, x = NULL, y = "12-month % change", caption = cap_text()) +
    guides(linewidth = "none") + theme_ci() + guides(colour = guide_legend(nrow = 1))
  save_plot(p, file); invisible(p)
}

# Method A vs Method B for two cities (colour = city, dashed = Method B)
plot_methods <- function(out, cities, file, title, subtitle = NULL) {
  stopifnot(length(cities) == 2)
  d <- out |> filter(city %in% cities, !is.na(city_infl_12m))
  lab <- function(m) ifelse(m == "pce_weights", "Method A", "Method B")
  nat <- d |> filter(city == cities[1], method == "pce_weights") |> transmute(date, Series = "National PCE", v = pce_infl_12m)
  dd <- bind_rows(nat, d |> transmute(date, Series = paste0(city, " - ", lab(method)), v = city_infl_12m))
  lv <- c("National PCE", as.vector(rbind(paste0(cities, " - Method A"), paste0(cities, " - Method B"))))
  dd$Series <- factor(dd$Series, levels = lv)
  cols <- setNames(c(ci_pal[1], ci_pal[2], ci_pal[2], ci_pal[3], ci_pal[3]), lv)
  lt <- setNames(c("solid", "solid", "dashed", "solid", "dashed"), lv)
  p <- ggplot(dd, aes(date, v, colour = Series, linetype = Series, linewidth = Series)) +
    geom_hline(yintercept = 0, colour = "grey75") + geom_line() +
    scale_colour_manual(values = cols) + scale_linetype_manual(values = lt) +
    scale_linewidth_manual(values = setNames(c(1.4, 0.9, 0.9, 0.9, 0.9), lv)) +
    scale_x_date(date_breaks = "1 year", date_labels = "%Y") +
    labs(title = title, subtitle = subtitle, x = NULL, y = "12-month % change", caption = cap_text()) +
    guides(linewidth = "none") + theme_ci() + guides(colour = guide_legend(nrow = 2, byrow = TRUE), linetype = guide_legend(nrow = 2, byrow = TRUE))
  save_plot(p, file, h = 6.6); invisible(p)
}

# Two panels: (top) national vs city 12-month inflation; (bottom) the adjustment split by component (12-month sums, pp)
plot_decomposition <- function(out, city, file, method = "pce_weights", title, subtitle = NULL) {
  d <- out |> filter(method == !!method, city == !!city) |> arrange(date) |>
    mutate(rent = roll12_sum(adj_rent_m), owner = roll12_sum(adj_owner_m), total = rent + owner) |> filter(!is.na(city_infl_12m))
  p1 <- "12-month inflation, %"; p2 <- "Adjustment, pp (12-month sum of monthly components)"
  lv <- c("National PCE", city, "Tenant rent component", "Owner-occupied component", "Total adjustment")
  dd <- bind_rows(
    d |> transmute(date, panel = p1, Series = "National PCE", v = pce_infl_12m),
    d |> transmute(date, panel = p1, Series = city, v = city_infl_12m),
    d |> transmute(date, panel = p2, Series = "Tenant rent component", v = rent),
    d |> transmute(date, panel = p2, Series = "Owner-occupied component", v = owner),
    d |> transmute(date, panel = p2, Series = "Total adjustment", v = total)) |>
    mutate(Series = factor(Series, levels = lv), panel = factor(panel, levels = c(p1, p2)))
  cols <- setNames(c(ci_pal[1], ci_pal[2], ci_pal[3], ci_pal[4], "#6A3D9A"), lv)
  p <- ggplot(dd, aes(date, v, colour = Series, linewidth = Series)) +
    geom_hline(yintercept = 0, colour = "grey75") + geom_line() +
    facet_wrap(~ panel, ncol = 1, scales = "free_y") +
    scale_colour_manual(values = cols) +
    scale_linewidth_manual(values = setNames(c(1.4, 0.9, 0.9, 0.9, 1.2), lv)) +
    scale_x_date(date_breaks = "1 year", date_labels = "%Y") +
    labs(title = title, subtitle = subtitle, x = NULL, y = NULL, caption = cap_text()) +
    guides(linewidth = "none") + theme_ci() + guides(colour = guide_legend(nrow = 2, byrow = TRUE))
  save_plot(p, file, h = 7.4); invisible(p)
}

# ZORI vs ZHVI as the owner-occupied proxy (Method A) for two cities
plot_owner_source <- function(out_zori, out_zhvi, cities, file, title, subtitle = NULL) {
  stopifnot(length(cities) == 2)
  both <- bind_rows(out_zori, out_zhvi) |> filter(method == "pce_weights", city %in% cities, !is.na(city_infl_12m))
  nat <- both |> filter(city == cities[1], owner_source == "zori") |> transmute(date, Series = "National PCE", v = pce_infl_12m)
  lab <- function(o) ifelse(o == "zori", "owner = ZORI", "owner = ZHVI")
  dd <- bind_rows(nat, both |> transmute(date, Series = paste0(city, " - ", lab(owner_source)), v = city_infl_12m))
  lv <- c("National PCE", as.vector(rbind(paste0(cities, " - owner = ZORI"), paste0(cities, " - owner = ZHVI"))))
  dd$Series <- factor(dd$Series, levels = lv)
  cols <- setNames(c(ci_pal[1], ci_pal[2], ci_pal[2], ci_pal[3], ci_pal[3]), lv)
  lt <- setNames(c("solid", "solid", "dashed", "solid", "dashed"), lv)
  p <- ggplot(dd, aes(date, v, colour = Series, linetype = Series, linewidth = Series)) +
    geom_hline(yintercept = 0, colour = "grey75") + geom_line() +
    scale_colour_manual(values = cols) + scale_linetype_manual(values = lt) +
    scale_linewidth_manual(values = setNames(c(1.4, 0.9, 0.9, 0.9, 0.9), lv)) +
    scale_x_date(date_breaks = "1 year", date_labels = "%Y") +
    labs(title = title, subtitle = subtitle, x = NULL, y = "12-month % change", caption = cap_text()) +
    guides(linewidth = "none") + theme_ci() + guides(colour = guide_legend(nrow = 2, byrow = TRUE), linetype = guide_legend(nrow = 2, byrow = TRUE))
  save_plot(p, file, h = 6.6); invisible(p)
}
