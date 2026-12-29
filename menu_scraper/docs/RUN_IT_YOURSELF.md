# Running the menu scraper yourself (human guide)

Written 2026-12-29. The agents that built `menu_scraper/` had no internet access, so **nothing in this guide has been
run against mcdonalds.com**. Every command below that touches only local files was tested; every command that makes a
network request is untested. This is a technical guide, **not legal advice**. If you are doing this from an employer
network or under an employer's name, check your organisation's policy on web scraping and on use of its network first.

## Read this first: what you will and will not get

* The framework can **find McDonald's restaurants** near a lat/lon (if the public locator allows it) and **record
  prices that a human captured** in a normal browser or app session.
* It **cannot fetch a per-store Big Mac price automatically.** That was a deliberate choice: per-store prices appear to
  live in the ordering flow, behind a private authenticated API, which we do not touch. A live `run` therefore ends in
  status `no_price_source` for the price, even when the store lookup works.
* So there are two realistic outcomes: (a) the public locator works and you collect prices by hand into a CSV
  (Part 6), or (b) the site says no to automated access and you stop at Part 3. Both are fine results.

## Contents

0. Setup
1. Pre-flight checklist (the "am I allowed?" part)
2. Pull and read robots.txt
3. Read the Terms of Use
4. Decision table: go / no-go
5. Graduated live test (1 request at a time)
6. Record Big Mac prices by hand and import them
7. Export and analyse
8. Stop conditions, troubleshooting, exit codes
9. If the answer is "no": permission email template and alternatives
10. What to send back so the code can be fixed

---

## 0. Setup

Everything uses the Python standard library (Python 3.9+; 3.13 here). `pytest` is only for the tests.

```bash
# --- paths: adjust SCRAPER_CODE to where the menu_scraper/ folder lives ---------------------------------------
export SCRAPER_CODE=/mfa/res-m1bnw00/dino/metro-price-index/menu_scraper

# Keep everything you download in its OWN new, empty directory, separate from the code:
export WORKDIR=$HOME/mcd_work
export MENU_SCRAPER_DATA_DIR=$WORKDIR/data          # SQLite DB, raw archive, HTTP cache, logs go here
mkdir -p "$WORKDIR/downloads" "$WORKDIR/evidence" "$MENU_SCRAPER_DATA_DIR"
cd "$WORKDIR"                                        # run from here, NOT from inside the code folder

# --- your contact address, sent in the User-Agent to the site operator -------------------------------------------
# Use an address that is monitored and that you (and your organisation) are happy to have shown to McDonald's.
export MENU_SCRAPER_CONTACT="your.monitored.address@your-institution.example"

# --- one handy launcher: python -I = isolated mode (does not import from the current directory) -----------------
ms() { python3 -I "$SCRAPER_CODE/run_isolated.py" "$@"; }

# the User-Agent the framework will send (used for curl below so every request identifies itself the same way)
export UA="MenuPriceResearchBot/0.1.0 (academic price research; non-commercial; low-volume; obeys robots.txt; contact: $MENU_SCRAPER_CONTACT)"
echo "$UA"
```

Check that the code works before touching the network (offline, synthetic fixtures, writes only to `$WORKDIR/data`):

```bash
# tests (needs pytest: pip install --user pytest); run from the folder that CONTAINS menu_scraper/
(cd "$(dirname "$SCRAPER_CODE")" && python3 -I -m pytest menu_scraper/tests -q -p no:cacheprovider)    # expect: 176 passed

F=$SCRAPER_CODE/tests/fixtures/mcdonalds

# a DRY RUN prints what a live run WOULD request (no network, nothing written)
ms run --retailer mcdonalds --item big_mac --lat 41.88 --lon -87.63

# a full offline run on synthetic files: expect one 'ok' observation, Big Mac 5.99 (synthetic number!)
ms run --retailer mcdonalds --item big_mac --lat 41.88 --lon -87.63 --mode offline \
   --locator-file "$F/locator_synthetic.json" --menu-file "$F/menu_synthetic.json" \
   --captured-at 2025-03-01T15:00:00Z --channel pickup --tax-inclusive no --delivery-markup no
```

