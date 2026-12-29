#!/usr/bin/env Rscript
# run_demo.R -- builds the demonstration outputs: results for 8 large metros under both methods, sensitivity variants,
# sanity checks (printed and saved to output/sanity_checks.txt) and charts (output/*.png).
#   Rscript city_index/run_demo.R            (from anywhere; data files are read from the repository's data/ folder)
suppressPackageStartupMessages({library(dplyr); library(tidyr); library(readr)})
this_dir <- (function() { fa <- grep("^--file=", commandArgs(FALSE), value = TRUE)
  if (length(fa)) dirname(normalizePath(sub("^--file=", "", fa[1]))) else file.path(getwd(), "city_index") })()
options(city_index.dir = this_dir)
source(file.path(this_dir, "build_city_index.R"))
source(file.path(this_dir, "sanity_checks.R"))
source(file.path(this_dir, "plots.R"))

data_dir <- default_data_dir(); outdir <- file.path(this_dir, "output"); dir.create(outdir, showWarnings = FALSE)
options(width = 220, pillar.width = 220, tibble.width = 220)
log_file <- file.path(outdir, "sanity_checks.txt")

cities <- c("New York", "Los Angeles", "Chicago", "Dallas", "Houston", "Phoenix", "Miami", "San Francisco")
inputs <- load_inputs(data_dir)

# ---- main results: both methods, owner-occupied proxy = ZORI (default) --------------------------------------------
out_main <- build_city_index(cities, method = "both", inputs = inputs)
write_csv(out_main, file.path(outdir, "city_index_results.csv"))

# ---- variants -------------------------------------------------------------------------------------------------
out_zhvi <- build_city_index(cities, method = "pce_weights", owner_source = "zhvi", inputs = inputs, verbose = FALSE)
write_csv(out_zhvi, file.path(outdir, "city_index_methodA_owner_zhvi.csv"))
out_sep  <- build_city_index(cities, method = "regression", reg_pool = FALSE, inputs = inputs, verbose = FALSE)
out_lag  <- build_city_index(cities, method = "regression", include_lag = TRUE, inputs = inputs, verbose = FALSE)
out_diff <- build_city_index(cities, method = "regression", reg_spec = "diff", inputs = inputs, verbose = FALSE)
out_avgw <- build_city_index(cities, method = "pce_weights", weight_type = "average", inputs = inputs, verbose = FALSE)
out_ll12 <- build_city_index(cities, method = "pce_weights", local_lag = 12, base_date = "2016-01", inputs = inputs, verbose = FALSE)
variants <- bind_rows(
  out_main |> mutate(variant = ifelse(method == "pce_weights", "A default", "B default")),
  out_zhvi |> mutate(variant = "A owner=ZHVI"),
  out_avgw |> mutate(variant = "A avg weights"),
  out_sep  |> mutate(variant = "B separate betas"),
  out_lag  |> mutate(variant = "B +lag term"),
  out_diff |> mutate(variant = "B diff spec"),
  out_ll12 |> mutate(variant = "A zillow lag 12m"))
sens <- variants |> filter(!is.na(adj_12m)) |> group_by(variant, city) |>
  summarise(latest_adj_12m = adj_12m[which.max(date)], mean_adj_12m = mean(adj_12m), min = min(adj_12m), max = max(adj_12m), .groups = "drop")
write_csv(sens, file.path(outdir, "sensitivity_variants.csv"))

# ---- national control and wider universe (for sanity checks) ---------------------------------------------------------
out_us <- build_city_index("United States", method = "both", inputs = inputs, verbose = FALSE)
regs <- inputs$zori |> distinct(RegionID, RegionName, SizeRank) |> filter(SizeRank >= 1, SizeRank <= 25)
uni_a  <- build_city_index(regs$RegionName, "pce_weights", inputs = inputs, verbose = FALSE)
uni_ah <- build_city_index(regs$RegionName, "pce_weights", owner_source = "zhvi", inputs = inputs, verbose = FALSE)
uni_b  <- build_city_index(regs$RegionName, "regression", inputs = inputs, verbose = FALSE)
out_universe <- bind_rows(uni_a, uni_ah, uni_b)

