suppressPackageStartupMessages({library(readr);library(readxl);library(dplyr);library(tidyr);library(lubridate);library(ggplot2)})
# Locate the repository from this script's own location, so it runs from any working directory:
#   Rscript data/shelter_vs_pce.R      inputs are read from <repo>/data, outputs are written to <repo>/plots
.args_file <- grep("^--file=", commandArgs(FALSE), value = TRUE)
.script_dir <- if (length(.args_file)) dirname(normalizePath(sub("^--file=", "", .args_file[1]))) else getwd()
root <- if (basename(.script_dir) %in% c("data", "scripts")) dirname(.script_dir) else .script_dir
data_dir <- file.path(root, "data"); plots_dir <- file.path(root, "plots")
dir.create(plots_dir, showWarnings = FALSE)
yoy <- function(x) 100*(x/dplyr::lag(x,12)-1)
eom_to_som <- function(d) floor_date(as.Date(d), "month")

# ---- FRED (already YoY %) ----
fred <- read_csv(file.path(data_dir, "fredgraph.csv"), show_col_types=FALSE) |>
  transmute(date=as.Date(observation_date), `PCE inflation`=PCEPI_PC1,
            `CPI rent of primary residence`=CUUR0000SEHA_PC1,
            `Case-Shiller home prices`=CSUSHPINSA_PC1) |>
  filter(date >= "2000-01-01")

# ---- Zillow ZORI, national row -> YoY ----
zfiles <- c("Zillow ZORI: MFR (NSA)"="Metro_zori_uc_mfr_sm_month.csv",
            "Zillow ZORI: MFR (SA)"="Metro_zori_uc_mfr_sm_sa_month.csv",
            "Zillow ZORI: SFR (NSA)"="Metro_zori_uc_sfr_sm_month.csv",
            "Zillow ZORI: SFR (SA)"="Metro_zori_uc_sfr_sm_sa_month.csv",
            "Zillow ZORI: SFR+Condo+MFR (NSA)"="Metro_zori_uc_sfrcondomfr_sm_month.csv",
            "Zillow ZORI: SFR+Condo+MFR (SA)"="Metro_zori_uc_sfrcondomfr_sm_sa_month.csv")
zillow <- bind_rows(lapply(names(zfiles), function(n){
  d <- read_csv(file.path(data_dir, zfiles[[n]]), show_col_types=FALSE) |> filter(RegionName=="United States")
  stopifnot(nrow(d)==1)
  tibble(date=eom_to_som(names(d)[-(1:5)]), level=as.numeric(d[1,-(1:5)]), series=n)
})) |> group_by(series) |> arrange(date) |> mutate(v=yoy(level)) |> ungroup() |>
  select(date, series, v) |> pivot_wider(names_from=series, values_from=v)

# ---- FHFA purchase-only USA (NSA, SA) ----
fh <- suppressMessages(read_excel(file.path(data_dir, "hpi_po_monthly_hist.xlsx"), skip=3, col_names=FALSE))
stopifnot(ncol(fh)==21)  # col 20 = USA (NSA), col 21 = USA (SA)
fhfa <- tibble(date=eom_to_som(as.Date(as.numeric(fh[[1]]), origin="1899-12-30")),
               nsa=as.numeric(fh[[20]]), sa=as.numeric(fh[[21]])) |>
  arrange(date) |> mutate(`FHFA HPI (NSA)`=yoy(nsa), `FHFA HPI (SA)`=yoy(sa)) |>
  select(date, starts_with("FHFA"))

dat <- fred |> left_join(zillow,"date") |> left_join(fhfa,"date") |> arrange(date)
write_csv(dat, file.path(plots_dir, "combined_yoy_series.csv"))

# ---- plotting ----
pal <- c("#000000","#0072B2","#D55E00","#009E73","#CC79A7")
plot_set <- function(vars, title, file, start="2016-01-01", sub=NULL){
  vars <- c("PCE inflation", vars)
  d <- dat |> select(date, all_of(vars)) |> filter(date>=as.Date(start)) |>
    pivot_longer(-date, names_to="Series", values_to="v") |> filter(!is.na(v)) |>
    mutate(Series=factor(Series, levels=vars))
  cols <- setNames(pal[seq_along(vars)], vars)
  p <- ggplot(d, aes(date, v, colour=Series, linewidth=Series)) +
    geom_hline(yintercept=0, colour="grey70") + geom_line() +
    scale_colour_manual(values=cols) +
    scale_linewidth_manual(values=setNames(c(1.4,rep(0.9,length(vars)-1)), vars)) +
    scale_x_date(date_breaks=if (as.Date(start) < as.Date("2010-01-01")) "2 years" else "1 year", date_labels="%Y") +
    labs(title=title, subtitle=sub, x=NULL, y="12-month % change", colour=NULL, linewidth=NULL,
         caption="Sources: BEA/BLS/S&P via FRED, Zillow ZORI (U.S.), FHFA purchase-only HPI") +
    theme_minimal(base_size=12) +
    theme(legend.position="bottom", legend.direction="vertical", panel.grid.minor=element_blank(),
          plot.title=element_text(face="bold"))
  ggsave(file, p, width=10, height=6.5, dpi=150, bg="white")
}
zs <- names(zillow)[-1]
plot_set(grep("\\(SA\\)",zs,value=TRUE), "PCE inflation vs. Zillow rent indexes (seasonally adjusted)", file.path(plots_dir, "01_pce_vs_zillow_sa.png"))
plot_set(grep("\\(NSA\\)",zs,value=TRUE), "PCE inflation vs. Zillow rent indexes (not seasonally adjusted)", file.path(plots_dir, "02_pce_vs_zillow_nsa.png"))
plot_set(c("CPI rent of primary residence","Case-Shiller home prices","FHFA HPI (SA)"),
         "PCE inflation vs. official rent and home-price measures", file.path(plots_dir, "03_pce_vs_cpi_rent_and_home_prices.png"), start="2000-01-01")
