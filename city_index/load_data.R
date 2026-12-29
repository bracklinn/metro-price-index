# load_data.R -- read BEA PCE tables (pce.xlsx) and Zillow metro files -------------------------
# Everything here is read-only with respect to the input files.

.ci_cache <- new.env(parent = emptyenv())   # so repeated build_city_index() calls do not re-read the 12MB workbook

# ---- PCE lines used ----------------------------------------------------------------------------
# `line` is the BEA line number (identical in the price table U20404 and the expenditure table U20405);
# `pattern` is checked against the description so a changed table layout fails loudly instead of silently.
# Hierarchy (verified from the tables): Housing (153) = tenant rent (154) + owner-occupied (160)
#   + farm dwellings (163) + group housing (164). Hotels/motels (250) and housing at schools (251) sit under
#   Accommodations (249) which is NOT part of Housing (153) but is CPI-"shelter"-like.
PCE_LINES <- tibble::tribble(
  ~key,          ~line, ~pattern,
  "total",          1L, "^Personal consumption expenditures$",
  "goods",          2L, "^Goods$",
  "services",     150L, "^Services$",
  "housing",      153L, "^Housing$",
  "tenant_rent",  154L, "^Rental of tenant-occupied nonfarm housing",
  "owner_occ",    160L, "^Imputed rental of owner-occupied nonfarm housing",
  "farm_dwell",   163L, "^Rental value of farm dwellings",
  "group_hsg",    164L, "^Group housing",
  "accomm",       249L, "^Accommodations",
  "hotels",       250L, "^Hotels and motels"
)

# Read one monthly NIPA sheet (layout: ~7 title rows, header row starting with "Line", then data rows).
# Returns long tibble: key, line, description, date (first of month), value.
read_nipa_monthly <- function(path, sheet, spec = PCE_LINES) {
  x <- readxl::read_excel(path, sheet = sheet, col_names = FALSE, col_types = "text", .name_repair = "minimal")
  hdr <- which(x[[1]] == "Line")[1]
  if (is.na(hdr)) stop("Sheet ", sheet, ": could not find the header row (first cell 'Line').")
  months <- as.character(unlist(x[hdr, -(1:3)]))
  if (!all(grepl("^[0-9]{4}M[0-9]{2}$", months))) stop("Sheet ", sheet, ": unexpected month header format.")
  body <- x[(hdr + 1):nrow(x), ]
  body <- body[!is.na(body[[1]]) & grepl("^[0-9]+$", body[[1]]), ]
  rows <- match(as.character(spec$line), body[[1]])
  if (anyNA(rows)) stop("Sheet ", sheet, ": missing line(s) ", paste(spec$line[is.na(rows)], collapse = ", "))
  desc <- body[[2]][rows]
  bad <- !mapply(grepl, spec$pattern, desc)
  if (any(bad)) stop("Sheet ", sheet, ": line ", paste(spec$line[bad], collapse = ", "),
                     " does not look like expected (got: ", paste(desc[bad], collapse = " | "), ")")
  raw <- as.matrix(body[rows, -(1:3)])
  num <- suppressWarnings(matrix(as.numeric(raw), nrow = nrow(raw)))
  unparsed <- !is.na(raw) & is.na(num) & raw != "....."          # "....." is BEA's "not available" marker
  if (any(unparsed)) warning("Sheet ", sheet, ": ", sum(unparsed), " unparsable non-'.....' cells set to NA")
  tibble(key = rep(spec$key, times = length(months)), line = rep(spec$line, times = length(months)),
         description = rep(desc, times = length(months)),
         date = rep(nipa_month_to_date(months), each = nrow(spec)), value = as.vector(num))
}

# Prices (U20404-M) + nominal expenditures (U20405-M) for the PCE lines above.
# Returns long tibble: key, line, description, date, price, nominal, infl (monthly % change of the price index),
# share (nominal share of total PCE, 0-1).
load_pce <- function(path, price_sheet = "U20404-M", nominal_sheet = "U20405-M") {
  ck <- paste("pce", normalizePath(path), file.mtime(path), price_sheet, nominal_sheet)
  if (!is.null(.ci_cache[[ck]])) return(.ci_cache[[ck]])
  p <- read_nipa_monthly(path, price_sheet) |> rename(price = value)
  n <- read_nipa_monthly(path, nominal_sheet) |> select(key, date, nominal = value)
  out <- p |> left_join(n, by = c("key", "date")) |>
    arrange(key, date) |>
    group_by(key) |> mutate(infl = pct_change(price)) |> ungroup()
  tot <- out |> filter(key == "total") |> select(date, nominal_total = nominal)
  out <- out |> left_join(tot, by = "date") |> mutate(share = nominal / nominal_total) |> select(-nominal_total)
  .ci_cache[[ck]] <- out
  out
}