If you want a clean database before real work, delete the synthetic rows: `rm -rf "$MENU_SCRAPER_DATA_DIR" && mkdir -p "$MENU_SCRAPER_DATA_DIR"`.

---

## 1. Pre-flight checklist (do all of these before ANY live request)

- [ ] I read robots.txt myself (Part 2) and saved a dated copy.
- [ ] I read the Terms of Use myself (Part 3), searched them for automated-access language, and saved a dated copy.
- [ ] I filled in the findings table in `docs/mcdonalds.md` section 3 (or my own notes file) with quotes and dates.
- [ ] My organisation's policy allows me to do this from this network (ask compliance/legal if unsure).
- [ ] `MENU_SCRAPER_CONTACT` is a monitored address, so a site operator can reach me if I cause a problem.
- [ ] I will start with ONE location and ONE request at a time, and I will not lower the 5 s delay between requests.
- [ ] I know the stop conditions (Part 8) and will stop rather than work around any block.

---

## 2. Pull and read robots.txt

`robots.txt` is a public text file that tells automated clients which paths they may fetch. Fetching it is a single
ordinary request.

### 2a. Fetch it with curl (identifying yourself honestly)

```bash
cd "$WORKDIR/downloads"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

# -sS quiet but show errors | -D save response headers | -o save body | -A our honest User-Agent
curl -sS -A "$UA" -D "robots_mcdonalds_${STAMP}.headers.txt" -o "robots_mcdonalds_${STAMP}.txt" \
     -w 'HTTP %{http_code}  %{size_download} bytes  content-type: %{content_type}\n' \
     https://www.mcdonalds.com/robots.txt

cat "robots_mcdonalds_${STAMP}.headers.txt"      # status line, caching headers, anything unusual
cat "robots_mcdonalds_${STAMP}.txt"              # the rules
```

What the result means:

| You see | Meaning | What to do |
|---|---|---|
| `HTTP 200` and plain text starting `User-agent:` | Normal robots.txt | Go to 2b |
| `HTTP 404` | No robots.txt, so no robots restrictions. **This says nothing about the Terms of Use.** | Go to Part 3 |
| `HTTP 403`, an HTML "access denied" or a challenge page | The site (or its CDN, or your network proxy) refuses automated clients | **Do not** fake a browser User-Agent or retry in a loop. Open the URL in a normal browser and save the text (2c). That the site blocks curl is itself a signal about automated access |
| `curl: (56) CONNECT tunnel failed, response 403` (or similar proxy error) | Your own network's proxy is blocking it, not McDonald's | Ask your network/IT team; do not route around the proxy |
| Timeout / DNS failure | Network problem | Try again later; check `echo $HTTPS_PROXY` |

### 2b. Read it: what to look for

```bash
cd "$WORKDIR/downloads"; R=$(ls -t robots_mcdonalds_*Z.txt | head -1); echo "reading $R"

grep -nEi '^(user-agent|disallow|allow|crawl-delay|sitemap)' "$R" | head -80     # all the rules, with line numbers
grep -nEi 'googleappsv2|locator|restaurant|menu|product|order|api|geolocation' "$R"   # paths this project cares about
grep -nEi 'crawl-delay' "$R"                                                    # if present, our delay must be >= this
```

How to interpret it:

* Rules are grouped under `User-agent:` lines. Our token is **`MenuPriceResearchBot`**. If robots.txt has a group for that
  exact token it applies; otherwise the `User-agent: *` group applies.
* `Disallow: /` under `*` means **no automated access at all**. Stop.
* `Disallow: /googleappsv2/` (or a similar path) means the store-locator endpoint the adapter uses is off limits.
  The framework will refuse and exit with code 3, which is the correct behaviour.
* `Allow:` lines carve exceptions; the longest matching rule wins (RFC 9309).
* `Crawl-delay: N` means wait at least N seconds between requests. The framework honours it (capped at 60 s).
* Absence of a `Disallow` for a path **does not mean the Terms permit scraping.** robots.txt and the Terms are separate.
  Passing one does not satisfy the other.