# ---- sanity checks (printed + saved) ---------------------------------------------------------------------------------
sink(log_file, split = TRUE)
cat("City index sanity checks, run", format(Sys.time(), "%Y-%m-%d %H:%M"), "\n")
cat("Cities:", paste(unique(out_main$city), collapse = "; "), "\n")
cat("\nData coverage (first/last month per series); common sample end:", format(attr(out_main, "coverage")$common_end, "%Y-%m"), "\n")
print(as.data.frame(attr(out_main, "coverage")$series), row.names = FALSE)
cat("\nPer-city coverage:\n"); print(as.data.frame(attr(out_main, "coverage")$by_city), row.names = FALSE)
chk <- run_sanity_checks(inputs, out_main, out_us, out_zhvi, out_universe,
                         fred_path = file.path(data_dir, "fredgraph.csv"),
                         ntri_path = file.path(data_dir, "NewTenantRentIndex2025q1.xlsx"), outdir = outdir)
cat("\n", strrep("=", 100), "\nLatest month, 12-month % change by city and variant (adjustment = city minus national PCE, pp)\n", strrep("=", 100), "\n", sep = "")
print(as.data.frame(sens |> select(variant, city, latest_adj_12m) |> pivot_wider(names_from = variant, values_from = latest_adj_12m) |>
                      mutate(across(where(is.numeric), ~ round(.x, 2)))), row.names = FALSE)
cat("\nLatest national PCE 12-month inflation:", sprintf("%.2f%%", out_main$pce_infl_12m[which.max(out_main$date)]), "in", format(max(out_main$date), "%Y-%m"), "\n")
cat("\nMethod B regression used by the default run:\n"); print(attr(out_main, "regression")$coefs)
print(as.data.frame(attr(out_main, "regression")$fit), row.names = FALSE)
sink()

write_csv(chk$regression$coefs, file.path(outdir, "method_b_regression_variants.csv"))
write_csv(chk$regression$window_sensitivity, file.path(outdir, "method_b_window_sensitivity.csv"))
write_csv(attr(out_main, "regression")$coefs |> mutate(rho = attr(out_main, "regression")$rho), file.path(outdir, "method_b_regression_default.csv"))
write_csv(attr(out_main, "coverage")$by_city, file.path(outdir, "coverage_by_city.csv"))
write_csv(inputs$pce |> filter(key %in% c("tenant_rent", "owner_occ", "housing", "accomm"), date >= as.Date("2000-01-01")) |>
            select(key, date, nominal, share), file.path(outdir, "shelter_shares_of_pce.csv"))

wide <- out_main |> select(method, city, date, city_infl_12m) |> mutate(col = paste0(city, " [", ifelse(method == "pce_weights", "A", "B"), "]")) |>
  select(date, col, city_infl_12m) |> pivot_wider(names_from = col, values_from = city_infl_12m) |>
  left_join(out_main |> distinct(date, pce_infl_12m), by = "date") |> relocate(pce_infl_12m, .after = date) |> arrange(date)
write_csv(wide, file.path(outdir, "city_infl_12m_wide.csv"))

# ---- charts ------------------------------------------------------------------------------------------------------------
rn <- function(x) unique(out_main$city[grepl(paste0("^", x), out_main$city)])
s1 <- sapply(c("New York", "Los Angeles", "Chicago", "Dallas"), rn); s2 <- sapply(c("Houston", "Phoenix", "Miami", "San Francisco"), rn)
sub_a <- "Method A: national PCE inflation + sum of (PCE weight x [city minus U.S. Zillow shelter inflation])"
plot_cities_vs_pce(out_main, s1, file.path(outdir, "01_methodA_cities_set1.png"), title = "City-adjusted PCE inflation, Method A (1 of 2)", subtitle = sub_a)
plot_cities_vs_pce(out_main, s2, file.path(outdir, "02_methodA_cities_set2.png"), title = "City-adjusted PCE inflation, Method A (2 of 2)", subtitle = sub_a)
plot_methods(out_main, c(rn("Phoenix"), rn("San Francisco")), file.path(outdir, "03_methodA_vs_methodB.png"),
             title = "Method A (PCE weights) vs Method B (regression weights)",
             subtitle = "12-month inflation; solid = Method A, dashed = Method B (pooled shelter beta from national regression)")
plot_decomposition(out_main, rn("San Francisco"), file.path(outdir, "04_decomposition_san_francisco.png"),
                   title = "Where the San Francisco adjustment comes from (Method A)",
                   subtitle = "Top: city vs national 12-month inflation. Bottom: contribution of tenant-rent and owner-occupied gaps to the adjustment")
plot_owner_source(out_main, out_zhvi, c(rn("Phoenix"), rn("San Francisco")), file.path(outdir, "05_owner_proxy_zori_vs_zhvi.png"),
                  title = "Sensitivity of Method A to the owner-occupied proxy",
                  subtitle = "Solid = owner-occupied housing follows ZORI (default); dashed = follows ZHVI home values")
cat("\nOutputs written to", outdir, "\n")
