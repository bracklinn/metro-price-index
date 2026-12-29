# method_a.R -- Method A: PCE-weight method ----------------------------------------------------
#
#   pi_city,t = pi_PCE,t + sum_j  w_j,t * ( m_j,city,t - m_j,US,t )
#
#   pi_PCE,t  national PCE inflation, monthly % change of the BEA price index (line 1, U20404-M)
#   j         shelter components that have a local (Zillow) counterpart: tenant rent (line 154), owner-occupied (line 160)
#   w_j,t     component j's share of total nominal PCE (U20405-M), timing set by `weight_type`
#             (default "lagged": share in month t-1, i.e. the Laspeyres-type weight for the change t-1 -> t)
#   m_j,city,t, m_j,US,t   monthly % change of the Zillow series for the city and for the "United States" row
#             (tenant rent: ZORI; owner-occupied: ZORI or ZHVI, see `owner_source`)
#
# Monthly % changes are multiplied by monthly weights, so units line up (percentage points per month). A city that moves
# exactly like the Zillow national row has m_city = m_US and a zero adjustment. Components of PCE with no local data
# (farm dwellings, group housing, hotels, all non-shelter spending) are implicitly assumed to move like the nation.
#
# The city price index is the chained product of (1 + pi_city,t / 100); 12-month changes are taken from that chained index.

# Local-minus-national gaps and the weighted "contribution gaps" (pp of monthly PCE inflation). Shared with Method B.
add_contribution_gaps <- function(panel) {
  panel |> mutate(
    gap_rent_m      = m_rent_city  - m_rent_us,          # pp per month
    gap_owner_m     = m_owner_city - m_owner_us,
    contrib_gap_rent  = w_rent  * gap_rent_m,             # = (local contribution) - (national contribution), national weight
    contrib_gap_owner = w_owner * gap_owner_m
  )
}

# Method A: every component enters with coefficient 1 on its contribution gap.
adjust_method_a <- function(panel) {
  panel |> add_contribution_gaps() |>
    mutate(coef_rent = 1, coef_owner = 1,
           adj_rent_m  = coef_rent  * contrib_gap_rent,
           adj_owner_m = coef_owner * contrib_gap_owner,
           adj_m       = adj_rent_m + adj_owner_m)
}