### 2c. If curl is refused, save it from a normal browser

Open `https://www.mcdonalds.com/robots.txt` in your browser, select all, copy, and paste it into
`$WORKDIR/downloads/robots_mcdonalds_manual_$(date -u +%Y%m%d).txt`. A person reading a public text file is an ordinary use.

### 2d. Test specific URLs against the saved file (offline, no network)

```bash
cd "$WORKDIR/downloads"; R=$(ls -t robots_mcdonalds_*.txt | grep -v headers | head -1)

ms robots-check --robots-file "$R" --url "https://www.mcdonalds.com/googleappsv2/geolocation";                 echo "exit=$?"
ms robots-check --robots-file "$R" --url "https://www.mcdonalds.com/us/en-us/restaurant-locator.html";        echo "exit=$?"
ms robots-check --robots-file "$R" --url "https://www.mcdonalds.com/us/en-us/product/big-mac.html";          echo "exit=$?"
# exit 0 = ALLOWED, exit 3 = DISALLOWED (the output also prints the matching rule and any crawl-delay)
```

Optional second opinion with Python's stdlib parser. **Caveat:** `urllib.robotparser` ignores `*` and `$` wildcards, so
it can say "allowed" when robots.txt really says no. If the two disagree, believe the stricter answer.

```bash
python3 -I - "$R" <<'EOF'
import sys, urllib.robotparser as rp
p = rp.RobotFileParser(); p.parse(open(sys.argv[1], encoding="utf-8", errors="replace").read().splitlines())
for url in ["https://www.mcdonalds.com/googleappsv2/geolocation",
            "https://www.mcdonalds.com/us/en-us/restaurant-locator.html",
            "https://www.mcdonalds.com/us/en-us/product/big-mac.html"]:
    print("MenuPriceResearchBot", "ALLOWED " if p.can_fetch("MenuPriceResearchBot", url) else "DISALLOWED", url)
print("crawl-delay:", p.crawl_delay("MenuPriceResearchBot"))
EOF
```

(The URLs above are the project's *guesses* about the locator and product pages; they are unverified. Look at the real
pages in your browser's address bar and test those paths instead. Browser developer tools -> Network tab shows which
URL the locator page calls, which is useful for testing, but only for reading robots.txt rules. Do not copy cookies,
tokens or private API calls from there.)

---

## 3. Read the Terms of Use

Robots.txt is a convention; the **Terms of Use are the actual rules** you are agreeing to when you use the site.

1. In a browser, open `https://www.mcdonalds.com/` and scroll to the footer. Look for **Terms & Conditions / Terms of
   Use / Legal / Privacy**. (The framework's guess `https://www.mcdonalds.com/us/en-us/terms-and-conditions.html` is
   unverified.) Also check the **app's** terms and the **ordering site's** terms: they can differ from the main site.
2. Save a dated copy: browser "Print -> Save as PDF", plus copy the text into `terms_mcdonalds_$(date -u +%Y%m%d).txt`.
3. Search for automated-access language. Save as `$WORKDIR/terms_scan.py`, then run it on the saved page:

```bash
cat > "$WORKDIR/terms_scan.py" <<'EOF'
import html, re, sys

text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", text))
text = re.sub(r"\s+", " ", text)
pat = re.compile(r"robot|spider|scrap|crawl|automat|data[- ]mining|harvest|extract|\bbots?\b|systematic|bulk|"
                 r"written permission|commercial use|reproduce", re.I)
last, n = -10_000, 0
for m in pat.finditer(text):
    if m.start() < last + 300:
        continue
    last, n = m.start(), n + 1
    print(f"[{n}] ...{text[max(0, m.start() - 250):m.end() + 350]}...\n")
print(f"{n} keyword passages; {len(text):,} characters of text in the file")
if len(text) < 3000:
    print("WARNING: very little text; the page is probably rendered by JavaScript. Copy the text from your browser instead.")
EOF

python3 -I "$WORKDIR/terms_scan.py" "$WORKDIR/downloads/terms_mcdonalds_YYYYMMDD.txt"     # works on .txt or saved .html
```

