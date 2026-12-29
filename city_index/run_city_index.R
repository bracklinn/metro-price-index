#!/usr/bin/env Rscript
# run_city_index.R -- command-line driver for build_city_index()
#
# Examples (run from anywhere):
#   Rscript city_index/run_city_index.R --cities "New York; Chicago; Houston" --method both
#   Rscript city_index/run_city_index.R --cities "Phoenix, AZ" --method pce_weights --owner-source zhvi --out output/phoenix.csv
#   Rscript city_index/run_city_index.R --help
# City names are separated by ';' (Zillow names themselves contain commas).

this_dir <- (function() { fa <- grep("^--file=", commandArgs(FALSE), value = TRUE)
  if (length(fa)) dirname(normalizePath(sub("^--file=", "", fa[1]))) else file.path(getwd(), "city_index") })()
options(city_index.dir = this_dir)
source(file.path(this_dir, "build_city_index.R"))

usage <- function() cat("
Usage: Rscript run_city_index.R --cities \"City1; City2; ...\" [options]

  --cities STR         metros, separated by ';' (flexible matching against Zillow RegionName; 'United States' = zero-adjustment control)
  --method STR         pce_weights (Method A, default) | regression (Method B) | both
  --owner-source STR   zori (default) | zhvi : local series used for owner-occupied housing
  --zori-type STR      sfrcondomfr (default) | sfr | mfr
  --nsa                use the not-seasonally-adjusted ZORI file (default: SA)
  --weight-type STR    lagged (default) | average | current
  --base-date YYYY-MM  month where the city index = 100 (default 2015-01)
  --start YYYY-MM      first month in the output (default: all)
  --end YYYY-MM        last month in the output (default: last month common to all inputs)
  --max-gap N          interpolate interior Zillow gaps up to N months (default 3)
  --local-lag N        lag the Zillow city/U.S. changes by N months before forming gaps (default 0; try 12)
  --reg-start YYYY-MM  Method B estimation window start (default 2000-01)
  --reg-end YYYY-MM    Method B estimation window end (default: last month)
  --reg-spec STR       level (default) | diff
  --separate           Method B: separate betas for tenant rent and owner-occupied (default: one pooled shelter beta)
  --include-lag        Method B: carry the lagged-dependent-variable term into the city gap (default: off)
  --strict             error if any city cannot be matched
  --data-dir PATH      folder with pce.xlsx and the Zillow files (default: the repository's data/ folder)
  --out PATH           CSV to write (default: city_index/output/city_index_cli.csv)
  --quiet              suppress progress messages
  --help
\n")

args <- commandArgs(trailingOnly = TRUE)
if (!length(args) || "--help" %in% args || "-h" %in% args) { usage(); quit(status = 0) }
flags <- c("--nsa", "--separate", "--include-lag", "--strict", "--quiet")
opt <- list(); i <- 1
while (i <= length(args)) {
  a <- args[i]
  if (!startsWith(a, "--")) stop("Unexpected argument: ", a)
  key <- sub("^--", "", a)
  if (a %in% flags) { opt[[key]] <- TRUE; i <- i + 1 }
  else { if (i == length(args)) stop("Missing value for ", a); opt[[key]] <- args[i + 1]; i <- i + 2 }
}
get <- function(k, default = NULL) if (is.null(opt[[k]])) default else opt[[k]]
if (is.null(opt$cities)) stop("--cities is required (see --help)")
cities <- trimws(strsplit(opt$cities, ";")[[1]]); cities <- cities[nzchar(cities)]

res <- build_city_index(
  cities, method = get("method", "pce_weights"), owner_source = get("owner-source", "zori"),
  zori_type = get("zori-type", "sfrcondomfr"), zori_sa = is.null(opt$nsa),
  weight_type = get("weight-type", "lagged"), base_date = get("base-date", "2015-01"),
  start = get("start"), end = get("end"), max_gap = as.numeric(get("max-gap", 3)), local_lag = as.numeric(get("local-lag", 0)),
  reg_start = get("reg-start", "2000-01"), reg_end = get("reg-end"), reg_spec = get("reg-spec", "level"),
  reg_pool = is.null(opt$separate), include_lag = !is.null(opt[["include-lag"]]),
  data_dir = get("data-dir", default_data_dir()), strict = !is.null(opt$strict), verbose = is.null(opt$quiet))

out_file <- get("out", file.path(this_dir, "output", "city_index_cli.csv"))
dir.create(dirname(out_file), showWarnings = FALSE, recursive = TRUE)
readr::write_csv(res, out_file)
cat("Wrote", nrow(res), "rows to", out_file, "\n\nLatest month:\n")
print(as.data.frame(res |> group_by(method, city) |> slice_max(date, n = 1) |>
  transmute(method, city, date, pce_infl_12m = round(pce_infl_12m, 2), city_infl_12m = round(city_infl_12m, 2),
            adj_12m = round(adj_12m, 2), city_index = round(city_index, 1), pce_index = round(pce_index, 1))), row.names = FALSE)
reg <- attr(res, "regression")
if (!is.null(reg)) { cat("\nMethod B regression (", reg$formula, "):\n", sep = ""); print(as.data.frame(reg$coefs), digits = 3, row.names = FALSE) }