plot_set(c("CPI rent of primary residence","Zillow ZORI: SFR+Condo+MFR (SA)","Zillow ZORI: MFR (SA)","FHFA HPI (SA)"),
         "PCE inflation vs. selected shelter measures", file.path(plots_dir, "04_pce_vs_selected_shelter.png"))

# ---- correlation stats on common sample ----
shelter <- setdiff(names(dat), c("date","PCE inflation"))
common <- dat |> select(date, `PCE inflation`, all_of(shelter)) |> drop_na()
cat("Common sample:", format(min(common$date)), "to", format(max(common$date)), "n =", nrow(common), "\n")
stats_fun <- function(d){
  bind_rows(lapply(shelter, function(s){
    x <- d[[s]]; y <- d[["PCE inflation"]]
    tibble(Measure=s, Corr_level=cor(x,y), Corr_diff=cor(diff(x),diff(y)),
           RMSE=sqrt(mean((x-y)^2)), MeanGap=mean(x-y), Beta=unname(coef(lm(y~x))[2]))
  }))
}
full <- stats_fun(common)
post <- stats_fun(filter(common, date>="2021-01-01"))
# lead/lag using each series' full available overlap with PCE
ll <- bind_rows(lapply(shelter, function(s){
  bind_rows(lapply(-18:18, function(k){
    # k>0: shelter leads PCE by k months
    x <- if(k>=0) dplyr::lag(dat[[s]],k) else dplyr::lead(dat[[s]],-k)
    ok <- complete.cases(x, dat[["PCE inflation"]]) & dat$date>=as.Date("2016-01-01")
    tibble(Measure=s, lag=k, r=cor(x[ok], dat[["PCE inflation"]][ok]), n=sum(ok))
  }))
}))
best <- ll |> group_by(Measure) |> slice_max(r, n=1) |> ungroup() |> select(Measure, best_lag=lag, best_r=r)
res <- full |> left_join(best,"Measure") |> arrange(desc(Corr_level))
resp <- post |> select(Measure, Corr_level_2021on=Corr_level, Corr_diff_2021on=Corr_diff, RMSE_2021on=RMSE)
res <- left_join(res, resp, "Measure")
options(width=250, pillar.width=250); print(as.data.frame(mutate(res, across(where(is.numeric), ~round(.x,2)))))
write_csv(res, file.path(plots_dir, "correlation_stats.csv"))

# lead/lag plot (top 4 by common-sample corr)
top <- head(res$Measure, 4)
pl <- ll |> filter(Measure %in% top) |> mutate(Measure=factor(Measure, levels=top))
p <- ggplot(pl, aes(lag, r, colour=Measure)) + geom_vline(xintercept=0,colour="grey70") + geom_line(linewidth=1) +
  scale_colour_manual(values=pal[2:5]) + scale_x_continuous(breaks=seq(-18,18,6)) +
  labs(title="Correlation with PCE inflation at different leads/lags (2016+)",
       subtitle="Positive lag = shelter measure leads PCE inflation by that many months",
       x="Lag (months)", y="Correlation of 12-month % changes", colour=NULL) +
  theme_minimal(base_size=12) + theme(legend.position="bottom", legend.direction="vertical", plot.title=element_text(face="bold"))
ggsave(file.path(plots_dir, "05_leadlag_correlation.png"), p, width=10, height=6.5, dpi=150, bg="white")

# bar chart of correlations
b <- res |> mutate(Measure=reorder(Measure, Corr_level))
p <- ggplot(b, aes(Corr_level, Measure)) + geom_col(fill="#0072B2") + geom_text(aes(label=sprintf("%.2f",Corr_level)), hjust=-0.1) +
  scale_x_continuous(limits=c(min(0,min(b$Corr_level))-0.05, 1.05)) +
  labs(title="Correlation of shelter inflation with PCE inflation", subtitle=sprintf("12-month changes, common sample %s to %s", format(min(common$date),"%b %Y"), format(max(common$date),"%b %Y")),
       x="Correlation with PCE inflation", y=NULL) + theme_minimal(base_size=12) + theme(plot.title=element_text(face="bold"))
ggsave(file.path(plots_dir, "06_correlation_bars.png"), p, width=10, height=6, dpi=150, bg="white")