Do not rely on the keyword scan alone: **read the whole page**, at least the sections on "use of the site", "prohibited
conduct", "intellectual property", "automated means" and "data". Copy the exact wording about automated access into
your notes (quote it, with the URL and the date). Also look for anything about **commercial vs. research use** and about
**republishing data**, since this project's output feeds published research.

Third-party delivery apps (DoorDash, Uber Eats, ...) have their own terms and add markups; the framework excludes them
by default and you should not scrape them without reading theirs.

---

## 4. Decision table

| robots.txt for the path | Terms of Use on automated access | Decision |
|---|---|---|
| Disallows the path (or `Disallow: /`) | anything | **Stop** for that path. Do not run live against it |
| Allows it, or returns 404 | Prohibits robots/scrapers/automated means (even "without written permission") | **Do not run live.** Ask for written permission (Part 9) or use hand-collected prices only (Part 6) |
| Allows it, or returns 404 | Silent or explicitly permits | You may continue with Part 5, one request at a time, and note that "silent" is a judgment call; ask compliance if unsure |
| Unreachable, 403, challenge page | any | Treat as **no**. Do not evade |
| Any | Written permission obtained | Follow whatever limits the permission sets (rate, volume, endpoints), which can be stricter than this guide |

Write your conclusion in `docs/mcdonalds.md` section 3 (quote + date + your initials). If you proceed, also set
`terms_verified=True` and a real `terms_summary` in `McDonaldsAdapter.conduct` in `adapters/mcdonalds.py`.

---

## 5. Graduated live test (only if Part 4 says you may)

The framework adds its own safeguards: it re-fetches and obeys robots.txt on every request and redirect, waits >= 5 s
between requests to a host, backs off on 429/5xx, caches, sends an honest User-Agent, and **stops** on a 401/403 or a
bot challenge (never retries, and a batch stops after 2 consecutive blocks). Do not defeat any of these.

```bash
cd "$WORKDIR"

# Step A: the framework's own robots check. Makes 1 request (to /robots.txt); also tells you the rule that matched.
ms robots-check --live --url "https://www.mcdonalds.com/googleappsv2/geolocation"; echo "exit=$?"

# Step B (optional, only if allowed): ONE page, to see whether it shows prices at all. Makes 1 request and archives it.
ms probe --live --acknowledge-terms --url "https://www.mcdonalds.com/us/en-us/product/big-mac.html"
#   prints: status, content-type, whether the body is JSON, how many "$x.xx" strings and priced JSON-LD items it found.
#   Expect: a generic price or none; per-store prices are believed NOT to be on public pages. Record what you see.

# Step C: ONE location, live store lookup. Needs --acknowledge-terms (you are saying you read the terms: Part 3).
#   Expected result: store(s) found, price status 'no_price_source'. A parse_error or blocked here is useful information.
ms run --retailer mcdonalds --item big_mac --lat 41.8781 --lon -87.6298 --city Chicago \
   --mode live --acknowledge-terms -v; echo "exit=$?"
#   Last line shows "network requests made: N [...]". It should be a handful.

# Step D: check what was recorded and that the archive is intact
ms export --out "$WORKDIR/obs.csv"; head -5 "$WORKDIR/obs.csv"
ms verify
ls "$MENU_SCRAPER_DATA_DIR/raw" | head; tail -20 "$MENU_SCRAPER_DATA_DIR/logs/menu_scraper.log"
```