# Weight applicable to inflation over month t (change from t-1 to t), for each key.
#   "average": mean of the nominal PCE share in t-1 and t (Tornqvist-style; best approximation of BEA's Fisher aggregation)
#   "lagged" : share in t-1 (Laspeyres-style)
#   "current": share in t
pce_weights <- function(pce, weight_type = c("average", "lagged", "current")) {
  weight_type <- match.arg(weight_type)
  pce |> arrange(key, date) |> group_by(key) |>
    mutate(w = switch(weight_type, lagged = lag(share), current = share, average = (lag(share) + share) / 2)) |>
    ungroup() |> select(key, date, w)
}

# ---- Zillow ----------------------------------------------------------------------------------
zori_file_name <- function(type = c("sfrcondomfr", "sfr", "mfr"), seasonally_adjusted = TRUE) {
  type <- match.arg(type)
  sprintf("Metro_zori_uc_%s_sm%s_month.csv", type, if (seasonally_adjusted) "_sa" else "")
}
ZHVI_FILE <- "Metro_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv"

# Read a Zillow metro file into long form: RegionID, RegionName, SizeRank, RegionType, StateName, date (1st of month), value
read_zillow_metro <- function(path) {
  ck <- paste("zil", normalizePath(path), file.mtime(path))
  if (!is.null(.ci_cache[[ck]])) return(.ci_cache[[ck]])
  d <- readr::read_csv(path, show_col_types = FALSE, progress = FALSE)
  stopifnot(identical(names(d)[1:5], c("RegionID", "SizeRank", "RegionName", "RegionType", "StateName")))
  if (sum(d$RegionName == "United States") != 1) stop(path, ": expected exactly one 'United States' row")
  out <- d |> pivot_longer(-(1:5), names_to = "date", values_to = "value") |>
    mutate(date = eom_to_som(date), value = as.numeric(value))
  .ci_cache[[ck]] <- out
  out
}

# Monthly % changes for selected regions. Interior gaps up to `max_gap` months are interpolated in logs
# (flag `interpolated`); anything longer, or leading/trailing missing values, remains NA.
# Returns: RegionID, date, level, m (monthly % change), interpolated
zillow_monthly_changes <- function(long, region_ids, max_gap = 3) {
  long |> filter(RegionID %in% region_ids) |> arrange(RegionID, date) |>
    group_by(RegionID) |>
    group_modify(~ {
      stopifnot(all(diff(.x$date) %in% c(28:31)))                 # contiguous monthly grid
      f <- fill_small_gaps(.x$value, max_gap)
      tibble(date = .x$date, level = f$x, m = pct_change(f$x), interpolated = f$filled)
    }) |> ungroup()
}

# ---- Bundle ----------------------------------------------------------------------------------
# Reads all inputs for a given configuration. `data_dir` (default: <repo root>/data) holds pce.xlsx and the Zillow csv files.
load_inputs <- function(data_dir = default_data_dir(), zori_type = "sfrcondomfr", zori_sa = TRUE, zhvi_file = ZHVI_FILE, pce_file = "pce.xlsx") {
  paths <- file.path(data_dir, c(pce_file, zori_file_name(zori_type, zori_sa), zhvi_file))
  if (any(!file.exists(paths)))
    stop("Input file(s) not found:\n  ", paste(paths[!file.exists(paths)], collapse = "\n  "),
         "\ndata_dir is '", data_dir, "'. The inputs live in the repository's data/ folder; point to a different folder with ",
         "data_dir = ... (R), --data-dir (command line) or options(city_index.data_dir = ...).", call. = FALSE)
  list(
    pce  = load_pce(paths[1]),
    zori = read_zillow_metro(paths[2]),
    zhvi = read_zillow_metro(paths[3]),
    zori_type = zori_type, zori_sa = zori_sa
  )
}

# Last month with data for each series (for reporting release-timing differences)
coverage_table <- function(inputs) {
  last_first <- function(d, label) {
    d <- d[!is.na(d$value), ]
    tibble(series = label, first = min(d$date), last = max(d$date))
  }
  bind_rows(
    last_first(inputs$pce |> filter(key == "total") |> transmute(date, value = price), "PCE price index (BEA U20404-M)"),
    last_first(inputs$pce |> filter(key == "total") |> transmute(date, value = nominal), "PCE nominal expenditures (BEA U20405-M)"),
    last_first(inputs$zori |> filter(RegionName == "United States"), sprintf("Zillow ZORI %s%s, United States", inputs$zori_type, if (inputs$zori_sa) " SA" else " NSA")),
    last_first(inputs$zhvi |> filter(RegionName == "United States"), "Zillow ZHVI (SA), United States")
  )
}
