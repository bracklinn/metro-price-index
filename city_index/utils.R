# utils.R -- small helpers shared by the city_index code ---------------------
suppressPackageStartupMessages({
  library(dplyr); library(tidyr); library(readr); library(readxl); library(lubridate)
})

# Percent change over `k` periods (x must already be sorted by time, no gaps in the time axis)
pct_change <- function(x, k = 1) 100 * (x / dplyr::lag(x, k) - 1)

# "2026M11" -> 2026-11-01 ; Zillow end-of-month dates -> first of month (same convention as data/shelter_vs_pce.R)
nipa_month_to_date <- function(s) as.Date(paste0(substr(s, 1, 4), "-", substr(s, 6, 7), "-01"))
eom_to_som         <- function(d) lubridate::floor_date(as.Date(d), "month")
as_month <- function(d) {   # "2015-01" or a Date -> first of that month
  if (inherits(d, "Date")) return(lubridate::floor_date(d, "month"))
  d <- as.character(d); d <- ifelse(nchar(d) == 7, paste0(d, "-01"), d)
  lubridate::floor_date(as.Date(d), "month")
}

# Directory containing the city_index code. Works with source(), Rscript, or an interactive session
# started anywhere (falls back to ./city_index).
ci_dir <- function() {
  if (!is.null(getOption("city_index.dir"))) return(getOption("city_index.dir"))
  fa <- grep("^--file=", commandArgs(FALSE), value = TRUE)
  if (length(fa)) return(dirname(normalizePath(sub("^--file=", "", fa[1]))))
  of <- tryCatch(sys.frame(1)$ofile, error = function(e) NULL)
  if (!is.null(of)) return(dirname(normalizePath(of)))
  file.path(getwd(), "city_index")
}

# Folder holding the input data files: <repository root>/data (the repository root is the parent of city_index/).
# Override with the `data_dir` argument of build_city_index(), `--data-dir` on the command line, or
# options(city_index.data_dir = "/path/to/data").
default_data_dir <- function() getOption("city_index.data_dir", file.path(dirname(ci_dir()), "data"))

# ---- flexible city matching --------------------------------------------------------------
# Normalise "New York, NY" / "new york ny" / "New York-Newark" -> lower-case alphanumerics and single spaces
norm_name <- function(x) {
  x <- tolower(x)
  x <- gsub("[^a-z0-9]+", " ", x)
  trimws(gsub("\\s+", " ", x))
}

# Match user-supplied city strings to the Zillow `regions` table (RegionID, RegionName, SizeRank).
# Order of tries (first that yields >= 1 hit wins):
#   1. exact on normalised full name ("new york ny"),   2. exact on the city part before the comma ("new york"),
#   3. city part starts with the input ("san fran" -> "San Francisco, CA"),  4. normalised full name contains input.
# Ambiguity (e.g. "Washington") is resolved to the largest metro (lowest SizeRank) with a message.
# "United States" / "US" / "national" returns the national row (used as a zero-adjustment control).
# Returns a tibble: input, RegionID, RegionName, matched (logical), note.
match_cities <- function(cities, regions) {
  us <- regions |> filter(RegionName == "United States")
  regions <- regions |> filter(RegionName != "United States")
  full <- norm_name(regions$RegionName)
  cityp <- norm_name(sub(",.*$", "", regions$RegionName))
  out <- lapply(cities, function(ci) {
    q <- norm_name(ci)
    if (q %in% c("united states", "us", "usa", "national") && nrow(us))   # national control row (adjustment must be zero)
      return(tibble(input = ci, RegionID = us$RegionID[1], RegionName = "United States", matched = TRUE, note = "national control"))
    tries <- list(which(full == q), which(cityp == q), which(startsWith(cityp, q)), which(grepl(q, full, fixed = TRUE)))
    hit <- integer(0)
    for (h in tries) if (length(h)) { hit <- h; break }
    if (!nchar(q) || !length(hit))
      return(tibble(input = ci, RegionID = NA_real_, RegionName = NA_character_, matched = FALSE,
                    note = "no region in the Zillow file matches this name"))
    hit <- hit[order(regions$SizeRank[hit])]
    note <- if (length(hit) > 1)
      sprintf("ambiguous; chose largest metro, alternatives: %s", paste(regions$RegionName[hit[-1]][seq_len(min(4, length(hit) - 1))], collapse = "; ")) else ""
    tibble(input = ci, RegionID = regions$RegionID[hit[1]], RegionName = regions$RegionName[hit[1]], matched = TRUE, note = note)
  })
  bind_rows(out)
}

# Linearly interpolate (in logs) interior NA runs of length <= max_gap. Leading / trailing NAs and longer gaps stay NA.
# Returns list(x = filled series, filled = logical vector of interpolated positions).
fill_small_gaps <- function(x, max_gap = 3) {
  n <- length(x); filled <- rep(FALSE, n)
  if (all(is.na(x)) || max_gap <= 0) return(list(x = x, filled = filled))
  ok <- which(!is.na(x)); first <- min(ok); last <- max(ok)
  i <- first
  while (i <= last) {
    if (is.na(x[i])) {
      j <- i; while (is.na(x[j])) j <- j + 1            # j = next non-NA (exists since i < last)
      len <- j - i
      if (len <= max_gap) {
        lx <- log(x[i - 1]) + (log(x[j]) - log(x[i - 1])) * seq_len(len) / (len + 1)
        x[i:(j - 1)] <- exp(lx); filled[i:(j - 1)] <- TRUE
      }
      i <- j
    } else i <- i + 1
  }
  list(x = x, filled = filled)
}

# Chain a monthly % inflation vector into an index level with value 100 at position `base_idx`.
# Needs a contiguous run of non-NA inflation around base_idx; positions outside the run are NA.
chain_index <- function(pi_m, base_idx) {
  n <- length(pi_m); idx <- rep(NA_real_, n)
  if (is.na(base_idx) || base_idx < 1 || base_idx > n) return(idx)
  idx[base_idx] <- 100
  if (base_idx < n) for (t in (base_idx + 1):n) { if (is.na(pi_m[t]) || is.na(idx[t - 1])) break; idx[t] <- idx[t - 1] * (1 + pi_m[t] / 100) }
  if (base_idx > 1) for (t in base_idx:2)       { if (is.na(pi_m[t]) || is.na(idx[t]))     break; idx[t - 1] <- idx[t] / (1 + pi_m[t] / 100) }
  idx
}