Finding stores from OpenStreetMap instead (public data, a different service with its own policy; use sparingly, one
small query, and attribute OpenStreetMap contributors / ODbL if you publish): `ms run ... --mode live --acknowledge-terms --osm`.
Overpass usage policy: https://wiki.openstreetmap.org/wiki/Overpass_API (check the current "public instances" limits).
Address lookup (geocoding) uses Nominatim, max 1 request/second, one lookup at a time, no bulk use:
`ms geocode --address "233 S Wacker Dr, Chicago, IL" --live --acknowledge-terms`
(policy: https://operations.osmfoundation.org/policies/nominatim/). Prefer coordinates you already have.

**Do not** scale up (batch mode, many cities) until you have seen steps A-D work cleanly and have written permission or
a clear reading of the terms that covers the volume. Batch mode, for later:

```bash
ms sample-points --city "St. Louis" --lat 38.627 --lon -90.199 --radius-km 12 --n 30 --out "$WORKDIR/stl_points.csv"
ms batch --retailer mcdonalds --item big_mac --points "$WORKDIR/stl_points.csv" --mode live --acknowledge-terms   # only with permission
```

---

## 6. Record Big Mac prices by hand and import them (the route that works today)

A person using the website or app normally, for each restaurant in a fixed panel (a few dozen per city is a start),
records the price once per period. Be consistent so prices are comparable:

* **Item:** the Big Mac sandwich alone, not the meal and not a Double Big Mac. If you only see the meal price, record
  the item name as listed (`Big Mac Meal`) so it lands in the right category.
* **Channel:** in-store menu board, app/web pickup, first-party delivery, or third-party delivery; pick one definition
  and stick to it. Set `channel` to `in_store`, `pickup`, `delivery_first_party` or `delivery_third_party`.
* **Tax:** menu prices are normally pre-tax. Say `no` for `tax_inclusive` if it is, `yes` if the displayed price includes
  tax, and put anything else in `notes`.
* **When:** record `captured_at_utc`; same day-of-week and time-of-day window each period (breakfast vs. lunch can differ).
* **Evidence:** save a screenshot per capture in `$WORKDIR/evidence/` and reference it in `evidence_file`.
* **Do not** use another person's account, bypass a login, or use any private API. Browse as an ordinary customer.

Create the CSV (the header must match; delete the example row):

```bash
cat > "$WORKDIR/prices_chicago_2027-01.csv" <<'EOF'
store_id,store_name,store_address,store_lat,store_lon,item_name,price,currency,channel,tax_inclusive,includes_delivery_markup,captured_at_utc,source_url,evidence_file,notes,query_id,query_city,query_lat,query_lon
EXAMPLE-001,McDonald's,100 Example St Chicago IL,41.8810,-87.6310,Big Mac,5.99,USD,pickup,no,no,2027-01-12T17:30:00Z,,evidence/example-001.png,DELETE THIS EXAMPLE ROW,chi-001,Chicago,41.8781,-87.6298
EOF
```

Required columns: `store_id, item_name, price, captured_at_utc`; the rest are optional but `store_lat/lon`, `channel`,
`tax_inclusive` and `evidence_file` are strongly recommended. Use the store number shown by the site if there is one;
otherwise any stable ID you invent (for example `addr-100-example-st-chicago-il`) and **keep using the same one**.

```bash
cd "$WORKDIR"
ms import-csv --retailer mcdonalds --file prices_chicago_2027-01.csv --item big_mac --price-label manual_capture
ms verify
```

Re-running the import is safe (identical rows are skipped as duplicates; both behaviours were tested offline). If an
`evidence_file` path does not exist (paths are relative to the CSV's folder), the import stops with exit code 2 and an
error naming the line; fix the path or leave the column empty.

---

## 7. Export and analyse

```bash
cd "$WORKDIR"
ms export --out obs.csv --usable-only                 # tidy CSV, one row per observation (add --include-delivery to keep delivery-app rows)
ms panel --item big_mac --base 2027-01-01 2027-01-31 --current 2027-02-01 2027-02-28   # matched-store price relative
```

R, to match the rest of this project:

```r
library(readr); library(dplyr)
obs <- read_csv("obs.csv") |> filter(item_id == "big_mac", usable == 1)
obs |> group_by(query_city, observed_date) |> summarise(median_price = median(price), n_stores = n_distinct(store_id))
```

Quality flags to look at: `price_out_of_bounds` (excluded), `price_unusual`, `big_change_vs_prior` (> 25% jump at a store),
`tax_basis_unknown`, `stale_cache`, `rejected_near_match` (informational: a Double Big Mac, meal, sauce etc. was seen and ignored).

---

## 8. Stop conditions, troubleshooting, exit codes

**Stop immediately, do not retry, do not look for another route, if you see any of these:**

* an HTTP 401/403/429 that persists, or any CAPTCHA / "verify you are human" / "access denied" page;
* the framework prints `REFUSED by robots.txt` (exit 3) or reports `blocked`;
* an email or notice from the site operator or your IT/security team;
* anything that would require logging in, using cookies/tokens from your browser, or calling the ordering app's API;
* your own network proxy refusing the connection (`CONNECT ... 403`): that is your network's policy, not a bug to fix.

| Exit code | Meaning |
|---|---|
| 0 | ok |
| 1 | error (message printed; see `$MENU_SCRAPER_DATA_DIR/logs/menu_scraper.log`) |
| 2 | usage error (bad arguments or file) |
| 3 | refused by robots.txt (correct behaviour; do not override) |
| 4 | `--acknowledge-terms` missing in live mode |
| 5 | ran, but no usable price (expected for live McDonald's runs: `no_price_source`) |

Other things you may hit: `parse_error` on the locator means the real response differs from the synthetic fixture the
parser was written against (send it back, Part 10); `no_store` means no restaurant within `--max-store-km` (default 25);
`stale_cache` means a cached response older than 12 h was reused (delete `$MENU_SCRAPER_DATA_DIR/http_cache` for a fresh
fetch, but only if you really need a new request); SSL errors usually mean a corporate proxy; set
`SSL_CERT_FILE=/path/to/company-ca-bundle.pem` rather than disabling verification.

---

## 9. If the answer is "no"

Options, in order of preference:

1. **Written permission from McDonald's.** A short, specific request works better than a vague one. Template (edit it;
   keep it truthful and keep your own contact details out of anything you don't mean to share):

   > Subject: Request for permission to collect public menu prices for non-commercial economic research
   >
   > Hello, I am a researcher at [institution]. We are studying differences in consumer prices across U.S. cities, and
   > would like to record the listed price of one menu item (the Big Mac sandwich) at McDonald's restaurants near
   > [N] sample locations in [cities], about once a month. Requests would be low-volume (about [X] per day),
   > rate-limited to one request every 5 seconds or slower, identified with a descriptive User-Agent and contact address,
   > and would obey robots.txt. The data would be used for [research purpose] and [published in aggregate / not
   > redistributed]. May we do this, and is there an approved data feed or API we should use instead? Please tell us any
   > limits you would like us to observe.
   >
   > [name, role, institution, monitored contact address]

2. **A licensed data source** (a price-panel or scanner-data vendor, or a delivery-platform data licence) via the
   framework's `CsvFeed` / `PriceSource` plug-in point.
3. **Hand-collected prices as an ordinary customer** (Part 6), if your organisation and the Terms of Use allow recording
   and using the figures for research. Check the Terms on reuse and republication too.
4. **Published benchmarks** instead of scraping: the Economist Big Mac Index (national), BLS CPI limited-service meals,
   and the OpenStreetMap restaurant list to build the sampling frame of stores.

---

## 10. What to send back so the code can be corrected

Everything below lives in `$WORKDIR` and none of it contains secrets; check anyway before sharing.

* `downloads/robots_mcdonalds_*.txt` and `*.headers.txt` (what robots.txt really says);
* your dated Terms notes (the quoted wording on automated access);
* the real locator response, if step C ran: `$MENU_SCRAPER_DATA_DIR/raw/<sha256>.json` (the exact file name appears in
  `ms export` -> `raw_sha256`). Put it under `menu_scraper/tests/fixtures/real/` with a note on who/when/how, so the
  parser (`parse_locator_json`) can be fitted to the real format;
* the output of `ms probe` for any page you probed;
* what you decided in Part 4.

With those, the McDonald's adapter's `terms_summary`, `terms_verified` and parser can be updated from guesses to facts.
